"""Unit tests for scripts/wsl_swe_mcp_http.py (OAuth 2.1 subpath /swe + 9 swe_* tools)."""

from __future__ import annotations

import base64
import hashlib
import http.client
import importlib.util
import io
import json
import os
import subprocess
import sys
import threading
import unittest
import urllib.parse
from pathlib import Path
from typing import Any
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT_PATH = REPO_ROOT / "scripts" / "wsl_swe_mcp_http.py"

_TEST_CLIENT_ID = "swe-test-client-id"
_TEST_CLIENT_VALUE = "swe-test-client-secret-0001"
_TEST_HOST = "mcp.example.invalid"
_TEST_REDIRECT = "https://client.example.invalid/oauth/callback"
_TEST_VERIFIER = "w" * 64
_TEST_CHALLENGE = (
    base64.urlsafe_b64encode(hashlib.sha256(_TEST_VERIFIER.encode("ascii")).digest())
    .rstrip(b"=")
    .decode("ascii")
)


def _load_module() -> Any:
    spec = importlib.util.spec_from_file_location("wsl_swe_mcp_http", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


class FakeClock:
    def __init__(self, start: float = 2000.0) -> None:
        self._lock = threading.Lock()
        self._now = start

    def __call__(self) -> float:
        with self._lock:
            return self._now


class WslSweMCPHttpTests(unittest.TestCase):
    def setUp(self) -> None:
        self.mod = _load_module()
        self.wsl_calls: list[tuple[list[str], float, str | None]] = []
        self.wsl_handler: Any = self._default_wsl_run
        self.server, self.thread, self.clock = self._start_server()
        self.port = self.server.server_port

    def _start_server(self, **config_overrides: Any) -> tuple[Any, threading.Thread, FakeClock]:
        clock = FakeClock()
        defaults: dict[str, Any] = {
            "host": "127.0.0.1",
            "port": 0,
            "oauth_client_id": _TEST_CLIENT_ID,
            "oauth_client_secret": _TEST_CLIENT_VALUE,
            "token_ttl_seconds": 3600,
            "code_ttl_seconds": 300,
        }
        defaults.update(config_overrides)
        config = self.mod.WslSweConfig(**defaults)
        server = self.mod.WslSweMCPServer(
            config,
            wsl_run=self._dispatch_wsl,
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

    def _default_wsl_run(
        self,
        argv: list[str],
        timeout: float,
        stdin_text: str | None,
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            args=["/run/current-system/sw/bin/wsl-run", *argv],
            returncode=0,
            stdout=f"ok:{argv[0]}",
            stderr="",
        )

    def _dispatch_wsl(
        self,
        argv: list[str],
        timeout: float,
        stdin_text: str | None,
    ) -> subprocess.CompletedProcess[str]:
        self.wsl_calls.append((list(argv), timeout, stdin_text))
        return self.wsl_handler(argv, timeout, stdin_text)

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

    def _full_oauth_token(self, *, stripped: bool = False) -> tuple[str, str]:
        prefix = "" if stripped else "/swe"
        qs = urllib.parse.urlencode(
            {
                "response_type": "code",
                "client_id": _TEST_CLIENT_ID,
                "redirect_uri": _TEST_REDIRECT,
                "code_challenge": _TEST_CHALLENGE,
                "code_challenge_method": "S256",
                "state": "swe-state",
            }
        )
        status, headers, _ = self._request("GET", f"{prefix}/oauth/authorize?{qs}")
        assert status == 302
        parsed_qs = urllib.parse.parse_qs(urllib.parse.urlsplit(headers["location"]).query)
        assert parsed_qs["state"] == ["swe-state"]
        code = parsed_qs["code"][0]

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
        t_status, t_headers, t_raw = self._request(
            "POST",
            f"{prefix}/oauth/token",
            body=body,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        assert t_status == 200, (t_status, t_raw)
        assert t_headers.get("cache-control") == "no-store"
        payload = json.loads(t_raw.decode("utf-8"))
        assert payload["token_type"] == "Bearer"  # noqa: S105
        return str(payload["access_token"]), str(payload["scope"])

    def _call_tool(
        self,
        token: str,
        name: str,
        arguments: dict[str, Any],
        req_id: int = 1,
        *,
        path: str = "/swe/mcp",
    ) -> tuple[dict[str, Any], bool]:
        payload = {
            "jsonrpc": "2.0",
            "id": req_id,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        }
        status, _, raw = self._request(
            "POST",
            path,
            body=json.dumps(payload).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {token}",
            },
        )
        assert status == 200, (status, raw)
        rpc = json.loads(raw.decode("utf-8"))
        assert "result" in rpc, rpc
        result = rpc["result"]
        return json.loads(result["content"][0]["text"]), bool(result["isError"])

    def test_oauth_subpath_discovery_head_and_pkce_flow(self) -> None:
        assert self.mod.DEFAULT_BASE_PATH == "/swe"
        assert self.server.config.base_path == "/swe"
        hdrs = {"Host": _TEST_HOST, "X-Forwarded-Proto": "https"}

        for pr_path in (
            "/.well-known/oauth-protected-resource/swe/mcp",
            "/swe/.well-known/oauth-protected-resource",
            "/.well-known/oauth-protected-resource",
            "/.well-known/oauth-protected-resource/mcp",
        ):
            status, _, raw = self._request("GET", pr_path, headers=hdrs)
            assert status == 200, (pr_path, status)
            data = json.loads(raw.decode("utf-8"))
            assert data["resource"] == f"https://{_TEST_HOST}/swe/mcp"
            assert data["authorization_servers"] == [f"https://{_TEST_HOST}/swe"]
            assert data["scopes_supported"] == ["mcp:swe"]

        for as_path in (
            "/swe/.well-known/oauth-authorization-server",
            "/.well-known/oauth-authorization-server/swe",
            "/.well-known/oauth-authorization-server",
        ):
            status_as, _, raw_as = self._request("GET", as_path, headers=hdrs)
            assert status_as == 200, (as_path, status_as)
            as_data = json.loads(raw_as.decode("utf-8"))
            assert as_data["issuer"] == f"https://{_TEST_HOST}/swe"
            assert as_data["authorization_endpoint"] == f"https://{_TEST_HOST}/swe/oauth/authorize"
            assert as_data["token_endpoint"] == f"https://{_TEST_HOST}/swe/oauth/token"
            assert as_data["scopes_supported"] == ["mcp:swe"]

        expected_www_auth = (
            f'Bearer resource_metadata="https://{_TEST_HOST}/.well-known/oauth-protected-resource/swe/mcp"'
        )
        for mcp_path in ("/swe/mcp", "/mcp"):
            s_unauth_head, h_unauth_head, b_unauth_head = self._request(
                "HEAD", mcp_path, headers=hdrs
            )
            assert s_unauth_head == 401, (mcp_path, s_unauth_head)
            assert b_unauth_head == b""
            assert h_unauth_head.get("www-authenticate") == expected_www_auth

        s_other, _, _ = self._request("POST", "/other/mcp", body=b"{}", headers=hdrs)
        assert s_other == 404

        bearer, scope = self._full_oauth_token()
        assert scope == "mcp:swe"

        for mcp_path in ("/swe/mcp", "/mcp"):
            s_auth_head, h_auth_head, b_auth_head = self._request(
                "HEAD",
                mcp_path,
                headers={**hdrs, "Authorization": f"Bearer {bearer}"},
            )
            assert s_auth_head == 200, (mcp_path, s_auth_head)
            assert b_auth_head == b""
            assert "POST" in h_auth_head.get("allow", "")

    def test_funnel_port_443_stripped_paths_oauth_and_mcp_flow(self) -> None:
        hdrs = {"Host": _TEST_HOST, "X-Forwarded-Proto": "https"}
        expected_www_auth = (
            f'Bearer resource_metadata="https://{_TEST_HOST}/.well-known/oauth-protected-resource/swe/mcp"'
        )

        s_unauth_post, h_unauth_post, _ = self._request("POST", "/mcp", body=b"{}", headers=hdrs)
        assert s_unauth_post == 401
        assert h_unauth_post.get("www-authenticate") == expected_www_auth

        s_unauth_head, h_unauth_head, b_unauth_head = self._request(
            "HEAD", "/mcp", headers=hdrs
        )
        assert s_unauth_head == 401
        assert b_unauth_head == b""
        assert h_unauth_head.get("www-authenticate") == expected_www_auth

        bearer, scope = self._full_oauth_token(stripped=True)
        assert scope == "mcp:swe"

        auth_hdrs = {**hdrs, "Authorization": f"Bearer {bearer}"}
        s_init, _, raw_init = self._request(
            "POST",
            "/mcp",
            body=json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {"protocolVersion": "2025-03-26"},
                }
            ).encode("utf-8"),
            headers={"Content-Type": "application/json", **auth_hdrs},
        )
        assert s_init == 200
        init_res = json.loads(raw_init.decode("utf-8"))["result"]
        assert init_res["serverInfo"] == {"name": "wsl-swe-remote-mcp", "version": "0.1.0"}

        self.wsl_calls.clear()
        data, is_err = self._call_tool(bearer, "swe_status", {}, path="/mcp")
        assert not is_err and data["ok"] is True
        assert self.wsl_calls == [(["status"], 15.0, None)]

        s_head, h_head, b_head = self._request("HEAD", "/mcp", headers=auth_hdrs)
        assert s_head == 200 and b_head == b""
        assert "POST" in h_head.get("allow", "")

        s_del, _, b_del = self._request("DELETE", "/mcp", headers=auth_hdrs)
        assert s_del == 204 and b_del == b""

    def test_initialize_and_tools_list_return_all_nine_tools(self) -> None:
        bearer, _ = self._full_oauth_token()

        status_init, _, raw_init = self._request(
            "POST",
            "/swe/mcp",
            body=json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {"protocolVersion": "2025-03-26"},
                }
            ).encode("utf-8"),
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {bearer}"},
        )
        assert status_init == 200
        init_res = json.loads(raw_init.decode("utf-8"))["result"]
        assert init_res["serverInfo"] == {"name": "wsl-swe-remote-mcp", "version": "0.1.0"}

        status_list, _, raw_list = self._request(
            "POST",
            "/swe/mcp",
            body=json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}).encode("utf-8"),
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {bearer}"},
        )
        assert status_list == 200
        tools = json.loads(raw_list.decode("utf-8"))["result"]["tools"]
        names = [t["name"] for t in tools]
        assert names == [
            "swe_status",
            "swe_read_file",
            "swe_diff",
            "swe_branch",
            "swe_apply_patch",
            "swe_check",
            "swe_staged_run",
            "swe_staged_job",
            "swe_github",
        ]
        for tool in tools:
            assert tool["inputSchema"]["type"] == "object"
        check_tool = next(t for t in tools if t["name"] == "swe_check")
        assert "swe_staged_run" in check_tool["description"]

    def test_tools_dispatch_exact_argv_and_stdin(self) -> None:
        bearer, _ = self._full_oauth_token()

        # swe_status (default)
        self.wsl_calls.clear()
        data, is_err = self._call_tool(bearer, "swe_status", {})
        assert not is_err and data["ok"] is True
        assert self.wsl_calls == [(["status"], 15.0, None)]

        # swe_status (include_log + log_count clamped to 20)
        self.wsl_calls.clear()
        data, is_err = self._call_tool(
            bearer, "swe_status", {"include_log": True, "log_count": 99}
        )
        assert not is_err and data["ok"] is True and data["log_count"] == 20
        assert self.wsl_calls == [(["status"], 15.0, None), (["git-log", "20"], 15.0, None)]

        # swe_read_file (line slicing on large >16KB file + 300-line clamp)
        lines = [f"line-{i:04d} " + ("x" * 60) for i in range(1, 501)]
        assert len("\n".join(lines).encode("utf-8")) > 16384
        self.wsl_handler = lambda argv, timeout, stdin_text: subprocess.CompletedProcess(
            args=argv, returncode=0, stdout="\n".join(lines), stderr=""
        )
        self.wsl_calls.clear()
        data, is_err = self._call_tool(
            bearer, "swe_read_file", {"path": "README.md", "start_line": 10, "end_line": 450}
        )
        assert not is_err and data["ok"] is True
        assert data["start_line"] == 10
        assert data["end_line"] == 309  # clamped to max 300 lines
        assert data["total_lines"] == 500
        assert self.wsl_calls == [(["read-file", "README.md"], 15.0, None)]
        content_lines = data["content"].splitlines()
        assert content_lines[0].startswith("line-0010 ")
        assert data["truncated"] is True

        # Restore default runner
        self.wsl_handler = self._default_wsl_run

        # swe_diff
        self.wsl_calls.clear()
        self._call_tool(bearer, "swe_diff", {})
        self._call_tool(bearer, "swe_diff", {"cached": True})
        assert self.wsl_calls == [
            (["git-diff"], 15.0, None),
            (["git-diff", "--cached"], 15.0, None),
        ]

        # swe_branch (checkout + clean + empty branch rejected)
        self.wsl_calls.clear()
        data, is_err = self._call_tool(
            bearer, "swe_branch", {"action": "checkout", "branch": "feat/demo"}
        )
        assert not is_err and data["ok"] is True
        assert self.wsl_calls == [
            (["git-sync"], 20.0, None),
            (["git-branch", "feat/demo"], 20.0, None),
        ]

        self.wsl_calls.clear()
        data, is_err = self._call_tool(bearer, "swe_branch", {"action": "checkout", "branch": ""})
        assert is_err and not data["ok"]
        assert self.wsl_calls == []

        self.wsl_calls.clear()
        data, is_err = self._call_tool(bearer, "swe_branch", {"action": "clean"})
        assert not is_err and data["ok"] is True
        assert self.wsl_calls == [(["git-clean"], 20.0, None)]

        # swe_apply_patch (stdin + empty + oversized)
        sample_patch = "--- a/a.txt\n+++ b/a.txt\n@@ -1 +1 @@\n-old\n+new\n"
        self.wsl_calls.clear()
        data, is_err = self._call_tool(bearer, "swe_apply_patch", {"patch": sample_patch})
        assert not is_err and data["ok"] is True
        assert self.wsl_calls == [(["apply-patch"], 20.0, sample_patch)]

        self.wsl_calls.clear()
        data, is_err = self._call_tool(bearer, "swe_apply_patch", {"patch": "   "})
        assert is_err and not data["ok"]
        data, is_err = self._call_tool(bearer, "swe_apply_patch", {"patch": "x" * 262145})
        assert is_err and not data["ok"]
        assert self.wsl_calls == []

        # swe_check (all 4 modes + invalid py-compile target)
        self.wsl_calls.clear()
        self._call_tool(bearer, "swe_check", {"mode": "py-compile", "target": "scripts/a.py"})
        self._call_tool(bearer, "swe_check", {"mode": "pytest"})
        self._call_tool(bearer, "swe_check", {"mode": "pytest", "target": "tests/test_a.py"})
        self._call_tool(bearer, "swe_check", {"mode": "check-fast"})
        self._call_tool(bearer, "swe_check", {"mode": "check-full"})
        assert self.wsl_calls == [
            (["py-compile", "scripts/a.py"], 20.0, None),
            (["pytest"], 45.0, None),
            (["pytest", "tests/test_a.py"], 45.0, None),
            (["check", "--skip-nix-eval"], 45.0, None),
            (["check"], 120.0, None),
        ]

        self.wsl_calls.clear()
        _, is_err = self._call_tool(bearer, "swe_check", {"mode": "py-compile", "target": "a.txt"})
        assert is_err and self.wsl_calls == []
        for bad_target in ("--basetemp=/tmp/x", "-p evil"):
            data, is_err = self._call_tool(
                bearer, "swe_check", {"mode": "pytest", "target": bad_target}
            )
            assert is_err is True and not data["ok"]
        data, is_err = self._call_tool(bearer, "swe_read_file", {"path": "-v"})
        assert is_err is True and not data["ok"]
        data, is_err = self._call_tool(
            bearer, "swe_branch", {"action": "checkout", "branch": "--help"}
        )
        assert is_err is True and not data["ok"]
        assert self.wsl_calls == []

        # swe_staged_run (with and without issue)
        self.wsl_calls.clear()
        self._call_tool(
            bearer,
            "swe_staged_run",
            {
                "branch": "feat/job",
                "title": "Add job",
                "task": "Implement X\nVerify Y",
                "repo": "pi-nixos",
                "issue": 42,
            },
        )
        self._call_tool(
            bearer,
            "swe_staged_run",
            {"branch": "feat/job2", "title": "Add job 2", "task": "Do Z"},
        )
        assert self.wsl_calls == [
            (
                ["staged-run", "--repo", "pi-nixos", "--issue", "42", "feat/job", "Add job"],
                20.0,
                "Implement X\nVerify Y",
            ),
            (["staged-run", "--repo", "pi-nixos", "feat/job2", "Add job 2"], 20.0, "Do Z"),
        ]

        # swe_staged_job (status, logs clamped, cancel, missing job_id rejected)
        self.wsl_calls.clear()
        self._call_tool(bearer, "swe_staged_job", {"action": "status"})
        self._call_tool(
            bearer, "swe_staged_job", {"action": "status", "job_id": "20261218T000000Z-deadbeef"}
        )
        self._call_tool(
            bearer,
            "swe_staged_job",
            {"action": "logs", "job_id": "20261218T000000Z-deadbeef", "lines": 500},
        )
        self._call_tool(
            bearer, "swe_staged_job", {"action": "cancel", "job_id": "20261218T000000Z-deadbeef"}
        )
        assert self.wsl_calls == [
            (["staged-status"], 15.0, None),
            (["staged-status", "20261218T000000Z-deadbeef"], 15.0, None),
            (["staged-logs", "20261218T000000Z-deadbeef", "200"], 15.0, None),
            (["staged-cancel", "20261218T000000Z-deadbeef"], 15.0, None),
        ]

        self.wsl_calls.clear()
        _, err_logs = self._call_tool(bearer, "swe_staged_job", {"action": "logs"})
        _, err_cancel = self._call_tool(bearer, "swe_staged_job", {"action": "cancel"})
        assert err_logs and err_cancel and self.wsl_calls == []

        # swe_github (all 8 actions)
        self.wsl_calls.clear()
        self._call_tool(
            bearer, "swe_github", {"action": "commit", "message": "feat: msg\n\ndetail"}
        )
        self._call_tool(bearer, "swe_github", {"action": "push"})
        self._call_tool(
            bearer, "swe_github", {"action": "pr-draft", "title": "My PR", "body": "PR body"}
        )
        self._call_tool(bearer, "swe_github", {"action": "pr-checks"})
        self._call_tool(bearer, "swe_github", {"action": "pr-checks", "number": 12})
        self._call_tool(bearer, "swe_github", {"action": "pr-list"})
        self._call_tool(bearer, "swe_github", {"action": "issue-list"})
        self._call_tool(bearer, "swe_github", {"action": "issue-view", "number": 7})
        self._call_tool(bearer, "swe_github", {"action": "pr-run-log", "run_id": "123456"})
        assert self.wsl_calls == [
            (["git-commit", "--stdin"], 30.0, "feat: msg\n\ndetail"),
            (["git-push"], 30.0, None),
            (["pr-draft", "My PR"], 30.0, "PR body"),
            (["pr-checks"], 30.0, None),
            (["pr-checks", "12"], 30.0, None),
            (["pr-list"], 30.0, None),
            (["issue-list"], 30.0, None),
            (["issue-view", "7"], 30.0, None),
            (["pr-run-log", "123456"], 30.0, None),
        ]

        self.wsl_calls.clear()
        _, err_iv = self._call_tool(bearer, "swe_github", {"action": "issue-view"})
        _, err_rl = self._call_tool(
            bearer, "swe_github", {"action": "pr-run-log", "run_id": "abc"}
        )
        assert err_iv and err_rl and self.wsl_calls == []

    def test_error_handling_truncation_redaction_and_control_char_rejection(self) -> None:
        bearer, _ = self._full_oauth_token()

        # Exit code 255 -> wsl_host_unreachable
        self.wsl_handler = lambda argv, timeout, stdin_text: subprocess.CompletedProcess(
            args=argv, returncode=255, stdout="", stderr="ssh: connect failed"
        )
        data, is_err = self._call_tool(bearer, "swe_status", {})
        assert is_err is True
        assert data["ok"] is False
        assert data["error"] == "wsl_host_unreachable"
        assert "hint" in data

        # TimeoutExpired -> wsl_command_timeout
        def _raise_timeout(
            argv: list[str], timeout: float, stdin_text: str | None
        ) -> subprocess.CompletedProcess[str]:
            raise subprocess.TimeoutExpired(cmd=argv, timeout=timeout)

        self.wsl_handler = _raise_timeout
        data, is_err = self._call_tool(bearer, "swe_check", {"mode": "check-full"})
        assert is_err is True
        assert data == {"ok": False, "error": "wsl_command_timeout", "timeout_seconds": 120.0}

        # OSError -> sanitized error
        def _raise_oserror(
            argv: list[str], timeout: float, stdin_text: str | None
        ) -> subprocess.CompletedProcess[str]:
            raise FileNotFoundError(f"missing bin with {_TEST_CLIENT_VALUE}")

        self.wsl_handler = _raise_oserror
        data, is_err = self._call_tool(bearer, "swe_status", {})
        assert is_err is True
        assert _TEST_CLIENT_VALUE not in data["error"]
        assert "[REDACTED]" in data["error"]

        # Oversized stdout truncated cleanly with marker
        self.wsl_handler = lambda argv, timeout, stdin_text: subprocess.CompletedProcess(
            args=argv, returncode=0, stdout="A" * 20000, stderr=""
        )
        data, is_err = self._call_tool(bearer, "swe_diff", {})
        assert is_err is False
        assert data["truncated"] is True
        assert data["stdout"].endswith("\n... [truncated]")
        assert len(data["stdout"].encode("utf-8")) <= 16384 + len(b"\n... [truncated]")

        # OAuth secrets redacted from tool error output
        self.wsl_handler = lambda argv, timeout, stdin_text: subprocess.CompletedProcess(
            args=argv,
            returncode=1,
            stdout=f"out {_TEST_CLIENT_ID}",
            stderr=f"err {_TEST_CLIENT_VALUE}",
        )
        data, is_err = self._call_tool(bearer, "swe_status", {})
        assert is_err is True
        assert _TEST_CLIENT_ID not in data["stdout"]
        assert _TEST_CLIENT_VALUE not in data["stderr"]
        assert "[REDACTED]" in data["stdout"]
        assert "[REDACTED]" in data["stderr"]

        # Control chars / newlines / NUL in argv rejected fail-closed without calling wsl_run
        self.wsl_calls.clear()
        for bad_path in ("a\nb.py", "a\rb.py", "a\x00b.py"):
            data, is_err = self._call_tool(bearer, "swe_read_file", {"path": bad_path})
            assert is_err is True and not data["ok"]
        data, is_err = self._call_tool(
            bearer, "swe_branch", {"action": "checkout", "branch": "feat/bad\nbranch"}
        )
        assert is_err is True and not data["ok"]
        assert self.wsl_calls == []

    def test_main_fails_closed_without_oauth_credentials(self) -> None:
        stderr_buf = io.StringIO()
        with (
            mock.patch.dict(os.environ, {}, clear=True),
            mock.patch.object(sys, "stderr", stderr_buf),
        ):
            rc = self.mod.main(["--host", "127.0.0.1", "--port", "0"])
        assert rc == 1
        assert "WSL_SWE_MCP_OAUTH_CLIENT_ID" in stderr_buf.getvalue()
