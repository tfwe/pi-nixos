"""Unit and mocked-HTTP tests for modules/hermes/local-llm-status.py (Issue #79, D-30)."""

from __future__ import annotations

import importlib.util
import json
import os
import socket
import stat
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = REPO_ROOT / "modules" / "hermes" / "local-llm-status.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("local_llm_status", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


lls = _load_module()


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _write_mock_wake_pc(directory: Path, exit_code: int, message: str) -> Path:
    script = directory / "wake-pc"
    script.write_text(
        f"#!/bin/sh\necho '{message}'\nexit {exit_code}\n",
        encoding="utf-8",
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return script


class _MockState:
    def __init__(self) -> None:
        self.models: list[str] = ["qwen4-35b-a3b-balanced"]
        self.models_status: int = 200
        self.chat_delay_s: float = 0.0
        self.chat_calls: int = 0
        self.models_calls: int = 0


def _start_mock_server(state: _MockState) -> tuple[ThreadingHTTPServer, int]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

        def do_GET(self) -> None:
            if self.path != "/v1/models":
                self.send_response(404)
                self.end_headers()
                return
            state.models_calls += 1
            body = json.dumps(
                {"object": "list", "data": [{"id": m} for m in state.models]}
            ).encode("utf-8")
            self.send_response(state.models_status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self) -> None:
            if self.path != "/v1/chat/completions":
                self.send_response(404)
                self.end_headers()
                return
            state.chat_calls += 1
            length = int(self.headers.get("Content-Length", "0"))
            _ = self.rfile.read(length)
            if state.chat_delay_s > 0:
                time.sleep(state.chat_delay_s)
                return
            chunk = json.dumps({"choices": [{"delta": {"content": "OK"}}]})
            payload = f"data: {chunk}\n\ndata: [DONE]\n\n".encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.write(payload)
            self.wfile.flush()

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = int(server.server_address[1])
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, port


class LocalLlmStatusTests(unittest.TestCase):
    def _run_cli(
        self,
        env_file: Path,
        wake_pc: Path,
        extra_args: list[str] | None = None,
    ) -> tuple[int, dict[str, object], str]:
        import io
        from contextlib import redirect_stdout

        buf = io.StringIO()
        argv = ["--env-file", str(env_file), "--json", *(extra_args or [])]
        old_wake = os.environ.get("WAKE_PC_CMD")
        os.environ["WAKE_PC_CMD"] = str(wake_pc)
        try:
            with redirect_stdout(buf):
                rc = lls.main(argv)
        finally:
            if old_wake is None:
                os.environ.pop("WAKE_PC_CMD", None)
            else:
                os.environ["WAKE_PC_CMD"] = old_wake
        raw = buf.getvalue()
        return rc, json.loads(raw), raw

    def test_pc_offline_short_circuits_http(self) -> None:
        state = _MockState()
        server, port = _start_mock_server(state)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                tmp_dir = Path(tmp)
                wake_pc = _write_mock_pc = _write_mock_wake_pc(
                    tmp_dir, 1, "PC is offline (SSH unreachable)."
                )
                self.assertEqual(wake_pc, _write_mock_pc)
                env_file = tmp_dir / "local-llm-status.env"
                env_file.write_text(
                    f"STRATA_ARBITER_URL=http://127.0.0.1:{port}/v1\n"
                    f"LMSTUDIO_URL=http://127.0.0.1:{port}/v1\n",
                    encoding="utf-8",
                )
                rc, report, _ = self._run_cli(env_file, wake_pc)
                self.assertEqual(rc, 1)
                self.assertEqual(report["status"], "pc_offline")
                self.assertFalse(report["pc_online"])
                self.assertEqual(state.models_calls, 0)
        finally:
            server.shutdown()
            server.server_close()

    def test_port_refused(self) -> None:
        closed_port = _free_port()
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            wake_pc = _write_mock_wake_pc(tmp_dir, 0, "PC is awake (SSH reachable).")
            env_file = tmp_dir / "local-llm-status.env"
            env_file.write_text(
                f"STRATA_ARBITER_URL=http://127.0.0.1:{closed_port}/v1\n",
                encoding="utf-8",
            )
            rc, report, _ = self._run_cli(
                env_file, wake_pc, ["--endpoint", "strata-qwen4", "--timeout", "1.0"]
            )
            self.assertEqual(rc, 1)
            self.assertEqual(report["status"], "port_refused")
            ep = report["endpoints"]["strata-qwen4"]
            self.assertEqual(ep["status"], "port_refused")

    def test_models_empty(self) -> None:
        state = _MockState()
        state.models = []
        server, port = _start_mock_server(state)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                tmp_dir = Path(tmp)
                wake_pc = _write_mock_wake_pc(tmp_dir, 0, "PC is awake.")
                env_file = tmp_dir / "local-llm-status.env"
                env_file.write_text(
                    f"STRATA_ARBITER_URL=http://127.0.0.1:{port}/v1\n",
                    encoding="utf-8",
                )
                rc, report, _ = self._run_cli(
                    env_file, wake_pc, ["--endpoint", "strata-qwen4"]
                )
                self.assertEqual(rc, 1)
                self.assertEqual(report["status"], "models_empty")
                self.assertEqual(report["endpoints"]["strata-qwen4"]["models_count"], 0)
        finally:
            server.shutdown()
            server.server_close()

    def test_ok_models_default_is_zero_token(self) -> None:
        state = _MockState()
        server, port = _start_mock_server(state)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                tmp_dir = Path(tmp)
                wake_pc = _write_mock_wake_pc(tmp_dir, 0, "PC is awake.")
                env_file = tmp_dir / "local-llm-status.env"
                env_file.write_text(
                    f"STRATA_ARBITER_URL=http://127.0.0.1:{port}/v1\n"
                    f"LMSTUDIO_URL=http://127.0.0.1:{port}/v1\n",
                    encoding="utf-8",
                )
                rc, report, _ = self._run_cli(env_file, wake_pc)
                self.assertEqual(rc, 0)
                self.assertEqual(report["status"], "ok")
                self.assertFalse(report["probe_chat"])
                self.assertEqual(state.chat_calls, 0)
                self.assertEqual(state.models_calls, 2)
        finally:
            server.shutdown()
            server.server_close()

    def test_probe_chat_ok_and_stalled(self) -> None:
        state = _MockState()
        server, port = _start_mock_server(state)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                tmp_dir = Path(tmp)
                wake_pc = _write_mock_wake_pc(tmp_dir, 0, "PC is awake.")
                env_file = tmp_dir / "local-llm-status.env"
                env_file.write_text(
                    f"STRATA_ARBITER_URL=http://127.0.0.1:{port}/v1\n",
                    encoding="utf-8",
                )
                rc_ok, rep_ok, _ = self._run_cli(
                    env_file,
                    wake_pc,
                    ["--endpoint", "strata-qwen4", "--probe-chat", "--chat-timeout", "2.0"],
                )
                self.assertEqual(rc_ok, 0)
                self.assertEqual(rep_ok["status"], "ok")
                self.assertEqual(rep_ok["endpoints"]["strata-qwen4"]["probe_chat"], "ok")

                state.chat_delay_s = 0.6
                rc_stall, rep_stall, _ = self._run_cli(
                    env_file,
                    wake_pc,
                    ["--endpoint", "strata-qwen4", "--probe-chat", "--chat-timeout", "0.2"],
                )
                self.assertEqual(rc_stall, 1)
                self.assertEqual(rep_stall["status"], "chat_stalled")
                self.assertEqual(
                    rep_stall["endpoints"]["strata-qwen4"]["probe_chat"], "stalled"
                )
        finally:
            server.shutdown()
            server.server_close()

    def test_redaction_strips_tailscale_ips_and_keys(self) -> None:
        fake_ip = ".".join(["100", "64", "99", "42"])
        fake_key = "sk-" + "testsecretvalue123456"
        sample = f"Failed connecting to http://{fake_ip}:8081/v1 with Bearer {fake_key}"
        redacted = lls.redact_text(sample, [fake_ip, fake_key])
        self.assertNotIn(fake_ip, redacted)
        self.assertNotIn(fake_key, redacted)
        self.assertIn("<redacted>", redacted)

    def test_missing_env_file_exits_2(self) -> None:
        rc = lls.main(["--env-file", "/nonexistent/local-llm-status.env"])
        self.assertEqual(rc, 2)


if __name__ == "__main__":
    unittest.main()
