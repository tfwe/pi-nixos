"""Hermetic pytest suite for ``pkgs/drive-wear-monitor.py``.

Loads the module by path via ``importlib.util.spec_from_file_location``
(the pkgs dir is not a package), so no installation is required. Every
test is hermetic:

* SMART input comes from committed JSON fixtures under
  ``tests/fixtures/drive_wear/`` -- never from a real ``/dev`` device.
* ``collect_kbytes`` / ``os.path.ismount`` / ``top_writer`` are
  monkeypatched in the ``main()`` test so real ``/sys`` and
  ``systemd-cgtop`` are never touched.
* All state/history files live under pytest ``tmp_path``.

Exit-code contract under test: 0 = healthy (record appended or
degraded-skip), 1 = threshold breach (alerts on stderr ->
``watchdog-alert@drive-wear-monitor.service``).
"""

import importlib.util
import re
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT_PATH = REPO_ROOT / "pkgs" / "drive-wear-monitor.py"
FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures" / "drive_wear"


def _load_module():
    """Import pkgs/drive-wear-monitor.py by path (hyphen in filename)."""
    spec = importlib.util.spec_from_file_location("drive_wear_monitor", SCRIPT_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def dwm():
    return _load_module()


@pytest.fixture()
def cfg(dwm):
    """Contract defaults: pct 80, temp 70 C, mmc 2.0 GB/day."""
    return dwm.Config(pct_max=80, temp_max=70, mmc_gb_max=2.0)


def fixture_text(name):
    """Raw smartctl-style fixture text (parsed by the module's parse_smart)."""
    return (FIXTURE_DIR / name).read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# (1) Healthy drive -> no alerts, full history record
# ---------------------------------------------------------------------------

def test_healthy_yields_no_alerts_and_full_record(dwm, cfg):
    alerts, record = dwm.evaluate(fixture_text("healthy.json"), {}, None, cfg)

    assert alerts == []
    assert record["alerts"] == []
    assert isinstance(record["ts"], int)
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", record["date"])

    nvme = record["nvme"]
    assert nvme["percentage_used"] == 16
    assert nvme["available_spare"] == 100
    assert nvme["available_spare_threshold"] == 10
    assert nvme["temperature"] == 30
    assert nvme["media_errors"] == 0
    assert nvme["critical_warning"] == 0
    assert nvme["unsafe_shutdowns"] == 304
    assert nvme["data_units_written"] == 987654
    assert record["writes_gb"] == {}


# ---------------------------------------------------------------------------
# (2) Breached drive -> one alert per breached field
# ---------------------------------------------------------------------------

def test_breach_alerts_cover_all_thresholds(dwm, cfg):
    alerts, record = dwm.evaluate(fixture_text("breach.json"), {}, None, cfg)

    joined = "\n".join(alerts)
    for needle in ("percentage_used", "available_spare", "temperature",
                   "media_errors", "critical_warning"):
        assert needle in joined, f"missing alert for {needle}"
    # Exactly the five breached fields: no mmc/unsafeShutdown noise.
    assert len(alerts) == 5
    assert not any("unsafe_shutdowns" in a for a in alerts)
    assert not any("mmc" in a for a in alerts)

    nvme = record["nvme"]
    assert nvme["percentage_used"] == 85
    assert nvme["available_spare"] == 5
    assert nvme["available_spare_threshold"] == 10
    assert nvme["temperature"] == 75
    assert nvme["media_errors"] == 2
    assert nvme["critical_warning"] == 1


# ---------------------------------------------------------------------------
# (3) Unsafe-shutdown jump vs previous state -> exactly one alert
# ---------------------------------------------------------------------------

def test_unsafe_shutdown_jump_emits_single_alert(dwm, cfg):
    prev = {"ts": int(time.time()) - 86400,
            "unsafe_shutdowns": 304,
            "kbytes": {}}
    alerts, record = dwm.evaluate(fixture_text("unsafe_shutdown.json"),
                                  {}, prev, cfg)

    assert len(alerts) == 1
    assert "unsafe_shutdowns" in alerts[0]
    assert "304 -> 320" in alerts[0]
    assert record["nvme"]["unsafe_shutdowns"] == 320


def test_no_unsafe_shutdown_alert_without_previous_state(dwm, cfg):
    # First run (no prev state) must not alert on the absolute counter.
    alerts, _ = dwm.evaluate(fixture_text("healthy.json"), {}, None, cfg)
    assert not any("unsafe_shutdowns" in a for a in alerts)


# ---------------------------------------------------------------------------
# (4) Missing device (smart_json=None) -> no alerts, no exception
# ---------------------------------------------------------------------------

def test_missing_device_yields_no_alerts(dwm, cfg):
    alerts, record = dwm.evaluate(None, {}, None, cfg)

    assert alerts == []
    assert record["alerts"] == []
    assert all(record["nvme"][key] is None for key in record["nvme"])


# ---------------------------------------------------------------------------
# (5) mmc write rate: 3.0 GB/day alerts, 1.0 GB/day silent
# ---------------------------------------------------------------------------

def test_mmc_write_rate_above_threshold_alerts(dwm, cfg):
    now = int(time.time())
    prev = {"ts": now - 86400, "unsafe_shutdowns": 304,
            "kbytes": {"mmcblk0p2": 0, "sda2": 0}}
    # ~3.0 GB written on the mmc device within one day -> alert.
    kbytes = {"mmcblk0p2": 3 * 1024 * 1024, "sda2": 10 * 1024 * 1024}

    alerts, _ = dwm.evaluate(fixture_text("healthy.json"), kbytes, prev, cfg)

    mmc_alerts = [a for a in alerts if "mmcblk0p2" in a]
    assert len(mmc_alerts) == 1
    assert "write rate" in mmc_alerts[0]
    # Non-mmc devices are never rate-limited, even with huge deltas.
    assert len(alerts) == 1
    assert not any("sda2" in a for a in alerts)


def test_mmc_write_rate_below_threshold_is_silent(dwm, cfg):
    now = int(time.time())
    prev = {"ts": now - 86400, "unsafe_shutdowns": 304,
            "kbytes": {"mmcblk0p2": 0, "sda2": 0}}
    kbytes = {"mmcblk0p2": 1 * 1024 * 1024, "sda2": 1 * 1024 * 1024}

    alerts, _ = dwm.evaluate(fixture_text("healthy.json"), kbytes, prev, cfg)

    assert alerts == []


# ---------------------------------------------------------------------------
# (6) Unmounted/unwritable state dir -> main() degrades to exit 0, no writes
# ---------------------------------------------------------------------------

def test_main_degrades_when_state_dir_unmounted(dwm, monkeypatch, tmp_path,
                                                capsys):
    # "ro" is a plain file, so makedirs(state_dir) can never succeed --
    # this simulates an unmounted /mnt/ssd with no writable fallback.
    state_dir = tmp_path / "ro" / "state"
    (tmp_path / "ro").write_text("not-a-directory")

    monkeypatch.setenv("DRIVE_WEAR_STATE_DIR", str(state_dir))
    monkeypatch.setenv("DRIVE_WEAR_HISTORY", str(state_dir / "history.jsonl"))
    monkeypatch.setenv("DRIVE_WEAR_DEVICE", "")  # skip smartctl entirely
    monkeypatch.setenv("DRIVE_WEAR_SMARTCTL", "")
    # Keep the run hermetic: no /sys reads, no mount probes, no cgtop.
    monkeypatch.setattr(dwm, "collect_kbytes", lambda devices: {})
    monkeypatch.setattr(dwm, "top_writer", lambda: "unavailable")
    monkeypatch.setattr(dwm.os.path, "ismount", lambda path: False)

    with pytest.raises(SystemExit) as exit_info:
        dwm.main()

    assert exit_info.value.code == 0
    assert not (state_dir / "history.jsonl").exists()
    assert not state_dir.exists()
    assert "alerts=0" in capsys.readouterr().out
