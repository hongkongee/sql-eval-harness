# sql-eval-harness

OMOP CDM 5.3 위에서 동작하는 한국어 NL→SQL 모델(파인튜닝 14B, vLLM 서빙)을 테스트하는 저장소입니다.
이미 떠 있는 모델·서비스(vLLM, RAG, TTS, 키워드 추출 API)에 요청을 보내고 답을 채점합니다. 학습·양자화·서버 기동은 하지 않습니다.

현재 평가는 모두 `scripts/eval_api_model.py`의 채점 함수(문법 / 스키마 / EXPLAIN / EM / EX)를 공통으로 씁니다. 다른 폴더의 스크립트는 이 파일을 `base`로 import 합니다.

## 폴더 구성

| 폴더 | 무엇을 테스트하나 | 상태 |
|---|---|---|
| [`scripts/`](scripts/) | 공통 채점 모듈 + 서빙 모델 단독 / RAG 연동 API 평가 | 현행 (공통 모듈) |
| [`adapter_prompt_eval/`](adapter_prompt_eval/) | `[질의]`+`[재료]` 프롬프트 모델의 체크포인트 비교, 독립 테스트셋 최종 평가, TTS end-to-end 평가 | 현행 |
| [`precision_eval/`](precision_eval/) | 배포 정밀도 비교 (bf16 vs FP8): 품질(EX/EM/concept)과 성능(지연·처리량) | 현행 |
| [`repeat_query_test/`](repeat_query_test/) | 같은 질의를 반복 요청했을 때 SQL이 달라지는지 (결정성), 순차 vs 병렬, batch-invariant, LoRA 병합 | 실험 기록 |
| [`keyword_ext_eval/`](keyword_ext_eval/) | 키워드 추출 평가 (키워드 추출 API / GLiNER / Qwen / 운영 LLM) | 현행 (pytest 있음) |
| [`eval_harness/`](eval_harness/) | `predictions.jsonl`을 받아 Validity/EM/EX 채점하는 초기 설계 | 레거시 (아래 "초기 설계" 참고) |
| `파인튜닝_GLiNER_테스트/` | 파인튜닝 GLiNER vs LLM 키워드 추출 비교 결과 문서 (스크립트 없음) | 결과 문서 |
| `test_set/` | 테스트셋 (`eval_final/` 독립 테스트셋, `eval_ready/` 증강 4종, `keyword_ext/` 키워드 정답셋 등) | git 제외 |
| `data/` | 초기 테스트셋, validation 데이터, OMOP DDL(`fixtures/`) | 데이터 |
| `results/` | 실행 산출물, 정답 결과 캐시(`gold_cache/`) | git 제외 |
| `reports/` | NL2SQL 모델 평가 보고서 (학습셋·val·테스트·최종) | 보고서 |
| `issues/` | 테스트 중 발견한 이슈 목록 | 문서 |
| `retrain_plan/` | 재학습 데이터 계획 | 문서 |
| `examples/` | 레거시 `eval_harness` 스모크 테스트용 샘플 예측 | 레거시 |

설정은 `.env`(`cp .env.example .env`)에서 읽습니다. `LLM_API_URL`, `LLM_MODEL_NAME`, `RAG_API_URL`, `SANDBOX_DB_*`. `SANDBOX_DB_HOST`가 없으면 EXPLAIN·EM·EX는 건너뜁니다.

## 폴더별 테스트 스크립트

### `scripts/` — 공통 채점 모듈, API 평가

| 스크립트 | 내용 |
|---|---|
| `eval_api_model.py` | **공통 채점 모듈.** `call_model`, `extract_sql`, `check_syntax`(sqlglot), `check_schema`, `check_sandbox_validity`(EXPLAIN), `check_em`, `check_ex`(정답 결과 캐시 포함). 단독 실행하면 서빙 모델에 자연어 질문만 보내 문법 / Format 이탈 / 스키마 환각 / 응답 속도 / EM / EX를 CSV로 냄 |
| `eval_api_model_rag.py` | 질의를 RAG API에 먼저 보내 받은 프롬프트(개념 매핑 + 스키마)를 모델에 넣어 완성된 SQL을 평가 |
| `infer_lora.py` | LoRA adapter를 로컬에서 로드해 `predictions.jsonl` 생성 (레거시 `eval_harness`용) |

### `adapter_prompt_eval/` — `[질의]`+`[재료]` 프롬프트 모델 평가

자세한 내용: [`adapter_prompt_eval/README.md`](adapter_prompt_eval/README.md), [`EVAL_GUIDE.md`](adapter_prompt_eval/EVAL_GUIDE.md)

| 스크립트 | 내용 |
|---|---|
| `run_eval.py` | 체크포인트 여러 개 × 테스트셋 여러 개 비교. SQL Validity, 하위 개념 전개 반영도, 스키마·concept-id Prompt Adherence(Presence/Correctness/Usage) |
| `run_final_eval.py` | 독립 테스트셋(`test_set/eval_final`) 최종 평가. `generate` / `score` 분리, EM / EX / 문법 / 응답시간 + "개념 후보" 중 concept 선택 채점 |
| `run_e2e_eval.py` | 독립 테스트셋을 TTS `POST /nl2sql`에 보내 RAG·생성·Self-Repair 전체를 거친 SQL을 채점 (end-to-end) |
| `adherence.py` | `[재료]` 파싱, 프롬프트 조립, Prompt Adherence 채점 함수 (모듈) |
| `inference.py` | 원격 vLLM에 체크포인트별 `model` 이름으로 요청 (모듈) |
| `summarize.py` | `run_eval.py` 결과 CSV를 보고서 기준(전체 문항 분모)으로 다시 집계 |
| `rescore_ex.py` | DB 인프라 문제로 EXPLAIN/EX가 실패한 행만 모델 재호출 없이 재채점 |
| `rescore_schema.py` | 채점 로직이 바뀌었을 때 스키마 Adherence 컬럼만 재채점 |

### `precision_eval/` — 배포 정밀도 비교 (bf16 vs FP8)

자세한 내용과 실행 순서: [`precision_eval/README.md`](precision_eval/README.md)

| 스크립트 | 내용 |
|---|---|
| `check_testset.py` | 새 테스트셋 사전 점검 (서버 불필요). 필드·기준일, 정답 SQL 실행(실패/0행/느린 문항 → `slow_ids.json`), 학습·검증 데이터와 겹침 |
| `run_quality.py` | 품질 평가. `generate`(순차, temperature 0) → `score`(문법 / EXPLAIN / EM / EX / concept 선택). 조건(`--cond`)·회차(`--run`)별 저장 |
| `bench.py` | 성능 측정. 동시성별 TTFT / TPOT / E2E / 처리량 |
| `compare.py` | 조건별 결과를 모아 비교 보고서 작성. 잡음 바닥, McNemar 검정, 부트스트랩 신뢰구간, 난이도별 EX, 성능 비교 |
| `common.py` | 경로, 테스트셋 읽기, system prompt 선택, `pin_date`(CURRENT_DATE → 기준일), 결과 폴더 규칙 (모듈) |

### `repeat_query_test/` — 반복 요청 결정성 실험

같은 요청을 여러 번 보냈을 때 temperature 0에서도 SQL이 달라지는지 확인한 실험 모음입니다. 폴더마다 독립된 실험이고 `README.md`와 보고서가 들어 있습니다. 개요: [`repeat_query_test/README.md`](repeat_query_test/README.md)

| 위치 | 실험 | 주요 스크립트 |
|---|---|---|
| (최상위) | 문항 2개 × 모델 2개로 `t0_seq` / `t0_par` / `default` 조건 비교 | `run_repeat.py`, `run_curl_style.py`(curl과 같은 요청), `check_ex.py`(답별 EX) |
| `tts_style/` | TTS와 같은 프롬프트로 `by-loss` 반복 (temperature 0 vs 서버 기본값) | `run_tts_style.py` |
| `tts_batch/` | TTS 프롬프트 고정, 10개 질의 × 순차 / 같은 요청 동시 / 섞어서 동시, prefix cache 영향 | `fetch_rag.py`, `run_batch.py`, `cache_test.py`, `analyze.py` |
| `tts_seq50/` | 1차: TTS 질의 50개 × 5회, 순차 vs 병렬 | `prepare.py` → `run_seq.py` / `run_par.py` → `analyze.py` / `analyze_par.py` (`run_all.sh`, `run_par_all.sh`) |
| `tts_seq50_b/` | 2차: 다른 50개 질의로 1차 반복 (1·2차 합산은 `tts_seq_100_report.md`) | 1차와 동일 |
| `tts_val100/` | 3차: 유형·난이도를 고르게 섞은 100개 질의 | `select_queries.py` + 위 흐름 + `summarize.py`, `compare_answers.py` |
| `tts_val100_bi/` | 4차: 3차와 같은 요청을 vLLM batch-invariant 모드에서 | `run_bi.sh` + 위 흐름 |
| `tts_val100_merge/` | 5차: 3차와 같은 요청을 LoRA 병합 모델에서 | `run_merge.sh` + 위 흐름 |
| `divergence_analysis/` | 고정 요청의 토큰별 logprob 1·2위 차이로 모델이 망설이는 위치 분석 | `fetch_logprobs.py` |

### `keyword_ext_eval/` — 키워드 추출 평가

자세한 내용: [`keyword_ext_eval/eval/README.md`](keyword_ext_eval/eval/README.md), 결과 보고서는 `keyword_ext_eval/reports/`. 실행은 `keyword_ext_eval/`에서 `python -m eval.<모듈>` 또는 `make`.

| 스크립트 (`eval/`) | 내용 |
|---|---|
| `extract.py` | 추출기(`api` / `gliner` / `qwen` / 운영 LLM)를 돌려 공통 형식 JSONL로 저장 (이어하기 지원) |
| `score.py` | 추출 결과를 정답 SQL의 테이블과 대조해 테이블 단위 커버리지 채점 |
| `csv_keyword_eval.py` | 키워드 정답 CSV(kw50 등)로 schema / concept(GLiNER) / concept(사전) 경로별 채점 |
| `visit_gender_eval.py` | GLiNER "방문 유형"/"성별" 라벨 평가 (threshold별) |
| `schema_agreement.py` | 정답 없는 셋에서 두 추출 결과의 스키마 키워드 일치도 |
| `gliner_label_split.py` | 파인튜닝 GLiNER를 라벨 묶음을 바꿔 호출하는 라벨 분리 실험 |
| `paraphrase_gold.py` | NL2SQL 패러프레이즈 셋에서 키워드 정답 CSV를 결정론적으로 생성 |
| `candidates.py` | 사전 보강 후보 수집 (Qwen은 뽑았는데 API 사전에는 없는 단어) |
| `raw_table.py` | 정답과 모델 응답을 문장별로 나란히 놓은 사람이 읽는 표 (채점 없음) |
| `extractors/` | `api.py`, `gliner.py`, `qwen.py`, `prod_llm.py` — 추출기별 호출 코드 |
| `keyword_map.py`, `sql_tables.py` 등 | 키워드 → 테이블 판정, 정답 SQL → 사용 테이블 (모듈) |

테스트: `keyword_ext_eval/`에서 `../.venv/bin/python -m pytest` (`tests/`).

---

## 초기 설계: `eval_harness/` (레거시)

> 아래는 저장소 초기 설계 문서입니다. `eval_harness/`, `data/testset.jsonl`(10문항), `DATABASE_URL` 기반이며 현재 평가에는 쓰지 않습니다.

NL-to-SQL 시스템의 성능을 **EM / EX / SQL Validity**로 채점하는, 시스템에 종속되지 않는 평가 도구입니다.
베이스 모델 zero-shot, RAG 파이프라인, [automl-llm](../automl-llm)으로 파인튜닝한 모델 등 — SQL을 생성하는 방식이 무엇이든 상관없이, 동일한 테스트셋·DB·채점 로직으로 공정하게 비교하기 위해 만들었습니다.

### 설계: 예측 결과만 받는다

이 도구는 "SQL이 어떻게 생성됐는지"는 전혀 모릅니다. 아래 스키마의 `predictions.jsonl` 파일만 받으면 채점합니다.

```json
{"id": "seed_001", "predicted_sql": "SELECT COUNT(*) FROM person"}
```

평가하려는 시스템(automl-llm이든, RAG 프로젝트든) 쪽에서 `data/testset.jsonl`의 각 `id`에 대해 SQL을 생성해 이 형식으로 저장하기만 하면 됩니다. 이 harness가 소유하는 것은:

- **테스트셋** (`data/testset.jsonl`) — 자연어 질문 + 정답 SQL + 메타데이터
- **DB 스키마 원본** (`data/fixtures/*.sql`) — 샌드박스 PostgreSQL DB를 준비할 때 쓰는 스키마+샘플데이터 원본 문서 (harness가 자동으로 적재하지는 않음)
- **채점 로직** (`eval_harness/`) — Validity / EM / EX 계산

### 지표 정의

| 지표 | 의미 | 계산 방식 |
|---|---|---|
| **SQL Validity** | 문법적으로 컴파일 가능한 SQL인가 | 샌드박스 PostgreSQL DB에서 `EXPLAIN <sql>` 실행 성공 여부 (`eval_harness/validity.py`) |
| **EM** (Exact Match) | 정답 SQL과 문자열이 일치하는가 | 공백/대소문자/후행 세미콜론 정규화 후 문자열 비교 (`eval_harness/exact_match.py`) |
| **EX** (Execution Accuracy) | 실행 결과가 정답과 같은가 | 샌드박스 PostgreSQL DB에서 둘 다 실행해 결과 행 비교. 정답에 `ORDER BY`가 있으면 순서까지, 없으면 순서 무관 비교 (`eval_harness/execution.py`) |

**알아둘 점**: EM은 문자열 정규화 비교라 의미는 같지만 표현이 다른 쿼리(컬럼 순서, 별칭 등)는 불일치로 잡힙니다. 그래서 EM만으로 판단하지 말고 EX와 같이 보는 걸 권장합니다 — EM은 낮아도 EX가 높으면 "표현은 다르지만 결과는 맞는" 경우일 수 있습니다.

### 사용법

```bash
pip install -r requirements.txt

# testset의 db_id가 가리키는 샌드박스 PostgreSQL DB 접속 정보
export DATABASE_URL="postgresql://user:password@localhost:5432/sandbox_db"

# 예시 예측 결과로 스모크 테스트 (테스트셋 10개 중 5개만 채점됨)
python -m eval_harness.score \
    --predictions examples/predictions.example.jsonl

# 실제 시스템의 예측 결과 채점 + 상세 리포트 저장
python -m eval_harness.score \
    --predictions /path/to/your_system_predictions.jsonl \
    --report report.json
```

`DATABASE_URL`이 가리키는 PostgreSQL DB에 스키마+데이터가 미리 적재되어 있어야 합니다. 지금 testset은 OMOP CDM v5.3 스키마(`data/fixtures/omop_cdm_v53_ddl.sql`, 테이블 정의만 있고 데이터는 없음 — 실제 데이터는 Synthea 등으로 별도 ETL해서 샌드박스에 적재)를 기준으로 합니다. Validity/EX 모두 이 DB에 연결해 검증하며, `eval_harness/db.py`의 `DB_REGISTRY`는 testset의 `db_id`가 이 DB에 실제로 준비돼 있는지 확인하는 용도로만 쓰입니다.

### LoRA 파인튜닝 모델 추론 + 평가

[automl-llm](../automl-llm)에서 LLaMA Factory로 학습한 산출물(`output/<study>/best_model/`)은 병합된 모델이 아니라 `adapter_config.json` + `adapter_model.safetensors` 형태의 **PEFT LoRA adapter**입니다. `scripts/infer_lora.py`가 베이스 모델 위에 이 adapter를 얹어 테스트셋 질문에 대한 SQL을 생성하고 `predictions.jsonl`을 만들어줍니다.

#### 스모크 테스트 (파이프라인이 도는지만 빠르게 확인)

```bash
pip install -r scripts/requirements-infer.txt

# 앞 5문항만 빠르게 돌려서 추론 → 채점 파이프라인이 정상 동작하는지 확인
python scripts/infer_lora.py \
    --adapter /path/to/output/<study>/best_model \
    --testset data/testset.jsonl \
    --output predictions_smoke.jsonl \
    --limit 5

python -m eval_harness.score \
    --testset data/testset.jsonl \
    --predictions predictions_smoke.jsonl
```

#### 실제 모델 평가 (전체 테스트셋)

운영에 올릴 모델을 실제로 평가할 때는 `--limit`을 빼서 테스트셋 전체(현재 10문항)를 돌리고, `--report`로 문항별 상세 결과를 남깁니다.

```bash
python scripts/infer_lora.py \
    --adapter /path/to/output/<study>/best_model \
    --testset data/testset.jsonl \
    --output predictions.jsonl

python -m eval_harness.score \
    --testset data/testset.jsonl \
    --predictions predictions.jsonl \
    --report report.json
```

`--base-model`을 생략하면 adapter 디렉토리의 `adapter_config.json`에 적힌 `base_model_name_or_path`(예: `Qwen/Qwen2.5-0.5B-Instruct`)를 그대로 씁니다. 프롬프트는 adapter 디렉토리에 같이 저장된 `chat_template.jinja`를 tokenizer가 그대로 읽어 적용하므로, 학습 때와 동일한 형식으로 질문이 들어갑니다.

여러 체크포인트/스터디를 비교하고 싶으면 `--adapter`와 `--output`만 바꿔가며 여러 번 돌린 뒤, 각 `report.json`의 `validity_rate`/`em_rate`/`ex_rate`를 비교하면 됩니다 (`--report` 경로를 매번 다르게 지정하세요, 안 그러면 덮어씌워집니다).

### 서빙 중인 모델을 API로 직접 평가 (Syntactic Validity / Format 이탈율 / 스키마 환각 / 응답 속도)

vLLM 등으로 OpenAI 호환 `/v1/chat/completions` API로 서빙 중인 파인튜닝 모델을, EM/EX 없이 **SQL 생성 품질만** 빠르게 점검하고 싶을 때 쓴다. `eval_harness/`와 달리 샌드박스 PostgreSQL DB 접속이 필요 없고, `sqlglot` 정적 분석만으로 4개 지표를 CSV로 뽑는다:

- **Syntactic Validity**: `sqlglot`으로 파싱 가능한 SQL인가
- **Format 이탈율**: SQL이 아닌 자연어로 응답한 비율
- **참조 테이블/컬럼 정확도**: `data/fixtures/omop_cdm_v53_ddl.sql` 기준 존재하지 않는 테이블/컬럼 참조(환각) 여부
- **응답 속도**: API 호출 1건당 걸린 시간

모델이 IN절 concept_id 자리에 의도적으로 남기는 `{{개념명}}` 자연어 플레이스홀더는 검사 전 더미값 `0`으로 치환해 문법/스키마 오류로 오탐되지 않게 한다.

테스트 케이스는 `data/260914/auto_confirmed_val_260914.jsonl`의 증강 paraphrase(1012건)는 건너뛰고 시나리오별 고유 질의(`is_original=true`, 68건)만 쓰며, 데이터셋에 없는 신규 질의 10개(`data/custom_eval_queries.jsonl`, 도메인 이탈·모호한 질의 등 포함)를 더해 총 78건을 평가한다.

```bash
pip install -r scripts/requirements-eval-api.txt
cp .env.example .env   # LLM/RAG 엔드포인트, 샌드박스 DB 등 설정 (필요시 값 수정)

# 스모크 테스트 (앞 5건만)
python scripts/eval_api_model.py --limit 5 --output results/eval_smoke.csv

# 전체 평가 — HARD 난이도 등 응답이 길어서 SQL문법 fail이 많이 뜨면 --max-tokens를 올릴 것.
# --output 생략 시 results/eval_results.csv에 저장됨 (디렉터리는 자동 생성).
python scripts/eval_api_model.py --max-tokens 512

# 문항이 많아 오래 걸리면 --concurrency로 동시 요청 (LLM API가 감당 가능한 선에서 5~10 권장)
python scripts/eval_api_model.py --max-tokens 512 --concurrency 5
```

같은 방식으로 `scripts/eval_api_model_rag.py`(자연어 질의를 RAG API에 먼저 보내 프롬프트를 조립한 뒤 LLM에 넣는 파이프라인)도 `--concurrency`를 지원하며, 결과는 기본적으로 `results/eval_results_rag.csv`에 저장된다. `results/`는 실행할 때마다 쌓이는 산출물이라 `.gitignore` 처리되어 있다.

`--api-url`/`--model`로 다른 엔드포인트·모델명을 지정할 수 있고, `--skip-dataset`/`--skip-custom`으로 한쪽만 돌릴 수도 있다. 결과 CSV 컬럼: 자연어 질의, 모델 답변 쿼리문, 정답 쿼리문(신규 질의는 빈칸), SQL문법 결과/에러 사유, omop-cdm 스키마 오류 여부/에러 사유, 응답 속도, 비고(출처 시나리오·항목·경고).

### 어댑터 단독(RAG 미연동) + [질의]/[재료] 프롬프트 모델 평가 — 체크포인트 비교 / Prompt Adherence

"프롬프트 반영 + concept 랜덤화" 방식으로 학습한 모델을, RAG 없이 체크포인트
여러 개(eval_loss 최저 / concept-id score 최고 / final step 등) × 테스트셋
여러 개(학습셋 재현 / 독립 테스트셋 / LLM 생성 테스트셋)에 대해 한 번에 비교
평가하려면 `adapter_prompt_eval/`을 쓴다. 모델은 로컬에서 로드하지 않고,
`automl-llm/scripts/serve_vllm.sh`로 이미 띄워둔 원격 vLLM 서버에
`/v1/chat/completions`로 체크포인트별 `model` 이름만 바꿔가며 요청한다.
SQL Validity/EM/EX 외에, concept-id/스키마 각각의 Presence·Correctness·Usage
"Prompt Adherence"와 concept_ancestor 하위 개념 전개 반영도까지 측정한다.
자세한 내용과 테스트셋 파일 스키마는 `adapter_prompt_eval/README.md` 참고.

### 구조

```
.
├── data/
│   ├── testset.jsonl              # 10개 NL→SQL 문항 (id, text, query, db_id, tables, difficulty, domain 등). db_id="omop_cdm_v53"
│   ├── omop_seed_dataset_10.jsonl # testset.jsonl의 원본 소스 (scenario_name/query_type 등 원본 메타데이터 그대로 보존, 참고용)
│   ├── 260914/auto_confirmed_val_260914.jsonl  # automl-llm 파인튜닝 시 validation으로 쓴 데이터셋 (시나리오별 원본 68건 + 증강 paraphrase, 총 1012건)
│   ├── custom_eval_queries.jsonl  # eval_api_model.py용 신규 작성 질의 10건 (데이터셋에 없는 도메인/모호한 질의 등)
│   └── fixtures/
│       └── omop_cdm_v53_ddl.sql   # OMOP CDM v5.3 스키마 정의 (테이블만, 데이터는 없음 — @cdmDatabaseSchema. 플레이스홀더를 public.으로 치환해둔 상태)
├── eval_harness/
│   ├── db.py                  # db_id → 샌드박스 PostgreSQL 커넥션 (DATABASE_URL 사용, 신규 도메인 추가 시 DB_REGISTRY에 등록)
│   ├── validity.py            # SQL Validity
│   ├── exact_match.py         # EM
│   ├── execution.py           # EX
│   └── score.py                # CLI 진입점
├── scripts/
│   ├── infer_lora.py          # LoRA adapter로 predictions.jsonl 생성 (--limit으로 스모크 테스트, 생략하면 전체 평가)
│   ├── requirements-infer.txt # infer_lora.py 전용 의존성 (torch/transformers/peft — 채점 로직과 분리)
│   ├── eval_api_model.py      # 서빙 중인 모델을 API로 호출해 Syntactic Validity/Format 이탈율/스키마 환각/응답 속도를 CSV로 평가
│   └── requirements-eval-api.txt  # eval_api_model.py 전용 의존성 (requests/sqlglot)
├── adapter_prompt_eval/
│   ├── README.md              # 테스트셋 파일 스키마, Presence/Correctness/Usage 지표 정의, 사용법
│   ├── run_eval.py             # CLI 진입점 (--adapter/--testset 여러 개 지정해 체크포인트×테스트셋 전체 비교)
│   ├── inference.py            # 원격 vLLM 서버에 /v1/chat/completions 호출 (로컬 모델 로드 없음)
│   ├── adherence.py            # [재료] 텍스트 파싱 + concept-id/스키마 Prompt Adherence, 하위 전개 반영도 채점
│   └── requirements.txt        # 전용 의존성 (requests/sqlglot/psycopg — 로컬 추론 없어 torch 불필요)
└── examples/
    └── predictions.example.jsonl  # 스모크 테스트용 샘플 예측 (일부러 EM만 실패/문법 오류 케이스 포함)
```

### 새 도메인(DB) 추가하기

1. `data/fixtures/<db_id>_ddl.sql`에 스키마(`CREATE TABLE`) 작성 — 데이터까지 작은 규모로 손으로 채울 수 있으면 `INSERT`도 같이, OMOP처럼 실제 데이터를 별도 ETL로 적재하는 경우 스키마만
2. 샌드박스 PostgreSQL DB(`DATABASE_URL`)에 해당 스키마+데이터를 적재 (`psql "$DATABASE_URL" -f data/fixtures/<db_id>_ddl.sql` 및 필요 시 별도 데이터 적재 과정)
3. `eval_harness/db.py`의 `DB_REGISTRY`에 등록
4. `data/testset.jsonl`에 해당 `db_id`를 참조하는 문항 추가

### 알려진 한계

- 지금 `data/testset.jsonl`(10문항) 중 `seed_003, 005, 006, 007, 008, 010`(당뇨/고혈압/메트포르민/HbA1c를 참조하는 문항)은 샌드박스 DB에 해당 concept_id(제2형 당뇨 `201826`, 고혈압 `316866`, 메트포르민 `1503297`, HbA1c `3004410`)를 가진 데이터가 전혀 없어 **정답 쿼리 자체가 항상 빈 결과(0 rows)** 를 반환합니다. 문법적으로는 유효하고 EM 비교에는 문제없지만, EX는 "둘 다 빈 결과"인 경우를 구분 못하므로 이 6문항은 EX 변별력이 낮습니다 (틀린 로직의 예측 SQL이라도 우연히 빈 결과면 EX가 통과됨). 실제 로드된 데이터는 비뇨기·호흡기 계열 급성질환(바이러스성 부비동염, 급성 인두염, 기관지염 등) 위주의 Synthea 스타일 합성 데이터입니다.
- `data/testset.jsonl`은 지금 automl-llm의 어떤 파인튜닝 데이터셋에도 쓰인 적이 없어 data leakage 걱정은 없지만, 반대로 held-out 셋이 별도로 없습니다. 이 10문항으로 파인튜닝을 하게 되면 그 시점부터는 별도 held-out 셋을 만들어야 합니다.
- EX 비교는 결과 행 집합만 보고, `SELECT *`처럼 컬럼 구성 자체가 다른 경우까지는 검증하지 않습니다.
- 지금은 `omop_cdm_v53` 스키마 하나만 있습니다.
- 모든 db_id가 같은 `DATABASE_URL` 연결(=같은 DB) 안에서 채점됩니다. 도메인이 여러 개로 늘어나 테이블명이 겹치면 스키마(`search_path`) 분리가 필요합니다.
