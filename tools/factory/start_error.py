"""Print why Claude Code did not start an agent, from the execution log of claude-code-action.

    python -I -S tools/factory/start_error.py "$RUNNER_TEMP/claude-execution-output.json"

The action hides Claude Code's output, since the log is public. A run that cost nothing never
reached the model, so its result is Claude Code's own message (a refused token, a usage limit) and
no agent output. Anything else, a missing log included, prints nothing. Standard library only: the
Playwright image has no jq.
"""

import json
import sys
from pathlib import Path

LIMIT = 300


def start_error(log: Path) -> str:
    try:
        messages = json.loads(log.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    results = [m for m in messages if isinstance(m, dict) and m.get("type") == "result"] if isinstance(messages, list) else []
    if not results or not results[-1].get("is_error") or results[-1].get("total_cost_usd") != 0:
        return ""
    # One printable line: a workflow command in the message must not start a line of its own.
    return "".join(c if " " <= c <= "~" else " " for c in str(results[-1].get("result") or "")).strip()[:LIMIT]


if __name__ == "__main__":
    print(start_error(Path(sys.argv[1])))
