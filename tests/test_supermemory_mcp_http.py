"""Unit tests for scripts/supermemory_mcp_http.py (OAuth 2.1 + Streamable HTTP MCP)."""

from __future__ import annotations

import base64
import hashlib
import http.client
import importlib.util
import io
import json
import subprocess
import sys
import threading
import unittest
import urllib.error
import urllib.parse
from pathlib import Path
from typing import Any
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT_PATH = REPO_ROOT / "scripts" / "supermemory_mcp_http.py"

_TEST_CLIENT_ID = "client-fixture-id"
_TEST_CLIENT_VALUE = "client-fixture-value-0001"
_TEST_BACKEND_KEY = "backend-fixture-key-0001"
_TEST_HOST = "mcp.example.invalid"
_TEST_REDIRECT = "https://client.example.invalid/oauth/callback"
_TEST_VERIFIER = "a" * 64
_TEST_CHALLENGE = (
    base64.urlsafe_b64encode(hashlib.sha256(_TEST_VERIFIER.encode("ascii")).digest())
    .rstrip(b"=")
    .decode("ascii")
)


def _load_module() -> Any:
    spec = importlib.util.spec_from_file_location("supermemory_mcp_http", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


class FakeClock:
    """Thread-safe deterministic monotonic clock for OAuth expiry and rate-limit tests."""

    def __init__(self, start: float = 1000.0) -> None:
        self._lock = threading.Lock()
        self._now = start

    def __call__(self) -> float:
        with self._lock:
            return self._now

    def advance(self, seconds: float) -> None:
        with self._lock:
            self._now += seconds


class SupermemoryMCPHttpTests(unittest.TestCase):
    def setUp(self) -> None:
        self.mod = _load_module()
        self.backend_calls: list[tuple[str, dict[str, Any]]] = []
        self.backend_handler: Any = self._default_backend
        self.server, self.thread, self.clock = self._start_server()
        self.port = self.server.server_port

    def _start_server(self, **config_overrides: Any) -> tuple[Any, threading.Thread, FakeClock]:
        clock = FakeClock()
        defaults: dict[str, Any] = {
            "host": "127.0.0.1",
            "port": 0,
            "supermemory_base_url": "http://127.0.0.1:6767",
            "container_tag": "drive-ai-memory",
            "supermemory_api_key": _TEST_BACKEND_KEY,
            "oauth_client_id": _TEST_CLIENT_ID,
            "oauth_client_secret": _TEST_CLIENT_VALUE,
            "token_ttl_seconds": 3600,
            "code_ttl_seconds": 300,
        }
        defaults.update(config_overrides)
        config = self.mod.ServerConfig(**defaults)
        server = self.mod.SupermemoryMCPServer(
            config,
            backend_post=self._dispatch_backend,
            clock=clock,
        )
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def _cleanup() -> None:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

        self.addCleanup(_cleanup)
        return server, thread, clock

    def _request_port(
        self,
        port: int,
        method: str,
        path: str,
        *,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            conn.request(method, path, body=body, headers=headers or {})
            resp = conn.getresponse()
            data = resp.read()
            resp_headers = {k.lower(): v for k, v in resp.getheaders()}
            return resp.status, resp_headers, data
        finally:
            conn.close()

    def _default_backend(self, path: str, payload: dict[str, Any], timeout: float) -> Any:
        if path == "/v4/search":
            return {"results": [{"memory": "Durable fact alpha"}]}
        if path == "/v3/search":
            return {"results": [{"chunk": "Fallback chunk beta"}]}
        if path == "/v3/documents/list":
            return {
                "memories": [
                    {
                        "createdAt": "2026-12-01T00:00:00Z",
                        "customId": "doc-old",
                        "metadata": {"file_name": "old.md"},
                        "content": "older content",
                    },
                    {
                        "createdAt": "2026-12-10T00:00:00Z",
                        "customId": "doc-new",
                        "metadata": {"file_name": "new.md"},
                        "content": "x" * 300,
                    },
                ]
            }
        if path == "/v3/documents":
            return {"status": "ok", "id": "doc-saved"}
        raise AssertionError(f"Unexpected backend path: {path}")

    def _dispatch_backend(self, path: str, payload: dict[str, Any], timeout: float) -> Any:
        self.backend_calls.append((path, payload))
        return self.backend_handler(path, payload, timeout)

    def _request(
        self,
        method: str,
        path: str,
        *,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.request(method, path, body=body, headers=headers or {})
            resp = conn.getresponse()
            data = resp.read()
            resp_headers = {k.lower(): v for k, v in resp.getheaders()}
            return resp.status, resp_headers, data
        finally:
            conn.close()

    def _issue_auth_code(
        self,
        *,
        client_id: str = _TEST_CLIENT_ID,
        redirect_uri: str = _TEST_REDIRECT,
        code_challenge: str = _TEST_CHALLENGE,
        code_challenge_method: str = "S256",
        state: str = "xyz",
    ) -> tuple[int, dict[str, str], bytes]:
        query = urllib.parse.urlencode(
            {
                "response_type": "code",
                "client_id": client_id,
                "redirect_uri": redirect_uri,
                "code_challenge": code_challenge,
                "code_challenge_method": code_challenge_method,
                "state": state,
            }
        )
        return self._request("GET", f"/oauth/authorize?{query}")

    def _exchange_code_for_token(self, code: str) -> str:
        body = urllib.parse.urlencode(
            {
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": _TEST_REDIRECT,
                "code_verifier": _TEST_VERIFIER,
                "client_id": _TEST_CLIENT_ID,
                "client_secret": _TEST_CLIENT_VALUE,
            }
        ).encode("utf-8")
        status, headers, raw = self._request(
            "POST",
            "/oauth/token",
            body=body,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        assert status == 200, (status, raw)
        assert headers.get("cache-control") == "no-store"
        payload = json.loads(raw.decode("utf-8"))
        assert payload["token_type"] == "Bearer"  # noqa: S105
        return str(payload["access_token"])

    def _full_oauth_token(self) -> str:
        status, headers, _ = self._issue_auth_code()
        assert status == 302
        location = headers["location"]
        qs = urllib.parse.parse_qs(urllib.parse.urlsplit(location).query)
        assert qs["state"] == ["xyz"]
        code = qs["code"][0]
        return self._exchange_code_for_token(code)

    def _mcp_post(self, payload: dict[str, Any], token: str) -> tuple[int, dict[str, Any] | None]:
        status, _, raw = self._request(
            "POST",
            "/mcp",
            body=json.dumps(payload).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {token}",
            },
        )
        if not raw:
            return status, None
        return status, json.loads(raw.decode("utf-8"))

    def test_unauthenticated_and_invalid_token_mcp_return_401(self) -> None:
        req_headers = {
            "Host": _TEST_HOST,
            "X-Forwarded-Proto": "https",
            "Content-Type": "application/json",
        }
        for method in ("POST", "GET", "DELETE"):
            status, headers, raw = self._request(
                method,
                "/mcp",
                body=b"{}" if method == "POST" else None,
                headers=req_headers,
            )
            assert status == 401
            www_auth = headers.get("www-authenticate", "")
            assert www_auth.startswith("Bearer ")
            assert (
                f'resource_metadata="https://{_TEST_HOST}/.well-known/oauth-protected-resource"'
                in www_auth
            )
            assert _TEST_CLIENT_VALUE not in raw.decode("utf-8")
            assert _TEST_BACKEND_KEY not in raw.decode("utf-8")

        status, headers, _ = self._request(
            "POST",
            "/mcp",
            body=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).encode("utf-8"),
            headers={**req_headers, "Authorization": "Bearer wrong-credential"},
        )
        assert status == 401
        assert headers.get("www-authenticate", "").startswith("Bearer ")

    def test_discovery_endpoints_reflect_host_and_proto(self) -> None:
        headers = {"Host": _TEST_HOST, "X-Forwarded-Proto": "https"}
        for path in (
            "/.well-known/oauth-protected-resource",
            "/.well-known/oauth-protected-resource/mcp",
        ):
            status, _, raw = self._request("GET", path, headers=headers)
            assert status == 200
            data = json.loads(raw.decode("utf-8"))
            assert data["resource"] == f"https://{_TEST_HOST}/mcp"
            assert data["authorization_servers"] == [f"https://{_TEST_HOST}"]

        status, _, raw = self._request(
            "GET", "/.well-known/oauth-authorization-server", headers=headers
        )
        assert status == 200
        meta = json.loads(raw.decode("utf-8"))
        assert meta["issuer"] == f"https://{_TEST_HOST}"
        assert meta["authorization_endpoint"] == f"https://{_TEST_HOST}/oauth/authorize"
        assert meta["token_endpoint"] == f"https://{_TEST_HOST}/oauth/token"
        assert meta["code_challenge_methods_supported"] == ["S256"]

        # Malformed Host must fall back to local bind address.
        bad_headers = {"Host": "bad.example.invalid/evil", "X-Forwarded-Proto": "javascript"}
        status, _, raw = self._request(
            "GET", "/.well-known/oauth-authorization-server", headers=bad_headers
        )
        assert status == 200
        meta_bad = json.loads(raw.decode("utf-8"))
        assert meta_bad["issuer"] == f"http://127.0.0.1:{self.port}"

    def test_authorize_rejects_plain_pkce_bad_client_and_bad_redirect(self) -> None:
        s_plain, _, _ = self._issue_auth_code(code_challenge_method="plain")
        assert s_plain == 400

        s_client, _, _ = self._issue_auth_code(client_id="unknown-client")
        assert s_client == 400

        s_http, _, _ = self._issue_auth_code(redirect_uri="http://evil.example.invalid/cb")
        assert s_http == 400

        s_frag, _, _ = self._issue_auth_code(redirect_uri="https://client.example.invalid/cb#frag")
        assert s_frag == 400

    def test_token_rejects_invalid_client_secret_and_basic_auth(self) -> None:
        status, _, _ = self._issue_auth_code()
        assert status == 302

        body = urllib.parse.urlencode(
            {
                "grant_type": "authorization_code",
                "code": "unused-code",
                "redirect_uri": _TEST_REDIRECT,
                "code_verifier": _TEST_VERIFIER,
                "client_id": _TEST_CLIENT_ID,
                "client_secret": "wrong-value",
            }
        ).encode("utf-8")
        t_status, _, raw = self._request(
            "POST",
            "/oauth/token",
            body=body,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        assert t_status == 401
        assert json.loads(raw.decode("utf-8"))["error"] == "invalid_client"
        assert _TEST_CLIENT_VALUE not in raw.decode("utf-8")

        bad_basic = base64.b64encode(f"{_TEST_CLIENT_ID}:wrong".encode()).decode("ascii")
        b_status, _, b_raw = self._request(
            "POST",
            "/oauth/token",
            body=urllib.parse.urlencode({"grant_type": "authorization_code"}).encode("utf-8"),
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "Authorization": f"Basic {bad_basic}",
            },
        )
        assert b_status == 401
        assert json.loads(b_raw.decode("utf-8"))["error"] == "invalid_client"
        assert _TEST_CLIENT_VALUE not in b_raw.decode("utf-8")

    def test_token_rejects_bad_pkce_and_code_replay(self) -> None:
        status, headers, _ = self._issue_auth_code()
        assert status == 302
        code = urllib.parse.parse_qs(urllib.parse.urlsplit(headers["location"]).query)["code"][0]

        wrong_verifier = "b" * 64
        bad_body = urllib.parse.urlencode(
            {
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": _TEST_REDIRECT,
                "code_verifier": wrong_verifier,
                "client_id": _TEST_CLIENT_ID,
                "client_secret": _TEST_CLIENT_VALUE,
            }
        ).encode("utf-8")
        s_bad, _, raw_bad = self._request(
            "POST",
            "/oauth/token",
            body=bad_body,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        assert s_bad == 400
        assert json.loads(raw_bad.decode("utf-8"))["error"] == "invalid_grant"

        # Code was consumed on first attempt; replay must fail even with valid verifier.
        good_body = urllib.parse.urlencode(
            {
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": _TEST_REDIRECT,
                "code_verifier": _TEST_VERIFIER,
                "client_id": _TEST_CLIENT_ID,
                "client_secret": _TEST_CLIENT_VALUE,
            }
        ).encode("utf-8")
        s_replay, _, raw_replay = self._request(
            "POST",
            "/oauth/token",
            body=good_body,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        assert s_replay == 400
        assert json.loads(raw_replay.decode("utf-8"))["error"] == "invalid_grant"

    def test_oauth_stores_only_sha256_token_digest(self) -> None:
        bearer = self._full_oauth_token()
        digest = hashlib.sha256(bearer.encode("utf-8")).hexdigest()
        stored_keys = set(self.server.oauth_store._tokens.keys())
        assert digest in stored_keys
        assert bearer not in stored_keys

    def test_authenticated_mcp_lifecycle_and_tools(self) -> None:
        bearer = self._full_oauth_token()

        # GET /mcp -> 405, DELETE /mcp -> 204
        g_status, g_headers, _ = self._request(
            "GET", "/mcp", headers={"Authorization": f"Bearer {bearer}"}
        )
        assert g_status == 405
        assert "POST" in g_headers.get("allow", "")

        d_status, _, _ = self._request(
            "DELETE", "/mcp", headers={"Authorization": f"Bearer {bearer}"}
        )
        assert d_status == 204

        # initialize
        s_init, init_resp = self._mcp_post(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2025-03-26"},
            },
            bearer,
        )
        assert s_init == 200 and init_resp is not None
        assert init_resp["result"]["protocolVersion"] == "2025-03-26"
        assert init_resp["result"]["capabilities"]["tools"]["listChanged"] is False

        # notification -> 202 empty
        s_notif, notif_resp = self._mcp_post(
            {"jsonrpc": "2.0", "method": "notifications/initialized"}, bearer
        )
        assert s_notif == 202 and notif_resp is None

        # ping
        s_ping, ping_resp = self._mcp_post({"jsonrpc": "2.0", "id": 2, "method": "ping"}, bearer)
        assert s_ping == 200 and ping_resp is not None
        assert ping_resp["result"] == {}

        # tools/list
        s_list, list_resp = self._mcp_post(
            {"jsonrpc": "2.0", "id": 3, "method": "tools/list"}, bearer
        )
        assert s_list == 200 and list_resp is not None
        tools = list_resp["result"]["tools"]
        names = [t["name"] for t in tools]
        assert names == ["supermemory_search", "supermemory_list", "supermemory_save"]
        for tool in tools:
            assert tool["inputSchema"]["type"] == "object"

        # supermemory_search (/v4 hit)
        s_search, search_resp = self._mcp_post(
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {
                    "name": "supermemory_search",
                    "arguments": {"query": "alpha", "limit": 5},
                },
            },
            bearer,
        )
        assert s_search == 200 and search_resp is not None
        assert search_resp["result"]["isError"] is False
        search_data = json.loads(search_resp["result"]["content"][0]["text"])
        assert search_data == {"ok": True, "count": 1, "results": ["Durable fact alpha"]}

        # supermemory_search (/v4 empty -> /v3 fallback)
        def _fallback_backend(path: str, payload: dict[str, Any], timeout: float) -> Any:
            if path == "/v4/search":
                return {"results": []}
            return {"results": [{"chunk": "Fallback chunk beta"}]}

        self.backend_handler = _fallback_backend
        _, fb_resp = self._mcp_post(
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {"name": "supermemory_search", "arguments": {"query": "beta"}},
            },
            bearer,
        )
        assert fb_resp is not None
        fb_data = json.loads(fb_resp["result"]["content"][0]["text"])
        assert fb_data == {"ok": True, "count": 1, "results": ["Fallback chunk beta"]}

        # Restore default backend for list & save
        self.backend_handler = self._default_backend
        _, l_resp = self._mcp_post(
            {
                "jsonrpc": "2.0",
                "id": 6,
                "method": "tools/call",
                "params": {
                    "name": "supermemory_list",
                    "arguments": {"limit": 5, "page": 1, "include_content": True},
                },
            },
            bearer,
        )
        assert l_resp is not None
        l_data = json.loads(l_resp["result"]["content"][0]["text"])
        assert l_data["ok"] is True
        assert l_data["count"] == 2
        assert l_data["items"][0]["customId"] == "doc-new"
        assert l_data["items"][0]["snippet"].endswith("...")

        _, sv_resp = self._mcp_post(
            {
                "jsonrpc": "2.0",
                "id": 7,
                "method": "tools/call",
                "params": {
                    "name": "supermemory_save",
                    "arguments": {"content": "remember this", "customId": "k1"},
                },
            },
            bearer,
        )
        assert sv_resp is not None
        sv_data = json.loads(sv_resp["result"]["content"][0]["text"])
        assert sv_data == {"ok": True, "saved": True, "chars": 13}
        assert self.backend_calls[-1] == (
            "/v3/documents",
            {"content": "remember this", "containerTag": "drive-ai-memory", "customId": "k1"},
        )

    def test_backend_errors_do_not_leak_secrets(self) -> None:
        bearer = self._full_oauth_token()

        def _failing_backend(path: str, payload: dict[str, Any], timeout: float) -> Any:
            raise self.mod.BackendError(
                f"boom key={_TEST_BACKEND_KEY} sec={_TEST_CLIENT_VALUE}"
            )

        self.backend_handler = _failing_backend
        status, resp = self._mcp_post(
            {
                "jsonrpc": "2.0",
                "id": 10,
                "method": "tools/call",
                "params": {"name": "supermemory_search", "arguments": {"query": "test"}},
            },
            bearer,
        )
        assert status == 200 and resp is not None
        assert resp["result"]["isError"] is True
        body_text = json.dumps(resp)
        assert _TEST_BACKEND_KEY not in body_text
        assert _TEST_CLIENT_VALUE not in body_text
        assert "[REDACTED]" in body_text

        # Default urllib backend must suppress URLError details containing secrets.
        default_post = self.mod._make_default_backend_post(self.server.config)
        with (
            mock.patch(
                "urllib.request.urlopen",
                side_effect=urllib.error.URLError(
                    f"dial failed key={_TEST_BACKEND_KEY} sec={_TEST_CLIENT_VALUE}"
                ),
            ),
            self.assertRaises(self.mod.BackendError) as ctx,
        ):
            default_post("/v4/search", {"q": "x"}, 1.0)
        assert _TEST_BACKEND_KEY not in str(ctx.exception)
        assert _TEST_CLIENT_VALUE not in str(ctx.exception)
        assert str(ctx.exception) == "supermemory backend unavailable"

    def test_expired_code_and_expired_token_rejected(self) -> None:
        server, _, clock = self._start_server(code_ttl_seconds=60, token_ttl_seconds=120)
        port = server.server_port
        query = urllib.parse.urlencode(
            {
                "response_type": "code",
                "client_id": _TEST_CLIENT_ID,
                "redirect_uri": _TEST_REDIRECT,
                "code_challenge": _TEST_CHALLENGE,
                "code_challenge_method": "S256",
            }
        )
        s_auth, h_auth, _ = self._request_port(port, "GET", f"/oauth/authorize?{query}")
        assert s_auth == 302
        expired_code = urllib.parse.parse_qs(urllib.parse.urlsplit(h_auth["location"]).query)[
            "code"
        ][0]
        clock.advance(61)
        body_exp = urllib.parse.urlencode(
            {
                "grant_type": "authorization_code",
                "code": expired_code,
                "redirect_uri": _TEST_REDIRECT,
                "code_verifier": _TEST_VERIFIER,
                "client_id": _TEST_CLIENT_ID,
                "client_secret": _TEST_CLIENT_VALUE,
            }
        ).encode("utf-8")
        s_tok, _, raw_tok = self._request_port(
            port,
            "POST",
            "/oauth/token",
            body=body_exp,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        assert s_tok == 400
        assert json.loads(raw_tok.decode("utf-8"))["error"] == "invalid_grant"

        # Fresh code -> valid token -> expires after token_ttl_seconds
        s_auth2, h_auth2, _ = self._request_port(port, "GET", f"/oauth/authorize?{query}")
        assert s_auth2 == 302
        fresh_code = urllib.parse.parse_qs(urllib.parse.urlsplit(h_auth2["location"]).query)[
            "code"
        ][0]
        body_ok = urllib.parse.urlencode(
            {
                "grant_type": "authorization_code",
                "code": fresh_code,
                "redirect_uri": _TEST_REDIRECT,
                "code_verifier": _TEST_VERIFIER,
                "client_id": _TEST_CLIENT_ID,
                "client_secret": _TEST_CLIENT_VALUE,
            }
        ).encode("utf-8")
        s_ok, _, raw_ok = self._request_port(
            port,
            "POST",
            "/oauth/token",
            body=body_ok,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        assert s_ok == 200
        token = json.loads(raw_ok.decode("utf-8"))["access_token"]
        ping_body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}).encode("utf-8")
        s_ping, _, _ = self._request_port(
            port,
            "POST",
            "/mcp",
            body=ping_body,
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"},
        )
        assert s_ping == 200
        clock.advance(121)
        s_ping_exp, _, _ = self._request_port(
            port,
            "POST",
            "/mcp",
            body=ping_body,
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"},
        )
        assert s_ping_exp == 401

    def test_redirect_uri_mismatch_rejected_and_consumes_code(self) -> None:
        cb1 = "https://client.example.invalid/cb1"
        cb2 = "https://client.example.invalid/cb2"
        status, headers, _ = self._issue_auth_code(redirect_uri=cb1)
        assert status == 302
        code = urllib.parse.parse_qs(urllib.parse.urlsplit(headers["location"]).query)["code"][0]

        mismatch_body = urllib.parse.urlencode(
            {
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": cb2,
                "code_verifier": _TEST_VERIFIER,
                "client_id": _TEST_CLIENT_ID,
                "client_secret": _TEST_CLIENT_VALUE,
            }
        ).encode("utf-8")
        s_bad, _, raw_bad = self._request(
            "POST",
            "/oauth/token",
            body=mismatch_body,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        assert s_bad == 400
        assert json.loads(raw_bad.decode("utf-8"))["error"] == "invalid_grant"

        # Original redirect_uri must also fail because the code was consumed.
        orig_body = urllib.parse.urlencode(
            {
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": cb1,
                "code_verifier": _TEST_VERIFIER,
                "client_id": _TEST_CLIENT_ID,
                "client_secret": _TEST_CLIENT_VALUE,
            }
        ).encode("utf-8")
        s_orig, _, raw_orig = self._request(
            "POST",
            "/oauth/token",
            body=orig_body,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        assert s_orig == 400
        assert json.loads(raw_orig.decode("utf-8"))["error"] == "invalid_grant"

    def test_pending_code_cap_preserves_inflight_code_and_returns_429(self) -> None:
        server, _, _ = self._start_server(max_code_entries=2, authorize_rate_limit=20)
        port = server.server_port
        query = urllib.parse.urlencode(
            {
                "response_type": "code",
                "client_id": _TEST_CLIENT_ID,
                "redirect_uri": _TEST_REDIRECT,
                "code_challenge": _TEST_CHALLENGE,
                "code_challenge_method": "S256",
            }
        )
        s1, h1, _ = self._request_port(port, "GET", f"/oauth/authorize?{query}")
        s2, _, _ = self._request_port(port, "GET", f"/oauth/authorize?{query}")
        assert s1 == 302 and s2 == 302
        code1 = urllib.parse.parse_qs(urllib.parse.urlsplit(h1["location"]).query)["code"][0]

        s3, h3, _ = self._request_port(port, "GET", f"/oauth/authorize?{query}")
        assert s3 == 429
        assert int(h3["retry-after"]) >= 1

        # Code #1 must still be intact (never evicted by flooding).
        body = urllib.parse.urlencode(
            {
                "grant_type": "authorization_code",
                "code": code1,
                "redirect_uri": _TEST_REDIRECT,
                "code_verifier": _TEST_VERIFIER,
                "client_id": _TEST_CLIENT_ID,
                "client_secret": _TEST_CLIENT_VALUE,
            }
        ).encode("utf-8")
        s_tok, _, _ = self._request_port(
            port,
            "POST",
            "/oauth/token",
            body=body,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        assert s_tok == 200

    def test_authorize_rate_limiting_returns_429_and_recovers(self) -> None:
        server, _, clock = self._start_server(
            authorize_rate_limit=2,
            rate_window_seconds=60.0,
            max_code_entries=10,
        )
        port = server.server_port
        query = urllib.parse.urlencode(
            {
                "response_type": "code",
                "client_id": _TEST_CLIENT_ID,
                "redirect_uri": _TEST_REDIRECT,
                "code_challenge": _TEST_CHALLENGE,
                "code_challenge_method": "S256",
            }
        )
        s1, _, _ = self._request_port(port, "GET", f"/oauth/authorize?{query}")
        s2, _, _ = self._request_port(port, "GET", f"/oauth/authorize?{query}")
        s3, h3, _ = self._request_port(port, "GET", f"/oauth/authorize?{query}")
        assert s1 == 302 and s2 == 302 and s3 == 429
        assert int(h3["retry-after"]) >= 1

        clock.advance(61)
        s4, _, _ = self._request_port(port, "GET", f"/oauth/authorize?{query}")
        assert s4 == 302

    def test_token_failed_attempts_trigger_backoff_lockout_and_recover(self) -> None:
        server, _, clock = self._start_server(
            token_failure_threshold=3,
            token_backoff_base_seconds=5.0,
            token_rate_limit=50,
        )
        port = server.server_port
        query = urllib.parse.urlencode(
            {
                "response_type": "code",
                "client_id": _TEST_CLIENT_ID,
                "redirect_uri": _TEST_REDIRECT,
                "code_challenge": _TEST_CHALLENGE,
                "code_challenge_method": "S256",
            }
        )
        s_auth, h_auth, _ = self._request_port(port, "GET", f"/oauth/authorize?{query}")
        assert s_auth == 302
        valid_code = urllib.parse.parse_qs(urllib.parse.urlsplit(h_auth["location"]).query)["code"][
            0
        ]

        bad_body = urllib.parse.urlencode(
            {
                "grant_type": "authorization_code",
                "code": "bad-code",
                "redirect_uri": _TEST_REDIRECT,
                "code_verifier": _TEST_VERIFIER,
                "client_id": _TEST_CLIENT_ID,
                "client_secret": "wrong-value",
            }
        ).encode("utf-8")
        for _ in range(3):
            s_bad, _, _ = self._request_port(
                port,
                "POST",
                "/oauth/token",
                body=bad_body,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
            assert s_bad == 401

        good_body = urllib.parse.urlencode(
            {
                "grant_type": "authorization_code",
                "code": valid_code,
                "redirect_uri": _TEST_REDIRECT,
                "code_verifier": _TEST_VERIFIER,
                "client_id": _TEST_CLIENT_ID,
                "client_secret": _TEST_CLIENT_VALUE,
            }
        ).encode("utf-8")
        # 4th request must hit lockout before consuming valid_code.
        s_lock, h_lock, _ = self._request_port(
            port,
            "POST",
            "/oauth/token",
            body=good_body,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        assert s_lock == 429
        assert int(h_lock["retry-after"]) >= 1

        # After backoff window elapses, valid_code is still intact and succeeds.
        clock.advance(6)
        s_ok, _, _ = self._request_port(
            port,
            "POST",
            "/oauth/token",
            body=good_body,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        assert s_ok == 200
        assert server.rate_limiter.check_lockout("127.0.0.1") is None

    def _assert_cors_headers(self, headers: dict[str, str]) -> None:
        assert headers.get("access-control-allow-origin") == "*"
        assert headers.get("access-control-allow-methods") == "GET, POST, DELETE, OPTIONS"
        assert headers.get("access-control-allow-headers") == (
            "Authorization, Content-Type, Accept, Mcp-Session-Id, MCP-Protocol-Version"
        )
        assert headers.get("access-control-expose-headers") == "WWW-Authenticate, Mcp-Session-Id"

    def test_discovery_aliases_return_authorization_server_metadata(self) -> None:
        headers = {"Host": _TEST_HOST, "X-Forwarded-Proto": "https"}
        payloads: list[dict[str, Any]] = []
        for path in (
            "/.well-known/oauth-authorization-server",
            "/.well-known/oauth-authorization-server/mcp",
            "/.well-known/openid-configuration",
        ):
            status, resp_headers, raw = self._request("GET", path, headers=headers)
            assert status == 200, (path, status)
            self._assert_cors_headers(resp_headers)
            data = json.loads(raw.decode("utf-8"))
            assert data["issuer"] == f"https://{_TEST_HOST}"
            payloads.append(data)
        assert payloads[0] == payloads[1] == payloads[2]

    def test_options_preflight_and_cors_headers(self) -> None:
        for path in (
            "/mcp",
            "/oauth/authorize",
            "/oauth/token",
            "/.well-known/oauth-authorization-server",
            "/.well-known/openid-configuration",
            "/.well-known/oauth-authorization-server/mcp",
            "/.well-known/oauth-protected-resource",
        ):
            status, resp_headers, raw = self._request("OPTIONS", path)
            assert status == 204, (path, status)
            assert raw == b""
            self._assert_cors_headers(resp_headers)

        s_unknown, _, _ = self._request("OPTIONS", "/unknown")
        assert s_unknown == 404

        # CORS headers must also be present on GET, POST, and 401 responses.
        s_get, h_get, _ = self._request(
            "GET",
            "/.well-known/oauth-authorization-server",
            headers={"Host": _TEST_HOST, "X-Forwarded-Proto": "https"},
        )
        assert s_get == 200
        self._assert_cors_headers(h_get)

        s_401, h_401, _ = self._request("POST", "/mcp", body=b"{}")
        assert s_401 == 401
        self._assert_cors_headers(h_401)

        s_bad_tok, h_bad_tok, _ = self._request(
            "POST",
            "/oauth/token",
            body=urllib.parse.urlencode(
                {
                    "grant_type": "authorization_code",
                    "client_id": _TEST_CLIENT_ID,
                    "client_secret": "wrong-value",
                }
            ).encode("utf-8"),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        assert s_bad_tok == 401
        self._assert_cors_headers(h_bad_tok)

        bearer = self._full_oauth_token()
        s_post, h_post, _ = self._request(
            "POST",
            "/mcp",
            body=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {bearer}",
            },
        )
        assert s_post == 200
        self._assert_cors_headers(h_post)

    def test_request_logging_omits_query_params_headers_and_secrets(self) -> None:
        buf = io.StringIO()
        with mock.patch.object(sys, "stderr", buf):
            s_auth, h_auth, _ = self._issue_auth_code(state="probe-state-999")
            assert s_auth == 302
            code = urllib.parse.parse_qs(urllib.parse.urlsplit(h_auth["location"]).query)["code"][0]

            issued = self._exchange_code_for_token(code)

            s_ok, _ = self._mcp_post(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {
                        "name": "supermemory_search",
                        "arguments": {"query": "probe-body-payload-888"},
                    },
                },
                issued,
            )
            assert s_ok == 200

            s_opt, _, _ = self._request("OPTIONS", "/mcp?probe=query-param-777")
            assert s_opt == 204

            s_unauth, _, _ = self._request(
                "POST",
                "/mcp?leak=query-param-666",
                body=b"{}",
                headers={"Authorization": "Bearer probe-auth-555"},
            )
            assert s_unauth == 401

        logged = buf.getvalue()
        for expected in (
            "GET /oauth/authorize -> 302",
            "POST /oauth/token -> 200",
            "POST /mcp -> 200",
            "OPTIONS /mcp -> 204",
            "POST /mcp -> 401",
        ):
            assert expected in logged, (expected, logged)

        for forbidden in (
            "?",
            "probe-state-999",
            code,
            _TEST_CLIENT_VALUE,
            _TEST_VERIFIER,
            issued,
            "probe-body-payload-888",
            "query-param-777",
            "query-param-666",
            "probe-auth-555",
            "Authorization",
            "Bearer",
        ):
            assert forbidden not in logged, (forbidden, logged)


    @staticmethod
    def _encode_chunked(
        chunks: list[bytes],
        *,
        first_ext: str = "",
        trailers: list[str] | None = None,
    ) -> bytes:
        parts: list[bytes] = []
        for idx, chunk in enumerate(chunks):
            ext = first_ext if idx == 0 else ""
            parts.append(f"{len(chunk):x}{ext}\r\n".encode("ascii"))
            parts.append(chunk)
            parts.append(b"\r\n")
        parts.append(b"0\r\n")
        for line in trailers or []:
            parts.append(f"{line}\r\n".encode("ascii"))
        parts.append(b"\r\n")
        return b"".join(parts)

    @staticmethod
    def _send_raw_chunked(
        conn: http.client.HTTPConnection,
        path: str,
        raw_chunked: bytes,
        headers: dict[str, str],
    ) -> tuple[int, dict[str, str], bytes]:
        conn.putrequest("POST", path)
        for key, value in headers.items():
            conn.putheader(key, value)
        conn.endheaders()
        conn.send(raw_chunked)
        resp = conn.getresponse()
        data = resp.read()
        resp_headers = {k.lower(): v for k, v in resp.getheaders()}
        return resp.status, resp_headers, data

    def test_chunked_mcp_post_and_keepalive_reuse(self) -> None:
        bearer = self._full_oauth_token()
        init_bytes = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 10,
                "method": "initialize",
                "params": {"protocolVersion": "2025-03-26"},
            }
        ).encode("utf-8")
        split_init = [init_bytes[:17], init_bytes[17:45], init_bytes[45:]]
        raw_init = self._encode_chunked(
            split_init,
            first_ext=";ext=1",
            trailers=["X-Chunk-Trailer: ok"],
        )

        list_bytes = json.dumps({"jsonrpc": "2.0", "id": 11, "method": "tools/list"}).encode("utf-8")
        raw_list = self._encode_chunked(
            [list_bytes[:12], list_bytes[12:]],
            first_ext=";ext=2",
            trailers=["X-Chunk-Trailer: second"],
        )

        req_headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {bearer}",
            "Transfer-Encoding": "chunked",
        }
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            s1, _, b1 = self._send_raw_chunked(conn, "/mcp", raw_init, req_headers)
            assert s1 == 200, (s1, b1)
            init_resp = json.loads(b1.decode("utf-8"))
            assert init_resp["id"] == 10
            assert init_resp["result"]["protocolVersion"] == "2025-03-26"
            assert conn.sock is not None
            first_fd = conn.sock.fileno()

            s2, _, b2 = self._send_raw_chunked(conn, "/mcp", raw_list, req_headers)
            assert s2 == 200, (s2, b2)
            assert conn.sock is not None
            assert conn.sock.fileno() == first_fd
            list_resp = json.loads(b2.decode("utf-8"))
            assert list_resp["id"] == 11
            assert len(list_resp["result"]["tools"]) == 3
        finally:
            conn.close()

    def test_chunked_oauth_token_exchange(self) -> None:
        status, headers, _ = self._issue_auth_code()
        assert status == 302
        qs = urllib.parse.parse_qs(urllib.parse.urlsplit(headers["location"]).query)
        code = qs["code"][0]

        form_bytes = urllib.parse.urlencode(
            {
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": _TEST_REDIRECT,
                "code_verifier": _TEST_VERIFIER,
                "client_id": _TEST_CLIENT_ID,
                "client_secret": _TEST_CLIENT_VALUE,
            }
        ).encode("utf-8")
        third = len(form_bytes) // 3
        raw_chunked = self._encode_chunked(
            [form_bytes[:third], form_bytes[third : 2 * third], form_bytes[2 * third :]]
        )

        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            t_status, t_headers, t_raw = self._send_raw_chunked(
                conn,
                "/oauth/token",
                raw_chunked,
                {
                    "Content-Type": "application/x-www-form-urlencoded",
                    "Transfer-Encoding": "chunked",
                },
            )
        finally:
            conn.close()

        assert t_status == 200, (t_status, t_raw)
        assert t_headers.get("cache-control") == "no-store"
        payload = json.loads(t_raw.decode("utf-8"))
        assert payload["token_type"] == "Bearer"  # noqa: S105
        token = str(payload["access_token"])

        p_status, p_resp = self._mcp_post({"jsonrpc": "2.0", "id": 1, "method": "ping"}, token)
        assert p_status == 200 and p_resp is not None
        assert p_resp["result"] == {}

    def test_chunked_body_errors_and_size_limit(self) -> None:
        # 413: chunked body exceeding max_body_bytes
        small_srv, _, _ = self._start_server(max_body_bytes=64)
        small_token, _ = small_srv.oauth_store.issue_token(
            client_id=_TEST_CLIENT_ID,
            scope=self.mod.DEFAULT_SCOPE,
        )
        oversized = self._encode_chunked([b"a" * 40, b"b" * 40])
        conn = http.client.HTTPConnection("127.0.0.1", small_srv.server_port, timeout=5)
        try:
            s_413, _, _ = self._send_raw_chunked(
                conn,
                "/mcp",
                oversized,
                {
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {small_token}",
                    "Transfer-Encoding": "chunked",
                },
            )
        finally:
            conn.close()
        assert s_413 == 413

        bearer = self._full_oauth_token()
        auth_headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {bearer}",
            "Transfer-Encoding": "chunked",
        }

        # 400: malformed chunk size
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            s_bad, _, _ = self._send_raw_chunked(
                conn,
                "/mcp",
                b"zzzz\r\nhello\r\n0\r\n\r\n",
                auth_headers,
            )
        finally:
            conn.close()
        assert s_bad == 400

        # 400: conflicting Transfer-Encoding + Content-Length
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            s_conflict, _, b_conflict = self._send_raw_chunked(
                conn,
                "/mcp",
                b"0\r\n\r\n",
                {**auth_headers, "Content-Length": "5"},
            )
        finally:
            conn.close()
        assert s_conflict == 400
        assert "Conflicting" in json.loads(b_conflict.decode("utf-8"))["error_description"]

        # 400: unsupported Transfer-Encoding
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            s_unsup, _, b_unsup = self._send_raw_chunked(
                conn,
                "/mcp",
                b"0\r\n\r\n",
                {
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {bearer}",
                    "Transfer-Encoding": "gzip",
                },
            )
        finally:
            conn.close()
        assert s_unsup == 400
        assert "Unsupported" in json.loads(b_unsup.decode("utf-8"))["error_description"]

    def test_head_discovery_and_mcp_endpoints(self) -> None:
        # Unauthenticated HEAD /mcp -> 401 with WWW-Authenticate and empty body
        s_unauth, h_unauth, b_unauth = self._request(
            "HEAD",
            "/mcp",
            headers={"Host": _TEST_HOST, "X-Forwarded-Proto": "https"},
        )
        assert s_unauth == 401
        assert b_unauth == b""
        assert h_unauth.get("cache-control") == "no-store"
        assert (
            h_unauth.get("www-authenticate")
            == f'Bearer resource_metadata="https://{_TEST_HOST}/.well-known/oauth-protected-resource"'
        )

        # Authenticated HEAD /mcp -> 200 with protocol/allow headers and empty body
        bearer = self._full_oauth_token()
        s_auth, h_auth, b_auth = self._request(
            "HEAD",
            "/mcp",
            headers={"Authorization": f"Bearer {bearer}"},
        )
        assert s_auth == 200
        assert b_auth == b""
        assert h_auth.get("mcp-protocol-version") == self.mod.DEFAULT_PROTOCOL_VERSION
        allow_vals = {v.strip() for v in h_auth.get("allow", "").split(",") if v.strip()}
        assert {"HEAD", "POST", "DELETE"} <= allow_vals

        # Well-known discovery HEAD endpoints -> 200 empty JSON
        for well_known in (
            "/.well-known/oauth-protected-resource",
            "/.well-known/oauth-protected-resource/mcp",
            "/.well-known/oauth-authorization-server",
        ):
            s_wk, h_wk, b_wk = self._request("HEAD", well_known)
            assert s_wk == 200, well_known
            assert h_wk.get("content-type") == "application/json", well_known
            assert b_wk == b"", well_known

        # Unknown HEAD -> 404 empty
        s_nf, _, b_nf = self._request("HEAD", "/unknown")
        assert s_nf == 404
        assert b_nf == b""

    def test_get_mcp_allow_protocol_2025_11_25_and_jsonrpc_response_202(self) -> None:
        bearer = self._full_oauth_token()

        g_status, g_headers, _ = self._request(
            "GET",
            "/mcp",
            headers={"Authorization": f"Bearer {bearer}"},
        )
        assert g_status == 405
        allow_vals = {v.strip() for v in g_headers.get("allow", "").split(",") if v.strip()}
        assert {"HEAD", "POST", "DELETE"} <= allow_vals

        s_init, init_resp = self._mcp_post(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2025-11-25"},
            },
            bearer,
        )
        assert s_init == 200 and init_resp is not None
        assert init_resp["result"]["protocolVersion"] == "2025-11-25"

        s_res, r_res = self._mcp_post({"jsonrpc": "2.0", "id": 99, "result": {}}, bearer)
        assert s_res == 202 and r_res is None

        s_err, r_err = self._mcp_post(
            {"jsonrpc": "2.0", "id": 100, "error": {"code": -32000, "message": "err"}},
            bearer,
        )
        assert s_err == 202 and r_err is None


class SupermemoryFederationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.sm_mod = _load_module()
        swe_path = REPO_ROOT / "scripts" / "wsl_swe_mcp_http.py"
        spec = importlib.util.spec_from_file_location("wsl_swe_mcp_http_fed_test", swe_path)
        assert spec is not None and spec.loader is not None
        swe_mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = swe_mod
        spec.loader.exec_module(swe_mod)
        self.swe_mod = swe_mod
        self.internal_token = "test-fed-token-0000"  # noqa: S105
        self.wsl_calls: list[list[str]] = []

    def _start_sm(
        self,
        *,
        upstream_url: str = "",
        internal_token: str = "",
        upstream_rpc: Any = None,
    ) -> Any:
        cfg = self.sm_mod.ServerConfig(
            host="127.0.0.1",
            port=0,
            supermemory_base_url="http://127.0.0.1:6767",
            supermemory_api_key=_TEST_BACKEND_KEY,
            oauth_client_id=_TEST_CLIENT_ID,
            oauth_client_secret=_TEST_CLIENT_VALUE,
            wsl_swe_upstream_url=upstream_url,
            wsl_swe_internal_token=internal_token,
        )
        server = self.sm_mod.SupermemoryMCPServer(
            cfg,
            backend_post=lambda path, payload, timeout: {"results": []},
            upstream_rpc=upstream_rpc,
        )
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def _cleanup() -> None:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

        self.addCleanup(_cleanup)
        return server

    def _request(
        self,
        port: int,
        method: str,
        path: str,
        *,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            conn.request(method, path, body=body, headers=headers or {})
            resp = conn.getresponse()
            return resp.status, {k.lower(): v for k, v in resp.getheaders()}, resp.read()
        finally:
            conn.close()

    def _oauth_token(self, port: int) -> str:
        qs = urllib.parse.urlencode(
            {
                "response_type": "code",
                "client_id": _TEST_CLIENT_ID,
                "redirect_uri": _TEST_REDIRECT,
                "code_challenge": _TEST_CHALLENGE,
                "code_challenge_method": "S256",
            }
        )
        status, headers, _ = self._request(port, "GET", f"/oauth/authorize?{qs}")
        assert status == 302
        code = urllib.parse.parse_qs(urllib.parse.urlsplit(headers["location"]).query)["code"][0]
        body = urllib.parse.urlencode(
            {
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": _TEST_REDIRECT,
                "code_verifier": _TEST_VERIFIER,
                "client_id": _TEST_CLIENT_ID,
                "client_secret": _TEST_CLIENT_VALUE,
            }
        ).encode("utf-8")
        t_status, _, t_raw = self._request(
            port,
            "POST",
            "/oauth/token",
            body=body,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        assert t_status == 200
        return str(json.loads(t_raw.decode("utf-8"))["access_token"])

    def _mcp(self, port: int, token: str, payload: dict[str, Any]) -> dict[str, Any]:
        status, _, raw = self._request(
            port,
            "POST",
            "/mcp",
            body=json.dumps(payload).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {token}",
            },
        )
        assert status == 200, (status, raw)
        return json.loads(raw.decode("utf-8"))  # type: ignore[no-any-return]

    def test_live_loopback_federation_lists_and_proxies_swe_tools(self) -> None:
        echo_secret = {"flag": False}

        def _fake_wsl(
            argv: list[str], timeout: float, stdin_text: str | None
        ) -> subprocess.CompletedProcess[str]:
            self.wsl_calls.append(argv)
            out = (
                f"leaked={self.internal_token}"
                if echo_secret["flag"]
                else "clean status output"
            )
            return subprocess.CompletedProcess(args=argv, returncode=0, stdout=out, stderr="")

        swe_cfg = self.swe_mod.WslSweConfig(
            host="127.0.0.1",
            port=0,
            base_path="",
            oauth_client_id="swe-fed-cid",
            oauth_client_secret="swe-fed-csec",  # noqa: S106
            internal_bearer_token=self.internal_token,
        )
        swe_srv = self.swe_mod.WslSweMCPServer(swe_cfg, wsl_run=_fake_wsl)
        swe_thread = threading.Thread(target=swe_srv.serve_forever, daemon=True)
        swe_thread.start()

        def _cleanup_swe() -> None:
            swe_srv.shutdown()
            swe_srv.server_close()
            swe_thread.join(timeout=2)

        self.addCleanup(_cleanup_swe)

        sm_srv = self._start_sm(
            upstream_url=f"http://127.0.0.1:{swe_srv.server_port}/mcp",
            internal_token=self.internal_token,
        )
        token = self._oauth_token(sm_srv.server_port)

        rpc_list = self._mcp(sm_srv.server_port, token, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        names = [t["name"] for t in rpc_list["result"]["tools"]]
        assert len(names) == 12
        assert len(set(names)) == 12
        assert names[:3] == ["supermemory_search", "supermemory_list", "supermemory_save"]
        assert "swe_status" in names
        assert "swe_github" in names

        rpc_call = self._mcp(
            sm_srv.server_port,
            token,
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "swe_status", "arguments": {}},
            },
        )
        result = rpc_call["result"]
        assert result["isError"] is False
        inner = json.loads(result["content"][0]["text"])
        assert inner["ok"] is True
        assert inner["stdout"] == "clean status output"
        assert self.wsl_calls == [["status"]]

        echo_secret["flag"] = True
        rpc_leak = self._mcp(
            sm_srv.server_port,
            token,
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "swe_status", "arguments": {}},
            },
        )
        assert self.internal_token not in json.dumps(rpc_leak)
        assert "[REDACTED]" in rpc_leak["result"]["content"][0]["text"]

    def test_upstream_outage_degrades_gracefully_without_leaking_token(self) -> None:
        def _boom(payload: dict[str, Any], timeout: float) -> dict[str, Any]:
            raise RuntimeError(f"boom {self.internal_token}")

        sm_srv = self._start_sm(
            upstream_url="http://127.0.0.1:6769/mcp",
            internal_token=self.internal_token,
            upstream_rpc=_boom,
        )
        token = self._oauth_token(sm_srv.server_port)

        rpc_list = self._mcp(sm_srv.server_port, token, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        names = [t["name"] for t in rpc_list["result"]["tools"]]
        assert names == ["supermemory_search", "supermemory_list", "supermemory_save"]

        rpc_call = self._mcp(
            sm_srv.server_port,
            token,
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "swe_status", "arguments": {}},
            },
        )
        assert rpc_call["result"]["isError"] is True
        text = rpc_call["result"]["content"][0]["text"]
        assert json.loads(text) == {"ok": False, "error": "wsl_swe upstream unavailable"}
        assert self.internal_token not in json.dumps(rpc_call)

    def test_non_loopback_upstream_url_rejected_fail_closed(self) -> None:
        for bad_url in (
            "https://127.0.0.1:6769/mcp",
            "http://example.invalid:6769/mcp",
            "http://203.0.113.10:6769/mcp",
        ):
            with self.subTest(bad_url=bad_url):
                sm_srv = self._start_sm(
                    upstream_url=bad_url,
                    internal_token=self.internal_token,
                )
                assert sm_srv.upstream_rpc is None
                token = self._oauth_token(sm_srv.server_port)
                rpc_list = self._mcp(
                    sm_srv.server_port,
                    token,
                    {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                )
                names = [t["name"] for t in rpc_list["result"]["tools"]]
                assert names == ["supermemory_search", "supermemory_list", "supermemory_save"]
                rpc_call = self._mcp(
                    sm_srv.server_port,
                    token,
                    {
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": "tools/call",
                        "params": {"name": "swe_status", "arguments": {}},
                    },
                )
                assert rpc_call["error"]["code"] == -32602


if __name__ == "__main__":
    unittest.main()
