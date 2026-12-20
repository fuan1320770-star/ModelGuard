from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import Settings
from ..models import PromptAsset
from ..schemas import PromptAssetCreate, PromptVersionCreate
from ..serializers import prompt_asset_public, prompt_version_public
from ..services.prompt_packages import PromptPackageError, export_package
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
    if asset_type is not None and asset_type not in ("prompt", "skill"):
        raise HTTPException(status_code=422, detail="asset_type must be 'prompt' or 'skill'")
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
