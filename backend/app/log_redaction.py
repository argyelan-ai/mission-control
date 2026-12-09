"""Redact secrets from log records before they reach any handler.

Live finding 26.07.2026: in 6 hours the backend logs held 2723 lines with
the full Telegram bot token, because `httpx` logs every outgoing request URL
at INFO (`api.telegram.org/bot<TOKEN>/getUpdates`). Plus JWTs from
`?token=…` query params that `uvicorn.access` writes along — SSE/EventSource
and WebSocket cannot set Authorization headers, so the token MUST go into
the URL.

Both loggers are valuable (request tracing) and stay on; only the secrets
are replaced. The filter hangs on root AND on every logger with its own
handler or disabled propagation (see ``install_log_redaction``) — root
alone is proven not to be enough: uvicorn gives ``uvicorn.access`` its own
handler with ``propagate=False``, whose records never reach the root
handlers.

Important: the filter works on the RENDERED message (`getMessage()`), not
on `record.msg` — uvicorn formats its access lines via %-args, whose
secrets would otherwise slip past the filter.
"""
from __future__ import annotations

import logging
import re

REDACTED = "<REDACTED>"

# Cheap pre-check: only lines with one of these markers are sent through
# the regex chain at all. Access logs are high-frequency — the vast
# majority hits no marker and then costs only a substring scan.
_MARKERS = (
    "/bot", "token", "ticket", "Bearer", "key=", "apikey", "secret", "/mc/sessions/", "/s/",
    "/deliverable-view/", "dv1.", "search?",
)

_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # Telegram bot token in the path: /bot<id>:<secret>/method — redact the ID
    # too, it identifies the bot uniquely.
    (re.compile(r"/bot\d+:[A-Za-z0-9_-]+"), f"/bot{REDACTED}"),
    # Credential query parameters. The value ends at the next &, whitespace or
    # quote — other parameters stay readable.
    (
        re.compile(
            r"\b(token|ticket|access_token|refresh_token|api_key|apikey|key|secret|password)"
            r"=[^&\s\"'<]+",
            re.IGNORECASE,
        ),
        rf"\1={REDACTED}",
    ),
    # Authorization header, in case a library logs its headers.
    (re.compile(r"\bBearer\s+[A-Za-z0-9._\-]+"), f"Bearer {REDACTED}"),
    # Browser-session tokens (ADR-088): a session's credential sits in the
    # gateway URL MC calls (`/mc/sessions/<token>`, logged by httpx) and in
    # the address a harness uses (`/s/<token>/`).
    (re.compile(r"(/mc/sessions/)[A-Za-z0-9_-]{32,128}"), rf"\1{REDACTED}"),
    (re.compile(r"(/s/)[A-Za-z0-9_-]{32,128}(?![A-Za-z0-9_-])"), rf"\1{REDACTED}"),
    # HTML preview folder view (routers/deliverable_view.py): the sandboxed
    # frame cannot send a header, so its signed token is the path segment
    # after /deliverable-view/ — uvicorn's access log writes it. The whole
    # segment goes, whatever it holds (a truncated or tampered token too);
    # the file path after it stays readable.
    (re.compile(r"(/deliverable-view/)[^/\s?#\"'<>]+"), rf"\1{REDACTED}"),
    # ... and the token by its own shape (dv1.<claims>.<signature>, both
    # base64url), wherever it stands — percent-encoded inside another URL's
    # query (after "%2F", so no word boundary), or on its own.
    (re.compile(r"dv1\.[A-Za-z0-9_-]{16,}\.[A-Za-z0-9_-]{16,}"), REDACTED),
    # Web search (routers/search.py): what an agent searches for is private
    # and stays out of the logs — MC's own route (`/api/v1/search?q=`, in
    # uvicorn's access log) and the engine call (`/search?q=…&format=json`,
    # logged by httpx). Only the q value goes; lang / n / format stay.
    (re.compile(r"(/search\?(?:[^\s\"'<>#]*?&)?q=)[^&\s\"'<>#]*"), rf"\1{REDACTED}"),
)


def redact_secrets(text: str) -> str:
    """Replace known secret patterns in `text`. Idempotent: the placeholder
    contains `<`/`>` and is not matched again by any pattern."""
    if not any(marker in text for marker in _MARKERS):
        return text
    for pattern, replacement in _PATTERNS:
        text = pattern.sub(replacement, text)
    return text


def _redact_arg(value):
    """Clean a single log argument — type-preserving where possible.

    Strings directly. Non-strings via their text form, because that is where
    the most common case hides: httpx logs ``request.url`` as an
    ``httpx.URL`` OBJECT, not as str (`'HTTP Request: %s %s ...', method,
    request.url`). A plain ``isinstance(str)`` test let the Telegram token
    through unfiltered there (live finding 26.07.2026, third attempt).

    Objects without a secret are passed through UNCHANGED — numbers stay
    numbers (``%d``!), foreign types keep their identity.
    """
    if isinstance(value, str):
        return redact_secrets(value)
    try:
        text = str(value)
    except Exception:  # noqa: BLE001 — never let a broken __str__ escalate
        return value
    cleaned = redact_secrets(text)
    return cleaned if cleaned != text else value


class SecretRedactingFilter(logging.Filter):
    """Logging filter that removes secrets from the message.

    ALWAYS returns True — a filter that returns False swallows the log line
    completely; we want to keep the line, just without the secret.
    """

    def filter(self, record: logging.LogRecord) -> bool:  # noqa: A003
        try:
            original = record.getMessage()
        except Exception:  # noqa: BLE001 — never let broken %-args cause a crash
            return True

        if redact_secrets(original) == original:
            return True  # nothing to do — most common case, no touching

        # Redact in place: msg AND every arg individually. The %-structure
        # must be kept — uvicorn's AccessFormatter unpacks record.args into
        # exactly five fields, an emptied tuple would make it throw
        # ("--- Logging error ---" instead of the access line, live finding
        # 26.07.2026). Non-strings stay untouched, otherwise %d breaks.
        if isinstance(record.msg, str):
            record.msg = redact_secrets(record.msg)

        if isinstance(record.args, dict):
            record.args = {k: _redact_arg(v) for k, v in record.args.items()}
        elif isinstance(record.args, tuple):
            record.args = tuple(_redact_arg(a) for a in record.args)
        return True


def _attach(target) -> None:
    """Attach the filter to a logger OR handler (idempotent)."""
    if not any(isinstance(f, SecretRedactingFilter) for f in target.filters):
        target.addFilter(SecretRedactingFilter())


def install_log_redaction() -> None:
    """Attach the filter fleet-wide (idempotent, callable several times).

    Two levels, because one alone is proven not to be enough (live finding
    26.07.2026, right after the first deploy: httpx lines were clean,
    uvicorn access lines kept leaking the JWT):

    * **Handler filters** catch everything that arrives at a handler — also
      records propagated up from child loggers (httpx & co.).
    * **Logger filters** are needed for loggers with their OWN handler and
      ``propagate=False`` — exactly how uvicorn configures ``uvicorn.access``.
      Their records never reach the root handlers. A filter on the logger
      itself, by contrast, applies to every record created there.

    The call is idempotent and should run BOTH times: once at import
    (for everything already configured) and once in the lifespan startup
    (for loggers uvicorn creates only at server start).
    """
    root = logging.getLogger()
    _attach(root)
    for handler in root.handlers:
        _attach(handler)

    # All already existing loggers — snapshot via list(), because creating a
    # logger during the iteration can change the dict.
    for name in list(logging.Logger.manager.loggerDict):
        logger = logging.getLogger(name)
        if not isinstance(logger, logging.Logger):  # PlaceHolder entries
            continue
        # Only where needed: own handler (records end there) or disabled
        # propagation (records never reach root).
        if logger.handlers or not logger.propagate:
            _attach(logger)
            for handler in logger.handlers:
                _attach(handler)
