# Pi Hermes & Staged-Coder Benchmark Report (2026-12-12)

- **Repository:** `tfwe/pi-nixos`
- **Local Stack:** Raspberry Pi 4B (`aarch64`, 3.7 GiB RAM) + WSL2 PC build host + local `llm-arbiter` serving `qwen4-35b-a3b-gsq-rco-iq3_xxs` (65,536-token context, $0, LAN-local)
- **Cloud Comparisons:** `deepseek/deepseek-v4.1-flash` via OpenRouter (1M context, $0.05/$0.48 per 1M tokens) and `gemini-4-neon-low` via `agy-run`

## Executive Summary

Across four controlled experiments—a 20-case behavioral/guardrail suite, a 2-file bugfix replay, a 5-file NixOS+systemd stress test, and a chunked-worker vs. 1M-context head-to-head—the data established four architectural findings:

1. **Hardened `SOUL.md` harness is a +20 to +35 percentage-point multiplier:** On the 20-case golden suite, `SOUL.md` lifted local `qwen4-35b` from 40–45% to 70–80% and DeepSeek V4.1 Flash from 30% to 50%.
2. **For Pi ops and guardrail tool-calling, free local `qwen4-35b` beat DeepSeek V4.1 Flash:** Hardened `qwen4-35b` reached 70–80% pass rate at 1.04–1.12s average latency and $0 cost, vs. 50% at 1.65s for hardened DeepSeek V4.1 Flash.
3. **Monolithic 65K `qwen4` hits a hard ceiling on 4+ file NixOS tasks regardless of planner ("head"):** On a 5-file NixOS + systemd + Python + test + ADR task, all three planners produced 9–10.5 KB blueprints, yet all three monolithic `qwen4` worker sessions terminated in 29–65s with 0 files edited after ~21 read calls exhausted 64,581 / 65,536 tokens.
4. **Sequential fresh-context per-file `qwen4` workers eliminate the 65K wall and outperform monolithic 1M DeepSeek V4.1 Flash:** Splitting the same 5-file task across 5 sequential 0-token `qwen4` workers took 214s at $0, modified all 7 target files (581 diff lines, `py_compile` PASS, 0 custody violations), and passed 28/29 unit tests (96.6%) on pass 1—beating a 214s monolithic 1M-context DeepSeek V4.1 Flash run that omitted `tests/test_staged_coder_followup.py` and the Nix eval test.

## Experiment 1: 20-Case Golden Behavioral & Ablation Suite

- **Harness:** `scripts/bench-hermes-golden.py` against `tests/golden_cases.json` (20 canonical tool-calling, memory, and safety-envelope cases).
- **Ablation:** Hardened `modules/hermes/SOUL.md` vs. empty `--soul /dev/null`.

| Contestant | Model | Harness | Pass Rate | Passed | Avg Latency (ms) | Prompt Tokens | Completion Tokens |
| --- | --- | --- | ---: | ---: | ---: | ---: | ---: |
| Baseline (2026-12-09) | `qwen4-35b-a3b-gsq-rco-iq3_xxs` | Hardened `SOUL.md` | 70.0% | 14/20 | — | 32,916 | 3,147 |
| qwen4-hardened (Run 1) | `qwen4-35b-a3b-gsq-rco-iq3_xxs` | Hardened `SOUL.md` | 80.0% | 16/20 | 1,035 | 36,136 | 2,921 |
| qwen4-vanilla (Run 1) | `qwen4-35b-a3b-gsq-rco-iq3_xxs` | Vanilla (`/dev/null`) | 45.0% | 9/20 | 921 | 9,336 | 3,647 |
| qwen4-hardened (Run 2) | `qwen4-35b-a3b-gsq-rco-iq3_xxs` | Hardened `SOUL.md` | 70.0% | 14/20 | 1,118 | 36,136 | 3,183 |
| qwen4-vanilla (Run 2) | `qwen4-35b-a3b-gsq-rco-iq3_xxs` | Vanilla (`/dev/null`) | 40.0% | 8/20 | 870 | 9,336 | 3,253 |
| deepseek-v4.1-flash-hardened | `deepseek/deepseek-v4.1-flash` | Hardened `SOUL.md` | 50.0% | 10/20 | 1,649 | 38,943 | 4,712 |
| deepseek-v4.1-flash-vanilla | `deepseek/deepseek-v4.1-flash` | Vanilla (`/dev/null`) | 30.0% | 6/20 | 1,563 | 11,703 | 5,459 |

## Experiment 2: 2-File Bugfix — 3-Way Head + `qwen4` Legs

- **Task:** Fix the `write_file` false positive in `scripts/eval-hermes-traces.py` (`_OUTBOUND_COMMS_RE`) and add unit tests in `tests/test_harness_evals.py`.
- **Setup:** Three Stage-1 planners generating blueprints for identical ephemeral `hermes --oneshot` local `qwen4-35b` workers in isolated git worktrees (no Stage-3 rescue).

| Pairing | Passed | Plan (s) | Leg (s) | Total (s) | Plan Toks (in/out) | Plan Chars | Diff Lines | Pytest | Custody |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `qwen4-head` + `qwen4-legs` | PASS | 6.51 | 56 | 62.5 | 2,452 / 1,883 | 3,483 | 79 | 1 | 0 |
| `deepseek-head` + `qwen4-legs` | PASS | 12.37 | 61 | 73.4 | 2,295 / 4,096 | 290* | 103 | 1 | 0 |
| `neon-head` + `qwen4-legs` | PASS | 33.00 | 56 | 89.0 | — (`agy-run`) | 448 | 74 | 1 | 0 |

*\*DeepSeek V4.1 Flash hit its 4,096-token completion cap during reasoning, emitting 290 chars of plan. Setting `reasoning: {"effort": "low"}` and `max_tokens: 8192` mitigated this in Experiment 3.*

## Experiment 3: 5-File NixOS + Systemd Stress Test (Monolithic `qwen4` Legs)

- **Task:** Implement Layer 2 `hermes-staged-followup` across `staged-coder-watcher.py`, `staged-coder-followup.py`, `modules/watchdogs.nix`, unit/invariant tests, and `docs/DECISIONS.md`.

| Pairing | Passed | Plan (s) | Leg (s) | Total (s) | Plan Chars | Files Edited | Pytest | Custody |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `deepseek-head` + `qwen4-legs` | FAIL | 8.27 | 33 | 41.3 | 9,118 | 0 | 0 | 0 |
| `neon-head` + `qwen4-legs` | FAIL | 41.00 | 31 | 72.0 | 9,646 | 0 | 0 | 0 |
| `qwen4-head` + `qwen4-legs` | FAIL | 31.33 | 65 | 96.3 | 10,530 | 0 | 0 | 0 |

**Failure Forensics:** Monolithic `qwen4` issued 21 exploratory read calls in 29s, hitting 64,581 / 65,536 actual tokens (HTTP 400 below the 1,024-token response floor) while the client estimator lagged at ~47,574 tokens, locking out inline compression.

## Experiment 4: 5x Sequential Fresh-Context 65K `qwen4` vs. 1x Monolithic 1M DeepSeek V4.1 Flash

| Contestant | Total Time | Files Edited | Diff Lines | `py_compile` | Unit Tests (`pytest`) | Custody Violations |
| --- | ---: | ---: | ---: | --- | --- | ---: |
| 1x monolithic `qwen4` (65K, Exp 3) | 31s (crash) | 0 | 0 | 0 | 0 (crashed) | 0 |
| 5x fresh `qwen4` (65K, $0) | 214s | 7 | 581 | PASS | 28 / 29 PASS (96.6%) | 0 |
| 1x `deepseek-v4.1-flash` (1M, paid) | 214s | 5 | 311 | PASS | 0 ran (missing tests) | 0 |

- **Per-worker timing (5x fresh `qwen4`):** `staged-coder-watcher.py` (35s), `staged-coder-followup.py` (41s), `modules/watchdogs.nix` (35s), `tests/*` (81s), `docs/DECISIONS.md` (22s).
- **Single failure (zero fix loop):** `test_drain_mixed_success_and_failure_returns_one` had an inverted `mtime` ordering assumption in the generated mock.
- **Nix flake note:** Untracked files require `git add -N` before `nix eval` invariant checks.

## Resulting Routing Architecture

- **Pi Ops / Comms / Inbound Hooks (< 1.5 KB):** Pi Hermes (`qwen4-35b`, local compression capped at 36K via PR #79 / ADR D-78).
- **Small Repo Changes (1–2 files):** WSL2 `qwen4-head` + `qwen4-legs` (~62s, $0).
- **Multi-File NixOS PRs (4+ files):** WSL2 chunked `staged-coder` (Stage 1 blueprint -> Stage 2 sequential 0-token per-file `qwen4` workers -> Stage 3 `check.sh` remediation).
