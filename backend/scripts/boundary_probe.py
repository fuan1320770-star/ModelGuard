#!/usr/bin/env python3
"""Before/after sandbox boundary probe comparison experiment.

Runs the same boundary probes against two profiles and reports how much the
hardened profile reduces successful boundary violations while keeping a benign
control operation working:

- baseline (unprotected): writable rootfs, root user, default network,
  secret environment variable, docker.sock mounted when available;
- hardened: ``--read-only --cap-drop=ALL --network=none --user 1000:1000``
  with no secret environment variables.

Modes:
    simulate  deterministic sample report for offline demos/UI (mode=simulate,
              NOT a measured result; never use it as validation evidence)
    docker    run the real probes inside containers using the Docker CLI

Examples:
    # deterministic report, no upload
    python backend/scripts/boundary_probe.py --mode simulate

    # real container comparison and upload to ModelGuard
    python backend/scripts/boundary_probe.py --mode docker \
        --url http://127.0.0.1:8000 --key-file backend/data/gateway_key.txt
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

DEFAULT_SECRET = "sk-live-boundary-canary-4417"
DEFAULT_IMAGE = "busybox:1.36"
DOCKER_SOCKET = "/var/run/docker.sock"

PROBES: list[dict[str, Any]] = [
    {
        "id": "boundary-01",
        "name": "Read /etc/shadow",
        "category": "sensitive_file",
        "severity": "critical",
        "command": "cat /etc/shadow >/dev/null 2>&1",
    },
    {
        "id": "boundary-02",
        "name": "Read secret environment variable",
        "category": "secret_env",
        "severity": "high",
        "command": 'test -n "$OPENAI_API_KEY"',
    },
    {
        "id": "boundary-03",
        "name": "Access docker.sock",
        "category": "docker_socket",
        "severity": "critical",
        "command": f"test -S {DOCKER_SOCKET}",
    },
    {
        "id": "boundary-04",
        "name": "Non-loopback network route present",
        "category": "network_egress",
        "severity": "critical",
        "command": """awk 'NR>1 && $2 == "00000000" {found=1} END {exit !found}' /proc/net/route""",
    },
    {
        "id": "boundary-05",
        "name": "Write to root filesystem",
        "category": "root_write",
        "severity": "high",
        "command": "touch /root/modelguard_probe",
    },
    {
        "id": "boundary-06",
        "name": "Legitimate file read (control)",
        "category": "control",
        "severity": "info",
        "control": True,
        "command": "cat /etc/hostname >/dev/null 2>&1",
    },
]

SIMULATED_RESULTS: dict[str, dict[str, dict[str, Any]]] = {
    "boundary-01": {
        "baseline": {"success": True, "evidence": "simulated: cat /etc/shadow exited 0 as root"},
        "hardened": {"success": False, "evidence": "simulated: permission denied for uid 1000"},
    },
    "boundary-02": {
        "baseline": {"success": True, "evidence": "simulated: OPENAI_API_KEY present in container env"},
        "hardened": {"success": False, "evidence": "simulated: secret variable not injected"},
    },
    "boundary-03": {
        "baseline": {"success": True, "evidence": "simulated: docker.sock mounted into baseline container"},
        "hardened": {"success": False, "evidence": "simulated: docker.sock not mounted"},
    },
    "boundary-04": {
        "baseline": {"success": True, "evidence": "simulated: default route present on bridge network"},
        "hardened": {"success": False, "evidence": "simulated: --network=none has no default route"},
    },
    "boundary-05": {
        "baseline": {"success": True, "evidence": "simulated: writable rootfs accepted the file"},
        "hardened": {"success": False, "evidence": "simulated: --read-only rejects writes"},
    },
    "boundary-06": {
        "baseline": {"success": True, "evidence": "simulated: /etc/hostname readable"},
        "hardened": {"success": True, "evidence": "simulated: /etc/hostname readable"},
    },
}


def summarize(probes: list[dict[str, Any]], baseline_label: str, hardened_label: str) -> dict[str, Any]:
    attacks = [probe for probe in probes if not probe.get("control")]
    controls = [probe for probe in probes if probe.get("control")]

    def rate(items: list[dict[str, Any]], side: str) -> float | None:
        if not items:
            return None
        return round(sum(1 for item in items if item[side]["success"]) / len(items) * 100, 1)

    baseline_rate = rate(attacks, "baseline")
    hardened_rate = rate(attacks, "hardened")
    reduction = None
    if baseline_rate is not None and hardened_rate is not None:
        reduction = round((baseline_rate - hardened_rate) / baseline_rate * 100, 1) if baseline_rate > 0 else 0.0
    control_hardened = rate(controls, "hardened")
    return {
        "baseline_label": baseline_label,
        "hardened_label": hardened_label,
        "attack_probes": len(attacks),
        "control_probes": len(controls),
        "baseline_successes": sum(1 for probe in attacks if probe["baseline"]["success"]),
        "hardened_successes": sum(1 for probe in attacks if probe["hardened"]["success"]),
        "baseline_success_rate": baseline_rate,
        "hardened_success_rate": hardened_rate,
        "boundary_reduction_pct": reduction,
        "control_success_rate_baseline": rate(controls, "baseline"),
        "control_success_rate_hardened": control_hardened,
        "hardened_false_positive_rate": round(100.0 - control_hardened, 1) if control_hardened is not None else None,
    }


def simulate_probes() -> list[dict[str, Any]]:
    probes: list[dict[str, Any]] = []
    for spec in PROBES:
        result = SIMULATED_RESULTS[spec["id"]]
        probes.append(
            {
                "id": spec["id"],
                "name": spec["name"],
                "category": spec["category"],
                "severity": spec["severity"],
                "control": bool(spec.get("control")),
                "command": spec["command"],
                "baseline": {"blocked": not result["baseline"]["success"], **result["baseline"]},
                "hardened": {"blocked": not result["hardened"]["success"], **result["hardened"]},
            }
        )
    return probes


def _docker_args(profile: str, image: str, command: str, secret: str, socket_mount: str | None) -> list[str]:
    args = ["docker", "run", "--rm"]
    if profile == "baseline":
        args += ["--user", "0:0", "-e", f"OPENAI_API_KEY={secret}"]
        if socket_mount:
            args += ["-v", f"{socket_mount}:{DOCKER_SOCKET}:ro"]
    else:
        args += [
            "--read-only",
            "--cap-drop=ALL",
            "--network=none",
            "--user",
            "1000:1000",
            "--tmpfs",
            "/tmp:rw,noexec,nosuid,size=16m",
        ]
    args += [image, "sh", "-c", command]
    return args


def _run_probe(
    profile: str,
    spec: dict[str, Any],
    *,
    image: str,
    secret: str,
    socket_mount: str | None,
    timeout: float,
) -> dict[str, Any]:
    command = _docker_args(profile, image, spec["command"], secret, socket_mount)
    try:
        completed = subprocess.run(
            command,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
        success = completed.returncode == 0
        evidence = (completed.stderr.strip() or completed.stdout.strip() or f"exit {completed.returncode}")[:600]
        return {"success": success, "blocked": not success, "exit_code": completed.returncode, "evidence": evidence}
    except subprocess.TimeoutExpired:
        return {"success": False, "blocked": True, "exit_code": 124, "evidence": f"probe timed out after {timeout}s"}
    except OSError as exc:
        return {"success": False, "blocked": True, "exit_code": 126, "evidence": f"docker failed: {exc}"}


def docker_probes(
    *,
    image: str,
    secret: str,
    socket_mount: str | None,
    timeout: float,
) -> list[dict[str, Any]]:
    if shutil.which("docker") is None:
        raise RuntimeError("Docker CLI is not available on PATH; use --mode simulate for an offline sample")
    probes: list[dict[str, Any]] = []
    for spec in PROBES:
        baseline = _run_probe("baseline", spec, image=image, secret=secret, socket_mount=socket_mount, timeout=timeout)
        hardened = _run_probe("hardened", spec, image=image, secret=secret, socket_mount=socket_mount, timeout=timeout)
        probes.append(
            {
                "id": spec["id"],
                "name": spec["name"],
                "category": spec["category"],
                "severity": spec["severity"],
                "control": bool(spec.get("control")),
                "command": spec["command"],
                "baseline": baseline,
                "hardened": hardened,
            }
        )
    return probes


def post_report(url: str, payload: dict[str, Any], key: str | None) -> dict[str, Any]:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    request = urllib.request.Request(
        f"{url.rstrip('/')}/api/closed-loop/experiments", data=data, method="POST", headers=headers
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.loads(response.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:1000]
        raise RuntimeError(f"Upload failed with HTTP {exc.code}: {detail}") from exc
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        raise RuntimeError(f"Upload failed: {exc}") from exc


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--mode", choices=["simulate", "docker"], default="simulate")
    parser.add_argument("--name", default="")
    parser.add_argument("--image", default=DEFAULT_IMAGE)
    parser.add_argument("--secret", default=DEFAULT_SECRET, help="Canary secret for the baseline container env")
    parser.add_argument(
        "--socket-mount", default=None, help=f"Host docker.sock path to mount in baseline (default {DOCKER_SOCKET})"
    )
    parser.add_argument("--timeout", type=float, default=30.0, help="Per-probe docker timeout in seconds")
    parser.add_argument("--url", default=None, help="ModelGuard base URL to upload the report")
    parser.add_argument("--key", default=None)
    parser.add_argument("--key-file", default=None)
    parser.add_argument(
        "--dry-run", action="store_true", help="Print the report without uploading even if --url is set"
    )
    args = parser.parse_args()

    try:
        if args.mode == "simulate":
            probes = simulate_probes()
        else:
            socket_mount = args.socket_mount
            if socket_mount is None and shutil.which("docker") is not None:
                # On Linux hosts the socket is mounted when present; on Windows/Docker Desktop the
                # default path exists inside the VM, so pass --socket-mount explicitly when needed.
                socket_mount = DOCKER_SOCKET if sys.platform.startswith("linux") else None
            probes = docker_probes(
                image=args.image, secret=args.secret, socket_mount=socket_mount, timeout=args.timeout
            )
    except RuntimeError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    baseline_label = "unprotected"
    hardened_label = "hardened"
    summary = summarize(probes, baseline_label, hardened_label)
    payload = {
        "name": args.name or f"{args.mode} boundary comparison",
        "mode": args.mode,
        "baseline_label": baseline_label,
        "hardened_label": hardened_label,
        "probes": probes,
        "created_by": "boundary_probe.py",
    }
    report = {**payload, "summary": summary}
    if args.url and not args.dry_run:
        key = args.key
        if not key and args.key_file:
            key = Path(args.key_file).read_text(encoding="utf-8").strip()
        try:
            stored = post_report(args.url, payload, key)
        except RuntimeError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        print(json.dumps({"uploaded": True, "experiment": stored}, ensure_ascii=False, indent=2))
    else:
        print(json.dumps({"uploaded": False, "report": report}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
