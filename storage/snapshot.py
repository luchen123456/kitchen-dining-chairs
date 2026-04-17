from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from playwright.async_api import Page


async def save_page_html(page: "Page", destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    html = await page.content()
    destination.write_text(html, encoding="utf-8")


async def save_page_screenshot(page: "Page", destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    await page.screenshot(path=str(destination), full_page=True)


def save_html_text(html: str, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(html, encoding="utf-8")
