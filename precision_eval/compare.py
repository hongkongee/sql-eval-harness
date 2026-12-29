"""정밀도 비교 — 조건별 채점 결과(items.csv)와 성능 결과(bench summary.json)를 모아 비교 보고서를 만든다.

  1. 한눈에 보기: 조건별 EX/EM/EXPLAIN/concept (회차 평균과 범위), 출력 길이, 잘림
  2. 잡음 바닥: 같은 조건 회차끼리 SQL·EX가 갈리는 비율 → 기준과 비교 대상 사이 갈림이 이보다 커야 정밀도 탓
  3. 짝 비교: 문항마다 회차 다수결 EX로 2×2 표(둘 다 맞음 / 기준만 / 비교만 / 둘 다 틀림), McNemar 정확검정,
     EX 차이(문항별 회차 평균 EX의 차이)의 부트스트랩 95% 신뢰구간
  4. 난이도·질의유형별 EX
  5. 갈린 문항 목록 (compare_items.csv에 전체)
  6. 성능: 동시성별 TTFT / TPOT / E2E / 처리량, KV cache 최대 사용률
  7. 서버 측정: 결과 폴더에 server_metrics.md(VRAM·GPU 사용률 등 서버 로그 값)가 있으면 그대로 붙임

    python3 precision_eval/compare.py --testset test_set/<new>.jsonl --base bf16 --targets fp8 [fp8kv]
결과: results/<테스트셋 이름>/compare/compare.md, compare_items.csv
"""
from __future__ import annotations

import argparse
import csv
import itertools
import json
import math
import random
import statistics
from pathlib import Path

from collections import Counter

from common import case_as_of, load_slow_ids, load_testset, norm_sql, testset_dir

GROUP_KEYS = ("difficulty", "query_type")


def load_runs(root: Path, cond: str) -> list[dict[str, dict]]:
    runs = []
    for d in sorted((root / "quality" / cond).glob("run*"), key=lambda p: int(p.name[3:]) if p.name[3:].isdigit() else 0):
        f = d / "items.csv"
        if f.exists():
            with open(f, encoding="utf-8-sig") as fh:
                runs.append({r["id"]: r for r in csv.DictReader(fh)})
    if not runs:
        raise SystemExit(f"[오류] {root / 'quality' / cond}에 채점된 회차(items.csv)가 없습니다.")
    return runs


def is_pass(r: dict, key: str = "EX 결과") -> int:
    return int(r[key] == "pass")


def judged(r: dict) -> bool:
    return r["EX 결과"] != "ERROR" and r.get("정답 실행") != "empty"


def pct(x: float | None, digits: int = 1) -> str:
    return "-" if x is None else f"{x * 100:.{digits}f}%"


def rate_over_runs(runs: list[dict], ids: list[str], key: str, filt=None) -> list[float]:
    """회차마다의 비율 목록"""
    out = []
    for run in runs:
        rows = [run[i] for i in ids if i in run and (filt is None or filt(run[i]))]
        if key == "concept 판정":
            rows = [r for r in rows if r.get(key) in ("pass", "fail")]
        out.append(sum(is_pass(r, key) for r in rows) / len(rows) if rows else None)
    return out


def fmt_runs(vals: list[float | None]) -> str:
    vals = [v for v in vals if v is not None]
    if not vals:
        return "-"
    if len(vals) == 1:
        return pct(vals[0])
    return f"{pct(statistics.mean(vals))} ({pct(min(vals))}~{pct(max(vals))})"


def disagreement(a: dict, b: dict, ids: list[str]) -> tuple[float, float]:
    """두 회차 사이: (정규화한 SQL이 다른 비율, EX 판정이 다른 비율)"""
    common = [i for i in ids if i in a and i in b]
    sql = sum(norm_sql(a[i]["모델 SQL"]) != norm_sql(b[i]["모델 SQL"]) for i in common)
    ex = sum(is_pass(a[i]) != is_pass(b[i]) for i in common)
    return sql / len(common), ex / len(common)


def mcnemar_exact(b: int, c: int) -> float:
    n = b + c
    if n == 0:
        return 1.0
    k = min(b, c)
    return min(1.0, 2 * sum(math.comb(n, i) for i in range(k + 1)) / 2 ** n)


def bootstrap_ci(diffs: list[float], n_boot: int = 10000, seed: int = 0) -> tuple[float, float]:
    rng = random.Random(seed)
    n = len(diffs)
    means = sorted(sum(diffs[rng.randrange(n)] for _ in range(n)) / n for _ in range(n_boot))
    return means[int(0.025 * n_boot)], means[int(0.975 * n_boot) - 1]


def item_rate(runs: list[dict], i: str) -> float:
    vals = [is_pass(r[i]) for r in runs if i in r]
    return sum(vals) / len(vals)


def paired(base_runs, tgt_runs, ids) -> dict:
    ids = [i for i in ids if all(i in r for r in base_runs) and all(i in r for r in tgt_runs)]
    pb = {i: item_rate(base_runs, i) for i in ids}
    pt = {i: item_rate(tgt_runs, i) for i in ids}
    vb = {i: pb[i] >= 0.5 for i in ids}
    vt = {i: pt[i] >= 0.5 for i in ids}
    both = sum(vb[i] and vt[i] for i in ids)
    only_b = sum(vb[i] and not vt[i] for i in ids)
    only_t = sum(vt[i] and not vb[i] for i in ids)
    none = len(ids) - both - only_b - only_t
    diffs = [pt[i] - pb[i] for i in ids]
    lo, hi = bootstrap_ci(diffs) if ids else (0.0, 0.0)
    return {"n": len(ids), "both": both, "only_base": only_b, "only_target": only_t, "neither": none,
            "mcnemar_p": mcnemar_exact(only_b, only_t), "diff": statistics.mean(diffs) if ids else 0.0,
            "ci": (lo, hi), "pb": pb, "pt": pt}


def bench_summary(root: Path, cond: str) -> dict | None:
    f = root / "bench" / cond / "summary.json"
    return json.loads(f.read_text(encoding="utf-8")) if f.exists() else None


def ratio(a, b) -> str:
    return f"{b / a:.2f}배" if a and b else "-"


def conditions_section(args, root: Path, conds, runs, ids, first) -> list[str]:
    """보고서 맨 앞: 테스트 조건 요약과 지표 설명 (결과 폴더의 기록에서 자동으로 채움)"""
    cases = {c["id"]: c for c in load_testset(args.testset)}
    days = Counter(case_as_of(cases[i]) for i in ids if i in cases)
    n_judged = sum(judged(first[i]) for i in ids)
    n_empty = sum(first[i].get("정답 실행") == "empty" for i in ids)
    diff = Counter(first[i].get("difficulty") for i in ids if first[i].get("difficulty"))
    slow = load_slow_ids(args.testset)
    run_dir = root / "quality" / args.base / "run1"
    sp_src = (run_dir / "system_prompt_source.txt")
    sp_txt = (run_dir / "system_prompt.txt")
    sp = (f"`{Path(sp_src.read_text(encoding='utf-8').strip()).name}` ({len(sp_txt.read_text(encoding='utf-8'))}자)"
          if sp_src.exists() and sp_txt.exists() else "학습 때 문구 (기록 없음)")
    mt = Counter(r.get("max_tokens", "") for c in conds for run in runs[c] for r in run.values())
    mt_main = mt.most_common(1)[0][0] if mt else "-"
    capped = sorted({i for c in conds for run in runs[c] for i, r in run.items()
                     if r.get("max_tokens") not in ("", mt_main)})
    n_runs = ", ".join(f"{c} {len(runs[c])}회" for c in conds)

    L = ["## 테스트 조건 요약", "",
         "| 구분 | 내용 |", "|---|---|",
         f"| 비교 | {' vs '.join(conds)} — 같은 병합 모델, 가중치 정밀도만 다름 |",
         f"| 환경 | {args.env or '(--env로 지정 안 함)'} |",
         f"| 테스트셋 | `{Path(args.testset).name}` {len(ids)}문항"
         + (f" (난이도 {', '.join(f'{k} {v}' for k, v in sorted(diff.items()))})" if diff else "") + " |",
         f"| 재료 기준일 | {', '.join(str(d) for d in days)} — 정답·모델 SQL의 CURRENT_DATE를 이 날짜로 바꿔 채점 |",
         f"| 시스템 프롬프트 | {sp} |",
         "| 사용자 메시지 | `[질의]` + 테스트셋 `text`, `[재료]` + 테스트셋 `input` 전체 |",
         f"| 생성 설정 | temperature 0, max_tokens {mt_main}"
         + (f" (입력이 길어 줄인 문항: {', '.join(capped)})" if capped else "") + ", 한 번에 하나씩 순차 요청 |",
         f"| 회차 | {n_runs} |",
         f"| 채점 | 샌드박스 PostgreSQL. 모델 SQL 실행 제한 30초 (정답이 오래 걸리는 {len(slow)}문항은 120초), 초과하면 오답 |",
         f"| 판단용 문항 | {n_judged}문항 = 전체에서 **정답 SQL**이 0행({n_empty}문항)이거나 실행 오류인 문항을 뺀 것 |",
         "",
         "### 지표 설명", "",
         "| 지표 | 뜻 |", "|---|---|",
         "| EX | 모델 SQL과 정답 SQL을 샌드박스에서 실행한 결과가 같은지. 정답에 ORDER BY가 있으면 순서까지 비교. **주 지표** |",
         "| EX 판단용 | 위 판단용 문항만의 EX. 정답이 0행이면 모델이 0행만 내도 pass라서, 실제 정확도는 이 값으로 봄 |",
         "| EM | 공백·대소문자·끝 세미콜론만 정리하고 정답 SQL과 문자열이 같은지 (표현이 다르면 결과가 같아도 fail) |",
         "| EXPLAIN 통과 (문법 유효성) | 샌드박스에서 `EXPLAIN <모델 SQL>`이 성공하는지. 문법, 테이블·컬럼 존재, 타입·함수까지 확인하고 실행 결과는 보지 않음 |",
         "| concept 선택 | 재료의 개념 후보 중 모델이 SQL에 쓴 concept_id 집합이 정답과 정확히 같은지. 정답·모델 모두 concept_id를 안 쓰는 문항은 제외 |",
         "| 응답시간 | 요청을 보내고 응답 전체를 받을 때까지 (클라이언트 측정, 네트워크 포함) |",
         ""]
    return L


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--testset", required=True)
    p.add_argument("--base", default="bf16")
    p.add_argument("--targets", nargs="+", default=["fp8"])
    p.add_argument("--env", default="", help="보고서에 적을 실행 환경 (예: \"L40S 1장, vLLM 0.26.0\")")
    args = p.parse_args()

    root = testset_dir(args.testset)
    conds = [args.base] + args.targets
    runs = {c: load_runs(root, c) for c in conds}
    ids = sorted(set.intersection(*(set(r) for c in conds for r in runs[c])), key=lambda x: (len(x), x))
    first = runs[args.base][0]
    L: list[str] = [f"# 배포 정밀도 비교: {' vs '.join(conds)}", ""]
    L += conditions_section(args, root, conds, runs, ids, first)

    # 서버 정보
    L += ["### 조건별 서버 설정 (서버 /v1/models·/metrics에서 자동 기록)", "",
          "| 조건 | 회차 | 모델 경로(root) | vLLM | max_model_len | KV cache 토큰 | KV cache 메모리 | KV 정밀도 | prefix caching |",
          "|---|---|---|---|---|---|---|---|---|"]
    seen = set()
    for c in conds:
        info_f = root / "quality" / c / "run1" / "server_info.json"
        info = json.loads(info_f.read_text(encoding="utf-8")) if info_f.exists() else {}
        mem = info.get("kv_cache_memory_bytes")
        mem = f"{int(mem) / 2**30:.1f}GiB" if mem and mem.isdigit() else "-"
        cells = (info.get("max_model_len", "-"), info.get("kv_cache_size_tokens", "-"), mem,
                 info.get("kv_cache_dtype", "-"), info.get("kv_enable_prefix_caching", "-"))
        seen.add(cells)
        L.append(f"| {c} | {len(runs[c])} | `{info.get('root', '-')}` | {info.get('vllm_version', '-')} | " + " | ".join(map(str, cells)) + " |")
    if len(seen) > 1:
        L.append("\n> ⚠️ 조건마다 max_model_len 또는 KV cache 설정이 다릅니다. 정밀도 외의 차이가 섞였을 수 있습니다.")
    L.append("")

    # 1. 한눈에 보기
    L += ["## 1. 한눈에 보기 (회차 평균, 괄호는 회차 최저~최고)", "",
          "| 지표 | " + " | ".join(conds) + " |", "|---|" + "---|" * len(conds)]
    metric_rows = [
        ("EX", "EX 결과", None), ("EX 판단용 (정답 SQL이 0행이거나 실행 오류인 문항 제외)", "EX 결과", judged),
        ("EM", "EM 결과", None), ("EXPLAIN 통과", "실행검증 결과", None), ("concept 선택", "concept 판정", None),
    ]
    for label, key, filt in metric_rows:
        L.append(f"| {label} | " + " | ".join(fmt_runs(rate_over_runs(runs[c], ids, key, filt)) for c in conds) + " |")
    for label, fn, fmt in (
        ("출력 토큰 평균", lambda run: statistics.mean(int(run[i]["출력 토큰"]) for i in ids), "{:.1f}"),
        ("max_tokens 잘림(문항 수, 회차 평균)", lambda run: sum(run[i]["종료"] == "length" for i in ids), "{:g}"),
        ("순차 응답시간 평균(초)", lambda run: statistics.mean(float(run[i]["응답시간(초)"]) for i in ids), "{:.2f}"),
    ):
        L.append(f"| {label} | " + " | ".join(fmt.format(statistics.mean(fn(r) for r in runs[c])) for c in conds) + " |")
    L.append("")

    # 2. 잡음 바닥과 조건 간 갈림
    L += ["## 2. 답이 갈리는 비율: 같은 조건끼리(잡음 바닥) vs 기준과", "",
          "회차 쌍마다 정규화한 SQL이 다른 문항 비율과 EX 판정이 다른 문항 비율의 평균입니다. "
          "기준과의 갈림이 잡음 바닥보다 뚜렷이 커야 정밀도 때문이라고 볼 수 있습니다.", "",
          "| 비교 | 회차 쌍 | SQL 다름 | EX 판정 다름 |", "|---|---|---|---|"]
    for c in conds:
        pairs = list(itertools.combinations(runs[c], 2))
        if pairs:
            d = [disagreement(a, b, ids) for a, b in pairs]
            L.append(f"| {c} 회차끼리 | {len(pairs)} | {pct(statistics.mean(x[0] for x in d))} | {pct(statistics.mean(x[1] for x in d))} |")
        else:
            L.append(f"| {c} 회차끼리 | 0 | - (회차 1개) | - |")
    for t in args.targets:
        d = [disagreement(a, b, ids) for a in runs[args.base] for b in runs[t]]
        L.append(f"| **{args.base} vs {t}** | {len(d)} | **{pct(statistics.mean(x[0] for x in d))}** | **{pct(statistics.mean(x[1] for x in d))}** |")
    L += ["", "| 조건 | 회차마다 EX가 바뀐 문항 수 |", "|---|---|"]
    for c in conds:
        unstable = sum(0 < item_rate(runs[c], i) < 1 for i in ids)
        L.append(f"| {c} | {unstable} / {len(ids)} |")
    L.append("")

    # 3. 짝 비교
    items_out = {i: {"id": i, **{k: first[i].get(k, "") for k in GROUP_KEYS},
                     "자연어 질의": first[i]["자연어 질의"], f"{args.base} EX 비율": item_rate(runs[args.base], i)} for i in ids}
    flip_lines = []
    for t in args.targets:
        L += [f"## 3. 짝 비교: {args.base} vs {t}", "",
              "문항마다 회차 다수결(맞힌 회차 비율 0.5 이상이면 맞음)로 판정합니다. "
              "EX 차이는 문항별 '맞힌 회차 비율'의 차이를 평균한 값이고, 신뢰구간은 문항을 다시 뽑는 부트스트랩(1만 번)입니다. "
              "판단용은 **정답 SQL** 기준으로 거른 것이며, 모델 SQL이 문법 오류·실행 오류·시간 초과인 문항은 빼지 않고 오답으로 셉니다.", "",
              "| 범위 | 문항 | 둘 다 맞음 | 기준만 맞음 | 비교만 맞음 | 둘 다 틀림 | EX 차이(비교−기준) | 95% 신뢰구간 | McNemar p |",
              "|---|---|---|---|---|---|---|---|---|"]
        for label, sub in (("전체", ids), ("판단용 (정답 SQL 0행·실행 오류 제외)", [i for i in ids if judged(first[i])]),
                           ("학습셋 겹침 제외", [i for i in ids if not first[i].get("학습셋 겹침")])):
            r = paired(runs[args.base], runs[t], sub)
            L.append(f"| {label} | {r['n']} | {r['both']} | {r['only_base']} | {r['only_target']} | {r['neither']} | "
                     f"{r['diff'] * 100:+.2f}%p | {r['ci'][0] * 100:+.2f} ~ {r['ci'][1] * 100:+.2f}%p | {r['mcnemar_p']:.3f} |")
        L.append("")

        # 4. 그룹별
        for key in GROUP_KEYS:
            vals = sorted({first[i].get(key) for i in ids if first[i].get(key)})
            if not vals:
                continue
            L += [f"### 4. {key}별 EX ({args.base} → {t})", "", f"| {key} | 문항 | {args.base} | {t} | 차이 |", "|---|---|---|---|---|"]
            for v in vals:
                sub = [i for i in ids if first[i].get(key) == v]
                r = paired(runs[args.base], runs[t], sub)
                b = statistics.mean(r["pb"].values())
                tt = statistics.mean(r["pt"].values())
                L.append(f"| {v} | {len(sub)} | {pct(b)} | {pct(tt)} | {(tt - b) * 100:+.1f}%p |")
            L.append("")

        r = paired(runs[args.base], runs[t], ids)
        for i in ids:
            items_out[i][f"{t} EX 비율"] = r["pt"][i]
            items_out[i][f"{t} SQL이 기준 1회차와 같음"] = "Y" if norm_sql(runs[t][0][i]["모델 SQL"]) == norm_sql(first[i]["모델 SQL"]) else ""
            if (r["pb"][i] >= 0.5) != (r["pt"][i] >= 0.5):
                flip_lines.append(f"| {i} | {t} | {first[i].get('difficulty', '')} | {pct(r['pb'][i], 0)} | {pct(r['pt'][i], 0)} | "
                                  f"{first[i]['자연어 질의'][:60].replace('|', '/')} |")
    for i in ids:
        items_out[i][f"{args.base} SQL(1회차)"] = first[i]["모델 SQL"]
        for t in args.targets:
            items_out[i][f"{t} SQL(1회차)"] = runs[t][0][i]["모델 SQL"]

    # 5. 갈린 문항
    L += ["## 5. 다수결 판정이 갈린 문항", "", f"총 {len(flip_lines)}건. SQL 전문은 `compare_items.csv`에 있습니다.", "",
          f"| id | 비교 | 난이도 | {args.base} 맞힌 회차 | 비교 맞힌 회차 | 질의 |", "|---|---|---|---|---|---|", *flip_lines, ""]

    # 6. 성능
    benches = {c: bench_summary(root, c) for c in conds}
    if benches.get(args.base):
        bl = benches[args.base]["levels"]
        L += ["## 6. 성능 (bench.py)", "",
              "TTFT: 첫 토큰까지, TPOT: 첫 토큰 이후 토큰당, E2E: 요청 전체. 처리량은 단계 전체 시간 기준. "
              "괄호 안은 기준 대비 배수(시간은 작을수록, 처리량은 클수록 좋음).", ""]
        for t in args.targets:
            if not benches.get(t):
                continue
            tl = benches[t]["levels"]
            L += [f"### {args.base} → {t}", "",
                  "| 동시성 | TTFT p50(초) | TPOT p50(ms) | E2E p50(초) | E2E p95(초) | 출력 tok/s | 요청/s | KV cache 최대 | 외부 요청 |",
                  "|---|---|---|---|---|---|---|---|---|"]
            for c in sorted(set(bl) & set(tl), key=int):
                a, b = bl[c], tl[c]
                g = lambda d, k, s: d[k].get(s)  # noqa: E731
                tp = lambda d: (g(d, "tpot", "p50") or 0) * 1000  # noqa: E731
                L.append(
                    f"| {c} | {g(a, 'ttft', 'p50')} → {g(b, 'ttft', 'p50')} ({ratio(g(a, 'ttft', 'p50'), g(b, 'ttft', 'p50'))}) | "
                    f"{tp(a):.1f} → {tp(b):.1f} ({ratio(tp(a), tp(b))}) | "
                    f"{g(a, 'e2e', 'p50')} → {g(b, 'e2e', 'p50')} | {g(a, 'e2e', 'p95')} → {g(b, 'e2e', 'p95')} ({ratio(g(a, 'e2e', 'p95'), g(b, 'e2e', 'p95'))}) | "
                    f"{a['output_tok_per_sec']} → {b['output_tok_per_sec']} ({ratio(a['output_tok_per_sec'], b['output_tok_per_sec'])}) | "
                    f"{a['req_per_sec']} → {b['req_per_sec']} | "
                    f"{a['server_peak']['kv_cache'] * 100:.0f}% → {b['server_peak']['kv_cache'] * 100:.0f}% | "
                    f"{'있음' if a['busy_before'] or b['busy_before'] else '-'} |")
            L.append("")

    # 7. 서버 측정 (서버 로그·nvidia-smi 값). 결과 폴더에 server_metrics.md를 두면 그대로 붙인다.
    notes = root / "server_metrics.md"
    if notes.exists():
        L += ["", notes.read_text(encoding="utf-8").strip(), ""]

    out = root / "compare"
    out.mkdir(parents=True, exist_ok=True)
    (out / "compare.md").write_text("\n".join(L), encoding="utf-8")
    rows = list(items_out.values())
    with open(out / "compare_items.csv", "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)
    print("\n".join(L))
    print(f"\n→ {out / 'compare.md'}")


if __name__ == "__main__":
    main()
