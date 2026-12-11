# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

Python package `ci_review` that runs Claude Code headless (`claude -p`) in CI for PR review and test generation, with false-positive controls. No runtime dependencies; it shells out to the `claude` CLI.

## Commands

```bash
python3 -m venv .venv && source .venv/bin/activate && pip install -e ".[dev]"
pytest                                   # 57 tests, no API calls, ~2s
pytest tests/test_ci_review.py::test_review_end_to_end   # one test
pytest -k filter_drops                   # by keyword
python -m ci_review review --base main --fail-on never   # live: needs `claude` on PATH + ANTHROPIC_API_KEY, ~$0.1/run
python -m ci_review tests --base main
```

No linter is configured. Live runs write to `ci-review-out/` (gitignored); read `audit.json` there to see why each finding was kept or dropped. `CI_REVIEW_MODEL` overrides the model (default `claude-opus-5-5`).

## Exit codes are a contract with the workflow

`0` pass · `1` findings at/above `--fail-on` (or suspected bugs with `--fail-on-suspected-bug`) · `2` test generation changed files outside `--test-dir` · `3` `ClaudeRunError` (CLI missing, timeout, budget/turn cap). `.github/workflows/claude-ci.yml` posts the review only on 0/1 and treats any other code as a non-blocking infrastructure warning. Keep the distinction when adding failure paths: a broken run must never look like a code verdict.

## Architecture

The rule: **the prompt asks for precision, the code enforces it.** Don't move a check from `filters.py` into the prompt. A prompt rule is a request, a filter is a guarantee.

Flow for `review`: `git diff base...HEAD` → `prompts.review_user_prompt` → `claude_runner.run_claude` (structured output via `schemas.REVIEW_SCHEMA`) → `filters.filter_findings` (every drop has a reason) → `render` (summary markdown + GitHub review payload) → `audit.json`.

- `claude_runner.build_argv` locks the CLI down (`--strict-mcp-config`, `--setting-sources ""`, `--tools`, `dontAsk`, turn and budget caps). `test_argv_locks_down_cli` guards this. Results come back in the `structured_output` key.
- `run_claude(executor=...)` is the test seam. Tests pass a fake executor that returns CLI-shaped JSON (see `fake_executor` in the tests).
- Fingerprints (`filters.fingerprint`) leave out the line number so they survive code moving. They are embedded as `<!-- ci-review:fp=... -->` in comments and read back from earlier PR comments for de-duplication.
- `testgen` gets the same guidelines as the reviewer (`load_guidelines` concatenates every guideline file) plus the existing tests and conftest fixtures (`load_existing_tests`), so it can reuse fixtures and avoid duplicate coverage.
- `testgen` never trusts the model's test results: it diffs `git status` before and after for scope, then re-runs pytest (junit XML) and reconciles against the claims.
- PR content is untrusted. Keep it inside the XML-fenced sections of the user prompt, and in the workflow pass it through `env:`, never inline `${{ }}` in `run:`.
- Confidence floors are per severity (`DEFAULT_MIN_CONFIDENCE`: critical 0.75 < major 0.80 < minor 0.90). `--min-confidence` can only raise them. Real findings land near these floors (a live run scored a real bug 0.75 on one run and 0.80 on the next), so change them from `audit.json` evidence, not by feel.
- The model's `summary` must not describe defects: findings can be filtered after the model answers, and a summary naming a dropped bug contradicts the "no issues" header.

Adding a schema field: update `schemas.py`, the prompt's Fields section, and `_schema_ok` if the field is required.

## Testing pattern

Tests build a real temporary git repo (`repo` fixture: `main` plus a `feature` branch) and drive `cmd_review` / `cmd_tests` with a fake executor, so diffing, filtering and pytest re-runs are real and only the model is faked. The scope filter accepts lines within 3 (`line_slack`) of a changed line, so code meant to count as "untouched" in a fixture must sit further from the change than that. The fixture pads it with helper functions for this reason.
