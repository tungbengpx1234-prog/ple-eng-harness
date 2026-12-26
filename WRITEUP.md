# Catching Completion Illusions: Post-ZIP Deliverable Verification for Physical-Engineering Agents

- **Repository:** `https://github.com/tungbengpx1234-prog/ple-eng-harness`, branch `cursor/part-a-provenance-cost-fix-849b` (off `grok/part-a-checker-writeup` at `75772f13`; not merged to `main`, not submitted to Kaggle)
- **Harness License:** Apache-2.0
- **Target Stage 2 Model (`submission.yaml`):** `google-cloud/gemini-4-neon`
- **Provenance:** The 29 local dev artifacts in `artifacts/` were executed through a local OpenAI-compatible proxy with worker `PROXY_TARGET_MODEL=gpt-4.1-mini` and rubric judge `PROXY_JUDGE_MODEL=gpt-4.1`. They score **0.067** (`0.0672` mean; **22/29** nonzero, **7/29** zero). The `gemini-4-neon` string recorded in `artifacts/manifest.json` and each `trajectory.json` is only the model alias sent to that local proxy, **not** a real Gemini/Vertex execution. Original proxy start command (from the local terminal log, secrets redacted): `MODEL_PROXY_KEY=[REDACTED] PROXY_TARGET_MODEL=gpt-4.1-mini PROXY_JUDGE_MODEL=gpt-4.1 uv run python /tmp/ple_openai_proxy.py > /tmp/ple_proxy.log 2>&1` (2026-12-20 08:27Z–09:36Z). The proxy script and runtime log no longer exist on disk, so the upstream credential variable name is not directly logged (the environment had an OpenAI API key and no Vertex credentials). `manifest.json` and the trajectory files were left byte-identical to `75772f13` on purpose: artifact files are not hand-edited, so the recorded alias remains even though the worker was `openai/gpt-4.1-mini`. They do **not** all come from one harness version. The top-level `manifest.json` field `harness.commit` is `e8d7ba8`, but the per-task `run` field maps to **three harness versions**:
  - **15 tasks** from the harness code shared by `28ecacc` and `e8d7ba8`: `batch-1` (5), `batch-2` (3), `batch-2b` (1), `single3-engineers-estimate-check` (1), `batch-openproject-solar` (2), `batch-openproject-util` (3).
  - **9 tasks** from `full-29-v2`, harness `0144f4f`.
  - **5 tasks** from `ab-v2-check`, harness `2189c4c`.
  - One task, `foundation-strategy`, is recorded as `ended: "ok; graded again from its deliverables"`; the other 28 are `ended: "ok"`.
  - The upgraded checker (`verify/deliverables.py`, blob `c6f47efcce1a8a85738fefa93ca386f5be6fafa4`) has **not been re-run live with a model**. Checker metrics below come from offline replay on these 29 artifacts.

> **Headline Finding:** On Physical-Engineering's Last Exam (PLE), the prior harness ended every one of the **7 zero-score tasks** with `ended: "ok"`. Those 7 tasks fall into two groups. In **4**, the final message reports the work done while the deliverable on disk is broken. In **3**, the final message itself says the work is unfinished, and the harness still returned `ok`. These 7 tasks consumed **$2.53 (28.3%)** of the **$8.92** total cache-adjusted `gpt-4.1-mini` worker spend. Replaying the post-ZIP content checker (`verify/deliverables.py`) offline flags **7/7 (100%)** of the zero-score artifacts, with a **nonzero-task block rate** of **3/22 (13.6%)** under normalized layout (`PLE_PLACE_EXPECTED=1`) and **8/22 (36.4%)** under raw layout (`PLE_PLACE_EXPECTED=0`). These rates are not a verified false-positive rate: score > 0 does not prove artifact validity, and no separate ground-truth false-positive labels exist.

---

## 1. Insight & Failure Analysis: Why the Old Harness Returned "ok" on Broken or Unfinished Work

Auditing all **29** dev artifacts exposed a failure mode we call **completion illusions**: the harness accepts the end of the agent session (`ended: "ok"`) without establishing that the graded deliverable is complete. The 7 zero-score tasks split by what the agent actually wrote in `final_message.md`.

### Group A — Reported done, but the deliverable is broken (4 tasks)

| Task | Agent steps / Cost* | Final message (`final_message.md`) | Defect caught by the new checker | Why the old harness passed it |
| :--- | ---: | :--- | :--- | :--- |
| `wind-diaphragm-shear` | 123 / $1.03 | "I fixed all issues from the QA review" and "Verified the contents of `submission.zip` programmatically" | `lateral_schedule.xlsx` had 6 tabs (`ShearWalls`, `Diaphragm`, `Chords`, `Drift`, `Convergence`, `Cost`) with dummy all-zero rows; `constraint_register.xlsx` had a header-only `Register` tab | Checked file existence and `openpyxl` open, not non-dummy data rows |
| `division-26-specifications` | 127 / $0.94 | "All six specification section .docx files are now uniquely tailored" | All 6 `.docx` files in `submission.zip` (`26_51_00`, `26_24_13`, `26_20_00`, `26_05_73`, `26_32_15`, `26_36_23`) were byte-identical duplicates | Validated each `.docx` alone; never checked for duplicate deliverables |
| `data-hall-mep-routing` | 54 / $0.22 | Opens with "I have implemented all necessary item fixes into the model script solution.py" and lists rack rotations and overhead routing | `model.ifc` from `solution.py` failed STEP schema: `IfcAxis2Placement3D #20` wired `Axis` to `IFCCARTESIANPOINT #19` instead of `IfcDirection` | `ifcopenshell.open()` opened the malformed STEP file without type checks |
| `data-center-site-model` | 38 / $0.09 | "I have successfully built and saved the final IFC STEP text model" | `model.ifc` was unreadable, missing the STEP `DATA;` section | Accepted non-empty file existence without STEP structure validation |

### Group B — Self-declared unfinished, yet the harness returned ok (3 tasks)

| Task | Agent steps / Cost* | What the final message admits | Defect caught by the new checker | Why the old harness passed it |
| :--- | ---: | :--- | :--- | :--- |
| `mv-conveyance-study` | 60 / $0.15 | "Other sheets remain empty but ready for incremental fill." then "Next steps to fully comply:" and a list of remaining steps, ending "Shall I proceed with the next steps of detailed tabulation and numeric fill-in?" | `conveyance_study.xlsx` had an empty `Sheet` (0 cells); `conveyance_study_report.md` kept "To be determined" | Did not inspect every sheet inside the closed ZIP or block placeholders |
| `data-hall-mep-routing-offset` | 31 / $0.04 | "the full spatial rebuild and overhead MEP routing is not implemented yet." and "Further work is needed to achieve full routing, connectivity, clash and code compliance gates." | `model.ifc` (~600 B) was an empty spatial stub with zero authored elements | Syntax open passed on empty `IfcProject/Site/Building/Storey` skeleton |
| `solar-witness-test-package` | 43 / $0.07 | Opens with "Summary of discovery so far:" and ends with a planned "Next action:" rather than a completed package | `Municipal_Witness_Test_Package.docx` was never created | Bare filename without directory prefix missed old path regex (0 expected files) |

**Costs use standard OpenAI `gpt-4.1-mini` pricing on recorded `trajectory.json` worker tokens: $0.40 / 1M uncached input, $0.10 / 1M cached input, $1.60 / 1M output. Agent steps exclude the initial user step. Rubric-judge (`gpt-4.1`) tokens are not recorded in the trajectories.*

In Group B the agent said the work was incomplete, and the session still ended `ok`.

### Gaps Addressed by the New Checker

1. **Existence vs. completion:** Header-only Excel sheets, all-zero dummy tables, 600-byte IFC stubs, and byte-identical `.docx` copies all pass `os.path.exists()` and basic library opens.
2. **Archive members vs. loose files:** The upgraded checker validates the members of the closed `submission.zip` directly, rather than only loose files beside it.
3. **Checker parsing bugs:** Adversarial review caught three subtle bugs in earlier checker drafts: string `"false"` coerced via `bool()` to `True`; trailing unmarked JSON overriding a `DELIVERABLE_REPORT:` marker; and one file satisfying two expected paths sharing a basename. The checker now enforces strict JSON booleans/integers, rejects conflicting or broken markers, requires one-to-one expected-to-actual mapping, and treats `checked=false` as a block.
4. **Input-path noise:** Bare words like "output" (e.g., "network output schema") previously matched input files. Filtering Turn-0 workspace files and tightening context rules removed input false positives while catching bare filenames like `Municipal_Witness_Test_Package.docx`.

### Offline Replay & Nonzero-Task Block Rate

Replaying `verify/deliverables.py` (blob `c6f47efcce1a8a85738fefa93ca386f5be6fafa4`) across all 29 artifacts (executing `solution.py` only for the two routing tasks whose archive stored the script rather than the IFC—not a model run) yields:

- **Zero-score recall:** **7/7 (100%)** blocked in both layouts (`29/29 checked=true`).
- **Normalized nonzero-task block rate (`PLE_PLACE_EXPECTED=1`):** **3/22 (13.6%)** nonzero tasks blocked. All 3 normalized blocks had structural defects:
  - `data-hall-device-takeoff` (0.0174): `locations.csv` and `bom.csv` were header-only (<2 non-empty rows).
  - `seismic-diaphragm-shear` (0.1176): `seismic_calculations.xlsx` had 4 header-only tabs (`DIAPHRAGM_FORCES`, `WALL_FORCES`, `PARAPET_ANCHORAGE`, `CHORD_FORCES`).
  - `pre-application-capacity-response` (0.1538): `ALN-108_PreApplication_Response.docx` was not a valid ZIP/`.docx` archive, though the rubric judge awarded partial credit.
- **Raw layout nonzero-task block rate (`PLE_PLACE_EXPECTED=0`):** **8/22 (36.4%)** blocked. The 5 extra raw blocks (`engineers-estimate-check`, `fire-solve-convergence`, `footing-settlement-verification`, `les-mesh-resolution`, `solar-supplemental-review`) reflect `filesystem/` layout differences rather than the expected path. No separate ground-truth false-positive labels exist.

**Limitation:** The checker passes its unit tests, but has **not been re-run live with a model**, so no live score gain is claimed.

---

## 2. Engineering Reasoning: Agent Trajectory vs. Licensed PE Workflow

Two zero-score trajectories, compared with a licensed PE review:

- **`wind-diaphragm-shear` (Structural, 123 agent steps, $1.03, score 0.0000):** A structural PE computes wind loads, distributes diaphragm shear to walls, checks chords and drift, and verifies every schedule tab is populated before zipping. The agent spent 123 agent steps and responded to a QA nudge by regenerating `constraint_register.xlsx`, yet the package still had a header-only `Register` tab and 6 dummy all-zero sheets in `lateral_schedule.xlsx`. The recorded score is **0.0000**.
- **`data-hall-mep-routing` (Mechanical/BIM, 54 agent steps, $0.22, score 0.0000):** A BIM engineer routing overhead piping, busway, and cable tray verifies valid 3D placement frames. The agent generated `model.ifc` via `solution.py`. The file has `IfcAxis2Placement3D #20` referencing an `IFCCARTESIANPOINT` instead of an `IfcDirection` for `Axis`. The recorded score is **0.0000**. No per-criterion grading breakdown is available, so this writeup does not attribute the zero to one specific check.

`ple-eng-harness` encodes the PE review loop into five stages over the PLE TaskBridge WebSocket protocol (`serve.py`, `taskbridge.py`):

1. **Turn-0 Survey (`tools/survey.py`):** Inventories files, extensions, and MCP tools before Turn 1 at zero token cost.
2. **Deliverable Contract Extraction (`verify/deliverables.py`):** Parses required output paths while excluding Turn-0 inputs.
3. **Guarded Work Loop (`harness.py`, `tools/guards.py`):** Streams tool calls with head+tail clipping (`TOOL_RESULT_CHARS=24000`), compaction (`COMPACT_AT_TOKENS=150000`), loop breaking, and step/time/budget/token guards.
4. **Deliverable Gate (`verify/deliverables.py`):** Audits closed ZIPs, STEP reference types, authored IFC elements, Excel data rows, `.docx` uniqueness/validity, and placeholders, and nudges the worker on failure. When the nudge limit is exhausted and the gate still fails, the harness does **not** discard the submission: `_worker_loop` ends the run and submits what is on disk, recording the internal telemetry label `deliverable_invalid`. That is intentional, because a partly broken deliverable can still earn partial credit.
5. **Independent Read-Only QA Verifier (`verify/verifier.py`):** Fresh-context pass checking units and hard constraints before `done`.

![Figure 1: five-stage ple-eng-harness architecture with the post-ZIP deliverable gate.](figures/fig1_architecture.png)

---

## 3. Cross-Model Generalizability

No live cross-model comparison across the 29 dev tasks has been run. All 29 committed artifacts were generated by the local proxy worker `openai/gpt-4.1-mini` (rubric judge `openai/gpt-4.1`) on the prior harness versions listed above. No second-model scores are reported. The `gemini-4-neon` alias in `manifest.json` and the trajectories is not evidence of a Gemini run.

On this branch, `submission.yaml` sets `model_api` to `google-cloud/gemini-4-neon` for Stage 2 hidden evaluation. That Stage 2 target has not been re-run live against these 29 artifacts in this revision. `harness.py` is unchanged from `75772f13`, so the previously verified token-cap, transport, and Gemini `thought_signature` behavior remains in the harness. Claude-specific mock-client tests remain in the suite as transport coverage; they are not a Stage 2 model claim.

Harness defenses split into **model-agnostic** layers (Turn-0 survey, post-ZIP deliverable gate, STEP/XLSX/DOCX content checks, loop breaker, budget and token guards) and **model-sensitive** transport layers (streaming completions/responses fallback, lazy `mcp_find`/`mcp_call` catalog, prompt-cache breakpoints).

---

## 4. Efficiency & Scaling

Across all **29** recorded trajectories (`artifacts/*/trajectory.json`). `manifest.json` stores scores, `ended` values, and run ids, but not per-task token counts, so token totals are read from each trajectory's `final_metrics`:

- **Steps:** **1,949 agent steps**, counting only steps whose `source` is `agent`. The 29 `trajectory.json` files contain **1,978** steps in total, and `final_metrics.total_steps` sums to 1,978, because each trajectory also stores its initial user step (29 user steps).
- **Tokens:** **72,679,762** prompt tokens (**2,809,426** uncached + **69,870,336** cached = **96.13%** cache hit rate) and **508,827** completion tokens.

Standard OpenAI `gpt-4.1-mini` prices (USD per 1M tokens), matching the public OpenAI rate card and `telemetry.py`:

| Token class | USD / 1M tokens |
| :--- | ---: |
| Uncached input | **$0.40** |
| Cached input | **$0.10** |
| Output | **$1.60** |

```
cache_adjusted_usd = ((prompt_tokens - cached_tokens) * 0.40
                      + cached_tokens * 0.10
                      + completion_tokens * 1.60) / 1_000_000
uncached_usd       = (prompt_tokens * 0.40 + completion_tokens * 1.60) / 1_000_000
```

Component totals: uncached input **$1.123770**, cached input **$6.987034**, output **$0.814123**, summing to **$8.924927** cache-adjusted. Billing every prompt token at the uncached input rate gives **$29.886028**.

| Metric (29 Dev Tasks, `gpt-4.1-mini` worker, prior harness) | Verified Value |
| :--- | :--- |
| Mean Score / Nonzero Mean / Peak | **0.0672** / **0.0886** (22/29) / **0.1683** (`fire-test-validation-memo`) |
| Zero-Score Tasks | **7/29 (24.1%)** |
| `gpt-4.1-mini` Spend (cached vs. uncached) | **$8.92** vs. **$29.89** (**-70.1%** from 96.13% caching) |
| Spend on 7 Zero-Score Tasks | **$2.53** (**28.3%** of total spend) |
| Cache-adjusted cost / sum of scores | **$4.58** (`$8.924927 / 1.949783`) |
| Cache-adjusted cost / mean score | **$132.74** (`$8.924927 / 0.067234`) |
| Spearman rank correlation, cost vs. score (29 tasks) | **-0.13** |

The Spearman rank correlation between cache-adjusted `gpt-4.1-mini` cost and official score is **-0.13** over the 29 tasks (`-0.1255` unrounded). No clear relationship is visible. The two most expensive tasks, `wind-diaphragm-shear` (**$1.03**, 123 agent steps) and `lv-cable-sizing` (**$1.02**, 125 agent steps), scored **0.0000** and **0.0343**. The top scoring task, `fire-test-validation-memo` (**0.1683**), cost **$0.12** over 40 agent steps. `division-26-specifications` remains a high-cost zero at **$0.94** over 127 agent steps.

Per-task cache-adjusted worker costs (exact formula above; table shows cents):

| Task | Score | Prompt | Uncached | Cached | Output | Cost |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: |
| `backfeed-energization-reply` | 0.0984 | 522,374 | 35,206 | 487,168 | 3,960 | $0.07 |
| `cooling-water-flush-plan` | 0.0194 | 8,670,970 | 186,106 | 8,484,864 | 50,424 | $1.00 |
| `data-center-site-model` | 0.0000 | 469,147 | 35,099 | 434,048 | 19,734 | $0.09 |
| `data-hall-device-takeoff` | 0.0174 | 1,334,435 | 88,995 | 1,245,440 | 5,964 | $0.17 |
| `data-hall-mep-routing` | 0.0000 | 1,211,082 | 44,746 | 1,166,336 | 51,661 | $0.22 |
| `data-hall-mep-routing-offset` | 0.0000 | 175,219 | 28,403 | 146,816 | 5,753 | $0.04 |
| `division-26-specifications` | 0.0000 | 8,067,851 | 258,955 | 7,808,896 | 33,460 | $0.94 |
| `emergency-spillway-check` | 0.1351 | 1,288,158 | 88,798 | 1,199,360 | 9,042 | $0.17 |
| `engineers-estimate-check` | 0.0870 | 376,625 | 44,593 | 332,032 | 7,053 | $0.06 |
| `eor-review-corrections` | 0.0275 | 4,590,293 | 202,197 | 4,388,096 | 14,246 | $0.54 |
| `fill-compaction-acceptance` | 0.0463 | 498,279 | 41,831 | 456,448 | 14,520 | $0.09 |
| `fire-solve-convergence` | 0.1473 | 1,147,140 | 84,868 | 1,062,272 | 24,912 | $0.18 |
| `fire-test-validation-memo` | 0.1683 | 759,422 | 80,382 | 679,040 | 12,277 | $0.12 |
| `footing-settlement-verification` | 0.1129 | 1,081,588 | 72,692 | 1,008,896 | 14,786 | $0.15 |
| `foundation-strategy` | 0.0375 | 6,190,393 | 108,345 | 6,082,048 | 32,953 | $0.70 |
| `frame-extension-method` | 0.1621 | 2,092,164 | 73,604 | 2,018,560 | 22,865 | $0.27 |
| `heat-rejection-life-cycle-cost` | 0.1357 | 2,512,797 | 139,805 | 2,372,992 | 30,297 | $0.34 |
| `landscape-sheet-revision` | 0.0779 | 421,021 | 43,805 | 377,216 | 6,593 | $0.07 |
| `les-mesh-resolution` | 0.1098 | 410,738 | 64,498 | 346,240 | 2,946 | $0.07 |
| `lv-cable-sizing` | 0.0343 | 9,132,345 | 158,521 | 8,973,824 | 36,545 | $1.02 |
| `mv-conveyance-study` | 0.0000 | 1,116,261 | 83,941 | 1,032,320 | 10,683 | $0.15 |
| `permission-to-operate-memo` | 0.0682 | 741,591 | 57,303 | 684,288 | 5,022 | $0.10 |
| `pre-application-capacity-response` | 0.1538 | 1,168,766 | 67,326 | 1,101,440 | 5,724 | $0.15 |
| `roof-deck-design` | 0.0143 | 4,872,594 | 115,858 | 4,756,736 | 26,204 | $0.56 |
| `seismic-diaphragm-shear` | 0.1176 | 1,865,845 | 102,645 | 1,763,200 | 11,839 | $0.24 |
| `shoring-design-verification` | 0.0492 | 1,751,394 | 86,754 | 1,664,640 | 6,278 | $0.21 |
| `solar-supplemental-review` | 0.1299 | 835,140 | 70,724 | 764,416 | 8,490 | $0.12 |
| `solar-witness-test-package` | 0.0000 | 468,875 | 47,371 | 421,504 | 2,540 | $0.07 |
| `wind-diaphragm-shear` | 0.0000 | 8,907,255 | 296,055 | 8,611,200 | 32,056 | $1.03 |

Round 2 limits in `submission.yaml` are `MAX_STEPS=500`, `MAX_TASK_BUDGET_USD=45`, and `MAX_DELIVERABLE_NUDGES=8`, plus a per-task stop at `MAX_TASK_TOKENS=90000000` that counts input, output, and cache tokens. These limits are for Round 2, whose model spend is paid by Google. They are not for trial runs paid with our own funds.

![Figure 2: 29-task dev score vs. cache-adjusted gpt-4.1-mini worker cost.](figures/fig2_score_vs_cost.png)

![Figure 3: 29-task outcome breakdown, splitting the 7 zero-score tasks into reported-done and self-declared-unfinished groups.](figures/fig3_dev_audit_failure_taxonomy.png)

Figures are regenerated by `scripts/make_figures.py` from `artifacts/manifest.json` and `artifacts/*/trajectory.json`.

---

## 5. Verification Status & Provenance

- **Unit tests:** mock-client tests only; no paid model call was made for this revision.
- **Model status:** `google-cloud/gemini-4-neon` is configured in `submission.yaml` for Stage 2. This revision does not claim a live Gemini/Vertex run of the 29 dev artifacts.
- **Artifacts:** unchanged from `75772f13` / `6279359`. Worker model was `openai/gpt-4.1-mini` via local proxy; rubric judge was `openai/gpt-4.1`. `manifest.json` still shows `google-cloud/gemini-4-neon` because that alias was sent to the proxy and the artifact files were not hand-edited (**0.0672** mean).
- **Harness:** `harness.py` is byte-identical to `75772f13`.
- **Branch status:** changes are on `cursor/part-a-provenance-cost-fix-849b`. They are not merged to `main` and not submitted to Kaggle.
