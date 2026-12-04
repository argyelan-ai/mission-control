"""Every secret template on Settings → API keys has its description in both UI
catalogs (language audit 2026-12-04, finding 46). The page shows
``providerDescriptions.<key>`` when the catalog has it and falls back to the
backend's English ``description`` otherwise — so a template without catalog
words put an English sentence on the German screen. A new template without
words turns this red instead of mixing UI languages."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.routers.secrets import PROVIDER_TEMPLATES

MESSAGES = Path(__file__).resolve().parents[2] / "frontend-v2" / "messages"


@pytest.mark.parametrize("locale", ["en", "de"])
def test_every_secret_template_has_catalog_description(locale: str) -> None:
    catalog = json.loads((MESSAGES / f"{locale}.json").read_text(encoding="utf-8"))
    described = set(catalog["providerDescriptions"])
    missing = [t["key"] for t in PROVIDER_TEMPLATES if t["key"] not in described]
    assert missing == [], f"{locale}.json providerDescriptions lacks {missing}"
