"""Jarvis is instructed in English but must answer the operator in German.

The prompts are English (repository language), so the "answer in German"
rule is the only thing that keeps Jarvis speaking German. These tests pin it
in every prompt that reaches a model that talks to the operator.
"""

from jarvis_core import persona
from jarvis_core.channels import TELEGRAM, VOICE


def _norm(text: str) -> str:
    return " ".join(text.lower().split())


def _has_german_rule(text: str) -> bool:
    low = _norm(text)
    return ("answer in german" in low or "speak german" in low) and "swiss standard german" in low


def _has_mirror_rule(text: str) -> bool:
    low = _norm(text)
    return "english" in low and ("english answer" in low or "answer in english" in low or "switch to english" in low)


def test_persona_core_has_german_answer_rule():
    assert "LANGUAGE" in persona.PERSONA_CORE
    assert _has_german_rule(persona.PERSONA_CORE)
    assert 'informal "du"' in persona.PERSONA_CORE
    assert _has_mirror_rule(persona.PERSONA_CORE)


def test_language_rule_comes_first():
    """Prominent: the language rule sits before the team roster and tool rules."""
    core = persona.PERSONA_CORE
    assert core.index("LANGUAGE") < core.index("THE TEAM") < core.index("RULES")


def test_every_channel_prompt_carries_german_rule():
    for ch in (VOICE, TELEGRAM):
        assert _has_german_rule(persona.build_instructions(ch, frontier_enabled=False))


def test_live_voice_block_has_german_answer_rule():
    text = persona.build_live_voice_instructions()
    assert _has_german_rule(text)
    assert _has_mirror_rule(text)


def test_live_delegation_block_has_german_answer_rule():
    """The responses backend writes the text that gets spoken — it needs the
    rule too, not only the voice layer."""
    text = persona.build_live_delegation_instructions(frontier_enabled=False)
    assert _has_german_rule(text)
    assert _has_mirror_rule(text)


def test_exact_task_echo_stays_german():
    """The confirmation echo is the one exact phrase the operator hears."""
    assert '"Erfasst: <Titel> für' in persona.PERSONA_CORE  # lang-de-ok: spoken phrase under test
