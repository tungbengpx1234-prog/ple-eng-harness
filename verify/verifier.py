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

"""Independent verification verdict parser and read-only safety helpers."""

from __future__ import annotations

from dataclasses import dataclass, field
import re


_PASS_RE = re.compile(r"^\s*PASS\b[\s.!]*$", re.I)
_HARD_CONSTRAINT_RE = re.compile(
    r"\[HARD_CONSTRAINT\]|hard\s+constraint|safety\s+factor|violation|exceeds\s+limit|out\s+of\s+bounds",
    re.I,
)
_NUMBERED_ITEM_RE = re.compile(r"^[ \t]*(?:\d+[.)]|[-*])[ \t]+(\S.*)$")


@dataclass
class VerifierVerdict:
  """Structured outcome from an independent verification pass."""

  passed: bool
  issues: list[str] = field(default_factory=list)
  has_hard_constraint_issue: bool = False
  raw: str = ""


def parse_verifier_verdict(text: str) -> VerifierVerdict:
  """Parses the independent verifier's text response into a structured verdict."""
  cleaned = (text or "").strip()
  if not cleaned:
    return VerifierVerdict(
        passed=False,
        issues=["Verifier returned an empty response."],
        has_hard_constraint_issue=False,
        raw="",
    )

  first_line = cleaned.splitlines()[0].strip()
  if _PASS_RE.match(cleaned) or (
      _PASS_RE.match(first_line) and len(cleaned.splitlines()) == 1
  ):
    return VerifierVerdict(passed=True, issues=[], raw=cleaned)

  issues: list[str] = []
  for line in cleaned.splitlines():
    m = _NUMBERED_ITEM_RE.match(line)
    if m:
      issues.append(m.group(1).strip())
  if not issues:
    issues = [cleaned]

  has_hc = bool(_HARD_CONSTRAINT_RE.search(cleaned))
  return VerifierVerdict(
      passed=False,
      issues=issues,
      has_hard_constraint_issue=has_hc,
      raw=cleaned,
  )
