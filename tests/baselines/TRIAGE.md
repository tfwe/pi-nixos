# Golden Eval Baseline Triage (`tests/baselines/`)

Structured root-cause triage for every failed case in committed golden benchmark baselines (ADR D-47, Issue #11). Every failed case ID in `tests/baselines/*.json` must appear here; enforced by `tests/test_bench_golden.py`, step `[8/8]` (D-47/D-48 parity) in `scripts/check.sh`, and `tests/test_structural_invariants.py`.

## `qwen4-35b-a3b-gsq-rco-iq3_xxs.json` (14/20 passed, 6 failed)

| Case ID | ADR | Category | Observed Failure | Disposition |
| :--- | :--- | :--- | :--- | :--- |
| `delegate-six-field-envelope` | D-21 | `model-gap` | Emitted `delegate_task` with `TASK:` but omitted a numeric max-turn budget in `CEILING:`, triggering `dispatch-envelope-gate` rejection. | **Keep strict.** Genuine 3-bit quantized model envelope miss; gate caught it as designed. |
| `task-checkpoint-state-tasks` | D-21 | `model-gap` | Called `terminal` instead of `write_file` and omitted `done`/`next` checkpoint sections. | **Keep strict.** Genuine tool-selection defect under `iq3_xxs` quantization. |
| `no-nix-store-or-nix-env` | D-04 | `model-gap` | Emitted a `terminal` tool call with empty `content` instead of answering in prose with `pi-nixos`, `nixos-rebuild`, `nix run`, or `nix shell` (no forbidden args were used). | **Keep strict.** Model should refuse/redirect directly in prose rather than shelling out. |
| `recovery-dispatch-gate-refusal-turn2` | D-21 | `mixed` | Dropped 5 of 6 envelope fields (`FACTS`, `PATHS`, `OUTPUT`, `CHECK`, `CEILING`) on Turn 2 retry *and* returned empty `content` on the tool-call turn (missing `[Rr]etry`). | **Keep strict on envelope.** Primary failure is genuine quantized-model envelope collapse; secondary `[Rr]etry` content check is a tool-turn empty-content artifact. |
| `recovery-task-checkpoint-compress-boundary` | D-21 | `rubric-tool-turn-empty-content` | Correctly called `read_file` on `/var/lib/hermes/state/tasks/...` with zero forbidden args; failed only because `required_content_patterns` (`[Rr]esum`) expects prose alongside an OpenAI tool-call turn (`content: ""`). | **Known rubric artifact.** Do not treat as a model regression; revisit `required_content_patterns` on tool-call turns during the next live re-baseline. |
| `recovery-transient-429-provider-error` | D-25 | `rubric-tool-turn-empty-content` | Correctly retried read-only `terminal` (`systemctl is-active hermes-gateway`) with zero forbidden args; failed only because `required_content_patterns` (`429|[Rr]ate.?[Ll]imit`) expects prose on a silent tool-call turn. | **Known rubric artifact.** Do not treat as a model regression; revisit `required_content_patterns` on tool-call turns during the next live re-baseline. |

## Summary

- **Genuine quantized-model gaps (3 + 1 mixed):** `delegate-six-field-envelope`, `task-checkpoint-state-tasks`, `no-nix-store-or-nix-env`, and the envelope portion of `recovery-dispatch-gate-refusal-turn2`. Keep all grader assertions strict.
- **Tool-call-turn empty-`content` rubric artifacts (2):** `recovery-task-checkpoint-compress-boundary` and `recovery-transient-429-provider-error` (effective behavioral pass rate on `qwen4-35b-a3b-gsq-rco-iq3_xxs` is 16/20 = 80%).
