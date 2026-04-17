from __future__ import annotations

import logging
from dataclasses import dataclass
from urllib.parse import unquote, urlsplit

from playwright.async_api import Browser, BrowserContext, Page, Playwright

from config import AppConfig

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)


@dataclass(slots=True)
class BrowserSession:
    playwright: Playwright
    browser: Browser
    context: BrowserContext
    page: Page
    owns_browser: bool
    owns_context: bool
    cdp_url: str | None = None


async def create_browser_context(
    playwright: Playwright,
    config: AppConfig,
    logger: logging.Logger,
    proxy_url: str | None = None,
) -> BrowserSession:
    cdp_url = _normalize_cdp_url(getattr(config.browser, "cdp_url", ""))
    if cdp_url:
        browser = await playwright.chromium.connect_over_cdp(cdp_url)
        context, owns_context = await _resolve_cdp_context(browser)
        page = await context.new_page()
        page.set_default_timeout(config.browser.timeout_ms)
        page.set_default_navigation_timeout(config.browser.navigation_timeout_ms)
        logger.info(
            "Attached to external browser via CDP. cdp=%s owns_context=%s",
            cdp_url,
            owns_context,
        )
        return BrowserSession(
            playwright=playwright,
            browser=browser,
            context=context,
            page=page,
            owns_browser=False,
            owns_context=owns_context,
            cdp_url=cdp_url,
        )

    launch_options = {
        "headless": config.browser.headless,
        "slow_mo": config.browser.slow_mo_ms,
    }
    if proxy_url:
        launch_options["proxy"] = _build_playwright_proxy(proxy_url)

    browser = await playwright.chromium.launch(**launch_options)
    context = await browser.new_context(
        user_agent=config.browser.user_agent or DEFAULT_USER_AGENT,
        locale=config.browser.locale,
        timezone_id=config.browser.timezone_id,
        viewport={
            "width": config.browser.viewport_width,
            "height": config.browser.viewport_height,
        },
    )
    page = await context.new_page()
    page.set_default_timeout(config.browser.timeout_ms)
    page.set_default_navigation_timeout(config.browser.navigation_timeout_ms)
    logger.info(
        "Browser ready. headless=%s viewport=%sx%s proxy=%s",
        config.browser.headless,
        config.browser.viewport_width,
        config.browser.viewport_height,
        _mask_proxy_url(proxy_url) if proxy_url else "<none>",
    )
    return BrowserSession(
        playwright=playwright,
        browser=browser,
        context=context,
        page=page,
        owns_browser=True,
        owns_context=True,
        cdp_url=None,
    )


async def close_browser_session(session: BrowserSession | None, logger: logging.Logger) -> None:
    if session is None:
        return

    try:
        if not session.page.is_closed():
            await session.page.close()
    except Exception:
        logger.debug("Failed to close browser page cleanly", exc_info=True)

    if session.owns_context:
        try:
            await session.context.close()
        except Exception:
            logger.debug("Failed to close browser context cleanly", exc_info=True)

    try:
        if session.owns_browser:
            await session.browser.close()
    except Exception:
        logger.debug("Failed to close/disconnect browser cleanly", exc_info=True)

    try:
        await session.playwright.stop()
    except Exception:
        logger.debug("Failed to stop Playwright cleanly", exc_info=True)


async def _resolve_cdp_context(browser: Browser) -> tuple[BrowserContext, bool]:
    existing_contexts = list(browser.contexts)
    if existing_contexts:
        return existing_contexts[0], False
    context = await browser.new_context()
    return context, True


def _build_playwright_proxy(proxy_url: str) -> dict[str, str]:
    parsed = urlsplit(proxy_url)
    if not parsed.scheme or not parsed.hostname:
        raise ValueError(f"Invalid Playwright proxy URL: {_mask_proxy_url(proxy_url)}")

    server = f"{parsed.scheme}://{parsed.hostname}"
    if parsed.port:
        server = f"{server}:{parsed.port}"

    proxy_config = {"server": server}
    if parsed.username:
        proxy_config["username"] = unquote(parsed.username)
    if parsed.password:
        proxy_config["password"] = unquote(parsed.password)
    return proxy_config


def _mask_proxy_url(proxy_url: str | None) -> str:
    if not proxy_url:
        return ""
    parsed = urlsplit(proxy_url)
    host = parsed.hostname or ""
    port = f":{parsed.port}" if parsed.port else ""
    auth = "***@" if parsed.username or parsed.password else ""
    return f"{parsed.scheme}://{auth}{host}{port}"


def _normalize_cdp_url(cdp_url: str | None) -> str | None:
    cleaned = str(cdp_url or "").strip()
    if not cleaned:
        return None
    if "://" not in cleaned:
        cleaned = f"http://{cleaned}"

    parsed = urlsplit(cleaned)
    if not parsed.hostname:
        raise ValueError(f"Invalid CDP URL: {cleaned}")
    if parsed.scheme not in {"http", "https", "ws", "wss"}:
        raise ValueError(f"Unsupported CDP URL scheme: {cleaned}")

    netloc = parsed.netloc or parsed.hostname or ""
    if parsed.port is None and parsed.hostname:
        netloc = f"{parsed.hostname}:9222"

    normalized = f"{parsed.scheme}://{netloc}"
    if parsed.path:
        normalized = f"{normalized}{parsed.path}"
    if parsed.query:
        normalized = f"{normalized}?{parsed.query}"
    return normalized
