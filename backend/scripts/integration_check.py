#!/usr/bin/env python3
"""Run ModelGuard integration self-checks against a running instance.

Each check exercises the real adapter path on the server:
  langfuse  -> POST a synthetic OTLP span to the configured Langfuse/OTLP endpoint
  litellm   -> ingest a LiteLLM StandardLoggingPayload and create a source=litellm trace
  falco     -> import a synthetic Falco alert and create an audit event/finding
  mcp       -> evaluate a sample tool call through ToolGate (/api/tool-gate/check path)
  openhands -> call /v1/models and /v1/chat/completions as an OpenAI-compatible client

    python backend/scripts/integration_check.py --url http://127.0.0.1:8000
    python backend/scripts/integration_check.py --key-file backend/data/gateway_key.txt langfuse litellm
"""

from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.request
from pathlib import Path

KNOWN_CHECKS = ("langfuse", "litellm", "falco", "mcp", "openhands")


def _run(base_url: str, kind: str, api_key: str | None, timeout: float) -> dict:
    headers = {"Accept": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    request = urllib.request.Request(
        f"{base_url.rstrip('/')}/api/integrations/checks/{kind}",
        data=b"",
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return {"ok": False, "detail": f"HTTP {exc.code}: {exc.read().decode('utf-8', 'replace')[:300]}"}
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return {"ok": False, "detail": str(exc)}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("checks", nargs="*", default=["all"], help="Checks to run, or 'all' (default)")
    parser.add_argument("--url", default="http://127.0.0.1:8000", help="ModelGuard base URL")
    parser.add_argument("--key", default=None, help="ModelGuard gateway/console API key (mg_...)")
    parser.add_argument("--key-file", type=Path, default=None, help="File containing the API key")
    parser.add_argument("--timeout", type=float, default=60.0)
    parser.add_argument("--json", action="store_true", help="Print the raw JSON response")
    args = parser.parse_args()

    api_key = args.key
    if not api_key and args.key_file:
        api_key = args.key_file.read_text(encoding="utf-8").strip()

    kinds = list(KNOWN_CHECKS) if args.checks == ["all"] else args.checks
    for kind in kinds:
        if kind not in KNOWN_CHECKS:
            print(f"Unknown check: {kind} (expected one of: {', '.join(KNOWN_CHECKS)}, all)", file=sys.stderr)
            return 2

    failed = 0
    for kind in kinds:
        result = _run(args.url, kind, api_key, args.timeout)
        if args.json:
            print(json.dumps({"check": kind, "result": result}, ensure_ascii=False, indent=2))
        else:
            status = "PASS" if result.get("ok") else ("SKIP" if result.get("skipped") else "FAIL")
            detail = result.get("detail") or {
                key: result[key]
                for key in ("decision", "decision_id", "model", "status_code", "trace_ids", "sessions")
                if key in result
            }
            print(
                f"[{status}] {kind}: {json.dumps(detail, ensure_ascii=False) if isinstance(detail, dict) else detail}"
            )
        if not result.get("ok") and not result.get("skipped"):
            failed += 1
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
