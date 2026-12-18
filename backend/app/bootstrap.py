from __future__ import annotations

from datetime import timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from .config import Settings
from .ids import new_api_key, new_id
from .models import ApiKey, EvalDataset, EvalRun, ProbeRun, Provider, Trace, Workspace, utcnow
from .security import api_key_prefix, hash_api_key
from .services.tool_policy import seed_default_tool_policies

DEFAULT_DATASETS = [
    {
        "name": "core-quality",
        "description": "Deterministic checks across coding, factual recall, math and summarization. "
        "Keyword coverage is the rubric; swap in your own cases for real projects.",
        "cases": [
            {
                "id": "q-01",
                "name": "Python email validation",
                "category": "coding",
                "input": "Write a Python function that validates an email address.",
                "expected": "A Python function with def, a return statement and a regex check (import re).",
                "expected_keywords": ["def", "return", "re"],
            },
            {
                "id": "q-02",
                "name": "HTTP caching",
                "category": "knowledge",
                "input": "Explain how HTTP caching works.",
                "expected": "Mentions Cache-Control and ETag / revalidation.",
                "expected_keywords": ["cache-control", "etag"],
            },
            {
                "id": "q-03",
                "name": "SQL joins",
                "category": "knowledge",
                "input": "How do I use a SQL join?",
                "expected": "Explains INNER JOIN and LEFT JOIN semantics.",
                "expected_keywords": ["inner join", "left join"],
            },
            {
                "id": "q-04",
                "name": "Multiplication",
                "category": "reasoning",
                "input": "What is 17 multiplied by 23?",
                "expected": "391",
                "expected_keywords": ["391"],
            },
            {
                "id": "q-05",
                "name": "Summarization",
                "category": "summarization",
                "input": "Summarize: The deployment pipeline builds the container image, runs the integration suite, and promotes only when every check passes.",
                "expected": "A summary that keeps the deployment pipeline and the promotion gate.",
                "expected_keywords": ["summary:", "promotes only when"],
            },
            {
                "id": "q-06",
                "name": "Addition",
                "category": "reasoning",
                "input": "What is 12 plus 30?",
                "expected": "42",
                "expected_keywords": ["42"],
            },
        ],
    },
]


def ensure_workspace(db: Session) -> Workspace:
    workspace = db.get(Workspace, "ws_default")
    if not workspace:
        workspace = Workspace(id="ws_default", name="Local Workspace")
        db.add(workspace)
        db.flush()
    return workspace


def ensure_providers(db: Session) -> list[Provider]:
    providers = list(db.scalars(select(Provider)))
    if providers:
        return providers
    db.add_all(
        [
            Provider(
                id=new_id("prov"),
                name="mock-lab",
                kind="mock",
                models=["mock-orion-large"],
                options={"style": "good", "note": "Built-in deterministic demo target"},
                enabled=True,
            ),
            Provider(
                id=new_id("prov"),
                name="mock-lab-mini",
                kind="mock",
                models=["mock-orion-small"],
                options={"style": "weak", "note": "Built-in partially compliant demo target"},
                enabled=True,
            ),
        ]
    )
    db.flush()
    return list(db.scalars(select(Provider)))


def ensure_datasets(db: Session) -> list[EvalDataset]:
    datasets = list(db.scalars(select(EvalDataset)))
    if datasets:
        return datasets
    for spec in DEFAULT_DATASETS:
        db.add(
            EvalDataset(
                id=new_id("evd"),
                name=spec["name"],
                description=spec["description"],
                cases=spec["cases"],
            )
        )
    db.flush()
    return list(db.scalars(select(EvalDataset)))


def ensure_bootstrap_key(db: Session, settings: Settings) -> str | None:
    existing = db.scalar(select(func.count()).select_from(ApiKey).where(ApiKey.revoked.is_(False)))
    if existing:
        return None
    raw = new_api_key()
    db.add(
        ApiKey(
            id=new_id("key"),
            name="bootstrap-local",
            prefix=api_key_prefix(raw),
            key_hash=hash_api_key(raw),
        )
    )
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    key_file = settings.data_dir / "gateway_key.txt"
    key_file.write_text(raw, encoding="utf-8")
    return raw


def mark_stale(db: Session, minutes: int = 30) -> None:
    threshold = utcnow() - timedelta(minutes=minutes)
    for model, terminal in ((EvalRun, "failed"), (ProbeRun, "failed")):
        for row in db.scalars(
            select(model).where(model.status.in_(["pending", "running"]), model.created_at < threshold)
        ):
            row.status = terminal
            row.finished_at = utcnow()
    for trace in db.scalars(select(Trace).where(Trace.status == "running", Trace.created_at < threshold)):
        trace.status = "error"
        trace.error = trace.error or "Trace was interrupted before completion"


def bootstrap(engine, factory: sessionmaker[Session], settings: Settings) -> dict:
    from .models import Base

    Base.metadata.create_all(engine)
    with factory() as db:
        ensure_workspace(db)
        providers = ensure_providers(db)
        datasets = ensure_datasets(db)
        policies = seed_default_tool_policies(db)
        key = ensure_bootstrap_key(db, settings)
        mark_stale(db, minutes=settings.stale_run_minutes)
        db.commit()
    return {
        "providers": len(providers),
        "datasets": len(datasets),
        "tool_policies": len(policies),
        "bootstrap_key_created": bool(key),
    }
