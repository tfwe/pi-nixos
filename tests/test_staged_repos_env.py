from __future__ import annotations

import importlib.util
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

DISPATCH_PATH = Path(__file__).resolve().parent.parent / "scripts" / "wsl" / "hermes-wsl-dispatch.py"
SPEC = importlib.util.spec_from_file_location("hermes_wsl_dispatch_env_test", DISPATCH_PATH)
assert SPEC is not None and SPEC.loader is not None
DISPATCH = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(DISPATCH)


class TestStagedReposEnv(unittest.TestCase):
    def test_reads_extra_repos_from_host_env_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pi_dir = root / "pi-nixos"
            zz_dir = root / "zz-discovery"
            pi_dir.mkdir()
            zz_dir.mkdir()
            env_file = root / "staged-coder.env"
            env_file.write_text(
                f"STAGED_CODER_AGY_BIN=/usr/bin/true\n"
                f"HERMES_STAGED_REPOS='zz-discovery={zz_dir}'\n",
                encoding="utf-8",
            )
            with mock.patch.dict(
                os.environ,
                {"STAGED_CODER_ENV_FILE": str(env_file)},
                clear=False,
            ):
                os.environ.pop("HERMES_STAGED_REPOS", None)
                allowed = DISPATCH._allowed_staged_repos(pi_dir)
                self.assertEqual(allowed["pi-nixos"], pi_dir.resolve())
                self.assertEqual(allowed["zz-discovery"], zz_dir.resolve())

    def test_process_env_overrides_host_env_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pi_dir = root / "pi-nixos"
            from_file = root / "from-file"
            from_env = root / "from-env"
            pi_dir.mkdir()
            from_file.mkdir()
            from_env.mkdir()
            env_file = root / "staged-coder.env"
            env_file.write_text(
                f"HERMES_STAGED_REPOS=file-repo={from_file}\n",
                encoding="utf-8",
            )
            with mock.patch.dict(
                os.environ,
                {
                    "STAGED_CODER_ENV_FILE": str(env_file),
                    "HERMES_STAGED_REPOS": f"env-repo={from_env}",
                },
                clear=False,
            ):
                allowed = DISPATCH._allowed_staged_repos(pi_dir)
                self.assertIn("env-repo", allowed)
                self.assertNotIn("file-repo", allowed)

    def test_missing_env_file_defaults_to_pi_nixos_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pi_dir = root / "pi-nixos"
            pi_dir.mkdir()
            with mock.patch.dict(
                os.environ,
                {"STAGED_CODER_ENV_FILE": str(root / "missing.env")},
                clear=False,
            ):
                os.environ.pop("HERMES_STAGED_REPOS", None)
                allowed = DISPATCH._allowed_staged_repos(pi_dir)
                self.assertEqual(list(allowed.keys()), ["pi-nixos"])


if __name__ == "__main__":
    unittest.main()
