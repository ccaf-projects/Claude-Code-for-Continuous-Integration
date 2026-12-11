"""Deterministic post-filters on model findings.

The prompt asks for precision. This module enforces it. Every finding the model
returns has to pass these checks before it is posted, and each dropped finding
keeps its reason so thresholds can be tuned from real data (see the audit file).

Checks, in order:
  schema      - required fields present and the right type
  category    - category must be on the allow-list (no style or nits by construction)
  scope       - the file is in the diff and the line is on or near a changed line
  evidence    - the quoted code really appears in the file near the claimed line
  scenario    - major/critical findings need a substantive failure scenario
  confidence  - at or above the threshold for its severity
  hedging     - titles with "consider"/"might"/"could potentially" are suggestions, not defects
  fix         - the suggested fix must name a concrete change ("Add validation." is not one)
  duplicate   - same finding twice in this run, or already reported on an earlier run
  cap         - at most N findings, keeping the most severe and confident

Duplicates and capped findings are not posted, but they keep `still_open=True` and still
count for the merge gate (`blocking`). De-duplication controls noise, not pass/fail.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .diffparse import FileDiff
from .schemas import CATEGORIES, SEVERITIES

SEVERITY_RANK = {s: i for i, s in enumerate(SEVERITIES)}  # critical=0 is most severe

# Critical issues get a slightly lower bar: a missed security hole costs more than a noisy one.
DEFAULT_MIN_CONFIDENCE = {"critical": 0.75, "major": 0.8, "minor": 0.9}

_HEDGE = re.compile(
    r"\b(consider|might|may want|could potentially|possibly|perhaps|it would be (nice|better)|nit)\b",
    re.I,
)

# A fix the author can't act on without redoing the analysis: hedged, or a bare
# generic phrase that names no change ("Add validation.", "Improve error handling").
_VAGUE_FIX = re.compile(
    r"^\s*(?:"
    r"(?:consider|maybe|perhaps|you (?:might|may|could|should consider))\b.*"
    r"|(?:add|improve|handle|fix|use|review|check|ensure)"
    r"(?: (?:proper|better|more|some|appropriate|the))?"
    r" ?(?:validation|input validation|error handling|errors?|checks?|tests?|bounds checking|it|this|the (?:bug|issue|error))?"
    r"\.?\s*$"
    r")",
    re.I | re.S,
)


@dataclass
class FilterConfig:
    min_confidence: dict[str, float] = field(default_factory=lambda: dict(DEFAULT_MIN_CONFIDENCE))
    line_slack: int = 3          # how far from an added line a finding may sit
    evidence_window: int = 3     # +/- lines searched for the evidence string
    max_findings: int = 10
    allowed_categories: tuple[str, ...] = CATEGORIES
    min_scenario_chars: int = 25
    min_fix_chars: int = 15


@dataclass
class Decision:
    finding: dict[str, Any]
    kept: bool                # post it
    reason: str = ""
    # Passed every quality check, so the defect is believed to be in the code right now.
    # True for kept findings and for ones held back only as duplicates or by the cap.
    # The merge gate uses this, not `kept`: a critical bug that was already posted on an
    # earlier push must keep blocking until it is fixed.
    still_open: bool = False


def fingerprint(f: dict[str, Any]) -> str:
    """Stable across commits: ignores the line number, which shifts as code moves."""
    norm = re.sub(r"\W+", " ", f.get("title", "").lower()).strip()
    key = f"{f.get('file')}|{f.get('category')}|{norm}"
    return hashlib.sha1(key.encode()).hexdigest()[:12]


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", s).strip()


def evidence_matches(repo: Path, f: dict[str, Any], window: int) -> bool:
    path = repo / f["file"]
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return False
    ev = _norm(f.get("evidence", ""))
    if len(ev) < 4:
        return False
    lo = max(0, f["line"] - 1 - window)
    hi = min(len(lines), f["line"] + window)
    region = _norm(" ".join(lines[lo:hi]))
    if ev in region:
        return True
    # Multi-line evidence: every non-trivial evidence line must appear in the region.
    parts = [_norm(p) for p in f.get("evidence", "").splitlines() if len(_norm(p)) >= 4]
    return bool(parts) and all(p in region for p in parts)


def _schema_ok(f: Any) -> bool:
    return (
        isinstance(f, dict)
        and isinstance(f.get("file"), str)
        and isinstance(f.get("line"), int)
        and f.get("severity") in SEVERITY_RANK
        and isinstance(f.get("confidence"), (int, float))
        and all(isinstance(f.get(k), str) for k in ("title", "evidence", "failure_scenario", "suggested_fix"))
    )


def filter_findings(
    findings: list[Any],
    *,
    diff: dict[str, FileDiff],
    repo: Path,
    config: FilterConfig | None = None,
    previous_fingerprints: set[str] | None = None,
) -> list[Decision]:
    cfg = config or FilterConfig()
    prev = previous_fingerprints or set()
    seen: set[str] = set()
    decisions: list[Decision] = []
    survivors: list[Decision] = []

    def drop(f, why):
        decisions.append(Decision(f, False, why))

    for f in findings:
        if not _schema_ok(f):
            drop(f, "schema: missing or invalid fields")
            continue
        sev = f["severity"]
        fd = diff.get(f["file"])
        if f.get("category") not in cfg.allowed_categories:
            drop(f, f"category: {f.get('category')!r} not allowed")
        elif fd is None:
            drop(f, "scope: file not in diff")
        elif not fd.near_change(f["line"], cfg.line_slack):
            drop(f, f"scope: line {f['line']} is not within {cfg.line_slack} lines of a change")
        elif not evidence_matches(repo, f, cfg.evidence_window):
            drop(f, "evidence: quoted code not found near the reported line")
        elif sev in ("critical", "major") and len(f["failure_scenario"].strip()) < cfg.min_scenario_chars:
            drop(f, "scenario: no concrete failure scenario")
        elif f["confidence"] < cfg.min_confidence.get(sev, 1.0):
            drop(f, f"confidence: {f['confidence']:.2f} < {cfg.min_confidence[sev]:.2f} for {sev}")
        elif _HEDGE.search(f["title"]):
            drop(f, "hedging: phrased as a suggestion, not a defect")
        elif len(f["suggested_fix"].strip()) < cfg.min_fix_chars or _VAGUE_FIX.match(f["suggested_fix"]):
            drop(f, "fix: suggested fix names no concrete change")
        else:
            fp = fingerprint(f)
            if fp in prev:
                decisions.append(Decision(f, False, "duplicate: already reported on an earlier run", True))
            elif fp in seen:
                decisions.append(Decision(f, False, "duplicate: repeated in this run", True))
            else:
                seen.add(fp)
                d = Decision(f, True, still_open=True)
                survivors.append(d)
                decisions.append(d)

    survivors.sort(key=lambda d: (SEVERITY_RANK[d.finding["severity"]], -d.finding["confidence"]))
    for d in survivors[cfg.max_findings:]:
        d.kept, d.reason = False, f"cap: more than {cfg.max_findings} findings"
    return decisions


def blocking(decisions: list[Decision], fail_on: str) -> list[dict[str, Any]]:
    """Findings at or above `fail_on` that are still open, whether or not they get posted."""
    if fail_on == "never":
        return []
    return [d.finding for d in decisions
            if d.still_open and SEVERITY_RANK[d.finding["severity"]] <= SEVERITY_RANK[fail_on]]


def kept(decisions: list[Decision]) -> list[dict[str, Any]]:
    out = [d.finding for d in decisions if d.kept]
    out.sort(key=lambda f: (SEVERITY_RANK[f["severity"]], -f["confidence"]))
    return out
