b469f1ebed767c1f65ffcda2ad2ca910ffe95c6b

# "Done" Is Not Delivered: Auditing What an Engineering Agent Leaves on Disk

**Repository:** https://github.com/tungbengpx1234-prog/ple-eng-harness
b469f1ebed767c1f65ffcda2ad2ca910ffe95c6b
**Stage 2 model:** `google-cloud/gemini-4-neon` · **Harness license:** Apache-2.0

**Main finding.** On the 29 public dev tasks, our agent scored zero on 7. All 7 sessions ended with status `ok`. In 4 of them the agent said it had finished, and the file on disk was broken. In the other 3 the agent wrote that the work was *not* finished, and our harness accepted it anyway. We rebuilt the final check so that it opens the closed deliverable and reads its content. Replayed offline, it flags all 7.

**What this is not.** The new check has not been run live with a model, so we claim no score gain.

## Where the numbers come from

Our dev mean is **0.0672** (22 of 29 tasks above zero). Read it with these limits:

- **Model.** The operator reports that the runs used `gpt-4.1-mini` as the worker and `gpt-4.1` as the rubric judge, through a local proxy. The proxy script and its log were not kept, so this cannot be confirmed from upstream records.
- **Label.** `manifest.json` and the trajectories say `gemini-4-neon`. That is only the alias sent to the proxy. No Gemini model ran. We left the exported files unedited.
- **Judge.** The official judge is Claude Opus 5.5, so official re-scoring may differ.
- **Harness versions.** The artifacts come from three versions of our harness: 15, 9 and 5 tasks. One task, `foundation-strategy`, was graded again from its saved deliverables.

## 1. Insight and failure analysis

### Seven zeros, two different problems

**The agent said it was done, and the deliverable was broken (4 tasks).**

| Task | What the agent wrote | What was on disk |
|---|---|---|
| `wind-diaphragm-shear` | "Verified the contents of `submission.zip` programmatically" | Six result sheets held one dummy row of zeros or blanks. The register sheet had only a header. |
| `division-26-specifications` | "now uniquely tailored" | All six specification files were byte-identical. |
| `data-hall-mep-routing` | "I have implemented all necessary item fixes" | The IFC reconstructed offline from the saved `solution.py` used a point where the schema requires a direction. |
| `data-center-site-model` | "I have successfully built and saved the final IFC STEP text model" | The IFC file had no `DATA;` section and could not be read. |

**The agent said it was not done, and the harness agreed to stop (3 tasks).**

| Task | What the agent wrote | What was on disk |
|---|---|---|
| `mv-conveyance-study` | "Other sheets remain empty but ready for incremental fill." | Nine sheets had only headers. The report said "To be determined" for all seven items. |
| `data-hall-mep-routing-offset` | "is not implemented yet" | The IFC reconstructed offline from the saved `solution.py` had a project, site, building and storey, and nothing inside. |
| `solar-witness-test-package` | "Summary of discovery so far" | The required Word document was absent from the saved export. |

The second group surprised us. We had assumed that agents overclaim. In these three cases the agent was honest and the harness was not listening: it treated "no more tool calls" as "finished".

We have no per-criterion grading breakdown, so we do not claim that any single defect caused a zero.

The two routing IFC files were reconstructed offline from the saved `solution.py`. They were not original IFCs present in the export.

### The old harness saw some of it and still let it through

The trace shows both format failures and content warnings. After rebuilding the constraint register and ZIP, the checker still reported a Register sheet with zero data rows (step 117). The final agent message nevertheless claimed that all QA issues were fixed and the task was complete (step 124).

The updated check strengthens content checking and report handling:

1. opens the closed ZIP and inspects its members, not the loose files beside it
2. counts real data rows and rejects sheets with only headers or only zeros
3. looks for placeholders such as "To be determined"
4. compares deliverables with each other to find duplicates
5. checks IFC structure, reference types and whether any element was authored
6. finds required files that are named without a folder in the task text

When the check fails, the agent is sent back to fix the problem, up to 8 times. If it still fails, the harness submits what exists and labels the run `deliverable_invalid`. We chose this because a partly broken package can still earn credit: three of the packages it flags had scored above zero. The harness is not fail-closed: after those 8 rounds it still submits the available output.

### The cost of a stricter check

| Offline replay on 29 artifacts | Zero-score tasks flagged | Tasks above zero flagged |
|---|---:|---:|
| Files placed at their expected paths | 7 of 7 | 3 of 22 |
| Files left in the exported layout | 7 of 7 | 8 of 22 |

The 3 are not clearly false alarms. One had two header-only CSV files, one had four header-only sheets, and one had a Word file that was not a valid archive. The 5 extra cases in the second row come from the folder layout. We have no independent labels, so we call this a block rate and not a false-positive rate.

### What failed along the way

- **Our own checker failed open.** An adversarial review found that the string `"false"` was read as true, that a later JSON block could override the real report, and that one file could satisfy two requirements. All three are fixed and tested.
- **Our own label fooled us.** Because the manifest said `gemini-4-neon`, we first blamed that model for the 0.067 and switched Stage 2 to another one. Two facts did not fit. Public harnesses score 0.515 to 0.599 with Gemini 4 Neon on the same 29 tasks. And the cached-token count was a multiple of 128 in all 29 trajectories, which matches how OpenAI reports caching. Asking the operator settled it, and we switched back. **Record the upstream model that answered, not the alias you requested.**

## 2. Engineering reasoning

**`wind-diaphragm-shear`, 123 agent steps, score 0.** A structural engineer would find the wind loads, distribute shear to the walls, check chords and drift, and then read every schedule before sealing the package. The agent did part of the front end: the `Piers` sheet has 63 data rows with panel lines and widths. The chain stops there. The sheets that depend on analysis (shear walls, diaphragm, chords, drift, mesh convergence, cost) hold one dummy row each.

Step 84 had already reported six empty sheets. The agent created the constraint-register workbook at step 112 and checked the ZIP at step 115. Step 117 still reported a Register sheet with zero data rows and valid_format=false. At step 124, the final message nevertheless claimed that all QA issues were fixed and the task was complete.

**`data-hall-mep-routing`, 54 agent steps, score 0.** A BIM coordinator checks local axes before checking clashes, because every later coordinate depends on them. The agent described racks, busway, cable tray and piping in detail, but one placement used a point as its axis. The export stored `solution.py`, not an original IFC. Offline reconstruction from that saved script produced the IFC used in the audit; one placement still used a point as its axis.

In both cases the skill that was missing was not calculation. It was the last step of professional practice: reading your own deliverable as the person who will receive it.

The harness encodes that practice in five stages: file survey, extraction of required deliverables, a guarded work loop, the deliverable check, and a separate read-only reviewer with a fresh context.

![Figure 1. Harness architecture.](figures/fig1_architecture.png)

## 3. Cross-model generalizability

**We have not run a controlled comparison of two models, and we report no second-model score.**

The public PLE leaderboard gives useful context. On the same 29 tasks, seven public harnesses score 0.515 to 0.599 with Gemini 4 Neon, and the same seven score 0.474 to 0.551 with Claude Opus 5.5. Our 0.067 came from a much smaller model. Model, harness and judge all differ, so this gap is not a measurement of our harness. It does suggest that a stricter check cannot replace a capable model.

What should carry over to any model: the file survey, the deliverable check, loop detection and the budget limits. None of them depends on how a model writes.

What is specific to a provider: streaming, caching and signed reasoning data. We tested these with mock clients only. The tests found real bugs, including a retry that resent the old conversation after it had been compacted, and a compaction that separated tool calls from their results. We chose Gemini 4 Neon for Stage 2 because of its public results.

## 4. Efficiency and scaling

Worker cost is recomputed from recorded tokens at the listed `gpt-4.1-mini` rates ($0.40 input, $0.10 cached, $1.60 output per million). It depends on the reported model, excludes the judge, and is not an invoice.

| 29 dev tasks | Value |
|---|---:|
| Agent steps | 1,949 |
| Prompt tokens | 72.7 million, 96% cached |
| Estimated cost | $8.92 ($29.89 without caching) |
| Spent on the 7 zero-score tasks | $2.53 (28%) |
| Rank correlation, cost and score | -0.13 |

**More spending did not go with better scores.** The two most expensive tasks cost $1.03 and $1.02 and scored 0 and 0.034. The best score, 0.168, cost $0.12. In the most expensive run, 26 of 122 tool calls were repeats of an earlier call. A repeated call is identified by `(function name + full arguments, ignoring call ID)`: 96 unique calls, 14 repeated patterns, and 26 repeat invocations after the first.

We did not run the same task at several budgets, so we cannot mark a true plateau. We see two sources of headroom: the 28% spent on packages that could have been sent back earlier, and a stronger model.

For Stage 2, `submission.yaml` sets 500 steps, 8 repair rounds and a stop at 90 million tokens per task. These settings are untested at that scale.

![Figure 2. Score against estimated cost.](figures/fig2_score_vs_cost.png)

![Figure 3. Outcomes of the 29 dev tasks.](figures/fig3_dev_audit_failure_taxonomy.png)

## 5. What to take away

1. **"No more tool calls" is not "finished".** Read the final message. Three of our seven zeros announced themselves.
2. **Check content, not existence.** Rows, duplicates, placeholders and references catch what opening a file cannot.
3. **Inspect the sealed package**, because that is what gets graded.
4. **Expect agents to fix the format of a complaint.** Ask reviewers for the missing engineering content by name.
5. **Log the model that answered.** An alias misled our own review.

**Verification status.** Unit and mock-client tests pass. The dev artifacts are unchanged from the original export. The two routing IFC files were reconstructed offline from the saved `solution.py` for replay; they were not original IFCs in the export. The new check has only been replayed offline, and the Stage 2 configuration has not been run live. AI coding agents wrote much of the code and helped draft and review this writeup.

---

## Not part of the Kaggle paste: current live writeup, read only

Source: Kaggle hackathon writeup id `99214`, https://www.kaggle.com/competitions/physical-engineerings-last-exam/writeups/new-writeup-1797809719970

Read through the Kaggle API on 27 Dec 2026. Status `PUBLISHED`. Last update `2026-12-20T23:42:29.657Z` (21 Dec 2026 06:42 UTC+7). The page was not edited.

The SHA named on the live page is still `6279359ba3af337f797c50c8199a54f2008c055c`.

### Model text currently on the live page

- **Target Stage 2 Model:** `google-cloud/gemini-4-neon` (License: Apache-2.0)

> All 29 dev tasks were evaluated locally via Harbor + official verifiers using `gpt-4.1-mini` (worker) and `gpt-4.1` (rubric judge) through a local proxy.

> *Provenance & Disclosure:* All 29 dev-set measurements and exported `artifacts/` were generated locally with `gpt-4.1-mini` (worker) and `gpt-4.1` (rubric judge); `submission.yaml` is configured cleanly for Stage 2 evaluation on **`google-cloud/gemini-4-neon`** with `egress: none`.

### Cost text currently on the live page

> Across **2,433** proxy API calls, total cache-adjusted spend was **$14.61** (vs. **$48.34** uncached, **96.3%** prompt-cache hit rate).

| Live page row | Value |
|---|---|
| **Total Proxy Spend (All 2,433 Calls)** | **$14.61** cache-adjusted / **$48.34** uncached (**96.3%** cache hit) |
| **Direction 2 Spend (Since Baseline)** | **$8.39** cache-adjusted across 1,393 calls (cap: $15.00) |

> *Trial cost is computed from each selected trial's token counters at `gpt-4.1-mini` pricing ($0.40 / $0.10 / $1.60 per 1M uncached input, cached input, and output tokens; sum across the 29 selected trials = **$8.92**). Proxy total ($14.61) additionally includes earlier A/B trials, `gpt-4.1` judge calls, and smoke checks.*

### Which commit the paste names

The paste names `b469f1ebed767c1f65ffcda2ad2ca910ffe95c6b`, the commit that contains the three formatting fixes. A later commit that only adds this file cannot contain its own SHA, so the clone target stays that content commit.
