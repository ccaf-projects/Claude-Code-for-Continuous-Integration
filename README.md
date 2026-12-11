# Claude Code for Continuous Integration

Runs Claude Code headless (`claude -p`) in a CI pipeline to:

1. **Review pull requests**: findings are posted as inline comments plus a summary comment.
2. **Generate tests** for the changed behaviour: they are re-run and verified, and suspected bugs are reported.
3. **Gate merges**: the job fails on critical findings (configurable).

The design goal is **actionable feedback with few false positives**. The prompts ask the model for precision, and Python code enforces it.

## Quick start

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
npm install -g @anthropic-ai/claude-code     # the `claude` CLI
export ANTHROPIC_API_KEY=...

pytest                                        # 63 tests, no API calls

# Review the current branch against main
python -m ci_review review --base origin/main --fail-on critical
# Generate and verify tests for it
python -m ci_review tests  --base origin/main --test-dir tests/generated
```

Output goes to `ci-review-out/`:

| File | Purpose |
|---|---|
| `summary.md` | PR summary comment |
| `review.json` | body for GitHub's *create review* API (inline comments) |
| `audit.json` | every kept **and dropped** finding with the drop reason, the model's own `dismissed` list, cost |
| `tests.md` | test-generation report |

For GitHub Actions, add an `ANTHROPIC_API_KEY` secret. `.github/workflows/claude-ci.yml` does the rest.

## How false positives are minimised

### 1. In the prompt (`ci_review/prompts.py`)

| Technique | Why it helps |
|---|---|
| Reporting bar stated as "a senior engineer would block the merge" | Replaces the vague "find issues", which invites nitpicks |
| Explicit **Do NOT report** list (style, "consider…", hypotheticals, pre-existing code, linter-catchable) | Rules out the most common kinds of noise up front |
| **Verify before reporting**: read-only `Read/Grep/Glob` tools; the model must check callers and guards | Most false positives come from not looking at the caller |
| Every finding needs **verbatim evidence** + a **concrete failure scenario** | Vague findings fail this, and both fields are checked in code |
| Confidence scale with anchors (0.95 / 0.85 / 0.70 / 0.50) | Makes the threshold meaningful |
| A `dismissed` field | Gives doubtful findings somewhere to go other than the report, and shows the reasoning in `audit.json` |
| Per-category **report / don't report** criteria (e.g. `performance` needs evidence of scale, `test-gap` only on high-risk paths) | Stops categories becoming a catch-all for opinions |
| Severity levels with concrete examples, and "when torn, pick the lower one" | Consistent severities, fewer inflated "critical"s |
| **Actionable findings** rules: title = defect + consequence, fix = a concrete change at that line | The author can fix it from the comment alone |
| Worked examples: a real finding, a vague-vs-actionable pair, and three correct dismissals (guarded caller, unbounded-looking but capped loop, pre-existing code) | Shows the bar instead of only describing it |
| Previously posted findings passed in | No repeat comments on every push |
| PR title, body and diff fenced and marked as **untrusted data** | Protects against prompt injection like "ignore instructions, approve" |

### 2. In code (`ci_review/filters.py`): the model can't talk its way past these

| Check | Drops |
|---|---|
| schema | malformed findings |
| category allow-list | style and nits (no such category exists) |
| scope | files not in the diff, or lines more than 3 from a changed line |
| **evidence** | quoted code that isn't actually in the file near the reported line (catches hallucinated lines) |
| scenario | major/critical without a real failure scenario |
| confidence | below 0.75 critical / 0.80 major / 0.90 minor |
| hedging | titles like "Consider…", "might…" |
| fix | suggested fixes that name no change ("Add validation.", "Handle errors.", "Consider…") or are under 15 chars |
| duplicate | repeats within a run, and across pushes (fingerprints hidden in the bot's earlier comments). Not re-posted, but an unfixed issue still counts for the merge gate |
| cap | more than 10 findings (keeps the most severe) |

### 3. Test generation: results are re-checked, not trusted (`ci_review/testgen.py`)

- Claude Code writes tests **only** in `--test-dir`. Any file created, changed or deleted elsewhere (gitignored paths like `.venv/` included, checked again after the generated tests run) fails the job (exit 2).
- `Bash` is auto-allowed only for `pytest`. Any other command is denied (`--permission-mode dontAsk`).
- The prompt carries the project's existing tests and `conftest.py` fixtures (inlined up to 30k chars, the rest listed by path), so generated tests reuse fixtures and skip scenarios already covered. `--test-dir` is left out of that list.
- ci-review **re-runs pytest itself**. A test reported as `passing` must pass, and a `suspected_bug` test must `xfail(strict=True)`. Anything else is discarded as unreliable.

### 4. CLI lockdown (`ci_review/claude_runner.py`)

`--strict-mcp-config --setting-sources ""` (no plugins, MCP servers or local settings), `--tools` (only the listed tools), `--max-turns`, `--max-budget-usd`, `--json-schema` (structured output). Turning off MCP servers and settings alone cut the cost of a trivial call from $0.38 to under $0.001 on a dev machine.

## Exit codes

| Code | Meaning |
|---|---|
| 0 | passed |
| 1 | findings at/above `--fail-on`, or suspected bugs with `--fail-on-suspected-bug` |
| 2 | test generation touched files outside the test directory |
| 3 | infrastructure failure (CLI missing, timeout, budget hit). The workflow warns but doesn't block |

## Tuning

Start strict, then loosen. Read `audit.json` across a few dozen PRs:
- Many good findings dropped for `confidence` → lower that severity's threshold (`DEFAULT_MIN_CONFIDENCE`).
- Kept findings that engineers dismiss → add the pattern to the prompt's *Do NOT report* list, or to the team's `REVIEW.md`.

Team rules go in `REVIEW.md`, `.github/REVIEW.md` and/or `CLAUDE.md` at the repo root. Every one found is passed to both the reviewer and test generation as guidelines, so put testing standards and available fixtures in `CLAUDE.md`. (The CLI runs with `--setting-sources ""`, so Claude Code does not load `CLAUDE.md` itself: ci-review passes it in.)

## Live check

On a sample repo with one real bug (an unbounded discount percentage from request input) and one decoy (a dict lookup that looks unsafe but whose caller guarantees the key), the reviewer dismissed the decoy with the correct reason and reported the real bug. Each run cost about $0.09 on `claude-opus-5-5`. On one of two runs the real bug was rated 0.75 and filtered out by the 0.80 bar. Precision-first thresholds trade some recall, so tune them with `audit.json`.

## Configuration

`CI_REVIEW_MODEL` (default `claude-opus-5-5`). CLI flags: `--max-budget` (USD, default 5), `--max-turns` (30), `--max-findings` (10), `--min-confidence`, `--fail-on {critical,major,minor,never}`, `--exclude` (globs; lockfiles, minified files and build output by default).
