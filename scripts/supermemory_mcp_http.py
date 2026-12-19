#!/usr/bin/env python3
"""Remote Supermemory MCP Streamable HTTP bridge with OAuth 2.1 (PKCE S256).

Binds strictly to loopback (default 127.0.0.1:6768) for exposure via Tailscale
Funnel, proxies MCP tool calls (supermemory_search, supermemory_list,
supermemory_save) to the local Supermemory server (default 127.0.0.1:6767),
and derives OAuth discovery metadata dynamically from Host / X-Forwarded-Proto.

Stdlib-only (Python 3.12+); zero external packages required.
"""

from __future__ import annotations

import argparse
import base64
import binascii
import hashlib
import hmac
import json
import math
import os
import re
import secrets
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import OrderedDict, deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, cast

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 6768
DEFAULT_SUPERMEMORY_BASE_URL = "http://127.0.0.1:6767"
DEFAULT_CONTAINER_TAG = "drive-ai-memory"
DEFAULT_SCOPE = "mcp:tools"
DEFAULT_PROTOCOL_VERSION = "2025-03-26"
SUPPORTED_PROTOCOL_VERSIONS = frozenset({"2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25"})

TOOL_SEARCH = "supermemory_search"
TOOL_LIST = "supermemory_list"
TOOL_SAVE = "supermemory_save"
LIST_SNIPPET_CHARS = 240
MAX_LIMIT = 20
_RESULT_KEYS = ("content", "text", "memory", "chunk_text", "chunk")
_CODE_CHALLENGE_RE = re.compile(r"^[A-Za-z0-9_-]{43,128}$")
_CODE_VERIFIER_RE = re.compile(r"^[A-Za-z0-9._~-]{43,128}$")
_FORBIDDEN_HOST_CHARS = frozenset(" \t\r\n/@\\?#")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")
_CORS_HEADERS: tuple[tuple[str, str], ...] = (
    ("Access-Control-Allow-Origin", "*"),
    ("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS"),
    (
        "Access-Control-Allow-Headers",
        "Authorization, Content-Type, Accept, Mcp-Session-Id, MCP-Protocol-Version",
    ),
    ("Access-Control-Expose-Headers", "WWW-Authenticate, Mcp-Session-Id"),
)


def _sanitize_log_field(value: str) -> str:
    return _CONTROL_CHARS_RE.sub("", value)

BackendPostFn = Callable[[str, dict[str, Any], float], Any]


def _clamp_int(value: int, low: int, high: int) -> int:
    return max(low, min(high, value))


def _parse_int_env(name: str, default: int) -> int:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


@dataclass(frozen=True)
class ServerConfig:
    host: str = DEFAULT_HOST
    port: int = DEFAULT_PORT
    supermemory_base_url: str = DEFAULT_SUPERMEMORY_BASE_URL
    container_tag: str = DEFAULT_CONTAINER_TAG
    supermemory_api_key: str = ""
    oauth_client_id: str = ""
    oauth_client_secret: str = ""
    token_ttl_seconds: int = 3600
    code_ttl_seconds: int = 300
    max_body_bytes: int = 1_048_576
    timeout_seconds: float = 10.0
    max_code_entries: int = 64
    max_token_entries: int = 1024
    authorize_rate_limit: int = 20
    token_rate_limit: int = 20
    rate_window_seconds: float = 60.0
    token_failure_threshold: int = 5
    token_backoff_base_seconds: float = 5.0
    token_backoff_max_seconds: float = 300.0

    def __post_init__(self) -> None:
        object.__setattr__(self, "token_ttl_seconds", _clamp_int(self.token_ttl_seconds, 60, 86_400))
        object.__setattr__(self, "code_ttl_seconds", _clamp_int(self.code_ttl_seconds, 30, 600))
        object.__setattr__(self, "max_code_entries", max(1, self.max_code_entries))
        object.__setattr__(self, "max_token_entries", max(1, self.max_token_entries))
        object.__setattr__(self, "authorize_rate_limit", max(1, self.authorize_rate_limit))
        object.__setattr__(self, "token_rate_limit", max(1, self.token_rate_limit))
        object.__setattr__(self, "rate_window_seconds", max(1.0, float(self.rate_window_seconds)))
        object.__setattr__(self, "token_failure_threshold", max(1, self.token_failure_threshold))
        backoff_base = max(0.1, float(self.token_backoff_base_seconds))
        object.__setattr__(self, "token_backoff_base_seconds", backoff_base)
        object.__setattr__(
            self,
            "token_backoff_max_seconds",
            max(backoff_base, float(self.token_backoff_max_seconds)),
        )


def load_config_from_env() -> ServerConfig:
    return ServerConfig(
        host=(os.environ.get("SUPERMEMORY_MCP_HOST") or DEFAULT_HOST).strip() or DEFAULT_HOST,
        port=_parse_int_env("SUPERMEMORY_MCP_PORT", DEFAULT_PORT),
        supermemory_base_url=(
            os.environ.get("SUPERMEMORY_BASE_URL") or DEFAULT_SUPERMEMORY_BASE_URL
        ).strip(),
        container_tag=(
            os.environ.get("SUPERMEMORY_CONTAINER_TAG") or DEFAULT_CONTAINER_TAG
        ).strip()
        or DEFAULT_CONTAINER_TAG,
        supermemory_api_key=(os.environ.get("SUPERMEMORY_API_KEY") or "").strip(),
        oauth_client_id=(os.environ.get("SUPERMEMORY_MCP_OAUTH_CLIENT_ID") or "").strip(),
        oauth_client_secret=(os.environ.get("SUPERMEMORY_MCP_OAUTH_CLIENT_SECRET") or "").strip(),
        token_ttl_seconds=_parse_int_env("SUPERMEMORY_MCP_TOKEN_TTL_SECONDS", 3600),
        code_ttl_seconds=_parse_int_env("SUPERMEMORY_MCP_CODE_TTL_SECONDS", 300),
    )


def _sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _pkce_s256_challenge(code_verifier: str) -> str:
    digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def sanitize_text(text: str, config: ServerConfig) -> str:
    """Redact configured secrets from any text before emitting responses or logs."""
    result = text
    for secret_val in (
        config.supermemory_api_key,
        config.oauth_client_secret,
        config.oauth_client_id,
    ):
        if secret_val:
            result = result.replace(secret_val, "[REDACTED]")
    return result


def derive_public_base_url(
    headers: Mapping[str, str],
    fallback_host: str,
    fallback_port: int,
) -> str:
    """Derive public scheme://host from X-Forwarded-Proto and Host headers safely."""
    raw_proto = headers.get("X-Forwarded-Proto", "")
    proto = raw_proto.split(",", 1)[0].strip().lower() if raw_proto else "http"
    if proto not in ("http", "https"):
        proto = "http"

    raw_host = headers.get("Host", "").strip()
    if not raw_host or any(ch in _FORBIDDEN_HOST_CHARS for ch in raw_host):
        host = f"{fallback_host}:{fallback_port}"
    else:
        host = raw_host
    return f"{proto}://{host}"


def _is_valid_redirect_uri(redirect_uri: str) -> bool:
    if not redirect_uri or any(ch in redirect_uri for ch in ("\r", "\n")):
        return False
    parsed = urllib.parse.urlsplit(redirect_uri)
    if parsed.fragment or not parsed.netloc:
        return False
    if parsed.scheme == "https":
        return True
    return parsed.scheme == "http" and parsed.hostname in ("127.0.0.1", "localhost")


def _append_query_params(url: str, params: dict[str, str]) -> str:
    parsed = urllib.parse.urlsplit(url)
    existing = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
    existing.extend(params.items())
    return urllib.parse.urlunsplit(
        (parsed.scheme, parsed.netloc, parsed.path, urllib.parse.urlencode(existing), "")
    )


@dataclass(frozen=True)
class AuthCodeRecord:
    client_id: str
    redirect_uri: str
    code_challenge: str
    scope: str
    expires_at: float


@dataclass(frozen=True)
class TokenRecord:
    client_id: str
    scope: str
    expires_at: float


class OAuthStore:
    """Thread-safe bounded in-memory OAuth authorization code and token store.

    Authorization codes and access tokens have independent caps; pending codes
    are never evicted by flooding. Access tokens are stored exclusively as
    SHA-256 hex digests.
    """

    def __init__(
        self,
        *,
        code_ttl_seconds: int = 300,
        token_ttl_seconds: int = 3600,
        max_code_entries: int = 64,
        max_token_entries: int = 1024,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._code_ttl = _clamp_int(code_ttl_seconds, 30, 600)
        self._token_ttl = _clamp_int(token_ttl_seconds, 60, 86_400)
        self._max_code_entries = max(1, max_code_entries)
        self._max_token_entries = max(1, max_token_entries)
        self._clock = clock
        self._lock = threading.Lock()
        self._codes: OrderedDict[str, AuthCodeRecord] = OrderedDict()
        self._tokens: OrderedDict[str, TokenRecord] = OrderedDict()

    def _prune_expired(
        self,
        store: OrderedDict[str, Any],
        now: float,
    ) -> None:
        expired = [key for key, record in store.items() if record.expires_at <= now]
        for key in expired:
            store.pop(key, None)

    def _evict_overflow(self, store: OrderedDict[str, Any], max_entries: int) -> None:
        while len(store) >= max_entries:
            store.popitem(last=False)

    def issue_code(
        self,
        client_id: str,
        redirect_uri: str,
        code_challenge: str,
        scope: str = DEFAULT_SCOPE,
    ) -> str | None:
        code = secrets.token_urlsafe(32)
        code_key = _sha256_hex(code)
        now = self._clock()
        record = AuthCodeRecord(
            client_id=client_id,
            redirect_uri=redirect_uri,
            code_challenge=code_challenge,
            scope=scope,
            expires_at=now + self._code_ttl,
        )
        with self._lock:
            self._prune_expired(self._codes, now)
            if len(self._codes) >= self._max_code_entries:
                return None
            self._codes[code_key] = record
        return code

    def consume_code(self, code: str) -> AuthCodeRecord | None:
        if not code:
            return None
        code_key = _sha256_hex(code)
        now = self._clock()
        with self._lock:
            self._prune_expired(self._codes, now)
            record = self._codes.pop(code_key, None)
        if record is None or record.expires_at <= now:
            return None
        return record

    def issue_token(self, client_id: str, scope: str = DEFAULT_SCOPE) -> tuple[str, int]:
        access_token = secrets.token_urlsafe(32)
        token_hash = _sha256_hex(access_token)
        now = self._clock()
        record = TokenRecord(
            client_id=client_id,
            scope=scope,
            expires_at=now + self._token_ttl,
        )
        with self._lock:
            self._prune_expired(self._tokens, now)
            self._evict_overflow(self._tokens, self._max_token_entries)
            self._tokens[token_hash] = record
        return access_token, self._token_ttl

    def verify_token(self, access_token: str) -> TokenRecord | None:
        if not access_token:
            return None
        token_hash = _sha256_hex(access_token)
        now = self._clock()
        with self._lock:
            self._prune_expired(self._tokens, now)
            record = self._tokens.get(token_hash)
        if record is None or record.expires_at <= now:
            return None
        return record


_GLOBAL_BUCKET_KEY = "__global__"


def _extract_client_key(headers: Mapping[str, str], client_address: tuple[Any, ...]) -> str:
    """Derive a rate-limit source key from X-Forwarded-For or peer address."""
    raw_xff = headers.get("X-Forwarded-For", "")
    if raw_xff:
        first = raw_xff.split(",", 1)[0].strip()
        if first:
            return first[:128]
    return str(client_address[0])[:128] if client_address else "unknown"


@dataclass
class _FailureRecord:
    count: int
    last_failure: float
    locked_until: float = 0.0


class RateLimiter:
    """Thread-safe per-source + global sliding-window rate limiter with backoff."""

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        max_buckets: int = 1024,
    ) -> None:
        self._clock = clock
        self._max_buckets = max(2, max_buckets)
        self._lock = threading.Lock()
        self._windows: OrderedDict[tuple[str, str], deque[float]] = OrderedDict()
        self._failures: OrderedDict[str, _FailureRecord] = OrderedDict()

    def _prune_window(self, bucket: deque[float], cutoff: float) -> None:
        while bucket and bucket[0] <= cutoff:
            bucket.popleft()

    def _evict_window_overflow(self) -> None:
        while len(self._windows) > self._max_buckets:
            victim = next(
                (key for key in self._windows if key[1] != _GLOBAL_BUCKET_KEY),
                None,
            )
            if victim is None:
                break
            self._windows.pop(victim, None)

    def _prune_stale_failures(self, cutoff: float) -> None:
        stale = [
            key
            for key, rec in self._failures.items()
            if rec.last_failure <= cutoff and rec.locked_until <= cutoff
        ]
        for key in stale:
            self._failures.pop(key, None)

    def check_rate(
        self,
        bucket: str,
        source_key: str,
        limit: int,
        window_seconds: float,
    ) -> int | None:
        """Return Retry-After seconds if rate-limited, else record and return None."""
        now = self._clock()
        cutoff = now - window_seconds
        source_id = (bucket, source_key)
        global_id = (bucket, _GLOBAL_BUCKET_KEY)
        global_limit = max(limit * 4, limit)

        with self._lock:
            # Prune expired timestamps in both target buckets.
            source_q = self._windows.get(source_id)
            if source_q is not None:
                self._prune_window(source_q, cutoff)
                if not source_q:
                    self._windows.pop(source_id, None)
                    source_q = None
            global_q = self._windows.get(global_id)
            if global_q is not None:
                self._prune_window(global_q, cutoff)
                if not global_q:
                    self._windows.pop(global_id, None)
                    global_q = None

            if source_q is not None and len(source_q) >= limit:
                retry_after = (source_q[0] + window_seconds) - now
                return max(1, math.ceil(retry_after))
            if global_q is not None and len(global_q) >= global_limit:
                retry_after = (global_q[0] + window_seconds) - now
                return max(1, math.ceil(retry_after))

            if source_q is None:
                source_q = deque()
                self._windows[source_id] = source_q
            else:
                self._windows.move_to_end(source_id)
            source_q.append(now)

            if global_q is None:
                global_q = deque()
                self._windows[global_id] = global_q
            else:
                self._windows.move_to_end(global_id)
            global_q.append(now)

            if len(self._windows) > self._max_buckets:
                empty_keys: list[tuple[str, str]] = []
                for key, q in self._windows.items():
                    self._prune_window(q, cutoff)
                    if not q:
                        empty_keys.append(key)
                for key in empty_keys:
                    self._windows.pop(key, None)
                self._evict_window_overflow()
        return None

    def check_lockout(self, source_key: str) -> int | None:
        now = self._clock()
        with self._lock:
            rec = self._failures.get(source_key)
            if rec is None:
                return None
            if rec.locked_until > now:
                return max(1, math.ceil(rec.locked_until - now))
        return None

    def record_token_failure(
        self,
        source_key: str,
        threshold: int,
        base_seconds: float,
        max_seconds: float,
    ) -> int | None:
        now = self._clock()
        with self._lock:
            self._prune_stale_failures(now - max_seconds * 2.0)
            rec = self._failures.get(source_key)
            if rec is None:
                rec = _FailureRecord(count=1, last_failure=now)
                self._failures[source_key] = rec
            else:
                rec.count += 1
                rec.last_failure = now
                self._failures.move_to_end(source_key)
            while len(self._failures) > self._max_buckets:
                self._failures.popitem(last=False)
            if rec.count >= threshold:
                exponent = min(rec.count - threshold, 20)
                delay = min(max_seconds, base_seconds * (2**exponent))
                rec.locked_until = now + delay
                return max(1, math.ceil(delay))
        return None

    def reset_token_failures(self, source_key: str) -> None:
        with self._lock:
            self._failures.pop(source_key, None)


class BackendError(Exception):
    """Sanitized error raised when proxying to the local Supermemory server."""


def _make_default_backend_post(config: ServerConfig) -> BackendPostFn:
    base_url = config.supermemory_base_url.rstrip("/")
    parsed = urllib.parse.urlsplit(base_url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError("SUPERMEMORY_BASE_URL must start with http:// or https://")

    def _post(path: str, payload: dict[str, Any], timeout: float) -> Any:
        url = f"{base_url}{path}"
        headers = {"Content-Type": "application/json"}
        if config.supermemory_api_key:
            headers["Authorization"] = f"Bearer {config.supermemory_api_key}"
        data = json.dumps(payload).encode("utf-8")
        request = urllib.request.Request(url, data=data, headers=headers, method="POST")  # noqa: S310
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
                raw_body = response.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            raise BackendError(f"supermemory backend returned HTTP {exc.code}") from None
        except (urllib.error.URLError, OSError):
            raise BackendError("supermemory backend unavailable") from None
        if not raw_body.strip():
            return {}
        try:
            return json.loads(raw_body)
        except json.JSONDecodeError:
            raise BackendError("supermemory backend returned invalid JSON") from None

    return _post


def _extract_result_texts(data: Any) -> list[str]:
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


def get_mcp_tools() -> list[dict[str, Any]]:
    return [
        {
            "name": TOOL_SEARCH,
            "description": (
                "Search the local memory server (supermemory) for durable facts "
                "about the user, past decisions, and previous work."
            ),
            "inputSchema": {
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
                "by createdAt."
            ),
            "inputSchema": {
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
            "inputSchema": {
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


def _run_tool_search(
    args: Mapping[str, Any],
    config: ServerConfig,
    backend_post: BackendPostFn,
) -> tuple[dict[str, Any], bool]:
    query = str(args.get("query") or "").strip()
    if not query:
        return {"ok": False, "error": "query is required"}, True
    try:
        limit = int(args.get("limit") or 5)
    except (TypeError, ValueError):
        limit = 5
    limit = _clamp_int(limit, 1, MAX_LIMIT)
    tag = config.container_tag
    try:
        v4_data = backend_post(
            "/v4/search",
            {"q": query, "containerTag": tag, "limit": limit},
            config.timeout_seconds,
        )
        texts = _extract_result_texts(v4_data)
        if not texts:
            v3_data = backend_post(
                "/v3/search",
                {"q": query, "containerTags": [tag], "limit": limit},
                config.timeout_seconds,
            )
            texts = _extract_result_texts(v3_data)
    except BackendError as exc:
        return {"ok": False, "error": sanitize_text(str(exc), config)}, True
    except Exception:
        return {"ok": False, "error": "supermemory backend unavailable"}, True
    return {"ok": True, "count": len(texts), "results": texts}, False


def _run_tool_list(
    args: Mapping[str, Any],
    config: ServerConfig,
    backend_post: BackendPostFn,
) -> tuple[dict[str, Any], bool]:
    try:
        limit = int(args.get("limit") or 10)
    except (TypeError, ValueError):
        limit = 10
    limit = _clamp_int(limit, 1, MAX_LIMIT)
    try:
        page = int(args.get("page") or 1)
    except (TypeError, ValueError):
        page = 1
    page = max(1, page)
    include_content = bool(args.get("include_content", False))
    try:
        data = backend_post(
            "/v3/documents/list",
            {
                "containerTags": [config.container_tag],
                "limit": limit,
                "page": page,
                "includeContent": include_content,
            },
            config.timeout_seconds,
        )
    except BackendError as exc:
        return {"ok": False, "error": sanitize_text(str(exc), config)}, True
    except Exception:
        return {"ok": False, "error": "supermemory backend unavailable"}, True
    raw_items: Any = None
    if isinstance(data, dict):
        raw_items = data.get("memories")
        if not isinstance(raw_items, list):
            raw_items = data.get("results")
    if not isinstance(raw_items, list):
        raw_items = []
    sorted_items = sorted(
        (m for m in raw_items if isinstance(m, dict)),
        key=lambda m: str(m.get("createdAt") or ""),
        reverse=True,
    )
    items: list[dict[str, Any]] = []
    for entry_raw in sorted_items[:limit]:
        raw_meta = entry_raw.get("metadata")
        meta: dict[str, Any] = raw_meta if isinstance(raw_meta, dict) else {}
        item: dict[str, Any] = {
            "createdAt": entry_raw.get("createdAt"),
            "file_name": meta.get("file_name"),
            "customId": entry_raw.get("customId"),
        }
        if include_content:
            snippet = ""
            for key in _RESULT_KEYS:
                val = entry_raw.get(key)
                if isinstance(val, str) and val.strip():
                    snippet = val.strip()
                    break
            if len(snippet) > LIST_SNIPPET_CHARS:
                snippet = snippet[:LIST_SNIPPET_CHARS].rstrip() + "..."
            item["snippet"] = snippet
        items.append(item)
    return {"ok": True, "count": len(items), "page": page, "items": items}, False


def _run_tool_save(
    args: Mapping[str, Any],
    config: ServerConfig,
    backend_post: BackendPostFn,
) -> tuple[dict[str, Any], bool]:
    content = str(args.get("content") or "").strip()
    if not content:
        return {"ok": False, "error": "content is required"}, True
    payload: dict[str, Any] = {"content": content, "containerTag": config.container_tag}
    custom_id = str(args.get("customId") or "").strip()
    if custom_id:
        payload["customId"] = custom_id
    try:
        backend_post("/v3/documents", payload, config.timeout_seconds)
    except BackendError as exc:
        return {"ok": False, "error": sanitize_text(str(exc), config)}, True
    except Exception:
        return {"ok": False, "error": "supermemory backend unavailable"}, True
    return {"ok": True, "saved": True, "chars": len(content)}, False


class SupermemoryMCPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        config: ServerConfig,
        *,
        oauth_store: OAuthStore | None = None,
        rate_limiter: RateLimiter | None = None,
        backend_post: BackendPostFn | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.config = config
        self.oauth_store = oauth_store or OAuthStore(
            code_ttl_seconds=config.code_ttl_seconds,
            token_ttl_seconds=config.token_ttl_seconds,
            max_code_entries=config.max_code_entries,
            max_token_entries=config.max_token_entries,
            clock=clock,
        )
        self.rate_limiter = rate_limiter or RateLimiter(clock=clock)
        self.backend_post = backend_post or _make_default_backend_post(config)
        super().__init__((config.host, config.port), SupermemoryMCPHandler)


def _parse_basic_auth(header_value: str) -> tuple[str, str] | None:
    if not header_value.lower().startswith("basic "):
        return None
    encoded = header_value[6:].strip()
    try:
        decoded = base64.b64decode(encoded, validate=True).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError):
        return None
    if ":" not in decoded:
        return None
    raw_id, raw_secret = decoded.split(":", 1)
    return urllib.parse.unquote_plus(raw_id), urllib.parse.unquote_plus(raw_secret)


class SupermemoryMCPHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    @property
    def mcp_server(self) -> SupermemoryMCPServer:
        return cast(SupermemoryMCPServer, self.server)

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        # Suppress default access/error logs containing raw request lines or query strings.
        return

    def log_request(self, code: int | str = "-", size: int | str = "-") -> None:
        method = _sanitize_log_field(getattr(self, "command", None) or "-")
        raw_path = getattr(self, "path", None) or "-"
        path_only = _sanitize_log_field(urllib.parse.urlsplit(raw_path).path or "-")
        status = code.value if isinstance(code, HTTPStatus) else code
        sys.stderr.write(f"{method} {path_only} -> {status}\n")
        sys.stderr.flush()

    def _public_base_url(self) -> str:
        srv = self.mcp_server
        header_map = {
            "X-Forwarded-Proto": self.headers.get("X-Forwarded-Proto", ""),
            "Host": self.headers.get("Host", ""),
        }
        return derive_public_base_url(header_map, srv.config.host, srv.server_port)

    def _send_cors_headers(self) -> None:
        for key, value in _CORS_HEADERS:
            self.send_header(key, value)

    def _send_json(
        self,
        status: int,
        payload: dict[str, Any],
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self._send_cors_headers()
        if extra_headers:
            for key, value in extra_headers.items():
                self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def _send_empty(self, status: int, extra_headers: dict[str, str] | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Length", "0")
        self._send_cors_headers()
        if extra_headers:
            for key, value in extra_headers.items():
                self.send_header(key, value)
        self.end_headers()

    def _has_request_body(self) -> bool:
        if self.headers.get_all("Transfer-Encoding"):
            return True
        raw_len = (self.headers.get("Content-Length") or "").strip()
        return bool(raw_len) and raw_len != "0"

    def _read_chunked_body(self) -> bytes | None:
        max_bytes = self.mcp_server.config.max_body_bytes
        max_line_bytes = 8192
        max_trailer_lines = 64
        buf = bytearray()

        def _bad_chunked(description: str) -> None:
            self.close_connection = True
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {"error": "invalid_request", "error_description": description},
            )

        while True:
            size_line = self.rfile.readline(max_line_bytes)
            if not size_line or not size_line.endswith(b"\n"):
                _bad_chunked("Malformed chunked request body")
                return None
            size_token = size_line.rstrip(b"\r\n").split(b";", 1)[0].strip()
            if not size_token or not all(
                48 <= b <= 57 or 65 <= b <= 70 or 97 <= b <= 102 for b in size_token
            ):
                _bad_chunked("Invalid chunk size")
                return None
            try:
                chunk_size = int(size_token, 16)
            except ValueError:
                _bad_chunked("Invalid chunk size")
                return None
            if chunk_size < 0:
                _bad_chunked("Invalid chunk size")
                return None

            if chunk_size == 0:
                for _ in range(max_trailer_lines + 1):
                    trailer = self.rfile.readline(max_line_bytes)
                    if not trailer or not trailer.endswith(b"\n"):
                        _bad_chunked("Malformed chunked trailer")
                        return None
                    if trailer in (b"\r\n", b"\n"):
                        return bytes(buf)
                _bad_chunked("Too many chunked trailer headers")
                return None

            if len(buf) + chunk_size > max_bytes:
                self.close_connection = True
                self._send_json(
                    HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                    {"error": "invalid_request", "error_description": "Request body too large"},
                )
                return None

            remaining = chunk_size
            while remaining > 0:
                piece = self.rfile.read(remaining)
                if not piece:
                    _bad_chunked("Unexpected EOF in chunked body")
                    return None
                buf.extend(piece)
                remaining -= len(piece)

            crlf = bytearray()
            while len(crlf) < 2:
                piece = self.rfile.read(2 - len(crlf))
                if not piece:
                    _bad_chunked("Missing CRLF after chunk data")
                    return None
                crlf.extend(piece)
            if bytes(crlf) != b"\r\n":
                _bad_chunked("Missing CRLF after chunk data")
                return None

    def _read_body(self) -> bytes | None:
        te_headers = self.headers.get_all("Transfer-Encoding") or []
        if te_headers:
            if self.headers.get("Content-Length") is not None:
                self.close_connection = True
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {
                        "error": "invalid_request",
                        "error_description": "Conflicting Transfer-Encoding and Content-Length",
                    },
                )
                return None
            codings = [
                part.strip().lower()
                for header in te_headers
                for part in header.split(",")
                if part.strip()
            ]
            if codings != ["chunked"]:
                self.close_connection = True
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {
                        "error": "invalid_request",
                        "error_description": "Unsupported Transfer-Encoding",
                    },
                )
                return None
            return self._read_chunked_body()

        raw_len = self.headers.get("Content-Length")
        if raw_len is None:
            return b""
        try:
            length = int(raw_len)
        except ValueError:
            self.close_connection = True
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {"error": "invalid_request", "error_description": "Invalid Content-Length"},
            )
            return None
        if length < 0:
            self.close_connection = True
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {"error": "invalid_request", "error_description": "Invalid Content-Length"},
            )
            return None
        if length > self.mcp_server.config.max_body_bytes:
            self.close_connection = True
            self._send_json(
                HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                {"error": "invalid_request", "error_description": "Request body too large"},
            )
            return None
        return self.rfile.read(length) if length > 0 else b""

    def _require_bearer_auth(self, *, send_body: bool = True) -> TokenRecord | None:
        auth_header = self.headers.get("Authorization", "")
        token = ""
        if auth_header.lower().startswith("bearer "):
            token = auth_header[7:].strip()
        record = self.mcp_server.oauth_store.verify_token(token) if token else None
        if record is None:
            if self._has_request_body():
                self.close_connection = True
            base = self._public_base_url()
            extra_headers = {
                "WWW-Authenticate": (
                    f'Bearer resource_metadata="{base}/.well-known/oauth-protected-resource"'
                ),
                "Cache-Control": "no-store",
            }
            if send_body:
                self._send_json(
                    HTTPStatus.UNAUTHORIZED,
                    {"error": "invalid_token", "error_description": "Authentication required"},
                    extra_headers=extra_headers,
                )
            else:
                self._send_empty(HTTPStatus.UNAUTHORIZED, extra_headers=extra_headers)
            return None
        return record

    def _jsonrpc_error(
        self,
        status: int,
        req_id: Any,
        code: int,
        message: str,
    ) -> None:
        self._send_json(
            status,
            {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}},
        )

    def _jsonrpc_result(self, req_id: Any, result: dict[str, Any]) -> None:
        self._send_json(
            HTTPStatus.OK,
            {"jsonrpc": "2.0", "id": req_id, "result": result},
        )

    def do_GET(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path

        if path in (
            "/.well-known/oauth-protected-resource",
            "/.well-known/oauth-protected-resource/mcp",
        ):
            base = self._public_base_url()
            self._send_json(
                HTTPStatus.OK,
                {
                    "resource": f"{base}/mcp",
                    "authorization_servers": [base],
                    "bearer_methods_supported": ["header"],
                    "scopes_supported": [DEFAULT_SCOPE],
                },
            )
            return

        if path in (
            "/.well-known/oauth-authorization-server",
            "/.well-known/oauth-authorization-server/mcp",
            "/.well-known/openid-configuration",
        ):
            base = self._public_base_url()
            self._send_json(
                HTTPStatus.OK,
                {
                    "issuer": base,
                    "authorization_endpoint": f"{base}/oauth/authorize",
                    "token_endpoint": f"{base}/oauth/token",
                    "response_types_supported": ["code"],
                    "grant_types_supported": ["authorization_code"],
                    "token_endpoint_auth_methods_supported": [
                        "client_secret_post",
                        "client_secret_basic",
                    ],
                    "code_challenge_methods_supported": ["S256"],
                    "scopes_supported": [DEFAULT_SCOPE],
                },
            )
            return

        if path == "/oauth/authorize":
            self._handle_oauth_authorize(parsed.query)
            return

        if path == "/mcp":
            if self._require_bearer_auth() is None:
                return
            self._send_empty(
                HTTPStatus.METHOD_NOT_ALLOWED,
                extra_headers={"Allow": "HEAD, POST, DELETE"},
            )
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": "not_found"})

    def do_HEAD(self) -> None:
        path = urllib.parse.urlsplit(self.path).path
        if path in (
            "/.well-known/oauth-protected-resource",
            "/.well-known/oauth-protected-resource/mcp",
            "/.well-known/oauth-authorization-server",
        ):
            self._send_empty(
                HTTPStatus.OK,
                extra_headers={"Content-Type": "application/json"},
            )
            return
        if path == "/mcp":
            if self._require_bearer_auth(send_body=False) is None:
                return
            self._send_empty(
                HTTPStatus.OK,
                extra_headers={
                    "MCP-Protocol-Version": DEFAULT_PROTOCOL_VERSION,
                    "Allow": "HEAD, POST, DELETE",
                },
            )
            return
        self._send_empty(HTTPStatus.NOT_FOUND)

    def do_DELETE(self) -> None:
        path = urllib.parse.urlsplit(self.path).path
        if path == "/mcp":
            if self._require_bearer_auth() is None:
                return
            self._send_empty(HTTPStatus.NO_CONTENT)
            return
        self._send_json(HTTPStatus.NOT_FOUND, {"error": "not_found"})

    def do_OPTIONS(self) -> None:
        path = urllib.parse.urlsplit(self.path).path
        if path == "/mcp" or path.startswith(("/oauth/", "/.well-known/")):
            self._send_empty(HTTPStatus.NO_CONTENT)
            return
        self._send_json(HTTPStatus.NOT_FOUND, {"error": "not_found"})

    def do_POST(self) -> None:
        path = urllib.parse.urlsplit(self.path).path
        if path == "/oauth/token":
            self._handle_oauth_token()
            return
        if path == "/mcp":
            self._handle_mcp_post()
            return
        self._send_json(HTTPStatus.NOT_FOUND, {"error": "not_found"})

    def _client_key(self) -> str:
        header_map = {"X-Forwarded-For": self.headers.get("X-Forwarded-For", "")}
        return _extract_client_key(header_map, self.client_address)

    def _send_rate_limited(self, retry_after: int, description: str) -> None:
        if self._has_request_body():
            self.close_connection = True
        self._send_json(
            HTTPStatus.TOO_MANY_REQUESTS,
            {"error": "temporarily_unavailable", "error_description": description},
            extra_headers={
                "Retry-After": str(max(1, retry_after)),
                "Cache-Control": "no-store",
            },
        )

    def _handle_oauth_authorize(self, query_string: str) -> None:
        cfg = self.mcp_server.config
        source_key = self._client_key()
        retry_after = self.mcp_server.rate_limiter.check_rate(
            "authorize",
            source_key,
            cfg.authorize_rate_limit,
            cfg.rate_window_seconds,
        )
        if retry_after is not None:
            self._send_rate_limited(retry_after, "Too many authorization requests")
            return

        qs = urllib.parse.parse_qs(query_string, keep_blank_values=False)

        def _first(key: str) -> str:
            vals = qs.get(key)
            return vals[0] if vals else ""

        response_type = _first("response_type")
        client_id = _first("client_id")
        redirect_uri = _first("redirect_uri")
        code_challenge = _first("code_challenge")
        code_challenge_method = _first("code_challenge_method")
        scope = _first("scope") or DEFAULT_SCOPE
        state = _first("state")

        if response_type != "code":
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {"error": "invalid_request", "error_description": "response_type must be code"},
                extra_headers={"Cache-Control": "no-store"},
            )
            return
        if not client_id or not hmac.compare_digest(client_id, cfg.oauth_client_id):
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {"error": "invalid_request", "error_description": "Unknown client_id"},
                extra_headers={"Cache-Control": "no-store"},
            )
            return
        if not _is_valid_redirect_uri(redirect_uri):
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {"error": "invalid_request", "error_description": "Invalid redirect_uri"},
                extra_headers={"Cache-Control": "no-store"},
            )
            return
        if code_challenge_method != "S256" or not _CODE_CHALLENGE_RE.match(code_challenge):
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {
                    "error": "invalid_request",
                    "error_description": "PKCE S256 code_challenge required",
                },
                extra_headers={"Cache-Control": "no-store"},
            )
            return

        code = self.mcp_server.oauth_store.issue_code(
            client_id=client_id,
            redirect_uri=redirect_uri,
            code_challenge=code_challenge,
            scope=scope,
        )
        if code is None:
            self._send_rate_limited(
                cfg.code_ttl_seconds,
                "Too many pending authorization requests",
            )
            return
        redirect_params = {"code": code}
        if state:
            redirect_params["state"] = state
        location = _append_query_params(redirect_uri, redirect_params)
        self._send_empty(
            HTTPStatus.FOUND,
            extra_headers={"Location": location, "Cache-Control": "no-store"},
        )

    def _handle_oauth_token(self) -> None:
        cfg = self.mcp_server.config
        source_key = self._client_key()
        limiter = self.mcp_server.rate_limiter
        lockout_retry = limiter.check_lockout(source_key)
        if lockout_retry is not None:
            self._send_rate_limited(lockout_retry, "Too many failed token attempts")
            return
        rate_retry = limiter.check_rate(
            "token",
            source_key,
            cfg.token_rate_limit,
            cfg.rate_window_seconds,
        )
        if rate_retry is not None:
            self._send_rate_limited(rate_retry, "Too many token requests")
            return

        raw_body = self._read_body()
        if raw_body is None:
            return
        content_type = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        params: dict[str, str] = {}
        try:
            body_text = raw_body.decode("utf-8")
        except UnicodeDecodeError:
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {"error": "invalid_request", "error_description": "Invalid UTF-8 body"},
                extra_headers={"Cache-Control": "no-store"},
            )
            return

        if content_type == "application/json":
            try:
                parsed_json = json.loads(body_text or "{}")
            except json.JSONDecodeError:
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {"error": "invalid_request", "error_description": "Invalid JSON body"},
                    extra_headers={"Cache-Control": "no-store"},
                )
                return
            if not isinstance(parsed_json, dict):
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {"error": "invalid_request", "error_description": "Expected JSON object"},
                    extra_headers={"Cache-Control": "no-store"},
                )
                return
            for key, val in parsed_json.items():
                if isinstance(val, str):
                    params[str(key)] = val
        else:
            parsed_form = urllib.parse.parse_qs(body_text, keep_blank_values=True)
            for key, vals in parsed_form.items():
                if vals:
                    params[key] = vals[0]

        auth_header = self.headers.get("Authorization", "")
        basic_creds: tuple[str, str] | None = None
        if auth_header:
            if not auth_header.lower().startswith("basic "):
                self._send_invalid_client(source_key)
                return
            basic_creds = _parse_basic_auth(auth_header)
            if basic_creds is None:
                self._send_invalid_client(source_key)
                return

        body_client_id = params.get("client_id", "")
        body_client_secret = params.get("client_secret", "")

        if basic_creds is not None:
            client_id, client_secret = basic_creds
            if body_client_id and not hmac.compare_digest(body_client_id, client_id):
                self._send_invalid_client(source_key)
                return
            if body_client_secret and not hmac.compare_digest(body_client_secret, client_secret):
                self._send_invalid_client(source_key)
                return
        else:
            client_id = body_client_id
            client_secret = body_client_secret

        valid_id = bool(client_id) and hmac.compare_digest(client_id, cfg.oauth_client_id)
        valid_secret = bool(client_secret) and hmac.compare_digest(
            client_secret, cfg.oauth_client_secret
        )
        if not (valid_id and valid_secret):
            self._send_invalid_client(source_key)
            return

        if params.get("grant_type") != "authorization_code":
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {
                    "error": "unsupported_grant_type",
                    "error_description": "Only authorization_code is supported",
                },
                extra_headers={"Cache-Control": "no-store"},
            )
            return

        code = params.get("code", "")
        redirect_uri = params.get("redirect_uri", "")
        code_verifier = params.get("code_verifier", "")
        if not code or not _CODE_VERIFIER_RE.match(code_verifier):
            self._record_token_failure(source_key)
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {"error": "invalid_grant", "error_description": "Invalid authorization grant"},
                extra_headers={"Cache-Control": "no-store"},
            )
            return

        record = self.mcp_server.oauth_store.consume_code(code)
        if (
            record is None
            or not hmac.compare_digest(record.client_id, client_id)
            or not hmac.compare_digest(record.redirect_uri, redirect_uri)
        ):
            self._record_token_failure(source_key)
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {"error": "invalid_grant", "error_description": "Invalid authorization grant"},
                extra_headers={"Cache-Control": "no-store"},
            )
            return

        computed_challenge = _pkce_s256_challenge(code_verifier)
        if not hmac.compare_digest(computed_challenge, record.code_challenge):
            self._record_token_failure(source_key)
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {"error": "invalid_grant", "error_description": "PKCE verification failed"},
                extra_headers={"Cache-Control": "no-store"},
            )
            return

        limiter.reset_token_failures(source_key)
        access_token, expires_in = self.mcp_server.oauth_store.issue_token(
            client_id=client_id,
            scope=record.scope,
        )
        self._send_json(
            HTTPStatus.OK,
            {
                "access_token": access_token,
                "token_type": "Bearer",
                "expires_in": expires_in,
                "scope": record.scope,
            },
            extra_headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
        )

    def _record_token_failure(self, source_key: str) -> None:
        cfg = self.mcp_server.config
        self.mcp_server.rate_limiter.record_token_failure(
            source_key,
            cfg.token_failure_threshold,
            cfg.token_backoff_base_seconds,
            cfg.token_backoff_max_seconds,
        )

    def _send_invalid_client(self, source_key: str) -> None:
        self._record_token_failure(source_key)
        self._send_json(
            HTTPStatus.UNAUTHORIZED,
            {"error": "invalid_client", "error_description": "Invalid client credentials"},
            extra_headers={"WWW-Authenticate": "Basic", "Cache-Control": "no-store"},
        )

    def _handle_mcp_post(self) -> None:
        if self._require_bearer_auth() is None:
            return
        raw_body = self._read_body()
        if raw_body is None:
            return
        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._jsonrpc_error(HTTPStatus.BAD_REQUEST, None, -32700, "Parse error")
            return
        if not isinstance(payload, dict) or payload.get("jsonrpc") != "2.0":
            self._jsonrpc_error(HTTPStatus.BAD_REQUEST, None, -32600, "Invalid Request")
            return
        if "method" not in payload and ("result" in payload or "error" in payload):
            self._send_empty(HTTPStatus.ACCEPTED)
            return
        method = payload.get("method")
        if not isinstance(method, str) or not method:
            self._jsonrpc_error(
                HTTPStatus.BAD_REQUEST, payload.get("id"), -32600, "Invalid Request"
            )
            return

        has_id = "id" in payload
        req_id = payload.get("id")
        if not has_id:
            self._send_empty(HTTPStatus.ACCEPTED)
            return

        params = payload.get("params")
        if params is not None and not isinstance(params, dict):
            self._jsonrpc_error(HTTPStatus.OK, req_id, -32602, "Invalid params")
            return
        params_dict: dict[str, Any] = params if isinstance(params, dict) else {}

        if method == "ping":
            self._jsonrpc_result(req_id, {})
            return

        if method == "initialize":
            requested = str(params_dict.get("protocolVersion") or "")
            protocol_version = (
                requested if requested in SUPPORTED_PROTOCOL_VERSIONS else DEFAULT_PROTOCOL_VERSION
            )
            self._jsonrpc_result(
                req_id,
                {
                    "protocolVersion": protocol_version,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": "supermemory-remote-mcp", "version": "0.1.0"},
                },
            )
            return

        if method == "tools/list":
            self._jsonrpc_result(req_id, {"tools": get_mcp_tools()})
            return

        if method == "tools/call":
            tool_name = str(params_dict.get("name") or "")
            arguments = params_dict.get("arguments")
            if arguments is None:
                args_dict: dict[str, Any] = {}
            elif isinstance(arguments, dict):
                args_dict = arguments
            else:
                self._jsonrpc_error(HTTPStatus.OK, req_id, -32602, "arguments must be an object")
                return

            srv = self.mcp_server
            if tool_name == TOOL_SEARCH:
                result_obj, is_error = _run_tool_search(args_dict, srv.config, srv.backend_post)
            elif tool_name == TOOL_LIST:
                result_obj, is_error = _run_tool_list(args_dict, srv.config, srv.backend_post)
            elif tool_name == TOOL_SAVE:
                result_obj, is_error = _run_tool_save(args_dict, srv.config, srv.backend_post)
            else:
                self._jsonrpc_error(HTTPStatus.OK, req_id, -32602, f"Unknown tool: {tool_name}")
                return

            self._jsonrpc_result(
                req_id,
                {
                    "content": [{"type": "text", "text": json.dumps(result_obj)}],
                    "isError": is_error,
                },
            )
            return

        self._jsonrpc_error(HTTPStatus.OK, req_id, -32601, f"Method not found: {method}")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Supermemory Remote MCP Streamable HTTP bridge")
    parser.add_argument("--host", default=None, help="Bind host (default: env or 127.0.0.1)")
    parser.add_argument("--port", type=int, default=None, help="Bind port (default: env or 6768)")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    base_cfg = load_config_from_env()
    config = ServerConfig(
        host=args.host if args.host is not None else base_cfg.host,
        port=args.port if args.port is not None else base_cfg.port,
        supermemory_base_url=base_cfg.supermemory_base_url,
        container_tag=base_cfg.container_tag,
        supermemory_api_key=base_cfg.supermemory_api_key,
        oauth_client_id=base_cfg.oauth_client_id,
        oauth_client_secret=base_cfg.oauth_client_secret,
        token_ttl_seconds=base_cfg.token_ttl_seconds,
        code_ttl_seconds=base_cfg.code_ttl_seconds,
    )
    if not config.oauth_client_id or not config.oauth_client_secret:
        print(
            "ERROR: SUPERMEMORY_MCP_OAUTH_CLIENT_ID and SUPERMEMORY_MCP_OAUTH_CLIENT_SECRET "
            "must be set",
            file=sys.stderr,
        )
        return 1
    if not config.supermemory_base_url.startswith(("http://", "https://")):
        print("ERROR: SUPERMEMORY_BASE_URL must start with http:// or https://", file=sys.stderr)
        return 1

    server = SupermemoryMCPServer(config)
    print(f"supermemory-mcp-http listening on {config.host}:{config.port}", file=sys.stderr)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
