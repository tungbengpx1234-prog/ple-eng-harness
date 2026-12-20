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
      base_lower = posixpath.basename(raw).lower()
      is_explicit_out_dir = _is_explicit_output_path(raw)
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
import csv, hashlib, io, json, math, os, re, sys, zipfile
import xml.etree.ElementTree as ET

paths = json.loads(sys.argv[1])
workdir = sys.argv[2]

EXCEL_ERRORS = ('#REF!', '#DIV/0!', '#VALUE!', '#NAME?', '#NUM!', '#N/A', '#NULL!')
PLACEHOLDER_RE = re.compile(r'\b(?:TODO|TBD|FIXME|PLACEHOLDER)\b|\[INSERT\b', re.I)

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
                        rlen = len(' '.join(row_vals))
                        if rlen > max_row_text:
                            max_row_text = rlen
                if non_empty_rows == 0:
                    empty_sheets.append(sname)
                elif non_empty_rows == 1 and max_row_text < 120:
                    header_only_sheets.append(sname)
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

def check_ifc_path(path):
    with open(path, 'r', encoding='utf-8', errors='replace') as fh:
        head = fh.read(512)
    if 'ISO-10303-21' not in head:
        return 'missing ISO-10303-21 STEP header', ''
    try:
        import ifcopenshell
        model = ifcopenshell.open(path)
        elems = model.by_type('IfcElement')
        if len(elems) == 0:
            return 'IFC model contains 0 IfcElement entities (empty spatial stub)', ''
        pts = model.by_type('IfcCartesianPoint')
        for pt in pts[:5000]:
            coords = getattr(pt, 'Coordinates', ()) or ()
            for c in coords:
                if not isinstance(c, (int, float)) or not math.isfinite(c) or abs(c) > 1e9:
                    return f'IFC contains invalid/extreme coordinate {c!r}', ''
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
        return '', 'valid IFC STEP header'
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

    warnings = []
    seen_hashes = {}
    xlsx_summaries = []
    for info in infos:
        ext = os.path.splitext(info.filename)[1].lower()
        raw = zf.read(info.filename)
        if ext in ('.xlsx', '.dxf', '.ifc', '.pdf') and len(raw) >= 256:
            h = hashlib.sha256(raw).hexdigest()
            prev = seen_hashes.get((ext, h))
            if prev is not None and os.path.basename(prev).lower() != os.path.basename(info.filename).lower():
                warnings.append(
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
                return f'invalid JSON member {info.filename}: {exc}', ''
        elif ext == '.xlsx':
            err, xdet = scan_xlsx_bytes(raw, info.filename)
            if err:
                return f'{info.filename}: {err}', ''
            xlsx_summaries.append(f'{os.path.basename(info.filename)}[{xdet}]')
        elif ext == '.docx':
            err, _ = check_docx_bytes(raw, info.filename)
            if err:
                return f'{info.filename}: {err}', ''
        elif ext == '.pdf':
            err, _ = check_pdf_bytes(raw, info.filename)
            if err:
                return err, ''
        elif ext == '.dxf':
            err, _ = check_dxf_bytes(raw, info.filename)
            if err:
                return err, ''
        elif ext == '.csv':
            rows = [r for r in csv.reader(io.StringIO(raw.decode('utf-8', errors='replace'))) if any(c.strip() for c in r)]
            if len(rows) < 2:
                return f'{info.filename}: CSV has fewer than 2 non-empty rows (header-only or empty)', ''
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
    extra = f'; {", ".join(xlsx_summaries[:4])}' if xlsx_summaries else ''
    return '', f'valid .zip archive ({len(infos)} non-empty files verified{extra})'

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
                err, detail = scan_xlsx_bytes(fh.read(), os.path.basename(path))
            if err:
                return {'path': path, 'exists': True, 'size_bytes': size, 'valid_format': False, 'detail': '', 'error': err}
        elif ext == '.docx':
            with open(path, 'rb') as fh:
                err, detail = check_docx_bytes(fh.read(), path)
            if err:
                return {'path': path, 'exists': True, 'size_bytes': size, 'valid_format': False, 'detail': '', 'error': err}
        elif ext == '.pdf':
            with open(path, 'rb') as fh:
                err, detail = check_pdf_bytes(fh.read(), os.path.basename(path))
            if err:
                return {'path': path, 'exists': True, 'size_bytes': size, 'valid_format': False, 'detail': '', 'error': err}
        elif ext == '.dxf':
            with open(path, 'rb') as fh:
                err, detail = check_dxf_bytes(fh.read(), os.path.basename(path))
            if err:
                return {'path': path, 'exists': True, 'size_bytes': size, 'valid_format': False, 'detail': '', 'error': err}
        elif ext == '.ifc':
            err, detail = check_ifc_path(path)
            if err:
                return {'path': path, 'exists': True, 'size_bytes': size, 'valid_format': False, 'detail': '', 'error': err}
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
                rows = [r for r in csv.reader(fh) if any(c.strip() for c in r)]
            if len(rows) < 2:
                return {'path': path, 'exists': True, 'size_bytes': size, 'valid_format': False, 'detail': '', 'error': 'CSV has fewer than 2 non-empty rows (header-only or empty)'}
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
