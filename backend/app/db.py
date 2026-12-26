from __future__ import annotations

from collections.abc import Iterator

from sqlalchemy import Engine, create_engine, event
from sqlalchemy.orm import Session, sessionmaker

from .config import Settings, get_settings


def make_engine(settings: Settings | None = None) -> Engine:
    settings = settings or get_settings()
    url = settings.resolved_database_url
    is_sqlite = url.startswith("sqlite")
    pool_size = settings.db_pool_size if settings.db_pool_size is not None else (20 if is_sqlite else 5)
    max_overflow = settings.db_max_overflow if settings.db_max_overflow is not None else (40 if is_sqlite else 10)
    pool_options: dict[str, object] = {
        "pool_pre_ping": bool(settings.db_pool_pre_ping),
        "pool_size": max(0, int(pool_size)),
        "max_overflow": max(0, int(max_overflow)),
        "pool_timeout": max(0.1, float(settings.db_pool_timeout_seconds)),
    }
    if not is_sqlite and settings.db_pool_recycle_seconds > 0:
        pool_options["pool_recycle"] = int(settings.db_pool_recycle_seconds)
    if is_sqlite:
        settings.data_dir.mkdir(parents=True, exist_ok=True)
        engine = create_engine(
            url,
            connect_args={"check_same_thread": False},
            **pool_options,
        )

        @event.listens_for(engine, "connect")
        def _sqlite_pragmas(dbapi_connection, _record):  # pragma: no cover - driver hook
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.execute("PRAGMA busy_timeout=5000")
            cursor.close()

        return engine

    return create_engine(url, **pool_options)


def make_session_factory(engine: Engine, settings: Settings | None = None) -> sessionmaker[Session]:
    session_class: type[Session] = Session
    if settings is not None and settings.rbac_enabled:
        from .services.workspace_scope import WorkspaceScopedSession

        session_class = WorkspaceScopedSession
    return sessionmaker(bind=engine, class_=session_class, autoflush=False, expire_on_commit=False)


def session_scope(factory: sessionmaker[Session]) -> Iterator[Session]:
    session = factory()
    try:
        yield session
    finally:
        session.close()
