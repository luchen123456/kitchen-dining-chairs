from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass
from html import unescape
from html.parser import HTMLParser
from typing import Any

from parser.cleaners import clean_text, dedupe_preserve_order, parse_price_values

SECTION_ALIASES = {
    "description": {"description", "product overview", "about this product", "details"},
    "features": {"features", "highlights", "why you'll love it", "key features", "what's included"},
    "dimensions": {"dimensions", "weights & dimensions", "measurements", "size", "details", "specifications"},
    "materials": {"materials", "material", "details", "specifications"},
    "variants": {"options", "color", "fabric", "finish", "size", "details", "specifications"},
    "reviews": {"what customers are saying", "customers say", "reviews", "ratings & reviews"},
}
BLOCK_TAGS = {"p", "div", "section", "article", "li", "ul", "ol", "h1", "h2", "h3", "h4", "h5", "h6", "br", "tr", "td", "th", "dt", "dd"}
SKIP_TAGS = {"script", "style", "noscript", "svg", "path", "iframe"}
IMAGE_RE = re.compile(r'https://assets\.wfcdn\.com/[^"\'<>\s]+?(?:jpg|jpeg|png|webp)', re.IGNORECASE)
DIMENSION_KEYWORDS = ("width", "height", "depth", "overall", "seat", "arm", "back", "weight capacity", "clearance", "leg height")
MATERIAL_KEYWORDS = ("material", "upholstery", "fabric", "wood", "metal", "frame", "fill", "leather", "linen", "velvet")
VARIANT_KEYWORDS = ("color", "fabric", "finish", "size", "orientation", "configuration", "upholstery", "leg color", "set of")
DETAIL_VARIANT_KEYS = {
    "chair design",
    "back type",
    "base style",
    "upholstery color",
    "leg color / finish",
    "number of chairs included",
    "swivel",
    "arms included",
}
BULLET_NOISE_PREFIXES = ("add to cart", "wayfair", "free shipping over", "shop", "save item to")
FIELD_STATUS_SUCCESS = "\u6210\u529f\u63d0\u53d6"
FIELD_STATUS_MISSING = "\u9875\u9762\u4e2d\u4e0d\u5b58\u5728"
FIELD_STATUS_UNSTABLE = "\u5f53\u524d\u89c4\u5219\u672a\u7a33\u5b9a\u63d0\u53d6"
CONTENT_FIELDS = (
    "sku",
    "product_name",
    "brand",
    "category_path",
    "current_price",
    "original_price",
    "discount_text",
    "rating_value",
    "review_count",
    "product_description",
    "feature_bullets",
    "material",
    "dimensions",
    "overall_dimensions",
    "overall_product_weight",
    "weight_capacity",
    "upholstery_material",
    "frame_material",
    "upholstery_color",
    "leg_color_finish",
    "variant_info",
    "more_image_urls",
    "review_summary",
    "main_image_url",
    "product_url",
)


@dataclass(slots=True)
class DetailFieldBundle:
    sku: str | None = None
    product_name: str | None = None
    brand: str | None = None
    current_price: float | None = None
    original_price: float | None = None
    discount_text: str | None = None
    rating_value: float | None = None
    review_count: int | None = None
    category_path: str | None = None
    product_description: str | None = None
    feature_bullets: list[str] | None = None
    material: list[str] | None = None
    dimensions: list[str] | None = None
    overall_dimensions: str | None = None
    overall_product_weight: str | None = None
    weight_capacity: str | None = None
    upholstery_material: str | None = None
    frame_material: str | None = None
    upholstery_color: str | None = None
    leg_color_finish: str | None = None
    variant_info: list[str] | None = None
    more_image_urls: list[str] | None = None
    review_summary: str | None = None
    main_image_url: str | None = None
    product_url: str | None = None
    field_status: dict[str, str] | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def available_fields(self) -> list[str]:
        available: list[str] = []
        for field_name in CONTENT_FIELDS:
            value = getattr(self, field_name)
            if value in (None, "", []):
                continue
            available.append(field_name)
        return available


@dataclass(slots=True)
class _PricingMeta:
    pricing_context_found: bool = False
    original_price_absent: bool = False
    discount_absent: bool = False


@dataclass(slots=True)
class _ReviewMeta:
    review_context_found: bool = False
    reviews_absent: bool = False


class _VisibleTextParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._parts: list[str] = []

    def handle_starttag(self, tag: str, attrs) -> None:
        if tag in SKIP_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth == 0 and tag in BLOCK_TAGS:
            self._parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in SKIP_TAGS and self._skip_depth > 0:
            self._skip_depth -= 1
            return
        if self._skip_depth == 0 and tag in BLOCK_TAGS:
            self._parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth > 0:
            return
        text = clean_text(unescape(data))
        if text:
            self._parts.append(text)

    def lines(self) -> list[str]:
        merged = "".join(self._parts)
        return [line for line in (clean_text(part) for part in merged.splitlines()) if line]


def extract_detail_fields_from_html(html_text: str) -> DetailFieldBundle:
    normalized_html = unescape(html_text)
    ld_product = _extract_ld_product(normalized_html)
    lines = _extract_visible_lines(normalized_html)
    sections = _build_section_map(lines)

    product_name = _extract_product_name(normalized_html, ld_product)
    product_url = _extract_product_url(normalized_html, ld_product)
    sku = _extract_sku(normalized_html, product_url)
    brand = _extract_brand(normalized_html, product_name)
    category_path = _extract_category_path(normalized_html)

    current_price, original_price, discount_text, pricing_meta = _extract_pricing(
        normalized_html,
        product_name,
        product_url,
    )
    rating_value, review_count, review_summary, review_meta = _extract_reviews(
        normalized_html,
        product_name,
        product_url,
        sections,
        lines,
    )

    product_description = _extract_about_description(normalized_html) or _extract_description(ld_product, sections, lines)
    feature_bullets = _extract_structured_feature_bullets(normalized_html) or _extract_feature_bullets(sections, lines)

    detail_pairs = _extract_description_list_pairs(normalized_html, "Details")
    dimension_pairs = _extract_description_list_pairs(normalized_html, "Other Dimensions")

    material = _extract_material_from_pairs(detail_pairs) or _extract_material(lines, sections)
    dimensions = _extract_dimensions_from_pairs(dimension_pairs) or _extract_dimensions(lines, sections)
    overall_dimensions = _extract_pair_value(dimension_pairs, "Overall Dimensions")
    overall_product_weight = _extract_pair_value(dimension_pairs, "Overall Product Weight")
    weight_capacity = _extract_pair_value(detail_pairs, "Weight Capacity")
    upholstery_material = _extract_pair_value(detail_pairs, "Upholstery Material")
    frame_material = _extract_pair_value(detail_pairs, "Frame Material")
    upholstery_color = _extract_pair_value(detail_pairs, "Upholstery Color")
    leg_color_finish = _extract_pair_value(detail_pairs, "Leg Color / Finish")
    variant_info = _extract_variant_info_from_pairs(detail_pairs) or _extract_variant_info(lines, sections)

    main_image_url = _extract_main_image_url(normalized_html, product_name, ld_product)
    more_image_urls = _extract_more_image_urls(normalized_html, product_name, ld_product, main_image_url)

    bundle = DetailFieldBundle(
        sku=sku,
        product_name=product_name,
        brand=brand,
        category_path=category_path,
        current_price=current_price,
        original_price=original_price,
        discount_text=discount_text,
        rating_value=rating_value,
        review_count=review_count,
        product_description=product_description,
        feature_bullets=feature_bullets or None,
        material=material or None,
        dimensions=dimensions or None,
        overall_dimensions=overall_dimensions,
        overall_product_weight=overall_product_weight,
        weight_capacity=weight_capacity,
        upholstery_material=upholstery_material,
        frame_material=frame_material,
        upholstery_color=upholstery_color,
        leg_color_finish=leg_color_finish,
        variant_info=variant_info or None,
        more_image_urls=more_image_urls or None,
        review_summary=review_summary,
        main_image_url=main_image_url,
        product_url=product_url,
    )
    bundle.field_status = _build_field_status(bundle, normalized_html, pricing_meta, review_meta)
    return bundle


def _extract_ld_product(html_text: str) -> dict[str, Any] | None:
    scripts = re.findall(
        r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
        html_text,
        flags=re.IGNORECASE | re.DOTALL,
    )
    for raw_script in scripts:
        candidate = clean_text(unescape(raw_script))
        if not candidate:
            continue
        try:
            payload = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        product = _find_product_object(payload)
        if product:
            return product
    return None


def _find_product_object(payload: Any) -> dict[str, Any] | None:
    if isinstance(payload, dict):
        payload_type = str(payload.get("@type") or "").lower()
        if payload_type == "product":
            return payload
        for key in ("@graph", "mainEntity", "itemListElement"):
            nested = payload.get(key)
            product = _find_product_object(nested)
            if product:
                return product
    if isinstance(payload, list):
        for item in payload:
            product = _find_product_object(item)
            if product:
                return product
    return None


def _extract_visible_lines(html_text: str) -> list[str]:
    parser = _VisibleTextParser()
    parser.feed(html_text)
    parser.close()
    return dedupe_preserve_order(parser.lines())


def _build_section_map(lines: list[str]) -> dict[str, list[str]]:
    sections: dict[str, list[str]] = {key: [] for key in SECTION_ALIASES}
    current_section: str | None = None
    current_count = 0

    for line in lines:
        normalized = _normalize_heading(line)
        matched_section = next((name for name, aliases in SECTION_ALIASES.items() if normalized in aliases), None)
        if matched_section:
            current_section = matched_section
            current_count = 0
            continue
        if current_section is None:
            continue
        if current_count >= 18:
            current_section = None
            continue
        sections[current_section].append(line)
        current_count += 1

    return sections


def _normalize_heading(value: str) -> str:
    normalized = clean_text(value).lower()
    normalized = re.sub(r"\s+", " ", normalized)
    return normalized.strip(" :")


def _extract_product_name(html_text: str, ld_product: dict[str, Any] | None) -> str | None:
    match = re.search(r"<h1[^>]*>([^<]{5,260})</h1>", html_text, flags=re.IGNORECASE | re.DOTALL)
    if match:
        return _clean_inline_text(match.group(1))

    if ld_product:
        name = _clean_inline_text(str(ld_product.get("name") or ""))
        if name:
            return name

    title_match = re.search(r"<title>(.*?)</title>", html_text, flags=re.IGNORECASE | re.DOTALL)
    if not title_match:
        return None
    title = _clean_inline_text(title_match.group(1))
    if not title:
        return None
    if title.endswith(" | Wayfair"):
        title = title[: -len(" | Wayfair")]
    return title or None


def _extract_product_url(html_text: str, ld_product: dict[str, Any] | None) -> str | None:
    for pattern in (
        r'<link[^>]+rel=["\']canonical["\'][^>]+href=["\']([^"\']+)',
        r'<meta[^>]+property=["\']og:url["\'][^>]+content=["\']([^"\']+)',
    ):
        match = re.search(pattern, html_text, flags=re.IGNORECASE | re.DOTALL)
        if match:
            url = _clean_inline_text(match.group(1))
            if url:
                return url.split("?")[0]

    if ld_product:
        url = _clean_inline_text(str(ld_product.get("url") or ""))
        if url:
            return url.split("?")[0]

    json_chunk = _extract_primary_json_chunk(html_text, None)
    if json_chunk:
        match = re.search(r'\\"listingUrl\\":\\"([^\\"]+)\\"', json_chunk)
        if match:
            return _clean_inline_text(match.group(1))
    return None


def _extract_sku(html_text: str, product_url: str | None) -> str | None:
    json_chunk = _extract_primary_json_chunk(html_text, product_url)
    for source in (json_chunk, html_text):
        if not source:
            continue
        for pattern in (
            r'\\"displayListingId\\":\\"([^\\"]+)\\"',
            r'\\"parsedParams\\":\{.*?\\"sku\\":\\"([^\\"]+)\\"',
            r'SKU:\s*([A-Za-z0-9-]+)',
        ):
            match = re.search(pattern, source, flags=re.IGNORECASE | re.DOTALL)
            if match:
                return _clean_inline_text(match.group(1).upper())

    if product_url:
        match = re.search(r'-([A-Za-z]\d+)\.html$', product_url, flags=re.IGNORECASE)
        if match:
            return match.group(1).upper()
    return None


def _extract_brand(html_text: str, product_name: str | None) -> str | None:
    primary_chunk = _extract_primary_dom_chunk(html_text)
    for source in (primary_chunk, html_text):
        if not source:
            continue
        match = re.search(r'href="([^"]*brand/bnd/[^"]+)"[^>]*>\s*(?:<[^>]+>)*\s*([^<]+)', source, flags=re.IGNORECASE | re.DOTALL)
        if match:
            return _normalize_brand(match.group(2))

    json_chunk = _extract_primary_json_chunk(html_text, None)
    if json_chunk:
        match = re.search(r'\\"manufacturer\\":\{.*?\\"name\\":\\"([^\\"]+)\\"', json_chunk, flags=re.DOTALL)
        if match:
            return _normalize_brand(match.group(1))

    if product_name:
        title_match = re.search(r"<title>(.*?)</title>", html_text, flags=re.IGNORECASE | re.DOTALL)
        if title_match:
            title = _clean_inline_text(title_match.group(1))
            title = title.removesuffix(" | Wayfair")
            if title and title.endswith(product_name):
                prefix = title[: -len(product_name)].strip(" -")
                if prefix:
                    return _normalize_brand(prefix)
    return None


def _extract_pricing(html_text: str, product_name: str | None, product_url: str | None) -> tuple[float | None, float | None, str | None, _PricingMeta]:
    primary_chunk = _extract_primary_dom_chunk(html_text)
    json_chunk = _extract_primary_json_chunk(html_text, product_url)
    meta = _PricingMeta(pricing_context_found=bool(primary_chunk or json_chunk))

    current_price = _extract_price_from_dom(primary_chunk, "PRIMARY")
    original_price = _extract_price_from_dom(primary_chunk, "PREVIOUS")
    discount_text = _extract_discount_text(primary_chunk)

    if current_price is None:
        current_price = _extract_price_from_json_chunk(json_chunk, "PRIMARY")
    if original_price is None:
        original_price = _extract_price_from_json_chunk(json_chunk, "PREVIOUS")
    if discount_text is None:
        discount_text = _extract_discount_text(json_chunk)

    if original_price is None:
        has_previous_marker = bool(primary_chunk and 'StandardPricingPrice-PREVIOUS' in primary_chunk)
        has_previous_json = bool(json_chunk and '\\"priceVariation\\":\\"PREVIOUS\\"' in json_chunk)
        meta.original_price_absent = meta.pricing_context_found and not has_previous_marker and not has_previous_json
    if not discount_text:
        empty_percentage_message = bool(json_chunk and '\\"percentageOffMessage\\":\\"\\"' in json_chunk)
        meta.discount_absent = meta.pricing_context_found and empty_percentage_message and original_price is None

    if not discount_text and current_price is not None and original_price is not None and original_price > current_price:
        percentage = round((1 - (current_price / original_price)) * 100)
        if percentage > 0:
            discount_text = f"{percentage}% off"

    return current_price, original_price, discount_text, meta


def _extract_price_from_dom(html_chunk: str | None, variation: str) -> float | None:
    if not html_chunk:
        return None
    match = re.search(
        rf'data-test-id="StandardPricingPrice-{variation}".*?PriceDisplay[^>]*>(\$[^<]+)<',
        html_chunk,
        flags=re.IGNORECASE | re.DOTALL,
    )
    if not match:
        return None
    prices = parse_price_values(match.group(1))
    return prices[0] if prices else None


def _extract_price_from_json_chunk(json_chunk: str | None, variation: str) -> float | None:
    if not json_chunk:
        return None
    match = re.search(
        rf'\\"priceVariation\\":\\"{variation}\\".*?\\"amount\\":\\"([^\\"]+)\\"',
        json_chunk,
        flags=re.DOTALL,
    )
    if not match:
        if variation != "PRIMARY":
            return None
        match = re.search(r'\\"primaryPrice\\":\{.*?\\"amount\\":\\"([^\\"]+)\\"', json_chunk, flags=re.DOTALL)
        if not match:
            return None
    try:
        return float(match.group(1).replace(",", ""))
    except ValueError:
        return None


def _extract_discount_text(source_text: str | None) -> str | None:
    if not source_text:
        return None
    for pattern in (
        r'(\d+%\s+off)',
        r'(save\s+\d+%)',
        r'\\"percentageOffMessage\\":\\"([^\\"]+)\\"',
    ):
        match = re.search(pattern, source_text, flags=re.IGNORECASE)
        if match:
            return _clean_inline_text(match.group(1))
    return None


def _extract_reviews(
    html_text: str,
    product_name: str | None,
    product_url: str | None,
    sections: dict[str, list[str]],
    lines: list[str],
) -> tuple[float | None, int | None, str | None, _ReviewMeta]:
    json_chunk = _extract_primary_json_chunk(html_text, product_url)
    meta = _ReviewMeta(review_context_found=bool(json_chunk))

    if json_chunk:
        match = re.search(r'\\"reviews\\":\{\\"averageRating\\":(\d+(?:\.\d+)?),\\"totalCount\\":(\d+)\}', json_chunk)
        if match:
            average_rating = float(match.group(1))
            total_count = int(match.group(2))
            if total_count == 0:
                meta.reviews_absent = True
                return None, 0, None, meta
            summary = f"Rated {average_rating:.1f} out of 5 from {total_count} reviews"
            return average_rating, total_count, summary, meta

    review_lines = sections.get("reviews", []) + [line for line in lines if "rated " in line.lower() and "stars" in line.lower()]
    cleaned = _normalize_list(review_lines, limit=3)
    if cleaned:
        summary = " | ".join(cleaned[:2])
        rating_match = re.search(r'Rated\s+(\d(?:\.\d+)?)\s+out of 5', summary, flags=re.IGNORECASE)
        count_match = re.search(r'(\d[\d,]*)\s+(?:total votes|reviews?|ratings?)', summary, flags=re.IGNORECASE)
        rating = float(rating_match.group(1)) if rating_match else None
        count = int(count_match.group(1).replace(",", "")) if count_match else None
        return rating, count, summary, meta

    if product_name and product_url:
        meta.reviews_absent = True
    return None, None, None, meta


def _extract_category_path(html_text: str) -> str | None:
    scripts = re.findall(
        r"<script[^>]+type=[\"']application/ld\+json[\"'][^>]*>(.*?)</script>",
        html_text,
        flags=re.IGNORECASE | re.DOTALL,
    )
    for raw_script in scripts:
        candidate = clean_text(unescape(raw_script))
        if not candidate:
            continue
        try:
            payload = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        breadcrumb_names = _find_breadcrumb_names(payload)
        if breadcrumb_names:
            return " > ".join(breadcrumb_names)
    return None


def _find_breadcrumb_names(payload: Any) -> list[str] | None:
    if isinstance(payload, dict):
        payload_type = str(payload.get("@type") or "").lower()
        if payload_type == "breadcrumblist":
            item_list = payload.get("itemListElement")
            if isinstance(item_list, list):
                names: list[str] = []
                for item in item_list:
                    if not isinstance(item, dict):
                        continue
                    node = item.get("item")
                    name = None
                    if isinstance(node, dict):
                        name = _clean_inline_text(str(node.get("name") or ""))
                    elif item.get("name"):
                        name = _clean_inline_text(str(item.get("name") or ""))
                    if name and not name.lower().startswith("sku:"):
                        names.append(name)
                if names:
                    return names
        for key in ("@graph", "mainEntity", "itemListElement"):
            nested = payload.get(key)
            breadcrumb_names = _find_breadcrumb_names(nested)
            if breadcrumb_names:
                return breadcrumb_names
    if isinstance(payload, list):
        for item in payload:
            breadcrumb_names = _find_breadcrumb_names(item)
            if breadcrumb_names:
                return breadcrumb_names
    return None


def _extract_about_description(html_text: str) -> str | None:
    match = re.search(
        r'>About This Product</p></div><div[^>]*>(.*?)</div>',
        html_text,
        flags=re.IGNORECASE | re.DOTALL,
    )
    if not match:
        return None
    return _clean_inline_text(_strip_tags(match.group(1)))


def _extract_description(ld_product: dict[str, Any] | None, sections: dict[str, list[str]], lines: list[str]) -> str | None:
    if ld_product:
        description = clean_text(str(ld_product.get("description") or ""))
        if description:
            return description

    for section_name in ("description", "features"):
        candidates = [_clean_sentence(line) for line in sections.get(section_name, []) if _looks_like_sentence(line)]
        if candidates:
            return " ".join(candidates[:3])

    sentences = [_clean_sentence(line) for line in lines if _looks_like_sentence(line)]
    if sentences:
        return " ".join(sentences[:2])
    return None


def _extract_structured_feature_bullets(html_text: str) -> list[str]:
    match = re.search(r'data-name="FeatureBullets".*?<ul[^>]*>(.*?)</ul>', html_text, flags=re.IGNORECASE | re.DOTALL)
    if not match:
        return []
    bullets = [_clean_inline_text(_strip_tags(item)) for item in re.findall(r'<li[^>]*>(.*?)</li>', match.group(1), flags=re.IGNORECASE | re.DOTALL)]
    return _normalize_list([item for item in bullets if item], limit=10)


def _extract_feature_bullets(sections: dict[str, list[str]], lines: list[str]) -> list[str]:
    feature_lines = sections.get("features", [])
    cleaned = [line for line in feature_lines if _looks_like_feature_bullet(line)]
    if cleaned:
        return _normalize_list(cleaned, limit=10)

    fallback = [line for line in lines if _looks_like_feature_bullet(line)]
    return _normalize_list(fallback, limit=8)


def _extract_pair_value(pairs: list[tuple[str, str]], label: str) -> str | None:
    target = label.strip().lower()
    for key, value in pairs:
        if key.strip().lower() == target:
            return value
    return None


def _extract_description_list_pairs(html_text: str, heading: str) -> list[tuple[str, str]]:
    match = re.search(
        rf'>{re.escape(heading)}</p></div><dl[^>]*>(.*?)</dl>',
        html_text,
        flags=re.IGNORECASE | re.DOTALL,
    )
    if not match:
        return []
    pairs: list[tuple[str, str]] = []
    for key, value in re.findall(r'<dt[^>]*>.*?<div[^>]*>(.*?)</div>.*?</dt>\s*<dd[^>]*>(.*?)</dd>', match.group(1), flags=re.IGNORECASE | re.DOTALL):
        cleaned_key = _clean_inline_text(_strip_tags(key))
        cleaned_value = _clean_inline_text(_strip_tags(value))
        if cleaned_key and cleaned_value:
            pairs.append((cleaned_key, cleaned_value))
    return pairs


def _extract_material_from_pairs(detail_pairs: list[tuple[str, str]]) -> list[str]:
    results = []
    for key, value in detail_pairs:
        lower_key = key.lower()
        if "color" in lower_key or "care instructions" in lower_key:
            continue
        if any(token in lower_key for token in MATERIAL_KEYWORDS):
            results.append(f"{key}: {value}")
    return _normalize_list(results, limit=10)


def _extract_material(lines: list[str], sections: dict[str, list[str]]) -> list[str]:
    candidates = _collect_keyword_lines(sections.get("materials", []) + sections.get("description", []) + lines, MATERIAL_KEYWORDS, 8)
    return _normalize_list(candidates)


def _extract_dimensions_from_pairs(dimension_pairs: list[tuple[str, str]]) -> list[str]:
    results = [f"{key}: {value}" for key, value in dimension_pairs]
    return _normalize_list(results, limit=10)


def _extract_dimensions(lines: list[str], sections: dict[str, list[str]]) -> list[str]:
    source = sections.get("dimensions", []) + sections.get("description", []) + lines
    candidates = []
    for line in source:
        lower = line.lower()
        if any(keyword in lower for keyword in DIMENSION_KEYWORDS) and _contains_measurement(line):
            candidates.append(line)
        elif _looks_like_dimension_compact(line):
            candidates.append(line)
    return _normalize_list(candidates, limit=10)


def _extract_variant_info_from_pairs(detail_pairs: list[tuple[str, str]]) -> list[str]:
    results = []
    for key, value in detail_pairs:
        lower_key = key.lower()
        if "care instructions" in lower_key:
            continue
        if lower_key in DETAIL_VARIANT_KEYS or any(keyword in lower_key for keyword in VARIANT_KEYWORDS):
            results.append(f"{key}: {value}")
    return _normalize_list(results, limit=10)


def _extract_variant_info(lines: list[str], sections: dict[str, list[str]]) -> list[str]:
    candidates = _collect_keyword_lines(sections.get("variants", []) + lines, VARIANT_KEYWORDS, 10)
    return _normalize_list(candidates, limit=10)


def _extract_main_image_url(html_text: str, product_name: str | None, ld_product: dict[str, Any] | None) -> str | None:
    meta_match = re.search(r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\']+)', html_text, flags=re.IGNORECASE | re.DOTALL)
    if meta_match:
        return _clean_inline_text(meta_match.group(1))

    if ld_product:
        image_payload = ld_product.get("image")
        if isinstance(image_payload, list) and image_payload:
            return _clean_inline_text(str(image_payload[0]))
        if image_payload:
            return _clean_inline_text(str(image_payload))

    image_urls = _extract_product_image_urls(html_text, product_name)
    return image_urls[0] if image_urls else None


def _extract_more_image_urls(html_text: str, product_name: str | None, ld_product: dict[str, Any] | None, main_image_url: str | None) -> list[str]:
    image_urls = _extract_product_image_urls(html_text, product_name)
    filtered = [url for url in image_urls if url != main_image_url]
    if filtered:
        return filtered[:12]

    urls: list[str] = []
    if ld_product:
        image_payload = ld_product.get("image")
        if isinstance(image_payload, list):
            urls.extend(str(item) for item in image_payload if item)
    urls.extend(IMAGE_RE.findall(html_text))

    clean_urls = []
    for url in dedupe_preserve_order(clean_text(url) for url in urls if url):
        lower = url.lower()
        if "default_name.jpg" in lower:
            continue
        if any(size_hint in lower for size_hint in ("resize-h36-w36", "resize-h48-w48", "resize-h70-w70", "resize-h72-w72", "resize-h96-w96", "resize-h140-w140")):
            continue
        clean_urls.append(url)
    if main_image_url:
        clean_urls = [url for url in clean_urls if url != main_image_url]
    return clean_urls[:12]


def _extract_product_image_urls(html_text: str, product_name: str | None) -> list[str]:
    if not product_name:
        return []
    escaped_name = re.escape(product_name)
    tag_pattern = re.compile(rf'<img[^>]+alt="{escaped_name}"[^>]*>', flags=re.IGNORECASE)
    seen: set[str] = set()
    urls: list[str] = []
    for tag_match in tag_pattern.finditer(html_text):
        tag = tag_match.group(0)
        src_match = re.search(r'src="([^"]+)"', tag, flags=re.IGNORECASE)
        if not src_match:
            continue
        url = _clean_inline_text(src_match.group(1))
        if not url:
            continue
        lower = url.lower()
        if "resize-h48-w48" in lower or "resize-h96-w96" in lower:
            continue
        identity = "/".join(url.split("/")[-2:])
        if identity in seen:
            continue
        seen.add(identity)
        urls.append(url)
    return urls


def _extract_primary_dom_chunk(html_text: str) -> str | None:
    h1_match = re.search(r"<h1[^>]*>[^<]{5,260}</h1>", html_text, flags=re.IGNORECASE | re.DOTALL)
    if not h1_match:
        return None
    start = max(0, h1_match.start() - 5000)
    about_idx = html_text.find(">About This Product</p>", h1_match.end())
    end = about_idx if about_idx != -1 else min(len(html_text), h1_match.end() + 120000)
    return html_text[start:end]


def _extract_primary_json_chunk(html_text: str, product_url: str | None) -> str | None:
    if product_url:
        anchor = f'\\"listingUrl\\":\\"{product_url}\\"'
        index = html_text.find(anchor)
        if index != -1:
            return html_text[max(0, index - 4000): min(len(html_text), index + 16000)]

    match = re.search(r'\\"displayName\\":\\"([^\\"]+)\\".*?\\"listingUrl\\":\\"([^\\"]+)\\"', html_text, flags=re.DOTALL)
    if not match:
        return None
    index = match.start()
    return html_text[max(0, index - 4000): min(len(html_text), index + 16000)]


def _build_field_status(
    bundle: DetailFieldBundle,
    html_text: str,
    pricing_meta: _PricingMeta,
    review_meta: _ReviewMeta,
) -> dict[str, str]:
    statuses: dict[str, str] = {}
    has_about_section = ">About This Product</p>" in html_text
    has_feature_block = 'data-name="FeatureBullets"' in html_text
    has_detail_block = ">Details</p></div><dl" in html_text
    has_dimension_block = ">Other Dimensions</p></div><dl" in html_text
    has_breadcrumbs = "BreadcrumbList" in html_text
    has_image_context = bool(bundle.main_image_url or bundle.more_image_urls)

    for field_name in CONTENT_FIELDS:
        value = getattr(bundle, field_name)
        if value not in (None, "", []):
            statuses[field_name] = FIELD_STATUS_SUCCESS
            continue

        if field_name == "category_path" and has_breadcrumbs:
            statuses[field_name] = FIELD_STATUS_UNSTABLE
        elif field_name in {"overall_dimensions", "overall_product_weight"} and has_dimension_block:
            statuses[field_name] = FIELD_STATUS_MISSING
        elif field_name in {"weight_capacity", "upholstery_material", "frame_material", "upholstery_color", "leg_color_finish"} and has_detail_block:
            statuses[field_name] = FIELD_STATUS_MISSING
        elif field_name == "original_price" and pricing_meta.original_price_absent:
            statuses[field_name] = FIELD_STATUS_MISSING
        elif field_name == "discount_text" and pricing_meta.discount_absent:
            statuses[field_name] = FIELD_STATUS_MISSING
        elif field_name == "rating_value" and review_meta.reviews_absent:
            statuses[field_name] = FIELD_STATUS_MISSING
        elif field_name == "review_summary" and review_meta.reviews_absent:
            statuses[field_name] = FIELD_STATUS_MISSING
        elif field_name == "product_description" and has_about_section:
            statuses[field_name] = FIELD_STATUS_UNSTABLE
        elif field_name == "feature_bullets" and has_feature_block:
            statuses[field_name] = FIELD_STATUS_UNSTABLE
        elif field_name == "material" and has_detail_block:
            statuses[field_name] = FIELD_STATUS_UNSTABLE
        elif field_name == "dimensions" and has_dimension_block:
            statuses[field_name] = FIELD_STATUS_UNSTABLE
        elif field_name == "variant_info" and has_detail_block:
            statuses[field_name] = FIELD_STATUS_UNSTABLE
        elif field_name in {"main_image_url", "more_image_urls"} and has_image_context:
            statuses[field_name] = FIELD_STATUS_UNSTABLE
        elif field_name == "review_count" and review_meta.review_context_found and review_meta.reviews_absent:
            statuses[field_name] = FIELD_STATUS_SUCCESS
        else:
            statuses[field_name] = FIELD_STATUS_MISSING
    return statuses


def _collect_keyword_lines(lines: list[str], keywords: tuple[str, ...], limit: int) -> list[str]:
    matches: list[str] = []
    for line in lines:
        lower = line.lower()
        if any(keyword in lower for keyword in keywords):
            matches.append(line)
            if len(matches) >= limit:
                break
    return matches


def _contains_measurement(line: str) -> bool:
    lower = line.lower()
    return bool(re.search(r'\b\d+(?:\.\d+)?\s*(?:inches|inch|in\.|"|cm|lbs|lb)\b', lower))


def _looks_like_dimension_compact(line: str) -> bool:
    return bool(re.search(r'\b\d+(?:\.\d+)?"\s*[wdh]\b', line.lower()))


def _looks_like_sentence(line: str) -> bool:
    if len(line) < 40 or len(line) > 320:
        return False
    lower = line.lower()
    if any(lower.startswith(prefix) for prefix in BULLET_NOISE_PREFIXES):
        return False
    if "$" in line:
        return False
    return True


def _clean_sentence(value: str) -> str:
    cleaned = clean_text(value)
    return cleaned.strip(" -")


def _looks_like_feature_bullet(line: str) -> bool:
    cleaned = clean_text(line)
    if len(cleaned) < 12 or len(cleaned) > 200:
        return False
    lower = cleaned.lower()
    if any(lower.startswith(prefix) for prefix in BULLET_NOISE_PREFIXES):
        return False
    if "$" in cleaned or "get it by" in lower or "free delivery" in lower:
        return False
    return True


def _normalize_list(values: list[str], limit: int = 8) -> list[str]:
    normalized = []
    for value in values:
        cleaned = clean_text(value)
        if not cleaned:
            continue
        normalized.append(cleaned)
    return dedupe_preserve_order(normalized)[:limit]


def _strip_tags(fragment: str) -> str:
    stripped = re.sub(r"<br\s*/?>", "\n", fragment, flags=re.IGNORECASE)
    stripped = re.sub(r"<[^>]+>", " ", stripped)
    return clean_text(unescape(stripped)) or ""


def _clean_inline_text(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = clean_text(unescape(value))
    if not cleaned:
        return None
    cleaned = cleaned.replace("Â®", "®").replace("Â™", "™")
    return cleaned


def _normalize_brand(value: str | None) -> str | None:
    cleaned = _clean_inline_text(value)
    if not cleaned:
        return None
    cleaned = cleaned.replace("®", "").replace("™", "").replace("©", "")
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" -")
    return cleaned or None


