"""Migration 0249: ``places.renewed_at``, up and down through real alembic on
SQLite; the model and the migration say the same."""
from __future__ import annotations

import sqlite3

from tests.test_places_migration_0246 import _alembic


def test_renewed_at_up_down_and_model_matches(tmp_path):
    import sqlalchemy as sa

    from app.models.chat_place import ChatPlace

    path = tmp_path / "places.db"
    url = f"sqlite+aiosqlite:///{path}"
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL PRIMARY KEY)")
    con.execute("INSERT INTO alembic_version (version_num) VALUES ('0248_reference_files_place')")
    con.execute("CREATE TABLE places (id CHAR(32) PRIMARY KEY, state VARCHAR(20) NOT NULL DEFAULT 'off')")
    con.execute("INSERT INTO places (id, state) VALUES (?, 'on')", ("a" * 32,))
    con.commit()
    con.close()

    _alembic(url, "upgrade", "0249_places_renewed_at")
    engine = sa.create_engine(f"sqlite:///{path}")
    got = {c["name"]: c for c in sa.inspect(engine).get_columns("places")}["renewed_at"]
    col = ChatPlace.__table__.columns["renewed_at"]
    assert got["nullable"] is True and col.nullable is True
    assert got["type"].compile(dialect=engine.dialect) == col.type.compile(dialect=engine.dialect)
    with engine.connect() as c:
        assert c.execute(sa.text("SELECT state, renewed_at FROM places")).one() == ("on", None)
    engine.dispose()

    _alembic(url, "downgrade", "0248_reference_files_place")
    con = sqlite3.connect(path)
    assert "renewed_at" not in {r[1] for r in con.execute("PRAGMA table_info(places)")}
    assert con.execute("SELECT state FROM places").fetchone() == ("on",)
    con.close()
