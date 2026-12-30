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

## Configuration (`submission.yaml` `env`)

| Variable | Default | Purpose |
|---|---|---|
| `COMPACT_AT_TOKENS` | `150000` | Prompt token threshold to trigger context compaction |
| `MAX_OUTPUT_TOKENS` | `32000` | Maximum completion tokens per turn |
| `MAX_STEPS` | `80` | Hard step ceiling per task |
| `MAX_VERIFY_ROUNDS` | `2` | Maximum independent verification rounds |
| `MAX_TASK_BUDGET_USD` | `15.0` | Soft warning at 80%, clean wrap-up at 100% |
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
