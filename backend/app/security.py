from __future__ import annotations

import hashlib
import os
import time
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken

from .config import Settings


def _load_or_create_fernet(settings: Settings) -> Fernet:
    if settings.secret_key:
        return Fernet(settings.secret_key.encode())

    key_path: Path = settings.data_dir / "secret.key"
    if key_path.exists():
        raw = key_path.read_bytes().strip()
        if raw:
            return Fernet(raw)

    settings.data_dir.mkdir(parents=True, exist_ok=True)
    key = Fernet.generate_key()
    try:
        # O_EXCL makes the first worker the winner when several workers start at once.
        handle = os.fdopen(os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb")
    except FileExistsError:
        for _ in range(50):
            raw = key_path.read_bytes().strip()
            if raw:
                return Fernet(raw)
            time.sleep(0.02)
        raise
    with handle:
        handle.write(key)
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
