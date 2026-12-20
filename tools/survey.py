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

"""Deterministic workspace, solver, and MCP survey phase.

Runs one lightweight, bounded inventory command inside the task container before
the model's first turn so the model immediately sees every input file, directory,
size, extension count, installed Python/CLI engineering solvers, output dirs,
and grouped MCP enterprise tools without burning early turns.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import posixpath
import shlex
from typing import Any

from .guards import clip_output

SURVEY_MAX_CHARS = 7_500
SURVEY_MAX_FILES = 150

_SURVEY_SCRIPT = """
import importlib.util, json, os, shutil
from collections import Counter

root = os.getcwd()
files = []
exts = Counter()
for dirpath, dirnames, filenames in os.walk(root):
    dirnames[:] = sorted(
        d for d in dirnames
        if not d.startswith('.') and d not in ('__pycache__', 'node_modules', '.git', '.venv')
    )
    rel_dir = os.path.relpath(dirpath, root)
    depth = 0 if rel_dir == '.' else rel_dir.count(os.sep) + 1
    if depth > 4:
        dirnames[:] = []
        continue
    for fn in sorted(filenames):
        if fn.startswith('.'):
            continue
        full = os.path.join(dirpath, fn)
        rel = os.path.relpath(full, root)
        try:
            size = os.path.getsize(full)
        except OSError:
            size = -1
        ext = os.path.splitext(fn)[1].lower() or '<noext>'
        exts[ext] += 1
        files.append((rel, size))

py_pkgs = [
    'numpy', 'scipy', 'pandas', 'openpyxl', 'docx', 'pypdf', 'pdfplumber',
    'fitz', 'ezdxf', 'ifcopenshell', 'trimesh', 'shapely', 'PIL', 'cv2',
    'sympy', 'pint', 'formulas', 'lxml', 'pptx', 'matplotlib',
]
installed_py = [p for p in py_pkgs if importlib.util.find_spec(p) is not None]

cli_tools = [
    'pdftotext', 'pdfimages', 'pdfinfo', 'soffice', 'libreoffice',
    'freecadcmd', 'fds', 'energyplus', 'gmsh', 'ccx', 'ngspice', 'sqlite3',
]
installed_cli = [c for c in cli_tools if shutil.which(c) is not None]

special_dirs = [
    d for d in ('/app/output', '/app/tools/.apps_data')
    if os.path.exists(d)
]

print(json.dumps({
    'workdir': root,
    'total_files': len(files),
    'extensions': dict(exts.most_common(15)),
    'files': files[:150],
    'truncated': len(files) > 150,
    'installed_py': installed_py,
    'installed_cli': installed_cli,
    'special_dirs': special_dirs,
}))
""".strip()

_MCP_GROUPS: list[tuple[str, tuple[str, ...]]] = [
    ("Communication & Schedule", ("mail", "calendar")),
    ("Project & Knowledge", ("openproject", "nextcloud", "wiki", "mysql")),
    ("Office & CAD", ("excel", "word", "powerpoint", "pdf", "freecad")),
    ("Execution & Files", ("code_execution", "stirrup", "filesystem")),
]


@dataclass
class SurveyResult:
  """Structured result of the turn-0 workspace & environment survey."""

  manifest: str
  initial_files: set[str] = field(default_factory=set)
  installed_py: list[str] = field(default_factory=list)
  installed_cli: list[str] = field(default_factory=list)


def _group_mcp_names(mcp_names: list[str]) -> list[str]:
  """Groups MCP server/tool names by enterprise role for concise prompting."""
  grouped: dict[str, list[str]] = {label: [] for label, _ in _MCP_GROUPS}
  other: list[str] = []
  for name in mcp_names:
    low = name.lower()
    placed = False
    for label, keywords in _MCP_GROUPS:
      if any(k in low for k in keywords):
        grouped[label].append(name)
        placed = True
        break
    if not placed:
      other.append(name)
  lines: list[str] = []
  for label, _ in _MCP_GROUPS:
    if grouped[label]:
      lines.append(f"  - {label}: {', '.join(grouped[label][:12])}")
  if other:
    lines.append(f"  - Other: {', '.join(other[:12])}")
  return lines


async def run_workspace_survey_detailed(
    session: Any,
    mcp_names: list[str] | None = None,
    timeout_sec: int = 20,
) -> SurveyResult:
  """Inventories the task container and returns manifest + initial file set."""
  cmd = f"python3 -c {shlex.quote(_SURVEY_SCRIPT)}"
  try:
    result = await session.exec(cmd, timeout_sec=timeout_sec)
  except Exception as exc:  # pylint: disable=broad-except
    return SurveyResult(manifest=f"Workspace survey skipped (exec error: {exc}).")

  def _extract(res: Any) -> tuple[int, str]:
    if isinstance(res, dict):
      ec = int(res.get("exit_code", 1))
      txt = str(res.get("output") if "output" in res else res.get("stdout", ""))
      return ec, txt.strip()
    return int(getattr(res, "exit_code", 1)), str(
        getattr(res, "output", None) or getattr(res, "stdout", "")
    ).strip()

  exit_code, stdout = _extract(result)
  if exit_code != 0 or not stdout:
    try:
      fallback = await session.exec(
          "find . -maxdepth 3 -not -path '*/.*' | sort | head -n 120",
          timeout_sec=10,
      )
      _, out = _extract(fallback)
      if out:
        return SurveyResult(
            manifest=clip_output(
                f"### Workspace Inventory ({session.workdir})\n{out}",
                SURVEY_MAX_CHARS,
            )
        )
    except Exception:  # pylint: disable=broad-except
      pass
    return SurveyResult(
        manifest=f"Workspace survey unavailable (exit={exit_code})."
    )

  try:
    data = json.loads(stdout.splitlines()[-1])
  except (ValueError, IndexError):
    return SurveyResult(
        manifest=clip_output(
            f"### Workspace Inventory ({session.workdir})\n{stdout}",
            SURVEY_MAX_CHARS,
        )
    )

  workdir = str(data.get("workdir") or session.workdir)
  raw_files = data.get("files") or []
  initial_files = {
      posixpath.normpath(posixpath.join(workdir, rel))
      for rel, _ in raw_files
      if rel
  }
  installed_py = list(data.get("installed_py") or [])
  installed_cli = list(data.get("installed_cli") or [])
  special_dirs = list(data.get("special_dirs") or [])

  lines = [
      f"### Workspace Inventory ({workdir})",
      f"- Total files discovered: {data.get('total_files', 0)}"
      + (" (list truncated to first 150)" if data.get("truncated") else ""),
  ]
  exts = data.get("extensions") or {}
  if exts:
    ext_str = ", ".join(f"{k}: {v}" for k, v in exts.items())
    lines.append(f"- File types: {ext_str}")
  if installed_py:
    lines.append(f"- Python engineering libs: {', '.join(installed_py)}")
  if installed_cli:
    lines.append(f"- CLI engineering tools: {', '.join(installed_cli)}")
  if special_dirs:
    lines.append(f"- Special output/app dirs present: {', '.join(special_dirs)}")

  if mcp_names:
    lines.append(f"- Available MCP tools/servers ({len(mcp_names)}):")
    lines.extend(_group_mcp_names(mcp_names))
    if any(
        k in " ".join(mcp_names).lower()
        for k in ("mail", "nextcloud", "openproject", "wiki")
    ):
      lines.append(
          "  -> Enterprise workflow tip: check mail, Nextcloud, OpenProject,"
          " and Wiki.js for late RFIs/revisions before finalizing deliverables,"
          " and commit required app actions plus a thorough final response."
      )

  lines.append("- Files (relative path, bytes):")
  for rel, size in raw_files[:SURVEY_MAX_FILES]:
    size_label = f"{size:,} B" if size >= 0 else "?"
    lines.append(f"  - {rel} ({size_label})")

  return SurveyResult(
      manifest=clip_output("\n".join(lines), SURVEY_MAX_CHARS),
      initial_files=initial_files,
      installed_py=installed_py,
      installed_cli=installed_cli,
  )


async def run_workspace_survey(
    session: Any,
    mcp_names: list[str] | None = None,
    timeout_sec: int = 20,
) -> str:
  """Inventories the task container and returns a concise Markdown manifest."""
  res = await run_workspace_survey_detailed(
      session, mcp_names=mcp_names, timeout_sec=timeout_sec
  )
  return res.manifest
