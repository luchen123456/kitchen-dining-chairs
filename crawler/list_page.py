from __future__ import annotations

import logging
from datetime import datetime

from playwright.async_api import Page, TimeoutError as PlaywrightTimeoutError

from config import AppConfig
from crawler.risk_guard import assert_page_not_challenge
from parser.product_parser import ProductParseContext, parse_product_card

PRODUCT_LINK_SELECTOR = "a[href*='/pdp/'], a[href*='redir_sku=']"
RAW_CARD_SCRIPT = """
() => {
  const normalize = (value) => (value || "")
    .replace(/\\u00a0/g, " ")
    .replace(/\\r/g, "")
    .trim();
  const textOf = (node) => normalize(node ? (node.innerText || node.textContent || "") : "");
  const isSponsoredHref = (href) => /[?&](?:adTypeId|auctionId)=/i.test(href || "");
  const hasSponsoredMarker = (node) => {
    if (!node || !(node instanceof Element)) {
      return false;
    }
    const nodeId = node.getAttribute("data-node-id") || "";
    return Boolean(
      node.querySelector("[data-testid='sponsored-tag']") ||
      /SponsoredListingCollectionItem|DisplaySponsoredShopListingCollectionItem/.test(nodeId)
    );
  };

  const anchors = Array.from(document.querySelectorAll("a[href*='/pdp/'], a[href*='redir_sku=']"));
  const seen = new Set();
  const results = [];

  for (const anchor of anchors) {
    const rawHref = anchor.getAttribute("href") || anchor.href || "";
    if (!rawHref) {
      continue;
    }

    const normalizedHref = rawHref.split("#")[0];
    const dedupeKey = normalizedHref.replace(/^https?:\\/\\/[^/]+/i, "");
    if (seen.has(dedupeKey)) {
      continue;
    }

    let best = anchor;
    let current = anchor;
    while (current && current !== document.body) {
      const text = normalize(current.innerText);
      if (
        text.length >= 40 &&
        text.length <= 2500 &&
        (/\\$\\s?\\d/.test(text) || /Add to Cart/i.test(text) || /Rated\\s+\\d/i.test(text))
      ) {
        best = current;
        break;
      }
      current = current.parentElement;
    }

    const blockText = normalize(best.innerText);
    if (!blockText) {
      continue;
    }
    if (!(/\\$\\s?\\d/.test(blockText) || /Rated\\s+\\d/i.test(blockText) || /\\(\\d[\\d,]*\\)/.test(blockText))) {
      continue;
    }

    seen.add(dedupeKey);
    const cardWrapper = anchor.closest("[data-test-id='CardWrapper']") || best;
    const productName =
      normalize(anchor.getAttribute("aria-label")) ||
      normalize(anchor.textContent) ||
      normalize(cardWrapper.querySelector("[data-test-id='CardProductName'], [data-name-id='ListingCardName']")?.textContent);
    const brandText = textOf(cardWrapper.querySelector("a[href*='/brand/bnd/']"));
    const currentPriceText = textOf(
      cardWrapper.querySelector("[data-test-id='StandardPricingPrice-PRIMARY'], [data-testid='StandardPricingPrice-PRIMARY']")
    );
    const originalPriceText = textOf(
      cardWrapper.querySelector("[data-test-id='StandardPricingPrice-PREVIOUS'], [data-testid='StandardPricingPrice-PREVIOUS']")
    );
    const reviewCountText = textOf(
      cardWrapper.querySelector(
        "[data-enzyme-id$='ReviewStars-Reviews-reviewCount'], [data-name-id$='ReviewStars-reviewCount'], [data-rtl-id='reviewsHeaderReviewsLink']"
      )
    );
    const ratingValueText = textOf(
      cardWrapper.querySelector(
        "[data-enzyme-id$='ReviewStars-Reviews-rating'], [data-name-id$='ReviewStars-rating']"
      )
    );
    const ratingTextCandidates = Array.from(
      cardWrapper.querySelectorAll(
        "[data-enzyme-id$='ReviewStars-Reviews-a11yLabel'], [data-name-id$='ReviewStars-a11yLabel'], [data-rtl-id='reviewsHeaderReviewStars-a11yLabel'], [data-hb-id='VisuallyHidden']"
      )
    )
      .map((node) => textOf(node))
      .filter((value) => /Rated\\s+\\d/i.test(value));
    const ratingText = ratingTextCandidates[0] || ratingValueText || "";
    const mainImage =
      cardWrapper.querySelector("img[src], img[srcset]") ||
      anchor.querySelector("img[src], img[srcset]");
    const mainImageUrl = normalize(
      (mainImage && (mainImage.currentSrc || mainImage.getAttribute("src"))) || ""
    );
    results.push({
      href: normalizedHref,
      anchor_text: normalize(anchor.textContent).replace(/\\s+/g, " "),
      product_name: productName,
      brand_text: brandText,
      current_price_text: currentPriceText,
      original_price_text: originalPriceText,
      rating_text: ratingText,
      review_text: reviewCountText,
      main_image_url: mainImageUrl,
      text: blockText,
      is_sponsored: isSponsoredHref(normalizedHref) || hasSponsoredMarker(best) || hasSponsoredMarker(cardWrapper)
    });
  }

  return results;
}
"""


class WayfairListPageCrawler:
    def __init__(self, config: AppConfig, logger: logging.Logger) -> None:
        self.config = config
        self.logger = logger

    def make_crawl_time(self) -> str:
        return datetime.utcnow().isoformat(timespec="seconds") + "Z"

    async def crawl_page(self, page: Page, parse_context: ProductParseContext):
        await self._open(page, parse_context.category_url)
        await self._wait_for_products(page)
        await self._scroll_to_load(page)
        await assert_page_not_challenge(page, self.config.risk)
        raw_cards = await self._extract_raw_cards(page)

        records = [
            parse_product_card(raw_card=raw_card, rank_on_page=index + 1, context=parse_context)
            for index, raw_card in enumerate(raw_cards)
        ]
        return records

    async def _open(self, page: Page, url: str) -> None:
        response = await page.goto(url, wait_until="domcontentloaded")
        if response is None:
            raise RuntimeError("No response returned by page.goto")
        await page.wait_for_timeout(self.config.browser.wait_after_load_ms)
        try:
            await page.wait_for_load_state("networkidle", timeout=10000)
        except PlaywrightTimeoutError:
            self.logger.warning("networkidle timeout reached; continuing with DOM-based checks")

        await assert_page_not_challenge(page, self.config.risk)
        if response.status >= 400:
            raise RuntimeError(f"Unexpected HTTP status {response.status} for {url}")

    async def _wait_for_products(self, page: Page) -> None:
        await page.wait_for_function(
            """
            () => document.querySelectorAll("a[href*='/pdp/'], a[href*='redir_sku=']").length >= 6
            """,
            timeout=self.config.browser.wait_for_cards_timeout_ms,
        )
        detected_links = await page.locator(PRODUCT_LINK_SELECTOR).count()
        self.logger.info("Detected %s candidate product links before scrolling", detected_links)

    async def _scroll_to_load(self, page: Page) -> None:
        for step in range(self.config.browser.scroll_steps):
            ratio = (step + 1) / max(self.config.browser.scroll_steps, 1)
            await page.evaluate("(fraction) => window.scrollTo(0, document.body.scrollHeight * fraction)", ratio)
            await page.wait_for_timeout(self.config.browser.scroll_pause_ms)
        final_links = await page.locator(PRODUCT_LINK_SELECTOR).count()
        self.logger.info("Detected %s candidate product links after scrolling", final_links)

    async def _extract_raw_cards(self, page: Page) -> list[dict[str, object]]:
        raw_cards = await page.evaluate(RAW_CARD_SCRIPT)
        cleaned_cards: list[dict[str, object]] = []
        seen_urls: set[str] = set()

        for card in raw_cards:
            href = str(card.get("href", "")).strip()
            if not href or href in seen_urls:
                continue
            seen_urls.add(href)
            cleaned_cards.append(
                {
                    "href": href,
                    "anchor_text": str(card.get("anchor_text", "")).strip(),
                    "product_name": str(card.get("product_name", "")).strip(),
                    "brand_text": str(card.get("brand_text", "")).strip(),
                    "current_price_text": str(card.get("current_price_text", "")).strip(),
                    "original_price_text": str(card.get("original_price_text", "")).strip(),
                    "rating_text": str(card.get("rating_text", "")).strip(),
                    "review_text": str(card.get("review_text", "")).strip(),
                    "main_image_url": str(card.get("main_image_url", "")).strip(),
                    "text": str(card.get("text", "")).strip(),
                    "is_sponsored": bool(card.get("is_sponsored")),
                }
            )

        self.logger.info("Extracted %s raw product cards", len(cleaned_cards))
        return cleaned_cards

