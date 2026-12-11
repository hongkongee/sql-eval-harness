# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this repo is

A test-only harness for a Korean NL→SQL model over OMOP CDM 5.3 (fine-tuned 14B, served by vLLM elsewhere). It sends requests to models and services that are already running, then scores the answers. It does not train, quantize or start servers; those happen in sibling projects (`../automl-llm`, the testset builder `../../nl-sql-augment`).

Docs, reports, code comments and commit messages are written in Korean. Keep that style.

## Environment

- Python: `.venv/` (Python 3.9). Run scripts with `.venv/bin/python` or `python3` inside it.
- Each sub-project has its own `requirements*.txt`.
- `.env` holds the settings, which `scripts/eval_api_model.py` loads on import: `cp .env.example .env`.
  - `LLM_API_URL`, `LLM_MODEL_NAME`: the model endpoint
  - `RAG_API_URL`: the RAG service
  - `SANDBOX_DB_*`: the sandbox PostgreSQL DB used for EXPLAIN and EX
- Without `SANDBOX_DB_HOST`, the DB-backed checks (EXPLAIN, EM, EX) are skipped silently.
- `results/`, `test_set/`, `*.log` and `.env` are gitignored. Testsets and run outputs are not in git.

## Architecture: one shared scoring core

The original `eval_harness/` package (`python -m eval_harness.score --predictions ...`, `DATABASE_URL`, `data/testset.jsonl` with 10 items) is the legacy design described in README.md. It is not used by current work.

Current evaluations all go through **`scripts/eval_api_model.py`**. Other modules import it as `base`, and it provides:
- `call_model`, `extract_sql`
- `check_syntax` (sqlglot), `check_schema`, `check_sandbox_validity` (EXPLAIN)
- `check_em`: normalized string match
- `check_ex`: runs gold and predicted SQL and compares the rows
  - Order matters only if the gold SQL has `ORDER BY`.
  - Columns are compared by position, so extra or reordered columns fail.
  - `{{개념명}}` placeholders become `0` before execution.
- **Gold result cache** in `results/gold_cache/`
  - Keyed by DB host + gold SQL text, plus the current date when the SQL uses date functions.
  - Delete the folder if the sandbox data changes. Set `EX_GOLD_CACHE=0` to disable it.

Layers built on top of `base`:
- **`adapter_prompt_eval/`**
  - Prompt format: `[질의]` + `[재료]`.
  - `adherence.py` parses `[재료]` and assembles prompts.
  - `run_final_eval.py` parses the "개념 후보" format, where each surface term has several candidate concept_ids. It also scores concept selection: the model's concept_ids must equal gold ∪ anchors exactly.
  - `run_eval.py`: checkpoint × testset comparison.
  - `run_e2e_eval.py`: goes through the RAG service.
- **`precision_eval/`**: bf16 vs FP8 deployment comparison.
  - `common.py` wires `sys.path` to `scripts/` and `adapter_prompt_eval/`. It owns:
    - testset loading
    - the system prompt choice (`--system-prompt-file`)
    - `pin_date`: rewrites `CURRENT_DATE` to the `[재료]` line `기준일: DATE '…'`, so scoring does not depend on the run date
  - Results layout: `precision_eval/results/<testset stem>/{quality/<cond>/run<k>/, bench/<cond>/, compare/}`.
  - `run_quality.py` writes these per-item files, which are the main data for any follow-up analysis:
    - `responses.jsonl`: raw answers
    - `items.csv`: one row per item with EX, EM, concept columns and gold status `ok`/`empty`
- **`repeat_query_test/`**: determinism experiments against the production TTS service.
  - Same query repeated; batch-invariant mode; LoRA merge.
  - Each `tts_*` folder is a standalone experiment with `prepare.py → run_seq.py / run_par.py → analyze.py → report*.md`.
- **`keyword_ext_eval/`**: separate keyword-extraction evaluation (API / GLiNER / Qwen extractors). It has its own Makefile and the repo's only pytest suite.

## Common commands

```bash
# precision_eval (from precision_eval/; see precision_eval/README.md for the full order)
python3 check_testset.py ../test_set/eval_final/<set>.jsonl          # no server needed
LLM_API_URL=... LLM_MODEL_NAME=... python3 run_quality.py generate --testset $TS --cond bf16 --run 1 [--system-prompt-file prompts/tts_system_prompt_1.txt]
python3 run_quality.py score --testset $TS --cond bf16 --run 1       # or --all
python3 compare.py --testset $TS --base bf16 --targets fp8
python3 bench.py --testset $TS --cond bf16                           # latency/throughput by concurrency

# final eval of the independent testset (from adapter_prompt_eval/)
python3 run_final_eval.py generate [--limit 5]
python3 run_final_eval.py score

# keyword_ext_eval tests (from keyword_ext_eval/)
../.venv/bin/python -m pytest                                        # all
../.venv/bin/python -m pytest tests/test_extract.py::<test_name>     # single test
make help                                                            # extract / score targets
```

`generate` resumes from where it stopped. It stops if the server's model path or the system prompt changed since the earlier run.

## Testset and DB facts that affect scoring

- **Independent testset:** `test_set/eval_final/repaired_<date>_v<ver>.jsonl`, 552 items in v3.20. Fields: `text`, `input` (`[재료]`), `query`, `anchor_concept_ids`, `eval_flags`.
  - Gold SQL expands concepts with `IN (SELECT descendant_concept_id FROM concept_ancestor WHERE ancestor_concept_id IN (…))`.
  - The spec lives in `../../nl-sql-augment/docs/evalset_spec_v*.docx` and `docs/evalset_decisions.md`.
- **247 of 552 gold results are 0 rows.** EX on those cannot tell answers apart, so reports give a "판단용" EX on the remaining 305 items.
- **Sandbox `person.year_of_birth` is all 0.** It was emptied for security; production has it. Gold SQL that uses `year_of_birth` is still the correct reference, but age conditions misbehave in the sandbox.
- Long gold queries need a statement timeout above 30s. `slow_ids.json` from `check_testset.py` lists them.

## Working conventions

- Reports under `reports/` and `*/report*.md` are often hand-edited by the user in the IDE. Check `git status` and diff before overwriting or committing them.
- Ad-hoc analyses belong in a scratch location, not in the repo. Reuse `base.check_ex`, `base.check_em` and `common.pin_date` so numbers match the official scoring.
