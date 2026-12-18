from __future__ import annotations

import contextlib
import time

import httpx
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import Settings
from ..ids import new_id
from ..models import Provider
from ..schemas import ProviderCreate, ProviderUpdate
from ..security import decrypt_secret, encrypt_secret
from ..serializers import provider_public
from ..services import mock_model
from .deps import get_db, get_runtime_settings

router = APIRouter(prefix="/api/providers", tags=["providers"])


@router.get("")
def list_providers(db: Session = Depends(get_db)):
    providers = list(db.scalars(select(Provider).order_by(Provider.created_at)))
    return {"items": [provider_public(provider) for provider in providers]}


@router.post("", status_code=201)
def create_provider(
    payload: ProviderCreate,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_runtime_settings),
):
    if db.scalar(select(Provider).where(Provider.name == payload.name)):
        raise HTTPException(status_code=409, detail=f"Provider '{payload.name}' already exists")
    if payload.kind == "openai" and not payload.base_url:
        raise HTTPException(status_code=422, detail="base_url is required for OpenAI-compatible providers")

    models = payload.models or (mock_model.MOCK_MODELS if payload.kind == "mock" else [])
    options = dict(payload.options)
    if payload.kind == "mock":
        options.setdefault("style", "good")

    provider = Provider(
        id=new_id("prov"),
        name=payload.name,
        kind=payload.kind,
        base_url=payload.base_url.rstrip("/") if payload.base_url else None,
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
        provider.base_url = payload.base_url.rstrip("/") or None
    if payload.clear_api_key:
        provider.api_key_ciphertext = None
    elif payload.api_key:
        provider.api_key_ciphertext = encrypt_secret(settings, payload.api_key)
    if payload.models is not None:
        provider.models = payload.models
    if payload.options is not None:
        provider.options = payload.options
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
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_runtime_settings),
):
    provider = db.get(Provider, provider_id)
    if not provider:
        raise HTTPException(status_code=404, detail="Provider not found")
    if provider.kind == "mock":
        return {
            "ok": True,
            "latency_ms": 3,
            "detail": "Built-in mock target is always available",
            "models": provider.models,
        }

    started = time.perf_counter()
    api_key = decrypt_secret(settings, provider.api_key_ciphertext)
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    url = f"{(provider.base_url or '').rstrip('/')}/models"
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            response = await client.get(url, headers=headers)
        latency = int((time.perf_counter() - started) * 1000)
        ok = 200 <= response.status_code < 300
        models = []
        if ok:
            with contextlib.suppress(ValueError):
                models = [item.get("id") for item in response.json().get("data", [])][:50]
        return {
            "ok": ok,
            "status_code": response.status_code,
            "latency_ms": latency,
            "models": models,
            "detail": "" if ok else response.text[:500],
        }
    except httpx.HTTPError as exc:
        return {
            "ok": False,
            "status_code": None,
            "latency_ms": int((time.perf_counter() - started) * 1000),
            "models": [],
            "detail": str(exc),
        }
