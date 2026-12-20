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

"""Structured deliverable contract extraction and container-side verification.

Parses expected deliverable file paths from the task instruction using generic
patterns (zero task-specific hardcoding) and runs a deterministic validator
inside the task container to confirm every file exists, is non-empty, and opens
cleanly in its declared format before the agent terminates.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import posixpath
import re
import shlex
from typing import Any

DELIVERABLE_EXTS = (
    "docx|xlsx|pdf|ifc|zip|csv|json|py|md|txt|dxf|yaml|yml|xml|html|png|svg"
)

# Context clues that precede an output/deliverable path in a sentence or line.
_OUTPUT_CONTEXT_RE = re.compile(
    r"(?:output|deliverable|submission|save(?:d)?\s+(?:to|as|at)|write\s+(?:to|at)"
    r"|create|produce|generate|submit|return|store\s+(?:at|in)|final\s+file"
    r"|named|called|at\s+path|file\s+path)",
    re.I,
)

# Matches explicit paths like /app/output/solution.py, output/report.docx,
# or quoted/backticked filenames with an engineering extension.
_PATH_TOKEN_RE = re.compile(
    r"(?:\x60([^\x60\n]+\.(?:" + DELIVERABLE_EXTS + r"))\x60"
    r'|\"([^\"\n]+\.(?:' + DELIVERABLE_EXTS + r'))\"'
    r"|'([^'\n]+\.(?:" + DELIVERABLE_EXTS + r"))'"
    r"|((?:/[A-Za-z0-9._-]+|(?:\./)?[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)+)\.(?:"
    + DELIVERABLE_EXTS
    + r")))",
    re.I,
)

_INPUT_ONLY_HINTS = re.compile(
    r"\b(?:input|template|reference|provided|existing|attached|read\s+from"
    r"|located\s+in\s+inputs?)\b",
    re.I,
)


def extract_deliverable_paths(
    instruction: str,
    workdir: str = "/app",
) -> list[str]:
  """Extracts likely required deliverable paths from a task instruction.

  Only extracts paths that appear in output/deliverable context (or under an
  explicit output/ or submission/ directory) so input reference files are not
  confused with deliverables.
  """
  if not instruction:
    return []

  found: list[str] = []
  seen: set[str] = set()

  for line in instruction.splitlines():
    stripped = line.strip()
    if not stripped:
      continue
    has_output_ctx = bool(_OUTPUT_CONTEXT_RE.search(stripped))
    for match in _PATH_TOKEN_RE.finditer(stripped):
      raw = next((g for g in match.groups() if g), "").strip()
      if not raw or "://" in raw or raw.startswith("http"):
        continue
      if any(ch in raw for ch in ("*", "?", "<", ">", "{", "}")):
        continue
      lower = raw.lower()
      is_explicit_out_dir = (
          "/output/" in lower
          or lower.startswith("output/")
          or "/submission/" in lower
          or lower.startswith("submission/")
      )
      if not is_explicit_out_dir and not has_output_ctx:
        continue
      if not is_explicit_out_dir:
        start = max(0, match.start() - 45)
        before = stripped[start : match.start()]
        if _INPUT_ONLY_HINTS.search(before) and not _OUTPUT_CONTEXT_RE.search(
            before
        ):
          continue

      norm = (
          posixpath.normpath(raw)
          if raw.startswith("/")
          else posixpath.normpath(posixpath.join(workdir, raw))
      )
      if norm not in seen:
        seen.add(norm)
        found.append(norm)

  return found


@dataclass
class DeliverableCheckItem:
  """Validation result for a single expected deliverable file."""

  path: str
  exists: bool
  size_bytes: int = 0
  valid_format: bool = False
  detail: str = ""
  error: str = ""


@dataclass
class DeliverableReport:
  """Aggregate result of container-side deliverable verification."""

  expected: list[str] = field(default_factory=list)
  items: list[DeliverableCheckItem] = field(default_factory=list)
  discovered_outputs: list[str] = field(default_factory=list)
  checked: bool = True

  @property
  def missing(self) -> list[str]:
    return [i.path for i in self.items if not i.exists]

  @property
  def invalid(self) -> list[DeliverableCheckItem]:
    return [i for i in self.items if i.exists and not i.valid_format]

  @property
  def verified(self) -> list[str]:
    return [i.path for i in self.items if i.exists and i.valid_format]

  @property
  def all_passed(self) -> bool:
    if not self.items:
      return True
    return all(i.exists and i.valid_format for i in self.items)

  def format_issues(self) -> str:
    lines: list[str] = []
    for item in self.items:
      if not item.exists:
        lines.append(f"- [MISSING] Required deliverable not found: {item.path}")
      elif not item.valid_format:
        lines.append(
            f"- [FORMAT] Deliverable failed integrity check: {item.path}"
            f" (size={item.size_bytes} B, error={item.error})"
        )
    return "\n".join(lines)

  def format_summary(self) -> str:
    if not self.items and not self.discovered_outputs:
      return "No explicit deliverable file paths were extracted from the instruction."
    lines = ["Deliverable Verification Report:"]
    for item in self.items:
      status = "OK" if (item.exists and item.valid_format) else (
          "MISSING" if not item.exists else "INVALID"
      )
      extra = item.detail or item.error
      lines.append(
          f"- [{status}] {item.path} ({item.size_bytes:,} B)"
          + (f" — {extra}" if extra else "")
      )
    if self.discovered_outputs:
      lines.append(
          "Additional files found in output/submission dirs: "
          + ", ".join(self.discovered_outputs[:20])
      )
    return "\n".join(lines)


_VERIFY_SCRIPT = """
import csv, json, os, sys, zipfile

paths = json.loads(sys.argv[1])
workdir = sys.argv[2]

def check_one(path):
    if not os.path.exists(path):
        return {'path': path, 'exists': False, 'size_bytes': 0, 'valid_format': False, 'detail': '', 'error': 'file does not exist'}
    if os.path.isdir(path):
        return {'path': path, 'exists': True, 'size_bytes': 0, 'valid_format': False, 'detail': '', 'error': 'path is a directory, expected file'}
    size = os.path.getsize(path)
    if size <= 0:
        return {'path': path, 'exists': True, 'size_bytes': 0, 'valid_format': False, 'detail': '', 'error': 'file is empty (0 bytes)'}

    ext = os.path.splitext(path)[1].lower()
    try:
        if ext in ('.zip', '.docx', '.xlsx'):
            with zipfile.ZipFile(path, 'r') as zf:
                bad = zf.testzip()
                if bad is not None:
                    return {'path': path, 'exists': True, 'size_bytes': size, 'valid_format': False, 'detail': '', 'error': f'corrupt zip member: {bad}'}
                names = set(zf.namelist())
                if ext == '.docx' and 'word/document.xml' not in names:
                    return {'path': path, 'exists': True, 'size_bytes': size, 'valid_format': False, 'detail': '', 'error': 'missing word/document.xml'}
                if ext == '.xlsx' and 'xl/workbook.xml' not in names:
                    return {'path': path, 'exists': True, 'size_bytes': size, 'valid_format': False, 'detail': '', 'error': 'missing xl/workbook.xml'}
                detail = f'valid {ext} archive ({len(names)} entries)'
        elif ext == '.pdf':
            with open(path, 'rb') as fh:
                head = fh.read(8)
            if not head.startswith(b'%PDF-'):
                return {'path': path, 'exists': True, 'size_bytes': size, 'valid_format': False, 'detail': '', 'error': 'missing %PDF- header'}
            detail = 'valid PDF header'
        elif ext == '.ifc':
            with open(path, 'r', encoding='utf-8', errors='replace') as fh:
                head = fh.read(256)
            if 'ISO-10303-21' not in head:
                return {'path': path, 'exists': True, 'size_bytes': size, 'valid_format': False, 'detail': '', 'error': 'missing ISO-10303-21 STEP header'}
            detail = 'valid IFC STEP header'
        elif ext == '.json':
            with open(path, 'r', encoding='utf-8') as fh:
                json.load(fh)
            detail = 'valid JSON'
        elif ext == '.py':
            with open(path, 'r', encoding='utf-8') as fh:
                src = fh.read()
            compile(src, path, 'exec')
            detail = f'valid Python syntax ({len(src.splitlines())} lines)'
        elif ext == '.csv':
            with open(path, 'r', encoding='utf-8', errors='replace', newline='') as fh:
                rows = list(csv.reader(fh))
            if not rows:
                return {'path': path, 'exists': True, 'size_bytes': size, 'valid_format': False, 'detail': '', 'error': 'CSV has 0 rows'}
            detail = f'valid CSV ({len(rows)} rows)'
        else:
            detail = f'non-empty file ({size} B)'
        return {'path': path, 'exists': True, 'size_bytes': size, 'valid_format': True, 'detail': detail, 'error': ''}
    except Exception as exc:
        return {'path': path, 'exists': True, 'size_bytes': size, 'valid_format': False, 'detail': '', 'error': str(exc)}

items = [check_one(p) for p in paths]
discovered = []
for sub in ('output', 'submission', 'outputs'):
    d = os.path.join(workdir, sub)
    if os.path.isdir(d):
        for r, _, fns in os.walk(d):
            for fn in sorted(fns):
                full = os.path.join(r, fn)
                if full not in paths:
                    discovered.append(full)

print(json.dumps({'items': items, 'discovered_outputs': discovered[:30]}))
""".strip()


async def verify_deliverables(
    session: Any,
    expected_paths: list[str],
    timeout_sec: int = 30,
) -> DeliverableReport:
  """Runs deterministic format & completeness verification inside the container."""
  if not expected_paths:
    return DeliverableReport(expected=[], items=[], checked=True)

  cmd = (
      f"python3 -c {shlex.quote(_VERIFY_SCRIPT)}"
      f" {shlex.quote(json.dumps(expected_paths))}"
      f" {shlex.quote(session.workdir)}"
  )
  try:
    result = await session.exec(cmd, timeout_sec=timeout_sec)
  except Exception as exc:  # pylint: disable=broad-except
    return DeliverableReport(
        expected=list(expected_paths),
        items=[
            DeliverableCheckItem(
                path=p,
                exists=False,
                error=f"verification exec failed: {exc}",
            )
            for p in expected_paths
        ],
        checked=False,
    )

  if isinstance(result, dict):
    exit_code = int(result.get("exit_code", 1))
    stdout = str(
        result.get("output") if "output" in result else result.get("stdout", "")
    ).strip()
  else:
    exit_code = int(getattr(result, "exit_code", 1))
    stdout = str(
        getattr(result, "output", None) or getattr(result, "stdout", "")
    ).strip()
  if exit_code != 0 or not stdout:
    return DeliverableReport(
        expected=list(expected_paths),
        items=[
            DeliverableCheckItem(
                path=p,
                exists=False,
                error=f"validator returned exit={exit_code}",
            )
            for p in expected_paths
        ],
        checked=False,
    )

  try:
    payload = json.loads(stdout.splitlines()[-1])
  except (ValueError, IndexError):
    return DeliverableReport(
        expected=list(expected_paths),
        items=[],
        checked=False,
    )

  items = [
      DeliverableCheckItem(
          path=row["path"],
          exists=bool(row.get("exists")),
          size_bytes=int(row.get("size_bytes", 0)),
          valid_format=bool(row.get("valid_format")),
          detail=str(row.get("detail", "")),
          error=str(row.get("error", "")),
      )
      for row in payload.get("items", [])
  ]
  return DeliverableReport(
      expected=list(expected_paths),
      items=items,
      discovered_outputs=list(payload.get("discovered_outputs", [])),
      checked=True,
  )
