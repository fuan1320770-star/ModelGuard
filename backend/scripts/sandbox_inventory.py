#!/usr/bin/env python3
"""Capture a sandbox container inventory and submit it for consistency checks.

Uses only the standard library. Reads ``docker inspect`` output (live via the
Docker CLI or a saved JSON file), normalizes the container configuration and
masks every environment value before uploading it to ModelGuard.

    python backend/scripts/sandbox_inventory.py mg-sandbox-01 \
        --url http://127.0.0.1:8000 --key-file backend/data/gateway_key.txt

    # offline: evaluate a saved `docker inspect` payload locally (dry run)
    python backend/scripts/sandbox_inventory.py --file inspect.json --dry-run

The container label ``modelguard.session=<session-id>`` links the snapshot to
the agent session (``--session-id`` overrides it); ``mg.agent`` names the agent.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import urllib.error
import urllib.request
from datetime import UTC, datetime
from pathlib import Path
from typing import Any


def _mask(value: str) -> str:
    if not value:
        return ""
    if len(value) <= 4:
        return "***"
    return f"{value[:2]}***"


def _env_entries(raw_env: Any) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    if not isinstance(raw_env, list):
        return entries
    for entry in raw_env:
        if not isinstance(entry, str):
            continue
        name, sep, value = entry.partition("=")
        name = name.strip()[:120]
        if not name:
            continue
        has_value = bool(sep) and value != ""
        entries.append({"name": name, "value_preview": _mask(value) if has_value else "", "has_value": has_value})
        if len(entries) >= 200:
            break
    return entries


def _mounts(raw_mounts: Any) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    if not isinstance(raw_mounts, list):
        return result
    for entry in raw_mounts:
        if not isinstance(entry, dict):
            continue
        source = str(entry.get("Source") or entry.get("source") or "").strip()[:400]
        destination = str(entry.get("Destination") or entry.get("destination") or "").strip()[:400]
        if not source and not destination:
            continue
        rw = bool(entry.get("RW")) if "RW" in entry else "rw" in str(entry.get("Mode") or "").lower().split(",")
        result.append(
            {
                "type": str(entry.get("Type") or entry.get("type") or "unknown").lower()[:40],
                "source": source,
                "destination": destination,
                "rw": rw,
            }
        )
        if len(result) >= 100:
            break
    return result


def _ports(raw_ports: Any) -> list[str]:
    ports: list[str] = []
    if not isinstance(raw_ports, dict):
        return ports
    for container_port, binds in list(raw_ports.items())[:50]:
        if isinstance(binds, list) and binds:
            for bind in binds:
                if isinstance(bind, dict):
                    ports.append(
                        f"{bind.get('HostIp') or '0.0.0.0'}:{bind.get('HostPort') or ''}->{container_port}"[:120]
                    )
        else:
            ports.append(str(container_port)[:120])
    return ports


def _caps(raw: Any) -> list[str]:
    result: list[str] = []
    for cap in raw if isinstance(raw, list) else []:
        text = str(cap).upper()
        if text.startswith("CAP_"):
            text = text[4:]
        if text:
            result.append(text[:40])
    return result[:50]


def normalize_inspect(raw: dict[str, Any]) -> dict[str, Any]:
    config = raw.get("Config") if isinstance(raw.get("Config"), dict) else {}
    host_config = raw.get("HostConfig") if isinstance(raw.get("HostConfig"), dict) else {}
    container_id = str(raw.get("Id") or raw.get("id") or "").strip()
    if len(container_id) == 64:
        container_id = container_id[:12]
    name = str(raw.get("Name") or raw.get("name") or "").lstrip("/").strip()[:160]
    labels_raw = config.get("Labels") if isinstance(config.get("Labels"), dict) else raw.get("labels") or {}
    labels = {str(key)[:120]: str(value)[:300] for key, value in list(labels_raw.items())[:100]}
    return {
        "container_id": container_id[:64],
        "container_name": name,
        "image": str(config.get("Image") or raw.get("image") or "").strip()[:240],
        "image_id": str(raw.get("Image") or raw.get("image_id") or "").strip()[:160],
        "user": str(config.get("User") or raw.get("user") or "").strip()[:120],
        "privileged": bool(host_config.get("Privileged") or raw.get("privileged")),
        "network_mode": str(host_config.get("NetworkMode") or raw.get("network_mode") or "default").strip()[:120],
        "read_only_rootfs": bool(host_config.get("ReadonlyRootfs") or raw.get("read_only_rootfs")),
        "working_dir": str(config.get("WorkingDir") or raw.get("working_dir") or "").strip()[:240],
        "capabilities": _caps(host_config.get("CapAdd") or raw.get("capabilities") or []),
        "cap_drop": _caps(host_config.get("CapDrop") or raw.get("cap_drop") or []),
        "env": _env_entries(config.get("Env") or raw.get("env") or []),
        "mounts": _mounts(raw.get("Mounts") or raw.get("mounts") or []),
        "labels": labels,
        "hostname": str(config.get("Hostname") or raw.get("hostname") or "").strip()[:160],
        "ports": _ports(host_config.get("PortBindings") or raw.get("ports") or {}),
    }


def load_container(args: argparse.Namespace) -> dict[str, Any]:
    if args.file is not None:
        text = args.file.read_text(encoding="utf-8")
    else:
        process = subprocess.run(
            ["docker", "inspect", args.container],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if process.returncode != 0:
            message = (process.stderr or process.stdout or "docker inspect failed").strip()
            raise RuntimeError(message[:500])
        text = process.stdout
    parsed = json.loads(text)
    if isinstance(parsed, list):
        if not parsed:
            raise ValueError("Docker inspect output is empty")
        parsed = parsed[0]
    if not isinstance(parsed, dict):
        raise ValueError("Docker inspect output must be a JSON object or array")
    return parsed


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("container", nargs="?", default=None, help="Container name or id for `docker inspect`")
    parser.add_argument("--file", type=Path, default=None, help="Saved `docker inspect` JSON file")
    parser.add_argument("--url", default="http://127.0.0.1:8000", help="ModelGuard base URL")
    parser.add_argument("--key", default=None, help="ModelGuard gateway API key (mg_...)")
    parser.add_argument("--key-file", type=Path, default=None, help="File containing the gateway API key")
    parser.add_argument("--session-id", default=None, help="Override the audit session id")
    parser.add_argument("--agent", default=None, help="Override the agent name")
    parser.add_argument("--timeout", type=float, default=120.0)
    parser.add_argument("--dry-run", action="store_true", help="Print the normalized payload without uploading")
    args = parser.parse_args()

    if not args.container and args.file is None:
        parser.error("Provide a container name/id or --file inspect.json")
    if args.file is not None and not args.file.exists():
        print(f"Inspect file not found: {args.file}", file=sys.stderr)
        return 2

    try:
        raw = load_container(args)
        container = normalize_inspect(raw)
    except (RuntimeError, OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"Cannot read container inspect data: {exc}", file=sys.stderr)
        return 2
    if not container["image"] or not (container["container_name"] or container["container_id"]):
        print("Inspect data is missing container name/id or image", file=sys.stderr)
        return 2

    labels = container["labels"]
    session_id = (
        args.session_id
        or labels.get("modelguard.session")
        or labels.get("mg.session")
        or labels.get("modelguard_session")
        or f"sandbox:{container['container_name'] or container['container_id']}"
    )
    agent = args.agent or labels.get("mg.agent") or labels.get("modelguard.agent") or "docker-sandbox"
    payload = {
        "session_id": session_id,
        "agent": agent,
        "source": "docker",
        "captured_at": datetime.now(UTC).isoformat(),
        "container": container,
    }

    if args.dry_run:
        print(
            f"Container: {container['container_name'] or container['container_id']} ({container['image']}) "
            f"session={session_id} agent={agent}"
        )
        print(
            f"Env vars: {len(container['env'])} (values masked)  mounts: {len(container['mounts'])}  "
            f"capabilities: {len(container['capabilities'])}"
        )
        print("Payload: " + json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
        return 0

    api_key = args.key
    if not api_key and args.key_file:
        api_key = args.key_file.read_text(encoding="utf-8").strip()
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    url = f"{args.url.rstrip('/')}/api/sandbox/snapshots"
    request = urllib.request.Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=args.timeout) as response:  # noqa: S310
            result = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        print(f"Upload failed: HTTP {exc.code} {exc.read().decode('utf-8', 'replace')}", file=sys.stderr)
        return 1
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        print(f"Upload failed: {exc}", file=sys.stderr)
        return 1

    print(
        f"Snapshot {result.get('snapshot_id')} recorded for session {result.get('session_id')} "
        f"(agent={result.get('agent')})"
    )
    print(f"Container: {result.get('container_name') or result.get('container_id')} image={result.get('image')}")
    print(
        f"Consistency: {result.get('status')} score={result.get('consistency_score')} "
        f"findings={result.get('drift_count')} baseline={result.get('baseline', {}).get('name')}"
    )
    for finding in result.get("findings") or []:
        print(f"  [{finding.get('severity')}] {finding.get('title')}: {finding.get('description')}")
    print(f"Console: {args.url.rstrip('/')}/sandbox")
    return 0


if __name__ == "__main__":
    sys.exit(main())
