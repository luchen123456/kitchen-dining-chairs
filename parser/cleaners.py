from __future__ import annotations

import re
from typing import Iterable
from urllib.parse import urljoin

from config import WAYFAIR_BASE_URL

PRICE_RE = re.compile(r"\$\s?(\d{1,3}(?:,\d{3})*(?:\.\d{2})?)")
RATING_RE = re.compile(r"Rated\s+(\d(?:\.\d+)?)\s+out of 5 stars", re.IGNORECASE)
RATING_FALLBACK_RE = re.compile(r"(\d(?:\.\d+)?)\s+out of 5", re.IGNORECASE)
RATING_VALUE_ONLY_RE = re.compile(r"^\s*(\d(?:\.\d+)?)\s*$")
REVIEW_RE = re.compile(r"(\d[\d,]*)\s+(?:total votes|reviews?|ratings?)", re.IGNORECASE)
PAREN_REVIEW_RE = re.compile(r"^\(\s*(\d[\d,]*)\s*\)$")


def clean_text(value: str | None) -> str | None:
    if value is None:
        return None
    collapsed = re.sub(r"\s+", " ", value.replace("\u00a0", " ")).strip()
    return collapsed or None


def split_lines(value: str | None) -> list[str]:
    if value is None:
        return []
    normalized = value.replace("\u00a0", " ").replace("\r", "")
    lines = []
    for line in normalized.split("\n"):
        cleaned = clean_text(line)
        if cleaned:
            lines.append(cleaned)
    return dedupe_preserve_order(lines)


def dedupe_preserve_order(values: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    results: list[str] = []
    for value in values:
        if value in seen:
            continue
        seen.add(value)
        results.append(value)
    return results


def parse_price_values(text: str | None) -> list[float]:
    if not text:
        return []
    prices = []
    for match in PRICE_RE.findall(text):
        prices.append(float(match.replace(",", "")))
    return prices


def parse_rating(text: str | None) -> float | None:
    if not text:
        return None
    match = RATING_RE.search(text) or RATING_FALLBACK_RE.search(text) or RATING_VALUE_ONLY_RE.search(text)
    if not match:
        return None
    return float(match.group(1))


def parse_review_count(text: str | None) -> int | None:
    if not text:
        return None
    match = REVIEW_RE.search(text)
    if match:
        return int(match.group(1).replace(",", ""))
    for line in split_lines(text):
        inner = PAREN_REVIEW_RE.match(line)
        if inner:
            return int(inner.group(1).replace(",", ""))
    return None


def absolutize_url(url: str | None, base_url: str = WAYFAIR_BASE_URL) -> str | None:
    if not url:
        return None
    return urljoin(base_url, url)
