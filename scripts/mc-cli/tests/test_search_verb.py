"""Tests for `mc search <words> [--lang de|en] [--n 8] [--json]`.

One GET to MC's web-search proxy (/api/v1/search -> SEARCH_URL), printed as
a numbered list: title, url, snippet. The agent needs no route to the
search engine itself.
"""
import json
import os
import sys
from unittest.mock import MagicMock

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))

from mc_cli import commands  # noqa: E402
from mc_cli.__main__ import build_parser  # noqa: E402
from mc_cli.errors import UsageError  # noqa: E402

PAYLOAD = {
    "query": "DGX Spark",
    "count": 2,
    "results": [
        {"title": "DGX Spark", "url": "https://example.com/a", "snippet": "A small box."},
        {"title": "Review", "url": "https://example.org/b", "snippet": ""},
    ],
}


def _client(payload=PAYLOAD):
    client = MagicMock()
    client.calls = []

    def request(method, path, body=None, query=None, **kw):
        client.calls.append((method, path, query))
        return payload

    client.request.side_effect = request
    return client


def _args(argv):
    return build_parser().parse_args(argv)


def test_search_calls_the_proxy_once_with_query_and_defaults():
    client = _client()
    rc = commands._cmd_search(_args(["search", "DGX", "Spark"]), client, MagicMock())
    assert rc == 0
    assert client.calls == [("GET", "/api/v1/search", {"q": "DGX Spark", "n": 8})]


def test_search_passes_lang_and_n():
    client = _client()
    commands._cmd_search(_args(["search", "x", "--lang", "de", "--n", "3"]), client, MagicMock())
    assert client.calls[0][2] == {"q": "x", "n": 3, "lang": "de"}


def test_search_prints_numbered_title_url_snippet(capsys):
    commands._cmd_search(_args(["search", "DGX Spark"]), _client(), MagicMock())
    out = capsys.readouterr().out
    assert "1. DGX Spark" in out
    assert "https://example.com/a" in out
    assert "A small box." in out
    assert "2. Review" in out and "https://example.org/b" in out
    # the source rule travels with the answer
    assert "cite" in out.lower()


def test_search_json_prints_raw_answer(capsys):
    commands._cmd_search(_args(["search", "x", "--json"]), _client(), MagicMock())
    assert json.loads(capsys.readouterr().out) == PAYLOAD


def test_search_without_hits_says_so(capsys):
    empty = {"query": "zzz", "count": 0, "results": []}
    rc = commands._cmd_search(_args(["search", "zzz"]), _client(empty), MagicMock())
    assert rc == 0
    assert "No results" in capsys.readouterr().out


def test_search_rejects_empty_words():
    with pytest.raises(UsageError):
        commands._cmd_search(_args(["search", "  "]), _client(), MagicMock())


def test_search_rejects_n_out_of_range():
    with pytest.raises(SystemExit):
        _args(["search", "x", "--n", "0"])
    with pytest.raises(SystemExit):
        _args(["search", "x", "--n", "21"])


def test_search_is_registered():
    spec = commands.REGISTRY["search"]
    assert spec.endpoints == ("GET /search",)
    assert spec.scope == "web:search"


def test_rate_limit_429_is_not_retried(monkeypatch):
    """MC's search rate limit answers 429; the real client must not turn that
    into more engine calls (it retries only 5xx / network errors)."""
    import io
    import urllib.error
    from mc_cli import client as client_mod
    from mc_cli.errors import ClientError

    calls = []

    def fake_urlopen(req, timeout=None):
        calls.append(req.full_url)
        raise urllib.error.HTTPError(
            req.full_url, 429, "Too Many Requests", {"Retry-After": "30"},
            io.BytesIO(b'{"detail":"Too many web searches: at most 20 per minute"}'),
        )

    monkeypatch.setattr(client_mod.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(client_mod.time, "sleep", lambda s: None)
    cfg = MagicMock()
    cfg.api_url = "http://mc.test/api/v1"
    cfg.require_token.return_value = "t"
    cfg.dispatch_attempt_id = None
    cfg.session_role = None
    real = client_mod.Client(cfg)
    with pytest.raises(ClientError, match="429"):
        commands._cmd_search(_args(["search", "x"]), real, cfg)
    assert len(calls) == 1
