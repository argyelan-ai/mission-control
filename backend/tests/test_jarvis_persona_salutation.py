"""The persona must not address the operator generically as "Operator".

In MC the operator has a name — calling them "Operator" was bug #1 of wave A+B.
The name comes from the DB (users.preferred_name) and is put into the prompt
at session start; if the lookup fails, the neutral form of address stays.
"""

from jarvis_core import persona
from jarvis_core.channels import VOICE


def test_named_operator_appears_in_prompt():
    text = persona.build_instructions(VOICE, operator_name="TestOperator", frontier_enabled=False)
    assert "TestOperator" in text


def test_named_operator_replaces_generic_term():
    """With a name the generic phrase no longer appears as a form of address."""
    text = persona.build_instructions(VOICE, operator_name="TestOperator", frontier_enabled=False)
    assert persona.DEFAULT_OPERATOR not in text.lower()


def test_fallback_without_name_still_builds():
    """Without a name the persona must still build completely (backend gone)."""
    text = persona.build_instructions(VOICE, operator_name=None, frontier_enabled=False)
    assert "Jarvis" in text
    assert len(text) > 500


def test_placeholder_never_leaks():
    """The template placeholder must not end up in the prompt in any variant."""
    for name in ("TestOperator", None, ""):
        text = persona.build_instructions(VOICE, operator_name=name, frontier_enabled=False)
        assert "{operator}" not in text
        assert "{OPERATOR}" not in text


# ── Grammar gate ──────────────────────────────────────────────────────
# A proper name stands without an article, the generic fallback carries one
# ("the operator"). So every sentence with {operator} must work with both: the
# placeholder never starts a sentence (the fallback would be lowercase there)
# and never sits in an all-caps heading.


def _render_both():
    return {
        "TestOperator": persona.build_instructions(VOICE, operator_name="TestOperator", frontier_enabled=False),
        "fallback": persona.build_instructions(VOICE, operator_name=None, frontier_enabled=False),
    }


def test_no_sentence_starts_with_lowercase_fallback():
    """'... sounds technical. the operator wants ...' — lowercase sentence start."""
    text = _render_both()["fallback"]
    for sep in (". ", "! ", "? ", "\n", "- ", "→ "):
        assert f"{sep}{persona.DEFAULT_OPERATOR}" not in text, (
            f"Sentence start after {sep!r} with the fallback — the placeholder must "
            "not start a sentence, otherwise it is lowercase without a name"
        )


def test_no_fallback_in_all_caps_heading():
    text = _render_both()["fallback"]
    assert persona.DEFAULT_OPERATOR.upper() not in text


def test_operator_is_never_he():
    """Operator wording is gender-neutral (they/them) in both variants."""
    import re

    for label, text in _render_both().items():
        text = text.replace('never "he"', "")  # the rule itself names the word
        assert not re.search(r"\b(he|him|his)\b", text, re.IGNORECASE), label


def test_both_variants_have_equal_placeholder_count():
    """Both variants must come from the same template.

    Counts with a collision-free sentinel instead of the name — the latter
    is contained as a substring in "Marktanalyse" (researcher role in the team roster)
    and yields one count too many.
    """
    sentinel = "Qwxyz"
    a = persona.build_instructions(
        VOICE, operator_name=sentinel, frontier_enabled=False
    ).count(sentinel)
    b = _render_both()["fallback"].count(persona.DEFAULT_OPERATOR)
    assert a > 0, "placeholder is not replaced at all"
    assert a == b, f"Sentinel {a}x, Fallback {b}x — Templates driften auseinander"
