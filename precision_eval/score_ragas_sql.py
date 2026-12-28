"""Ragas SQLSemanticEquivalence로 생성 SQL과 정답 SQL을 비교한다.

Python 3.11 환경에서 requirements-ragas.txt를 설치한다.
RAGAS_JUDGE_BASE_URL, RAGAS_JUDGE_MODEL로 승인된 판정 서버를 지정한다.
인증이 필요한 엔드포인트는 RAGAS_JUDGE_API_KEY도 지정한다.
"""
from __future__ import annotations

import argparse
import asyncio
from collections import Counter
import hashlib
import json
import os

from instructor.core import InstructorError
from openai import AsyncOpenAI, OpenAIError
import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError
from sqlglot.optimizer.scope import traverse_scope

from common import base, pin_date
from score_cm import DDL, add_input_arguments, input_rows, parse_query, validate_input_arguments


def cached_scores(path, config_path, config: dict) -> dict:
    if config_path.exists():
        if json.loads(config_path.read_text(encoding="utf-8")) != config:
            raise ValueError("기존 결과와 입력 또는 판정 설정이 다릅니다.")
    else:
        if path.exists():
            raise ValueError("판정 설정 파일이 없어서 기존 결과를 이어서 채점할 수 없습니다.")
        config_path.write_text(json.dumps(config, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if not path.exists():
        return {}
    return {row["id"]: row for row in base.load_jsonl(str(path)) if row["status"] != "judge_error"}


def physical_tables(sql: str, as_of: str | None) -> set[str]:
    tree = parse_query(sql, as_of)
    return {
        source.name for scope in traverse_scope(tree)
        for _, source in scope.selected_sources.values() if isinstance(source, exp.Table)
    }


def schema_context(names: set[str], tables: dict[str, str]) -> list[str]:
    schemas = [tables[name] for name in sorted(names) if name in tables]
    unknown = sorted(names - tables.keys())
    return ["Database dialect: PostgreSQL. OMOP CDM 5.3.",
            *schemas, *([f"Tables without DDL: {', '.join(unknown)}"] if unknown else [])]


async def score(row, metric, tables: dict[str, str], slots: asyncio.Semaphore) -> dict:
    key, gold, predicted, as_of, metadata = row
    item = {"id": key, **metadata}
    try:
        gold_tables = physical_tables(gold or "", as_of)
    except (SqlglotError, ValueError) as error:
        return {**item, "status": "gold_parse_error", "score": None, "reason": str(error)}
    if predicted is None:
        return {**item, "status": "missing_response", "score": 0}
    try:
        predicted_tables = physical_tables(predicted, as_of)
    except (SqlglotError, ValueError) as error:
        return {**item, "status": "prediction_parse_error", "score": 0, "reason": str(error)}

    try:
        async with slots:
            result = await metric.ascore(
                response=pin_date(predicted, as_of),
                reference=pin_date(gold, as_of),
                reference_contexts=schema_context(gold_tables | predicted_tables, tables),
            )
        if result.value not in (0, 1):
            raise ValueError("판정값이 0 또는 1이 아닙니다.")
        return {**item, "status": "equivalent" if result.value else "different",
                "score": int(result.value), "reason": result.reason}
    except (InstructorError, OpenAIError, RuntimeError, ValueError) as error:
        # 오류 응답에는 인증 정보나 요청 내용이 포함될 수 있어 유형과 HTTP 상태만 남긴다.
        attempts = getattr(error, "failed_attempts", None)
        cause = attempts[-1].exception if attempts else error
        return {**item, "status": "judge_error", "score": None,
                "error_type": type(cause).__name__, "http_status": getattr(cause, "status_code", None)}


async def run(args: argparse.Namespace) -> bool:
    from importlib.metadata import version

    os.environ["RAGAS_DO_NOT_TRACK"] = "true"
    from ragas.llms.base import llm_factory
    from ragas.metrics.collections import SQLSemanticEquivalence

    rows = list(input_rows(args))[:args.limit]
    ddl = DDL.read_text(encoding="utf-8")
    tables = {
        stmt.this.this.name: stmt.sql(dialect="postgres")
        for stmt in sqlglot.parse(ddl, read="postgres")
        if isinstance(stmt, exp.Create) and isinstance(stmt.this, exp.Schema)
    }
    config = {
        "ragas": version("ragas"), "judge_base_url": args.judge_base_url,
        "judge_model": args.judge_model, "temperature": 0,
        "schema_context": "referenced_tables_v2", "disable_thinking": args.disable_thinking,
        "max_tokens": args.max_tokens,
        "input_sha256": hashlib.sha256(json.dumps([rows, ddl], ensure_ascii=False).encode()).hexdigest(),
    }
    args.output_dir.mkdir(parents=True, exist_ok=True)
    path = args.output_dir / "ragas_sql_items.jsonl"
    items = cached_scores(path, args.output_dir / "ragas_sql_config.json", config)
    pending = [row for row in rows if row[0] not in items]
    slots = asyncio.Semaphore(args.workers)

    async with AsyncOpenAI(base_url=args.judge_base_url, api_key=os.getenv("RAGAS_JUDGE_API_KEY") or "unused",
                           timeout=args.timeout) as client:
        extra = {"extra_body": {"chat_template_kwargs": {"enable_thinking": False}}} if args.disable_thinking else {}
        llm = llm_factory(args.judge_model, client=client, temperature=0, max_tokens=args.max_tokens, **extra)
        metric = SQLSemanticEquivalence(llm=llm)
        with path.open("a", encoding="utf-8") as stream:
            tasks = [score(row, metric, tables, slots) for row in pending]
            for index, task in enumerate(asyncio.as_completed(tasks), 1):
                item = await task
                items[item["id"]] = item
                stream.write(json.dumps(item, ensure_ascii=False) + "\n")
                stream.flush()
                print(f"[{index}/{len(pending)}] {item['id']} {item['status']}", flush=True)

    items = [items[row[0]] for row in rows]
    compact = path.with_suffix(".tmp")
    compact.write_text("".join(json.dumps(item, ensure_ascii=False) + "\n" for item in items),
                       encoding="utf-8")
    compact.replace(path)
    counts = Counter(item["status"] for item in items)
    scored = [item["score"] for item in items if item["score"] is not None]
    summary = {
        **config, "n": len(rows), "n_scored": len(scored), "status_counts": counts,
        "equivalence_rate": sum(scored) / len(scored) if scored and not counts["judge_error"] else None,
    }
    summary_path = args.output_dir / "ragas_sql_summary.json"
    summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"문항 {len(rows)}건, 상태 {dict(counts)} → {summary_path}")
    return not counts["judge_error"]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    add_input_arguments(parser)
    parser.add_argument("--judge-base-url", default=os.getenv("RAGAS_JUDGE_BASE_URL"))
    parser.add_argument("--judge-model", default=os.getenv("RAGAS_JUDGE_MODEL"))
    parser.add_argument("--limit", type=int, help="처음 N건만 시험 채점")
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--timeout", type=float, default=120)
    parser.add_argument("--max-tokens", type=int, default=1024)
    parser.add_argument("--disable-thinking", action="store_true", help="지원하는 채팅 템플릿에서 thinking 끄기")
    args = parser.parse_args()
    validate_input_arguments(parser, args)
    if not args.judge_base_url or not args.judge_model:
        parser.error("판정 모델의 API 주소와 모델명을 지정하세요.")
    if min(args.workers, args.timeout, args.max_tokens) <= 0 or (args.limit is not None and args.limit < 1):
        parser.error("workers, timeout, max-tokens, limit은 양수여야 합니다.")
    try:
        complete = asyncio.run(run(args))
    except (OSError, ValueError, KeyError, ImportError) as error:
        parser.exit(2, f"[오류] {error}\n")
    if not complete:
        parser.exit(1, "[오류] 판정 서버 오류가 발생한 문항은 같은 실행 설정으로 재시도할 수 있습니다.\n")


if __name__ == "__main__":
    main()
