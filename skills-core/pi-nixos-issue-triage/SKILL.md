---
name: pi-nixos-issue-triage
description: End-to-end GitHub issue triage, custody pre-check, staged coding dispatch, and CI failure remediation for tfwe/pi-nixos over allowlisted wsl-run verbs.
---

# `tfwe/pi-nixos` Issue Triage & Staged PR Workflow

## Allowlisted `wsl-run` Verb Cheatsheet
Use **only** these exact `wsl-run` verbs (anything else fails with `EXIT 126`):
- `wsl-run status` — working tree + branch summary on WSL2.
- `wsl-run issue-list` — open issues (`number`, `title`, `labels`, `milestone`).
- `wsl-run issue-view <N>` — full issue body, labels, milestone, and comments.
- `wsl-run pr-list` — open PRs (`number`, `title`, `headRefName`, `isDraft`, `mergeStateStatus`, `url`).
- `wsl-run pr-checks <PR>` — CI check statuses and run URLs (extract `<run-id>` from URL).
- `wsl-run pr-comments <PR>` — PR title, state, draft/mergeability (`isDraft`, `mergeable`, `mergeStateStatus`, `headRefName`, `headRefOid`), comments, and `CI/semantic-review` sticky verdict.
- `wsl-run pr-run-log <run-id>` — failed CI job log tail (last 120 lines).
- `wsl-run staged-run [--repo pi-nixos] [--issue <N>] <branch> "<title>"` — launch async staged coder (brief on stdin).
- `wsl-run staged-status [<job_id>]` — poll latest or specific job; returns structured JSON including `state`, `stage`, `elapsed_s`, `pr_url`, and `exit_code` (active stages: `preflight`, `stage1-plan`, `stage2-execute`, `stage2-agy-offload`, `stage3-rescue`, `stage4-pr`; terminal/error stages: `done`, `merge-conflict`).
- `wsl-run staged-logs [<job_id>] [1..200]` — read tail of staged job `run.log` (max `200` lines).
- `wsl-run staged-cancel <job_id>` — stop an active staged job.
- `wsl-run git-clean` — reset/clean WSL2 repo ONLY when no `staged-run` job is active.

**Banned guessed verbs/flags:** Never run `git-status`, `git-commit -a`, `staged-logs 1000`, `gh ...`, or arbitrary shell flags over `wsl-run`.
**No local `gh` or GitHub web scraping:** Never run `gh` locally on the Pi (not installed) and never use `web_extract` against `api.github.com` or GitHub PR diffs/commits for `tfwe/pi-nixos` triage — use only the allowlisted `wsl-run` verbs above.

## End-to-End Triage Workflow
1. **Inspect issue & open PRs:** Run `wsl-run issue-view <N>` and `wsl-run pr-list` (reuse existing branch/PR if already open).
2. **Custody pre-check (stop before coding):** If the issue requires editing Tier A custody paths (`secrets/`, `.sops.yaml`, `.github/`, `.githooks/`, `scripts/wsl/`, `scripts/check.sh`, `scripts/review-diff.sh`, `scripts/review_diff.py`), **stop immediately** and inform the owner (`NEEDS-HUMAN`).
3. **Prepare task brief:** Write a concise task brief (issue summary, target paths, constraints) to `/var/lib/hermes/cache/scratch/<slug>.txt`.
4. **Ensure clean WSL2 checkout:** Check `wsl-run status` and `wsl-run staged-status`. Ignore prior-session terminal (`failed`/`succeeded`) entries in `wsl-run staged-status` once `wsl-run status` confirms no job is currently running; if `wsl-run status` shows leftover dirty state while no job is running, run `wsl-run git-clean` first.
5. **Dispatch staged coder:** Run `wsl-run staged-run --issue <N> <branch> "<title>" < /var/lib/hermes/cache/scratch/<slug>.txt`.
6. **Return immediately after dispatch (no blocking poll loops):** Once `wsl-run staged-run` returns `<job_id>`, end the current turn immediately and report `<job_id>` and branch to the owner—never poll `wsl-run staged-status` or `wsl-run staged-logs` in a loop inside one turn. On a follow-up check-in turn:
   - Run a single `wsl-run staged-status <job_id>` for the job dispatched in the **current session** and format the check-in concisely with `state`, `stage`, `elapsed_s`, and `pr_url` (when present).
   - When `state` is `running`, you may run at most one `wsl-run staged-logs <job_id> 20` and include at most 5 `==>` milestone lines (bounded 5-line milestone peek; never dump raw log walls or loop).
   - Call `wsl-run staged-logs <job_id> 50` at most once only if `state`/`status` is `failed`.
7. **Verify CI & semantic review (ADR D-60):** Run both `wsl-run pr-checks <PR>` and `wsl-run pr-comments <PR>`. If `CI/semantic-review` reports `VIOLATION` or a CI check fails, extract `<run-id>` and run `wsl-run pr-run-log <run-id>`, then remediate via `staged-run` against the same branch.

## Hard Stopping Rules (ADR D-60, D-63, D-64, D-65 & Anti-Loop)
- **Current-session scoping & Max 2 remediation loops per PR:** Both the **Max 2 loops** budget and **Preflight Hard Stop** apply strictly to jobs dispatched in the **current session**; ignore prior-session terminal (`failed`/`succeeded`) jobs in `wsl-run staged-status` once `wsl-run status` confirms no job is currently running. Never exceed 2 remediation cycles on the same PR in the current session; escalate to the owner if still failing.
- **Stop immediately on:** `PASS` with green checks (report Draft PR ready for human review), Tier A `NEEDS-HUMAN` custody requirement, or **2 consecutive `EXIT 126` rejections** (report the exact stderr to the owner without retrying).
- **Preflight Hard Stop:** If a current-session job in `staged-status` returns `failed` with `stage: "preflight"`, run `wsl-run staged-logs <job_id> 50` at most once and immediately escalate to the human owner with the exact error. Never fetch `scripts/wsl/staged-coder.sh` or `scripts/wsl/hermes-wsl-dispatch.py` (Tier A custody paths) and never attempt branch or API workarounds when preflight fails.
- **Merge-Conflict Hard Stop:** If a current-session job in `staged-status` returns `failed` with `stage: "merge-conflict"`, stop immediately, read `wsl-run staged-logs <job_id> 50` at most once to report the conflicting files, never retry or force-push, and ask the human owner to resolve or rebase the branch on WSL2.
- **Dirty/Conflicting PR Hard Stop:** If `wsl-run pr-comments <PR>` reports `mergeable: "CONFLICTING"` or `mergeStateStatus: "DIRTY"` (or `wsl-run pr-list` shows `mergeStateStatus: "DIRTY"`), stop immediately and report `NEEDS-HUMAN` — ask the owner to rebase/resolve conflicts on WSL2; never scrape commit diffs with `web_extract` or dispatch `staged-run`.
- **Never run `sudo` or inspect isolated service directories on the Pi:** Never invoke `sudo` on the Pi or probe other service users' `/var/lib/*` directories (e.g., `/var/lib/comms/`, `/var/lib/jobsearch/`, per `D-42`). Drive repo-side specs, parity fixtures, and PRs strictly from `tfwe/pi-nixos` on WSL2 via `wsl-run`.
