"""precision_eval 공통: 경로, 테스트셋 읽기, 서버 정보, 결과 폴더 규칙.

결과 폴더 규칙
    precision_eval/results/<테스트셋 이름>/
        testset_check.json, testset_check.csv, slow_ids.json   ← check_testset.py
        quality/<조건>/run<k>/responses.jsonl, server_info.json ← run_quality.py generate
        quality/<조건>/run<k>/items.csv, summary.json           ← run_quality.py score
        bench/<조건>/c<동시성>.jsonl, summary.json, server_info.json ← bench.py
        compare/...                                             ← compare.py
"""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent.parent
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "adapter_prompt_eval"))
import eval_api_model as base  # noqa: E402  (.env 로드, 채점 함수)
import adherence as ad  # noqa: E402  (프롬프트 조립)

SYSTEM_PROMPT_FILE = ROOT / "results/adapter_eval/prompts/adapter_eval_train_system_prompt.txt"
RESULTS = HERE / "results"
REQUIRED_FIELDS = ("id", "text", "input", "query")
AS_OF_RE = re.compile(r"기준일: DATE '([\d-]+)'")


def load_testset(path: str | Path, limit: int | None = None) -> list[dict]:
    cases = base.load_jsonl(str(path))
    for c in cases:
        c["id"] = str(c["id"])
    return cases[:limit] if limit else cases


def testset_dir(testset: str | Path) -> Path:
    return RESULTS / Path(testset).stem


_SYSTEM_PROMPT = {"file": SYSTEM_PROMPT_FILE}


def set_system_prompt_file(path: str | Path | None) -> None:
    """--system-prompt-file로 받은 파일을 이후 messages()에 쓴다 (기본: 학습 때 문구)."""
    if path:
        _SYSTEM_PROMPT["file"] = Path(path).resolve()


def system_prompt() -> str:
    return Path(_SYSTEM_PROMPT["file"]).read_text(encoding="utf-8").strip()


def check_same_prompt(run_dir: Path) -> None:
    """결과 폴더에 쓴 시스템 프롬프트를 남기고, 이어서 실행할 때 다르면 멈춘다."""
    saved, now = run_dir / "system_prompt.txt", system_prompt()
    if not saved.exists():
        saved.write_text(now, encoding="utf-8")
        (run_dir / "system_prompt_source.txt").write_text(str(_SYSTEM_PROMPT["file"]), encoding="utf-8")
    elif saved.read_text(encoding="utf-8").strip() != now:
        raise SystemExit(f"[오류] 이 폴더는 다른 시스템 프롬프트로 생성됐습니다: {saved}\n"
                         "  --cond를 바꾸거나 --system-prompt-file을 맞추세요.")


def messages(case: dict) -> list[dict]:
    return [{"role": "system", "content": system_prompt()},
            {"role": "user", "content": ad.build_prompt(case)}]


def api_url() -> str:
    return os.environ["LLM_API_URL"]


def model_name() -> str:
    return os.environ["LLM_MODEL_NAME"]


def server_root(url: str) -> str:
    """http://host:port/v1/chat/completions → http://host:port"""
    return re.sub(r"/v1/.*$", "", url.rstrip("/"))


def server_info(url: str, model: str) -> dict:
    """/v1/models에서 지금 떠 있는 모델의 경로(root)와 max_model_len을 읽는다.
    bf16 서버를 fp8로 착각해 돌리는 실수를 막기 위해 결과 폴더에 같이 남긴다."""
    info = {"url": url, "model": model}
    try:
        data = requests.get(server_root(url) + "/v1/models", timeout=10).json()["data"]
        m = next((d for d in data if d.get("id") == model), None)
        info["served_models"] = [d.get("id") for d in data]
        if m:
            info.update(root=m.get("root"), max_model_len=m.get("max_model_len"))
    except Exception as exc:  # noqa: BLE001
        info["error"] = str(exc)
    try:
        info["vllm_version"] = requests.get(server_root(url) + "/version", timeout=10).json().get("version")
    except Exception:  # noqa: BLE001
        pass
    info.update(kv_cache_config(url))
    return info


KV_KEYS = ("kv_cache_size_tokens", "kv_cache_memory_bytes", "cache_dtype", "enable_prefix_caching",
           "gpu_memory_utilization", "block_size")


def kv_cache_config(url: str) -> dict:
    """/metrics의 vllm:cache_config_info에서 KV cache 크기·정밀도 등을 읽는다 (조건끼리 같은지 확인용)."""
    try:
        text = requests.get(server_root(url) + "/metrics", timeout=10).text
    except requests.RequestException:
        return {}
    line = next((l for l in text.splitlines() if l.startswith("vllm:cache_config_info{")), "")
    labels = dict(re.findall(r'(\w+)="([^"]*)"', line))
    return {f"kv_{k}" if not k.startswith("kv_") else k: labels[k] for k in KV_KEYS if k in labels}


def check_same_server(saved: Path, now: dict) -> None:
    """이어서 실행할 때 서버(모델 경로)가 바뀌었으면 멈춘다."""
    if not saved.exists():
        saved.write_text(json.dumps(now, ensure_ascii=False, indent=2), encoding="utf-8")
        return
    old = json.loads(saved.read_text(encoding="utf-8"))
    keys = ["model", "root", "max_model_len", "vllm_version"] + [k for k in old if k.startswith("kv_")]
    diff = {k: (old.get(k), now.get(k)) for k in keys if old.get(k) != now.get(k)}
    if diff:
        raise SystemExit(f"[오류] 이 폴더를 만들 때와 서버가 다릅니다: {diff}\n"
                         f"  다른 조건이면 --cond/--run을 바꾸고, 같은 조건이 맞으면 {saved}를 지우세요.")


def load_slow_ids(testset: str | Path) -> set[str]:
    p = testset_dir(testset) / "slow_ids.json"
    return set(json.loads(p.read_text(encoding="utf-8"))) if p.exists() else set()


def load_gold_check(testset: str | Path) -> dict[str, dict]:
    """check_testset.py 결과: id → {gold_status: ok|empty|error, rows, sec, ...}"""
    p = testset_dir(testset) / "testset_check.json"
    if not p.exists():
        return {}
    return {r["id"]: r for r in json.loads(p.read_text(encoding="utf-8"))["items"]}


CURRENT_DATE_RE = re.compile(r"\bcurrent_date\b", re.IGNORECASE)
CONTEXT_ERR = "maximum context length"


def case_as_of(case: dict) -> str | None:
    m = AS_OF_RE.search(case.get("input") or "")
    return m.group(1) if m else None


def pin_date(sql: str, as_of: str | None) -> str:
    """CURRENT_DATE를 재료 기준일 리터럴로 바꾼다. 기준일 당일에 실행한 것과 결과가 같아서
    채점 날짜에 상관없이 EX가 같게 나온다. 정답·모델 SQL 모두에 적용한다."""
    return CURRENT_DATE_RE.sub(f"DATE '{as_of}'", sql) if as_of and sql else sql


def fit_max_tokens(url: str, model: str, msgs: list[dict], want: int) -> int:
    """입력 + max_tokens가 서버 max_model_len을 넘으면 max_tokens를 남는 만큼으로 줄인다 (/tokenize 사용)."""
    r = requests.post(server_root(url) + "/tokenize", json={"model": model, "messages": msgs}, timeout=60).json()
    return max(1, min(want, r["max_model_len"] - r["count"]))


def norm_sql(sql: str) -> str:
    return base.normalize_sql_for_em(sql or "")
