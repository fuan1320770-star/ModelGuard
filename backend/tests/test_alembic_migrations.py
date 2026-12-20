from __future__ import annotations

from pathlib import Path

from app.bootstrap import alembic_config, run_migrations
from app.models import Base
from sqlalchemy import create_engine, inspect


def assert_schema_matches_models(engine) -> None:
    inspector = inspect(engine)
    tables = set(inspector.get_table_names())
    assert set(Base.metadata.tables) <= tables
    for name, table in Base.metadata.tables.items():
        assert {column["name"] for column in inspector.get_columns(name)} == {column.name for column in table.columns}


def test_sqlite_alembic_upgrade_matches_models(tmp_path: Path):
    engine = create_engine(f"sqlite:///{tmp_path / 'migrated.db'}")
    try:
        run_migrations(engine)
        assert_schema_matches_models(engine)
        # Running the upgrade again is a no-op.
        run_migrations(engine)
        assert_schema_matches_models(engine)
    finally:
        engine.dispose()


def test_sqlite_alembic_downgrade_drops_model_tables(tmp_path: Path):
    from alembic import command

    engine = create_engine(f"sqlite:///{tmp_path / 'downgrade.db'}")
    try:
        run_migrations(engine)
        config = alembic_config()
        with engine.begin() as connection:
            config.attributes["connection"] = connection
            command.downgrade(config, "base")
        remaining = set(inspect(engine).get_table_names()) - {"alembic_version"}
        assert remaining == set()
    finally:
        engine.dispose()
