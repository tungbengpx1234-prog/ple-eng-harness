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
patterns (zero task-specific hardcoding), filters pre-existing input files, and
runs a deterministic validator inside the task container to confirm every file
exists, is non-empty, opens cleanly in its declared format, has valid inner zip
members, and contains no Excel formula errors or unresolved placeholders.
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
    r"|located\s+in\s+inputs?|index\s+file|see\s+also)\b",
    re.I,
)

# Filenames that are almost always task instructions/manifests unless inside
# an explicit output/ or submission/ directory.
_NON_DELIVERABLE_BASENAMES = frozenset({
    "task.md",
    "readme.md",
    "instructions.md",
    "instruction.md",
    "sheet_index.csv",
    "manifest.json",
    "requirements.txt",
})


def _is_explicit_output_path(path: str) -> bool:
  low = path.lower()
  return (
      "/output/" in low
      or low.startswith("output/")
      or "/submission/" in low
      or low.startswith("submission/")
      or "/outputs/" in low
      or low.startswith("outputs/")
  )


def extract_deliverable_paths(
    instruction: str,
    workdir: str = "/app",
    initial_files: set[str] | None = None,
) -> list[str]:
  """Extracts likely required deliverable paths from a task instruction.

  Only extracts paths that appear in output/deliverable context (or under an
  explicit output/ or submission/ directory), excludes pre-existing non-output
  input files, and deduplicates generic output/<name> aliases when a more
  specific <pkg>/output/<name> path is declared in the same instruction.
  """
  if not instruction:
    return []

  norm_initial = {posixpath.normpath(p) for p in (initial_files or set())}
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
      if any(ch in raw for ch in ("*", "?", "<", ">", "{", "}")) or " " in raw:
        continue
      is_explicit_out_dir = _is_explicit_output_path(raw)
      base_lower = posixpath.basename(raw).lower()
      if not is_explicit_out_dir and base_lower in _NON_DELIVERABLE_BASENAMES:
        continue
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
      if not is_explicit_out_dir and norm in norm_initial:
        continue
      if norm not in seen:
        seen.add(norm)
        found.append(norm)

  # Deduplicate generic <workdir>/output/<file> or <workdir>/<file> when a
  # specific <workdir>/<pkg>/output/<file> path is also present.
  norm_wd = posixpath.normpath(workdir)
  nested_out_basenames: set[str] = set()
  for p in found:
    if p.startswith(norm_wd + "/"):
      rel = p[len(norm_wd) + 1 :]
      parts = rel.split("/")
      if len(parts) >= 3 and parts[-2].lower() in ("output", "submission", "outputs"):
        nested_out_basenames.add(parts[-1].lower())

  if nested_out_basenames:
    filtered: list[str] = []
    for p in found:
      if p.startswith(norm_wd + "/"):
        rel = p[len(norm_wd) + 1 :]
        parts = rel.split("/")
        if (
            len(parts) == 2
            and parts[0].lower() in ("output", "submission", "outputs")
            and parts[1].lower() in nested_out_basenames
        ):
          continue
        if len(parts) == 1 and parts[0].lower() in nested_out_basenames:
          continue
      filtered.append(p)
    return filtered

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


_VERIFY_SCRIPT = r"""
import csv, io, json, os, re, sys, zipfile

paths = json.loads(sys.argv[1])
workdir = sys.argv[2]

EXCEL_ERRORS = ('#REF!', '#DIV/0!', '#VALUE!', '#NAME?', '#NUM!')
PLACEHOLDER_RE = re.compile(r'\b(?:TODO|TBD|FIXME|PLACEHOLDER)\b|\[INSERT\b', re.I)

def scan_xlsx_bytes(data):
    errs = []
    with zipfile.ZipFile(io.BytesIO(data), 'r') as xzf:
        bad = xzf.testzip()
        if bad is not None:
            return f'corrupt xlsx member: {bad}'
        names = set(xzf.namelist())
        if 'xl/workbook.xml' not in names:
            return 'missing xl/workbook.xml'
        for n in names:
            if n.startswith('xl/worksheets/') and n.endswith('.xml'):
                xml = xzf.read(n).decode('utf-8', errors='replace')
                for token in EXCEL_ERRORS:
                    if f'<v>{token}</v>' in xml or f'>{token}<' in xml:
                        errs.append(f'{n}:{token}')
                        break
    if errs:
        return f'Excel formula errors detected: {", ".join(errs[:5])}'
    return ''

def check_zip_members(zf):
    infos = [i for i in zf.infolist() if not i.is_dir()]
    if not infos:
        return 'zip archive contains 0 files', ''
    zero_files = [i.filename for i in infos if i.file_size == 0]
    if zero_files:
        return f'empty (0-byte) zip members: {", ".join(zero_files[:5])}', ''
    warnings = []
    for info in infos:
        ext = os.path.splitext(info.filename)[1].lower()
        raw = zf.read(info.filename)
        if ext == '.json':
            try:
                txt = raw.decode('utf-8')
                json.loads(txt, parse_constant=lambda c: (_ for _ in ()).throw(ValueError(f'non-finite JSON constant {c}')))
            except Exception as exc:
                return f'invalid JSON member {info.filename}: {exc}', ''
        elif ext == '.xlsx':
            err = scan_xlsx_bytes(raw)
            if err:
                return f'{info.filename}: {err}', ''
        elif ext == '.docx':
            with zipfile.ZipFile(io.BytesIO(raw), 'r') as dzf:
                if 'word/document.xml' not in set(dzf.namelist()):
                    return f'{info.filename}: missing word/document.xml', ''
        elif ext == '.pdf':
            if not raw[:8].startswith(b'%PDF-'):
                return f'{info.filename}: missing %PDF- header', ''
        elif ext == '.ifc':
            head = raw[:256].decode('utf-8', errors='replace')
            if 'ISO-10303-21' not in head:
                return f'{info.filename}: missing ISO-10303-21 header', ''
        if ext in ('.json', '.csv', '.md', '.txt') and len(raw) <= 524288:
            txt = raw.decode('utf-8', errors='replace')
            m = PLACEHOLDER_RE.search(txt)
            if m:
                warnings.append(f'{info.filename} contains placeholder {m.group(0)!r}')
    if warnings:
        return '; '.join(warnings[:3]), ''
    return '', f'valid .zip archive ({len(infos)} non-empty files verified)'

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
        if ext == '.zip':
            with zipfile.ZipFile(path, 'r') as zf:
                bad = zf.testzip()
                if bad is not None:
                    return {'path': path, 'exists': True, 'size_bytes': size, 'valid_format': False, 'detail': '', 'error': f'corrupt zip member: {bad}'}
                err, detail = check_zip_members(zf)
                if err:
                    return {'path': path, 'exists': True, 'size_bytes': size, 'valid_format': False, 'detail': '', 'error': err}
        elif ext == '.xlsx':
            with open(path, 'rb') as fh:
                err = scan_xlsx_bytes(fh.read())
            if err:
                return {'path': path, 'exists': True, 'size_bytes': size, 'valid_format': False, 'detail': '', 'error': err}
            with zipfile.ZipFile(path, 'r') as zf:
                detail = f'valid .xlsx workbook ({len(zf.namelist())} entries, 0 formula errors)'
        elif ext == '.docx':
            with zipfile.ZipFile(path, 'r') as zf:
                bad = zf.testzip()
                if bad is not None:
                    return {'path': path, 'exists': True, 'size_bytes': size, 'valid_format': False, 'detail': '', 'error': f'corrupt docx member: {bad}'}
                names = set(zf.namelist())
                if 'word/document.xml' not in names:
                    return {'path': path, 'exists': True, 'size_bytes': size, 'valid_format': False, 'detail': '', 'error': 'missing word/document.xml'}
                detail = f'valid .docx document ({len(names)} entries)'
        elif ext == '.pdf':
            with open(path, 'rb') as fh:
                head = fh.read(8)
            if not head.startswith(b'%PDF-'):
                return {'path': path, 'exists': True, 'size_bytes': size, 'valid_format': False, 'detail': '', 'error': 'missing %PDF- header'}
            detail = 'valid PDF header'
        elif ext == '.ifc':
            with open(path, 'r', encoding='utf-8', errors='replace') as fh:
                head = fh.read(512)
            if 'ISO-10303-21' not in head:
                return {'path': path, 'exists': True, 'size_bytes': size, 'valid_format': False, 'detail': '', 'error': 'missing ISO-10303-21 STEP header'}
            detail = 'valid IFC STEP header'
            try:
                import ifcopenshell
                model = ifcopenshell.open(path)
                detail = f'valid {model.schema} IFC ({len(list(model))} entities)'
            except ImportError:
                pass
        elif ext == '.json':
            with open(path, 'r', encoding='utf-8') as fh:
                txt = fh.read()
            json.loads(txt, parse_constant=lambda c: (_ for _ in ()).throw(ValueError(f'non-finite JSON constant {c}')))
            detail = 'valid JSON (finite values)'
        elif ext == '.py':
            with open(path, 'r', encoding='utf-8') as fh:
                src = fh.read()
            compile(src, path, 'exec')
            if 'NotImplementedError' in src:
                return {'path': path, 'exists': True, 'size_bytes': size, 'valid_format': False, 'detail': '', 'error': 'Python deliverable still contains NotImplementedError stub'}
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
checked_set = set(paths)
for sub in ('output', 'submission', 'outputs'):
    d = os.path.join(workdir, sub)
    if os.path.isdir(d):
        for r, _, fns in os.walk(d):
            for fn in sorted(fns):
                full = os.path.join(r, fn)
                if full not in checked_set:
                    discovered.append(full)
                    res = check_one(full)
                    if not res['valid_format'] or not paths:
                        items.append(res)
                    checked_set.add(full)

print(json.dumps({'items': items, 'discovered_outputs': discovered[:30]}))
""".strip()


async def verify_deliverables(
    session: Any,
    expected_paths: list[str],
    timeout_sec: int = 30,
) -> DeliverableReport:
  """Runs deterministic format & completeness verification inside the container."""
  # Always scan output/submission directories even when no literal filename was parsed.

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
