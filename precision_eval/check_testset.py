"""새 테스트셋을 평가에 쓰기 전에 점검한다 (모델 서버는 쓰지 않음, 샌드박스 DB만 씀).

점검 항목
  1. 형식: 필수 필드(id, text, input, query), id 중복, 프롬프트 조립 가능 여부
  2. 재료 기준일: 문항마다 "기준일: DATE '...'"이 같은지
     (정답의 CURRENT_DATE는 기준일로 바꿔 실행한다. 채점도 같은 방식이라 DB 날짜와 달라도 된다)
  3. 정답 SQL 실행: 실패(error) / 결과 0행(empty) / 실행 시간 → 30초 넘는 문항은 slow_ids.json에 기록
     (채점할 때 이 문항만 120초까지 기다린다)
     ※ 샌드박스 person.year_of_birth는 전부 0이라 나이 조건 문항은 0행이 나오기 쉽다
  4. 학습·검증 데이터와 겹침: 자연어 질의 또는 정답 SQL이 (정규화 후) 같은 문항

결과: results/<테스트셋 이름>/testset_check.json, testset_check.csv, slow_ids.json

    python3 precision_eval/check_testset.py test_set/<new>.jsonl
    python3 precision_eval/check_testset.py test_set/<new>.jsonl --skip-gold   # 형식·겹침만
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import time
from collections import Counter

import psycopg

from common import AS_OF_RE, REQUIRED_FIELDS, ROOT, ad, base, case_as_of, load_testset, norm_sql, pin_date, testset_dir

DEFAULT_TRAIN = [ROOT / "test_set/proposed_input_train.jsonl", ROOT / "test_set/proposed_input_val.jsonl"]


def norm_text(t: str) -> str:
    return " ".join((t or "").split()).lower()


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("testset")
    p.add_argument("--train", nargs="*", default=[str(x) for x in DEFAULT_TRAIN],
                   help="겹침을 볼 학습·검증 jsonl (text/query 필드)")
    p.add_argument("--skip-gold", action="store_true", help="정답 SQL 실행을 건너뜀")
    p.add_argument("--gold-timeout", type=int, default=120, help="정답 SQL 실행 제한(초)")
    p.add_argument("--slow-sec", type=float, default=30, help="이 시간보다 오래 걸리면 slow_ids에 넣음")
    args = p.parse_args()

    cases = load_testset(args.testset)
    out = testset_dir(args.testset)
    out.mkdir(parents=True, exist_ok=True)
    problems: list[str] = []

    # 1. 형식
    ids = Counter(c["id"] for c in cases)
    dup = [i for i, n in ids.items() if n > 1]
    if dup:
        problems.append(f"id 중복 {len(dup)}개: {dup[:10]}")
    for c in cases:
        miss = [f for f in REQUIRED_FIELDS if not str(c.get(f) or "").strip()]
        if miss:
            problems.append(f"id={c['id']} 필드 없음: {miss}")
        try:
            ad.build_prompt(c)
        except KeyError as exc:
            problems.append(f"id={c['id']} 프롬프트 조립 실패: {exc}")
    optional = Counter(k for c in cases for k in c if k not in REQUIRED_FIELDS)

    # 2. 기준일
    as_of = Counter((m.group(1) if (m := AS_OF_RE.search(c.get("input") or "")) else "(없음)") for c in cases)
    if len(as_of) > 1:
        problems.append(f"재료 기준일이 문항마다 다름: {dict(as_of)}")

    # 4. 학습 데이터 겹침
    train_text, train_sql = {}, {}
    for path in args.train:
        if not os.path.exists(path):
            continue
        for t in base.load_jsonl(path):
            train_text.setdefault(norm_text(t.get("text")), f"{os.path.basename(path)}:{t.get('id')}")
            train_sql.setdefault(norm_sql(t.get("query")), f"{os.path.basename(path)}:{t.get('id')}")

    items = []
    for c in cases:
        items.append({
            "id": c["id"],
            "overlap_text": train_text.get(norm_text(c.get("text")), ""),
            "overlap_sql": train_sql.get(norm_sql(c.get("query")), ""),
        })

    # 3. 정답 SQL 실행
    db_date = None
    if not args.skip_gold:
        conn = base.get_sandbox_connection()
        if conn is None:
            raise SystemExit("[오류] 샌드박스 DB에 연결할 수 없습니다 (.env의 SANDBOX_DB_* 확인).")
        db_date = str(conn.execute("select current_date").fetchone()[0])
        conn.execute(f"SET statement_timeout = {args.gold_timeout * 1000}")
        for i, (c, it) in enumerate(zip(cases, items), 1):
            t0 = time.perf_counter()
            try:
                rows = base._run_rows(conn, pin_date(c["query"], case_as_of(c)))
                it.update(gold_status="ok" if rows else "empty", gold_rows=len(rows))
            except psycopg.Error as exc:
                it.update(gold_status="error", gold_rows=None, gold_error=str(exc).strip()[:300])
            it["gold_sec"] = round(time.perf_counter() - t0, 2)
            print(f"[{i}/{len(cases)}] {c['id']} {it['gold_status']} rows={it['gold_rows']} {it['gold_sec']}s")
        conn.close()

    slow = [it["id"] for it in items if it.get("gold_sec", 0) > args.slow_sec]
    status = Counter(it.get("gold_status", "skip") for it in items)
    summary = {
        "testset": str(args.testset), "n": len(cases), "db_current_date": db_date,
        "재료 기준일": dict(as_of), "선택 필드(문항 수)": dict(optional),
        "정답 실행": dict(status), f"정답 {args.slow_sec:g}초 초과": slow,
        "학습셋과 질의 겹침": sum(bool(it["overlap_text"]) for it in items),
        "학습셋과 정답 SQL 겹침": sum(bool(it["overlap_sql"]) for it in items),
        "문제": problems,
    }
    for key in ("difficulty", "query_type"):
        if optional.get(key):
            summary[f"{key} 분포"] = dict(Counter(c.get(key) for c in cases))

    (out / "testset_check.json").write_text(
        json.dumps({"summary": summary, "items": items}, ensure_ascii=False, indent=2), encoding="utf-8")
    if not args.skip_gold:
        (out / "slow_ids.json").write_text(json.dumps(slow), encoding="utf-8")
    fields = sorted({k for it in items for k in it}, key=lambda k: (k != "id", k))
    with open(out / "testset_check.csv", "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        w.writerows(items)
    print(json.dumps(summary, ensure_ascii=False, indent=1))
    print(f"\n→ {out}")


if __name__ == "__main__":
    main()
