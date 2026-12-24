"""Text for a failed call to the search database. No qdrant_client import here,
so callers that load the client late can use it too."""


def describe_qdrant_error(exc: BaseException) -> str:
    """Text for a log line or an answer. A refused key says what to check; the
    answer of the database is dropped, and no key is ever part of the text."""
    status = getattr(exc, "status_code", None)
    if status in (401, 403):
        return (
            f"Qdrant refused the key (HTTP {status}): QDRANT_API_KEY in .env does not match "
            "the one the qdrant container started with (docs/setup/qdrant-key.md)"
        )
    return str(exc)
