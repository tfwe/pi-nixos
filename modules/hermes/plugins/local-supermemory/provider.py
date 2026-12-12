"""Local Supermemory memory provider: stdlib-only HTTP client for a self-hosted
supermemory server (the ``drive-ai-memory`` container).

Exposes three native tools -- ``supermemory_search`` / ``supermemory_list`` / ``supermemory_save`` -- plus
pre-turn recall via ``prefetch()``. Deliberately zero-dependency: ``urllib`` +
``json`` only. No cloud API, no pip SDK, no embeddings, no reranking, no SQLite
session store, and no noisy per-turn auto-capture (``sync_turn`` is a no-op).

Configuration is env-only -- every ``get_config_schema()`` field carries an
``env_var`` and ``save_config`` is not overridden, so Hermes stores the values in
the profile ``.env``:

* ``SUPERMEMORY_BASE_URL``      default ``http://127.0.0.1:6767``
* ``SUPERMEMORY_API_KEY``       optional; sent as ``Authorization: Bearer <key>``
* ``SUPERMEMORY_CONTAINER_TAG`` default ``drive-ai-memory``
"""

from __future__ import annotations

import json
import logging
import os
import urllib.error
import urllib.request
from collections import OrderedDict
from contextvars import ContextVar
from typing import Any

from agent.memory_provider import MemoryProvider, RecallStatus

logger = logging.getLogger(__name__)

PROVIDER_NAME = "local-supermemory"
DEFAULT_BASE_URL = "http://127.0.0.1:6767"
DEFAULT_CONTAINER_TAG = "drive-ai-memory"
TOOL_SEARCH = "supermemory_search"
TOOL_LIST = "supermemory_list"
TOOL_SAVE = "supermemory_save"
LIST_SNIPPET_CHARS = 240
SEARCH_TIMEOUT_S = 3.0
TOOL_TIMEOUT_S = 5.0
MAX_LIMIT = 20
PREFETCH_LIMIT = 5
_MAX_SESSIONS = 128
_ACTIVE_SESSION_ID: ContextVar[str] = ContextVar("local_supermemory_session_id", default="")
_RESULT_KEYS = ("content", "text", "memory", "chunk_text", "chunk")

# Errors that mean "the server is unreachable or unhappy", never a crash.
_TRANSPORT_ERRORS = (urllib.error.URLError, OSError, ValueError)


class LocalSupermemoryProvider(MemoryProvider):
    """Memory provider backed by a local supermemory server (stdlib HTTP only)."""

    def __init__(self) -> None:
        self._session_contexts: OrderedDict[str, str | None] = OrderedDict()
        self._session_recalls: OrderedDict[str, RecallStatus | None] = OrderedDict()
        self._last_session_id: str = ""

    @staticmethod
    def _touch_store(store: OrderedDict[str, Any], key: str, value: Any) -> None:
        store[key] = value
        store.move_to_end(key)
        while len(store) > _MAX_SESSIONS:
            store.popitem(last=False)

    def _resolve_session_id(self, session_id: str = "") -> str:
        if session_id:
            return str(session_id)
        ctx_sid = _ACTIVE_SESSION_ID.get("")
        if ctx_sid and (ctx_sid in self._session_contexts or ctx_sid in self._session_recalls):
            return ctx_sid
        return self._last_session_id

    # -- identity / activation -------------------------------------------------

    @property
    def name(self) -> str:
        return PROVIDER_NAME

    def is_available(self) -> bool:
        """Config-only gate (contract: check config/deps, no network). Available
        unless ``SUPERMEMORY_BASE_URL`` is explicitly set to something unusable;
        the container tag and API key have safe defaults."""
        configured = os.environ.get("SUPERMEMORY_BASE_URL")
        if configured is not None and configured.strip():
            return configured.strip().startswith(("http://", "https://"))
        return True

    def unavailable_reason(self) -> str:
        return (
            "SUPERMEMORY_BASE_URL is set to a value that does not start with "
            "http:// or https://. Fix it in the profile .env (hermes memory setup)."
        )

    def initialize(self, session_id: str, **kwargs: Any) -> None:
        # Stdlib-only: nothing to connect. Record the agent context per session so
        # concurrent sessions never overwrite write-gating or recall state.
        sid = str(session_id or "")
        self._touch_store(self._session_contexts, sid, kwargs.get("agent_context"))
        self._touch_store(self._session_recalls, sid, None)
        _ACTIVE_SESSION_ID.set(sid)
        self._last_session_id = sid

    def shutdown(self, session_id: str = "") -> None:
        # Nothing to flush: every request is synchronous and stateless.
        if session_id:
            sid = str(session_id)
            self._session_contexts.pop(sid, None)
            self._session_recalls.pop(sid, None)
            if self._last_session_id == sid:
                self._last_session_id = ""
            if _ACTIVE_SESSION_ID.get("") == sid:
                _ACTIVE_SESSION_ID.set("")
            return
        self._session_contexts.clear()
        self._session_recalls.clear()
        self._last_session_id = ""
        _ACTIVE_SESSION_ID.set("")

    # -- configuration ----------------------------------------------------------

    def get_config_schema(self) -> list[dict[str, Any]]:
        return [
            {
                "key": "base_url",
                "description": "Base URL of the local supermemory server.",
                "env_var": "SUPERMEMORY_BASE_URL",
                "default": DEFAULT_BASE_URL,
                "type": "text",
                "required": False,
            },
            {
                "key": "api_key",
                "description": "Optional API key for the supermemory server (Bearer token).",
                "env_var": "SUPERMEMORY_API_KEY",
                "secret": True,
                "type": "text",
                "required": False,
            },
            {
                "key": "container_tag",
                "description": "Container tag scoping memories (e.g. drive-ai-memory).",
                "env_var": "SUPERMEMORY_CONTAINER_TAG",
                "default": DEFAULT_CONTAINER_TAG,
                "type": "text",
                "required": False,
            },
        ]

    # -- env accessors ----------------------------------------------------------

    def _base_url(self) -> str:
        configured = (os.environ.get("SUPERMEMORY_BASE_URL") or "").strip()
        return configured or DEFAULT_BASE_URL

    def _container_tag(self) -> str:
        return (os.environ.get("SUPERMEMORY_CONTAINER_TAG") or "").strip() or DEFAULT_CONTAINER_TAG

    def _api_key(self) -> str:
        return (os.environ.get("SUPERMEMORY_API_KEY") or "").strip()

    # -- HTTP --------------------------------------------------------------------

    def _post(self, path: str, payload: dict, timeout: float) -> Any:
        """One POST; returns the parsed JSON body ({} for an empty response)."""
        url = self._base_url().rstrip("/") + path
        headers = {"Content-Type": "application/json"}
        key = self._api_key()
        if key:
            headers["Authorization"] = f"Bearer {key}"
        request = urllib.request.Request(  # noqa: S310  # internal https URL, explicit timeout
            url, data=json.dumps(payload).encode("utf-8"), headers=headers, method="POST")
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310  # internal https URL, explicit timeout
            body = response.read().decode("utf-8", "replace")
        return json.loads(body) if body.strip() else {}

    @staticmethod
    def _result_texts(data: Any) -> list[str]:
        """Defensive extraction of memory or chunk texts from /v4/search or /v3/search."""
        results = data.get("results") if isinstance(data, dict) else None
        if not isinstance(results, list):
            return []
        texts: list[str] = []
        for item in results:
            if isinstance(item, str):
                if item.strip():
                    texts.append(item.strip())
            elif isinstance(item, dict):
                matched = False
                for key in _RESULT_KEYS:
                    value = item.get(key)
                    if isinstance(value, str) and value.strip():
                        texts.append(value.strip())
                        matched = True
                        break
                if not matched and isinstance(item.get("chunks"), list):
                    for chunk in item["chunks"]:
                        if isinstance(chunk, dict):
                            for ckey in ("content", "text", "chunk_text"):
                                cval = chunk.get(ckey)
                                if isinstance(cval, str) and cval.strip():
                                    texts.append(cval.strip())
                                    matched = True
                                    break
                        if matched:
                            break
        return texts

    def _search_with_fallback(self, query: str, limit: int, timeout: float) -> list[str]:
        """Query /v4/search (extracted memories); fall back to /v3/search (chunks) on 0 hits."""
        tag = self._container_tag()
        data = self._post(
            "/v4/search",
            {"q": query, "containerTag": tag, "limit": limit},
            timeout,
        )
        texts = self._result_texts(data)
        if texts:
            return texts
        try:
            chunk_data = self._post(
                "/v3/search",
                {"q": query, "containerTags": [tag], "limit": limit},
                timeout,
            )
        except _TRANSPORT_ERRORS as exc:
            logger.warning("supermemory /v3/search fallback failed: %s", exc)
            return []
        return self._result_texts(chunk_data)

    # -- native tools --------------------------------------------------------------

    def get_tool_schemas(self) -> list[dict[str, Any]]:
        return [
            {
                "name": TOOL_SEARCH,
                "description": (
                    "Search the local memory server (supermemory) for durable facts "
                    "about the user, past decisions, and previous work."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "query": {"type": "string", "description": "What to recall."},
                        "limit": {
                            "type": "integer",
                            "description": "Maximum results (1-20, default 5).",
                            "minimum": 1,
                            "maximum": MAX_LIMIT,
                        },
                    },
                    "required": ["query"],
                },
            },
            {
                "name": TOOL_LIST,
                "description": (
                    "List stored memories in the local memory server ordered newest-first "
                    "by createdAt. Use this for recency or inventory questions "
                    "(e.g. 'what is the most recent thing in your memory?')."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "limit": {
                            "type": "integer",
                            "description": "Maximum items to return (1-20, default 10).",
                            "minimum": 1,
                            "maximum": MAX_LIMIT,
                        },
                        "page": {
                            "type": "integer",
                            "description": "1-based page number (default 1).",
                            "minimum": 1,
                        },
                        "include_content": {
                            "type": "boolean",
                            "description": "Include a short text snippet for each entry (default false).",
                        },
                    },
                },
            },
            {
                "name": TOOL_SAVE,
                "description": (
                    "Save a durable, user-relevant fact to the local memory server. "
                    "Never save secrets, credentials, or ephemeral chatter."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "content": {"type": "string", "description": "The fact to remember."},
                        "customId": {
                            "type": "string",
                            "description": "Optional stable id for upsert-style saves.",
                        },
                    },
                    "required": ["content"],
                },
            },
        ]

    def handle_tool_call(self, tool_name: str, args: dict[str, Any], **kwargs: Any) -> str:
        if tool_name == TOOL_SEARCH:
            return self._tool_search(args or {})
        if tool_name == TOOL_LIST:
            return self._tool_list(args or {})
        if tool_name == TOOL_SAVE:
            has_explicit_context = "agent_context" in kwargs
            return self._tool_save(
                args or {},
                session_id=str(kwargs.get("session_id") or ""),
                agent_context=kwargs.get("agent_context"),
                has_explicit_context=has_explicit_context,
            )
        return json.dumps({"ok": False, "error": f"unknown tool: {tool_name}"})

    def _tool_search(self, args: dict[str, Any]) -> str:
        query = str(args.get("query") or "").strip()
        if not query:
            return json.dumps({"ok": False, "error": "query is required"})
        try:
            limit = int(args.get("limit") or 5)
        except (TypeError, ValueError):
            limit = 5
        limit = max(1, min(limit, MAX_LIMIT))
        try:
            texts = self._search_with_fallback(query, limit, TOOL_TIMEOUT_S)
        except _TRANSPORT_ERRORS as exc:
            logger.warning("supermemory_search failed: %s", exc)
            return json.dumps({"ok": False, "error": f"search failed: {exc}"})
        return json.dumps({"ok": True, "count": len(texts), "results": texts})

    def _tool_list(self, args: dict[str, Any]) -> str:
        try:
            limit = int(args.get("limit") or 10)
        except (TypeError, ValueError):
            limit = 10
        limit = max(1, min(limit, MAX_LIMIT))
        try:
            page = int(args.get("page") or 1)
        except (TypeError, ValueError):
            page = 1
        page = max(1, page)
        include_content = bool(args.get("include_content", False))
        try:
            data = self._post(
                "/v3/documents/list",
                {
                    "containerTags": [self._container_tag()],
                    "limit": limit,
                    "page": page,
                    "includeContent": include_content,
                },
                TOOL_TIMEOUT_S,
            )
        except _TRANSPORT_ERRORS as exc:
            logger.warning("supermemory_list failed: %s", exc)
            return json.dumps({"ok": False, "error": f"list failed: {exc}"})
        raw_items = data.get("memories") if isinstance(data, dict) else None
        if not isinstance(raw_items, list):
            raw_items = []
        raw_items = sorted(
            (m for m in raw_items if isinstance(m, dict)),
            key=lambda m: str(m.get("createdAt") or ""),
            reverse=True,
        )
        items: list[dict[str, Any]] = []
        for m in raw_items[:limit]:
            meta = m.get("metadata") if isinstance(m.get("metadata"), dict) else {}
            entry: dict[str, Any] = {
                "createdAt": m.get("createdAt"),
                "file_name": meta.get("file_name"),
                "customId": m.get("customId"),
            }
            if include_content:
                raw_txt = ""
                for key in _RESULT_KEYS:
                    val = m.get(key)
                    if isinstance(val, str) and val.strip():
                        raw_txt = val.strip()
                        break
                if len(raw_txt) > LIST_SNIPPET_CHARS:
                    raw_txt = raw_txt[:LIST_SNIPPET_CHARS].rstrip() + "..."
                entry["snippet"] = raw_txt
            items.append(entry)
        return json.dumps({"ok": True, "count": len(items), "page": page, "items": items})

    def _tool_save(
        self,
        args: dict[str, Any],
        *,
        session_id: str = "",
        agent_context: str | None = None,
        has_explicit_context: bool = False,
    ) -> str:
        if has_explicit_context:
            context = agent_context
        else:
            sid = self._resolve_session_id(session_id)
            if sid in self._session_contexts:
                context = self._session_contexts[sid]
            elif sid == "" and not self._session_contexts:
                context = None
            else:
                context = "unknown"
        if context is not None and context != "primary":
            return json.dumps(
                {"ok": False, "error": f"memory writes are disabled in '{context}' contexts"})
        content = str(args.get("content") or "").strip()
        if not content:
            return json.dumps({"ok": False, "error": "content is required"})
        payload: dict[str, Any] = {"content": content, "containerTag": self._container_tag()}
        custom_id = str(args.get("customId") or "").strip()
        if custom_id:
            payload["customId"] = custom_id
        try:
            self._post("/v3/documents", payload, TOOL_TIMEOUT_S)
        except _TRANSPORT_ERRORS as exc:
            logger.warning("supermemory_save failed: %s", exc)
            return json.dumps({"ok": False, "error": f"save failed: {exc}"})
        return json.dumps({"ok": True, "saved": True, "chars": len(content)})

    # -- recall ---------------------------------------------------------------------

    def prefetch(self, query: str, *, session_id: str = "") -> str:
        try:
            from agent.memory_provider import is_trivial_prompt
            trivial = is_trivial_prompt(query)
        except ImportError:  # older cores without the shared gate
            trivial = not (query or "").strip()
        if trivial:
            return ""
        sid = self._resolve_session_id(session_id)
        try:
            texts = self._search_with_fallback(query.strip(), PREFETCH_LIMIT, SEARCH_TIMEOUT_S)
        except _TRANSPORT_ERRORS as exc:
            logger.warning("supermemory prefetch failed: %s", exc)
            self._touch_store(self._session_recalls, sid, None)
            return ""
        if not texts:
            self._touch_store(
                self._session_recalls,
                sid,
                RecallStatus(provider_label=self.name, count=0),
            )
            return ""
        block = "Recalled memory (local supermemory):\n" + "\n".join(f"- {t}" for t in texts)
        self._touch_store(
            self._session_recalls,
            sid,
            RecallStatus(provider_label=self.name, count=len(texts)),
        )
        return block

    def recall_status(self, session_id: str = "") -> RecallStatus | None:
        sid = self._resolve_session_id(session_id)
        return self._session_recalls.get(sid)

    # -- turn handling ----------------------------------------------------------------

    def sync_turn(
        self,
        user_content: str,
        assistant_content: str,
        *,
        session_id: str = "",
        messages: list[dict[str, Any]] | None = None,
        turn_author: dict[str, Any] | None = None,
    ) -> None:
        """No-op by design: no noisy per-turn auto-capture (issue #10 non-goal).
        Durable facts reach memory only through an explicit supermemory_save call."""

    def system_prompt_block(self) -> str:
        return (
            "You have a local memory server via supermemory_search, supermemory_list, and supermemory_save. "
            "Use supermemory_search for topic recall, supermemory_list for recency/inventory questions, "
            "and supermemory_save to store durable, user-relevant facts (never secrets or ephemeral chatter)."
        )
