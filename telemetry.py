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

"""Structured telemetry logging and Stage 2 locked cost estimation.

Tracks per-task token usage, cached tokens, estimated USD cost under the
competition's locked price table, step counts, phase timings, verification
outcomes, and standardized failure categories so Stage 1 Writeup figures
(score-vs-cost Pareto plot, failure breakdown) can be generated automatically.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import hashlib
import json
import os
import pathlib
import time
from typing import Any


# Locked Stage 2 price table (USD per 1M tokens): (input, output, cached_input)
# Source: PLE competition specification.
MODEL_PRICING_USD_PER_M: dict[str, tuple[float, float, float]] = {
    # Google-sponsored Stage 2 models
    "gemini-4-carbon": (4.00, 20.00, 0.20),
    "gemini-4-neon": (3.00, 15.00, 0.15),
    "gemini-4-hydrogen": (1.50, 7.50, 0.075),
    "gemini-4-argon": (4.00, 20.00, 0.20),
    "gemini-3.8-flash": (1.50, 7.50, 0.15),
    "gemini-3.1-pro-preview": (2.00, 12.00, 0.20),
    "gemma-4-26b": (0.15, 0.60, 0.015),
    "claude-opus-5-5": (4.00, 20.00, 0.20),
    "gpt-oss-120b": (0.09, 0.36, 0.09),
    "glm-5.2": (1.40, 4.40, 0.14),
    "llama-4-maverick": (0.35, 1.15, 0.35),
    # Common OpenAI dev models (approximate reference pricing for local budgets)
    "gpt-4.1": (2.00, 8.00, 0.50),
    "gpt-4.1-mini": (0.40, 1.60, 0.10),
    "gpt-4.1-nano": (0.10, 0.40, 0.025),
    "gpt-4o": (2.50, 10.00, 1.25),
    "gpt-4o-mini": (0.15, 0.60, 0.075),
    "o3": (2.00, 8.00, 0.50),
    "o4-mini": (1.10, 4.40, 0.275),
    "gpt-6-astra": (3.00, 15.00, 0.30),
}

# Fallback pricing when a custom/unknown model name is used locally
DEFAULT_PRICING_USD_PER_M: tuple[float, float, float] = (3.00, 15.00, 0.30)


class FailureCategory:
  """Standardized failure / termination categories for automated breakdown."""

  CLEAN_PASS = "clean_pass"
  TIMEOUT = "timeout"
  BUDGET_CAP = "budget_cap"
  TOKEN_CAP = "token_cap"
  STEP_LIMIT = "step_limit"
  LOOP_BROKEN = "loop_broken"
  MISSING_DELIVERABLE = "missing_deliverable"
  DELIVERABLE_INVALID = "deliverable_invalid"
  CONSTRAINT_VIOLATION = "constraint_violation"
  VERIFY_EXHAUSTED = "verify_exhausted"
  TOOL_ERROR = "tool_error"
  API_ERROR = "api_error"


def normalize_model_key(model_name: str) -> str:
  """Strips provider prefixes like 'google-cloud/' or 'openai/'."""
  key = (model_name or "").strip().lower()
  if "/" in key:
    key = key.split("/", 1)[1]
  return key


def estimate_cost_usd(
    model_name: str,
    prompt_tokens: int,
    completion_tokens: int,
    cached_tokens: int = 0,
    last_prompt_tokens: int | None = None,
) -> float:
  """Estimates USD cost for a single call or cumulative usage."""
  key = normalize_model_key(model_name)
  in_rate, out_rate, cache_rate = MODEL_PRICING_USD_PER_M.get(
      key, DEFAULT_PRICING_USD_PER_M
  )
  # Gemini 3.1 Pro >200K context tier: 4 / 18 / 0.40 per 1M
  if key == "gemini-3.1-pro-preview" and (
      (last_prompt_tokens is not None and last_prompt_tokens > 200_000)
      or (last_prompt_tokens is None and prompt_tokens > 200_000)
  ):
    in_rate, out_rate, cache_rate = 4.00, 18.00, 0.40

  cached = max(0, min(cached_tokens, prompt_tokens))
  uncached = max(0, prompt_tokens - cached)
  cost = (
      uncached * in_rate
      + cached * cache_rate
      + max(0, completion_tokens) * out_rate
  ) / 1_000_000.0
  return round(cost, 6)


@dataclass
class TaskTelemetry:
  """Structured per-task telemetry record."""

  task_fingerprint: str = ""
  model_api: str = ""
  model_name: str = ""
  started_at: float = field(default_factory=time.time)
  ended_at: float = 0.0
  wall_time_sec: float = 0.0
  step_count: int = 0
  llm_calls: int = 0
  tool_calls: dict[str, int] = field(default_factory=dict)
  prompt_tokens: int = 0
  completion_tokens: int = 0
  cached_tokens: int = 0
  estimated_cost_usd: float = 0.0
  verify_rounds: int = 0
  verify_passed: bool = False
  deliverables_expected: list[str] = field(default_factory=list)
  deliverables_verified: list[str] = field(default_factory=list)
  loop_breaks: int = 0
  compactions: int = 0
  failure_categories: list[str] = field(default_factory=list)
  phase_timings_sec: dict[str, float] = field(default_factory=dict)
  termination_reason: str = ""

  @classmethod
  def start(
      cls,
      instruction: str,
      model_api: str = "",
      model_name: str = "",
  ) -> "TaskTelemetry":
    fp = hashlib.sha256(instruction.encode("utf-8", "replace")).hexdigest()[:12]
    return cls(
        task_fingerprint=fp,
        model_api=model_api or os.environ.get("MODEL_API", ""),
        model_name=model_name or os.environ.get("MODEL_NAME", ""),
        started_at=time.time(),
    )

  def record_llm_usage(
      self,
      prompt_tokens: int,
      completion_tokens: int,
      cached_tokens: int = 0,
  ) -> float:
    """Adds one LLM call's token counts and updates cumulative USD cost."""
    self.llm_calls += 1
    p = max(0, int(prompt_tokens or 0))
    c = max(0, int(completion_tokens or 0))
    k = max(0, int(cached_tokens or 0))
    self.prompt_tokens += p
    self.completion_tokens += c
    self.cached_tokens += min(k, p)
    call_cost = estimate_cost_usd(
        self.model_name or self.model_api,
        prompt_tokens=p,
        completion_tokens=c,
        cached_tokens=k,
        last_prompt_tokens=p,
    )
    self.estimated_cost_usd = round(self.estimated_cost_usd + call_cost, 6)
    return call_cost

  def record_tool_call(self, tool_name: str) -> None:
    self.tool_calls[tool_name] = self.tool_calls.get(tool_name, 0) + 1

  def add_failure(self, category: str) -> None:
    if category and category not in self.failure_categories:
      self.failure_categories.append(category)

  def record_phase(self, phase: str, duration_sec: float) -> None:
    prev = self.phase_timings_sec.get(phase, 0.0)
    self.phase_timings_sec[phase] = round(prev + max(0.0, duration_sec), 3)

  def finalize(self, termination_reason: str = "completed") -> dict[str, Any]:
    self.ended_at = time.time()
    self.wall_time_sec = round(max(0.0, self.ended_at - self.started_at), 3)
    self.termination_reason = termination_reason
    if not self.failure_categories:
      self.failure_categories.append(FailureCategory.CLEAN_PASS)
    return asdict(self)

  def summary_line(self) -> str:
    """Compact single-line JSON telemetry summary for trajectory logs."""
    payload = {
        "telemetry": {
            "fp": self.task_fingerprint,
            "model": self.model_name or self.model_api,
            "steps": self.step_count,
            "llm_calls": self.llm_calls,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "cached_tokens": self.cached_tokens,
            "cost_usd": round(self.estimated_cost_usd, 4),
            "wall_s": round(self.wall_time_sec, 1),
            "verify_rounds": self.verify_rounds,
            "verify_passed": self.verify_passed,
            "loop_breaks": self.loop_breaks,
            "failures": self.failure_categories,
            "reason": self.termination_reason,
        }
    }
    return json.dumps(payload, separators=(",", ":"))

  def persist(self, log_path: str | None = None) -> str | None:
    """Appends the full telemetry record to a JSONL file if configured."""
    target = log_path or os.environ.get("TELEMETRY_LOG_PATH", "").strip()
    if not target:
      return None
    try:
      p = pathlib.Path(target)
      p.parent.mkdir(parents=True, exist_ok=True)
      with p.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(asdict(self), separators=(",", ":")) + "\n")
      return str(p)
    except OSError:
      return None
