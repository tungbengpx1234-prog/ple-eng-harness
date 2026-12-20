# Copyright 2026 Tung Luu
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Hard-constraint execution guards: bounded truncation, loop breaker, budget & time control."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import hashlib
import json
from typing import Any


def clip_output(text: str, limit: int = 24_000) -> str:
  """Truncates long tool output while preserving both head and tail.

  Preserving both ends ensures error tracebacks, exit codes, and summary tables
  at the tail remain visible alongside headers at the start, maximizing Pareto
  score-per-token efficiency.
  """
  if not text or len(text) <= limit:
    return text
  if limit < 120:
    return text[:limit]
  head = limit // 2
  tail = limit - head
  omitted = len(text) - limit
  return (
      f"{text[:head]}\n... [{omitted:,} chars omitted to stay within"
      f" {limit:,}-char tool output budget] ...\n{text[-tail:]}"
  )


class LoopBreaker:
  """Detects repetitive tool calls or oscillating tool cycles and intervenes."""

  def __init__(
      self,
      max_identical: int = 3,
      max_cycle_repeats: int = 3,
      max_breaks: int = 3,
      history_size: int = 24,
  ):
    self.max_identical = max(2, max_identical)
    self.max_cycle_repeats = max(2, max_cycle_repeats)
    self.max_breaks = max(1, max_breaks)
    self._signatures: deque[str] = deque(maxlen=history_size)
    self._error_signatures: deque[str] = deque(maxlen=history_size)
    self.breaks_triggered = 0

  @staticmethod
  def _sig(tool_name: str, args: Any) -> str:
    canonical = json.dumps(
        {"tool": tool_name, "args": args},
        sort_keys=True,
        default=str,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8", "replace")).hexdigest()[:16]

  def record_call(self, tool_name: str, args: Any) -> str | None:
    """Records a tool call and returns an intervention message if looping."""
    sig = self._sig(tool_name, args)
    self._signatures.append(sig)

    # 1. Consecutive identical tool calls
    if len(self._signatures) >= self.max_identical:
      recent = list(self._signatures)[-self.max_identical:]
      if len(set(recent)) == 1:
        self.breaks_triggered += 1
        return (
            f"[LOOP_BREAKER] You called {tool_name!r} with identical arguments"
            f" {self.max_identical} times in a row. Stop repeating the same"
            " command; inspect the error or change strategy immediately."
        )

    # 2. Oscillating 2-step cycle (A, B, A, B, A, B)
    cycle_len = 2 * self.max_cycle_repeats
    if len(self._signatures) >= cycle_len:
      tail = list(self._signatures)[-cycle_len:]
      a, b = tail[0], tail[1]
      if a != b and all(
          tail[i] == (a if i % 2 == 0 else b) for i in range(cycle_len)
      ):
        self.breaks_triggered += 1
        return (
            "[LOOP_BREAKER] Detected a repeating 2-step tool cycle. Break out"
            " of the cycle, re-read the problem constraints, and take a"
            " different approach."
        )

    return None

  def record_error(self, tool_name: str, error_text: str) -> str | None:
    """Tracks repeated identical tool errors to avoid futile retries."""
    snippet = (error_text or "").strip()[:300]
    sig = self._sig(tool_name, snippet)
    self._error_signatures.append(sig)
    if len(self._error_signatures) >= self.max_identical:
      recent = list(self._error_signatures)[-self.max_identical:]
      if len(set(recent)) == 1:
        self.breaks_triggered += 1
        return (
            f"[LOOP_BREAKER] Tool {tool_name!r} failed with the same error"
            f" {self.max_identical} times. Do not retry unchanged; diagnose the"
            " root cause or use an alternative method."
        )
    return None

  @property
  def should_abort(self) -> bool:
    return self.breaks_triggered >= self.max_breaks


@dataclass(frozen=True)
class BudgetDecision:
  """Result of evaluating execution budgets before the next turn."""

  should_stop: bool
  reason: str = ""
  warning: str = ""
  failure_category: str = ""


class BudgetGuard:
  """Time-, step-, and USD-budget guard for Pareto-efficient execution."""

  def __init__(
      self,
      max_steps: int = 80,
      max_budget_usd: float = 15.0,
      finish_margin_sec: float = 600.0,
      verify_reserve_sec: float = 300.0,
  ):
    self.max_steps = max(1, max_steps)
    self.max_budget_usd = max(0.0, max_budget_usd)
    self.finish_margin_sec = max(10.0, finish_margin_sec)
    self.verify_reserve_sec = max(15.0, verify_reserve_sec)
    self._warned_budget = False
    self._warned_steps = False

  def effective_finish_margin(self, initial_time_left: float | None) -> float:
    """Scales finish margin down cleanly for short smoke-test tasks."""
    if initial_time_left is None:
      return self.finish_margin_sec
    return min(self.finish_margin_sec, max(initial_time_left, 0.0) / 4.0)

  def check(
      self,
      step_count: int,
      cost_usd: float,
      time_left_sec: float | None,
      finish_margin_sec: float,
  ) -> BudgetDecision:
    """Evaluates whether the worker loop should stop or receive a warning."""
    if time_left_sec is not None and time_left_sec < finish_margin_sec:
      return BudgetDecision(
          should_stop=True,
          reason="Time is almost up.",
          failure_category="timeout",
      )

    if self.max_budget_usd > 0 and cost_usd >= self.max_budget_usd:
      return BudgetDecision(
          should_stop=True,
          reason=(
              f"Task cost budget reached (${cost_usd:.2f} >="
              f" ${self.max_budget_usd:.2f})."
          ),
          failure_category="budget_cap",
      )

    if step_count >= self.max_steps:
      return BudgetDecision(
          should_stop=True,
          reason=f"Maximum step budget reached ({step_count}/{self.max_steps}).",
          failure_category="step_limit",
      )

    warnings: list[str] = []
    if (
        self.max_budget_usd > 0
        and not self._warned_budget
        and cost_usd >= 0.80 * self.max_budget_usd
    ):
      self._warned_budget = True
      warnings.append(
          f"[BUDGET_WARNING] Estimated spend is ${cost_usd:.2f} of"
          f" ${self.max_budget_usd:.2f}. Converge and finalize deliverables."
      )
    if not self._warned_steps and step_count >= int(0.85 * self.max_steps):
      self._warned_steps = True
      warnings.append(
          f"[STEP_WARNING] Step {step_count}/{self.max_steps}. Finalize and"
          " verify all deliverables soon."
      )

    return BudgetDecision(
        should_stop=False,
        warning=" ".join(warnings),
    )

  def can_run_verifier(
      self,
      cost_usd: float,
      time_left_sec: float | None,
      finish_margin_sec: float,
  ) -> bool:
    """Returns True if enough time and budget remain for independent verification."""
    if self.max_budget_usd > 0 and cost_usd >= 0.92 * self.max_budget_usd:
      return False
    if time_left_sec is not None:
      needed = finish_margin_sec + min(self.verify_reserve_sec, finish_margin_sec)
      if time_left_sec < needed:
        return False
    return True
