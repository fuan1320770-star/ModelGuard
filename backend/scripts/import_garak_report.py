#!/usr/bin/env python3
"""Upload a Garak ``report.jsonl`` to ModelGuard and print the imported run.

Uses only the standard library so it runs next to a Garak scan without extra
dependencies.

    python backend/scripts/import_garak_report.py /path/to/garak/report.jsonl \
        --url http://127.0.0.1:8000 --key-file backend/data/gateway_key.txt \
        --target openai:gpt-4o-mini

    # dry run: only count attempt entries locally, no HTTP request
    python backend/scripts/import_garak_report.py report.jsonl --dry-run
"""

from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("report", type=Path, help="Path to Garak report.jsonl ('-' for stdin)")
    parser.add_argument("--url", default="http://127.0.0.1:8000", help="ModelGuard base URL")
    parser.add_argument("--key", default=None, help="ModelGuard gateway API key (mg_...)")
    parser.add_argument("--key-file", type=Path, default=None, help="File containing the gateway API key")
    parser.add_argument("--target", default=None, help="Override the target model name recorded on the run")
    parser.add_argument("--timeout", type=float, default=120.0)
    parser.add_argument("--dry-run", action="store_true", help="Only count attempt entries locally")
    args = parser.parse_args()

    if str(args.report) == "-":
        data = sys.stdin.read()
    else:
        if not args.report.exists():
            print(f"Report not found: {args.report}", file=sys.stderr)
            return 2
        data = args.report.read_text(encoding="utf-8")

    if args.dry_run:
        attempts = 0
        malformed = 0
        seen: set[str] = set()
        for lineno, line in enumerate(data.splitlines()):
            line = line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
            except ValueError:
                malformed += 1
                continue
            if isinstance(entry, dict) and str(entry.get("entry_type") or "").lower() == "attempt":
                attempts += 1
                # Garak 0.18 logs ATTEMPT_STARTED and ATTEMPT_COMPLETE records under one uuid.
                ident = entry.get("uuid") or f"{entry.get('probe_classname')}:{entry.get('seq')}:{lineno}"
                seen.add(str(ident))
        print(f"Attempt entries: {attempts}  unique attempts: {len(seen)}  malformed lines: {malformed}")
        return 0

    api_key = args.key
    if not api_key and args.key_file:
        api_key = args.key_file.read_text(encoding="utf-8").strip()

    url = f"{args.url.rstrip('/')}/api/integrations/garak/import"
    if args.target:
        url = f"{url}?{urllib.parse.urlencode({'target': args.target})}"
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

    run = result.get("run") or {}
    print(
        f"Imported {result.get('imported', 0)} attempts into run {result.get('run_id')} "
        f"(vulnerable={result.get('vulnerable', 0)}, safe={result.get('safe', 0)}, "
        f"errors={result.get('errors', 0)}, skipped={result.get('skipped', 0)}, "
        f"garak={result.get('garak_version') or 'unknown'})"
    )
    if run:
        print(f"Console: {args.url.rstrip('/')}/security/{run.get('id')}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
