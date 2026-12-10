"""Turn kept findings into PR feedback: a summary comment and inline review comments.

Both carry hidden fingerprint markers. On the next push, the CI job reads them back
from the PR's existing comments, so the same finding is never posted twice.
"""

from __future__ import annotations

import re
from typing import Any

from .diffparse import FileDiff
from .filters import fingerprint

MARKER = "ci-review"
_FP_RE = re.compile(rf"<!-- {MARKER}:fp=([0-9a-f,]+) -->")
_ICON = {"critical": "🔴", "major": "🟠", "minor": "🟡"}


def extract_fingerprints(text: str) -> set[str]:
    out: set[str] = set()
    for m in _FP_RE.finditer(text):
        out.update(x for x in m.group(1).split(",") if x)
    return out


_TITLE_RE = re.compile(r"^[🔴🟠🟡] \*\*[A-Z]+ · [\w-]+\*\*: (.+)$", re.M)


def extract_titles(text: str) -> list[str]:
    """Titles of findings posted earlier, in the exact form the model must reuse."""
    return list(dict.fromkeys(m.group(1).strip() for m in _TITLE_RE.finditer(text)))


def _finding_body(f: dict[str, Any]) -> str:
    return (
        f"{_ICON[f['severity']]} **{f['severity'].upper()} · {f['category']}**: {f['title']}\n\n"
        f"**What goes wrong:** {f['failure_scenario']}\n\n"
        f"**Fix:** {f['suggested_fix']}\n\n"
        f"<sub>confidence {f['confidence']:.2f}</sub>\n"
        f"<!-- {MARKER}:fp={fingerprint(f)} -->"
    )


def summary_markdown(
    summary: str, findings: list[dict[str, Any]], *, dropped: int, cost: float,
    still_open: list[dict[str, Any]] | None = None,
) -> str:
    """`findings` are new and posted now. `still_open` were posted on an earlier push and
    are still in the code: they aren't repeated inline, but the summary must not claim
    the PR is clean while they remain."""
    still_open = still_open or []
    fps = ",".join(fingerprint(f) for f in findings)
    if not findings and not still_open:
        head = "### ✅ Claude review: no issues found"
    elif not findings:
        head = f"### Claude review: no new issues, {len(still_open)} reported earlier still open"
    else:
        counts = {s: sum(f["severity"] == s for f in findings) for s in ("critical", "major", "minor")}
        parts = [f"{n} {s}" for s, n in counts.items() if n]
        head = f"### Claude review: {', '.join(parts)}"
    lines = [head, "", summary.strip(), ""]
    if findings:
        lines += ["| | Location | Issue |", "|---|---|---|"]
        for f in findings:
            title = f["title"].replace("|", "\\|")
            lines.append(f"| {_ICON[f['severity']]} | `{f['file']}:{f['line']}` | {title} |")
        lines.append("")
    if still_open:
        lines += ["**Reported earlier and still present:**", ""]
        lines += [f"- {_ICON[f['severity']]} `{f['file']}:{f['line']}` {f['title']}" for f in still_open]
        lines.append("")
    lines.append(
        f"<sub>{dropped} other model findings were filtered out. Run cost ${cost:.2f}. "
        f"Each filtered finding and the reason is in the `audit.json` build artifact.</sub>"
    )
    lines.append(f"<!-- {MARKER}:fp={fps} -->")
    return "\n".join(lines)


def github_review_payload(
    summary_md: str, findings: list[dict[str, Any]], diff: dict[str, FileDiff], *, commit_sha: str | None = None
) -> dict[str, Any]:
    """Body for POST /repos/{o}/{r}/pulls/{n}/reviews. Always event=COMMENT: the bot
    never approves or requests changes. Gating is done by the CI exit code instead."""
    comments, overflow = [], []
    for f in findings:
        fd = diff.get(f["file"])
        line = f["line"]
        if fd and line not in fd.hunk_lines:
            # GitHub rejects inline comments outside a hunk: snap to the nearest added line.
            line = min(fd.added, key=lambda a: abs(a - line)) if fd.added else None
        if line is None:
            overflow.append(f)
            continue
        comments.append({"path": f["file"], "line": line, "side": "RIGHT", "body": _finding_body(f)})
    body = summary_md
    if overflow:
        body += "\n\n" + "\n\n---\n\n".join(f"`{f['file']}:{f['line']}`\n\n{_finding_body(f)}" for f in overflow)
    payload: dict[str, Any] = {"event": "COMMENT", "body": body, "comments": comments}
    if commit_sha:
        payload["commit_id"] = commit_sha
    return payload
