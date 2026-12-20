"""Cross-process leader election for background workers.

On PostgreSQL a session-level advisory lock guarantees that exactly one API
worker runs each outbox loop; when the leader exits or loses its connection
another worker takes over on its next tick. SQLite deployments stay single
process and need no election.
"""

from __future__ import annotations

import hashlib
import logging
from contextlib import suppress
from typing import Any

from sqlalchemy import Engine, text

logger = logging.getLogger("modelguard.leader")


def lock_key(name: str) -> int:
    """Stable signed 64-bit advisory lock key derived from the leader name."""
    digest = hashlib.blake2b(f"modelguard:{name}".encode(), digest_size=8).digest()
    return int.from_bytes(digest, "big", signed=True)


def engine_from_factory(factory: Any) -> Engine | None:
    bind = getattr(factory, "kw", {}).get("bind") if hasattr(factory, "kw") else None
    if isinstance(bind, Engine):
        return bind
    return getattr(bind, "engine", None)


class LeaderLock:
    def __init__(self, engine: Engine | None, name: str):
        self.engine = engine
        self.name = name
        self.key = lock_key(name)
        self._connection: Any = None
        self._always_leader = engine is None or engine.dialect.name != "postgresql"

    @property
    def held(self) -> bool:
        return self._always_leader or self._connection is not None

    def try_acquire(self) -> bool:
        if self._always_leader:
            return True
        if self._connection is not None:
            try:
                self._connection.execute(text("SELECT 1"))
                self._connection.commit()
                return True
            except Exception:  # noqa: BLE001 - a dead connection means the lock is gone
                self._discard()
        assert self.engine is not None
        try:
            connection = self.engine.connect()
        except Exception:  # noqa: BLE001 - pool exhaustion or outage; retry on the next tick
            logger.warning("Leader lock %s: could not open connection", self.name, exc_info=True)
            return False
        try:
            acquired = bool(connection.execute(text("SELECT pg_try_advisory_lock(:key)"), {"key": self.key}).scalar())
            connection.commit()
        except Exception:  # noqa: BLE001
            connection.close()
            logger.warning("Leader lock %s: acquisition failed", self.name, exc_info=True)
            return False
        if not acquired:
            connection.close()
            return False
        self._connection = connection
        return True

    def release(self) -> None:
        connection = self._connection
        self._connection = None
        if connection is None:
            return
        try:
            connection.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": self.key})
            connection.commit()
        except Exception:  # noqa: BLE001 - closing the connection releases the lock anyway
            logger.debug("Leader lock %s: unlock failed; closing connection", self.name, exc_info=True)
        finally:
            connection.close()

    def _discard(self) -> None:
        connection = self._connection
        self._connection = None
        if connection is None:
            return
        with suppress(Exception):
            connection.close()
