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

import ipaddress
import json
import os
import re
import time
from typing import Any
import urllib.parse

DEFAULT_MAX_TOKENS = 200_000
CHARS_PER_TOKEN = 3.6  # conservative for mixed prose + code + JSON
SPEND_MODE_FREE_ONLY = "free-only-openrouter"
_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")
_LOCAL_API_KEYS = frozenset({"not-needed", "strata-local"})
_FALLBACK_GUIDANCE = (
    "google/gemma-4-31b-it:free, particle-ai/particle-1:free, "
    "nvidia/nemotron-3-ultra-550b-a55b:free, upstage/solar-mini4:free, "
    "lmstudio-local, strata-qwen4"
)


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


def _spend_breaker_mode() -> str:
    try:
        with open(_state("spend-breaker-mode"), encoding="utf-8") as fh:
            return fh.read().strip()
    except OSError:
        return ""


def _spend_dry_run() -> bool:
    return os.path.exists(_state("spend-breaker-dry-run"))


def _is_local_url(url: str) -> bool:
    try:
        host = (urllib.parse.urlparse(url.strip()).hostname or "").strip().lower()
    except Exception:
        return False
    if not host:
        return False
    if host == "localhost" or host.endswith(".local"):
        return True
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        return False
    return addr.is_loopback or addr.is_private or (addr in _CGNAT_NET)


def _strip_yaml_scalar(raw: str) -> str:
    return raw.strip().strip("\"'").strip()


def _local_models_from_config() -> set[str]:
    """Collect model IDs belonging to local/tailnet providers in HERMES_HOME/config.yaml."""
    try:
        with open(os.path.join(_home(), "config.yaml"), encoding="utf-8") as fh:
            lines = fh.read().splitlines()
    except OSError:
        return set()

    local_models: set[str] = set()

    # 1. Scan top-level providers: block.
    in_providers = False
    prov_indent: int | None = None
    in_models = False
    models_indent: int | None = None
    prov_local = False
    prov_models: set[str] = set()

    def _flush_provider() -> None:
        if prov_local:
            local_models.update(prov_models)

    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(line) - len(line.lstrip())

        if not in_providers:
            if indent == 0 and stripped == "providers:":
                in_providers = True
            continue
        if indent == 0:
            _flush_provider()
            in_providers = False
            break

        if prov_indent is None or indent <= prov_indent:
            _flush_provider()
            prov_indent = indent
            in_models = False
            models_indent = None
            prov_local = False
            prov_models = set()
            continue

        if in_models and models_indent is not None and indent <= models_indent:
            in_models = False
            models_indent = None

        if in_models and stripped.endswith(":"):
            model_name = _strip_yaml_scalar(stripped[:-1])
            if model_name:
                prov_models.add(model_name)
            continue

        if stripped == "models:":
            in_models = True
            models_indent = indent
            continue

        m_kv = re.match(r"^(api|base_url|api_key|default_model)\s*:\s*(.+)$", stripped)
        if not m_kv:
            continue
        key, val = m_kv.group(1), _strip_yaml_scalar(m_kv.group(2))
        if key in ("api", "base_url") and _is_local_url(val):
            prov_local = True
        elif key == "api_key" and val in _LOCAL_API_KEYS:
            prov_local = True
        elif key == "default_model" and val:
            prov_models.add(val)

    if in_providers:
        _flush_provider()

    # 2. Scan delegation.backends.model_map.options for local options.
    in_model_map = False
    mm_indent: int | None = None
    opt_local = False
    opt_model = ""
    in_fallbacks = False

    def _flush_option() -> None:
        if opt_local and opt_model:
            local_models.add(opt_model)

    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(line) - len(line.lstrip())
        if not in_model_map:
            if stripped == "model_map:":
                in_model_map = True
                mm_indent = indent
            continue
        if mm_indent is not None and indent <= mm_indent:
            break
        if re.match(r"^-\s*name\s*:", stripped):
            _flush_option()
            opt_local = False
            opt_model = ""
            in_fallbacks = False
            continue
        if stripped == "fallback_providers:":
            in_fallbacks = True
            continue
        if in_fallbacks:
            continue
        m_kv = re.match(r"^(model|base_url|api_key)\s*:\s*(.+)$", stripped)
        if not m_kv:
            continue
        key, val = m_kv.group(1), _strip_yaml_scalar(m_kv.group(2))
        if key == "model" and val:
            opt_model = val
        elif key == "base_url" and _is_local_url(val):
            opt_local = True
        elif key == "api_key" and val in _LOCAL_API_KEYS:
            opt_local = True

    if in_model_map:
        _flush_option()

    return local_models


def is_free_or_local_model(model: str) -> bool:
    cleaned = model.strip()
    if not cleaned:
        return True
    if cleaned.lower().endswith(":free"):
        return True
    local_models = _local_models_from_config()
    return cleaned in local_models or cleaned.split("/", 1)[-1] in local_models


def spend_block_message(model: str, mode: str) -> str:
    return (
        f"Spend breaker active ({mode}): paid model '{model}' was blocked before any LLM call "
        f"because monthly API spend exceeded the hard cap. Switch to a free or local route "
        f"({_FALLBACK_GUIDANCE})."
    )


def _log_spend_event(record: dict) -> None:
    try:
        path = os.path.join(_home(), "logs", "spend-breaker.jsonl")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(record) + "\n")
    except Exception:
        pass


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
        spend_mode = _spend_breaker_mode()
        if spend_mode == SPEND_MODE_FREE_ONLY and not is_free_or_local_model(str(model or "")):
            spend_dry = _spend_dry_run()
            _log_spend_event({
                "ts": time.time(),
                "session_id": session_id,
                "model": model,
                "mode": spend_mode,
                "action": "would_block" if spend_dry else "block",
            })
            if not spend_dry:
                return {"action": "block", "message": spend_block_message(str(model), spend_mode)}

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
