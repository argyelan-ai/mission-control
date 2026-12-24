"""The server's list of signs nobody can see is the view's list as well: both
tests read ``docs/specs/hidden-signs.json`` (the view's is
``frontend-v2/src/lib/chatCore/__tests__/exact.test.ts``)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.services.chat_core import values

SIGNS = json.loads((Path(__file__).resolve().parents[2] / "docs" / "specs" / "hidden-signs.json").read_text(encoding="utf-8"))


def written(cp: int) -> str:
    return f"⟨U+{cp:04X}⟩"


def points() -> list[int]:
    out: set[int] = set()
    for start, end in SIGNS["written"]:
        first, last = int(start, 16), int(end, 16)
        # Every end, and one in the middle: not all 130 000 of the tag block.
        out |= {first, last, (first + last) // 2}
    return sorted(out)


@pytest.mark.parametrize("cp", points(), ids=lambda cp: f"U+{cp:04X}")
def test_every_sign_of_the_list_is_written_out(cp):
    assert values.shown(f"a{chr(cp)}b") == f"a{written(cp)}b"


@pytest.mark.parametrize("cp", [int(c, 16) for c in SIGNS["stay"]], ids=lambda cp: f"U+{cp:04X}")
def test_the_signs_beside_the_list_and_the_joiners_stay(cp):
    assert values.shown(f"a{chr(cp)}b") == f"a{chr(cp)}b"


def test_the_joiners_the_emoji_and_the_plain_text_stay():
    for ok in SIGNS["kept"]:
        assert values.shown(ok) == ok


@pytest.mark.parametrize("text, out", SIGNS["selector_cases"])
def test_a_presentation_selector_stays_only_after_what_takes_one(text, out):
    assert values.shown(text) == out


def test_a_run_of_tag_signs_is_written_out_sign_by_sign():
    run = "".join(chr(0xE0000 + ord(c)) for c in "rm -rf")
    out = values.shown(f"ok{run}")
    assert out.count("⟨U+E00") == 6 and not any(0xE0000 <= ord(c) <= 0xE007F for c in out)


@pytest.mark.parametrize("cp", [int(a, 16) for a, _ in SIGNS["selector_bases"]], ids=lambda cp: f"U+{cp:04X}")
def test_a_selector_stays_after_every_base_of_the_list(cp):
    assert values.shown(f"{chr(cp)}\ufe0f") == f"{chr(cp)}\ufe0f"


# ── A question that is open across the deploy ────────────────────────────

#: What the list was before: the same without the new signs.
_BEFORE = __import__("re").compile("[\x00-\x08\x0b-\x1f\x7f-\x9f\u061c\u200b\u200e\u200f -\u202e\u2060-\u206f\ufeff\u00ad]")


def _print_of(command: str) -> str:
    from app.services.omp_chat import _permission_asked

    raw = {"title": "$ run", "tool_kind": "execute", "input": {"command": command},
           "choices": [{"id": "a", "name": "Allow once", "kind": "allow_once"}, {"id": "r", "name": "Reject", "kind": "reject_once"}]}
    return _permission_asked(raw)["fingerprint"]


@pytest.mark.parametrize("command", ["echo a\u200cb ⚠️ 👨\u200d👩 Café", "ls\u202egnp.exe", "tab\tand\nline", "run \u00ad now"])
def test_a_question_open_across_the_deploy_keeps_its_fingerprint(monkeypatch, command):
    """Nothing in it is a sign that is written differently now: the operator's yes is not refused."""
    after = _print_of(command)
    monkeypatch.setattr(values, "_HIDDEN", _BEFORE)
    assert _print_of(command) == after


def test_a_question_with_a_sign_that_is_written_now_is_asked_again_never_answered_blind(monkeypatch):
    """What changes is a question that carries one of the new signs: its text
    is written differently, so the fingerprint the operator's view holds no
    longer fits, and the answer is refused as ``question_changed``. The card
    comes again, with the sign written out, and is answered anew."""
    command = "ls\U000e0041\U000e0042"
    after = _print_of(command)
    monkeypatch.setattr(values, "_HIDDEN", _BEFORE)
    assert _print_of(command) != after
