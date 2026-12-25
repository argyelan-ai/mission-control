"""What is said aloud of an answer: the text clean-up before the voice.

An answer is Markdown. The voice must hear the words, not the markup: code
and tables are announced, links are read by their words, emoji and signs are
dropped, abbreviations are spelled out. These rules are code, not a prompt.
"""
from __future__ import annotations

import time

import pytest

from app.services.speech.clean import clean_for_speech as say


def test_plain_words_stay():
    assert say("Alle 23 Tests laufen durch.") == "Alle 23 Tests laufen durch."  # lang-de-ok


def test_a_code_block_is_announced_not_read():
    out = say("Run this:\n\n```bash\nnpm run build\nnpm test\n```\n\nThen look.", "en")
    assert "npm" not in out and "bash" not in out
    assert "code block" in out and "2 lines" in out
    assert out.startswith("Run this") and out.endswith("Then look.")


def test_a_code_block_in_german():
    out = say("Starte:\n```\na\nb\nc\n```", "de")  # lang-de-ok
    assert "Codeblock" in out and "3 Zeilen" in out  # lang-de-ok


def test_an_unclosed_code_block_is_still_not_read():
    out = say("Look:\n```python\nprint('secret')\nmore", "en")
    assert "secret" not in out and "code block" in out


def test_a_table_is_announced_with_its_rows():
    table = "| a | b |\n|---|---|\n| 1 | 2 |\n| 3 | 4 |\n"
    out = say("Result:\n\n" + table + "\nDone.", "en")
    assert "|" not in out and "---" not in out and "1" not in out.replace("Result", "")
    assert "table with 2 rows" in out
    assert out.endswith("Done.")


def test_links_are_read_by_their_words_and_bare_addresses_are_a_link():
    out = say("See [the docs](https://example.com/a/b) or https://example.com/x?y=1 now.", "en")
    assert "the docs" in out and "http" not in out and "example.com" not in out
    assert "a link" in out


def test_an_image_is_read_by_its_description():
    assert say("![A red car](https://x.test/c.png)", "en") == "A red car."
    assert "image" in say("![](https://x.test/c.png)", "en")


def test_a_path_is_its_file_name_and_a_hash_is_a_hash():
    out = say("I changed `backend/app/routers/chat.py` in `9fceb02d0ae5` today.", "en")
    assert "chat.py" in out and "backend" not in out
    assert "9fceb02" not in out and "a hash" in out


def test_inline_code_is_kept_as_words():
    assert say("Use `npm run build` now.", "en") == "Use npm run build now."


def test_markdown_signs_go_and_lines_end_like_sentences():
    out = say("## Result\n\n- **first** item\n- second *item*\n1. third\n> quoted", "en")
    for sign in "#*>`_":
        assert sign not in out
    assert out.split("\n") == ["Result.", "", "first item.", "second item.", "third.", "quoted."]


def test_emoji_are_dropped():
    out = say("Done ✅ and \U0001F680 shipped ✨", "en")
    assert out == "Done and shipped."


def test_html_tags_go_their_text_stays():
    assert say("a <b>bold</b> <br/> word", "en") == "a bold word."


@pytest.mark.parametrize(
    "text,spoken",
    [
        ("Das geht z. B. so.", "zum Beispiel"),  # lang-de-ok
        ("Das geht z.B. so.", "zum Beispiel"),  # lang-de-ok
        ("Also d. h. nein.", "das heisst"),  # lang-de-ok
        ("Tests usw. laufen.", "und so weiter"),  # lang-de-ok
        ("Das bzw. jenes.", "beziehungsweise"),  # lang-de-ok
    ],
)
def test_german_abbreviations_are_spelled_out(text, spoken):
    assert spoken in say(text, "de")


def test_english_abbreviations_are_spelled_out():
    assert "for example" in say("Pick one, e.g. this.", "en")
    assert "that is" in say("One, i.e. this.", "en")


def test_english_words_get_their_spelling_for_the_german_voice():
    out = say("Der Branch und der Healthcheck laufen.", "de")  # lang-de-ok
    assert "Branch" not in out and "Healthcheck" not in out


def test_the_spelling_list_is_for_german_only():
    assert say("The branch is clean.", "en") == "The branch is clean."


def test_snake_case_is_read_as_words():
    assert "my var" in say("`my_var` is set", "en")


def test_nothing_left_to_say_is_empty():
    assert say("```\n```") != ""  # an empty code block is still announced
    assert say("✅ \U0001F680") == ""
    assert say("   \n\n ") == ""
    assert say("---") == ""


@pytest.mark.parametrize("unit", ["*a ", "_a "])
def test_an_emphasis_line_of_60000_characters_is_cleaned_in_under_a_second(unit):
    text = unit * (60_000 // len(unit))
    assert len(text) == 60_000
    started = time.monotonic()
    say(text, "en")
    assert time.monotonic() - started < 1.0


# Marks without their end, as long as the route accepts. Each of these took
# time quadratic in the length; `re` holds the GIL, so the whole API stood still.
@pytest.mark.parametrize(
    "text",
    ["[" * 20_000, "![" * 10_000, "|\n" * 10_000, "a" * 10_000 + "`" * 10_000, "." * 20_000, "|a|\n|--" + " " * 20_000 + "x", "<http://" * 7_500],
    ids=["brackets", "images", "pipe lines", "backticks", "dots", "rule line", "addresses"],
)
def test_a_hostile_text_takes_no_long_time(text):
    started = time.process_time()
    say(text, "en")
    assert time.process_time() - started < 0.6


def test_code_and_links_and_paths_read_as_before():
    out = say("See `npm run x`, ``a ` b``, [the docs](http://x.y/z), [ref][1] and /tmp/some/file.txt or ./a/b.md.", "en")
    assert "npm run x" in out and "the docs" in out and "ref" in out
    assert "file.txt" in out and "/tmp" not in out and "b.md" in out and "http" not in out


def test_lines_with_pipes_before_a_table_stay_and_the_table_is_announced():
    out = say("| just a line |\n\n| a | b |\n| :-- | --: |\n| 1 | 2 |", "en")
    assert "just a line" in out and "a table with 1 row" in out


@pytest.mark.parametrize(
    ("text", "spoken"),
    [
        ("Open /tmp/some/file.txt.", "Open file.txt."),
        ("Open ~/.config/tool-a/skills/my-skill/README.md now.", "Open README.md now."),
        ("Call GET /api/v1/things-here/access.", "Call GET access."),
        ("Read this and/or that...", "Read this and/or that..."),
        ("A stray ` mark is silent.", "A stray mark is silent."),
    ],
)
def test_a_path_is_its_last_name_and_a_stray_mark_is_silent(text, spoken):
    assert say(text, "en") == spoken
