"""Context breaker: end a turn before a huge prompt is billed.

The failure this exists for: a session reached 513,562 prompt tokens, the
compaction that should have fired aborted (failure_class "insufficient_messages"),
and the conversation kept going, re-billing a half-megabyte prompt every turn.
Settings alone did not stop it, because the compressor can fail.

This hook runs once per turn on `pre_llm_call` and returns a block when the
conversation history is already over the limit, so the turn makes ZERO model
calls and the user sees why. It never mutates history, so it cannot break the
prompt-cache prefix; the only cost is one local token estimate per turn.

It also injects a one-line chunked-write constraint when the outgoing turn
carries a >200-line payload or a prior turn ended with finish_reason=length,
and gates oversized single-shot writes (terminal/write_file/patch payloads
over 150 lines or 6 KiB) on pre_tool_call (Issue #107).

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
import urllib.parse
from typing import Any

DEFAULT_MAX_TOKENS = 200_000
LOCAL_65K_MAX_PROMPT_TOKENS = 36_000
LOCAL_65K_MODEL_PREFIXES = ("qwen4-35b",)
LOCAL_PROVIDER_PREFIXES = ("llm-arbiter/", "lmstudio-local/")
LOCAL_65K_CONTEXT_LENGTH = 65_536
CHARS_PER_TOKEN = 3.6  # conservative for mixed prose + code + JSON
SPEND_MODE_FREE_ONLY = "free-only-openrouter"
TASK_CHECKPOINTS_SECTION_ID = "active-task-checkpoints"
TASK_CHECKPOINTS_MAX_FILES = 6
TASK_CHECKPOINTS_MAX_CHARS = 1000
TASK_CHECKPOINTS_MAX_SUMMARY_CHARS = 120
TASK_CHECKPOINTS_READ_BYTES = 4096
_RESERVED_PROMPT_MARKERS = (
    "<!-- hermes-plugin-sections:start -->",
    "<!-- hermes-plugin-sections:end -->",
)
_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")
_LOCAL_API_KEYS = frozenset({"not-needed", "strata-local"})
_FALLBACK_GUIDANCE = (
    "google/gemma-4-31b-it:free, particle-ai/particle-1:free, "
    "nvidia/nemotron-3-ultra-550b-a55b:free, "
    "lmstudio-local, llm-arbiter"
)
CHUNKED_WRITE_GUIDANCE = (
    "Edit 1 file per tool call; keep patches <=120 lines; split any single write "
    "over 150 lines or 6 KiB into sequential per-file calls."
)
LARGE_READ_LINE_THRESHOLD = 200
WRITE_GATE_MAX_LINES = 150
WRITE_GATE_MAX_BYTES = 6 * 1024


def _home() -> str:
    return os.environ.get("HERMES_HOME") or os.path.join(os.path.expanduser("~"), ".hermes")


def _state(name: str) -> str:
    return os.path.join(_home(), "state", name)


def _tasks_dir() -> str:
    return os.path.join(_home(), "state", "tasks")


def _sanitize_checkpoint_text(text: str) -> str:
    cleaned = text
    for marker in _RESERVED_PROMPT_MARKERS:
        cleaned = cleaned.replace(marker, " ")
    return " ".join(cleaned.split())


def _truncate_text(text: str, max_chars: int) -> str:
    if max_chars <= 0:
        return ""
    if len(text) <= max_chars:
        return text
    if max_chars <= 3:
        return text[:max_chars]
    return text[: max_chars - 3].rstrip() + "..."


def _extract_checkpoint_summary(text: str, max_chars: int = TASK_CHECKPOINTS_MAX_SUMMARY_CHARS) -> str:
    title = ""
    next_step = ""
    in_next_section = False

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if not title:
            if line.startswith("#"):
                candidate = line.lstrip("#").strip()
                if candidate:
                    title = candidate
            else:
                title = line

        if re.match(r"^#{1,6}\s*next\b", line, re.IGNORECASE):
            in_next_section = True
            continue
        if line.startswith("#") and in_next_section:
            in_next_section = False

        if not next_step:
            m_next = re.match(r"^(?:[-*]\s*)?next(?:\s+step)?\s*:\s*(.+)$", line, re.IGNORECASE)
            if m_next:
                next_step = m_next.group(1).strip()
            elif re.match(r"^[-*]\s*\[\s\]\s+(.+)$", line):
                next_step = re.sub(r"^[-*]\s*\[\s\]\s+", "", line).strip()
            elif in_next_section and re.match(r"^[-*]\s+(.+)$", line):
                next_step = re.sub(r"^[-*]\s+", "", line).strip()

        if title and next_step:
            break

    clean_title = _sanitize_checkpoint_text(title)
    clean_next = _sanitize_checkpoint_text(next_step)
    if clean_title and clean_next and clean_next.lower() != clean_title.lower():
        combined = f"{clean_title} | next: {clean_next}"
    else:
        combined = clean_title or clean_next
    return _truncate_text(combined, max_chars)


def summarize_active_task_checkpoints(
    tasks_dir: str | None = None,
    *,
    max_files: int = TASK_CHECKPOINTS_MAX_FILES,
    max_chars: int = TASK_CHECKPOINTS_MAX_CHARS,
) -> str:
    """Summarize non-empty markdown checkpoints under tasks_dir within strict caps.

    Fails open on any filesystem/decoding error and returns '' when no active
    checkpoints exist so callers incur zero overhead and zero prompt-cache churn.
    """
    try:
        if max_files <= 0 or max_chars <= 0:
            return ""
        target_dir = tasks_dir or _tasks_dir()
        if not os.path.isdir(target_dir):
            return ""

        entries: list[tuple[int, str, str]] = []
        with os.scandir(target_dir) as it:
            for entry in it:
                name = entry.name
                if name.startswith(".") or not name.lower().endswith(".md"):
                    continue
                try:
                    if not entry.is_file(follow_symlinks=False):
                        continue
                    stat_res = entry.stat(follow_symlinks=False)
                    with open(entry.path, encoding="utf-8", errors="replace") as fh:
                        snippet = fh.read(TASK_CHECKPOINTS_READ_BYTES)
                except OSError:
                    continue
                if not snippet or not snippet.strip():
                    continue
                summary = _extract_checkpoint_summary(snippet)
                if not summary:
                    continue
                entries.append((int(stat_res.st_mtime_ns), name, summary))

        if not entries:
            return ""

        entries.sort(key=lambda item: (-item[0], item[1]))
        total_count = len(entries)
        header = f"Active task checkpoints in {target_dir} (read to resume):"
        if len(header) >= max_chars:
            return _truncate_text(header, max_chars)

        lines: list[str] = [header]
        used_chars = len(header)
        included = 0

        for idx, (_mtime_ns, name, summary) in enumerate(entries):
            if included >= max_files:
                break
            remaining_after = total_count - (idx + 1)
            footer = f"\n... (+{remaining_after} more checkpoint(s) omitted)" if remaining_after > 0 else ""
            bullet = f"- {name}: {summary}"
            needed = 1 + len(bullet)
            if used_chars + needed + len(footer) > max_chars:
                avail = max_chars - used_chars - len(footer) - 1
                if included == 0 and avail > 12:
                    lines.append(_truncate_text(bullet, avail))
                    used_chars += 1 + len(lines[-1])
                    included += 1
                break
            lines.append(bullet)
            used_chars += needed
            included += 1

        omitted = total_count - included
        if omitted > 0:
            footer_line = f"... (+{omitted} more checkpoint(s) omitted)"
            if used_chars + 1 + len(footer_line) <= max_chars:
                lines.append(footer_line)

        result = "\n".join(lines)
        return _truncate_text(result, max_chars) if len(result) > max_chars else result
    except Exception:
        return ""


def _render_task_checkpoints_section(_session_info: Any = None) -> str:
    return summarize_active_task_checkpoints()


def _load_config() -> dict[str, Any]:
    try:
        with open(_state("context-breaker.json"), encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _limit(cfg: dict[str, Any] | None = None) -> int:
    try:
        data = _load_config() if cfg is None else cfg
        raw = data.get("max_prompt_tokens", DEFAULT_MAX_TOKENS)
        if isinstance(raw, bool):
            return DEFAULT_MAX_TOKENS
        value = int(raw)
        return value if value > 0 else DEFAULT_MAX_TOKENS
    except Exception:
        return DEFAULT_MAX_TOKENS


def _small_context_models_from_config() -> set[str]:
    """Collect provider model IDs in config.yaml declared with context_length <= 65536."""
    try:
        with open(os.path.join(_home(), "config.yaml"), encoding="utf-8") as fh:
            lines = fh.read().splitlines()
    except OSError:
        return set()

    small_models: set[str] = set()
    in_providers = False
    prov_indent: int | None = None
    in_models = False
    models_indent: int | None = None
    model_indent: int | None = None
    current_model = ""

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
            break
        if prov_indent is None or indent <= prov_indent:
            prov_indent = indent
            in_models = False
            models_indent = None
            model_indent = None
            current_model = ""
            continue
        if in_models and models_indent is not None and indent <= models_indent:
            in_models = False
            models_indent = None
            model_indent = None
            current_model = ""
        if stripped == "models:":
            in_models = True
            models_indent = indent
            model_indent = None
            current_model = ""
            continue
        if not in_models:
            continue
        if (model_indent is None or indent <= model_indent) and stripped.endswith(":"):
            model_indent = indent
            current_model = _strip_yaml_scalar(stripped[:-1])
            continue
        if current_model:
            m_ctx = re.match(r"^context_length\s*:\s*(.+)$", stripped)
            if m_ctx:
                raw_ctx = _strip_yaml_scalar(m_ctx.group(1))
                try:
                    ctx_len = int(raw_ctx)
                except ValueError:
                    continue
                if 0 < ctx_len <= LOCAL_65K_CONTEXT_LENGTH:
                    small_models.add(current_model)
    return small_models


def _effective_max_tokens(configured_max: int, model: str | None, cfg: dict[str, Any]) -> int:
    normalized = str(model or "").strip().lower()
    base_model = normalized.split("/", 1)[-1]
    try:
        local_models = {m.lower() for m in _local_models_from_config()}
    except OSError:
        local_models = set()
    small_models = {m.lower() for m in _small_context_models_from_config()}
    is_65k_local = (
        any(
            normalized.startswith(prefix) or base_model.startswith(prefix)
            for prefix in LOCAL_65K_MODEL_PREFIXES
        )
        or any(normalized.startswith(prefix) for prefix in LOCAL_PROVIDER_PREFIXES)
        or normalized in local_models
        or base_model in local_models
        or normalized in small_models
        or base_model in small_models
    )
    if is_65k_local:
        local_max = LOCAL_65K_MAX_PROMPT_TOKENS
        raw_local = cfg.get("local_max_prompt_tokens") if isinstance(cfg, dict) else None
        if raw_local is not None and not isinstance(raw_local, bool):
            try:
                parsed = int(raw_local)
                if parsed > 0:
                    local_max = parsed
            except (TypeError, ValueError, OverflowError):
                local_max = LOCAL_65K_MAX_PROMPT_TOKENS
        return min(configured_max, local_max)
    return configured_max


def _dry_run() -> bool:
    return os.path.exists(_state("context-breaker-dry-run"))


def _spend_breaker_mode() -> str:
    try:
        with open(_state("spend-breaker-mode"), encoding="utf-8") as fh:
            return fh.read().strip()
    except FileNotFoundError:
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
    except FileNotFoundError:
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
        if key in ("api", "base_url") and _is_local_url(val) or key == "api_key" and val in _LOCAL_API_KEYS:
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
        elif key == "base_url" and _is_local_url(val) or key == "api_key" and val in _LOCAL_API_KEYS:
            opt_local = True

    if in_model_map:
        _flush_option()

    return local_models


def is_free_or_local_model(model: str) -> bool:
    cleaned = str(model or "").strip()
    if not cleaned:
        return False
    lowered = cleaned.lower()
    if lowered.endswith(":free"):
        return True
    local_models = {m.lower() for m in _local_models_from_config()}
    return lowered in local_models or lowered.split("/", 1)[-1] in local_models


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
    except Exception:  # noqa: S110  # best-effort; failure must not crash caller
        pass


def estimate_tokens(history: Any) -> int:
    """Rough prompt-token estimate for an OpenAI-format message list."""
    if not isinstance(history, list):
        return 0
    chars = 0
    for msg in history:
        try:
            if isinstance(msg, dict):
                for key in ("content", "reasoning", "reasoning_content"):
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
        except Exception:  # noqa: S112  # best-effort; failure must not crash caller
            continue
    return int(chars / CHARS_PER_TOKEN)


def _log(record: dict) -> None:
    try:
        path = os.path.join(_home(), "logs", "context-breaker.jsonl")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a") as fh:
            fh.write(json.dumps(record) + "\n")
    except Exception:  # noqa: S110  # best-effort; failure must not crash caller
        pass


def block_message(tokens: int, limit: int, model: str) -> str:
    return (
        "Context breaker: this conversation is carrying about {} tokens, over the {} "
        "limit, so the turn was stopped before any model call. A prompt this large is "
        "billed in full on every turn and compression has already failed to shrink it "
        "once. Run /compress to compact the session, or write/resume a task checkpoint "
        "in /var/lib/hermes/state/tasks/<slug>.md, start a new session, and let a "
        "child read the files it needs. Raise the limit in ~/.hermes/state/"
        "context-breaker.json only if the work genuinely needs it.".format(f"{tokens:,}", f"{limit:,}")
    )


def _message_text(msg: Any) -> str:
    """Best-effort text extraction from one OpenAI-format message."""
    if not isinstance(msg, dict):
        return "" if msg is None else str(msg)
    parts: list[str] = []
    for key in ("content", "reasoning", "reasoning_content"):
        val = msg.get(key)
        if isinstance(val, str):
            parts.append(val)
        elif isinstance(val, list):
            for item in val:
                if isinstance(item, dict):
                    text = item.get("text")
                    if isinstance(text, str):
                        parts.append(text)
                elif isinstance(item, str):
                    parts.append(item)
    return "\n".join(parts)


def _history_needs_chunked_write(history: Any) -> bool:
    """True when the most recent turn/tool results carry >200 lines or finish_reason=length."""
    if not isinstance(history, list) or not history:
        return False

    recent: list[Any] = []
    first_non_tool_idx: int | None = None
    for idx in range(len(history) - 1, -1, -1):
        msg = history[idx]
        recent.append(msg)
        role = msg.get("role") if isinstance(msg, dict) else None
        if role != "tool":
            first_non_tool_idx = idx
            break

    last_assistant: Any = None
    if first_non_tool_idx is not None:
        head_msg = history[first_non_tool_idx]
        head_role = head_msg.get("role") if isinstance(head_msg, dict) else None
        if head_role == "assistant":
            last_assistant = head_msg
        elif head_role == "user" and first_non_tool_idx > 0:
            prev_msg = history[first_non_tool_idx - 1]
            if isinstance(prev_msg, dict) and prev_msg.get("role") == "assistant":
                last_assistant = prev_msg

    if isinstance(last_assistant, dict) and last_assistant.get("finish_reason") == "length":
        return True
    return any(_message_text(msg).count("\n") + 1 > LARGE_READ_LINE_THRESHOLD for msg in recent)


def write_gate_block_message(tool_name: str, lines: int, size_bytes: int) -> str:
    return (
        f"Write-size gate: the {tool_name} payload is {lines} lines / {size_bytes} bytes, "
        f"over the single-shot cap of {WRITE_GATE_MAX_LINES} lines / "
        f"{WRITE_GATE_MAX_BYTES // 1024} KiB. Split the edit: one file per tool call, "
        f"patches <=120 lines, and write large files in sequential chunks "
        f"(write_file the first chunk, then patch-append the rest)."
    )


def _write_size_hook(tool_name: str = "", args: Any = None, **kwargs):
    """Mechanical gate: bounce oversized single-shot write payloads (Issue #107)."""
    try:
        if not isinstance(args, dict):
            return None
        name = str(tool_name or "")
        if name == "terminal":
            payload = args.get("command")
        elif name == "write_file":
            payload = args.get("content")
        elif name == "patch":
            payload = args.get("new_string")
            if not isinstance(payload, str):
                payload = args.get("content")
        else:
            return None
        if not isinstance(payload, str):
            return None
        lines = payload.count("\n") + 1
        size_bytes = len(payload.encode("utf-8"))
        if lines <= WRITE_GATE_MAX_LINES and size_bytes <= WRITE_GATE_MAX_BYTES:
            return None
        dry = _dry_run()
        _log({
            "ts": time.time(),
            "tool": name,
            "lines": lines,
            "bytes": size_bytes,
            "action": "write_gate_would_block" if dry else "write_gate_block",
        })
        if dry:
            return None
        return {"action": "block", "message": write_gate_block_message(name, lines, size_bytes)}
    except Exception:
        return None  # fail open: a broken gate must never wedge a session


def _hook(session_id: str = "", conversation_history: Any = None, model: str = "", **kwargs):
    spend_file_exists = os.path.exists(_state("spend-breaker-mode"))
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
    except Exception as exc:
        if spend_file_exists:
            try:
                spend_dry = _spend_dry_run()
            except Exception:
                spend_dry = False
            _log_spend_event({
                "ts": time.time(),
                "session_id": session_id,
                "model": model,
                "mode": "unknown",
                "action": "would_block_error" if spend_dry else "block_error",
                "error": str(exc),
            })
            if not spend_dry:
                return {
                    "action": "block",
                    "message": (
                        f"Spend breaker active (fail-closed on evaluation error: {exc}): "
                        f"model '{model}' was blocked before any LLM call. Switch to a free "
                        f"or local route ({_FALLBACK_GUIDANCE})."
                    ),
                }

    try:
        cfg = _load_config()
        toks = estimate_tokens(conversation_history)
        limit = _effective_max_tokens(_limit(cfg), model, cfg)
        if toks > limit:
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
        if _history_needs_chunked_write(conversation_history):
            _log({
                "ts": time.time(),
                "session_id": session_id,
                "model": model,
                "action": "chunked_write_nudge",
            })
            return {"context": CHUNKED_WRITE_GUIDANCE}
        return None
    except Exception:
        return None  # fail open: a broken breaker must never wedge a session


def register(ctx):
    ctx.register_hook("pre_llm_call", _hook)
    ctx.register_hook("pre_tool_call", _write_size_hook)
    register_section = getattr(ctx, "register_system_prompt_section", None)
    if callable(register_section):
        register_section(
            TASK_CHECKPOINTS_SECTION_ID,
            _render_task_checkpoints_section,
            position="after_memory",
            max_chars=TASK_CHECKPOINTS_MAX_CHARS,
        )
