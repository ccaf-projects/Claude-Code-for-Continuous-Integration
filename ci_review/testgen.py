"""Test generation: Claude Code writes and runs tests, then we re-run them ourselves.

We don't take the model's word on test results. After the run:
  1. Any file created, changed or deleted outside the output directory (gitignored paths
     included) is a scope violation and fails the job. This is checked after our own pytest
     run too, since generated conftest.py files execute then.
  2. pytest runs again on the generated directory and the model's claims are checked:
     every test claimed `passing` must pass, every `suspected_bug` must xfail. A test whose
     result doesn't match its claim is dropped from the suggestions as unreliable.
"""

from __future__ import annotations

import os
import subprocess
import sys
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

TESTGEN_TOOLS = ["Read", "Grep", "Glob", "Write", "Edit", "Bash"]
# Bash is in the toolset but only pytest invocations are auto-allowed; dontAsk denies the rest.
TESTGEN_ALLOWED = ["Read", "Grep", "Glob", "Write", "Edit",
                   "Bash(python -m pytest:*)", "Bash(pytest:*)", "Bash(python3 -m pytest:*)"]


@dataclass
class TestOutcome:
    claimed: dict[str, Any]
    actual: str            # passed | failed | xfailed | missing
    trusted: bool


@dataclass
class TestgenReport:
    outcomes: list[TestOutcome] = field(default_factory=list)
    scope_violations: list[str] = field(default_factory=list)
    notes: str = ""

    @property
    def suspected_bugs(self) -> list[TestOutcome]:
        return [o for o in self.outcomes if o.trusted and o.claimed["status"] == "suspected_bug"]

    @property
    def passing(self) -> list[TestOutcome]:
        return [o for o in self.outcomes if o.trusted and o.claimed["status"] == "passing"]


# Files nobody but us may write during the run. With these set in the environment of both
# Claude Code and our own pytest run, Python leaves no __pycache__ or .pytest_cache behind,
# so the scope check needs no allow-list that a malicious write could hide in.
NO_SIDE_EFFECTS_ENV = {"PYTHONDONTWRITEBYTECODE": "1", "PYTEST_ADDOPTS": "-p no:cacheprovider"}

FileStamp = tuple[int, int, int]


def snapshot_tree(repo: Path, skip: tuple[str, ...] = ()) -> dict[str, FileStamp]:
    """(size, mtime_ns, ctime_ns) of every file under repo, gitignored ones included.

    Not `git status`: it hides ignored paths (a .pth dropped into .venv/ runs on every
    Python start) and can't see a second edit to a file that was already dirty. ctime is
    there because user code can reset mtime with os.utime but can't reset ctime."""
    out: dict[str, FileStamp] = {}
    for dirpath, dirnames, filenames in os.walk(repo):
        rel_dir = os.path.relpath(dirpath, repo)
        if rel_dir == ".git" or rel_dir.startswith(".git" + os.sep):
            dirnames[:] = []
            continue
        for name in filenames:
            rel = os.path.normpath(os.path.join(rel_dir, name))
            if any(rel == p or rel.startswith(p + os.sep) for p in skip):
                continue
            try:
                st = os.lstat(os.path.join(dirpath, name))
            except OSError:
                continue
            out[rel] = (st.st_size, st.st_mtime_ns, st.st_ctime_ns)
    return out


def scope_violations(before: dict[str, FileStamp], after: dict[str, FileStamp], out_dir: str) -> list[str]:
    """Paths created, modified or deleted outside out_dir."""
    prefix = os.path.normpath(out_dir) + os.sep
    changed = {p for p in before.keys() | after.keys() if before.get(p) != after.get(p)}
    return sorted(p for p in changed if not p.startswith(prefix))


def run_pytest_junit(repo: Path, out_dir: str, xml_path: Path) -> dict[tuple[str, str], str]:
    subprocess.run(
        [sys.executable, "-m", "pytest", out_dir, "-q", f"--junitxml={xml_path.resolve()}"],
        cwd=repo, capture_output=True, text=True, timeout=600,
        env={**os.environ, **NO_SIDE_EFFECTS_ENV},
    )
    return parse_junit(xml_path)


def parse_junit(xml_path: Path) -> dict[tuple[str, str], str]:
    """Map (module, test function) -> passed | failed | xfailed | skipped.

    Keyed by module as well as name: two generated files can both define test_rounding."""
    if not xml_path.exists():
        return {}
    results: dict[tuple[str, str], str] = {}
    for tc in ET.parse(xml_path).getroot().iter("testcase"):
        name = tc.get("name", "").split("[")[0]
        module = _module_of(tc.get("classname", ""))
        if tc.find("failure") is not None or tc.find("error") is not None:
            status = "failed"
        else:
            sk = tc.find("skipped")
            if sk is None:
                status = "passed"
            elif sk.get("type") == "pytest.xfail":
                status = "xfailed"
            else:
                status = "skipped"
        key = (module, name)
        # Parametrized cases share a key: any failure taints the whole test.
        if results.get(key) != "failed":
            results[key] = status
    return results


def _module_of(classname: str) -> str:
    """'tests.generated.test_a.TestX' -> 'test_a': the last dotted part that names a test module."""
    parts = classname.split(".")
    mods = [p for p in parts if p.startswith("test_") or p.endswith("_test")]
    return mods[-1] if mods else parts[-1]


def reconcile(claims: list[dict[str, Any]], actual: dict[tuple[str, str], str]) -> list[TestOutcome]:
    expected = {"passing": "passed", "suspected_bug": "xfailed"}
    outcomes = []
    for c in claims:
        module = Path(str(c.get("file", ""))).stem
        name = str(c.get("name", "")).split("::")[-1].split("[")[0]
        got = actual.get((module, name), "missing")
        outcomes.append(TestOutcome(c, got, got == expected.get(c.get("status"))))
    return outcomes
