"""Parse a unified diff into the lines a PR actually touched.

Findings are only allowed on lines the PR changed (or close to them), so we
need to know, per file, which new-side line numbers are added and which are
visible in a hunk (GitHub only accepts inline comments on hunk lines).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

_HUNK = re.compile(r"^@@ -\d+(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


@dataclass
class FileDiff:
    path: str
    added: set[int] = field(default_factory=set)       # new-side lines with '+'
    hunk_lines: set[int] = field(default_factory=set)  # every new-side line shown in a hunk

    def near_change(self, line: int, slack: int) -> bool:
        return any(abs(line - a) <= slack for a in self.added)


def parse_diff(diff_text: str) -> dict[str, FileDiff]:
    """Each hunk header says how many old and new lines follow. Lines are only read as
    file headers ('--- ', '+++ ', 'diff --git') once the current hunk is used up, so an
    added line whose text starts with '++ ' (raw '+++ ') stays hunk content."""
    files: dict[str, FileDiff] = {}
    current: FileDiff | None = None
    new_line = old_left = new_left = 0
    for raw in diff_text.splitlines():
        if old_left > 0 or new_left > 0:
            if raw.startswith("\\"):        # "\ No newline at end of file"
                continue
            tag = raw[:1]
            if tag == "+":
                if current is not None:
                    current.added.add(new_line)
                    current.hunk_lines.add(new_line)
                new_line += 1
                new_left -= 1
            elif tag == "-":
                old_left -= 1
            else:                            # context: " " prefix, or "" if trailing spaces were stripped
                if current is not None:
                    current.hunk_lines.add(new_line)
                new_line += 1
                old_left -= 1
                new_left -= 1
            continue
        if raw.startswith("diff --git "):
            current = None
        elif raw.startswith("+++ "):
            target = raw[4:].strip()
            if target == "/dev/null":
                current = None               # file deleted: nothing to comment on
            else:
                path = target[2:] if target.startswith("b/") else target
                current = files.setdefault(path, FileDiff(path))
        else:
            m = _HUNK.match(raw)
            if m:
                old_left = int(m.group(1) or 1)
                new_line = int(m.group(2))
                new_left = int(m.group(3) or 1)
    return files
