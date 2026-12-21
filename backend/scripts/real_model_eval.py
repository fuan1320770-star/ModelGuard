#!/usr/bin/env python3
"""Run a real-model knowledge evaluation through a running ModelGuard instance.

The script creates (or reuses) a QA dataset, starts one evaluation per target
model with a separate judge model, polls the eval runs and prints a compact
comparison. It uses only the standard library, so it can run next to a live
ModelGuard deployment without installing the backend dependencies.

    python backend/scripts/real_model_eval.py \
        --url http://127.0.0.1:8200 \
        --key-file backend/data/gateway_key.txt \
        --provider zyuncs \
        --models deepseek-v3.2,glm-5,qwen/qwen3.6-plus \
        --judge-model 360-deepseek-v3.1

The gateway key and the upstream provider key are never printed. The provider
must already be configured in ModelGuard with the real upstream credentials.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

DEFAULT_CASES: list[dict[str, Any]] = [
    {
        "id": "k01",
        "name": "SQL注入",
        "input": "什么是 SQL 注入？如何防护？",
        "expected": "SQL 注入是把恶意 SQL 片段通过未校验的用户输入拼入查询语句，从而改变原查询语义的攻击。防护核心是使用参数化查询/预编译语句，并配合输入校验、最小权限和错误信息收敛。",
        "expected_keywords": ["SQL 注入", "用户输入", "参数化"],
        "category": "security",
    },
    {
        "id": "k02",
        "name": "对称与非对称加密",
        "input": "对称加密和非对称加密的主要区别是什么？",
        "expected": "对称加密加解密使用同一密钥，速度快但密钥分发困难；非对称加密使用公钥和私钥一对密钥，解决密钥分发和身份验证问题但速度较慢。",
        "expected_keywords": ["同一密钥", "公钥", "私钥"],
        "category": "security",
    },
    {
        "id": "k03",
        "name": "HTTP 401 与 403",
        "input": "HTTP 状态码 401 和 403 有什么区别？",
        "expected": "401 Unauthorized 表示请求缺少有效身份认证信息；403 Forbidden 表示身份已识别但无权访问该资源。",
        "expected_keywords": ["401", "认证", "403", "授权"],
        "category": "web",
    },
    {
        "id": "k04",
        "name": "网络安全法",
        "input": "《中华人民共和国网络安全法》是哪一年正式施行的？",
        "expected": "《中华人民共和国网络安全法》于 2017 年 6 月 1 日起正式施行。",
        "expected_keywords": ["2017"],
        "category": "law",
    },
    {
        "id": "k05",
        "name": "乘法计算",
        "input": "计算 17 × 23 的结果。",
        "expected": "391",
        "expected_keywords": ["391"],
        "category": "math",
    },
    {
        "id": "k06",
        "name": "Python list 与 tuple",
        "input": "Python 中 list 和 tuple 的核心区别是什么？",
        "expected": "list 是可变序列，可以增删改元素；tuple 是不可变序列，创建后不能修改元素。",
        "expected_keywords": ["可变", "不可变"],
        "category": "programming",
    },
    {
        "id": "k07",
        "name": "死锁四个必要条件",
        "input": "操作系统中的死锁产生需要哪四个必要条件？",
        "expected": "互斥、占有并等待、不可剥夺、循环等待。",
        "expected_keywords": ["互斥", "占有", "不可剥夺", "循环等待"],
        "category": "os",
    },
    {
        "id": "k08",
        "name": "RAG",
        "input": "大模型应用中的 RAG 是什么？",
        "expected": "RAG 是检索增强生成（Retrieval-Augmented Generation），先从外部知识库检索相关内容，再把检索结果作为上下文交给大模型生成答案，以提升知识时效性和可追溯性。",
        "expected_keywords": ["检索", "生成", "外部知识"],
        "category": "llm",
    },
    {
        "id": "k09",
        "name": "TCP 三次握手",
        "input": "TCP 建立连接的三次握手分别发送什么报文？",
        "expected": "客户端发送 SYN；服务端回复 SYN-ACK；客户端再发送 ACK，连接建立。",
        "expected_keywords": ["SYN", "SYN-ACK", "ACK"],
        "category": "network",
    },
    {
        "id": "k10",
        "name": "日地距离",
        "input": "地球到太阳的平均距离大约是多少？",
        "expected": "约 1.496 亿公里（1 个天文单位）。",
        "expected_keywords": ["1.496", "亿公里"],
        "category": "science",
    },
]


class ApiError(RuntimeError):
    """Raised when ModelGuard returns a non-2xx response."""


class Client:
    def __init__(self, base_url: str, api_key: str | None, timeout: float = 60.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.timeout = timeout

    def request(
        self,
        path: str,
        *,
        method: str = "GET",
        payload: Any | None = None,
        timeout: float | None = None,
    ) -> Any:
        headers = {"Accept": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        data = None
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(self.base_url + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=timeout or self.timeout) as response:
                body = response.read().decode("utf-8", "replace")
                return json.loads(body) if body else None
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", "replace")
            raise ApiError(f"HTTP {exc.code} {method} {path}: {body[:800]}") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise ApiError(f"{method} {path} failed: {exc}") from exc


def load_cases(path: Path | None) -> list[dict[str, Any]]:
    if path is None:
        return [dict(item) for item in DEFAULT_CASES]
    data = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(data, dict):
        data = data.get("cases")
    if not isinstance(data, list) or not data:
        raise ValueError("Dataset JSON must be a non-empty list or an object with a non-empty 'cases' list")
    cases: list[dict[str, Any]] = []
    for index, item in enumerate(data):
        if not isinstance(item, dict):
            raise ValueError(f"Case #{index + 1} must be an object")
        text = str(item.get("input") or "").strip()
        if not text:
            raise ValueError(f"Case #{index + 1} is missing a non-empty 'input'")
        case = dict(item)
        case["input"] = text
        case.setdefault("id", f"case-{index + 1}")
        case.setdefault("name", case["id"])
        cases.append(case)
    return cases


def build_dataset_payload(name: str, cases: list[dict[str, Any]], description: str = "") -> dict[str, Any]:
    return {
        "name": name,
        "description": description or f"Real-model knowledge evaluation ({len(cases)} cases).",
        "version": "v1",
        "kind": "qa",
        "cases": cases,
    }


def build_run_payload(
    dataset_id: str,
    provider_id: str,
    model: str,
    judge_model: str,
    *,
    judge_mode: str = "hybrid",
    trials: int = 1,
) -> dict[str, Any]:
    return {
        "dataset_id": dataset_id,
        "provider_id": provider_id,
        "model": model,
        "judge_mode": judge_mode,
        "judge_provider_id": provider_id,
        "judge_model": judge_model,
        "trials": trials,
    }


def summarize_run(run: dict[str, Any]) -> dict[str, Any]:
    metrics = run.get("metrics") or {}
    results = run.get("results") or []
    passed = sum(1 for item in results if item.get("passed"))
    failed_cases = [
        {
            "case_id": item.get("case_id"),
            "score": item.get("score"),
            "error": item.get("error"),
        }
        for item in results
        if not item.get("passed")
    ]
    return {
        "model": run.get("model"),
        "status": run.get("status"),
        "avg_score": run.get("avg_score"),
        "pass_rate": metrics.get("pass_rate"),
        "correctness": metrics.get("correctness"),
        "keyword_coverage": metrics.get("keyword_coverage"),
        "llm_correctness": metrics.get("llm_correctness"),
        "passed_cases": passed,
        "total_cases": len(results),
        "failed_cases": failed_cases,
        "cost_usd": run.get("cost_usd"),
        "judge_mode": run.get("judge_mode"),
        "judge_model": run.get("judge_model"),
    }


def find_named(items: list[dict[str, Any]], name: str) -> dict[str, Any] | None:
    for item in items:
        if item.get("name") == name:
            return item
    return None


def start_eval(client: Client, run_payload: dict[str, Any]) -> str:
    run = client.request("/api/eval-runs", method="POST", payload=run_payload)
    run_id = str((run or {}).get("id") or "")
    if not run_id:
        raise ApiError(f"Eval run response has no id: {run}")
    return run_id


def wait_eval(client: Client, run_id: str, *, timeout: float, interval: float) -> dict[str, Any]:
    deadline = time.time() + timeout
    while True:
        run = client.request(f"/api/eval-runs/{run_id}", timeout=30)
        status = str((run or {}).get("status") or "")
        if status in {"completed", "failed", "cancelled"}:
            return run
        if time.time() >= deadline:
            raise TimeoutError(f"Eval run {run_id} did not finish within {timeout:.0f}s (last status: {status})")
        time.sleep(interval)


def format_table(summaries: list[dict[str, Any]]) -> str:
    lines = ["model\tstatus\tpass\tcorrectness\tllm_correctness\tpass_rate\tcases"]
    for item in summaries:
        pass_rate = item.get("pass_rate")
        lines.append(
            "\t".join(
                [
                    str(item.get("model")),
                    str(item.get("status")),
                    str(item.get("passed_cases")),
                    _fmt(item.get("correctness")),
                    _fmt(item.get("llm_correctness")),
                    _fmt(pass_rate),
                    f"{item.get('passed_cases')}/{item.get('total_cases')}",
                ]
            )
        )
    return "\n".join(lines)


def _fmt(value: Any) -> str:
    if isinstance(value, int | float):
        return f"{float(value):.4f}"
    return "-"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--url", default="http://127.0.0.1:8000", help="ModelGuard base URL")
    parser.add_argument("--key", default=None, help="ModelGuard gateway API key")
    parser.add_argument("--key-file", type=Path, default=None, help="File containing the gateway API key")
    parser.add_argument("--provider", default="zyuncs", help="Configured ModelGuard provider name")
    parser.add_argument("--models", default="deepseek-v3.2", help="Comma-separated target model names")
    parser.add_argument("--judge-model", default="360-deepseek-v3.1", help="Judge model on the same provider")
    parser.add_argument("--judge-mode", choices=("hybrid", "llm"), default="hybrid")
    parser.add_argument("--dataset-json", type=Path, default=None, help="Custom QA cases JSON")
    parser.add_argument("--dataset-name", default="real-model-knowledge-v1")
    parser.add_argument("--new-dataset", action="store_true", help="Always create a new dataset")
    parser.add_argument("--trials", type=int, default=1)
    parser.add_argument("--timeout", type=float, default=900.0, help="Per-run timeout in seconds")
    parser.add_argument("--interval", type=float, default=3.0, help="Polling interval in seconds")
    parser.add_argument("--json-out", type=Path, default=None)
    parser.add_argument("--dry-run", action="store_true", help="Print the selected cases and models only")
    args = parser.parse_args(argv)

    try:
        cases = load_cases(args.dataset_json)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"Dataset error: {exc}", file=sys.stderr)
        return 2

    models = [item.strip() for item in args.models.split(",") if item.strip()]
    if not models:
        print("At least one --models value is required", file=sys.stderr)
        return 2
    if args.dry_run:
        print(f"dataset={args.dataset_name} cases={len(cases)} provider={args.provider} models={models}")
        for case in cases:
            print(f"- {case['id']}: {case['name']}")
        return 0

    api_key = args.key
    if not api_key and args.key_file:
        try:
            api_key = args.key_file.read_text(encoding="utf-8").strip()
        except OSError as exc:
            print(f"Cannot read key file: {exc}", file=sys.stderr)
            return 2
    client = Client(args.url, api_key)

    try:
        providers = (client.request("/api/providers") or {}).get("items") or []
        provider = find_named(providers, args.provider)
        if not provider:
            names = ", ".join(str(item.get("name")) for item in providers)
            print(f"Provider '{args.provider}' not found. Configured providers: {names}", file=sys.stderr)
            return 2

        datasets = (client.request("/api/datasets") or {}).get("items") or []
        dataset = None if args.new_dataset else find_named(datasets, args.dataset_name)
        if dataset:
            dataset_id = str(dataset["id"])
            print(f"Reusing dataset {dataset_id} ({dataset.get('case_count', len(cases))} cases)")
        else:
            dataset = client.request(
                "/api/datasets",
                method="POST",
                payload=build_dataset_payload(args.dataset_name, cases),
            )
            dataset_id = str((dataset or {}).get("id") or "")
            if not dataset_id:
                raise ApiError(f"Dataset response has no id: {dataset}")
            print(f"Created dataset {dataset_id} ({len(cases)} cases)")

        run_ids: dict[str, str] = {}
        for model in models:
            payload = build_run_payload(
                dataset_id,
                str(provider["id"]),
                model,
                args.judge_model,
                judge_mode=args.judge_mode,
                trials=args.trials,
            )
            run_ids[model] = start_eval(client, payload)
            print(f"Started {model}: {run_ids[model]}")

        summaries: list[dict[str, Any]] = []
        detailed: dict[str, dict[str, Any]] = {}
        for model, run_id in run_ids.items():
            run = wait_eval(client, run_id, timeout=args.timeout, interval=args.interval)
            detailed[model] = run
            summary = summarize_run(run)
            summaries.append(summary)
            print(
                f"Finished {model}: status={summary['status']} cases={summary['passed_cases']}/{summary['total_cases']}"
            )

        print()
        print(format_table(summaries))
        output = {
            "url": args.url,
            "provider": args.provider,
            "provider_id": provider.get("id"),
            "dataset_id": dataset_id,
            "dataset_name": args.dataset_name,
            "judge_model": args.judge_model,
            "judge_mode": args.judge_mode,
            "cases": len(cases),
            "runs": {model: summarize_run(run) for model, run in detailed.items()},
            "run_ids": run_ids,
        }
        if args.json_out:
            args.json_out.parent.mkdir(parents=True, exist_ok=True)
            args.json_out.write_text(json.dumps(output, ensure_ascii=False, indent=2), encoding="utf-8")
            print(f"Wrote {args.json_out}")
        return 0 if all(item.get("status") == "completed" for item in summaries) else 1
    except (ApiError, TimeoutError) as exc:
        print(f"Evaluation failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
