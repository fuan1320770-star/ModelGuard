from __future__ import annotations

import secrets

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import Settings
from ..models import AssetEvalBinding, EvalDataset, PromptAsset, PromptRelease
from ..schemas import (
    AblationEvalIn,
    AssetEvalBindingIn,
    PromptAssetCreate,
    PromptClearOverrideIn,
    PromptPromoteIn,
    PromptRollbackIn,
    PromptRolloutIn,
    PromptVersionCreate,
)
from ..serializers import (
    prompt_asset_public,
    prompt_experiment_public,
    prompt_release_public,
    prompt_resolution_public,
    prompt_version_public,
)
from ..services.dataset_governance import (
    DatasetGovernanceError,
    DatasetGovernanceNotFound,
    approved_revision,
    binding_public,
    create_asset_binding,
    get_revision,
)
from ..services.online_stats import compute_ab_stats
from ..services.prompt_experiments import (
    ExperimentNotFoundError,
    ExperimentValidationError,
    create_prompt_experiment,
    run_experiment,
)
from ..services.prompt_packages import PromptPackageError, export_package, package_files_from_zip
from ..services.prompt_routing import (
    clear_override_prompt,
    find_asset_by_ref,
    promote_prompt,
    resolve_prompt,
    rollback_prompt,
    rollout_prompt,
)
from ..services.prompt_service import (
    PromptConflictError,
    PromptNotFoundError,
    PromptValidationError,
    create_asset,
    create_prompt_version,
    diff_versions,
    find_version,
    list_versions,
    package_hash_for_version,
)
from .deps import get_db, get_runtime_settings

router = APIRouter(prefix="/api/prompts", tags=["prompts"])


def _asset_or_404(db: Session, asset_id: str, workspace_id: str | None = None) -> PromptAsset:
    asset = db.get(PromptAsset, asset_id)
    if not asset or (workspace_id is not None and asset.workspace_id != workspace_id):
        raise HTTPException(status_code=404, detail="Prompt asset not found")
    return asset


@router.get("")
def list_prompts(
    workspace_id: str = "ws_default",
    asset_type: str | None = None,
    status: str | None = None,
    db: Session = Depends(get_db),
):
    if asset_type is not None and asset_type not in ("prompt", "skill", "tool"):
        raise HTTPException(status_code=422, detail="asset_type must be 'prompt', 'skill' or 'tool'")
    if status is not None and status not in ("active", "archived"):
        raise HTTPException(status_code=422, detail="status must be 'active' or 'archived'")
    stmt = select(PromptAsset).where(PromptAsset.workspace_id == workspace_id)
    if asset_type is not None:
        stmt = stmt.where(PromptAsset.asset_type == asset_type)
    if status is not None:
        stmt = stmt.where(PromptAsset.status == status)
    assets = list(db.scalars(stmt.order_by(PromptAsset.created_at)))
    return {"items": [prompt_asset_public(item) for item in assets]}


@router.post("", status_code=201)
def create_prompt(payload: PromptAssetCreate, db: Session = Depends(get_db)):
    try:
        asset = create_asset(
            db,
            workspace_id=payload.workspace_id,
            name=payload.name,
            asset_type=payload.asset_type,
            description=payload.description,
        )
    except PromptConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except PromptValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return prompt_asset_public(asset)


@router.post("/package-files/parse")
async def parse_package_archive(
    request: Request,
    settings: Settings = Depends(get_runtime_settings),
):
    data = await request.body()
    if not data:
        raise HTTPException(status_code=422, detail="ZIP archive body is empty")
    if len(data) > max(settings.prompt_package_max_total_bytes * 2, 1_000_000):
        raise HTTPException(status_code=413, detail="ZIP archive is too large")
    try:
        files = package_files_from_zip(data, settings)
    except PromptPackageError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {
        "files": files,
        "count": len(files),
        "total_bytes": sum(int(item.get("size") or 0) for item in files),
    }


@router.get("/{asset_id}")
def get_prompt(asset_id: str, workspace_id: str = "ws_default", db: Session = Depends(get_db)):
    asset = _asset_or_404(db, asset_id, workspace_id)
    return prompt_asset_public(asset, list_versions(db, asset.id))


@router.post("/{asset_id}/versions", status_code=201)
def create_version(
    asset_id: str,
    payload: PromptVersionCreate,
    workspace_id: str = "ws_default",
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_runtime_settings),
):
    asset = _asset_or_404(db, asset_id, workspace_id)
    try:
        version = create_prompt_version(db, settings, asset_id, payload)
    except PromptNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PromptConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except (PromptValidationError, PromptPackageError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    db.refresh(asset)
    return {"version": prompt_version_public(version), "asset": prompt_asset_public(asset)}


@router.get("/{asset_id}/versions/{version_or_id}/package")
def get_version_package(
    asset_id: str,
    version_or_id: str,
    workspace_id: str = "ws_default",
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_runtime_settings),
):
    asset = _asset_or_404(db, asset_id, workspace_id)
    version = find_version(db, asset.id, version_or_id)
    if not version:
        raise HTTPException(status_code=404, detail="Version not found")
    if not version.package_ref:
        raise HTTPException(status_code=404, detail="This version has no stored package")
    try:
        files = export_package(settings, version.package_ref, version.package_manifest or [])
    except PromptPackageError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {
        "asset_id": asset.id,
        "version_id": version.id,
        "version": version.version,
        "package_ref": version.package_ref,
        "package_hash": package_hash_for_version(version),
        "manifest": version.package_manifest or [],
        "files": files,
    }


@router.get("/{asset_id}/diff")
def diff_prompt_versions(
    asset_id: str,
    from_version: str | None = None,
    to_version: str | None = None,
    workspace_id: str = "ws_default",
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_runtime_settings),
):
    asset = _asset_or_404(db, asset_id, workspace_id)
    versions = list_versions(db, asset.id)
    if not versions:
        raise HTTPException(status_code=422, detail="Asset has no versions to diff")

    if to_version is not None:
        right = find_version(db, asset.id, to_version)
        if not right:
            raise HTTPException(status_code=404, detail=f"Version not found: {to_version}")
    else:
        right = versions[-1]

    if from_version is not None:
        left = find_version(db, asset.id, from_version)
        if not left:
            raise HTTPException(status_code=404, detail=f"Version not found: {from_version}")
    else:
        position = next((index for index, item in enumerate(versions) if item.id == right.id), None)
        if position is None or position == 0:
            raise HTTPException(status_code=422, detail="No previous version to diff against; pass from_version")
        left = versions[position - 1]

    if left.id == right.id:
        raise HTTPException(status_code=422, detail="from_version and to_version must be different versions")

    try:
        diff = diff_versions(settings, left, right)
    except PromptPackageError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    diff["asset_id"] = asset.id
    return diff


def _require_admin_key(request: Request, settings: Settings = Depends(get_runtime_settings)) -> None:
    expected = settings.prompt_admin_key.strip()
    if not expected:
        return
    provided = request.headers.get("x-modelguard-admin-key") or ""
    if not provided or not secrets.compare_digest(provided, expected):
        raise HTTPException(status_code=403, detail="Invalid or missing X-ModelGuard-Admin-Key")


def _release_response(db: Session, release: PromptRelease, impact: dict[str, object]) -> dict[str, object]:
    asset = db.get(PromptAsset, release.asset_id)
    return {
        "release": prompt_release_public(release),
        "asset": prompt_asset_public(asset) if asset else None,
        "impact": impact,
    }


@router.get("/{id_or_name}/resolve")
def resolve_prompt_endpoint(
    id_or_name: str,
    request: Request,
    session_id: str | None = None,
    user_id: str | None = None,
    workspace_id: str | None = None,
    version: str | None = None,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_runtime_settings),
):
    from ..gateway import authorize_request

    api_key_row = authorize_request(request, db, settings)
    workspace = api_key_row.workspace_id if api_key_row else (workspace_id or "ws_default")
    try:
        asset = find_asset_by_ref(db, workspace, id_or_name)
        resolution = resolve_prompt(
            db,
            settings,
            asset.id,
            session_id=session_id,
            user_id=user_id,
            pinned_version_id=version or None,
        )
    except PromptNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PromptConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except PromptValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return prompt_resolution_public(resolution)


@router.get("/{asset_id}/releases")
def list_releases(asset_id: str, workspace_id: str = "ws_default", db: Session = Depends(get_db)):
    asset = _asset_or_404(db, asset_id, workspace_id)
    releases = list(
        db.scalars(
            select(PromptRelease)
            .where(PromptRelease.asset_id == asset.id)
            .order_by(PromptRelease.created_at.desc(), PromptRelease.id.desc())
        )
    )
    return {"asset_id": asset.id, "items": [prompt_release_public(item) for item in releases]}


@router.get("/{asset_id}/ab-stats")
def prompt_ab_stats(
    asset_id: str,
    experiment_id: str | None = None,
    version_id: str | None = None,
    variant: str | None = None,
    model: str | None = None,
    app: str | None = None,
    provider_id: str | None = None,
    start_time: str | None = None,
    end_time: str | None = None,
    workspace_id: str = "ws_default",
    db: Session = Depends(get_db),
):
    asset = _asset_or_404(db, asset_id, workspace_id)
    try:
        return compute_ab_stats(
            db,
            asset,
            experiment_id=experiment_id,
            version_id=version_id,
            variant=variant,
            model=model,
            app=app,
            provider_id=provider_id,
            start_time=start_time,
            end_time=end_time,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get("/{asset_id}/eval-bindings")
def list_asset_eval_bindings(
    asset_id: str,
    workspace_id: str = "ws_default",
    db: Session = Depends(get_db),
):
    asset = _asset_or_404(db, asset_id, workspace_id)
    bindings = list(
        db.scalars(
            select(AssetEvalBinding)
            .where(AssetEvalBinding.asset_id == asset.id)
            .order_by(AssetEvalBinding.created_at.desc())
        )
    )
    return {"items": [binding_public(binding) for binding in bindings]}


@router.post("/{asset_id}/eval-bindings", status_code=201)
def create_asset_eval_binding(
    asset_id: str,
    payload: AssetEvalBindingIn,
    workspace_id: str = "ws_default",
    db: Session = Depends(get_db),
):
    asset = _asset_or_404(db, asset_id, workspace_id)
    dataset = db.get(EvalDataset, payload.dataset_id)
    if dataset is None or dataset.workspace_id != asset.workspace_id:
        raise HTTPException(status_code=404, detail="Dataset not found")
    revision = None
    if payload.dataset_revision_id:
        try:
            revision = get_revision(db, dataset, payload.dataset_revision_id)
        except DatasetGovernanceNotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
    else:
        revision = approved_revision(db, dataset)
    if revision is None:
        raise HTTPException(
            status_code=409,
            detail="Dataset has no approved or frozen revision; freeze a revision before binding it",
        )
    try:
        binding = create_asset_binding(
            db,
            asset=asset,
            dataset=dataset,
            revision=revision,
            roles=payload.roles,
            application_id=payload.application_id,
            risk_level=payload.risk_level,
            policy=payload.policy,
            created_by=payload.created_by,
        )
    except DatasetGovernanceError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    db.commit()
    return binding_public(binding)


@router.post("/{asset_id}/rollout")
def rollout(
    asset_id: str,
    payload: PromptRolloutIn,
    workspace_id: str = "ws_default",
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_runtime_settings),
    _: None = Depends(_require_admin_key),
):
    try:
        release, impact = rollout_prompt(db, asset_id, payload, workspace_id=workspace_id, settings=settings)
    except PromptNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PromptConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except PromptValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return _release_response(db, release, impact)


@router.post("/{asset_id}/promote")
def promote(
    asset_id: str,
    payload: PromptPromoteIn,
    workspace_id: str = "ws_default",
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_runtime_settings),
    _: None = Depends(_require_admin_key),
):
    try:
        release, impact = promote_prompt(db, asset_id, payload, workspace_id=workspace_id, settings=settings)
    except PromptNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PromptConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except PromptValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return _release_response(db, release, impact)


@router.post("/{asset_id}/rollback")
def rollback(
    asset_id: str,
    payload: PromptRollbackIn,
    workspace_id: str = "ws_default",
    db: Session = Depends(get_db),
    _: None = Depends(_require_admin_key),
):
    try:
        release, impact = rollback_prompt(db, asset_id, payload, workspace_id=workspace_id)
    except PromptNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PromptConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except PromptValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return _release_response(db, release, impact)


@router.post("/{asset_id}/ablation-eval", status_code=202)
def create_ablation_eval(
    asset_id: str,
    payload: AblationEvalIn,
    background: BackgroundTasks,
    request: Request,
    workspace_id: str = "ws_default",
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_runtime_settings),
    _: None = Depends(_require_admin_key),
):
    try:
        experiment = create_prompt_experiment(db, settings, asset_id, payload, workspace_id=workspace_id)
    except ExperimentNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ExperimentValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    db.commit()
    db.refresh(experiment)
    background.add_task(run_experiment, experiment.id, request.app.state.session_factory, settings)
    return prompt_experiment_public(experiment)


@router.post("/{asset_id}/clear-override")
def clear_override(
    asset_id: str,
    payload: PromptClearOverrideIn,
    workspace_id: str = "ws_default",
    db: Session = Depends(get_db),
    _: None = Depends(_require_admin_key),
):
    try:
        release, impact = clear_override_prompt(db, asset_id, payload, workspace_id=workspace_id)
    except PromptNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PromptConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except PromptValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return _release_response(db, release, impact)
