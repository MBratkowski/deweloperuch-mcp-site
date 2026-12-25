import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _run(log: Path) -> str:
    """As the workflow runs it: isolated, without site-packages."""
    command = [sys.executable, "-I", "-S", "tools/factory/start_error.py", str(log)]
    return subprocess.run(command, cwd=ROOT, capture_output=True, text=True, check=True).stdout.strip()


def _result(**fields: object) -> list[dict]:
    return [{"type": "system"}, {"type": "result", "is_error": True, "total_cost_usd": 0, "result": "refused", **fields}]


@pytest.mark.parametrize(
    ("messages", "expected"),
    [
        (_result(), "refused"),
        (_result(result="Invalid token\n::set-output"), "Invalid token ::set-output"),
        (_result(result="x" * 400), "x" * 300),
        (_result(total_cost_usd=0.4), ""),
        (_result(is_error=False), ""),
        (_result(result=None), ""),
        ([], ""),
    ],
)
def test_prints_only_the_message_of_a_run_that_never_reached_the_model(tmp_path: Path, messages: list[dict], expected: str) -> None:
    log = tmp_path / "log.json"
    log.write_text(json.dumps(messages), encoding="utf-8")
    assert _run(log) == expected


def test_a_missing_or_broken_log_prints_nothing(tmp_path: Path) -> None:
    broken = tmp_path / "broken.json"
    broken.write_text("{", encoding="utf-8")
    assert _run(tmp_path / "missing.json") == _run(broken) == ""
