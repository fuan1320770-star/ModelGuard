from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import Settings
from ..ids import new_id
from ..models import Provider
from ..schemas import ProviderCreate, ProviderTestRequest, ProviderUpdate
from ..security import decrypt_secret, encrypt_secret
from ..serializers import provider_public
from ..services import mock_model
from ..services.provider_presets import list_provider_presets
from ..services.provider_probe import (
    discover_models,
    normalize_base_url,
    probe_provider_endpoint,
)
from .deps import get_db, get_runtime_settings

router = APIRouter(prefix="/api/providers", tags=["providers"])


def _validated_base_url(value: str | None, *, required: bool) -> str | None:
    try:
        return normalize_base_url(value, required=required)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


def _clean_models(models: list[str] | None) -> list[str]:
    cleaned: list[str] = []
    seen: set[str] = set()
    for raw in models or []:
        model = raw.strip()
        if not model or model in seen:
            continue
        if len(model) > 200:
            raise HTTPException(status_code=422, detail="Each model name must be at most 200 characters")
        seen.add(model)
        cleaned.append(model)
    if len(cleaned) > 200:
        raise HTTPException(status_code=422, detail="A provider can declare at most 200 models")
    return cleaned


def _clean_options(options: dict[str, Any] | None, *, kind: str) -> dict[str, Any]:
    cleaned = dict(options or {})
    if "accept_any_model" in cleaned:
        cleaned["accept_any_model"] = bool(cleaned["accept_any_model"])
    if kind == "mock":
        cleaned.setdefault("style", "good")
    return cleaned


def _mock_test_result(models: list[str], *, stream: bool = False) -> dict[str, Any]:
    model_tested = models[0] if models else None
    steps: list[dict[str, Any]] = [
        {
            "name": "mock",
            "ok": True,
            "status_code": 200,
            "latency_ms": 3,
            "detail": "Built-in mock target is always available",
        }
    ]
    if stream:
        steps.append(
            {
                "name": "stream",
                "ok": True,
                "status_code": 200,
                "latency_ms": 3,
                "detail": "Mock streaming is available",
                "model": model_tested,
            }
        )
    return {
        "ok": True,
        "status_code": 200,
        "latency_ms": 3,
        "models": models,
        "model_tested": model_tested,
        "detail": "Built-in mock target is always available",
        "steps": steps,
    }


@router.get("")
def list_providers(db: Session = Depends(get_db)):
    providers = list(db.scalars(select(Provider).order_by(Provider.created_at)))
    return {"items": [provider_public(provider) for provider in providers]}


@router.get("/presets")
def provider_presets():
    return {"items": list_provider_presets()}


@router.post("/test-connection")
async def test_connection(
    payload: ProviderTestRequest,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_runtime_settings),
):
    if payload.kind == "mock":
        models = _clean_models(payload.models) or list(mock_model.MOCK_MODELS)
        return _mock_test_result(models, stream=payload.stream)
    base_url = _validated_base_url(payload.base_url, required=True)
    assert base_url is not None
    api_key = (payload.api_key or "").strip() or None
    if api_key is None and payload.provider_id:
        provider = db.get(Provider, payload.provider_id)
        if not provider:
            raise HTTPException(status_code=404, detail="Provider not found")
        api_key = decrypt_secret(settings, provider.api_key_ciphertext)
        db.rollback()
    return await probe_provider_endpoint(
        base_url=base_url,
        api_key=api_key,
        models=_clean_models(payload.models),
        model=(payload.model or "").strip() or None,
        stream=payload.stream,
        settings=settings,
        kind=payload.kind,
    )


@router.post("", status_code=201)
def create_provider(
    payload: ProviderCreate,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_runtime_settings),
):
    if db.scalar(select(Provider).where(Provider.name == payload.name)):
        raise HTTPException(status_code=409, detail=f"Provider '{payload.name}' already exists")
    base_url = None if payload.kind == "mock" else _validated_base_url(payload.base_url, required=True)

    models = _clean_models(payload.models)
    if not models and payload.kind == "mock":
        models = list(mock_model.MOCK_MODELS)
    options = _clean_options(payload.options, kind=payload.kind)
    provider = Provider(
        id=new_id("prov"),
        name=payload.name,
        kind=payload.kind,
        base_url=base_url,
        api_key_ciphertext=encrypt_secret(settings, payload.api_key) if payload.api_key else None,
        models=models,
        options=options,
        input_cost_per_1m=payload.input_cost_per_1m,
        output_cost_per_1m=payload.output_cost_per_1m,
        enabled=payload.enabled,
    )
    db.add(provider)
    db.commit()
    return provider_public(provider)


@router.patch("/{provider_id}")
def update_provider(
    provider_id: str,
    payload: ProviderUpdate,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_runtime_settings),
):
    provider = db.get(Provider, provider_id)
    if not provider:
        raise HTTPException(status_code=404, detail="Provider not found")

    if payload.name and payload.name != provider.name:
        if db.scalar(select(Provider).where(Provider.name == payload.name)):
            raise HTTPException(status_code=409, detail=f"Provider '{payload.name}' already exists")
        provider.name = payload.name
    if payload.base_url is not None:
        if provider.kind == "mock":
            provider.base_url = None
        else:
            provider.base_url = _validated_base_url(payload.base_url, required=True)
    if payload.clear_api_key:
        provider.api_key_ciphertext = None
    elif payload.api_key and payload.api_key.strip():
        provider.api_key_ciphertext = encrypt_secret(settings, payload.api_key.strip())
    if payload.models is not None:
        provider.models = _clean_models(payload.models)
    if payload.options is not None:
        provider.options = _clean_options(payload.options, kind=provider.kind or "openai")
    if payload.input_cost_per_1m is not None:
        provider.input_cost_per_1m = payload.input_cost_per_1m
    if payload.output_cost_per_1m is not None:
        provider.output_cost_per_1m = payload.output_cost_per_1m
    if payload.enabled is not None:
        provider.enabled = payload.enabled

    db.commit()
    return provider_public(provider)


@router.delete("/{provider_id}")
def delete_provider(provider_id: str, db: Session = Depends(get_db)):
    provider = db.get(Provider, provider_id)
    if not provider:
        raise HTTPException(status_code=404, detail="Provider not found")
    db.delete(provider)
    db.commit()
    return {"deleted": provider_id}


@router.post("/{provider_id}/test")
async def test_provider(
    provider_id: str,
    payload: ProviderTestRequest | None = None,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_runtime_settings),
):
    provider = db.get(Provider, provider_id)
    if not provider:
        raise HTTPException(status_code=404, detail="Provider not found")
    kind = provider.kind or "openai"
    base_url = provider.base_url
    models = list(provider.models or [])
    api_key = decrypt_secret(settings, provider.api_key_ciphertext)
    stream = bool(payload and payload.stream)
    model = ((payload.model or "").strip() or None) if payload else None
    db.rollback()

    if kind == "mock":
        return _mock_test_result(models or list(mock_model.MOCK_MODELS), stream=stream)
    if not base_url:
        return {
            "ok": False,
            "status_code": 422,
            "latency_ms": 0,
            "models": [],
            "model_tested": None,
            "detail": "Provider has no base_url configured",
            "steps": [],
        }
    return await probe_provider_endpoint(
        base_url=base_url,
        api_key=api_key,
        models=models,
        model=model,
        stream=stream,
        settings=settings,
        kind=kind,
    )


@router.post("/{provider_id}/sync-models")
async def sync_provider_models(
    provider_id: str,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_runtime_settings),
):
    provider = db.get(Provider, provider_id)
    if not provider:
        raise HTTPException(status_code=404, detail="Provider not found")
    kind = provider.kind or "openai"
    base_url = provider.base_url
    old_models = list(provider.models or [])
    api_key = decrypt_secret(settings, provider.api_key_ciphertext)
    provider_snapshot = provider_public(provider)
    db.rollback()

    if kind == "mock":
        return {
            "ok": True,
            "status_code": 200,
            "latency_ms": 0,
            "models": old_models,
            "added": [],
            "removed": [],
            "detail": "Mock providers have a fixed model list",
            "provider": provider_snapshot,
        }
    if not base_url:
        raise HTTPException(status_code=422, detail="Provider has no base_url configured")

    discovery = await discover_models(base_url, api_key, settings=settings, kind=kind)
    if not discovery["ok"] or not discovery["models"]:
        detail = discovery["detail"] or "Provider returned no models; existing model list kept"
        return {
            "ok": False,
            "status_code": discovery["status_code"],
            "latency_ms": discovery["latency_ms"],
            "models": [],
            "added": [],
            "removed": [],
            "detail": detail,
            "provider": provider_snapshot,
        }

    new_models = discovery["models"]
    provider = db.get(Provider, provider_id)
    if not provider:
        raise HTTPException(status_code=404, detail="Provider not found")
    provider.models = new_models
    db.commit()
    db.refresh(provider)
    added = [model for model in new_models if model not in old_models]
    removed = [model for model in old_models if model not in new_models]
    return {
        "ok": True,
        "status_code": discovery["status_code"],
        "latency_ms": discovery["latency_ms"],
        "models": new_models,
        "added": added,
        "removed": removed,
        "detail": "",
        "provider": provider_public(provider),
    }
