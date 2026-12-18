#!/usr/bin/env python3
"""Upload Falco alerts (JSON or JSONL) to ModelGuard's runtime audit timeline.

Uses only the standard library. Accepts one alert object, a JSON array,
``{"alerts": [...]}`` or JSONL text (one alert per line, as produced by
``falco -o json_output=true``).

    python backend/scripts/import_falco_alerts.py falco_alerts.jsonl \
        --url http://127.0.0.1:8000 --key-file backend/data/gateway_key.txt \
        --session-id ses_demo_coding_01

    # dry run: only count alerts locally, no HTTP request
    python backend/scripts/import_falco_alerts.py falco_alerts.jsonl --dry-run
"""

from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from pathlib import Path
from typing import Any


def _entries(payload: Any) -> list[Any]:
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        for key in ("alerts", "events", "items", "data"):
            value = payload.get(key)
            if isinstance(value, list):
                return value
        if "rule" in payload:
            return [payload]
    return []


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("report", type=Path, help="Path to the Falco alerts JSON/JSONL file ('-' for stdin)")
    parser.add_argument("--url", default="http://127.0.0.1:8000", help="ModelGuard base URL")
    parser.add_argument("--key", default=None, help="ModelGuard gateway API key (mg_...)")
    parser.add_argument("--key-file", type=Path, default=None, help="File containing the gateway API key")
    parser.add_argument("--session-id", default=None, help="Override the audit session id for every alert")
    parser.add_argument("--timeout", type=float, default=120.0)
    parser.add_argument("--dry-run", action="store_true", help="Only count alerts locally")
    args = parser.parse_args()

    if str(args.report) == "-":
        data = sys.stdin.read()
    else:
        if not args.report.exists():
            print(f"Report not found: {args.report}", file=sys.stderr)
            return 2
        data = args.report.read_text(encoding="utf-8")

    if args.dry_run:
        alerts = 0
        skipped = 0
        priorities: Counter[str] = Counter()
        try:
            parsed = json.loads(data)
        except ValueError:
            parsed = None
        if parsed is not None:
            for entry in _entries(parsed):
                if isinstance(entry, dict) and str(entry.get("rule") or "").strip():
                    alerts += 1
                    priorities[str(entry.get("priority") or "warning").lower()] += 1
                else:
                    skipped += 1
        else:
            for line in data.splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except ValueError:
                    skipped += 1
                    continue
                if isinstance(entry, dict) and str(entry.get("rule") or "").strip():
                    alerts += 1
                    priorities[str(entry.get("priority") or "warning").lower()] += 1
                else:
                    skipped += 1
        summary = ", ".join(f"{name}={count}" for name, count in sorted(priorities.items())) or "none"
        print(f"Alerts: {alerts}  skipped: {skipped}  priorities: {summary}")
        return 0

    api_key = args.key
    if not api_key and args.key_file:
        api_key = args.key_file.read_text(encoding="utf-8").strip()

    url = f"{args.url.rstrip('/')}/api/integrations/falco/alerts"
    if args.session_id:
        url = f"{url}?{urllib.parse.urlencode({'session_id': args.session_id})}"
    headers = {"Content-Type": "text/plain; charset=utf-8"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    request = urllib.request.Request(url, data=data.encode("utf-8"), headers=headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=args.timeout) as response:  # noqa: S310
            result = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        print(f"Import failed: HTTP {exc.code} {exc.read().decode('utf-8', 'replace')}", file=sys.stderr)
        return 1
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        print(f"Import failed: {exc}", file=sys.stderr)
        return 1

    sessions = result.get("sessions") or []
    print(
        f"Imported {result.get('ingested', 0)} Falco alerts into {len(sessions)} session(s) "
        f"(findings={result.get('findings_created', 0)}, skipped={result.get('skipped', 0)})"
    )
    for session in sessions:
        print(f"Console: {args.url.rstrip('/')}/audit/{session}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
