#!/usr/bin/env python3
"""Regenerate the three WRITEUP.md figures from artifacts/manifest.json and
artifacts/*/trajectory.json. Offline only: no model or API call.

Usage: python3 scripts/make_figures.py
Outputs: figures/fig1_architecture.png, figures/fig2_score_vs_cost.png,
         figures/fig3_dev_audit_failure_taxonomy.png
"""

from __future__ import annotations

import json
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parent.parent
ART = ROOT / "artifacts"
OUT = ROOT / "figures"
FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
FONT_B = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
FONT_M = "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf"

# Standard OpenAI gpt-4.1-mini prices (USD per 1M tokens) for the 29 local
# proxy worker runs. Formula:
#   cache_adjusted = ((prompt - cached) * PRICE_IN
#                     + cached * PRICE_CACHE
#                     + completion * PRICE_OUT) / 1e6
#   uncached       = (prompt * PRICE_IN + completion * PRICE_OUT) / 1e6
# The gemini-4-neon string in manifest.json / trajectories is only the alias
# sent to that local proxy, not a Gemini/Vertex execution.
PRICE_IN, PRICE_OUT, PRICE_CACHE = 0.40, 1.60, 0.10

# Offline replay of verify/deliverables.py on the 29 saved artifacts (WRITEUP section 1).
NORMALIZED_BLOCKS = {"data-hall-device-takeoff", "seismic-diaphragm-shear", "pre-application-capacity-response"}
# Markers that overlap on Figure 2 get an external numbered callout (dx, dy).
# After gpt-4.1-mini repricing, three score-0 tasks sit on the left of the axis.
# Callout 1 is offset into the plot so it does not cover the 0.025 y-axis tick.
CALLOUT = {
    "data-hall-mep-routing-offset": (110, -200),
    "solar-witness-test-package": (0, -168),
    "data-center-site-model": (168, -96),
}

RAW_ONLY_BLOCKS = {
    "engineers-estimate-check", "fire-solve-convergence", "footing-settlement-verification",
    "les-mesh-resolution", "solar-supplemental-review",
}


def font(size: int, bold: bool = False, mono: bool = False):
  return ImageFont.truetype(FONT_M if mono else (FONT_B if bold else FONT), size)


def load():
  manifest = json.loads((ART / "manifest.json").read_text())
  rows = []
  for task, meta in sorted(manifest["tasks"].items()):
    traj = json.loads((ART / task / "trajectory.json").read_text())
    fm = traj["final_metrics"]
    p, c, k = fm["total_prompt_tokens"], fm["total_completion_tokens"], fm["total_cached_tokens"]
    cost = ((p - k) * PRICE_IN + k * PRICE_CACHE + c * PRICE_OUT) / 1e6
    uncached_cost = (p * PRICE_IN + c * PRICE_OUT) / 1e6
    agent_steps = sum(1 for s in traj["steps"] if s["source"] == "agent")
    last = [s for s in traj["steps"] if s["source"] == "agent"][-1]
    rows.append({
        "task": task,
        "run": meta["run"],
        "ended": meta["ended"],
        "score": float(meta["reward"]),
        "cost": cost,
        "uncached_cost": uncached_cost,
        "prompt": p,
        "cached": k,
        "completion": c,
        "agent_steps": agent_steps,
        "traj_steps": len(traj["steps"]),
        "final": str(last.get("message") or ""),
        "image": traj["agent"].get("version", ""),
    })
  return manifest, rows


def self_declared_unfinished(text: str) -> bool:
  low = text.lower()
  return (
      "remain empty" in low
      or "not implemented yet" in low
      or low.lstrip().startswith("summary of discovery so far")
  )


def ranks(xs):
  order = sorted(range(len(xs)), key=lambda i: xs[i])
  r = [0.0] * len(xs)
  i = 0
  while i < len(order):
    j = i
    while j + 1 < len(order) and xs[order[j + 1]] == xs[order[i]]:
      j += 1
    for q in range(i, j + 1):
      r[order[q]] = (i + j) / 2 + 1
    i = j + 1
  return r


def pearson(a, b):
  ma, mb = sum(a) / len(a), sum(b) / len(b)
  num = sum((x - ma) * (y - mb) for x, y in zip(a, b))
  da = sum((x - ma) ** 2 for x in a) ** 0.5
  db = sum((y - mb) ** 2 for y in b) ** 0.5
  return num / (da * db)


def spearman(a, b):
  return pearson(ranks(a), ranks(b))


def text_size(draw, s, f):
  box = draw.textbbox((0, 0), s, font=f)
  return box[2] - box[0], box[3] - box[1]


def wrap_text(draw, text, fnt, max_width):
  words = text.split()
  lines, cur = [], ""
  for word in words:
    trial = word if not cur else cur + " " + word
    if text_size(draw, trial, fnt)[0] <= max_width:
      cur = trial
    else:
      if cur:
        lines.append(cur)
      cur = word
  if cur:
    lines.append(cur)
  return lines or [text]


# ---------------------------------------------------------------- figure 1
def fig1(path: Path):
  W, H = 2200, 1180
  img = Image.new("RGB", (W, H), "white")
  d = ImageDraw.Draw(img)
  d.text((60, 40), "Figure 1. ple-eng-harness: five-stage verification and cost-control architecture", font=font(44, True), fill="#1a1a1a")
  d.text((60, 105), "Round 2 limits in submission.yaml: MAX_STEPS=500, MAX_TASK_BUDGET_USD=45, MAX_DELIVERABLE_NUDGES=8, MAX_TASK_TOKENS=90,000,000 (incl. cache)", font=font(26), fill="#444444")

  stages = [
    ("1. Turn-0 Survey", "tools/survey.py", "#1f77b4", "#eaf3fb", [
        "Inventory workspace files and MCP tools before the first model call",
        "(0 LLM tokens)"]),
    ("2. Contract Extract", "verify/deliverables.py", "#2ca02c", "#eaf6ea", [
        "Parse required output paths; exclude Turn-0 inputs and bare-word input-path noise"]),
    ("3. Guarded Worker", "harness.py + guards.py", "#d99a00", "#fff6df", [
        "Streaming + prompt cache", "Head+tail clip, compaction", "Loop breaker",
        "Step / USD / time limits", "90M-token stop (incl. cache tokens)"]),
    ("4. Deliverable Gate", "verify/deliverables.py", "#7b4fb3", "#f2ecfa", [
        "Re-open closed ZIPs", "STEP types, IFC elements",
        "Excel data rows, docx uniqueness, placeholders", "Nudge on failure (<= 8)"]),
    ("5. Read-Only QA", "verify/verifier.py", "#d62728", "#fdecec", [
        "Fresh-context verifier", "Units + hard constraints",
        "PASS, or fixes sent back to the worker"]),
  ]
  n = len(stages)
  gap = 40
  bw = (W - 120 - gap * (n - 1)) // n
  top, bh = 190, 520
  centers = []
  for i, (title, mod, color, fill, lines) in enumerate(stages):
    x = 60 + i * (bw + gap)
    d.rounded_rectangle((x, top, x + bw, top + bh), radius=22, fill=fill, outline=color, width=5)
    d.text((x + 24, top + 26), title, font=font(32, True), fill=color)
    d.text((x + 24, top + 76), mod, font=font(22, mono=True), fill="#333333")
    d.line((x + 24, top + 118, x + bw - 24, top + 118), fill=color, width=2)
    bullet_font = font(24)
    bullet_w, _ = text_size(d, "• ", bullet_font)
    wrap_w = bw - 48 - bullet_w
    yy = top + 140
    for item in lines:
      wrapped = wrap_text(d, item, bullet_font, wrap_w)
      for k, line in enumerate(wrapped):
        prefix = "• " if k == 0 else "   "
        d.text((x + 24, yy), prefix + line, font=bullet_font, fill="#222222")
        yy += 44
    centers.append(x + bw // 2)
    if i < n - 1:
      ax = x + bw + 4
      ay = top + bh // 2
      d.line((ax, ay, ax + gap - 10, ay), fill="#555555", width=5)
      d.polygon([(ax + gap - 10, ay - 12), (ax + gap - 10, ay + 12), (ax + gap - 2, ay)], fill="#555555")

  # feedback arrows below boxes
  y1 = top + bh + 64
  c3, c4, c5 = centers[2], centers[3], centers[4]
  c3_inner = c3 + 45
  c3_outer = c3 - 55
  d.line((c4, top + bh, c4, y1), fill="#7b4fb3", width=5)
  d.line((c4, y1, c3_inner, y1), fill="#7b4fb3", width=5)
  d.line((c3_inner, y1, c3_inner, top + bh + 14), fill="#7b4fb3", width=5)
  d.polygon([(c3_inner - 12, top + bh + 16), (c3_inner + 12, top + bh + 16), (c3_inner, top + bh + 2)], fill="#7b4fb3")
  label = "Deliverable nudge (<= 8): issues sent back to worker"
  w, _ = text_size(d, label, font(24, True))
  label_x = max((c3_inner + c4) // 2 - w // 2, c3_outer + 24)
  d.text((label_x, y1 + 12), label, font=font(24, True), fill="#7b4fb3")

  y2 = y1 + 114
  d.line((c5, top + bh, c5, y2), fill="#d62728", width=5)
  d.line((c5, y2, c3_outer, y2), fill="#d62728", width=5)
  d.line((c3_outer, y2, c3_outer, top + bh + 14), fill="#d62728", width=5)
  d.polygon([(c3_outer - 12, top + bh + 16), (c3_outer + 12, top + bh + 16), (c3_outer, top + bh + 2)], fill="#d62728")
  label = "QA fix loop (<= 2 rounds), then deliverable gate re-check"
  w, _ = text_size(d, label, font(24, True))
  d.text(((c3_outer + c5) // 2 - w // 2, y2 + 12), label, font=font(24, True), fill="#d62728")

  y3 = y2 + 80
  d.rounded_rectangle((60, y3, W - 60, y3 + 150), radius=18, fill="#f5f5f5", outline="#888888", width=3)
  d.text((90, y3 + 20), "End of run", font=font(28, True), fill="#1a1a1a")
  d.text((90, y3 + 66), "Nudges exhausted and gate still failing: the run still ends and submits what is on disk,", font=font(25), fill="#222222")
  d.text((90, y3 + 104), "with the internal telemetry label deliverable_invalid (a partly broken deliverable can still earn partial credit).", font=font(25), fill="#222222")
  img.save(path)


# ---------------------------------------------------------------- figure 2
def fig2(rows, path: Path):
  W, H = 2380, 1500
  img = Image.new("RGB", (W, H), "white")
  d = ImageDraw.Draw(img)
  d.text((60, 36), "Figure 2. PLE dev set (29 tasks): local dev score vs. cache-adjusted gpt-4.1-mini cost", font=font(40, True), fill="#1a1a1a")
  d.text((60, 98), "Estimated cost, reported model: operator-reported gpt-4.1-mini worker via local alias proxy. Worker-only estimate from trajectory tokens at $0.40 / $0.10 / $1.60 per 1M; not an invoice.", font=font(22), fill="#444444")

  left, right, top, bottom = 170, 1560, 180, 1320
  xmax, ymax = 1.2, 0.20
  def X(c):
    return left + (right - left) * c / xmax
  def Y(s):
    return bottom - (bottom - top) * s / ymax

  for i in range(7):
    c = i * 0.2
    d.line((X(c), top, X(c), bottom), fill="#eeeeee", width=2)
    lab = f"{c:.1f}"
    w, _ = text_size(d, lab, font(24))
    d.text((X(c) - w / 2, bottom + 14), lab, font=font(24), fill="#333333")
  for i in range(9):
    s = i * 0.025
    d.line((left, Y(s), right, Y(s)), fill="#eeeeee", width=2)
    lab = f"{s:.3f}"
    w, _ = text_size(d, lab, font(24))
    d.text((left - 16 - w, Y(s) - 14), lab, font=font(24), fill="#333333")
  d.line((left, top, left, bottom), fill="#333333", width=3)
  d.line((left, bottom, right, bottom), fill="#333333", width=3)

  mean = sum(r["score"] for r in rows) / len(rows)
  y = Y(mean)
  for x in range(left, right, 24):
    d.line((x, y, x + 12, y), fill="#1f4e79", width=3)
  lab = "Cache-adjusted cost per task (USD, OpenAI gpt-4.1-mini prices)"
  w, _ = text_size(d, lab, font(28))
  d.text(((left + right) / 2 - w / 2, bottom + 62), lab, font=font(28), fill="#1a1a1a")
  ylab = Image.new("RGBA", (520, 50), (255, 255, 255, 0))
  ImageDraw.Draw(ylab).text((0, 0), "Local dev score", font=font(28), fill="#1a1a1a")
  ylab = ylab.rotate(90, expand=True)
  img.paste(ylab, (40, (top + bottom) // 2 - 260), ylab)

  # Number tasks by ascending cost so the key is easy to scan.
  ordered = sorted(rows, key=lambda r: (r["cost"], r["task"]))
  num = {r["task"]: i + 1 for i, r in enumerate(ordered)}
  R = 19
  for r in ordered:
    x, y0 = X(r["cost"]), Y(r["score"])
    fill, edge = (("#d64545", "#8b1e1e") if r["score"] == 0 else ("#2e8b57", "#1d5c39"))
    d.ellipse((x - R, y0 - R, x + R, y0 + R), fill=fill, outline=edge, width=2)
    if r["task"] in CALLOUT:
      continue  # overlapping markers are labelled with a callout below
    s = str(num[r["task"]])
    w, h = text_size(d, s, font(20, True))
    d.text((x - w / 2, y0 - h / 2 - 4), s, font=font(20, True), fill="white")
  by_task = {r["task"]: r for r in rows}
  for task, (dx, dy) in CALLOUT.items():
    r = by_task[task]
    x, y0 = X(r["cost"]), Y(r["score"])
    s = str(num[task])
    f = font(22, True)
    w, h = text_size(d, s, f)
    cx, cy = x + dx, y0 + dy
    d.line((x, y0 - R, cx, cy + 18), fill="#8b1e1e", width=2)
    d.rounded_rectangle((cx - 20, cy - 18, cx + 20, cy + 18), radius=8, fill="#d64545", outline="#8b1e1e", width=2)
    d.text((cx - w / 2, cy - h / 2 - 4), s, font=f, fill="white")

  # key
  sx = 1610
  d.rounded_rectangle((sx, top, W - 40, bottom), radius=18, fill="#fafafa", outline="#bbbbbb", width=3)
  d.text((sx + 24, top + 16), "Key (ascending cost)", font=font(26, True), fill="#1a1a1a")
  yy = top + 62
  for r in ordered:
    col = "#8b1e1e" if r["score"] == 0 else "#1d4d33"
    d.text((sx + 24, yy), f"{num[r['task']]:>2}", font=font(20, True, mono=True), fill=col)
    d.text((sx + 64, yy), r["task"], font=font(20), fill=col)
    d.text((sx + 500, yy), f"{r['score']:.4f}", font=font(20, mono=True), fill=col)
    cost_lab = f"${r['cost']:.2f}"
    cost_w, _ = text_size(d, cost_lab, font(20, mono=True))
    d.text((W - 40 - 28 - cost_w, yy), cost_lab, font=font(20, mono=True), fill=col)
    yy += 33

  # legend + stats under key? place inside plot top-right where empty
  lx, ly = 1040, top + 30
  d.rounded_rectangle((lx, ly, right - 20, ly + 330), radius=16, fill="white", outline="#bbbbbb", width=3)
  d.ellipse((lx + 26, ly + 26, lx + 52, ly + 52), fill="#2e8b57", outline="#1d5c39", width=2)
  d.text((lx + 66, ly + 22), f"Nonzero score ({sum(r['score'] > 0 for r in rows)}/29)", font=font(24), fill="#222222")
  d.ellipse((lx + 26, ly + 70, lx + 52, ly + 96), fill="#d64545", outline="#8b1e1e", width=2)
  d.text((lx + 66, ly + 66), f"Score 0 ({sum(r['score'] == 0 for r in rows)}/29)", font=font(24), fill="#222222")
  for x in range(lx + 22, lx + 60, 14):
    d.line((x, ly + 126, x + 8, ly + 126), fill="#1f4e79", width=3)
  d.text((lx + 66, ly + 110), f"Mean score {mean:.4f}", font=font(24), fill="#222222")
  rho = spearman([r["cost"] for r in rows], [r["score"] for r in rows])
  d.text((lx + 26, ly + 160), "Spearman cost vs. score", font=font(24, True), fill="#1a1a1a")
  d.text((lx + 26, ly + 196), f"(29 tasks): rho = {rho:.2f}", font=font(24, True), fill="#1a1a1a")
  d.text((lx + 26, ly + 236), "No clear relationship.", font=font(24), fill="#1a1a1a")
  zero_cost = sum(r["cost"] for r in rows if r["score"] == 0)
  d.text((lx + 26, ly + 276), f"Total ${sum(r['cost'] for r in rows):.2f}; zero-score ${zero_cost:.2f}", font=font(22), fill="#333333")
  img.save(path)
  return rho


# ---------------------------------------------------------------- figure 3
def fig3(rows, path: Path):
  W, H = 2200, 1250
  img = Image.new("RGB", (W, H), "white")
  d = ImageDraw.Draw(img)
  d.text((60, 36), "Figure 3. Dev-set audit: 29 tasks (28 ended \"ok\", 1 regraded \"ok\")", font=font(42, True), fill="#1a1a1a")
  d.text((60, 98), "Scores from manifest.json (foundation-strategy: \"ok; graded again from its deliverables\"); final messages from trajectory.json.", font=font(24), fill="#444444")

  zero = [r for r in rows if r["score"] == 0]
  declared = sorted(r["task"] for r in zero if not self_declared_unfinished(r["final"]))
  admitted = sorted(r["task"] for r in zero if self_declared_unfinished(r["final"]))
  nonzero = [r for r in rows if r["score"] > 0]
  passed = [r for r in nonzero if r["task"] not in NORMALIZED_BLOCKS]

  cats = [
    ("Nonzero score,\nchecker passed\n(normalized)", len(passed), "#2e8b57"),
    ("Nonzero score,\nblocked by checker\n(normalized: 3/22)", len(NORMALIZED_BLOCKS), "#e0a526"),
    ("Score 0:\nreported done,\ndeliverable broken", len(declared), "#d64545"),
    ("Score 0:\nself-declared\nunfinished, still ok", len(admitted), "#8c4a4a"),
  ]
  left, right, top, bottom = 170, 1380, 200, 1000
  ymax = 25
  def Y(v):
    return bottom - (bottom - top) * v / ymax
  for v in range(0, 26, 5):
    d.line((left, Y(v), right, Y(v)), fill="#eeeeee", width=2)
    lab = str(v)
    w, _ = text_size(d, lab, font(24))
    d.text((left - 16 - w, Y(v) - 14), lab, font=font(24), fill="#333333")
  d.line((left, top, left, bottom), fill="#333333", width=3)
  d.line((left, bottom, right, bottom), fill="#333333", width=3)
  slot = (right - left) / len(cats)
  bw = 190
  for i, (label, v, color) in enumerate(cats):
    cx = left + slot * i + slot / 2
    d.rectangle((cx - bw / 2, Y(v), cx + bw / 2, bottom), fill=color)
    s = str(v)
    w, _ = text_size(d, s, font(36, True))
    d.text((cx - w / 2, Y(v) - 52), s, font=font(36, True), fill="#1a1a1a")
    for j, line in enumerate(label.split("\n")):
      w, _ = text_size(d, line, font(24))
      d.text((cx - w / 2, bottom + 18 + j * 34), line, font=font(24), fill="#222222")
  ylab = Image.new("RGBA", (400, 50), (255, 255, 255, 0))
  ImageDraw.Draw(ylab).text((0, 0), "Tasks (out of 29)", font=font(28), fill="#1a1a1a")
  ylab = ylab.rotate(90, expand=True)
  img.paste(ylab, (40, (top + bottom) // 2 - 200), ylab)

  sx = 1440
  d.rounded_rectangle((sx, top, W - 50, bottom + 120), radius=18, fill="#f7f7f7", outline="#bbbbbb", width=3)
  y = top + 24
  d.text((sx + 26, y), "Score 0, reported done (4)", font=font(25, True), fill="#b03030")
  y += 40
  for t in declared:
    d.text((sx + 40, y), "• " + t, font=font(22), fill="#222222")
    y += 32
  y += 16
  d.text((sx + 26, y), "Score 0, self-declared unfinished (3)", font=font(25, True), fill="#8c4a4a")
  y += 40
  for t in admitted:
    d.text((sx + 40, y), "• " + t, font=font(22), fill="#222222")
    y += 32
  y += 16
  d.text((sx + 26, y), "Nonzero, blocked (normalized, 3)", font=font(25, True), fill="#a8780f")
  y += 40
  for t in sorted(NORMALIZED_BLOCKS):
    d.text((sx + 40, y), "• " + t, font=font(22), fill="#222222")
    y += 32
  y += 16
  d.text((sx + 26, y), "Raw layout blocks 8/22 nonzero:", font=font(25, True), fill="#444444")
  y += 38
  d.text((sx + 40, y), "the 3 above + 5 layout-only blocks", font=font(22), fill="#222222")
  y += 32
  for t in sorted(RAW_ONLY_BLOCKS):
    d.text((sx + 40, y), "• " + t, font=font(22), fill="#222222")
    y += 32
  img.save(path)
  return declared, admitted


def main():
  OUT.mkdir(exist_ok=True)
  manifest, rows = load()
  assert len(rows) == 29, len(rows)
  fig1(OUT / "fig1_architecture.png")
  rho = fig2(rows, OUT / "fig2_score_vs_cost.png")
  declared, admitted = fig3(rows, OUT / "fig3_dev_audit_failure_taxonomy.png")
  agent_steps = sum(r["agent_steps"] for r in rows)
  traj_steps = sum(r["traj_steps"] for r in rows)
  print(f"tasks={len(rows)} agent_steps={agent_steps} trajectory_steps={traj_steps}")
  total = sum(r["cost"] for r in rows)
  zero_cost = sum(r["cost"] for r in rows if r["score"] == 0)
  print(f"pricing=gpt-4.1-mini in={PRICE_IN} cache={PRICE_CACHE} out={PRICE_OUT} USD/1M")
  uncached_total = sum(r["uncached_cost"] for r in rows)
  prompt = sum(r["prompt"] for r in rows)
  cached = sum(r["cached"] for r in rows)
  completion = sum(r["completion"] for r in rows)
  print(f"tokens prompt={prompt} uncached={prompt - cached} cached={cached} completion={completion}")
  print(f"cache_adjusted_total={total:.6f} uncached_total={uncached_total:.6f} zero_score_cost={zero_cost:.6f}")
  print(f"spearman_cost_score={rho:.4f}")
  for r in sorted(rows, key=lambda x: (x["cost"], x["task"])):
    print(f"  {r['task']}: score={r['score']:.6f} cost={r['cost']:.6f}")
  print("zero declared done:", declared)
  print("zero self-declared unfinished:", admitted)
  runs = {}
  for r in rows:
    runs.setdefault(r["run"], []).append(r["task"])
  for k, v in sorted(runs.items()):
    print(f"run {k}: {len(v)}")
  print("ended values:", sorted({r['ended'] for r in rows}))


if __name__ == "__main__":
  main()
