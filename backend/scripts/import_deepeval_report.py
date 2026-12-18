#!/usr/bin/env python3
"""Upload a DeepEval evaluation report (JSON) to ModelGuard.

Uses only the standard library, so it runs next to a DeepEval evaluation
without extra dependencies. Accepts the ``EvaluationResult`` JSON written by
DeepEval, a ``{"test_results": [...]}`` wrapper, or a plain JSON array of test
results.

    python backend/scripts/import_deepeval_report.py deepeval.json \
        --url http://127.0.0.1:8000 --key-file backend/data/gateway_key.txt

    # dry run: only count test cases locally, no HTTP request
    python backend/scripts/import_deepeval_report.py deepeval.json --dry-run
"""

from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

LIST_KEYS = ("test_results", "testResults", "results", "cases", "evaluations", "entries", "records", "tests")


def _count_cases(payload: Any) -> int:
    if isinstance(payload, list):
        return len(payload)
    if isinstance(payload, dict):
        report = payload.get("report")
        if report is not None:
            if isinstance(report, str):
                try:
                    return _count_cases(json.loads(report))
                except ValueError:
                    return 0
            return _count_cases(report)
        for key in LIST_KEYS:
            value = payload.get(key)
            if isinstance(value, list):
                return len(value)
        return 1
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("report", type=Path, help="Path to the DeepEval JSON report ('-' for stdin)")
    parser.add_argument("--url", default="http://127.0.0.1:8000", help="ModelGuard base URL")
    parser.add_argument("--key", default=None, help="ModelGuard gateway API key (mg_...)")
    parser.add_argument("--key-file", type=Path, default=None, help="File containing the gateway API key")
    parser.add_argument("--target", default=None, help="Override the model name recorded on the run")
    parser.add_argument("--timeout", type=float, default=120.0)
    parser.add_argument("--dry-run", action="store_true", help="Only count test cases locally")
    args = parser.parse_args()

    if str(args.report) == "-":
        data = sys.stdin.read()
    else:
        if not args.report.exists():
            print(f"Report not found: {args.report}", file=sys.stderr)
            return 2
        data = args.report.read_text(encoding="utf-8")

    try:
        payload = json.loads(data)
    except ValueError:
        print("Report is not valid JSON", file=sys.stderr)
        return 2

    if args.dry_run:
        dataset_name = ""
        if isinstance(payload, dict):
            for key in ("dataset_name", "evaluation_name", "test_run_name", "run_name", "name"):
                if payload.get(key):
                    dataset_name = str(payload[key])
                    break
        print(f"Test cases: {_count_cases(payload)}  dataset: {dataset_name or '(default)'}")
        return 0

    api_key = args.key
    if not api_key and args.key_file:
        api_key = args.key_file.read_text(encoding="utf-8").strip()

    url = f"{args.url.rstrip('/')}/api/integrations/deepeval/import"
    if args.target:
        url = f"{url}?{urllib.parse.urlencode({'target': args.target})}"
    headers = {"Content-Type": "application/json; charset=utf-8"}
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
        f"Imported {result.get('imported', 0)} test cases into run {result.get('run_id')} "
        f"(passed={result.get('passed', 0)}, failed={result.get('failed', 0)}, "
        f"skipped={result.get('skipped', 0)}, avg={result.get('avg_score', 0)})"
    )
    if run:
        print(f"Console: {args.url.rstrip('/')}/evaluations/{run.get('id')}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
