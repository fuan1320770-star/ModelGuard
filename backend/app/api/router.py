from __future__ import annotations

from fastapi import APIRouter

from . import (
    audit,
    closed_loop,
    datasets,
    demo,
    eval_runs,
    evaluators,
    integrations,
    jobs,
    keys,
    launch_governance,
    notifications,
    otlp,
    overview,
    probe_runs,
    prompt_experiments,
    prompts,
    providers,
    sandbox,
    skill_events,
    system,
    task_quality,
    tool_gate,
    traces,
    users,
)

api_router = APIRouter()
api_router.include_router(system.router)
api_router.include_router(overview.router)
api_router.include_router(traces.router)
api_router.include_router(providers.router)
api_router.include_router(keys.router)
api_router.include_router(users.router)
api_router.include_router(datasets.router)
api_router.include_router(eval_runs.router)
api_router.include_router(evaluators.router)
api_router.include_router(probe_runs.router)
api_router.include_router(jobs.router)
api_router.include_router(audit.router)
api_router.include_router(sandbox.router)
api_router.include_router(tool_gate.router)
api_router.include_router(tool_gate.approvals_router)
api_router.include_router(closed_loop.router)
api_router.include_router(prompts.router)
api_router.include_router(prompt_experiments.router)
api_router.include_router(skill_events.router)
api_router.include_router(task_quality.router)
api_router.include_router(launch_governance.router)
api_router.include_router(notifications.router)
api_router.include_router(integrations.router)
api_router.include_router(otlp.router)
api_router.include_router(demo.router)
