"""Unit tests for scripts/supermemory_mcp_http.py (OAuth 2.1 + Streamable HTTP MCP)."""

from __future__ import annotations

import base64
import hashlib
import http.client
import importlib.util
import json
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


class SupermemoryMCPHttpTests(unittest.TestCase):
    def setUp(self) -> None:
        self.mod = _load_module()
        self.backend_calls: list[tuple[str, dict[str, Any]]] = []
        self.backend_handler: Any = self._default_backend

        config = self.mod.ServerConfig(
            host="127.0.0.1",
            port=0,
            supermemory_base_url="http://127.0.0.1:6767",
            container_tag="drive-ai-memory",
            supermemory_api_key=_TEST_BACKEND_KEY,
            oauth_client_id=_TEST_CLIENT_ID,
            oauth_client_secret=_TEST_CLIENT_VALUE,
            token_ttl_seconds=3600,
            code_ttl_seconds=300,
        )
        self.server = self.mod.SupermemoryMCPServer(config, backend_post=self._dispatch_backend)
        self.port = self.server.server_port
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)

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


if __name__ == "__main__":
    unittest.main()
