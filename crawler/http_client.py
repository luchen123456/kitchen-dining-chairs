from __future__ import annotations

from dataclasses import dataclass

import requests


class HttpFetchError(RuntimeError):
    """Raised when a direct HTTP fetch fails."""


@dataclass(slots=True)
class HttpFetchResult:
    final_url: str
    status_code: int
    text: str


def fetch_page_html(
    *,
    url: str,
    headers: dict[str, str] | None = None,
    proxy_url: str | None = None,
    timeout_seconds: int = 45,
) -> HttpFetchResult:
    request_kwargs: dict[str, object] = {
        "headers": headers or {},
        "timeout": max(5, int(timeout_seconds)),
    }
    if proxy_url:
        request_kwargs["proxies"] = {
            "http": proxy_url,
            "https": proxy_url,
        }

    try:
        response = requests.get(url, **request_kwargs)
        response.raise_for_status()
    except requests.RequestException as exc:
        raise HttpFetchError(f"Direct HTTP fetch failed: {exc}") from exc

    return HttpFetchResult(
        final_url=str(response.url or url),
        status_code=int(response.status_code),
        text=response.text,
    )
