"""List the subagent runs of a session.

Claude Code has created a file of its own per subagent since ~2.1.2xx:

    <project>/<session>/subagents/agent-<name>-<hash>.jsonl
                                 agent-<name>-<hash>.meta.json

The MAIN transcript no longer contains any of it — measured live on 2026-08-22:
3444 lines, of which ``isSidechain: true``: 0. The spawn appears there only as
the tool call ``Agent``. Whoever wants to show the history of a subagent has to
read these files; it cannot be reconstructed from the main stream.
"""

import json

import pytest

from app.services import transcript_chat as tc

_HEAD = tc._SUBAGENT_HEAD_LINES


def _make_session(tmp_path, name="sess1"):
    """Creates <tmp>/sess1.jsonl and returns (path, subagents folder)."""
    session = tmp_path / f"{name}.jsonl"
    session.write_text('{"type":"user"}\n', encoding="utf-8")
    subdir = tmp_path / name / "subagents"
    subdir.mkdir(parents=True)
    return session, subdir


def _write_run(subdir, run_id, meta=None, started="2026-08-22T10:00:00.000Z"):
    (subdir / f"agent-{run_id}.jsonl").write_text(
        json.dumps({"agentId": run_id, "timestamp": started, "type": "user"}) + "\n",
        encoding="utf-8",
    )
    if meta is not None:
        (subdir / f"agent-{run_id}.meta.json").write_text(
            json.dumps(meta), encoding="utf-8"
        )


def test_no_subagents_dir_is_simply_empty(tmp_path):
    """13.7 % of the sessions with an Agent call have no folder (measured).
    That is no error and must not log anything."""
    session = tmp_path / "s.jsonl"
    session.write_text("{}\n", encoding="utf-8")

    assert tc.subagent_runs(session) == []


def test_lists_a_run_with_its_profile(tmp_path):
    session, subdir = _make_session(tmp_path)
    _write_run(
        subdir,
        "afinal-review-dc72e94a",
        {
            "agentType": "final-review",
            "name": "final-review",
            "description": "Final review of the whole branch",
            "model": "claude-opus-5",
            "color": "green",
            "teamName": "session-964aa71d",
        },
    )

    runs = tc.subagent_runs(session)

    assert len(runs) == 1
    assert runs[0]["runId"] == "afinal-review-dc72e94a"
    assert runs[0]["name"] == "final-review"
    assert runs[0]["agentType"] == "final-review"
    assert runs[0]["description"] == "Final review of the whole branch"
    assert runs[0]["model"] == "claude-opus-5"
    assert runs[0]["color"] == "green"
    assert runs[0]["teamName"] == "session-964aa71d"


def test_a_run_without_a_profile_is_still_listed(tmp_path):
    """Only ``agentType`` is present in 100 % of the profiles, ``name`` in
    50 %, ``model`` in 57 % (measured over 754 profiles). A run without a
    profile does not disappear anyway — it has a history that can be
    shown. Missing fields are ``None``, not made up."""
    session, subdir = _make_session(tmp_path)
    _write_run(subdir, "a46a1b292e22b4f7c", meta=None)

    runs = tc.subagent_runs(session)

    assert len(runs) == 1
    assert runs[0]["runId"] == "a46a1b292e22b4f7c"
    assert runs[0]["name"] is None
    assert runs[0]["agentType"] is None


def test_a_broken_profile_does_not_lose_the_run(tmp_path):
    session, subdir = _make_session(tmp_path)
    _write_run(subdir, "akaputt", {"agentType": "x"})
    (subdir / "agent-akaputt.meta.json").write_text("{not json", encoding="utf-8")

    runs = tc.subagent_runs(session)

    assert [r["runId"] for r in runs] == ["akaputt"]
    assert runs[0]["name"] is None


def test_internal_helpers_and_the_journal_are_not_subagents(tmp_path):
    """``journal.jsonl`` is the log of a workflow, ``aside_question``
    and ``acompact`` are CLI-internal helper agents. None of them is a
    delegated job an operator wants to see."""
    session, subdir = _make_session(tmp_path)
    _write_run(subdir, "aechter-lauf", {"agentType": "worker"})
    _write_run(subdir, "aside_question-abc", {"agentType": "aside_question"})
    _write_run(subdir, "acompact-def", {"agentType": "compact"})
    (subdir / "journal.jsonl").write_text("{}\n", encoding="utf-8")

    assert [r["runId"] for r in tc.subagent_runs(session)] == ["aechter-lauf"]


def test_runs_come_back_in_start_order(tmp_path):
    """The order is the start order, not the alphabetical one —
    otherwise the UI would show a sequence that never existed."""
    session, subdir = _make_session(tmp_path)
    _write_run(subdir, "azzz-frueh", {"agentType": "a"}, started="2026-08-22T10:00:00.000Z")
    _write_run(subdir, "aaaa-spaet", {"agentType": "b"}, started="2026-08-22T11:00:00.000Z")

    assert [r["runId"] for r in tc.subagent_runs(session)] == ["azzz-frueh", "aaaa-spaet"]


def test_the_workflows_subtree_stays_out(tmp_path):
    """396 of 1245 subagent files lie under ``subagents/workflows/``.
    Their profiles carry practically nothing besides ``agentType`` and they
    belong to a topic of their own. Read flat, do not descend."""
    session, subdir = _make_session(tmp_path)
    _write_run(subdir, "aoben", {"agentType": "a"})
    nested = subdir / "workflows"
    nested.mkdir()
    _write_run(nested, "aunten", {"agentType": "b"})

    assert [r["runId"] for r in tc.subagent_runs(session)] == ["aoben"]


def test_an_unreadable_directory_is_empty_not_an_error(tmp_path):
    """Same house rule as with the neighbours: never raise. An error while
    listing must not drag the whole history down."""
    session, subdir = _make_session(tmp_path)
    _write_run(subdir, "aegal", {"agentType": "a"})
    subdir.chmod(0o000)
    try:
        assert tc.subagent_runs(session) == []
    finally:
        subdir.chmod(0o755)


def test_only_the_head_of_a_run_is_read(tmp_path):
    """One measured subagent file was 13.8 MB big. The start time
    is in the first line — the rest is not touched.

    This is checked with a file whose timestamp lies ON PURPOSE outside
    the head: whoever reads the whole file finds it and fails here.
    The first version of this test put the timestamp in line 1 —
    so it was green even without a read limit and checked nothing (sabotage probe
    2026-08-22).
    """
    session, subdir = _make_session(tmp_path)
    path = subdir / "agent-atief.jsonl"
    kopflos = [json.dumps({"type": "filler"}) for _ in range(_HEAD + 20)]
    kopflos.append(json.dumps({"timestamp": "2026-08-22T09:00:00.000Z"}))
    path.write_text("\n".join(kopflos) + "\n", encoding="utf-8")
    (subdir / "agent-atief.meta.json").write_text('{"agentType":"a"}', encoding="utf-8")

    runs = tc.subagent_runs(session)

    assert len(runs) == 1
    assert runs[0]["startedAt"] is None, "the whole file was read"


def test_the_start_time_comes_from_the_head(tmp_path):
    """Counter-check to the test above: if the timestamp lies IN the head, it is
    found too. Without this half the read limit could be set to 0 and
    the test above would stay green."""
    session, subdir = _make_session(tmp_path)
    _write_run(subdir, "aoben", {"agentType": "a"}, started="2026-08-22T09:00:00.000Z")

    assert tc.subagent_runs(session)[0]["startedAt"] == "2026-08-22T09:00:00.000Z"
