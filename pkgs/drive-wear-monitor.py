#!/usr/bin/env python3
"""drive-wear-monitor — pure-stdlib SMART / write-rate checker for the Pi.

Pure standard library only: no third-party imports, no network access, and
no writes outside ``stateDir``. Designed as a systemd Type=oneshot unit
(``drive-wear-monitor.service``) driven by ``drive-wear-monitor.timer``;
threshold breaches exit 1 so ``watchdog-alert@drive-wear-monitor.service``
fires.

Config arrives via environment variables (rendered by the NixOS module):
    DRIVE_WEAR_SMARTCTL   smartctl binary path (default "smartctl")
    DRIVE_WEAR_DEVICE     device path, e.g. /dev/sda (empty -> skip SMART)
    DRIVE_WEAR_SAT        SAT transport hint, e.g. sntrealtek
    DRIVE_WEAR_PCT_MAX    percentage-used alert threshold (default 80)
    DRIVE_WEAR_TEMP_MAX   temperature alert threshold in C (default 70)
    DRIVE_WEAR_MMC_GB_MAX mmc write-rate alert threshold GB/day (default 2.0)
    DRIVE_WEAR_STATE_DIR  state directory (default /mnt/ssd/state/drive-wear-monitor)
    DRIVE_WEAR_HISTORY    history JSONL file (default <stateDir>/history.jsonl)
"""

import json
import os
import subprocess
import sys
import time

# Mirrors the Shared Contract defaults for services.drive-wear-monitor.
DEFAULTS = {
    "smartctl": "smartctl",
    "device": "/dev/sda",
    "sat": "sntrealtek",
    "pct_max": 80,
    "temp_max": 70,
    "mmc_gb_max": 2.0,
    "state_dir": "/mnt/ssd/state/drive-wear-monitor",
    "history_file": None,  # resolved to <state_dir>/history.jsonl
}

STATE_FILENAME = "state.json"


# --------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------

def _num(value):
    """Best-effort numeric coercion for SMART attribute values (tolerates
    strings like '82', '82 %', '34 Celsius'). Returns None when impossible."""
    if value is None:
        return None
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, (int, float)):
        return value
    text = str(value).strip()
    digits = ""
    negative = text.startswith("-")
    for ch in text:
        if ch.isdigit() or ch in ".":
            digits += ch
    if not digits:
        return None
    try:
        number = float(digits)
    except ValueError:
        return None
    return -number if negative else number


def _cfg_get(cfg, name, default):
    """Config accessor tolerant of dicts and attribute-style config objects."""
    if cfg is None:
        return default
    if isinstance(cfg, dict):
        value = cfg.get(name, default)
    else:
        value = getattr(cfg, name, default)
    return default if value is None else value


class Config:
    """Attribute-style config object seeded from DEFAULTS."""

    def __init__(self, **overrides):
        for key, value in DEFAULTS.items():
            setattr(self, key, value)
        for key, value in overrides.items():
            if value is not None:
                setattr(self, key, value)


# --------------------------------------------------------------------------
# State / sysfs readers (never raise)
# --------------------------------------------------------------------------

def read_kbytes(path):
    """Return cumulative written kbytes from a sysfs stat file, or None.

    Never raises: a missing/unreadable file simply yields None."""
    try:
        with open(path, encoding="utf-8") as fh:
            fields = fh.read().split()
        # stat field 7 (0-indexed 6) is sectors written (512-byte sectors).
        sectors = int(fields[6])
        return (sectors * 512) // 1024
    except Exception:
        return None


def load_state(path):
    """Load a JSON state file; returns None when missing or corrupt."""
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def save_state(path, state):
    """Write JSON state, creating parent dirs best-effort. Never raises."""
    try:
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(state, fh, separators=(",", ":"))
            fh.write("\n")
    except Exception:  # noqa: S110  # best-effort; failure must not crash caller
        pass


def collect_kbytes(devices):
    """Snapshot kbytes for each device name (and its partitions) under
    /sys/block. Devices without readable stats are omitted."""
    out = {}
    block_root = "/sys/block"
    try:
        names = sorted(os.listdir(block_root))
    except Exception:
        names = list(devices)
    for name in names:
        try:
            value = read_kbytes(os.path.join(block_root, name, "stat"))
            if value is not None:
                out[name] = value
        except Exception:  # noqa: S112  # best-effort; failure must not crash caller
            continue
        try:
            for part in sorted(os.listdir(os.path.join(block_root, name))):
                value = read_kbytes(os.path.join(block_root, name, part, "stat"))
                if value is not None:
                    out[part] = value
        except Exception:  # noqa: S112  # best-effort; failure must not crash caller
            continue
    return out


# --------------------------------------------------------------------------
# SMART parsing
# --------------------------------------------------------------------------

# name substring -> record key. Order matters: threshold before spare.
_ATTR_MAP = [
    ("percentage used", "percentage_used"),
    ("available spare threshold", "available_spare_threshold"),
    ("available spare", "available_spare"),
    ("media and data integrity errors", "media_errors"),
    ("media errors", "media_errors"),
    ("unsafe shutdowns", "unsafe_shutdowns"),
    ("data units written", "data_units_written"),
    ("critical warning", "critical_warning"),
    ("temperature", "temperature"),
]


def _extract_attributes(smart_json):
    """Yield attribute dicts from either 'nvme_attributes' or 'attributes'
    list shapes (plus the SATA 'ata_smart_attributes.table' shape)."""
    if not isinstance(smart_json, dict):
        return []
    for key in ("nvme_attributes", "attributes"):
        attrs = smart_json.get(key)
        if isinstance(attrs, list):
            return [a for a in attrs if isinstance(a, dict)]
    ata = smart_json.get("ata_smart_attributes")
    if isinstance(ata, dict) and isinstance(ata.get("table"), list):
        return [a for a in ata["table"] if isinstance(a, dict)]
    return []


def parse_smart(text):
    """Parse smartctl --json output into the flat NVMe-style record dict.

    Tolerates both 'nvme_attributes' and 'attributes' list shapes and matches
    attributes by name or id. Missing/unparseable input yields {}."""
    if isinstance(text, dict):
        data = text
    else:
        try:
            data = json.loads(text)
        except Exception:
            return {}
    if not isinstance(data, dict):
        return {}

    record = {}
    for attr in _extract_attributes(data):
        name = str(attr.get("name", "")).lower()
        raw_value = attr.get("value", attr.get("raw", {}).get("value")
                                if isinstance(attr.get("raw"), dict) else None)
        for needle, key in _ATTR_MAP:
            if key in record:
                continue
            if needle in name:
                num = _num(raw_value)
                if num is not None:
                    record[key] = num
    return record


# --------------------------------------------------------------------------
# Evaluation (pure — no I/O)
# --------------------------------------------------------------------------

def evaluate(smart_json, kbytes, prev, cfg):
    """Apply thresholds and return (alerts, record).

    smart_json: parsed SMART dict (or raw text/json — parsed best-effort).
    kbytes:     {device: cumulative written kbytes}.
    prev:       previous state dict or None ({ts, unsafe_shutdowns, kbytes}).
    cfg:        Config/dict with pct_max, temp_max, mmc_gb_max.
    """
    smart = parse_smart(smart_json) if not isinstance(smart_json, dict) else smart_json
    kbytes = kbytes if isinstance(kbytes, dict) else {}
    prev = prev if isinstance(prev, dict) else {}
    ts = int(time.time())

    pct_max = _cfg_get(cfg, "pct_max", DEFAULTS["pct_max"])
    temp_max = _cfg_get(cfg, "temp_max", DEFAULTS["temp_max"])
    mmc_gb_max = _cfg_get(cfg, "mmc_gb_max", DEFAULTS["mmc_gb_max"])

    alerts = []

    critical_warning = smart.get("critical_warning")
    if critical_warning is not None and critical_warning != 0:
        alerts.append(f"critical_warning={critical_warning} "
                      "(non-zero NVMe critical warning)")

    media_errors = smart.get("media_errors")
    if media_errors is not None and media_errors > 0:
        alerts.append(f"media_errors={media_errors} "
                      "(media/data-integrity errors present)")

    percentage_used = smart.get("percentage_used")
    if percentage_used is not None and percentage_used >= pct_max:
        alerts.append(f"percentage_used={percentage_used} >= {pct_max} (life used)")

    spare = smart.get("available_spare")
    spare_threshold = smart.get("available_spare_threshold")
    if spare is not None and spare_threshold is not None \
            and spare <= spare_threshold:
        alerts.append(f"available_spare={spare} "
                      f"<= available_spare_threshold={spare_threshold}")

    temperature = smart.get("temperature")
    if temperature is not None and temperature >= temp_max:
        alerts.append(f"temperature={temperature} C >= {temp_max} C")

    unsafe = smart.get("unsafe_shutdowns")
    if unsafe is not None:
        prev_unsafe = prev.get("unsafe_shutdowns")
        if prev_unsafe is not None and unsafe > prev_unsafe:
            alerts.append(f"unsafe_shutdowns increased {prev_unsafe} -> {unsafe}")

    prev_kbytes = prev.get("kbytes") if isinstance(prev.get("kbytes"), dict) else {}
    prev_ts = prev.get("ts")
    if prev_ts is not None and prev_kbytes:
        days = max(1, (ts - float(prev_ts)) / 86400.0)
        for device, cur in sorted(kbytes.items()):
            if not device.startswith("mmcblk"):
                continue
            if device not in prev_kbytes:
                continue
            delta = cur - prev_kbytes[device]
            if delta <= 0:
                continue
            gb_per_day = (delta / 1024.0 / 1024.0) / days
            if gb_per_day > mmc_gb_max:
                alerts.append(f"mmc {device} write rate {gb_per_day:.2f} "
                              f"GB/day > {mmc_gb_max:.2f}")

    nvme_record = {
        "percentage_used": smart.get("percentage_used"),
        "available_spare": smart.get("available_spare"),
        "available_spare_threshold": smart.get("available_spare_threshold"),
        "temperature": smart.get("temperature"),
        "media_errors": smart.get("media_errors"),
        "critical_warning": smart.get("critical_warning"),
        "unsafe_shutdowns": unsafe,
        "data_units_written": smart.get("data_units_written"),
    }
    writes_gb = {
        device: round(value / 1024.0 / 1024.0, 3)
        for device, value in sorted(kbytes.items())
    }
    record = {
        "ts": ts,
        "date": time.strftime("%Y-%m-%d", time.localtime(ts)),
        "nvme": nvme_record,
        "writes_gb": writes_gb,
        "alerts": alerts,
    }
    return alerts, record


# --------------------------------------------------------------------------
# Best-effort top writer
# --------------------------------------------------------------------------

def top_writer():
    """One-line string naming the current top write consumer, or
    'unavailable'. Never raises."""
    try:
        proc = subprocess.run(
            ["systemd-cgtop", "-b", "-n", "1", "--order=write"],  # noqa: S607  # fixed system binary resolved on PATH
            capture_output=True, text=True, timeout=30,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return "unavailable"
        for line in proc.stdout.splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith(("/", "─", "Load", "User")) \
                    or stripped.lower().startswith("path"):
                continue
            return stripped.split()[0]
        return "unavailable"
    except Exception:
        return "unavailable"


# --------------------------------------------------------------------------
# Thin main()
# --------------------------------------------------------------------------

def _env_int(name, default):
    try:
        return int(os.environ.get(name, "").strip() or default)
    except (TypeError, ValueError):
        return default


def _env_float(name, default):
    try:
        return float(os.environ.get(name, "").strip() or default)
    except (TypeError, ValueError):
        return default


def run_smartctl(cfg):
    """Invoke smartctl --json; returns {} on any failure or absent device."""
    device = (os.environ.get("DRIVE_WEAR_DEVICE", "") or "").strip()
    if not device or not os.path.exists(device):
        return {}
    binary = (os.environ.get("DRIVE_WEAR_SMARTCTL", "") or "").strip() \
        or cfg.smartctl
    sat = (os.environ.get("DRIVE_WEAR_SAT", "") or "").strip()
    cmd = [binary, "--json", "--nocheck", "-a"]
    if sat:
        cmd += ["-d", sat]
    cmd.append(device)
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120)  # noqa: S603  # fixed binary, list args, shell=False
        return parse_smart(proc.stdout)
    except Exception:
        return {}


def main():
    state_dir = (os.environ.get("DRIVE_WEAR_STATE_DIR", "") or "").strip() \
        or DEFAULTS["state_dir"]
    history_file = (os.environ.get("DRIVE_WEAR_HISTORY", "") or "").strip() \
        or os.path.join(state_dir, DEFAULTS["history_file"]
                         or "history.jsonl")
    cfg = Config(
        smartctl=os.environ.get("DRIVE_WEAR_SMARTCTL") or DEFAULTS["smartctl"],
        device=os.environ.get("DRIVE_WEAR_DEVICE") or DEFAULTS["device"],
        sat=os.environ.get("DRIVE_WEAR_SAT") or DEFAULTS["sat"],
        pct_max=_env_int("DRIVE_WEAR_PCT_MAX", DEFAULTS["pct_max"]),
        temp_max=_env_int("DRIVE_WEAR_TEMP_MAX", DEFAULTS["temp_max"]),
        mmc_gb_max=_env_float("DRIVE_WEAR_MMC_GB_MAX", DEFAULTS["mmc_gb_max"]),
        state_dir=state_dir,
    )

    smart = run_smartctl(cfg)
    kbytes = collect_kbytes(())

    state_path = os.path.join(state_dir, STATE_FILENAME)
    prev = load_state(state_path)

    alerts, record = evaluate(smart, kbytes, prev, cfg)

    # Persist state best-effort.
    save_state(state_path, {
        "ts": record["ts"],
        "unsafe_shutdowns": record["nvme"]["unsafe_shutdowns"]
        if record["nvme"]["unsafe_shutdowns"] is not None
        else (prev.get("unsafe_shutdowns") if prev else 0),
        "kbytes": kbytes,
    })

    # History JSONL only when the state dir is a mounted dir or writable.
    mounted = False
    try:
        mounted = os.path.ismount("/mnt/ssd")
    except Exception:
        mounted = False
    writable = os.path.isdir(state_dir) and os.access(state_dir, os.W_OK)
    if mounted or writable:
        try:
            os.makedirs(state_dir, exist_ok=True)
            with open(history_file, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, separators=(",", ":")))
                fh.write("\n")
        except Exception:  # noqa: S110  # degraded skip: stay healthy
            pass

    writer = top_writer()
    device = cfg.device
    pct = record["nvme"]["percentage_used"]
    temp = record["nvme"]["temperature"]
    print(f"drive-wear-monitor: device={device} pct_used={pct} temp={temp} "
          f"top_writer={writer} alerts={len(alerts)}")
    if alerts:
        for alert in alerts:
            print(f"ALERT: {alert}", file=sys.stderr)
        sys.exit(1)
    sys.exit(0)


if __name__ == "__main__":
    main()
