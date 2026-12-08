"""Context breaker: end a turn before a huge prompt is billed.

The failure this exists for: a session reached 513,562 prompt tokens, the
compaction that should have fired aborted (failure_class "insufficient_messages"),
and the conversation kept going, re-billing a half-megabyte prompt every turn.
Settings alone did not stop it, because the compressor can fail.

This hook runs once per turn on `pre_llm_call` and returns a block when the
conversation history is already over the limit, so the turn makes ZERO model
calls and the user sees why. It never mutates history, so it cannot break the
prompt-cache prefix; the only cost is one local token estimate per turn.

Limit lives in ~/.hermes/state/context-breaker.json:
  {"max_prompt_tokens": 200000}
Touch ~/.hermes/state/context-breaker-dry-run to log would-be blocks and let the
turn through. Any error fails open.
"""

from __future__ import annotations

import json
import os
import time
from typing import Any

DEFAULT_MAX_TOKENS = 200_000
CHARS_PER_TOKEN = 3.6  # conservative for mixed prose + code + JSON


def _home() -> str:
    return os.environ.get("HERMES_HOME") or os.path.join(os.path.expanduser("~"), ".hermes")


def _state(name: str) -> str:
    return os.path.join(_home(), "state", name)


def _limit() -> int:
    try:
        with open(_state("context-breaker.json")) as fh:
            raw = json.load(fh).get("max_prompt_tokens", DEFAULT_MAX_TOKENS)
        value = int(raw)
        return value if value > 0 else DEFAULT_MAX_TOKENS
    except Exception:
        return DEFAULT_MAX_TOKENS


def _dry_run() -> bool:
    return os.path.exists(_state("context-breaker-dry-run"))


def estimate_tokens(history: Any) -> int:
    """Rough prompt-token estimate for an OpenAI-format message list."""
    if not isinstance(history, list):
        return 0
    chars = 0
    for msg in history:
        try:
            if isinstance(msg, dict):
                for key in ("content", "reasoning"):
                    val = msg.get(key)
                    if isinstance(val, str):
                        chars += len(val)
                    elif isinstance(val, list):
                        chars += len(json.dumps(val, default=str))
                calls = msg.get("tool_calls")
                if calls:
                    chars += len(json.dumps(calls, default=str))
            else:
                chars += len(str(msg))
        except Exception:
            continue
    return int(chars / CHARS_PER_TOKEN)


def _log(record: dict) -> None:
    try:
        path = os.path.join(_home(), "logs", "context-breaker.jsonl")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a") as fh:
            fh.write(json.dumps(record) + "\n")
    except Exception:
        pass


def block_message(tokens: int, limit: int, model: str) -> str:
    return (
        "Context breaker: this conversation is carrying about %s tokens, over the %s "
        "limit, so the turn was stopped before any model call. A prompt this large is "
        "billed in full on every turn and compression has already failed to shrink it "
        "once. Run /compress to compact the session, or write/resume a task checkpoint "
        "in /var/lib/hermes/state/tasks/<slug>.md, start a new session, and let a "
        "child read the files it needs. Raise the limit in ~/.hermes/state/"
        "context-breaker.json only if the work genuinely needs it."
        % (f"{tokens:,}", f"{limit:,}")
    )


def _hook(session_id: str = "", conversation_history: Any = None, model: str = "", **kwargs):
    try:
        toks = estimate_tokens(conversation_history)
        limit = _limit()
        if toks <= limit:
            return None
        dry = _dry_run()
        _log({
            "ts": time.time(),
            "session_id": session_id,
            "model": model,
            "tokens": toks,
            "limit": limit,
            "action": "would_block" if dry else "block",
        })
        if dry:
            return None
        return {"action": "block", "message": block_message(toks, limit, model)}
    except Exception:
        return None  # fail open: a broken breaker must never wedge a session


def register(ctx):
    ctx.register_hook("pre_llm_call", _hook)
