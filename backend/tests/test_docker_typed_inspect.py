"""No untyped ``docker inspect`` in the backend (sealed places live finding).

The backend reaches docker through tecnativa/docker-socket-proxy (SWARM=0,
``docker-compose.yml``). An untyped ``docker inspect <name>`` of a missing
name walks every object type and ends on the swarm endpoints, which the proxy
refuses with 403 "Request forbidden by administrative rules" — the caller
never sees "No such object". ``sealed_places.is_gone`` then read a missing
container as "unknown", and a sealed place could never be provisioned.

The typed forms (``container inspect``, ``image inspect``, ``volume inspect``,
``network inspect``) ask one endpoint and get the daemon's own "No such …".
This scan parses every module under ``backend/app`` and fails on an argv
literal that starts with ``inspect`` (a runner argv) or ``docker, inspect``
(a subprocess argv). Honest limit, as in ``test_docker_gateway_lint.py``:
shell strings (``f"docker inspect …"``) are not seen — in ``backend/app``
those only travel over SSH to model hosts, whose daemons are not proxied.
"""
from __future__ import annotations

import ast
from pathlib import Path

BACKEND_APP = Path(__file__).resolve().parent.parent / "app"
SEALED = ("app/services/sealed_places.py", "app/services/sealed_workloads.py")


def _str(node: ast.AST) -> str | None:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def untyped_inspects(source: str) -> list[int]:
    """Lines of argv literals that ask docker an untyped ``inspect``."""
    lines = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, (ast.List, ast.Tuple)):
            words = [_str(e) for e in node.elts[:2]]
        elif isinstance(node, ast.Call):
            words = [_str(e) for e in node.args[:2]]
            if words[:1] != ["docker"]:
                continue
        else:
            continue
        if words[:1] == ["inspect"] or words[:2] == ["docker", "inspect"]:
            lines.append(node.lineno)
    return lines


def _modules():
    for path in sorted(BACKEND_APP.rglob("*.py")):
        yield str(path.relative_to(BACKEND_APP.parent)), path.read_text(encoding="utf-8")


def test_no_untyped_docker_inspect_in_the_backend():
    found = [f"{rel}:{line}" for rel, src in _modules() for line in untyped_inspects(src)]
    assert found == [], "untyped docker inspect (403 through the socket proxy): " + ", ".join(found)


def test_the_sealed_code_asks_typed_inspects():
    # Pinned so the scan cannot pass vacuously: the sealed code does inspect.
    for rel in SEALED:
        src = (BACKEND_APP.parent / rel).read_text(encoding="utf-8")
        assert '"container", "inspect"' in src, rel


def test_the_scan_sees_every_shape():
    assert untyped_inspects('run(["inspect", "-f", "{{.Id}}", name])') == [1]
    assert untyped_inspects('subprocess.run(["docker", "inspect", name])') == [1]
    assert untyped_inspects('asyncio.create_subprocess_exec("docker", "inspect", name)') == [1]
    assert untyped_inspects('run(("inspect", name))') == [1]
    assert untyped_inspects('run(["container", "inspect", name])') == []
    assert untyped_inspects('subprocess.run(["docker", "container", "inspect", name])') == []
    assert untyped_inspects('subprocess.run(["docker", "image", "inspect", ref])') == []
    assert untyped_inspects('x = frozenset({"inspect", "ps"})') == []
