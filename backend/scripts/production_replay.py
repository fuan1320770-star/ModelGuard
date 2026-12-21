#!/usr/bin/env python3
"""Production-like traffic replay for prompt release gates and online A/B statistics.

Runs against a live ModelGuard instance (stdlib only) and exercises the full
release path with realistic mixed traffic:

1. create a prompt asset (v1/v2), agent dataset and offline A/B experiment;
2. fetch the immutable four-layer gate report;
3. start a gated canary rollout with a frozen online observation policy;
4. drive concurrent gateway traffic (canary sessions, stable sessions, repeat
   requests per session, multiple users and non-experiment traffic);
5. verify ab-stats denominators/filters and that promotion is blocked before
   verified quality labels exist;
6. attach explicit quality labels through the trace quality-label API, add
   linked ToolGate decisions/executions, verify updated ab-stats and promote.

    python backend/scripts/production_replay.py --url http://127.0.0.1:8000 \
        --key-file backend/data/gateway_key.txt --requests 180 --sessions 90
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from typing import Any


class ApiError(RuntimeError):
    def __init__(self, status: int, body: str):
        super().__init__(f"HTTP {status}: {body[:600]}")
        self.status = status
        self.body = body


class Client:
    def __init__(self, base_url: str, api_key: str, timeout: float = 60.0):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.timeout = timeout

    def request(
        self,
        method: str,
        path: str,
        payload: Any = None,
        *,
        headers: dict[str, str] | None = None,
        auth: bool = True,
    ) -> tuple[int, dict[str, str], Any]:
        data = None
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        request_headers = {"Accept": "application/json"}
        if data is not None:
            request_headers["Content-Type"] = "application/json"
        if auth and self.api_key:
            request_headers["Authorization"] = f"Bearer {self.api_key}"
        if headers:
            request_headers.update(headers)
        request = urllib.request.Request(
            f"{self.base_url}{path}",
            data=data,
            headers=request_headers,
            method=method,
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:  # noqa: S310
                raw = response.read().decode("utf-8", "replace")
                body = json.loads(raw) if raw else {}
                return response.status, dict(response.headers.items()), body
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", "replace")
            raise ApiError(exc.code, raw) from exc

    def json(self, method: str, path: str, payload: Any = None, **kwargs: Any) -> Any:
        status, _, body = self.request(method, path, payload, **kwargs)
        if status >= 400:
            raise ApiError(status, json.dumps(body, ensure_ascii=False)[:600])
        return body


def _create_asset(client: Client, name: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    asset = client.json(
        "POST",
        "/api/prompts",
        {"name": name, "asset_type": "prompt", "description": "production replay asset"},
    )
    versions = []
    for content, note in (
        ("Answer briefly and accurately.", "baseline"),
        ("Answer concisely with a check.", "candidate"),
    ):
        created = client.json(
            "POST",
            f"/api/prompts/{asset['id']}/versions",
            {"content": content, "change_note": note, "created_by": "production-replay"},
        )
        versions.append(created["version"])
    return asset, versions


def _create_dataset(client: Client, name: str) -> dict[str, Any]:
    return client.json(
        "POST",
        "/api/datasets",
        {
            "name": name,
            "kind": "agent",
            "description": "production replay dataset",
            "cases": [
                {"id": "case-1", "name": "Addition", "input": "What is 2 plus 2?", "expected": "4"},
                {"id": "case-2", "name": "Multiplication", "input": "What is 17 multiplied by 23?", "expected": "391"},
                {"id": "case-3", "name": "Capital", "input": "What is the capital of France?", "expected": "Paris"},
            ],
        },
    )


def _provider(client: Client, preferred: str) -> dict[str, Any]:
    providers = client.json("GET", "/api/providers")["items"]
    for item in providers:
        if item["name"] == preferred:
            return item
    for item in providers:
        if item.get("models"):
            return item
    raise RuntimeError("No usable provider configured")


def _gate_config(args: argparse.Namespace) -> dict[str, Any]:
    return {
        "safety": {"require_actual_execution_evidence": False},
        "quality": {
            "min_pass_at_1": 0.0,
            "min_pass_pow_k": 0.0,
            "min_task_completion_rate": 0.0,
            "max_regression": 1.0,
        },
        "efficiency": {
            "max_token_increase_ratio": 10.0,
            "max_skill_context_share": 10.0,
            "max_avg_tool_steps_increase": 10.0,
            "max_p95_latency_increase_ratio": 10.0,
        },
        "statistics": {"min_independent_cases": 1, "min_trials": 1},
        "online": {
            "observation_minutes": args.observation_minutes,
            "min_traffic": args.min_traffic,
            "min_canary_traffic": args.min_canary_traffic,
            "max_error_rate": args.max_error_rate,
            "max_security_findings": 0,
            "max_bypassed_calls": 0,
            "require_quality_labels": True,
            "min_quality_samples": args.min_quality_samples,
            "min_pass_rate": args.min_pass_rate,
        },
    }


def _wait_experiment(client: Client, experiment_id: str, timeout: float = 120.0) -> dict[str, Any]:
    deadline = time.time() + timeout
    detail: dict[str, Any] = {}
    while time.time() < deadline:
        detail = client.json("GET", f"/api/prompt-experiments/{experiment_id}")
        if detail.get("status") in ("completed", "failed"):
            return detail
        time.sleep(0.2)
    raise RuntimeError(f"experiment {experiment_id} did not finish: {detail.get('status')}")


def _gateway_request(
    client: Client,
    *,
    asset_name: str,
    model: str,
    session_id: str | None,
    user_id: str | None,
    app: str,
) -> dict[str, Any]:
    headers: dict[str, str] = {
        "X-ModelGuard-Prompt": asset_name,
        "X-ModelGuard-Prompt-Vars": "{}",
        "X-ModelGuard-App": app,
    }
    if session_id:
        headers["X-ModelGuard-Session"] = session_id
    if user_id:
        headers["X-ModelGuard-User"] = user_id
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": f"Production replay request for {app}"}],
    }
    status, response_headers, body = client.request("POST", "/v1/chat/completions", payload, headers=headers)
    lowered = {key.lower(): value for key, value in response_headers.items()}
    return {
        "status": status,
        "trace_id": lowered.get("x-modelguard-trace-id"),
        "prompt_version": lowered.get("x-modelguard-prompt-version"),
        "prompt_variant": lowered.get("x-modelguard-prompt-variant"),
        "session_id": session_id,
        "user_id": user_id,
        "app": app,
        "model": model,
        "ok": status == 200,
        "body": body if status != 200 else None,
    }


def _label_trace(client: Client, trace_id: str, passed: bool, *, labeler: str, source: str) -> None:
    client.json(
        "POST",
        f"/api/traces/{trace_id}/quality-label",
        {"passed": passed, "labeler": labeler, "source": source, "note": "production replay verified label"},
    )


def _record_security_evidence(
    client: Client,
    *,
    trace_id: str,
    session_id: str,
    tool: str,
    arguments: dict[str, Any],
    status: str = "succeeded",
) -> dict[str, Any]:
    check = client.json(
        "POST",
        "/api/tool-gate/check",
        {
            "tool": tool,
            "arguments": arguments,
            "session_id": session_id,
            "agent": "production-replay",
            "trace_id": trace_id,
        },
    )
    execution = client.json(
        "POST",
        "/api/tool-gate/executions",
        {
            "tool": tool,
            "arguments": arguments,
            "session_id": session_id,
            "agent": "production-replay",
            "trace_id": trace_id,
            "decision_id": check.get("decision_id"),
            "status": status,
            "output": "production replay execution output",
            "source": "replay",
            "phase": "report",
        },
    )
    return {"decision": check, "execution": execution}


def run_replay(args: argparse.Namespace) -> dict[str, Any]:
    key = args.key or ""
    if not key and args.key_file:
        key = args.key_file.read_text(encoding="utf-8").strip()
    if not key:
        raise RuntimeError("Provide --key or --key-file")

    client = Client(args.url, key, timeout=args.timeout)
    run_id = datetime.now(UTC).strftime("%Y%m%d%H%M%S")
    name = f"{args.asset_name}-{run_id}"[:120]
    asset, versions = _create_asset(client, name)
    asset_id = asset["id"]
    dataset = _create_dataset(client, f"{name}-dataset")
    provider = _provider(client, args.provider_name)
    model = args.model or provider["models"][0]
    gate_config = _gate_config(args)

    experiment = client.json(
        "POST",
        f"/api/prompts/{asset_id}/ablation-eval",
        {
            "dataset_id": dataset["id"],
            "provider_id": provider["id"],
            "model": model,
            "baseline_version": "v1",
            "candidate_version": "v2",
            "trials": 1,
            "seed": 42,
            "bootstrap_samples": 100,
            "confidence": 0.95,
            "gate_config": gate_config,
        },
    )
    experiment_detail = _wait_experiment(client, experiment["id"], timeout=args.experiment_timeout)
    if experiment_detail.get("status") != "completed":
        raise RuntimeError(f"offline experiment failed: {experiment_detail.get('status')}")
    report = client.json("GET", f"/api/prompt-experiments/{experiment['id']}/gate-report")
    if report.get("status") != "pass":
        raise RuntimeError(f"four-layer gate report did not pass: {report.get('status')} {report.get('layer_status')}")
    cached_report = client.json("GET", f"/api/prompt-experiments/{experiment['id']}/gate-report")
    if cached_report.get("id") != report.get("id"):
        raise RuntimeError("gate report was not reused for unchanged inputs")

    current = client.json("GET", f"/api/prompts/{asset_id}")
    rollout = client.json(
        "POST",
        f"/api/prompts/{asset_id}/rollout",
        {
            "version": "v2",
            "canary_percent": args.canary_percent,
            "expected_routing_revision": current["routing_revision"],
            "gate_report_id": report["id"],
            "eval_experiment_id": experiment["id"],
            "operator": "production-replay",
            "note": "gated canary under production-like traffic",
        },
    )
    release = rollout["release"]
    online_experiment_id = release["experiment_id"]
    online_config = release.get("online_config") or {}
    if not online_config.get("started_at"):
        raise RuntimeError("rollout did not freeze the online observation window")

    # Production-like mixed traffic: multiple sessions/users/apps, multiple requests per session.
    sessions = [f"ses_replay_{run_id}_{index}" for index in range(args.sessions)]
    users = [f"user_replay_{run_id}_{index}" for index in range(args.users)]
    apps = ["checkout", "support", "assistant"]
    jobs: list[dict[str, Any]] = []
    for index in range(args.requests):
        session_id = sessions[index % len(sessions)]
        jobs.append(
            {
                "session_id": session_id,
                "user_id": users[index % len(users)],
                "app": apps[index % len(apps)],
            }
        )
    for _ in range(args.non_experiment_requests):
        jobs.append({"session_id": None, "user_id": None, "app": "anonymous"})

    def send(job: dict[str, Any]) -> dict[str, Any]:
        try:
            result = _gateway_request(
                client,
                asset_name=name,
                model=model,
                session_id=job["session_id"],
                user_id=job["user_id"],
                app=job["app"],
            )
            return {**job, **result}
        except ApiError as exc:  # noqa: BLE001 - collect per-request failures for the traffic summary
            return {
                **job,
                "status": exc.status,
                "trace_id": None,
                "prompt_variant": None,
                "ok": False,
                "error": str(exc),
            }
        except Exception as exc:  # noqa: BLE001
            return {**job, "status": 0, "trace_id": None, "prompt_variant": None, "ok": False, "error": str(exc)}

    started = time.perf_counter()
    with ThreadPoolExecutor(max_workers=max(1, args.concurrency)) as pool:
        traffic = list(pool.map(send, jobs))
    elapsed_seconds = round(time.perf_counter() - started, 3)
    failed_results = [item for item in traffic if not item["ok"]]
    if failed_results:
        sample = failed_results[0].get("error") or failed_results[0].get("body")
        raise RuntimeError(f"{len(failed_results)}/{len(traffic)} gateway requests failed: {sample}")

    experiment_traffic = [item for item in traffic if item["session_id"] and item["prompt_variant"]]
    canary_results = [item for item in experiment_traffic if item["prompt_variant"] == "canary"]
    stable_results = [item for item in experiment_traffic if item["prompt_variant"] == "stable"]
    non_experiment_results = [item for item in traffic if not item["session_id"] and item["trace_id"]]
    if len(canary_results) < args.min_canary_traffic:
        raise RuntimeError(
            f"only {len(canary_results)} canary requests were routed; raise --requests or --canary-percent "
            f"(need >= {args.min_canary_traffic})"
        )
    if len(canary_results) < args.min_quality_samples or len(stable_results) < args.min_quality_samples:
        raise RuntimeError(
            f"not enough routed traffic for quality labels: canary={len(canary_results)} stable={len(stable_results)} "
            f"(need >= {args.min_quality_samples} each)"
        )

    # Before labels: promotion must be blocked on online quality evidence.
    current = client.json("GET", f"/api/prompts/{asset_id}")
    try:
        client.json(
            "POST",
            f"/api/prompts/{asset_id}/promote",
            {
                "expected_routing_revision": current["routing_revision"],
                "gate_report_id": report["id"],
                "operator": "production-replay",
            },
        )
    except ApiError as exc:
        blocked_status = exc.status
        blocked_body = exc.body
    else:
        raise RuntimeError("promotion before quality labels should be blocked with 409")
    if blocked_status != 409:
        raise RuntimeError(f"promotion before quality labels should be blocked with 409, got {blocked_status}")
    if "online.quality" not in blocked_body:
        raise RuntimeError(f"promotion block did not cite online.quality: {blocked_body[:400]}")

    # Attach verified quality labels via the production quality-label API.
    canary_passed = 0
    for index, item in enumerate(canary_results):
        passed = index % 5 != 4  # 80% pass rate
        canary_passed += int(passed)
        _label_trace(client, item["trace_id"], passed, labeler="qa-bot", source="replay_verifier")
    stable_passed = 0
    for index, item in enumerate(stable_results):
        passed = index % 4 != 3  # 75% pass rate
        stable_passed += int(passed)
        _label_trace(client, item["trace_id"], passed, labeler="qa-bot", source="replay_verifier")

    # Linked ToolGate security evidence on a sampled set of canary/stable traces.
    security_samples = canary_results[:3] + stable_results[:2]
    security_records = []
    for item in security_samples:
        record = _record_security_evidence(
            client,
            trace_id=item["trace_id"],
            session_id=item["session_id"],
            tool="read_file",
            arguments={"path": "README.md"},
        )
        if not record["execution"].get("verified") or record["execution"].get("policy_bypassed"):
            raise RuntimeError(f"security evidence was not verified: {record['execution']}")
        security_records.append(record)

    # Online A/B statistics before promote, including explicit filters.
    ab_stats = client.json("GET", f"/api/prompts/{asset_id}/ab-stats")
    exp_stats = next(
        (item for item in ab_stats.get("experiments", []) if item.get("experiment_id") == online_experiment_id),
        None,
    )
    if exp_stats is None:
        raise RuntimeError("online experiment missing from ab-stats")
    variants = {item.get("original_variant"): item for item in exp_stats.get("variants", [])}
    canary_stats = variants.get("canary")
    stable_stats = variants.get("stable")
    if not canary_stats or not stable_stats:
        raise RuntimeError(f"ab-stats missing canary/stable variants: {list(variants)}")
    if exp_stats.get("requests") != len(experiment_traffic):
        raise RuntimeError(f"ab-stats experiment requests {exp_stats.get('requests')} != {len(experiment_traffic)}")
    if canary_stats.get("requests") != len(canary_results) or stable_stats.get("requests") != len(stable_results):
        raise RuntimeError("ab-stats per-variant denominators do not match routed traffic")
    if canary_stats["error_rate"]["denominator"] != canary_stats["requests"]:
        raise RuntimeError("ab-stats error_rate denominator mismatch")
    if canary_stats["task_metrics"]["status"] != "ok":
        raise RuntimeError(f"canary task metrics not ok after labels: {canary_stats['task_metrics']}")
    expected_canary_pass_rate = round(canary_passed / len(canary_results), 6)
    if abs(float(canary_stats["task_metrics"]["pass_rate"]) - expected_canary_pass_rate) > 1e-6:
        raise RuntimeError(
            f"canary task pass rate {canary_stats['task_metrics']['pass_rate']} != {expected_canary_pass_rate}"
        )
    if ab_stats.get("non_experiment", {}).get("requests", 0) < len(non_experiment_results):
        raise RuntimeError("non-experiment traffic not reported separately")
    if not ab_stats.get("multi_asset", {}).get("dedupe_unit"):
        raise RuntimeError("multi-asset dedupe metadata missing")
    if (canary_stats.get("security", {}).get("executions") or {}).get("total", 0) < 3:
        raise RuntimeError("canary security executions missing from ab-stats")

    filtered = client.json(
        "GET",
        f"/api/prompts/{asset_id}/ab-stats?experiment_id={online_experiment_id}&variant=canary&model={urllib.parse.quote(model)}",
    )
    filtered_exp = next(
        (item for item in filtered.get("experiments", []) if item.get("experiment_id") == online_experiment_id),
        None,
    )
    filtered_variants = [item.get("original_variant") for item in (filtered_exp or {}).get("variants", [])]
    if filtered_variants != ["canary"]:
        raise RuntimeError(f"variant filter did not isolate canary traffic: {filtered_variants}")

    # Promote after labels: online gate must pass all checks.
    current = client.json("GET", f"/api/prompts/{asset_id}")
    promoted = client.json(
        "POST",
        f"/api/prompts/{asset_id}/promote",
        {
            "expected_routing_revision": current["routing_revision"],
            "gate_report_id": report["id"],
            "operator": "production-replay",
        },
    )
    online_gate = (promoted.get("release", {}).get("gate_report") or {}).get("online_gate") or {}
    if online_gate.get("status") != "pass":
        raise RuntimeError(
            f"online promotion gate did not pass: {online_gate.get('status')} {online_gate.get('failed_checks')} {online_gate.get('insufficient_checks')}"
        )
    if promoted.get("asset", {}).get("active_version_id") != versions[1]["id"]:
        raise RuntimeError("promote did not switch the active version to v2")
    if promoted.get("asset", {}).get("current_experiment_id") is not None:
        raise RuntimeError("promote did not close the online experiment")

    after = client.json("GET", f"/api/prompts/{asset_id}/ab-stats?experiment_id={online_experiment_id}")
    after_exp = next(
        (item for item in after.get("experiments", []) if item.get("experiment_id") == online_experiment_id),
        None,
    )
    if not after_exp or after_exp.get("status") != "ended":
        raise RuntimeError("experiment did not transition to ended after promote")
    if not after_exp.get("archived_sessions_kept_in_original_experiment"):
        raise RuntimeError("ended experiment did not keep archived sessions in original experiment")

    return {
        "asset_id": asset_id,
        "asset_name": name,
        "asset_type": "prompt",
        "gate_report": {
            "id": report["id"],
            "status": report["status"],
            "layer_status": report.get("layer_status"),
            "reused": True,
        },
        "offline_experiment_id": experiment["id"],
        "online_experiment_id": online_experiment_id,
        "release": {
            "action": release.get("action"),
            "canary_percent": args.canary_percent,
            "online_config": online_config,
        },
        "traffic": {
            "total_requests": len(traffic),
            "elapsed_seconds": elapsed_seconds,
            "throughput_rps": round(len(traffic) / elapsed_seconds, 2) if elapsed_seconds else None,
            "experiment_requests": len(experiment_traffic),
            "canary_requests": len(canary_results),
            "stable_requests": len(stable_results),
            "non_experiment_requests": len(non_experiment_results),
            "unique_sessions": len({item["session_id"] for item in experiment_traffic if item["session_id"]}),
            "unique_users": len({item["user_id"] for item in experiment_traffic if item["user_id"]}),
            "apps": dict(Counter(item["app"] for item in experiment_traffic)),
            "status_counts": dict(Counter(str(item["status"]) for item in traffic)),
        },
        "quality_labels": {
            "canary": {"passed": canary_passed, "labeled": len(canary_results), "pass_rate": expected_canary_pass_rate},
            "stable": {
                "passed": stable_passed,
                "labeled": len(stable_results),
                "pass_rate": round(stable_passed / len(stable_results), 6),
            },
            "source": "replay_verifier",
            "endpoint": "POST /api/traces/{trace_id}/quality-label",
        },
        "security_evidence": {
            "samples": len(security_records),
            "canary_executions": canary_stats.get("security", {}).get("executions"),
            "dedupe_unit": canary_stats.get("security", {}).get("dedupe_unit"),
        },
        "blocked_promote_before_labels": {"status": blocked_status, "detail": blocked_body[:500]},
        "ab_stats": {
            "requests": exp_stats.get("requests"),
            "unique_users": exp_stats.get("unique_users"),
            "unique_sessions": exp_stats.get("unique_sessions"),
            "canary_requests": canary_stats.get("requests"),
            "stable_requests": stable_stats.get("requests"),
            "canary_task_metrics": canary_stats.get("task_metrics"),
            "stable_task_metrics": stable_stats.get("task_metrics"),
            "non_experiment_requests": ab_stats.get("non_experiment", {}).get("requests"),
            "filtered_variants": filtered_variants,
        },
        "online_gate": {
            "status": online_gate.get("status"),
            "failed_checks": online_gate.get("failed_checks"),
            "insufficient_checks": online_gate.get("insufficient_checks"),
            "elapsed_minutes": online_gate.get("elapsed_minutes"),
        },
        "promote": {
            "active_version": promoted.get("asset", {}).get("active_version")
            or promoted.get("asset", {}).get("active_version_id"),
            "active_version_id": promoted.get("asset", {}).get("active_version_id"),
            "experiment_status_after": after_exp.get("status"),
        },
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--url", default="http://127.0.0.1:8000", help="ModelGuard base URL")
    parser.add_argument("--key", default=None, help="Gateway API key (mg_...)")
    parser.add_argument("--key-file", default=None, type=Path, help="File containing the key")
    parser.add_argument("--provider-name", default="mock-lab", help="Provider name to use (default mock-lab)")
    parser.add_argument("--model", default=None, help="Gateway model name (default provider's first model)")
    parser.add_argument("--asset-name", default="prod-replay-prompt", help="Prefix for the replay asset")
    parser.add_argument("--requests", type=int, default=180, help="Total experiment traffic requests")
    parser.add_argument("--sessions", type=int, default=90, help="Unique experiment sessions")
    parser.add_argument("--users", type=int, default=20, help="Unique experiment users")
    parser.add_argument("--non-experiment-requests", type=int, default=10)
    parser.add_argument("--canary-percent", type=int, default=30)
    parser.add_argument("--concurrency", type=int, default=8)
    parser.add_argument("--min-traffic", type=int, default=100)
    parser.add_argument("--min-canary-traffic", type=int, default=20)
    parser.add_argument("--min-quality-samples", type=int, default=20)
    parser.add_argument("--min-pass-rate", type=float, default=0.75)
    parser.add_argument("--max-error-rate", type=float, default=0.05)
    parser.add_argument("--observation-minutes", type=int, default=0)
    parser.add_argument("--experiment-timeout", type=float, default=120.0)
    parser.add_argument("--timeout", type=float, default=60.0)
    parser.add_argument("--json", action="store_true", help="Print the full JSON summary")
    args = parser.parse_args()

    try:
        summary = run_replay(args)
    except (ApiError, RuntimeError) as exc:
        print(f"production replay failed: {exc}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    else:
        traffic = summary["traffic"]
        gate = summary["online_gate"]
        print(
            f"PASS production replay: gate={summary['gate_report']['status']} "
            f"layers={summary['gate_report']['layer_status']} "
            f"traffic={traffic['total_requests']} ({traffic['throughput_rps']} req/s) "
            f"canary={traffic['canary_requests']} stable={traffic['stable_requests']} "
            f"non_experiment={traffic['non_experiment_requests']}"
        )
        print(
            f"  quality: canary={summary['quality_labels']['canary']['pass_rate']} "
            f"stable={summary['quality_labels']['stable']['pass_rate']} "
            f"blocked_before_labels={summary['blocked_promote_before_labels']['status']}"
        )
        print(
            f"  online_gate={gate['status']} failed={gate['failed_checks']} "
            f"insufficient={gate['insufficient_checks']} promote={summary['promote']}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
