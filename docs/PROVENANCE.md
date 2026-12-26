# Provenance and worker-cost estimates

The operator reports that the 29 dev runs used GPT-4.1-mini as worker and GPT-4.1 as rubric judge through a local alias proxy. This mapping has not been independently verified from retained upstream request logs or receipts. Costs are recomputed worker-only estimates at the stated GPT-4.1-mini rates, conditional on that reported mapping; they exclude judge usage and are not an invoice.

## Proxy command

Original proxy start command, moved from the previous `WRITEUP.md` at `2b21cccc` (secrets redacted):

```bash
MODEL_PROXY_KEY=[REDACTED] PROXY_TARGET_MODEL=gpt-4.1-mini PROXY_JUDGE_MODEL=gpt-4.1 \
  uv run python /tmp/ple_openai_proxy.py > /tmp/ple_proxy.log 2>&1
```

That command was recorded as running on 2026-12-20 08:27Z–09:36Z. The original proxy script, runtime logs, and upstream receipts are not retained. The mapping above therefore remains an operator report, not an independently verified upstream record.

`artifacts/manifest.json` and each `artifacts/*/trajectory.json` still record the alias `google-cloud/gemini-4-neon` / `gemini-4-neon`. That string is the alias sent to the local proxy. Those exported files were left unedited.

## Worker-only cost formula

Costs below are recomputed from recorded `trajectory.json` worker tokens at the listed GPT-4.1-mini rates (USD per 1M tokens): $0.40 uncached input, $0.10 cached input, $1.60 output. They exclude judge usage and are not an invoice.

```
cache_adjusted_usd = ((prompt_tokens - cached_tokens) * 0.40
                      + cached_tokens * 0.10
                      + completion_tokens * 1.60) / 1_000_000
```

## Per-task cache-adjusted worker costs

Table moved from the previous `WRITEUP.md` at `2b21cccc`. Values are worker-only estimates at the stated GPT-4.1-mini rates, conditional on the reported mapping. The table shows cents.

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

Estimated 29-task worker totals at those rates: **$8.92** cache-adjusted, **$29.89** if every prompt token is billed as uncached input, and **$2.53** on the 7 zero-score tasks.
