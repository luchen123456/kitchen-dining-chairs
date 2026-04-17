from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from models.product import ProductRecord
from parser.cleaners import (
    absolutize_url,
    clean_text,
    dedupe_preserve_order,
    parse_price_values,
    parse_rating,
    parse_review_count,
    split_lines,
)

NOISE_PREFIXES = (
    "sale",
    "fast delivery",
    "wayfair verified",
    "sort",
    "filter",
    "add to cart",
    "quickview",
    "shop",
    "shop now",
    "page ",
    "over ",
    "free shipping over",
    "download the app",
    "orders",
    "saved",
    "save item to",
    "sign in",
    "cart",
    "sponsored",
    "previous slide",
    "next slide",
    "low stock",
    "reward members save extra",
)
DELIVERY_KEYWORDS = ("delivery", "shipping", "ships", "arrives", "get it", "fast delivery")
BRAND_SYMBOL_TRANSLATION = str.maketrans("", "", "\u00ae\u2122\u2120")


@dataclass(slots=True)
class ProductParseContext:
    job_id: str
    source_site: str
    category_name: str
    category_url: str
    page_no: int
    crawl_time: str


def parse_product_card(raw_card: dict[str, Any], rank_on_page: int, context: ProductParseContext) -> ProductRecord:
    text = raw_card.get("text", "")
    lines = split_lines(text)

    product_name = _pick_product_name(raw_card.get("product_name") or raw_card.get("anchor_text"), lines)
    brand = _pick_brand(raw_card.get("brand_text"), lines)
    current_price, original_price = _pick_prices(raw_card, lines, text)
    discount_text = _pick_discount_text(raw_card, lines, current_price, original_price)
    rating_value = parse_rating(raw_card.get("rating_text") or text)
    review_count = parse_review_count(
        " ".join(
            part for part in (raw_card.get("review_text"), raw_card.get("rating_text"), text) if clean_text(part)
        )
    )
    rating_value, review_count = _normalize_review_metrics(
        raw_card=raw_card,
        full_text=text,
        rating_value=rating_value,
        review_count=review_count,
    )
    delivery_text = _pick_delivery_text(raw_card, lines)
    variant_summary = _pick_variant_summary(raw_card, lines, product_name, brand, delivery_text)

    return ProductRecord(
        job_id=context.job_id,
        source_site=context.source_site,
        category_name=context.category_name,
        category_url=context.category_url,
        page_no=context.page_no,
        rank_on_page=rank_on_page,
        is_sponsored=_coerce_bool(raw_card.get("is_sponsored")),
        product_name=product_name,
        brand=brand,
        current_price=current_price,
        original_price=original_price,
        discount_text=discount_text,
        rating_value=rating_value,
        review_count=review_count,
        delivery_text=delivery_text,
        variant_summary=variant_summary,
        product_url=absolutize_url(raw_card.get("href")),
        main_image_url=absolutize_url(raw_card.get("main_image_url")),
        crawl_time=context.crawl_time,
    )


def _normalize_review_metrics(
    *,
    raw_card: dict[str, Any],
    full_text: str,
    rating_value: float | None,
    review_count: int | None,
) -> tuple[float | None, int | None]:
    if rating_value is not None or review_count is not None:
        return rating_value, review_count

    review_signals = [
        clean_text(raw_card.get("rating_text")),
        clean_text(raw_card.get("review_text")),
    ]
    if any(review_signals):
        return rating_value, review_count

    lower_text = (full_text or "").lower()
    if any(token in lower_text for token in ("review", "reviews", "rating", "rated", "stars", "votes")):
        return rating_value, review_count

    return None, 0


def _coerce_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "y"}
    if isinstance(value, (int, float)):
        return bool(value)
    return False


def _pick_product_name(anchor_text: str | None, lines: list[str]) -> str | None:
    anchor_candidate = clean_text(anchor_text)
    if _is_name_candidate(anchor_candidate):
        return anchor_candidate

    for line in lines:
        if _is_name_candidate(line):
            return line
    return None


def _is_name_candidate(line: str | None) -> bool:
    if not line:
        return False
    lower = line.lower()
    if any(lower.startswith(prefix) for prefix in NOISE_PREFIXES):
        return False
    if lower.startswith("by "):
        return False
    if "$" in line:
        return False
    if "rated " in lower and "stars" in lower:
        return False
    if any(keyword in lower for keyword in DELIVERY_KEYWORDS):
        return False
    if re.fullmatch(r"\(?\d[\d,]*\)?", line):
        return False
    return len(line) >= 6


def _pick_brand(brand_text: str | None, lines: list[str]) -> str | None:
    structured_brand = _normalize_brand(brand_text)
    if structured_brand:
        return structured_brand

    for line in lines:
        lower = line.lower()
        if lower.startswith("by "):
            return _normalize_brand(line)
    return None


def _normalize_brand(value: str | None) -> str | None:
    cleaned = clean_text(value)
    if not cleaned:
        return None
    if cleaned.lower().startswith("by "):
        cleaned = clean_text(cleaned[3:])
    cleaned = cleaned.translate(BRAND_SYMBOL_TRANSLATION).replace(chr(0xFFFD), "")
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip(" ,.;:-")
    if not cleaned:
        return None
    lower = cleaned.lower()
    if any(token in lower for token in ("$", "rated ", "total votes", "delivery", "colors", "get it by")):
        return None
    return cleaned


def _pick_prices(raw_card: dict[str, Any], lines: list[str], full_text: str) -> tuple[float | None, float | None]:
    current_price = _extract_first_price(raw_card.get("current_price_text"))
    original_price = _extract_first_price(raw_card.get("original_price_text"))
    if current_price is not None:
        return current_price, original_price

    candidate_lines = [
        line
        for line in lines
        if "$" in line and "/mo" not in line.lower() and "apr" not in line.lower()
    ]
    for line in candidate_lines:
        values = parse_price_values(line)
        if values:
            return values[0], values[1] if len(values) > 1 else None

    values = parse_price_values(full_text)
    return values[0] if values else None, values[1] if len(values) > 1 else None


def _extract_first_price(value: str | None) -> float | None:
    prices = parse_price_values(value)
    if not prices:
        return None
    return prices[0]


def _pick_discount_text(
    raw_card: dict[str, Any],
    lines: list[str],
    current_price: float | None,
    original_price: float | None,
) -> str | None:
    structured_discount = clean_text(raw_card.get("discount_badge_text"))
    if structured_discount:
        return structured_discount

    computed_discount = _compute_discount_text(current_price, original_price)
    if computed_discount:
        return computed_discount

    for line in lines:
        lower = line.lower()
        if "%" in line and "off" in lower and len(line) <= 24:
            return line
        if lower == "sale":
            return "Sale"
    return None


def _compute_discount_text(current_price: float | None, original_price: float | None) -> str | None:
    if current_price is None or original_price is None:
        return None
    if original_price <= current_price or original_price <= 0:
        return None
    discount_ratio = (original_price - current_price) / original_price
    percentage = round(discount_ratio * 100)
    if 1 <= percentage <= 95:
        return f"{percentage}% Off"
    return None


def _pick_delivery_text(raw_card: dict[str, Any], lines: list[str]) -> str | None:
    structured_candidates = [
        clean_text(raw_card.get("shipping_text")),
        clean_text(raw_card.get("speed_badge_text")),
        clean_text(raw_card.get("estimated_arrival_text")),
    ]
    structured_delivery = [
        candidate
        for candidate in structured_candidates
        if candidate and any(keyword in candidate.lower() for keyword in DELIVERY_KEYWORDS)
    ]
    if structured_delivery:
        return " | ".join(dedupe_preserve_order(structured_delivery))

    delivery_lines = []
    for line in lines:
        lower = line.lower()
        if "free shipping over" in lower:
            continue
        if any(keyword in lower for keyword in DELIVERY_KEYWORDS):
            delivery_lines.append(line)
    if not delivery_lines:
        return None
    return " | ".join(dedupe_preserve_order(delivery_lines[:2]))


def _pick_variant_summary(
    raw_card: dict[str, Any],
    lines: list[str],
    product_name: str | None,
    brand: str | None,
    delivery_text: str | None,
) -> str | None:
    structured_candidates = [
        clean_text(raw_card.get("variant_selected_text")),
        clean_text(raw_card.get("variant_count_text")),
    ]
    structured_candidates = [
        candidate
        for candidate in structured_candidates
        if _is_variant_candidate(candidate, product_name, brand, delivery_text)
    ]
    if structured_candidates:
        return " | ".join(dedupe_preserve_order(structured_candidates))

    delivery_parts = set(split_lines(delivery_text))
    candidates: list[str] = []

    for line in lines:
        if _is_variant_candidate(line, product_name, brand, delivery_text, delivery_parts):
            candidates.append(line)

    candidates = dedupe_preserve_order(candidates)
    if not candidates:
        return None
    return " | ".join(candidates[:2])


def _is_variant_candidate(
    line: str | None,
    product_name: str | None,
    brand: str | None,
    delivery_text: str | None,
    delivery_parts: set[str] | None = None,
) -> bool:
    if not line:
        return False
    lower = line.lower()
    delivery_parts = delivery_parts or set(split_lines(delivery_text))
    if line == product_name:
        return False
    if brand and line == brand:
        return False
    if line in delivery_parts:
        return False
    if any(lower.startswith(prefix) for prefix in NOISE_PREFIXES):
        return False
    if lower.startswith("by "):
        return False
    if "$" in line:
        return False
    if "%" in line and "off" in lower:
        return False
    if "rated " in lower or "total votes" in lower or "reviews" in lower:
        return False
    if any(keyword in lower for keyword in DELIVERY_KEYWORDS):
        return False
    if re.fullmatch(r"\(?\d[\d,]*\)?", line):
        return False
    if len(line) > 60:
        return False
    if len(line) < 3:
        return False
    return True
