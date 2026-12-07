"""The persona must not address the operator generically as "Operator".

In MC the operator has a name — calling them "Operator" was bug #1 of wave A+B.
The name comes from the DB (users.preferred_name) and is put into the prompt
at session start; if the lookup fails, the neutral form of address stays.
"""

from jarvis_core import persona
from jarvis_core.channels import VOICE


def test_named_operator_appears_in_prompt():
    text = persona.build_instructions(VOICE, operator_name="Mark", frontier_enabled=False)
    assert "Mark" in text


def test_named_operator_replaces_generic_term():
    """With a name the generic word no longer appears as a form of address."""
    text = persona.build_instructions(VOICE, operator_name="Mark", frontier_enabled=False)
    assert "des Operators" not in text
    assert "der Operator" not in text


def test_fallback_without_name_still_builds():
    """Without a name the persona must still build completely (backend gone)."""
    text = persona.build_instructions(VOICE, operator_name=None, frontier_enabled=False)
    assert "Jarvis" in text
    assert len(text) > 500


def test_placeholder_never_leaks():
    """The template placeholder must not end up in the prompt in any variant."""
    for name in ("Mark", None, ""):
        text = persona.build_instructions(VOICE, operator_name=name, frontier_enabled=False)
        assert "{operator}" not in text
        assert "{OPERATOR}" not in text


# ── Grammatik-Gate ────────────────────────────────────────────────────
# In German a proper name stands without an article, a generic noun needs
# one. That is why NO generic fallback fits every sentence position — every
# sentence with {operator} must be built so that both the name AND "dem Operator"
# work. In the first rework exactly three errors slipped through here that the
# presence test above does not see.

_BAD_PATTERNS = [
    ("an dem Operator", "'an' requires accusative ('an den ...') — rebuild the sentence"),  # lang-de-ok: German grammar data
    ("fuer dem Operator", "'fuer' requires accusative"),  # lang-de-ok: German grammar data
    ("ueber dem Operator", "'ueber' requires accusative here"),  # lang-de-ok: German grammar data
    ("VON dem Operator", "mixed case in an all-caps heading"),  # lang-de-ok: German grammar data
    ("DES OPERATORS", "all-caps heading with genitive — unreadable with a name"),  # lang-de-ok: German grammar data
]


def _render_both():
    return {
        "Mark": persona.build_instructions(VOICE, operator_name="Mark", frontier_enabled=False),
        "fallback": persona.build_instructions(VOICE, operator_name=None, frontier_enabled=False),
    }


def test_no_broken_case_in_either_variant():
    for label, text in _render_both().items():
        for bad, why in _BAD_PATTERNS:
            assert bad not in text, f"[{label}] '{bad}' — {why}"


def test_no_sentence_starts_with_lowercase_fallback():
    """'... technisch. dem Operator geht es um ...' — sentence start in lowercase."""  # lang-de-ok: German example text
    text = _render_both()["fallback"]
    for sep in (". ", "! ", "? "):
        assert f"{sep}dem Operator" not in text, (
            f"Sentence start '{sep.strip()} dem Operator' — placeholder must not "
            "stand at the sentence start, otherwise it is lowercase in the fallback"
        )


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
