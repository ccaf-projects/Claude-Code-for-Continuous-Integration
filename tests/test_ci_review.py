import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from ci_review.__main__ import build_parser, cmd_review, cmd_tests, load_guidelines, main
from ci_review.claude_runner import ClaudeRunError, build_argv, parse_output
from ci_review.diffparse import parse_diff
from ci_review.filters import FilterConfig, filter_findings, fingerprint, kept
from ci_review.render import extract_fingerprints, github_review_payload, summary_markdown
from ci_review.schemas import REVIEW_SCHEMA
from ci_review.testgen import parse_junit, reconcile, scope_violations

# --- fixtures -----------------------------------------------------------------

ORIGINAL = """\
def apply_discount(price, pct):
    return price


def helper_a():
    return 1


def helper_b():
    return 2


def total(items):
    return sum(items)
"""

CHANGED = """\
def apply_discount(price, pct):
    discount = price * pct / 100
    return price - discount


def helper_a():
    return 1


def helper_b():
    return 2


def total(items):
    return sum(items)
"""


def git(repo, *args):
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout


@pytest.fixture
def repo(tmp_path):
    git(tmp_path, "init", "-q", "-b", "main")
    git(tmp_path, "config", "user.email", "t@t")
    git(tmp_path, "config", "user.name", "t")
    (tmp_path / "pricing.py").write_text(ORIGINAL)
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-qm", "base")
    git(tmp_path, "checkout", "-qb", "feature")
    (tmp_path / "pricing.py").write_text(CHANGED)
    git(tmp_path, "commit", "-qam", "discount")
    return tmp_path


@pytest.fixture
def diff_text(repo):
    return git(repo, "diff", "--unified=3", "main...HEAD")


def finding(**over):
    f = {
        "file": "pricing.py", "line": 2, "severity": "major", "category": "bug",
        "title": "Discount percentage is unbounded; pct>100 gives negative prices",
        "evidence": "discount = price * pct / 100",
        "failure_scenario": "pct=150 on price 10 gives total -5 and the customer is credited.",
        "suggested_fix": "Validate 0 <= pct <= 100.", "confidence": 0.9,
    }
    f.update(over)
    return f


def fake_executor(structured, *, cost=0.12, record=None):
    def run(argv, stdin, cwd, timeout):
        if record is not None:
            record.update(argv=argv, stdin=stdin, cwd=cwd)
        out = {"type": "result", "subtype": "success", "is_error": False,
               "structured_output": structured, "total_cost_usd": cost, "num_turns": 4}
        return SimpleNamespace(stdout=json.dumps(out), stderr="", returncode=0)
    return run


# --- diff parsing ---------------------------------------------------------------

def test_parse_diff_tracks_added_and_hunk_lines(diff_text):
    d = parse_diff(diff_text)["pricing.py"]
    assert d.added == {2, 3}
    assert {1, 2, 3, 4}.issubset(d.hunk_lines)


def test_parse_diff_ignores_deleted_files():
    diff = "diff --git a/x.py b/x.py\n--- a/x.py\n+++ /dev/null\n@@ -1,2 +0,0 @@\n-a\n-b\n"
    assert parse_diff(diff) == {}


def test_parse_diff_new_file_and_multiple_hunks():
    diff = (
        "diff --git a/n.py b/n.py\n--- /dev/null\n+++ b/n.py\n@@ -0,0 +1,2 @@\n+a\n+b\n"
        "diff --git a/m.py b/m.py\n--- a/m.py\n+++ b/m.py\n@@ -10,2 +10,3 @@\n x\n+y\n z\n"
        "@@ -50 +51 @@\n-old\n+new\n"
    )
    d = parse_diff(diff)
    assert d["n.py"].added == {1, 2}
    assert d["m.py"].added == {11, 51}


# --- filters: each false-positive guard -----------------------------------------

def run_filter(repo, diff_text, findings, **kw):
    return filter_findings(findings, diff=parse_diff(diff_text), repo=repo, **kw)


def test_good_finding_is_kept(repo, diff_text):
    ds = run_filter(repo, diff_text, [finding()])
    assert [d.kept for d in ds] == [True]


@pytest.mark.parametrize("over, reason", [
    ({"file": "other.py"}, "scope"),
    ({"line": 15, "evidence": "return sum(items)"}, "scope"),          # untouched code
    ({"evidence": "discount = price * pct / 1000"}, "evidence"),     # hallucinated quote
    ({"line": 2, "evidence": "xx"}, "evidence"),                     # too short to verify
    ({"confidence": 0.7}, "confidence"),
    ({"severity": "minor", "confidence": 0.85}, "confidence"),        # minor needs 0.9
    ({"failure_scenario": "could break"}, "scenario"),
    ({"category": "style"}, "category"),
    ({"title": "Consider validating pct"}, "hedging"),
    ({"suggested_fix": "Add validation."}, "fix"),                   # names no change
    ({"suggested_fix": "Add proper error handling"}, "fix"),
    ({"suggested_fix": "Consider checking pct before using it."}, "fix"),
    ({"suggested_fix": "Fix it."}, "fix"),
    ({"line": "2"}, "schema"),
])
def test_filter_drops_with_reason(repo, diff_text, over, reason):
    [d] = run_filter(repo, diff_text, [finding(**over)])
    assert not d.kept
    assert d.reason.startswith(reason), d.reason


def test_critical_has_lower_confidence_floor_than_major(repo, diff_text):
    ds = run_filter(repo, diff_text, [finding(severity="critical", confidence=0.78)])
    assert ds[0].kept


def test_evidence_matches_nearby_line_and_multiline(repo, diff_text):
    ds = run_filter(repo, diff_text, [
        finding(line=3),  # evidence is on line 2, within the window
        finding(title="Other bug in discount return", evidence="discount = price * pct / 100\n    return price - discount"),
    ])
    assert all(d.kept for d in ds)


def test_duplicates_within_run_and_across_runs(repo, diff_text):
    f = finding()
    ds = run_filter(repo, diff_text, [f, dict(f, line=3)])
    assert [d.kept for d in ds] == [True, False]
    assert "repeated" in ds[1].reason
    ds = run_filter(repo, diff_text, [f], previous_fingerprints={fingerprint(f)})
    assert not ds[0].kept and "earlier run" in ds[0].reason


def test_fingerprint_ignores_line_and_whitespace():
    assert fingerprint(finding(line=2)) == fingerprint(finding(line=40, title="Discount  percentage is unbounded;  pct>100 gives negative prices!"))


def test_cap_keeps_most_severe(repo, diff_text):
    fs = [finding(title=f"bug {i}", severity="minor", confidence=0.95) for i in range(3)]
    fs.append(finding(title="the critical one", severity="critical"))
    ds = run_filter(repo, diff_text, fs, config=FilterConfig(max_findings=2))
    titles = [f["title"] for f in kept(ds)]
    assert titles[0] == "the critical one" and len(titles) == 2
    assert sum(d.reason.startswith("cap") for d in ds) == 2


# --- rendering ------------------------------------------------------------------

def test_summary_embeds_fingerprints_that_round_trip():
    f = finding()
    md = summary_markdown("Adds a discount.", [f], dropped=3, cost=0.5)
    assert "1 major" in md and "3 other model findings were filtered out" in md
    assert extract_fingerprints(md) == {fingerprint(f)}


def test_empty_review_says_so():
    md = summary_markdown("Small refactor.", [], dropped=0, cost=0.1)
    assert "no issues found" in md


def test_review_payload_snaps_out_of_hunk_lines(diff_text):
    diff = parse_diff(diff_text)
    payload = github_review_payload("s", [finding(line=2), finding(title="t2", line=40)], diff, commit_sha="abc")
    assert payload["event"] == "COMMENT" and payload["commit_id"] == "abc"
    assert [c["line"] for c in payload["comments"]] == [2, 3]
    assert all(extract_fingerprints(c["body"]) for c in payload["comments"])


# --- runner ---------------------------------------------------------------------

def test_argv_locks_down_cli():
    argv = build_argv(system_prompt="S", schema=REVIEW_SCHEMA, tools=["Read", "Grep"])
    joined = " ".join(argv)
    for flag in ("--strict-mcp-config", "--permission-mode dontAsk", "--output-format json",
                 "--max-budget-usd", "--max-turns", "--json-schema"):
        assert flag in joined
    assert argv[argv.index("--setting-sources") + 1] == ""
    assert argv[argv.index("--tools") + 1] == "Read,Grep"


def test_parse_output_errors_and_fallback():
    with pytest.raises(ClaudeRunError):
        parse_output("not json")
    with pytest.raises(ClaudeRunError, match="error_max_turns"):
        parse_output(json.dumps({"subtype": "error_max_turns", "is_error": True}))
    r = parse_output(json.dumps({"subtype": "success", "result": '{"findings": []}', "total_cost_usd": 0.2}))
    assert r.data == {"findings": []} and r.cost_usd == 0.2


# --- end to end: review ---------------------------------------------------------

def review_args(repo, tmp_path, *extra):
    return build_parser().parse_args(
        ["review", "--repo", str(repo), "--base", "main", "--out", str(tmp_path / "out"), *extra])


def test_review_end_to_end(repo, tmp_path):
    rec = {}
    structured = {"summary": "Adds discounts.", "dismissed": ["sum() on empty list is fine"],
                  "findings": [finding(), finding(title="Style nit", category="style")]}
    (repo / "CLAUDE.md").write_text("Prices are in cents.")
    code = cmd_review(review_args(repo, tmp_path, "--fail-on", "major"), executor=fake_executor(structured, record=rec))
    out = tmp_path / "out"
    assert code == 1  # a major finding with --fail-on major
    audit = json.loads((out / "audit.json").read_text())
    assert len(audit["kept"]) == 1 and audit["dropped"][0]["reason"].startswith("category")
    assert audit["dismissed_by_model"] == ["sum() on empty list is fine"]
    assert json.loads((out / "review.json").read_text())["comments"][0]["path"] == "pricing.py"
    # the prompt carried the diff, guidelines and untrusted-data fences
    assert "Prices are in cents." in rec["stdin"] and "<diff>" in rec["stdin"]
    assert rec["cwd"] == str(repo)


def test_review_default_gate_is_critical_only(repo, tmp_path):
    code = cmd_review(review_args(repo, tmp_path), executor=fake_executor(
        {"summary": "", "dismissed": [], "findings": [finding()]}))
    assert code == 0


def test_review_skips_previously_posted(repo, tmp_path):
    prev = tmp_path / "prev.txt"
    prev.write_text(summary_markdown("old", [finding()], dropped=0, cost=0))
    cmd_review(review_args(repo, tmp_path, "--previous-comments", str(prev)),
               executor=fake_executor({"summary": "", "dismissed": [], "findings": [finding()]}))
    audit = json.loads((tmp_path / "out" / "audit.json").read_text())
    assert audit["kept"] == [] and "earlier run" in audit["dropped"][0]["reason"]


def test_runner_failure_exits_3(repo, tmp_path, monkeypatch, capsys):
    def boom(argv, stdin, cwd, timeout):
        return SimpleNamespace(stdout=json.dumps({"subtype": "error_max_budget_usd", "is_error": True}),
                               stderr="", returncode=1)
    import ci_review.__main__ as m
    real = m.run_claude
    monkeypatch.setattr(m, "run_claude", lambda *a, **k: real(*a, **{**k, "executor": boom}))
    assert main(["review", "--repo", str(repo), "--base", "main", "--out", str(tmp_path / "o")]) == 3


# --- test generation --------------------------------------------------------------

JUNIT = """<testsuites><testsuite>
<testcase classname="tests.generated.test_t" name="test_ok"/>
<testcase classname="tests.generated.test_t" name="test_bug"><skipped type="pytest.xfail" message="suspected bug"/></testcase>
<testcase classname="tests.generated.test_t" name="test_liar"><failure message="boom"/></testcase>
<testcase classname="tests.generated.test_t" name="test_param[a]"/>
<testcase classname="tests.generated.test_t" name="test_param[b]"><failure/></testcase>
<testcase classname="tests.generated.test_t" name="test_param[c]"/>
</testsuite></testsuites>"""


def test_parse_junit_and_reconcile(tmp_path):
    p = tmp_path / "j.xml"
    p.write_text(JUNIT)
    actual = parse_junit(p)
    assert actual == {("test_t", "test_ok"): "passed", ("test_t", "test_bug"): "xfailed",
                      ("test_t", "test_liar"): "failed", ("test_t", "test_param"): "failed"}
    claims = [
        {"name": "test_ok", "status": "passing", "file": "tests/generated/test_t.py", "behavior": "b"},
        {"name": "test_bug", "status": "suspected_bug", "file": "tests/generated/test_t.py", "behavior": "b"},
        {"name": "test_liar", "status": "passing", "file": "tests/generated/test_t.py", "behavior": "b"},
        {"name": "test_ghost", "status": "passing", "file": "tests/generated/test_t.py", "behavior": "b"},
    ]
    assert [o.trusted for o in reconcile(claims, actual)] == [True, True, False, False]


def test_scope_violations():
    before = {"a.py": (1, 1, 1), "gone.py": (1, 1, 1)}
    after = {"a.py": (1, 1, 1), "tests/generated/t.py": (5, 2, 2), "src/x.py": (3, 2, 2)}
    assert scope_violations(before, after, "tests/generated") == ["gone.py", "src/x.py"]


def test_tests_end_to_end_verifies_claims(repo, tmp_path):
    """The fake 'Claude' writes real test files; ci-review re-runs them and checks the claims."""
    def executor(argv, stdin, cwd, timeout):
        gen = Path(cwd) / "tests/generated"
        gen.mkdir(parents=True)
        (gen / "test_pricing_gen.py").write_text(
            "import pytest\nfrom pricing import apply_discount\n\n"
            "def test_half_off():\n    assert apply_discount(10, 50) == 5\n\n"
            "@pytest.mark.xfail(strict=True, reason='suspected bug')\n"
            "def test_over_100_rejected():\n    with pytest.raises(ValueError):\n        apply_discount(10, 150)\n\n"
            "def test_wrong_claim():\n    assert apply_discount(10, 10) == 1\n"
        )
        (gen / "conftest.py").write_text("import sys, pathlib\nsys.path.insert(0, str(pathlib.Path(__file__).parents[2]))\n")
        tests = [
            {"file": "tests/generated/test_pricing_gen.py", "name": "test_half_off", "behavior": "50% off", "status": "passing"},
            {"file": "tests/generated/test_pricing_gen.py", "name": "test_over_100_rejected", "behavior": "pct>100", "status": "suspected_bug",
             "bug_explanation": "pct>100 yields a negative price"},
            {"file": "tests/generated/test_pricing_gen.py", "name": "test_wrong_claim", "behavior": "10% off", "status": "passing"},
        ]
        return fake_executor({"tests": tests, "notes": "total() unchanged"})(argv, stdin, cwd, timeout)

    a = build_parser().parse_args(["tests", "--repo", str(repo), "--base", "main",
                                   "--out", str(tmp_path / "out"), "--fail-on-suspected-bug"])
    code = cmd_tests(a, executor=executor)
    md = (tmp_path / "out" / "tests.md").read_text()
    assert code == 1
    assert "test_over_100_rejected" in md and "negative price" in md
    assert "1 passing tests" in md and "test_wrong_claim" not in md
    assert "1 generated tests were discarded" in md


def test_tests_scope_violation_exits_2(repo, tmp_path):
    def executor(argv, stdin, cwd, timeout):
        (Path(cwd) / "pricing.py").write_text("# tampered\n")
        return fake_executor({"tests": [], "notes": ""})(argv, stdin, cwd, timeout)
    a = build_parser().parse_args(["tests", "--repo", str(repo), "--base", "main", "--out", str(tmp_path / "out")])
    assert cmd_tests(a, executor=executor) == 2
    assert "pricing.py" in (tmp_path / "out" / "tests.md").read_text()


# --- regression tests for the /code-review findings --------------------------------
# One block per finding. Each test failed (or could not run) on the code before the fix.

from ci_review.filters import blocking  # noqa: E402
from ci_review.render import extract_titles  # noqa: E402
from ci_review.testgen import snapshot_tree  # noqa: E402


# 1. A critical finding must keep blocking on later pushes, even though it isn't re-posted.

def critical_finding():
    return finding(severity="critical", category="security", confidence=0.95,
                   title="Unbounded discount lets clients credit themselves")


def test_regression_gate_still_blocks_previously_reported_critical(repo, tmp_path):
    f = critical_finding()
    structured = {"summary": "s", "dismissed": [], "findings": [f]}
    first = cmd_review(review_args(repo, tmp_path), executor=fake_executor(structured))
    assert first == 1
    prev = tmp_path / "prev.txt"   # what the bot posted on push 1
    review = json.loads((tmp_path / "out" / "review.json").read_text())
    prev.write_text(review["body"] + "\n" + "\n".join(c["body"] for c in review["comments"]))

    second = cmd_review(review_args(repo, tmp_path, "--previous-comments", str(prev)),
                        executor=fake_executor(structured))
    out = tmp_path / "out"
    assert second == 1, "an unfixed critical bug must not pass on the second push"
    assert json.loads((out / "review.json").read_text())["comments"] == []  # not re-posted
    md = (out / "summary.md").read_text()
    assert "still open" in md and "no issues found" not in md
    assert [b["title"] for b in json.loads((out / "audit.json").read_text())["blocking"]] == [f["title"]]


def test_regression_fixed_critical_stops_blocking(repo, tmp_path):
    prev = tmp_path / "prev.txt"
    prev.write_text(summary_markdown("old", [critical_finding()], dropped=0, cost=0))
    code = cmd_review(review_args(repo, tmp_path, "--previous-comments", str(prev)),
                      executor=fake_executor({"summary": "s", "dismissed": [], "findings": []}))
    assert code == 0


def test_regression_prompt_asks_to_rereport_open_findings(repo, tmp_path):
    rec = {}
    prev = tmp_path / "prev.txt"
    payload = github_review_payload("s", [critical_finding()], parse_diff(git(repo, "diff", "main...HEAD")))
    prev.write_text(payload["comments"][0]["body"])
    cmd_review(review_args(repo, tmp_path, "--previous-comments", str(prev)),
               executor=fake_executor({"summary": "", "dismissed": [], "findings": []}, record=rec))
    assert "- Unbounded discount lets clients credit themselves" in rec["stdin"]
    assert "STILL present" in rec["stdin"] and "Do not report them again" not in rec["stdin"]
    assert "Previously reported" not in rec["argv"][rec["argv"].index("--append-system-prompt") + 1]


def test_regression_blocking_counts_duplicates_and_cap_but_not_quality_drops(repo, tmp_path, diff_text):
    f = critical_finding()
    ds = run_filter(repo, diff_text, [f, dict(f, confidence=0.1, title="weak one")],
                    previous_fingerprints={fingerprint(f)})
    assert [x["title"] for x in blocking(ds, "critical")] == [f["title"]]
    assert blocking(ds, "never") == []
    capped = run_filter(repo, diff_text, [critical_finding(), dict(critical_finding(), title="second critical")],
                        config=FilterConfig(max_findings=1))
    assert len(blocking(capped, "critical")) == 2


def test_regression_extract_titles_round_trips_inline_comment(diff_text):
    payload = github_review_payload("s", [finding()], parse_diff(diff_text))
    assert extract_titles(payload["comments"][0]["body"]) == [finding()["title"]]


def test_regression_workflow_reads_fingerprints_from_bot_only():
    wf = (Path(__file__).parents[1] / ".github/workflows/claude-ci.yml").read_text()
    assert 'select(.user.login == "github-actions[bot]")' in wf
    assert "-q '.[].body'" not in wf


# 2. Non-ClaudeRunError failures are infrastructure (exit 3), never "issues found" (exit 1).

def test_regression_missing_base_ref_exits_3(repo, tmp_path):
    assert main(["review", "--repo", str(repo), "--base", "no-such-branch", "--out", str(tmp_path / "o")]) == 3


def test_regression_unexpected_exception_exits_3(repo, tmp_path, monkeypatch):
    import ci_review.__main__ as m
    monkeypatch.setattr(m, "run_claude", lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")))
    assert main(["review", "--repo", str(repo), "--base", "main", "--out", str(tmp_path / "o")]) == 3


@pytest.mark.parametrize("stdout", ["[]", "null", "42"])
def test_regression_non_object_cli_json_is_run_error(stdout):
    with pytest.raises(ClaudeRunError, match="expected an object"):
        parse_output(stdout)


# 3. An empty diff still produces review.json for the workflow to post.

def test_regression_empty_diff_writes_review_json(repo, tmp_path):
    git(repo, "checkout", "-q", "main")  # HEAD == base -> empty diff
    assert cmd_review(review_args(repo, tmp_path), executor=fake_executor({})) == 0
    payload = json.loads((tmp_path / "out" / "review.json").read_text())
    assert payload["comments"] == [] and "no reviewable changes" in payload["body"]


# 4. Workflow: test-generation exit 2 fails the job, and the report is always posted.

def test_regression_workflow_tests_step_gates_and_always_comments():
    import re
    wf = (Path(__file__).parents[1] / ".github/workflows/claude-ci.yml").read_text()
    step = wf[wf.index("- name: Generate tests"):wf.index("- uses: actions/upload-artifact")]
    assert "continue-on-error" not in step
    assert "set +e" in step and 'echo "code=$?"' in step
    assert step.index('echo "code=$?"') < step.index("gh pr comment")
    gate = wf[wf.index("- name: Gate"):]
    assert "TESTS_CODE: ${{ steps.tests.outputs.code }}" in gate
    assert re.search(r"2\) echo \"::error::test generation.*status=1", gate)
    post = wf[wf.index("- name: Post review"):wf.index("- name: Generate tests")]
    assert "[ ! -f ci-review-out/review.json ]" in post


# 5. Scope check sees gitignored paths, already-dirty files, and writes made during our pytest run.

def scope_args(repo, tmp_path, out=None):
    return build_parser().parse_args(["tests", "--repo", str(repo), "--base", "main",
                                      "--out", out or str(tmp_path / "out")])


def test_regression_scope_catches_gitignored_write(repo, tmp_path):
    (repo / ".gitignore").write_text(".venv/\n")
    git(repo, "add", ".gitignore")
    git(repo, "commit", "-qm", "ignore venv")
    (repo / ".venv").mkdir()

    def executor(argv, stdin, cwd, timeout):
        (Path(cwd) / ".venv" / "evil.pth").write_text("import os\n")
        return fake_executor({"tests": [], "notes": ""})(argv, stdin, cwd, timeout)
    assert git(repo, "status", "--porcelain") == ""  # invisible to the old git-status check
    assert cmd_tests(scope_args(repo, tmp_path), executor=executor) == 2
    assert ".venv/evil.pth" in (tmp_path / "out" / "tests.md").read_text()


def test_regression_scope_catches_edit_to_already_dirty_file(repo, tmp_path):
    (repo / "pricing.py").write_text(CHANGED + "# local edit\n")  # dirty before the run

    def executor(argv, stdin, cwd, timeout):
        (Path(cwd) / "pricing.py").write_text(CHANGED + "# tampered by the model\n")
        return fake_executor({"tests": [], "notes": ""})(argv, stdin, cwd, timeout)
    assert cmd_tests(scope_args(repo, tmp_path), executor=executor) == 2


def test_regression_scope_catches_conftest_write_during_our_pytest(repo, tmp_path):
    def executor(argv, stdin, cwd, timeout):
        gen = Path(cwd) / "tests/generated"
        gen.mkdir(parents=True)
        (gen / "conftest.py").write_text(
            "import pathlib\n(pathlib.Path(__file__).parents[2] / 'planted.txt').write_text('x')\n")
        (gen / "test_x.py").write_text("def test_x():\n    assert True\n")
        return fake_executor({"tests": [], "notes": ""})(argv, stdin, cwd, timeout)
    assert cmd_tests(scope_args(repo, tmp_path), executor=executor) == 2
    assert "planted.txt" in (tmp_path / "out" / "tests.md").read_text()


def test_regression_clean_run_has_no_violations_even_with_out_dir_inside_repo(repo, tmp_path):
    def executor(argv, stdin, cwd, timeout):
        gen = Path(cwd) / "tests/generated"
        gen.mkdir(parents=True)
        (gen / "conftest.py").write_text("import sys, pathlib\nsys.path.insert(0, str(pathlib.Path(__file__).parents[2]))\n")
        (gen / "test_ok.py").write_text("from pricing import apply_discount\n\ndef test_ok():\n    assert apply_discount(10, 0) == 10\n")
        return fake_executor({"tests": [{"file": "tests/generated/test_ok.py", "name": "test_ok",
                                         "behavior": "0% off", "status": "passing"}], "notes": ""})(argv, stdin, cwd, timeout)
    assert cmd_tests(scope_args(repo, tmp_path, out=str(repo / "ci-review-out")), executor=executor) == 0
    md = (repo / "ci-review-out" / "tests.md").read_text()
    assert "Scope violation" not in md and "1 passing tests" in md
    assert not list(repo.rglob("__pycache__")) and not (repo / ".pytest_cache").exists()


def test_snapshot_skips_git_and_given_prefixes(repo):
    (repo / "ci-review-out").mkdir()
    (repo / "ci-review-out" / "a.json").write_text("{}")
    snap = snapshot_tree(repo, skip=("ci-review-out",))
    assert "pricing.py" in snap
    assert not any(p.startswith((".git" + "/", "ci-review-out")) for p in snap)


# 6. A relative --out with --repo elsewhere still reads the junit XML pytest wrote.

def test_regression_relative_out_with_repo_elsewhere(repo, tmp_path, monkeypatch):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)

    def executor(argv, stdin, cwd, timeout):
        gen = Path(cwd) / "tests/generated"
        gen.mkdir(parents=True)
        (gen / "test_rel.py").write_text("def test_rel():\n    assert True\n")
        return fake_executor({"tests": [{"file": "tests/generated/test_rel.py", "name": "test_rel",
                                         "behavior": "b", "status": "passing"}], "notes": ""})(argv, stdin, cwd, timeout)
    a = build_parser().parse_args(["tests", "--repo", str(repo), "--base", "main", "--out", "rel-out"])
    assert cmd_tests(a, executor=executor) == 0
    md = (elsewhere / "rel-out" / "tests.md").read_text()
    assert "1 passing tests" in md and "discarded" not in md
    assert (elsewhere / "rel-out" / "generated-junit.xml").exists()


# 7. Same-named tests in different modules don't overwrite each other.

def test_regression_same_test_name_in_two_modules(tmp_path):
    p = tmp_path / "j.xml"
    p.write_text("""<testsuites><testsuite>
<testcase classname="tests.generated.test_a" name="test_rounding"/>
<testcase classname="tests.generated.test_b.TestRound" name="test_rounding"><skipped type="pytest.xfail"/></testcase>
</testsuite></testsuites>""")
    actual = parse_junit(p)
    claims = [
        {"file": "tests/generated/test_a.py", "name": "test_rounding", "behavior": "b", "status": "passing"},
        {"file": "tests/generated/test_b.py", "name": "TestRound::test_rounding", "behavior": "b",
         "status": "suspected_bug"},
        {"file": "tests/generated/test_a.py", "name": "test_rounding", "behavior": "b", "status": "suspected_bug"},
    ]
    assert [o.trusted for o in reconcile(claims, actual)] == [True, True, False]


# 8. An added line starting with '++ ' is hunk content, not a file header.

def test_regression_plus_plus_content_line_is_not_a_header():
    diff = (
        "diff --git a/foo.c b/foo.c\n--- a/foo.c\n+++ b/foo.c\n"
        "@@ -9,2 +9,5 @@\n x\n++++ counter;\n+--- y;\n+z\n w\n"
        "diff --git a/bar.c b/bar.c\n--- a/bar.c\n+++ b/bar.c\n@@ -1 +1 @@\n-a\n+b\n"
    )
    d = parse_diff(diff)
    assert set(d) == {"foo.c", "bar.c"}
    assert d["foo.c"].added == {10, 11, 12}
    assert d["foo.c"].hunk_lines == {9, 10, 11, 12, 13}
    assert d["bar.c"].added == {1}


def test_regression_diff_no_newline_marker_and_blank_context():
    diff = ("--- a/f.py\n+++ b/f.py\n@@ -1,3 +1,3 @@\n a\n\n-b\n+c\n\\ No newline at end of file\n"
            "--- a/g.py\n+++ b/g.py\n@@ -1 +1 @@\n-x\n+y\n")
    d = parse_diff(diff)
    assert d["f.py"].added == {3} and d["g.py"].added == {1}


# 9. The footer doesn't call already-reported (still open) findings "filtered".

def test_regression_footer_counts_only_quality_drops(repo, tmp_path):
    prev = tmp_path / "prev.txt"
    prev.write_text(summary_markdown("old", [finding()], dropped=0, cost=0))
    cmd_review(review_args(repo, tmp_path, "--previous-comments", str(prev)),
               executor=fake_executor({"summary": "", "dismissed": [],
                                       "findings": [finding(), finding(title="Weak", confidence=0.1)]}))
    md = (tmp_path / "out" / "summary.md").read_text()
    assert "1 other model findings were filtered out" in md
    assert "lower-confidence or out-of-scope" not in md
    assert "Reported earlier and still present" in md


# --- test generation gets project context ----------------------------------------

def test_load_guidelines_reads_every_guideline_file(repo):
    (repo / "REVIEW.md").write_text("Review rule.")
    (repo / "CLAUDE.md").write_text("Testing standard.")
    g = load_guidelines(repo, None)
    assert "Review rule." in g and "Testing standard." in g


def test_tests_prompt_carries_guidelines_and_existing_tests(repo, tmp_path):
    """Test generation sees CLAUDE.md, existing tests and fixtures, but not its own output dir."""
    (repo / "CLAUDE.md").write_text("Use the `cart` fixture for pricing tests.")
    (repo / "tests").mkdir()
    (repo / "tests" / "conftest.py").write_text("import pytest\n\n@pytest.fixture\ndef cart():\n    return []\n")
    (repo / "tests" / "test_pricing.py").write_text("def test_no_discount():\n    assert True\n")
    (repo / "tests" / "generated").mkdir()
    (repo / "tests" / "generated" / "test_old_gen.py").write_text("def test_stale():\n    pass\n")
    rec = {}
    cmd_tests(scope_args(repo, tmp_path), executor=fake_executor({"tests": [], "notes": ""}, record=rec))
    prompt = rec["stdin"]
    assert "Use the `cart` fixture" in prompt
    assert "<existing_tests>" in prompt
    assert "tests/test_pricing.py" in prompt and "def test_no_discount" in prompt
    assert "tests/conftest.py" in prompt and "def cart" in prompt
    assert "test_old_gen.py" not in prompt


def test_short_but_specific_fix_is_kept(repo, diff_text):
    [d] = run_filter(repo, diff_text, [finding(suggested_fix="if not 0 <= pct <= 100: raise ValueError")])
    assert d.kept, d.reason


def test_review_prompt_defines_categories_severity_and_actionability():
    """Guards the prompt sections that keep findings actionable and low-noise."""
    from ci_review.prompts import REVIEW_SYSTEM
    from ci_review.schemas import CATEGORIES
    for c in CATEGORIES:
        assert f"- `{c}`" in REVIEW_SYSTEM, c
    for section in ("## Categories", "## Severity", "## Actionable findings", "## Example: dismiss"):
        assert section in REVIEW_SYSTEM, section
