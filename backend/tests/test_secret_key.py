from __future__ import annotations

import threading
from pathlib import Path

from app.config import Settings
from app.security import decrypt_secret, encrypt_secret


def test_secret_key_creation_is_safe_under_concurrency(tmp_path: Path):
    settings = Settings(data_dir=tmp_path)
    barrier = threading.Barrier(8)
    ciphertexts: list[str] = []
    lock = threading.Lock()

    def worker() -> None:
        barrier.wait(timeout=10)
        value = encrypt_secret(settings, "shared-secret")
        with lock:
            ciphertexts.append(value)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert len(ciphertexts) == 8
    assert {decrypt_secret(settings, value) for value in ciphertexts} == {"shared-secret"}
    assert (tmp_path / "secret.key").exists()
