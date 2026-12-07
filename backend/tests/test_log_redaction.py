"""Tests for secret redaction in log records.

Live finding 26.07.2026: `httpx` logs every outgoing request URL at INFO —
including the Telegram bot token in the path (`api.telegram.org/bot<TOKEN>/…`),
2723 lines in 6 hours. `uvicorn.access` logs incoming request lines
including `?token=<JWT>` (SSE/EventSource + WebSocket cannot set
Authorization headers, the token MUST go into the query).

Both loggers are useful and should stay on — only the secrets
have to go. The filter works on the RENDERED message, so that it also
catches uvicorn's %-args formatting.
"""
import logging

import pytest

from app.log_redaction import SecretRedactingFilter, install_log_redaction


@pytest.fixture
def redact():
    f = SecretRedactingFilter()

    def _run(msg, *args, name="test"):
        record = logging.LogRecord(
            name=name, level=logging.INFO, pathname=__file__, lineno=1,
            msg=msg, args=args or None, exc_info=None,
        )
        assert f.filter(record) is True  # never drops records
        return record.getMessage()

    return _run


# ── Telegram bot tokens (httpx) ───────────────────────────────────────────

def test_redacts_telegram_bot_token_in_url(redact):
    out = redact(
        'HTTP Request: GET https://api.telegram.org/bot1234567890:FAKEfakeFAKE'
        'fakeFAKEfakeFAKEfake123/getUpdates?offset=124594650 "HTTP/1.1 200 OK"'
    )
    assert "FAKEfakeFAKE" not in out
    assert "1234567890" not in out
    # Kontext bleibt lesbar: Host, Methode, Endpunkt, Status
    assert "api.telegram.org" in out
    assert "getUpdates" in out
    assert "200 OK" in out


def test_redacts_telegram_token_passed_via_args(redact):
    """uvicorn/httpx often format via %-args — the filter must check the
    rendered message, not only record.msg."""
    out = redact("HTTP Request: %s %s", "POST",
                 "https://api.telegram.org/bot123456:SECRETVALUE123/sendMessage")
    assert "SECRETVALUE123" not in out
    assert "sendMessage" in out


# ── JWT / token query params (uvicorn.access) ─────────────────────────────

def test_redacts_token_query_param(redact):
    out = redact(
        '172.18.0.26:55584 - "WebSocket /api/v1/vault/voice-display'
        '?token=HEADERPART.PAYLOADPART.SIGPART" [accepted]'
    )
    assert "HEADERPART.PAYLOADPART.SIGPART" not in out
    assert "voice-display" in out
    assert "[accepted]" in out


def test_redacts_token_param_mid_query_keeping_other_params(redact):
    out = redact('GET /api/v1/stream?token=JWTHEAD.abc.def&since=42 HTTP/1.1" 200 OK')
    assert "JWTHEAD.abc.def" not in out
    assert "since=42" in out  # harmless parameters are preserved
    assert "200 OK" in out


@pytest.mark.parametrize("param", ["access_token", "api_key", "apikey", "secret"])
def test_redacts_other_credential_query_params(redact, param):
    out = redact(f'GET /x?{param}=SUPERSECRETVALUE HTTP/1.1" 200 OK')
    assert "SUPERSECRETVALUE" not in out
    assert "200 OK" in out


def test_redacts_bearer_header_value(redact):
    out = redact("Retrying with headers {'Authorization': 'Bearer abc123def456ghi'}")
    assert "abc123def456ghi" not in out


# ── Must not break ANYTHING ─────────────────────────────────────────────

def test_leaves_ordinary_messages_untouched(redact):
    msg = 'INFO 172.18.0.7 - "GET /api/v1/agent/me/poll HTTP/1.1" 200 OK'
    assert redact(msg) == msg


def test_leaves_uuids_and_task_ids_untouched(redact):
    msg = "dispatched task bca6d5bd-4d1e-4575-90ea-75b7422702cb (Messlauf)"
    assert redact(msg) == msg


def test_does_not_redact_word_token_without_value(redact):
    msg = "agent token refreshed successfully"
    assert redact(msg) == msg


def test_filter_never_drops_records(redact):
    """A filter that returns False swallows the line — never here."""
    assert redact("anything") == "anything"


def test_idempotent_across_multiple_handlers(redact):
    """Several handlers filter the same record one after another — the second
    round must not take the already redacted message further apart."""
    f = SecretRedactingFilter()
    record = logging.LogRecord(
        name="httpx", level=logging.INFO, pathname=__file__, lineno=1,
        msg="GET https://api.telegram.org/bot99:TOKENVALUE/getMe", args=None,
        exc_info=None,
    )
    f.filter(record)
    first = record.getMessage()
    f.filter(record)
    assert record.getMessage() == first
    assert "TOKENVALUE" not in first


# ── Installation ──────────────────────────────────────────────────────────

def test_install_attaches_filter_to_root_handlers():
    root = logging.getLogger()
    had = [h for h in root.handlers]
    if not had:  # pytest can run without a handler
        root.addHandler(logging.NullHandler())
    try:
        install_log_redaction()
        for handler in logging.getLogger().handlers:
            assert any(isinstance(f, SecretRedactingFilter) for f in handler.filters), (
                f"handler {handler!r} has no redaction filter"
            )
    finally:
        for handler in logging.getLogger().handlers:
            for filt in list(handler.filters):
                if isinstance(filt, SecretRedactingFilter):
                    handler.removeFilter(filt)


def test_install_is_idempotent():
    root = logging.getLogger()
    if not root.handlers:
        root.addHandler(logging.NullHandler())
    try:
        install_log_redaction()
        install_log_redaction()
        for handler in root.handlers:
            filters = [f for f in handler.filters if isinstance(f, SecretRedactingFilter)]
            assert len(filters) <= 1, "Filter was attached twice"
    finally:
        for handler in root.handlers:
            for filt in list(handler.filters):
                if isinstance(filt, SecretRedactingFilter):
                    handler.removeFilter(filt)


# ── Logger mit EIGENEN Handlern (uvicorn.access-Klasse) ───────────────────
#
# Live finding 26.07. AFTER the first deploy: httpx lines were redacted,
# uvicorn access lines were NOT. Reason: uvicorn configures `uvicorn.access`
# with its OWN handler and `propagate=False` — the record never reaches the
# root handlers the filter was attached to. A filter on the logger itself,
# in contrast, applies to every record created on that logger.

def _isolated_logger(name):
    lg = logging.getLogger(name)
    lg.handlers.clear()
    lg.filters.clear()
    lg.propagate = False  # wie uvicorn.access
    lg.setLevel(logging.INFO)  # otherwise the inherited level swallows the line
    records = []

    class _Capture(logging.Handler):
        def emit(self, record):
            records.append(record.getMessage())

    lg.addHandler(_Capture())
    return lg, records


def test_redacts_on_logger_with_own_handler_and_no_propagate():
    """Der uvicorn.access-Fall: eigener Handler + propagate=False."""
    lg, records = _isolated_logger("uvicorn.access")
    try:
        install_log_redaction()
        lg.info('1.2.3.4 - "GET /api/v1/tasks/stream?token=SECRETJWTVALUE HTTP/1.1" 200')
        assert records, "kein Record aufgezeichnet"
        assert "SECRETJWTVALUE" not in records[-1]
        assert "tasks/stream" in records[-1]
        assert "200" in records[-1]
    finally:
        lg.handlers.clear()
        lg.filters.clear()
        lg.propagate = True


def test_redacts_uvicorn_access_with_percent_args():
    """uvicorn formatiert Access-Zeilen ueber %-Args."""
    lg, records = _isolated_logger("uvicorn.access")
    try:
        install_log_redaction()
        lg.info('%s - "%s %s HTTP/1.1" %d', "1.2.3.4", "GET",
                "/api/v1/vault/voice-display?token=ANOTHERSECRET", 200)
        assert records and "ANOTHERSECRET" not in records[-1]
        assert "voice-display" in records[-1]
    finally:
        lg.handlers.clear()
        lg.filters.clear()
        lg.propagate = True


def test_install_covers_late_configured_loggers():
    """uvicorn may configure its loggers AFTER the app import — a
    repeated install_log_redaction() call (e.g. in the lifespan startup) must
    also catch the handlers created by then."""
    install_log_redaction()
    lg, records = _isolated_logger("some.late.logger")
    try:
        install_log_redaction()  # second pass after the handlers were created
        lg.info("GET /x?api_key=LATESECRET")
        assert records and "LATESECRET" not in records[-1]
    finally:
        lg.handlers.clear()
        lg.filters.clear()
        lg.propagate = True


def test_no_duplicate_filters_on_repeat_install():
    lg, _ = _isolated_logger("dupe.check")
    try:
        install_log_redaction()
        install_log_redaction()
        install_log_redaction()
        own = [f for f in lg.filters if isinstance(f, SecretRedactingFilter)]
        assert len(own) <= 1
        for h in lg.handlers:
            assert len([f for f in h.filters if isinstance(f, SecretRedactingFilter)]) <= 1
    finally:
        lg.handlers.clear()
        lg.filters.clear()
        lg.propagate = True


# ── record.args muss STRUKTUR behalten (uvicorn AccessFormatter) ──────────
#
# Live finding 26.07. after #165: the token was redacted, but the line came
# as "--- Logging error ---" with a traceback instead of an access line.
# Reason: the filter replaced record.msg with the finished message and emptied
# record.args. But uvicorn's AccessFormatter unpacks exactly five args
# (client_addr, method, full_path, http_version, status_code) — with an empty
# tuple the unpacking raises. For SSE/WebSocket requests, which ALWAYS carry
# the token in the query, that would have been permanent traceback spam.

class _UvicornLikeFormatter(logging.Formatter):
    """Minimaler Nachbau von uvicorn.logging.AccessFormatter: verlaesst sich
    darauf, dass record.args ein 5-Tupel bleibt."""

    def formatMessage(self, record):
        client_addr, method, full_path, http_version, status_code = record.args
        return f'{client_addr} - "{method} {full_path} HTTP/{http_version}" {status_code}'


def test_args_structure_survives_redaction():
    f = SecretRedactingFilter()
    record = logging.LogRecord(
        name="uvicorn.access", level=logging.INFO, pathname=__file__, lineno=1,
        msg='%s - "%s %s HTTP/%s" %d',
        args=("1.2.3.4:5678", "GET", "/api/v1/tasks/stream?token=LEAKYJWT", "1.1", 200),
        exc_info=None,
    )
    f.filter(record)

    assert isinstance(record.args, tuple) and len(record.args) == 5, (
        "uvicorn needs exactly 5 args — the filter must not throw them away"
    )
    # The formatter must run through without an exception ...
    out = _UvicornLikeFormatter().formatMessage(record)
    # ... and the secret may be gone, the rest must stay readable.
    assert "LEAKYJWT" not in out
    assert "tasks/stream" in out and "200" in out and "1.2.3.4" in out


def test_redacts_inside_individual_args():
    f = SecretRedactingFilter()
    record = logging.LogRecord(
        name="x", level=logging.INFO, pathname=__file__, lineno=1,
        msg="calling %s", args=("https://api.telegram.org/bot42:SECRETX/getMe",),
        exc_info=None,
    )
    f.filter(record)
    assert "SECRETX" not in record.getMessage()
    assert len(record.args) == 1  # Struktur bleibt


def test_dict_args_are_redacted_and_stay_a_dict():
    f = SecretRedactingFilter()
    record = logging.LogRecord(
        name="x", level=logging.INFO, pathname=__file__, lineno=1,
        # a dict must arrive as a 1-tuple — LogRecord unpacks it itself
        # (a bare dict makes the constructor raise KeyError: 0).
        msg="%(url)s", args=({"url": "/x?api_key=SECRETDICT"},), exc_info=None,
    )
    f.filter(record)
    assert isinstance(record.args, dict)
    assert "SECRETDICT" not in record.getMessage()


def test_non_string_args_are_left_alone():
    """Numbers/None must not turn into strings — otherwise %d breaks."""
    f = SecretRedactingFilter()
    record = logging.LogRecord(
        name="x", level=logging.INFO, pathname=__file__, lineno=1,
        msg="%s %d %s", args=("/x?token=SEC", 200, None), exc_info=None,
    )
    f.filter(record)
    assert record.args[1] == 200 and isinstance(record.args[1], int)
    assert record.args[2] is None
    assert "SEC" not in record.getMessage()


def test_secret_only_in_msg_still_redacted_without_args():
    f = SecretRedactingFilter()
    record = logging.LogRecord(
        name="x", level=logging.INFO, pathname=__file__, lineno=1,
        msg="/x?token=PLAINSECRET", args=None, exc_info=None,
    )
    f.filter(record)
    assert "PLAINSECRET" not in record.getMessage()


# ── BEIDE realen Aufrufer zugleich (Regression-Klammer) ───────────────────
#
# This file took three deploys, because each fix broke the other
# caller:
#   #164 root handler          -> uvicorn.access (propagate=False) unprotected
#   #165 replace msg/empty args -> uvicorn's AccessFormatter raised
#   #166 str args only          -> httpx passes a URL OBJECT, stayed raw
# From here on every change is checked against BOTH forms at once.


class _FakeURL:
    """Stands for httpx.URL: not a str, the secret only appears in the text form."""

    def __init__(self, raw):
        self._raw = raw

    def __str__(self):
        return self._raw


def test_httpx_shape_object_arg_is_redacted():
    """httpx: logger.info('HTTP Request: %s %s ...', method, request.url, ...)
    — the URL is an object, not a str."""
    f = SecretRedactingFilter()
    record = logging.LogRecord(
        name="httpx", level=logging.INFO, pathname=__file__, lineno=1,
        msg='HTTP Request: %s %s "%s %d %s"',
        args=(
            "GET",
            _FakeURL("https://api.telegram.org/bot99887766:OBJECTARGSECRET/getUpdates"),
            "HTTP/1.1", 200, "OK",
        ),
        exc_info=None,
    )
    f.filter(record)
    out = record.getMessage()
    assert "OBJECTARGSECRET" not in out, "Object arg was not redacted"
    assert "api.telegram.org" in out and "getUpdates" in out and "200" in out


def test_both_callers_stay_fixed_together():
    """Die Klammer: httpx-Form UND uvicorn-Form in einem Test."""
    f = SecretRedactingFilter()

    # 1) httpx — Objekt-Arg, Secret muss weg
    httpx_rec = logging.LogRecord(
        name="httpx", level=logging.INFO, pathname=__file__, lineno=1,
        msg='HTTP Request: %s %s "%s %d %s"',
        args=("GET", _FakeURL("https://api.telegram.org/bot1:BOTHSECRET/getMe"),
              "HTTP/1.1", 200, "OK"),
        exc_info=None,
    )
    f.filter(httpx_rec)
    assert "BOTHSECRET" not in httpx_rec.getMessage()

    # 2) uvicorn — a 5-tuple must stay a 5-tuple, the formatter must not raise
    uvicorn_rec = logging.LogRecord(
        name="uvicorn.access", level=logging.INFO, pathname=__file__, lineno=1,
        msg='%s - "%s %s HTTP/%s" %d',
        args=("1.2.3.4:5678", "GET", "/stream?token=BOTHJWT", "1.1", 200),
        exc_info=None,
    )
    f.filter(uvicorn_rec)
    assert len(uvicorn_rec.args) == 5
    line = _UvicornLikeFormatter().formatMessage(uvicorn_rec)
    assert "BOTHJWT" not in line and "200" in line


def test_object_arg_without_secret_keeps_its_type():
    """Only touch what carries a secret — otherwise the object stays an object
    (foreign formatters may insist on the type)."""
    f = SecretRedactingFilter()
    url = _FakeURL("https://example.com/harmless?page=2")
    record = logging.LogRecord(
        name="httpx", level=logging.INFO, pathname=__file__, lineno=1,
        msg="%s", args=(url,), exc_info=None,
    )
    f.filter(record)
    assert record.args[0] is url  # unveraendert durchgereicht


# ── Integration gegen die ECHTEN Bibliotheken ─────────────────────────────
#
# The replicas above describe how httpx and uvicorn log — but they can
# go stale when the libraries change their call. This test pulls in
# the real classes: httpx.URL as an argument and uvicorn's AccessFormatter
# as the formatter. If a library breaks its contract, it shows up here.

def test_integration_real_httpx_url_and_uvicorn_formatter():
    import httpx
    from uvicorn.logging import AccessFormatter

    captured = []

    class _Cap(logging.Handler):
        def emit(self, record):
            try:
                captured.append(self.format(record))
            except Exception as exc:  # noqa: BLE001
                captured.append(f"FORMAT-FEHLER: {exc!r}")

    httpx_log = logging.getLogger("test.integration.httpx")
    httpx_log.handlers.clear()
    httpx_log.filters.clear()
    httpx_log.propagate = False
    httpx_log.setLevel(logging.INFO)
    httpx_log.addHandler(_Cap())

    access = logging.getLogger("test.integration.uvicorn.access")
    access.handlers.clear()
    access.filters.clear()
    access.propagate = False
    access.setLevel(logging.INFO)
    access_handler = _Cap()
    access_handler.setFormatter(
        AccessFormatter(fmt='%(client_addr)s - "%(request_line)s" %(status_code)s')
    )
    access.addHandler(access_handler)

    try:
        install_log_redaction()

        # httpx' eigener Aufruf — request.url ist ein httpx.URL-OBJEKT
        httpx_log.info(
            'HTTP Request: %s %s "%s %d %s"',
            "GET",
            httpx.URL("https://api.telegram.org/bot777888:REALHTTPXSECRET/getUpdates"),
            "HTTP/1.1", 200, "OK",
        )
        # uvicorns Access-Zeile — der Formatter entpackt genau fuenf Args
        access.info('%s - "%s %s HTTP/%s" %d',
                    "1.2.3.4:5", "GET", "/stream?token=REALUVICORNJWT", "1.1", 200)

        blob = "\n".join(captured)
        assert "REALHTTPXSECRET" not in blob, "httpx-Objekt-Arg leakte"
        assert "REALUVICORNJWT" not in blob, "uvicorn-Query leakte"
        assert "FORMAT-FEHLER" not in blob, "Formatter ist gebrochen"
        # Context must be preserved, otherwise the logs would be worthless
        assert "api.telegram.org" in blob and "getUpdates" in blob
        assert "/stream" in blob and "200" in blob
    finally:
        for lg in (httpx_log, access):
            lg.handlers.clear()
            lg.filters.clear()
            lg.propagate = True



# ── browser-session tokens (ADR-088): httpx logs the gateway URL ──────────

BROWSER_TOKEN = "browser-session-token-" + "x" * 21  # low entropy: a placeholder, not a key


def test_redacts_browser_session_token_in_gateway_register_url(redact):
    line = (
        "HTTP Request: PUT http://cdp-browser:9300/mc/sessions/" + BROWSER_TOKEN
        + '?session=11111111-2222-3333-4444-555555555555&agent=alpha "HTTP/1.1 201 Created"'
    )
    out = redact(line)
    assert BROWSER_TOKEN not in out
    assert "/mc/sessions/<REDACTED>" in out
    assert "session=11111111-2222-3333-4444-555555555555" in out  # the id stays readable


def test_redacts_browser_session_token_in_session_address(redact):
    out = redact("connect ws://cdp-browser:9300/s/" + BROWSER_TOKEN + "/devtools/browser/abc")
    assert BROWSER_TOKEN not in out
    assert "/s/<REDACTED>/devtools/browser/abc" in out


def test_snapshot_and_delete_urls_are_redacted_too(redact):
    for suffix in ("/snapshot", "?agent_tabs=1", ""):
        out = redact("HTTP Request: DELETE http://cdp-browser:9300/mc/sessions/" + BROWSER_TOKEN + suffix)
        assert BROWSER_TOKEN not in out


def test_short_s_paths_are_left_alone(redact):
    assert redact("GET /s/abc/index.html") == "GET /s/abc/index.html"


def test_redacts_the_session_token_when_httpx_passes_a_url_object(redact):
    """httpx logs `request.url` as an httpx.URL object, not a str."""
    import httpx

    url = httpx.URL("http://cdp-browser:9300/mc/sessions/" + BROWSER_TOKEN + "?session=x")
    out = redact('HTTP Request: %s %s "%s %d %s"', "PUT", url, "HTTP/1.1", 201, "Created")
    assert BROWSER_TOKEN not in out



def test_session_address_redaction_does_not_depend_on_what_follows(redact):
    """Re-review nit: the token can be followed by `#`, `,`, `)` or an
    encoded slash — it must go in every case."""
    for tail in ("#frag", ",next", ")", "%2Fdevtools", ""):
        out = redact("see ws://cdp-browser:9300/s/" + BROWSER_TOKEN + tail)
        assert BROWSER_TOKEN not in out, tail


# ── deliverable view tokens: the capability sits in the PATH ───────────────
#
# /api/v1/deliverable-view/<token>/<file> (routers/deliverable_view.py): the
# sandboxed preview frame cannot send a header, so the signed token is a
# path segment, and uvicorn's access log writes every request path. The
# token opens one folder read-only for minutes; it still never belongs in a
# log line. Same pattern as the /s/<token> case above.


def _view_token():
    import uuid

    from app.routers.deliverable_view import mint_view_token

    return mint_view_token(
        user_id=uuid.uuid4(), token_version=0, task_id=uuid.uuid4(),
        deliverable_id=uuid.uuid4(), folder="/deliverables/x",
    )


def test_redacts_a_deliverable_view_token_in_a_request_path(redact):
    token = _view_token()
    out = redact("GET /api/v1/deliverable-view/" + token + "/assets/site.css")
    assert token not in out
    assert token.split(".")[2] not in out  # not even the signature part
    assert out == "GET /api/v1/deliverable-view/<REDACTED>/assets/site.css"  # the file stays readable


def test_redacts_a_deliverable_view_token_in_a_uvicorn_access_line():
    """The real shape: uvicorn's access logger, own handler, %-args."""
    token = _view_token()
    lg, records = _isolated_logger("uvicorn.access")
    try:
        install_log_redaction()
        lg.info('%s - "%s %s HTTP/%s" %d', "1.2.3.4", "GET",
                "/api/v1/deliverable-view/" + token + "/index.html", "1.1", 200)
        assert records, "the line is kept"
        assert token not in records[-1]
        assert "/api/v1/deliverable-view/<REDACTED>/index.html" in records[-1]
    finally:
        lg.handlers.clear()
        lg.filters.clear()
        lg.propagate = True


def test_deliverable_view_redaction_covers_odd_tokens_and_tails(redact):
    """A truncated or tampered token, a full URL, a query or nothing after it."""
    token = _view_token()
    for text in (
        "http://mc.local/api/v1/deliverable-view/" + token,
        "/api/v1/deliverable-view/" + token + "?v=2",
        "/api/v1/deliverable-view/" + token[:40] + "/x.png",
        '"/api/v1/deliverable-view/' + token + '/a b.html"',
    ):
        out = redact(text)
        assert token[:40] not in out, text
        assert "/deliverable-view/<REDACTED>" in out, text


def test_deliverable_view_redaction_is_idempotent_and_leaves_the_mint_route_alone(redact):
    once = redact("GET /api/v1/deliverable-view/" + _view_token() + "/index.html")
    assert redact(once) == once
    mint = "POST /api/v1/boards/b/tasks/t/deliverables/d/view-url"
    assert redact(mint) == mint


def test_a_deliverable_view_token_is_redacted_by_its_shape_too(redact):
    """Percent-encoded (the URL inside another URL's query) or on its own:
    the token's own shape ``dv1.<claims>.<signature>`` is enough."""
    from urllib.parse import quote

    token = _view_token()
    for text in (
        "GET /outer?u=" + quote("/api/v1/deliverable-view/" + token + "/index.html", safe=""),
        "minted " + token,
    ):
        out = redact(text)
        assert token not in out, text
        assert token.split(".")[2] not in out, text
        assert "<REDACTED>" in out, text
    assert redact("version dv1.2 of the plan") == "version dv1.2 of the plan"
