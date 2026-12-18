#!/usr/bin/env python3
"""Forward Docker sandbox activity into ModelGuard's runtime audit API.

Only containers carrying the label ``modelguard.session=<session-id>`` are
tracked, so each event can be correlated with model traces from the same
agent session.

Usage:
    python backend/scripts/docker_collector.py \
        --url http://127.0.0.1:8000 --stats-interval 15

Run a sandbox container with:
    docker run --label modelguard.session=ses_live_01 ...
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

LABEL = "modelguard.session"


def log(message: str) -> None:
    stamp = datetime.now().strftime("%H:%M:%S")
    print(f"[{stamp}] {message}", flush=True)


def post_events(base_url: str, events: list[dict]) -> dict | None:
    payload = json.dumps({"events": events}).encode("utf-8")
    request = urllib.request.Request(
        f"{base_url.rstrip('/')}/api/audit/events",
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return json.loads(response.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, ValueError) as exc:
        log(f"POST failed: {exc}")
        return None


def run_docker(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["docker", *args], capture_output=True, text=True, encoding="utf-8", errors="replace")


def session_for(container_id: str) -> str | None:
    if not container_id:
        return None
    result = run_docker(
        "inspect",
        "--format",
        '{{ index .Config.Labels "modelguard.session" }}',
        container_id,
    )
    value = result.stdout.strip()
    if result.returncode != 0 or not value or value == "<no value>":
        return None
    return value


def _timestamp(raw: dict) -> str:
    value = raw.get("time") or raw.get("Time") or 0
    try:
        return datetime.fromtimestamp(int(value) / 1_000_000_000, timezone.utc).isoformat()
    except (TypeError, ValueError, OSError):
        return datetime.now(timezone.utc).isoformat()


def map_event(raw: dict) -> dict | None:
    action = str(raw.get("Action") or raw.get("status") or "")
    kind = str(raw.get("Type") or "")
    actor = raw.get("Actor") or {}
    container_id = str(actor.get("ID") or "")
    attributes = actor.get("Attributes") or {}
    session_id = attributes.get(LABEL) or session_for(container_id)
    if not session_id:
        return None

    detail: dict = {
        "container_id": container_id[:12],
        "action": action,
        "image": attributes.get("image"),
    }
    target = attributes.get("name") or container_id[:12]
    event_type = "container.event"

    if action.startswith("exec_start: "):
        command = action.split(": ", 1)[1]
        event_type = "command.run"
        detail["command"] = command
        target = command
    elif kind == "container":
        if action == "start":
            event_type = "container.start"
        elif action == "die":
            event_type = "container.exit"
            try:
                detail["exit_code"] = int(attributes.get("exitCode") or 0)
            except (TypeError, ValueError):
                detail["exit_code"] = 0
        elif action in {"oom", "kill", "stop", "destroy"}:
            event_type = "container.stop"
            if action == "oom":
                detail["exit_code"] = 137
        else:
            return None
    elif kind == "exec":
        return None
    elif kind == "network":
        event_type = "network.connect"
        detail["network"] = attributes.get("name")
        target = attributes.get("name") or target
    else:
        return None

    return {
        "session_id": session_id,
        "type": event_type,
        "ts": _timestamp(raw),
        "source": "docker",
        "actor": attributes.get("name") or "docker",
        "target": target,
        "detail": detail,
        "agent": "docker-sandbox",
    }


def collect_stats() -> list[dict]:
    events: list[dict] = []
    listing = run_docker("ps", "--filter", f"label={LABEL}", "--format", "{{.ID}}")
    for container_id in [line.strip() for line in listing.stdout.splitlines() if line.strip()]:
        session_id = session_for(container_id)
        if not session_id:
            continue
        stats = run_docker("stats", "--no-stream", "--format", "{{json .}}", container_id)
        line = stats.stdout.strip().splitlines()
        if stats.returncode != 0 or not line:
            continue
        try:
            data = json.loads(line[0])
            cpu = float(str(data.get("CPUPerc", "0%")).rstrip("%"))
            memory = float(str(data.get("MemPerc", "0%")).rstrip("%"))
        except (ValueError, json.JSONDecodeError):
            continue
        events.append(
            {
                "session_id": session_id,
                "type": "container.stats",
                "ts": datetime.now(timezone.utc).isoformat(),
                "source": "docker",
                "actor": data.get("Name") or "docker",
                "target": data.get("Name") or container_id[:12],
                "detail": {
                    "container_id": container_id[:12],
                    "cpu_percent": cpu,
                    "memory_percent": memory,
                    "mem_usage": data.get("MemUsage"),
                    "net_io": data.get("NetIO"),
                },
                "agent": "docker-sandbox",
                "severity": "warning" if cpu >= 90 or memory >= 85 else "info",
            }
        )
    return events


def watch_events(base_url: str, dry_run: bool, stop: threading.Event) -> None:
    log(f"watching docker events filtered by label {LABEL} (dry_run={dry_run})")
    while not stop.is_set():
        try:
            process = subprocess.Popen(
                ["docker", "events", "--filter", f"label={LABEL}", "--format", "{{json .}}"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
        except OSError as exc:
            log(f"cannot start docker events: {exc}")
            return

        assert process.stdout is not None
        try:
            for line in process.stdout:
                if stop.is_set():
                    break
                line = line.strip()
                if not line:
                    continue
                try:
                    raw = json.loads(line)
                except json.JSONDecodeError:
                    continue
                event = map_event(raw)
                if not event:
                    continue
                if dry_run:
                    log(json.dumps(event, ensure_ascii=False))
                    continue
                result = post_events(base_url, [event])
                if result:
                    log(
                        f"{event['type']:<18} session={event['session_id']} "
                        f"findings={result.get('findings_created', 0)}"
                    )
        finally:
            process.terminate()
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                process.kill()
        if not stop.is_set():
            log("docker events stream ended; retrying in 3s")
            time.sleep(3)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--url", default="http://127.0.0.1:8000", help="ModelGuard base URL")
    parser.add_argument("--stats-interval", type=float, default=15.0, help="Seconds between stats snapshots")
    parser.add_argument("--once", action="store_true", help="Send one stats snapshot and exit")
    parser.add_argument("--no-stats", action="store_true", help="Skip periodic resource stats")
    parser.add_argument("--dry-run", action="store_true", help="Print mapped events instead of posting")
    args = parser.parse_args()

    if args.once or args.no_stats:
        events = collect_stats()
        if events and not args.dry_run:
            result = post_events(args.url, events)
            log(f"posted {len(events)} stats events: {result}")
        elif events:
            log(json.dumps(events, ensure_ascii=False, indent=2))
        else:
            log("no labelled containers found")
        return 0

    stop = threading.Event()
    watcher = threading.Thread(target=watch_events, args=(args.url, args.dry_run, stop), daemon=True)
    watcher.start()
    try:
        while not stop.is_set():
            time.sleep(max(2.0, args.stats_interval))
            events = collect_stats()
            if not events:
                continue
            if args.dry_run:
                log(json.dumps(events, ensure_ascii=False))
            else:
                result = post_events(args.url, events)
                if result:
                    log(f"stats: {len(events)} containers, findings={result.get('findings_created', 0)}")
    except KeyboardInterrupt:
        log("stopping collector")
    finally:
        stop.set()
    return 0


if __name__ == "__main__":
    sys.exit(main())
