"""ADR-114 §2 — import ratchet for ``app.egress_proxy``.

The guard runs in its own container without a database URL, a Redis URL, a
bootstrap secret or Docker access. Its package must therefore not import the
database, the settings, a router, Redis or Docker — not even indirectly
through another ``app`` module. The only ``app`` module outside the package
it may import is ``app.services.address_classify`` (ADR-114 §5: the single
place that knows address ranges).
"""
from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
PACKAGE = BACKEND / "app" / "egress_proxy"

APP_IMPORTS_ALLOWED = ("app.egress_proxy", "app.services.address_classify")
THIRD_PARTY_FORBIDDEN = (
    "sqlmodel", "sqlalchemy", "asyncpg", "alembic", "redis", "fakeredis",
    "docker", "fastapi", "starlette", "pydantic_settings", "jose", "passlib",
)


def _imports(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.extend(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                names.append("app.egress_proxy." + (node.module or ""))
            elif node.module:
                names.append(node.module)
                names.extend(f"{node.module}.{a.name}" for a in node.names)
    return names


def test_package_exists_with_sources():
    assert len(list(PACKAGE.rglob("*.py"))) >= 5


def test_no_forbidden_imports():
    offenders = []
    for path in sorted(PACKAGE.rglob("*.py")):
        for name in _imports(path):
            root = name.split(".")[0]
            if root == "app":
                if not any(name == a or name.startswith(a + ".") for a in APP_IMPORTS_ALLOWED):
                    offenders.append((path.name, name))
            elif root in THIRD_PARTY_FORBIDDEN:
                offenders.append((path.name, name))
    assert offenders == []


def test_importing_the_package_loads_no_database_settings_or_router_module():
    """The AST check above sees direct imports; this sees the transitive
    closure in a fresh interpreter."""
    code = (
        "import sys, importlib, pkgutil\n"
        "import app.egress_proxy as p\n"
        "for m in pkgutil.walk_packages(p.__path__, 'app.egress_proxy.'):\n"
        "    importlib.import_module(m.name)\n"
        "bad = sorted(n for n in sys.modules if n.split('.')[0] in "
        f"{THIRD_PARTY_FORBIDDEN!r} or n in ('app.config', 'app.database', 'app.main', 'app.redis_client') "
        "or n.startswith(('app.routers', 'app.models')))\n"
        "print(bad)\n"
        "assert not bad, bad\n"
    )
    result = subprocess.run([sys.executable, "-c", code], cwd=BACKEND, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr
