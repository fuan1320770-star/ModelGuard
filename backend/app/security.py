from __future__ import annotations

import hashlib
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken

from .config import Settings


def _load_or_create_fernet(settings: Settings) -> Fernet:
    if settings.secret_key:
        return Fernet(settings.secret_key.encode())

    key_path: Path = settings.data_dir / "secret.key"
    if key_path.exists():
        return Fernet(key_path.read_bytes().strip())

    settings.data_dir.mkdir(parents=True, exist_ok=True)
    key = Fernet.generate_key()
    key_path.write_bytes(key)
    return Fernet(key)


def encrypt_secret(settings: Settings, plaintext: str) -> str:
    return _load_or_create_fernet(settings).encrypt(plaintext.encode()).decode()


def decrypt_secret(settings: Settings, ciphertext: str | None) -> str | None:
    if not ciphertext:
        return None
    try:
        return _load_or_create_fernet(settings).decrypt(ciphertext.encode()).decode()
    except (InvalidToken, ValueError):
        return None


def hash_api_key(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def api_key_prefix(key: str) -> str:
    return key[:12]
