# PLE Physical-Engineering Agent Harness

An open-source, Apache-2.0 autonomous agent harness for **Google — Agent Harness on Physical-Engineering's Last Exam (PLE)**, built on top of the official `custom-openai` WebSocket protocol bridge (`taskbridge.py`).

## Architecture

```
task frame (WebSocket / taskbridge.py)
   │
   ├─► Phase 1: Deterministic Workspace Survey (tools/survey.py)
   │     Inventories files, sizes, extensions, and MCP tool catalog before Turn 1.
   │
   ├─► Phase 2: Deliverable Contract Extraction (verify/deliverables.py)
   │     Parses required output paths & formats from the task instruction.
   │
   ├─► Phase 3: Guarded Engineering Work Loop (harness.py + tools/guards.py)
   │     • Multi-provider streaming (Chat Completions + Responses API fallback)
   │     • Prompt caching (Claude) + automatic context compaction
   │     • Bounded head+tail tool output truncation (TOOL_RESULT_CHARS)
   │     • LoopBreaker (identical calls, 2-step cycles, repeated tool errors)
   │     • BudgetGuard (wall-time reserve, step cap, USD cost cap)
   │
   ├─► Phase 4a: Structured Deliverable Gate (verify/deliverables.py)
   │     Validates every expected file exists, is non-empty, and passes format
   │     integrity checks (.docx, .xlsx, .pdf, .ifc, .zip, .json, .csv, .py).
   │
   ├─► Phase 4b: Independent Fresh-Context QA Verifier (verify/verifier.py)
   │     Fresh context + read-only tools; independently recomputes physics/units
   │     and audits hard constraints. Any defect triggers worker fix + re-verify.
   │
   └─► Phase 5: Telemetry & Done Frame (telemetry.py)
         Logs tokens, cached tokens, locked Stage 2 USD cost, phase timings,
         and standardized failure categories for automated Pareto & breakdown plots.
```

## Switching Between Local Dev Models and Stage 2 Google Cloud Models

No code changes are required to switch models — only `model_api` in `submission.yaml`:

- **Stage 2 Default (Performance Frontier):** `model_api: google-cloud/gemini-4-neon`
- **Stage 2 Pareto Cost-Efficient Option:** `model_api: google-cloud/gemini-4-hydrogen`
- **Local Dev Runs (OpenAI):** set `model_api: openai/gpt-4.1-mini` (or `openai/gpt-6-astra`) and pass `--env-file` containing `OPENAI_API_KEY=...` stored **outside** this repository. Switch `model_api` back to `google-cloud/<id>` before committing for Stage 2.

This checkout's `submission.yaml` sets `model_api: google-cloud/gemini-4-neon` for Stage 2 hidden evaluation. Token-cap, transport, and Gemini `thought_signature` handling live in `harness.py` and are unchanged by this provenance correction.

## Dev Artifacts, Provenance, and Cost

The operator reports that the 29 dev runs used GPT-4.1-mini as worker and GPT-4.1 as rubric judge through a local alias proxy. This mapping has not been independently verified from retained upstream request logs or receipts. Costs are recomputed worker-only estimates at the stated GPT-4.1-mini rates, conditional on that reported mapping; they exclude judge usage and are not an invoice.

The original proxy start command (secrets redacted) was:

```bash
MODEL_PROXY_KEY=[REDACTED] PROXY_TARGET_MODEL=gpt-4.1-mini PROXY_JUDGE_MODEL=gpt-4.1 \
  uv run python /tmp/ple_openai_proxy.py > /tmp/ple_proxy.log 2>&1
```

That command was recorded as running on 2026-12-20 08:27Z–09:36Z. The original proxy script, runtime logs, and upstream receipts are not retained.

`artifacts/manifest.json` and each `artifacts/*/trajectory.json` still record the alias `google-cloud/gemini-4-neon` / `gemini-4-neon`. That string is only the model alias sent to the local proxy. Those files were left untouched on purpose: artifact trajectories and `manifest.json` are not hand-edited. Scores, `ended` values, and token counts in those files remain the source of truth; only the recorded model name is the proxy alias.

Worker token totals from `artifacts/*/trajectory.json` `final_metrics` (manifest has no per-task token fields): **72,679,762** prompt tokens, of which **69,870,336** were cached and **2,809,426** were uncached, plus **508,827** completion tokens. Judge tokens are not stored in the trajectories, so the costs below are worker-only estimates.

Standard OpenAI `gpt-4.1-mini` prices used for the 29-task writeup, conditional on the reported mapping (USD per 1M tokens):

| Token class | Rate |
|---|---|
| Uncached input | $0.40 |
| Cached input | $0.10 |
| Output | $1.60 |

Formula:

```
cache_adjusted_usd = ((prompt - cached) * 0.40 + cached * 0.10 + completion * 1.60) / 1_000_000
uncached_usd       = (prompt * 0.40 + completion * 1.60) / 1_000_000
```

Estimated 29-task worker-only totals, conditional on the reported mapping: **$8.92** cache-adjusted, **$29.89** if every prompt token is billed as uncached input, and **$2.53** on the 7 zero-score tasks. These figures exclude judge usage and are not an invoice. See [docs/PROVENANCE.md](docs/PROVENANCE.md) for the per-task table and [WRITEUP.md](WRITEUP.md) for the writeup. Figures are regenerated with `python3 scripts/make_figures.py`.

## Configuration (`submission.yaml` `env`)

| Variable | Default | Purpose |
|---|---|---|
| `COMPACT_AT_TOKENS` | `150000` | Prompt token threshold to trigger context compaction |
| `MAX_OUTPUT_TOKENS` | `32000` | Maximum completion tokens per turn |
| `MAX_STEPS` | `80` (Round 2 `submission.yaml`: `500`) | Hard step ceiling per task |
| `MAX_VERIFY_ROUNDS` | `2` | Maximum independent verification rounds |
| `MAX_TASK_BUDGET_USD` | `15.0` (Round 2 `submission.yaml`: `45.0`) | Soft warning at 80%, clean wrap-up at 100% |
| `MAX_DELIVERABLE_NUDGES` | `3` (Round 2 `submission.yaml`: `8`) | Deliverable-gate nudges before the run ends with internal label `deliverable_invalid` |
| `MAX_TASK_TOKENS` | `90000000` | Per-task clean stop when input + output + cache tokens reach this cap (`0` disables) |
| `TOOL_RESULT_CHARS` | `24000` | Head+tail truncation cap for tool outputs |
| `FINISH_MARGIN_SEC` | `600` | Time reserve for clean final summary (scaled on short tasks) |
| `ENABLE_SURVEY` | `1` | Toggle Phase 1 deterministic workspace survey |
| `ENABLE_DELIVERABLE_CHECK` | `1` | Toggle Phase 4a container-side deliverable validation |
| `ENABLE_VERIFIER` | `1` | Toggle Phase 4b independent fresh-context QA verifier |

## Testing & Verification

```bash
# Run unit & WebSocket integration tests
uv run pytest -v

# Validate submission spec & run kit check (from research/repos/ple)
cd ../research/repos/ple
uv run python -m kit check ../../harness --no-smoke
```

## License

The harness code of this project is licensed under the Apache License 2.0 — see [LICENSE](LICENSE). That license applies only to our harness code and does not extend to the benchmark environment data or other third-party material in `artifacts/`.

These files were exported from PLE development environments and include third-party samples and run-generated state. They are stored under `artifacts/`, including `wiki_dump.sql`, `nextcloud.db`, and all files in the `.apps_data/` directories. Source: **Physical-Engineering's Last Exam (PLE), published by Google**: [google/physical-engineerings-last-exam](https://huggingface.co/datasets/google/physical-engineerings-last-exam). The PLE dev tasks are licensed under [Creative Commons Attribution 4.0 International (CC BY 4.0)](https://creativecommons.org/licenses/by/4.0/). The files here are the state exported after evaluation runs and may differ from the original dataset. Default application samples and other third-party material within that environment retain their original licenses.

See the [Hugging Face dataset card and its access terms](https://huggingface.co/datasets/google/physical-engineerings-last-exam) and the [Kaggle competition rules](https://www.kaggle.com/competitions/physical-engineerings-last-exam/rules) for restrictions on access, redistribution, and use, and see [Third-party data notice](licenses/LICENSE.md) for the full attribution. This attribution does not grant additional rights to the data.
