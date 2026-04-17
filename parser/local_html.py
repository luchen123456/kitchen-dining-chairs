from __future__ import annotations

from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import Any
from urllib.parse import parse_qs, urlparse

from parser.cleaners import clean_text, dedupe_preserve_order

BROWSE_GRID_TEST_ID = "Browse-Grid"
CARD_WRAPPER_TEST_ID = "CardWrapper"
NAME_TEST_ID = "ListingCard-ListingCardName-Text"
NAME_DATA_NAME_ID = "ListingCardName"
BRAND_DATA_NAME_ID = "ListingCardManufacturer"
REVIEW_LABEL_NAME_ID = "ListingCardReviewStars-a11yLabel"
REVIEW_RATING_NAME_ID = "ListingCardReviewStars-rating"
REVIEW_COUNT_NAME_ID = "ListingCardReviewStars-reviewCount"
VARIANT_SELECTED_NAME_ID = "ListingCardSelectedChoices"
VARIANT_COUNT_TEST_ID = "ListingCard-ListingCardAvailableChoices-PreviewMessage"
SPEED_BADGE_TEST_ID = "SpeedBadge"
ESTIMATED_ARRIVAL_TEST_ID = "EstimatedArrivalMessage"
SHIPPING_PLAIN_NAME_ID = "ShippingWidgetPlainText"
SHIPPING_ARRIVAL_DATA_NAME_ID = "ShippingWidgetEstimatedArrival"
LEAD_IMAGE_TEST_IDS = {"ListingCard-ListingCardImageCarousel-LeadImage"}
LEAD_IMAGE_NAME_IDS = {"ListingCardImageCarouselLeadImage", "ListingLeadImage"}
LEAD_IMAGE_ENZYME_IDS = {"ListingLeadImage-Image"}
PRODUCT_HREF_MARKERS = ("/pdp/", "redir_sku=")
SKIP_CAPTURE_TAGS = {"script", "style", "svg", "path", "button", "form", "input", "noscript", "iframe", "title"}
DISCOUNT_BADGE_SUFFIXES = ("% off",)
SPONSORED_NODE_MARKERS = ("DisplaySponsoredShopListingCollectionItem", "SponsoredListingCollectionItem")
# Some saved list pages omit the primary price node for valid cards, so keep cards with the core identity fields and let downstream parsing fill price when possible.
STANDARD_CARD_REQUIRED_FIELDS = ("product_name", "href", "main_image_url")
CAPTURE_FIELD_RULES = (
    ("product_name", lambda attrs: attrs.get("data-test-id") == NAME_TEST_ID or attrs.get("data-name-id") == NAME_DATA_NAME_ID),
    ("brand_text", lambda attrs: attrs.get("data-name-id") == BRAND_DATA_NAME_ID),
    (
        "rating_text",
        lambda attrs: attrs.get("data-name-id") in {REVIEW_LABEL_NAME_ID, REVIEW_RATING_NAME_ID},
    ),
    ("review_text", lambda attrs: attrs.get("data-name-id") == REVIEW_COUNT_NAME_ID),
    ("variant_selected_text", lambda attrs: attrs.get("data-name-id") == VARIANT_SELECTED_NAME_ID),
    ("variant_count_text", lambda attrs: attrs.get("data-test-id") == VARIANT_COUNT_TEST_ID),
    (
        "estimated_arrival_text",
        lambda attrs: attrs.get("data-test-id") == ESTIMATED_ARRIVAL_TEST_ID
        or attrs.get("data-enzyme-id") == ESTIMATED_ARRIVAL_TEST_ID
        or attrs.get("data-name-id") == SHIPPING_ARRIVAL_DATA_NAME_ID,
    ),
    (
        "speed_badge_text",
        lambda attrs: attrs.get("data-test-id") == SPEED_BADGE_TEST_ID or attrs.get("data-enzyme-id") == SPEED_BADGE_TEST_ID,
    ),
    ("shipping_text", lambda attrs: attrs.get("data-name-id") == SHIPPING_PLAIN_NAME_ID),
    ("current_price_text", lambda attrs: attrs.get("data-test-id") == "StandardPricingPrice-PRIMARY"),
    ("original_price_text", lambda attrs: attrs.get("data-test-id") == "StandardPricingPrice-PREVIOUS"),
    ("badge_text", lambda attrs: attrs.get("data-hb-id") == "Badge"),
    ("sponsored_tag_text", lambda attrs: attrs.get("data-testid") == "sponsored-tag"),
)


def extract_raw_cards_from_html(html_text: str) -> list[dict[str, Any]]:
    parser = _WayfairCardHTMLParser()
    parser.feed(html_text)
    parser.close()
    parser.finalize_open_cards()
    return parser.cards


@dataclass(slots=True)
class _RawCardBuffer:
    href: str | None = None
    product_name: str | None = None
    brand_text: str | None = None
    rating_text: str | None = None
    review_text: str | None = None
    current_price_text: str | None = None
    original_price_text: str | None = None
    variant_selected_text: str | None = None
    variant_count_text: str | None = None
    speed_badge_text: str | None = None
    shipping_text: str | None = None
    estimated_arrival_text: str | None = None
    main_image_url: str | None = None
    badge_texts: list[str] = field(default_factory=list)
    node_ids: list[str] = field(default_factory=list)
    saw_sponsored_tag: bool = False

    def add_field_text(self, field_name: str, value: str | None) -> None:
        cleaned = clean_text(value)
        if not cleaned:
            return

        if field_name == "badge_text":
            if cleaned not in self.badge_texts:
                self.badge_texts.append(cleaned)
            return

        if field_name == "sponsored_tag_text":
            self.saw_sponsored_tag = True
            return

        current_value = getattr(self, field_name)
        if current_value:
            if cleaned == current_value or cleaned in current_value:
                return
            if current_value in cleaned:
                setattr(self, field_name, cleaned)
                return
            merged = clean_text(f"{current_value} {cleaned}")
            setattr(self, field_name, merged or current_value)
            return

        setattr(self, field_name, cleaned)

    def set_href(self, href: str | None) -> None:
        cleaned = clean_text(href)
        if not _looks_like_product_href(cleaned):
            return
        if not self.href or (_is_ad_product_href(self.href) and not _is_ad_product_href(cleaned)):
            self.href = cleaned

    def set_main_image_url(self, url: str | None) -> None:
        cleaned = clean_text(url)
        if cleaned and not self.main_image_url:
            self.main_image_url = cleaned

    def add_node_id(self, value: str | None) -> None:
        cleaned = clean_text(value)
        if cleaned and cleaned not in self.node_ids:
            self.node_ids.append(cleaned)

    def is_sponsored(self) -> bool:
        if self.saw_sponsored_tag:
            return True
        if any(marker in node_id for node_id in self.node_ids for marker in SPONSORED_NODE_MARKERS):
            return True
        if _is_ad_product_href(self.href):
            return True
        return False

    def is_standard(self) -> bool:
        return all(getattr(self, field_name) for field_name in STANDARD_CARD_REQUIRED_FIELDS)

    def build_text_lines(self) -> list[str]:
        lines: list[str] = []
        if self.product_name:
            lines.append(self.product_name)
        if self.brand_text:
            lines.append(self.brand_text)
        if self.variant_selected_text:
            lines.append(self.variant_selected_text)
        if self.variant_count_text:
            lines.append(self.variant_count_text)
        discount_badge = _pick_discount_badge(self.badge_texts)
        if discount_badge:
            lines.append(discount_badge)
        if self.rating_text:
            lines.append(self.rating_text)
        if self.review_text and (not self.rating_text or self.review_text not in self.rating_text):
            lines.append(self.review_text)
        if self.current_price_text:
            lines.append(self.current_price_text)
        if self.original_price_text:
            lines.append(self.original_price_text)
        if self.shipping_text:
            lines.append(self.shipping_text)
        if self.speed_badge_text and self.speed_badge_text != self.shipping_text:
            lines.append(self.speed_badge_text)
        if self.estimated_arrival_text:
            lines.append(self.estimated_arrival_text)
        return dedupe_preserve_order([line for line in lines if line])

    def to_raw_card(self) -> dict[str, Any] | None:
        if not self.is_standard():
            return None
        return {
            "href": self.href or "",
            "anchor_text": self.product_name or "",
            "text": "\n".join(self.build_text_lines()),
            "is_sponsored": self.is_sponsored(),
            "product_name": self.product_name or "",
            "brand_text": self.brand_text or "",
            "rating_text": self.rating_text or "",
            "review_text": self.review_text or "",
            "current_price_text": self.current_price_text or "",
            "original_price_text": self.original_price_text or "",
            "variant_selected_text": self.variant_selected_text or "",
            "variant_count_text": self.variant_count_text or "",
            "speed_badge_text": self.speed_badge_text or "",
            "shipping_text": self.shipping_text or "",
            "estimated_arrival_text": self.estimated_arrival_text or "",
            "main_image_url": self.main_image_url or "",
            "discount_badge_text": _pick_discount_badge(self.badge_texts) or "",
        }


class _WayfairCardHTMLParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.cards: list[dict[str, Any]] = []
        self._element_stack: list[tuple[str, dict[str, str], str | None]] = []
        self._card_stack: list[_RawCardBuffer] = []
        self._skip_depth = 0
        self._browse_grid_depth = 0

    def handle_starttag(self, tag: str, attrs) -> None:
        attrs_dict = {name: value or "" for name, value in attrs}
        capture_field = _match_capture_field(attrs_dict)
        self._element_stack.append((tag, attrs_dict, capture_field))

        if tag in SKIP_CAPTURE_TAGS:
            self._skip_depth += 1

        if attrs_dict.get("data-test-id") == BROWSE_GRID_TEST_ID:
            self._browse_grid_depth += 1

        if attrs_dict.get("data-test-id") == CARD_WRAPPER_TEST_ID and self._browse_grid_depth > 0:
            self._card_stack.append(_RawCardBuffer())

        if not self._card_stack:
            return

        current_card = self._card_stack[-1]
        current_card.add_node_id(attrs_dict.get("data-node-id"))

        if attrs_dict.get("data-testid") == "sponsored-tag":
            current_card.saw_sponsored_tag = True

        if tag == "a":
            current_card.set_href(attrs_dict.get("href", ""))
            aria_label = clean_text(attrs_dict.get("aria-label"))
            if aria_label and _looks_like_name_text(aria_label):
                current_card.add_field_text("product_name", aria_label)
            return

        if tag == "img" and _is_lead_image_tag(attrs_dict):
            current_card.set_main_image_url(attrs_dict.get("src") or _pick_first_src_from_srcset(attrs_dict.get("srcset")))
            alt_text = clean_text(attrs_dict.get("alt"))
            if alt_text and _looks_like_name_text(alt_text) and not current_card.product_name:
                current_card.add_field_text("product_name", alt_text)

    def handle_startendtag(self, tag: str, attrs) -> None:
        self.handle_starttag(tag, attrs)
        self.handle_endtag(tag)

    def handle_endtag(self, tag: str) -> None:
        while self._element_stack:
            popped_tag, popped_attrs, _ = self._element_stack.pop()

            if popped_tag in SKIP_CAPTURE_TAGS and self._skip_depth > 0:
                self._skip_depth -= 1

            if popped_attrs.get("data-test-id") == CARD_WRAPPER_TEST_ID and self._card_stack:
                self._finalize_current_card()

            if popped_attrs.get("data-test-id") == BROWSE_GRID_TEST_ID and self._browse_grid_depth > 0:
                self._browse_grid_depth -= 1

            if popped_tag == tag:
                break

    def handle_data(self, data: str) -> None:
        if not self._card_stack or self._skip_depth > 0:
            return

        text = clean_text(data)
        if not text:
            return

        field_name = self._active_capture_field()
        if not field_name:
            return

        self._card_stack[-1].add_field_text(field_name, text)

    def finalize_open_cards(self) -> None:
        while self._card_stack:
            self._finalize_current_card()

    def _finalize_current_card(self) -> None:
        if not self._card_stack:
            return
        raw_card = self._card_stack.pop().to_raw_card()
        if raw_card:
            self.cards.append(raw_card)

    def _active_capture_field(self) -> str | None:
        for _, _, capture_field in reversed(self._element_stack):
            if capture_field:
                return capture_field
        return None


def _match_capture_field(attrs: dict[str, str]) -> str | None:
    for field_name, matcher in CAPTURE_FIELD_RULES:
        if matcher(attrs):
            return field_name
    return None


def _looks_like_product_href(href: str | None) -> bool:
    if not href:
        return False
    return any(marker in href for marker in PRODUCT_HREF_MARKERS)


def _is_ad_product_href(href: str | None) -> bool:
    if not href:
        return False
    query = parse_qs(urlparse(href).query)
    return "adTypeId" in query or "auctionId" in query


def _looks_like_name_text(value: str | None) -> bool:
    if not value:
        return False
    lower = value.lower()
    if lower.startswith(("by ", "save item to", "sponsored", "wayfair verified", "banner background image")):
        return False
    return len(value) >= 6


def _pick_discount_badge(values: list[str]) -> str | None:
    for value in values:
        lower = value.lower()
        if lower.endswith(DISCOUNT_BADGE_SUFFIXES):
            return value
        if lower == "sale":
            return value
    return None


def _is_lead_image_tag(attrs: dict[str, str]) -> bool:
    return (
        attrs.get("data-test-id") in LEAD_IMAGE_TEST_IDS
        or attrs.get("data-name-id") in LEAD_IMAGE_NAME_IDS
        or attrs.get("data-enzyme-id") in LEAD_IMAGE_ENZYME_IDS
    )


def _pick_first_src_from_srcset(srcset: str | None) -> str | None:
    cleaned = clean_text(srcset)
    if not cleaned:
        return None
    first_candidate = cleaned.split(",", 1)[0].strip().split(" ", 1)[0]
    return first_candidate or None
