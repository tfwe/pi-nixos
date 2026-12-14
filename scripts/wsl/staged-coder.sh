#!/usr/bin/env bash
# Staged 3-agent WSL2 coding orchestrator (ADR D-59):
#   Stage 1: Plan with Neon via agy-run (--mode plan --yes, 1 short read-only call, fail-closed)
#   Stage 2: Execute & verify with ephemeral headless hermes (--oneshot, 65k ctx, llm-arbiter :8081),
#            or offload directly to agy (--mode accept-edits) when llm-arbiter reports gpu_busy (ADR D-67)
#   Stage 3: Conditional Neon rescue via agy-run (--mode accept-edits --yes, ONLY if Stage 2 fails)
#   Stage 4: Custody & redactor gate, commit on feature branch, push, and open Draft PR
#
# Usage:
#   staged-coder.sh --branch feat/my-change --title "feat: my change" --task "..."
#   staged-coder.sh --repo ~/pi-nixos --branch feat/issue-35 --issue 35 --prompt-file task.md
#   staged-coder.sh --branch feat/test --dry-run --task "..."
set -euo pipefail

# Ensure Nix and /usr/local/bin are on PATH in non-interactive SSH ForceCommand shells.
for p in "/nix/var/nix/profiles/default/bin" "/usr/local/bin"; do
  case ":$PATH:" in
    *":$p:"*) ;;
    *) PATH="$p:$PATH" ;;
  esac
done
export PATH

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# Load optional host-local environment (e.g., STAGED_CODER_AGY_BIN, STAGED_CODER_AGY_RUN)
# written by setup-hermes-runner.sh so personal Windows paths stay out of public Git.
HOST_ENV_FILE="${STAGED_CODER_ENV_FILE:-/etc/hermes-runner/staged-coder.env}"
if [ -r "$HOST_ENV_FILE" ]; then
  # shellcheck source=/dev/null
  source "$HOST_ENV_FILE"
fi

REPO_DIR="${REPO_DIR:-$HOME/pi-nixos}"
FLAKE_DIR="${FLAKE_DIR:-$HOME/pi-nixos}"
BRANCH="${BRANCH:-}"
PR_TITLE="${PR_TITLE:-}"
ISSUE_NUM="${ISSUE_NUM:-}"
TASK_EXTRA="${TASK_EXTRA:-}"
PROMPT_FILE="${PROMPT_FILE:-}"
PLAN_FILE="${PLAN_FILE:-}"
STATE_DIR="${STATE_DIR:-}"

AGY_BIN="${STAGED_CODER_AGY_BIN:-${AGY_BIN:-}}"
AGY_RUN="${STAGED_CODER_AGY_RUN:-${AGY_RUN:-}}"
AGY_PLAN_MODEL="${AGY_PLAN_MODEL:-gemini-4-neon-low}"
AGY_RESCUE_MODEL="${AGY_RESCUE_MODEL:-gemini-4-neon-low}"
STAGE1_PLANNER="${STAGE1_PLANNER:-auto}"
AGY_DAILY_CALL_LIMIT="${AGY_DAILY_CALL_LIMIT:-0}"
STAGE1_DEEPSEEK_MODEL="${STAGE1_DEEPSEEK_MODEL:-deepseek/deepseek-v4.1-flash}"
STAGE1_OPENROUTER_URL="${STAGE1_OPENROUTER_URL:-https://openrouter.ai/api/v1}"
MAX_LOCAL_RETRIES="${MAX_LOCAL_RETRIES:-2}"
STAGE2_TIMEOUT_SECONDS="${STAGE2_TIMEOUT_SECONDS:-900}"
STAGE2_MODE="${STAGE2_MODE:-auto}"
STAGE2_CHUNK_MIN_UNITS="${STAGE2_CHUNK_MIN_UNITS:-3}"
STAGE2_MAX_WORK_UNITS="${STAGE2_MAX_WORK_UNITS:-8}"
STAGE2_WORKER_TIMEOUT_SECONDS="${STAGE2_WORKER_TIMEOUT_SECONDS:-240}"
DRY_RUN="${DRY_RUN:-0}"
NO_PR="${NO_PR:-0}"
CACHE_DIR="${CACHE_DIR:-$HOME/.cache/neon-qwen-orchestrator}"

# Strict llm-arbiter routing (auto-detects live :8081 bind via ss; never bypasses to :1234).
ARBITER_BASE_URL="${ARBITER_BASE_URL:-}"
ARBITER_API_KEY="${ARBITER_API_KEY:-strata-local}"
ARBITER_MODEL="${ARBITER_MODEL:-}"
ARBITER_CTX="${ARBITER_CTX:-65536}"
STAGED_OFFLOAD_ON_GPU_BUSY="${STAGED_OFFLOAD_ON_GPU_BUSY:-1}"
PROBE_HEALTH_ONLY="${PROBE_HEALTH_ONLY:-0}"

usage() {
  sed -n '2,13p' "$0"
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --repo) REPO_DIR="${2:-}"; shift 2 ;;
    --flake-dir) FLAKE_DIR="${2:-}"; shift 2 ;;
    --branch) BRANCH="${2:-}"; shift 2 ;;
    --title) PR_TITLE="${2:-}"; shift 2 ;;
    --issue) ISSUE_NUM="${2:-}"; shift 2 ;;
    --task) TASK_EXTRA="${2:-}"; shift 2 ;;
    --prompt-file) PROMPT_FILE="${2:-}"; shift 2 ;;
    --plan-file) PLAN_FILE="${2:-}"; shift 2 ;;
    --state-dir) STATE_DIR="${2:-}"; shift 2 ;;
    --max-retries) MAX_LOCAL_RETRIES="${2:-}"; shift 2 ;;
    --stage2-mode) STAGE2_MODE="${2:-}"; shift 2 ;;
    --stage1-planner) STAGE1_PLANNER="${2:-}"; shift 2 ;;
    --dry-run) DRY_RUN=1; shift ;;
    --no-pr) NO_PR=1; shift ;;
    --probe-health) PROBE_HEALTH_ONLY=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "ERROR: unknown flag: $1" >&2; exit 2 ;;
  esac
done

if ! [[ "$STAGE2_TIMEOUT_SECONDS" =~ ^[1-9][0-9]*$ ]]; then
  echo "ERROR: STAGE2_TIMEOUT_SECONDS must be a positive integer (got: $STAGE2_TIMEOUT_SECONDS)" >&2
  exit 2
fi
case "$STAGE2_MODE" in
  auto|monolithic|chunked) ;;
  *) echo "ERROR: --stage2-mode must be auto, monolithic, or chunked (got: $STAGE2_MODE)" >&2; exit 2 ;;
esac
case "$STAGE1_PLANNER" in
  auto|agy|deepseek|local) ;;
  *) echo "ERROR: --stage1-planner must be auto, agy, deepseek, or local (got: $STAGE1_PLANNER)" >&2; exit 2 ;;
esac
if ! [[ "$AGY_DAILY_CALL_LIMIT" =~ ^[0-9]+$ ]]; then
  echo "ERROR: AGY_DAILY_CALL_LIMIT must be a non-negative integer (got: $AGY_DAILY_CALL_LIMIT)" >&2
  exit 2
fi
for _num_var in STAGE2_CHUNK_MIN_UNITS STAGE2_MAX_WORK_UNITS STAGE2_WORKER_TIMEOUT_SECONDS; do
  if ! [[ "${!_num_var}" =~ ^[1-9][0-9]*$ ]]; then
    echo "ERROR: ${_num_var} must be a positive integer (got: ${!_num_var})" >&2
    exit 2
  fi
done

write_state_file() {
  local name="$1"
  local value="$2"
  if [ -n "$STATE_DIR" ] && [ -d "$STATE_DIR" ]; then
    printf '%s\n' "$value" > "$STATE_DIR/${name}.tmp"
    mv -f "$STATE_DIR/${name}.tmp" "$STATE_DIR/${name}"
  fi
}

WORKDIR=""
CHECKOUT_DONE=0
CLEANUP_RAN=0
cleanup() {
  local rc=$?
  if [ "$CLEANUP_RAN" -eq 1 ]; then
    return 0
  fi
  CLEANUP_RAN=1
  if [ "$rc" -ne 0 ] && [ "$CHECKOUT_DONE" -eq 1 ] && [ -d "$REPO_DIR/.git" ]; then
    if [ -n "$(git -C "$REPO_DIR" status --porcelain 2>/dev/null || true)" ]; then
      if [ -n "$STATE_DIR" ] && [ -d "$STATE_DIR" ]; then
        git -C "$REPO_DIR" diff HEAD > "$STATE_DIR/failed.patch" 2>/dev/null || true
        git -C "$REPO_DIR" ls-files --others --exclude-standard > "$STATE_DIR/failed-untracked.txt" 2>/dev/null || true
      fi
      (
        cd "$REPO_DIR" || exit 0
        git reset --hard HEAD && git clean -fd
      ) >/dev/null 2>&1 || true
    fi
  fi
  if [ -n "$STATE_DIR" ] && [ -d "$STATE_DIR" ]; then
    write_state_file "exit_code.txt" "$rc"
    write_state_file "finished_at.txt" "$(date -u '+%Y-%m-%dT%H:%M:%SZ')"
    if [ "$rc" -eq 0 ]; then
      write_state_file "stage.txt" "done"
    fi
  fi
  if [ -n "$WORKDIR" ] && [ -d "$WORKDIR" ]; then
    chmod -R u+w "$WORKDIR" 2>/dev/null || true
    rm -rf "$WORKDIR"
  fi
}
on_signal() {
  local sig="$1"
  trap - INT TERM
  exit $((128 + sig))
}
trap 'on_signal 2' INT
trap 'on_signal 15' TERM
trap cleanup EXIT

GPU_BUSY="0"
GPU_BUSY_REASON=""
ARBITER_HEALTH_URL=""

parse_arbiter_health_json() {
  local raw_json="${1:-}"
  python3 - "$raw_json" << 'PYEOF'
import json, re, sys

raw = sys.argv[1] if len(sys.argv) > 1 else ""
busy = False
reason = ""
if raw.strip():
    try:
        payload = json.loads(raw)
    except Exception:
        payload = None
    if isinstance(payload, dict):
        state = payload.get("state")
        if not isinstance(state, dict):
            state = {}
        if payload.get("gpu_busy") is True or state.get("gaming_active") is True:
            busy = True
            raw_reason = payload.get("gpu_busy_reason")
            if isinstance(raw_reason, str) and raw_reason.strip():
                reason = raw_reason.strip()
            else:
                detected_game = state.get("detected_game")
                if isinstance(detected_game, str) and detected_game.strip():
                    reason = f"game:{detected_game.strip()}"
                else:
                    reason = "gpu_busy"
if busy:
    reason = " ".join(reason.split())
    reason = re.sub(r"[^A-Za-z0-9._:() -]", "", reason).strip()[:80].strip()
    if not reason:
        reason = "gpu_busy"
else:
    reason = ""
print("1" if busy else "0")
print(reason)
PYEOF
}

probe_arbiter_health() {
  local health_json parsed_out parsed_busy parsed_reason
  ARBITER_BASE_URL="${ARBITER_BASE_URL%/}"
  ARBITER_HEALTH_URL="${ARBITER_BASE_URL%/v1}/health"
  GPU_BUSY="0"
  GPU_BUSY_REASON=""
  health_json="$(curl -fsS --max-time 3 "$ARBITER_HEALTH_URL" 2>/dev/null || true)"
  if [ -z "$health_json" ]; then
    return 0
  fi
  parsed_out="$(parse_arbiter_health_json "$health_json" 2>/dev/null || true)"
  parsed_busy="$(printf '%s
' "$parsed_out" | sed -n '1p')"
  parsed_reason="$(printf '%s
' "$parsed_out" | sed -n '2p')"
  if [ "$parsed_busy" = "1" ]; then
    GPU_BUSY="1"
    GPU_BUSY_REASON="${parsed_reason:-gpu_busy}"
  fi
}

if [ "$PROBE_HEALTH_ONLY" = "1" ]; then
  if [ -z "$ARBITER_BASE_URL" ] && command -v ss >/dev/null 2>&1; then
    ARBITER_ADDR="$(ss -tlnH 'sport = :8081' | awk '{print $4}' | head -n 1 || true)"
    if [ -n "$ARBITER_ADDR" ]; then
      case "$ARBITER_ADDR" in
        0.0.0.0:8081|\*:8081) ARBITER_ADDR="127.0.0.1:8081" ;;
      esac
      ARBITER_BASE_URL="http://${ARBITER_ADDR}/v1"
    fi
  fi
  if [ -n "$ARBITER_BASE_URL" ]; then
    probe_arbiter_health
  fi
  OFFLOAD_TO_AGY="0"
  if [ "$STAGED_OFFLOAD_ON_GPU_BUSY" = "1" ] && [ "$GPU_BUSY" = "1" ]; then
    OFFLOAD_TO_AGY="1"
  fi
  printf 'ARBITER_HEALTH_URL=%s
' "$ARBITER_HEALTH_URL"
  printf 'GPU_BUSY=%s
' "$GPU_BUSY"
  printf 'GPU_BUSY_REASON=%s
' "$GPU_BUSY_REASON"
  printf 'OFFLOAD_TO_AGY=%s
' "$OFFLOAD_TO_AGY"
  exit 0
fi

write_state_file "stage.txt" "preflight"

if [ -z "$BRANCH" ]; then
  echo "ERROR: --branch is required" >&2
  exit 2
fi
if [ "$BRANCH" = "main" ] || [ "$BRANCH" = "master" ]; then
  echo "ERROR: refusing to run on protected branch: $BRANCH" >&2
  exit 2
fi
if ! printf '%s' "$BRANCH" | grep -qE '^(feat|fix|docs|refactor|test|chore|security)/[a-z0-9][a-z0-9._-]{0,79}$'; then
  echo "ERROR: invalid feature branch name: $BRANCH" >&2
  exit 2
fi
if [ -n "$ISSUE_NUM" ] && ! printf '%s' "$ISSUE_NUM" | grep -qE '^[0-9]+$'; then
  echo "ERROR: --issue must be numeric: $ISSUE_NUM" >&2
  exit 2
fi
if ! printf '%s' "$MAX_LOCAL_RETRIES" | grep -qE '^[0-5]$'; then
  echo "ERROR: --max-retries must be 0..5: $MAX_LOCAL_RETRIES" >&2
  exit 2
fi

if [ -n "$PROMPT_FILE" ]; then
  if [ ! -r "$PROMPT_FILE" ]; then
    echo "ERROR: --prompt-file not readable: $PROMPT_FILE" >&2
    exit 2
  fi
  TASK_EXTRA="$(cat "$PROMPT_FILE")"
fi

if [ -z "$TASK_EXTRA" ] && [ -z "$ISSUE_NUM" ]; then
  echo "ERROR: provide at least one of --prompt-file, --task, or --issue" >&2
  exit 2
fi

for cmd in git gh nix python3 curl ss; do
  if ! command -v "$cmd" >/dev/null 2>&1; then
    echo "ERROR: required command not found: $cmd" >&2
    exit 1
  fi
done

if [ ! -d "$REPO_DIR/.git" ]; then
  echo "ERROR: $REPO_DIR is not a git repository" >&2
  exit 1
fi

# Resolve agy-run wrapper without hardcoding user-specific paths.
if [ -z "$AGY_RUN" ]; then
  if command -v agy-run >/dev/null 2>&1; then
    AGY_RUN="$(command -v agy-run)"
  elif [ -x "/usr/local/bin/agy-run" ]; then
    AGY_RUN="/usr/local/bin/agy-run"
  elif [ -x "$HOME/bin/agy-run" ]; then
    AGY_RUN="$HOME/bin/agy-run"
  fi
fi
if [ -z "$AGY_RUN" ] || [ ! -x "$AGY_RUN" ]; then
  echo "ERROR: agy-run wrapper not found (install via setup-hermes-runner.sh or set STAGED_CODER_AGY_RUN)" >&2
  exit 1
fi
if [ -z "$AGY_BIN" ] || [ ! -x "$AGY_BIN" ]; then
  echo "ERROR: agy binary not found or not executable (configure STAGED_CODER_AGY_BIN in $HOST_ENV_FILE)" >&2
  exit 1
fi

# Ensure WSL2 Windows interop works when launched from sshd (which omits WSL_INTEROP).
# Stage 2 still runs under `env -i` without WSL_INTEROP so local qwen4 cannot invoke .exe binaries.
if [ -d /run/WSL ] && { [ -z "${WSL_INTEROP:-}" ] || [ ! -S "${WSL_INTEROP:-}" ]; }; then
  WSL_INTEROP_CANDIDATE=""
  while IFS= read -r sock; do
    if [ -S "$sock" ]; then
      WSL_INTEROP_CANDIDATE="$sock"
      break
    fi
  done < <(find /run/WSL -maxdepth 1 -type s -name '*_interop' -printf '%T@ %p\n' 2>/dev/null | sort -rn | awk '{print $2}')
  if [ -n "$WSL_INTEROP_CANDIDATE" ]; then
    export WSL_INTEROP="$WSL_INTEROP_CANDIDATE"
  fi
fi

# Auto-detect llm-arbiter (:8081) live bind address without hardcoding Tier 1 IPs.
if [ -z "$ARBITER_BASE_URL" ]; then
  ARBITER_ADDR="$(ss -tlnH 'sport = :8081' | awk '{print $4}' | head -n 1 || true)"
  if [ -z "$ARBITER_ADDR" ]; then
    echo "ERROR: llm-arbiter is not listening on :8081 in WSL2." >&2
    exit 1
  fi
  case "$ARBITER_ADDR" in
    0.0.0.0:8081|\*:8081) ARBITER_ADDR="127.0.0.1:8081" ;;
  esac
  ARBITER_BASE_URL="http://${ARBITER_ADDR}/v1"
fi

probe_arbiter_health
STAGE2_OFFLOADED_TO_AGY=0
if [ "$STAGED_OFFLOAD_ON_GPU_BUSY" = "1" ] && [ "$GPU_BUSY" = "1" ]; then
  STAGE2_OFFLOADED_TO_AGY=1
  echo "==> llm-arbiter /health reports GPU busy (${GPU_BUSY_REASON}); skipping local /models check and hermes CLI resolution (Stage 2 will offload to agy)."
else
  echo "==> Checking llm-arbiter at ${ARBITER_BASE_URL}..."
  MODELS_JSON="$(curl -fsS --max-time 4 -H "Authorization: Bearer ${ARBITER_API_KEY}" "${ARBITER_BASE_URL}/models" 2>/dev/null || true)"
  if [ -z "$MODELS_JSON" ]; then
    echo "ERROR: llm-arbiter is not reachable at ${ARBITER_BASE_URL}." >&2
    exit 1
  fi

  ARBITER_MODEL="$(python3 - "$MODELS_JSON" "$ARBITER_MODEL" << 'PYEOF'
import json, sys
raw, preferred = sys.argv[1], sys.argv[2]
data = json.loads(raw)
ids = [m.get("id", "") for m in data.get("data", []) if m.get("id")]
if not ids:
    sys.exit(1)
if preferred and preferred in ids:
    print(preferred)
    sys.exit(0)
for m in ids:
    if "qwen4" in m.lower():
        print(m)
        sys.exit(0)
print(ids[0])
PYEOF
  )" || {
    echo "ERROR: llm-arbiter at ${ARBITER_BASE_URL} returned no loaded models." >&2
    exit 1
  }
  echo "    Using llm-arbiter model: ${ARBITER_MODEL} @ ${ARBITER_BASE_URL} (ctx=${ARBITER_CTX})"

  # Resolve declarative hermes binary from pinned hermes-agent flake input (pure read-only; never mutates flake.lock).
  echo "==> Resolving declarative hermes CLI from ${FLAKE_DIR} flake.lock..."
  HERMES_BIN="$(command -v hermes 2>/dev/null || true)"
  if [ -z "$HERMES_BIN" ]; then
    HERMES_FLAKE_PATH="$(python3 - "$FLAKE_DIR" << 'PYEOF'
import json, pathlib, subprocess, sys
flake_dir = sys.argv[1]
proc = subprocess.run(
    ["git", "-C", flake_dir, "show", "origin/main:flake.lock"],
    capture_output=True,
    text=True,
    check=False,
)
raw = (
    proc.stdout
    if proc.returncode == 0 and proc.stdout.strip()
    else (pathlib.Path(flake_dir) / "flake.lock").read_text(encoding="utf-8")
)
d = json.loads(raw)
nodes = d["nodes"]
key = nodes.get("root", {}).get("inputs", {}).get("hermes-agent", "hermes-agent")
if not isinstance(key, str) or key not in nodes:
    key = "hermes-agent"
locked = nodes[key]["locked"]
print("github:{owner}/{repo}/{rev}".format(**locked))
PYEOF
    )"
    HERMES_STORE_OUT="$(nix build --no-link --print-out-paths "${HERMES_FLAKE_PATH}#packages.x86_64-linux.default")"
    HERMES_BIN="${HERMES_STORE_OUT}/bin/hermes"
  fi
  if [ ! -x "$HERMES_BIN" ]; then
    echo "ERROR: unable to resolve executable hermes binary ($HERMES_BIN)" >&2
    exit 1
  fi
  echo "    Using hermes CLI: $HERMES_BIN"
fi

cd "$REPO_DIR"
REPO_SLUG="$(gh repo view --json nameWithOwner -q .nameWithOwner)"

if [ -n "$(git status --porcelain)" ]; then
  echo "ERROR: $REPO_DIR has uncommitted changes. Commit or stash before running orchestrator." >&2
  git status --short
  exit 1
fi

sync_branch_with_origin_main() {
  if ! git -C "$REPO_DIR" merge-base --is-ancestor origin/main HEAD; then
    echo "    Branch $BRANCH is behind origin/main; merging origin/main..."
    if ! git -C "$REPO_DIR" -c core.hooksPath=/dev/null merge --no-edit origin/main; then
      local conflict_files
      conflict_files="$(git -C "$REPO_DIR" diff --name-only --diff-filter=U || true)"
      git -C "$REPO_DIR" -c core.hooksPath=/dev/null merge --abort >/dev/null 2>&1 || true
      write_state_file "stage.txt" "merge-conflict"
      if [ -n "$conflict_files" ]; then
        write_state_file "merge_conflicts.txt" "$conflict_files"
      fi
      echo "ERROR: merge conflict merging origin/main into $BRANCH (merge aborted; worktree clean)." >&2
      if [ -n "$conflict_files" ]; then
        echo "Conflicting files:" >&2
        printf '%s\n' "$conflict_files" | sed 's/^/  - /' >&2
      fi
      return 1
    fi
    echo "    Cleanly merged origin/main into $BRANCH."
  fi
  BASE_HEAD="$(git -C "$REPO_DIR" rev-parse HEAD)"
}

echo "==> Syncing origin/main and preparing feature branch $BRANCH in $REPO_DIR..."
git fetch origin main
if git ls-remote --exit-code --heads origin "$BRANCH" >/dev/null 2>&1; then
  echo "    Remote branch origin/$BRANCH exists; checking out for remediation/continuation..."
  git fetch origin "$BRANCH"
  git checkout -B "$BRANCH" "origin/$BRANCH"
  CHECKOUT_DONE=1
  sync_branch_with_origin_main || exit 1
else
  git checkout -B "$BRANCH" origin/main
  CHECKOUT_DONE=1
fi
BASE_HEAD="$(git rev-parse HEAD)"

mkdir -p "$CACHE_DIR"
WORKDIR="$(mktemp -d -t neon_qwen_orch_XXXXXX)"

ISSUE_MD="$WORKDIR/issue.md"
PLAN_MD="$WORKDIR/plan.md"
CHECK_LOG="$WORKDIR/check.log"
AGY_JOURNAL="$CACHE_DIR/agy-usage.jsonl"
GIT_META_SNAPSHOT="$WORKDIR/git_meta_before.sha256"
snapshot_git_meta() {
  {
    sha256sum "$REPO_DIR/.git/config"
    if [ -d "$REPO_DIR/.git/hooks" ]; then
      find "$REPO_DIR/.git/hooks" -type f -print0 | sort -z | xargs -0 -r sha256sum
    fi
  }
}
snapshot_git_meta > "$GIT_META_SNAPSHOT"

if [ -n "$ISSUE_NUM" ]; then
  echo "==> Fetching ${REPO_SLUG}#${ISSUE_NUM}..."
  gh issue view "$ISSUE_NUM" -R "$REPO_SLUG" --json number,title,body,labels \
    -q '"# Issue #" + (.number|tostring) + ": " + .title + "\n\n" + .body' > "$ISSUE_MD"
else
  printf '%s\n' "# Task Specification" "" "$TASK_EXTRA" > "$ISSUE_MD"
fi

# Resolve shared redactor_gate.py (ADR D-51)
REDACTOR_GATE=""
for candidate in "$SCRIPT_DIR/redactor_gate.py" "/usr/local/bin/redactor_gate.py" "$REPO_DIR/scripts/wsl/redactor_gate.py"; do
  if [ -r "$candidate" ]; then
    REDACTOR_GATE="$candidate"
    break
  fi
done
if [ -z "$REDACTOR_GATE" ]; then
  echo "ERROR: missing redactor_gate.py (ADR D-51)" >&2
  exit 1
fi

# Resolve Stage-2 chunked worker helper
CHUNKS_HELPER=""
for candidate in "$SCRIPT_DIR/staged_coder_chunks.py" "/usr/local/bin/staged_coder_chunks.py" "$REPO_DIR/scripts/wsl/staged_coder_chunks.py"; do
  if [ -r "$candidate" ]; then
    CHUNKS_HELPER="$candidate"
    break
  fi
done

# Resolve Stage-1 quota & fallback planner helper
PLANNER_HELPER=""
for candidate in "$SCRIPT_DIR/staged_coder_planner.py" "/usr/local/bin/staged_coder_planner.py" "$REPO_DIR/scripts/wsl/staged_coder_planner.py"; do
  if [ -r "$candidate" ]; then
    PLANNER_HELPER="$candidate"
    break
  fi
done

# Helper: run repo verification gate
run_verify() {
  : > "$CHECK_LOG"
  if [ -x "$REPO_DIR/scripts/check.sh" ]; then
    nix develop --command ./scripts/check.sh >"$CHECK_LOG" 2>&1
  else
    nix flake check --print-build-logs >"$CHECK_LOG" 2>&1
  fi
}

# Helper: fail-closed custody + ADR D-51 redactor corruption check
assert_no_custody_touch() {
  local diff_tmp hooks_path after_meta
  hooks_path="$(git config --local --get core.hooksPath 2>/dev/null || true)"
  if [ -n "$hooks_path" ]; then
    echo "FAIL-CLOSED: core.hooksPath was set to $hooks_path" >&2
    exit 1
  fi
  after_meta="$WORKDIR/git_meta_after.sha256"
  snapshot_git_meta > "$after_meta"
  if ! cmp -s "$GIT_META_SNAPSHOT" "$after_meta"; then
    echo "FAIL-CLOSED: .git/config or .git/hooks modified during agent run" >&2
    exit 1
  fi
  if ! python3 - "$REPO_DIR" "${BASE_HEAD:-}" << 'PYEOF'
import posixpath
import subprocess
import sys

repo_dir, base_head = sys.argv[1], sys.argv[2]
custody_prefixes = ("secrets/", ".git/", ".github/", ".githooks/", "scripts/wsl/")
custody_files = {".sops.yaml", "scripts/review-diff.sh", "scripts/review_diff.py", "scripts/check.sh"}

candidates: list[str] = []
st = subprocess.run(
    ["git", "-C", repo_dir, "status", "--porcelain", "-z"],
    capture_output=True,
    check=True,
).stdout
items = st.split(b"\x00")
i = 0
while i < len(items):
    rec = items[i]
    i += 1
    if not rec or len(rec) < 4:
        continue
    xy = rec[:2].decode("utf-8", errors="replace")
    path_bytes = rec[3:]
    candidates.append(path_bytes.decode("utf-8", errors="surrogateescape"))
    if ("R" in xy or "C" in xy) and i < len(items):
        orig_bytes = items[i]
        i += 1
        if orig_bytes:
            candidates.append(orig_bytes.decode("utf-8", errors="surrogateescape"))

if base_head:
    df = subprocess.run(
        ["git", "-C", repo_dir, "diff", "--name-only", "--no-renames", "-z", f"{base_head}..HEAD"],
        capture_output=True,
        check=False,
    )
    if df.returncode == 0:
        for entry in df.stdout.split(b"\x00"):
            if entry:
                candidates.append(entry.decode("utf-8", errors="surrogateescape"))

violations: list[str] = []
for raw in candidates:
    norm = raw.replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    norm = posixpath.normpath(norm)
    custody_dirs = {p.rstrip("/") for p in custody_prefixes}
    if norm in custody_files or norm in custody_dirs or any(norm.startswith(p) for p in custody_prefixes):
        violations.append(norm)

if violations:
    print("FAIL-CLOSED: agent modified protected custody path(s):", file=sys.stderr)
    for v in sorted(set(violations)):
        print(v, file=sys.stderr)
    sys.exit(1)
PYEOF
  then
    exit 1
  fi
  diff_tmp="$WORKDIR/staged.diff"
  if [ -n "${BASE_HEAD:-}" ]; then
    git diff --cached "$BASE_HEAD" > "$diff_tmp"
  else
    git diff --cached > "$diff_tmp"
  fi
  if [ -s "$diff_tmp" ]; then
    python3 - "$REDACTOR_GATE" "$diff_tmp" << 'PYEOF'
import importlib.util
import sys
from pathlib import Path

gate_path = Path(sys.argv[1])
diff_text = Path(sys.argv[2]).read_text(encoding="utf-8", errors="replace")
spec = importlib.util.spec_from_file_location("redactor_gate", gate_path)
if spec is None or spec.loader is None:
    print(f"FAIL-CLOSED: unable to load {gate_path}", file=sys.stderr)
    sys.exit(1)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
hits = mod.scan_diff_for_redactor_corruption(diff_text)
if hits:
    print("FAIL-CLOSED: redactor/truncation corruption detected:", file=sys.stderr)
    for h in hits[:10]:
        print(f"  - {h}", file=sys.stderr)
    sys.exit(1)
PYEOF
  fi
}

# Helper: invoke ephemeral headless hermes (--oneshot, 65k context, thinking off for compression)
# Note: HERMES_HOME points to an isolated empty temp dir with ONLY our generated config.yaml
# (do NOT pass --ignore-user-config, which ignores $HERMES_HOME/config.yaml).
run_local_hermes() {
  local prompt_file="$1"
  local timeout_sec="${2:-$STAGE2_TIMEOUT_SECONDS}"
  local max_turns="${3:-18}"
  local eph_home
  eph_home="$(mktemp -d "$WORKDIR/hermes_home_XXXXXX")"

  cat > "$eph_home/config.yaml" << EOF
model:
  default: ${ARBITER_MODEL}
  provider: custom
  base_url: ${ARBITER_BASE_URL}
  api_mode: chat_completions
  context_length: ${ARBITER_CTX}

providers:
  llm-arbiter:
    api: ${ARBITER_BASE_URL}
    api_key: "${ARBITER_API_KEY}"
    transport: chat_completions
    request_timeout_seconds: 180
    default_model: ${ARBITER_MODEL}
    models:
      ${ARBITER_MODEL}:
        context_length: ${ARBITER_CTX}
    extra_body:
      max_tokens: 8192
      chat_template_kwargs:
        preserve_thinking: false
        reasoning_effort: "low"

file_read_max_chars: 16000

tool_output:
  max_bytes: 10000

compression:
  enabled: true
  threshold: 0.35
  threshold_tokens: 22000

auxiliary:
  compression:
    provider: auto
    model: ""
    extra_body:
      max_tokens: 4096
      chat_template_kwargs:
        enable_thinking: false
  title_generation:
    enabled: false

agent:
  max_turns: ${max_turns}
EOF

  env -i \
    PATH="$PATH" \
    HOME="$eph_home" \
    XDG_CONFIG_HOME="$eph_home/.config" \
    XDG_CACHE_HOME="$eph_home/.cache" \
    TMPDIR="$WORKDIR" \
    GH_CONFIG_DIR="$eph_home/no-gh" \
    GIT_CONFIG_NOSYSTEM=1 \
    GIT_CONFIG_GLOBAL=/dev/null \
    GIT_TERMINAL_PROMPT=0 \
    HERMES_HOME="$eph_home" \
    OPENAI_API_KEY="$ARBITER_API_KEY" \
    OPENAI_BASE_URL="$ARBITER_BASE_URL" \
    timeout --signal=TERM --kill-after=15 "$timeout_sec" \
    "$HERMES_BIN" chat \
      --query-file "$prompt_file" \
      --oneshot \
      --reasoning low \
      --yolo
}

# ==============================================================================
# STAGE 1: PLAN WITH NEON (or reuse PLAN_FILE to spend 0 agy quota)
# ==============================================================================
write_state_file "stage.txt" "stage1-plan"
if [ -n "$PLAN_FILE" ] && [ -f "$PLAN_FILE" ]; then
  echo "==> [Stage 1/4] Reusing cached plan from $PLAN_FILE (0 agy quota used)..."
  cp "$PLAN_FILE" "$PLAN_MD"
else
  echo "==> [Stage 1/4] Planning with Neon (${AGY_PLAN_MODEL}, read-only --mode plan --yes)..."
  LATEST_ADR_LINE=""
  ADR_SOURCE="$(
    git show origin/main:docs/DECISIONS.md 2>/dev/null \
      || git show origin/main:ARCHITECTURE.md 2>/dev/null \
      || { [ -r "$REPO_DIR/docs/DECISIONS.md" ] && cat "$REPO_DIR/docs/DECISIONS.md"; } \
      || { [ -r "$REPO_DIR/ARCHITECTURE.md" ] && cat "$REPO_DIR/ARCHITECTURE.md"; } \
      || true
  )"
  if [ -n "$ADR_SOURCE" ]; then
    LATEST_ADR_NUM="$(printf '%s\n' "$ADR_SOURCE" | grep -E '^\| \*\*D-[0-9]+\*\*' | sed -E 's/^\| \*\*D-([0-9]+)\*\*.*/\1/' | sort -n | tail -n 1 || true)"
    if [ -n "$LATEST_ADR_NUM" ]; then
      NEXT_ADR_NUM="$((10#$LATEST_ADR_NUM + 1))"
      LATEST_ADR_LINE="Latest ADR on origin/main: D-${LATEST_ADR_NUM}; if this PR introduces a durable architectural, security, or custody decision, append D-${NEXT_ADR_NUM} to docs/DECISIONS.md (keep the single Markdown table row <= 900 chars)."
    fi
  fi
  WSL_WIN_REPO_DIR="$(wslpath -w "$REPO_DIR" 2>/dev/null || true)"
  PLAN_PROMPT="$WORKDIR/plan_prompt.txt"
  cat > "$PLAN_PROMPT" << EOF
You are the Staff Architect planning a single PR in ${REPO_SLUG} (working directory: ${REPO_DIR}${WSL_WIN_REPO_DIR:+; Windows UNC path: ${WSL_WIN_REPO_DIR}}).
Read ONLY the relevant repository files and output a compact, self-contained Markdown implementation blueprint (<= 160 lines) for a local qwen4 35b coding agent with a 65k context window.

Hard rules:
- PR-only: zero live nixos-rebuild switch, zero edits to secrets/, .sops.yaml, .github/, .githooks/, scripts/wsl/, scripts/review-diff.sh, scripts/review_diff.py, or scripts/check.sh.
- Keep scope strictly minimal and faithful to ARCHITECTURE.md and docs/app-flake-contract.md (if present); append durable architectural/security/custody ADRs to docs/DECISIONS.md (keep new ADR rows <= 900 chars).
- Give exact file paths, exact symbols/blocks to add or replace, and exact snippets so the local worker does NOT need to explore unrelated files.
- If this PR edits 3 or more files, include a concise "## Shared Contract" section (shared flags, schemas, unit names) followed by a fenced work-units-json block ({"work_units": [{"id": "w1_...", "files": ["path"], "read_files": ["ref"], "instructions": "..."}]}) splitting the PR into 3..8 sequential 1-file (or tightly coupled) units.
- Do NOT edit any files yourself in this planning stage.
- Tooling hygiene (headless --print mode): use your built-in file-read and search tools directly on the workspace path (${WSL_WIN_REPO_DIR:-$REPO_DIR}) instead of shelling out to wsl.exe; NEVER spawn background or async shell tasks (run any shell command synchronously in the foreground).

Additional directive:
${TASK_EXTRA}

Issue / Task context:
$(cat "$ISSUE_MD")
EOF
  if [ -n "$LATEST_ADR_LINE" ]; then
    printf '\n%s\n' "$LATEST_ADR_LINE" >> "$PLAN_PROMPT"
  fi

  STAGE1_ACTUAL_PLANNER="agy:${AGY_PLAN_MODEL}"
  STAGE1_FALLBACK_REASON=""
  STAGE1_PLAN_OK=0

  if [ "$STAGE1_PLANNER" = "auto" ] || [ "$STAGE1_PLANNER" = "agy" ]; then
    AGY_BUDGET_OK=1
    if [ "$AGY_DAILY_CALL_LIMIT" -gt 0 ] && [ -n "$PLANNER_HELPER" ]; then
      BUDGET_MSG=""
      set +e
      BUDGET_MSG="$(python3 "$PLANNER_HELPER" check-budget --journal "$AGY_JOURNAL" --limit "$AGY_DAILY_CALL_LIMIT" 2>&1)"
      BUDGET_RC=$?
      set -e
      if [ "$BUDGET_RC" -ne 0 ]; then
        AGY_BUDGET_OK=0
        STAGE1_FALLBACK_REASON="agy_daily_limit_${BUDGET_MSG#EXCEEDED }"
        echo "WARNING: Stage-1 agy daily quota limit reached (${BUDGET_MSG}); skipping agy-run."
      fi
    fi

    if [ "$AGY_BUDGET_OK" -eq 1 ]; then
      AGY_RC=0
      set +e
      PLAN_STDERR="$WORKDIR/plan_agy.stderr"
      AGY_RUN_AGY="$AGY_BIN" AGY_RUN_JOURNAL="$AGY_JOURNAL" \
        "$AGY_RUN" --mode plan --model "$AGY_PLAN_MODEL" --no-remote-control --yes --timeout 180 \
        < "$PLAN_PROMPT" > "$PLAN_MD" 2> "$PLAN_STDERR"
      AGY_RC=$?
      set -e
      if [ -n "$PLANNER_HELPER" ]; then
        set +e
        AGY_CHECK_REASON="$(python3 "$PLANNER_HELPER" check-output --rc "$AGY_RC" --file "$PLAN_MD" --stderr-file "$PLAN_STDERR" 2>&1)"
        AGY_CHECK_RC=$?
        set -e
        if [ "$AGY_CHECK_RC" -eq 0 ]; then
          STAGE1_PLAN_OK=1
        else
          STAGE1_FALLBACK_REASON="$AGY_CHECK_REASON"
          echo "WARNING: Stage-1 agy plan failed (${AGY_CHECK_REASON})."
        fi
      else
        PLAN_LINES="$(wc -l < "$PLAN_MD")"
        if [ "$AGY_RC" -eq 0 ] && [ "$PLAN_LINES" -ge 10 ] && ! grep -qi "no output produced" "$PLAN_MD"; then
          STAGE1_PLAN_OK=1
        else
          STAGE1_FALLBACK_REASON="agy_exit_${AGY_RC}"
        fi
      fi
    fi

    if [ "$STAGE1_PLAN_OK" -ne 1 ] && [ "$STAGE1_PLANNER" = "agy" ]; then
      echo "ERROR: Stage 1 Neon plan failed (${STAGE1_FALLBACK_REASON}) and --stage1-planner=agy disables fallback:" >&2
      cat "$PLAN_MD" >&2
      exit 1
    fi
  fi

  if [ "$STAGE1_PLAN_OK" -ne 1 ] && [ "$STAGE1_PLANNER" = "deepseek" ]; then
    OR_KEY="${STAGE1_OPENROUTER_API_KEY:-${OPENROUTER_API_KEY:-}}"
    if [ -n "$OR_KEY" ] && [ -n "$PLANNER_HELPER" ]; then
      echo "==> [Stage 1/4] Falling back to OpenRouter planner (${STAGE1_DEEPSEEK_MODEL})..."
      if STAGE1_OR_KEY="$OR_KEY" python3 "$PLANNER_HELPER" plan \
        --provider deepseek \
        --base-url "$STAGE1_OPENROUTER_URL" \
        --api-key-env STAGE1_OR_KEY \
        --model "$STAGE1_DEEPSEEK_MODEL" \
        --prompt-file "$PLAN_PROMPT" \
        --out "$PLAN_MD"; then
        STAGE1_PLAN_OK=1
        STAGE1_ACTUAL_PLANNER="deepseek:${STAGE1_DEEPSEEK_MODEL}"
      else
        echo "WARNING: Stage-1 OpenRouter fallback failed."
      fi
    elif [ "$STAGE1_PLANNER" = "deepseek" ]; then
      echo "ERROR: --stage1-planner=deepseek requires STAGE1_OPENROUTER_API_KEY or OPENROUTER_API_KEY." >&2
      exit 1
    fi
  fi

  if [ "$STAGE1_PLAN_OK" -ne 1 ] && { [ "$STAGE1_PLANNER" = "local" ] || [ "$STAGE1_PLANNER" = "auto" ]; }; then
    if [ -n "${ARBITER_BASE_URL:-}" ] && [ -n "${ARBITER_MODEL:-}" ] && [ -n "$PLANNER_HELPER" ]; then
      echo "==> [Stage 1/4] Falling back to local llm-arbiter planner (${ARBITER_MODEL}, \$0)..."
      if STAGE1_LOCAL_KEY="$ARBITER_API_KEY" python3 "$PLANNER_HELPER" plan \
        --provider local \
        --base-url "$ARBITER_BASE_URL" \
        --api-key-env STAGE1_LOCAL_KEY \
        --model "$ARBITER_MODEL" \
        --prompt-file "$PLAN_PROMPT" \
        --out "$PLAN_MD"; then
        STAGE1_PLAN_OK=1
        STAGE1_ACTUAL_PLANNER="local:${ARBITER_MODEL}"
      fi
    fi
  fi

  if [ "$STAGE1_PLAN_OK" -ne 1 ]; then
    echo "ERROR: Stage 1 planning failed across all configured planners (${STAGE1_FALLBACK_REASON:-no_planner})." >&2
    cat "$PLAN_MD" >&2 || true
    exit 1
  fi

  PLAN_LINES="$(wc -l < "$PLAN_MD")"
  write_state_file "planner.txt" "${STAGE1_ACTUAL_PLANNER}${STAGE1_FALLBACK_REASON:+ (fallback: ${STAGE1_FALLBACK_REASON})}"
  cp "$PLAN_MD" "$CACHE_DIR/last-plan.md"
  echo "    Plan cached at $CACHE_DIR/last-plan.md (${PLAN_LINES} lines; planner=${STAGE1_ACTUAL_PLANNER})."
fi

if [ "$DRY_RUN" = "1" ]; then
  echo ""
  echo "=== DRY_RUN=1: GENERATED NEON PLAN ==="
  cat "$PLAN_MD"
  exit 0
fi

# ==============================================================================
# STAGE 2: EXECUTE WITH EPHEMERAL HEADLESS HERMES (llm-arbiter qwen4 35b, $0)
# ==============================================================================
: > "$CHECK_LOG"
VERIFY_OK=0
PREV_STAGE2_BAD=0
PREV_STAGE2_LOG=""
if [ "$STAGED_OFFLOAD_ON_GPU_BUSY" = "1" ] && [ "$STAGE2_OFFLOADED_TO_AGY" -ne 1 ]; then
  probe_arbiter_health
  if [ "$GPU_BUSY" = "1" ]; then
    STAGE2_OFFLOADED_TO_AGY=1
  fi
fi
if [ "$STAGE2_OFFLOADED_TO_AGY" -eq 1 ]; then
  write_state_file "stage.txt" "stage2-agy-offload"
  echo "==> [Stage 2/4] GPU busy (${GPU_BUSY_REASON}); skipping local qwen4 and offloading directly to agy (--mode accept-edits)..."
else
  STAGE2_RESOLVED_MODE="monolithic"
  STAGE2_WORK_UNIT_COUNT=0
  CHUNKS_MANIFEST="$WORKDIR/work_units_manifest.json"
  if [ "$STAGE2_MODE" != "monolithic" ] && [ -n "$CHUNKS_HELPER" ]; then
    if ! python3 "$CHUNKS_HELPER" parse       --plan-file "$PLAN_MD"       --mode "$STAGE2_MODE"       --min-units "$STAGE2_CHUNK_MIN_UNITS"       --max-units "$STAGE2_MAX_WORK_UNITS"       --out "$CHUNKS_MANIFEST"; then
      echo "ERROR: Stage-2 work-unit manifest validation failed." >&2
      exit 1
    fi
    STAGE2_RESOLVED_MODE="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["mode"])' "$CHUNKS_MANIFEST")"
    STAGE2_WORK_UNIT_COUNT="$(python3 -c 'import json,sys; print(len(json.load(open(sys.argv[1]))["work_units"]))' "$CHUNKS_MANIFEST")"
  elif [ "$STAGE2_MODE" = "chunked" ] && [ -z "$CHUNKS_HELPER" ]; then
    echo "ERROR: --stage2-mode chunked requested, but staged_coder_chunks.py was not found." >&2
    exit 1
  fi

  write_state_file "stage.txt" "stage2-execute"
  for attempt in $(seq 1 "$((MAX_LOCAL_RETRIES + 1))"); do
    if [ "$attempt" -eq 1 ] && [ "$STAGE2_RESOLVED_MODE" = "chunked" ]; then
      echo "==> [Stage 2/4] Executing ${STAGE2_WORK_UNIT_COUNT} sequential fresh-context qwen4 workers (${ARBITER_MODEL}, timeout=${STAGE2_WORKER_TIMEOUT_SECONDS}s/worker)..."
      CHUNK_FAILED=0
      for w_idx in $(seq 1 "$STAGE2_WORK_UNIT_COUNT"); do
        write_state_file "worker.txt" "${w_idx}/${STAGE2_WORK_UNIT_COUNT}"
        WORKER_DIFF_STAT="$WORKDIR/worker_${w_idx}_diff_stat.txt"
        git diff HEAD --stat > "$WORKER_DIFF_STAT" 2>/dev/null || : > "$WORKER_DIFF_STAT"
        WORKER_OK=0
        WORKER_PRIOR_ERR=""
        for w_try in 1 2; do
          WORKER_PROMPT="$WORKDIR/exec_worker_${w_idx}_try_${w_try}.txt"
          WORKER_LOG="$WORKDIR/stage2_worker_${w_idx}_try_${w_try}.log"
          python3 "$CHUNKS_HELPER" render             --manifest "$CHUNKS_MANIFEST"             --index "$w_idx"             --repo-dir "$REPO_DIR"             --branch "$BRANCH"             --diff-stat-file "$WORKER_DIFF_STAT"             --prior-error-file "$WORKER_PRIOR_ERR"             --out "$WORKER_PROMPT"
          echo "    -> Worker ${w_idx}/${STAGE2_WORK_UNIT_COUNT} (try ${w_try}/2)..."
          W_RC=0
          set +e
          run_local_hermes "$WORKER_PROMPT" "$STAGE2_WORKER_TIMEOUT_SECONDS" 14 2>&1 | tee "$WORKER_LOG"
          W_RC="${PIPESTATUS[0]}"
          set -e
          git add -A
          assert_no_custody_touch
          if [ "$W_RC" -eq 0 ] && ! grep -qiE 'exceeds the context window|HTTP 400|repetition loop' "$WORKER_LOG"; then
            WORKER_OK=1
            break
          fi
          echo "WARNING: Worker ${w_idx}/${STAGE2_WORK_UNIT_COUNT} try ${w_try} failed (rc=${W_RC})."
          WORKER_PRIOR_ERR="$WORKDIR/worker_${w_idx}_err_tail.txt"
          tail -n 30 "$WORKER_LOG" > "$WORKER_PRIOR_ERR" 2>/dev/null || true
          PREV_STAGE2_LOG="$WORKER_LOG"
        done
        if [ "$WORKER_OK" -ne 1 ]; then
          CHUNK_FAILED=1
          break
        fi
      done

      if [ "$CHUNK_FAILED" -eq 1 ]; then
        echo "WARNING: Chunked Stage-2 worker failed after retry; keeping completed worker edits staged and proceeding to retry/escalation."
        PREV_STAGE2_BAD=1
        continue
      fi
      PREV_STAGE2_BAD=0
      PREV_STAGE2_LOG=""

      if [ -n "$(git -C "$REPO_DIR" diff --name-only "$BASE_HEAD" -- flake.nix)" ]; then
        echo "==> flake.nix changed relative to ${BASE_HEAD}; running outer-shell nix flake lock (chunked attempt 1)..."
        LOCK_RC=0
        set +e
        timeout 180 nix flake lock "$REPO_DIR" 2>&1 | tee -a "$WORKDIR/stage2_chunked_lock.log"
        LOCK_RC="${PIPESTATUS[0]}"
        set -e
        if [ "$LOCK_RC" -ne 0 ]; then
          echo "WARNING: outer-shell nix flake lock failed (rc=${LOCK_RC}); retrying/escalating" >&2
          tail -n 60 "$WORKDIR/stage2_chunked_lock.log" > "$CHECK_LOG" 2>/dev/null || true
          continue
        fi
        git add -A
        assert_no_custody_touch
      fi

      echo "==> Running verification gate (chunked attempt 1)..."
      if run_verify; then
        echo "    Verification PASSED on chunked local attempt 1 (0 Neon rescue calls used)!"
        VERIFY_OK=1
        break
      else
        echo "    Verification failed after chunked attempt 1 (last 25 lines):"
        tail -n 25 "$CHECK_LOG" || true
      fi
      continue
    fi

    EXEC_PROMPT="$WORKDIR/exec_prompt_${attempt}.txt"
    if [ "$attempt" -eq 1 ]; then
      echo "==> [Stage 2/4] Executing plan locally with ephemeral hermes (${ARBITER_MODEL} via llm-arbiter, attempt ${attempt})..."
      cat > "$EXEC_PROMPT" << EOF
Execute the implementation plan below in ${REPO_DIR} on branch ${BRANCH}.

CRITICAL EFFICIENCY & SAFETY RULES:
- Context window is strictly 65k tokens. Do NOT explore unrelated files, do NOT audit external repos, and do NOT run repo-wide searches.
- Read ONLY the exact target files named in the plan (using targeted line ranges), apply all edits cleanly, and run \`git add -A\`, then STOP immediately (do NOT run \`nix flake lock\` yourself — the outer orchestrator locks \`flake.nix\` automatically with host Nix credentials right after you exit).
- Do NOT run \`./scripts/check.sh\` yourself — the outer orchestrator runs it automatically right after you exit.
- Never touch secrets/, .sops.yaml, .github/, .githooks/, scripts/wsl/, scripts/review-diff.sh, scripts/review_diff.py, or scripts/check.sh; never run git commit, never push, never merge, never run nixos-rebuild.
Use built-in file tools on ${WSL_WIN_REPO_DIR:-$REPO_DIR}; NEVER spawn background or async shell tasks in headless --print mode.

=== IMPLEMENTATION PLAN ===
$(cat "$PLAN_MD")
EOF
    elif [ "$PREV_STAGE2_BAD" -eq 1 ]; then
      echo "==> [Stage 2/4] Prior local attempt exited abnormally or hit context/loop ceiling; retrying (${ARBITER_MODEL}, attempt ${attempt})..."
      cat > "$EXEC_PROMPT" << EOF
The previous Stage 2 execution attempt exited abnormally or hit a context/repetition ceiling in ${REPO_DIR} on branch ${BRANCH}.
Inspect ONLY the remaining target files from the plan (using targeted line ranges), finish the remaining edits cleanly, run \`git add -A\`, and STOP immediately (the orchestrator runs verification after you exit).
Never touch secrets/, .sops.yaml, .github/, .githooks/, scripts/wsl/, scripts/review-diff.sh, scripts/review_diff.py, or scripts/check.sh; never run git commit, never push, never run nixos-rebuild.

=== IMPLEMENTATION PLAN ===
$(cat "$PLAN_MD")

=== CURRENT GIT DIFF (STAT) ===
$(git diff HEAD --stat)

=== LAST 40 LINES OF PRIOR STAGE 2 LOG ===
$(tail -n 40 "$PREV_STAGE2_LOG" 2>/dev/null || true)
EOF
      if [ -s "$CHECK_LOG" ]; then
        {
          printf '
  === LAST 100 LINES OF VERIFICATION FAILURE ===
  '
          tail -n 100 "$CHECK_LOG"
        } >> "$EXEC_PROMPT"
      fi
    else
      echo "==> [Stage 2/4] Local verification failed; retrying with ephemeral hermes (${ARBITER_MODEL}, attempt ${attempt})..."
      cat > "$EXEC_PROMPT" << EOF
The verification gate failed after your previous edits in ${REPO_DIR} on branch ${BRANCH}.
Read ONLY the failing file(s) mentioned below, fix the exact failures without weakening any tests or invariants, run \`git add -A\`, and STOP immediately (the orchestrator re-runs verification).
Never touch secrets/, .sops.yaml, .github/, .githooks/, scripts/wsl/, scripts/review-diff.sh, scripts/review_diff.py, or scripts/check.sh; never run git commit, never push, never run nixos-rebuild.

=== LAST 100 LINES OF VERIFICATION FAILURE ===
$(tail -n 100 "$CHECK_LOG")
EOF
    fi

    STAGE2_LOG="$WORKDIR/stage2_attempt_${attempt}.log"
    STAGE2_RC=0
    set +e
    run_local_hermes "$EXEC_PROMPT" 2>&1 | tee "$STAGE2_LOG"
    STAGE2_RC="${PIPESTATUS[0]}"
    set -e

    STAGE2_BAD=0
    if [ "$STAGE2_RC" -eq 124 ]; then
      STAGE2_BAD=1
      echo "WARNING: Stage 2 timed out after ${STAGE2_TIMEOUT_SECONDS}s on attempt ${attempt}; forcing retry/escalation"
    elif [ "$STAGE2_RC" -ne 0 ] || grep -qiE 'exceeds the context window|HTTP 400|repetition loop' "$STAGE2_LOG"; then
      STAGE2_BAD=1
    fi

    git add -A
    assert_no_custody_touch

    if [ "$STAGE2_BAD" -eq 1 ]; then
      echo "WARNING: Stage 2 exited abnormally or hit context/loop ceiling on attempt ${attempt}; forcing retry/escalation"
      PREV_STAGE2_BAD=1
      PREV_STAGE2_LOG="$STAGE2_LOG"
      continue
    fi
    PREV_STAGE2_BAD=0
    PREV_STAGE2_LOG=""

    if [ -n "$(git -C "$REPO_DIR" diff --name-only "$BASE_HEAD" -- flake.nix)" ]; then
      echo "==> flake.nix changed relative to ${BASE_HEAD}; running outer-shell nix flake lock (attempt ${attempt})..."
      LOCK_RC=0
      set +e
      timeout 180 nix flake lock "$REPO_DIR" 2>&1 | tee -a "$STAGE2_LOG"
      LOCK_RC="${PIPESTATUS[0]}"
      set -e
      if [ "$LOCK_RC" -ne 0 ]; then
        echo "WARNING: outer-shell nix flake lock failed (rc=${LOCK_RC}) on attempt ${attempt}; retrying/escalating" >&2
        tail -n 60 "$STAGE2_LOG" > "$CHECK_LOG" 2>/dev/null || true
        continue
      fi
      git add -A
      assert_no_custody_touch
    fi

    echo "==> Running verification gate (attempt ${attempt})..."
    if run_verify; then
      echo "    Verification PASSED on local attempt ${attempt} (0 Neon rescue calls used)!"
      VERIFY_OK=1
      break
    else
      echo "    Verification failed on attempt ${attempt} (last 25 lines):"
      tail -n 25 "$CHECK_LOG" || true
    fi
  done
fi

# ==============================================================================
# STAGE 3: CONDITIONAL NEON RESCUE (ONLY IF STAGE 2 STALLED)
# ==============================================================================
if [ "$VERIFY_OK" -ne 1 ]; then
  WSL_WIN_REPO_DIR="${WSL_WIN_REPO_DIR:-$(wslpath -w "$REPO_DIR" 2>/dev/null || true)}"
  RESCUE_PROMPT="$WORKDIR/rescue_prompt.txt"
  if [ "$STAGE2_OFFLOADED_TO_AGY" -eq 1 ]; then
    AGY_PHASE_LABEL="agy direct offload"
    write_state_file "stage.txt" "stage2-agy-offload"
    echo "    Executing Stage 1 plan with agy (${AGY_RESCUE_MODEL}, --mode accept-edits --yes; GPU busy: ${GPU_BUSY_REASON})..."
    cat > "$RESCUE_PROMPT" << EOF
Execute the implementation plan below in ${REPO_DIR} on branch ${BRANCH} (local qwen4 Stage 2 was skipped because GPU is busy: ${GPU_BUSY_REASON}).
Apply all edits cleanly without weakening any tests or invariants, run \`git add -A\`, and STOP immediately (do NOT run \`nix flake lock\` or \`./scripts/check.sh\` yourself — the outer orchestrator runs both automatically right after you exit).
Never touch secrets/, .sops.yaml, .github/, .githooks/, scripts/wsl/, scripts/review-diff.sh, scripts/review_diff.py, or scripts/check.sh; never run git commit, never push, never merge, never run nixos-rebuild.

=== PLAN ===
$(cat "$PLAN_MD")
EOF
  else
    AGY_PHASE_LABEL="Neon rescue"
    write_state_file "stage.txt" "stage3-rescue"
    echo "==> [Stage 3/4] Local retries exhausted; escalating to Neon (${AGY_RESCUE_MODEL}, --mode accept-edits)..."
    cat > "$RESCUE_PROMPT" << EOF
Local qwen4 35b implemented the plan in ${REPO_DIR} on branch ${BRANCH}, but verification still fails.
Make the minimal surgical fix so verification passes. Never touch secrets/, .sops.yaml, .github/, .githooks/, scripts/wsl/, scripts/review-diff.sh, scripts/review_diff.py, or scripts/check.sh; never weaken invariants, never run git commit, never push, never run nixos-rebuild.
Use built-in file tools on ${WSL_WIN_REPO_DIR:-$REPO_DIR}; NEVER spawn background or async shell tasks in headless --print mode.

=== PLAN ===
$(cat "$PLAN_MD")

=== CURRENT GIT DIFF (STAT) ===
$(git diff --cached --stat)

=== LAST 120 LINES OF VERIFICATION FAILURE ===
$(tail -n 120 "$CHECK_LOG")
EOF
    if [ "$PREV_STAGE2_BAD" -eq 1 ] && [ -f "$PREV_STAGE2_LOG" ]; then
      {
        printf '\n=== LAST 40 LINES OF PRIOR STAGE 2 LOG ===\n'
        tail -n 40 "$PREV_STAGE2_LOG" 2>/dev/null || true
      } >> "$RESCUE_PROMPT"
    fi
  fi

  AGY_RUN_AGY="$AGY_BIN" AGY_RUN_JOURNAL="$AGY_JOURNAL" \
    "$AGY_RUN" --mode accept-edits --model "$AGY_RESCUE_MODEL" --no-remote-control --yes --timeout 300 \
    < "$RESCUE_PROMPT"

  git add -A
  assert_no_custody_touch

  if [ -n "$(git -C "$REPO_DIR" diff --name-only "$BASE_HEAD" -- flake.nix)" ]; then
    echo "==> flake.nix changed after ${AGY_PHASE_LABEL}; running outer-shell nix flake lock..."
    if ! timeout 180 nix flake lock "$REPO_DIR" >> "$CHECK_LOG" 2>&1; then
      echo "ERROR: outer-shell nix flake lock failed after ${AGY_PHASE_LABEL}." >&2
      tail -n 60 "$CHECK_LOG" >&2
      exit 1
    fi
    git add -A
    assert_no_custody_touch
  fi

  echo "==> Running verification gate after ${AGY_PHASE_LABEL}..."
  if run_verify; then
    echo "    Verification PASSED after ${AGY_PHASE_LABEL}!"
    VERIFY_OK=1
  else
    echo "ERROR: Verification still failing after ${AGY_PHASE_LABEL}. Leaving changes staged on branch $BRANCH." >&2
    tail -n 60 "$CHECK_LOG" >&2
    exit 1
  fi
fi

# ==============================================================================
# STAGE 4: COMMIT, PUSH & DRAFT PR
# ==============================================================================
write_state_file "stage.txt" "stage4-pr"
git add -A
assert_no_custody_touch

if [ -z "$PR_TITLE" ]; then
  if [ -n "$ISSUE_NUM" ]; then
    PR_TITLE="feat: ${BRANCH#*/} (#${ISSUE_NUM})"
  else
    PR_TITLE="feat: ${BRANCH#*/}"
  fi
fi
COMMIT_MSG="$PR_TITLE"

if [ -n "$(git diff --cached --name-only)" ]; then
  echo "==> [Stage 4/4] Committing on $BRANCH..."
  git -c core.hooksPath=/dev/null commit --no-verify -m "$COMMIT_MSG"
elif [ -n "${BASE_HEAD:-}" ] && [ "$(git rev-parse HEAD)" != "$BASE_HEAD" ]; then
  echo "==> [Stage 4/4] Agent already committed on $BRANCH ($(git rev-parse --short HEAD)); skipping duplicate commit..."
else
  echo "ERROR: No staged or committed changes on $BRANCH." >&2
  exit 1
fi

if [ -n "$(git status --porcelain)" ]; then
  echo "FAIL-CLOSED: working tree still dirty after Stage 4 commit:" >&2
  git status --short >&2
  exit 1
fi

if [ "$NO_PR" = "1" ]; then
  echo "NO_PR=1: Committed locally on $BRANCH. Skipping push and PR creation."
  exit 0
fi

git -c core.hooksPath=/dev/null push -u origin "$BRANCH"

EXISTING_PR_URL="$(gh pr list --head "$BRANCH" --state open --json url --jq '.[0].url // empty' 2>/dev/null || true)"
if [ -n "$EXISTING_PR_URL" ]; then
  if [ -n "$PR_TITLE" ]; then
    CURRENT_PR_TITLE="$(gh pr view "$EXISTING_PR_URL" --json title --jq '.title // empty' 2>/dev/null || true)"
    EXISTING_PR_NUM="$(gh pr view "$EXISTING_PR_URL" --json number --jq '.number // empty' 2>/dev/null || true)"
    if [ -n "$CURRENT_PR_TITLE" ] && [ "$CURRENT_PR_TITLE" != "$PR_TITLE" ]; then
      if ! printf '%s' "$EXISTING_PR_NUM" | grep -qE '^[0-9]+$'; then
        echo "ERROR: unable to resolve numeric PR number for $EXISTING_PR_URL" >&2
        exit 1
      fi
      echo "==> Syncing existing PR #${EXISTING_PR_NUM} title via REST API to: $PR_TITLE"
      (cd "$REPO_DIR" && gh api -X PATCH --silent "repos/${REPO_SLUG}/pulls/${EXISTING_PR_NUM}" -f title="$PR_TITLE")
    fi
  fi
  PR_URL="$EXISTING_PR_URL"
  write_state_file "pr_url.txt" "$PR_URL"
  echo ""
  echo "Existing PR updated: $PR_URL"
  echo "Watch required CI checks:"
  echo "  gh pr checks --watch --required"
  exit 0
fi
if [ "$STAGE2_OFFLOADED_TO_AGY" -eq 1 ]; then
  STAGE2_SUMMARY="offloaded directly to \`agy\` (\`${AGY_RESCUE_MODEL}\`, \`--mode accept-edits\`) due to GPU busy (${GPU_BUSY_REASON})"
elif [ "${STAGE2_RESOLVED_MODE:-monolithic}" = "chunked" ]; then
  STAGE2_SUMMARY="chunked (${STAGE2_WORK_UNIT_COUNT} sequential fresh-context \`hermes --oneshot\` workers) via \`llm-arbiter\` (\`${ARBITER_MODEL}\`)"
else
  STAGE2_SUMMARY="ephemeral headless \`hermes\` (\`--oneshot\`) via \`llm-arbiter\` (\`${ARBITER_MODEL}\`)"
fi
PR_BODY_FILE="$WORKDIR/pr_body.md"
PR_BODY_HELPER=""
for candidate in "$SCRIPT_DIR/staged_coder_pr_body.py" "/usr/local/bin/staged_coder_pr_body.py" "$REPO_DIR/scripts/wsl/staged_coder_pr_body.py"; do
  if [ -r "$candidate" ]; then
    PR_BODY_HELPER="$candidate"
    break
  fi
done
PR_BODY_GENERATED=0
if [ -n "$PR_BODY_HELPER" ]; then
  if python3 "$PR_BODY_HELPER" \
    --issue-num "${ISSUE_NUM:-}" \
    --repo-dir "$REPO_DIR" \
    --base-head "${BASE_HEAD:-HEAD~1}" \
    --plan-md "${PLAN_MD:-}" \
    --stage1-planner "${STAGE1_ACTUAL_PLANNER:-${AGY_PLAN_MODEL}}" \
    --stage1-fallback-reason "${STAGE1_FALLBACK_REASON:-}" \
    --stage2-summary "$STAGE2_SUMMARY" \
    --output "$PR_BODY_FILE"; then
    if [ -s "$PR_BODY_FILE" ]; then
      PR_BODY_GENERATED=1
    else
      echo "WARNING: staged_coder_pr_body.py produced empty output; falling back to minimal PR body." >&2
    fi
  else
    echo "WARNING: staged_coder_pr_body.py failed; falling back to minimal PR body." >&2
  fi
else
  echo "WARNING: staged_coder_pr_body.py not found; falling back to minimal PR body." >&2
fi
if [ "$PR_BODY_GENERATED" -ne 1 ]; then
  {
    if [ -n "$ISSUE_NUM" ]; then
      printf 'Closes #%s\n\n' "$ISSUE_NUM"
    fi
    cat << EOF
Generated via staged WSL2 orchestrator (ADR D-59):
- Stage 1 (Plan): \`${STAGE1_ACTUAL_PLANNER:-${AGY_PLAN_MODEL}}\`${STAGE1_FALLBACK_REASON:+ (fallback: ${STAGE1_FALLBACK_REASON})}
- Stage 2 (Execute): ${STAGE2_SUMMARY}
- Verification: \`./scripts/check.sh\` / \`nix flake check\` PASSED locally.
EOF
  } > "$PR_BODY_FILE"
fi

PR_URL="$(gh pr create --draft --title "$PR_TITLE" --body-file "$PR_BODY_FILE")"
# Best-effort self-assignment via REST API (ADR D-64 avoids deprecated Projects classic GraphQL)
NEW_PR_NUM="${PR_URL##*/}"
if printf '%s' "$NEW_PR_NUM" | grep -qE '^[0-9]+$'; then
  GH_ME="$(gh api user --jq '.login // empty' 2>/dev/null || true)"
  if [ -n "$GH_ME" ]; then
    (cd "$REPO_DIR" && gh api -X POST --silent "repos/${REPO_SLUG}/issues/${NEW_PR_NUM}/assignees" -f "assignees[]=$GH_ME") >/dev/null 2>&1 || true
  fi
fi
write_state_file "pr_url.txt" "$PR_URL"

echo ""
echo "Draft PR opened: $PR_URL"
echo "Watch required CI checks:"
echo "  gh pr checks --watch --required"
