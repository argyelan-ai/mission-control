"""openclaude — the capabilities layer (model catalog, effort, slash commands).

openclaude is a Claude Code fork: transcript format, input channel and
state probe carry over unchanged (phase-0 discovery 2026-08-19). What does NOT
carry over is the capabilities layer — and that is exactly what is pinned here.

All fixtures in this file are REAL ``capture-pane`` outputs of
``mc-agent-openclaude-agent`` (openclaude 0.7.0, model ``qwen38-27b-unsloth-nvfp4``
against the Spark), recorded on 2026-08-19 in THROWAWAY tmux windows. No
personal data — generic picker chrome and model names.

The four expensively discovered differences from Claude Code:

1. **Scroll markers** ``↑``/``↓`` sit in the same column as the cursor
   ``❯``. The old ``_MODEL_ROW_RE`` silently dropped such lines.
2. **The list is longer than the picker** (fixed 10-line window,
   independent of the terminal height — verified live at 200x60).
   The footer ``and N more…`` gives the number of NOT visible rows,
   so ``total = visible + N``. The list wraps around when paging.
3. **Effort depends on the MODEL, not on the harness.** The ``/model`` picker says
   so under the list for the highlighted row — both variants seen
   live: ``○ Effort not supported for qwen38-27b-unsloth-nvfp4`` and
   ``◐ Medium effort (default) ← → to adjust`` (gpt-5.2-codex).
4. **Its own level list.** ``/effort zzz`` answers with its own
   validator: ``Invalid argument: zzz. Valid options are: low, medium, high,
   max, xhigh, auto`` — so WITHOUT ``ultracode``, which Claude Code knows.
"""
from __future__ import annotations

import json
import subprocess
from types import SimpleNamespace

import pytest

import app.redis_client as redis_client_mod
from app.services import agent_chat_input
from app.services import harness_catalog as hc

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def no_real_fleet_access(monkeypatch):
    """Watchdog against the real-host leak — the class of bug that has hit this
    file three times already.

    ``mc-agent-openclaude-agent`` is a REAL container on the operator's machine. Anyone
    who forgets a stub here lets the suite send ``docker exec -u agent
    mc-agent-openclaude-agent openclaude --version`` into the running fleet
    — and does not notice, because ``resolve_cli_version`` swallows every exception
    and returns ``None``. That is exactly why leaks are collected here and
    only checked at teardown instead of raising.

    Tests that replace ``subprocess.run`` themselves (version parser)
    override this stub — monkeypatch undoes things in reverse
    order, so those are untouched."""
    leaked: list[list[str]] = []

    def _record(argv, **kwargs):
        if isinstance(argv, (list, tuple)) and argv and argv[0] == "docker":
            leaked.append(list(argv))
        return subprocess.CompletedProcess(argv, returncode=1, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", _record)
    yield
    assert not leaked, f"Test griff in die echte Flotte: {leaked}"


# ══════════════════════════════════════════════════════════════════════════
# Echte Pane-Fixtures (mc-agent-openclaude-agent, openclaude 0.7.0, 19.08.2026)
# ══════════════════════════════════════════════════════════════════════════

# The picker on OPEN: the cursor is on the active model (``✔``),
# so the effort line below it names exactly this model.
OPENCLAUDE_PICKER_OPEN = """\
  Select model
  Switch between Claude models. Applies to this session and future OpenClaude sessions. For other/previous model names, specify with --model.

  ↑ 7.  gpt-5.2-codex               GPT-5.2 Codex with high reasoning
    8.  gpt-5.1-codex-max           GPT-5.1 Codex Max for deep reasoning
    9.  gpt-5.1-codex-mini          GPT-5.1 Codex Mini - faster, cheaper
    10. gpt-5.5-mini                GPT-5.5 Mini - faster, cheaper
    11. gpt-5.4-mini                GPT-5.4 Mini - faster, cheaper
    12. Sonnet                      Sonnet 4.6 · Best for everyday tasks
    13. Sonnet (1M context)         Sonnet 4.6 for long sessions
    14. Opus 4.1                    Opus 4.1 · Legacy
    15. Haiku                       Haiku 3.5 for simple tasks
  ❯ 16. qwen38-27b-unsloth-nvfp4 ✔  Custom model
     and 6 more…

  ○ Effort not supported for qwen38-27b-unsloth-nvfp4

  Enter to confirm · Esc to exit
"""

# After scrolling up: rows 1–10, the ``↓`` marker sits on the last
# visible row. (The description column collapses in the process —
# ``GPT-5.5 Minim- faster`` was really recorded like that. Uninteresting: the
# description is discarded, the label sits in its own column.)
OPENCLAUDE_PICKER_TOP = """\
  Select model
  Switch between Claude models. Applies to this session and future OpenClaude sessions. For other/previous model names, specify with --model.

  ❯ 1.  Default (recommended)  Use the default model (currently qwen38-27b-unsloth-nvfp4)
    2.  gpt-5.5                GPT-5.5 with high reasoning
    3.  gpt-5.4                GPT-5.4 with high reasoning
    4.  gpt-5.3-codex          GPT-5.3 Codex with high reasoning
    5.  gpt-5.3-codex-spark    GPT-5.3 Codex Spark for fast tool loops
    6.  codexspark             GPT-5.3 Codex Spark alias for fast tool loops
    7.  gpt-5.2-codex          GPT-5.2 Codex with high reasoning
    8.  gpt-5.1-codex-max      GPT-5.1 Codex Max for deep reasoning
    9.  gpt-5.1-codex-mini     GPT-5.1 Codex Mini - faster, cheaper
  ↓ 10. gpt-5.5-mini           GPT-5.5 Minim- faster, cheaper
     and 6 more…

  ○ Effort not supported for Default (recommended)

  Enter to confirm · Esc to exit
"""

# Cursor on ``gpt-5.2-codex`` — a model that CAN do effort. The second,
# decisive variant of the same line.
OPENCLAUDE_PICKER_EFFORT_SUPPORTED = """\
  Select model

  ↑ 5.  gpt-5.3-codex-spark  GPT-5.3 Codex Spark for fast tool loops
  ❯ 7.  gpt-5.2-codex        GPT-5.2 Codex with high reasoning
  ↓ 14. Opus 4.1             Opus 4.1 · Legacy
     and 6 more…

  ◐ Medium effort (default) ← → to adjust

  Enter to confirm · Esc to exit
"""

# Claude Code's own effort line (fixture from test_harness_catalog.py) —
# the same parser must read both spellings (``←/→`` vs. ``← →``).
CLAUDE_EFFORT_LINE = "   ● High effort (default) ←/→ to adjust\n"


def _agent(slug="openclaude-agent", harness="openclaude", runtime="cli-bridge"):
    return SimpleNamespace(slug=slug, agent_runtime=runtime, harness=harness)


# ══════════════════════════════════════════════════════════════════════════
# 1 — parse_model_picker: Scroll-Marker, openclaude-Zeilenformat, Aliasse
# ══════════════════════════════════════════════════════════════════════════


async def test_scroll_marker_rows_are_not_silently_dropped():
    """The most expensive of the four differences: ``↑``/``↓`` sit in the
    cursor column. The old pattern ``^\\s*(?:❯\\s*)?\\d+\\.`` dropped such
    rows without complaint — with openclaude that is EVERY first
    and last visible row."""
    options = hc.parse_model_picker(OPENCLAUDE_PICKER_OPEN, harness="openclaude")
    commands = [o["command"] for o in options]

    assert "gpt-5.2-codex" in commands  # trug den ``↑``-Marker

    top = hc.parse_model_picker(OPENCLAUDE_PICKER_TOP, harness="openclaude")
    assert "gpt-5.5-mini" in [o["command"] for o in top]  # trug den ``↓``-Marker


async def test_openclaude_picker_rows_parse_to_verified_commands():
    """Every command token here was verified live — in a
    throwaway window with its OWN ``CLAUDE_CONFIG_DIR``, so that no writer
    could touch the agent's real ``settings.json``:

    - ``default``  -> ``Set model to … (default)``, the ``model`` key
      disappears from the file (exactly the meaning of the row).
    - ``opus``     -> the ``✔`` lands on row 14 ``Opus 4.1``.
    - ``haiku``    -> the ``✔`` lands on row 15 ``Haiku``.
    - ``sonnet``   -> valid model (persisted), see its own test.
    - bare model IDs (``gpt-5.2-codex``, ``qwen38-27b-unsloth-nvfp4``)
      are their own token — ``qwen38-27b-unsloth-nvfp4`` appears verbatim
      as ``model`` in the agent's settings.json.

    Counter-check that openclaude validates at all: ``/model
    zzz-not-a-model`` -> ``Model 'zzz-not-a-model' not found``, file
    unchanged. A wrongly guessed token would therefore be an outage, not
    a cosmetic error."""
    options = hc.parse_model_picker(OPENCLAUDE_PICKER_TOP, harness="openclaude")

    assert options[0] == {"command": "default", "label": "Default"}
    assert {"command": "gpt-5.3-codex-spark", "label": "gpt-5.3-codex-spark"} in options
    assert {"command": "codexspark", "label": "codexspark"} in options

    open_rows = hc.parse_model_picker(OPENCLAUDE_PICKER_OPEN, harness="openclaude")
    by_command = {o["command"]: o["label"] for o in open_rows}
    assert by_command["opus"] == "Opus 4.1"
    assert by_command["haiku"] == "Haiku"
    assert by_command["sonnet"] == "Sonnet"
    # The active model: ``✔`` must leak neither into the label nor into the command.
    assert by_command["qwen38-27b-unsloth-nvfp4"] == "qwen38-27b-unsloth-nvfp4"


async def test_unresolvable_label_is_dropped_not_guessed():
    """``Sonnet (1M context)`` is the one row whose token could NOT
    be determined: ``sonnet (1m context)`` and ``sonnet-1m``
    both answer ``not found``; ``sonnet[1m]`` is accepted,
    but then shows up as ``16. sonnet[1m] ✔  Custom model`` and NOT
    as the intended row 13 — so it is unproven whether it
    means the same thing.

    Better one row fewer in the dropdown than a click that sets a model
    on the agent that nobody wanted. It is still not hidden:
    ``_discover_via_throwaway_window`` logs it."""
    commands = [o["command"] for o in hc.parse_model_picker(OPENCLAUDE_PICKER_OPEN, harness="openclaude")]

    assert "Sonnet (1M context)" not in commands
    assert "sonnet[1m]" not in commands
    assert not any(c.lower().startswith("sonnet (") for c in commands)


async def test_claude_picker_still_parses_unchanged():
    """Regression net: the Claude Code path must not change because of the
    marker extension."""
    from tests.test_harness_catalog import REAL_MODEL_PICKER_PANE

    assert hc.parse_model_picker(REAL_MODEL_PICKER_PANE) == [
        {"command": "default", "label": "Default"},
        {"command": "sonnet", "label": "Sonnet"},
        {"command": "opus", "label": "Opus"},
        {"command": "haiku", "label": "Haiku"},
        {"command": "Qwen/Qwen3.6-35B-A3B-FP8", "label": "Qwen/Qwen3.6-35B-A3B-FP8"},
    ]


# ══════════════════════════════════════════════════════════════════════════
# 2 — Paging: the catalog is longer than the window
# ══════════════════════════════════════════════════════════════════════════


async def test_picker_page_reports_hidden_row_count():
    """``and N more…`` = number of NOT visible rows. This gives the
    collector its target count instead of guessing when it is done: 10 visible
    + 6 hidden = 16 (verified live: scrolling up showed 1–10 with
    ``and 6 more…`` as well)."""
    rows, hidden, seen = hc._parse_picker_page(OPENCLAUDE_PICKER_OPEN, "openclaude")

    assert hidden == 6
    assert sorted(seen) == list(range(7, 17))  # 10 visible rows, 7..16
    # ``seen`` ALSO counts the skipped row 13 ("Sonnet (1M context)").
    # Exactly why: with ``len(rows)`` the target would be 9+6=15 instead of 16 —
    # the collector would have stopped too early and swallowed rows silently.
    assert 13 in seen and 13 not in rows
    assert len(seen) + hidden == 16


async def test_picker_page_without_footer_reports_no_hidden_rows():
    """A picker that fits entirely into the window (Claude Code) has no
    footer — then there is nothing to page."""
    from tests.test_harness_catalog import REAL_MODEL_PICKER_PANE

    rows, hidden, seen = hc._parse_picker_page(REAL_MODEL_PICKER_PANE, "claude")
    assert hidden is None
    assert len(rows) == len(seen) == 5


async def test_discovery_pages_until_the_whole_catalog_is_collected(monkeypatch):
    """The collector pages until it has as many rows as the footer
    promises — a single ``capture-pane`` only returns the window.
    The list wraps around while paging (live: from row 7, 9x Down led to 16,
    another 9x to 9, another 9x to 2), so paging in ONE
    direction is enough."""
    captures = iter([OPENCLAUDE_PICKER_OPEN, OPENCLAUDE_PICKER_TOP])
    keys: list[str] = []

    async def _capture(slug, window):
        return next(captures, OPENCLAUDE_PICKER_TOP)

    async def _tmux(slug, args):
        keys.append(" ".join(args))

    async def _ready(slug, window):
        return True

    monkeypatch.setattr(hc, "_capture", _capture)
    monkeypatch.setattr(hc, "_tmux", _tmux)
    monkeypatch.setattr(hc, "_wait_for_ready", _ready)
    monkeypatch.setattr(hc, "_DISCOVERY_POLL_INTERVAL_SECONDS", 0)

    result = await hc._discover_via_throwaway_window(_agent())
    commands = [o["command"] for o in result["models"]]

    # Zeilen aus BEIDEN Ausschnitten, jede genau einmal.
    assert "gpt-5.5" in commands          # nur im oberen Ausschnitt
    assert "qwen38-27b-unsloth-nvfp4" in commands  # nur im unteren
    assert len(commands) == len(set(commands))
    assert any("Down" in k for k in keys), "without paging the catalog stays incomplete"
    assert any("Escape" in k for k in keys), "the picker must be cancelled"


# ══════════════════════════════════════════════════════════════════════════
# 2b — The picker must NEVER set a model
#
# The most expensive finding of this round, found by the operator themselves and proven
# live: the discovery sent a FIXED number of Enters per harness (2 for
# Claude Code, 1 for openclaude) on the assumption that the first one only confirms
# the autocomplete. Wrong — after one Enter the picker is
# open, and its footer reads literally:
#
#     Enter to set as default · s to use this session only · Esc to cancel
#
# So the second Enter set the highlighted model AS DEFAULT. It stayed
# invisible only because the cursor sits on the ACTIVE model —
# the "choice" mostly hit the same one again. In the stock: 41 session files for
# 8 agents with "Set model to … and saved as your default".
#
# The tests here pin down behaviour that survives another
# CLI update: look first, then type — never the other way round.
# ══════════════════════════════════════════════════════════════════════════


def _picker_probe(monkeypatch, opens_after_enters: int):
    """Imitates the CLI, not just its output: the picker opens after
    ``opens_after_enters`` Enters, and **every further Enter then sets
    the highlighted model as default** — exactly what the footer of the
    real picker announces ("Enter to set as default").

    What matters is that the CLI reacts to keys WITHOUT anyone
    looking. A first version of this helper only remembered what was on
    screen at a capture — and let the old version with a
    fixed Enter count pass, because nothing was ever captured between its
    two Enters. ``state["model_set"]`` is therefore the
    real assertion of these tests."""
    timeline: list[str] = []
    state = {"enters": 0, "model_set": False}

    async def _tmux(slug, args):
        joined = " ".join(args)
        timeline.append(f"keys:{joined}")
        if joined.endswith("Enter"):
            if state["enters"] >= opens_after_enters:
                # The picker was already open: this Enter selects and
                # persists the choice.
                state["model_set"] = True
                timeline.append("cli:MODELL-ALS-STANDARD-GESETZT")
            state["enters"] += 1

    async def _capture(slug, window):
        opened = state["enters"] >= opens_after_enters
        timeline.append("capture:picker" if opened else "capture:prompt")
        return OPENCLAUDE_PICKER_OPEN if opened else "❯ /model"

    async def _ready(slug, window):
        return True

    monkeypatch.setattr(hc, "_tmux", _tmux)
    monkeypatch.setattr(hc, "_capture", _capture)
    monkeypatch.setattr(hc, "_wait_for_ready", _ready)
    monkeypatch.setattr(hc, "_DISCOVERY_POLL_INTERVAL_SECONDS", 0)
    monkeypatch.setattr(hc, "_PICKER_OPEN_CONFIRM_SECONDS", 0)
    return timeline, state


@pytest.mark.parametrize("harness", ["openclaude", "claude"])
async def test_no_enter_reaches_an_open_picker(monkeypatch, harness):
    """THE assertion of this round: a discovery run must NEVER set a model.
    The imitated CLI reports it itself as soon as an Enter hits an
    already open picker.

    BOTH harnesses, with the same picker behaviour (it opens after ONE
    Enter) — because that was exactly the wrong assumption: for Claude Code
    "two Enters" was hard-wired, and the second one hit the open
    picker. A test with openclaude only (where it was "one") would never
    have seen the bug."""
    timeline, state = _picker_probe(monkeypatch, opens_after_enters=1)

    await hc._discover_via_throwaway_window(_agent(harness=harness))

    assert state["model_set"] is False, (
        "an Enter hit the open picker and set the model as default: "
        f"{timeline}"
    )
    assert state["enters"] == 1
    assert "capture:picker" in timeline, "the picker must open at all during the run"


async def test_a_second_enter_only_when_the_picker_stayed_shut(monkeypatch):
    """The opposite direction: if the picker stays shut after the first Enter (Claude
    Code catches it with its autocomplete), a second one is indeed
    sent. Otherwise the fix would be a discovery that never finds anything
    with Claude Code."""
    timeline, state = _picker_probe(monkeypatch, opens_after_enters=2)

    result = await hc._discover_via_throwaway_window(_agent(harness="claude"))

    assert state["enters"] == 2
    assert state["model_set"] is False, timeline
    assert result["models"], "the catalog must be there after the second Enter"


async def test_picker_that_never_opens_stops_typing(monkeypatch):
    """Emergency brake: if nothing opens at all, we do not keep typing into an input
    that obviously does not understand us — at most
    ``_PICKER_OPEN_MAX_ENTERS``, then abort with Escape."""
    timeline, state = _picker_probe(monkeypatch, opens_after_enters=99)

    result = await hc._discover_via_throwaway_window(_agent())

    assert state["enters"] == hc._PICKER_OPEN_MAX_ENTERS
    assert state["model_set"] is False
    assert result["models"] == []
    assert any(e.endswith("Escape") for e in timeline), "the attempt must be cleaned up"


async def test_discovery_window_runs_in_its_own_working_directory(monkeypatch):
    """Second half of the same finding: the probe puts its session file in the
    project folder of its working directory. If it starts in
    ``/home/agent``, it lands exactly where
    ``transcript_chat.resolve_transcript_dir`` reads the agent's
    conversation — and hides it as the newest file."""
    windows: list[list[str]] = []

    async def _tmux(slug, args):
        if args and args[0] == "new-window":
            windows.append(list(args))

    async def _ready(slug, window):
        return False

    monkeypatch.setattr(hc, "_tmux", _tmux)
    monkeypatch.setattr(hc, "_wait_for_ready", _ready)

    await hc._discover_via_throwaway_window(_agent())

    assert windows, "no window, no discovery"
    args = windows[0]
    assert "-c" in args, "without -c the window starts in the agent's home directory"
    assert args[args.index("-c") + 1] == "/workspace"
    assert args[args.index("-c") + 1] != "/home/agent"


async def test_discovery_starts_the_openclaude_binary_not_claude(monkeypatch):
    """A ``claude`` call in the openclaude container starts the wrong (or
    no) CLI — the window would never become ready and the catalog would stay
    empty forever."""
    started: list[str] = []

    async def _tmux(slug, args):
        if args and args[0] == "new-window":
            started.append(args[-1])

    async def _ready(slug, window):
        return False

    monkeypatch.setattr(hc, "_tmux", _tmux)
    monkeypatch.setattr(hc, "_wait_for_ready", _ready)

    await hc._discover_via_throwaway_window(_agent())
    assert started == ["openclaude --dangerously-skip-permissions"]

    started.clear()
    await hc._discover_via_throwaway_window(_agent(harness="claude"))
    assert started == ["claude --dangerously-skip-permissions"]


# ══════════════════════════════════════════════════════════════════════════
# 3 — Effort haengt am MODELL
# ══════════════════════════════════════════════════════════════════════════


async def test_parse_effort_line_reads_the_unsupported_case():
    support = hc.parse_effort_line(OPENCLAUDE_PICKER_OPEN)

    assert support["supported"] is False
    assert support["model"] == "qwen38-27b-unsloth-nvfp4"
    assert support["level"] is None


async def test_parse_effort_line_reads_the_supported_case():
    support = hc.parse_effort_line(OPENCLAUDE_PICKER_EFFORT_SUPPORTED)

    assert support["supported"] is True
    assert support["level"] == "medium"


async def test_parse_effort_line_reads_claude_arrow_spelling():
    """Claude Code schreibt ``←/→``, openclaude ``← →`` — derselbe Parser."""
    assert hc.parse_effort_line(CLAUDE_EFFORT_LINE) == {
        "supported": True, "model": None, "level": "high",
    }


async def test_parse_effort_line_unknown_when_nothing_says_so():
    """``unknown`` is a first-class state (adapter contract): better to
    claim nothing than to guess."""
    assert hc.parse_effort_line("some pane without a picker") == {
        "supported": None, "model": None, "level": None,
    }


async def test_discovery_harvests_effort_support_from_the_same_probe(monkeypatch):
    """No second throwaway run for the effort: on OPEN the picker sits
    on the agent's active model, so the very
    first capture answers the question 'can THIS model do effort?'."""
    async def _capture(slug, window):
        return OPENCLAUDE_PICKER_OPEN

    monkeypatch.setattr(hc, "_capture", _capture)
    monkeypatch.setattr(hc, "_tmux", lambda slug, args: _noop())
    monkeypatch.setattr(hc, "_wait_for_ready", _true())
    monkeypatch.setattr(hc, "_DISCOVERY_POLL_INTERVAL_SECONDS", 0)

    result = await hc._discover_via_throwaway_window(_agent())

    assert result["effort"]["supported"] is False
    assert result["effort"]["model"] == "qwen38-27b-unsloth-nvfp4"


def _noop():
    async def _inner():
        return None
    return _inner()


def _true():
    async def _inner(slug, window):
        return True
    return _inner


# ══════════════════════════════════════════════════════════════════════════
# 4 — harness_for / resolve_cli_version
# ══════════════════════════════════════════════════════════════════════════


async def test_harness_for_accepts_openclaude():
    assert hc.harness_for(_agent()) == "openclaude"
    assert hc.harness_for(_agent(harness="claude")) == "claude"


async def test_harness_for_still_refuses_foreign_clis():
    """kimi/omp stay out: a ``/model`` probe into a foreign TUI is
    not a broken Claude but a different device."""
    for harness in ("kimi", "omp", None):
        assert hc.harness_for(_agent(harness=harness)) is None


async def test_resolve_cli_version_uses_the_openclaude_binary(monkeypatch):
    """``openclaude --version`` -> ``0.7.0 (OpenClaude)`` (verified live).
    Important, because the transcript field ``version`` says
    ``"unknown"`` for openclaude and is therefore useless as a cache key."""
    seen = {}

    def _fake_run(argv, **kwargs):
        seen["argv"] = argv
        return subprocess.CompletedProcess(argv, returncode=0, stdout="0.7.0 (OpenClaude)\n", stderr="")

    monkeypatch.setattr(subprocess, "run", _fake_run)

    assert await hc.resolve_cli_version(_agent()) == "0.7.0"
    assert seen["argv"][-2:] == ["openclaude", "--version"]


async def test_resolve_cli_version_none_for_foreign_harness(monkeypatch):
    """Without a known binary nothing is executed at all — not ``claude``
    on a hunch into a kimi container."""
    def _boom(argv, **kwargs):
        raise AssertionError(f"kein Aufruf erwartet: {argv}")

    monkeypatch.setattr(subprocess, "run", _boom)
    assert await hc.resolve_cli_version(_agent(harness="kimi")) is None


# ══════════════════════════════════════════════════════════════════════════
# 5 — Cache: getrennt je Harness
# ══════════════════════════════════════════════════════════════════════════


@pytest.fixture
async def redis_env(fake_redis, monkeypatch):
    monkeypatch.setattr(redis_client_mod, "_redis", fake_redis)
    return fake_redis


async def test_catalog_cache_does_not_leak_between_harnesses(monkeypatch, redis_env):
    """Both harnesses can carry the same version number — the
    harness name therefore belongs in the key (and already does)."""
    async def _version(a):
        return "0.7.0"

    monkeypatch.setattr(hc, "resolve_cli_version", _version)
    await redis_env.set(
        hc.RedisKeys.model_catalog("claude", "0.7.0", "openclaude-agent"),
        json.dumps([{"command": "opus", "label": "Opus"}]),
    )

    calls = {"n": 0}

    async def _discover(a):
        calls["n"] += 1
        return {"models": [{"command": "haiku", "label": "Haiku"}], "effort": {"supported": None, "model": None, "level": None}}

    monkeypatch.setattr(hc, "_discover_via_throwaway_window", _discover)

    assert await hc.discover_model_catalog(_agent()) == [{"command": "haiku", "label": "Haiku"}]
    assert calls["n"] == 1


async def test_effort_answer_is_not_cached_across_models(monkeypatch, redis_env):
    """FINDING 2: for 24h the cache key carried NO model, but the answer
    depends on the model. After ``/model gpt-5.2-codex`` the chip
    therefore kept reporting ``canSwitchEffort=false`` for a model that knows levels
    — and conversely the control stayed active after switching to a model WITHOUT
    effort and wrote a level that this model ignores."""
    async def _version(a):
        return "0.7.0"

    monkeypatch.setattr(hc, "resolve_cli_version", _version)

    runs: list[str | None] = []
    answers = {
        "qwen38-27b-unsloth-nvfp4": {"supported": False, "model": "qwen38-27b-unsloth-nvfp4", "level": None},
        "gpt-5.2-codex": {"supported": True, "model": None, "level": "medium"},
    }
    current = {"model": "qwen38-27b-unsloth-nvfp4"}

    async def _discover(agent):
        runs.append(current["model"])
        return {"models": [{"command": "x", "label": "X"}], "effort": answers[current["model"]]}

    monkeypatch.setattr(hc, "_discover_via_throwaway_window", _discover)
    agent = _agent()

    first = await hc.discover_effort_support(agent, current["model"])
    assert first["supported"] is False

    # Second call with the SAME model: the cache hits, no second
    # throwaway window.
    assert (await hc.discover_effort_support(agent, current["model"]))["supported"] is False
    assert runs == ["qwen38-27b-unsloth-nvfp4"]

    # Model change — the old answer must NOT apply any more.
    current["model"] = "gpt-5.2-codex"
    after = await hc.discover_effort_support(agent, current["model"])

    assert after["supported"] is True, "die Antwort des alten Modells hielt sich"
    assert runs == ["qwen38-27b-unsloth-nvfp4", "gpt-5.2-codex"]


async def test_cache_key_carries_the_model(redis_env):
    """The lock deliberately stays WITHOUT a model (it protects the one
    throwaway window per container), the entry carries it — and no
    model name can ever hit the lock key."""
    a = hc.RedisKeys.model_catalog("openclaude", "0.7.0", "openclaude-agent", "gpt-5.2-codex")
    b = hc.RedisKeys.model_catalog("openclaude", "0.7.0", "openclaude-agent", "qwen38-27b")
    lock = hc.RedisKeys.model_catalog_discovery_lock("openclaude", "0.7.0", "openclaude-agent")

    assert a != b
    assert hc.RedisKeys.model_catalog("openclaude", "0.7.0", "openclaude-agent", "discovery-lock") != lock


async def test_legacy_cached_list_is_still_readable(monkeypatch, redis_env):
    """Before this round a bare list sat in the cache. After the deploy
    such an entry must not end in an error — it just has no
    effort statement."""
    async def _version(a):
        return "2.1.234"

    monkeypatch.setattr(hc, "resolve_cli_version", _version)
    await redis_env.set(
        hc.RedisKeys.model_catalog("claude", "2.1.234", "rex"),
        json.dumps([{"command": "opus", "label": "Opus"}]),
    )

    agent = _agent(slug="rex", harness="claude")
    assert await hc.discover_model_catalog(agent) == [{"command": "opus", "label": "Opus"}]
    assert (await hc.discover_effort_support(agent))["supported"] is None


# ══════════════════════════════════════════════════════════════════════════
# 6 — agent_chat_input: Stufen, Gate, Grund, Slash-Kommandos
# ══════════════════════════════════════════════════════════════════════════


async def test_openclaude_effort_levels_exclude_ultracode():
    """Collected live with the persistence-free trick from the adapter skill:
    ``/effort zzz`` -> ``Invalid argument: zzz. Valid options are: low,
    medium, high, max, xhigh, auto``. Claude Code's ``ultracode`` is missing —
    anyone who passes on the Claude list offers a control with a level
    that this CLI rejects."""
    levels = agent_chat_input.effort_levels_for("openclaude")

    assert "ultracode" not in levels
    assert set(levels) == {"low", "medium", "high", "xhigh", "max"}
    assert "auto" not in levels  # deletes the override, is not a level
    assert "ultracode" in agent_chat_input.effort_levels_for("claude")


def _stub_effort_support(monkeypatch, tmp_path, **support):
    """Stubs ALL three paths into the real fleet that ``effort_capabilities``
    would otherwise take.

    Without the third one (``resolve_cli_version``) this test file ran
    ``docker exec -u agent mc-agent-openclaude-agent openclaude
    --version`` on the operator's machine: the container exists there, so the suite reached into
    the running fleet. ``_check_effort_levels_version_drift`` runs BEFORE
    the effort stub and bypasses it — exactly the "real-host leak"
    that ``test_agent_chat_router.py`` already stubs against."""
    async def _support(agent, model=None):
        return {"supported": None, "model": None, "level": None, **support}

    async def _no_version(agent):
        return None

    monkeypatch.setattr(agent_chat_input, "discover_effort_support", _support)
    monkeypatch.setattr(agent_chat_input, "resolve_cli_version", _no_version)
    monkeypatch.setattr(agent_chat_input, "_host_home", lambda: tmp_path)


async def test_effort_capabilities_openclaude_model_without_effort_explains_why(monkeypatch, tmp_path):
    """The core of the task: NOT just hiding. The agent gets no
    control (its model knows no levels), but a REASON that the UI can
    read out. The level ladder still comes along — it describes the
    harness, not the right to switch (existing semantics of the read-only chip)."""
    _stub_effort_support(
        monkeypatch, tmp_path, supported=False, model="qwen38-27b-unsloth-nvfp4"
    )

    caps = await agent_chat_input.effort_capabilities(_agent())

    assert caps["canSwitchEffort"] is False
    assert caps["effortReason"] == "model_no_effort"
    assert caps["effortLevels"] == ["low", "medium", "high", "xhigh", "max"]
    # The model the CLI made the statement about travels along —
    # otherwise the explanation text in the frontend applies to the model that is JUST shown
    # and claims something about it that was only measured for the old one.
    assert caps["effortModel"] == "qwen38-27b-unsloth-nvfp4"


async def test_model_without_effort_reports_no_level_at_all(monkeypatch, tmp_path):
    """FINDING 4: the persisted level must NOT come along here. The
    frontend fills the chip's bar from it — an agent with
    ``effortLevel: "xhigh"`` in settings.json showed a 100 % filled
    bar and ``data-level="xhigh"`` on a model without effort.
    The chip thus claimed a level that the model ignores; exactly
    the lying display the gate was built against."""
    _stub_effort_support(monkeypatch, tmp_path, supported=False, model="qwen38-27b")
    cfg = tmp_path / ".mc" / "agents" / "openclaude-agent" / "claude-config"
    cfg.mkdir(parents=True)
    (cfg / "settings.json").write_text(json.dumps({"effortLevel": "xhigh"}))

    caps = await agent_chat_input.effort_capabilities(_agent())

    assert caps["effort"] is None, "an ineffective level must not fill the bar"
    assert caps["effortReason"] == "model_no_effort"


async def test_effort_capabilities_openclaude_model_with_effort_can_switch(monkeypatch, tmp_path):
    _stub_effort_support(
        monkeypatch, tmp_path, supported=True, model="gpt-5.2-codex", level="medium"
    )

    caps = await agent_chat_input.effort_capabilities(_agent())

    assert caps["canSwitchEffort"] is True
    assert caps["effortReason"] is None


async def test_effort_capabilities_reads_persisted_level_for_openclaude(monkeypatch, tmp_path):
    """openclaude nutzt denselben Config-Mount
    (``~/.mc/agents/<slug>/claude-config`` -> ``/home/agent/.claude``) — live
    gegengeprueft, indem ``/effort low`` im Container die Datei schrieb
    (danach zurueckgesetzt)."""
    _stub_effort_support(monkeypatch, tmp_path, supported=True, model="gpt-5.2-codex")

    cfg = tmp_path / ".mc" / "agents" / "openclaude-agent" / "claude-config"
    cfg.mkdir(parents=True)
    (cfg / "settings.json").write_text(json.dumps({"effortLevel": "xhigh"}))
    assert (await agent_chat_input.effort_capabilities(_agent()))["effort"] == "xhigh"

    # openclaude does NOT know ultracode — such a value in the file must
    # not be passed on as a valid level.
    (cfg / "settings.json").write_text(json.dumps({"effortLevel": "ultracode"}))
    assert (await agent_chat_input.effort_capabilities(_agent()))["effort"] is None


async def test_set_effort_accepts_openclaude_and_its_levels(monkeypatch):
    """The hard gate used to let ONLY ``claude`` through. Proven live that
    openclaude knows the argument form: ``/effort low`` ->
    ``Set effort level to low: Quick, straightforward implementation with
    minimal overhead`` and ``effortLevel: "low"`` in settings.json
    (reset afterwards). The confirmation marker
    (``effort level to <level>``) therefore carries over unchanged."""
    sent = _stub_set_effort(monkeypatch, supported=True, model="gpt-5.2-codex")

    await agent_chat_input.set_effort(_agent(), "low")
    assert any("/effort low" in a for a in sent[0])

    # ultracode is Claude vocabulary — openclaude would reject it,
    # so do not even type it.
    with pytest.raises(ValueError):
        await agent_chat_input.set_effort(_agent(), "ultracode")


def _stub_set_effort(monkeypatch, **support):
    """All I/O paths of ``set_effort`` intercepted — including the
    model gate, which would otherwise open a real throwaway window in the
    openclaude agent's container."""
    sent: list[list[str]] = []

    async def _run(argv):
        sent.append(argv)

    async def _busy(agent):
        return False

    async def _verified(agent, level):
        return True

    async def _support(agent, model=None):
        return {"supported": None, "model": None, "level": None, **support}

    def _model(slug):
        return support.get("model")

    monkeypatch.setattr(agent_chat_input, "_run_docker_exec", _run)
    monkeypatch.setattr(agent_chat_input, "_pane_is_busy", _busy)
    monkeypatch.setattr(agent_chat_input, "_verify_effort_applied", _verified)
    monkeypatch.setattr(agent_chat_input, "discover_effort_support", _support)
    monkeypatch.setattr(agent_chat_input, "_persisted_model", _model)
    return sent


async def test_set_effort_refuses_a_model_without_effort_levels(monkeypatch):
    """FINDING 3: the docstring called itself "mirror of the capabilities gate",
    but the MODEL gate was missing there. A direct
    ``POST /chat/effort {"level":"high"}`` got through both previous checks for an
    agent on a model without effort levels and typed
    ``/effort high`` into the live pane: the level lands in settings.json,
    the model ignores it."""
    sent = _stub_set_effort(monkeypatch, supported=False, model="qwen38-27b-unsloth-nvfp4")

    with pytest.raises(agent_chat_input.InputNotSupportedError):
        await agent_chat_input.set_effort(_agent(), "high")

    assert sent == [], "NO keystroke may have gone into the live pane"


async def test_set_effort_still_works_when_the_probe_is_unsure(monkeypatch):
    """``supported=None`` (cold cache, lock, probe failed) stays
    switchable — identical to the capabilities gate. "Not determined yet" is
    no reason to refuse a working switch; that was the
    state of the whole fleet before this round."""
    sent = _stub_set_effort(monkeypatch, supported=None)

    await agent_chat_input.set_effort(_agent(), "low")

    assert any("/effort low" in a for a in sent[0])


async def test_slash_commands_openclaude_has_its_own_builtins():
    """openclaude ships its own builtin list (paged through live)
    — Claude Code's eight commands are too few here AND partly wrong."""
    caps = await agent_chat_input.slash_command_capabilities(_agent())
    names = {c["name"] for c in caps["slashCommands"]}

    for own in ("btw", "buddy", "provider", "rewind", "wiki", "insights"):
        assert own in names, f"/{own} fehlt — openclaude-eigenes Builtin"
    for shared in ("model", "effort", "clear", "compact", "context", "status", "help", "resume"):
        assert shared in names
    # Installed skills come via skill discovery, not via the
    # static list — otherwise we claim skills this agent does not have.
    for skill in ("pdf", "xlsx", "brand-guidelines", "webapp-testing"):
        assert skill not in names


async def test_model_options_openclaude_cold_cache_offers_nothing(monkeypatch, tmp_path):
    """The static fallback (``settings.model_aliases``) is
    Claude vocabulary. For openclaude it would be a guess — better an
    empty dropdown than a choice that breaks the agent."""
    async def _empty(agent, model=None):
        return []

    async def _windows():
        return {}

    monkeypatch.setattr(agent_chat_input, "discover_model_catalog", _empty)
    monkeypatch.setattr(agent_chat_input, "get_observed_model_windows", _windows)
    monkeypatch.setattr(agent_chat_input, "_host_home", lambda: tmp_path)

    caps = await agent_chat_input.model_options_capabilities(_agent())
    assert caps["modelOptions"] == []


async def test_send_text_gates_on_readiness_for_openclaude(monkeypatch):
    """The readiness markers are identical for openclaude — verified live
    on the REAL pane of an openclaude agent (only read, nothing
    typed): ``parse_pane_state`` returns ``idle`` there. So the
    gate protects here too against a send into a still-booting TUI, instead of
    rejecting every message with 409 as for foreign CLIs."""
    gated = {"n": 0}

    async def _gate(agent):
        gated["n"] += 1

    async def _run(argv):
        return None

    async def _touch(slug):
        return None

    monkeypatch.setattr(agent_chat_input, "_wait_for_send_readiness", _gate)
    monkeypatch.setattr(agent_chat_input, "_run_docker_exec", _run)
    monkeypatch.setattr(agent_chat_input, "_touch_recycler_marker", _touch)

    await agent_chat_input.send_text(_agent(), "hallo")
    assert gated["n"] == 1

    # omp gets the gate since the merge TOO — not because
    # its TUI shows Claude markers, but because it has its own adapter
    # with its own probe; the gate reads with ITS rules. Before, the
    # opposite stood here, and that was right too: as long as omp had no probe,
    # every statement would be ``unknown`` and thus a rejection without
    # insight. Since ADR-084 omp runs headless by default (ACP,
    # without a pane); this leg tests the native path, i.e. the rollback button.
    from app import config

    monkeypatch.setattr(config.settings, "omp_driver_default", "native")
    await agent_chat_input.send_text(_agent(harness="omp"), "hallo")
    assert gated["n"] == 2

    # Kimi still has NO adapter — and therefore gets no gate.
    # This is the safeguard against a hand-maintained list: if the gate were
    # not derived from the registration, it would silently be checked here against
    # Claude rules that Kimi's TUI never meets.
    await agent_chat_input.send_text(_agent(harness="kimi"), "hallo")
    assert gated["n"] == 2
