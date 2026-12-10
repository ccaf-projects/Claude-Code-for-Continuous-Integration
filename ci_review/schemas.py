"""JSON Schemas passed to `claude -p --json-schema`.

Structured output means no regex-scraping of prose. Each finding has to
include evidence, a concrete failure scenario and a confidence, so the
filters in `filters.py` have something to check.
"""

SEVERITIES = ("critical", "major", "minor")
CATEGORIES = (
    "bug",
    "security",
    "data-loss",
    "concurrency",
    "performance",
    "api-contract",
    "error-handling",
    "test-gap",
)

REVIEW_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["summary", "findings", "dismissed"],
    "properties": {
        "summary": {
            "type": "string",
            "description": (
                "2-3 sentences on what the PR changes and which areas carry risk. Do NOT describe "
                "specific defects here: findings may be filtered out after you answer, and the "
                "summary must stay accurate either way. No praise, no filler."
            ),
        },
        "findings": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": [
                    "file", "line", "severity", "category", "title",
                    "evidence", "failure_scenario", "suggested_fix", "confidence",
                ],
                "properties": {
                    "file": {"type": "string", "description": "Repo-relative path, as in the diff."},
                    "line": {"type": "integer", "minimum": 1, "description": "New-side line number."},
                    "severity": {"type": "string", "enum": list(SEVERITIES)},
                    "category": {"type": "string", "enum": list(CATEGORIES)},
                    "title": {"type": "string", "description": "One-line statement of the defect, under 80 chars."},
                    "evidence": {
                        "type": "string",
                        "description": "The exact code from that line (or the line next to it), copied verbatim.",
                    },
                    "failure_scenario": {
                        "type": "string",
                        "description": "Concrete input or state -> wrong result, crash or exploit.",
                    },
                    "suggested_fix": {"type": "string", "description": "Smallest change that fixes it; code if short."},
                    "confidence": {"type": "number", "minimum": 0, "maximum": 1},
                },
            },
        },
        "dismissed": {
            "type": "array",
            "description": "Things you looked at and decided NOT to report, with the reason. Not shown to the author.",
            "items": {"type": "string"},
        },
    },
}

TESTGEN_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["tests", "notes"],
    "properties": {
        "tests": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["file", "name", "behavior", "status"],
                "properties": {
                    "file": {"type": "string"},
                    "name": {"type": "string", "description": "Test function name."},
                    "behavior": {"type": "string", "description": "The changed behavior this test pins down."},
                    "status": {
                        "type": "string",
                        "enum": ["passing", "suspected_bug"],
                        "description": "suspected_bug = you believe the test is right and the code is wrong.",
                    },
                    "bug_explanation": {"type": "string"},
                },
            },
        },
        "notes": {"type": "string", "description": "What was not tested and why. Keep short."},
    },
}
