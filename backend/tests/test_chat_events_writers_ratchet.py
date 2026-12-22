"""Only ``services/chat_core/write.py`` changes rows of ``chat_events``.

Every other module goes through it, otherwise a change gets no ``rev`` and a
reader that asks "what changed since" never hears of it. The Postgres
triggers of migration 0235 would hide such a mistake in production, so it has
to fail here."""
from __future__ import annotations

import ast
import re
from pathlib import Path

APP = Path(__file__).resolve().parents[1] / "app"
WRITER = "services/chat_core/write.py"

_DML = {"insert", "pg_insert", "sqlite_insert", "update", "delete", "_insert_for"}
_TABLE = {"ChatEvent", "ChatEvent.__table__"}
_RAW = re.compile(r"\b(insert\s+into|update|delete\s+from|truncate(\s+table)?)\s+\"?chat_events\b", re.I)


def writes(source: str) -> list[int]:
    """Lines of ``source`` that change ``chat_events``: a Core statement on
    the table (also through a name bound to it), a ``ChatEvent(...)`` row for
    ``session.add``, raw SQL, or ``session.delete`` of a loaded row."""
    tree = ast.parse(source)
    names = set(_TABLE)
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and ast.unparse(node.value) in _TABLE:
            names |= {ast.unparse(t) for t in node.targets}
    lines = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and _RAW.search(node.value):
            lines.append(node.lineno)
        if not isinstance(node, ast.Call):
            continue
        func = ast.unparse(node.func)
        if func == "ChatEvent":
            lines.append(node.lineno)
        elif func.rsplit(".", 1)[-1] in _DML and node.args and ast.unparse(node.args[0]) in names:
            lines.append(node.lineno)
    return lines


def test_one_module_writes_chat_events():
    found = {
        path.relative_to(APP).as_posix()
        for path in APP.rglob("*.py")
        if path.relative_to(APP).as_posix() != "models/chat_record.py" and writes(path.read_text())
    }
    assert found == {WRITER}


def test_the_ratchet_sees_every_way_to_write():
    assert writes("table = ChatEvent.__table__\nsession.execute(update(table).values(x=1))") == [2]
    assert writes("session.execute(delete(ChatEvent).where(x))") == [1]
    assert writes("session.add(ChatEvent(chat_id=c))") == [1]
    assert writes("session.execute(text('UPDATE chat_events SET payload = 1'))") == [1]
    assert writes("session.execute(select(ChatEvent.__table__.c.id))") == []


def test_the_counters_move_only_in_the_writer():
    """``next_rev`` / ``next_seq`` / ``reset_rev`` are set nowhere else (a new
    chat starting at 1 is no move)."""
    pattern = re.compile(r"\b(next_rev|next_seq|reset_rev)\s*=(?!=)\s*(?!1\b)")
    found = {
        path.relative_to(APP).as_posix() for path in APP.rglob("*.py") if pattern.search(path.read_text())
    }
    assert found - {"models/chat_record.py"} == {WRITER}
