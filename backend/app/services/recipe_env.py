"""Write the `.env` of a two-box recipe (recipe switcher P3, 2026-09-04).

Why this module exists
----------------------
MC does NOT start a cluster on two boxes itself — the recipe does that
(ADR-077, rule 5: "no new multi-host start code"). MC only talks to the
head; its start script pulls in the second box over SSH. How does the
script know WHICH second box? From its own `.env`.

On 2026-09-02 the real script was checked: it loads its `.env` BEFORE the
defaults (`set -a`, then `HEAD_IP="${HEAD_IP:-…}"`). If the value is in the
`.env`, the file beats any environment variable MC could pass along. So MC
writes the file — and only the two or three keys listed in the catalog
(`local_recipes.env_map`), never the whole file.

Two parts, testable separately
------------------------------
* :func:`render_env_map` — pure computation: placeholders -> addresses. No network.
* :func:`upsert_env_file` — writes over SSH, idempotent, with read-back.

Rules that were paid for dearly here
------------------------------------
* **Idempotent.** An existing `KEY=…` line is REPLACED, a missing one
  appended. Everything else in the file stays as it was — it is the
  operator's file, not ours.
* **One backup, once.** `<path>.bak-mc` is created on the first write and
  never overwritten: otherwise the backup of the original would be gone
  after the second start.
* **Read-back is mandatory.** "Command ran" is not proof. After writing,
  the file is read and compared value by value; if anything differs, the
  start aborts with 502 instead of starting a model with wrong addresses.
* **No Python assumed on the box.** POSIX sh and awk, nothing else.
* **Special characters.** Every value goes through ``shlex.quote`` into the
  environment of the awk call (``ENVIRON``), never into the awk program
  text — there awk would resolve backslash sequences a second time.
* **`~` stays put.** The path belongs to the BOX's shell. The backend
  container has a different home; resolved locally it would point nowhere.
"""

from __future__ import annotations

import logging
import re
import shlex
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # pragma: no cover — for the type checker only
    from app.models.host import Host

logger = logging.getLogger("mc.recipe_env")

#: The allowed placeholders in ``local_recipes.env_map``.
#:
#: Three kinds of address, because there are three networks (see models/host.py):
#: ``ip`` = ``ssh_host`` (MC -> box), ``fabric_ip`` = the cluster cable
#: (box <-> box; NULL falls back to ssh_host), ``ssh`` = ``user@host`` for
#: scripts that touch the worker over SSH themselves.
ADDRESS_PLACEHOLDERS: tuple[str, ...] = (
    "head_ip",
    "worker_ip",
    "head_fabric_ip",
    "worker_fabric_ip",
    "head_ssh",
    "worker_ssh",
)

#: Plus ``{port}``: the port the instance should answer on. A cluster
#: script that reads its port from the `.env` (instead of the command
#: line) would otherwise never get the port MC expects in the endpoint.
PLACEHOLDERS: tuple[str, ...] = ADDRESS_PLACEHOLDERS + ("port",)

#: An environment key as a `.env` knows it. Deliberately narrow: the name
#: ends up in an awk comparison and in a shell line.
_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_PLACEHOLDER_RE = re.compile(r"\{([^{}]*)\}")

#: Short — only one file is rewritten, nothing is loaded.
_WRITE_TIMEOUT = 20.0
_READ_TIMEOUT = 15.0


class EnvRenderError(ValueError):
    """A catalog entry that cannot be rendered this way. The message
    is one sentence for the UI."""


def _ssh_user_of(host: "Host") -> str | None:
    from app.config import settings

    return (host.ssh_user or settings.dgx_ssh_user or "").strip() or None


def _address_of(host: "Host") -> str | None:
    return (host.ssh_host or "").strip() or None


def placeholder_values(
    head: "Host", worker: "Host | None", port: int | None = None
) -> dict[str, str | None]:
    """The values behind the placeholders — ``None`` where there are none."""
    head_ip = _address_of(head)
    worker_ip = _address_of(worker) if worker is not None else None
    head_user = _ssh_user_of(head)
    worker_user = _ssh_user_of(worker) if worker is not None else None
    return {
        "head_ip": head_ip,
        "worker_ip": worker_ip,
        # NULL = "use ssh_host" (models/host.py, migration 0192).
        "head_fabric_ip": (head.fabric_ip or "").strip() or head_ip,
        "worker_fabric_ip": (
            ((worker.fabric_ip or "").strip() or worker_ip) if worker is not None else None
        ),
        "head_ssh": f"{head_user}@{head_ip}" if head_user and head_ip else head_ip,
        "worker_ssh": (
            f"{worker_user}@{worker_ip}" if worker_user and worker_ip else worker_ip
        ),
        "port": str(int(port)) if port else None,
    }


def render_env_map(
    env_map: dict[str, Any] | None,
    head: "Host",
    worker: "Host | None" = None,
    *,
    port: int | None = None,
) -> dict[str, str]:
    """``{"KEY": "{worker_fabric_ip}"}`` → ``{"KEY": "192.0.2.11"}``.

    A value may have text around the placeholder
    (``"tcp://{worker_fabric_ip}:29500"``); several placeholders in one value
    are allowed.

    Raises :class:`EnvRenderError` (a ``ValueError``) with one sentence if a
    placeholder is unknown, a key is not an environment name, or the
    address in question is missing (e.g. ``{worker_ip}`` without a worker box).
    A silent fallback would be the worst case here: the recipe would start
    and touch the wrong box.
    """
    if not env_map:
        return {}
    values = placeholder_values(head, worker, port)
    rendered: dict[str, str] = {}
    for raw_key, raw_value in env_map.items():
        key = str(raw_key).strip()
        if not _KEY_RE.match(key):
            raise EnvRenderError(
                f"'{raw_key}' is not a valid environment variable name "
                f"(allowed: letters, digits, underscore; must not start with a digit)."
            )
        template = "" if raw_value is None else str(raw_value)
        for name in _PLACEHOLDER_RE.findall(template):
            if name not in PLACEHOLDERS:
                raise EnvRenderError(
                    f"Unknown placeholder '{{{name}}}' at '{key}' — allowed: "
                    + ", ".join("{" + p + "}" for p in PLACEHOLDERS)
                    + "."
                )
            if values.get(name) is None:
                if name == "port":
                    raise EnvRenderError(
                        f"'{{port}}' at '{key}' has no port — the recipe "
                        f"does not name one (catalog field port)."
                    )
                raise EnvRenderError(
                    f"'{{{name}}}' at '{key}' has no address — "
                    f"add it on the box (SSH address or cluster address)."
                )
        rendered[key] = _PLACEHOLDER_RE.sub(lambda m: str(values[m.group(1)]), template)
    return rendered


def quote_remote_path(path: str) -> str:
    """Quote a path for the BOX's shell without killing ``~``.

    ``shlex.quote("~/x/.env")`` would give ``'~/x/.env'`` — a home directory
    literally named "~". So a leading tilde stays unquoted; the rest is
    quoted normally, because the path comes from the catalog.
    """
    path = path.strip()
    if path == "~":
        return "~"
    if path.startswith("~/"):
        rest = path[2:]
        return "~/" + shlex.quote(rest) if rest else "~/"
    return shlex.quote(path)


def _upsert_command(path: str, values: dict[str, str], *, create_dir: bool = False) -> str:
    """A single POSIX sh script: backup once, then line by line.

    ``set -e`` aborts at the first error; without it a full filesystem
    would pass as "written" and only the read-back would notice
    (which it would — but aborting at the point of failure is more honest).

    ``create_dir``: only the install may create the folder — it writes the
    `.env` BEFORE cloning, so the folder may still be missing. A start never
    creates anything: there a missing folder means "typo in the catalog or
    not installed", and that should stand out.
    """
    quoted = quote_remote_path(path)
    folder_check = (
        'mkdir -p "$d"'
        if create_dir
        # Folder must exist — a start does not create recipe folders.
        else '[ -d "$d" ] || { echo "Folder $d does not exist on this box" >&2; exit 3; }'
    )
    lines = [
        "set -e",
        f"f={quoted}",
        'd=$(dirname "$f")',
        folder_check,
        '[ -f "$f" ] || : > "$f"',
        # Once: back up the operator's original.
        '[ -f "$f.bak-mc" ] || cp "$f" "$f.bak-mc"',
    ]
    for key, value in values.items():
        lines.append(
            f"MC_K={shlex.quote(key)} MC_V={shlex.quote(value)} "
            'awk \'BEGIN{k=ENVIRON["MC_K"]; v=ENVIRON["MC_V"]} '
            'index($0, k "=")==1 { if (!d) { print k "=" v; d=1 } next } '
            "{ print } "
            'END{ if (!d) print k "=" v }\' "$f" > "$f.mc-tmp"'
        )
        # `cat >` instead of `mv`, so permissions and owner of the original file stay.
        lines.append('cat "$f.mc-tmp" > "$f"')
        lines.append('rm -f "$f.mc-tmp"')
    return "\n".join(lines)


def parse_env_text(text: str) -> dict[str, str]:
    """Read the ``KEY=value`` lines of a `.env`. Comments and blanks are
    dropped; the last mention of a key wins (that is how the shell reads it too)."""
    found: dict[str, str] = {}
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, _, value = stripped.partition("=")
        key = key.strip()
        if key.startswith("export "):
            key = key[len("export ") :].strip()
        if _KEY_RE.match(key):
            found[key] = value
    return found


async def upsert_env_file(
    host: Any, path: str, values: dict[str, str], *, create_dir: bool = False
) -> list[str]:
    """Write the given keys into the `.env` on the box and PROVE
    success (read back and compare).

    ``host`` is a ``ResolvedHost`` (the same SSH primitive as every other
    lifecycle step: ``runtime_manager._ssh_run``).

    Returns: the written keys, in catalog order.
    Raises: ``recipe_switcher.RecipeStartError`` (502) with one sentence if
    writing fails or the file afterwards contains something else.
    """
    # Imported late: recipe_switcher imports this module at startup —
    # a module-level import would be a cycle.
    from app.services.recipe_switcher import RecipeStartError
    from app.services.runtime_manager import _ssh_run

    if not values:
        return []
    if not (path or "").strip():
        raise RecipeStartError(422, "The recipe does not say where its .env lives (env_file missing).")

    try:
        _, stderr, code = await _ssh_run(
            _upsert_command(path, values, create_dir=create_dir), host=host, timeout=_WRITE_TIMEOUT
        )
    except Exception as exc:  # noqa: BLE001 — every SSH error is the same sentence
        raise RecipeStartError(
            502, f"The .env {path} could not be written: {exc}"
        ) from exc
    if code != 0:
        raise RecipeStartError(
            502,
            f"The .env {path} could not be written "
            f"(Exit {code}{': ' + stderr if stderr else ''}).",
        )

    try:
        content, _, read_code = await _ssh_run(
            f"cat {quote_remote_path(path)}", host=host, timeout=_READ_TIMEOUT
        )
    except Exception as exc:  # noqa: BLE001
        raise RecipeStartError(
            502, f"The .env {path} could not be read after writing: {exc}"
        ) from exc
    if read_code != 0:
        raise RecipeStartError(
            502, f"The .env {path} could not be read after writing (exit {read_code})."
        )

    on_disk = parse_env_text(content)
    wrong = [key for key, value in values.items() if on_disk.get(key) != value]
    if wrong:
        raise RecipeStartError(
            502,
            f"The .env {path} does not look as it should after writing "
            f"({', '.join(sorted(wrong))}) — start aborted instead of starting with wrong "
            f"addresses.",
        )
    logger.info("recipe_env: wrote %s on %s (%s)", path, getattr(host, "slug", "?"), ", ".join(values))
    return list(values.keys())
