# Copyright 2026 Tung Luu
# Copyright 2026 Google LLC (portions adapted from sample_submissions/custom-openai)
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

"""Upgraded physical-engineering agent harness for Google PLE.

Combines custom-openai's multi-provider streaming transport (Chat Completions +
Responses API fallback, prompt caching, retries, context compaction, MCP
discovery) with:
  1. Deterministic workspace survey phase
  2. Structured deliverable contract extraction & container-side verification
  3. Independent fresh-context engineering QA verification loop (fix + re-verify)
  4. Hard-constraint execution guards (time/step/USD budget, loop breaker,
     bounded head+tail tool output truncation)
  5. Clean telemetry logging for automated Stage 1 Pareto & failure figures
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import json
import os
import posixpath
import re
import shlex
import sys
import time
import types
from typing import Any

import openai

from prompts import (
    DELIVERABLE_NUDGE_PROMPT,
    DOMAIN_HELPERS_NOTE,
    MCP_CATALOG_NOTE,
    MCP_DIRECT_NOTE,
    SUMMARY_PROMPT,
    VERIFIER_SYSTEM_PROMPT,
    WORKER_SYSTEM_PROMPT,
)
import taskbridge
from telemetry import FailureCategory, TaskTelemetry
from tools import BudgetGuard, LoopBreaker, clip_output, run_workspace_survey_detailed
from verify import (
    DeliverableReport,
    extract_deliverable_paths,
    parse_verifier_verdict,
    verify_deliverables,
)


# Models that accept reasoning_effort="max" (Gemini models use "high")
MAX_EFFORT_MODELS = ("claude", "glm", "gpt-6", "deepseek-v4")
RESPONSES_MODELS = ("gpt-6",)
RESPONSES_ONLY = re.compile(
    r"/v1/responses|not supported.{0,80} in /v1/chat/completions"
)
DIRECT_MCP_CHARS = 40_000
MAX_TOOLS = 128
KEEP_RECENT_RESULTS = 12
RETRY_WAITS = (5, 15, 30, 60, 120)
MIN_OUTPUT = 1024
UNREAD_KEEP = 600
CONTEXT_MARGIN = 1024

CONTEXT_FULL = re.compile(
    r"context.?(length|window|size|limit)|maximum context|too many"
    r" tokens|prompt is too long|maximum prompt length"
    r"|(input|prompt|request|messages?)\b[^.]{0,40}(too long|exceed)"
    r"|exceed[^.]{0,40}(token|context)",
    re.I,
)
WINDOW_RE = re.compile(
    r"maximum context length (?:is |of )?(\d+)"
    r"|context (?:window|length|size)(?: limit)?(?: is| of)? (\d+)"
    r"|tokens? > (\d+) maximum|maximum number of tokens allowed \((\d+)\)"
    r"|maximum prompt length is (\d+)",
    re.I,
)
PROMPT_RE = re.compile(
    r"(\d+) input tokens|(\d+) in the messages|prompt is too long: (\d+)"
    r"|input token count \((\d+)\)|request contains (\d+) tokens",
    re.I,
)
UNSUPPORTED = re.compile(
    r"unknown|unrecognized|unsupported|not supported|invalid|unexpected"
    r"|additional properties|extra_forbidden|not permitted|not allowed",
    re.I,
)
CALL_FIELDS = {"index", "id", "type", "function"}
FUNCTION_FIELDS = {"name", "arguments"}
DELTA_FIELDS = {
    "role",
    "content",
    "tool_calls",
    "function_call",
    "refusal",
    "reasoning",
    "reasoning_content",
    "reasoning_details",
}
BAD_REQUEST = frozenset({
    "invalid_request_error",
    "invalid_argument",
    "context_length_exceeded",
    "bad_request",
})


def _env_bool(name: str, default: bool = True) -> bool:
  raw = os.environ.get(name)
  if raw is None:
    return default
  return raw.strip().lower() not in ("0", "false", "no", "off", "")


@dataclass
class HarnessConfig:
  """Runtime configuration loaded from environment variables (set via submission.yaml)."""

  model_api: str = ""
  model_name: str = ""
  reasoning_effort: str = "high"
  compact_at_tokens: int = 150_000
  max_output_tokens: int = 32_000
  max_steps: int = 80
  max_verify_rounds: int = 2
  max_verifier_steps: int = 12
  max_deliverable_nudges: int = 3
  max_budget_usd: float = 15.0
  max_task_tokens: int = 90_000_000
  tool_result_chars: int = 24_000
  finish_margin_sec: float = 600.0
  verify_reserve_sec: float = 300.0
  enable_survey: bool = True
  enable_deliverable_check: bool = True
  enable_verifier: bool = True
  telemetry_log_path: str = ""

  @classmethod
  def from_env(cls) -> "HarnessConfig":
    model_api = os.environ.get("MODEL_API", "")
    model_name = os.environ.get("MODEL_NAME", "")
    if not model_name and "/" in model_api:
      model_name = model_api.split("/", 1)[1]
    default_effort = (
        "max"
        if any(m in model_name.lower() for m in MAX_EFFORT_MODELS)
        else "high"
    )
    return cls(
        model_api=model_api,
        model_name=model_name,
        reasoning_effort=os.environ.get("REASONING_EFFORT") or default_effort,
        compact_at_tokens=int(os.environ.get("COMPACT_AT_TOKENS", "150000")),
        max_output_tokens=int(os.environ.get("MAX_OUTPUT_TOKENS", "32000")),
        max_steps=int(os.environ.get("MAX_STEPS", "80")),
        max_verify_rounds=int(os.environ.get("MAX_VERIFY_ROUNDS", "2")),
        max_verifier_steps=int(os.environ.get("MAX_VERIFIER_STEPS", "12")),
        max_deliverable_nudges=int(
            os.environ.get("MAX_DELIVERABLE_NUDGES", "3")
        ),
        max_budget_usd=float(os.environ.get("MAX_TASK_BUDGET_USD", "15.0")),
        max_task_tokens=int(os.environ.get("MAX_TASK_TOKENS", "90000000")),
        tool_result_chars=int(os.environ.get("TOOL_RESULT_CHARS", "24000")),
        finish_margin_sec=float(os.environ.get("FINISH_MARGIN_SEC", "600")),
        verify_reserve_sec=float(os.environ.get("VERIFY_RESERVE_SEC", "300")),
        enable_survey=_env_bool("ENABLE_SURVEY", True),
        enable_deliverable_check=_env_bool("ENABLE_DELIVERABLE_CHECK", True),
        enable_verifier=_env_bool("ENABLE_VERIFIER", True),
        telemetry_log_path=os.environ.get("TELEMETRY_LOG_PATH", "").strip(),
    )

  @property
  def cache_mark(self) -> bool:
    return "claude" in self.model_name.lower()

  @property
  def use_responses_default(self) -> bool:
    return self.model_name.lower().startswith(RESPONSES_MODELS)


def make_tool(
    name: str,
    description: str,
    properties: dict[str, Any],
    required: list[str] | None = None,
) -> dict[str, Any]:
  """Builds an OpenAI function tool schema."""
  return {
      "type": "function",
      "function": {
          "name": name,
          "description": description,
          "parameters": {
              "type": "object",
              "properties": properties,
              "required": (
                  list(properties) if required is None else required
              ),
          },
      },
  }


WORKER_TOOLS = [
    make_tool(
        "bash",
        "Run a bash command in the task container and return exit code and output.",
        {
            "command": {"type": "string", "description": "Shell command to run."},
            "timeout_sec": {
                "type": "integer",
                "description": "Timeout in seconds (default 120, max 600).",
            },
        },
        required=["command"],
    ),
    make_tool(
        "read_file",
        "Read a text file from the task container.",
        {"path": {"type": "string", "description": "Absolute or workdir-relative path."}},
    ),
    make_tool(
        "write_file",
        "Create or overwrite a text file in the task container.",
        {
            "path": {"type": "string"},
            "content": {"type": "string"},
        },
    ),
    make_tool(
        "edit_file",
        "Replace one unique exact text snippet in a text file.",
        {
            "path": {"type": "string"},
            "old": {"type": "string"},
            "new": {"type": "string"},
        },
    ),
]

VERIFIER_TOOLS = [
    make_tool(
        "bash",
        "Run a READ-ONLY inspection or Python verification command (do not modify deliverables).",
        {
            "command": {"type": "string"},
            "timeout_sec": {"type": "integer"},
        },
        required=["command"],
    ),
    make_tool(
        "read_file",
        "Read a text file from the task container.",
        {"path": {"type": "string"}},
    ),
]

MCP_TOOLS = [
    make_tool(
        "mcp_find",
        "Find task MCP tools by name or keyword and inspect their parameter schemas.",
        {"query": {"type": "string"}},
    ),
    make_tool(
        "mcp_call",
        "Invoke an MCP tool discovered via mcp_find.",
        {
            "tool": {"type": "string"},
            "arguments": {"type": "object"},
        },
    ),
]


def parse_arguments(call: dict[str, Any]) -> dict[str, Any] | str:
  """Parses JSON arguments for a tool call, returning an error string if invalid."""
  raw = (call.get("arguments") or "").strip()
  if not raw:
    return {}
  try:
    args = json.loads(raw)
  except json.JSONDecodeError as exc:
    return f"error: invalid JSON arguments for {call.get('name')!r}: {exc}"
  if not isinstance(args, dict):
    return f"error: arguments for {call.get('name')!r} must be a JSON object"
  return args


def unique_name(name: str, taken: Any) -> str:
  candidate = name[:64]
  i = 2
  while candidate in taken:
    suffix = f"_{i}"
    candidate = name[: 64 - len(suffix)] + suffix
    i += 1
  return candidate


def visible(text: str) -> str:
  return (text or "").strip()


def extra_fields(part: Any, known: set[str]) -> dict[str, Any]:
  extra = getattr(part, "model_extra", None)
  if isinstance(extra, dict):
    out = {k: v for k, v in extra.items() if k not in known and v is not None}
  else:
    out = {}
  # Also preserve provider extras exposed as direct attributes (e.g., mocks or SDK fields).
  for k in ("thinking_blocks", "provider_specific_fields", "extra_content"):
    if k not in known and k not in out:
      v = getattr(part, k, None)
      if v is not None:
        out[k] = v
  return out


def thinking_blocks(
    blocks: list[dict[str, Any]], new: list[Any]
) -> list[dict[str, Any]]:
  """Accumulates streamed Claude `thinking_blocks` deltas.

  Joins consecutive deltas into the current block until a `signature` closes it;
  redacted blocks (containing `data`) arrive whole and are kept separate.
  Preserves exact ordering and opaque bytes of `signature` and `data`.
  """
  out = [dict(b) for b in blocks]
  for b in new:
    if not isinstance(b, dict):
      continue
    last = out[-1] if out else None
    if (
        last is None
        or last.get("signature")
        or last.get("data")
        or b.get("data")
        or (b.get("type") is not None and last.get("type") != b.get("type"))
    ):
      out.append(dict(b))
      continue
    if "thinking" in b and b.get("thinking") is not None:
      last["thinking"] = (last.get("thinking") or "") + b["thinking"]
    if b.get("signature"):
      last["signature"] = b["signature"]
    for k, v in b.items():
      if k not in ("type", "thinking", "signature") and v is not None:
        last[k] = v
  return out


def signed(block: Any) -> bool:
  """Returns whether `block` is a complete signed or redacted thinking block."""
  if not isinstance(block, dict):
    return False
  sig = block.get("signature")
  data = block.get("data")
  return bool(sig) or bool(data)


def drop_thinking(
    message: dict[str, Any], unless: Any = lambda block: False
) -> dict[str, Any]:
  """Filters `thinking_blocks` in `message`, keeping only blocks matching `unless`."""
  if isinstance(message.get("thinking_blocks"), list):
    kept = [b for b in message["thinking_blocks"] if unless(b)]
    if kept:
      message["thinking_blocks"] = kept
    else:
      message.pop("thinking_blocks", None)
  fields = message.get("provider_specific_fields")
  if isinstance(fields, dict) and isinstance(
      fields.get("thinking_blocks"), list
  ):
    kept = [b for b in fields["thinking_blocks"] if unless(b)]
    new_fields = dict(fields)
    if kept:
      new_fields["thinking_blocks"] = kept
    else:
      new_fields.pop("thinking_blocks", None)
    if new_fields:
      message["provider_specific_fields"] = new_fields
    else:
      message.pop("provider_specific_fields", None)
  return message


def merged(old: Any, new: Any, key: str = "") -> Any:
  if key == "thinking_blocks" and isinstance(new, list):
    return thinking_blocks(old if isinstance(old, list) else [], new)
  if old is None:
    return new
  if isinstance(old, str) and isinstance(new, str):
    return old + new
  if isinstance(old, list) and isinstance(new, list):
    return old + new
  if isinstance(old, dict) and isinstance(new, dict):
    out = dict(old)
    for k, v in new.items():
      out[k] = merged(out.get(k), v, k)
    return out
  return new


def _select_compaction_tail(
    body: list[dict[str, Any]], target_tail: int = 4
) -> list[dict[str, Any]]:
  """Selects recent turns from `body` without splitting assistant+tool groups.

  An assistant message declaring `tool_calls` and all immediately following
  `role == "tool"` messages form one atomic group that is either kept whole or
  dropped whole, preventing orphaned tool results.
  """
  if not body:
    return []
  groups: list[list[dict[str, Any]]] = []
  i = 0
  n = len(body)
  while i < n:
    m = body[i]
    if m.get("role") == "assistant" and m.get("tool_calls"):
      grp = [m]
      j = i + 1
      while j < n and body[j].get("role") == "tool":
        grp.append(body[j])
        j += 1
      groups.append(grp)
      i = j
    else:
      groups.append([m])
      i += 1

  # Drop any leading orphaned tool-only groups that have no preceding assistant.
  valid_groups = [g for g in groups if g[0].get("role") != "tool"]
  if not valid_groups:
    return []

  kept: list[list[dict[str, Any]]] = []
  kept_len = 0
  for grp in reversed(valid_groups):
    if not kept:
      kept.append(grp)
      kept_len += len(grp)
      continue
    if kept_len >= target_tail:
      break
    # Do not keep every single group when older groups exist to compact away.
    if len(kept) + 1 >= len(valid_groups):
      break
    kept.append(grp)
    kept_len += len(grp)

  kept.reverse()
  return [m for grp in kept for m in grp]


def marked(messages: list[dict[str, Any]], enable_cache_mark: bool) -> list[dict[str, Any]]:
  """Marks system prompt and latest message for Claude prompt caching."""
  if not enable_cache_mark or not messages:
    return messages
  cache = {"type": "ephemeral"}
  out = list(messages)
  for i in {0, len(out) - 1}:
    c = out[i].get("content")
    if isinstance(c, str) and c:
      out[i] = {
          **out[i],
          "content": [{"type": "text", "text": c, "cache_control": cache}],
      }
  return out


def response_input(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
  """Converts Chat Completions messages into Responses API input items."""
  items: list[dict[str, Any]] = []
  for m in messages:
    role = m.get("role")
    if role == "system":
      continue
    if role == "user":
      items.append({"role": "user", "content": str(m.get("content") or "")})
    elif role == "assistant":
      if m.get("content"):
        items.append({"role": "assistant", "content": str(m["content"])})
      for tc in m.get("tool_calls") or []:
        fn = tc.get("function") or {}
        items.append({
            "type": "function_call",
            "call_id": tc.get("id", ""),
            "name": fn.get("name", ""),
            "arguments": fn.get("arguments", "{}"),
        })
    elif role == "tool":
      items.append({
          "type": "function_call_output",
          "call_id": m.get("tool_call_id", ""),
          "output": str(m.get("content") or ""),
      })
  return items


def chat_usage(usage: Any) -> Any:
  """Normalizes Responses API usage objects to Chat Completions fields."""
  if usage is None:
    return None
  prompt = getattr(usage, "prompt_tokens", None)
  if prompt is None:
    prompt = getattr(usage, "input_tokens", 0) or 0
  completion = getattr(usage, "completion_tokens", None)
  if completion is None:
    completion = getattr(usage, "output_tokens", 0) or 0
  cached = 0
  details = getattr(usage, "prompt_tokens_details", None) or getattr(
      usage, "input_tokens_details", None
  )
  if details is not None:
    cached = getattr(details, "cached_tokens", 0) or 0
  normalized = types.SimpleNamespace(
      prompt_tokens=prompt,
      completion_tokens=completion,
      prompt_tokens_details=types.SimpleNamespace(cached_tokens=cached),
  )
  # Keep the provider's original usage so separately reported cache fields
  # (cache reads/writes) stay visible to the per-task token cap.
  normalized.raw_usage = usage
  return normalized


def _usage_get(obj: Any, name: str) -> Any:
  if obj is None:
    return None
  if isinstance(obj, dict):
    return obj.get(name)
  return getattr(obj, name, None)


def _usage_int(obj: Any, name: str) -> int:
  try:
    return max(0, int(_usage_get(obj, name) or 0))
  except (TypeError, ValueError):
    return 0


def _first_present_int(obj: Any, names: tuple[str, ...]) -> int | None:
  if obj is None:
    return None
  for name in names:
    val = _usage_get(obj, name)
    if val is not None:
      try:
        return max(0, int(val))
      except (TypeError, ValueError):
        return 0
  return None


def normalize_usage(usage: Any) -> tuple[int, int, int]:
  """Normalizes provider usage to inclusive (prompt_tokens, completion_tokens, cached_tokens).

  Semantics:
  - Normalized Chat Completions usage (`prompt_tokens` present, including LiteLLM's
    Anthropic/Vertex-Anthropic converter) already includes cache reads/writes in
    `prompt_tokens` even when top-level `cache_read_input_tokens` /
    `cache_creation_input_tokens` metadata is retained alongside it.
  - Native Anthropic usage (`input_tokens` / `output_tokens` without `prompt_tokens`)
    excludes cache reads/writes from `input_tokens`, so separate cache fields are
    added into the normalized prompt total.
  - Aliases (`cache_read_input_tokens` vs `cache_read_tokens`, etc.) are reconciled
    instead of summed.
  """
  if usage is None:
    return (0, 0, 0)
  raw = _usage_get(usage, "raw_usage") or usage

  chat_prompt = _first_present_int(raw, ("prompt_tokens",))
  has_chat_prompt = chat_prompt is not None
  prompt = chat_prompt if has_chat_prompt else (_first_present_int(raw, ("input_tokens",)) or 0)
  completion = _first_present_int(raw, ("completion_tokens", "output_tokens")) or 0
  reported_total = _first_present_int(raw, ("total_tokens",))

  details = _usage_get(raw, "prompt_tokens_details") or _usage_get(
      raw, "input_tokens_details"
  )
  detail_cached = _first_present_int(details, ("cached_tokens", "cache_read_tokens"))
  top_cache_read = _first_present_int(
      raw, ("cache_read_input_tokens", "cache_read_tokens")
  )
  top_cache_creation = _first_present_int(
      raw, ("cache_creation_input_tokens", "cache_creation_tokens")
  )
  separate_cache = (top_cache_read or 0) + (top_cache_creation or 0)

  if separate_cache > 0:
    if has_chat_prompt:
      # Chat Completions prompt_tokens is inclusive by contract unless total_tokens
      # explicitly proves prompt_tokens excluded the separate cache fields.
      if (
          reported_total is not None
          and reported_total == prompt + completion + separate_cache
      ):
        prompt += separate_cache
    else:
      # Native Anthropic input_tokens excludes cache unless total_tokens explicitly
      # proves input_tokens already included it.
      already_inclusive = (
          reported_total is not None
          and reported_total == prompt + completion
          and prompt >= separate_cache
      )
      if not already_inclusive:
        prompt += separate_cache

  cached = detail_cached if detail_cached is not None else (top_cache_read or 0)
  return (prompt, completion, cached)


def counted_tokens_for_cap(usage: Any) -> int:
  """Tokens of one model call counted toward the per-task token cap.

  Counts inclusive input + output (including cached reads and cache writes)
  without double-counting normalized Chat usage that retains cache metadata.
  """
  prompt, completion, _ = normalize_usage(usage)
  return prompt + completion


class MCPServer(taskbridge.MCPClient):
  """MCP server client wrapper over taskbridge HTTP proxy."""

  def __init__(self, session: taskbridge.Session, spec: dict[str, Any]):
    self.name = str(spec.get("name") or "mcp")
    super().__init__(session, str(spec["url"]))
    self.tools: list[dict[str, Any]] = []

  async def start(self) -> None:
    await self.initialize()
    self.tools = await self.list_tools()

  async def call(self, name: str, arguments: dict[str, Any]) -> str:
    result = await self.call_tool(name, arguments)
    if isinstance(result, str):
      return result
    return json.dumps(result, ensure_ascii=False)


class Reply:
  """Accumulates streamed chunks from Chat Completions or Responses API."""

  def __init__(self):
    self.text = ""
    self.reasoning = ""
    self.calls: dict[int, dict[str, Any]] = {}
    self.extra: dict[str, Any] = {}
    self.usage: Any = None
    self.finish: str | None = None

  def add_call(self, part: Any) -> None:
    idx = getattr(part, "index", None)
    if idx is None:
      idx = len(self.calls)
    fn = getattr(part, "function", None)
    name = getattr(fn, "name", None) if fn is not None else None
    args = getattr(fn, "arguments", None) if fn is not None else None
    cid = getattr(part, "id", None)
    if idx not in self.calls:
      self.calls[idx] = {
          "id": cid or f"call_{idx}",
          "name": name or "",
          "arguments": args or "",
          "extra": extra_fields(part, CALL_FIELDS),
          "function_extra": (
              extra_fields(fn, FUNCTION_FIELDS) if fn is not None else {}
          ),
      }
      return
    entry = self.calls[idx]
    if cid:
      entry["id"] = cid
    if name:
      entry["name"] += name
    if args:
      entry["arguments"] += args
    for k, v in extra_fields(part, CALL_FIELDS).items():
      entry["extra"][k] = merged(entry["extra"].get(k), v, k)
    if fn is not None:
      for k, v in extra_fields(fn, FUNCTION_FIELDS).items():
        entry["function_extra"][k] = merged(
            entry["function_extra"].get(k), v, k
        )

  def message(self) -> dict[str, Any]:
    msg: dict[str, Any] = {"role": "assistant"}
    msg["content"] = self.text or None
    if self.calls:
      tool_calls = []
      for idx in sorted(self.calls):
        c = self.calls[idx]
        fn_obj: dict[str, Any] = {
            "name": c["name"],
            "arguments": c["arguments"],
            **c.get("function_extra", {}),
        }
        tc_obj: dict[str, Any] = {
            "id": c["id"],
            "type": "function",
            "function": fn_obj,
            **c.get("extra", {}),
        }
        tool_calls.append(tc_obj)
      msg["tool_calls"] = tool_calls
    if self.extra:
      msg.update(self.extra)
    return drop_thinking(msg, unless=signed)


class OutOfTime(Exception):
  """Raised when the task deadline does not leave enough time for another call."""


class TokenCapReached(Exception):
  """Raised when recorded counted_tokens has reached max_task_tokens."""


class CutOff(TimeoutError):
  """Raised when an active LLM stream is cut off by the task deadline.

  On Python 3.11+, asyncio.TimeoutError is the builtin TimeoutError. Inheriting
  the builtin keeps the same runtime MRO and lets analyzers see a BaseException.
  """


class StreamBadRequest(openai.OpenAIError):
  """Raised when a streaming error payload indicates a 400-class bad request."""


class StreamCut(openai.OpenAIError):
  """Raised when a streaming response disconnects mid-flight."""


def stream_error(error: Any) -> openai.OpenAIError:
  if isinstance(error, dict):
    code = str(error.get("type") or error.get("code") or "").lower()
    msg = str(error.get("message") or error)
  else:
    code = str(getattr(error, "type", "") or getattr(error, "code", "")).lower()
    msg = str(getattr(error, "message", "") or error)
  if code in BAD_REQUEST:
    return StreamBadRequest(msg)
  return StreamCut(msg)


class EngineeringHarness:
  """Autonomous physical-engineering agent harness with survey, guards & verification."""

  def __init__(
      self,
      session: taskbridge.Session,
      config: HarnessConfig | None = None,
      client: Any | None = None,
  ):
    self.session = session
    self.config = config or HarnessConfig.from_env()
    self.client = client or openai.AsyncOpenAI()
    self.telemetry = TaskTelemetry.start(
        instruction=session.instruction,
        model_api=self.config.model_api,
        model_name=self.config.model_name,
    )
    self.budget = BudgetGuard(
        max_steps=self.config.max_steps,
        max_budget_usd=self.config.max_budget_usd,
        finish_margin_sec=self.config.finish_margin_sec,
        verify_reserve_sec=self.config.verify_reserve_sec,
    )
    self.loop_breaker = LoopBreaker()

    self.tools: list[dict[str, Any]] = list(WORKER_TOOLS)
    self.mcp: dict[str, tuple[MCPServer, dict[str, Any]]] = {}
    self.messages: list[dict[str, Any]] = []
    self.prompt_tokens = 0
    self.counted_tokens = 0
    self.output_ceiling = self.config.max_output_tokens
    self.context_window: int | None = None
    self.max_output = self.output_ceiling
    self.token_limit = "max_completion_tokens"
    self.effort: dict[str, Any] = (
        {"reasoning_effort": self.config.reasoning_effort}
        if self.config.reasoning_effort
        else {}
    )
    self.responses = self.config.use_responses_default
    self.finish_margin = self.config.finish_margin_sec
    self.workspace_manifest = ""
    self.expected_deliverables: list[str] = []

  async def run(self) -> str:
    """Executes Survey -> Plan & Work -> Deliverable Check -> Independent Verify."""
    mcp_note = await self.connect_mcp()
    left = self.session.time_left()
    self.finish_margin = self.budget.effective_finish_margin(left)

    # Phase 1: Deterministic Workspace Survey
    initial_files: set[str] = set()
    if self.config.enable_survey:
      t0 = time.time()
      survey_res = await run_workspace_survey_detailed(
          self.session, mcp_names=list(self.mcp.keys())
      )
      self.workspace_manifest = survey_res.manifest
      initial_files = survey_res.initial_files
      self.telemetry.record_phase("survey", time.time() - t0)

    # Phase 2: Deliverable Contract Extraction
    self.expected_deliverables = extract_deliverable_paths(
        self.session.instruction,
        workdir=self.session.workdir,
        initial_files=initial_files,
    )
    self.telemetry.deliverables_expected = list(self.expected_deliverables)
    if self.expected_deliverables:
      await self.session.log(
          f"Deliverable contract ({len(self.expected_deliverables)}): "
          + ", ".join(self.expected_deliverables)
      )

    # Build initial worker conversation
    user_parts = [self.session.instruction]
    if self.workspace_manifest:
      user_parts.append(self.workspace_manifest)
    if self.expected_deliverables:
      user_parts.append(
          "### Detected Deliverable Paths (verify every one before finishing)\n"
          + "\n".join(f"- {p}" for p in self.expected_deliverables)
      )

    self.messages = [
        {
            "role": "system",
            "content": WORKER_SYSTEM_PROMPT.format(
                workdir=self.session.workdir,
                mcp=mcp_note,
                minutes=int(left / 60) if left else "unlimited",
                domain_helpers=DOMAIN_HELPERS_NOTE,
            ),
        },
        {"role": "user", "content": "\n\n".join(user_parts)},
    ]

    # Phase 3 & 4: Guarded Worker Loop + Deliverable Gate + Independent Verification
    final_text = await self._worker_loop()
    return final_text

  async def _finalize_and_log(self, text: str, reason: str) -> str:
    self.telemetry.loop_breaks = self.loop_breaker.breaks_triggered
    self.telemetry.finalize(termination_reason=reason)
    await self.session.log(self.telemetry.summary_line())
    if self.config.telemetry_log_path:
      self.telemetry.persist(self.config.telemetry_log_path)
    return text or self.session.final_message

  def token_cap_reached(self) -> bool:
    cap = self.config.max_task_tokens
    return cap > 0 and self.counted_tokens >= cap

  async def _stop_on_token_cap(self, work_t0: float) -> str:
    self.telemetry.record_phase("work", time.time() - work_t0)
    self.telemetry.add_failure(FailureCategory.TOKEN_CAP)
    await self.session.log(
        f"Token cap reached ({self.counted_tokens} >="
        f" {self.config.max_task_tokens} tokens, including cache tokens);"
        " stopping cleanly."
    )
    return await self._finalize_and_log(
        self.session.final_message, FailureCategory.TOKEN_CAP
    )

  async def _worker_loop(self) -> str:
    nudges = 0
    deliverable_nudges = 0
    head = ""
    work_t0 = time.time()

    while True:
      if self.token_cap_reached():
        # Clean stop: no extra model call, keep the deliverables on disk and
        # the last summary; the run ends and is submitted as usual.
        return await self._stop_on_token_cap(work_t0)

      decision = self.budget.check(
          step_count=self.telemetry.step_count,
          cost_usd=self.telemetry.estimated_cost_usd,
          time_left_sec=self.session.time_left(),
          finish_margin_sec=self.finish_margin,
      )
      if decision.should_stop:
        self.telemetry.record_phase("work", time.time() - work_t0)
        if decision.failure_category:
          self.telemetry.add_failure(decision.failure_category)
        summary = (
            self.session.final_message
            if self.token_cap_reached()
            else await self.finish(decision.reason)
        )
        return await self._finalize_and_log(summary, decision.failure_category or "stopped")

      if decision.warning:
        self.messages.append({"role": "user", "content": decision.warning})

      self.telemetry.step_count += 1
      try:
        reply = await self.complete(self.messages, self.tools, head=head)
      except TokenCapReached:
        return await self._stop_on_token_cap(work_t0)
      except OutOfTime:
        self.telemetry.record_phase("work", time.time() - work_t0)
        self.telemetry.add_failure(FailureCategory.TIMEOUT)
        summary = await self.finish(
            "Time is almost up, and the model is not answering."
        )
        return await self._finalize_and_log(summary, FailureCategory.TIMEOUT)
      except CutOff:
        self.telemetry.record_phase("work", time.time() - work_t0)
        self.telemetry.add_failure(FailureCategory.TIMEOUT)
        summary = await self.finish("Time is almost up.")
        return await self._finalize_and_log(summary, FailureCategory.TIMEOUT)
      except openai.OpenAIError as exc:
        err_low = str(exc).lower()
        if (
            ("safety" in err_low or "content_filter" in err_low or "flagged" in err_low)
            and getattr(self, "_safety_retries", 0) < 2
            and len(self.messages) > 3
        ):
          self._safety_retries = getattr(self, "_safety_retries", 0) + 1
          await self.session.log(
              f"Safety/content filter error (retry {self._safety_retries}/2); sanitizing context."
          )
          for m in reversed(self.messages):
            if m.get("role") == "tool" and isinstance(m.get("content"), str) and len(m["content"]) > 4000:
              m["content"] = m["content"][:2000] + "\n... [truncated after upstream safety filter] ..."
              break
          continue
        self.telemetry.record_phase("work", time.time() - work_t0)
        self.telemetry.add_failure(FailureCategory.API_ERROR)
        await self.session.log(f"API error terminating loop: {exc}")
        return await self._finalize_and_log(
            self.session.final_message or f"Stopped due to API error: {exc}",
            FailureCategory.API_ERROR,
        )

      arguments = [parse_arguments(call) for call in reply.calls.values()]
      if reply.text or reply.calls:
        self.messages.append(reply.message())
      text = visible(head + reply.text)
      if text:
        self.session.final_message = text

      # Model wants to finish (no tool calls)
      if not reply.calls:
        if self.token_cap_reached():
          return await self._stop_on_token_cap(work_t0)
        if visible(reply.text) and reply.finish == "length":
          nudges, head = 0, head + reply.text
          self.messages.append({
              "role": "user",
              "content": (
                  f"Your reply was cut off at the {self.max_output}-token"
                  " output limit. Continue where it stopped, and put long"
                  " content in files with write_file rather than in a reply."
              ),
          })
          continue

        if not visible(reply.text) and nudges < 2:
          nudges += 1
          self.messages.append({
              "role": "user",
              "content": (
                  "Continue the task; when it is done, answer with your"
                  " summary of the deliverables."
              ),
          })
          continue

        # Gate 1: Structured Deliverable Verification
        report = DeliverableReport(expected=list(self.expected_deliverables))
        if self.config.enable_deliverable_check:
          dt0 = time.time()
          report = await verify_deliverables(
              self.session,
              self.expected_deliverables,
              instruction=self.session.instruction,
          )
          self.telemetry.record_phase("deliverable_check", time.time() - dt0)
          self.telemetry.deliverables_verified = list(report.verified)
          if not report.checked or not report.all_passed:
            if deliverable_nudges < self.config.max_deliverable_nudges:
              deliverable_nudges += 1
              nudges, head = 0, ""
              await self.session.log(
                  f"Deliverable gate nudge #{deliverable_nudges}: "
                  f"checked={report.checked} missing={len(report.missing)} "
                  f"invalid={len(report.invalid)}"
              )
              self.messages.append({
                  "role": "user",
                  "content": DELIVERABLE_NUDGE_PROMPT.format(
                      issues=report.format_issues()
                  ),
              })
              continue
            if report.missing:
              self.telemetry.add_failure(FailureCategory.MISSING_DELIVERABLE)
            if report.invalid:
              self.telemetry.add_failure(FailureCategory.DELIVERABLE_INVALID)

        # Gate 2: Independent Fresh-Context Verification Loop
        if (
            self.config.enable_verifier
            and self.telemetry.verify_rounds < self.config.max_verify_rounds
            and self.budget.can_run_verifier(
                cost_usd=self.telemetry.estimated_cost_usd,
                time_left_sec=self.session.time_left(),
                finish_margin_sec=self.finish_margin,
            )
        ):
          if self.token_cap_reached():
            return await self._stop_on_token_cap(work_t0)
          vt0 = time.time()
          try:
            verdict = await self.run_verifier(
                worker_summary=text or self.session.final_message,
                deliverable_report=report,
            )
          except TokenCapReached:
            self.telemetry.record_phase("verify", time.time() - vt0)
            return await self._stop_on_token_cap(work_t0)
          self.telemetry.record_phase("verify", time.time() - vt0)
          self.telemetry.verify_rounds += 1
          if verdict.passed:
            # Re-open the closed package. A PASS summary is not evidence that
            # the files on disk are complete.
            if self.config.enable_deliverable_check:
              report = await verify_deliverables(
                  self.session,
                  self.expected_deliverables,
                  instruction=self.session.instruction,
              )
              self.telemetry.deliverables_verified = list(report.verified)
              if not report.checked or not report.all_passed:
                self.telemetry.verify_passed = False
                if report.missing:
                  self.telemetry.add_failure(FailureCategory.MISSING_DELIVERABLE)
                if report.invalid or not report.checked:
                  self.telemetry.add_failure(FailureCategory.DELIVERABLE_INVALID)
                if deliverable_nudges < self.config.max_deliverable_nudges:
                  deliverable_nudges += 1
                  nudges, head = 0, ""
                  self.messages.append({
                      "role": "user",
                      "content": DELIVERABLE_NUDGE_PROMPT.format(
                          issues=report.format_issues()
                      ),
                  })
                  continue
                self.telemetry.record_phase("work", time.time() - work_t0)
                return await self._finalize_and_log(
                    text or self.session.final_message, "deliverable_invalid"
                )
            self.telemetry.verify_passed = True
            self.telemetry.record_phase("work", time.time() - work_t0)
            return await self._finalize_and_log(
                text or self.session.final_message, "verified_pass"
            )

          if verdict.has_hard_constraint_issue:
            self.telemetry.add_failure(FailureCategory.CONSTRAINT_VIOLATION)

          if self.telemetry.verify_rounds < self.config.max_verify_rounds:
            # Send concrete defects back to worker AND re-verify after fixes
            nudges, head = 0, ""
            fix_block = "\n".join(
                f"{i + 1}. {issue}" for i, issue in enumerate(verdict.issues)
            )
            await self.session.log(
                f"Verifier round {self.telemetry.verify_rounds} found"
                f" {len(verdict.issues)} issue(s); sending back for fixes."
            )
            self.messages.append({
                "role": "user",
                "content": (
                    "Independent engineering QA verification found the"
                    " following issues that MUST be fixed before"
                    f" submission:\n{fix_block}\n\nFix every item, re-run"
                    " your calculations/checks in Python, and then provide an"
                    " updated final summary (it will be re-verified)."
                ),
            })
            continue
          else:
            self.telemetry.add_failure(FailureCategory.VERIFY_EXHAUSTED)

        if self.config.enable_deliverable_check:
          report = await verify_deliverables(
              self.session,
              self.expected_deliverables,
              instruction=self.session.instruction,
          )
          self.telemetry.deliverables_verified = list(report.verified)
          if not report.checked or not report.all_passed:
            if report.missing:
              self.telemetry.add_failure(FailureCategory.MISSING_DELIVERABLE)
            if report.invalid or not report.checked:
              self.telemetry.add_failure(FailureCategory.DELIVERABLE_INVALID)
            self.telemetry.record_phase("work", time.time() - work_t0)
            return await self._finalize_and_log(
                text or self.session.final_message, "deliverable_invalid"
            )

        self.telemetry.record_phase("work", time.time() - work_t0)
        return await self._finalize_and_log(
            text or self.session.final_message, "completed"
        )

      # Execute tool calls with LoopBreaker + bounded output truncation
      nudges, head = 0, ""
      loop_abort = False
      for call, args in zip(reply.calls.values(), arguments):
        tool_name = call["name"]
        self.telemetry.record_tool_call(tool_name)
        loop_msg = self.loop_breaker.record_call(tool_name, args)
        if loop_msg:
          await self.session.log(loop_msg)
          result = loop_msg
          if self.loop_breaker.should_abort:
            loop_abort = True
        else:
          result = (
              await self.run_tool(tool_name, args, read_only=False)
              if isinstance(args, dict)
              else args
          )
          if isinstance(result, str) and result.startswith("error:"):
            err_msg = self.loop_breaker.record_error(tool_name, result)
            if err_msg:
              await self.session.log(err_msg)
              result = f"{result}\n{err_msg}"
              if self.loop_breaker.should_abort:
                loop_abort = True

        if reply.finish == "length" and isinstance(args, str):
          result += (
              f" Your reply hit the {self.max_output}-token output limit;"
              " write large files in parts."
          )
        self.messages.append({
            "role": "tool",
            "tool_call_id": call["id"],
            "content": clip_output(result, self.config.tool_result_chars),
        })

      if loop_abort:
        self.telemetry.record_phase("work", time.time() - work_t0)
        self.telemetry.add_failure(FailureCategory.LOOP_BROKEN)
        summary = (
            self.session.final_message
            if self.token_cap_reached()
            else await self.finish(
                "Repeated tool loop detected; stopping work to preserve budget."
            )
        )
        return await self._finalize_and_log(summary, FailureCategory.LOOP_BROKEN)

      left = self.session.time_left()
      if left is not None:
        self.messages[-1]["content"] += f"\n[{int(left // 60)} minutes left]"
      if self.prompt_tokens > self.compact_at():
        await self.compact()

  async def run_verifier(
      self,
      worker_summary: str,
      deliverable_report: DeliverableReport,
  ):
    """Runs an independent fresh-context QA verification pass with read-only tools."""
    verifier_messages: list[dict[str, Any]] = [
        {
            "role": "system",
            "content": VERIFIER_SYSTEM_PROMPT.format(
                workdir=self.session.workdir
            ),
        },
        {
            "role": "user",
            "content": (
                "### Original Task Instruction\n"
                f"{self.session.instruction}\n\n"
                f"{self.workspace_manifest}\n\n"
                f"{deliverable_report.format_summary()}\n\n"
                "### Engineer's Final Summary\n"
                f"{worker_summary}\n\n"
                "Inspect the deliverables using your read-only tools, recompute"
                " key numbers and hard constraints in Python, and reply either"
                " PASS or a numbered list of concrete fixes."
            ),
        },
    ]
    v_tools = list(VERIFIER_TOOLS)
    if self.mcp:
      v_tools.append(MCP_TOOLS[0])  # read-only mcp_find

    last_text = ""
    for _ in range(self.config.max_verifier_steps):
      if self.token_cap_reached():
        raise TokenCapReached(
            f"Token cap reached ({self.counted_tokens} >="
            f" {self.config.max_task_tokens})"
        )
      left = self.session.time_left()
      if left is not None and left < self.finish_margin:
        break
      try:
        reply = await self.complete(verifier_messages, v_tools, head="")
      except TokenCapReached:
        raise
      except (CutOff, OutOfTime, openai.OpenAIError):
        break

      if reply.text or reply.calls:
        verifier_messages.append(reply.message())
      if visible(reply.text):
        last_text = visible(reply.text)
      if not reply.calls:
        return parse_verifier_verdict(last_text)

      for call in reply.calls.values():
        args = parse_arguments(call)
        tool_name = call["name"]
        self.telemetry.record_tool_call(f"verify:{tool_name}")
        result = (
            await self.run_tool(tool_name, args, read_only=True)
            if isinstance(args, dict)
            else args
        )
        verifier_messages.append({
            "role": "tool",
            "tool_call_id": call["id"],
            "content": clip_output(result, self.config.tool_result_chars),
        })

    # If verifier ran out of steps without final verdict, force a final verdict call
    if self.token_cap_reached():
      raise TokenCapReached(
          f"Token cap reached ({self.counted_tokens} >="
          f" {self.config.max_task_tokens})"
      )
    verifier_messages.append({
        "role": "user",
        "content": (
            "Verification step limit reached. Render your verdict now: either"
            " PASS or a numbered list of concrete defects."
        ),
    })
    try:
      reply = await self.complete(
          verifier_messages, v_tools, tool_choice="none", head=""
      )
      if visible(reply.text):
        last_text = visible(reply.text)
    except TokenCapReached:
      raise
    except (CutOff, OutOfTime, openai.OpenAIError):
      pass
    return parse_verifier_verdict(last_text)

  async def finish(self, why: str) -> str:
    """Prompts the model for a final summary without tools."""
    if self.token_cap_reached():
      return self.session.final_message
    self.messages.append({
        "role": "user",
        "content": (
            f"{why} Stop working now and answer with your final summary:"
            " what you delivered, exact file paths, key numerical results, and"
            " any remaining caveats."
        ),
    })
    left = self.session.time_left()
    reserve = (
        0 if left is None else left - max(5, taskbridge.time_share(left, 30))
    )
    try:
      reply = await self.complete(
          self.messages,
          self.tools,
          tool_choice="none",
          reserve=reserve,
          head="",
      )
      text = visible(reply.text)
    except (CutOff, openai.OpenAIError, OutOfTime, TokenCapReached):
      text = ""
    return text or self.session.final_message

  async def connect_mcp(self) -> str:
    """Connects to all MCP servers declared in the task opening frame."""
    for spec in self.session.mcp_servers:
      server = MCPServer(self.session, spec)
      try:
        await server.start()
      except (taskbridge.TaskError, RuntimeError, ValueError) as exc:
        await self.session.log(f"MCP server {server.name} unavailable: {exc}")
        continue
      for t in server.tools:
        name = re.sub(r"[^A-Za-z0-9_-]", "_", f"{server.name}__{t['name']}")
        self.mcp[unique_name(name, self.mcp)] = (server, t)
      await self.session.log(
          f"MCP server {server.name}: {len(server.tools)} tools"
      )
    if not self.mcp:
      return ""
    functions = [
        {
            "type": "function",
            "function": {
                "name": name,
                "description": (t.get("description") or t["name"])[:1024],
                "parameters": (
                    {
                        k: v
                        for k, v in (t.get("inputSchema") or {}).items()
                        if k != "$schema"
                    }
                    or {"type": "object", "properties": {}}
                ),
            },
        }
        for name, (_, t) in self.mcp.items()
    ]
    if (
        len(json.dumps(functions)) <= DIRECT_MCP_CHARS
        and len(self.tools) + len(functions) <= MAX_TOOLS
    ):
      self.tools += functions
      return MCP_DIRECT_NOTE
    self.tools += MCP_TOOLS
    servers: dict[str, list[str]] = {}
    for name, (server, _) in self.mcp.items():
      servers.setdefault(server.name, []).append(name)
    return MCP_CATALOG_NOTE.format(
        catalog="\n".join(
            f"{s}: {', '.join(names)}" for s, names in servers.items()
        )
    )

  def find_mcp(self, query: str) -> str:
    words = [w for w in re.split(r"[^a-z0-9]+", query.lower()) if w]

    def score(item):
      name, (_, t) = item
      text = f"{name} {t.get('description') or ''}".lower()
      return (
          (query == name) * 100
          + sum(w in name.lower() for w in words) * 3
          + sum(w in text for w in words)
      )

    best = [
        item
        for item in sorted(self.mcp.items(), key=score, reverse=True)[:8]
        if score(item) > 0
    ]
    if not best:
      return f"no tool matches {query!r}; see the MCP catalog in the system prompt"
    found = [
        f"{name}: {(t.get('description') or '')[:400]}\nparameters:"
        f" {json.dumps(t.get('inputSchema') or {})}"
        for name, (_, t) in best
    ]
    while (
        len(found) > 1
        and len("\n\n".join(found)) > self.config.tool_result_chars
    ):
      found.pop()
    return "\n\n".join(found)

  async def complete(
      self,
      messages: list[dict[str, Any]],
      tools: list[dict[str, Any]],
      tool_choice: str = "auto",
      reserve: float | None = None,
      head: str = "",
  ) -> Reply:
    """Streams one model completion with retries and adaptive 400 remedies."""
    if reserve is None:
      reserve = self.finish_margin
    remedied: set[str] = set()
    using_active = messages is self.messages

    for attempt in range(len(RETRY_WAITS) + 1):
      if self.token_cap_reached():
        raise TokenCapReached(
            f"Token cap reached ({self.counted_tokens} >="
            f" {self.config.max_task_tokens})"
        )
      if using_active:
        messages = self.messages
      left = self.session.time_left()
      timeout = None
      if left is not None:
        avail = left - reserve
        if avail <= 2:
          raise OutOfTime("No time left before reserve")
        timeout = max(5.0, avail)

      try:
        coro = (
            self.respond(messages, tools, tool_choice)
            if self.responses
            else self.stream(messages, tools, tool_choice)
        )
        reply = (
            await asyncio.wait_for(coro, timeout=timeout)
            if timeout is not None
            else await coro
        )
        await self.record(reply)
        return reply
      except asyncio.TimeoutError as exc:
        raise CutOff("Model call exceeded remaining time") from exc
      except (openai.BadRequestError, StreamBadRequest) as exc:
        err = str(exc)
        if await self.remedy(err, remedied, messages):
          if self.token_cap_reached():
            raise TokenCapReached(
                f"Token cap reached ({self.counted_tokens} >="
                f" {self.config.max_task_tokens})"
            ) from exc
          continue
        raise
      except (
          openai.RateLimitError,
          openai.APITimeoutError,
          openai.APIConnectionError,
          openai.InternalServerError,
          StreamCut,
      ) as exc:
        if attempt >= len(RETRY_WAITS):
          raise
        wait = RETRY_WAITS[attempt]
        left = self.session.time_left()
        if left is not None and left - reserve <= wait + 5:
          raise OutOfTime(f"Out of time during retry wait after: {exc}") from exc
        await self.session.log(
            f"Transient API error ({type(exc).__name__}), retrying in {wait}s"
        )
        await asyncio.sleep(wait)

    raise RuntimeError("Unreachable retry exhaustion")

  async def remedy(
      self,
      error: str,
      remedied: set[str],
      messages: list[dict[str, Any]],
  ) -> bool:
    """Applies one-shot compatibility fixes for endpoint-specific 400 errors."""
    if not self.responses and RESPONSES_ONLY.search(error):
      self.responses = True
      return True
    if (
        self.token_limit == "max_completion_tokens"
        and "max_completion_tokens" in error
        and UNSUPPORTED.search(error)
    ):
      self.token_limit = "max_tokens"
      return True
    if (
        self.effort
        and "reasoning_effort" in error
        and UNSUPPORTED.search(error)
    ):
      self.effort = {}
      return True
    if CONTEXT_FULL.search(error):
      m = WINDOW_RE.search(error)
      if m:
        win = int(next(g for g in m.groups() if g))
        self.context_window = win
      if "compact" not in remedied and messages is self.messages:
        remedied.add("compact")
        if await self.compact(force=True):
          return True
      if self.output_ceiling > MIN_OUTPUT:
        self.output_ceiling = max(MIN_OUTPUT, self.output_ceiling // 2)
        return True
    return False

  def output_limit(self) -> int:
    limit = self.output_ceiling
    if self.context_window is not None:
      room = self.context_window - self.prompt_tokens - CONTEXT_MARGIN
      limit = max(MIN_OUTPUT, min(limit, room))
    self.max_output = limit
    return limit

  def compact_at(self) -> int:
    cap = self.config.compact_at_tokens
    if self.context_window is not None:
      cap = min(cap, max(MIN_OUTPUT * 2, self.context_window - self.output_ceiling - CONTEXT_MARGIN))
    return cap

  def estimate_prompt_tokens(self, messages: list[dict[str, Any]] | None = None) -> int:
    msgs = messages if messages is not None else self.messages
    return sum(len(json.dumps(m, default=str)) for m in msgs) // 4

  async def stream(
      self,
      messages: list[dict[str, Any]],
      tools: list[dict[str, Any]],
      tool_choice: str = "auto",
  ) -> Reply:
    """Calls Chat Completions streaming API."""
    kwargs: dict[str, Any] = {
        "model": self.config.model_name,
        "messages": marked(messages, self.config.cache_mark),
        "stream": True,
        "stream_options": {"include_usage": True},
        self.token_limit: self.output_limit(),
        **self.effort,
    }
    if tools and tool_choice != "none":
      kwargs["tools"] = tools
      kwargs["tool_choice"] = tool_choice
    elif tools and tool_choice == "none":
      kwargs["tools"] = tools
      kwargs["tool_choice"] = "none"

    reply = Reply()
    saw_finish = False
    stream = await self.client.chat.completions.create(**kwargs)
    async for chunk in stream:
      err = getattr(chunk, "error", None)
      if err is not None:
        raise stream_error(err)
      if getattr(chunk, "usage", None) is not None:
        reply.usage = chunk.usage
      choices = getattr(chunk, "choices", None) or []
      if not choices:
        continue
      choice = choices[0]
      finish_reason = getattr(choice, "finish_reason", None)
      if isinstance(finish_reason, str) and finish_reason:
        reply.finish = finish_reason
        saw_finish = True
      delta = getattr(choice, "delta", None)
      if delta is None:
        continue
      content = getattr(delta, "content", None)
      if content:
        reply.text += content
      for tc in getattr(delta, "tool_calls", None) or []:
        reply.add_call(tc)
      for k, v in extra_fields(delta, DELTA_FIELDS).items():
        reply.extra[k] = merged(reply.extra.get(k), v, k)
    if not saw_finish:
      raise StreamCut("Stream ended without finish_reason")
    return reply

  async def respond(
      self,
      messages: list[dict[str, Any]],
      tools: list[dict[str, Any]],
      tool_choice: str = "auto",
  ) -> Reply:
    """Calls OpenAI Responses streaming API (for gpt-6 and responses-only models)."""
    instructions = ""
    for m in messages:
      if m.get("role") == "system":
        instructions = str(m.get("content") or "")
        break
    resp_tools = [
        {
            "type": "function",
            "name": t["function"]["name"],
            "description": t["function"].get("description", ""),
            "parameters": t["function"].get("parameters", {}),
        }
        for t in tools
    ]
    kwargs: dict[str, Any] = {
        "model": self.config.model_name,
        "instructions": instructions,
        "input": response_input(messages),
        "max_output_tokens": self.output_limit(),
        "stream": True,
    }
    if self.effort.get("reasoning_effort"):
      kwargs["reasoning"] = {"effort": self.effort["reasoning_effort"]}
    if resp_tools:
      kwargs["tools"] = resp_tools
      kwargs["tool_choice"] = tool_choice

    reply = Reply()
    saw_finish = False
    stream = await self.client.responses.create(**kwargs)
    async for event in stream:
      kind = getattr(event, "type", "")
      if kind == "response.output_text.delta":
        reply.text += getattr(event, "delta", "") or ""
      elif kind == "response.completed" or kind == "response.incomplete":
        done = getattr(event, "response", None)
        if done is not None:
          for item in getattr(done, "output", None) or []:
            if getattr(item, "type", "") == "function_call":
              idx = len(reply.calls)
              reply.calls[idx] = {
                  "id": getattr(item, "call_id", f"call_{idx}"),
                  "name": getattr(item, "name", ""),
                  "arguments": getattr(item, "arguments", "{}"),
                  "extra": {},
                  "function_extra": {},
              }
          reply.usage = chat_usage(getattr(done, "usage", None))
          if kind == "response.completed":
            reply.finish = "tool_calls" if reply.calls else "stop"
          else:
            reply.finish = "length"
          saw_finish = True
    if not saw_finish:
      raise StreamCut("Stream ended without finish_reason")
    return reply

  async def record(self, reply: Reply) -> None:
    if reply.usage is None:
      self.prompt_tokens = self.estimate_prompt_tokens()
      return
    p, c, cached = normalize_usage(reply.usage)
    self.prompt_tokens = p
    self.telemetry.record_llm_usage(p, c, cached)
    self.counted_tokens += p + c
    await self.session.usage(self.config.model_name, p, c, cached)

  async def run_tool(
      self,
      name: str,
      args: dict[str, Any],
      read_only: bool = False,
  ) -> str:
    """Dispatches a tool call with read-only enforcement during verification."""
    await self.session.log(f"{name} {json.dumps(args)[:400]}")
    if read_only and name in ("write_file", "edit_file", "mcp_call"):
      return f"error: tool {name!r} is disabled during read-only verification"
    try:
      if name == "mcp_call":
        target = str(args.get("tool", ""))
        call_args = args.get("arguments") or {}
        if isinstance(call_args, str):
          call_args = json.loads(call_args)
        if target not in self.mcp:
          return f"error: no tool named {target!r}; use mcp_find"
        server, t = self.mcp[target]
        return await server.call(t["name"], call_args)
      if name in self.mcp:
        if read_only:
          return f"error: MCP tool {name!r} is disabled during read-only verification"
        server, t = self.mcp[name]
        return await server.call(t["name"], args)
      if name == "mcp_find":
        return self.find_mcp(str(args.get("query", "")))
      handler = {
          "bash": self.bash,
          "read_file": self.read_file,
          "write_file": self.write_file,
          "edit_file": self.edit_file,
      }.get(name)
      if handler is None:
        return f"error: unknown tool {name!r}"
      return await handler(**args)
    except taskbridge.TaskError as exc:
      self.telemetry.add_failure(FailureCategory.TOOL_ERROR)
      return f"error: {exc}"
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
      return f"error: invalid arguments for {name!r}: {exc}"

  def resolve_path(self, path: str) -> str:
    if path.startswith("/"):
      return posixpath.normpath(path)
    return posixpath.normpath(posixpath.join(self.session.workdir, path))

  async def bash(self, command: str, timeout_sec: int = 120) -> str:
    timeout = max(5, min(int(timeout_sec or 120), 600))
    res = await self.session.exec(command, timeout_sec=timeout)
    if isinstance(res, dict):
      exit_code = res.get("exit_code", 0)
      parts = [f"exit_code: {exit_code}"]
      if res.get("timed_out"):
        parts.append("timed_out: true")
      if res.get("output"):
        parts.append(f"output:\n{res['output']}")
      else:
        if res.get("stdout"):
          parts.append(f"stdout:\n{res['stdout']}")
        if res.get("stderr"):
          parts.append(f"stderr:\n{res['stderr']}")
      return "\n".join(parts)
    parts = [f"exit_code: {res.exit_code}"]
    if getattr(res, "stdout", ""):
      parts.append(f"stdout:\n{res.stdout}")
    if getattr(res, "stderr", ""):
      parts.append(f"stderr:\n{res.stderr}")
    return "\n".join(parts)

  async def read_file(self, path: str) -> str:
    target = self.resolve_path(path)
    ext = posixpath.splitext(target)[1].lower()
    if ext in (".pdf", ".xlsx", ".xlsm", ".docx", ".zip"):
      return await self._read_structured_binary(target, ext)
    data = await self.session.read_file(target)
    if isinstance(data, (bytes, bytearray)):
      head = bytes(data[:1024])
      if b"\x00" in head or head.startswith((b"PK\x03\x04", b"%PDF-")):
        return (
            f"[Binary file {target} ({len(data):,} bytes) cannot be read as raw text. "
            "Use bash with Python/CLI tools to inspect its structure.]"
        )
      return data.decode("utf-8", "replace")
    if isinstance(data, str) and (
        "\x00" in data[:1024] or data.startswith(("PK\x03\x04", "%PDF-"))
    ):
      return (
          f"[Binary file {target} ({len(data):,} chars) cannot be read as raw text. "
          "Use bash with Python/CLI tools to inspect its structure.]"
      )
    return str(data)

  async def _read_structured_binary(self, target: str, ext: str) -> str:
    """Extracts human-readable text/structure for binary office/PDF/zip files."""
    script = r"""
import os, shutil, subprocess, sys, xml.etree.ElementTree as ET, zipfile
p, ext = sys.argv[1], sys.argv[2]
if not os.path.exists(p):
    print(f"error: file not found: {p}")
    sys.exit(0)
size = os.path.getsize(p)
if ext == ".pdf":
    if shutil.which("pdftotext"):
        r = subprocess.run(["pdftotext", "-layout", p, "-"], capture_output=True, text=True, timeout=30)
        if r.returncode == 0 and r.stdout.strip():
            print(f"[PDF text extracted via pdftotext from {p} ({size:,} B)]\n" + r.stdout[:20000])
            sys.exit(0)
    try:
        import pypdf
        reader = pypdf.PdfReader(p)
        pages = [f"--- Page {i+1}/{len(reader.pages)} ---\n" + (pg.extract_text() or "") for i, pg in enumerate(reader.pages[:15])]
        print(f"[PDF text via pypdf from {p} ({len(reader.pages)} pages)]\n" + "\n".join(pages)[:20000])
    except Exception as e:
        print(f"[Binary PDF {p} ({size:,} B); extraction failed: {e}. Inspect via bash.]")
elif ext in (".xlsx", ".xlsm"):
    try:
        import openpyxl
        wb = openpyxl.load_workbook(p, data_only=True, read_only=True)
        out = [f"[XLSX {p} ({size:,} B) sheets={wb.sheetnames}]"]
        for name in wb.sheetnames[:8]:
            ws = wb[name]
            out.append(f"\n--- Sheet: {name} ---")
            for idx, row in enumerate(ws.iter_rows(values_only=True)):
                if idx >= 40:
                    out.append("... (more rows; inspect full sheet in Python/openpyxl)")
                    break
                if any(v is not None for v in row):
                    out.append("\t".join("" if v is None else str(v) for v in row[:20]))
        print("\n".join(out)[:20000])
    except Exception:
        with zipfile.ZipFile(p, "r") as zf:
            print(f"[XLSX zip {p} ({size:,} B) members={zf.namelist()[:30]} -- use Python openpyxl/zipfile in bash]")
elif ext == ".docx":
    try:
        import docx
        d = docx.Document(p)
        parts = [f"[DOCX {p} ({size:,} B) paragraphs={len(d.paragraphs)} tables={len(d.tables)}]"]
        for para in d.paragraphs[:150]:
            if para.text.strip():
                parts.append(para.text)
        for ti, tbl in enumerate(d.tables[:10]):
            parts.append(f"\n--- Table {ti+1} ---")
            for row in tbl.rows[:30]:
                parts.append("\t".join(c.text.strip().replace("\n", " ") for c in row.cells))
        print("\n".join(parts)[:20000])
    except Exception:
        try:
            with zipfile.ZipFile(p, "r") as zf:
                root = ET.fromstring(zf.read("word/document.xml"))
                texts = [t.text for t in root.iter() if t.tag.endswith("}t") and t.text]
                print(f"[DOCX XML text from {p} ({size:,} B)]\n" + " ".join(texts)[:20000])
        except Exception as e:
            print(f"[Binary/corrupt DOCX {p} ({size:,} B): {e}]")
elif ext == ".zip":
    with zipfile.ZipFile(p, "r") as zf:
        lines = [f"[ZIP {p} ({size:,} B) {len(zf.infolist())} entries]"]
        for info in zf.infolist()[:60]:
            lines.append(f"  {info.filename} ({info.file_size:,} B)")
        print("\n".join(lines))
"""
    cmd = f"python3 -c {shlex.quote(script)} {shlex.quote(target)} {shlex.quote(ext)}"
    res = await self.session.exec(cmd, timeout_sec=45)
    if isinstance(res, dict):
      return str(res.get("output") if "output" in res else res.get("stdout", ""))
    return str(getattr(res, "output", None) or getattr(res, "stdout", ""))

  async def write_file(self, path: str, content: str) -> str:
    target = self.resolve_path(path)
    await self.session.write_file(target, content)
    return f"wrote {len(content)} chars to {target}"

  async def edit_file(self, path: str, old: str, new: str) -> str:
    target = self.resolve_path(path)
    text = await self.session.read_file(target)
    count = text.count(old)
    if count == 0:
      return f"error: target text not found in {target}"
    if count > 1:
      return f"error: target text matched {count} times in {target}; provide more context"
    updated = text.replace(old, new, 1)
    await self.session.write_file(target, updated)
    return f"edited {target} ({len(updated)} chars)"

  async def compact(self, force: bool = False) -> bool:
    """Compacts older conversation turns into dense engineering notes."""
    if len(self.messages) <= KEEP_RECENT_RESULTS + 2 and not force:
      return False
    self.telemetry.compactions += 1
    await self.session.log(
        f"Compacting conversation ({len(self.messages)} messages,"
        f" ~{self.prompt_tokens} prompt tokens)"
    )
    # Trim oversized older tool outputs first to save a summary LLM call
    trimmed = False
    for m in self.messages[2:-KEEP_RECENT_RESULTS]:
      if m.get("role") == "tool" and len(str(m.get("content", ""))) > UNREAD_KEEP:
        m["content"] = clip_output(str(m["content"]), UNREAD_KEEP)
        trimmed = True
    if trimmed and not force:
      self.prompt_tokens = self.estimate_prompt_tokens()
      if self.prompt_tokens <= self.compact_at():
        return True

    # Full summary compaction
    if self.token_cap_reached():
      return trimmed
    summary_msgs = list(self.messages) + [
        {"role": "user", "content": SUMMARY_PROMPT}
    ]
    try:
      reply = await self.complete(
          summary_msgs, self.tools, tool_choice="none", head=""
      )
      notes = visible(reply.text)
    except (CutOff, OutOfTime, openai.OpenAIError, TokenCapReached):
      notes = ""
    if not notes:
      return trimmed

    tail = _select_compaction_tail(self.messages[2:], target_tail=4)
    self.messages[:] = [
        self.messages[0],
        self.messages[1],
        {
            "role": "user",
            "content": f"### Compacted Engineering Notes (earlier turns)\n{notes}",
        },
        *tail,
    ]
    self.prompt_tokens = self.estimate_prompt_tokens()
    return True


async def solve(session: taskbridge.Session) -> str:
  """Entrypoint invoked by taskbridge.run(solve) for each PLE task."""
  cfg = HarnessConfig.from_env()
  print(
      f"task: workdir={session.workdir}, model={cfg.model_name or cfg.model_api},"
      f" mcp={len(session.mcp_servers)}, survey={cfg.enable_survey},"
      f" verify={cfg.enable_verifier}",
      file=sys.stderr,
  )
  return await EngineeringHarness(session, config=cfg).run()
