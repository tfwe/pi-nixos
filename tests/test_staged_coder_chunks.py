"""Unit tests for scripts/wsl/staged_coder_chunks.py (Stage-2 fresh-context chunking)."""

from __future__ import annotations

import importlib.util
import json
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
HELPER_PATH = REPO_ROOT / "scripts" / "wsl" / "staged_coder_chunks.py"

SPEC = importlib.util.spec_from_file_location("staged_coder_chunks", HELPER_PATH)
assert SPEC is not None and SPEC.loader is not None
CHUNKS = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(CHUNKS)


SAMPLE_3_UNIT_PLAN = """# Implementation Plan

## Shared Contract
- Queue dir: /var/lib/hermes/staged-followup
- CLI flag: --followup-dir

## Work Units
```work-units-json
{
  "work_units": [
    {
      "id": "w1_watcher",
      "files": ["modules/watchdogs/staged-coder-watcher.py"],
      "read_files": ["tests/test_staged_coder_watcher.py"],
      "instructions": "Add --followup-dir atomic enqueue."
    },
    {
      "id": "w2_followup",
      "files": ["modules/watchdogs/staged-coder-followup.py"],
      "read_files": ["modules/watchdogs/staged-coder-watcher.py"],
      "instructions": "Create followup drain script."
    },
    {
      "id": "w3_nix",
      "files": ["modules/watchdogs.nix"],
      "read_files": [],
      "instructions": "Add systemd.paths and hardened service."
    }
  ]
}
```
"""


class StagedCoderChunksTests(unittest.TestCase):
    def test_auto_activates_chunked_for_three_units(self) -> None:
        res = CHUNKS.parse_plan(SAMPLE_3_UNIT_PLAN, mode="auto", min_units=3, max_units=8)
        self.assertEqual(res["mode"], "chunked")
        self.assertEqual(len(res["work_units"]), 3)
        self.assertIn("--followup-dir", res["shared_contract"])
        self.assertEqual(res["work_units"][0]["id"], "w1_watcher")

    def test_auto_falls_back_to_monolithic_below_min_units(self) -> None:
        res = CHUNKS.parse_plan(SAMPLE_3_UNIT_PLAN, mode="auto", min_units=4, max_units=8)
        self.assertEqual(res["mode"], "monolithic")
        self.assertEqual(res["work_units"], [])

    def test_auto_falls_back_to_monolithic_when_block_missing(self) -> None:
        res = CHUNKS.parse_plan("# Plain Legacy Plan\nEdit scripts/foo.py.\n", mode="auto")
        self.assertEqual(res["mode"], "monolithic")

    def test_chunked_mode_fails_closed_when_block_missing(self) -> None:
        with self.assertRaises(CHUNKS.ChunkSpecError):
            CHUNKS.parse_plan("# Plain Legacy Plan\n", mode="chunked")

    def test_monolithic_override_ignores_work_units(self) -> None:
        res = CHUNKS.parse_plan(SAMPLE_3_UNIT_PLAN, mode="monolithic")
        self.assertEqual(res["mode"], "monolithic")
        self.assertEqual(res["work_units"], [])

    def test_rejects_custody_paths_preflight(self) -> None:
        for bad_path in (
            "secrets/pi.yaml",
            ".sops.yaml",
            "scripts/wsl/staged-coder.sh",
            ".github/workflows/ci.yml",
            "scripts/check.sh",
            "../outside.py",
        ):
            plan = (
                "```work-units-json\n"
                + json.dumps(
                    {
                        "work_units": [
                            {
                                "id": "w1_bad",
                                "files": [bad_path],
                                "instructions": "nope",
                            }
                        ]
                    }
                )
                + "\n```\n"
            )
            with self.subTest(bad_path=bad_path), self.assertRaises(CHUNKS.ChunkSpecError):
                CHUNKS.parse_plan(plan, mode="chunked")

    def test_rejects_exceeding_max_units(self) -> None:
        with self.assertRaises(CHUNKS.ChunkSpecError):
            CHUNKS.parse_plan(SAMPLE_3_UNIT_PLAN, mode="auto", min_units=1, max_units=2)

    def test_render_worker_prompt_includes_contract_and_diff_stat(self) -> None:
        parsed = CHUNKS.parse_plan(SAMPLE_3_UNIT_PLAN, mode="chunked")
        prompt = CHUNKS.render_worker_prompt(
            shared_contract=parsed["shared_contract"],
            unit=parsed["work_units"][1],
            idx=2,
            total=3,
            repo_dir="/workspace/repo",
            branch="feat/test",
            diff_stat=" modules/watchdogs/staged-coder-watcher.py | 12 ++++++",
            prior_error_tail="HTTP 400: retry",
        )
        self.assertIn("worker 2/3 (w2_followup)", prompt)
        self.assertIn("modules/watchdogs/staged-coder-followup.py", prompt)
        self.assertIn("--followup-dir", prompt)
        self.assertIn("staged-coder-watcher.py | 12", prompt)
        self.assertIn("HTTP 400: retry", prompt)

    def test_cli_parse_and_render_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            plan_file = tmp_path / "plan.md"
            manifest_file = tmp_path / "manifest.json"
            out_prompt = tmp_path / "worker1.txt"
            plan_file.write_text(SAMPLE_3_UNIT_PLAN, encoding="utf-8")

            rc_parse = CHUNKS.main(
                [
                    "parse",
                    "--plan-file",
                    str(plan_file),
                    "--mode",
                    "auto",
                    "--out",
                    str(manifest_file),
                ]
            )
            self.assertEqual(rc_parse, 0)
            rc_render = CHUNKS.main(
                [
                    "render",
                    "--manifest",
                    str(manifest_file),
                    "--index",
                    "1",
                    "--repo-dir",
                    "/workspace/repo",
                    "--branch",
                    "feat/test",
                    "--out",
                    str(out_prompt),
                ]
            )
            self.assertEqual(rc_render, 0)
            self.assertIn("w1_watcher", out_prompt.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
