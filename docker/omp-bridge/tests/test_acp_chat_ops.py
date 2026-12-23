"""Lists that MC and the chat daemon must have alike.

The ops of the chat daemon stand in three lists: what it answers, what its
control script lets through, and what the host bridge has. A list that forgets
one makes the op unknown on that way only, and nobody sees it."""
from __future__ import annotations

import ast
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parent), str(HERE.parents[2] / "scripts")]

import acp_chat  # noqa: E402
import acp_chat_ctl  # noqa: E402
import acp_chat_pool  # noqa: E402
import hermes_acp_chat  # noqa: E402


def _compared_with_op(module, *functions: str) -> set[str]:
    """Every word these functions compare ``op`` with, or ``request.get("op")``."""
    found: set[str] = set()
    for node in ast.walk(ast.parse(Path(module.__file__).read_text())):
        if not isinstance(node, ast.FunctionDef) or node.name not in functions:
            continue
        for test in (n for n in ast.walk(node) if isinstance(n, ast.Compare)):
            if ast.unparse(test.left) not in ("op", "request.get('op')"):
                continue
            for word in test.comparators:
                if isinstance(word, ast.Constant):
                    found.add(word.value)
                elif isinstance(word, (ast.Tuple, ast.List)):
                    found |= {e.value for e in word.elts}
                else:
                    found |= set(getattr(module, ast.unparse(word)))
    return found


def test_the_list_of_the_daemon_is_what_it_answers():
    assert _compared_with_op(acp_chat, "dispatch") == set(acp_chat.OPS)


def test_the_control_script_lets_every_op_through():
    assert set(acp_chat_ctl.OPS) == {*acp_chat.OPS, "chats"}
    assert _compared_with_op(acp_chat_pool, "dispatch") >= {"chats"}


def test_the_host_bridge_has_every_op_or_says_why_not():
    has, without = set(hermes_acp_chat.ChatDaemon.OPS), hermes_acp_chat.ChatDaemon.WITHOUT
    assert has | without.keys() == set(acp_chat_ctl.OPS) and not has & without.keys()
    assert all(why.strip() for why in without.values())
    assert _compared_with_op(hermes_acp_chat, "request") == has


def test_mc_and_the_daemon_know_the_same_writers():
    """The daemon runs in an image of its own, so it cannot import MC's list."""
    tree = ast.parse((HERE.parents[2] / "backend/app/services/chat_core/values.py").read_text())
    (mine,) = [n.value for n in tree.body if isinstance(n, ast.Assign) and ast.unparse(n.targets[0]) == "OWN_ORIGINS"]
    assert ast.literal_eval(mine) == acp_chat._MC_ORIGINS
