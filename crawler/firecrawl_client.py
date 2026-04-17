from __future__ import annotations

import inspect
from dataclasses import dataclass
from typing import Any


DEFAULT_FIRECRAWL_API_URL = "https://api.firecrawl.dev/v2"


class FirecrawlError(RuntimeError):
    """Raised when the Firecrawl fallback request fails."""


@dataclass(slots=True)
class FirecrawlScrapeResult:
    html: str
    raw_html: str
    metadata: dict[str, Any]
    warning: str

    @property
    def best_html(self) -> str:
        return self.raw_html or self.html


def firecrawl_is_enabled(config: Any | None) -> bool:
    if config is None:
        return False
    return bool(getattr(config, "enabled", False) and str(getattr(config, "api_key", "")).strip())


def scrape_page_html(
    *,
    url: str,
    config: Any,
    request_headers: dict[str, str] | None = None,
) -> FirecrawlScrapeResult:
    if not firecrawl_is_enabled(config):
        raise FirecrawlError("Firecrawl fallback is disabled or missing an API key")

    client = _build_firecrawl_client(config)
    scrape_callable = _get_scrape_callable(client)
    scrape_kwargs = _build_scrape_kwargs(
        scrape_callable=scrape_callable,
        config=config,
        request_headers=request_headers,
    )

    try:
        scrape_result = scrape_callable(url, **scrape_kwargs)
    except Exception as exc:  # noqa: BLE001 - SDK raises library-specific exceptions.
        raise FirecrawlError(f"Firecrawl SDK scrape failed: {exc}") from exc

    data = _normalize_scrape_result(scrape_result)
    html = str(_get_first(data, "html") or "")
    raw_html = str(_get_first(data, "raw_html", "rawHtml") or "")
    if not raw_html and not html:
        raise FirecrawlError("Firecrawl returned no html/raw_html payload")

    metadata = _get_first(data, "metadata")
    if not isinstance(metadata, dict):
        metadata = {}

    return FirecrawlScrapeResult(
        html=html,
        raw_html=raw_html,
        metadata=metadata,
        warning=str(_get_first(data, "warning") or ""),
    )


def _build_firecrawl_client(config: Any) -> Any:
    try:
        from firecrawl import Firecrawl as FirecrawlClient
    except ImportError as exc:
        try:
            from firecrawl import FirecrawlApp as FirecrawlClient
        except ImportError:
            raise FirecrawlError(
                "Firecrawl SDK is not installed. Run: pip install firecrawl-py"
            ) from exc

    api_key = str(getattr(config, "api_key", "")).strip()
    api_url = str(getattr(config, "api_url", "")).strip().rstrip("/")
    constructor = inspect.signature(FirecrawlClient)
    constructor_params = constructor.parameters

    kwargs: dict[str, Any] = {"api_key": api_key}
    if api_url and api_url != DEFAULT_FIRECRAWL_API_URL:
        if "api_url" in constructor_params:
            kwargs["api_url"] = api_url
        elif "base_url" in constructor_params:
            kwargs["base_url"] = api_url
        else:
            raise FirecrawlError(
                f"Installed Firecrawl SDK does not support a custom api_url/base_url: {api_url}"
            )

    try:
        return FirecrawlClient(**kwargs)
    except TypeError as exc:
        raise FirecrawlError(f"Unable to initialize Firecrawl SDK client: {exc}") from exc


def _get_scrape_callable(client: Any) -> Any:
    scrape_callable = getattr(client, "scrape", None)
    if callable(scrape_callable):
        return scrape_callable

    scrape_url_callable = getattr(client, "scrape_url", None)
    if callable(scrape_url_callable):
        return scrape_url_callable

    raise FirecrawlError(
        "Installed Firecrawl SDK client does not expose scrape() or scrape_url()."
    )


def _build_scrape_kwargs(
    *,
    scrape_callable: Any,
    config: Any,
    request_headers: dict[str, str] | None,
) -> dict[str, Any]:
    scrape_sig = inspect.signature(scrape_callable)
    params = scrape_sig.parameters
    accepts_kwargs = any(param.kind == inspect.Parameter.VAR_KEYWORD for param in params.values())

    kwargs: dict[str, Any] = {}

    def assign(value: Any, *names: str) -> None:
        if value is None:
            return
        for name in names:
            if name in params or accepts_kwargs:
                kwargs[name] = value
                return

    assign(["rawHtml", "html"], "formats")
    assign(request_headers, "headers")
    assign(bool(getattr(config, "only_main_content", False)), "only_main_content", "onlyMainContent")
    assign(int(getattr(config, "timeout_ms", 90_000)), "timeout")
    assign(int(getattr(config, "wait_for_ms", 0)), "wait_for", "waitFor")
    assign(int(getattr(config, "max_age_ms", 0)), "max_age", "maxAge")
    assign(bool(getattr(config, "store_in_cache", False)), "store_in_cache", "storeInCache")
    assign(
        bool(getattr(config, "zero_data_retention", True)),
        "zero_data_retention",
        "zeroDataRetention",
    )
    return kwargs


def _normalize_scrape_result(result: Any) -> dict[str, Any]:
    payload = _as_dict(result)
    data = payload.get("data")
    if isinstance(data, dict):
        return data
    return payload


def _as_dict(value: Any) -> dict[str, Any]:
    if value is None:
        return {}
    if isinstance(value, dict):
        return value
    if hasattr(value, "model_dump"):
        dumped = value.model_dump()
        if isinstance(dumped, dict):
            return dumped
    if hasattr(value, "dict"):
        dumped = value.dict()
        if isinstance(dumped, dict):
            return dumped
    raw_dict = getattr(value, "__dict__", None)
    if isinstance(raw_dict, dict):
        return {str(key): item for key, item in raw_dict.items() if not str(key).startswith("_")}
    return {}


def _get_first(container: dict[str, Any], *names: str) -> Any:
    for name in names:
        if name in container:
            return container[name]
    return None
