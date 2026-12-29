# 배포 정밀도 비교 (bf16 vs fp8)

같은 병합 모델을 정밀도만 바꿔 배포했을 때 **품질**(EX/EM/EXPLAIN/concept)과 **성능**(지연·처리량)이 얼마나 달라지는지 잽니다.
이 폴더는 테스트만 합니다. fp8 파일 만들기와 서버 기동은 다른 프로젝트에서 합니다.

## 비교 조건

| 조건 이름(`--cond`) | 서버 | 비고 |
|---|---|---|
| `bf16` | 병합 모델, `--dtype bfloat16` | 기준 |
| `fp8` | 병합 모델을 오프라인 `FP8_DYNAMIC`으로 양자화한 파일 | 주 비교 대상 |
| `fp8kv` (선택) | `fp8` 파일 + `--kv-cache-dtype fp8` | 동시 처리 용량을 늘리는 대신 품질 위험이 더 큼 |

정밀도 말고는 vLLM 버전, GPU, 실행 옵션(prefix caching, CUDA graph, max_model_len, gpu_memory_utilization)을 모두 같게 띄워야 합니다.
스크립트가 `/v1/models`의 모델 경로(root)와 vLLM 버전을 결과 폴더에 남기니, 보고서 맨 위에서 조건마다 다른 파일이 떠 있었는지 확인하세요.

## 새 테스트셋 형식

jsonl 한 줄에 한 문항입니다. 학습 데이터와 같은 필드 이름을 씁니다.

| 필드 | 필수 | 내용 |
|---|---|---|
| `id` | ✓ | 문항 id (중복 금지) |
| `text` | ✓ | 자연어 질의 |
| `input` | ✓ | 재료. `[재료]`로 시작하지 않으면 자동으로 붙임. `기준일: DATE 'YYYY-MM-DD'` 줄이 있으면 채점 때 SQL의 `CURRENT_DATE`를 이 날짜로 바꿔 실행 |
| `query` | ✓ | 정답 SQL |
| `difficulty`, `query_type` | | 있으면 보고서에 그룹별 EX를 냄 |
| `anchor_concept_ids` | | 재료가 "개념 후보" 형식이고 이 필드가 있으면 concept 선택도 채점 |

프롬프트: user = `[질의]\n{text}\n\n[재료]\n...`. system은 `--system-prompt-file`로 고릅니다.

| 시스템 프롬프트 | 파일 | 비고 |
|---|---|---|
| TTS 프롬프트 1번 (2026-12-08 비교에 사용) | `prompts/tts_system_prompt_1.txt` | `repeat_query_test/tts_val100/requests.json`(11/18 TTS `/rag` 요청 100건 중 85건)의 `body.messages[0].content` 원문. 운영 TTS가 실제로 쓰는 문구 |
| 학습 때 문구 (기본값) | `results/adapter_eval/prompts/adapter_eval_train_system_prompt.txt` | 옵션을 주지 않으면 이 문구 |

쓴 프롬프트는 결과 폴더에 `system_prompt.txt`로 복사되고, 이어서 실행할 때 프롬프트가 다르면 멈춥니다.

## 실행 순서

`.env`에 `SANDBOX_DB_*`가 있어야 합니다. 서버 주소와 모델 이름은 명령마다 `LLM_API_URL`, `LLM_MODEL_NAME`으로 줍니다(같은 이름을 `.env`에도 둘 수 있지만 조건마다 서버가 다르니 명령에서 주는 쪽이 안전합니다).

```bash
cd precision_eval
TS=../test_set/<new>.jsonl

# 0. 테스트셋 점검 (서버 필요 없음): 형식, 기준일=DB 날짜, 정답 SQL 실행(실패·빈 결과·30초 초과), 학습셋 겹침
python3 check_testset.py $TS
#    → results/<new>/testset_check.json 의 "문제"가 비어 있는지 확인

# 1. bf16 서버가 떠 있을 때: 성능 먼저(서버 띄운 직후, prefix cache가 비어 있을 때), 그다음 품질 3회
export LLM_API_URL=http://<bf16 서버>/v1/chat/completions LLM_MODEL_NAME=<모델 이름>
python3 bench.py --testset $TS --cond bf16
for r in 1 2 3; do python3 run_quality.py generate --testset $TS --cond bf16 --run $r; done

# 2. fp8 서버로 바꾼 뒤 같은 순서로
export LLM_API_URL=http://<fp8 서버>/v1/chat/completions LLM_MODEL_NAME=<모델 이름>
python3 bench.py --testset $TS --cond fp8
for r in 1 2 3; do python3 run_quality.py generate --testset $TS --cond fp8 --run $r; done

# 3. 채점 (날짜 상관없음: CURRENT_DATE를 재료 기준일로 바꿔 실행)
python3 run_quality.py score --testset $TS --cond bf16 --all
python3 run_quality.py score --testset $TS --cond fp8 --all

# 4. 비교 보고서
python3 compare.py --testset $TS --base bf16 --targets fp8        # fp8kv도 했으면 --targets fp8 fp8kv
#    → results/<new>/compare/compare.md, compare_items.csv
```

- **품질을 3회씩 돌리는 이유:** bf16끼리도 temperature 0, 순차 실행에서 답이 1~2% 갈립니다(`repeat_query_test/settings_compare.md`). 같은 조건 회차끼리 갈리는 비율(잡음 바닥)과 bf16·fp8 사이 갈리는 비율을 비교해야 정밀도 탓인지 알 수 있습니다. 회차가 2개면 다수결이 동률일 수 있어서 3회를 권장합니다.
- **날짜:** 채점할 때 정답·모델 SQL의 `CURRENT_DATE`를 재료 기준일 리터럴로 바꿔서 실행합니다(CSV에는 원문). 기준일 당일에 채점한 것과 결과가 같으므로 bf16과 fp8을 다른 날 채점해도 됩니다.
- **입력이 긴 문항:** 입력 + max_tokens(4096)가 서버 max_model_len을 넘어 거절되면, `/tokenize`로 입력 길이를 재서 그 문항만 max_tokens를 남는 만큼으로 줄여 다시 보냅니다. 줄인 문항은 summary의 "max_tokens를 줄인 문항"에 남습니다. 두 서버의 max_model_len이 같아야 조건이 같습니다.
- **생성은 이어서 실행됩니다.** 중간에 끊겨도 같은 명령을 다시 실행하면 남은 문항만 보냅니다. 이어서 실행할 때 서버의 모델 경로가 바뀌었으면 멈춥니다.
- **bench 기본값:** 동시성 1, 4, 8, 16, 32이고 단계마다 max(4×동시성, 32)건, 총 약 290건입니다. 프롬프트는 고정한 순서로 섞어서 단계마다 새 프롬프트를 씁니다. 테스트셋이 300문항보다 작으면 같은 프롬프트를 다시 쓰게 되어 prefix cache 덕에 빨라질 수 있다고 경고합니다. 단계 시작 전에 서버에 다른 요청이 있으면 최대 2분 기다리고, 그래도 있으면 보고서에 "외부 요청 있음"으로 표시합니다.

### 1회만 빠르게 비교할 때 (2026-12-08 실행 방식)

```bash
SP=prompts/tts_system_prompt_1.txt
python3 run_quality.py generate --testset $TS --cond bf16_tts --run 1 --system-prompt-file $SP   # bf16 서버
python3 run_quality.py generate --testset $TS --cond fp8_tts  --run 1 --system-prompt-file $SP   # fp8 서버
python3 run_quality.py score --testset $TS --cond bf16_tts --run 1
python3 run_quality.py score --testset $TS --cond fp8_tts  --run 1
python3 compare.py --testset $TS --base bf16_tts --targets fp8_tts
```

회차가 1개면 잡음 바닥(같은 조건끼리 갈리는 비율)은 나오지 않습니다. 결과(`results/`)는 `.gitignore` 대상이라 커밋되지 않습니다.

## SQL 구성요소 일치 평가(CM)

저장된 생성 응답과 정답 SQL은 `python3 score_cm.py --testset "$TS" --responses "$RESP" --output-dir "$OUT"`으로 채점합니다.
문항마다 모든 구성요소의 일치 항목 수와 정답·생성 항목 수를 먼저 합산해 Precision, Recall, F1을 계산합니다.
`cm_items.jsonl`의 각 문항 `overall`에 이 항목 수와 점수를 기록합니다.

`cm_summary.json`의 대표 점수 `overall.f1`은 문항별 F1의 산술평균입니다. Precision과 Recall도 문항별로 평균해
모든 문항에 같은 가중치를 부여합니다. `micro`에는 전체 항목 수를 합산한 점수를, `components`에는 절별 점수를 남깁니다.
응답 누락, 생성 SQL 파싱 실패, 문항에서 분모가 0인 지표는 0점으로 평균에 포함합니다.
정답 SQL 파싱 실패는 문항 ID와 오류를 출력하고 채점을 중단합니다.

기본 모드 `aligned`는 하위 쿼리 블록을 대응한 뒤 비교합니다. 보조 점수는 별도 출력 폴더에 저장합니다.
`--block-matching same-depth`는 같은 절·깊이에서만 블록 위치를 무시하고,
`--block-matching ignore-position`은 깊이도 무시합니다. 두 모드 모두 `WHERE`와 `JOIN ON`을 각각 비교하며 중복 횟수도 집계합니다.
`cm_summary.json`의 `block_matching`에 모드를 기록합니다. 보조 모드의 문항별 `by_block`에는
깊이별 점수(`depth:0`, `depth:1` 등) 또는 해당 절의 통합 점수(`*`)가 들어갑니다.

## 보고서에서 볼 것

| 섹션 | 볼 것 |
|---|---|
| 1. 한눈에 보기 | EX/EM/EXPLAIN/concept의 회차 평균과 범위, 출력 길이, max_tokens 잘림 |
| 2. 답 갈림 | `bf16 vs fp8`의 SQL·EX 갈림이 `bf16 회차끼리`(잡음 바닥)보다 뚜렷이 큰지 |
| 3. 짝 비교 | EX 차이의 95% 신뢰구간에 0이 들어가는지, McNemar p. "판단용"은 정답 실행이 실패했거나 결과가 0행인 문항(EX가 의미 없음)을 뺀 것 |
| 4. 그룹별 | 긴 SQL(HARD)에서만 떨어지는지 |
| 5. 갈린 문항 | `compare_items.csv`에서 SQL을 직접 비교 |
| 6. 성능 | 동시성 1의 지연(사용자 체감)과 높은 동시성의 처리량·E2E p95(서버 용량). KV cache 최대 사용률 |

판정 기준은 결과를 보기 전에 정해 두세요. 예: "EX 하락 1%p 이내이고 신뢰구간에 0이 포함되면 동등".

## 파일

| 파일 | 역할 |
|---|---|
| `common.py` | 경로, 테스트셋 읽기, 프롬프트, 서버 정보 기록 |
| `check_testset.py` | 새 테스트셋 점검 |
| `run_quality.py` | 품질 생성(`generate`)과 채점(`score`). 채점 함수는 `scripts/eval_api_model.py`, concept 채점은 `adapter_prompt_eval/run_final_eval.py`를 그대로 씀 |
| `bench.py` | 동시성별 성능 측정 (스트리밍으로 TTFT/TPOT) |
| `compare.py` | 조건 비교 보고서 |
| `score_cm.py` | SQL 구성요소 채점 및 문항별 Macro-F1 집계 |
