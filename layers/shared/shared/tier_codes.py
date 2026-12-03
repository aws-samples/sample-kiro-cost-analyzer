"""Subscription tier code normalization shared by ETL and API code."""

import re


def normalize_tier_code(raw: str | None) -> str:
    """Return the canonical tier code: ``Pro Max`` / ``PRO-MAX`` -> ``PRO_MAX``.

    ``+`` becomes ``_PLUS`` (``Pro+`` -> ``PRO_PLUS``). Stored data is never
    rewritten; this only makes matching against the pricing config tolerant.
    """
    s = (raw or "").strip().upper().replace("+", "_PLUS")
    return re.sub(r"[\s\-_]+", "_", s).strip("_")
