"""Run Claude Code headless (`claude -p`) and return validated structured output.

The CLI is locked down for CI:
  --strict-mcp-config + --setting-sources ""  -> no MCP servers, plugins or local settings
      get loaded. This keeps runs reproducible, and in testing it cut the cost of a
      trivial call by about 400x.
  --tools / --allowedTools + --permission-mode dontAsk -> only the listed tools exist, and
      anything else is denied without a prompt (CI can't answer prompts).
  --max-turns / --max-budget-usd -> hard limits on runaway runs.
  --json-schema -> the answer comes back in `structured_output`, validated by the CLI.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from dataclasses import dataclass
from typing import Any, Callable

DEFAULT_MODEL = os.environ.get("CI_REVIEW_MODEL", "claude-opus-5-5")


class ClaudeRunError(RuntimeError):
    pass


@dataclass
class RunResult:
    data: dict[str, Any]
    cost_usd: float
    turns: int


# Seam for tests: (argv, stdin, cwd, timeout) -> CompletedProcess-like with .stdout/.returncode/.stderr
Executor = Callable[[list[str], str, str, int], Any]


def _default_executor(argv: list[str], stdin: str, cwd: str, timeout: int):
    # No bytecode or pytest cache files: anything the session writes outside the test
    # directory is then a real change the test-generation scope check should catch.
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "PYTEST_ADDOPTS": "-p no:cacheprovider"}
    return subprocess.run(argv, input=stdin, cwd=cwd, capture_output=True, text=True,
                          timeout=timeout, env=env)


def build_argv(
    *,
    system_prompt: str,
    schema: dict,
    tools: list[str],
    allowed_tools: list[str] | None = None,
    model: str = DEFAULT_MODEL,
    max_turns: int = 30,
    max_budget_usd: float = 5.0,
    claude_bin: str = "claude",
) -> list[str]:
    allowed = allowed_tools if allowed_tools is not None else tools
    return [
        claude_bin, "-p",
        "--model", model,
        "--output-format", "json",
        "--json-schema", json.dumps(schema),
        "--append-system-prompt", system_prompt,
        "--tools", ",".join(tools),
        "--allowedTools", ",".join(allowed),
        "--permission-mode", "dontAsk",
        "--strict-mcp-config",
        "--setting-sources", "",
        "--max-turns", str(max_turns),
        "--max-budget-usd", str(max_budget_usd),
    ]


def parse_output(stdout: str) -> RunResult:
    try:
        payload = json.loads(stdout)
    except json.JSONDecodeError as e:
        raise ClaudeRunError(f"claude did not return JSON: {stdout[:300]!r}") from e
    if not isinstance(payload, dict):
        raise ClaudeRunError(f"claude returned JSON {type(payload).__name__}, expected an object")
    if payload.get("is_error") or payload.get("subtype") != "success":
        raise ClaudeRunError(
            f"claude run failed: subtype={payload.get('subtype')} errors={payload.get('errors')}"
        )
    data = payload.get("structured_output")
    if data is None:
        # Older CLIs: fall back to parsing the final text.
        try:
            data = json.loads(payload.get("result") or "")
        except json.JSONDecodeError as e:
            raise ClaudeRunError("no structured_output and result is not JSON") from e
    if not isinstance(data, dict):
        raise ClaudeRunError(f"structured output is not an object: {type(data).__name__}")
    return RunResult(data=data, cost_usd=float(payload.get("total_cost_usd") or 0.0),
                     turns=int(payload.get("num_turns") or 0))


def run_claude(
    prompt: str,
    *,
    cwd: str,
    timeout: int = 900,
    executor: Executor | None = None,
    **argv_kwargs: Any,
) -> RunResult:
    argv = build_argv(**argv_kwargs)
    if executor is None:
        if shutil.which(argv[0]) is None:
            raise ClaudeRunError(f"{argv[0]!r} not found on PATH (npm install -g @anthropic-ai/claude-code)")
        executor = _default_executor
    try:
        proc = executor(argv, prompt, cwd, timeout)
    except subprocess.TimeoutExpired as e:
        raise ClaudeRunError(f"claude timed out after {timeout}s") from e
    if not proc.stdout.strip():
        raise ClaudeRunError(f"claude exited {proc.returncode} with no output: {proc.stderr[:500]}")
    return parse_output(proc.stdout)
