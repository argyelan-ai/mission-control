"""Preview from the terminal stream — the extractor (live layer, P1).

The fixtures are real ``tmux pipe-pane`` recordings of running agents
(2026-09-01); the ``.expected.txt`` next to each is the text of the same answer from
the transcript — i.e. the truth the preview is measured against.

The contract is deliberately NOT "character-identical": the terminal hard-wraps lines
and draws Markdown already rendered (a code block has no
backticks there). So what is checked: the content is fully present, and nothing of the
UI frame slips in.
"""
import re
from difflib import SequenceMatcher
from pathlib import Path

import pytest

from app.services.pane_preview import PanePreview

FIXTURES = Path(__file__).parent / "fixtures" / "pane_streams"


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", s).strip()


def _coverage(got: str, expected: str) -> float:
    """Share of the truth that is found again in the preview.

    ``autojunk=False`` ist Pflicht: SequenceMatcher ignoriert ab 200 Zeichen
    frequent characters and reported 81 % instead of 99.8 % in the feasibility probe —
    a broken measuring tool, not broken data.
    """
    got, expected = _norm(got), _norm(re.sub(r"```[a-z]*", "", expected))
    if not expected:
        return 0.0
    blocks = SequenceMatcher(None, got, expected, autojunk=False).get_matching_blocks()
    return sum(b.size for b in blocks) / len(expected)


def _feed(name: str) -> PanePreview:
    preview = PanePreview()
    preview.feed((FIXTURES / f"{name}.raw").read_bytes())
    return preview


@pytest.mark.parametrize(
    "name",
    ["claude_code_prose", "claude_code_list_and_code", "omp_prose"],
)
def test_preview_contains_the_whole_answer(name):
    expected = (FIXTURES / f"{name}.expected.txt").read_text()
    got = _feed(name).text()
    assert _coverage(got, expected) >= 0.95, f"only {_coverage(got, expected):.1%} found again"


@pytest.mark.parametrize(
    "name",
    ["claude_code_prose", "claude_code_list_and_code", "omp_prose"],
)
def test_preview_carries_no_interface_furniture(name):
    got = _feed(name).text()
    for junk in ("bypass permissions", "esc to interrupt", "for agents", "Working…", "⟦esc⟧"):
        assert junk not in got, f"frame element {junk!r} is in the preview"
    assert "─────" not in got and "╭" not in got and "╰" not in got


def test_preview_shows_the_answer_while_it_is_still_being_written():
    """Live suitability: half fed in, the start of the answer is already there.

    Not a PREFIX in the strict sense, and that is a property of the terminal:
    when wrapping, the CLI redraws its paragraph. If you freeze the stream at
    an arbitrary byte boundary — which is exactly what a poll does — a
    line can be half overwritten and show a piece of text twice. With
    the next inflow it is gone.

    So what is checked: the start of the real answer is visible early,
    the text grows, and at the end the answer is fully there. The
    damping of this brief flicker (only send once two measurements
    show the same) belongs in the send policy, not in this extractor.
    """
    raw = (FIXTURES / "claude_code_prose.raw").read_bytes()
    truth = _norm((FIXTURES / "claude_code_prose.expected.txt").read_text())
    anchor = "Schreibe genau vier Saetze ueber Gebirgsbaeche"

    live = PanePreview()
    live.feed(raw[: len(raw) // 2])
    early = _norm(live.text_after(anchor))
    live.feed(raw[len(raw) // 2 :])
    complete = _norm(live.text_after(anchor))

    assert truth[:80] in early, "the start of the answer was not yet visible halfway"
    assert len(early) < len(complete), "the text did not grow"
    assert _coverage(complete, truth) >= 0.95


def test_anchor_cuts_off_everything_from_earlier_turns():
    """``text_after`` returns ONLY the new part.

    The screen also carries older turns. Without the cut at the anchor, an
    old answer ended up as the preview under the NEW message — the worst
    display error imaginable, because it does not look like an error.

    Gebauter Strom statt Mitschnitt: die echten Aufzeichnungen beginnen jeweils
    with a fresh screen and have no older turn at all, so they could
    never prove that.
    """
    preview = PanePreview()
    preview.feed(
        "This is the answer to a much older question from yesterday.\r\n"
        "❯ How tall is Mount Rigi?\r\n"
        "● Mount Rigi is 1,798 meters high and lies near Lucerne.\r\n"
    )

    only_new = preview.text_after("How tall is Mount Rigi?")

    assert "1,798 meters" in only_new
    assert "yesterday" not in only_new, "the older turn is in the preview"


def test_anchor_without_a_match_returns_everything():
    """No match means: better to show too much than to swallow an answer."""
    preview = _feed("claude_code_prose")
    assert preview.text_after("this line was never there") == preview.text()


def test_empty_stream_yields_no_preview():
    assert PanePreview().text() == ""


# ── Bildschirmgroesse (Live-Gate 01.09.2026) ────────────────────────────────


def test_screen_takes_the_real_pane_size():
    """Seen live: the pane of the omp agent is 168x45, the emulator assumed 80 —
    every line broke at character 80 ("…deep into the la")."""
    long_line = "A fjord is a long, narrow and deep arm of the sea that reaches deep into the land and ends there."
    assert len(long_line) > 80
    preview = PanePreview(cols=168, rows=45)
    preview.feed(f"● {long_line}\r\n")
    assert f"● {long_line}" in preview.text().splitlines()
    assert len(PanePreview().text().splitlines()) == 0  # counter-check: 80 columns would wrap
    narrow = PanePreview()
    narrow.feed(f"● {long_line}\r\n")
    assert f"● {long_line}" not in narrow.text().splitlines()


def test_fresh_copy_keeps_the_size():
    """If the stream file is emptied, the emulator starts over — with
    the same size, not 80x24 again."""
    fresh = PanePreview(cols=168, rows=45).fresh()
    assert (fresh.cols, fresh.rows) == (168, 45)


def test_anchor_matches_a_wrapped_line_by_its_tail():
    """A long transcript line is wrapped across several screen lines in the
    terminal. The cut must lie BEHIND the last of them, otherwise
    the rest of the old answer trickles into the preview."""
    anchor = "Well-known examples are the Sognefjord in Norway, which at over 1,300 meters deep is one of the deepest in the world."
    preview = PanePreview(cols=40, rows=24)
    preview.feed(f"● {anchor}\r\n\r\n● A glacier is a mass of ice.\r\n")
    assert preview.text_after(anchor) == "● A glacier is a mass of ice."


def test_steering_box_of_queued_operator_text_is_furniture():
    """omp shows queued messages in a 'Steering · N' box — that is
    the operator's echo, never content (echo rule in the skill)."""
    preview = PanePreview()
    preview.feed(
        "● Answer still running.\r\n"
        "Steering · 2\r\n"
        "1. And now please in 5 sentences: what is a glacier?\r\n"
        "2. hallo nochmal\r\n"
        "1. A real list item after it stays.\r\n"
    )
    assert preview.text() == "● Answer still running.\n1. A real list item after it stays."


def test_anchor_whose_tail_wraps_across_two_screen_lines_still_cuts_after_it():
    """Live 2026-09-02: the tail of the anchor lay across a line break
    ('…as well as the' | 'Kilauea in Hawaii.') — no line contained it, the
    cut fell on the HEAD in line 1, and the preview repeated the
    finished answer from line 2."""
    anchor = "Famous examples are Etna and Vesuvius in Italy, Mount Fuji in Japan as well as the Kilauea in Hawaii."
    preview = PanePreview(cols=168, rows=24)
    # omp itself wraps at word boundaries — the lines arrive already split.
    preview.feed(
        "Famous examples are Etna and Vesuvius in Italy, Mount Fuji in Japan as well as the\r\n"
        "Kilauea in Hawaii.\r\n"
    )
    assert preview.text_after(anchor) == ""


def test_italic_grey_thinking_summary_is_not_content():
    """omp shows the thinking summary in italics+grey — not answer text.

    Live-Gate 02.09.2026: "Same format as before, German, 4 sentences." stand
    in three preview events, but never in the finished answer.
    """
    p = PanePreview(80, 10)
    p.feed(
        "\x1b[3;38;2;156;163;176mSame format as before, German, 4 sentences.\x1b[39;23m\r\n"
        "\r\n"
        "A geyser is a hot spring that ejects water.\r\n"
    )
    assert p.text() == "A geyser is a hot spring that ejects water."


def test_a_single_italic_word_inside_a_normal_line_stays():
    """Sabotage counter-check: only FULLY italic lines are thinking lines —
    an italic word in the middle of a sentence stays content."""
    p = PanePreview(80, 10)
    p.feed("This is \x1b[3mreally\x1b[23m important, he said loudly.\r\n")
    assert p.text() == "This is really important, he said loudly."


def test_a_lone_spinner_glyph_is_furniture():
    p = PanePreview(80, 10)
    p.feed("The start of the answer.\r\n\r\n ⠼\r\n")
    assert p.text() == "The start of the answer."


def test_delivery_echo_typed_by_poll_sh_is_furniture():
    """poll.sh types its German wake-up line ("📬 New messages (up to seq N, t)…",
    ending in "mc inbox") into the pane. That is machine delivery, not text of the agent —
    in the group room it would otherwise be the first line of every preview."""
    pv = PanePreview()
    pv.feed(
        b"> \xf0\x9f\x93\xac Neue Nachrichten (bis seq 42, 1756800000) \xe2\x80\x94 lies sie jetzt mit: mc inbox\r\n"  # lang-de-ok: poll.sh text
        b"I read the inbox.\r\n"
    )
    assert pv.text() == "I read the inbox."


# ── Live gate A (group room, 2026-09-02): frame of the two panes ─────────

def test_claude_code_paste_marker_in_the_composer_is_furniture():
    """poll.sh pastes the task into Claude Code's input line; that shows
    "[Pasted text #1 +13 lines]" and "paste again to expand". Both
    showed up as the preview of a Claude Code member in the group room — it is machine delivery."""
    p = PanePreview(80, 10)
    p.feed("u\r\n[Pasted text #1 +13 lines]\r\npaste again to expand\r\nI begin.\r\n")
    assert p.text() == "u\nI begin."


def test_claude_code_tool_status_line_and_lone_bullet_are_furniture():
    """„● Running 1 shell command…" is the tool status line, a lone
    "●" the placeholder of the coming answer — no content."""
    p = PanePreview(80, 10)
    p.feed("● Running 1 shell command…\r\n●\r\n● The answer begins here.\r\n")
    assert p.text() == "● The answer begins here."


def test_omp_update_banner_and_nudge_echo_are_furniture():
    """After a fresh start omp shows its update banner; the bridge types
    "@/home/agent/.msg-nudge.msg". Both showed up as the preview of an omp member."""
    p = PanePreview(80, 10)
    p.feed(
        "Update Available\r\nNew version 18.1.2 is available. Run: omp update\r\n"
        "@/home/agent/.msg-nudge.msg\r\nI read the inbox.\r\n"
    )
    assert p.text() == "I read the inbox."


def test_claude_code_tool_call_block_is_furniture():
    """A Claude Code tool call is a block: head „● Name(…", its
    wrapped argument lines, then „⎿" result lines including wrap. None
    of that is answer text (live gate B, 09-02: ~70 % of the preview was frame)."""
    p = PanePreview(80, 24)
    p.feed(
        '● Web Search("MDN server-sent events limitation maximum number of open\r\n'
        '  connections HTTP/1.1 six browser")\r\n'
        "  ⎿  Searching: MDN server-sent events limitation maximum open connections\r\n"
        "     HTTP/1.1 six browser\r\n"
        '  ⎿  Found 9 results for "MDN server-sent events limitation maximum open\r\n'
        '     connections HTTP/1.1 six browser"\r\n'
        "  ⎿  Did 1 search in 5s\r\n"
        "\r\n"
        "  Running 1 shell command…\r\n"
        "\r\n"
        "● Post is in the thread (round 1/1, exactly one post).\r\n"
        "\r\n"
        "- Position — SSE disadvantage: connection limit of 6 per browser/domain.\r\n"
    )
    assert p.text() == (
        "● Post is in the thread (round 1/1, exactly one post).\n"
        "- Position — SSE disadvantage: connection limit of 6 per browser/domain."
    )


def test_claude_code_bash_description_head_before_result_is_furniture():
    """A Bash call shows its description as a „●" line WITHOUT parentheses —
    recognizable only by „⎿" following directly below."""
    p = PanePreview(80, 24)
    p.feed(
        "● Posting single contribution to group thread\r\n"
        '  ⎿  $ mc msg --thread 0000 "My disadvantage: SSE\r\n'
        '     is hard-capped."\r\n'
        "  ⎿  Ran 1 shell command\r\n"
        "\r\n"
        "● Done, the post is in the thread.\r\n"
    )
    assert p.text() == "● Done, the post is in the thread."


def test_claude_code_tool_call_head_mid_stream_is_furniture():
    """In the middle of streaming the head still stands without „⎿" below it — frame anyway."""
    p = PanePreview(80, 24)
    p.feed(
        "● Answer before.\r\n\r\n"
        '● Web Search("server-sent events maximum number of open\r\n'
        '  connections")\r\n'
    )
    assert p.text() == "● Answer before."


def test_claude_code_start_banner_is_furniture():
    """After a restart Claude Code shows its logo banner (block-graphics lines)
    and the model hint line „▎ Using …" — that showed up as the preview of a member."""
    p = PanePreview(80, 10)
    p.feed(
        "▐▛███▛█   Claude Code v2.1.258\r\n"
        "▝▜██████▀  Opus 5 · Claude API\r\n"
        "▝▝ ▝▝    /home/agent\r\n"
        "▎ Using Opus 5 (from .claude/settings.json) · /model\r\n"
        "● Hello, I am ready.\r\n"
    )
    assert p.text() == "● Hello, I am ready."


def test_short_anchor_like_a_one_word_message_still_cuts_off_the_past():
    """Live 2026-09-03 (operator's screenshot): on 'thanks' the preview showed the
    WHOLE screen — the previous question, the old answer, the own 'thanks'.
    The anchor was shorter than the search probe, so it was never searched, and the
    fallback 'no match = everything' kicked in. A short anchor is searched as a WHOLE
    line, not as a fragment (otherwise 'ok' would hit in the middle of a word)."""
    preview = PanePreview()
    preview.feed(
        "❯ ah okay fits thanks\r\n"
        "👍\r\n"
        "❯ thanks\r\n"
        "● You are welcome.\r\n"
    )
    assert preview.text_after("thanks") == "● You are welcome."
    assert preview.text_after("👍") == "● You are welcome."


def test_short_anchor_is_not_matched_inside_a_word():
    """'ok' is inside 'Local' — that must not trigger a cut; then the
    fallback (show everything) still applies."""
    preview = PanePreview()
    preview.feed("● Local is better than Cloud.\r\n")
    assert preview.text_after("ok") == preview.text()


def test_anchor_with_markdown_emphasis_matches_the_plain_rendering():
    """The transcript carries Markdown ('- **Ready** for …'), the screen
    shows it rendered ('- Ready for …'). Live 2026-09-03: no match,
    fallback to the whole screen — after the finished answer everything
    flashed up once more."""
    preview = PanePreview()
    preview.feed(" - Last action: screenshot OCR\r\n - Ready for next dispatch\r\n")
    assert preview.text_after("- **Ready** for next dispatch") == ""
    preview.feed("New.\r\n")
    assert preview.text_after("- **Ready** for next dispatch") == "New."


def test_box_divider_lines_are_furniture():
    """omp draws a box with '├─── Output ───┤' around tool output —
    a frame, not content (visible in the preview live 2026-09-03)."""
    preview = PanePreview()
    preview.feed("├─── Output ───────┤\r\n Status: all good\r\n")
    assert preview.text() == "Status: all good"


# ── Live 2026-09-03 (omp agent): table and code block arrived broken ─────
# Task "list, table, code block": the list was in the preview, of
# the table only the heading was left ("2. Table:" and then nothing), in the
# code block every indentation was missing. Operator's finding: "the streaming respectively
# display in the omp chat is not parsed cleanly."


def test_omp_box_table_comes_back_as_a_markdown_table():
    """omp renders a Markdown table as a box of line-drawing characters. The
    lines looked like a frame to the filter and were dropped entirely."""
    p = PanePreview(80, 14)
    p.feed(
        " 2. Table:\r\n"
        " ┌──────────┬──────────┐\r\n"
        " │ Column A │ Column B │\r\n"
        " ├──────────┼──────────┤\r\n"
        " │ Entry 1  │ Data 1   │\r\n"
        " ├──────────┼──────────┤\r\n"
        " │ Entry 2  │ Data 2   │\r\n"
        " └──────────┴──────────┘\r\n"
        " Result: done.\r\n"
    )
    assert p.text() == (
        "2. Table:\n"
        "| Column A | Column B |\n"
        "| --- | --- |\n"
        "| Entry 1 | Data 1 |\n"
        "| Entry 2 | Data 2 |\n"
        "Result: done."
    )


def test_omp_composer_box_is_still_furniture_next_to_a_table():
    """The input frame of omp uses the same line-drawing characters, but has
    no columns — it stays frame."""
    p = PanePreview(80, 8)
    p.feed(
        " │ Only A │\r\n"
        "╭── π  > ⬢ MC model · ◒ high ▶───────╮\r\n"
        "│  type here                         │\r\n"
        "╰─                                  ─╯\r\n"
    )
    assert p.text() == ""


def test_code_block_keeps_its_indentation():
    """omp indents a code block as a whole; inside the block the
    relative indentation counts (Python!). It was lost by the line strip."""
    p = PanePreview(80, 10)
    p.feed(
        " 3. Python code block:\r\n"
        " ```python\r\n"
        "   def greet(name):\r\n"
        "       return f\"Hello, {name}!\"\r\n"
        "   print(greet(\"World\"))\r\n"
        " ```\r\n"
        " Result: done.\r\n"
    )
    assert p.text() == (
        "3. Python code block:\n"
        "```python\n"
        "def greet(name):\n"
        "    return f\"Hello, {name}!\"\n"
        "print(greet(\"World\"))\n"
        "```\n"
        "Result: done."
    )


def test_code_block_lines_are_not_deduplicated():
    """Two equal long lines in a code block are intentional, not a
    redraw — the duplicate detection only applies outside of fences."""
    p = PanePreview(80, 8)
    line = "        self.value = compute_the_thing(argument_one, argument_two)"
    p.feed(" ```python\r\n" + line + "\r\n" + line + "\r\n ```\r\n")
    assert p.text().count("self.value") == 2


# ── Live 2026-09-03 (omp agent): answer ends with a code block → flash-up ──
# The anchor from the transcript is the last paragraph of the answer. If the
# answer ends with a code block, that is the fence '```' — after stripping the
# markup nothing remains, and the search fell back to the whole screen:
# old errors, the own prompt, the answer again.


def test_anchor_from_skips_paragraphs_that_are_only_markdown():
    text = "3) Code:\n\n```python\ndef greet(name):\n    return name\n\nprint(greet(\"World\"))\n```"
    assert PanePreview.anchor_from(text) == 'print(greet("World"))'
    assert PanePreview.anchor_from("```\n```") == ""
    assert PanePreview.anchor_from("- **Ready** for next dispatch\n") == "- **Ready** for next dispatch"


def test_answer_ending_in_a_code_fence_leaves_no_preview_behind():
    preview = PanePreview()
    preview.feed("Error: old error\r\n")
    preview.feed("❯ New attempt, answer briefly\r\n")
    preview.feed("3. Code:\r\n```python\r\ndef greet(name):\r\n    return name\r\n\r\nprint(greet(\"World\"))\r\n```\r\n")
    answer = "3) Code:\n\n```python\ndef greet(name):\n    return name\n\nprint(greet(\"World\"))\n```"
    assert preview.text_after(PanePreview.anchor_from(answer)) == ""
    preview.feed("New.\r\n")
    assert preview.text_after(PanePreview.anchor_from(answer)) == "New."


# ── omp-Parsing-Bugs (Marks Screenshots, 04.09.2026) ──────────────────────

OMP_WELCOME_BANNER = (
    "╭─── omp v16.4.6 ────────────────────────────────────────────────────────────╮\r\n"
    "│                          │ Tips                                            │\r\n"
    "│      Welcome back!       │ # for prompt actions                            │\r\n"
    "│                          │ / for commands                                  │\r\n"
    "│       ▀██████████▀       │ ! to run bash                                   │\r\n"
    "│        ╘██    ██         │ $ to run python                                 │\r\n"
    "│         ██    ██         │ ─────────────────────────────────────────────── │\r\n"
    "│         ██    ██         │ LSP Servers                                     │\r\n"
    "│        ▄██▄  ▄██▄        │ No LSP servers                                  │\r\n"
    "│                          │                                                 │\r\n"
    "│         MC model         │                                                 │\r\n"
    "│        mc-openai         │                                                 │\r\n"
    "│                          │ ─────────────────────────────────────────────── │\r\n"
    "│                          │ Recent sessions                                 │\r\n"
    "│                          │ No recent sessions                              │\r\n"
    "╰──────────────────────────┴─────────────────────────────────────────────────╯\r\n"
    "\r\n"
    "────────────────────────────────────────────────────────────────────────────────\r\n"
    " Update Available\r\n"
    " New version 18.1.10 is available. Run: omp update\r\n"
    "────────────────────────────────────────────────────────────────────────────────\r\n"
)

DISPATCH_ECHO = (
    " @/home/agent/.omp/tasks/task-2e719c4e-dfcc-4104-a128-3d7d1bb71b6b.md\r\n"
    "\r\n"
    "└─ Read /home/agent/.omp/tasks/task-2e719c4e-dfcc-4104-a128-3d7d1bb71b6b.md (144\r\n"
    "lines)\r\n"
    "\r\n"
)


def test_omp_welcome_banner_is_furniture_not_a_table():
    """After every task restart omp draws its welcome box. It
    has two columns — and was turned by the table rework into a Markdown table
    ``| Welcome back! | # for prompt actions |`` including logo blocks. Live
    (omp agent, 2026-09-04) this "table" stood above the
    preview for the whole turn."""
    p = PanePreview(80, 40)
    p.feed(OMP_WELCOME_BANNER + " Hello, I read the task.\r\n")
    assert p.text() == "Hello, I read the task."


def test_task_dispatch_echo_cuts_off_everything_before_it():
    """The task arrives via ``@task-….md`` in the composer — the echo of this
    line is the start of the turn. Everything before it (old answer, banner) does NOT
    belong in the preview, even without an anchor from the transcript (reconnect) and
    even with an anchor that still points at the old answer."""
    p = PanePreview(80, 40)
    p.feed(
        " Answer: The text has exactly one paragraph.\r\n"
        " TASK_COMPLETE\r\n"
        + OMP_WELCOME_BANNER
        + DISPATCH_ECHO
        + " I read the Operating Card.\r\n"
    )
    assert p.text() == "I read the Operating Card."
    assert p.text_after("Answer: The text has exactly one paragraph.") == "I read the Operating Card."
    # The anchor of the old answer no longer hits (screen cleared after restart)
    # — even then the fallback must not show the whole screen.
    assert p.text_after("Something that is nowhere.") == "I read the Operating Card."


def test_dispatch_echo_without_new_output_leaves_nothing():
    p = PanePreview(80, 40)
    p.feed(OMP_WELCOME_BANNER + DISPATCH_ECHO)
    assert p.text() == ""


# ── omp status bar and working line (operator screenshot 2026-09-06) ────────


def test_omp_status_bar_and_working_line_are_furniture():
    """At the bottom of the omp pane there are two lines of furniture: the working line
    („⎋ Working…" with right-aligned state text) and the status bar
    ("π  > ◒ MC model > 📁 /workspace ▶───4%───500K─"). Both were in
    the live preview (SSE capture 2026-09-06) — the "1 %" line from
    the operator's screenshot is exactly this bar."""
    p = PanePreview(168, 10)
    p.feed(
        "Preview test 444 passed.\r\n"
        "⎋ Working…" + " " * 100 + "Unclear request – details follow\r\n"
        "π  > ◒ MC model > 📁 /workspace ▶─────4%──────────╎────────┃──────500K─\r\n"
    )
    assert p.text() == "Preview test 444 passed."
