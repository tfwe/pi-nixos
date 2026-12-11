#!/usr/bin/env bash
set -euo pipefail

cd "$(git rev-parse --show-toplevel)"

NIX_EVAL_JSON_FILE=""
cleanup() {
  if [ -n "$NIX_EVAL_JSON_FILE" ] && [ -f "$NIX_EVAL_JSON_FILE" ]; then
    rm -f "$NIX_EVAL_JSON_FILE"
  fi
}
trap cleanup EXIT

echo "[1/8] Checking for untracked .nix files (flakes ignore untracked files)..."
UNTRACKED_NIX="$(git ls-files --others --exclude-standard -- '*.nix')"
if [ -n "$UNTRACKED_NIX" ]; then
  echo "FAIL: Untracked .nix files found. Run 'git add' before evaluating:"
  echo "$UNTRACKED_NIX"
  exit 1
fi

echo "[2/8] Checking SOPS encryption, Tier 1 secret hygiene (D-03), and net-id-guard..."
if ! grep -q "^sops:" secrets/pi.yaml; then
  echo "FAIL (D-03): secrets/pi.yaml is missing SOPS metadata and may be plaintext!"
  exit 1
fi
if git grep -qE 'tskey-auth-|AGE-SECRET-KEY-|BEGIN OPENSSH PRIVATE KEY' -- ':!scripts/check.sh'; then
  echo "FAIL (D-03): Potential plaintext secret detected in tracked files:"
  git grep -nE 'tskey-auth-|AGE-SECRET-KEY-|BEGIN OPENSSH PRIVATE KEY' -- ':!scripts/check.sh'
  exit 1
fi
if git grep -nE 'writeText.*machine-id' -- '*.nix' >/dev/null 2>&1; then
  echo "FAIL (Issue #18): Hardcoded writeText machine-id detected in .nix files"
  exit 1
fi
if git grep -nE "(chat_id|user_id):[[:space:]]*['\"]?[0-9]{6,}" -- modules/ >/dev/null 2>&1; then
  echo "FAIL (Issue #18): Hardcoded numeric Telegram chat_id/user_id detected in modules/"
  exit 1
fi
if [ -f .git/info/pii-denylist.txt ] && [ -s .git/info/pii-denylist.txt ]; then
  if git grep -niF -f .git/info/pii-denylist.txt -- ':!secrets/pi.yaml' >/dev/null 2>&1; then
    echo "FAIL (Issue #18): PII denylist match found in tracked files"
    exit 1
  fi
fi
if [ -f .sops.yaml ] && [ -f secrets/pi.yaml ]; then
  while IFS= read -r r; do
    if ! grep -q "$r" secrets/pi.yaml; then
      echo "ERROR: age recipient $r from .sops.yaml is missing from secrets/pi.yaml" >&2
      exit 1
    fi
  done < <(grep -oE 'age1[0-9a-z]+' .sops.yaml | sort -u)
fi
# [net-id-guard]
NET_LEAKS="$(git grep -n -I -E '([0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}|100\.(6[4-9]|[7-9][0-9]|1[01][0-9]|12[0-7])\.[0-9]+\.[0-9]+|192\.168\.[0-9]+\.[0-9]+' \
  -- . ':!secrets/' ':!scripts/check.sh' ':!*.lock' \
  | grep -v 'allow-net-id' | grep -v '100\.64\.0\.0/10' || true)"
if [[ -n "$NET_LEAKS" ]]; then
  echo "FAIL (net-id-guard): Hardcoded MAC or private/Tailscale IP detected in tracked files:" >&2
  echo "$NET_LEAKS" >&2
  echo "Move network identifiers into secrets/pi.yaml (sops-nix) or annotate intentional lines with '# allow-net-id'." >&2
  exit 1
fi

echo "[3/8] Checking Python syntax (py_compile) across tracked .py files..."
mapfile -t py_files < <(git ls-files '*.py')
if (( ${#py_files[@]} > 0 )); then
  python3 -m py_compile "${py_files[@]}"
fi

echo "[4/8] Running offline CLI dry-run smoke checks..."
python3 modules/ai-mem/ai-mem-repo-sync-drive.py --repo pi-nixos --source . --dry-run >/dev/null
./scripts/review-diff.sh --base HEAD >/dev/null
python3 scripts/bench-hermes-golden.py --dry-run --strict >/dev/null
PI_UI_HOST=pi.example.invalid python3 scripts/verify-pi-ui.py --dry-run >/dev/null

echo "[5/8] Running static linters (ruff, shellcheck, statix, mypy)..."
run_static_linters() {
  echo "  -> ruff check ."
  ruff check .
  echo "  -> shellcheck"
  mapfile -t sh_files < <(git ls-files '*.sh' '.githooks/*')
  if (( ${#sh_files[@]} > 0 )); then
    shellcheck "${sh_files[@]}"
  fi
  echo "  -> statix check ."
  statix check .
  echo "  -> mypy (scripts, watchdogs, ai-mem, hermes plugins)"
  mypy --config-file mypy.ini scripts modules/watchdogs modules/ai-mem
  local repo_root pdir
  repo_root="$(pwd)"
  for pdir in modules/hermes/plugins/*; do
    [ -d "$pdir" ] || continue
    if [ "$(basename "$pdir")" = "advanced-delegation" ]; then
      continue
    fi
    (cd "$pdir" && mypy --config-file "$repo_root/mypy.ini" .)
  done
}
if command -v ruff >/dev/null 2>&1 && command -v shellcheck >/dev/null 2>&1 && command -v statix >/dev/null 2>&1 && command -v mypy >/dev/null 2>&1; then
  run_static_linters
elif [ "${SKIP_NIX_EVAL:-0}" = "1" ]; then
  echo "SKIP: static linters (ruff, shellcheck, statix, mypy) skipped under SKIP_NIX_EVAL=1 (run full ./scripts/check.sh or nix develop --command ./scripts/check.sh)"
else
  if ! command -v nix >/dev/null 2>&1; then
    echo "FAIL: ruff/shellcheck/statix/mypy not on PATH and nix is unavailable to enter devShell" >&2
    exit 1
  fi
  export -f run_static_linters
  nix develop --command bash -euo pipefail -c 'run_static_linters'
fi

echo "[6/8] Evaluating aarch64-linux Pi NixOS configuration (batched scripts/nix-invariants.nix)..."
if [ "${SKIP_NIX_EVAL:-0}" = "1" ]; then
  echo "SKIP: nix eval skipped via SKIP_NIX_EVAL=1"
else
  NIX_EVAL_JSON_FILE="$(mktemp)"
  nix eval --json .#nixosConfigurations.pi.config \
    --apply "$(<scripts/nix-invariants.nix)" > "$NIX_EVAL_JSON_FILE"
  export PI_NIXOS_EVAL_JSON_FILE="$NIX_EVAL_JSON_FILE"
fi

echo "[7/8] Running unit, plugin, structural invariant, & harness eval suites..."
PYTEST_SUITES=(
  modules/hermes/plugins/dispatch-envelope-gate
  modules/hermes/plugins/advanced-delegation
  modules/hermes/plugins/local-supermemory
  modules/hermes/plugins/context-breaker
  tests
)
run_pytest_suites() {
  local suite
  for suite in "$@"; do
    echo "  -> pytest $suite"
    PYTHONDONTWRITEBYTECODE=1 \
      PYTHONPATH="${HERMES_AGENT_SRC}${PYTHONPATH:+:$PYTHONPATH}" \
      python3 -m pytest -p no:cacheprovider -q "$suite"
  done
}
if python3 -c "import pytest" >/dev/null 2>&1 && [ -n "${HERMES_AGENT_SRC:-}" ] && [ -d "$HERMES_AGENT_SRC" ]; then
  run_pytest_suites "${PYTEST_SUITES[@]}"
elif [ "${SKIP_NIX_EVAL:-0}" = "1" ]; then
  python3 -m unittest discover -s modules/hermes/plugins/context-breaker/tests -p 'test_*.py' -q
  python3 -m unittest discover -s tests -p 'test_*.py' -q
  echo "SKIP: full 4-plugin pytest suite skipped under SKIP_NIX_EVAL=1 (run full ./scripts/check.sh or nix develop --command ./scripts/check.sh)"
else
  if ! command -v nix >/dev/null 2>&1; then
    echo "FAIL: pytest + HERMES_AGENT_SRC not active and nix is unavailable to enter devShell" >&2
    exit 1
  fi
  export -f run_pytest_suites
  # shellcheck disable=SC2016
  nix develop --command bash -euo pipefail -c '
    test -n "${HERMES_AGENT_SRC:-}" && test -d "$HERMES_AGENT_SRC"
    run_pytest_suites "$@"
  ' _ "${PYTEST_SUITES[@]}"
fi

echo "[8/8] Verifying ADR D-47 & D-48 structural test parity..."
for req in \
  scripts/nix-invariants.nix \
  tests/test_nix_eval_invariants.py \
  tests/test_structural_invariants.py \
  tests/baselines/TRIAGE.md \
  tests/test_dr_and_build_verification.py \
  scripts/wsl/redactor_gate.py \
  tests/test_redactor_gate.py; do
  if [ ! -f "$req" ]; then
    echo "FAIL (D-47/D-48): Missing required structural/DR test artifact: $req" >&2
    exit 1
  fi
done

# [ratchet D-70] Supermemory watchdog HTTP 2xx probe, systemd-oomd anti-thrash guard, and host-manifest accuracy
if ! grep -Fq 'curl -fsS -m 5 -o /dev/null http://127.0.0.1:6767/' modules/watchdogs.nix; then
  echo "FAIL (D-70): modules/watchdogs.nix missing strict supermemory HTTP liveness probe on 127.0.0.1:6767" >&2
  exit 1
fi
if ! grep -Fq 'ManagedOOMMemoryPressure = "kill";' modules/memory.nix \
  || ! grep -Fq 'ManagedOOMMemoryPressureLimit = "75%";' modules/memory.nix \
  || ! grep -Fq 'enableSystemSlice = true;' hosts/pi/configuration.nix; then
  echo "FAIL (D-70): missing supermemory ManagedOOMMemoryPressure or systemd.oomd.enableSystemSlice = true" >&2
  exit 1
fi
# shellcheck disable=SC2016
if grep -Fq '(container: `drive-ai-memory`)' modules/hermes.nix \
  || ! grep -Fq 'unit: `supermemory.service`' modules/hermes.nix \
  || ! grep -Fq 'container-tag: `drive-ai-memory`' modules/hermes.nix; then
  echo "FAIL (D-70): modules/hermes.nix host-manifest.md must describe supermemory as unit: supermemory.service + container-tag: drive-ai-memory" >&2
  exit 1
fi

echo "ALL CHECKS PASSED."
