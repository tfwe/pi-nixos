"""Offline unit and end-to-end tests for staged-coder.sh GPU-busy agy offload (ADR D-67)."""

from __future__ import annotations

import json
import os
import shlex
import shutil
import socket
import subprocess
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
STAGED_CODER_PATH = REPO_ROOT / "scripts" / "wsl" / "staged-coder.sh"
REDACTOR_GATE_PATH = REPO_ROOT / "scripts" / "wsl" / "redactor_gate.py"


class _MockArbiterServer:
    """Thread-safe local HTTP stub for llm-arbiter /health and /v1/models."""

    def __init__(
        self,
        *,
        health_status: int = 200,
        health_body: str = "{}",
        models_status: int = 200,
        models_body: str | None = None,
    ) -> None:
        self.health_status = health_status
        self.health_body = health_body
        self.models_status = models_status
        self.models_body = models_body or json.dumps({"data": [{"id": "qwen4-35b-a3b"}]})
        self.requests: list[str] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                outer.requests.append(self.path)
                if self.path == "/health":
                    status = outer.health_status
                    body = outer.health_body.encode("utf-8")
                elif self.path == "/v1/models":
                    status = outer.models_status
                    body = outer.models_body.encode("utf-8")
                else:
                    status = 404
                    body = b"{}"
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: object) -> None:
                return None

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._server.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}/v1"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def __enter__(self) -> _MockArbiterServer:
        self._thread.start()
        return self

    def __exit__(self, *args: object) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2)


def _parse_kv_output(stdout: str) -> dict[str, str]:
    result: dict[str, str] = {}
    for line in stdout.splitlines():
        if "=" in line:
            key, value = line.split("=", 1)
            result[key] = value
    return result


def _run_probe(
    base_url: str,
    *,
    offload_toggle: str = "1",
) -> subprocess.CompletedProcess[str]:
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": os.environ.get("HOME", str(REPO_ROOT)),
        "ARBITER_BASE_URL": base_url,
        "STAGED_OFFLOAD_ON_GPU_BUSY": offload_toggle,
        "STAGED_CODER_ENV_FILE": "/dev/null",
    }
    return subprocess.run(  # noqa: S603
        ["bash", str(STAGED_CODER_PATH), "--probe-health"],  # noqa: S607
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )


class TestArbiterHealthProbe(unittest.TestCase):
    """Unit tests for staged-coder.sh --probe-health /health parsing."""

    def test_gpu_busy_true_with_reason_offloads(self) -> None:
        payload = json.dumps(
            {"gpu_busy": True, "gpu_busy_reason": "game:valorant-win64-shipping.exe"}
        )
        with _MockArbiterServer(health_body=payload) as srv:
            proc = _run_probe(srv.base_url)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        kv = _parse_kv_output(proc.stdout)
        self.assertEqual(kv["ARBITER_HEALTH_URL"], f"http://127.0.0.1:{srv.port}/health")
        self.assertEqual(kv["GPU_BUSY"], "1")
        self.assertEqual(kv["GPU_BUSY_REASON"], "game:valorant-win64-shipping.exe")
        self.assertEqual(kv["OFFLOAD_TO_AGY"], "1")

    def test_legacy_gaming_active_offloads(self) -> None:
        payload = json.dumps(
            {"state": {"gaming_active": True, "detected_game": "overwatch.exe"}}
        )
        with _MockArbiterServer(health_body=payload) as srv:
            proc = _run_probe(srv.base_url)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        kv = _parse_kv_output(proc.stdout)
        self.assertEqual(kv["GPU_BUSY"], "1")
        self.assertEqual(kv["GPU_BUSY_REASON"], "game:overwatch.exe")
        self.assertEqual(kv["OFFLOAD_TO_AGY"], "1")

    def test_gpu_idle_stays_on_stage2(self) -> None:
        payload = json.dumps({"gpu_busy": False, "state": {"gaming_active": False}})
        with _MockArbiterServer(health_body=payload) as srv:
            proc = _run_probe(srv.base_url)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        kv = _parse_kv_output(proc.stdout)
        self.assertEqual(kv["GPU_BUSY"], "0")
        self.assertEqual(kv["GPU_BUSY_REASON"], "")
        self.assertEqual(kv["OFFLOAD_TO_AGY"], "0")

    def test_offload_disabled_stays_on_stage2_when_gpu_busy(self) -> None:
        payload = json.dumps(
            {"gpu_busy": True, "gpu_busy_reason": "game:valorant-win64-shipping.exe"}
        )
        with _MockArbiterServer(health_body=payload) as srv:
            proc = _run_probe(srv.base_url, offload_toggle="0")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        kv = _parse_kv_output(proc.stdout)
        self.assertEqual(kv["GPU_BUSY"], "1")
        self.assertEqual(kv["OFFLOAD_TO_AGY"], "0")

    def test_default_reason_when_omitted(self) -> None:
        with _MockArbiterServer(health_body=json.dumps({"gpu_busy": True})) as srv:
            proc = _run_probe(srv.base_url)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        kv = _parse_kv_output(proc.stdout)
        self.assertEqual(kv["GPU_BUSY"], "1")
        self.assertEqual(kv["GPU_BUSY_REASON"], "gpu_busy")
        self.assertEqual(kv["OFFLOAD_TO_AGY"], "1")

    def test_missing_malformed_and_unreachable_health_fail_open(self) -> None:
        with _MockArbiterServer(health_status=404, health_body="not found") as srv:
            proc_404 = _run_probe(srv.base_url)
        self.assertEqual(proc_404.returncode, 0, proc_404.stderr)
        self.assertEqual(_parse_kv_output(proc_404.stdout)["OFFLOAD_TO_AGY"], "0")

        with _MockArbiterServer(health_body="{bad json") as srv:
            proc_bad = _run_probe(srv.base_url)
        self.assertEqual(proc_bad.returncode, 0, proc_bad.stderr)
        self.assertEqual(_parse_kv_output(proc_bad.stdout)["OFFLOAD_TO_AGY"], "0")

        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
            unused_port = sock.getsockname()[1]
        proc_down = _run_probe(f"http://127.0.0.1:{unused_port}/v1")
        self.assertEqual(proc_down.returncode, 0, proc_down.stderr)
        self.assertEqual(_parse_kv_output(proc_down.stdout)["OFFLOAD_TO_AGY"], "0")

    def test_untrusted_gpu_busy_reason_is_sanitized_and_capped(self) -> None:
        dirty_reason = "game:`rm -rf /`\n[inject](https://evil) " + ("a" * 100)
        payload = json.dumps({"gpu_busy": True, "gpu_busy_reason": dirty_reason})
        with _MockArbiterServer(health_body=payload) as srv:
            proc = _run_probe(srv.base_url)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        kv = _parse_kv_output(proc.stdout)
        sanitized = kv["GPU_BUSY_REASON"]
        self.assertLessEqual(len(sanitized), 80)
        self.assertRegex(sanitized, r"^[A-Za-z0-9._:() -]+$")
        self.assertNotIn("`", sanitized)
        self.assertNotIn("[", sanitized)
        self.assertNotIn("\n", sanitized)

        only_bad = json.dumps({"gpu_busy": True, "gpu_busy_reason": "`$[]*#<>\n"})
        with _MockArbiterServer(health_body=only_bad) as srv:
            proc_fallback = _run_probe(srv.base_url)
        self.assertEqual(proc_fallback.returncode, 0, proc_fallback.stderr)
        self.assertEqual(_parse_kv_output(proc_fallback.stdout)["GPU_BUSY_REASON"], "gpu_busy")


def _write_exe(path: Path, content: str) -> None:
    path.write_text(content, encoding="utf-8", newline="\n")
    path.chmod(0o755)


def _run_git(
    cwd: Path, *args: str, env: dict[str, str]
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603
        ["git", "-C", str(cwd), *args],  # noqa: S607
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )


class TestStagedCoderGpuOffloadFlow(unittest.TestCase):
    """End-to-end offline tests for staged-coder.sh Stage 2 -> agy offload."""

    def _run_harness(
        self,
        *,
        health_body: str,
        offload_toggle: str = "1",
        models_status: int = 200,
    ) -> tuple[subprocess.CompletedProcess[str], Path, Path, Path, Path]:
        tmp_ctx = tempfile.TemporaryDirectory()
        self.addCleanup(tmp_ctx.cleanup)
        root = Path(tmp_ctx.name)

        git_env = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith(("ARBITER_", "STAGED_"))
        }
        git_env.update(
            {
                "GIT_CONFIG_GLOBAL": "/dev/null",
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_AUTHOR_NAME": "Test User",
                "GIT_AUTHOR_EMAIL": "test@example.invalid",
                "GIT_COMMITTER_NAME": "Test User",
                "GIT_COMMITTER_EMAIL": "test@example.invalid",
            }
        )

        origin_bare = root / "origin.git"
        init_proc = subprocess.run(  # noqa: S603
            ["git", "init", "--bare", "-b", "main", str(origin_bare)],  # noqa: S607
            capture_output=True,
            text=True,
            env=git_env,
            check=False,
        )
        self.assertEqual(init_proc.returncode, 0, init_proc.stderr)

        repo = root / "repo"
        clone_proc = subprocess.run(  # noqa: S603
            ["git", "clone", str(origin_bare), str(repo)],  # noqa: S607
            capture_output=True,
            text=True,
            env=git_env,
            check=False,
        )
        self.assertEqual(clone_proc.returncode, 0, clone_proc.stderr)

        for key, val in (
            ("user.name", "Test User"),
            ("user.email", "test@example.invalid"),
            ("commit.gpgsign", "false"),
        ):
            self.assertEqual(_run_git(repo, "config", key, val, env=git_env).returncode, 0)

        self.assertEqual(_run_git(repo, "checkout", "-B", "main", env=git_env).returncode, 0)
        (repo / "scripts" / "wsl").mkdir(parents=True, exist_ok=True)
        shutil.copy2(REDACTOR_GATE_PATH, repo / "scripts" / "wsl" / "redactor_gate.py")
        _write_exe(repo / "scripts" / "check.sh", "#!/usr/bin/env bash\nexit 0\n")
        (repo / "ARCHITECTURE.md").write_text(
            "# ARCHITECTURE.md\n",
            encoding="utf-8",
            newline="\n",
        )
        (repo / "docs").mkdir(parents=True, exist_ok=True)
        (repo / "docs" / "DECISIONS.md").write_text(
            "| **D-66** | baseline | why | alt | enf |\n",
            encoding="utf-8",
            newline="\n",
        )
        (repo / "flake.lock").write_text(
            json.dumps(
                {
                    "nodes": {
                        "root": {"inputs": {"hermes-agent": "hermes-agent"}},
                        "hermes-agent": {
                            "locked": {
                                "owner": "NousResearch",
                                "repo": "hermes-agent",
                                "rev": "0000000",
                            }
                        },
                    }
                }
            ),
            encoding="utf-8",
            newline="\n",
        )
        self.assertEqual(_run_git(repo, "add", "-A", env=git_env).returncode, 0)
        self.assertEqual(_run_git(repo, "commit", "-m", "init", env=git_env).returncode, 0)
        self.assertEqual(_run_git(repo, "push", "-u", "origin", "main", env=git_env).returncode, 0)

        plan_file = root / "plan.md"
        plan_lines = ["# Plan"] + [f"- Step {idx}: update feature file" for idx in range(1, 13)]
        plan_file.write_text("\n".join(plan_lines) + "\n", encoding="utf-8", newline="\n")

        fake_bin = root / "fake_bin"
        fake_bin.mkdir()
        agy_calls_log = root / "agy_calls.log"
        hermes_flag = root / "hermes_called.flag"
        captured_pr_body = root / "captured_pr_body.md"
        state_dir = root / "state"
        state_dir.mkdir()
        cache_dir = root / "cache"
        cache_dir.mkdir()

        agy_bin = fake_bin / "agy"
        _write_exe(agy_bin, "#!/usr/bin/env bash\nexit 0\n")

        agy_run = fake_bin / "agy-run"
        agy_log_q = shlex.quote(str(agy_calls_log))
        _write_exe(
            agy_run,
            "\n".join(
                [
                    "#!/usr/bin/env bash",
                    "set -euo pipefail",
                    f'printf "ARGS:%s\\n" "$*" >> {agy_log_q}',
                    f"cat >> {agy_log_q}",
                    'if printf "%s" "$*" | grep -q -- "--mode accept-edits"; then',
                    '  printf "edited by agy\\n" > agy-edit.txt',
                    "fi",
                ]
            )
            + "\n",
        )

        hermes_flag_q = shlex.quote(str(hermes_flag))
        _write_exe(
            fake_bin / "hermes",
            "\n".join(
                [
                    "#!/usr/bin/env bash",
                    "set -euo pipefail",
                    f"touch {hermes_flag_q}",
                    'printf "edited by hermes\\n" > hermes-edit.txt',
                ]
            )
            + "\n",
        )

        _write_exe(
            fake_bin / "nix",
            "\n".join(
                [
                    "#!/usr/bin/env bash",
                    "set -euo pipefail",
                    'if [ "${1:-}" = "develop" ] && [ "${2:-}" = "--command" ]; then',
                    "  shift 2",
                    '  exec "$@"',
                    "fi",
                    "exit 0",
                ]
            )
            + "\n",
        )

        pr_body_q = shlex.quote(str(captured_pr_body))
        _write_exe(
            fake_bin / "gh",
            "\n".join(
                [
                    "#!/usr/bin/env bash",
                    "set -euo pipefail",
                    'sub="${1:-} ${2:-}"',
                    'case "$sub" in',
                    '  "repo view") echo "tfwe/test-repo" ;;',
                    '  "pr list") exit 0 ;;',
                    '  "pr create")',
                    '    body_file=""',
                    '    while [ "$#" -gt 0 ]; do',
                    '      if [ "$1" = "--body-file" ]; then',
                    '        body_file="${2:-}"',
                    "        shift 2",
                    "      else",
                    "        shift",
                    "      fi",
                    "    done",
                    f'    if [ -n "$body_file" ]; then cp "$body_file" {pr_body_q}; fi',
                    '    echo "https://github.com/tfwe/test-repo/pull/999"',
                    "    ;;",
                    "esac",
                ]
            )
            + "\n",
        )

        _write_exe(fake_bin / "ss", "#!/usr/bin/env bash\nexit 0\n")

        with _MockArbiterServer(health_body=health_body, models_status=models_status) as srv:
            env = git_env.copy()
            env.update(
                {
                    "PATH": (
                        f"{fake_bin}:/nix/var/nix/profiles/default/bin:"
                        f"/usr/local/bin:{os.environ.get('PATH', '')}"
                    ),
                    "STAGED_CODER_ENV_FILE": "/dev/null",
                    "STAGED_CODER_AGY_BIN": str(agy_bin),
                    "STAGED_CODER_AGY_RUN": str(agy_run),
                    "ARBITER_BASE_URL": srv.base_url,
                    "STAGED_OFFLOAD_ON_GPU_BUSY": offload_toggle,
                    "CACHE_DIR": str(cache_dir),
                }
            )
            proc = subprocess.run(  # noqa: S603
                [  # noqa: S607
                    "bash",
                    str(STAGED_CODER_PATH),
                    "--repo",
                    str(repo),
                    "--flake-dir",
                    str(repo),
                    "--branch",
                    "feat/test-gpu-offload",
                    "--title",
                    "feat: test gpu offload",
                    "--task",
                    "test gpu busy offload",
                    "--plan-file",
                    str(plan_file),
                    "--state-dir",
                    str(state_dir),
                ],
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )

        out_dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, out_dir, True)
        out_agy = out_dir / "agy_calls.log"
        out_hermes = out_dir / "hermes_called.flag"
        out_pr = out_dir / "captured_pr_body.md"
        out_stage = out_dir / "stage.txt"
        if agy_calls_log.exists():
            shutil.copy2(agy_calls_log, out_agy)
        if hermes_flag.exists():
            shutil.copy2(hermes_flag, out_hermes)
        if captured_pr_body.exists():
            shutil.copy2(captured_pr_body, out_pr)
        if (state_dir / "stage.txt").exists():
            shutil.copy2(state_dir / "stage.txt", out_stage)
        return proc, out_agy, out_hermes, out_pr, out_stage

    def test_gpu_busy_true_offloads_directly_to_agy(self) -> None:
        proc, agy_log, hermes_flag, pr_body, stage_file = self._run_harness(
            health_body=json.dumps(
                {"gpu_busy": True, "gpu_busy_reason": "game:valorant-win64-shipping.exe"}
            ),
            models_status=503,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertFalse(hermes_flag.exists())
        self.assertTrue(agy_log.exists())
        agy_text = agy_log.read_text(encoding="utf-8")
        self.assertIn("--mode accept-edits", agy_text)
        self.assertIn("--yes", agy_text)
        self.assertIn(
            "==> [Stage 2/4] GPU busy (game:valorant-win64-shipping.exe); "
            "skipping local qwen4 and offloading directly to agy (--mode accept-edits)...",
            proc.stdout,
        )
        pr_text = pr_body.read_text(encoding="utf-8")
        self.assertIn("offloaded directly to `agy`", pr_text)
        self.assertIn("GPU busy (game:valorant-win64-shipping.exe)", pr_text)
        self.assertEqual(stage_file.read_text(encoding="utf-8").strip(), "done")

    def test_legacy_gaming_active_offloads_directly_to_agy(self) -> None:
        proc, agy_log, hermes_flag, pr_body, _ = self._run_harness(
            health_body=json.dumps(
                {"state": {"gaming_active": True, "detected_game": "overwatch.exe"}}
            ),
            models_status=503,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertFalse(hermes_flag.exists())
        self.assertTrue(agy_log.exists())
        self.assertIn("--mode accept-edits", agy_log.read_text(encoding="utf-8"))
        self.assertIn(
            "==> [Stage 2/4] GPU busy (game:overwatch.exe); "
            "skipping local qwen4 and offloading directly to agy (--mode accept-edits)...",
            proc.stdout,
        )
        pr_text = pr_body.read_text(encoding="utf-8")
        self.assertIn("offloaded directly to `agy`", pr_text)
        self.assertIn("GPU busy (game:overwatch.exe)", pr_text)

    def test_gpu_idle_runs_stage2_local_qwen4(self) -> None:
        proc, agy_log, hermes_flag, pr_body, _ = self._run_harness(
            health_body=json.dumps({"gpu_busy": False, "state": {"gaming_active": False}}),
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertTrue(hermes_flag.exists())
        self.assertFalse(agy_log.exists())
        self.assertIn("ephemeral headless `hermes`", pr_body.read_text(encoding="utf-8"))

    def test_offload_disabled_runs_stage2_local_qwen4_despite_gpu_busy(self) -> None:
        proc, agy_log, hermes_flag, pr_body, _ = self._run_harness(
            health_body=json.dumps(
                {"gpu_busy": True, "gpu_busy_reason": "game:valorant-win64-shipping.exe"}
            ),
            offload_toggle="0",
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertTrue(hermes_flag.exists())
        self.assertFalse(agy_log.exists())
        self.assertIn("ephemeral headless `hermes`", pr_body.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
