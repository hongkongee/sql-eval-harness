"""정밀도 비교 — 성능 측정. 동시성(동시에 보내는 요청 수)을 바꿔 가며 지연과 처리량을 잰다.

요청은 품질 평가와 같다(테스트셋 프롬프트, temperature 0, max_tokens 4096). 스트리밍으로 받아서
  TTFT  첫 토큰까지 걸린 시간 (프롬프트 처리 시간 + 대기)
  TPOT  첫 토큰 이후 토큰 하나당 시간 = (E2E - TTFT) / (출력 토큰 - 1)
  E2E   요청 하나 전체 시간
  처리량 출력 토큰/초, 요청/초 (단계 전체 시간 기준)
을 기록한다. 동시성 c 단계는 작업자 c명이 요청을 하나 끝내면 바로 다음 요청을 보내는 방식(closed loop).

프롬프트 순서는 --seed로 섞어 고정하고, 단계가 넘어가도 이어서 다음 프롬프트를 쓴다.
그래서 조건(bf16/fp8)이 달라도 같은 순서의 같은 프롬프트를 받고, 테스트셋이 충분히 크면 prefix cache에
같은 프롬프트가 남아 있어 빨라지는 일이 없다(모자라면 경고하고 처음부터 다시 씀).
※ 품질 평가 직후에 돌리면 prefix cache에 프롬프트가 남아 있을 수 있다. 서버를 띄운 직후 bench를 먼저 돌리거나,
  두 조건을 같은 순서(품질→bench)로 돌릴 것.

측정 중 /metrics를 1초마다 읽어 서버의 실행 중·대기 요청 수, KV cache 사용률 최댓값을 남긴다.
단계 시작 전에 실행 중인 요청이 있으면 외부 요청이 섞인 것이므로 경고하고 summary에 기록한다.

    LLM_API_URL=... LLM_MODEL_NAME=... python3 precision_eval/bench.py --testset test_set/<new>.jsonl --cond bf16
    python3 precision_eval/bench.py ... --concurrency 1,4,8,16,32 --num-per-level 0   # 0이면 max(4c, 32)
"""
from __future__ import annotations

import argparse
import json
import random
import re
import statistics
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import requests

from common import CONTEXT_ERR, api_url, check_same_prompt, check_same_server, fit_max_tokens, set_system_prompt_file, load_testset, messages, model_name, server_info, server_root, testset_dir

METRIC_RE = re.compile(r"^(vllm:[a-z_]+)(\{[^}]*\})?\s+([0-9.eE+-]+)$")
# 이름이 정확히 같은 지표만 센다 (vllm:num_requests_waiting_by_reason 같은 세부 지표를 겹쳐 세지 않게)
WATCH = {"running": {"vllm:num_requests_running"}, "waiting": {"vllm:num_requests_waiting"},
         "kv_cache": {"vllm:kv_cache_usage_perc", "vllm:gpu_cache_usage_perc"}}


def read_metrics(root: str) -> dict:
    try:
        text = requests.get(root + "/metrics", timeout=5).text
    except requests.RequestException:
        return {}
    vals = {k: 0.0 for k in WATCH}
    for line in text.splitlines():
        m = METRIC_RE.match(line)
        if not m:
            continue
        for key, names in WATCH.items():
            if m.group(1) in names:
                v = float(m.group(3))
                vals[key] = max(vals[key], v) if key == "kv_cache" else vals[key] + v
    return vals


class MetricsWatcher(threading.Thread):
    def __init__(self, root: str) -> None:
        super().__init__(daemon=True)
        self.root, self.stop_flag, self.peak = root, threading.Event(), {k: 0.0 for k in WATCH}

    def run(self) -> None:
        while not self.stop_flag.is_set():
            for k, v in read_metrics(self.root).items():
                self.peak[k] = max(self.peak[k], v)
            self.stop_flag.wait(1.0)


def stream_one(url: str, model: str, case: dict, max_tokens: int, timeout: float, allow_cap: bool = True) -> dict:
    body = {"model": model, "temperature": 0, "max_tokens": max_tokens, "messages": messages(case),
            "stream": True, "stream_options": {"include_usage": True}}
    rec = {"id": case["id"]}
    t0 = time.perf_counter()
    ttft, usage, finish = None, None, None
    try:
        with requests.post(url, json=body, stream=True, timeout=timeout) as r:
            if not r.ok:
                text = r.text
                if r.status_code == 400 and CONTEXT_ERR in text and allow_cap:
                    capped = fit_max_tokens(url, model, body["messages"], max_tokens)
                    out = stream_one(url, model, case, capped, timeout, allow_cap=False)
                    out["max_tokens"] = capped
                    return out
                return {**rec, "error": f"{r.status_code}: {text[:200]}"}
            for raw in r.iter_lines():
                if not raw or not raw.startswith(b"data: "):
                    continue
                data = raw[6:]
                if data == b"[DONE]":
                    break
                d = json.loads(data)
                if d.get("usage"):
                    usage = d["usage"]
                for ch in d.get("choices") or []:
                    if ttft is None and (ch.get("delta") or {}).get("content"):
                        ttft = time.perf_counter() - t0
                    finish = ch.get("finish_reason") or finish
    except requests.RequestException as exc:
        return {**rec, "error": str(exc)}
    e2e = time.perf_counter() - t0
    out_tok = (usage or {}).get("completion_tokens")
    rec.update(start=t0, e2e=round(e2e, 4), ttft=round(ttft, 4) if ttft is not None else None,
               completion_tokens=out_tok, prompt_tokens=(usage or {}).get("prompt_tokens"), finish_reason=finish)
    if ttft is not None and out_tok and out_tok > 1:
        rec["tpot"] = round((e2e - ttft) / (out_tok - 1), 5)
    return rec


def pctl(vals: list[float], q: float) -> float | None:
    if not vals:
        return None
    vals = sorted(vals)
    return round(vals[min(len(vals) - 1, int(round(q * (len(vals) - 1))))], 4)


def stats(vals: list[float]) -> dict:
    vals = [v for v in vals if v is not None]
    if not vals:
        return {}
    return {"mean": round(statistics.mean(vals), 4), "p50": pctl(vals, 0.5), "p95": pctl(vals, 0.95), "p99": pctl(vals, 0.99)}


def main() -> None:
    import sys
    sys.stdout.reconfigure(line_buffering=True)
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--testset", required=True)
    p.add_argument("--cond", required=True)
    p.add_argument("--concurrency", default="1,4,8,16,32")
    p.add_argument("--num-per-level", type=int, default=0, help="단계마다 보낼 요청 수 (0이면 max(4×동시성, 32))")
    p.add_argument("--warmup", type=int, default=4, help="측정 전에 버리는 요청 수")
    p.add_argument("--seed", type=int, default=0)
    p.add_argument("--max-tokens", type=int, default=4096)
    p.add_argument("--timeout", type=float, default=600)
    p.add_argument("--system-prompt-file", default=None, help="시스템 프롬프트 파일 (기본: 학습 때 문구)")
    p.add_argument("--allow-busy", action="store_true", help="단계 시작 전 서버가 바빠도 기다리지 않고 진행")
    args = p.parse_args()
    set_system_prompt_file(args.system_prompt_file)

    url, model = api_url(), model_name()
    root = server_root(url)
    out = testset_dir(args.testset) / "bench" / args.cond
    out.mkdir(parents=True, exist_ok=True)
    info = server_info(url, model)
    if "error" in info or info.get("root") is None:
        raise SystemExit(f"[오류] 서버에서 모델 {model!r}을 찾지 못했습니다: {info}")
    check_same_server(out / "server_info.json", info)
    check_same_prompt(out)
    print(f"[bench {args.cond}] {url} / {model} / root={info.get('root')}")

    cases = load_testset(args.testset)
    random.Random(args.seed).shuffle(cases)
    levels = [int(x) for x in args.concurrency.split(",")]
    plan = {c: (args.num_per_level or max(4 * c, 32)) for c in levels}
    need = args.warmup + sum(plan.values())
    if need > len(cases):
        print(f"[경고] 필요한 프롬프트 {need}개 > 테스트셋 {len(cases)}개: 같은 프롬프트를 다시 써서 prefix cache 덕에 빨라질 수 있습니다.")
    pos = 0

    def take(n: int) -> list[dict]:
        nonlocal pos
        picked = [cases[(pos + i) % len(cases)] for i in range(n)]
        pos += n
        return picked

    for c in take(args.warmup):
        stream_one(url, model, c, args.max_tokens, args.timeout)

    summary = {"cond": args.cond, "server": info, "seed": args.seed, "levels": {}}
    for conc in levels:
        batch = take(plan[conc])
        idle = read_metrics(root)
        waited = 0
        while not args.allow_busy and idle.get("running", 0) + idle.get("waiting", 0) > 0 and waited < 120:
            time.sleep(5)
            waited += 5
            idle = read_metrics(root)
        busy_before = idle.get("running", 0) + idle.get("waiting", 0)
        if busy_before:
            print(f"[경고] c={conc} 시작 전 서버에 다른 요청 {busy_before:g}개 (외부 요청이 섞임)")
        watcher = MetricsWatcher(root)
        watcher.start()
        t0 = time.perf_counter()
        with ThreadPoolExecutor(conc) as ex:
            recs = list(ex.map(lambda case: stream_one(url, model, case, args.max_tokens, args.timeout), batch))
        wall = time.perf_counter() - t0
        watcher.stop_flag.set()
        watcher.join()

        with open(out / f"c{conc}.jsonl", "w", encoding="utf-8") as f:
            for r in recs:
                r = dict(r)
                if "start" in r:
                    r["start"] = round(r["start"] - t0, 4)
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
        ok = [r for r in recs if "error" not in r]
        out_tok = sum(r.get("completion_tokens") or 0 for r in ok)
        lv = {
            "concurrency": conc, "requests": len(recs), "errors": len(recs) - len(ok), "wall_sec": round(wall, 2),
            "req_per_sec": round(len(ok) / wall, 4), "output_tok_per_sec": round(out_tok / wall, 2),
            "ttft": stats([r.get("ttft") for r in ok]), "tpot": stats([r.get("tpot") for r in ok]),
            "e2e": stats([r["e2e"] for r in ok]),
            "completion_tokens": stats([r.get("completion_tokens") for r in ok]),
            "finish_length": sum(r.get("finish_reason") == "length" for r in ok),
            "server_peak": watcher.peak, "busy_before": busy_before,
        }
        summary["levels"][str(conc)] = lv
        print(f"c={conc:>3} n={len(ok)} err={lv['errors']} {wall:.1f}s  {lv['output_tok_per_sec']} tok/s  "
              f"TTFT p50 {lv['ttft'].get('p50')}  TPOT p50 {lv['tpot'].get('p50')}  E2E p95 {lv['e2e'].get('p95')}  "
              f"peak running {watcher.peak['running']:g} waiting {watcher.peak['waiting']:g} kv {watcher.peak['kv_cache']:.2f}")
        (out / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"→ {out / 'summary.json'}")


if __name__ == "__main__":
    main()
