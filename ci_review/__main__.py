"""CLI entry point.

  ci-review review --base origin/main          # review the PR diff -> summary.md, review.json, audit.json
  ci-review tests  --base origin/main          # generate + verify tests -> tests.md
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

from . import prompts
from .claude_runner import DEFAULT_MODEL, ClaudeRunError, run_claude
from .diffparse import parse_diff
from .filters import FilterConfig, blocking, filter_findings, fingerprint, kept
from .render import extract_fingerprints, extract_titles, github_review_payload, summary_markdown
from .schemas import REVIEW_SCHEMA, TESTGEN_SCHEMA
from .testgen import (TESTGEN_ALLOWED, TESTGEN_TOOLS, TestgenReport, reconcile,
                      run_pytest_junit, scope_violations, snapshot_tree)

REVIEW_TOOLS = ["Read", "Grep", "Glob"]  # read-only: the reviewer can verify but not change anything
DEFAULT_EXCLUDES = ["*.lock", "package-lock.json", "*.min.js", "*.svg", "dist/*", "build/*", "*.snap"]
GUIDELINE_FILES = ("REVIEW.md", ".github/REVIEW.md", "CLAUDE.md")


def git_diff(repo: Path, base: str, excludes: list[str]) -> str:
    spec = ["--", "."] + [f":(exclude,glob)**/{p}" for p in excludes]
    return subprocess.run(
        ["git", "diff", "--no-color", "--unified=3", f"{base}...HEAD", *spec],
        cwd=repo, capture_output=True, text=True, check=True,
    ).stdout


def load_guidelines(repo: Path, explicit: str | None) -> str:
    """Team rules for the model. Every guideline file found is used, not just the first:
    REVIEW.md tends to hold review rules and CLAUDE.md testing standards."""
    candidates = [explicit] if explicit else list(GUIDELINE_FILES)
    parts = [f"## {c}\n{(repo / c).read_text(encoding='utf-8', errors='replace')}"
             for c in candidates if (repo / c).is_file()]
    return "\n\n".join(parts)[:20_000]


def _is_test_file(path: str) -> bool:
    name = path.rsplit("/", 1)[-1]
    return name.endswith(".py") and (name.startswith("test_") or name.endswith("_test.py")
                                     or name == "conftest.py")


def load_existing_tests(repo: Path, test_dir: str, max_chars: int = 30_000) -> str:
    """Existing tests and conftest fixtures, so generation can reuse fixtures and skip
    scenarios already covered. Files past the size cap are listed by path for the model
    to Read. The generated-test dir is left out: earlier output isn't the project's tests."""
    files = subprocess.run(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard"],
        cwd=repo, capture_output=True, text=True, check=True,
    ).stdout.splitlines()
    gen = test_dir.strip("/") + "/"
    # conftest.py first: its fixtures matter more than any single test file.
    paths = sorted({f for f in files if _is_test_file(f) and not f.startswith(gen)},
                   key=lambda f: (not f.endswith("conftest.py"), f))
    inlined, listed, used = [], [], 0
    for f in paths:
        text = (repo / f).read_text(encoding="utf-8", errors="replace")
        if used + len(text) <= max_chars:
            inlined.append(f"### {f}\n{text}")
            used += len(text)
        else:
            listed.append(f"- {f}")
    if listed:
        inlined.append("### Not shown (Read these if they cover the changed code)\n" + "\n".join(listed))
    return "\n\n".join(inlined)


def _read_opt(path: str | None) -> str:
    return Path(path).read_text(encoding="utf-8", errors="replace") if path else ""


def cmd_review(a: argparse.Namespace, executor=None) -> int:
    # Resolve now: pytest runs with cwd=repo, so a relative path would point somewhere else.
    repo, out = Path(a.repo).resolve(), Path(a.out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    diff_text = a.diff_text if getattr(a, "diff_text", None) is not None else git_diff(repo, a.base, a.exclude)
    if not diff_text.strip():
        md = "### Claude review: no reviewable changes\n"
        (out / "summary.md").write_text(md)
        # Always write review.json: the workflow posts it and must not fail on a missing file.
        (out / "review.json").write_text(json.dumps(
            github_review_payload(md, [], {}, commit_sha=a.commit_sha), indent=2))
        print("empty diff, nothing to review")
        return 0
    if len(diff_text) > a.max_diff_chars:
        print(f"diff is {len(diff_text)} chars (> {a.max_diff_chars}); truncating. Large PRs review worse.",
              file=sys.stderr)
        diff_text = diff_text[: a.max_diff_chars] + "\n[diff truncated]\n"

    prev_text = _read_opt(a.previous_comments)
    prev_fps = extract_fingerprints(prev_text)
    prev_titles = extract_titles(prev_text)[:50]

    prompt = prompts.review_user_prompt(
        diff_text, pr_title=a.pr_title, pr_body=_read_opt(a.pr_body_file),
        guidelines=load_guidelines(repo, a.guidelines), previous_findings=prev_titles,
    )
    result = run_claude(
        prompt, cwd=str(repo), executor=executor,
        system_prompt=prompts.REVIEW_SYSTEM, schema=REVIEW_SCHEMA, tools=REVIEW_TOOLS,
        model=a.model, max_turns=a.max_turns, max_budget_usd=a.max_budget,
    )

    diff = parse_diff(diff_text)
    cfg = FilterConfig(max_findings=a.max_findings)
    if a.min_confidence is not None:
        cfg.min_confidence = {k: max(v, a.min_confidence) for k, v in cfg.min_confidence.items()}
    decisions = filter_findings(result.data.get("findings", []), diff=diff, repo=repo,
                                config=cfg, previous_fingerprints=prev_fps)
    findings = kept(decisions)
    still_open = [d.finding for d in decisions if d.reason.startswith("duplicate: already reported")]
    dropped = sum(not d.still_open for d in decisions)
    gate = blocking(decisions, a.fail_on)

    md = summary_markdown(result.data.get("summary", ""), findings, dropped=dropped,
                          cost=result.cost_usd, still_open=still_open)
    (out / "summary.md").write_text(md)
    (out / "review.json").write_text(json.dumps(
        github_review_payload(md, findings, diff, commit_sha=a.commit_sha), indent=2))
    (out / "audit.json").write_text(json.dumps({
        "cost_usd": result.cost_usd, "turns": result.turns, "model": a.model,
        "kept": [{**f, "fingerprint": fingerprint(f)} for f in findings],
        "dropped": [{"reason": d.reason, "finding": d.finding} for d in decisions if not d.kept],
        "blocking": [{**f, "fingerprint": fingerprint(f)} for f in gate],
        "dismissed_by_model": result.data.get("dismissed", []),
    }, indent=2))

    print(md)
    # Gate on everything still open, including findings not re-posted because they were
    # reported on an earlier push. Otherwise a second push would unblock an unfixed bug.
    if gate:
        print(f"\nfailing: {len(gate)} open issue(s) at or above '{a.fail_on}'", file=sys.stderr)
        return 1
    return 0


def cmd_tests(a: argparse.Namespace, executor=None) -> int:
    # Resolve now: pytest runs with cwd=repo, so a relative path would point somewhere else.
    repo, out = Path(a.repo).resolve(), Path(a.out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    diff_text = a.diff_text if getattr(a, "diff_text", None) is not None else git_diff(repo, a.base, a.exclude)
    if not diff_text.strip():
        print("empty diff, no tests to generate")
        return 0
    # The output dir may sit inside the repo; our own writes there aren't violations.
    skip = (os.path.relpath(out, repo),) if out.is_relative_to(repo) else ()
    before = snapshot_tree(repo, skip)
    result = run_claude(
        prompts.testgen_user_prompt(diff_text[: a.max_diff_chars], out_dir=a.test_dir,
                                    pr_body=_read_opt(a.pr_body_file),
                                    guidelines=load_guidelines(repo, a.guidelines),
                                    existing_tests=load_existing_tests(repo, a.test_dir)),
        cwd=str(repo), executor=executor,
        system_prompt=prompts.TESTGEN_SYSTEM, schema=TESTGEN_SCHEMA,
        tools=TESTGEN_TOOLS, allowed_tools=TESTGEN_ALLOWED,
        model=a.model, max_turns=a.max_turns, max_budget_usd=a.max_budget,
    )
    report = TestgenReport(notes=result.data.get("notes", ""))
    actual = run_pytest_junit(repo, a.test_dir, out / "generated-junit.xml")
    # Checked after our pytest run as well: a generated conftest.py executes during it.
    report.scope_violations = scope_violations(before, snapshot_tree(repo, skip), a.test_dir)
    report.outcomes = reconcile(result.data.get("tests", []), actual)

    lines = ["### Claude-generated tests", ""]
    if report.scope_violations:
        lines += ["**⛔ Scope violation:** files changed outside "
                  f"`{a.test_dir}`: " + ", ".join(f"`{p}`" for p in report.scope_violations), ""]
    if report.suspected_bugs:
        lines += ["**Tests that fail against this PR (suspected bugs):**", ""]
        lines += [f"- `{o.claimed['name']}`: {o.claimed.get('bug_explanation', o.claimed['behavior'])}"
                  for o in report.suspected_bugs] + [""]
    if report.passing:
        lines += [f"**{len(report.passing)} passing tests** you can add (in `{a.test_dir}`):", ""]
        lines += [f"- `{o.claimed['name']}`: {o.claimed['behavior']}" for o in report.passing] + [""]
    untrusted = [o for o in report.outcomes if not o.trusted]
    if untrusted:
        lines.append(f"<sub>{len(untrusted)} generated tests were discarded because their real result "
                     f"didn't match the claim.</sub>")
    if report.notes:
        lines += ["", f"<sub>Not covered: {report.notes}</sub>"]
    md = "\n".join(lines)
    (out / "tests.md").write_text(md)
    print(md)
    if report.scope_violations:
        return 2
    if a.fail_on_suspected_bug and report.suspected_bugs:
        return 1
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="ci-review", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)

    def common(sp):
        sp.add_argument("--repo", default=".")
        sp.add_argument("--base", default="origin/main", help="base ref; diff is base...HEAD")
        sp.add_argument("--out", default="ci-review-out")
        sp.add_argument("--model", default=DEFAULT_MODEL)
        sp.add_argument("--max-turns", type=int, default=30)
        sp.add_argument("--max-budget", type=float, default=5.0, help="USD cap per run")
        sp.add_argument("--max-diff-chars", type=int, default=200_000)
        sp.add_argument("--exclude", nargs="*", default=DEFAULT_EXCLUDES)
        sp.add_argument("--pr-body-file")
        sp.add_argument("--commit-sha")
        sp.add_argument("--guidelines",
                        help="file with team rules (default: REVIEW.md, .github/REVIEW.md and CLAUDE.md)")

    r = sub.add_parser("review", help="review the PR diff")
    common(r)
    r.add_argument("--pr-title", default="")
    r.add_argument("--previous-comments", help="text of existing PR comments, for de-duplication")
    r.add_argument("--fail-on", choices=["critical", "major", "minor", "never"], default="critical")
    r.add_argument("--min-confidence", type=float, help="raise the confidence floor for every severity")
    r.add_argument("--max-findings", type=int, default=10)
    r.set_defaults(func=cmd_review)

    t = sub.add_parser("tests", help="generate and verify tests for the PR diff")
    common(t)
    t.add_argument("--test-dir", default="tests/generated")
    t.add_argument("--fail-on-suspected-bug", action="store_true")
    t.set_defaults(func=cmd_tests)
    return p


def main(argv: list[str] | None = None) -> int:
    a = build_parser().parse_args(argv)
    try:
        return a.func(a)
    except ClaudeRunError as e:
        # Infra failure, not a code verdict. Exit 3 so CI can tell the two apart.
        print(f"ci-review: {e}", file=sys.stderr)
        return 3
    except Exception as e:  # noqa: BLE001
        # Anything else (git diff on a missing base ref, a pytest timeout, an I/O error) is
        # also infrastructure. Python's default exit code 1 would read as "issues found".
        import traceback
        traceback.print_exc()
        print(f"ci-review: internal error: {type(e).__name__}: {e}", file=sys.stderr)
        return 3


if __name__ == "__main__":
    sys.exit(main())
