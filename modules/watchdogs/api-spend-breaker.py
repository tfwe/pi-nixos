#!/usr/bin/env python3
"""OpenRouter monthly spend ingestion, mode-file toggling, and rate-limited Telegram alerts."""

from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import http.client
import json
import os
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

DEFAULT_STATE_DIR = Path("/var/lib/hermes/state")
DEFAULT_WARN_USD = 7.0
DEFAULT_HARD_USD = 10.0
DEFAULT_MODE_NAME = "free-only-openrouter"
DEFAULT_OPENROUTER_URL = "https://openrouter.ai/api/v1/key"
DEFAULT_ALERT_COOLDOWN_SECS = 86_400

SPEND_FILENAME = "monthly-spend-usd.txt"
MODE_FILENAME = "spend-breaker-mode"
ALERT_STATE_FILENAME = "spend-breaker-alert-state.json"

_LEVEL_RANK = {"ok": 0, "warn": 1, "hard": 2}
_FREE_ROUTE_LIST = (
    "google/gemma-4-31b-it:free, "
    "particle-ai/particle-1:free, "
    "nvidia/nemotron-3-ultra-550b-a55b:free"
)


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    return float(raw)


def _read_credential(name: str) -> str:
    cred_dir = os.environ.get("CREDENTIALS_DIRECTORY", "").strip()
    if not cred_dir:
        return ""
    path = Path(cred_dir) / name
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def collect_openrouter_keys() -> list[str]:
    """Discover unique OpenRouter API keys from env and systemd LoadCredential."""
    candidates: list[str] = []
    env_key = os.environ.get("OPENROUTER_API_KEY", "").strip()
    if env_key:
        candidates.append(env_key)
    sm_key = _read_credential("supermemory_openai_api_key")
    if sm_key and sm_key.startswith("sk-or-"):
        candidates.append(sm_key)

    seen: set[str] = set()
    unique: list[str] = []
    for key in candidates:
        if key not in seen:
            seen.add(key)
            unique.append(key)
    return unique


def extract_monthly_spend(payload: Any) -> float:
    """Extract monthly USD spend from OpenRouter /api/v1/key JSON payload."""
    if not isinstance(payload, Mapping):
        raise ValueError("OpenRouter response JSON must be an object")
    data = payload.get("data")
    if not isinstance(data, Mapping):
        raise ValueError("OpenRouter response missing object 'data' field")
    if data.get("usage_monthly") is not None:
        return float(data["usage_monthly"]) + float(data.get("byok_usage_monthly") or 0.0)
    if data.get("usage") is not None:
        return float(data["usage"]) + float(data.get("byok_usage") or 0.0)
    raise ValueError("OpenRouter response 'data' missing usage_monthly and usage fields")


def fetch_openrouter_key_usage(
    api_key: str,
    *,
    url: str = DEFAULT_OPENROUTER_URL,
    timeout: int = 15,
) -> float:
    """Query OpenRouter /api/v1/key for one key without ever exposing the key in errors."""
    req = urllib.request.Request(  # noqa: S310  # internal https URL, explicit timeout
        url,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Accept": "application/json",
        },
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310  # internal https URL, explicit timeout
            raw = resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"OpenRouter API HTTP {exc.code}: {exc.reason}") from None
    except urllib.error.URLError as exc:
        raise RuntimeError(f"OpenRouter API connection error: {exc.reason}") from None
    except (OSError, http.client.HTTPException) as exc:
        raise RuntimeError(f"OpenRouter API I/O error: {exc}") from None

    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"OpenRouter API returned invalid JSON: {exc}") from None
    return extract_monthly_spend(payload)


def fetch_total_monthly_spend(
    keys: Sequence[str],
    *,
    url: str = DEFAULT_OPENROUTER_URL,
    timeout: int = 15,
) -> float:
    """Sum monthly USD spend across all unique OpenRouter keys."""
    total = 0.0
    for key in keys:
        total += fetch_openrouter_key_usage(key, url=url, timeout=timeout)
    return total


def _atomic_write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(path.parent),
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_path = fh.name
            fh.write(content)
            fh.flush()
        os.chmod(tmp_path, 0o640)
        os.replace(tmp_path, path)
    except Exception:
        if tmp_path is not None:
            with contextlib.suppress(OSError):
                os.unlink(tmp_path)
        raise


def _read_spend_file(path: Path) -> float:
    try:
        raw = path.read_text(encoding="utf-8").strip()
        return float(raw) if raw else 0.0
    except (OSError, ValueError):
        return 0.0


def classify_spend(spend: float, warn_usd: float, hard_usd: float) -> str:
    if spend >= hard_usd:
        return "hard"
    if spend >= warn_usd:
        return "warn"
    return "ok"


def _month_key(now: float) -> str:
    return dt.datetime.fromtimestamp(now, tz=dt.UTC).strftime("%Y-%m")


def _load_alert_state(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def should_send_alert(
    prev_state: Mapping[str, Any],
    level: str,
    *,
    now: float,
    cooldown_secs: int = DEFAULT_ALERT_COOLDOWN_SECS,
) -> bool:
    """Rate-limit Telegram alerts while alerting immediately on new month or escalation."""
    if level == "ok":
        return False
    cur_month = _month_key(now)
    if prev_state.get("month") != cur_month:
        return True
    prev_level = str(prev_state.get("level", "ok"))
    if _LEVEL_RANK.get(level, 0) > _LEVEL_RANK.get(prev_level, 0):
        return True
    last_ts = float(prev_state.get("last_alert_ts") or 0.0)
    return (now - last_ts) >= cooldown_secs


def send_telegram_alert(
    bot_token: str,
    chat_id: str,
    text: str,
    *,
    timeout: int = 15,
) -> None:
    """Send a zero-token Telegram alert without leaking the bot token on error."""
    endpoint = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    body = urllib.parse.urlencode({"chat_id": chat_id, "text": text}).encode("utf-8")
    req = urllib.request.Request(endpoint, data=body, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout):  # noqa: S310  # internal https URL, explicit timeout
            return
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"Telegram API HTTP {exc.code}: {exc.reason}") from None
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Telegram API connection error: {exc.reason}") from None
    except (OSError, http.client.HTTPException) as exc:
        raise RuntimeError(f"Telegram API I/O error: {exc}") from None


def _format_alert_message(
    level: str,
    spend: float,
    warn_usd: float,
    hard_usd: float,
    mode_name: str,
) -> str:
    if level == "hard":
        return (
            f"[api-spend-breaker] HARD BREAKER TRIPPED: monthly OpenRouter spend "
            f"${spend:.2f} >= ${hard_usd:.2f}. Enforcing mode={mode_name} "
            f"(free/local routes only)."
        )
    return (
        f"[api-spend-breaker] WARN: monthly OpenRouter spend ${spend:.2f} "
        f">= ${warn_usd:.2f} (hard breaker at ${hard_usd:.2f})."
    )


def evaluate_spend(
    spend: float,
    *,
    state_dir: Path,
    warn_usd: float = DEFAULT_WARN_USD,
    hard_usd: float = DEFAULT_HARD_USD,
    mode_name: str = DEFAULT_MODE_NAME,
    now: float | None = None,
    cooldown_secs: int = DEFAULT_ALERT_COOLDOWN_SECS,
    mutate_state: bool = True,
    bot_token: str = "",
    chat_id: str = "",
) -> tuple[str, bool, str]:
    """Apply threshold state transitions and send rate-limited Telegram alert if needed.

    Returns (level, alert_sent, summary_line).
    """
    now_ts = time.time() if now is None else now
    level = classify_spend(spend, warn_usd, hard_usd)
    mode_path = state_dir / MODE_FILENAME
    alert_state_path = state_dir / ALERT_STATE_FILENAME

    if mutate_state:
        if level == "hard":
            _atomic_write(mode_path, f"{mode_name}\n")
        elif mode_path.exists():
            mode_path.unlink()

    alert_sent = False
    if mutate_state:
        prev_state = _load_alert_state(alert_state_path)
        cur_month = _month_key(now_ts)
        if level == "ok":
            if prev_state.get("level") != "ok" or prev_state.get("month") != cur_month:
                _atomic_write(
                    alert_state_path,
                    json.dumps(
                        {
                            "month": cur_month,
                            "level": "ok",
                            "last_alert_ts": float(prev_state.get("last_alert_ts") or 0.0),
                            "last_spend_usd": round(spend, 4),
                        }
                    )
                    + "\n",
                )
        elif should_send_alert(prev_state, level, now=now_ts, cooldown_secs=cooldown_secs):
            if bot_token and chat_id:
                msg = _format_alert_message(level, spend, warn_usd, hard_usd, mode_name)
                send_telegram_alert(bot_token, chat_id, msg)
                alert_sent = True
                _atomic_write(
                    alert_state_path,
                    json.dumps(
                        {
                            "month": cur_month,
                            "level": level,
                            "last_alert_ts": now_ts,
                            "last_spend_usd": round(spend, 4),
                        }
                    )
                    + "\n",
                )
            else:
                print(
                    "api-spend-breaker: missing TELEGRAM_BOT_TOKEN or telegram_chat_id; skipping Telegram notify",
                    file=sys.stderr,
                )

    if level == "hard":
        summary = (
            f"HARD_BREAKER_TRIPPED (${spend:.2f} >= ${hard_usd:.2f}): "
            f"mode={mode_name} ({_FREE_ROUTE_LIST})"
        )
    elif level == "warn":
        summary = (
            f"WARN_THRESHOLD_REACHED (${spend:.2f} >= ${warn_usd:.2f}/mo; "
            f"hard breaker at ${hard_usd:.2f}/mo)"
        )
    else:
        summary = f"OK (${spend:.2f} < ${warn_usd:.2f}/mo)"

    return level, alert_sent, summary


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Ingest OpenRouter monthly spend and enforce $7 warn / $10 hard circuit breaker."
    )
    parser.add_argument("--dry-run-spend", type=float, default=None)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--no-fetch", action="store_true")
    parser.add_argument("--quiet", action="store_true")
    parser.add_argument("--state-dir", type=Path, default=DEFAULT_STATE_DIR)
    parser.add_argument("--warn-usd", type=float, default=_env_float("WARN_USD", DEFAULT_WARN_USD))
    parser.add_argument("--hard-usd", type=float, default=_env_float("HARD_USD", DEFAULT_HARD_USD))
    parser.add_argument(
        "--openrouter-url",
        default=os.environ.get("OPENROUTER_USAGE_URL", DEFAULT_OPENROUTER_URL),
    )
    parser.add_argument("--alert-cooldown-secs", type=int, default=DEFAULT_ALERT_COOLDOWN_SECS)
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None, *, now: float | None = None) -> int:
    args = parse_args(argv)
    state_dir: Path = args.state_dir
    spend_file = state_dir / SPEND_FILENAME
    mode_name = os.environ.get("SPEND_BREAKER_MODE_NAME", "").strip() or DEFAULT_MODE_NAME

    if args.dry_run_spend is not None:
        spend = float(args.dry_run_spend)
        mutate_state = False
    else:
        mutate_state = not args.dry_run
        keys = [] if args.no_fetch else collect_openrouter_keys()
        if keys:
            try:
                spend = fetch_total_monthly_spend(keys, url=args.openrouter_url)
            except RuntimeError as exc:
                print(f"ERROR: failed to ingest OpenRouter spend: {exc}", file=sys.stderr)
                return 1
            if mutate_state:
                _atomic_write(spend_file, f"{spend:.4f}\n")
        else:
            spend = _read_spend_file(spend_file)

    bot_token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip() or _read_credential("telegram_chat_id")

    try:
        level, _, summary = evaluate_spend(
            spend,
            state_dir=state_dir,
            warn_usd=args.warn_usd,
            hard_usd=args.hard_usd,
            mode_name=mode_name,
            now=now,
            cooldown_secs=args.alert_cooldown_secs,
            mutate_state=mutate_state,
            bot_token=bot_token,
            chat_id=chat_id,
        )
    except RuntimeError as exc:
        print(f"ERROR: spend-breaker alert failed: {exc}", file=sys.stderr)
        return 1

    if not args.quiet or level != "ok":
        print(summary)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
