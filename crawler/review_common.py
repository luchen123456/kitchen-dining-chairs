from __future__ import annotations

import gzip
import http.client
import json
import os
import random
import re
import shlex
import shutil
import ssl
import subprocess
import tempfile
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from urllib.request import Request, build_opener, ProxyHandler, urlopen

WAYFAIR_REVIEW_OPERATION_NAME = "reviewsListPossibleMPLDataByNodeIdQuery"
DEFAULT_CURL_TEMPLATE_PATH = Path("wayfair.txt")
DEFAULT_BATCH_SIZE = 10
DEFAULT_TIMEOUT_SECONDS = 30
DEFAULT_REQUEST_RETRY_COUNT = 3
DEFAULT_RECENT_REVIEW_SORT = "DATE_DESC"
DATE_SORT_MARKERS = {
    "DATE_DESC",
    "NEWEST_DESC",
    "MOST_RECENT_DESC",
    "RECENT_DESC",
    "CREATED_AT_DESC",
}
SORT_ALIASES = {
    "date_desc": "DATE_DESC",
    "latest": "DATE_DESC",
    "latest_first": "DATE_DESC",
    "newest": "DATE_DESC",
    "most_recent": "DATE_DESC",
    "recent": "DATE_DESC",
    "relevance_desc": "RELEVANCE_DESC",
    "most_relevant": "RELEVANCE_DESC",
    "relevant": "RELEVANCE_DESC",
}
WINDOW_MODE_ALIASES = {
    "rolling_6m": "rolling_6m",
    "rolling_180": "rolling_180",
    "calendar_6m": "calendar_6m",
}


@dataclass(slots=True)
class ReviewWindow:
    mode: str
    start_date: date
    end_date: date

    def contains(self, review_date: date | None) -> bool:
        if review_date is None:
            return False
        return self.start_date <= review_date <= self.end_date


@dataclass(slots=True)
class WayfairCurlTemplate:
    url: str
    headers: dict[str, str]
    cookie_header: str
    payload: dict[str, Any]

    @property
    def default_sort(self) -> str:
        raw_sort = self.payload.get("variables", {}).get("sort")
        return normalize_review_sort(raw_sort, fallback="RELEVANCE_DESC")

    @property
    def user_agent(self) -> str:
        return self.headers.get("user-agent", "")

    @property
    def accept_language(self) -> str:
        return self.headers.get("accept-language", "")


@dataclass(slots=True)
class ReviewSeed:
    product_url: str | None
    sku: str | None
    node_id: str
    node_id_source: str
    token_name: str | None = None
    total_review_count: int | None = None
    sample_review_dates: list[str] | None = None


@dataclass(slots=True)
class ReviewPage:
    reviews: list[dict[str, Any]]
    total_count: int | None
    end_cursor: str | None


@dataclass(slots=True)
class RecentReviewStats:
    recent_review_count: int
    total_review_count: int | None
    pages_fetched: int
    reviews_seen: int
    complete: bool
    stop_reason: str
    earliest_review_date: date | None
    latest_review_date: date | None


def build_review_window(window_end: str | date | None = None, mode: str = "rolling_6m") -> ReviewWindow:
    end_date = _coerce_date(window_end) or date.today()
    normalized_mode = WINDOW_MODE_ALIASES.get((mode or "rolling_6m").strip().lower())

    if normalized_mode == "rolling_6m":
        return ReviewWindow(
            mode=normalized_mode,
            start_date=_add_months_preserving_day(end_date, -6),
            end_date=end_date,
        )

    if normalized_mode == "rolling_180":
        return ReviewWindow(
            mode=normalized_mode,
            start_date=end_date - timedelta(days=180),
            end_date=end_date,
        )

    if normalized_mode == "calendar_6m":
        first_of_current_month = end_date.replace(day=1)
        last_of_previous_month = first_of_current_month - timedelta(days=1)
        start_month_anchor = _add_months(first_of_current_month, -6)
        return ReviewWindow(
            mode=normalized_mode,
            start_date=start_month_anchor,
            end_date=last_of_previous_month,
        )

    raise ValueError(f"Unsupported review window mode: {mode}")


def load_curl_template(path: Path | str = DEFAULT_CURL_TEMPLATE_PATH) -> WayfairCurlTemplate:
    text = Path(path).read_text(encoding="utf-8", errors="ignore")
    shell_command = _extract_first_curl_command(text)
    argv = shlex.split(shell_command, posix=True)

    url = ""
    headers: dict[str, str] = {}
    cookie_header = ""
    payload: dict[str, Any] | None = None

    index = 0
    while index < len(argv):
        token = argv[index]
        if token == "curl":
            index += 1
            continue
        if not url and token.startswith("http"):
            url = token
            index += 1
            continue
        if token == "-H" and index + 1 < len(argv):
            header_name, header_value = _split_header(argv[index + 1])
            headers[header_name.lower()] = header_value
            if header_name.lower() == "cookie":
                cookie_header = header_value
            index += 2
            continue
        if token == "-b" and index + 1 < len(argv):
            cookie_header = argv[index + 1]
            index += 2
            continue
        if token in {"--data-raw", "--data", "--data-binary", "-d"} and index + 1 < len(argv):
            payload = json.loads(argv[index + 1])
            index += 2
            continue
        index += 1

    if not url:
        raise ValueError("Failed to find GraphQL URL in cURL template")
    if payload is None:
        raise ValueError("Failed to find GraphQL payload in cURL template")

    return WayfairCurlTemplate(
        url=url,
        headers=headers,
        cookie_header=cookie_header,
        payload=payload,
    )


def normalize_review_sort(sort: Any, fallback: str = "RELEVANCE_DESC") -> str:
    cleaned = _clean_text(sort)
    if not cleaned:
        return fallback

    # The site UI says "Latest", while the API expects enum-like values such as DATE_DESC.
    # Accepting both keeps the CLI readable and still sends the exact GraphQL value upstream.
    normalized = cleaned.strip().replace("-", "_").replace(" ", "_").lower()
    return SORT_ALIASES.get(normalized, cleaned.strip().upper())


def extract_review_seed_from_html(html_text: str, product_url: str | None = None) -> ReviewSeed | None:
    # Wayfair's PDP is streamed through Next.js RSC chunks, so we first rebuild the
    # logical payload text before looking for the mplvNodeId token reference.
    stream_text = _extract_next_stream_text(html_text)

    mplv_match = re.search(r'mplvNodeId":"\$(?P<token>[0-9a-zA-Z]+)"', stream_text)
    if mplv_match:
        token_name = mplv_match.group("token")
        node_id = _resolve_stream_token(stream_text, token_name)
        if node_id:
            return ReviewSeed(
                product_url=product_url,
                sku=extract_sku_from_product_url(product_url),
                node_id=node_id,
                node_id_source="html_mplvNodeId",
                token_name=token_name,
                total_review_count=_extract_total_review_count(stream_text),
                sample_review_dates=_extract_sample_review_dates(stream_text),
            )

    # Some future page variants may omit mplvNodeId but still expose the listingVariant id.
    listing_match = re.search(r'listingVariant":{"id":"\$(?P<token>[0-9a-zA-Z]+)"', stream_text)
    if listing_match:
        token_name = listing_match.group("token")
        node_id = _resolve_stream_token(stream_text, token_name)
        if node_id:
            return ReviewSeed(
                product_url=product_url,
                sku=extract_sku_from_product_url(product_url),
                node_id=node_id,
                node_id_source="html_listingVariant_id",
                token_name=token_name,
                total_review_count=_extract_total_review_count(stream_text),
                sample_review_dates=_extract_sample_review_dates(stream_text),
            )

    return None


def extract_review_seed_from_graphql_payload(
    payload: dict[str, Any],
    product_url: str | None = None,
    node_id_source: str = "graphql_payload",
) -> ReviewSeed | None:
    operation_name = _clean_text(payload.get("operationName"))
    if operation_name and operation_name != WAYFAIR_REVIEW_OPERATION_NAME:
        return None

    variables = payload.get("variables")
    if not isinstance(variables, dict):
        return None

    node_id = _clean_text(variables.get("nodeId"))
    if not node_id:
        return None

    return ReviewSeed(
        product_url=product_url,
        sku=extract_sku_from_product_url(product_url),
        node_id=node_id,
        node_id_source=node_id_source,
    )


def fetch_product_html(
    product_url: str,
    template: WayfairCurlTemplate,
    timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
    proxy_url: str | None = None,
) -> str:
    request_url = normalize_product_url_for_request(product_url)
    headers = build_html_headers(template, request_url)
    response_bytes = _request_bytes(
        url=request_url,
        method="GET",
        headers=headers,
        timeout_seconds=timeout_seconds,
        proxy_url=proxy_url,
    )
    return response_bytes.decode("utf-8", errors="ignore")


def fetch_review_page(
    template: WayfairCurlTemplate,
    node_id: str,
    product_url: str | None = None,
    after_review: str | None = None,
    batch_size: int = DEFAULT_BATCH_SIZE,
    sort: str | None = None,
    include_images: bool = False,
    timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
    proxy_url: str | None = None,
) -> ReviewPage:
    request_product_url = normalize_product_url_for_request(product_url) if product_url else None
    payload = build_graphql_payload(
        template=template,
        node_id=node_id,
        after_review=after_review,
        batch_size=batch_size,
        sort=sort,
        include_images=include_images,
    )
    headers = build_graphql_headers(template, product_url=request_product_url)
    response_bytes = _request_bytes(
        url=template.url,
        method="POST",
        headers=headers,
        body=json.dumps(payload).encode("utf-8"),
        timeout_seconds=timeout_seconds,
        proxy_url=proxy_url,
    )
    response_text = response_bytes.decode("utf-8", errors="replace")
    raw_payload = _parse_review_response_json(response_text, request_url=template.url)
    connection = _extract_reviews_connection(raw_payload)

    return ReviewPage(
        reviews=list(connection.get("edges") or []),
        total_count=_safe_int(connection.get("totalCount")),
        end_cursor=_clean_text(connection.get("pageInfo", {}).get("endCursor")),
    )


def _parse_review_response_json(response_text: str, *, request_url: str) -> dict[str, Any]:
    stripped = str(response_text or "").strip()
    if not stripped:
        raise RuntimeError(f"Empty response body when requesting {request_url}")

    try:
        payload = json.loads(stripped)
    except json.JSONDecodeError as exc:
        lower_text = stripped.lower()
        snippet = _truncate_text(stripped.replace("\r", " ").replace("\n", " "), max_length=240)
        if any(marker in lower_text for marker in _challenge_response_markers()):
            raise RuntimeError(
                f"Challenge-like non-JSON response when requesting {request_url}: {snippet}"
            ) from exc
        raise RuntimeError(
            f"Non-JSON response when requesting {request_url}: {snippet}"
        ) from exc

    if not isinstance(payload, dict):
        raise RuntimeError(
            f"Unexpected JSON payload type when requesting {request_url}: {type(payload).__name__}"
        )
    return payload


def _challenge_response_markers() -> tuple[str, ...]:
    return (
        "<html",
        "<!doctype html",
        "captcha",
        "verify you are human",
        "are you a robot",
        "access denied",
        "security challenge",
        "temporarily blocked",
        "request unsuccessful",
        "challenge",
        "denied",
        "cf-chl",
        "cloudflare",
    )


def _truncate_text(value: str, max_length: int) -> str:
    if len(value) <= max_length:
        return value
    return f"{value[: max_length - 3]}..."


def count_recent_reviews(
    template: WayfairCurlTemplate,
    node_id: str,
    review_window: ReviewWindow,
    product_url: str | None = None,
    sort: str | None = None,
    batch_size: int = DEFAULT_BATCH_SIZE,
    text_only: bool = False,
    max_pages: int = 0,
    timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
    stop_when_page_is_older_than_window: bool | None = None,
    page_interval_range_ms: tuple[int, int] | None = None,
    proxy_url: str | None = None,
) -> RecentReviewStats:
    effective_sort = normalize_review_sort(sort or template.default_sort, fallback="RELEVANCE_DESC")
    should_short_circuit = (
        stop_when_page_is_older_than_window
        if stop_when_page_is_older_than_window is not None
        else effective_sort.upper() in DATE_SORT_MARKERS
    )

    after_review: str | None = None
    previous_cursor: str | None = None
    pages_fetched = 0
    reviews_seen = 0
    recent_review_count = 0
    total_review_count: int | None = None
    earliest_review_date: date | None = None
    latest_review_date: date | None = None
    seen_review_ids: set[str] = set()

    complete = True
    stop_reason = "completed"

    while True:
        page = fetch_review_page(
            template=template,
            node_id=node_id,
            product_url=product_url,
            after_review=after_review,
            batch_size=batch_size,
            sort=effective_sort,
            include_images=False,
            timeout_seconds=timeout_seconds,
            proxy_url=proxy_url,
        )
        pages_fetched += 1
        total_review_count = total_review_count if total_review_count is not None else page.total_count

        if not page.reviews:
            stop_reason = "empty_page"
            break

        page_dates: list[date] = []
        for edge in page.reviews:
            review = edge.get("node") or {}
            review_id = _clean_text(review.get("reviewId"))
            if review_id and review_id in seen_review_ids:
                continue
            if review_id:
                seen_review_ids.add(review_id)

            review_date = parse_formatted_date(review.get("formattedDate"))
            if review_date:
                page_dates.append(review_date)
                earliest_review_date = min(earliest_review_date, review_date) if earliest_review_date else review_date
                latest_review_date = max(latest_review_date, review_date) if latest_review_date else review_date

            reviews_seen += 1
            if text_only and not _clean_text(review.get("body")):
                continue
            if review_window.contains(review_date):
                recent_review_count += 1

        if max_pages > 0 and pages_fetched >= max_pages:
            complete = False
            stop_reason = "max_pages_reached"
            break

        if should_short_circuit and page_dates and max(page_dates) < review_window.start_date:
            stop_reason = "page_is_older_than_window"
            break

        if not page.end_cursor:
            stop_reason = "missing_end_cursor"
            break
        if page.end_cursor == previous_cursor:
            stop_reason = "repeated_end_cursor"
            break
        if len(page.reviews) < batch_size:
            stop_reason = "last_page_shorter_than_batch_size"
            break

        previous_cursor = page.end_cursor
        after_review = page.end_cursor
        _sleep_for_interval_range_ms(page_interval_range_ms)

    return RecentReviewStats(
        recent_review_count=recent_review_count,
        total_review_count=total_review_count,
        pages_fetched=pages_fetched,
        reviews_seen=reviews_seen,
        complete=complete,
        stop_reason=stop_reason,
        earliest_review_date=earliest_review_date,
        latest_review_date=latest_review_date,
    )


def build_graphql_payload(
    template: WayfairCurlTemplate,
    node_id: str,
    after_review: str | None = None,
    batch_size: int = DEFAULT_BATCH_SIZE,
    sort: str | None = None,
    include_images: bool = False,
) -> dict[str, Any]:
    payload = json.loads(json.dumps(template.payload))
    variables = payload.setdefault("variables", {})
    variables["nodeId"] = node_id
    variables["firstReview"] = batch_size
    variables["sort"] = normalize_review_sort(
        sort or variables.get("sort") or "RELEVANCE_DESC",
        fallback="RELEVANCE_DESC",
    )
    variables["includeImages"] = include_images

    if after_review:
        variables["afterReview"] = after_review
    else:
        variables.pop("afterReview", None)

    return payload


def build_graphql_headers(template: WayfairCurlTemplate, product_url: str | None = None) -> dict[str, str]:
    headers = {
        key: value
        for key, value in template.headers.items()
        if key not in {"content-length", "accept-encoding", "cookie", "true-client-ip", "host"}
    }
    if product_url:
        headers["referer"] = product_url
    headers["cookie"] = template.cookie_header
    headers["content-type"] = headers.get("content-type", "application/json")
    headers["accept"] = headers.get("accept", "*/*")
    return headers


def build_html_headers(template: WayfairCurlTemplate, product_url: str) -> dict[str, str]:
    # The HTML fetch path is intentionally lighter than the GraphQL POST template.
    # For nodeId extraction we only need a believable browser fingerprint plus cookies.
    headers = {
        "accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "accept-language": template.accept_language or "en-US,en;q=0.9",
        "user-agent": template.user_agent,
        "cookie": template.cookie_header,
        "referer": product_url,
    }
    return {key: value for key, value in headers.items() if value}


def normalize_product_url_for_request(product_url: str | None) -> str | None:
    cleaned = _clean_text(product_url)
    if not cleaned:
        return None

    parts = urlsplit(cleaned)
    query_pairs = parse_qsl(parts.query, keep_blank_values=True)

    # Ad landing URLs in the CSV often carry JSON-ish tracking params. They are useful
    # for attribution but frequently trigger 400s when replayed through urllib. For PDP
    # fetches and GraphQL referers we only need the stable product identity and option id.
    allowed_keys = {
        "piid",
        "experiencetype",
        "customerid",
        "event",
        "offerid",
    }
    filtered_pairs = [(key, value) for key, value in query_pairs if key.lower() in allowed_keys]
    normalized_query = urlencode(filtered_pairs, doseq=True)

    return urlunsplit((parts.scheme, parts.netloc, parts.path, normalized_query, ""))


def build_playwright_cookies(cookie_header: str, product_url: str) -> list[dict[str, Any]]:
    parsed_url = urlsplit(product_url)
    domain = parsed_url.hostname or "www.wayfair.com"
    secure = parsed_url.scheme == "https"
    cookies: list[dict[str, Any]] = []

    for item in cookie_header.split(";"):
        name, separator, value = item.strip().partition("=")
        if not separator or not name:
            continue
        cookies.append(
            {
                "name": name,
                "value": value,
                "domain": domain,
                "path": "/",
                "httpOnly": False,
                "secure": secure,
            }
        )

    return cookies


def extract_sku_from_product_url(product_url: str | None) -> str | None:
    if not product_url:
        return None
    match = re.search(r"-([A-Za-z]\d+)\.html", product_url)
    return match.group(1).upper() if match else None


def parse_formatted_date(value: Any) -> date | None:
    cleaned = _clean_text(value)
    if not cleaned:
        return None
    try:
        return datetime.strptime(cleaned, "%m/%d/%Y").date()
    except ValueError:
        return None


def _extract_first_curl_command(text: str) -> str:
    lines = text.splitlines()
    collected: list[str] = []
    collecting = False

    for line in lines:
        stripped = line.strip()
        if not collecting and stripped.startswith("curl "):
            collecting = True
        if not collecting:
            continue

        if stripped.endswith("\\"):
            collected.append(stripped[:-1].strip())
            continue

        collected.append(stripped)
        break

    if not collected:
        raise ValueError("Failed to locate the first curl command in wayfair.txt")

    return " ".join(collected)


def _split_header(raw_value: str) -> tuple[str, str]:
    name, separator, value = raw_value.partition(":")
    if not separator:
        raise ValueError(f"Invalid header in cURL template: {raw_value}")
    return name.strip(), value.strip()


def _extract_next_stream_text(html_text: str) -> str:
    # Next.js stores the RSC payload across many self.__next_f.push(...) calls.
    # We rebuild the logical stream so token references like "$d9" can be resolved.
    chunks = re.findall(
        r'self\.__next_f\.push\(\[1,"(.*?)"\]\)</script>',
        html_text,
        flags=re.DOTALL,
    )
    if not chunks:
        return html_text

    decoded_chunks: list[str] = []
    for chunk in chunks:
        try:
            decoded_chunks.append(json.loads(f'"{chunk}"'))
        except json.JSONDecodeError:
            decoded_chunks.append(chunk)
    return "".join(decoded_chunks)


def _resolve_stream_token(stream_text: str, token_name: str) -> str | None:
    match = re.search(
        rf"\b{re.escape(token_name)}:T[0-9A-Za-z]+,([A-Za-z0-9+/=]+?)(?=(?:[0-9a-f]{{1,3}}:|\n|$))",
        stream_text,
    )
    if not match:
        return None
    return match.group(1)


def _extract_total_review_count(stream_text: str) -> int | None:
    # Prefer the review connection payload when it is already present in the PDP HTML.
    reviews_list_match = re.search(r'"reviewslist":\{.*?"totalCount":(\d+)', stream_text, flags=re.DOTALL)
    if reviews_list_match:
        return int(reviews_list_match.group(1))

    for pattern in (
        r'"totalReviewCount":(\d+)',
        r'"totalCount":(\d+)',
    ):
        match = re.search(pattern, stream_text)
        if match:
            return int(match.group(1))
    return None


def _extract_sample_review_dates(stream_text: str, limit: int = 5) -> list[str]:
    matches = re.findall(r'"formattedDate":"(\d{2}/\d{2}/\d{4})"', stream_text)
    deduplicated: list[str] = []
    for value in matches:
        if value not in deduplicated:
            deduplicated.append(value)
        if len(deduplicated) >= limit:
            break
    return deduplicated


def _extract_reviews_connection(payload: dict[str, Any]) -> dict[str, Any]:
    data = payload.get("data") or {}
    listing_variant = data.get("listingVariant") or {}
    reviews_list = listing_variant.get("reviewslist") or {}
    connection = reviews_list.get("reviews") or {}

    if not isinstance(connection, dict):
        raise ValueError("Wayfair review response did not contain reviewslist.reviews")
    return connection


def _request_bytes(
    url: str,
    method: str,
    headers: dict[str, str],
    timeout_seconds: int,
    body: bytes | None = None,
    proxy_url: str | None = None,
) -> bytes:
    transient_http_codes = {408, 409, 425, 429, 500, 502, 503, 504}
    transient_errors = (
        URLError,
        TimeoutError,
        ConnectionError,
        ConnectionResetError,
        http.client.RemoteDisconnected,
        http.client.IncompleteRead,
        ssl.SSLError,
    )

    last_exception: Exception | None = None
    for attempt in range(1, DEFAULT_REQUEST_RETRY_COUNT + 1):
        request = Request(url=url, data=body, headers=headers, method=method)
        try:
            if proxy_url:
                opener = build_opener(
                    ProxyHandler(
                        {
                            "http": proxy_url,
                            "https": proxy_url,
                        }
                    )
                )
                response_context = opener.open(request, timeout=timeout_seconds)
            else:
                response_context = urlopen(request, timeout=timeout_seconds)

            with response_context as response:
                raw = response.read()
                encoding = (response.headers.get("Content-Encoding") or "").lower()
                if encoding == "gzip":
                    return gzip.decompress(raw)
                return raw
        except HTTPError as exc:
            message = exc.read().decode("utf-8", errors="ignore")
            if exc.code not in transient_http_codes or attempt >= DEFAULT_REQUEST_RETRY_COUNT:
                raise RuntimeError(f"HTTP {exc.code} when requesting {url}: {message[:400]}") from exc
            last_exception = exc
        except transient_errors as exc:
            curl_binary = _find_curl_binary()
            if curl_binary:
                payload, status_code, error_text = _request_bytes_with_curl(
                    curl_binary=curl_binary,
                    url=url,
                    method=method,
                    headers=headers,
                    timeout_seconds=timeout_seconds,
                    body=body,
                    proxy_url=proxy_url,
                )
                if status_code is not None and 200 <= status_code < 300:
                    return payload

                message = error_text or payload.decode("utf-8", errors="ignore")
                if status_code is None:
                    if attempt >= DEFAULT_REQUEST_RETRY_COUNT:
                        raise RuntimeError(f"Network error when requesting {url}: {exc}") from exc
                    last_exception = exc
                elif status_code not in transient_http_codes or attempt >= DEFAULT_REQUEST_RETRY_COUNT:
                    raise RuntimeError(f"HTTP {status_code} when requesting {url}: {message[:400]}") from exc
                else:
                    last_exception = RuntimeError(f"HTTP {status_code} when requesting {url}: {message[:400]}")
            elif attempt >= DEFAULT_REQUEST_RETRY_COUNT:
                raise RuntimeError(f"Network error when requesting {url}: {exc}") from exc
            else:
                last_exception = exc

        # Wayfair occasionally closes long-lived review connections mid-stream.
        # A short backoff gives the next attempt a better chance to complete.
        time.sleep(min(2 ** (attempt - 1), 4))

    raise RuntimeError(f"Network error when requesting {url}: {last_exception}")


def _find_curl_binary() -> str | None:
    return shutil.which("curl.exe") or shutil.which("curl")


def _request_bytes_with_curl(
    *,
    curl_binary: str,
    url: str,
    method: str,
    headers: dict[str, str],
    timeout_seconds: int,
    body: bytes | None = None,
    proxy_url: str | None = None,
) -> tuple[bytes, int | None, str]:
    fd, header_path_str = tempfile.mkstemp(prefix="wayfair_curl_headers_", suffix=".txt")
    os.close(fd)

    header_path = Path(header_path_str)
    args = [
        curl_binary,
        "--silent",
        "--show-error",
        "--location",
        "--compressed",
        "--max-time",
        str(timeout_seconds),
        "--request",
        method,
        "--dump-header",
        str(header_path),
        "--output",
        "-",
        url,
    ]
    if proxy_url:
        args.extend(["--proxy", proxy_url])

    for header_name, header_value in headers.items():
        args.extend(["-H", f"{header_name}: {header_value}"])

    stdin_bytes = None
    if body is not None:
        args.extend(["--data-binary", "@-"])
        stdin_bytes = body

    try:
        completed = subprocess.run(
            args,
            input=stdin_bytes,
            capture_output=True,
            check=False,
        )
        header_bytes = header_path.read_bytes() if header_path.exists() else b""
    finally:
        try:
            header_path.unlink()
        except OSError:
            pass

    status_code = _extract_last_http_status(header_bytes)
    stderr_text = completed.stderr.decode("utf-8", errors="ignore").strip()
    return completed.stdout, status_code, stderr_text


def _extract_last_http_status(header_bytes: bytes) -> int | None:
    matches = re.findall(br"HTTP/\d(?:\.\d)?\s+(\d{3})", header_bytes)
    if not matches:
        return None
    try:
        return int(matches[-1].decode("ascii"))
    except ValueError:
        return None


def _sleep_for_interval_range_ms(interval_range_ms: tuple[int, int] | None) -> None:
    if not interval_range_ms:
        return

    min_ms, max_ms = interval_range_ms
    if max_ms <= 0:
        return

    # Using a small random delay between review pages helps the request pattern
    # look less machine-like than a perfectly even burst of GraphQL pagination.
    sleep_ms = random.randint(max(0, min_ms), max(0, max_ms))
    if sleep_ms > 0:
        time.sleep(sleep_ms / 1000)


def _coerce_date(value: str | date | None) -> date | None:
    if value is None:
        return None
    if isinstance(value, date):
        return value
    return datetime.strptime(value, "%Y-%m-%d").date()


def _add_months(anchor: date, months: int) -> date:
    raw_month = (anchor.year * 12 + (anchor.month - 1)) + months
    year = raw_month // 12
    month = raw_month % 12 + 1
    return date(year, month, 1)


def _add_months_preserving_day(anchor: date, months: int) -> date:
    first_of_target_month = _add_months(anchor.replace(day=1), months)
    if first_of_target_month.month == 12:
        first_of_next_month = date(first_of_target_month.year + 1, 1, 1)
    else:
        first_of_next_month = date(first_of_target_month.year, first_of_target_month.month + 1, 1)
    last_day_of_target_month = (first_of_next_month - timedelta(days=1)).day
    return date(first_of_target_month.year, first_of_target_month.month, min(anchor.day, last_day_of_target_month))


def _safe_int(value: Any) -> int | None:
    cleaned = _clean_text(value)
    if not cleaned:
        return None
    try:
        return int(cleaned)
    except (TypeError, ValueError):
        return None


def _clean_text(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        cleaned = value.strip()
    else:
        cleaned = str(value).strip()
    return cleaned or None
