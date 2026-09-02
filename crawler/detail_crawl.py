"""详情页爬取：Playwright 实时提取详情字段 + 近6月评论数。

一次 Playwright 访问同时完成：
1. 获取 page.content() → extract_detail_fields_from_html() 提取详情字段
2. 监听 GraphQL 请求 → 捕获 review_node_id（备选从 HTML 提取）
3. 用 count_recent_reviews() 统计近6月评论数
"""
from __future__ import annotations

import asyncio
import json
import logging
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from crawler.review_common import (
    ReviewSeed,
    ReviewWindow,
    WayfairCurlTemplate,
    build_playwright_cookies,
    count_recent_reviews,
    extract_review_seed_from_graphql_payload,
    extract_review_seed_from_html,
    extract_sku_from_product_url,
    normalize_product_url_for_request,
    normalize_review_sort,
)
from crawler.firecrawl_client import FirecrawlError, firecrawl_is_enabled, scrape_page_html
from crawler.http_client import HttpFetchError, fetch_page_html
from crawler.risk_guard import ChallengeDetected, assert_page_not_challenge
from parser.detail_page import extract_detail_fields_from_html
from parser.detail_page_dom import extract_detail_fields_from_page, merge_detail_bundles

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class DetailCrawlConfig:
    """详情页爬取控制参数。"""

    max_products: int = 0  # 0=全部
    request_interval_ms: int = 500
    scroll_steps: int = 8
    save_html: bool = False
    save_html_dir: Path | None = None
    headless: bool = True
    challenge_wait_timeout_ms: int = 120_000
    challenge_poll_interval_ms: int = 1_000
    challenge_retry_waits_ms: tuple[int, ...] = (1_800_000,)
    review_batch_size: int = 10
    detail_http_timeout_seconds: int = 30
    review_timeout_seconds: int = 30
    review_retry_waits_ms: tuple[int, ...] = (1_800_000,)
    review_page_interval_range_ms: tuple[int, int] | None = None


@dataclass(slots=True)
class DetailCrawlResult:
    """单条详情页爬取结果。"""

    product_url: str
    sku: str
    detail_fields: dict[str, Any]  # detail_* 前缀的详情字段
    review_node_id: str
    review_node_id_source: str
    recent_review_count_6m: str
    recent_review_total_count_api: str
    recent_review_complete: str
    recent_review_stop_reason: str
    recent_review_error: str
    detail_error: str


# ---------------------------------------------------------------------------
# 核心：单页爬取
# ---------------------------------------------------------------------------


async def crawl_detail_page(
    page: Any,
    product_url: str,
    scroll_steps: int = 8,
    risk_config: Any | None = None,
    allow_manual_challenge_wait: bool = False,
    challenge_wait_timeout_ms: int = 0,
    challenge_poll_interval_ms: int = 1_000,
    include_html_snapshot: bool = False,
) -> tuple[Any, ReviewSeed | None, str]:
    """一次 Playwright 访问同时提取详情字段 + review node_id。

    Returns:
        (detail_bundle, seed, html_text)
    """
    normalized_url = normalize_product_url_for_request(product_url) or product_url
    captured_seed: ReviewSeed | None = None

    def on_request(request: Any) -> None:
        nonlocal captured_seed
        if captured_seed is not None:
            return
        if request.method != "POST" or "federation/graphql" not in request.url:
            return
        try:
            payload = json.loads(request.post_data or "")
        except json.JSONDecodeError:
            return
        seed = extract_review_seed_from_graphql_payload(
            payload,
            product_url=product_url,
            node_id_source="playwright_graphql_request",
        )
        if seed:
            captured_seed = seed

    page.on("request", on_request)
    try:
        # 导航到详情页
        await page.goto(normalized_url, wait_until="domcontentloaded")
        await page.wait_for_timeout(2500)
        await _ensure_page_not_challenge(
            page,
            risk_config=risk_config,
            allow_manual_wait=allow_manual_challenge_wait,
            wait_timeout_ms=challenge_wait_timeout_ms,
            poll_interval_ms=challenge_poll_interval_ms,
        )

        # 滚动页面，触发评论 GraphQL 请求
        for _ in range(scroll_steps):
            try:
                await page.mouse.wheel(0, 1800)
            except Exception:
                await page.evaluate(
                    "window.scrollBy(0, Math.max(800, window.innerHeight || 800))"
                )
            await page.wait_for_timeout(800)

        await _ensure_page_not_challenge(
            page,
            risk_config=risk_config,
            allow_manual_wait=allow_manual_challenge_wait,
            wait_timeout_ms=0,
            poll_interval_ms=challenge_poll_interval_ms,
        )

        # 获取 HTML → 提取详情字段
        detail_bundle = await extract_detail_fields_from_page(page, product_url=product_url)
        html_text = await page.content()
        seed = captured_seed
        fallback_bundle = extract_detail_fields_from_html(html_text)
        detail_bundle = merge_detail_bundles(detail_bundle, fallback_bundle)

        # 获取 review node_id（优先从 GraphQL 捕获，备选从 HTML 提取）
        seed = captured_seed
        if seed is None and html_text:
            seed = extract_review_seed_from_html(html_text, product_url=product_url)

        return detail_bundle, seed, html_text
    finally:
        try:
            page.remove_listener("request", on_request)
        except Exception:
            pass


# ---------------------------------------------------------------------------
# 批量爬取
# ---------------------------------------------------------------------------


def _extract_product_urls(deduped_rows: list[dict[str, Any]]) -> list[str]:
    """从去重后的行中提取 product_url 列表（按 SKU 去重）。"""
    product_urls: list[str] = []
    seen_skus: set[str] = set()
    for row in deduped_rows:
        url = str(row.get("product_url") or "").strip()
        if not url:
            continue
        sku = (
            str(row.get("sku") or "").strip().upper()
            or extract_sku_from_product_url(url)
            or ""
        )
        if sku and sku in seen_skus:
            continue
        if sku:
            seen_skus.add(sku)
        product_urls.append(url)
    return product_urls


def _extract_product_targets(deduped_rows: list[dict[str, Any]]) -> list[dict[str, str]]:
    """从去重后的行中提取详情抓取目标，并保留 detail_id。"""
    targets: list[dict[str, str]] = []
    seen_skus: set[str] = set()
    for row in deduped_rows:
        url = str(row.get("product_url") or "").strip()
        if not url:
            continue
        sku = (
            str(row.get("sku") or "").strip().upper()
            or extract_sku_from_product_url(url)
            or ""
        )
        if sku and sku in seen_skus:
            continue
        if sku:
            seen_skus.add(sku)
        targets.append(
            {
                "detail_id": _build_detail_id(row),
                "product_url": url,
                "sku": sku,
                "list_product_name": str(row.get("product_name") or "").strip(),
                "list_brand": str(row.get("brand") or "").strip(),
                "list_current_price": str(row.get("current_price") or "").strip(),
                "list_original_price": str(row.get("original_price") or "").strip(),
                "list_discount_text": str(row.get("discount_text") or "").strip(),
                "list_rating_value": str(row.get("rating_value") or "").strip(),
                "list_review_count": str(row.get("review_count") or "").strip(),
                "list_main_image_url": str(row.get("main_image_url") or "").strip(),
                "list_variant_summary": str(row.get("variant_summary") or "").strip(),
            }
        )
    return targets


def _build_detail_id(row: dict[str, Any]) -> str:
    page_no = _to_int(row.get("page_no"))
    rank_on_page = _to_int(row.get("rank_on_page"))
    if page_no is not None and rank_on_page is not None:
        return f"detail{page_no:02d}{rank_on_page:02d}"
    return ""


def _to_int(value: Any) -> int | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return int(float(text))
    except (TypeError, ValueError):
        return None


def _detail_bundle_to_dict(detail_bundle: Any) -> dict[str, Any]:
    """将 DetailFieldBundle 转为 detail_ 前缀的扁平 dict。"""
    detail_dict = detail_bundle.to_dict()
    result: dict[str, Any] = {}
    for key, value in detail_dict.items():
        if key == "field_status":
            continue
        if key in ("product_url", "sku"):
            continue
        if key == "upholstery_color":
            continue
        if isinstance(value, list):
            value = " | ".join(str(v) for v in value) if value else ""
        elif value is None:
            value = ""
        result[f"detail_{key}"] = value
    return result


def _apply_list_row_detail_fallbacks(result: dict[str, Any], target: dict[str, str]) -> None:
    field_pairs = (
        ("detail_product_name", "list_product_name"),
        ("detail_brand", "list_brand"),
        ("detail_current_price", "list_current_price"),
        ("detail_original_price", "list_original_price"),
        ("detail_discount_text", "list_discount_text"),
        ("detail_rating_value", "list_rating_value"),
        ("detail_review_count", "list_review_count"),
        ("detail_main_image_url", "list_main_image_url"),
        ("detail_variant_info", "list_variant_summary"),
    )
    for detail_key, list_key in field_pairs:
        if str(result.get(detail_key) or "").strip():
            continue
        fallback_value = str(target.get(list_key) or "").strip()
        if fallback_value:
            result[detail_key] = fallback_value


def _build_cache_key(product_url: str, sku: str) -> str:
    normalized_sku = str(sku or "").strip().upper()
    if normalized_sku:
        return f"sku:{normalized_sku}"
    return f"url:{str(product_url or '').strip()}"


def _format_wait_duration_ms(wait_ms: int) -> str:
    total_seconds = max(0, int(wait_ms)) // 1000
    hours, remainder = divmod(total_seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    parts: list[str] = []
    if hours:
        parts.append(f"{hours}h")
    if minutes:
        parts.append(f"{minutes}m")
    if seconds and not hours:
        parts.append(f"{seconds}s")
    return " ".join(parts) or "0s"


def _is_challenge_like_error(error_text: str) -> bool:
    lowered = str(error_text or "").lower()
    markers = (
        "http 429",
        "too many requests",
        "access denied",
        "verify you are human",
        "security challenge",
        "temporarily blocked",
        "captcha",
        "challenge",
        "empty response body",
        "non-json response",
        "failed to resolve review node id",
        "review node id",
    )
    return any(marker in lowered for marker in markers)


def _is_closed_page_error(error: Exception) -> bool:
    lowered = str(error or "").lower()
    markers = (
        "target page, context or browser has been closed",
        "page has been closed",
        "browser has been closed",
        "context closed",
    )
    return any(marker in lowered for marker in markers)


def _bundle_is_sparse(detail_bundle: Any) -> bool:
    available_fields = detail_bundle.available_fields() if hasattr(detail_bundle, "available_fields") else []
    return (
        not getattr(detail_bundle, "product_name", None)
        or len(available_fields) < 8
        or not getattr(detail_bundle, "main_image_url", None)
    )


def _build_firecrawl_headers(template: WayfairCurlTemplate) -> dict[str, str]:
    headers: dict[str, str] = {}
    if template.cookie_header:
        headers["Cookie"] = template.cookie_header
    if template.user_agent:
        headers["User-Agent"] = template.user_agent
    if template.accept_language:
        headers["Accept-Language"] = template.accept_language
    return headers


def _find_challenge_keyword_in_html(html_text: str, risk_config: Any | None) -> str | None:
    if risk_config is None or not getattr(risk_config, "stop_on_challenge", False):
        return None
    haystack = str(html_text or "").lower()[:20_000]
    for keyword in getattr(risk_config, "challenge_keywords", []):
        lowered = str(keyword or "").lower().strip()
        if lowered and lowered in haystack:
            return lowered
    return None


def _try_requests_detail_fetch(
    *,
    product_url: str,
    template: WayfairCurlTemplate,
    risk_config: Any | None,
    proxy_url: str | None,
    timeout_seconds: int,
) -> tuple[Any, ReviewSeed | None, str]:
    fetch_result = fetch_page_html(
        url=normalize_product_url_for_request(product_url) or product_url,
        headers=_build_firecrawl_headers(template),
        proxy_url=proxy_url,
        timeout_seconds=timeout_seconds,
    )
    challenge_keyword = _find_challenge_keyword_in_html(fetch_result.text, risk_config)
    if challenge_keyword:
        raise ChallengeDetected(f"Detected challenge keyword in HTTP response: {challenge_keyword}")

    detail_bundle = extract_detail_fields_from_html(fetch_result.text)
    seed = extract_review_seed_from_html(fetch_result.text, product_url=product_url)
    if _bundle_is_sparse(detail_bundle):
        raise HttpFetchError("Direct HTTP fetch returned sparse detail fields")
    return detail_bundle, seed, fetch_result.text


def _try_firecrawl_detail_fallback(
    *,
    product_url: str,
    app_config: Any,
    template: WayfairCurlTemplate,
) -> tuple[Any, ReviewSeed | None, str]:
    firecrawl_config = getattr(app_config, "firecrawl", None)
    if not firecrawl_is_enabled(firecrawl_config):
        raise FirecrawlError("Firecrawl fallback is disabled")

    scrape_result = scrape_page_html(
        url=product_url,
        config=firecrawl_config,
        request_headers=_build_firecrawl_headers(template),
    )
    html_text = scrape_result.best_html
    detail_bundle = extract_detail_fields_from_html(html_text)
    seed = extract_review_seed_from_html(html_text, product_url=product_url)
    if _bundle_is_sparse(detail_bundle):
        raise FirecrawlError("Firecrawl fallback returned sparse detail fields")
    return detail_bundle, seed, html_text


async def _try_playwright_then_firecrawl(
    *,
    ensure_browser_page: Any,
    product_url: str,
    template: WayfairCurlTemplate,
    browser_config: Any,
    risk_config: Any,
    crawl_config: DetailCrawlConfig,
) -> tuple[Any, ReviewSeed | None, str, str, str]:
    detail_fallback_error = ""
    challenge_retry_count = 0
    firecrawl_enabled = firecrawl_is_enabled(getattr(browser_config, "firecrawl", None))

    while True:
        try:
            page = await ensure_browser_page()
            detail_bundle, seed, html_text = await crawl_detail_page(
                page,
                product_url,
                scroll_steps=crawl_config.scroll_steps,
                risk_config=risk_config,
                allow_manual_challenge_wait=not crawl_config.headless and not firecrawl_enabled,
                challenge_wait_timeout_ms=crawl_config.challenge_wait_timeout_ms,
                challenge_poll_interval_ms=crawl_config.challenge_poll_interval_ms,
                include_html_snapshot=bool(crawl_config.save_html and crawl_config.save_html_dir),
            )
            if _bundle_is_sparse(detail_bundle) and firecrawl_enabled:
                print("  -> Playwright detail fields look sparse; trying Firecrawl fallback")
                try:
                    detail_bundle, seed, html_text = _try_firecrawl_detail_fallback(
                        product_url=product_url,
                        app_config=browser_config,
                        template=template,
                    )
                    return detail_bundle, seed, html_text, "firecrawl", detail_fallback_error
                except FirecrawlError as firecrawl_exc:
                    detail_fallback_error = str(firecrawl_exc)
                    print(
                        f"  !! Firecrawl fallback unavailable after sparse Playwright result: {firecrawl_exc}"
                    )
            if challenge_retry_count > 0:
                print("  -> challenge cooldown finished, retry succeeded")
            return detail_bundle, seed, html_text, "playwright", detail_fallback_error
        except ChallengeDetected as challenge_exc:
            if firecrawl_enabled:
                print("  -> Challenge detected in Playwright; trying Firecrawl fallback")
                try:
                    detail_bundle, seed, html_text = _try_firecrawl_detail_fallback(
                        product_url=product_url,
                        app_config=browser_config,
                        template=template,
                    )
                    return detail_bundle, seed, html_text, "firecrawl", detail_fallback_error
                except FirecrawlError as firecrawl_exc:
                    detail_fallback_error = str(firecrawl_exc)
                    raise RuntimeError(
                        f"Playwright challenge detected; Firecrawl fallback failed: {firecrawl_exc}"
                    ) from challenge_exc
            if challenge_retry_count >= len(crawl_config.challenge_retry_waits_ms):
                raise challenge_exc
            wait_ms = max(0, int(crawl_config.challenge_retry_waits_ms[challenge_retry_count]))
            challenge_retry_count += 1
            wait_text = _format_wait_duration_ms(wait_ms)
            print(
                f"  !! challenge detected: {challenge_exc}; "
                f"waiting {wait_text} before retry {challenge_retry_count}/{len(crawl_config.challenge_retry_waits_ms)}"
            )
            logger.warning(
                "Challenge detected for %s; waiting %s before retry %s/%s",
                product_url,
                wait_text,
                challenge_retry_count,
                len(crawl_config.challenge_retry_waits_ms),
            )
            await reset_browser_page()
            await asyncio.sleep(wait_ms / 1000)
        except Exception as playwright_exc:
            if (
                _is_closed_page_error(playwright_exc)
                and challenge_retry_count < len(crawl_config.challenge_retry_waits_ms)
            ):
                wait_ms = max(0, int(crawl_config.challenge_retry_waits_ms[challenge_retry_count]))
                challenge_retry_count += 1
                wait_text = _format_wait_duration_ms(wait_ms)
                print(
                    f"  !! browser page closed during challenge handling: {playwright_exc}; "
                    f"waiting {wait_text} before retry {challenge_retry_count}/{len(crawl_config.challenge_retry_waits_ms)}"
                )
                logger.warning(
                    "Browser page closed for %s; waiting %s before retry %s/%s: %s",
                    product_url,
                    wait_text,
                    challenge_retry_count,
                    len(crawl_config.challenge_retry_waits_ms),
                    playwright_exc,
                )
                await reset_browser_page()
                await asyncio.sleep(wait_ms / 1000)
                continue
            if firecrawl_enabled:
                print(f"  -> Playwright unavailable; trying Firecrawl fallback: {playwright_exc}")
                try:
                    detail_bundle, seed, html_text = _try_firecrawl_detail_fallback(
                        product_url=product_url,
                        app_config=browser_config,
                        template=template,
                    )
                    return detail_bundle, seed, html_text, "firecrawl", detail_fallback_error
                except FirecrawlError as firecrawl_exc:
                    detail_fallback_error = str(firecrawl_exc)
                    raise RuntimeError(
                        f"Playwright failed: {playwright_exc}; Firecrawl fallback failed: {firecrawl_exc}"
                    ) from playwright_exc
            raise


async def _ensure_page_not_challenge(
    page: Any,
    *,
    risk_config: Any | None,
    allow_manual_wait: bool,
    wait_timeout_ms: int,
    poll_interval_ms: int,
) -> None:
    if risk_config is None:
        return

    try:
        await assert_page_not_challenge(page, risk_config)
        return
    except ChallengeDetected as exc:
        if not allow_manual_wait or wait_timeout_ms <= 0:
            raise

        print(
            "  !! 检测到反爬页，请在打开的浏览器里完成验证。"
            f" 最多等待 {wait_timeout_ms // 1000} 秒..."
        )
        deadline = time.monotonic() + max(wait_timeout_ms, 0) / 1000
        last_error: ChallengeDetected = exc

        while time.monotonic() < deadline:
            try:
                await page.wait_for_timeout(max(250, poll_interval_ms))
            except Exception as wait_exc:
                if _is_closed_page_error(wait_exc):
                    raise ChallengeDetected(
                        "Challenge verification page was closed before the block cleared"
                    ) from wait_exc
                raise
            try:
                await assert_page_not_challenge(page, risk_config)
                print("  → 反爬验证已通过，继续抓取")
                return
            except ChallengeDetected as retry_exc:
                last_error = retry_exc
            except Exception as retry_check_exc:
                if _is_closed_page_error(retry_check_exc):
                    raise ChallengeDetected(
                        "Challenge verification page was closed before the block cleared"
                    ) from retry_check_exc
                raise

        raise last_error


async def crawl_all_details_async(
    deduped_rows: list[dict[str, Any]],
    template: WayfairCurlTemplate,
    review_window: ReviewWindow,
    review_sort: str,
    browser_config: Any,
    risk_config: Any,
    crawl_config: DetailCrawlConfig | None = None,
    proxy_url: str | None = None,
    node_cache: dict[str, dict[str, str]] | None = None,
) -> list[dict[str, Any]]:
    """批量爬取所有详情页（异步版），返回 [{product_url, sku, detail_*, review_*}, ...]。"""
    if crawl_config is None:
        crawl_config = DetailCrawlConfig()
    if node_cache is None:
        node_cache = {}

    product_targets = _extract_product_targets(deduped_rows)
    product_urls = [target["product_url"] for target in product_targets]
    if crawl_config.max_products > 0:
        product_targets = product_targets[: crawl_config.max_products]
        product_urls = product_urls[: crawl_config.max_products]

    logger.info("待爬取详情页数量: %d", len(product_urls))
    print(f"待爬取详情页数量: {len(product_urls)}")
    if not product_urls:
        return []

    detail_results: list[dict[str, Any]] = []

    from playwright.async_api import async_playwright
    from crawler.browser import close_browser_session, create_browser_context

    playwright = None
    session = None
    context = None
    page = None

    async def reset_browser_page() -> None:
        nonlocal playwright, session, context, page
        await close_browser_session(session, logger)
        playwright = None
        session = None
        context = None
        page = None

    # 注入 cookies
    async def ensure_browser_page() -> Any:
        nonlocal playwright, session, context, page
        if page is not None:
            try:
                if not page.is_closed():
                    return page
            except Exception:
                pass
            await reset_browser_page()

        playwright = await async_playwright().start()
        session = await create_browser_context(playwright, browser_config, logger, proxy_url=proxy_url)
        context = session.context
        page = session.page

        if template.cookie_header and context is not None:
            normalized_first = (
                normalize_product_url_for_request(product_urls[0])
                if product_urls
                else "https://www.wayfair.com"
            )
            await context.add_cookies(build_playwright_cookies(template.cookie_header, normalized_first))
        return page

    try:
        for i, target in enumerate(product_targets, start=1):
            product_url = target["product_url"]
            sku = str(target.get("sku") or "").strip() or extract_sku_from_product_url(product_url) or ""
            result: dict[str, Any] = {
                "detail_id": str(target.get("detail_id") or ""),
                "product_url": product_url,
                "sku": sku,
            }
            cache_key = _build_cache_key(product_url, sku)
            detail_capture_source = "playwright"
            detail_fallback_error = ""
            print(f"[{i}/{len(product_urls)}] {sku or '...'} {product_url}")

            try:
                try:
                    detail_bundle, seed, html_text = _try_requests_detail_fetch(
                        product_url=product_url,
                        template=template,
                        risk_config=risk_config,
                        proxy_url=proxy_url,
                        timeout_seconds=max(15, crawl_config.detail_http_timeout_seconds),
                    )
                    detail_capture_source = "requests"
                    print("  -> Direct HTTP fetch supplied detail HTML")
                except Exception as request_exc:
                    print(f"  -> Direct HTTP fetch could not supply usable detail HTML: {request_exc}")
                    request_error_text = str(request_exc)
                    firecrawl_enabled = firecrawl_is_enabled(getattr(browser_config, "firecrawl", None))
                    if firecrawl_enabled and _is_challenge_like_error(request_error_text):
                        print("  -> HTTP request hit risk control; trying Firecrawl fallback before Playwright")
                        try:
                            detail_bundle, seed, html_text = _try_firecrawl_detail_fallback(
                                product_url=product_url,
                                app_config=browser_config,
                                template=template,
                            )
                            detail_capture_source = "firecrawl"
                        except FirecrawlError as firecrawl_exc:
                            detail_fallback_error = str(firecrawl_exc)
                            print(
                                f"  !! Firecrawl fallback failed after HTTP risk control: {firecrawl_exc}; "
                                "falling back to Playwright"
                            )
                            (
                                detail_bundle,
                                seed,
                                html_text,
                                detail_capture_source,
                                detail_fallback_error,
                            ) = await _try_playwright_then_firecrawl(
                                ensure_browser_page=ensure_browser_page,
                                product_url=product_url,
                                template=template,
                                browser_config=browser_config,
                                risk_config=risk_config,
                                crawl_config=crawl_config,
                            )
                    else:
                        detail_bundle, seed, html_text, detail_capture_source, detail_fallback_error = (
                            await _try_playwright_then_firecrawl(
                                ensure_browser_page=ensure_browser_page,
                                product_url=product_url,
                                template=template,
                                browser_config=browser_config,
                                risk_config=risk_config,
                                crawl_config=crawl_config,
                            )
                        )

                if (seed is None or not seed.node_id) and detail_capture_source == "requests":
                    print("  -> Requests detail succeeded but review node id is missing; trying Playwright enrichment")
                    try:
                        pw_bundle, pw_seed, _, enrichment_source, enrichment_fallback_error = await _try_playwright_then_firecrawl(
                            ensure_browser_page=ensure_browser_page,
                            product_url=product_url,
                            template=template,
                            browser_config=browser_config,
                            risk_config=risk_config,
                            crawl_config=crawl_config,
                        )
                        detail_bundle = merge_detail_bundles(detail_bundle, pw_bundle)
                        if pw_seed and pw_seed.node_id:
                            seed = pw_seed
                            detail_capture_source = f"requests+{enrichment_source}"
                        if enrichment_fallback_error and not detail_fallback_error:
                            detail_fallback_error = enrichment_fallback_error
                    except Exception as enrichment_exc:
                        print(f"  !! Playwright enrichment for review node id failed: {enrichment_exc}")

                # 保存 HTML
                if crawl_config.save_html and crawl_config.save_html_dir:
                    crawl_config.save_html_dir.mkdir(parents=True, exist_ok=True)
                    html_path = crawl_config.save_html_dir / f"{sku or f'product_{i}'}.html"
                    html_path.write_text(html_text, encoding="utf-8")

                # 详情字段
                result.update(_detail_bundle_to_dict(detail_bundle))
                result["detail_capture_source"] = detail_capture_source
                if detail_fallback_error:
                    result["detail_fallback_error"] = detail_fallback_error

                # 近6月评论数
                if seed and seed.node_id and cache_key:
                    node_cache[cache_key] = {
                        "node_id": seed.node_id,
                        "node_id_source": seed.node_id_source,
                    }
                elif cache_key:
                    cached_seed = node_cache.get(cache_key)
                    if cached_seed and cached_seed.get("node_id"):
                        seed = ReviewSeed(
                            product_url=product_url,
                            sku=sku or None,
                            node_id=str(cached_seed["node_id"]),
                            node_id_source=str(cached_seed.get("node_id_source") or "cache"),
                        )

                if seed and seed.node_id:
                    result["review_node_id"] = seed.node_id
                    result["review_node_id_source"] = seed.node_id_source
                    result["review_sort_used"] = review_sort
                    result["recent_review_window_mode"] = review_window.mode
                    result["recent_review_window_start"] = review_window.start_date.isoformat()
                    result["recent_review_window_end"] = review_window.end_date.isoformat()
                    try:
                        review_retry_count = 0
                        while True:
                            try:
                                stats = count_recent_reviews(
                                    template=template,
                                    node_id=seed.node_id,
                                    review_window=review_window,
                                    product_url=product_url,
                                    sort=review_sort,
                                    batch_size=crawl_config.review_batch_size,
                                    timeout_seconds=crawl_config.review_timeout_seconds,
                                    page_interval_range_ms=crawl_config.review_page_interval_range_ms,
                                    proxy_url=proxy_url,
                                )
                                if review_retry_count > 0:
                                    print("  -> review request recovered after cooldown")
                                break
                            except Exception as review_exc:
                                if (
                                    review_retry_count >= len(crawl_config.review_retry_waits_ms)
                                    or not _is_challenge_like_error(str(review_exc))
                                ):
                                    raise
                                wait_ms = max(
                                    0,
                                    int(crawl_config.review_retry_waits_ms[review_retry_count]),
                                )
                                review_retry_count += 1
                                wait_text = _format_wait_duration_ms(wait_ms)
                                print(
                                    f"  !! review request hit risk control: {review_exc}; "
                                    f"waiting {wait_text} before retry {review_retry_count}/{len(crawl_config.review_retry_waits_ms)}"
                                )
                                logger.warning(
                                    "Review request risk control for %s; waiting %s before retry %s/%s: %s",
                                    product_url,
                                    wait_text,
                                    review_retry_count,
                                    len(crawl_config.review_retry_waits_ms),
                                    review_exc,
                                )
                                await asyncio.sleep(wait_ms / 1000)
                        result["recent_review_count_6m"] = str(stats.recent_review_count)
                        result["recent_review_total_count_api"] = (
                            ""
                            if stats.total_review_count is None
                            else str(stats.total_review_count)
                        )
                        result["recent_review_pages_fetched"] = str(stats.pages_fetched)
                        result["recent_review_seen_count"] = str(stats.reviews_seen)
                        result["recent_review_complete"] = "TRUE" if stats.complete else "FALSE"
                        result["recent_review_stop_reason"] = stats.stop_reason
                        result["recent_review_earliest_seen"] = (
                            stats.earliest_review_date.isoformat()
                            if stats.earliest_review_date
                            else ""
                        )
                        result["recent_review_latest_seen"] = (
                            stats.latest_review_date.isoformat()
                            if stats.latest_review_date
                            else ""
                        )
                        print(f"  → 近6月评论数: {stats.recent_review_count} / 总数: {stats.total_review_count}")
                    except Exception as e:
                        result["recent_review_error"] = str(e)
                        print(f"  → 评论数获取失败: {e}")
                else:
                    result["review_node_id"] = ""
                    result["review_node_id_source"] = ""
                    result["review_sort_used"] = review_sort
                    result["recent_review_window_mode"] = review_window.mode
                    result["recent_review_window_start"] = review_window.start_date.isoformat()
                    result["recent_review_window_end"] = review_window.end_date.isoformat()
                    result["recent_review_complete"] = "TRUE"
                    result["recent_review_stop_reason"] = "review_node_id_unavailable"
                    result["recent_review_error"] = ""
                    print("  -> review node id unavailable; skipping review count without treating it as an error")

            except ChallengeDetected as e:
                result["detail_capture_source"] = detail_capture_source
                if detail_fallback_error:
                    result["detail_fallback_error"] = detail_fallback_error
                result["detail_error"] = str(e)
                print(f"  !! 反爬检测: {e}")
                _apply_list_row_detail_fallbacks(result, target)
                detail_results.append(result)
                continue
            except Exception as e:
                result["detail_capture_source"] = detail_capture_source
                if detail_fallback_error:
                    result["detail_fallback_error"] = detail_fallback_error
                result["detail_error"] = str(e)
                print(f"  !! 详情页爬取失败: {e}")

            _apply_list_row_detail_fallbacks(result, target)
            detail_results.append(result)

            # 产品间间隔
            if i < len(product_urls):
                if page is not None:
                    await page.wait_for_timeout(crawl_config.request_interval_ms)
                else:
                    await asyncio.sleep(crawl_config.request_interval_ms / 1000)
    finally:
        await close_browser_session(session, logger)

    print(f"\n详情页爬取完成: {len(detail_results)} 条结果")
    return detail_results


# ---------------------------------------------------------------------------
# 同步入口：解决 Windows + Jupyter Notebook 下 Playwright 子进程问题
# ---------------------------------------------------------------------------


def crawl_all_details(
    deduped_rows: list[dict[str, Any]],
    template: WayfairCurlTemplate,
    review_window: ReviewWindow,
    review_sort: str,
    browser_config: Any,
    risk_config: Any,
    crawl_config: DetailCrawlConfig | None = None,
    proxy_url: str | None = None,
    node_cache: dict[str, dict[str, str]] | None = None,
) -> list[dict[str, Any]]:
    """批量爬取所有详情页（同步入口），自动处理 Windows 事件循环兼容性。

    在 Jupyter Notebook 中直接调用此同步函数即可，无需 await。
    内部会在新线程中创建 ProactorEventLoop（Windows）来运行异步代码。
    """
    if sys.platform == "win32":
        # Windows + Jupyter: 在新线程中用 ProactorEventLoop 运行异步代码
        result: list[dict[str, Any]] = []
        exception_holder: list[Exception] = []

        def _run() -> None:
            asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            try:
                res = loop.run_until_complete(
                    crawl_all_details_async(
                        deduped_rows=deduped_rows,
                        template=template,
                        review_window=review_window,
                        review_sort=review_sort,
                        browser_config=browser_config,
                        risk_config=risk_config,
                        crawl_config=crawl_config,
                        proxy_url=proxy_url,
                        node_cache=node_cache,
                    )
                )
                result.extend(res)
            except Exception as exc:
                exception_holder.append(exc)
            finally:
                loop.close()

        thread = threading.Thread(target=_run)
        thread.start()
        thread.join()

        if exception_holder:
            raise exception_holder[0]
        return result
    else:
        # 非 Windows：尝试在已有事件循环中运行（Jupyter 等）
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None

        if loop is not None and loop.is_running():
            # 已有运行中的事件循环（Jupyter），在新线程中运行
            result_nb: list[dict[str, Any]] = []
            exception_holder_nb: list[Exception] = []

            def _run_nb() -> None:
                new_loop = asyncio.new_event_loop()
                asyncio.set_event_loop(new_loop)
                try:
                    res = new_loop.run_until_complete(
                        crawl_all_details_async(
                            deduped_rows=deduped_rows,
                            template=template,
                            review_window=review_window,
                            review_sort=review_sort,
                            browser_config=browser_config,
                            risk_config=risk_config,
                            crawl_config=crawl_config,
                            proxy_url=proxy_url,
                            node_cache=node_cache,
                        )
                    )
                    result_nb.extend(res)
                except Exception as exc:
                    exception_holder_nb.append(exc)
                finally:
                    new_loop.close()

            thread = threading.Thread(target=_run_nb)
            thread.start()
            thread.join()

            if exception_holder_nb:
                raise exception_holder_nb[0]
            return result_nb
        else:
            # 没有运行中的事件循环，直接运行
            return asyncio.run(
                crawl_all_details_async(
                    deduped_rows=deduped_rows,
                    template=template,
                    review_window=review_window,
                    review_sort=review_sort,
                    browser_config=browser_config,
                    risk_config=risk_config,
                    crawl_config=crawl_config,
                    proxy_url=proxy_url,
                    node_cache=node_cache,
                )
            )
