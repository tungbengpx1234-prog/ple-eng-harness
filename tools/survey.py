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

"""Deterministic workspace survey phase.

Runs one lightweight, bounded inventory command inside the task container before
the model's first turn so the model sees every input file, directory, size,
extension count, and available MCP tools without burning early turns or missing
files among dozens of inputs.
"""

from __future__ import annotations

import json
import shlex
from typing import Any

from .guards import clip_output

SURVEY_MAX_CHARS = 6_000
SURVEY_MAX_FILES = 150

_SURVEY_SCRIPT = """
import json, os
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

print(json.dumps({
    'workdir': root,
    'total_files': len(files),
    'extensions': dict(exts.most_common(15)),
    'files': files[:150],
    'truncated': len(files) > 150,
}))
""".strip()


async def run_workspace_survey(
    session: Any,
    mcp_names: list[str] | None = None,
    timeout_sec: int = 20,
) -> str:
  """Inventories the task container and returns a concise Markdown manifest."""
  cmd = f"python3 -c {shlex.quote(_SURVEY_SCRIPT)}"
  try:
    result = await session.exec(cmd, timeout_sec=timeout_sec)
  except Exception as exc:  # pylint: disable=broad-except
    return f"Workspace survey skipped (exec error: {exc})."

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
        return clip_output(
            f"### Workspace Inventory ({session.workdir})\n{out}",
            SURVEY_MAX_CHARS,
        )
    except Exception:  # pylint: disable=broad-except
      pass
    return f"Workspace survey unavailable (exit={exit_code})."

  try:
    data = json.loads(stdout.splitlines()[-1])
  except (ValueError, IndexError):
    return clip_output(
        f"### Workspace Inventory ({session.workdir})\n{stdout}",
        SURVEY_MAX_CHARS,
    )

  lines = [
      f"### Workspace Inventory ({data.get('workdir', session.workdir)})",
      f"- Total files discovered: {data.get('total_files', 0)}"
      + (" (list truncated to first 150)" if data.get("truncated") else ""),
  ]
  exts = data.get("extensions") or {}
  if exts:
    ext_str = ", ".join(f"{k}: {v}" for k, v in exts.items())
    lines.append(f"- File types: {ext_str}")
  if mcp_names:
    preview = ", ".join(mcp_names[:20])
    extra = f" (+{len(mcp_names) - 20} more)" if len(mcp_names) > 20 else ""
    lines.append(f"- MCP tools ({len(mcp_names)}): {preview}{extra}")
  lines.append("- Files:")
  for rel, size in data.get("files") or []:
    size_str = f"{size:,} B" if isinstance(size, int) and size >= 0 else "?"
    lines.append(f"  - {rel} ({size_str})")

  return clip_output("\n".join(lines), SURVEY_MAX_CHARS)
