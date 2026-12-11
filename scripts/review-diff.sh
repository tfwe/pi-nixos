#!/usr/bin/env bash
set -euo pipefail

REVIEW_DIFF_SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
export REVIEW_DIFF_SCRIPT_DIR
exec python3 "${REVIEW_DIFF_SCRIPT_DIR}/review_diff.py" "$@"
