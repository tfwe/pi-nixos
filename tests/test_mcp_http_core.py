"""Unit tests for scripts/mcp_http_core.py (subpath-aware OAuth 2.1 + MCP core)."""

from __future__ import annotations

import base64
import hashlib
import http.client
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.parse
from pathlib import Path
from typing import Any
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
CORE_PATH = SCRIPTS_DIR / "mcp_http_core.py"
WRAPPER_PATH = SCRIPTS_DIR / "supermemory_mcp_http.py"

_TEST_CLIENT_ID = "swe-fixture-client"
_TEST_CLIENT_VALUE = "swe-fixture-value-0001"
_TEST_HOST = "mcp.example.invalid"
_TEST_REDIRECT = "https://client.example.invalid/oauth/callback"
_TEST_VERIFIER = "v" * 64
_TEST_CHALLENGE = (
    base64.urlsafe_b64encode(hashlib.sha256(_TEST_VERIFIER.encode("ascii")).digest())
    .rstrip(b"=")
    .decode("ascii")
)


def _load_core() -> Any:
    spec = importlib.util.spec_from_file_location("mcp_http_core", CORE_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def _encode_chunked(chunks: list[bytes]) -> bytes:
    parts: list[bytes] = []
    for chunk in chunks:
        parts.append(f"{len(chunk):x}\r\n".encode("ascii"))
        parts.append(chunk)
        parts.append(b"\r\n")
    parts.append(b"0\r\n\r\n")
    return b"".join(parts)


class NormalizeAndHelpersTests(unittest.TestCase):
    def setUp(self) -> None:
        self.core = _load_core()

    def test_normalize_base_path_valid_and_invalid(self) -> None:
        assert self.core.normalize_base_path("") == ""
        assert self.core.normalize_base_path("/") == ""
        assert self.core.normalize_base_path("swe") == "/swe"
        assert self.core.normalize_base_path("/swe/") == "/swe"
        assert self.core.normalize_base_path("/a/b/") == "/a/b"

        for bad in (
            "/swe path",
            " /swe",
            "/swe?a=1",
            "/swe#frag",
            "/swe\\bad",
            "//swe",
            "/a//b",
            "/..",
            "/swe/.",
            "/swe/../other",
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.core.normalize_base_path(bad)

    def test_config_normalizes_base_path_and_sanitize_secrets(self) -> None:
        cfg = self.core.MCPHttpConfig(base_path="/swe/")
        assert cfg.base_path == "/swe"

        redacted = self.core.sanitize_secrets(
            "leak=alpha and beta",
            ("alpha", "", "beta"),
        )
        assert redacted == "leak=[REDACTED] and [REDACTED]"

        internal_val = "test-internal-0000"  # noqa: S105
        cfg_secret = self.core.MCPHttpConfig(
            oauth_client_id="cid-1",
            oauth_client_secret="csec-1",  # noqa: S106
            internal_bearer_token=internal_val,
        )
        assert internal_val in cfg_secret.secret_values()
        assert (
            self.core.sanitize_secrets(f"tok={internal_val}", cfg_secret.secret_values())
            == "tok=[REDACTED]"
        )


class InternalBearerTokenTests(unittest.TestCase):
    def setUp(self) -> None:
        self.core = _load_core()
        self.internal_token = "test-loopback-0000"  # noqa: S105
        cfg = self.core.MCPHttpConfig(
            host="127.0.0.1",
            port=0,
            base_path="",
            oauth_client_id=_TEST_CLIENT_ID,
            oauth_client_secret=_TEST_CLIENT_VALUE,
            default_scope="mcp:swe",
            internal_bearer_token=self.internal_token,
        )
        self.server = self.core.BaseMCPServer(
            cfg,
            tools_provider=lambda: [
                {"name": "swe_ping", "description": "Ping.", "inputSchema": {"type": "object"}}
            ],
            tool_caller=lambda name, args: ({"ok": True, "tool": name}, False)
            if name == "swe_ping"
            else None,
            server_name="internal-test-mcp",
            server_version="1.0.0",
        )
        self.port = self.server.server_port
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

        def _cleanup() -> None:
            self.server.shutdown()
            self.server.server_close()
            self.thread.join(timeout=2)

        self.addCleanup(_cleanup)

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
            return resp.status, {k.lower(): v for k, v in resp.getheaders()}, resp.read()
        finally:
            conn.close()

    def test_internal_token_loopback_only_and_rejects_xff(self) -> None:
        list_body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).encode("utf-8")
        auth_headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.internal_token}",
        }

        status_ok, _, raw_ok = self._request("POST", "/mcp", body=list_body, headers=auth_headers)
        assert status_ok == 200
        tools = json.loads(raw_ok.decode("utf-8"))["result"]["tools"]
        assert [t["name"] for t in tools] == ["swe_ping"]

        status_head, _, _ = self._request(
            "HEAD", "/mcp", headers={"Authorization": f"Bearer {self.internal_token}"}
        )
        assert status_head == 200

        for xff in ("203.0.113.5", "127.0.0.1", ""):
            status_xff, _, _ = self._request(
                "POST",
                "/mcp",
                body=list_body,
                headers={**auth_headers, "X-Forwarded-For": xff},
            )
            assert status_xff == 401, f"expected 401 for X-Forwarded-For={xff!r}"

        for bad_auth in ("Bearer wrong-tok", "Bearer ébad"):
            status_bad, _, _ = self._request(
                "POST",
                "/mcp",
                body=list_body,
                headers={
                    "Content-Type": "application/json",
                    "Authorization": bad_auth,
                },
            )
            assert status_bad == 401, f"expected 401 for Authorization={bad_auth!r}"


class SubpathMCPCoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.core = _load_core()
        self.tool_calls: list[tuple[str, dict[str, Any]]] = []

        def _tools_provider() -> list[dict[str, Any]]:
            return [
                {
                    "name": "echo_tool",
                    "description": "Echo arguments back.",
                    "inputSchema": {"type": "object"},
                }
            ]

        def _tool_caller(name: str, arguments: dict[str, Any]) -> tuple[dict[str, Any], bool] | None:
            self.tool_calls.append((name, arguments))
            if name == "echo_tool":
                return {"ok": True, "echo": arguments}, False
            return None

        cfg = self.core.MCPHttpConfig(
            host="127.0.0.1",
            port=0,
            base_path="/swe/",
            oauth_client_id=_TEST_CLIENT_ID,
            oauth_client_secret=_TEST_CLIENT_VALUE,
        )
        self.server = self.core.BaseMCPServer(
            cfg,
            tools_provider=_tools_provider,
            tool_caller=_tool_caller,
            server_name="subpath-test-mcp",
            server_version="1.0.0",
        )
        self.port = self.server.server_port
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

        def _cleanup() -> None:
            self.server.shutdown()
            self.server.server_close()
            self.thread.join(timeout=2)

        self.addCleanup(_cleanup)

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

    def _full_oauth_bearer(self, *, stripped: bool = False) -> str:
        prefix = "" if stripped else "/swe"
        qs = urllib.parse.urlencode(
            {
                "response_type": "code",
                "client_id": _TEST_CLIENT_ID,
                "redirect_uri": _TEST_REDIRECT,
                "code_challenge": _TEST_CHALLENGE,
                "code_challenge_method": "S256",
                "state": "xyz",
            }
        )
        s_auth, h_auth, _ = self._request("GET", f"{prefix}/oauth/authorize?{qs}")
        assert s_auth == 302
        loc_qs = urllib.parse.parse_qs(urllib.parse.urlsplit(h_auth["location"]).query)
        code = loc_qs["code"][0]
        assert loc_qs["state"] == ["xyz"]

        form = urllib.parse.urlencode(
            {
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": _TEST_REDIRECT,
                "code_verifier": _TEST_VERIFIER,
                "client_id": _TEST_CLIENT_ID,
                "client_secret": _TEST_CLIENT_VALUE,
            }
        ).encode("utf-8")
        s_tok, _, b_tok = self._request(
            "POST",
            f"{prefix}/oauth/token",
            body=form,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        assert s_tok == 200
        tok_payload = json.loads(b_tok.decode("utf-8"))
        return str(tok_payload["access_token"])

    def _chunked_post(
        self,
        path: str,
        payload: dict[str, Any],
        bearer: str,
    ) -> tuple[int, dict[str, Any]]:
        raw = json.dumps(payload).encode("utf-8")
        mid = max(1, len(raw) // 2)
        chunked = _encode_chunked([raw[:mid], raw[mid:]])
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.putrequest("POST", path)
            conn.putheader("Content-Type", "application/json")
            conn.putheader("Authorization", f"Bearer {bearer}")
            conn.putheader("Transfer-Encoding", "chunked")
            conn.endheaders()
            conn.send(chunked)
            resp = conn.getresponse()
            body = resp.read()
            return resp.status, json.loads(body.decode("utf-8"))
        finally:
            conn.close()

    def test_subpath_oauth_discovery_and_401(self) -> None:
        hdrs = {"Host": _TEST_HOST, "X-Forwarded-Proto": "https"}
        for pr_path in (
            "/.well-known/oauth-protected-resource/swe/mcp",
            "/swe/.well-known/oauth-protected-resource",
            "/swe/.well-known/oauth-protected-resource/mcp",
            "/.well-known/oauth-protected-resource",
            "/.well-known/oauth-protected-resource/mcp",
        ):
            status, _, raw = self._request("GET", pr_path, headers=hdrs)
            assert status == 200, (pr_path, status)
            data = json.loads(raw.decode("utf-8"))
            assert data["resource"] == f"https://{_TEST_HOST}/swe/mcp"
            assert data["authorization_servers"] == [f"https://{_TEST_HOST}/swe"]
            h_status, _, h_body = self._request("HEAD", pr_path, headers=hdrs)
            assert h_status == 200, (pr_path, h_status)
            assert h_body == b""

        for as_path in (
            "/swe/.well-known/oauth-authorization-server",
            "/.well-known/oauth-authorization-server/swe",
            "/.well-known/oauth-authorization-server",
            "/.well-known/openid-configuration/swe",
            "/.well-known/openid-configuration",
        ):
            status_as, _, raw_as = self._request("GET", as_path, headers=hdrs)
            assert status_as == 200, (as_path, status_as)
            as_data = json.loads(raw_as.decode("utf-8"))
            assert as_data["issuer"] == f"https://{_TEST_HOST}/swe"
            assert as_data["authorization_endpoint"] == f"https://{_TEST_HOST}/swe/oauth/authorize"
            assert as_data["token_endpoint"] == f"https://{_TEST_HOST}/swe/oauth/token"
            h_status, _, h_body = self._request("HEAD", as_path, headers=hdrs)
            assert h_status == 200, (as_path, h_status)
            assert h_body == b""

        expected_www_auth = (
            f'Bearer resource_metadata="https://{_TEST_HOST}/swe/.well-known/oauth-protected-resource"'
        )
        for mcp_path in ("/swe/mcp", "/mcp"):
            s_post, h_post, _ = self._request("POST", mcp_path, body=b"{}", headers=hdrs)
            assert s_post == 401, (mcp_path, s_post)
            assert h_post.get("www-authenticate") == expected_www_auth

            s_head, h_head, b_head = self._request("HEAD", mcp_path, headers=hdrs)
            assert s_head == 401, (mcp_path, s_head)
            assert b_head == b""
            assert h_head.get("www-authenticate") == expected_www_auth

        # Unrelated subpaths must still 404.
        s_other, _, _ = self._request("POST", "/other/mcp", body=b"{}", headers=hdrs)
        assert s_other == 404

    def test_subpath_accepts_tailscale_stripped_oauth_and_mcp_verbs(self) -> None:
        bearer = self._full_oauth_bearer(stripped=True)

        s_init, init_resp = self._chunked_post(
            "/mcp",
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2025-11-25"},
            },
            bearer,
        )
        assert s_init == 200
        assert init_resp["result"]["serverInfo"] == {
            "name": "subpath-test-mcp",
            "version": "1.0.0",
        }

        s_call, call_resp = self._chunked_post(
            "/mcp",
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "echo_tool", "arguments": {"stripped": True}},
            },
            bearer,
        )
        assert s_call == 200
        assert call_resp["result"]["isError"] is False
        assert json.loads(call_resp["result"]["content"][0]["text"]) == {
            "ok": True,
            "echo": {"stripped": True},
        }

        auth_hdr = {"Authorization": f"Bearer {bearer}"}
        s_head, h_head, b_head = self._request("HEAD", "/mcp", headers=auth_hdr)
        assert s_head == 200
        assert b_head == b""
        assert "POST" in h_head.get("allow", "")

        s_get, _, _ = self._request("GET", "/mcp", headers=auth_hdr)
        assert s_get == 405

        s_del, _, b_del = self._request("DELETE", "/mcp", headers=auth_hdr)
        assert s_del == 204
        assert b_del == b""

        s_opt, h_opt, b_opt = self._request("OPTIONS", "/oauth/token")
        assert s_opt == 204
        assert b_opt == b""
        assert h_opt.get("access-control-allow-origin") == "*"

    def test_subpath_oauth_pkce_chunked_mcp_and_verbs(self) -> None:
        bearer = self._full_oauth_bearer()

        s_init, init_resp = self._chunked_post(
            "/swe/mcp",
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2025-11-25"},
            },
            bearer,
        )
        assert s_init == 200
        assert init_resp["result"]["protocolVersion"] == "2025-11-25"
        assert init_resp["result"]["serverInfo"] == {
            "name": "subpath-test-mcp",
            "version": "1.0.0",
        }

        s_list, list_resp = self._chunked_post(
            "/swe/mcp",
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            bearer,
        )
        assert s_list == 200
        assert [t["name"] for t in list_resp["result"]["tools"]] == ["echo_tool"]

        s_call, call_resp = self._chunked_post(
            "/swe/mcp",
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "echo_tool", "arguments": {"msg": "hi"}},
            },
            bearer,
        )
        assert s_call == 200
        assert call_resp["result"]["isError"] is False
        assert json.loads(call_resp["result"]["content"][0]["text"]) == {
            "ok": True,
            "echo": {"msg": "hi"},
        }

        s_unk, unk_resp = self._chunked_post(
            "/swe/mcp",
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "missing_tool", "arguments": {}},
            },
            bearer,
        )
        assert s_unk == 200
        assert unk_resp["error"]["code"] == -32602

        auth_hdr = {"Authorization": f"Bearer {bearer}"}
        s_head, h_head, b_head = self._request("HEAD", "/swe/mcp", headers=auth_hdr)
        assert s_head == 200
        assert b_head == b""
        assert h_head.get("mcp-protocol-version") == self.core.DEFAULT_PROTOCOL_VERSION
        head_allow = {v.strip() for v in h_head.get("allow", "").split(",") if v.strip()}
        assert {"HEAD", "POST", "DELETE"} <= head_allow

        s_get, h_get, _ = self._request("GET", "/swe/mcp", headers=auth_hdr)
        assert s_get == 405
        get_allow = {v.strip() for v in h_get.get("allow", "").split(",") if v.strip()}
        assert {"HEAD", "POST"} <= get_allow

        s_del, _, b_del = self._request("DELETE", "/swe/mcp", headers=auth_hdr)
        assert s_del == 204
        assert b_del == b""

        s_opt, h_opt, b_opt = self._request("OPTIONS", "/swe/oauth/token")
        assert s_opt == 204
        assert b_opt == b""
        assert h_opt.get("access-control-allow-origin") == "*"


class ExtraSubpathDiscoveryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.core = _load_core()
        cfg = self.core.MCPHttpConfig(
            host="127.0.0.1",
            port=0,
            base_path="",
            oauth_client_id=_TEST_CLIENT_ID,
            oauth_client_secret=_TEST_CLIENT_VALUE,
            extra_subpath_discovery=(("/swe", "mcp:swe"),),
        )
        self.server = self.core.BaseMCPServer(cfg, server_name="root-test-mcp")
        self.port = self.server.server_port
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

        def _cleanup() -> None:
            self.server.shutdown()
            self.server.server_close()
            self.thread.join(timeout=2)

        self.addCleanup(_cleanup)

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

    def test_root_server_serves_extra_subpath_discovery_only(self) -> None:
        hdrs = {"Host": _TEST_HOST, "X-Forwarded-Proto": "https"}

        pr_path = "/.well-known/oauth-protected-resource/swe/mcp"
        s_pr, _, b_pr = self._request("GET", pr_path, headers=hdrs)
        assert s_pr == 200
        pr_data = json.loads(b_pr.decode("utf-8"))
        assert pr_data == {
            "resource": f"https://{_TEST_HOST}/swe/mcp",
            "authorization_servers": [f"https://{_TEST_HOST}/swe"],
            "bearer_methods_supported": ["header"],
            "scopes_supported": ["mcp:swe"],
        }
        hs_pr, _, hb_pr = self._request("HEAD", pr_path, headers=hdrs)
        assert hs_pr == 200 and hb_pr == b""

        as_path = "/.well-known/oauth-authorization-server/swe"
        s_as, _, b_as = self._request("GET", as_path, headers=hdrs)
        assert s_as == 200
        as_data = json.loads(b_as.decode("utf-8"))
        assert as_data["issuer"] == f"https://{_TEST_HOST}/swe"
        assert as_data["authorization_endpoint"] == f"https://{_TEST_HOST}/swe/oauth/authorize"
        assert as_data["token_endpoint"] == f"https://{_TEST_HOST}/swe/oauth/token"
        assert as_data["scopes_supported"] == ["mcp:swe"]
        hs_as, _, hb_as = self._request("HEAD", as_path, headers=hdrs)
        assert hs_as == 200 and hb_as == b""

        # Root server's own discovery remains root-scoped with DEFAULT_SCOPE.
        s_root_pr, _, b_root_pr = self._request(
            "GET", "/.well-known/oauth-protected-resource", headers=hdrs
        )
        assert s_root_pr == 200
        root_pr = json.loads(b_root_pr.decode("utf-8"))
        assert root_pr["resource"] == f"https://{_TEST_HOST}/mcp"
        assert root_pr["authorization_servers"] == [f"https://{_TEST_HOST}"]
        assert root_pr["scopes_supported"] == [self.core.DEFAULT_SCOPE]

        s_root_as, _, b_root_as = self._request(
            "GET", "/.well-known/oauth-authorization-server", headers=hdrs
        )
        assert s_root_as == 200
        root_as = json.loads(b_root_as.decode("utf-8"))
        assert root_as["issuer"] == f"https://{_TEST_HOST}"
        assert root_as["authorization_endpoint"] == f"https://{_TEST_HOST}/oauth/authorize"
        assert root_as["token_endpoint"] == f"https://{_TEST_HOST}/oauth/token"
        assert root_as["scopes_supported"] == [self.core.DEFAULT_SCOPE]

        # Root server does not serve /swe/mcp itself.
        s_swe_mcp, _, _ = self._request("POST", "/swe/mcp", body=b"{}", headers=hdrs)
        assert s_swe_mcp == 404

        with self.assertRaises(ValueError):
            self.core.MCPHttpConfig(extra_subpath_discovery=(("", "mcp:swe"),))

    def test_supermemory_env_parses_extra_subpath_discovery(self) -> None:
        spec = importlib.util.spec_from_file_location("supermemory_mcp_http_env_test", WRAPPER_PATH)
        assert spec is not None and spec.loader is not None
        wrap_mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = wrap_mod
        spec.loader.exec_module(wrap_mod)

        with mock.patch.dict(
            os.environ,
            {"SUPERMEMORY_MCP_EXTRA_SUBPATH_DISCOVERY": "/swe:mcp:swe"},
            clear=True,
        ):
            cfg = wrap_mod.load_config_from_env()
            assert cfg.extra_subpath_discovery == (("/swe", "mcp:swe"),)

        with mock.patch.dict(os.environ, {}, clear=True):
            cfg_empty = wrap_mod.load_config_from_env()
            assert cfg_empty.extra_subpath_discovery == ()


class PythonPathIsolationTests(unittest.TestCase):
    def test_wrapper_imports_core_from_pythonpath_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            core_dir = tmp_path / "core_pkg"
            script_dir = tmp_path / "wrapper_only"
            core_dir.mkdir()
            script_dir.mkdir()
            shutil.copy2(CORE_PATH, core_dir / "mcp_http_core.py")
            copied_wrapper = script_dir / "supermemory_mcp_http.py"
            shutil.copy2(WRAPPER_PATH, copied_wrapper)

            probe = (
                "import importlib.util, json, sys; "
                "from pathlib import Path; "
                f"script_dir = {str(script_dir)!r}; "
                f"wrapper_path = {str(copied_wrapper)!r}; "
                "spec = importlib.util.spec_from_file_location('sm_wrap', wrapper_path); "
                "mod = importlib.util.module_from_spec(spec); "
                "sys.modules['sm_wrap'] = mod; "
                "spec.loader.exec_module(mod); "
                "import mcp_http_core; "
                "expected = ["
                "'ServerConfig', 'SupermemoryMCPServer', 'SupermemoryMCPHandler', "
                "'BackendError', '_make_default_backend_post', 'get_mcp_tools', "
                "'load_config_from_env', 'sanitize_text', 'derive_public_base_url', "
                "'OAuthStore', 'RateLimiter', 'parse_args', 'main'"
                "]; "
                "missing = [s for s in expected if not hasattr(mod, s)]; "
                "print(json.dumps({"
                "'core_file': str(Path(mcp_http_core.__file__).resolve()), "
                "'script_dir_in_sys_path': script_dir in sys.path, "
                "'missing': missing"
                "}))"
            )
            env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
            env["PYTHONPATH"] = str(core_dir)
            proc = subprocess.run(  # noqa: S603
                [sys.executable, "-c", probe],
                env=env,
                capture_output=True,
                text=True,
                check=True,
                cwd=str(tmp_path),
            )
            result = json.loads(proc.stdout.strip())
            assert Path(result["core_file"]).parent == core_dir.resolve()
            assert result["script_dir_in_sys_path"] is False
            assert result["missing"] == []


if __name__ == "__main__":
    unittest.main()
