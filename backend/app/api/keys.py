from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..ids import new_api_key, new_id
from ..models import ApiKey
from ..schemas import KeyCreate
from ..security import api_key_prefix, hash_api_key
from ..serializers import api_key_public
from .deps import get_db

router = APIRouter(prefix="/api/keys", tags=["keys"])


@router.get("")
def list_keys(db: Session = Depends(get_db)):
    keys = list(
        db.scalars(select(ApiKey).where(ApiKey.revoked.is_(False)).order_by(ApiKey.created_at))
    )
    return {"items": [api_key_public(key) for key in keys]}


@router.post("", status_code=201)
def create_key(payload: KeyCreate, db: Session = Depends(get_db)):
    raw = new_api_key()
    key = ApiKey(
        id=new_id("key"),
        name=payload.name,
        prefix=api_key_prefix(raw),
        key_hash=hash_api_key(raw),
    )
    db.add(key)
    db.commit()
    data = api_key_public(key)
    data["key"] = raw
    return data


@router.delete("/{key_id}")
def revoke_key(key_id: str, db: Session = Depends(get_db)):
    key = db.get(ApiKey, key_id)
    if not key:
        raise HTTPException(status_code=404, detail="API key not found")
    key.revoked = True
    db.commit()
    return {"revoked": key_id}
