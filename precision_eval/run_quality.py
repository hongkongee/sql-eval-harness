"""정밀도 비교 — 품질 생성(generate)과 채점(score). 조건(--cond)·회차(--run)마다 따로 저장한다.

생성: 순차(동시 요청 1), temperature 0, max_tokens 4096, 학습 때 쓴 system prompt + [질의]+[재료].
      서버 주소·모델 이름은 LLM_API_URL, LLM_MODEL_NAME (환경변수 또는 .env).
      /v1/models의 모델 경로(root)를 server_info.json에 남기고, 이어서 실행할 때 서버가 바뀌었으면 멈춘다.
      실패한 문항은 저장하지 않으므로 다시 실행하면 남은 문항만 이어서 보낸다.
채점: 문법(sqlglot) / EXPLAIN / EM / EX (scripts/eval_api_model.py 함수 그대로),
      재료에 "개념 후보"와 anchor_concept_ids가 있으면 concept 선택도 채점 (run_final_eval.py 함수 그대로).
      check_testset.py를 먼저 돌렸으면 정답 실행 결과(빈 결과·실패)와 느린 문항 목록을 가져다 쓴다.

날짜: 채점할 때 정답·모델 SQL의 CURRENT_DATE를 재료 기준일(DATE '...')로 바꿔 실행한다(CSV에는 원문을 남김).
      기준일 당일에 채점한 것과 같아서, bf16과 fp8을 다른 날 채점해도 기준이 같다.
길이: 입력 + max_tokens가 서버 max_model_len을 넘어 거절되면 그 문항만 max_tokens를 남는 만큼으로 줄여 다시 보낸다.

    LLM_API_URL=http://<bf16 서버>/v1/chat/completions LLM_MODEL_NAME=<이름> \\
        python3 precision_eval/run_quality.py generate --testset test_set/<new>.jsonl --cond bf16 --run 1
    python3 precision_eval/run_quality.py score --testset test_set/<new>.jsonl --cond bf16 --run 1
    python3 precision_eval/run_quality.py score --testset test_set/<new>.jsonl --cond bf16 --all   # 회차 전부
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import statistics
import time
from collections import Counter
from pathlib import Path

import requests

from common import (CONTEXT_ERR, CURRENT_DATE_RE, api_url, base, case_as_of, check_same_prompt, check_same_server,
                    fit_max_tokens, set_system_prompt_file, system_prompt,
                    load_gold_check, load_slow_ids, load_testset, messages, model_name, pin_date, server_info,
                    testset_dir)
import run_final_eval as fe  # noqa: E402  (common이 sys.path에 adapter_prompt_eval을 넣음)

GROUP_KEYS = ("difficulty", "query_type")


def run_dir(testset: str, cond: str, run: int) -> Path:
    return testset_dir(testset) / "quality" / cond / f"run{run}"


# ── 생성 ───────────────────────────────────────────────────

def generate(args) -> None:
    out = run_dir(args.testset, args.cond, args.run)
    out.mkdir(parents=True, exist_ok=True)
    url, model = api_url(), model_name()
    info = server_info(url, model)
    if "error" in info or info.get("root") is None:
        raise SystemExit(f"[오류] 서버에서 모델 {model!r}을 찾지 못했습니다: {info}")
    check_same_server(out / "server_info.json", info)
    check_same_prompt(out)

    path = out / "responses.jsonl"
    done = {json.loads(l)["id"] for l in open(path, encoding="utf-8")} if path.exists() else set()
    cases = [c for c in load_testset(args.testset, args.limit) if c["id"] not in done]
    print(f"[{args.cond}/run{args.run}] {url} / {model} / root={info.get('root')}")
    print(f"system prompt: {args.system_prompt_file or '학습 때 문구'} ({len(system_prompt())}자)")
    print(f"max_tokens {args.max_tokens} / 남은 {len(cases)}건 (완료 {len(done)}건)")
    with open(path, "a", encoding="utf-8") as f:
        for i, c in enumerate(cases, 1):
            body = {"model": model, "temperature": 0, "max_tokens": args.max_tokens, "messages": messages(c)}
            rec, error = {"id": c["id"]}, None
            for attempt in range(1, 5):
                start = time.perf_counter()
                try:
                    r = requests.post(url, json=body, timeout=args.timeout)
                    elapsed = time.perf_counter() - start
                    if r.ok:
                        d = r.json()
                        rec.update(content=d["choices"][0]["message"]["content"], elapsed=round(elapsed, 4),
                                   finish_reason=d["choices"][0]["finish_reason"],
                                   prompt_tokens=d["usage"]["prompt_tokens"],
                                   completion_tokens=d["usage"]["completion_tokens"], attempts=attempt,
                                   max_tokens=body["max_tokens"])
                        error = None
                        break
                    error = f"{r.status_code}: {r.text[:300]}"
                    if r.status_code == 400 and CONTEXT_ERR in r.text:
                        body["max_tokens"] = fit_max_tokens(url, model, body["messages"], args.max_tokens)
                        print(f"  {c['id']} 입력이 길어 max_tokens {args.max_tokens} → {body['max_tokens']}로 줄여 다시 보냄")
                        continue
                except requests.RequestException as exc:
                    error = str(exc)
                time.sleep(5)
            if error:
                print(f"[{i}/{len(cases)}] {c['id']} API 실패: {error}")
                continue
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            f.flush()
            print(f"[{i}/{len(cases)}] {c['id']} {rec['elapsed']:.2f}s {rec['completion_tokens']}tok {rec['finish_reason']}")


# ── 채점 ───────────────────────────────────────────────────

def _rate(rows: list[dict], key: str, ok: str = "pass") -> dict:
    n = sum(r[key] == ok for r in rows)
    return {"n": n, "total": len(rows), "rate": round(n / len(rows), 4) if rows else None}


def subset(rows: list[dict]) -> dict:
    concept = [r for r in rows if r["concept 판정"] not in ("N/A", "")]
    return {
        "n": len(rows), "syntax(sqlglot)": _rate(rows, "문법 결과"), "syntax(EXPLAIN)": _rate(rows, "실행검증 결과"),
        "EM": _rate(rows, "EM 결과"), "EX": _rate(rows, "EX 결과"),
        "concept": _rate(concept, "concept 판정") if concept else None,
    }


def score_one(args, run: int, cases: list[dict], gold_check: dict, slow: set[str]) -> None:
    out = run_dir(args.testset, args.cond, run)
    resp_path = out / "responses.jsonl"
    if not resp_path.exists():
        print(f"[건너뜀] {resp_path} 없음")
        return
    resp = {r["id"]: r for r in base.load_jsonl(str(resp_path))}
    missing = [c["id"] for c in cases if c["id"] not in resp]
    if missing:
        print(f"[경고] {args.cond}/run{run}: 응답 없는 문항 {len(missing)}건 {missing[:10]}")

    pool = base.SandboxConnectionPool()
    conn = pool.get()
    if conn is None:
        raise SystemExit("[오류] 샌드박스 DB에 연결할 수 없습니다 (.env의 SANDBOX_DB_* 확인).")
    db_date = str(conn.execute("select current_date").fetchone()[0])
    as_of = Counter(case_as_of(c) for c in cases)
    if None in as_of and CURRENT_DATE_RE.search(" ".join(c["query"] for c in cases if not case_as_of(c))):
        if not args.allow_date_mismatch:
            raise SystemExit(f"[오류] 기준일이 없는 문항의 정답이 CURRENT_DATE를 씁니다 (DB 날짜 {db_date}로 채점됨). "
                             "괜찮으면 --allow-date-mismatch")
    default_ms = int(os.environ.get("SANDBOX_DB_TIMEOUT", "30000"))

    rows = []
    for i, c in enumerate(cases, 1):
        if c["id"] not in resp:
            continue
        r, gold = resp[c["id"]], c["query"]
        sql, is_sql = base.extract_sql(r["content"])
        day = case_as_of(c)
        run_sql, run_gold = pin_date(sql, day), pin_date(gold, day)  # 실행용: CURRENT_DATE → 기준일
        syn_ok, syn_err = base.check_syntax(sql) if is_sql else (False, "SQL이 아닌 응답")
        sb, sb_err = base.check_sandbox_validity(pool.get(), run_sql) if is_sql else ("fail", "SQL이 아닌 응답")
        pool.get().execute(f"SET statement_timeout = {120000 if c['id'] in slow else default_ms}")
        ex, ex_note = base.check_ex(pool.get(), run_sql, run_gold) if is_sql else ("fail", "SQL이 아닌 응답")
        crow = {"concept 판정": ""}
        material = fe.parse_material(c.get("input") or "")
        if material["surfaces"] and "anchor_concept_ids" in c:
            crow, _ = fe.concept_record(sql, gold, c["anchor_concept_ids"], material)
            crow = {k: ("|".join(map(str, v)) if isinstance(v, list) else v) for k, v in crow.items()}
        g = gold_check.get(c["id"], {})
        rows.append({
            "id": c["id"], **{k: c.get(k, "") for k in GROUP_KEYS},
            "정답 실행": g.get("gold_status", ""), "학습셋 겹침": "Y" if g.get("overlap_text") or g.get("overlap_sql") else "",
            "자연어 질의": c["text"], "모델 SQL": sql, "정답 SQL": gold,
            "문법 결과": "pass" if syn_ok else "fail", "문법 에러": "" if syn_ok else syn_err,
            "실행검증 결과": sb, "실행검증 에러": sb_err,
            "EM 결과": base.check_em(sql, gold), "EX 결과": ex, "EX 참고": ex_note,
            "응답시간(초)": round(r["elapsed"], 3), "출력 토큰": r["completion_tokens"],
            "입력 토큰": r["prompt_tokens"], "종료": r["finish_reason"], "max_tokens": r.get("max_tokens", ""),
            "모델이 CURRENT_DATE 씀": "Y" if CURRENT_DATE_RE.search(sql) else "", **crow,
        })
        print(f"[{args.cond}/run{run} {i}/{len(cases)}] {c['id']} 문법={rows[-1]['문법 결과']} 실행={sb} "
              f"EM={rows[-1]['EM 결과']} EX={ex} concept={crow['concept 판정'] or '-'}")
    pool.close_all()
    if not rows:
        return

    with open(out / "items.csv", "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)

    judged = [r for r in rows if r["EX 결과"] != "ERROR" and r["정답 실행"] != "empty"]
    lat = sorted(r["응답시간(초)"] for r in rows)
    summary = {
        "cond": args.cond, "run": run, "server": json.loads((out / "server_info.json").read_text(encoding="utf-8")),
        "system_prompt": (out / "system_prompt_source.txt").read_text(encoding="utf-8")
        if (out / "system_prompt_source.txt").exists() else "",
        "db_current_date": db_date, "재료 기준일(채점 시 CURRENT_DATE 대체)": {str(k): v for k, v in as_of.items()},
        "응답 없음": len(missing),
        "전체": subset(rows),
        "EX 판단용(정답 SQL이 0행이거나 실행 오류인 문항 제외)": subset(judged),
        "학습셋 겹침 제외": subset([r for r in rows if not r["학습셋 겹침"]]),
        **{f"{k}:{v}": subset([r for r in rows if r[k] == v])
           for k in GROUP_KEYS for v in sorted({r[k] for r in rows if r[k]})},
        "응답시간(초, 순차)": {"평균": round(statistics.mean(lat), 3), "중앙값": round(statistics.median(lat), 3),
                         "p95": lat[min(len(lat) - 1, int(len(lat) * 0.95))], "최대": lat[-1]},
        "출력 토큰 평균": round(statistics.mean(r["출력 토큰"] for r in rows), 1),
        "종료 사유": dict(Counter(r["종료"] for r in rows)),
        "max_tokens를 줄인 문항": [r["id"] for r in rows if r["max_tokens"] not in ("", args.max_tokens)],
        "모델이 CURRENT_DATE 쓴 문항 수": sum(bool(r["모델이 CURRENT_DATE 씀"]) for r in rows),
        "EX ERROR(정답 실행 실패)": [r["id"] for r in rows if r["EX 결과"] == "ERROR"],
        "모델 SQL 시간 초과": [r["id"] for r in rows if "statement timeout" in r["EX 참고"]],
    }
    (out / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    t = summary["전체"]
    print(f"→ {out}  EX {t['EX']['rate']}  EM {t['EM']['rate']}  EXPLAIN {t['syntax(EXPLAIN)']['rate']}")


def score(args) -> None:
    cases = load_testset(args.testset, args.limit)
    gold_check, slow = load_gold_check(args.testset), load_slow_ids(args.testset)
    if not gold_check:
        print("[참고] check_testset.py 결과가 없어 빈 결과 문항을 구분하지 않고, 느린 문항도 30초에서 끊습니다.")
    if args.all:
        base_dir = testset_dir(args.testset) / "quality" / args.cond
        runs = sorted(int(p.name[3:]) for p in base_dir.glob("run*") if p.name[3:].isdigit())
    else:
        runs = [args.run]
    for run in runs:
        score_one(args, run, cases, gold_check, slow)


def main() -> None:
    import sys
    sys.stdout.reconfigure(line_buffering=True)
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("cmd", choices=["generate", "score"])
    p.add_argument("--testset", required=True)
    p.add_argument("--cond", required=True, help="조건 이름 (예: bf16, fp8, fp8kv)")
    p.add_argument("--run", type=int, default=1, help="회차 번호")
    p.add_argument("--all", action="store_true", help="score: 이 조건의 모든 회차 채점")
    p.add_argument("--limit", type=int, default=None)
    p.add_argument("--max-tokens", type=int, default=4096)
    p.add_argument("--timeout", type=float, default=300)
    p.add_argument("--system-prompt-file", default=None,
                   help="시스템 프롬프트 파일 (기본: results/adapter_eval/prompts/adapter_eval_train_system_prompt.txt)")
    p.add_argument("--allow-date-mismatch", action="store_true", help="기준일 없는 문항이 CURRENT_DATE를 써도 진행")
    args = p.parse_args()
    set_system_prompt_file(args.system_prompt_file)
    (generate if args.cmd == "generate" else score)(args)


if __name__ == "__main__":
    main()
