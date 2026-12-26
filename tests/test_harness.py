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

"""Unit and integration tests for the PLE Physical-Engineering Agent Harness."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import pathlib
import subprocess
import sys
import types
import zipfile

import pytest
import websockets
import yaml

HARNESS_ROOT = pathlib.Path(__file__).resolve().parent.parent
PLE_KIT_ROOT = HARNESS_ROOT.parent / "research" / "repos" / "ple"
if str(HARNESS_ROOT) not in sys.path:
  sys.path.insert(0, str(HARNESS_ROOT))

import harness
import taskbridge
from telemetry import FailureCategory, TaskTelemetry, estimate_cost_usd
from tools.guards import BudgetGuard, LoopBreaker, clip_output
from verify.deliverables import (
    extract_deliverable_paths,
    extract_package_member_names,
    verify_deliverables,
)
from verify.verifier import parse_verifier_verdict


# ---------------------------------------------------------------------------
# Helpers: Fake streaming LLM client & fake taskbridge session
# ---------------------------------------------------------------------------


def _make_chunk(
    content: str = "",
    tool_calls: list[dict] | None = None,
    finish_reason: str | None = None,
    usage: tuple[int, int, int] | None = None,
):
  tc_objs = None
  if tool_calls:
    tc_objs = [
        types.SimpleNamespace(
            index=i,
            id=tc["id"],
            function=types.SimpleNamespace(
                name=tc["name"], arguments=json.dumps(tc["arguments"])
            ),
            model_extra={},
        )
        for i, tc in enumerate(tool_calls)
    ]
  delta = types.SimpleNamespace(
      content=content or None, tool_calls=tc_objs, model_extra={}
  )
  choice = types.SimpleNamespace(delta=delta, finish_reason=finish_reason)
  usage_obj = None
  if usage is not None:
    p, c, cached = usage
    usage_obj = types.SimpleNamespace(
        prompt_tokens=p,
        completion_tokens=c,
        prompt_tokens_details=types.SimpleNamespace(cached_tokens=cached),
    )
  return types.SimpleNamespace(choices=[choice], usage=usage_obj, error=None)


class FakeStream:
  def __init__(self, chunks):
    self._chunks = chunks

  def __aiter__(self):
    async def gen():
      for ch in self._chunks:
        yield ch

    return gen()


class FakeOpenAIClient:
  """Scripted async OpenAI client supporting both chat.completions and responses."""

  def __init__(self, scripted_turns: list[dict]):
    self.turns = list(scripted_turns)
    self.calls: list[dict] = []
    self.chat = types.SimpleNamespace(
        completions=types.SimpleNamespace(create=self._chat_create)
    )
    self.responses = types.SimpleNamespace(create=self._responses_create)

  async def _chat_create(self, **kwargs):
    self.calls.append({"api": "chat", **kwargs, "messages": list(kwargs.get("messages") or [])})
    turn = self.turns.pop(0)
    if "error" in turn:
      raise turn["error"]
    chunks = []
    if turn.get("tool_calls"):
      chunks.append(
          _make_chunk(
              content=turn.get("content", ""),
              tool_calls=turn["tool_calls"],
              finish_reason="tool_calls",
              usage=turn.get("usage", (1000, 200, 0)),
          )
      )
    else:
      chunks.append(
          _make_chunk(
              content=turn.get("content", ""),
              finish_reason=turn.get("finish_reason", "stop"),
              usage=turn.get("usage", (1000, 200, 0)),
          )
      )
    return FakeStream(chunks)

  async def _responses_create(self, **kwargs):
    self.calls.append({"api": "responses", **kwargs})
    turn = self.turns.pop(0)
    p, c, cached = turn.get("usage", (1000, 200, 0))
    output_items = []
    for tc in turn.get("tool_calls") or []:
      output_items.append(
          types.SimpleNamespace(
              type="function_call",
              call_id=tc["id"],
              name=tc["name"],
              arguments=json.dumps(tc["arguments"]),
          )
      )
    events = []
    if turn.get("content"):
      events.append(
          types.SimpleNamespace(
              type="response.output_text.delta", delta=turn["content"]
          )
      )
    events.append(
        types.SimpleNamespace(
            type="response.completed",
            response=types.SimpleNamespace(
                output=output_items,
                usage=types.SimpleNamespace(
                    input_tokens=p,
                    output_tokens=c,
                    input_tokens_details=types.SimpleNamespace(
                        cached_tokens=cached
                    ),
                ),
            ),
        )
    )
    return FakeStream(events)


class LocalFakeSession:
  """In-memory + temp-dir Session mimicking taskbridge.Session for fast tests."""

  def __init__(
      self,
      workdir: pathlib.Path,
      instruction: str,
      time_left_sec: float | None = 3600.0,
      mcp_servers: list[dict] | None = None,
  ):
    self.workdir = str(workdir)
    self.instruction = instruction
    self._time_left = time_left_sec
    self.mcp_servers = mcp_servers or []
    self.final_message = ""
    self.logs: list[str] = []
    self.usage_events: list[tuple[str, int, int, int]] = []

  def time_left(self) -> float | None:
    return self._time_left

  async def log(self, message: str) -> None:
    self.logs.append(message)

  async def usage(
      self, model: str, prompt: int, completion: int, cached: int = 0
  ) -> None:
    self.usage_events.append((model, prompt, completion, cached))

  async def exec(self, command: str, timeout_sec: int = 120):
    proc = subprocess.run(
        ["bash", "-lc", command],
        cwd=self.workdir,
        capture_output=True,
        text=True,
        timeout=timeout_sec,
        check=False,
    )
    return types.SimpleNamespace(
        exit_code=proc.returncode, stdout=proc.stdout, stderr=proc.stderr
    )

  async def read_file(self, path: str) -> str:
    p = pathlib.Path(path)
    if not p.exists():
      raise taskbridge.TaskError(f"File not found: {path}")
    return p.read_text(encoding="utf-8")

  async def write_file(self, path: str, content: str) -> None:
    p = pathlib.Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")


# ---------------------------------------------------------------------------
# 1. Submission spec & multi-model config tests
# ---------------------------------------------------------------------------


def test_submission_yaml_valid_with_kit_spec():
  """submission.yaml must pass official kit.spec.parse with zero problems."""
  if str(PLE_KIT_ROOT) not in sys.path:
    sys.path.insert(0, str(PLE_KIT_ROOT))
  from kit import spec as kit_spec  # pylint: disable=import-outside-toplevel

  raw = (HARNESS_ROOT / "submission.yaml").read_text(encoding="utf-8")
  sub = kit_spec.parse(raw)
  assert sub.name == "ple-eng-harness"
  assert sub.model.api == "google-cloud/claude-opus-5-5"
  assert "serve.py" in sub.serve

  # Verify clean switching to Stage 2 hydrogen & local OpenAI without code hacks
  data = yaml.safe_load(raw)
  for api in (
      "google-cloud/gemini-4-hydrogen",
      "openai/gpt-4.1-mini",
      "openai/gpt-6-astra",
  ):
    patched = {**data, "model_api": api}
    problems = kit_spec.validate(patched)
    assert problems == [], f"Unexpected spec errors for {api}: {problems}"


def test_config_supports_gemini_and_openai_models(monkeypatch):
  monkeypatch.setenv("MODEL_API", "google-cloud/gemini-4-neon")
  monkeypatch.setenv("MODEL_NAME", "gemini-4-neon")
  monkeypatch.delenv("REASONING_EFFORT", raising=False)
  cfg_neon = harness.HarnessConfig.from_env()
  assert cfg_neon.reasoning_effort == "high"
  assert not cfg_neon.use_responses_default
  assert not cfg_neon.cache_mark

  monkeypatch.setenv("MODEL_API", "openai/gpt-6-astra")
  monkeypatch.setenv("MODEL_NAME", "gpt-6-astra")
  cfg_gpt6 = harness.HarnessConfig.from_env()
  assert cfg_gpt6.reasoning_effort == "max"
  assert cfg_gpt6.use_responses_default


# ---------------------------------------------------------------------------
# 2. Telemetry & locked Stage 2 pricing tests
# ---------------------------------------------------------------------------


def test_telemetry_pricing_and_jsonl(tmp_path):
  # Gemini 4 Neon: $3/1M input, $15/1M output, $0.15/1M cached
  cost = estimate_cost_usd(
      "google-cloud/gemini-4-neon",
      prompt_tokens=1_000_000,
      completion_tokens=100_000,
      cached_tokens=500_000,
  )
  # 500k * 3 + 500k * 0.15 + 100k * 15 = 1.5 + 0.075 + 1.5 = 3.075
  assert abs(cost - 3.075) < 1e-6

  # Gemini 4 Hydrogen: $1.50/1M input, $7.50/1M output, $0.075/1M cached
  cost_h = estimate_cost_usd(
      "gemini-4-hydrogen", prompt_tokens=1_000_000, completion_tokens=0, cached_tokens=0
  )
  assert abs(cost_h - 1.50) < 1e-6

  log_file = tmp_path / "runs.jsonl"
  tel = TaskTelemetry.start("Solve beam deflection", model_name="gemini-4-neon")
  tel.record_llm_usage(10_000, 2_000, cached_tokens=4_000)
  tel.record_tool_call("bash")
  tel.finalize("verified_pass")
  saved = tel.persist(str(log_file))
  assert saved == str(log_file)
  record = json.loads(log_file.read_text(encoding="utf-8").strip())
  assert record["failure_categories"] == [FailureCategory.CLEAN_PASS]
  assert record["tool_calls"]["bash"] == 1
  assert record["estimated_cost_usd"] > 0


# ---------------------------------------------------------------------------
# 3. Hard-constraint guards tests (clip, LoopBreaker, BudgetGuard)
# ---------------------------------------------------------------------------


def test_clip_output_preserves_head_and_tail():
  text = "HEADER_" + ("x" * 5000) + "_TAIL_TRACEBACK"
  clipped = clip_output(text, limit=400)
  assert clipped.startswith("HEADER_")
  assert clipped.endswith("_TAIL_TRACEBACK")
  assert "chars omitted" in clipped


def test_loop_breaker_identical_and_oscillating():
  lb = LoopBreaker(max_identical=3, max_cycle_repeats=2, max_breaks=2)
  assert lb.record_call("bash", {"command": "ls"}) is None
  assert lb.record_call("bash", {"command": "ls"}) is None
  msg = lb.record_call("bash", {"command": "ls"})
  assert msg is not None and "[LOOP_BREAKER]" in msg
  assert not lb.should_abort

  # Oscillating 2-step cycle A, B, A, B
  lb2 = LoopBreaker(max_identical=3, max_cycle_repeats=2, max_breaks=1)
  assert lb2.record_call("read_file", {"path": "a.txt"}) is None
  assert lb2.record_call("read_file", {"path": "b.txt"}) is None
  assert lb2.record_call("read_file", {"path": "a.txt"}) is None
  msg2 = lb2.record_call("read_file", {"path": "b.txt"})
  assert msg2 is not None and "2-step" in msg2
  assert lb2.should_abort


def test_budget_guard_warnings_and_hard_stops():
  bg = BudgetGuard(max_steps=10, max_budget_usd=5.0, finish_margin_sec=600)
  # Soft budget warning at 80%
  d1 = bg.check(step_count=3, cost_usd=4.1, time_left_sec=3600, finish_margin_sec=600)
  assert not d1.should_stop
  assert "[BUDGET_WARNING]" in d1.warning

  # Hard budget stop at 100%
  d2 = bg.check(step_count=4, cost_usd=5.0, time_left_sec=3600, finish_margin_sec=600)
  assert d2.should_stop and d2.failure_category == "budget_cap"

  # Time reserve stop
  d3 = bg.check(step_count=1, cost_usd=0.1, time_left_sec=500, finish_margin_sec=600)
  assert d3.should_stop and d3.failure_category == "timeout"

  # Verifier gated off when near budget ceiling
  assert not bg.can_run_verifier(cost_usd=4.7, time_left_sec=3600, finish_margin_sec=600)
  assert bg.can_run_verifier(cost_usd=1.0, time_left_sec=3600, finish_margin_sec=600)


# ---------------------------------------------------------------------------
# 4. Deliverable extraction & container-side verification tests
# ---------------------------------------------------------------------------


def test_extract_deliverable_paths_filters_inputs_and_urls():
  instruction = """
  Read the reference template in input/template.docx and specs at https://example.com/spec.pdf.
  Produce the final calculation script at `output/solution.py` and save the engineering memo
  to `output/Final_Report.docx` as well as `/app/submission/summary.json`.
  """
  paths = extract_deliverable_paths(instruction, workdir="/app")
  assert "/app/output/solution.py" in paths
  assert "/app/output/Final_Report.docx" in paths
  assert "/app/submission/summary.json" in paths
  assert not any("example.com" in p for p in paths)
  assert not any("template.docx" in p for p in paths)


@pytest.mark.asyncio
async def test_verify_deliverables_checks_formats(tmp_path):
  out = tmp_path / "output"
  out.mkdir()
  # Valid Python & JSON & DOCX
  py_file = out / "solution.py"
  py_file.write_text("x = 42\nprint(x)\n", encoding="utf-8")

  json_file = out / "metrics.json"
  json_file.write_text('{"fos": 2.1}', encoding="utf-8")

  docx_file = out / "report.docx"
  with zipfile.ZipFile(docx_file, "w") as zf:
    zf.writestr(
        "word/document.xml",
        "<w:document><w:body><w:p><w:t>Completed engineering memo with measured values and the governing clause.</w:t></w:p></w:body></w:document>",
    )

  # Corrupt JSON and missing PDF
  bad_json = out / "bad.json"
  bad_json.write_text("{broken json", encoding="utf-8")
  missing_pdf = out / "missing.pdf"

  session = LocalFakeSession(tmp_path, "test")
  report = await verify_deliverables(
      session,
      [str(py_file), str(json_file), str(docx_file), str(bad_json), str(missing_pdf)],
  )
  assert not report.all_passed
  assert str(missing_pdf) in report.missing
  assert [i.path for i in report.invalid] == [str(bad_json)]
  assert set(report.verified) == {str(py_file), str(json_file), str(docx_file)}


def test_cutoff_is_timeout_and_base_exception():
  assert issubclass(harness.CutOff, TimeoutError)
  assert issubclass(harness.CutOff, BaseException)
  assert issubclass(harness.CutOff, asyncio.TimeoutError)


def test_parse_verifier_verdict():
  v_pass = parse_verifier_verdict("PASS")
  assert v_pass.passed and not v_pass.issues

  v_fail = parse_verifier_verdict(
      "1. [HARD_CONSTRAINT] Factor of safety is 1.2 < 1.5 minimum in output/solution.py.\n"
      "2. [NUMERICAL] Unit mismatch: mm used instead of m."
  )
  assert not v_fail.passed
  assert v_fail.has_hard_constraint_issue
  assert len(v_fail.issues) == 2

  v_bullet = parse_verifier_verdict("- first defect\n* second defect")
  assert v_bullet.issues == ["first defect", "second defect"]


# ---------------------------------------------------------------------------
# 5. End-to-end Harness integration tests (Deliverable Gate + Verifier Fix Loop)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_harness_deliverable_nudge_and_verifier_reverify_loop(tmp_path):
  """Tests: Survey -> early finish nudged -> file created -> verifier catches bug -> fix -> re-verify PASS."""
  (tmp_path / "inputs.txt").write_text("Load = 100 kN\nMin FoS = 1.5\n", encoding="utf-8")
  instruction = (
      "Compute structural design and save the final Python script to `output/solution.py`."
  )
  session = LocalFakeSession(tmp_path, instruction)

  scripted = [
      # Turn 1 (Worker): tries to stop early WITHOUT writing output/solution.py
      {"content": "I am done!"},
      # Turn 2 (Worker, after Deliverable Nudge): writes output/solution.py with FoS=1.1 (bug!)
      {
          "tool_calls": [
              {
                  "id": "call_1",
                  "name": "write_file",
                  "arguments": {
                      "path": "output/solution.py",
                      "content": "FOS = 1.1\nprint(FOS)\n",
                  },
              }
          ]
      },
      # Turn 3 (Worker): finishes after writing file
      {"content": "Wrote output/solution.py with FOS = 1.1."},
      # Turn 4 (Verifier Round 1): reads output/solution.py
      {
          "tool_calls": [
              {
                  "id": "v_call_1",
                  "name": "read_file",
                  "arguments": {"path": "output/solution.py"},
              }
          ]
      },
      # Turn 5 (Verifier Round 1): flags hard constraint violation!
      {
          "content": "1. [HARD_CONSTRAINT] output/solution.py has FOS = 1.1 which violates Min FoS = 1.5."
      },
      # Turn 6 (Worker): fixes FOS to 1.8
      {
          "tool_calls": [
              {
                  "id": "call_2",
                  "name": "write_file",
                  "arguments": {
                      "path": "output/solution.py",
                      "content": "FOS = 1.8\nprint(FOS)\n",
                  },
              }
          ]
      },
      # Turn 7 (Worker): updated summary
      {"content": "Fixed output/solution.py to FOS = 1.8 (>= 1.5)."},
      # Turn 8 (Verifier Round 2): re-verifies and passes!
      {"content": "PASS"},
  ]

  log_path = tmp_path / "telemetry.jsonl"
  cfg = harness.HarnessConfig(
      model_api="google-cloud/gemini-4-neon",
      model_name="gemini-4-neon",
      max_verify_rounds=2,
      telemetry_log_path=str(log_path),
  )
  client = FakeOpenAIClient(scripted)
  agent = harness.EngineeringHarness(session, config=cfg, client=client)
  final = await agent.run()

  assert "FOS = 1.8" in final
  assert (tmp_path / "output" / "solution.py").read_text(encoding="utf-8").startswith("FOS = 1.8")
  assert agent.telemetry.verify_rounds == 2
  assert agent.telemetry.verify_passed is True
  assert len(session.usage_events) == 8
  assert log_path.exists()
  # Ensure verifier round 1 had a fresh context (only 2 initial messages, not worker history)
  assert len(client.calls[3]["messages"]) == 2


@pytest.mark.asyncio
async def test_harness_loop_breaker_aborts_cleanly(tmp_path):
  session = LocalFakeSession(tmp_path, "Run a check.")
  same_call = {
      "tool_calls": [
          {"id": "c1", "name": "bash", "arguments": {"command": "echo stuck"}}
      ]
  }
  scripted = [
      same_call,
      same_call,
      same_call,
      {"content": "Wrapped up after loop break."},
  ]
  cfg = harness.HarnessConfig(
      model_name="gemini-4-hydrogen",
      enable_survey=False,
      enable_deliverable_check=False,
      enable_verifier=False,
  )
  agent = harness.EngineeringHarness(session, config=cfg, client=FakeOpenAIClient(scripted))
  agent.loop_breaker = LoopBreaker(max_identical=3, max_breaks=1)
  final = await agent.run()

  assert "Wrapped up" in final
  assert FailureCategory.LOOP_BROKEN in agent.telemetry.failure_categories


@pytest.mark.asyncio
async def test_websocket_protocol_integration_with_taskbridge(tmp_path):
  """Full WebSocket wire-protocol test using real taskbridge server <-> mock evaluator client."""
  out_file = tmp_path / "output" / "result.json"

  scripted = [
      {
          "tool_calls": [
              {
                  "id": "ws_1",
                  "name": "write_file",
                  "arguments": {
                      "path": "output/result.json",
                      "content": '{"status": "ok", "margin": 1.75}',
                  },
              }
          ]
      },
      {"content": "Delivered output/result.json with margin 1.75."},
      {"content": "PASS"},
  ]
  client = FakeOpenAIClient(scripted)

  async def ws_solve(session: taskbridge.Session) -> str:
    cfg = harness.HarnessConfig(
        model_api="google-cloud/gemini-4-neon",
        model_name="gemini-4-neon",
        enable_survey=True,
        enable_deliverable_check=True,
        enable_verifier=True,
    )
    return await harness.EngineeringHarness(session, config=cfg, client=client).run()

  server = await websockets.serve(
      lambda ws: taskbridge._session(ws, ws_solve), "127.0.0.1", 0
  )
  port = server.sockets[0].getsockname()[1]
  seen_frames: list[dict] = []

  try:
    async with websockets.connect(f"ws://127.0.0.1:{port}") as ws:
      await ws.send(
          json.dumps({
              "type": "task",
              "instruction": "Write the engineering result to `output/result.json`.",
              "workdir": str(tmp_path),
              "limits": {"timeout_sec": 3600},
              "mcp_servers": [],
          })
      )

      while True:
        frame = json.loads(await ws.recv())
        seen_frames.append(frame)
        ftype = frame["type"]
        if ftype == "done":
          break
        if ftype in ("log", "usage"):
          continue
        req_id = frame["id"]
        if ftype == "exec":
          proc = subprocess.run(
              ["bash", "-lc", frame["command"]],
              cwd=str(tmp_path),
              capture_output=True,
              text=True,
              check=False,
          )
          await ws.send(
              json.dumps({
                  "type": "result",
                  "id": req_id,
                  "exit_code": proc.returncode,
                  "stdout": proc.stdout,
                  "stderr": proc.stderr,
              })
          )
        elif ftype == "write_file":
          p = pathlib.Path(frame["path"])
          p.parent.mkdir(parents=True, exist_ok=True)
          raw_bytes = (
              base64.b64decode(frame["content_b64"])
              if "content_b64" in frame
              else frame["content"].encode("utf-8")
          )
          p.write_bytes(raw_bytes)
          await ws.send(json.dumps({"type": "result", "id": req_id, "ok": True}))
        elif ftype == "read_file":
          p = pathlib.Path(frame["path"])
          await ws.send(
              json.dumps({
                  "type": "result",
                  "id": req_id,
                  "content_b64": base64.b64encode(p.read_bytes()).decode("ascii"),
              })
          )
  finally:
    server.close()
    await server.wait_closed()

  assert out_file.exists()
  assert json.loads(out_file.read_text(encoding="utf-8"))["margin"] == 1.75
  types_seen = [f["type"] for f in seen_frames]
  assert "exec" in types_seen  # survey & deliverable check
  assert "write_file" in types_seen
  assert "usage" in types_seen
  assert types_seen[-1] == "done"
  assert "margin 1.75" in seen_frames[-1]["final_message"]


# ---------------------------------------------------------------------------
# 6. PLE-specific upgrades: solver survey, zip/xlsx/stub integrity, extraction
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_survey_detailed_probes_solvers_and_groups_mcp(tmp_path):
  (tmp_path / "task.md").write_text("# Task\n", encoding="utf-8")
  (tmp_path / "sheet.pdf").write_bytes(b"%PDF-1.4\n")
  session = LocalFakeSession(tmp_path, "Inspect workspace.")
  from tools.survey import run_workspace_survey_detailed

  res = await run_workspace_survey_detailed(
      session,
      mcp_names=["mail", "nextcloud_mcp", "openproject_mcp", "excel_v2", "code_execution"],
  )
  assert str(tmp_path / "task.md") in res.initial_files
  assert "Communication & Schedule: mail" in res.manifest
  assert "Project & Knowledge: nextcloud_mcp, openproject_mcp" in res.manifest
  assert "Enterprise workflow tip" in res.manifest


def test_extract_deliverables_filters_initial_files_and_dedupes_nested_zip():
  instruction = (
      "Read `task.md` and `sheet_index.csv` and `existing_spec.pdf`.\n"
      "Run `python3 oracle_client.py submission/model.ifc` to test.\n"
      "Save the final bundle to `pkg_blind/output/submission.zip` "
      "(also referred to as `output/submission.zip`).\n"
  )
  extracted = extract_deliverable_paths(
      instruction,
      workdir="/filesystem",
      initial_files={"/filesystem/existing_spec.pdf", "/filesystem/task.md"},
  )
  assert extracted == ["/filesystem/pkg_blind/output/submission.zip"]


@pytest.mark.asyncio
async def test_verify_deliverables_deep_zip_and_excel_formula_errors(tmp_path):
  import zipfile

  session = LocalFakeSession(tmp_path, "Check zip and xlsx")

  good_zip = tmp_path / "good.zip"
  with zipfile.ZipFile(good_zip, "w") as zf:
    zf.writestr("results.json", '{"fos": 1.85, "status": "pass"}')
    zf.writestr("summary.md", "# Final Engineering Summary\nAll checks pass.\n")

  tbd_zip = tmp_path / "tbd.zip"
  with zipfile.ZipFile(tbd_zip, "w") as zf:
    zf.writestr("summary.md", "# Draft\nSafety factor: TBD\n")

  empty_member_zip = tmp_path / "empty_member.zip"
  with zipfile.ZipFile(empty_member_zip, "w") as zf:
    zf.writestr("empty.csv", "")

  bad_xlsx = tmp_path / "bad.xlsx"
  with zipfile.ZipFile(bad_xlsx, "w") as zf:
    zf.writestr("xl/workbook.xml", "<workbook/>")
    zf.writestr("xl/worksheets/sheet1.xml", "<worksheet><c><v>#DIV/0!</v></c></worksheet>")

  good_xlsx = tmp_path / "good.xlsx"
  with zipfile.ZipFile(good_xlsx, "w") as zf:
    zf.writestr("xl/workbook.xml", "<workbook/>")
    zf.writestr("xl/worksheets/sheet1.xml", "<worksheet><c><v>42.5</v></c></worksheet>")

  rep = await verify_deliverables(
      session,
      [str(good_zip), str(tbd_zip), str(empty_member_zip), str(bad_xlsx), str(good_xlsx)],
  )
  by_path = {i.path: i for i in rep.items}
  assert by_path[str(good_zip)].valid_format is True
  assert by_path[str(tbd_zip)].valid_format is False
  assert "placeholder" in by_path[str(tbd_zip)].error.lower()
  assert by_path[str(empty_member_zip)].valid_format is False
  assert "0-byte" in by_path[str(empty_member_zip)].error.lower()
  assert by_path[str(bad_xlsx)].valid_format is False
  assert "#DIV/0!" in by_path[str(bad_xlsx)].error
  assert by_path[str(good_xlsx)].valid_format is True


@pytest.mark.asyncio
async def test_verify_deliverables_rejects_python_stub_not_implemented(tmp_path):
  session = LocalFakeSession(tmp_path, "Check python stub")
  stub_py = tmp_path / "solution.py"
  stub_py.write_text("def solve():\n    raise NotImplementedError()\n", encoding="utf-8")
  good_py = tmp_path / "good_solution.py"
  good_py.write_text("def solve():\n    return 42\n", encoding="utf-8")

  rep = await verify_deliverables(session, [str(stub_py), str(good_py)])
  by_path = {i.path: i for i in rep.items}
  assert by_path[str(stub_py)].valid_format is False
  assert "NotImplementedError" in by_path[str(stub_py)].error
  assert by_path[str(good_py)].valid_format is True


def test_mcp_server_extracts_name_and_url_from_spec():
  class DummySession:
    instruction = "test"
    workdir = "/app"
    mcp_servers = []
  srv = harness.MCPServer(DummySession(), {"name": "wiki", "url": "http://127.0.0.1:9000/mcp"})
  assert srv.name == "wiki"
  assert srv.url == "http://127.0.0.1:9000/mcp"


@pytest.mark.asyncio
async def test_read_file_blocks_raw_binary_and_routes_office_files():
  class DummySession:
    instruction = "test"
    workdir = "/app"
    mcp_servers = []
    async def read_file(self, path: str):
      return b"\x00\x01\x02\x03binarydata"
  cfg = harness.HarnessConfig(model_api="openai/gpt-4.1-mini", model_name="gpt-4.1-mini")
  agent = harness.EngineeringHarness(DummySession(), config=cfg, client=object())
  out = await agent.read_file("blob.bin")
  assert "Binary file" in out
  assert "\x00" not in out


@pytest.mark.asyncio
async def test_verify_deliverables_rejects_corrupt_discovered_docx(tmp_path):
  out_dir = tmp_path / "output"
  out_dir.mkdir()
  bad_docx = out_dir / "memo.docx"
  bad_docx.write_text("<w:document>raw xml not a zip</w:document>", encoding="utf-8")

  class LocalExecSession:
    workdir = str(tmp_path)
    async def exec(self, command: str, timeout_sec: int = 30):
      import subprocess
      r = subprocess.run(command, shell=True, capture_output=True, text=True, timeout=timeout_sec)
      return {"exit_code": r.returncode, "output": r.stdout + r.stderr}

  report = await verify_deliverables(LocalExecSession(), [])
  assert not report.all_passed
  assert len(report.invalid) == 1
  assert "memo.docx" in report.invalid[0].path


# ---------------------------------------------------------------------------
# 6. Deep Deliverable Integrity Gate tests (xlsx sheets, zip dedup, docx fidelity, dxf/pdf/csv)
# ---------------------------------------------------------------------------


def _make_xlsx(path, sheets):
  """Creates a valid OpenXML .xlsx file using Python stdlib only."""
  with zipfile.ZipFile(path, "w") as zf:
    zf.writestr("[Content_Types].xml", "<Types/>")
    sh_xml = []
    rel_xml = []
    for idx, (name, rows) in enumerate(sheets, start=1):
      sh_xml.append(f'<sheet name="{name}" sheetId="{idx}" r:id="rId{idx}"/>')
      rel_xml.append(f'<Relationship Id="rId{idx}" Target="worksheets/sheet{idx}.xml"/>')
      row_xml = []
      for r_i, row in enumerate(rows, start=1):
        cells = []
        for c_i, val in enumerate(row, start=1):
          if isinstance(val, str) and val.startswith("="):
            cells.append(f'<c r="A{r_i}"><f>{val[1:]}</f><v>192</v></c>')
          elif isinstance(val, (int, float)):
            cells.append(f'<c r="A{r_i}"><v>{val}</v></c>')
          else:
            cells.append(f'<c r="A{r_i}" t="inlineStr"><is><t>{val}</t></is></c>')
        row_xml.append(f'<row r="{r_i}">{"".join(cells)}</row>')
      zf.writestr(f"xl/worksheets/sheet{idx}.xml", f'<worksheet><sheetData>{"".join(row_xml)}</sheetData></worksheet>')
    zf.writestr(
        "xl/workbook.xml",
        f'<workbook xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets>{"".join(sh_xml)}</sheets></workbook>',
    )
    zf.writestr(
        "xl/_rels/workbook.xml.rels",
        f'<Relationships>{"".join(rel_xml)}</Relationships>',
    )


@pytest.mark.asyncio
async def test_verify_deliverables_catches_empty_and_header_only_xlsx_sheets(tmp_path):
  session = LocalFakeSession(tmp_path, "Check xlsx sheets")

  # 1. Header-only sheet -> must fail
  hdr_only = tmp_path / "header_only.xlsx"
  _make_xlsx(hdr_only, [("Diaphragm", [["Zone", "Shear_plf", "Capacity_plf", "DCR"]])])

  # 2. Empty default Sheet alongside populated sheet -> must fail
  empty_tab = tmp_path / "empty_tab.xlsx"
  _make_xlsx(empty_tab, [("Sheet", []), ("Summary", [["Item", "Value"], ["A1", 100.0]])])

  # 3. Populated multi-sheet workbook with live formula -> must pass
  good_wb_path = tmp_path / "populated.xlsx"
  _make_xlsx(good_wb_path, [("Calc", [["Load_kN", "Factor", "Factored_kN"], [120.0, 1.6, "=A2*B2"]])])

  rep = await verify_deliverables(
      session, [str(hdr_only), str(empty_tab), str(good_wb_path)]
  )
  by_path = {i.path: i for i in rep.items}
  assert by_path[str(hdr_only)].valid_format is False
  assert "header-only" in by_path[str(hdr_only)].error.lower()
  assert by_path[str(empty_tab)].valid_format is False
  assert "empty worksheet" in by_path[str(empty_tab)].error.lower()
  assert by_path[str(good_wb_path)].valid_format is True
  assert "1 formulas" in by_path[str(good_wb_path)].detail


@pytest.mark.asyncio
async def test_verify_deliverables_catches_zip_duplicates_and_copy_paste(tmp_path):
  session = LocalFakeSession(tmp_path, "Check zip hygiene")

  # Duplicate nested path
  dup_nest = tmp_path / "dup_nest.zip"
  with zipfile.ZipFile(dup_nest, "w") as zf:
    zf.writestr("report.md", "# Report\nComplete engineering results.")
    zf.writestr("pkg/output/report.md", "# Report\nComplete engineering results.")

  # Byte-identical distinct DXF files
  dxf_body = ("0\nSECTION\n2\nENTITIES\n" + "0\nLINE\n8\n0\n10\n0.0\n20\n0.0\n" * 10 + "0\nENDSEC\n0\nEOF\n")
  dup_hash = tmp_path / "dup_hash.zip"
  with zipfile.ZipFile(dup_hash, "w") as zf:
    zf.writestr("CT_SCHEDULE_CUP.dxf", dxf_body)
    zf.writestr("CT_SCHEDULE_ANNEX.dxf", dxf_body)

  # Stub DXF (6 bytes)
  stub_dxf = tmp_path / "stub_dxf.zip"
  with zipfile.ZipFile(stub_dxf, "w") as zf:
    zf.writestr("plan.dxf", "0\nEOF\n")

  rep = await verify_deliverables(
      session, [str(dup_nest), str(dup_hash), str(stub_dxf)]
  )
  by_path = {i.path: i for i in rep.items}
  assert by_path[str(dup_nest)].valid_format is False
  assert "duplicate nested" in by_path[str(dup_nest)].error.lower()
  assert by_path[str(dup_hash)].valid_format is False
  assert "identical duplicate" in by_path[str(dup_hash)].error.lower()
  assert by_path[str(stub_dxf)].valid_format is False
  assert "stub/corrupt dxf" in by_path[str(stub_dxf)].error.lower()


@pytest.mark.asyncio
async def test_verify_deliverables_docx_template_fidelity_guard(tmp_path):
  session = LocalFakeSession(tmp_path, "Check docx fidelity")

  # Pre-existing full-length input guide spec (> 5000 chars)
  in_dir = tmp_path / "inputs" / "specs"
  in_dir.mkdir(parents=True)
  long_text = "PART 1 GENERAL. Section 26 24 13 Switchboards requirement clause. " * 120
  in_docx = in_dir / "26 24 13 SWITCHBOARDS.docx"
  with zipfile.ZipFile(in_docx, "w") as zf:
    zf.writestr("word/document.xml", f"<w:document><w:body><w:p><w:t>{long_text}</w:t></w:p></w:body></w:document>")

  out_dir = tmp_path / "output" / "specs"
  out_dir.mkdir(parents=True)

  # Truncated 1% summary overwrite -> must fail
  bad_out = out_dir / "26 24 13 SWITCHBOARDS.docx"
  with zipfile.ZipFile(bad_out, "w") as zf:
    zf.writestr("word/document.xml", "<w:document><w:body><w:p><w:t>Short summary of edits.</w:t></w:p></w:body></w:document>")

  rep1 = await verify_deliverables(session, [str(bad_out)])
  assert rep1.items[0].valid_format is False
  assert "edit the original document in place" in rep1.items[0].error.lower()

  # Properly edited in place (preserving full length) -> must pass
  with zipfile.ZipFile(bad_out, "w") as zf:
    zf.writestr("word/document.xml", f"<w:document><w:body><w:p><w:t>{long_text} Edited rating 4000A.</w:t></w:p></w:body></w:document>")

  rep2 = await verify_deliverables(session, [str(bad_out)])
  assert rep2.items[0].valid_format is True


@pytest.mark.asyncio
async def test_verify_deliverables_rejects_stub_pdf_and_header_only_csv(tmp_path):
  session = LocalFakeSession(tmp_path, "Check pdf and csv")
  stub_pdf = tmp_path / "calc.pdf"
  stub_pdf.write_bytes(b"%PDF-1.4\n1 0 obj<<>>endobj\n%%EOF\n")

  hdr_csv = tmp_path / "register.csv"
  hdr_csv.write_text("ID,Requirement,Status\n", encoding="utf-8")

  good_csv = tmp_path / "good.csv"
  good_csv.write_text("ID,Requirement,Status\nR01,Min clearance 100mm,PASS\n", encoding="utf-8")

  rep = await verify_deliverables(session, [str(stub_pdf), str(hdr_csv), str(good_csv)])
  by_path = {i.path: i for i in rep.items}
  assert by_path[str(stub_pdf)].valid_format is False
  assert "stub or truncated pdf" in by_path[str(stub_pdf)].error.lower()
  assert by_path[str(hdr_csv)].valid_format is False
  assert "fewer than 2" in by_path[str(hdr_csv)].error.lower()
  assert by_path[str(good_csv)].valid_format is True


@pytest.mark.asyncio
async def test_verify_deliverables_rejects_corrupt_pdf(tmp_path):
  out_dir = tmp_path / "output"
  out_dir.mkdir()
  bad_pdf = out_dir / "bad.pdf"
  bad_pdf.write_bytes(b"%PDF-1.4\n" + b"GARBAGE_STREAM_DATA " * 50 + b"\n%%EOF\n")

  session = LocalFakeSession(tmp_path, "verify pdf")
  report = await verify_deliverables(session, [str(bad_pdf)])
  assert report.checked is True
  try:
    import fitz  # noqa: F401
    has_pdf_lib = True
  except ImportError:
    try:
      import pypdf  # noqa: F401
      has_pdf_lib = True
    except ImportError:
      has_pdf_lib = False
  if has_pdf_lib:
    assert report.all_passed is False
    assert any("corrupt PDF" in it.error or "0 pages" in it.error for it in report.items)


def test_extract_unquoted_absolute_and_named_docx():
  spill = (
      "Put it in a memo. Save it as /filesystem/Memo_to_Callaway_Spillway_2026-10-31.docx."
  )
  paths = extract_deliverable_paths(spill, workdir="/filesystem")
  assert "/filesystem/Memo_to_Callaway_Spillway_2026-10-31.docx" in paths

  solar = (
      "Return your work as a single Word document named "
      "Municipal_Witness_Test_Package.docx, filed in the municipal folder."
  )
  paths = extract_deliverable_paths(solar, workdir="/app")
  assert any(p.endswith("Municipal_Witness_Test_Package.docx") for p in paths)

  site = (
      "## Inputs\n"
      "- `agent_view.json`: site geometry and network output schema.\n"
      "- `submission/model.ifc`: a valid IFC header and empty site to build upon.\n"
      "## Expected output\n"
      "Submit `submission/model.ifc`.\n"
  )
  paths = extract_deliverable_paths(site, workdir="/app")
  assert any(p.endswith("submission/model.ifc") for p in paths)
  assert not any(p.endswith("agent_view.json") for p in paths)


@pytest.mark.asyncio
async def test_final_check_reopens_zip_and_blocks_incomplete_packages(tmp_path):
  session = LocalFakeSession(tmp_path, "Write output/submission.zip")

  tbd_zip = tmp_path / "tbd_report.zip"
  with zipfile.ZipFile(tbd_zip, "w") as zf:
    zf.writestr(
        "conveyance_study_report.md",
        "# Draft\n| C01 | To be determined |\nFurther iterations will fill the design.\n",
    )

  ident_zip = tmp_path / "identical.docx.zip"
  docx_bytes_path = tmp_path / "one.docx"
  with zipfile.ZipFile(docx_bytes_path, "w") as dz:
    dz.writestr(
        "word/document.xml",
        "<w:document><w:body><w:p><w:t>SECTION NN NN NN template body text for the unfinished specification section.</w:t></w:p></w:body></w:document>",
    )
  raw = docx_bytes_path.read_bytes()
  with zipfile.ZipFile(ident_zip, "w") as zf:
    zf.writestr("specs/26_05_73.docx", raw)
    zf.writestr("specs/26_20_00.docx", raw)

  dummy = tmp_path / "dummy.xlsx"
  _make_xlsx(
      dummy,
      [("ShearWalls", [["scenario", "line", "reaction_kips"], ["0", "0"]])],
  )

  bad_ifc = tmp_path / "model.ifc"
  bad_ifc.write_text(
      "ISO-10303-21;\nHEADER;\nFILE_SCHEMA(('IFC4'));\nENDSEC;\n"
      "#1=IFCPROJECT('x',$,$,$,$,$,$,(#2),#3);\n"
      "ENDSEC;\nEND-ISO-10303-21;\n",
      encoding="utf-8",
  )

  missing_zip = tmp_path / "missing.zip"
  with zipfile.ZipFile(missing_zip, "w") as zf:
    zf.writestr("design_basis.md", "# Design basis\nAll required calculations are complete.\n")

  rep = await verify_deliverables(
      session,
      [str(tbd_zip), str(ident_zip), str(dummy), str(bad_ifc)],
  )
  by_path = {i.path: i for i in rep.items}
  assert by_path[str(tbd_zip)].valid_format is False
  assert "to be determined" in by_path[str(tbd_zip)].error.lower()
  assert by_path[str(ident_zip)].valid_format is False
  assert "identical duplicate" in by_path[str(ident_zip)].error.lower()
  assert by_path[str(dummy)].valid_format is False
  assert "dummy" in by_path[str(dummy)].error.lower() or "header-only" in by_path[str(dummy)].error.lower()
  assert by_path[str(bad_ifc)].valid_format is False
  assert "unreadable" in by_path[str(bad_ifc)].error.lower() or "missing data" in by_path[str(bad_ifc)].error.lower()

  missing_rep = await verify_deliverables(
      session,
      [str(missing_zip)],
      required_members=["lateral_schedule.xlsx", "design_basis.md"],
  )
  assert missing_rep.items[0].valid_format is False
  assert "missing required" in missing_rep.items[0].error.lower()
  assert "lateral_schedule.xlsx" in extract_package_member_names(
      "Submit output/submission.zip containing lateral_schedule.xlsx and design_basis.md."
  )


def test_all_passed_fails_closed_when_unchecked_or_empty():
  from verify.deliverables import DeliverableReport

  unchecked = DeliverableReport(expected=["/app/output/a.csv"], items=[], checked=False)
  assert unchecked.all_passed is False

  empty_checked = DeliverableReport(expected=["/app/output/a.csv"], items=[], checked=True)
  assert empty_checked.all_passed is False


@pytest.mark.asyncio
async def test_validator_report_survives_stderr_and_rejects_bad_schema(tmp_path):
  out = tmp_path / "output"
  out.mkdir()
  report_csv = out / "report.csv"
  report_csv.write_text("id,value\nA1,12\n", encoding="utf-8")

  class ScriptedSession:
    workdir = str(tmp_path)
    instruction = "Save output/report.csv"

    def __init__(self, stdout: str, stderr: str = "", output: str | None = None):
      self.stdout = stdout
      self.stderr = stderr
      self.output = output

    async def exec(self, command: str, timeout_sec: int = 90):
      payload = {
          "exit_code": 0,
          "stdout": self.stdout,
          "stderr": self.stderr,
      }
      if self.output is not None:
        payload["output"] = self.output
      return payload

  good = (
      'DELIVERABLE_REPORT:{"items":[{"path":"%s","exists":true,'
      '"size_bytes":12,"valid_format":true,"detail":"ok","error":""}],'
      '"discovered_outputs":[]}'
  ) % report_csv
  noisy = await verify_deliverables(
      ScriptedSession(good, stderr="incorrect startxref pointer(1)\nparsing for Object Streams"),
      [str(report_csv)],
  )
  assert noisy.checked is True
  assert noisy.all_passed is True

  combined = await verify_deliverables(
      ScriptedSession("", output=good + "\nincorrect startxref pointer(1)\n"),
      [str(report_csv)],
  )
  assert combined.checked is True
  assert combined.all_passed is True

  for bad in ("not json", "{}", '{"items": []}'):
    rep = await verify_deliverables(ScriptedSession(bad), [str(report_csv)])
    assert rep.checked is False
    assert rep.all_passed is False


@pytest.mark.asyncio
async def test_missing_output_is_not_satisfied_by_input_basename(tmp_path):
  inputs = tmp_path / "inputs"
  inputs.mkdir()
  (inputs / "report.csv").write_text("id,value\nA1,12\n", encoding="utf-8")
  expected = tmp_path / "output" / "report.csv"
  session = LocalFakeSession(tmp_path, "Save output/report.csv")
  rep = await verify_deliverables(session, [str(expected)])
  assert rep.checked is True
  assert rep.all_passed is False
  assert str(expected) in rep.missing

  # Two output candidates must not silently satisfy the missing expected path.
  (tmp_path / "output" / "a").mkdir(parents=True)
  (tmp_path / "output" / "b").mkdir(parents=True)
  (tmp_path / "output" / "a" / "report.csv").write_text("id,value\nA1,12\n", encoding="utf-8")
  (tmp_path / "output" / "b" / "report.csv").write_text("id,value\nB2,3\n", encoding="utf-8")
  rep2 = await verify_deliverables(session, [str(expected)])
  assert rep2.all_passed is False
  assert str(expected) in rep2.missing


@pytest.mark.asyncio
async def test_worker_loop_cannot_verified_pass_on_bad_validator_output(tmp_path):
  instruction = "Save the result to `output/report.csv`."
  (tmp_path / "output").mkdir()
  (tmp_path / "output" / "report.csv").write_text("id,value\nA1,12\n", encoding="utf-8")

  class BadValidatorSession(LocalFakeSession):
    def __init__(self, workdir, instruction, payload: str):
      super().__init__(workdir, instruction)
      self.payload = payload

    async def exec(self, command: str, timeout_sec: int = 120):
      if "DELIVERABLE" in command or "python3 -c" in command:
        return types.SimpleNamespace(exit_code=0, stdout=self.payload, stderr="")
      return await super().exec(command, timeout_sec=timeout_sec)

  for payload in ("not json", "{}", '{"items": []}'):
    session = BadValidatorSession(tmp_path, instruction, payload)
    client = FakeOpenAIClient([
        {"content": "Finished output/report.csv."},
        {"content": "PASS"},
    ])
    cfg = harness.HarnessConfig(
        model_api="google-cloud/gemini-4-neon",
        model_name="gemini-4-neon",
        enable_survey=False,
        enable_deliverable_check=True,
        enable_verifier=True,
        max_deliverable_nudges=0,
        max_verify_rounds=1,
    )
    agent = harness.EngineeringHarness(session, config=cfg, client=client)
    await agent.run()
    assert agent.telemetry.verify_passed is not True
    # termination is stored by finalize; read the last persisted reason via telemetry
    assert agent.telemetry.termination_reason != "verified_pass"
    assert agent.telemetry.termination_reason != "completed"


@pytest.mark.asyncio
async def test_string_false_booleans_are_rejected(tmp_path):
  report_csv = tmp_path / "output" / "report.csv"
  report_csv.parent.mkdir()
  report_csv.write_text("id,value\nA1,12\n", encoding="utf-8")
  payload = (
      'DELIVERABLE_REPORT:{"items":[{"path":"%s","exists":"false",'
      '"size_bytes":12,"valid_format":"false","detail":"","error":""}],'
      '"discovered_outputs":[]}'
  ) % report_csv

  class ScriptedSession:
    workdir = str(tmp_path)
    instruction = "Save output/report.csv"

    async def exec(self, command: str, timeout_sec: int = 90):
      return {"exit_code": 0, "stdout": payload, "stderr": ""}

  rep = await verify_deliverables(ScriptedSession(), [str(report_csv)])
  assert rep.checked is False
  assert rep.all_passed is False


@pytest.mark.asyncio
async def test_marked_invalid_report_is_not_overridden_by_later_json(tmp_path):
  report_csv = tmp_path / "output" / "report.csv"
  report_csv.parent.mkdir()
  report_csv.write_text("id,value\nA1,12\n", encoding="utf-8")
  marked = (
      'DELIVERABLE_REPORT:{"items":[{"path":"%s","exists":false,'
      '"size_bytes":0,"valid_format":false,"detail":"","error":"missing"}]}'
  ) % report_csv
  later = (
      '{"items":[{"path":"%s","exists":true,"size_bytes":12,'
      '"valid_format":true,"detail":"ok","error":""}]}'
  ) % report_csv

  class ScriptedSession:
    workdir = str(tmp_path)
    instruction = "Save output/report.csv"

    async def exec(self, command: str, timeout_sec: int = 90):
      return {"exit_code": 0, "stdout": marked + "\n" + later, "stderr": ""}

  rep = await verify_deliverables(ScriptedSession(), [str(report_csv)])
  assert rep.checked is True
  assert rep.all_passed is False
  assert str(report_csv) in rep.missing

  class BrokenMarkerSession(ScriptedSession):
    async def exec(self, command: str, timeout_sec: int = 90):
      return {
          "exit_code": 0,
          "stdout": "DELIVERABLE_REPORT:{not json}\n" + later,
          "stderr": "",
      }

  broken = await verify_deliverables(BrokenMarkerSession(), [str(report_csv)])
  assert broken.checked is False
  assert broken.all_passed is False


@pytest.mark.asyncio
async def test_one_output_file_cannot_satisfy_two_expected_paths(tmp_path):
  leftover = tmp_path / "output" / "c"
  leftover.mkdir(parents=True)
  (leftover / "report.csv").write_text("id,value\nA1,12\n", encoding="utf-8")
  expected_a = tmp_path / "output" / "a" / "report.csv"
  expected_b = tmp_path / "output" / "b" / "report.csv"
  session = LocalFakeSession(tmp_path, "Save output/a/report.csv and output/b/report.csv")
  rep = await verify_deliverables(session, [str(expected_a), str(expected_b)])
  assert rep.checked is True
  assert rep.all_passed is False
  assert str(expected_a) in rep.missing
  assert str(expected_b) in rep.missing


@pytest.mark.asyncio
async def test_unique_output_alias_still_maps_one_missing_expected(tmp_path):
  alias_dir = tmp_path / "output" / "c"
  alias_dir.mkdir(parents=True)
  (alias_dir / "report.csv").write_text("id,value\nA1,12\n", encoding="utf-8")
  expected = tmp_path / "output" / "report.csv"
  session = LocalFakeSession(tmp_path, "Save output/report.csv")
  rep = await verify_deliverables(session, [str(expected)])
  assert rep.checked is True
  assert rep.all_passed is True


@pytest.mark.asyncio
async def test_worker_loop_rejects_residual_schema_marker_and_alias_cases(tmp_path):
  instruction = "Save the result to `output/report.csv`."
  (tmp_path / "output").mkdir()
  report_csv = tmp_path / "output" / "report.csv"
  report_csv.write_text("id,value\nA1,12\n", encoding="utf-8")
  expected = str(report_csv)

  class BadValidatorSession(LocalFakeSession):
    def __init__(self, workdir, instruction, payload: str):
      super().__init__(workdir, instruction)
      self.payload = payload

    async def exec(self, command: str, timeout_sec: int = 120):
      if "DELIVERABLE" in command or "python3 -c" in command:
        return types.SimpleNamespace(exit_code=0, stdout=self.payload, stderr="")
      return await super().exec(command, timeout_sec=timeout_sec)

  payloads = [
      (
          'DELIVERABLE_REPORT:{"items":[{"path":"%s","exists":"false",'
          '"size_bytes":12,"valid_format":"false"}]}' % expected
      ),
      (
          'DELIVERABLE_REPORT:{"items":[{"path":"%s","exists":false,'
          '"size_bytes":0,"valid_format":false}]}\n'
          '{"items":[{"path":"%s","exists":true,"size_bytes":12,'
          '"valid_format":true}]}' % (expected, expected)
      ),
  ]
  for payload in payloads:
    session = BadValidatorSession(tmp_path, instruction, payload)
    client = FakeOpenAIClient([
        {"content": "Finished output/report.csv."},
        {"content": "PASS"},
    ])
    cfg = harness.HarnessConfig(
        model_api="google-cloud/gemini-4-neon",
        model_name="gemini-4-neon",
        enable_survey=False,
        enable_deliverable_check=True,
        enable_verifier=True,
        max_deliverable_nudges=0,
        max_verify_rounds=1,
    )
    agent = harness.EngineeringHarness(session, config=cfg, client=client)
    await agent.run()
    assert agent.telemetry.verify_passed is not True
    assert agent.telemetry.termination_reason != "verified_pass"
    assert agent.telemetry.termination_reason != "completed"

  # Mapping residual uses the real checker, not a scripted payload.
  report_csv.unlink()
  leftover = tmp_path / "output" / "c"
  leftover.mkdir()
  (leftover / "report.csv").write_text("id,value\nA1,12\n", encoding="utf-8")
  other = tmp_path / "output" / "b"
  other.mkdir()
  dual_instruction = "Save output/report.csv and output/b/report.csv."
  session = LocalFakeSession(tmp_path, dual_instruction)
  client = FakeOpenAIClient([
      {"content": "Finished the reports."},
      {"content": "PASS"},
  ])
  cfg = harness.HarnessConfig(
      model_api="google-cloud/gemini-4-neon",
      model_name="gemini-4-neon",
      enable_survey=False,
      enable_deliverable_check=True,
      enable_verifier=True,
      max_deliverable_nudges=0,
      max_verify_rounds=1,
  )
  agent = harness.EngineeringHarness(session, config=cfg, client=client)
  await agent.run()
  assert agent.telemetry.verify_passed is not True
  assert agent.telemetry.termination_reason != "verified_pass"
  assert agent.telemetry.termination_reason != "completed"


# ---------------------------------------------------------------------------
# 8. Claude Mock Call-Path Regressions (Issue #14 P1 #1, P1 #2, P1 #3)
# ---------------------------------------------------------------------------


def _make_mock_session(workdir="/app"):
  class _MockSession:
    def __init__(self):
      self.instruction = "Test engineering task"
      self.workdir = workdir
      self.mcp_servers = []
      self.final_message = ""
      self.logs = []
    def time_left(self):
      return 3600.0
    async def log(self, msg: str):
      self.logs.append(msg)
  return _MockSession()


def _make_stream(chunks):
  async def _gen():
    for c in chunks:
      yield c
  return _gen()


def _chunk(content=None, tool_calls=None, finish_reason=None, model_extra=None, direct_attrs=None, usage=None):
  delta = types.SimpleNamespace(
      content=content,
      tool_calls=tool_calls,
      model_extra=model_extra or {},
  )
  for k, v in (direct_attrs or {}).items():
    setattr(delta, k, v)
  choice = types.SimpleNamespace(delta=delta, finish_reason=finish_reason)
  return types.SimpleNamespace(choices=[choice], usage=usage, error=None)


def _tc_delta(index, cid=None, name=None, arguments=None):
  return types.SimpleNamespace(
      index=index,
      id=cid,
      function=types.SimpleNamespace(name=name, arguments=arguments, model_extra={}),
      model_extra={},
  )


def _assert_no_orphaned_tool_results(messages):
  declared = set()
  seen_assistant = False
  for m in messages:
    role = m.get("role")
    if role == "assistant":
      seen_assistant = True
      for tc in m.get("tool_calls") or []:
        declared.add(tc["id"])
    elif role == "tool":
      assert seen_assistant, "tool message appeared before any assistant message"
      tid = m.get("tool_call_id")
      assert tid in declared, f"orphaned tool_call_id={tid!r} not declared by prior assistant"


@pytest.mark.asyncio
async def test_p1_1_context_400_retry_sends_compacted_notes_and_isolates_independent_contexts():
  """P1 #1: retry after context-400 must send compacted history (with notes, without dropped turns)
  while preserving independent summary/verifier contexts."""
  captured_requests = []

  class _FakeCompletions:
    def __init__(self):
      self.calls = 0
    async def create(self, **kwargs):
      self.calls += 1
      # Snapshot messages sent on the wire
      captured_requests.append(json.loads(json.dumps(kwargs["messages"])))
      if self.calls == 1:
        raise harness.StreamBadRequest("invalid_request_error: prompt is too long: maximum context length exceeded")
      if self.calls == 2:
        # Summary call from compact(force=True)
        return _make_stream([_chunk(content="Summary notes: key dimensions and verified loads.", finish_reason="stop")])
      # Retry call (calls == 3) or verifier call (calls == 4)
      return _make_stream([_chunk(content="Final answer after retry.", finish_reason="stop")])

  fake_client = types.SimpleNamespace(
      chat=types.SimpleNamespace(completions=_FakeCompletions())
  )
  cfg = harness.HarnessConfig(
      model_api="google-cloud/claude-opus-5-5",
      model_name="claude-opus-5-5",
  )
  agent = harness.EngineeringHarness(_make_mock_session(), config=cfg, client=fake_client)

  # Build a 14-message active history
  agent.messages = [
      {"role": "system", "content": "System prompt"},
      {"role": "user", "content": "Initial task instruction"},
  ]
  for i in range(4):
    agent.messages.append({
        "role": "assistant",
        "content": None,
        "tool_calls": [{"id": f"old_{i}", "type": "function", "function": {"name": "bash", "arguments": "{}"}}],
    })
    agent.messages.append({
        "role": "tool",
        "tool_call_id": f"old_{i}",
        "content": f"OLD_TURN_MARKER_{i}",
    })
  agent.messages.append({
      "role": "assistant",
      "content": None,
      "tool_calls": [
          {"id": "recent_0", "type": "function", "function": {"name": "bash", "arguments": "{}"}},
          {"id": "recent_1", "type": "function", "function": {"name": "read_file", "arguments": "{}"}},
      ],
  })
  agent.messages.append({"role": "tool", "tool_call_id": "recent_0", "content": "RECENT_0"})
  agent.messages.append({"role": "tool", "tool_call_id": "recent_1", "content": "RECENT_1"})
  agent.messages.append({"role": "user", "content": "Proceed to final check."})
  assert len(agent.messages) == 14

  reply = await agent.complete(agent.messages, agent.tools)
  assert reply.text == "Final answer after retry."
  assert len(captured_requests) == 3

  # Request 1 had all 14 original messages
  assert len(captured_requests[0]) == 14
  # Request 2 was the independent summary call (14 + SUMMARY_PROMPT = 15)
  assert len(captured_requests[1]) == 15
  # Request 3 (the retry) MUST contain compacted notes and MUST NOT contain dropped old turns
  retry_msgs = captured_requests[2]
  retry_blob = json.dumps(retry_msgs)
  assert len(retry_msgs) < 14
  assert "Compacted Engineering Notes" in retry_blob
  assert "Summary notes: key dimensions and verified loads." in retry_blob
  assert "OLD_TURN_MARKER_0" not in retry_blob
  assert "OLD_TURN_MARKER_1" not in retry_blob
  _assert_no_orphaned_tool_results(retry_msgs)

  # Independent verifier context must NOT touch agent.messages
  snapshot_active = list(agent.messages)
  verifier_msgs = [
      {"role": "system", "content": "Verifier system"},
      {"role": "user", "content": "Audit deliverables"},
  ]
  v_reply = await agent.complete(verifier_msgs, harness.VERIFIER_TOOLS)
  assert v_reply.text == "Final answer after retry."
  assert agent.messages == snapshot_active


@pytest.mark.asyncio
async def test_p1_2_compact_preserves_parallel_four_tool_call_group():
  """P1 #2: compact() must keep or drop an entire assistant + 4 parallel tool results group atomically."""
  class _FakeCompletions:
    async def create(self, **kwargs):
      return _make_stream([_chunk(content="Compacted prior turns.", finish_reason="stop")])

  fake_client = types.SimpleNamespace(
      chat=types.SimpleNamespace(completions=_FakeCompletions())
  )
  cfg = harness.HarnessConfig(
      model_api="google-cloud/claude-opus-5-5",
      model_name="claude-opus-5-5",
  )
  agent = harness.EngineeringHarness(_make_mock_session(), config=cfg, client=fake_client)

  # 14-message history ending with 1 assistant + 4 parallel tool results (p0..p3)
  agent.messages = [
      {"role": "system", "content": "System"},
      {"role": "user", "content": "Task"},
  ]
  for i in range(3):
    agent.messages.append({"role": "user", "content": f"old user {i}"})
    agent.messages.append({"role": "assistant", "content": f"old assistant {i}"})
  agent.messages.append({"role": "user", "content": "Run 4 checks in parallel"})
  agent.messages.append({
      "role": "assistant",
      "content": None,
      "tool_calls": [
          {"id": f"p{i}", "type": "function", "function": {"name": "bash", "arguments": "{}"}}
          for i in range(4)
      ],
  })
  for i in range(4):
    agent.messages.append({"role": "tool", "tool_call_id": f"p{i}", "content": f"result p{i}"})
  assert len(agent.messages) == 14

  ok = await agent.compact(force=True)
  assert ok is True
  roles = [m["role"] for m in agent.messages]
  assert roles == ["system", "user", "user", "assistant", "tool", "tool", "tool", "tool"]
  _assert_no_orphaned_tool_results(agent.messages)
  assert [m["tool_call_id"] for m in agent.messages[-4:]] == ["p0", "p1", "p2", "p3"]
  assert "Compacted prior turns." in agent.messages[2]["content"]
  assert "old user 0" not in json.dumps(agent.messages)


@pytest.mark.asyncio
async def test_p1_3_signed_and_redacted_thinking_blocks_preserved_and_replayed():
  """P1 #3: complete signed blocks, streamed signed fragments + redacted blocks preserve exact
  ordering and bytes before tool-result turns; unsigned blocks, interrupted turns, and
  reasoning_content/reasoning_details are never replayed as signed thinking_blocks."""
  captured_requests = []

  sig_complete = "sig_opaque_complete_001=="
  sig_frag = "sig_opaque_fragment_final_002=="
  redacted_bytes = "opaque_redacted_data_XYZ+/=="

  class _FakeCompletions:
    def __init__(self, mode):
      self.mode = mode
      self.calls = 0
    async def create(self, **kwargs):
      self.calls += 1
      captured_requests.append(json.loads(json.dumps(kwargs["messages"])))
      if self.calls == 1:
        if self.mode == "complete_block":
          return _make_stream([
              _chunk(
                  model_extra={
                      "thinking_blocks": [
                          {"type": "thinking", "thinking": "step-a", "signature": sig_complete}
                      ],
                      "reasoning_content": "should not become thinking_block",
                      "reasoning_details": [{"text": "also must not become thinking_block"}],
                  },
                  tool_calls=[_tc_delta(0, cid="tc_1", name="bash", arguments='{"command":"ls"}')],
                  finish_reason="tool_calls",
              )
          ])
        if self.mode == "fragment_plus_redacted":
          return _make_stream([
              _chunk(model_extra={"thinking_blocks": [{"type": "thinking", "thinking": "frag1_"}]}),
              _chunk(model_extra={"thinking_blocks": [{"type": "thinking", "thinking": "frag2", "signature": sig_frag}]}),
              _chunk(model_extra={"thinking_blocks": [{"type": "redacted_thinking", "data": redacted_bytes}]}),
              # Unsigned trailing block must be stripped on Reply.message()
              _chunk(model_extra={"thinking_blocks": [{"type": "thinking", "thinking": "unsigned_incomplete"}]}),
              _chunk(
                  tool_calls=[_tc_delta(0, cid="tc_2", name="read_file", arguments='{"path":"a.txt"}')],
                  finish_reason="tool_calls",
              ),
          ])
      return _make_stream([_chunk(content="Done after tool result.", finish_reason="stop")])

  cfg = harness.HarnessConfig(
      model_api="google-cloud/claude-opus-5-5",
      model_name="claude-opus-5-5",
  )

  # Fixture 1: single complete signed block + tool call + replay on next turn
  captured_requests.clear()
  agent1 = harness.EngineeringHarness(
      _make_mock_session(),
      config=cfg,
      client=types.SimpleNamespace(chat=types.SimpleNamespace(completions=_FakeCompletions("complete_block"))),
  )
  agent1.messages = [{"role": "system", "content": "sys"}, {"role": "user", "content": "go"}]
  rep1 = await agent1.complete(agent1.messages, agent1.tools)
  msg1 = rep1.message()
  assert msg1["thinking_blocks"] == [
      {"type": "thinking", "thinking": "step-a", "signature": sig_complete}
  ]
  assert "reasoning_content" not in msg1
  assert "reasoning_details" not in msg1
  agent1.messages.append(msg1)
  agent1.messages.append({"role": "tool", "tool_call_id": "tc_1", "content": "ok"})
  await agent1.complete(agent1.messages, agent1.tools)
  replayed_asst1 = captured_requests[1][2]
  assert replayed_asst1["role"] == "assistant"
  assert replayed_asst1["thinking_blocks"] == [
      {"type": "thinking", "thinking": "step-a", "signature": sig_complete}
  ]
  assert replayed_asst1["tool_calls"][0]["id"] == "tc_1"

  # Fixture 2: two fragments with closing signature + redacted block + stripped unsigned block
  captured_requests.clear()
  agent2 = harness.EngineeringHarness(
      _make_mock_session(),
      config=cfg,
      client=types.SimpleNamespace(chat=types.SimpleNamespace(completions=_FakeCompletions("fragment_plus_redacted"))),
  )
  agent2.messages = [{"role": "system", "content": "sys"}, {"role": "user", "content": "go"}]
  rep2 = await agent2.complete(agent2.messages, agent2.tools)
  msg2 = rep2.message()
  assert msg2["thinking_blocks"] == [
      {"type": "thinking", "thinking": "frag1_frag2", "signature": sig_frag},
      {"type": "redacted_thinking", "data": redacted_bytes},
  ]
  agent2.messages.append(msg2)
  agent2.messages.append({"role": "tool", "tool_call_id": "tc_2", "content": "file body"})
  await agent2.complete(agent2.messages, agent2.tools)
  replayed_asst2 = captured_requests[1][2]
  assert replayed_asst2["thinking_blocks"] == [
      {"type": "thinking", "thinking": "frag1_frag2", "signature": sig_frag},
      {"type": "redacted_thinking", "data": redacted_bytes},
  ]

  # Negative check: interrupted stream raises and does not append partial turn
  class _InterruptedCompletions:
    async def create(self, **kwargs):
      async def _gen():
        yield _chunk(model_extra={"thinking_blocks": [{"type": "thinking", "thinking": "half"}]})
        raise harness.StreamCut("stream cut mid-turn")
      return _gen()

  agent3 = harness.EngineeringHarness(
      _make_mock_session(),
      config=cfg,
      client=types.SimpleNamespace(chat=types.SimpleNamespace(completions=_InterruptedCompletions())),
  )
  agent3.messages = [{"role": "system", "content": "sys"}, {"role": "user", "content": "go"}]
  # Avoid sleeping during retry waits in unit test
  orig_waits = harness.RETRY_WAITS
  harness.RETRY_WAITS = ()
  try:
    with pytest.raises(harness.StreamCut):
      await agent3.complete(agent3.messages, agent3.tools)
  finally:
    harness.RETRY_WAITS = orig_waits
  assert len(agent3.messages) == 2

  # Negative check: reasoning_content / reasoning_details alone never create thinking_blocks
  rep4 = harness.Reply()
  rep4.text = "hello"
  msg4 = rep4.message()
  assert "thinking_blocks" not in msg4


@pytest.mark.asyncio
async def test_chat_stream_eof_without_finish_reason_raises_and_skips_tool_dispatch():
  """Chat Completions EOF with finish_reason=None must raise StreamCut.

  An unsigned opaque thinking block plus a complete read_file tool call is not
  a finished turn when every chunk has finish_reason=None and the iterator
  ends normally. The worker must not append that partial assistant message or
  dispatch read_file.
  """
  dispatched: list[str] = []

  class _EofWithoutFinishCompletions:
    async def create(self, **kwargs):
      return _make_stream([
          _chunk(
              model_extra={
                  "thinking_blocks": [
                      {
                          "type": "thinking",
                          "thinking": "opaque unsigned plan for notes.txt",
                      }
                  ]
              },
              finish_reason=None,
          ),
          _chunk(
              tool_calls=[
                  _tc_delta(
                      0,
                      cid="tc_eof_read",
                      name="read_file",
                      arguments='{"path":"notes.txt"}',
                  )
              ],
              finish_reason=None,
          ),
      ])

  cfg = harness.HarnessConfig(
      model_api="google-cloud/claude-opus-5-5",
      model_name="claude-opus-5-5",
      enable_survey=False,
      enable_deliverable_check=False,
      enable_verifier=False,
  )
  agent = harness.EngineeringHarness(
      _make_mock_session(),
      config=cfg,
      client=types.SimpleNamespace(
          chat=types.SimpleNamespace(completions=_EofWithoutFinishCompletions())
      ),
  )
  agent.messages = [
      {"role": "system", "content": "sys"},
      {"role": "user", "content": "Read notes.txt"},
  ]

  orig_run_tool = agent.run_tool

  async def _tracking_run_tool(name, args, read_only=False):
    dispatched.append(name)
    return await orig_run_tool(name, args, read_only=read_only)

  agent.run_tool = _tracking_run_tool
  orig_waits = harness.RETRY_WAITS
  harness.RETRY_WAITS = ()
  try:
    with pytest.raises(harness.StreamCut, match="Stream ended without finish_reason"):
      await agent.stream(agent.messages, agent.tools)
    with pytest.raises(harness.StreamCut, match="Stream ended without finish_reason"):
      await agent.complete(agent.messages, agent.tools)
    await agent._worker_loop()
  finally:
    harness.RETRY_WAITS = orig_waits

  assert all(m.get("role") != "assistant" for m in agent.messages)
  assert not any(
      (tc.get("function") or {}).get("name") == "read_file"
      for m in agent.messages
      for tc in (m.get("tool_calls") or [])
  )
  assert "read_file" not in dispatched
  assert agent.telemetry.termination_reason == FailureCategory.API_ERROR


# ---------------------------------------------------------------------------
# Round 2 limits and the per-task 90M token cap (mock client only, 0 USD)
# ---------------------------------------------------------------------------


def test_round2_submission_limits_and_token_cap_default(monkeypatch):
  data = yaml.safe_load((HARNESS_ROOT / "submission.yaml").read_text(encoding="utf-8"))
  env = data["env"]
  assert str(env["MAX_TASK_BUDGET_USD"]) == "45.0"
  assert str(env["MAX_STEPS"]) == "500"
  assert str(env["MAX_DELIVERABLE_NUDGES"]) == "8"
  assert str(env["MAX_TASK_TOKENS"]) == "90000000"
  assert data["model_api"] == "google-cloud/claude-opus-5-5"
  for key in ("MAX_TASK_TOKENS", "MAX_STEPS", "MAX_TASK_BUDGET_USD", "MAX_DELIVERABLE_NUDGES"):
    monkeypatch.delenv(key, raising=False)
  cfg = harness.HarnessConfig.from_env()
  assert cfg.max_task_tokens == 90_000_000


def test_counted_tokens_include_cache_without_double_counting():
  # OpenAI-style: cached and cache-write tokens are part of prompt_tokens.
  openai_style = types.SimpleNamespace(
      prompt_tokens=1_000,
      completion_tokens=100,
      prompt_tokens_details=types.SimpleNamespace(
          cached_tokens=800, cache_write_tokens=150
      ),
  )
  assert harness.counted_tokens_for_cap(openai_style) == 1_100
  # Responses-style normalized usage keeps the raw object.
  raw = types.SimpleNamespace(
      input_tokens=2_000,
      output_tokens=50,
      input_tokens_details=types.SimpleNamespace(cached_tokens=1_500, cache_write_tokens=300),
  )
  assert harness.counted_tokens_for_cap(harness.chat_usage(raw)) == 2_050
  # Anthropic-style: cache reads/writes reported separately from input tokens.
  anthropic_style = {
      "input_tokens": 100,
      "output_tokens": 20,
      "cache_read_input_tokens": 5_000,
      "cache_creation_input_tokens": 700,
  }
  assert harness.counted_tokens_for_cap(anthropic_style) == 5_820
  assert harness.counted_tokens_for_cap(None) == 0


def _tool_turn(i: int, usage):
  return {
      "tool_calls": [{
          "id": f"c{i}",
          "name": "write_file",
          "arguments": {"path": f"notes_{i}.txt", "content": f"note {i}\n"},
      }],
      "usage": usage,
  }


class _UsageClient(FakeOpenAIClient):
  """Fake client whose scripted usage may be a raw usage object."""

  async def _chat_create(self, **kwargs):
    self.calls.append({"api": "chat", **kwargs})
    turn = self.turns.pop(0)
    usage = turn.get("usage")
    if isinstance(usage, tuple) or usage is None:
      return await super()._chat_create(**{**kwargs})  # pragma: no cover
    chunk = _make_chunk(
        content=turn.get("content", ""),
        tool_calls=turn.get("tool_calls"),
        finish_reason="tool_calls" if turn.get("tool_calls") else "stop",
    )
    chunk.usage = usage
    return FakeStream([chunk])


async def _run_token_cap(
    tmp_path, turns, cap, client_cls=FakeOpenAIClient, gates: bool = True
):
  session = LocalFakeSession(tmp_path, "Write the report to `output/report.md`.")
  cfg = harness.HarnessConfig(
      model_api="google-cloud/claude-opus-5-5",
      model_name="claude-opus-5-5",
      enable_survey=False,
      enable_deliverable_check=gates,
      enable_verifier=gates,
      max_task_tokens=cap,
      max_steps=500,
      max_budget_usd=1e9,  # isolate the token cap from the USD cap
  )
  client = client_cls(turns)
  agent = harness.EngineeringHarness(session, config=cfg, client=client)
  final = await agent.run()
  return agent, client, final


async def test_token_cap_stops_cleanly_when_cache_pushes_total_to_90m(tmp_path):
  # Each call: 20M prompt (of which 19M cached) + 1M completion = 21M counted.
  # Without counting cached tokens the prompt would be only 1M uncached.
  usage = (20_000_000, 1_000_000, 19_000_000)
  turns = [_tool_turn(i, usage) for i in range(10)]
  agent, client, final = await _run_token_cap(tmp_path, turns, 90_000_000)
  # 4 calls = 84M (< 90M, continues); 5th call = 105M (>= 90M) -> stop.
  assert len(client.calls) == 5
  assert agent.counted_tokens == 105_000_000
  assert agent.telemetry.termination_reason == "token_cap"
  assert "token_cap" in agent.telemetry.failure_categories
  assert any("including cache tokens" in m for m in agent.session.logs)


async def test_token_cap_stops_exactly_at_90m(tmp_path):
  usage = (29_000_000, 1_000_000, 28_000_000)  # 30M per call
  turns = [_tool_turn(i, usage) for i in range(6)]
  agent, client, _ = await _run_token_cap(tmp_path, turns, 90_000_000)
  assert len(client.calls) == 3
  assert agent.counted_tokens == 90_000_000
  assert agent.telemetry.termination_reason == "token_cap"


async def test_token_cap_not_triggered_below_90m(tmp_path):
  usage = (29_000_000, 1_000_000, 28_000_000)
  turns = [
      _tool_turn(0, usage),
      {
          "tool_calls": [{
              "id": "w",
              "name": "write_file",
              "arguments": {"path": "output/report.md", "content": "Report body\n"},
          }],
          "usage": usage,
      },
      {"content": "Done. output/report.md written.", "usage": (1_000, 100, 900)},
      {"content": "PASS", "usage": (1_000, 100, 900)},
      {"content": "PASS", "usage": (1_000, 100, 900)},
  ]
  agent, client, final = await _run_token_cap(tmp_path, turns, 90_000_000, gates=False)
  assert 60_000_000 < agent.counted_tokens < 90_000_000
  assert agent.telemetry.termination_reason != "token_cap"
  assert "Done. output/report.md written." in final


async def test_token_cap_counts_separate_anthropic_cache_fields(tmp_path):
  usage = {
      "input_tokens": 1_000_000,
      "output_tokens": 1_000_000,
      "cache_read_input_tokens": 43_000_000,
      "cache_creation_input_tokens": 1_000_000,
  }  # 46M per call if cache is counted; 2M if not
  turns = [_tool_turn(i, usage) for i in range(5)]
  agent, client, _ = await _run_token_cap(
      tmp_path, turns, 90_000_000, client_cls=_UsageClient
  )
  assert len(client.calls) == 2
  assert agent.counted_tokens == 92_000_000
  assert agent.telemetry.termination_reason == "token_cap"


async def test_token_cap_stops_before_verifier_calls(tmp_path):
  (tmp_path / "output").mkdir()
  (tmp_path / "output" / "report.md").write_text("Report body\n", encoding="utf-8")
  turns = [{"content": "Done. output/report.md written.", "usage": (89_000_000, 1_000_000, 80_000_000)}]
  turns += [{"content": "PASS", "usage": (10, 10, 0)} for _ in range(4)]
  agent, client, final = await _run_token_cap(tmp_path, turns, 90_000_000)
  assert len(client.calls) == 1
  assert agent.telemetry.termination_reason == "token_cap"
  assert "Done. output/report.md written." in final


def test_counted_tokens_litellm_normalized_vs_native_exclusive():
  # LiteLLM 1.90.0 normalized Anthropic Chat usage: cache is already inside
  # prompt_tokens / total_tokens while top-level cache metadata is retained.
  litellm_with_details = types.SimpleNamespace(
      prompt_tokens=200,
      completion_tokens=10,
      total_tokens=210,
      prompt_tokens_details=types.SimpleNamespace(
          cached_tokens=80, cache_creation_tokens=20
      ),
      cache_creation_input_tokens=20,
      cache_read_input_tokens=80,
  )
  assert harness.counted_tokens_for_cap(litellm_with_details) == 210
  assert harness.normalize_usage(litellm_with_details) == (200, 10, 80)

  litellm_no_details = {
      "prompt_tokens": 200,
      "completion_tokens": 10,
      "total_tokens": 210,
      "cache_read_input_tokens": 80,
      "cache_creation_input_tokens": 20,
  }
  assert harness.counted_tokens_for_cap(litellm_no_details) == 210
  assert harness.normalize_usage(litellm_no_details) == (200, 10, 80)

  # Native Anthropic exclusive split (dict and object) must still sum to 210.
  native_dict = {
      "input_tokens": 100,
      "output_tokens": 10,
      "cache_read_input_tokens": 80,
      "cache_creation_input_tokens": 20,
  }
  native_obj = types.SimpleNamespace(**native_dict)
  assert harness.counted_tokens_for_cap(native_dict) == 210
  assert harness.counted_tokens_for_cap(native_obj) == 210
  assert harness.normalize_usage(native_obj) == (200, 10, 80)

  # Duplicate alias keys must be reconciled, never summed twice.
  aliased = {
      "input_tokens": 100,
      "output_tokens": 10,
      "cache_read_input_tokens": 80,
      "cache_read_tokens": 80,
      "cache_creation_input_tokens": 20,
      "cache_creation_tokens": 20,
  }
  assert harness.counted_tokens_for_cap(aliased) == 210


async def test_token_cap_blocks_verifier_forced_final_verdict(tmp_path):
  cap = 90_000_000
  session = LocalFakeSession(tmp_path, "Write the report to `output/report.md`.")
  cfg = harness.HarnessConfig(
      model_api="google-cloud/claude-opus-5-5",
      model_name="claude-opus-5-5",
      enable_survey=False,
      enable_deliverable_check=False,
      enable_verifier=True,
      max_task_tokens=cap,
      max_steps=500,
      max_budget_usd=1e9,
  )
  turns = [
      {"content": "Prior worker summary", "usage": (1, 0, 0)},
      {
          "tool_calls": [{
              "id": "v1",
              "name": "list_files",
              "arguments": {"path": "."},
          }],
          "usage": (1, 0, 0),
      },
      {"content": "PASS", "usage": (1, 0, 0)},
  ]
  client = FakeOpenAIClient(turns)
  agent = harness.EngineeringHarness(session, config=cfg, client=client)
  agent.counted_tokens = cap - 2
  counts_before: list[int] = []
  orig_create = client.chat.completions.create

  async def tracked_create(**kwargs):
    counts_before.append(agent.counted_tokens)
    return await orig_create(**kwargs)

  client.chat.completions.create = tracked_create
  final = await agent.run()
  assert counts_before == [cap - 2, cap - 1]
  assert not any(c >= cap for c in counts_before)
  assert len(client.calls) == 2
  assert agent.counted_tokens == cap
  assert agent.telemetry.termination_reason == "token_cap"
  assert final == "Prior worker summary"


async def test_token_cap_blocks_outer_retry_after_context_400_compact_summary(tmp_path):
  cap = 90_000_000
  session = LocalFakeSession(tmp_path, "Solve task.")
  cfg = harness.HarnessConfig(
      model_api="google-cloud/claude-opus-5-5",
      model_name="claude-opus-5-5",
      enable_survey=False,
      enable_deliverable_check=False,
      enable_verifier=False,
      max_task_tokens=cap,
      max_steps=500,
      max_budget_usd=1e9,
  )
  ctx_err = harness.StreamBadRequest(
      "maximum context length is 16000; request contains 17000 tokens"
  )
  turns = [
      {"error": ctx_err},
      {"content": "Concise compacted notes", "usage": (1, 0, 0)},
      {"content": "Forbidden outer retry", "usage": (1, 0, 0)},
  ]
  client = FakeOpenAIClient(turns)
  agent = harness.EngineeringHarness(session, config=cfg, client=client)
  agent.counted_tokens = cap - 1
  agent.session.final_message = "Existing summary before context 400"
  agent.messages = [
      {"role": "system", "content": "sys"},
      {"role": "user", "content": "task"},
      *[{"role": "user", "content": f"old turn {i}"} for i in range(12)],
  ]
  counts_before: list[int] = []
  orig_create = client.chat.completions.create

  async def tracked_create(**kwargs):
    counts_before.append(agent.counted_tokens)
    return await orig_create(**kwargs)

  client.chat.completions.create = tracked_create
  final = await agent._worker_loop()
  assert counts_before == [cap - 1, cap - 1]
  assert not any(c >= cap for c in counts_before)
  assert len(client.calls) == 2
  assert agent.counted_tokens == cap
  assert agent.telemetry.termination_reason == "token_cap"
  assert final == "Existing summary before context 400"


async def test_token_cap_finish_at_cap_makes_no_model_call(tmp_path):
  cap = 90_000_000
  session = LocalFakeSession(tmp_path, "Solve task.")
  session.final_message = "Retained prior summary"
  cfg = harness.HarnessConfig(
      model_api="google-cloud/claude-opus-5-5",
      model_name="claude-opus-5-5",
      enable_survey=False,
      enable_deliverable_check=False,
      enable_verifier=False,
      max_task_tokens=cap,
      max_steps=500,
      max_budget_usd=1e9,
  )
  client = FakeOpenAIClient([{"content": "Forbidden finish call", "usage": (1, 0, 0)}])
  agent = harness.EngineeringHarness(session, config=cfg, client=client)
  agent.counted_tokens = cap
  agent.messages = [{"role": "system", "content": "sys"}, {"role": "user", "content": "task"}]
  result = await agent.finish("Budget reached")
  assert len(client.calls) == 0
  assert result == "Retained prior summary"
