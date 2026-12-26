"""Migration 0246: the place table, the link on ``chats`` and the switch.

Runs 0246 alone on a prepared SQLite file through real alembic, so the batch
table rebuild is proven too. On Postgres: ``test_places_postgres.py``.
"""
from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import yaml
from pytest import raises

BACKEND = Path(__file__).resolve().parents[1]
REPO_ROOT = Path(__file__).resolve().parents[2]


def _run_alembic(url: str, *args: str) -> subprocess.CompletedProcess:
    # The CLI next to this interpreter (see test_fresh_install_seed).
    return subprocess.run(
        [str(Path(sys.executable).with_name("alembic")), *args],
        cwd=BACKEND, env={**os.environ, "DATABASE_URL": url}, capture_output=True, text=True, timeout=600,
    )


def _alembic(url: str, *args: str) -> None:
    done = _run_alembic(url, *args)
    assert done.returncode == 0, done.stderr[-4000:]


def test_places_per_chat_is_off_and_both_services_pass_it_on():
    from app.config import settings

    assert type(settings).model_fields["places_per_chat"].default is False
    lines = (REPO_ROOT / ".env.example").read_text(encoding="utf-8").splitlines()
    assert "PLACES_PER_CHAT=false" in lines
    compose = yaml.safe_load((REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    for service in ("backend", "mc-worker"):
        assert compose["services"][service]["environment"].get("PLACES_PER_CHAT") == "${PLACES_PER_CHAT:-false}"


def test_places_up_down_on_sqlite_and_model_matches_migration(tmp_path):
    import sqlalchemy as sa

    from app.models.chat_place import STATE_CHECK, ChatPlace
    from app.models.chat_record import Chat

    path = tmp_path / "places.db"
    url = f"sqlite+aiosqlite:///{path}"
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL PRIMARY KEY)")
    con.execute("INSERT INTO alembic_version (version_num) VALUES ('0245_chat_moves')")
    con.execute("CREATE TABLE chats (id CHAR(32) PRIMARY KEY, title VARCHAR(200) NOT NULL)")
    con.execute("INSERT INTO chats (id, title) VALUES (?, 'one')", ("a" * 32,))
    con.execute("INSERT INTO chats (id, title) VALUES (?, 'two')", ("b" * 32,))
    con.commit()
    con.close()

    _alembic(url, "upgrade", "0246_places")

    engine = sa.create_engine(f"sqlite:///{path}")
    insp = sa.inspect(engine)
    assert "places" in insp.get_table_names()
    reflected = {c["name"]: c for c in insp.get_columns("places")}
    # Columns of later migrations are checked there (0249: renewed_at).
    later = {"renewed_at"}
    columns = [c for c in ChatPlace.__table__.columns if c.name not in later]
    assert set(reflected) == {c.name for c in columns}
    for col in columns:
        got = reflected[col.name]
        assert got["nullable"] == col.nullable, col.name
        assert got["type"].compile(dialect=engine.dialect) == col.type.compile(dialect=engine.dialect), col.name
    chat_cols = {c["name"]: c for c in insp.get_columns("chats")}
    model_place = {c.name: c for c in Chat.__table__.columns}["place_id"]
    assert chat_cols["place_id"]["nullable"] == model_place.nullable
    compiled = chat_cols["place_id"]["type"].compile(dialect=engine.dialect)
    assert compiled == model_place.type.compile(dialect=engine.dialect)
    assert "ix_places_state_last_used" in {i["name"] for i in insp.get_indexes("places")}

    with engine.connect() as c:
        places_ddl = c.execute(sa.text("SELECT sql FROM sqlite_master WHERE name = 'places'")).scalar_one()
        chats_ddl = c.execute(sa.text("SELECT sql FROM sqlite_master WHERE name = 'chats'")).scalar_one()
    assert "ck_places_state" in places_ddl
    # The migration writes its words out; the model must know the same ones.
    assert STATE_CHECK in places_ddl
    assert "uq_chats_place" in chats_ddl and "fk_chats_place_id_places" in chats_ddl
    assert "ON DELETE SET NULL" in chats_ddl
    engine.dispose()

    con = sqlite3.connect(path, isolation_level=None)
    con.execute("PRAGMA foreign_keys=ON")
    place = "c" * 32
    con.execute("INSERT INTO places (id) VALUES (?)", (place,))
    assert con.execute(
        "SELECT state, github, image, last_used_at FROM places WHERE id = ?", (place,)).fetchone() == (
            "off", 0, None, None)
    with raises(sqlite3.IntegrityError):
        con.execute("INSERT INTO places (id, state) VALUES (?, 'dreaming')", ("d" * 32,))
    con.execute("UPDATE chats SET place_id = ? WHERE id = ?", (place, "a" * 32))
    with raises(sqlite3.IntegrityError):
        con.execute("UPDATE chats SET place_id = ? WHERE id = ?", (place, "b" * 32))
    con.execute("DELETE FROM places WHERE id = ?", (place,))
    assert con.execute("SELECT place_id FROM chats WHERE id = ?", ("a" * 32,)).fetchone()[0] is None

    running = "e" * 32
    con.execute("INSERT INTO places (id, state) VALUES (?, 'on')", (running,))
    con.execute("UPDATE chats SET place_id = ? WHERE id = ?", (running, "a" * 32))
    con.close()
    done = _run_alembic(url, "downgrade", "0245_chat_moves")
    assert done.returncode != 0
    assert "not off" in (done.stdout + done.stderr)

    con = sqlite3.connect(path, isolation_level=None)
    con.execute("PRAGMA foreign_keys=ON")
    assert con.execute("SELECT state FROM places WHERE id = ?", (running,)).fetchone() == ("on",)
    assert con.execute("SELECT place_id FROM chats WHERE id = ?", ("a" * 32,)).fetchone() == (running,)
    assert con.execute("SELECT version_num FROM alembic_version").fetchone() == ("0246_places",)

    con.execute("UPDATE places SET state = 'off' WHERE id = ?", (running,))
    con.close()
    _alembic(url, "downgrade", "0245_chat_moves")
    con = sqlite3.connect(path, isolation_level=None)
    tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert "places" not in tables
    cols = {r[1] for r in con.execute("PRAGMA table_info(chats)")}
    assert "place_id" not in cols
    assert con.execute("SELECT title FROM chats ORDER BY title").fetchall() == [("one",), ("two",)]
    con.close()
