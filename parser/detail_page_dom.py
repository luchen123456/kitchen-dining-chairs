from __future__ import annotations

import re
from dataclasses import fields
from typing import Any

from parser.cleaners import (
    absolutize_url,
    clean_text,
    dedupe_preserve_order,
    parse_price_values,
    parse_rating,
    parse_review_count,
    split_lines,
)
from parser.detail_page import (
    DetailFieldBundle,
    _extract_description,
    _extract_dimensions,
    _extract_dimensions_from_pairs,
    _extract_feature_bullets,
    _extract_material,
    _extract_material_from_pairs,
    _normalize_brand,
    _extract_pair_value,
    _extract_variant_info,
    _extract_variant_info_from_pairs,
)

_DETAIL_FIELD_NAMES = tuple(field.name for field in fields(DetailFieldBundle))
_FALLBACK_PRIORITY_FIELDS = {
    "brand",
    "category_path",
    "discount_text",
    "review_count",
    "product_description",
    "more_image_urls",
}
_FALLBACK_FORCE_FIELDS = {
    "rating_value",
    "review_summary",
}
_DEFAULT_SECTION_ALIASES = {
    "description": ["description", "product overview", "about this product", "details"],
    "features": ["features", "highlights", "why you'll love it", "key features", "what's included"],
    "dimensions": ["dimensions", "weights & dimensions", "measurements", "size", "other dimensions"],
    "materials": ["materials", "material"],
    "variants": ["options", "color", "fabric", "finish", "size"],
    "reviews": ["what customers are saying", "customers say", "reviews", "ratings & reviews"],
}


async def extract_detail_fields_from_page(page: Any, product_url: str | None = None) -> DetailFieldBundle:
    payload = await page.evaluate(
        """
        ({ productUrl: inputProductUrl, sectionAliases }) => {
          const normalize = (value) => {
            if (value == null) return "";
            return String(value).replace(/\\u00a0/g, " ").replace(/\\s+/g, " ").trim();
          };
          const unique = (values, limit = 40) => {
            const results = [];
            const seen = new Set();
            for (const raw of values || []) {
              const cleaned = normalize(raw);
              if (!cleaned || seen.has(cleaned)) continue;
              seen.add(cleaned);
              results.push(cleaned);
              if (results.length >= limit) break;
            }
            return results;
          };
          const textOf = (node) => {
            if (!node) return "";
            return String(node.innerText || node.textContent || "")
              .replace(/\\u00a0/g, " ")
              .trim();
          };
          const metaContent = (selector) => {
            const node = document.querySelector(selector);
            return normalize(node ? node.getAttribute("content") : "");
          };
          const parseJson = (raw) => {
            try {
              return JSON.parse(raw);
            } catch (error) {
              return null;
            }
          };
          const findObjectByType = (payload, targetType) => {
            if (!payload) return null;
            if (Array.isArray(payload)) {
              for (const item of payload) {
                const found = findObjectByType(item, targetType);
                if (found) return found;
              }
              return null;
            }
            if (typeof payload !== "object") return null;
            const payloadType = normalize(payload["@type"]).toLowerCase();
            if (payloadType === targetType) return payload;
            for (const key of ["@graph", "mainEntity", "itemListElement"]) {
              const found = findObjectByType(payload[key], targetType);
              if (found) return found;
            }
            return null;
          };
          const extractJsonLd = () => {
            let product = null;
            let breadcrumbNames = [];
            const scripts = Array.from(
              document.querySelectorAll('script[type="application/ld+json"]')
            );
            for (const script of scripts) {
              const parsed = parseJson(script.textContent || "");
              if (!parsed) continue;
              if (!product) {
                product = findObjectByType(parsed, "product");
              }
              if (!breadcrumbNames.length) {
                const breadcrumb = findObjectByType(parsed, "breadcrumblist");
                if (breadcrumb && Array.isArray(breadcrumb.itemListElement)) {
                  breadcrumbNames = unique(
                    breadcrumb.itemListElement
                      .map((item) => {
                        if (!item || typeof item !== "object") return "";
                        if (item.item && typeof item.item === "object") {
                          return item.item.name;
                        }
                        return item.name;
                      })
                      .filter(Boolean),
                    12
                  );
                }
              }
            }
            return { product, breadcrumbNames };
          };
          const extractDlSections = () => {
            const results = [];
            const findHeading = (node) => {
              let current = node;
              for (let depth = 0; depth < 4 && current; depth += 1) {
                let prev = current.previousElementSibling;
                while (prev) {
                  const text = textOf(prev);
                  if (text && text.length <= 120) return text;
                  prev = prev.previousElementSibling;
                }
                current = current.parentElement;
              }
              return "";
            };
            for (const dl of Array.from(document.querySelectorAll("dl"))) {
              const pairs = [];
              const children = Array.from(dl.children || []);
              for (let i = 0; i < children.length; i += 1) {
                const child = children[i];
                if (!child || child.tagName !== "DT") continue;
                let sibling = child.nextElementSibling;
                while (sibling && sibling.tagName !== "DD") {
                  sibling = sibling.nextElementSibling;
                }
                const label = textOf(child);
                const value = textOf(sibling);
                if (label && value) {
                  pairs.push({ label, value });
                }
              }
              if (pairs.length) {
                results.push({ heading: findHeading(dl), pairs });
              }
            }
            return results;
          };
          const sectionNodes = Array.from(
            document.querySelectorAll("h1,h2,h3,h4,h5,h6,p,span,div,button,strong")
          );
          const flattenLines = (text, limit = 18) =>
            unique(
              String(text || "")
                .split(/\\n+/)
                .map((line) => normalize(line))
                .filter(Boolean),
              limit
            );
          const extractSectionLines = (aliases, limit = 18) => {
            const normalizedAliases = new Set((aliases || []).map((item) => normalize(item).toLowerCase()));
            for (const node of sectionNodes) {
              const heading = normalize(textOf(node)).toLowerCase();
              if (!heading || !normalizedAliases.has(heading)) continue;
              const lines = [];
              let sibling = node.nextElementSibling;
              let steps = 0;
              while (sibling && steps < 3 && lines.length < limit) {
                lines.push(...flattenLines(textOf(sibling), limit));
                sibling = sibling.nextElementSibling;
                steps += 1;
              }
              if (!lines.length && node.parentElement) {
                sibling = node.parentElement.nextElementSibling;
                steps = 0;
                while (sibling && steps < 2 && lines.length < limit) {
                  lines.push(...flattenLines(textOf(sibling), limit));
                  sibling = sibling.nextElementSibling;
                  steps += 1;
                }
              }
              if (lines.length) {
                return unique(lines, limit);
              }
            }
            return [];
          };
          const extractFeatureBullets = () => {
            const bullets = [];
            const containers = Array.from(document.querySelectorAll('[data-name="FeatureBullets"], [data-testid="FeatureBullets"]'));
            for (const container of containers) {
              const items = Array.from(container.querySelectorAll("li"));
              for (const item of items) {
                bullets.push(textOf(item));
              }
            }
            if (bullets.length) return unique(bullets, 12);
            const fromSection = extractSectionLines(sectionAliases.features, 12);
            return unique(fromSection, 12);
          };
          const collectTexts = (elements, predicate, limit = 20) => {
            const values = [];
            for (const node of elements) {
              const text = textOf(node);
              if (!text) continue;
              if (predicate(text, node)) {
                values.push(text);
              }
              if (values.length >= limit) break;
            }
            return unique(values, limit);
          };
          const allTextNodes = Array.from(document.querySelectorAll("a,button,span,div,p,strong"));
          const jsonLd = extractJsonLd();
          const productName = textOf(document.querySelector("h1"));
          const breadcrumbTexts = unique(
            Array.from(document.querySelectorAll('nav[aria-label*="breadcrumb" i] a, nav[aria-label*="breadcrumb" i] span, ol[aria-label*="breadcrumb" i] a, ol[aria-label*="breadcrumb" i] span'))
              .map((node) => textOf(node))
              .filter(Boolean),
            12
          );
          const images = [];
          for (const node of Array.from(document.querySelectorAll("img"))) {
            const url = normalize(node.currentSrc || node.getAttribute("src") || node.getAttribute("data-src") || "");
            const alt = normalize(node.getAttribute("alt"));
            if (!url) continue;
            images.push({ url, alt });
            if (images.length >= 40) break;
          }
          const ratingTexts = collectTexts(
            Array.from(document.querySelectorAll("[aria-label], [title], [data-test-id], [data-testid]")),
            (text, node) => {
              const aria = normalize(node.getAttribute && node.getAttribute("aria-label"));
              const title = normalize(node.getAttribute && node.getAttribute("title"));
              return /out of 5/i.test(text) || /out of 5/i.test(aria) || /out of 5/i.test(title);
            },
            12
          );
          const reviewTexts = collectTexts(
            allTextNodes,
            (text) => /Rated\\s+\\d(?:\\.\\d+)?\\s+out of 5|\\b\\d[\\d,]*\\s+(?:reviews?|ratings?|total votes)\\b/i.test(text),
            20
          );
          const discountTexts = collectTexts(
            allTextNodes,
            (text) => /%\\s*off|save\\s+\\$|you save/i.test(text),
            12
          );
          const brandLink = document.querySelector('a[href*="/brand/bnd/"]');
          const canonicalUrl = normalize(
            (document.querySelector('link[rel="canonical"]') || {}).href || ""
          );
          return {
            title: normalize(document.title || ""),
            locationHref: normalize(window.location ? window.location.href : ""),
            canonicalUrl,
            ogUrl: metaContent('meta[property="og:url"]'),
            ogImage: metaContent('meta[property="og:image"]'),
            productName,
            brandText: textOf(brandLink),
            bodyText: document.body ? document.body.innerText || "" : "",
            primaryPriceText: textOf(document.querySelector('[data-test-id="StandardPricingPrice-PRIMARY"], [data-testid="StandardPricingPrice-PRIMARY"]')),
            previousPriceText: textOf(document.querySelector('[data-test-id="StandardPricingPrice-PREVIOUS"], [data-testid="StandardPricingPrice-PREVIOUS"]')),
            discountTexts,
            ratingTexts,
            reviewTexts,
            descriptionLines: extractSectionLines(sectionAliases.description, 18),
            featureBullets: extractFeatureBullets(),
            materialLines: extractSectionLines(sectionAliases.materials, 12),
            dimensionLines: extractSectionLines(sectionAliases.dimensions, 12),
            variantLines: extractSectionLines(sectionAliases.variants, 12),
            reviewLines: extractSectionLines(sectionAliases.reviews, 12),
            breadcrumbTexts,
            images,
            dlSections: extractDlSections(),
            ldProduct: jsonLd.product
              ? {
                  name: normalize(jsonLd.product.name),
                  url: normalize(jsonLd.product.url),
                  description: normalize(jsonLd.product.description),
                  sku: normalize(jsonLd.product.sku || jsonLd.product.mpn),
                  brandName:
                    normalize(
                      jsonLd.product.brand && typeof jsonLd.product.brand === "object"
                        ? jsonLd.product.brand.name
                        : jsonLd.product.brand
                    ),
                  imageUrls: Array.isArray(jsonLd.product.image)
                    ? unique(jsonLd.product.image.map((item) => normalize(item)), 20)
                    : unique([normalize(jsonLd.product.image)], 20),
                  ratingValue: normalize(
                    jsonLd.product.aggregateRating &&
                      jsonLd.product.aggregateRating.ratingValue
                  ),
                  reviewCount: normalize(
                    jsonLd.product.aggregateRating &&
                      (jsonLd.product.aggregateRating.reviewCount ||
                        jsonLd.product.aggregateRating.ratingCount)
                  ),
                }
              : null,
            ldBreadcrumbNames: jsonLd.breadcrumbNames,
            requestedProductUrl: normalize(inputProductUrl || ""),
          };
        }
        """,
        {
            "productUrl": product_url,
            "sectionAliases": _DEFAULT_SECTION_ALIASES,
        },
    )
    return _bundle_from_dom_payload(payload, product_url)


def merge_detail_bundles(primary: DetailFieldBundle, fallback: DetailFieldBundle) -> DetailFieldBundle:
    merged: dict[str, Any] = {}
    for field_name in _DETAIL_FIELD_NAMES:
        primary_value = getattr(primary, field_name, None)
        fallback_value = getattr(fallback, field_name, None)
        if field_name in _FALLBACK_FORCE_FIELDS:
            merged[field_name] = fallback_value
        elif field_name in _FALLBACK_PRIORITY_FIELDS and _has_value(fallback_value):
            merged[field_name] = fallback_value
        elif _has_value(primary_value):
            merged[field_name] = primary_value
        else:
            merged[field_name] = fallback_value
    return DetailFieldBundle(**merged)


def _bundle_from_dom_payload(payload: dict[str, Any] | None, product_url: str | None) -> DetailFieldBundle:
    payload = payload or {}
    ld_product = payload.get("ldProduct") or {}
    body_lines = split_lines(payload.get("bodyText"))
    sections = {
        "description": _normalize_list(payload.get("descriptionLines")),
        "features": _normalize_list(payload.get("featureBullets")),
        "materials": _normalize_list(payload.get("materialLines")),
        "dimensions": _normalize_list(payload.get("dimensionLines")),
        "variants": _normalize_list(payload.get("variantLines")),
        "reviews": _normalize_list(payload.get("reviewLines")),
    }
    detail_pairs = _pairs_for_heading(payload.get("dlSections"), ("details",))
    dimension_pairs = _pairs_for_heading(payload.get("dlSections"), ("other dimensions", "dimensions"))

    resolved_product_url = _normalize_product_url(
        _pick_text(
            payload.get("canonicalUrl"),
            payload.get("ogUrl"),
            ld_product.get("url"),
            payload.get("requestedProductUrl"),
            payload.get("locationHref"),
            product_url,
        )
    )
    product_name = _pick_text(payload.get("productName"), ld_product.get("name"), _title_without_wayfair(payload.get("title")))
    brand = _normalize_brand(
        _pick_text(
            ld_product.get("brandName"),
            _brand_from_title(payload.get("title"), product_name),
            payload.get("brandText"),
        )
    )
    current_price = _pick_price(payload.get("primaryPriceText"))
    original_price = _pick_price(payload.get("previousPriceText"))
    discount_text = _pick_discount_text(payload.get("discountTexts"))
    if not discount_text and current_price is not None and original_price is not None and original_price > current_price:
        percentage = round((1 - (current_price / original_price)) * 100)
        if percentage > 0:
            discount_text = f"{percentage}% off"

    rating_value = _pick_rating(payload.get("ratingTexts"), payload.get("reviewTexts"), ld_product.get("ratingValue"))
    review_count = _pick_review_count(payload.get("reviewTexts"), payload.get("ratingTexts"), ld_product.get("reviewCount"))
    review_summary = _pick_review_summary(payload.get("reviewLines"), payload.get("reviewTexts"))
    product_description = _pick_text(
        _join_sentences(sections.get("description")),
        ld_product.get("description"),
        _extract_description(ld_product or None, sections, body_lines),
    )
    feature_bullets = _normalize_list(
        payload.get("featureBullets")
    ) or _extract_feature_bullets(sections, body_lines)

    material = _extract_material_from_pairs(detail_pairs) or _extract_material(body_lines, sections)
    dimensions = _extract_dimensions_from_pairs(dimension_pairs) or _extract_dimensions(body_lines, sections)
    overall_dimensions = _extract_pair_value(dimension_pairs, "Overall Dimensions")
    overall_product_weight = _extract_pair_value(dimension_pairs, "Overall Product Weight")
    weight_capacity = _extract_pair_value(detail_pairs, "Weight Capacity")
    upholstery_material = _extract_pair_value(detail_pairs, "Upholstery Material")
    frame_material = _extract_pair_value(detail_pairs, "Frame Material")
    upholstery_color = _extract_pair_value(detail_pairs, "Upholstery Color")
    leg_color_finish = _extract_pair_value(detail_pairs, "Leg Color / Finish")
    variant_info = _extract_variant_info_from_pairs(detail_pairs) or _extract_variant_info(body_lines, sections)

    image_urls = _normalize_image_urls(payload.get("images"), ld_product.get("imageUrls"))
    main_image_url = _pick_text(payload.get("ogImage"), image_urls[0] if image_urls else None)
    more_image_urls = [url for url in image_urls if url != main_image_url]

    category_path = _build_category_path(payload.get("ldBreadcrumbNames"), payload.get("breadcrumbTexts"))
    sku = _extract_sku(
        payload.get("bodyText"),
        resolved_product_url,
        ld_product.get("sku"),
        product_name,
    )

    return DetailFieldBundle(
        sku=sku,
        product_name=product_name,
        brand=brand,
        current_price=current_price,
        original_price=original_price,
        discount_text=discount_text,
        rating_value=rating_value,
        review_count=review_count,
        category_path=category_path,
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
        product_url=resolved_product_url,
        field_status=None,
    )


def _pairs_for_heading(raw_sections: Any, headings: tuple[str, ...]) -> list[tuple[str, str]]:
    normalized_targets = {clean_text(heading.lower()) for heading in headings if heading}
    for section in raw_sections or []:
        heading = clean_text(str((section or {}).get("heading") or "").lower())
        if heading not in normalized_targets:
            continue
        return _normalize_pairs((section or {}).get("pairs"))

    merged_pairs: list[tuple[str, str]] = []
    for section in raw_sections or []:
        merged_pairs.extend(_normalize_pairs((section or {}).get("pairs")))
    return merged_pairs


def _normalize_pairs(raw_pairs: Any) -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = []
    for pair in raw_pairs or []:
        label = clean_text(str((pair or {}).get("label") or ""))
        value = clean_text(str((pair or {}).get("value") or ""))
        if label and value:
            pairs.append((label, value))
    return pairs


def _normalize_list(values: Any) -> list[str]:
    items = []
    for value in values or []:
        cleaned = clean_text(str(value))
        if cleaned:
            items.append(cleaned)
    return dedupe_preserve_order(items)


def _normalize_image_urls(raw_images: Any, ld_image_urls: Any) -> list[str]:
    urls: list[str] = []
    for item in raw_images or []:
        candidate = item.get("url") if isinstance(item, dict) else item
        normalized = absolutize_url(clean_text(str(candidate or "")))
        if not normalized:
            continue
        lower = normalized.lower()
        if "default_name.jpg" in lower:
            continue
        if any(size_hint in lower for size_hint in ("resize-h36-w36", "resize-h48-w48", "resize-h70-w70", "resize-h72-w72", "resize-h96-w96", "resize-h140-w140")):
            continue
        urls.append(normalized)
    for candidate in ld_image_urls or []:
        normalized = absolutize_url(clean_text(str(candidate or "")))
        if normalized:
            urls.append(normalized)
    return dedupe_preserve_order(urls)


def _normalize_product_url(value: str | None) -> str | None:
    cleaned = clean_text(value)
    if not cleaned:
        return None
    cleaned = absolutize_url(cleaned)
    return cleaned.split("?", 1)[0] if cleaned else None


def _title_without_wayfair(value: Any) -> str | None:
    cleaned = clean_text(str(value or ""))
    if not cleaned:
        return None
    if cleaned.endswith(" | Wayfair"):
        cleaned = cleaned[: -len(" | Wayfair")]
    return clean_text(cleaned)


def _brand_from_title(title: Any, product_name: Any) -> str | None:
    cleaned_title = _title_without_wayfair(title)
    cleaned_product_name = clean_text(str(product_name or ""))
    if not cleaned_title or not cleaned_product_name:
        return None
    if cleaned_title.endswith(cleaned_product_name):
        prefix = cleaned_title[: -len(cleaned_product_name)].strip(" -")
        return clean_text(prefix)
    return None


def _pick_text(*values: Any) -> str | None:
    for value in values:
        cleaned = clean_text(str(value or ""))
        if cleaned:
            return cleaned
    return None


def _pick_price(value: Any) -> float | None:
    prices = parse_price_values(clean_text(str(value or "")))
    return prices[0] if prices else None


def _pick_discount_text(values: Any) -> str | None:
    for value in values or []:
        cleaned = clean_text(str(value or ""))
        if cleaned and ("% off" in cleaned.lower() or cleaned.lower().startswith("save ") or "you save" in cleaned.lower()):
            return cleaned
    return None


def _pick_rating(*value_groups: Any) -> float | None:
    for group in value_groups:
        if isinstance(group, (list, tuple)):
            for value in group:
                parsed = parse_rating(clean_text(str(value or "")))
                if parsed is not None:
                    return parsed
            continue
        if group is None:
            continue
        parsed = parse_rating(clean_text(str(group or "")))
        if parsed is not None:
            return parsed
    return None


def _pick_review_count(*value_groups: Any) -> int | None:
    for group in value_groups:
        if isinstance(group, (list, tuple)):
            for value in group:
                parsed = parse_review_count(clean_text(str(value or "")))
                if parsed is not None:
                    return parsed
            continue
        if group is None:
            continue
        parsed = parse_review_count(clean_text(str(group or "")))
        if parsed is not None:
            return parsed
    return None


def _pick_review_summary(section_lines: Any, review_texts: Any) -> str | None:
    review_lines = _normalize_list(section_lines)
    if review_lines:
        return " ".join(review_lines[:2])
    for value in review_texts or []:
        cleaned = clean_text(str(value or ""))
        if cleaned and ("out of 5" in cleaned.lower() or "reviews" in cleaned.lower()):
            return cleaned
    return None


def _join_sentences(lines: Any) -> str | None:
    cleaned_lines = _normalize_list(lines)
    if not cleaned_lines:
        return None
    return " ".join(cleaned_lines[:3])


def _build_category_path(*candidates: Any) -> str | None:
    for candidate in candidates:
        items = _normalize_list(candidate)
        if items:
            filtered = [
                item
                for item in items
                if not item.lower().startswith("sku:")
                and item not in {"/", ">", "|"}
            ]
            if filtered:
                return " > ".join(filtered)
    return None


def _extract_sku(body_text: Any, product_url: str | None, ld_sku: Any, product_name: Any) -> str | None:
    explicit = clean_text(str(ld_sku or ""))
    if explicit:
        return explicit.upper()

    body = str(body_text or "")
    for pattern in (
        r"SKU:\s*([A-Za-z0-9-]+)",
        r"\b([A-Z]+\d{5,})\b",
    ):
        match = re.search(pattern, body, flags=re.IGNORECASE)
        if match:
            return clean_text(match.group(1)).upper()

    url_match = re.search(r"-([A-Za-z]+\d+)\.html", str(product_url or ""), flags=re.IGNORECASE)
    if url_match:
        return url_match.group(1).upper()

    if product_name:
        match = re.search(r"\(([A-Za-z]+\d+)\)$", str(product_name))
        if match:
            return match.group(1).upper()
    return None


def _has_value(value: Any) -> bool:
    return value not in (None, "", [])
