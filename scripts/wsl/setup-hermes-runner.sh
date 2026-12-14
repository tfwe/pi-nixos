#!/usr/bin/env bash
# Idempotent WSL2 host setup & live boundary verifier for Issue #5 (ADR D-41) & ADR D-59.
# Usage:
#   sudo ./scripts/wsl/setup-hermes-runner.sh --install [--pubkey "<ssh-ed25519 ...>"] [--agy-exe "<path>"] [--agy-run "<path>"]
#   sudo ./scripts/wsl/setup-hermes-runner.sh --verify
set -euo pipefail

RUNNER_USER="hermes-runner"
ADMIN_USER="${SUDO_USER:-carlo}"
REPO_URL="https://github.com/tfwe/pi-nixos.git"
RUNNER_GIT_NAME="${RUNNER_GIT_NAME:-Hermes Runner}"
RUNNER_GIT_EMAIL="${RUNNER_GIT_EMAIL:-hermes-runner@users.noreply.github.com}"
DISPATCH_DST="/usr/local/bin/hermes-wsl-dispatch"
STAGED_CODER_DST="/usr/local/bin/staged-coder"
AGY_RUN_DST="/usr/local/bin/agy-run"
STAGED_ENV_DIR="/etc/hermes-runner"
STAGED_ENV_FILE="$STAGED_ENV_DIR/staged-coder.env"
SSHD_DROPIN_DST="/etc/ssh/sshd_config.d/90-hermes-runner.conf"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

MODE=""
PUBKEY=""
AGY_EXE=""
AGY_RUN_SRC=""

while [[ "$#" -gt 0 ]]; do
  case "$1" in
    --install) MODE="install"; shift ;;
    --verify) MODE="verify"; shift ;;
    --pubkey) PUBKEY="${2:-}"; shift 2 ;;
    --agy-exe) AGY_EXE="${2:-}"; shift 2 ;;
    --agy-run) AGY_RUN_SRC="${2:-}"; shift 2 ;;
    -h|--help)
      sed -n '2,6p' "$0"
      exit 0
      ;;
    *)
      echo "Unknown argument: $1" >&2
      exit 2
      ;;
  esac
done

if [[ -z "$MODE" ]]; then
  echo "Specify --install or --verify" >&2
  exit 2
fi

if [[ "$EUID" -ne 0 ]]; then
  echo "ERROR: Run with sudo." >&2
  exit 1
fi

install_runner() {
  if ! id -u "$RUNNER_USER" >/dev/null 2>&1; then
    echo "==> Creating unprivileged user '$RUNNER_USER'..."
    useradd --create-home --home-dir "/home/$RUNNER_USER" --shell /bin/bash "$RUNNER_USER"
  fi
  # OpenSSH executes ForceCommand via $SHELL -c; '*' disables password login without locking pubkey auth.
  usermod --shell /bin/bash --password '*' "$RUNNER_USER"

  echo "==> Ensuring '$RUNNER_USER' has no privileged group memberships..."
  gpasswd -d "$RUNNER_USER" sudo 2>/dev/null || true
  gpasswd -d "$RUNNER_USER" adm 2>/dev/null || true
  gpasswd -d "$RUNNER_USER" docker 2>/dev/null || true

  echo "==> Locking down /home/$ADMIN_USER and credential directories (0700)..."
  chmod 0700 "/home/$ADMIN_USER"
  for cred_dir in ".ssh" ".config/sops" ".config/gh"; do
    if [[ -d "/home/$ADMIN_USER/$cred_dir" ]]; then
      chmod 0700 "/home/$ADMIN_USER/$cred_dir"
    fi
  done

  echo "==> Installing root-owned ForceCommand dispatcher & staged-coder at /usr/local/bin..."
  install -o root -g root -m 0755 "$SCRIPT_DIR/hermes-wsl-dispatch.py" "$DISPATCH_DST"
  install -o root -g root -m 0644 "$SCRIPT_DIR/redactor_gate.py" "$(dirname "$DISPATCH_DST")/redactor_gate.py"
  install -o root -g root -m 0755 "$SCRIPT_DIR/staged_coder_chunks.py" "$(dirname "$DISPATCH_DST")/staged_coder_chunks.py"
  install -o root -g root -m 0755 "$SCRIPT_DIR/staged_coder_planner.py" "$(dirname "$DISPATCH_DST")/staged_coder_planner.py"
  install -o root -g root -m 0755 "$SCRIPT_DIR/staged_coder_pr_body.py" "$(dirname "$DISPATCH_DST")/staged_coder_pr_body.py"
  install -o root -g root -m 0755 "$SCRIPT_DIR/staged-coder.sh" "$STAGED_CODER_DST"

  if [[ -z "$AGY_RUN_SRC" ]] && [[ -x "/home/$ADMIN_USER/bin/agy-run" ]]; then
    AGY_RUN_SRC="/home/$ADMIN_USER/bin/agy-run"
  fi
  if [[ -n "$AGY_RUN_SRC" ]]; then
    if [[ ! -r "$AGY_RUN_SRC" ]]; then
      echo "ERROR: --agy-run source not readable: $AGY_RUN_SRC" >&2
      exit 2
    fi
    echo "==> Installing root-owned agy-run wrapper at $AGY_RUN_DST..."
    install -o root -g root -m 0755 "$AGY_RUN_SRC" "$AGY_RUN_DST"
  fi

  if [[ -n "$AGY_EXE" ]]; then
    if [[ ! -x "$AGY_EXE" ]]; then
      echo "ERROR: --agy-exe is not executable: $AGY_EXE" >&2
      exit 2
    fi
    echo "==> Writing host-local staged-coder env at $STAGED_ENV_FILE..."
    install -d -o root -g root -m 0755 "$STAGED_ENV_DIR"
    {
      printf 'STAGED_CODER_AGY_BIN=%q\n' "$AGY_EXE"
      printf 'STAGED_CODER_AGY_RUN=%q\n' "$AGY_RUN_DST"
    } > "$STAGED_ENV_FILE"
    chown root:root "$STAGED_ENV_FILE"
    chmod 0644 "$STAGED_ENV_FILE"
  fi

  echo "==> Installing sshd drop-in at $SSHD_DROPIN_DST..."
  install -o root -g root -m 0644 "$SCRIPT_DIR/90-hermes-runner.conf" "$SSHD_DROPIN_DST"
  sshd -t

  if [[ -n "$PUBKEY" ]]; then
    local clean_pubkey
    clean_pubkey="$(printf '%s\n' "$PUBKEY" | awk '{
      for (i = 1; i <= NF; i++) {
        if ($i ~ /^(ssh-|ecdsa-sha2-|sk-ssh-|sk-ecdsa-)/) {
          out = $i
          for (j = i + 1; j <= NF; j++) out = out " " $j
          print out
          exit
        }
      }
    }')"
    if [[ -z "$clean_pubkey" ]]; then
      echo "ERROR: --pubkey does not contain a valid SSH public key." >&2
      exit 2
    fi

    echo "==> Authorizing restricted key in /home/$RUNNER_USER/.ssh/authorized_keys..."
    install -d -o "$RUNNER_USER" -g "$RUNNER_USER" -m 0700 "/home/$RUNNER_USER/.ssh"
    printf 'command="%s",restrict %s\n' "$DISPATCH_DST" "$clean_pubkey" > "/home/$RUNNER_USER/.ssh/authorized_keys"
    chown "$RUNNER_USER:$RUNNER_USER" "/home/$RUNNER_USER/.ssh/authorized_keys"
    chmod 0600 "/home/$RUNNER_USER/.ssh/authorized_keys"
    ssh-keygen -lf "/home/$RUNNER_USER/.ssh/authorized_keys" >/dev/null

    if [[ -f "/home/$ADMIN_USER/.ssh/authorized_keys" ]]; then
      echo "==> Removing hermes@pi-wsl from /home/$ADMIN_USER/.ssh/authorized_keys..."
      grep -v 'hermes@pi-wsl' "/home/$ADMIN_USER/.ssh/authorized_keys" > "/home/$ADMIN_USER/.ssh/authorized_keys.tmp" || true
      mv "/home/$ADMIN_USER/.ssh/authorized_keys.tmp" "/home/$ADMIN_USER/.ssh/authorized_keys"
      chown "$ADMIN_USER:$ADMIN_USER" "/home/$ADMIN_USER/.ssh/authorized_keys"
      chmod 0600 "/home/$ADMIN_USER/.ssh/authorized_keys"
    fi
  fi

  if [[ ! -d "/home/$RUNNER_USER/pi-nixos/.git" ]]; then
    echo "==> Cloning $REPO_URL into /home/$RUNNER_USER/pi-nixos..."
    su -s /bin/bash - "$RUNNER_USER" -c "git clone '$REPO_URL' /home/$RUNNER_USER/pi-nixos"
  fi

  echo "==> Configuring repo-local git identity for '$RUNNER_USER'..."
  su -s /bin/bash - "$RUNNER_USER" -c \
    "git -C /home/$RUNNER_USER/pi-nixos config user.name '$RUNNER_GIT_NAME' && git -C /home/$RUNNER_USER/pi-nixos config user.email '$RUNNER_GIT_EMAIL'"

  echo "==> Configuring WSL2 Plan9 traversal on /home/$RUNNER_USER/pi-nixos for $ADMIN_USER (agy.exe cwd)..."
  for runner_priv_dir in ".ssh" ".config" ".local" ".cache"; do
    if [[ -d "/home/$RUNNER_USER/$runner_priv_dir" ]]; then
      chmod 0700 "/home/$RUNNER_USER/$runner_priv_dir"
    fi
  done
  # Group-readable home dir for WSL2 Plan9 path resolution (agy.exe EvalSymlinks needs r-x on parent);
  # .ssh/.config/.local/.cache stay strictly 0700 hermes-runner:hermes-runner.
  chgrp "$ADMIN_USER" "/home/$RUNNER_USER"
  chmod 0750 "/home/$RUNNER_USER"
  if command -v setfacl >/dev/null 2>&1; then
    setfacl -R -m "u:${ADMIN_USER}:rwX" "/home/$RUNNER_USER/pi-nixos"
    setfacl -R -d -m "u:${ADMIN_USER}:rwX" "/home/$RUNNER_USER/pi-nixos"
    # Defense-in-depth (ADR D-41): keep .git read-only for Plan9/agy.exe (git runs as hermes-runner).
    setfacl -R -m "u:${ADMIN_USER}:r-X" "/home/$RUNNER_USER/pi-nixos/.git"
    setfacl -R -d -m "u:${ADMIN_USER}:r-X" "/home/$RUNNER_USER/pi-nixos/.git"
  else
    chgrp -R "$ADMIN_USER" "/home/$RUNNER_USER/pi-nixos"
    chmod -R g+rwX "/home/$RUNNER_USER/pi-nixos"
    find "/home/$RUNNER_USER/pi-nixos" -type d -exec chmod g+s {} +
    chmod -R g-w "/home/$RUNNER_USER/pi-nixos/.git"
  fi

  echo "==> Reloading sshd..."
  systemctl reload ssh 2>/dev/null || service ssh reload 2>/dev/null || true
  echo "OK: hermes-runner installed. Next: configure a fine-grained repo-only PAT for '$RUNNER_USER' if PR creation is desired."
}

verify_runner() {
  echo "==> Verifying Issue #5 (ADR D-41) & ADR D-59 trust boundary on WSL2..."
  local failures=0

  if id -nG "$RUNNER_USER" | grep -qwE 'sudo|wheel|adm|docker'; then
    echo "FAIL: $RUNNER_USER is in a privileged group" >&2
    failures=$((failures + 1))
  else
    echo "PASS: $RUNNER_USER has no privileged group memberships"
  fi

  if su -s /bin/bash - "$RUNNER_USER" -c "test -r /home/$ADMIN_USER/.config/sops/age/keys.txt" 2>/dev/null; then
    echo "FAIL: $RUNNER_USER can read /home/$ADMIN_USER/.config/sops/age/keys.txt" >&2
    failures=$((failures + 1))
  else
    echo "PASS: $RUNNER_USER denied read access to $ADMIN_USER SOPS age key"
  fi

  local rc=0
  su -s /bin/bash - "$RUNNER_USER" -c "SSH_ORIGINAL_COMMAND='bash -ls' $DISPATCH_DST" >/dev/null 2>&1 || rc=$?
  if [[ "$rc" -eq 126 ]]; then
    echo "PASS: ForceCommand dispatcher rejected 'bash -ls' with exit 126"
  else
    echo "FAIL: Expected exit 126 for 'bash -ls', got $rc" >&2
    failures=$((failures + 1))
  fi

  if [[ -f "/home/$ADMIN_USER/.ssh/authorized_keys" ]] && grep -q 'hermes@pi-wsl' "/home/$ADMIN_USER/.ssh/authorized_keys"; then
    echo "FAIL: hermes@pi-wsl still present in /home/$ADMIN_USER/.ssh/authorized_keys" >&2
    failures=$((failures + 1))
  else
    echo "PASS: hermes@pi-wsl absent from $ADMIN_USER authorized_keys"
  fi

  if ssh-keygen -lf "/home/$RUNNER_USER/.ssh/authorized_keys" >/dev/null 2>&1; then
    echo "PASS: /home/$RUNNER_USER/.ssh/authorized_keys parses cleanly with ssh-keygen"
  else
    echo "FAIL: /home/$RUNNER_USER/.ssh/authorized_keys failed ssh-keygen validation" >&2
    failures=$((failures + 1))
  fi

  if su -s /bin/bash - "$RUNNER_USER" -c "test -r /home/$ADMIN_USER/.config/gh/hosts.yml" 2>/dev/null; then
    echo "FAIL: $RUNNER_USER can read /home/$ADMIN_USER/.config/gh/hosts.yml" >&2
    failures=$((failures + 1))
  else
    echo "PASS: $RUNNER_USER denied read access to $ADMIN_USER gh credentials"
  fi

  local git_name git_email
  git_name="$(su -s /bin/bash - "$RUNNER_USER" -c "git -C /home/$RUNNER_USER/pi-nixos config --get user.name" 2>/dev/null || true)"
  git_email="$(su -s /bin/bash - "$RUNNER_USER" -c "git -C /home/$RUNNER_USER/pi-nixos config --get user.email" 2>/dev/null || true)"
  if [[ -n "$git_name" && -n "$git_email" ]]; then
    echo "PASS: repo-local git identity configured ($git_name <$git_email>)"
  else
    echo "FAIL: repo-local git user.name or user.email missing in /home/$RUNNER_USER/pi-nixos" >&2
    failures=$((failures + 1))
  fi

  if [[ -x "/usr/bin/gh" ]]; then
    echo "PASS: system-wide /usr/bin/gh is executable"
  else
    echo "FAIL: /usr/bin/gh missing or not executable (install gh system-wide)" >&2
    failures=$((failures + 1))
  fi

  if su -s /bin/bash - "$RUNNER_USER" -c "/usr/bin/gh auth status >/dev/null 2>&1"; then
    echo "PASS: $RUNNER_USER gh auth status is healthy"
  else
    echo "FAIL: $RUNNER_USER gh auth status failed" >&2
    failures=$((failures + 1))
  fi

  if [[ -x "$STAGED_CODER_DST" ]]; then
    echo "PASS: $STAGED_CODER_DST is installed and executable"
  else
    echo "FAIL: $STAGED_CODER_DST missing or not executable" >&2
    failures=$((failures + 1))
  fi

  if su -s /bin/bash - "$RUNNER_USER" -c "PATH=/nix/var/nix/profiles/default/bin:/usr/local/bin:/usr/bin:/bin command -v nix >/dev/null 2>&1"; then
    echo "PASS: $RUNNER_USER can resolve nix on PATH"
  else
    echo "FAIL: $RUNNER_USER cannot resolve nix" >&2
    failures=$((failures + 1))
  fi

  if [[ -r "$STAGED_ENV_FILE" ]]; then
    if su -s /bin/bash - "$RUNNER_USER" -c "source '$STAGED_ENV_FILE' && test -x \"\$STAGED_CODER_AGY_BIN\" && test -x \"\$STAGED_CODER_AGY_RUN\""; then
      echo "PASS: $RUNNER_USER can execute configured agy-run and agy binary"
    else
      echo "FAIL: $RUNNER_USER cannot execute STAGED_CODER_AGY_BIN or STAGED_CODER_AGY_RUN from $STAGED_ENV_FILE" >&2
      failures=$((failures + 1))
    fi
  else
    echo "INFO: $STAGED_ENV_FILE not present (pass --agy-exe during --install to enable staged-run)"
  fi

  if su -s /bin/bash - "$ADMIN_USER" -c "test -r /home/$RUNNER_USER && test -r /home/$RUNNER_USER/pi-nixos/.git/HEAD && test -w /home/$RUNNER_USER/pi-nixos && ! test -w /home/$RUNNER_USER/pi-nixos/.git/config" 2>/dev/null; then
    echo "PASS: $ADMIN_USER can traverse /home/$RUNNER_USER and access /home/$RUNNER_USER/pi-nixos (WSL2 Plan9; .git read-only)"
  else
    echo "FAIL: $ADMIN_USER Plan9 permissions on /home/$RUNNER_USER/pi-nixos are invalid (expect working tree rw, .git ro)" >&2
    failures=$((failures + 1))
  fi

  if [[ "$failures" -gt 0 ]]; then
    echo "VERIFY FAILED ($failures issue(s))" >&2
    exit 1
  fi
  echo "VERIFY PASSED: all WSL2 custody-boundary checks green."
}

if [[ "$MODE" == "install" ]]; then
  install_runner
else
  verify_runner
fi
