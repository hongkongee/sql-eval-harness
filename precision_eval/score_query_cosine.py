"""정규화한 PostgreSQL SQL의 토큰 빈도로 문항별 코사인 유사도를 계산한다.

토큰 하나와 인접한 토큰 두 개의 빈도를 같은 벡터에 담는다.
정답 SQL을 파싱할 수 없는 문항은 평균에서 제외하고, 모델 SQL 파싱 실패와
응답 누락은 0점으로 집계한다. 전체 점수는 문항별 점수의 산술평균이다.
"""
from __future__ import annotations

import argparse
from collections import Counter
import json
import math

import sqlglot
from sqlglot.errors import SqlglotError

from common import base
from score_cm import (
    DDL,
    add_input_arguments,
    input_rows,
    normalize_query,
    validate_input_arguments,
)


def token_counts(sql: str, schema: dict, as_of: str | None) -> Counter:
    tree = normalize_query(sql, schema, as_of)
    normalized = tree.sql(dialect="postgres", comments=False)
    tokens = [(token.token_type.name, token.text)
              for token in sqlglot.tokenize(normalized, read="postgres")]
    counts = Counter((token,) for token in tokens)
    counts.update(zip(tokens, tokens[1:]))
    return counts


def cosine(gold: Counter, predicted: Counter) -> float:
    dot = sum(count * predicted[feature] for feature, count in gold.items())
    norm_product = math.sqrt(sum(n * n for n in gold.values()) *
                             sum(n * n for n in predicted.values()))
    return dot / norm_product if norm_product else 0.0


def score_row(row, schema: dict) -> dict:
    key, gold_sql, predicted_sql, as_of, metadata = row
    item = {"id": key, **metadata}
    try:
        gold = token_counts(gold_sql or "", schema, as_of)
    except (SqlglotError, ValueError) as error:
        return {**item, "status": "gold_parse_error", "similarity": None, "error": str(error)}
    if predicted_sql is None:
        return {**item, "status": "missing_response", "similarity": 0.0}
    try:
        predicted = token_counts(predicted_sql, schema, as_of)
    except (SqlglotError, ValueError) as error:
        return {**item, "status": "prediction_parse_error", "similarity": 0.0, "error": str(error)}
    return {**item, "status": "ok", "similarity": cosine(gold, predicted)}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    add_input_arguments(parser)
    args = parser.parse_args()
    validate_input_arguments(parser, args)
    try:
        schema = base.load_schema(str(DDL))
        items = [score_row(row, schema) for row in input_rows(args)]
    except (OSError, ValueError, KeyError) as error:
        parser.exit(2, f"[오류] {error}\n")

    scored = [item["similarity"] for item in items if item["similarity"] is not None]
    summary = {
        "n": len(items),
        "n_scored": len(scored),
        "mean_similarity": math.fsum(scored) / len(scored) if scored else None,
        "features": ["token_unigram", "token_bigram"],
        "status_counts": Counter(item["status"] for item in items),
    }
    args.output_dir.mkdir(parents=True, exist_ok=True)
    with (args.output_dir / "query_cosine_items.jsonl").open("w", encoding="utf-8") as stream:
        for item in items:
            stream.write(json.dumps(item, ensure_ascii=False) + "\n")
    summary_path = args.output_dir / "query_cosine_summary.json"
    summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"문항 {len(items)}건, 평균 코사인 유사도 {summary['mean_similarity']} → {summary_path}")


if __name__ == "__main__":
    main()
