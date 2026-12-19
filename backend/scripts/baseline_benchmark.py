#!/usr/bin/env python3
"""Stage-1 reproducible baseline benchmark for the ModelGuard gateway.

Sends a fixed number of identical chat requests at a fixed concurrency and
prints a JSON baseline report recording the commit, sample count, success
rates and latency percentiles. Run it again after changes with the same
arguments to compare like for like.

Example:
    python backend/scripts/baseline_benchmark.py \
        --base-url http://127.0.0.1:8000 --key-file backend/data/gateway_key.txt \
        --requests 40 --concurrency 4 --output baseline.json
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

DEFAULT_PROMPT = "Explain HTTP caching in two sentences."
DEFAULT_MODEL = "mock-orion-large"


def _percentile(values: list[float], percentile: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    rank = max(1, min(len(ordered), int(round(percentile * len(ordered) + 0.5))))
    return round(ordered[rank - 1], 2)


def _request(
    url: str,
    *,
    method: str = "GET",
    payload: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 30.0,
) -> tuple[int, dict[str, str], bytes]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    merged = {"Content-Type": "application/json", **(headers or {})}
    req = urllib.request.Request(url, data=data, method=method, headers=merged)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            return response.status, {k.lower(): v for k, v in response.headers.items()}, response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, {k.lower(): v for k, v in exc.headers.items()}, exc.read()


def _git_commit() -> str:
    try:
        result = subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True, timeout=5, check=False)
        return result.stdout.strip() or "unknown"
    except (OSError, subprocess.SubprocessError):
        return "unknown"


def run_benchmark(args: argparse.Namespace) -> dict[str, Any]:
    base_url = args.base_url.rstrip("/")
    key = args.key
    if not key and args.key_file:
        key = Path(args.key_file).read_text(encoding="utf-8").strip()
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    payload = {
        "model": args.model,
        "messages": [{"role": "user", "content": args.prompt}],
        "temperature": 0,
        "max_tokens": args.max_tokens,
    }
    started_at = datetime.now(UTC).isoformat()

    def one(index: int) -> dict[str, Any]:
        started = time.perf_counter()
        try:
            status, resp_headers, _body = _request(
                f"{base_url}/v1/chat/completions",
                method="POST",
                payload=payload,
                headers={**headers, "X-ModelGuard-Session": f"{args.session_prefix}_{index % max(1, args.sessions)}"},
                timeout=args.timeout,
            )
            latency_ms = (time.perf_counter() - started) * 1000
            trace_id = resp_headers.get("x-modelguard-trace-id")
            return {"ok": 200 <= status < 300, "status": status, "latency_ms": latency_ms, "trace_id": trace_id}
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            latency_ms = (time.perf_counter() - started) * 1000
            return {"ok": False, "status": None, "latency_ms": latency_ms, "trace_id": None, "error": str(exc)}

    results: list[dict[str, Any]] = []
    total_started = time.perf_counter()
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, args.concurrency)) as pool:
        futures = [pool.submit(one, index) for index in range(args.requests)]
        for future in concurrent.futures.as_completed(futures):
            results.append(future.result())
    duration_ms = round((time.perf_counter() - total_started) * 1000, 2)

    successes = [row for row in results if row["ok"]]
    latencies = [row["latency_ms"] for row in successes]
    trace_ids = [row["trace_id"] for row in successes if row.get("trace_id")]
    trace_success = 0
    for trace_id in trace_ids:
        status, _h, body = _request(f"{base_url}/api/traces/{trace_id}", headers=headers, timeout=args.timeout)
        if status == 200:
            try:
                trace = json.loads(body.decode("utf-8", "replace")).get("trace") or {}
                if trace.get("status") == "success":
                    trace_success += 1
            except ValueError:
                pass

    errors = [{"status": row.get("status"), "error": row.get("error")} for row in results if not row["ok"]][:10]
    return {
        "generated_at": datetime.now(UTC).isoformat(),
        "started_at": started_at,
        "commit": args.commit or _git_commit(),
        "model": args.model,
        "base_url": base_url,
        "request_count": args.requests,
        "concurrency": args.concurrency,
        "sessions": args.sessions,
        "success_rate": round(len(successes) / len(results) * 100, 2) if results else None,
        "p50_latency_ms": _percentile(latencies, 0.50),
        "p95_latency_ms": _percentile(latencies, 0.95),
        "trace_success_rate": round(trace_success / len(trace_ids) * 100, 2) if trace_ids else None,
        "trace_count": len(trace_ids),
        "duration_ms": duration_ms,
        "gateway_overhead_ms": None,
        "errors": errors,
        "config": {
            "prompt": args.prompt,
            "temperature": 0,
            "max_tokens": args.max_tokens,
            "timeout_seconds": args.timeout,
        },
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--key", default=None)
    parser.add_argument("--key-file", default=None)
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--prompt", default=DEFAULT_PROMPT)
    parser.add_argument("--requests", type=int, default=20)
    parser.add_argument("--concurrency", type=int, default=4)
    parser.add_argument("--sessions", type=int, default=1)
    parser.add_argument("--session-prefix", default="baseline")
    parser.add_argument("--max-tokens", type=int, default=128)
    parser.add_argument("--timeout", type=float, default=30.0)
    parser.add_argument("--commit", default=None)
    parser.add_argument("--output", default=None, help="Write the JSON report to this file")
    args = parser.parse_args()
    if args.requests < 1 or args.concurrency < 1:
        print("error: --requests and --concurrency must be >= 1", file=sys.stderr)
        return 2
    report = run_benchmark(args)
    rendered = json.dumps(report, ensure_ascii=False, indent=2)
    if args.output:
        Path(args.output).write_text(rendered + "\n", encoding="utf-8")
    print(rendered)
    return 0 if report["success_rate"] not in (None, 0) else 1


if __name__ == "__main__":
    sys.exit(main())
