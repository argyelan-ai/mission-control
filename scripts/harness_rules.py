"""harness_rules.py — bring MC's rules (CARD.md, else SOUL.md) to host CLIs
that never read ``claude-config/``.

WHY: sync-config renders an agent's SOUL.md and (opt-in) CARD.md into
``<workspace_path>/claude-config/`` (backend docker_agent_sync). Only
claude-type launchers read that folder. grok and hermes start in their own
workspace and load their own instruction sources, so no MC rule reached
either model (harness matrix, rows ``instructions-task``/``-chat``).

Each harness gets the card the way its CLI really loads it:

- grok: ``--rules <text>`` (appended to grok's system prompt) —
  :func:`rules_source` picks the file, the bridge passes its text.
- hermes: no prompt flag. hermes loads the first of ``.hermes.md`` /
  ``AGENTS.md`` / ``CLAUDE.md`` / ``.cursorrules`` from its cwd
  (``agent/prompt_builder.build_context_files_prompt``, ``.hermes.md``
  first). :func:`write_managed_rules` writes the card there as a marked,
  MC-managed file and never overwrites a file it did not write.

Same contract as the omp fix (docker/omp-bridge/acp_client.card_prompt_args):
only a readable, non-empty file counts — no file means no change.
"""
from __future__ import annotations

import importlib.util
import logging
import os
from pathlib import Path
from typing import Callable, Optional

log = logging.getLogger("harness-rules")

#: Precedence: the Operating Card (opt-in, short) wins over the full SOUL.
RULE_FILES = ("CARD.md", "SOUL.md")

#: First line of every file MC writes. Only a file that starts with it is
#: ever overwritten or removed. Kept free of words hermes' context scan
#: treats as an injection inside an HTML comment.
MANAGED_MARKER = "<!-- mc-managed rules file: written by Mission Control"

#: The file name hermes loads first from its cwd.
HERMES_RULES_NAME = ".hermes.md"


def _read_usable(path: Path) -> Optional[str]:
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    return text if text.strip() else None


def rules_source(config_dir: Path) -> Optional[Path]:
    """CARD.md if readable and non-empty, else SOUL.md, else None."""
    for name in RULE_FILES:
        path = Path(config_dir) / name
        if _read_usable(path) is not None:
            return path
    return None


def rules_text(config_dir: Path) -> Optional[str]:
    """The text of :func:`rules_source`, or None."""
    path = rules_source(config_dir)
    return _read_usable(path) if path else None


def managed_body(source: Path, text: str) -> str:
    return (
        f"{MANAGED_MARKER} from claude-config/{source.name}; "
        f"edits here are replaced on the next start or task -->\n\n{text}"
    )


def is_managed(path: Path) -> bool:
    try:
        with path.open(encoding="utf-8") as fh:
            return fh.readline().startswith(MANAGED_MARKER)
    except (OSError, UnicodeDecodeError):
        return False


Scanner = Callable[[str], Optional[list]]


def write_managed_rules(
    target_dir: Path,
    config_dir: Path,
    *,
    name: str = HERMES_RULES_NAME,
    scan: Optional[Scanner] = None,
) -> str:
    """Write the rules into ``target_dir/name`` as an MC-managed file.

    Returns a short status for the log:

    - ``no-config``: ``config_dir`` does not exist (agent never synced) —
      nothing is touched.
    - ``written`` / ``unchanged``: the file holds the current rules.
    - ``skipped-foreign``: a file MC did not write is in the way — left
      alone, logged.
    - ``skipped-blocked``: ``scan`` reports findings (hermes would load
      only a "[BLOCKED…]" notice instead of the rules) — not written, and a
      stale MC file is removed.
    - ``removed`` / ``none``: no usable CARD.md/SOUL.md; a stale MC file is
      removed (clean rollback when the card is switched off).
    """
    config_dir = Path(config_dir)
    if not config_dir.is_dir():
        return "no-config"
    target = Path(target_dir) / name
    foreign = target.exists() and not is_managed(target)
    if foreign:
        log.warning(
            "rules file %s exists and was not written by MC — left alone, "
            "MC rules NOT delivered", target,
        )
        return "skipped-foreign"

    source = rules_source(config_dir)
    text = _read_usable(source) if source else None
    if text is not None and scan is not None:
        findings = scan(text)
        if findings:
            log.warning(
                "%s would be blocked by the harness' context scan (%s) — "
                "not written; switch the agent's operating card on",
                source, ", ".join(findings),
            )
            text = None
            status_if_none = "skipped-blocked"
        else:
            status_if_none = "none"
    else:
        status_if_none = "none"

    if text is None:
        if target.exists():
            try:
                target.unlink()
            except OSError as e:
                log.warning("cannot remove stale rules file %s: %s", target, e)
                return status_if_none
            return "removed" if status_if_none == "none" else status_if_none
        return status_if_none

    body = managed_body(source, text)
    try:
        if target.exists() and target.read_text(encoding="utf-8") == body:
            return "unchanged"
        Path(target_dir).mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(target.name + ".tmp")
        tmp.write_text(body, encoding="utf-8")
        os.replace(tmp, target)
    except OSError as e:
        log.warning("cannot write rules file %s: %s", target, e)
        return f"error: {e}"
    return "written"


def hermes_context_scanner(hermes_bin: str) -> Optional[Scanner]:
    """hermes' own context-file scan (``tools/threat_patterns.py`` in its
    install), or None when it cannot be found.

    hermes replaces a context file that matches its patterns with a
    "[BLOCKED: …]" line. The rendered SOUL.md does match (its curl examples
    carry ``$MC_API_URL``/``$MC_AGENT_TOKEN``), so writing it would deliver a
    block notice, not the rules. Asking hermes' own scanner keeps this check
    in step with the installed hermes version.
    """
    override = os.environ.get("HERMES_AGENT_DIR")
    if override:
        root = Path(override)
    else:
        try:
            # <install>/venv/bin/hermes → <install>
            root = Path(hermes_bin).resolve().parents[2]
        except (OSError, IndexError):
            return None
    module_path = root / "tools" / "threat_patterns.py"
    if not module_path.is_file():
        return None
    try:
        spec = importlib.util.spec_from_file_location("_hermes_threat_patterns", module_path)
        if spec is None or spec.loader is None:
            return None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        scan_fn = mod.scan_for_threats
    except Exception as e:  # noqa: BLE001 — a foreign module must never break a launch
        log.warning("hermes context scan not loadable (%s) — rules written unchecked", e)
        return None

    def _scan(text: str) -> Optional[list]:
        try:
            return list(scan_fn(text, scope="context"))
        except Exception as e:  # noqa: BLE001
            log.warning("hermes context scan failed (%s) — rules written unchecked", e)
            return None

    return _scan
