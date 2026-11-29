"""Find Claude Code and read its ``claude -p --output-format json`` answer (transcript correction, room booking)."""
from __future__ import annotations

import json
import os


def find_claude() -> str | None:
    """Full path of ``claude``, else ``None``. Tests never start the real one unless they name an executable."""
    override = os.environ.get("LECTUREHUB_CLAUDE_EXE")
    if override:
        return override
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return None
    from . import tools

    return tools.find("claude")


def parse_envelope(stdout: str) -> dict:
    """The outer JSON of ``claude -p --output-format json``: ``{ok, text, cost_usd}`` or ``{ok: False, error}``."""
    data = None
    for line in reversed([ln for ln in (stdout or "").splitlines() if ln.strip()]):
        try:
            data = json.loads(line)
            break
        except ValueError:
            continue
    if not isinstance(data, dict):
        return {"ok": False, "error": "Claude 출력을 읽지 못했습니다: " + (stdout or "").strip()[-200:]}
    cost = data.get("total_cost_usd")
    text = str(data.get("result") or "")
    if data.get("is_error"):
        return {"ok": False, "error": "Claude 실행 오류: " + text[-200:], "cost_usd": cost}
    return {"ok": True, "text": text, "cost_usd": cost}
