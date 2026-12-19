"""Reusable stdlib-only OAuth 2.1 (PKCE S256) + Streamable HTTP MCP core.

Provides subpath-aware discovery (RFC 8414 / RFC 9728), PKCE S256 auth-code
and token endpoints, per-source sliding-window rate limiting with backoff
lockout, HTTP/1.1 chunked Transfer-Encoding decoding, keep-alive desync guards,
and JSON-RPC 2.0 MCP dispatch.

Stdlib-only (Python 3.12+); zero external packages required.
"""

from __future__ import annotations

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
import urllib.parse
from collections import OrderedDict, deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, cast

DEFAULT_SCOPE = "mcp:tools"
DEFAULT_PROTOCOL_VERSION = "2025-03-26"
SUPPORTED_PROTOCOL_VERSIONS = frozenset({"2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25"})

_CODE_CHALLENGE_RE = re.compile(r"^[A-Za-z0-9_-]{43,128}$")
_CODE_VERIFIER_RE = re.compile(r"^[A-Za-z0-9._~-]{43,128}$")
_BASE_PATH_SEGMENT_RE = re.compile(r"^[A-Za-z0-9._~-]+$")
_FORBIDDEN_HOST_CHARS = frozenset(" \t\r\n/@\\?#")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")
_GLOBAL_BUCKET_KEY = "__global__"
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


def _sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _pkce_s256_challenge(code_verifier: str) -> str:
    digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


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


def _extract_client_key(headers: Mapping[str, str], client_address: tuple[Any, ...]) -> str:
    """Derive a rate-limit source key from X-Forwarded-For or peer address."""
    raw_xff = headers.get("X-Forwarded-For", "")
    if raw_xff:
        first = raw_xff.split(",", 1)[0].strip()
        if first:
            return first[:128]
    return str(client_address[0])[:128] if client_address else "unknown"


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


def sanitize_secrets(text: str, secrets_values: tuple[str, ...]) -> str:
    """Redact configured secrets from any text before emitting responses or logs."""
    result = text
    for secret_val in secrets_values:
        if secret_val:
            result = result.replace(secret_val, "[REDACTED]")
    return result


def normalize_base_path(raw: str) -> str:
    """Normalize an optional URL mount prefix to '' or '/<seg>[/<seg>...]'.

    Rejects whitespace, control characters, query strings, fragments, backslashes,
    empty internal segments ('//'), dot segments, and non-unreserved characters.
    """
    if not isinstance(raw, str):
        raise ValueError("base_path must be a string")
    if (
        any(ch.isspace() for ch in raw)
        or _CONTROL_CHARS_RE.search(raw)
        or any(ch in raw for ch in ("?", "#", "\\"))
        or "//" in raw
    ):
        raise ValueError(f"Invalid base_path: {raw!r}")
    if raw in ("", "/"):
        return ""
    trimmed = raw.strip("/")
    if not trimmed:
        return ""
    segments = trimmed.split("/")
    for seg in segments:
        if not seg or seg in (".", "..") or not _BASE_PATH_SEGMENT_RE.match(seg):
            raise ValueError(f"Invalid base_path segment: {seg!r}")
    return "/" + "/".join(segments)


@dataclass(frozen=True)
class MCPHttpConfig:
    host: str = "127.0.0.1"
    port: int = 6768
    base_path: str = ""
    oauth_client_id: str = ""
    oauth_client_secret: str = ""
    token_ttl_seconds: int = 3600
    code_ttl_seconds: int = 300
    max_body_bytes: int = 1_048_576
    max_code_entries: int = 64
    max_token_entries: int = 1024
    authorize_rate_limit: int = 20
    token_rate_limit: int = 20
    rate_window_seconds: float = 60.0
    token_failure_threshold: int = 5
    token_backoff_base_seconds: float = 5.0
    token_backoff_max_seconds: float = 300.0
    extra_subpath_discovery: tuple[tuple[str, str], ...] = ()
    default_scope: str = DEFAULT_SCOPE
    internal_bearer_token: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "base_path", normalize_base_path(self.base_path))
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
        normalized_extra: list[tuple[str, str]] = []
        for entry in self.extra_subpath_discovery:
            if not isinstance(entry, tuple) or len(entry) != 2:
                raise ValueError(
                    f"extra_subpath_discovery entries must be (subpath, scope) tuples: {entry!r}"
                )
            raw_subpath, raw_scope = entry
            subpath = normalize_base_path(raw_subpath)
            if not subpath:
                raise ValueError("extra_subpath_discovery subpath must be non-empty")
            if not isinstance(raw_scope, str):
                raise ValueError(f"extra_subpath_discovery scope must be a string: {raw_scope!r}")
            scope = raw_scope.strip() or DEFAULT_SCOPE
            normalized_extra.append((subpath, scope))
        object.__setattr__(self, "extra_subpath_discovery", tuple(normalized_extra))
        object.__setattr__(
            self,
            "default_scope",
            (self.default_scope or "").strip() or DEFAULT_SCOPE,
        )

    def secret_values(self) -> tuple[str, ...]:
        """Return configured secret values that must never be emitted in responses or logs."""
        return (
            self.oauth_client_secret,
            self.oauth_client_id,
            self.internal_bearer_token,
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


class BaseMCPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        config: MCPHttpConfig,
        *,
        handler_class: type[BaseMCPHandler] | None = None,
        oauth_store: OAuthStore | None = None,
        rate_limiter: RateLimiter | None = None,
        clock: Callable[[], float] = time.monotonic,
        tools_provider: Callable[[], list[dict[str, Any]]] | None = None,
        tool_caller: Callable[[str, dict[str, Any]], tuple[dict[str, Any], bool] | None]
        | None = None,
        server_name: str = "mcp-http-server",
        server_version: str = "0.1.0",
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
        self._tools_provider = tools_provider
        self._tool_caller = tool_caller
        self._server_name = server_name
        self._server_version = server_version
        super().__init__((config.host, config.port), handler_class or BaseMCPHandler)

    def get_mcp_tools(self) -> list[dict[str, Any]]:
        if self._tools_provider is not None:
            return self._tools_provider()
        return []

    def call_mcp_tool(
        self,
        tool_name: str,
        arguments: dict[str, Any],
    ) -> tuple[dict[str, Any], bool] | None:
        if self._tool_caller is not None:
            return self._tool_caller(tool_name, arguments)
        return None

    def server_info(self) -> dict[str, str]:
        return {"name": self._server_name, "version": self._server_version}


class BaseMCPHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    @property
    def mcp_server(self) -> BaseMCPServer:
        return cast(BaseMCPServer, self.server)

    def _base_path(self) -> str:
        return self.mcp_server.config.base_path

    def _mcp_path(self) -> str:
        return f"{self._base_path()}/mcp"

    def _authorize_path(self) -> str:
        return f"{self._base_path()}/oauth/authorize"

    def _token_path(self) -> str:
        return f"{self._base_path()}/oauth/token"

    # ADR D-91: Tailscale Funnel `--set-path <base_path>` strips the prefix before
    # forwarding to loopback, so non-empty base_path servers intentionally accept both
    # prefixed and stripped paths behind identical OAuth 2.1 PKCE S256 / Bearer checks.
    def _mcp_paths(self) -> frozenset[str]:
        bp = self._base_path()
        return frozenset({f"{bp}/mcp", "/mcp"}) if bp else frozenset({"/mcp"})

    def _authorize_paths(self) -> frozenset[str]:
        bp = self._base_path()
        return (
            frozenset({f"{bp}/oauth/authorize", "/oauth/authorize"})
            if bp
            else frozenset({"/oauth/authorize"})
        )

    def _token_paths(self) -> frozenset[str]:
        bp = self._base_path()
        return (
            frozenset({f"{bp}/oauth/token", "/oauth/token"})
            if bp
            else frozenset({"/oauth/token"})
        )

    def _protected_resource_paths(self) -> frozenset[str]:
        bp = self._base_path()
        paths = {
            f"/.well-known/oauth-protected-resource{bp}/mcp",
            f"{bp}/.well-known/oauth-protected-resource",
        }
        if bp:
            paths.update(
                {
                    f"{bp}/.well-known/oauth-protected-resource/mcp",
                    "/.well-known/oauth-protected-resource",
                    "/.well-known/oauth-protected-resource/mcp",
                }
            )
        return frozenset(paths)

    def _auth_server_paths(self) -> frozenset[str]:
        bp = self._base_path()
        paths = {
            f"{bp}/.well-known/oauth-authorization-server",
            f"{bp}/.well-known/oauth-authorization-server/mcp",
            f"{bp}/.well-known/openid-configuration",
        }
        if bp:
            paths.update(
                {
                    f"/.well-known/oauth-authorization-server{bp}",
                    f"/.well-known/openid-configuration{bp}",
                    "/.well-known/oauth-authorization-server",
                    "/.well-known/oauth-authorization-server/mcp",
                    "/.well-known/openid-configuration",
                }
            )
        return frozenset(paths)

    def _protected_resource_metadata(self, subpath: str, scope: str) -> dict[str, Any]:
        base = self._public_base_url()
        return {
            "resource": f"{base}{subpath}/mcp",
            "authorization_servers": [f"{base}{subpath}"],
            "bearer_methods_supported": ["header"],
            "scopes_supported": [scope],
        }

    def _auth_server_metadata(self, subpath: str, scope: str) -> dict[str, Any]:
        base = self._public_base_url()
        return {
            "issuer": f"{base}{subpath}",
            "authorization_endpoint": f"{base}{subpath}/oauth/authorize",
            "token_endpoint": f"{base}{subpath}/oauth/token",
            "response_types_supported": ["code"],
            "grant_types_supported": ["authorization_code"],
            "token_endpoint_auth_methods_supported": [
                "client_secret_post",
                "client_secret_basic",
            ],
            "code_challenge_methods_supported": ["S256"],
            "scopes_supported": [scope],
        }

    def _lookup_extra_subpath_discovery(self, path: str) -> tuple[str, str, str] | None:
        for subpath, scope in self.mcp_server.config.extra_subpath_discovery:
            if path == f"/.well-known/oauth-protected-resource{subpath}/mcp":
                return ("protected_resource", subpath, scope)
            if path in (
                f"/.well-known/oauth-authorization-server{subpath}",
                f"/.well-known/openid-configuration{subpath}",
            ):
                return ("auth_server", subpath, scope)
        return None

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
            cfg = self.mcp_server.config
            peer_ip = self.client_address[0] if self.client_address else ""
            if (
                token
                and cfg.internal_bearer_token
                and peer_ip in ("127.0.0.1", "::1")
                and self.headers.get("X-Forwarded-For") is None
                and hmac.compare_digest(
                    token.encode("utf-8"),
                    cfg.internal_bearer_token.encode("utf-8"),
                )
            ):
                return TokenRecord(
                    client_id="internal-loopback",
                    scope=cfg.default_scope,
                    expires_at=float("inf"),
                )
        if record is None:
            if self._has_request_body():
                self.close_connection = True
            base = self._public_base_url()
            bp = self._base_path()
            metadata_url = (
                f"{base}/.well-known/oauth-protected-resource"
                if not bp
                else f"{base}{bp}/.well-known/oauth-protected-resource"
            )
            extra_headers = {
                "WWW-Authenticate": f'Bearer resource_metadata="{metadata_url}"',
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
        bp = self._base_path()

        if path in self._protected_resource_paths():
            self._send_json(
                HTTPStatus.OK,
                self._protected_resource_metadata(bp, DEFAULT_SCOPE),
            )
            return

        if path in self._auth_server_paths():
            self._send_json(
                HTTPStatus.OK,
                self._auth_server_metadata(bp, DEFAULT_SCOPE),
            )
            return

        extra = self._lookup_extra_subpath_discovery(path)
        if extra is not None:
            kind, subpath, scope = extra
            payload = (
                self._protected_resource_metadata(subpath, scope)
                if kind == "protected_resource"
                else self._auth_server_metadata(subpath, scope)
            )
            self._send_json(HTTPStatus.OK, payload)
            return

        if path in self._authorize_paths():
            self._handle_oauth_authorize(parsed.query)
            return

        if path in self._mcp_paths():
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
        if (
            path in self._protected_resource_paths()
            or path in self._auth_server_paths()
            or self._lookup_extra_subpath_discovery(path) is not None
        ):
            self._send_empty(
                HTTPStatus.OK,
                extra_headers={"Content-Type": "application/json"},
            )
            return
        if path in self._mcp_paths():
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
        if path in self._mcp_paths():
            if self._require_bearer_auth() is None:
                return
            self._send_empty(HTTPStatus.NO_CONTENT)
            return
        self._send_json(HTTPStatus.NOT_FOUND, {"error": "not_found"})

    def do_OPTIONS(self) -> None:
        path = urllib.parse.urlsplit(self.path).path
        bp = self._base_path()
        prefixes = (
            (f"{bp}/oauth/", f"{bp}/.well-known/", "/oauth/", "/.well-known/")
            if bp
            else ("/oauth/", "/.well-known/")
        )
        if (
            path in self._mcp_paths()
            or path in self._authorize_paths()
            or path in self._token_paths()
            or path in self._protected_resource_paths()
            or path in self._auth_server_paths()
            or self._lookup_extra_subpath_discovery(path) is not None
            or path.startswith(prefixes)
        ):
            self._send_empty(HTTPStatus.NO_CONTENT)
            return
        self._send_json(HTTPStatus.NOT_FOUND, {"error": "not_found"})

    def do_POST(self) -> None:
        path = urllib.parse.urlsplit(self.path).path
        if path in self._token_paths():
            self._handle_oauth_token()
            return
        if path in self._mcp_paths():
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
                    "serverInfo": self.mcp_server.server_info(),
                },
            )
            return

        if method == "tools/list":
            self._jsonrpc_result(req_id, {"tools": self.mcp_server.get_mcp_tools()})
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

            tool_outcome = self.mcp_server.call_mcp_tool(tool_name, args_dict)
            if tool_outcome is None:
                self._jsonrpc_error(HTTPStatus.OK, req_id, -32602, f"Unknown tool: {tool_name}")
                return
            result_obj, is_error = tool_outcome
            if (
                isinstance(result_obj, dict)
                and isinstance(result_obj.get("content"), list)
                and set(result_obj.keys()) <= {"content", "isError"}
            ):
                self._jsonrpc_result(
                    req_id,
                    {
                        "content": result_obj["content"],
                        "isError": bool(result_obj.get("isError", is_error)),
                    },
                )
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
