#!/usr/bin/env python3
"""Read-only live Chat + Chain-of-Thought monitor UI for staged-coder jobs.

Zero third-party dependencies (Python 3 stdlib only). Serves an embedded
dark-mode SPA plus JSON/SSE APIs that read the staged-coder state directory
(see scripts/wsl/hermes-wsl-dispatch.py layout) without ever mutating it.
CoT reasoning blocks are always rendered (open by default); nothing is hidden.

See ADR D-93 in docs/DECISIONS.md.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import time
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

JOB_ID_RE = re.compile(r"^[0-9]{8}T[0-9]{6}Z-[a-f0-9]{8}$")
ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
STAGE_RE = re.compile(r"^==>\s*(.+)")
COT_END_RE = re.compile(r"^∴\s*Thought for\s+(.+?)\s*$")
DIVIDER_RE = re.compile(r"^[─━═\-]{4,}$")
HERMES_BANNER = "⚕ Hermes"
TOOL_PREFIXES = ("🔎", "📄", "✏️", "💻", "🔧", "⚡", "↳")
TOOL_TIMING_RE = re.compile(r"\(?\s*(\d+(?:\.\d+)?\s*(?:ms|s))\s*\)?\s*$")
FOOTER_KEYS = ("Session:", "Duration:", "Messages:")
FOOTER_FIELD_RE = re.compile(r"([A-Za-z][A-Za-z ]*?):\s*([^·|]*)")
ISO_FMT = "%Y-%m-%dT%H:%M:%SZ"


def strip_ansi(text: str) -> str:
    """Remove ANSI escape sequences so logs render as clean text."""
    return ANSI_RE.sub("", text)


def parse_log_events(text: str) -> list[dict[str, Any]]:
    """Parse a staged-coder run.log into renderable transcript events.

    Event types: stage (==> banners), cot (accumulated reasoning terminated by
    '∴ Thought for <duration>'), assistant (⚕ Hermes chat bubbles), tool
    (tool-call lines with optional timing), footer (Session/Duration/Messages
    summary lines). Rule dividers are treated as clean block separators and
    never emitted as raw noise.
    """
    events: list[dict[str, Any]] = []
    cot_lines: list[str] = []
    assistant_lines: list[str] = []
    mode = "idle"  # idle | cot | assistant

    def flush_cot(duration: str | None = None) -> None:
        nonlocal cot_lines
        if cot_lines:
            events.append(
                {"type": "cot", "text": "\n".join(cot_lines), "duration": duration or ""}
            )
            cot_lines = []

    def flush_assistant() -> None:
        nonlocal assistant_lines
        if assistant_lines:
            events.append({"type": "assistant", "text": "\n".join(assistant_lines)})
            assistant_lines = []

    for raw_line in text.splitlines():
        line = strip_ansi(raw_line).strip()
        if not line:
            continue
        if DIVIDER_RE.fullmatch(line):
            flush_cot()
            flush_assistant()
            mode = "idle"
            continue
        stage_match = STAGE_RE.match(line)
        if stage_match:
            flush_cot()
            flush_assistant()
            events.append({"type": "stage", "text": stage_match.group(1).strip()})
            mode = "idle"
            continue
        cot_end = COT_END_RE.match(line)
        if cot_end:
            flush_cot(cot_end.group(1).strip())
            mode = "idle"
            continue
        if line.startswith((HERMES_BANNER, "☤ Hermes")):
            flush_cot()
            flush_assistant()
            mode = "assistant"
            continue
        if line.startswith(TOOL_PREFIXES):
            flush_cot()
            flush_assistant()
            timing = None
            timing_match = TOOL_TIMING_RE.search(line)
            if timing_match:
                timing = timing_match.group(1).strip()
            events.append({"type": "tool", "text": line, "timing": timing})
            mode = "idle"
            continue
        if any(key in line for key in FOOTER_KEYS):
            flush_cot()
            flush_assistant()
            fields = {
                key.strip(): value.strip()
                for key, value in FOOTER_FIELD_RE.findall(line)
                if key.strip() in {"Session", "Duration", "Messages"}
            }
            events.append({"type": "footer", "text": line, "fields": fields})
            mode = "idle"
            continue
        if mode == "assistant":
            assistant_lines.append(line)
        else:
            cot_lines.append(line)

    flush_cot()
    flush_assistant()
    return events


# ---------------------------------------------------------------------------
# Read-only state helpers (never mutate the state directory)
# ---------------------------------------------------------------------------


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _read_optional_text(path: Path) -> str:
    if not path.is_file():
        return ""
    try:
        return path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""


def resolve_default_state_dir() -> Path:
    env_dir = os.environ.get("STAGED_MONITOR_STATE_DIR")
    if env_dir:
        return Path(env_dir)
    preferred = Path("/home/hermes-runner/.local/state/staged-coder")
    if preferred.is_dir() and os.access(preferred, os.R_OK | os.X_OK):
        return preferred
    return Path.home() / ".local" / "state" / "staged-coder"


def validate_job_id(job_id: str) -> str:
    if job_id == "latest":
        return job_id
    if not JOB_ID_RE.fullmatch(job_id):
        raise ValueError(f"invalid job_id format: {job_id!r}")
    return job_id


def resolve_job_dir(state_dir: Path, job_id: str) -> tuple[str, Path]:
    job_id = validate_job_id(job_id)
    jobs_root = (state_dir / "jobs").resolve()
    if job_id == "latest":
        latest_text = _read_optional_text(state_dir / "latest")
        if not latest_text:
            raise FileNotFoundError("no latest job recorded")
        job_id = validate_job_id(latest_text)
    job_dir = (jobs_root / job_id).resolve()
    try:
        job_dir.relative_to(jobs_root)
    except ValueError as exc:
        raise ValueError(f"job path escapes state root: {job_id!r}") from exc
    if not job_dir.is_dir():
        raise FileNotFoundError(f"unknown job_id: {job_id}")
    return job_id, job_dir


def _elapsed_seconds(started_at: str, finished_at: str) -> int | None:
    try:
        start = datetime.strptime(started_at, ISO_FMT).replace(tzinfo=UTC)
    except ValueError:
        return None
    end: datetime
    if finished_at:
        try:
            end = datetime.strptime(finished_at, ISO_FMT).replace(tzinfo=UTC)
        except ValueError:
            end = datetime.now(UTC)
    else:
        end = datetime.now(UTC)
    return max(0, int((end - start).total_seconds()))


def load_job_meta(state_dir: Path, job_id: str) -> dict[str, Any]:
    resolved_id, job_dir = resolve_job_dir(state_dir, job_id)
    meta_path = job_dir / "meta.json"
    if not meta_path.is_file():
        raise FileNotFoundError(f"missing job metadata for {resolved_id}")
    try:
        meta: dict[str, Any] = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise FileNotFoundError(f"unreadable meta.json for {resolved_id}") from exc

    exit_text = _read_optional_text(job_dir / "exit_code.txt")
    exit_code: int | None
    try:
        exit_code = int(exit_text) if exit_text.lstrip("-").isdigit() else None
    except ValueError:
        exit_code = None
    cancelled = (job_dir / "cancelled").is_file()
    pid = int(meta.get("pid") or 0)
    started_at = str(meta.get("started_at") or "")
    finished_at = _read_optional_text(job_dir / "finished_at.txt")

    if cancelled:
        state = "cancelled"
    elif exit_code is not None:
        state = "succeeded" if exit_code == 0 else "failed"
    elif _pid_alive(pid):
        state = "running"
    else:
        state = "failed"

    latest_id = _read_optional_text(state_dir / "latest")
    return {
        "job_id": resolved_id,
        "state": state,
        "stage": _read_optional_text(job_dir / "stage.txt") or "starting",
        "repo": str(meta.get("repo") or ""),
        "branch": str(meta.get("branch") or ""),
        "title": str(meta.get("title") or ""),
        "issue": meta.get("issue"),
        "started_at": started_at,
        "finished_at": finished_at or None,
        "elapsed_s": _elapsed_seconds(started_at, finished_at),
        "exit_code": exit_code,
        "pr_url": _read_optional_text(job_dir / "pr_url.txt") or None,
        "is_latest": latest_id == resolved_id,
    }


def list_jobs(state_dir: Path) -> list[dict[str, Any]]:
    jobs_dir = state_dir / "jobs"
    if not jobs_dir.is_dir():
        return []
    job_ids: list[str] = []
    try:
        entries = list(jobs_dir.iterdir())
    except OSError:
        return []
    for entry in entries:
        if entry.is_dir() and JOB_ID_RE.fullmatch(entry.name):
            job_ids.append(entry.name)
    job_ids.sort(reverse=True)
    jobs: list[dict[str, Any]] = []
    for job_id in job_ids:
        try:
            jobs.append(load_job_meta(state_dir, job_id))
        except (FileNotFoundError, ValueError, OSError):
            continue
    return jobs


def read_run_log(job_dir: Path) -> str:
    return _read_optional_text(job_dir / "run.log")


def job_snapshot(state_dir: Path, job_id: str) -> dict[str, Any]:
    resolved_id, job_dir = resolve_job_dir(state_dir, job_id)
    job = load_job_meta(state_dir, job_id)
    return {"job": job, "events": parse_log_events(read_run_log(job_dir))}


# ---------------------------------------------------------------------------
# Embedded single-page app (dark mode, zero external resources, no notifications)
# ---------------------------------------------------------------------------

INDEX_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>staged-coder monitor</title>
<style>
  :root {
    --bg: #0d1117; --card: #161b22; --border: #30363d; --text: #e6edf3;
    --muted: #8b949e; --accent: #58a6ff; --ok: #3fb950; --bad: #f85149;
    --warn: #d29922; --run: #58a6ff;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0; background: var(--bg); color: var(--text);
    font: 14px/1.5 ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
    display: flex; min-height: 100vh;
  }
  a { color: var(--accent); text-decoration: none; }
  aside {
    width: 280px; flex: 0 0 280px; background: var(--card);
    border-right: 1px solid var(--border); padding: 12px; overflow-y: auto;
  }
  aside h1 { font-size: 14px; margin: 0 0 10px; color: var(--muted); }
  .job {
    padding: 8px; border: 1px solid var(--border); border-radius: 6px;
    margin-bottom: 8px; cursor: pointer; background: var(--bg);
  }
  .job.selected { border-color: var(--accent); }
  .job .branch { color: var(--text); word-break: break-all; }
  .job .meta { color: var(--muted); font-size: 12px; margin-top: 2px; }
  .badge {
    display: inline-block; padding: 1px 8px; border-radius: 10px;
    font-size: 12px; border: 1px solid var(--border); color: var(--muted);
  }
  .badge.state-running { color: var(--run); border-color: var(--run); }
  .badge.state-succeeded { color: var(--ok); border-color: var(--ok); }
  .badge.state-failed { color: var(--bad); border-color: var(--bad); }
  .badge.state-cancelled { color: var(--warn); border-color: var(--warn); }
  main { flex: 1; display: flex; flex-direction: column; min-width: 0; }
  header {
    position: sticky; top: 0; z-index: 5; background: var(--card);
    border-bottom: 1px solid var(--border); padding: 10px 16px;
  }
  .pipeline { display: flex; gap: 6px; margin-bottom: 8px; flex-wrap: wrap; }
  .stage {
    padding: 3px 10px; border-radius: 12px; border: 1px solid var(--border);
    color: var(--muted); font-size: 12px;
  }
  .stage.active { color: var(--accent); border-color: var(--accent); }
  .stage.done { color: var(--ok); border-color: var(--ok); }
  .headrow { display: flex; gap: 12px; align-items: center; flex-wrap: wrap; }
  .headrow .branch { font-weight: bold; }
  .headrow .spacer { flex: 1; }
  label { color: var(--muted); font-size: 12px; }
  #transcript { padding: 16px; overflow-y: auto; flex: 1; }
  .ev { margin-bottom: 10px; }
  .stage-ev { color: var(--accent); font-weight: bold; }
  .divider { color: var(--border); }
  details.cot {
    background: var(--card); border: 1px solid var(--border);
    border-radius: 6px; padding: 8px 12px; margin-bottom: 10px;
  }
  details.cot summary { cursor: pointer; color: var(--muted); }
  details.cot summary .badge { margin-left: 8px; }
  details.cot pre { white-space: pre-wrap; margin: 8px 0 0; color: var(--text); }
  .assistant {
    background: var(--card); border: 1px solid var(--border);
    border-left: 3px solid var(--accent); border-radius: 6px;
    padding: 8px 12px; margin-bottom: 10px; white-space: pre-wrap;
  }
  .tool {
    display: inline-block; background: var(--bg); border: 1px solid var(--border);
    border-radius: 12px; padding: 2px 10px; margin: 0 6px 6px 0;
    color: var(--muted); font-size: 12px; word-break: break-all;
  }
  .tool .timing { color: var(--ok); }
  .footer { color: var(--muted); font-size: 12px; border-top: 1px dashed var(--border); padding-top: 8px; }
  .empty { color: var(--muted); padding: 24px; }
</style>
</head>
<body>
<aside>
  <h1>staged-coder jobs</h1>
  <div id="latest-slot"></div>
  <ul id="joblist" style="list-style:none;margin:0;padding:0"></ul>
</aside>
<main>
  <header>
    <div class="pipeline" id="pipeline"></div>
    <div class="headrow">
      <span class="branch" id="branch">—</span>
      <span class="badge" id="state-badge">idle</span>
      <span id="elapsed" style="color:var(--muted)"></span>
      <span id="pr-slot"></span>
      <span class="spacer"></span>
      <label><input type="checkbox" id="autoscroll" checked> auto-scroll</label>
    </div>
  </header>
  <div id="transcript"><div class="empty">Select a job to view its transcript.</div></div>
</main>
<script>
const STAGES = ["Preflight", "Plan", "Execute", "Verify & PR"];
let selectedJob = null;
let source = null;
let tickTimer = null;
let runningSince = null;

function esc(s) {
  return String(s).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
}

function stageIndex(stage) {
  const s = String(stage || "").toLowerCase();
  if (s.includes("preflight") || s.includes("stage 0") || s.includes("pre")) return 0;
  if (s.includes("plan") || s.includes("stage 1")) return 1;
  if (s.includes("execute") || s.includes("stage 2") || s.includes("implement")) return 2;
  if (s.includes("verify") || s.includes("pr") || s.includes("stage 3")) return 3;
  return -1;
}

function renderPipeline(stage, state) {
  const active = stageIndex(stage);
  const el = document.getElementById("pipeline");
  el.innerHTML = "";
  STAGES.forEach((name, i) => {
    const div = document.createElement("span");
    div.className = "stage";
    if (active >= 0 && i < active) div.classList.add("done");
    if (i === active && state === "running") div.classList.add("active");
    div.textContent = name;
    el.appendChild(div);
  });
}

function fmtElapsed(secs) {
  if (secs === null || secs === undefined) return "";
  const m = Math.floor(secs / 60);
  const s = secs % 60;
  return m > 0 ? `${m}m ${s}s` : `${s}s`;
}

function startTicker(job) {
  stopTicker();
  const el = document.getElementById("elapsed");
  if (job.state !== "running" || job.elapsed_s === null || job.elapsed_s === undefined) {
    el.textContent = fmtElapsed(job.elapsed_s);
    return;
  }
  runningSince = Date.now() - job.elapsed_s * 1000;
  tickTimer = setInterval(() => {
    el.textContent = fmtElapsed(Math.floor((Date.now() - runningSince) / 1000));
  }, 1000);
}

function stopTicker() {
  if (tickTimer) { clearInterval(tickTimer); tickTimer = null; }
  runningSince = null;
}

function renderHeader(job) {
  document.getElementById("branch").textContent = job.branch || job.job_id;
  const badge = document.getElementById("state-badge");
  badge.className = "badge state-" + job.state;
  badge.textContent = job.state;
  renderPipeline(job.stage, job.state);
  startTicker(job);
  const prSlot = document.getElementById("pr-slot");
  prSlot.innerHTML = "";
  if (job.pr_url) {
    const a = document.createElement("a");
    a.href = esc(job.pr_url);
    a.target = "_blank";
    a.rel = "noopener";
    a.textContent = "Draft PR ↗";
    prSlot.appendChild(a);
  }
}

function renderEvent(ev) {
  const wrap = document.createElement("div");
  wrap.className = "ev";
  if (ev.type === "stage") {
    const div = document.createElement("div");
    div.className = "stage-ev";
    div.textContent = "==>" + " " + ev.text;
    wrap.appendChild(div);
    return wrap;
  }
  if (ev.type === "cot") {
    const det = document.createElement("details");
    det.className = "cot";
    det.open = true;
    const sum = document.createElement("summary");
    sum.textContent = "Chain of thought";
    const badge = document.createElement("span");
    badge.className = "badge";
    badge.textContent = ev.duration ? "Thought for " + ev.duration : "thinking";
    sum.appendChild(badge);
    const pre = document.createElement("pre");
    pre.textContent = ev.text;
    det.appendChild(sum);
    det.appendChild(pre);
    wrap.appendChild(det);
    return wrap;
  }
  if (ev.type === "assistant") {
    const div = document.createElement("div");
    div.className = "assistant";
    div.textContent = ev.text;
    wrap.appendChild(div);
    return wrap;
  }
  if (ev.type === "tool") {
    const span = document.createElement("span");
    span.className = "tool";
    span.textContent = ev.text;
    if (ev.timing) {
      const t = document.createElement("span");
      t.className = "timing";
      t.textContent = " " + ev.timing;
      span.appendChild(t);
    }
    wrap.appendChild(span);
    return wrap;
  }
  if (ev.type === "footer") {
    const div = document.createElement("div");
    div.className = "footer";
    div.textContent = ev.text;
    wrap.appendChild(div);
    return wrap;
  }
  return null;
}

function renderTranscript(data) {
  const t = document.getElementById("transcript");
  t.innerHTML = "";
  if (!data || !data.events || data.events.length === 0) {
    const empty = document.createElement("div");
    empty.className = "empty";
    empty.textContent = "No transcript events yet.";
    t.appendChild(empty);
    return;
  }
  for (const ev of data.events) {
    const node = renderEvent(ev);
    if (node) t.appendChild(node);
  }
  maybeScroll();
}

function maybeScroll() {
  if (!document.getElementById("autoscroll").checked) return;
  const t = document.getElementById("transcript");
  t.scrollTop = t.scrollHeight;
}

async function refreshSidebar() {
  try {
    const res = await fetch("/api/jobs");
    const data = await res.json();
    const ul = document.getElementById("joblist");
    ul.innerHTML = "";
    const latestSlot = document.getElementById("latest-slot");
    latestSlot.innerHTML = "";
    if (data.latest) {
      const btn = document.createElement("div");
      btn.className = "job";
      btn.innerHTML = '<div class="branch">latest</div><div class="meta">' + esc(data.latest) + "</div>";
      btn.onclick = () => selectJob("latest");
      latestSlot.appendChild(btn);
    }
    for (const job of data.jobs) {
      const li = document.createElement("div");
      li.className = "job" + (job.job_id === selectedJob ? " selected" : "");
      const badge = document.createElement("span");
      badge.className = "badge state-" + job.state;
      badge.textContent = job.state;
      const branch = document.createElement("div");
      branch.className = "branch";
      branch.textContent = job.branch || job.job_id;
      const meta = document.createElement("div");
      meta.className = "meta";
      meta.textContent = job.job_id + " · " + fmtElapsed(job.elapsed_s);
      li.appendChild(badge);
      li.appendChild(branch);
      li.appendChild(meta);
      li.onclick = () => selectJob(job.job_id);
      ul.appendChild(li);
    }
  } catch (err) {
    console.error("sidebar refresh failed", err);
  }
}

function selectJob(jobId) {
  selectedJob = jobId;
  if (source) { source.close(); source = null; }
  stopTicker();
  const res = new EventSource("/api/jobs/" + encodeURIComponent(jobId) + "/stream");
  source = res;
  res.addEventListener("snapshot", (e) => {
    const data = JSON.parse(e.data);
    renderHeader(data.job);
    renderTranscript(data);
    refreshSidebar();
  });
  res.addEventListener("update", (e) => {
    const data = JSON.parse(e.data);
    renderHeader(data.job);
    renderTranscript(data);
  });
  res.onerror = () => { refreshSidebar(); };
  refreshSidebar();
}

refreshSidebar();
selectJob("latest");
setInterval(refreshSidebar, 15000);
</script>
</body>
</html>
"""


class MonitorHandler(BaseHTTPRequestHandler):
    """Serves the SPA and read-only JSON/SSE APIs over loopback."""

    server_version = "staged-monitor-ui/1.0"
    state_dir: Path = Path(".")

    def log_message(self, fmt: str, *args: Any) -> None:
        # Keep the access log minimal; this is a local monitoring tool.
        pass

    def _send(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        with contextlib.suppress(BrokenPipeError, ConnectionResetError):
            self.wfile.write(body)

    def _send_json(self, status: int, payload: Any) -> None:
        body = json.dumps(payload).encode("utf-8")
        self._send(status, body, "application/json")

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = unquote(parsed.path)
        if path == "/" or path == "":
            self._send(200, INDEX_HTML.encode("utf-8"), "text/html; charset=utf-8")
            return
        if path == "/api/jobs":
            jobs = list_jobs(self.state_dir)
            latest = _read_optional_text(self.state_dir / "latest") or None
            self._send_json(200, {"jobs": jobs, "latest": latest})
            return
        if path.startswith("/api/jobs/"):
            remainder = path[len("/api/jobs/") :]
            if remainder.endswith("/stream"):
                self._handle_stream(remainder[: -len("/stream")])
                return
            self._handle_job(remainder)
            return
        self._send_json(404, {"error": "not found"})

    def _handle_job(self, job_id: str) -> None:
        try:
            snapshot = job_snapshot(self.state_dir, job_id)
        except ValueError:
            self._send_json(400, {"error": f"invalid job_id: {job_id!r}"})
            return
        except FileNotFoundError:
            self._send_json(404, {"error": f"unknown job_id: {job_id!r}"})
            return
        self._send_json(200, snapshot)

    def _handle_stream(self, job_id: str) -> None:
        try:
            resolve_job_dir(self.state_dir, job_id)
        except ValueError:
            self._send_json(400, {"error": f"invalid job_id: {job_id!r}"})
            return
        except FileNotFoundError:
            self._send_json(404, {"error": f"unknown job_id: {job_id!r}"})
            return

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.end_headers()

        _, job_dir = resolve_job_dir(self.state_dir, job_id)
        last_signature: tuple[Any, ...] | None = None
        last_keepalive = time.monotonic()
        try:
            while True:
                signature = _run_signature(job_dir, self.state_dir)
                if signature != last_signature:
                    event = "snapshot" if last_signature is None else "update"
                    last_signature = signature
                    snapshot = job_snapshot(self.state_dir, job_id)
                    self._write_sse(event, snapshot)
                now = time.monotonic()
                if now - last_keepalive >= 15:
                    last_keepalive = now
                    self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
                time.sleep(0.5)
        except (BrokenPipeError, ConnectionResetError, OSError):
            return

    def _write_sse(self, event: str, payload: Any) -> None:
        data = json.dumps(payload)
        message = f"event: {event}\ndata: {data}\n\n".encode()
        self.wfile.write(message)
        self.wfile.flush()


def _run_signature(job_dir: Path, state_dir: Path) -> tuple[Any, ...]:
    """Cheap fingerprint of run.log size/mtime plus state files for change detection."""
    log_path = job_dir / "run.log"
    parts: list[Any] = []
    try:
        stat = log_path.stat()
        parts.append((stat.st_size, stat.st_mtime_ns))
    except OSError:
        parts.append(None)
    for name in ("stage.txt", "exit_code.txt", "finished_at.txt", "pr_url.txt", "cancelled"):
        path = job_dir / name
        try:
            stat = path.stat()
            parts.append((name, stat.st_size, stat.st_mtime_ns))
        except OSError:
            parts.append((name, None))
    latest = _read_optional_text(state_dir / "latest")
    parts.append(latest)
    return tuple(parts)


def create_server(host: str, port: int, state_dir: Path) -> ThreadingHTTPServer:
    handler = type("BoundMonitorHandler", (MonitorHandler,), {"state_dir": Path(state_dir)})
    server = ThreadingHTTPServer((host, port), handler)
    server.daemon_threads = True
    server.allow_reuse_address = True
    return server


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Read-only staged-coder monitor UI")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument(
        "--state-dir",
        default=None,
        help="staged-coder state directory (default: $STAGED_MONITOR_STATE_DIR or ~/.local/state/staged-coder)",
    )
    args = parser.parse_args(argv)
    state_dir = Path(args.state_dir) if args.state_dir else resolve_default_state_dir()
    server = create_server(args.host, args.port, state_dir)
    host, port = server.server_address[:2]
    host_str = host.decode() if isinstance(host, (bytes, bytearray)) else str(host)
    print(f"staged-monitor-ui serving on http://{host_str}:{port} (state: {state_dir})")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
