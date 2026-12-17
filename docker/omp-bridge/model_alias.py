#!/usr/bin/env python3
"""model_alias.py — former MC model ids as aliases of the current endpoint.

WHY: omp restores a loaded session on the model it last ran. It looks that
model up in its registry (the profile's models.yml, read when the child
starts) and refuses the load when it is gone: ``Could not restore model
mc-openai/<id>`` (omp 18.14.2; ``--model`` on the command line does not
change that — checked on the real binary, live 17.12.2026). Every runtime
switch re-renders models.yml with the new model only, so every session of
the old model became unloadable: a further chat pinned to such a session
answered each message with a ``chat_load_failed`` card.

The cure omp accepts: an entry with the old id under the same provider. It
is a copy of the CURRENT model's entry with only id and name changed, so it
points at the same endpoint with the same limits. The daemon pins the
runtime's model right after the load (``acp_chat.ChatSession._pin_model``):
an alias is never what a turn runs on — the engine does not serve that id.
That is also why aliases are never offered (``hide_aliases``).

Two writers keep one list (``model-aliases`` next to models.yml, one id per
line):

* render-omp-config.sh, on every render: the former MC models it finds in
  the agent's omp sessions plus this list, minus the current model —
  deterministic, so container restarts and recreates keep them;
* the chat daemon, when a load still fails (``add_alias``): models.yml
  rendered before this existed, or a session the render did not see.

Only MC's provider (``mc-openai``) is aliased — a model of another provider
is not MC's to point at MC's endpoint. Ids are limited to the characters the
render accepts (``ID_PATTERN``), so no id can break the YAML.
"""
from __future__ import annotations

import contextlib
import fcntl
import os
import re
import tempfile
from pathlib import Path
from typing import Any, Iterable, Iterator, Optional

#: MC's provider in models.yml (render-omp-config.sh).
PROVIDER = "mc-openai"
#: The alias list beside models.yml.
ALIASES_FILE = "model-aliases"
MODELS_FILE = "models.yml"
#: One writer at a time: the daemon (add_alias) and render-omp-config.sh
#: (flock on the same file) both read, change and replace models.yml and the
#: list — unlocked, a heal racing a render wrote the OLD models.yml back.
LOCK_FILE = ".models.lock"
#: The same set as render-omp-config.sh's grep: no quote, no space, no colon
#: followed by a blank — a plain or double-quoted YAML scalar either way.
ID_PATTERN = r"[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,199}"
_ID_RE = re.compile(rf"^{ID_PATTERN}$")
#: The lines render-omp-config.sh writes around the model list.
_PROVIDER_LINE = f"  {PROVIDER}:"
_MODELS_LINE = "    models:"
_ENTRY_PREFIX = "      - id: "
_NAME_PREFIX = "        name: "


def restorable_id(selector: Optional[str]) -> Optional[str]:
    """``mc-openai/<id>`` -> ``<id>`` when it may become an alias; None for
    another provider, an empty or an odd id."""
    if not selector or not selector.startswith(PROVIDER + "/"):
        return None
    model_id = selector[len(PROVIDER) + 1:]
    return model_id if _ID_RE.match(model_id) else None


def read_aliases(models_dir: Optional[Path]) -> list[str]:
    """The alias list, in order; empty when there is none. Never raises."""
    if models_dir is None:
        return []
    try:
        text = (Path(models_dir) / ALIASES_FILE).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return []
    out: list[str] = []
    for line in text.splitlines():
        line = line.strip()
        if _ID_RE.match(line) and line not in out:
            out.append(line)
    return out


def hide_aliases(options: Any, aliases: Iterable[str], keep: Optional[str] = None) -> Any:
    """A copy of ACP ``configOptions`` whose model option no longer lists the
    aliases. ``keep`` (the runtime's selector) is never hidden. Anything that
    is not an option list comes back unchanged."""
    hidden = {f"{PROVIDER}/{a}" for a in aliases} - {keep}
    if not isinstance(options, list) or not hidden:
        return options
    out = []
    for opt in options:
        if isinstance(opt, dict) and (opt.get("id") == "model" or opt.get("category") == "model") \
                and isinstance(opt.get("options"), list):
            opt = dict(opt)
            opt["options"] = [c for c in opt["options"] if _value(c) not in hidden]
        out.append(opt)
    return out


def _value(choice: Any) -> Any:
    return choice.get("value") if isinstance(choice, dict) else choice


def _entry_id(line: str) -> str:
    return line[len(_ENTRY_PREFIX):].strip().strip('"')


@contextlib.contextmanager
def locked(models_dir: Path) -> Iterator[None]:
    """The writers' lock (LOCK_FILE, flock — render-omp-config.sh takes the
    same). Blocks until it is free."""
    fd = os.open(str(Path(models_dir) / LOCK_FILE), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def add_alias(models_dir: Optional[Path], model_id: str) -> bool:
    """Make ``model_id`` loadable: a line in the alias list and an alias
    entry in models.yml (a copy of the current model's entry), under the
    writers' lock and from the file as it is THEN. True when the id is in
    models.yml afterwards; False when this is not a models.yml MC rendered
    (left untouched) or a file cannot be written."""
    if models_dir is None or not _ID_RE.match(model_id or ""):
        return False
    try:
        with locked(Path(models_dir)):
            return _add_alias_locked(Path(models_dir), model_id)
    except OSError:
        return False


def _add_alias_locked(models_dir: Path, model_id: str) -> bool:
    models = models_dir / MODELS_FILE
    try:
        text = models.read_text(encoding="utf-8")
        mode = models.stat().st_mode & 0o777
    except (OSError, UnicodeDecodeError):
        return False
    lines = text.splitlines()
    try:
        start = lines.index(_MODELS_LINE, lines.index(_PROVIDER_LINE) + 1) + 1
    except ValueError:
        return False
    tail = lines[start:]
    # The model list must run to the end of the file (the render's layout):
    # then a new entry appended at the end is one more list item.
    if not tail or not tail[0].startswith(_ENTRY_PREFIX) \
            or any(ln.strip() and not ln.startswith("      ") for ln in tail):
        return False
    ids = [_entry_id(ln) for ln in tail if ln.startswith(_ENTRY_PREFIX)]
    if ids and ids[0] == model_id:
        return True  # the runtime's own model (a render moved back to it)
    # The list first: unlisted, an alias in models.yml would be offered.
    known = read_aliases(models_dir)
    if model_id not in known and not _atomic_write(
            models_dir / ALIASES_FILE, "".join(f"{a}\n" for a in [*known, model_id]), 0o600):
        return False
    if model_id not in ids:
        first = [i for i, ln in enumerate(tail) if ln.startswith(_ENTRY_PREFIX)]
        end = first[1] if len(first) > 1 else len(tail)
        block = []
        for ln in tail[:end]:
            if ln.startswith(_ENTRY_PREFIX):
                ln = f'{_ENTRY_PREFIX}"{model_id}"'
            elif ln.startswith(_NAME_PREFIX):
                ln = f'{_NAME_PREFIX}"{model_id}"'
            block.append(ln)
        new_text = "\n".join(lines + block) + "\n"
        if not _atomic_write(models, new_text, mode):
            return False
    return True


def _atomic_write(path: Path, text: str, mode: int) -> bool:
    """Temp file in the same folder, mode set, one rename — a reader (an omp
    child starting) sees the old or the new file, never half of one."""
    try:
        fd, tmp = tempfile.mkstemp(prefix=f"{path.name}.", dir=str(path.parent))
    except OSError:
        return False
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
        return True
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        return False
