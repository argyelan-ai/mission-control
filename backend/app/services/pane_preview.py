"""Preview from the terminal stream — the fast half of the chat view.

Why this exists (measured 2026-09-01): the CLIs write their transcript in
BLOCKS. Between question and finished answer there are seconds of complete
silence, while the text has long been running in the terminal — a
150-word paragraph appeared in the file all at once after ten seconds, but
was visible in the pane from second four. The transcript stays the truth
(roles, tools, model, usage); this module delivers what can be seen until
then.

The stream from ``tmux pipe-pane`` is raw terminal output with cursor jumps
(``\\e[2B``, ``\\e[3G``), not appendable text. So ``pyte`` re-computes a
screen, and the screen is read — not the stream.

Deliberately WITHOUT CLI-specific markers: omp does not mark answers at all,
Claude Code uses ``●``. Instead, whatever is on the screen is taken, minus the
interface chrome. That works for any CLI, including the next one.
"""
from __future__ import annotations

import re
from typing import Optional

import pyte

#: Fallback size of the re-computed screen when tmux does not say how big the
#: pane really is. The real size is REQUIRED (live gate 2026-09-01: the omp
#: agent's pane was 168x45, with 80 columns every line broke off at character
#: 80 and the rest was lost on redraw). The history catches scrolled-away
#: lines.
COLS, ROWS, HISTORY = 80, 24, 3000

#: omp shows queued messages in a box "Steering · N" with N numbered lines.
#: That is the operator's echo, never content.
_STEERING = re.compile(r"^\s*Steering\s*·\s*(\d+)\s*$")

#: Lines that belong to the interface and are never content. Deliberately a
#: pattern list and not an adapter method: the chrome of the four CLIs
#: differs in characters, not in kind.
# Claude Code draws a tool call as a block: head "● Name(…" (the arguments
# wrap onto following lines), below it "⎿" result lines, which wrap as well.
# The head of a Bash call is its description WITHOUT parentheses — recognisable
# only by "⎿" directly below it.
_TOOL_HEAD = re.compile(r"^\s*●\s*[A-Z][A-Za-z]*(?: [A-Z][A-Za-z]*)*\(")
_TOOL_RESULT = re.compile(r"^\s*⎿")
_BULLET = re.compile(r"^\s*●")
_MARKDOWN_MARKS = re.compile(r"\*\*|__|`|^\s*#{1,6}\s+", re.M)

#: omp draws a Markdown table as a box: ``│ a │ b │`` for rows, ``├──┼──┤``
#: as divider, ``┌┬┐``/``└┴┘`` as border. Rows with at least two cells are
#: content (the input frame has only one) and become Markdown pipes; the
#: border stays chrome (see ``_FURNITURE``).
_TABLE_ROW = re.compile(r"^\s*│(.*│.*)│\s*$")
_TABLE_DIVIDER = re.compile(r"^\s*├[─┼]*┼[─┼]*┤\s*$")
_FENCE = re.compile(r"^\s*```")

#: omp's welcome box after every (task) restart: two columns (logo / tips),
#: so a table for the table conversion. Live, ``| Welcome back! | # for prompt
#: actions |`` sat above the preview for a whole turn (omp agent, 2026-09-04).
#: Recognised by its title, skipped up to the bottom border.
_OMP_BANNER_TOP = re.compile(r"^\s*╭─+\s*omp v[\d.]+\s*─+╮\s*$")
_BOX_BOTTOM = re.compile(r"^\s*╰[─┴]*╯\s*$")

#: The echo of an injected job (``bridge.py:inject_file``): the turn starts
#: with this line. Whatever precedes it — old answer, banner — does not belong
#: in the preview, whether or not the transcript already knows an anchor
#: (with omp it only knows one at the end of the turn).
_DISPATCH_ECHO = re.compile(r"^\s*@\S*/\.omp/tasks/task-[0-9a-f-]+\.md\s*$")

_FURNITURE = re.compile(
    r"""
      ^\s*[─━═╭╰│╮╯┌└├┤]                    # frame and divider lines (├ = omp box)
    | ^\s*❯                                  # input line
    | ^\s*⏵⏵                                 # permission hint
    | ^\s*⎿\s*Tip:                           # displayed tips
    | (bypass\ permissions|esc\ to\ interrupt|⟦esc⟧|for\ agents)
    | ^\s*[⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏·✻✽✢✶✳✻*](\s|$)        # spinner lines (also alone)
    | ^\s*\w+…\s*$                           # "Working…", "Germinating…"
    | ^\s*\S+\ for\ \d+s                     # "Baked for 2s · done"
    | 📬\ Neue\ Nachrichten\ \(bis\ seq          # delivery echo typed by poll.sh
    | ^\s*@\S*\.msg-nudge\.msg                # delivery echo typed by the omp bridge
    | ^\s*\[Pasted\ text\ \#\d+                # Claude Code: pasted job in the composer
    | ^\s*paste\ again\ to\ expand             #   … and its hint below
    | ^\s*(●\s*)?Running\ \d+\ .*…\s*$         # Claude Code: tool status line
    | ^\s*Ran\ \d+\ shell\ command                #   … and its completion
    | ^\s*●\s*$                                # Claude Code: placeholder for the coming answer
    | ^\s*[▐▝▎]                               # Claude Code: logo banner + "▎ Using …" after restart
    | ^\s*Update\ Available\s*$                # omp: update banner after fresh start
    | ^\s*New\ version\ .*Run:\ omp\ update      #   … second line of it
    | ^\s*lines\)\s*$                          # omp: wrap remainder of "└─ Read … (144" / "lines)"
    | ^\s*⎋\s                                  # omp: work line "⎋ Working… <state>"
    | ^\s*π\s+>\s                              # omp: status bar "π  > ◒ MC model > … 4% … 500K"
    """,
    re.VERBOSE,
)


class PanePreview:
    """Holds a re-computed screen and outputs its text.

    ``feed`` may be called any number of times with partial chunks — the
    screen is stateful, so the text grows with the stream. That is exactly
    what the live view needs: with a half-fed stream a correct PREFIX comes
    out, not gibberish (shown in the feasibility test at 230 of 556
    characters).
    """

    def __init__(self, cols: int = COLS, rows: int = ROWS) -> None:
        self.cols, self.rows = cols, rows
        self._screen = pyte.HistoryScreen(cols, rows, history=HISTORY, ratio=0.5)
        self._stream = pyte.Stream(self._screen)

    def fresh(self) -> "PanePreview":
        """An empty screen of the same size — for the restart when the stream
        file was truncated."""
        return PanePreview(self.cols, self.rows)

    def feed(self, chunk: bytes | str) -> None:
        if not chunk:
            return
        if isinstance(chunk, bytes):
            # A chunk can end in the middle of a UTF-8 sequence — replace
            # instead of raising, the next inflow brings the rest anyway.
            chunk = chunk.decode("utf-8", errors="replace")
        self._stream.feed(chunk)

    def _lines(self) -> list[str]:
        rows = list(self._screen.history.top)
        rows += [self._screen.buffer[y] for y in range(self.rows)]
        return [self._row_text(row) for row in rows]

    def _row_text(self, row) -> str:
        """A screen row as text — or empty if it consists ONLY of italic
        characters.

        omp draws the summary of its thinking in italic grey, the answer text
        upright. The thinking line is not content (live gate 2026-09-02: it
        appeared in the preview, never in the answer). A single italic word
        in an otherwise upright line stays.
        """
        chars = [row[x] if x in row else None for x in range(self.cols)]
        text = "".join(c.data if c is not None else " " for c in chars).rstrip()
        inked = [c for c in chars if c is not None and c.data.strip()]
        if inked and all(c.italics for c in inked):
            return ""
        return text

    def text(self) -> str:
        """The visible content without the interface chrome — and without
        anything before the last job echo (see ``_dispatch_floor``)."""
        lines = self._lines()
        cut = self._dispatch_floor(lines, -1)
        return "\n".join(self._filter(lines[cut + 1 :])).strip()

    @staticmethod
    def _dispatch_floor(lines: list[str], cut: int) -> int:
        """The cut is never BEFORE the last job echo. Without this floor the
        preview carried the old answer and the welcome box after a task
        restart — the anchor from the transcript still pointed at the
        previous turn, or there was none at all (reconnect)."""
        for i in range(len(lines) - 1, cut, -1):
            if _DISPATCH_ECHO.match(lines[i]):
                return i
        return cut

    @staticmethod
    def anchor_from(text: str) -> str:
        """The marker from a transcript message: its last paragraph that still
        has content after stripping the markup.

        If the answer ends with a code block, the last paragraph is the fence
        '```' — nothing remains of it, and ``text_after`` would fall back to
        the whole screen (live 2026-09-03, omp agent: after the finished
        answer old errors, the prompt and the answer flashed up again).
        """
        for paragraph in reversed((text or "").splitlines()):
            if _MARKDOWN_MARKS.sub("", paragraph).strip():
                return paragraph.strip()
        return ""

    def text_after(self, anchor: str) -> str:
        """Only what stands AFTER ``anchor`` on the screen.

        The screen also carries older turns. The live view wants only what is
        new: the caller passes in the last line it knows from the transcript
        (or the echo of the message just sent) and gets back what has been
        added since.

        The search covers ALL lines, including the chrome: the echo of a sent
        message sits in the input line, which would otherwise drop out before
        the search. Only content is returned.

        A long line is wrapped over several screen lines in the terminal; the
        cut belongs BEHIND the last of them. So the search uses the head AND
        tail of the anchor, and the last hit is taken — otherwise the rest of
        the old answer would leak into the preview.

        Without a hit the whole content is returned — better to show too much
        than to swallow an answer; the truth cleans up anyway.
        """
        # The transcript carries Markdown ('- **Ready** for …'), the screen
        # shows it rendered ('- Ready for …'). So the markup is dropped before
        # the search (live 2026-09-03: otherwise no hit, fallback to the whole
        # screen after the finished answer).
        needle = re.sub(r"\s+", " ", _MARKDOWN_MARKS.sub("", anchor)).strip()
        lines = self._lines()
        if not needle:
            return self.text()
        # The search runs on the JOINED text, not line by line: the CLI wraps
        # at word boundaries, so the head or tail of the anchor often spans
        # two screen lines (live 2026-09-02: '…as well as the' | 'Kilauea in
        # Hawaii.'). Each line knows its start offset in the whole; the hit
        # position is mapped back to the line through that.
        flat_lines = [re.sub(r"\s+", " ", line).strip() for line in lines]
        joined, starts = "", []
        for flat in flat_lines:
            starts.append(len(joined))
            joined += flat + " "
        head, tail = needle[:24], needle[-24:]
        end = -1
        for probe in (needle, tail, head):
            if len(probe) <= 8:
                continue
            pos = joined.rfind(probe)
            if pos >= 0:
                end = pos + len(probe) - 1
                break
        if end < 0:
            # Short anchor (one word, one emoji — the operator's 'thanks',
            # 2026-09-03): as a fragment it would hit in the middle of a word,
            # as a WHOLE line it is unambiguous. The last line that reads
            # exactly like this is taken.
            hits = [
                i for i, flat in enumerate(flat_lines)
                if flat.lstrip("❯>● ") == needle
            ]
            if not hits:
                return self.text()
            return self._after(lines, hits[-1])
        cut = max(i for i, start in enumerate(starts) if start <= end)
        return self._after(lines, cut)

    def _after(self, lines: list[str], cut: int) -> str:
        cut = self._dispatch_floor(lines, cut)
        rest = lines[cut + 1 :]
        # If the marker is the last code line of an answer, the closing fence
        # '```' follows directly — it still belongs to the marker, otherwise
        # it would open a new block and swallow what comes after.
        while rest and not rest[0].strip():
            rest.pop(0)
        if rest and rest[0].strip() == "```":
            rest.pop(0)
        return "\n".join(self._filter(rest)).strip()

    def _content_lines(self) -> list[str]:
        return self._filter(self._lines())

    @staticmethod
    def _filter(lines: list[str]) -> list[str]:
        """Drop chrome — and drop repeated lines.

        When wrapping, a CLI redraws its paragraph: the old version sits in the
        history, the new one on screen, and together they give a text that
        shows passages twice. For a preview that is the worst error — it should
        not look like an error. A line that already stands (apart from
        whitespace) is therefore shown only once.

        The 30-character limit protects short, genuinely repeated lines
        (``}``, ``---``, a list item ``2.``) from wrongly disappearing.
        """
        out: list[str] = []
        seen: set[str] = set()
        skip = 0            # remaining lines of the steering box
        in_tool = False     # inside a tool block (until blank line / new "●")
        code: Optional[list[str]] = None   # lines of an open ``` block
        table_divided = False              # header divider of the current table already emitted

        def flush_code() -> None:
            # A code block is indented as a whole; only the indentation
            # RELATIVE to each other is content (Python!). Drop the common
            # prefix. A still-open fence drags the empty screen lines below it
            # along — they are not code.
            while code and not code[-1].strip():
                code.pop()
            if code:
                indent = min(len(l) - len(l.lstrip()) for l in code if l.strip())
                out.extend(l[indent:] for l in code)

        in_banner = False   # inside omp's welcome box

        for i, raw in enumerate(lines):
            line = raw.strip()
            if in_banner:
                in_banner = not _BOX_BOTTOM.match(raw)
                continue
            if _OMP_BANNER_TOP.match(raw):
                in_banner = True
                continue
            if _FENCE.match(raw) and not in_tool:
                if code is None:
                    code = []
                else:
                    flush_code()
                    code = None
                out.append(line)
                continue
            if code is not None:
                code.append(raw.rstrip())
                continue
            if not line:
                in_tool = False
            elif _BULLET.match(raw):
                nxt = next((l for l in lines[i + 1:] if l.strip()), "")
                in_tool = bool(_TOOL_HEAD.match(raw) or _TOOL_RESULT.match(nxt))
            elif _TOOL_RESULT.match(raw):
                in_tool = True
            if in_tool:
                continue
            if skip and re.match(r"^\d+\.\s", line):
                skip -= 1
                continue
            steering = _STEERING.match(line)
            if steering:
                skip = int(steering.group(1))
                continue
            if _TABLE_DIVIDER.match(line):
                # omp separates EVERY row; Markdown only knows the header divider.
                if not table_divided:
                    cells = line.count("┼") + 1
                    out.append("| " + " | ".join(["---"] * cells) + " |")
                    table_divided = True
                continue
            table = _TABLE_ROW.match(line)
            if table:
                cells = [c.strip() for c in table.group(1).split("│")]
                out.append("| " + " | ".join(cells) + " |")
                continue
            table_divided = False
            if not line or _FURNITURE.search(raw):
                continue
            key = re.sub(r"\s+", " ", line)
            if len(key) >= 30:
                if key in seen:
                    continue
                seen.add(key)
            out.append(line)
        flush_code()    # block still open (answer in the middle of a code block)
        return out
