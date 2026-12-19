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
import importlib.util
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

# Support direct script loading (e.g. tests via importlib) when PYTHONPATH is not set.
if importlib.util.find_spec("mcp_http_core") is None:
    _SCRIPT_DIR = str(Path(__file__).resolve().parent)
    if _SCRIPT_DIR not in sys.path:
        sys.path.insert(0, _SCRIPT_DIR)

from mcp_http_core import (  # noqa: E402
    DEFAULT_PROTOCOL_VERSION,
    DEFAULT_SCOPE,
    SUPPORTED_PROTOCOL_VERSIONS,
    BaseMCPHandler,
    BaseMCPServer,
    MCPHttpConfig,
    OAuthStore,
    RateLimiter,
    _clamp_int,
    _parse_int_env,
    derive_public_base_url,
    sanitize_secrets,
)

__all__ = [
    "BackendError",
    "DEFAULT_PROTOCOL_VERSION",
    "DEFAULT_SCOPE",
    "OAuthStore",
    "RateLimiter",
    "SUPPORTED_PROTOCOL_VERSIONS",
    "ServerConfig",
    "SupermemoryMCPHandler",
    "SupermemoryMCPServer",
    "_make_default_backend_post",
    "derive_public_base_url",
    "get_mcp_tools",
    "load_config_from_env",
    "main",
    "parse_args",
    "sanitize_text",
]

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 6768
DEFAULT_SUPERMEMORY_BASE_URL = "http://127.0.0.1:6767"
DEFAULT_CONTAINER_TAG = "drive-ai-memory"

TOOL_SEARCH = "supermemory_search"
TOOL_LIST = "supermemory_list"
TOOL_SAVE = "supermemory_save"
LIST_SNIPPET_CHARS = 240
MAX_LIMIT = 20
_RESULT_KEYS = ("content", "text", "memory", "chunk_text", "chunk")

BackendPostFn = Callable[[str, dict[str, Any], float], Any]
UpstreamRpcFn = Callable[[dict[str, Any], float], dict[str, Any]]


@dataclass(frozen=True)
class ServerConfig(MCPHttpConfig):
    supermemory_base_url: str = DEFAULT_SUPERMEMORY_BASE_URL
    container_tag: str = DEFAULT_CONTAINER_TAG
    supermemory_api_key: str = ""
    timeout_seconds: float = 10.0
    wsl_swe_upstream_url: str = ""
    wsl_swe_internal_token: str = ""


def _parse_extra_subpath_discovery(raw: str) -> tuple[tuple[str, str], ...]:
    entries: list[tuple[str, str]] = []
    for item in raw.split(","):
        part = item.strip()
        if not part:
            continue
        if ":" in part:
            subpath, scope = part.split(":", 1)
            entries.append((subpath.strip(), scope.strip() or DEFAULT_SCOPE))
        else:
            entries.append((part, DEFAULT_SCOPE))
    return tuple(entries)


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
        extra_subpath_discovery=_parse_extra_subpath_discovery(
            os.environ.get("SUPERMEMORY_MCP_EXTRA_SUBPATH_DISCOVERY") or ""
        ),
        wsl_swe_upstream_url=(os.environ.get("WSL_SWE_MCP_UPSTREAM_URL") or "").strip(),
        wsl_swe_internal_token=(os.environ.get("WSL_SWE_MCP_INTERNAL_TOKEN") or "").strip(),
    )


def sanitize_text(text: str, config: ServerConfig) -> str:
    """Redact configured secrets from any text before emitting responses or logs."""
    return sanitize_secrets(
        text,
        (
            config.supermemory_api_key,
            config.oauth_client_secret,
            config.oauth_client_id,
            config.internal_bearer_token,
            config.wsl_swe_internal_token,
        ),
    )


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


def _validate_loopback_upstream_url(raw_url: str) -> str:
    """Accept only plain HTTP loopback URLs without embedded credentials."""
    url = raw_url.strip()
    if not url:
        return ""
    parsed = urllib.parse.urlsplit(url)
    if (
        parsed.scheme != "http"
        or parsed.hostname not in ("127.0.0.1", "localhost", "::1")
        or parsed.username is not None
        or parsed.password is not None
    ):
        return ""
    return url


def _make_default_upstream_rpc(url: str, internal_token: str) -> UpstreamRpcFn:
    def _rpc(payload: dict[str, Any], timeout: float) -> dict[str, Any]:
        headers = {"Content-Type": "application/json"}
        if internal_token:
            headers["Authorization"] = f"Bearer {internal_token}"
        data = json.dumps(payload).encode("utf-8")
        request = urllib.request.Request(url, data=data, headers=headers, method="POST")  # noqa: S310
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
                raw_body = response.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            raise BackendError(f"wsl_swe upstream returned HTTP {exc.code}") from None
        except (urllib.error.URLError, OSError, TimeoutError):
            raise BackendError("wsl_swe upstream unavailable") from None
        try:
            parsed = json.loads(raw_body)
        except json.JSONDecodeError:
            raise BackendError("wsl_swe upstream returned invalid JSON") from None
        if not isinstance(parsed, dict):
            raise BackendError("wsl_swe upstream returned invalid payload")
        return parsed

    return _rpc


def _sanitize_content(content: list[Any], config: ServerConfig) -> list[Any]:
    sanitized: list[Any] = []
    for item in content:
        if isinstance(item, dict):
            sanitized.append(
                {
                    k: (sanitize_text(v, config) if isinstance(v, str) else v)
                    for k, v in item.items()
                }
            )
        elif isinstance(item, str):
            sanitized.append(sanitize_text(item, config))
        else:
            sanitized.append(item)
    return sanitized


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


class SupermemoryMCPHandler(BaseMCPHandler):
    pass


class SupermemoryMCPServer(BaseMCPServer):
    def __init__(
        self,
        config: ServerConfig,
        *,
        oauth_store: OAuthStore | None = None,
        rate_limiter: RateLimiter | None = None,
        backend_post: BackendPostFn | None = None,
        upstream_rpc: UpstreamRpcFn | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._sm_config = config
        self.backend_post = backend_post or _make_default_backend_post(config)
        self.upstream_rpc: UpstreamRpcFn | None
        if config.wsl_swe_upstream_url.strip():
            valid_url = _validate_loopback_upstream_url(config.wsl_swe_upstream_url)
            if not valid_url:
                print(
                    "WARNING: ignoring non-loopback or invalid WSL_SWE_MCP_UPSTREAM_URL",
                    file=sys.stderr,
                )
                self.upstream_rpc = None
            else:
                self.upstream_rpc = upstream_rpc or _make_default_upstream_rpc(
                    valid_url,
                    config.wsl_swe_internal_token,
                )
        else:
            self.upstream_rpc = upstream_rpc
        super().__init__(
            config,
            handler_class=SupermemoryMCPHandler,
            oauth_store=oauth_store,
            rate_limiter=rate_limiter,
            clock=clock,
            server_name="supermemory-remote-mcp",
            server_version="0.1.0",
        )

    def get_mcp_tools(self) -> list[dict[str, Any]]:
        tools = list(get_mcp_tools())
        seen = {
            t["name"]
            for t in tools
            if isinstance(t, dict) and isinstance(t.get("name"), str)
        }
        if self.upstream_rpc is not None:
            try:
                resp = self.upstream_rpc(
                    {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                    5.0,
                )
            except Exception:
                return tools
            if (
                isinstance(resp, dict)
                and "error" not in resp
                and isinstance(resp.get("result"), dict)
                and isinstance(resp["result"].get("tools"), list)
            ):
                for tool in resp["result"]["tools"]:
                    if (
                        isinstance(tool, dict)
                        and isinstance(tool.get("name"), str)
                        and tool["name"].startswith("swe_")
                        and tool["name"] not in seen
                    ):
                        tools.append(tool)
                        seen.add(tool["name"])
        return tools

    def call_mcp_tool(
        self,
        tool_name: str,
        arguments: dict[str, Any],
    ) -> tuple[dict[str, Any], bool] | None:
        if tool_name == TOOL_SEARCH:
            return _run_tool_search(arguments, self._sm_config, self.backend_post)
        if tool_name == TOOL_LIST:
            return _run_tool_list(arguments, self._sm_config, self.backend_post)
        if tool_name == TOOL_SAVE:
            return _run_tool_save(arguments, self._sm_config, self.backend_post)
        if tool_name.startswith("swe_") and self.upstream_rpc is not None:
            try:
                resp = self.upstream_rpc(
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "tools/call",
                        "params": {"name": tool_name, "arguments": arguments},
                    },
                    130.0,
                )
            except Exception:
                return {"ok": False, "error": "wsl_swe upstream unavailable"}, True
            if not isinstance(resp, dict) or "error" in resp:
                return {"ok": False, "error": "wsl_swe upstream unavailable"}, True
            result = resp.get("result")
            if not isinstance(result, dict) or not isinstance(result.get("content"), list):
                return {"ok": False, "error": "wsl_swe upstream unavailable"}, True
            sanitized_content = _sanitize_content(result["content"], self._sm_config)
            is_error = bool(result.get("isError", False))
            return {"content": sanitized_content, "isError": is_error}, is_error
        return None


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
        timeout_seconds=base_cfg.timeout_seconds,
        oauth_client_id=base_cfg.oauth_client_id,
        oauth_client_secret=base_cfg.oauth_client_secret,
        token_ttl_seconds=base_cfg.token_ttl_seconds,
        code_ttl_seconds=base_cfg.code_ttl_seconds,
        extra_subpath_discovery=base_cfg.extra_subpath_discovery,
        default_scope=base_cfg.default_scope,
        internal_bearer_token=base_cfg.internal_bearer_token,
        wsl_swe_upstream_url=base_cfg.wsl_swe_upstream_url,
        wsl_swe_internal_token=base_cfg.wsl_swe_internal_token,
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
