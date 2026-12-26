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
exists, is non-empty, opens cleanly in its declared format, has populated
worksheets and valid inner zip members, preserves input document fidelity when
editing existing templates/specs, and contains no Excel formula errors, stub
geometry, duplicate copy-pasted files, or unresolved placeholders.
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
# Bare "output" is intentionally excluded: phrases such as "network output
# schema" are input descriptions, not deliverable declarations.
_OUTPUT_CONTEXT_RE = re.compile(
    r"(?:output/|outputs/|deliverable|submission|save(?:d)?\s+(?:it\s+)?(?:to|as|at)"
    r"|write\s+(?:to|at)|create|produce|generate|submit|return|store\s+(?:at|in)"
    r"|final\s+file|named|called|at\s+path|file\s+path)",
    re.I,
)

# Matches explicit paths like /app/output/solution.py, output/report.docx,
# quoted/backticked filenames, and bare deliverable names such as
# Municipal_Witness_Test_Package.docx.
_PATH_TOKEN_RE = re.compile(
    r"(?:\x60([^\x60\n]+\.(?:" + DELIVERABLE_EXTS + r"))\x60"
    r'|\"([^\"\n]+\.(?:' + DELIVERABLE_EXTS + r'))\"'
    r"|'([^'\n]+\.(?:" + DELIVERABLE_EXTS + r"))'"
    r"|((?:/?[A-Za-z0-9._-]+/)*[A-Za-z0-9._-]+\.(?:"
    + DELIVERABLE_EXTS
    + r")))",
    re.I,
)

_OPTIONAL_HINT_RE = re.compile(
    r"\b(?:optional|absence of (?:the |this )?file is not a gate|"
    r"not a gate failure|may write)\b",
    re.I,
)

_INPUT_LINE_RE = re.compile(
    r"\b(?:inputs?|provided|authoritative|example|template|read the|"
    r"located in|see also)\b",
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
    for match in _PATH_TOKEN_RE.finditer(stripped):
      raw = next((g for g in match.groups() if g), "").strip()
      if not raw or "://" in raw or raw.startswith("http"):
        continue
      if any(ch in raw for ch in ("*", "?", "<", ">", "{", "}")) or " " in raw:
        continue
      base_lower = posixpath.basename(raw).lower()
      is_explicit_out_dir = _is_explicit_output_path(raw)
      window_start = max(0, match.start() - 120)
      window = stripped[window_start : match.end() + 80]
      has_output_ctx = bool(_OUTPUT_CONTEXT_RE.search(window))
      if not is_explicit_out_dir and base_lower in _NON_DELIVERABLE_BASENAMES:
        continue
      if "template" in raw.lower() or "/templates/" in raw.lower() or raw.lower().startswith("templates/"):
        continue
      nearby = window
      lines = instruction.splitlines()
      line_idx = next((i for i, ln in enumerate(lines) if ln.strip() == stripped), -1)
      if line_idx >= 0:
        nearby = "\n".join(lines[max(0, line_idx - 1) : line_idx + 3])
      if _OPTIONAL_HINT_RE.search(window) or _OPTIONAL_HINT_RE.search(nearby):
        continue
      if not is_explicit_out_dir and not has_output_ctx:
        continue
      if (
          not is_explicit_out_dir
          and _INPUT_LINE_RE.search(window)
          and not _OUTPUT_CONTEXT_RE.search(window)
      ):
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
    found = filtered

  # Files that the brief places inside submission.zip are checked after the
  # archive is reopened. Do not also require a loose copy beside the ZIP.
  if any(posixpath.basename(p).lower() == "submission.zip" for p in found):
    found = [
        p for p in found
        if posixpath.basename(p).lower() == "submission.zip"
        or _is_explicit_output_path(p)
    ]

  return found


def extract_package_member_names(instruction: str) -> list[str]:
  """Return required basenames that must appear inside a submission ZIP.

  submission.zip itself is excluded. Optional side files and obvious inputs
  are left out so a missing diagnostic log does not fail the package.
  """
  if not instruction:
    return []
  names: list[str] = []
  seen: set[str] = set()
  for raw in extract_deliverable_paths(instruction, workdir="/"):
    base = posixpath.basename(raw)
    low = base.lower()
    if low in ("submission.zip",) or low in _NON_DELIVERABLE_BASENAMES:
      continue
    if low not in seen:
      seen.add(low)
      names.append(base)
  # Bare "named Foo.docx" declarations that the path extractor may still miss
  # when the sentence has no directory prefix.
  for match in re.finditer(
      r"\bnamed\s+([A-Za-z0-9._-]+\.(?:" + DELIVERABLE_EXTS + r"))\b",
      instruction,
      re.I,
  ):
    base = match.group(1)
    low = base.lower()
    if low not in seen and low not in _NON_DELIVERABLE_BASENAMES:
      seen.add(low)
      names.append(base)

  # When the graded artifact is a ZIP, collect the package file list from the
  # deliverable section even if those names are not written as output/ paths.
  if re.search(r"submission\.zip", instruction, re.I):
    in_deliver = False
    for line in instruction.splitlines():
      low_line = line.lower()
      if re.search(r"what (?:you must |to )?deliver|deliverable format|must deliver", low_line):
        in_deliver = True
      elif in_deliver and line.startswith("## "):
        in_deliver = False
      if not in_deliver and "submission.zip" not in low_line and "containing" not in low_line:
        continue
      if _OPTIONAL_HINT_RE.search(line):
        continue
      for match in _PATH_TOKEN_RE.finditer(line):
        raw = next((g for g in match.groups() if g), "").strip()
        base = posixpath.basename(raw)
        low = base.lower()
        if (
            not base
            or low == "submission.zip"
            or low in _NON_DELIVERABLE_BASENAMES
            or "template" in raw.lower()
        ):
          continue
        if low not in seen:
          seen.add(low)
          names.append(base)
  return names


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
    # Fail closed: an unchecked or empty report is not a pass when the
    # contract named deliverables, and every expected path must have a
    # matching successful item.
    if not self.checked:
      return False
    if self.expected:
      by_path = {i.path: i for i in self.items}
      for path in self.expected:
        item = by_path.get(path)
        if item is None or not item.exists or not item.valid_format:
          return False
    if not self.items:
      return not self.expected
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
import csv, hashlib, io, json, math, os, re, sys, zipfile
import xml.etree.ElementTree as ET

paths = json.loads(sys.argv[1])
workdir = sys.argv[2]
required_members = json.loads(sys.argv[3]) if len(sys.argv) > 3 else []
instruction = sys.argv[4] if len(sys.argv) > 4 else ''

EXCEL_ERRORS = ('#REF!', '#DIV/0!', '#VALUE!', '#NAME?', '#NUM!', '#N/A', '#NULL!')
PLACEHOLDER_RE = re.compile(
    r'\b(?:TODO|TBD|FIXME|PLACEHOLDER|to be determined|to be decided)\b|\[INSERT\b',
    re.I,
)
SPATIAL_STUB_TYPES = {
    'IFCPROJECT', 'IFCSITE', 'IFCBUILDING', 'IFCBUILDINGSTOREY',
    'IFCRELAGGREGATES', 'IFCRELCONTAINEDINSPATIALSTRUCTURE',
    'IFCGEOMETRICREPRESENTATIONCONTEXT', 'IFCGEOMETRICREPRESENTATIONSUBCONTEXT',
    'IFCAXIS2PLACEMENT3D', 'IFCCARTESIANPOINT', 'IFCDIRECTION',
    'IFCUNITASSIGNMENT', 'IFCSIUNIT', 'IFCDIMENSIONALEXPONENTS',
    'IFCMEASUREWITHUNIT', 'IFCCONVERSIONBASEDUNIT', 'IFCOWNERHISTORY',
    'IFCPERSON', 'IFCORGANIZATION', 'IFCPERSONANDORGANIZATION',
    'IFCAPPLICATION', 'IFCLOCALPLACEMENT',
}

def _extract_docx_text_len(raw):
    try:
        with zipfile.ZipFile(io.BytesIO(raw), 'r') as dzf:
            if 'word/document.xml' not in set(dzf.namelist()):
                return -1, 'missing word/document.xml'
            bad = dzf.testzip()
            if bad is not None:
                return -1, f'corrupt docx member: {bad}'
            xml_txt = dzf.read('word/document.xml').decode('utf-8', errors='replace')
            full = re.sub(r'<[^>]+>', ' ', xml_txt)
            full = re.sub(r'\s+', ' ', full).strip()
            m = PLACEHOLDER_RE.search(full)
            if m:
                return -1, f'docx contains unresolved placeholder {m.group(0)!r}'
            if len(full) < 8:
                return -1, 'docx has no substantive text'
            return len(full), ''
    except Exception as exc:
        return -1, f'invalid docx: {exc}'

def _build_input_docx_index(root_dir):
    idx = {}
    if not root_dir or not os.path.isdir(root_dir):
        return idx
    skip_dirs = {'output', 'outputs', 'submission', '.git', '__pycache__', '.venv', 'node_modules'}
    for r, dirs, files in os.walk(root_dir):
        dirs[:] = [d for d in dirs if d.lower() not in skip_dirs]
        for fn in files:
            if fn.lower().endswith('.docx'):
                fp = os.path.join(r, fn)
                try:
                    if os.path.getsize(fp) > 20 * 1024 * 1024:
                        continue
                    with open(fp, 'rb') as fh:
                        tlen, err = _extract_docx_text_len(fh.read())
                    if err == '' and tlen >= 5000:
                        key = fn.lower()
                        if tlen > idx.get(key, 0):
                            idx[key] = tlen
                except Exception:
                    pass
    return idx

INPUT_DOCX_LEN = _build_input_docx_index(workdir)

def check_docx_bytes(raw, name):
    tlen, err = _extract_docx_text_len(raw)
    if err:
        return err, ''
    base = os.path.basename(name).lower()
    in_len = INPUT_DOCX_LEN.get(base, 0)
    if in_len >= 5000 and tlen < int(in_len * 0.20):
        pct = 100.0 * tlen / max(1, in_len)
        return (
            f'output docx {os.path.basename(name)} has only {tlen} chars ({pct:.1f}% of input '
            f'template {in_len} chars); edit the original document in place instead of replacing '
            f'it with a short summary'
        ), ''
    return '', f'valid .docx ({tlen} chars)'

def _is_dummy_data_row(vals):
    meaningful = []
    for raw in vals:
        s = str(raw).strip()
        if s == '' or s.upper() in ('N', 'NA', 'N/A', 'NONE', 'NULL'):
            continue
        try:
            if float(s) == 0.0:
                continue
        except ValueError:
            pass
        meaningful.append(s)
    return len(meaningful) == 0

def scan_xlsx_bytes(data, label='workbook'):
    errs = []
    empty_sheets = []
    header_only_sheets = []
    placeholders = []
    total_data_rows = 0
    total_formulas = 0
    sheet_count = 0
    with zipfile.ZipFile(io.BytesIO(data), 'r') as xzf:
        bad = xzf.testzip()
        if bad is not None:
            return f'corrupt xlsx member: {bad}', ''
        names = set(xzf.namelist())
        if 'xl/workbook.xml' not in names:
            return 'missing xl/workbook.xml', ''

        # Load shared strings if present
        shared_strings = []
        if 'xl/sharedStrings.xml' in names:
            try:
                ss_root = ET.fromstring(xzf.read('xl/sharedStrings.xml'))
                for si in ss_root.iter():
                    if si.tag.endswith('}si') or si.tag == 'si':
                        parts = [t.text or '' for t in si.iter() if t.tag.endswith('}t') or t.tag == 't']
                        shared_strings.append(''.join(parts))
            except Exception:
                pass

        # Map worksheet path -> friendly sheet name
        sheet_map = {}
        try:
            wb_root = ET.fromstring(xzf.read('xl/workbook.xml'))
            rel_map = {}
            if 'xl/_rels/workbook.xml.rels' in names:
                rel_root = ET.fromstring(xzf.read('xl/_rels/workbook.xml.rels'))
                for rel in rel_root.iter():
                    if rel.tag.endswith('}Relationship') or rel.tag == 'Relationship':
                        rid = rel.attrib.get('Id', '')
                        tgt = rel.attrib.get('Target', '').lstrip('/')
                        if rid and tgt:
                            rel_map[rid] = tgt if tgt.startswith('xl/') else f'xl/{tgt}'
            for sh in wb_root.iter():
                if sh.tag.endswith('}sheet') or sh.tag == 'sheet':
                    sname = sh.attrib.get('name', '')
                    rid = next((v for k, v in sh.attrib.items() if k.endswith('}id') or k == 'r:id'), '')
                    if rid and rid in rel_map:
                        sheet_map[rel_map[rid]] = sname
        except Exception:
            pass

        sheet_files = sorted(n for n in names if n.startswith('xl/worksheets/') and n.endswith('.xml'))
        sheet_count = len(sheet_files)
        has_content_types = '[Content_Types].xml' in names

        for n in sheet_files:
            sname = sheet_map.get(n, os.path.basename(n))
            raw_xml = xzf.read(n)
            xml_str = raw_xml.decode('utf-8', errors='replace')
            for token in EXCEL_ERRORS:
                if f'<v>{token}</v>' in xml_str or f'>{token}<' in xml_str:
                    errs.append(f'{sname}:{token}')
                    break
            if not has_content_types:
                continue
            try:
                sroot = ET.fromstring(raw_xml)
                non_empty_rows = 0
                max_row_text = 0
                collected_rows = []
                for row_el in sroot.iter():
                    if not (row_el.tag.endswith('}row') or row_el.tag == 'row'):
                        continue
                    row_vals = []
                    for c_el in row_el:
                        if not (c_el.tag.endswith('}c') or c_el.tag == 'c'):
                            continue
                        ctype = c_el.attrib.get('t', '')
                        val_txt = ''
                        for child in c_el:
                            ctag = child.tag.split('}')[-1]
                            if ctag == 'f':
                                total_formulas += 1
                                if child.text:
                                    val_txt = '=' + child.text
                            elif ctag == 'v' and child.text is not None:
                                if ctype == 's':
                                    try:
                                        val_txt = shared_strings[int(child.text)]
                                    except Exception:
                                        val_txt = child.text
                                else:
                                    val_txt = child.text
                            elif ctag == 'is':
                                parts = [t.text or '' for t in child.iter() if t.tag.split('}')[-1] == 't']
                                val_txt = ''.join(parts)
                        if val_txt.strip() != '':
                            row_vals.append(val_txt.strip())
                            if val_txt.strip() in EXCEL_ERRORS:
                                errs.append(f'{sname}:{val_txt.strip()}')
                            m = PLACEHOLDER_RE.search(val_txt)
                            if m and len(placeholders) < 3:
                                placeholders.append(f'{sname}:{m.group(0)!r}')
                    if row_vals:
                        non_empty_rows += 1
                        collected_rows.append(row_vals)
                        rlen = len(' '.join(row_vals))
                        if rlen > max_row_text:
                            max_row_text = rlen
                if non_empty_rows == 0:
                    empty_sheets.append(sname)
                elif non_empty_rows == 1 and max_row_text < 120:
                    header_only_sheets.append(sname)
                elif collected_rows and all(_is_dummy_data_row(r) for r in collected_rows[1:]):
                    header_only_sheets.append(sname + ' (dummy data rows only)')
                else:
                    total_data_rows += max(0, non_empty_rows - 1)
            except Exception as exc:
                return f'failed to parse worksheet {sname}: {exc}', ''

    if errs:
        return f'Excel formula errors detected: {", ".join(sorted(set(errs))[:5])}', ''
    if empty_sheets:
        return f'empty worksheet(s) with 0 cells: {", ".join(empty_sheets[:6])}', ''
    if header_only_sheets:
        return f'header-only worksheet(s) with 0 data rows: {", ".join(header_only_sheets[:6])}', ''
    if placeholders:
        return f'unresolved placeholder(s) in workbook: {", ".join(placeholders)}', ''
    return '', f'valid .xlsx ({sheet_count} sheets, {total_data_rows} data rows, {total_formulas} formulas)'

def check_dxf_bytes(raw, label='drawing.dxf'):
    if len(raw) < 100:
        return f'{label}: stub/corrupt DXF ({len(raw)} B)', ''
    txt = raw.decode('utf-8', errors='replace')
    if 'SECTION' not in txt or 'EOF' not in txt:
        return f'{label}: missing DXF SECTION/EOF markers', ''
    return '', f'valid .dxf ({len(raw)} B)'

def check_pdf_bytes(raw, label='document.pdf'):
    if not raw[:8].startswith(b'%PDF-'):
        return f'{label}: missing %PDF- header', ''
    if len(raw) < 700 or b'%%EOF' not in raw[-1024:]:
        return f'{label}: stub or truncated PDF ({len(raw)} B)', ''
    try:
        import fitz
        doc = fitz.open(stream=raw, filetype='pdf')
        pages = doc.page_count
        if pages < 1:
            doc.close()
            return f'{label}: PDF has 0 pages', ''
        _ = doc[0].get_text('text')
        doc.close()
        return '', f'valid .pdf ({len(raw)} B, {pages} pages)'
    except ImportError:
        try:
            from pypdf import PdfReader
            reader = PdfReader(io.BytesIO(raw))
            pages = len(reader.pages)
            if pages < 1:
                return f'{label}: PDF has 0 pages', ''
            return '', f'valid .pdf ({len(raw)} B, {pages} pages)'
        except ImportError:
            return '', f'valid .pdf ({len(raw)} B)'
        except Exception as exc:
            return f'{label}: corrupt PDF structure ({exc})', ''
    except Exception as exc:
        return f'{label}: corrupt PDF structure ({exc})', ''

def _split_step_args(argstr):
    args = []
    buf = []
    depth = 0
    in_str = False
    i = 0
    while i < len(argstr):
        ch = argstr[i]
        if in_str:
            buf.append(ch)
            if ch == "'":
                if i + 1 < len(argstr) and argstr[i + 1] == "'":
                    buf.append("'")
                    i += 2
                    continue
                in_str = False
            i += 1
            continue
        if ch == "'":
            in_str = True
            buf.append(ch)
        elif ch == '(':
            depth += 1
            buf.append(ch)
        elif ch == ')':
            depth -= 1
            buf.append(ch)
        elif ch == ',' and depth == 0:
            args.append(''.join(buf).strip())
            buf = []
        else:
            buf.append(ch)
        i += 1
    if buf or argstr.endswith(','):
        args.append(''.join(buf).strip())
    return args

def check_ifc_step_text(txt, label='model.ifc'):
    if 'ISO-10303-21' not in txt[:512]:
        return f'{label}: missing ISO-10303-21 STEP header', ''
    if 'DATA;' not in txt:
        return f'{label}: IFC is unreadable (missing DATA section)', ''
    if 'END-ISO-10303-21' not in txt:
        return f'{label}: IFC is unreadable (missing END-ISO-10303-21)', ''
    if re.search(r'##\d+\s*=', txt):
        return f'{label}: IFC is unreadable (nested ## entity declaration)', ''
    defined = set(int(n) for n in re.findall(r'(?m)^#(\d+)\s*=', txt))
    if not defined:
        return f'{label}: IFC is unreadable (no STEP entities)', ''
    refs = set(int(n) for n in re.findall(r'#(\d+)', txt))
    missing = sorted(refs - defined)
    if missing:
        shown = ', '.join(f'#{n}' for n in missing[:8])
        return f'{label}: IFC is unreadable ({len(missing)} undefined reference(s): {shown})', ''
    types = {}
    placements = []
    content_products = 0
    for m in re.finditer(r'(?m)^#(\d+)\s*=\s*([A-Z0-9_]+)\s*\((.*)\)\s*;\s*$', txt):
        eid = int(m.group(1))
        typ = m.group(2).upper()
        types[eid] = typ
        args = _split_step_args(m.group(3))
        if typ == 'IFCAXIS2PLACEMENT3D' and len(args) >= 3:
            placements.append((eid, args[1], args[2]))
        if typ not in SPATIAL_STUB_TYPES and (
            typ.startswith('IFC') and not typ.startswith('IFCREL')
        ):
            # Count authored products/elements, not the empty spatial scaffold.
            if typ not in ('IFCPROPERTYSET', 'IFCPROPERTYSINGLEVALUE', 'IFCPROPERTYLISTVALUE'):
                content_products += 1
    for eid, axis, ref in placements:
        for role, raw in (('Axis', axis), ('RefDirection', ref)):
            if raw in ('$', '*', ''):
                continue
            rm = re.fullmatch(r'#(\d+)', raw)
            if not rm:
                continue
            rid = int(rm.group(1))
            rtyp = types.get(rid, '')
            if rtyp and rtyp != 'IFCDIRECTION':
                return (
                    f'{label}: IFC is unreadable (IfcAxis2Placement3D #{eid} {role} '
                    f'references {rtyp} #{rid}, expected IfcDirection)'
                ), ''
    if content_products == 0:
        return f'{label}: IFC model is an empty spatial stub with no authored elements', ''
    return '', f'readable IFC STEP ({len(defined)} entities, {content_products} authored objects)'

def check_ifc_path(path):
    with open(path, 'r', encoding='utf-8', errors='replace') as fh:
        txt = fh.read()
    err, detail = check_ifc_step_text(txt, os.path.basename(path))
    if err:
        return err, ''
    try:
        import ifcopenshell
        model = ifcopenshell.open(path)
        elems = list(model.by_type('IfcElement'))
        buildings = list(model.by_type('IfcBuilding'))
        represented = 0
        for obj in elems + buildings:
            if getattr(obj, 'Representation', None) is not None:
                represented += 1
        if represented == 0 and len(elems) == 0:
            return 'IFC model contains no represented elements or buildings (empty spatial stub)', ''
        pts = model.by_type('IfcCartesianPoint')
        for pt in pts[:5000]:
            coords = getattr(pt, 'Coordinates', ()) or ()
            for c in coords:
                if not isinstance(c, (int, float)) or not math.isfinite(c) or abs(c) > 1e9:
                    return f'IFC contains invalid/extreme coordinate {c!r}', ''
        bad_place = []
        for pl in model.by_type('IfcAxis2Placement3D'):
            axis = getattr(pl, 'Axis', None)
            ref = getattr(pl, 'RefDirection', None)
            if axis is not None and not axis.is_a('IfcDirection'):
                bad_place.append(f'#{pl.id()} Axis is {axis.is_a()}')
            if ref is not None and not ref.is_a('IfcDirection'):
                bad_place.append(f'#{pl.id()} RefDirection is {ref.is_a()}')
            if len(bad_place) >= 3:
                break
        if bad_place:
            return 'IFC placement schema error: ' + '; '.join(bad_place), ''
        bad_reps = []
        rep_elems = []
        for el in elems[:200]:
            rep = getattr(el, 'Representation', None)
            if rep is not None:
                if not rep.is_a('IfcProductRepresentation'):
                    bad_reps.append(f'{el.is_a()}#{el.id()} has {rep.is_a()} instead of IfcProductRepresentation')
                else:
                    rep_elems.append(el)
        if bad_reps:
            return f'IFC invalid Representation type: {"; ".join(bad_reps[:3])}', ''
        if rep_elems:
            try:
                import ifcopenshell.geom
                settings = ifcopenshell.geom.settings()
                ok_shapes = 0
                geom_errs = []
                for el in rep_elems[:5]:
                    try:
                        _ = ifcopenshell.geom.create_shape(settings, el)
                        ok_shapes += 1
                    except Exception as gexc:
                        geom_errs.append(f'{el.is_a()}#{el.id()}: {gexc}')
                if ok_shapes == 0 and geom_errs:
                    return f'IFC geometry failed to tessellate: {geom_errs[0]}', ''
            except ImportError:
                pass
        return '', f'valid {model.schema} IFC ({len(list(model))} entities, {len(elems)} IfcElement)'
    except ImportError:
        # Parser missing: keep the STEP readability result. Do not upgrade a
        # header-only file to a valid product; check_ifc_step_text already ran.
        return '', detail + '; ifcopenshell unavailable, STEP readability only'
    except Exception as exc:
        return f'ifcopenshell failed to parse IFC: {exc}', ''

def check_zip_members(zf):
    infos = [i for i in zf.infolist() if not i.is_dir()]
    if not infos:
        return 'zip archive contains 0 files', ''
    zero_files = [i.filename for i in infos if i.file_size == 0]
    if zero_files:
        return f'empty (0-byte) zip members: {", ".join(zero_files[:5])}', ''

    # Detect duplicate nested paths (e.g. foo.xlsx and pkg/output/foo.xlsx)
    norm_names = [i.filename.lstrip('./') for i in infos]
    norm_set = set(norm_names)
    for n in norm_names:
        for other in norm_set:
            if other != n and other.endswith('/' + n):
                return f'duplicate nested zip paths: {n!r} and {other!r}', ''

    present = {os.path.basename(i.filename).lower() for i in infos}
    missing_members = [
        name for name in required_members
        if os.path.basename(name).lower() not in present
    ]
    if missing_members:
        return 'zip is missing required file(s): ' + ', '.join(missing_members[:8]), ''

    errors = []
    seen_hashes = {}
    xlsx_summaries = []
    for info in infos:
        ext = os.path.splitext(info.filename)[1].lower()
        raw = zf.read(info.filename)
        if ext in ('.xlsx', '.dxf', '.ifc', '.pdf', '.docx', '.md', '.csv', '.json') and len(raw) >= 64:
            h = hashlib.sha256(raw).hexdigest()
            prev = seen_hashes.get((ext, h))
            if prev is not None and os.path.basename(prev).lower() != os.path.basename(info.filename).lower():
                errors.append(
                    f'identical duplicate {ext} files in zip ({prev} == {info.filename}); '
                    f'each deliverable must be computed for its own system/case'
                )
            else:
                seen_hashes[(ext, h)] = info.filename

        if ext == '.json':
            try:
                txt = raw.decode('utf-8')
                json.loads(txt, parse_constant=lambda c: (_ for _ in ()).throw(ValueError(f'non-finite JSON constant {c}')))
            except Exception as exc:
                errors.append(f'invalid JSON member {info.filename}: {exc}')
                continue
        elif ext == '.xlsx':
            err, xdet = scan_xlsx_bytes(raw, info.filename)
            if err:
                errors.append(f'{info.filename}: {err}')
                continue
            xlsx_summaries.append(f'{os.path.basename(info.filename)}[{xdet}]')
        elif ext == '.docx':
            err, _ = check_docx_bytes(raw, info.filename)
            if err:
                errors.append(f'{info.filename}: {err}')
                continue
        elif ext == '.pdf':
            err, _ = check_pdf_bytes(raw, info.filename)
            if err:
                errors.append(err)
                continue
        elif ext == '.dxf':
            err, _ = check_dxf_bytes(raw, info.filename)
            if err:
                errors.append(err)
                continue
        elif ext == '.csv':
            rows = [r for r in csv.reader(io.StringIO(raw.decode('utf-8', errors='replace'))) if any(c.strip() for c in r)]
            if len(rows) < 2:
                errors.append(f'{info.filename}: CSV has fewer than 2 non-empty rows (header-only or empty)')
                continue
        elif ext == '.ifc':
            tmp = os.path.join('/tmp', 'ple_zip_' + hashlib.sha256(info.filename.encode()).hexdigest()[:12] + '.ifc')
            try:
                with open(tmp, 'wb') as fh:
                    fh.write(raw)
                err, _ = check_ifc_path(tmp)
            finally:
                try:
                    os.remove(tmp)
                except OSError:
                    pass
            if err:
                errors.append(f'{info.filename}: {err}')
                continue
        if ext in ('.json', '.csv', '.md', '.txt') and len(raw) <= 524288:
            txt = raw.decode('utf-8', errors='replace')
            m = PLACEHOLDER_RE.search(txt)
            if m:
                errors.append(f'{info.filename} contains unresolved placeholder {m.group(0)!r}')
    if errors:
        return '; '.join(errors[:6]), ''
    extra = f'; {", ".join(xlsx_summaries[:4])}' if xlsx_summaries else ''
    return '', f'valid .zip archive ({len(infos)} non-empty files verified{extra})'

def _run_ifc_script(path):
    import subprocess, tempfile
    out_dir = tempfile.mkdtemp(prefix='ple_ifc_')
    out_ifc = os.path.join(out_dir, 'model.ifc')
    try:
        proc = subprocess.run(
            [sys.executable, path, out_ifc],
            cwd=os.path.dirname(path) or '.',
            capture_output=True,
            text=True,
            timeout=60,
        )
    except Exception as exc:
        return f'IFC script failed to run: {exc}', ''
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or '').strip().splitlines()
        tail = err[-1] if err else f'exit {proc.returncode}'
        return f'IFC script exited {proc.returncode}: {tail}', ''
    produced = out_ifc if os.path.exists(out_ifc) else ''
    if not produced:
        # Some scripts ignore argv and write a default relative path.
        for cand in (
            os.path.join(os.path.dirname(path), 'model.ifc'),
            os.path.join(os.path.dirname(path), 'output', 'model.ifc'),
            os.path.join(workdir, 'output', 'model.ifc'),
        ):
            if os.path.exists(cand):
                produced = cand
                break
    if not produced:
        return 'IFC script ran but wrote no model.ifc', ''
    err, detail = check_ifc_path(produced)
    if err:
        return f'IFC script output failed check: {err}', ''
    return '', detail

_ALIAS_SKIP_DIRS = {
    '.git', '__pycache__', '.venv', 'node_modules',
    'input', 'inputs', 'template', 'templates', '.apps_data',
}

def _is_alias_root(path):
    parts = [p.lower() for p in os.path.normpath(path).split(os.sep) if p]
    if any(p in _ALIAS_SKIP_DIRS for p in parts):
        return False
    return any(p in ('output', 'outputs', 'submission') for p in parts)

def _norm_actual(path):
    try:
        return os.path.abspath(path)
    except Exception:
        return path

def _find_by_basename(basename, claimed):
    # Alias search is limited to output/submission trees. An input or
    # template with the same basename must not satisfy a missing output.
    # A file already claimed by another expected path cannot be reused.
    if not workdir or not os.path.isdir(workdir):
        return ''
    want = basename.lower()
    matches = []
    for sub in ('output', 'outputs', 'submission'):
        base = os.path.join(workdir, sub)
        if not os.path.isdir(base):
            continue
        for root, dirs, files in os.walk(base):
            dirs[:] = [d for d in dirs if d.lower() not in _ALIAS_SKIP_DIRS and not d.startswith('.')]
            if not _is_alias_root(root):
                continue
            for fn in files:
                if fn.lower() == want:
                    full = _norm_actual(os.path.join(root, fn))
                    if full not in claimed:
                        matches.append(full)
    if len(matches) == 1:
        return matches[0]
    return ''

CLAIMED_ACTUALS = set()
EXPECTED_BASENAME_COUNTS = {}
for _expected in paths:
    _bn = os.path.basename(_expected).lower()
    EXPECTED_BASENAME_COUNTS[_bn] = EXPECTED_BASENAME_COUNTS.get(_bn, 0) + 1
    if os.path.isfile(_expected):
        CLAIMED_ACTUALS.add(_norm_actual(_expected))

def check_one(path):
    requested = path
    if not os.path.exists(path):
        # Multiple required products with the same basename must each exist
        # at their own path. One leftover file cannot stand in for both.
        found = ''
        if EXPECTED_BASENAME_COUNTS.get(os.path.basename(path).lower(), 0) <= 1:
            found = _find_by_basename(os.path.basename(path), CLAIMED_ACTUALS)
        if found:
            path = found
            CLAIMED_ACTUALS.add(_norm_actual(found))
        else:
            return {'path': requested, 'exists': False, 'size_bytes': 0, 'valid_format': False, 'detail': '', 'error': 'file does not exist'}
    else:
        CLAIMED_ACTUALS.add(_norm_actual(path))
    if os.path.isdir(path):
        return {'path': requested, 'exists': True, 'size_bytes': 0, 'valid_format': False, 'detail': '', 'error': 'path is a directory, expected file'}
    size = os.path.getsize(path)
    if size <= 0:
        return {'path': requested, 'exists': True, 'size_bytes': 0, 'valid_format': False, 'detail': '', 'error': 'file is empty (0 bytes)'}

    ext = os.path.splitext(path)[1].lower()
    try:
        if ext == '.zip':
            with zipfile.ZipFile(path, 'r') as zf:
                bad = zf.testzip()
                if bad is not None:
                    return {'path': requested, 'exists': True, 'size_bytes': size, 'valid_format': False, 'detail': '', 'error': f'corrupt zip member: {bad}'}
                err, detail = check_zip_members(zf)
                if err:
                    return {'path': requested, 'exists': True, 'size_bytes': size, 'valid_format': False, 'detail': '', 'error': err}
        elif ext == '.xlsx':
            with open(path, 'rb') as fh:
                err, detail = scan_xlsx_bytes(fh.read(), os.path.basename(path))
            if err:
                return {'path': requested, 'exists': True, 'size_bytes': size, 'valid_format': False, 'detail': '', 'error': err}
        elif ext == '.docx':
            with open(path, 'rb') as fh:
                err, detail = check_docx_bytes(fh.read(), path)
            if err:
                return {'path': requested, 'exists': True, 'size_bytes': size, 'valid_format': False, 'detail': '', 'error': err}
        elif ext == '.pdf':
            with open(path, 'rb') as fh:
                err, detail = check_pdf_bytes(fh.read(), os.path.basename(path))
            if err:
                return {'path': requested, 'exists': True, 'size_bytes': size, 'valid_format': False, 'detail': '', 'error': err}
        elif ext == '.dxf':
            with open(path, 'rb') as fh:
                err, detail = check_dxf_bytes(fh.read(), os.path.basename(path))
            if err:
                return {'path': requested, 'exists': True, 'size_bytes': size, 'valid_format': False, 'detail': '', 'error': err}
        elif ext == '.ifc':
            err, detail = check_ifc_path(path)
            if err:
                return {'path': requested, 'exists': True, 'size_bytes': size, 'valid_format': False, 'detail': '', 'error': err}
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
                return {'path': requested, 'exists': True, 'size_bytes': size, 'valid_format': False, 'detail': '', 'error': 'Python deliverable still contains NotImplementedError stub'}
            detail = f'valid Python syntax ({len(src.splitlines())} lines)'
            if 'ifcopenshell' in src or '.ifc' in src.lower() or 'ifc' in instruction.lower():
                err, py_detail = _run_ifc_script(path)
                if err:
                    return {'path': requested, 'exists': True, 'size_bytes': size, 'valid_format': False, 'detail': '', 'error': err}
                detail = detail + '; ' + py_detail
        elif ext in ('.md', '.txt'):
            with open(path, 'r', encoding='utf-8', errors='replace') as fh:
                txt = fh.read()
            m = PLACEHOLDER_RE.search(txt)
            if m:
                return {'path': requested, 'exists': True, 'size_bytes': size, 'valid_format': False, 'detail': '', 'error': f'document contains unresolved placeholder {m.group(0)!r}'}
            if len(txt.strip()) < 40:
                return {'path': requested, 'exists': True, 'size_bytes': size, 'valid_format': False, 'detail': '', 'error': 'document has no substantive text'}
            detail = f'non-empty text ({len(txt)} chars)'
        elif ext == '.csv':
            with open(path, 'r', encoding='utf-8', errors='replace', newline='') as fh:
                rows = [r for r in csv.reader(fh) if any(c.strip() for c in r)]
            if len(rows) < 2:
                return {'path': requested, 'exists': True, 'size_bytes': size, 'valid_format': False, 'detail': '', 'error': 'CSV has fewer than 2 non-empty rows (header-only or empty)'}
            detail = f'valid CSV ({len(rows)} rows)'
        else:
            detail = f'non-empty file ({size} B)'
        return {'path': requested, 'exists': True, 'size_bytes': size, 'valid_format': True, 'detail': detail, 'error': ''}
    except Exception as exc:
        return {'path': requested, 'exists': True, 'size_bytes': size, 'valid_format': False, 'detail': '', 'error': str(exc)}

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

print('DELIVERABLE_REPORT:' + json.dumps({'items': items, 'discovered_outputs': discovered[:30]}))
""".strip()


async def verify_deliverables(
    session: Any,
    expected_paths: list[str],
    timeout_sec: int = 90,
    instruction: str = "",
    required_members: list[str] | None = None,
) -> DeliverableReport:
  """Runs deterministic format & completeness verification inside the container.

  ZIP archives are reopened after they are closed. The checker inspects member
  bytes, not the worker's final summary.
  """
  members = list(required_members) if required_members is not None else (
      extract_package_member_names(instruction) if instruction else []
  )
  instr = instruction or getattr(session, "instruction", "") or ""
  if not members and instr:
    members = extract_package_member_names(instr)
  cmd = (
      f"python3 -c {shlex.quote(_VERIFY_SCRIPT)}"
      f" {shlex.quote(json.dumps(expected_paths))}"
      f" {shlex.quote(session.workdir)}"
      f" {shlex.quote(json.dumps(members))}"
      f" {shlex.quote(instr)}"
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

  stdout, stderr, exit_code = _split_exec_streams(result)
  if exit_code != 0 or not (stdout or stderr):
    return _unchecked_report(expected_paths, f"validator returned exit={exit_code}")

  payload = _parse_validator_payload(stdout, stderr)
  if payload is None:
    return _unchecked_report(expected_paths, "validator output was not a deliverable report")

  raw_items = payload.get("items")
  if not isinstance(raw_items, list):
    return _unchecked_report(expected_paths, "validator report missing items list")

  items: list[DeliverableCheckItem] = []
  for row in raw_items:
    if not isinstance(row, dict) or "path" not in row:
      return _unchecked_report(expected_paths, "validator report item missing path")
    if type(row.get("exists")) is not bool or type(row.get("valid_format")) is not bool:
      return _unchecked_report(
          expected_paths,
          "validator report exists/valid_format must be JSON booleans",
      )
    size_raw = row.get("size_bytes", 0)
    if type(size_raw) is not int:
      return _unchecked_report(expected_paths, "validator report size_bytes must be an integer")
    items.append(
        DeliverableCheckItem(
            path=str(row["path"]),
            exists=row["exists"],
            size_bytes=size_raw,
            valid_format=row["valid_format"],
            detail=str(row.get("detail", "")),
            error=str(row.get("error", "")),
        )
    )

  reported = {item.path for item in items}
  missing_expected = [p for p in expected_paths if p not in reported]
  if missing_expected:
    return _unchecked_report(
        expected_paths,
        "validator report omitted expected path(s): " + ", ".join(missing_expected[:6]),
    )

  discovered = payload.get("discovered_outputs", [])
  if not isinstance(discovered, list):
    discovered = []
  return DeliverableReport(
      expected=list(expected_paths),
      items=items,
      discovered_outputs=[str(x) for x in discovered],
      checked=True,
  )


def _unchecked_report(expected_paths: list[str], error: str) -> DeliverableReport:
  return DeliverableReport(
      expected=list(expected_paths),
      items=[
          DeliverableCheckItem(path=p, exists=False, error=error)
          for p in expected_paths
      ],
      checked=False,
  )


def _split_exec_streams(result: Any) -> tuple[str, str, int]:
  if isinstance(result, dict):
    exit_code = int(result.get("exit_code", 1))
    stdout = str(result.get("stdout") or "")
    stderr = str(result.get("stderr") or "")
    combined = str(result.get("output") or "")
    if not stdout and combined:
      stdout = combined
    return stdout.strip(), stderr.strip(), exit_code
  exit_code = int(getattr(result, "exit_code", 1))
  stdout = str(getattr(result, "stdout", "") or "")
  stderr = str(getattr(result, "stderr", "") or "")
  combined = str(getattr(result, "output", "") or "")
  if not stdout and combined:
    stdout = combined
  return stdout.strip(), stderr.strip(), exit_code


def _parse_marked_line(text: str) -> dict[str, Any] | None:
  if not text.startswith("DELIVERABLE_REPORT:"):
    return None
  raw = text[len("DELIVERABLE_REPORT:") :].strip()
  try:
    payload = json.loads(raw)
  except ValueError:
    return None
  if isinstance(payload, dict) and isinstance(payload.get("items"), list):
    return payload
  return None


def _parse_unmarked_line(text: str) -> dict[str, Any] | None:
  if not text.startswith("{"):
    return None
  try:
    payload = json.loads(text)
  except ValueError:
    return None
  if isinstance(payload, dict) and isinstance(payload.get("items"), list):
    return payload
  return None


def _parse_validator_payload(stdout: str, stderr: str) -> dict[str, Any] | None:
  # A marked report wins. Later unmarked JSON must not override it.
  # A broken or conflicting marker is rejected instead of falling back.
  marked: list[dict[str, Any] | None] = []
  for blob in (stdout, stderr):
    for line in (blob or "").splitlines():
      text = line.strip()
      if text.startswith("DELIVERABLE_REPORT:"):
        marked.append(_parse_marked_line(text))
  if marked:
    if any(item is None for item in marked):
      return None
    first = marked[0]
    if any(item != first for item in marked[1:]):
      return None
    return first

  # Legacy unmarked JSON is accepted only when no marker is present.
  for blob in (stdout, stderr):
    for line in reversed((blob or "").splitlines()):
      payload = _parse_unmarked_line(line.strip())
      if payload is not None:
        return payload
  return None
