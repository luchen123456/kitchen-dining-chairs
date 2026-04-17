from __future__ import annotations

import argparse
import asyncio
import csv
import json
import random
import time
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

from crawler.review_common import (
    DEFAULT_BATCH_SIZE,
    DEFAULT_CURL_TEMPLATE_PATH,
    DEFAULT_RECENT_REVIEW_SORT,
    DEFAULT_TIMEOUT_SECONDS,
    ReviewSeed,
    ReviewWindow,
    WAYFAIR_REVIEW_OPERATION_NAME,
    build_playwright_cookies,
    build_review_window,
    count_recent_reviews,
    extract_review_seed_from_graphql_payload,
    extract_review_seed_from_html,
    extract_sku_from_product_url,
    fetch_product_html,
    load_curl_template,
    normalize_product_url_for_request,
    normalize_review_sort,
)
from utils.logger import configure_logger
from utils.notifications import (
    DEFAULT_NOTIFICATION_CONFIG_PATH,
    FeishuJobNotifier,
    load_notification_config,
)
from utils.final_result import (
    FINAL_IMAGES_DIR_NAME,
    FINAL_RESULT_DEFAULT_NAME,
    FINAL_RESULT_XLSX_NAME,
    build_final_result_rows,
    write_rows_xlsx,
)

DEFAULT_REVIEW_OUTPUT_DIR = Path("output/review")
DEFAULT_REVIEW_NODE_CACHE_PATH = DEFAULT_REVIEW_OUTPUT_DIR / "review_node_cache.json"

REVIEW_6M_FIELDS = [
    "review_node_id",
    "review_node_id_source",
    "review_sort_used",
    "recent_review_window_mode",
    "recent_review_window_start",
    "recent_review_window_end",
    "recent_review_count_6m",
    "recent_review_total_count_api",
    "recent_review_pages_fetched",
    "recent_review_seen_count",
    "recent_review_complete",
    "recent_review_stop_reason",
    "recent_review_earliest_seen",
    "recent_review_latest_seen",
    "recent_review_error",
]

DROPPED_REVIEW_FIELDS = {
    "earliest_review_date",
}
LEGACY_REVIEW_FIELD_ALIASES: dict[str, str] = {}


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Batch supplement recent 6 month review counts for Wayfair product URLs."
    )
    parser.add_argument("--input", default="output/merged_result_all_dedup_by_sku.csv", help="Input CSV that contains product_url and preferably sku")
    parser.add_argument(
        "--output",
        help="Output CSV path for the SKU-deduplicated rows with review fields; defaults to updating --input in place",
    )
    parser.add_argument(
        "--xlsx-output",
        help="Output XLSX path; defaults to <input-dir>/merged_result.xlsx",
    )
    parser.add_argument(
        "--images-dir",
        help="Directory for merged_result image paths; defaults to <input-dir>/merged_result_images",
    )
    parser.add_argument("--curl-file", default=str(DEFAULT_CURL_TEMPLATE_PATH), help="Path to wayfair.txt or another captured review cURL template")
    parser.add_argument(
        "--window-mode",
        choices=("rolling_6m", "rolling_180", "calendar_6m"),
        default="rolling_6m",
        help="How to define the 6 month window",
    )
    parser.add_argument("--window-end", help="Window end date in YYYY-MM-DD; defaults to today")
    parser.add_argument(
        "--sort",
        help="Review sort to use; accepts values like latest / DATE_DESC and defaults to latest for 6 month counting",
    )
    parser.add_argument("--batch-size", type=int, default=DEFAULT_BATCH_SIZE, help="How many reviews to request per GraphQL page")
    parser.add_argument("--text-only", action="store_true", help="Only count reviews that have non-empty body text")
    parser.add_argument("--max-products", type=int, default=0, help="Stop after N products; 0 means all rows")
    parser.add_argument("--max-pages-per-product", type=int, default=0, help="Optional hard cap per product; 0 means scan until the API is exhausted")
    parser.add_argument("--timeout-seconds", type=int, default=DEFAULT_TIMEOUT_SECONDS, help="Per-request timeout for HTML and GraphQL calls")
    parser.add_argument("--request-interval-ms", type=int, default=300, help="Sleep between products to avoid firing requests back-to-back")
    parser.add_argument("--request-interval-ms-min", type=int, help="Optional random minimum delay between products in milliseconds")
    parser.add_argument("--request-interval-ms-max", type=int, help="Optional random maximum delay between products in milliseconds")
    parser.add_argument("--page-interval-ms-min", type=int, help="Optional random minimum delay between review pages in milliseconds")
    parser.add_argument("--page-interval-ms-max", type=int, help="Optional random maximum delay between review pages in milliseconds")
    parser.add_argument("--node-cache", help="Optional JSON/CSV cache created by review_probe or a previous run")
    parser.add_argument("--save-node-cache", help="Optional path for persisting discovered node ids as JSON")
    parser.add_argument("--save-html-dir", help="Optional directory for saving fetched PDP HTML used during node id extraction")
    parser.add_argument("--resume", action="store_true", help="If the output CSV already exists, reuse finished rows and keep going")
    parser.add_argument(
        "--notification-config",
        default=str(DEFAULT_NOTIFICATION_CONFIG_PATH),
        help="Feishu notification config path; defaults to txt/notification.txt",
    )
    parser.add_argument("--disable-notifications", action="store_true", help="Disable Feishu progress and error notifications")
    parser.add_argument(
        "--progress-notification-interval",
        type=int,
        default=25,
        help="Send a Feishu progress notification every N processed rows; 0 disables periodic progress notifications",
    )
    parser.add_argument(
        "--failure-notification-limit",
        type=int,
        default=20,
        help="Maximum per-row failure notifications to send; 0 disables per-row failure notifications",
    )
    parser.add_argument(
        "--continue-on-rate-limit",
        action="store_true",
        help="Keep processing rows after HTTP 429/Too Many Requests; by default the batch stops to avoid noisy failures",
    )
    parser.add_argument(
        "--proxy",
        action="append",
        dest="proxies",
        help="HTTP(S) proxy URL for Wayfair requests; repeat to rotate across multiple proxies",
    )
    parser.add_argument(
        "--proxy-file",
        help="Text file with one HTTP(S) proxy URL per line; blank lines and lines starting with # are ignored",
    )
    parser.add_argument(
        "--proxy-rotate-every",
        type=int,
        default=10,
        help="Use the same proxy for N processed products before switching to the next proxy",
    )
    parser.add_argument(
        "--disable-playwright-fallback",
        action="store_true",
        help="Do not open a browser to capture review node ids when static PDP HTML extraction fails",
    )
    parser.add_argument(
        "--playwright-headful",
        action="store_true",
        help="Launch a visible browser for the node id fallback",
    )
    parser.add_argument(
        "--playwright-slow-mo-ms",
        type=int,
        default=0,
        help="Slow down Playwright fallback browser actions by N milliseconds",
    )
    parser.add_argument(
        "--playwright-scroll-steps",
        type=int,
        default=8,
        help="How many downward scrolls to try while waiting for the reviews GraphQL request",
    )
    parser.add_argument(
        "--playwright-wait-ms",
        type=int,
        default=1500,
        help="Pause between Playwright fallback page actions in milliseconds",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    input_path = Path(args.input).expanduser().resolve()
    output_path = Path(args.output).expanduser().resolve() if args.output else input_path
    output_path.parent.mkdir(parents=True, exist_ok=True)
    final_csv_path = input_path.with_name(FINAL_RESULT_DEFAULT_NAME)
    final_xlsx_path = (
        Path(args.xlsx_output).expanduser().resolve()
        if args.xlsx_output
        else input_path.with_name(FINAL_RESULT_XLSX_NAME)
    )
    final_images_dir = (
        Path(args.images_dir).expanduser().resolve()
        if args.images_dir
        else input_path.with_name(FINAL_IMAGES_DIR_NAME)
    )
    log_path = DEFAULT_REVIEW_OUTPUT_DIR.resolve() / f"{output_path.stem}_recent_review_6m.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)

    logger = configure_logger(log_path)
    notifier = _build_notifier(args, logger, output_path)
    template = load_curl_template(Path(args.curl_file))
    review_window = build_review_window(window_end=args.window_end, mode=args.window_mode)
    # For a rolling time window we want the API ordered by newest reviews first.
    # That lets us stop early once an entire page falls before the target window.
    sort_to_use = normalize_review_sort(args.sort or DEFAULT_RECENT_REVIEW_SORT, fallback=template.default_sort)
    product_interval_range_ms = _resolve_interval_range_ms(
        fixed_ms=args.request_interval_ms,
        min_ms=args.request_interval_ms_min,
        max_ms=args.request_interval_ms_max,
    )
    page_interval_range_ms = _resolve_interval_range_ms(
        fixed_ms=0,
        min_ms=args.page_interval_ms_min,
        max_ms=args.page_interval_ms_max,
    )
    proxies = _load_proxies(args.proxy_file, args.proxies)
    if args.proxy_rotate_every < 1:
        raise ValueError("--proxy-rotate-every must be at least 1")
    save_html_dir = Path(args.save_html_dir).expanduser().resolve() if args.save_html_dir else None
    save_node_cache_path = (
        Path(args.save_node_cache).expanduser().resolve()
        if args.save_node_cache
        else DEFAULT_REVIEW_NODE_CACHE_PATH.resolve()
    )

    logger.info(
        "Review 6m window: mode=%s start=%s end=%s sort=%s",
        review_window.mode,
        review_window.start_date,
        review_window.end_date,
        sort_to_use,
    )
    logger.info(
        "Sleep policy: product_interval_ms=%s-%s page_interval_ms=%s-%s",
        product_interval_range_ms[0],
        product_interval_range_ms[1],
        page_interval_range_ms[0],
        page_interval_range_ms[1],
    )
    if proxies:
        logger.info(
            "Proxy rotation enabled with %s proxies; rotate_every=%s processed products",
            len(proxies),
            args.proxy_rotate_every,
        )

    source_rows, source_fieldnames = read_rows_csv(input_path)
    source_rows = [_normalize_review_field_aliases(row) for row in source_rows]
    loop_total_count = min(len(source_rows), args.max_products) if args.max_products else len(source_rows)
    node_cache = load_node_cache(Path(args.node_cache).expanduser().resolve()) if args.node_cache else {}

    # Resume mode reuses rows that already have a completed result in the existing output.
    existing_rows_by_key: dict[str, dict[str, str]] = {}
    if args.resume and output_path.exists():
        existing_rows, _ = read_rows_csv(output_path)
        existing_rows = [_normalize_review_field_aliases(row) for row in existing_rows]
        existing_rows_by_key = {_row_key(row): row for row in existing_rows}
        for row in existing_rows:
            cache_key = _cache_key(row)
            node_id = str(row.get("review_node_id") or "").strip()
            if cache_key and node_id:
                node_cache[cache_key] = {
                    "node_id": node_id,
                    "node_id_source": str(row.get("review_node_id_source") or "").strip(),
                }
        logger.info("Resume mode loaded %s rows from %s", len(existing_rows_by_key), output_path)

    notification_total_count = _count_rows_to_run(
        source_rows,
        existing_rows_by_key=existing_rows_by_key,
        review_window=review_window,
        sort_to_use=sort_to_use,
        max_products=args.max_products,
    )
    output_rows: list[dict[str, Any]] = []
    processed_count = 0
    notification_processed_count = 0
    failure_notifications_sent = 0
    failure_limit_notice_sent = False

    _safe_notify(
        logger,
        "initial progress",
        lambda: notifier.send_progress(
            processed_count=0,
            total_count=notification_total_count,
            error_count=_count_error_rows(source_rows),
        )
        if notifier
        else None,
    )

    for index, source_row in enumerate(source_rows, start=1):
        if args.max_products and processed_count >= args.max_products:
            break

        key = _row_key(source_row)
        if key in existing_rows_by_key and _row_is_finished(
            existing_rows_by_key[key],
            review_window=review_window,
            sort_to_use=sort_to_use,
        ):
            output_rows.append(existing_rows_by_key[key])
            processed_count += 1
            logger.info("Row %s reused from resume cache: %s", index, key)
            continue

        working_row = dict(source_row)
        product_url = str(working_row.get("product_url") or "").strip()
        sku = str(working_row.get("sku") or "").strip() or extract_sku_from_product_url(product_url) or ""
        proxy_url = _select_proxy(proxies, notification_processed_count, args.proxy_rotate_every)

        logger.info(
            "Row %s starting: sku=%s proxy=%s url=%s",
            index,
            sku or "<missing>",
            _mask_proxy_url(proxy_url) if proxy_url else "<none>",
            product_url or "<missing>",
        )

        try:
            if not product_url:
                raise ValueError("Missing product_url")

            seed = resolve_review_seed(
                row=working_row,
                node_cache=node_cache,
                template=template,
                timeout_seconds=args.timeout_seconds,
                save_html_dir=save_html_dir,
                proxy_url=proxy_url,
                enable_playwright_fallback=not args.disable_playwright_fallback,
                playwright_headful=args.playwright_headful,
                playwright_slow_mo_ms=args.playwright_slow_mo_ms,
                playwright_scroll_steps=args.playwright_scroll_steps,
                playwright_wait_ms=args.playwright_wait_ms,
                logger=logger,
            )
            if seed is None:
                raise ValueError("Failed to resolve review node id")

            stats = count_recent_reviews(
                template=template,
                node_id=seed.node_id,
                review_window=review_window,
                product_url=product_url,
                sort=sort_to_use,
                batch_size=args.batch_size,
                text_only=args.text_only,
                max_pages=args.max_pages_per_product,
                timeout_seconds=args.timeout_seconds,
                page_interval_range_ms=page_interval_range_ms,
                proxy_url=proxy_url,
            )

            working_row.update(
                {
                    "review_node_id": seed.node_id,
                    "review_node_id_source": seed.node_id_source,
                    "review_sort_used": sort_to_use,
                    "recent_review_window_mode": review_window.mode,
                    "recent_review_window_start": review_window.start_date.isoformat(),
                    "recent_review_window_end": review_window.end_date.isoformat(),
                    "recent_review_count_6m": str(stats.recent_review_count),
                    "recent_review_total_count_api": _stringify(stats.total_review_count),
                    "recent_review_pages_fetched": str(stats.pages_fetched),
                    "recent_review_seen_count": str(stats.reviews_seen),
                    "recent_review_complete": "TRUE" if stats.complete else "FALSE",
                    "recent_review_stop_reason": stats.stop_reason,
                    "recent_review_earliest_seen": _stringify_date(stats.earliest_review_date),
                    "recent_review_latest_seen": _stringify_date(stats.latest_review_date),
                    "recent_review_error": "",
                }
            )
            logger.info(
                "Row %s finished: sku=%s recent_6m=%s total=%s pages=%s stop=%s",
                index,
                sku or "<missing>",
                stats.recent_review_count,
                stats.total_review_count,
                stats.pages_fetched,
                stats.stop_reason,
            )
        except Exception as exc:  # noqa: BLE001 - keep the batch running row by row.
            error_text = str(exc)
            if _is_rate_limit_error(error_text) and not args.continue_on_rate_limit:
                logger.error(
                    "Row %s hit rate limit; stopping batch before marking remaining rows failed: %s",
                    index,
                    error_text,
                )
                persisted_rows = _build_persisted_rows(source_rows, output_rows, current_index=index - 1)
                fieldnames = _merged_fieldnames(source_fieldnames)
                write_rows_csv(persisted_rows, fieldnames, output_path)
                if save_node_cache_path:
                    save_node_cache(save_node_cache_path, node_cache)
                _safe_notify(
                    logger,
                    "rate limit",
                    lambda error_text=error_text, sku=sku: notifier.send_failure(
                        exception_text=_build_row_failure_text(
                            row_index=index,
                            product_url=product_url,
                            error_text=(
                                "Rate limit detected; batch stopped without marking this row failed. "
                                f"Resume later with the same command. {error_text}"
                            ),
                        ),
                        processed_count=notification_processed_count,
                        total_count=notification_total_count,
                        sku=sku or None,
                    )
                    if notifier
                    else None,
                )
                return 0

            working_row.update(
                {
                    "review_node_id": str(working_row.get("review_node_id") or ""),
                    "review_node_id_source": str(working_row.get("review_node_id_source") or ""),
                    "review_sort_used": sort_to_use,
                    "recent_review_window_mode": review_window.mode,
                    "recent_review_window_start": review_window.start_date.isoformat(),
                    "recent_review_window_end": review_window.end_date.isoformat(),
                    "recent_review_count_6m": "",
                    "recent_review_total_count_api": "",
                    "recent_review_pages_fetched": "",
                    "recent_review_seen_count": "",
                    "recent_review_complete": "FALSE",
                    "recent_review_stop_reason": "error",
                    "recent_review_earliest_seen": "",
                    "recent_review_latest_seen": "",
                    "recent_review_error": error_text,
                }
            )
            logger.exception("Row %s failed: sku=%s", index, sku or "<missing>")
            if notifier and args.failure_notification_limit > 0:
                row_failure_text = _build_row_failure_text(
                    row_index=index,
                    product_url=product_url,
                    error_text=error_text,
                )
                if failure_notifications_sent < args.failure_notification_limit:
                    _safe_notify(
                        logger,
                        "row failure",
                        lambda row_failure_text=row_failure_text, sku=sku: notifier.send_failure(
                            exception_text=row_failure_text,
                            processed_count=notification_processed_count + 1,
                            total_count=notification_total_count,
                            sku=sku or None,
                        ),
                    )
                    failure_notifications_sent += 1
                elif not failure_limit_notice_sent:
                    _safe_notify(
                        logger,
                        "failure limit",
                        lambda: notifier.send_failure(
                            exception_text=(
                                "Per-row failure notification limit reached; "
                                "additional row errors will be summarized when the batch finishes."
                            ),
                            processed_count=notification_processed_count + 1,
                            total_count=notification_total_count,
                        ),
                    )
                    failure_limit_notice_sent = True

        output_rows.append(working_row)
        processed_count += 1
        notification_processed_count += 1

        # We flush the whole working CSV after each row so the job is resumable even if it is stopped midway.
        persisted_rows = _build_persisted_rows(source_rows, output_rows, current_index=index)
        fieldnames = _merged_fieldnames(source_fieldnames)
        write_rows_csv(persisted_rows, fieldnames, output_path)
        if save_node_cache_path:
            save_node_cache(save_node_cache_path, node_cache)

        if _should_send_progress(
            notification_processed_count,
            notification_total_count,
            args.progress_notification_interval,
        ):
            recent_sku = str(working_row.get("sku") or "").strip() or extract_sku_from_product_url(
                str(working_row.get("product_url") or "")
            )
            _safe_notify(
                logger,
                "progress",
                lambda recent_sku=recent_sku, persisted_rows=persisted_rows: notifier.send_progress(
                    processed_count=notification_processed_count,
                    total_count=notification_total_count,
                    error_count=_count_error_rows(persisted_rows),
                    recent_sku=recent_sku,
                )
                if notifier
                else None,
            )

        if processed_count < loop_total_count:
            _sleep_between_products(product_interval_range_ms)

    persisted_rows = _build_persisted_rows(source_rows, output_rows, current_index=len(output_rows))
    final_error_count = _count_error_rows(persisted_rows)
    fieldnames = _merged_fieldnames(source_fieldnames)
    write_rows_csv(persisted_rows, fieldnames, output_path)
    logger.info("Review-enriched SKU CSV written to %s", output_path)

    final_rows, final_fieldnames = build_final_result_rows(persisted_rows, final_images_dir)
    write_rows_csv(final_rows, final_fieldnames, final_csv_path)
    logger.info("Final merged result CSV written to %s", final_csv_path)
    write_rows_xlsx(final_rows, final_fieldnames, final_xlsx_path)
    logger.info("Final merged result XLSX written to %s", final_xlsx_path)

    if save_node_cache_path:
        save_node_cache(save_node_cache_path, node_cache)
        logger.info("Node cache written to %s", save_node_cache_path)

    _safe_notify(
        logger,
        "final success",
        lambda: notifier.send_success(
            processed_count=notification_processed_count,
            total_count=notification_total_count,
            error_count=final_error_count,
            output_path=output_path,
            completion_text=(
                f"Batch finished; {final_error_count} row errors remain"
                if final_error_count
                else "Batch finished"
            ),
        )
        if notifier
        else None,
    )
    if final_error_count:
        _safe_notify(
            logger,
            "final error summary",
            lambda: notifier.send_failure(
                exception_text=_build_error_summary(persisted_rows, output_path),
                processed_count=notification_processed_count,
                total_count=notification_total_count,
            )
            if notifier
            else None,
        )
    return 0


def _build_notifier(args: argparse.Namespace, logger: Any, output_path: Path) -> FeishuJobNotifier | None:
    if args.disable_notifications:
        logger.info("Feishu notifications disabled by CLI")
        return None

    config_path = Path(args.notification_config).expanduser()
    try:
        notification_config = load_notification_config(config_path)
    except Exception as exc:  # noqa: BLE001 - notification setup must not stop the batch.
        logger.warning("Unable to load Feishu notification config from %s: %s", config_path, exc)
        return None

    if not notification_config.enabled:
        logger.info("Feishu notifications disabled; no targets found in %s", config_path)
        return None

    logger.info("Feishu notifications enabled from %s", config_path)
    return FeishuJobNotifier(
        notification_config,
        job_name=f"Wayfair review 6m: {output_path.stem}",
    )


def _load_proxies(proxy_file: str | None, proxy_args: list[str] | None) -> list[str]:
    raw_values: list[str] = []
    for raw_proxy in proxy_args or []:
        cleaned = str(raw_proxy or "").strip()
        if cleaned:
            raw_values.append(cleaned)

    if proxy_file:
        proxy_path = Path(proxy_file).expanduser().resolve()
        for line in proxy_path.read_text(encoding="utf-8").splitlines():
            cleaned = line.strip()
            if not cleaned or cleaned.startswith("#"):
                continue
            raw_values.append(cleaned)

    proxies: list[str] = []
    for raw_value in raw_values:
        normalized = _normalize_proxy_url(raw_value)
        if normalized not in proxies:
            proxies.append(normalized)
    return proxies


def _normalize_proxy_url(raw_proxy: str) -> str:
    cleaned = str(raw_proxy or "").strip()
    if not cleaned:
        raise ValueError("Proxy URL cannot be empty")
    if "://" not in cleaned:
        cleaned = f"http://{cleaned}"

    parsed = urlsplit(cleaned)
    if parsed.scheme.lower() not in {"http", "https"}:
        raise ValueError(f"Only HTTP(S) proxies are supported by this script: {_mask_proxy_url(cleaned)}")
    if not parsed.hostname:
        raise ValueError(f"Proxy URL must include a host: {_mask_proxy_url(cleaned)}")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError(f"Proxy URL has an invalid port: {_mask_proxy_url(cleaned)}") from exc
    if port is None:
        raise ValueError(f"Proxy URL must include a port: {_mask_proxy_url(cleaned)}")
    return cleaned


def _select_proxy(proxies: list[str], processed_index: int, rotate_every: int) -> str | None:
    if not proxies:
        return None
    group_index = processed_index // max(1, rotate_every)
    return proxies[group_index % len(proxies)]


def _mask_proxy_url(proxy_url: str | None) -> str:
    if not proxy_url:
        return ""
    parsed = urlsplit(proxy_url)
    host = parsed.hostname or ""
    port = f":{parsed.port}" if parsed.port else ""
    auth = "***@" if parsed.username or parsed.password else ""
    return f"{parsed.scheme}://{auth}{host}{port}"


def _safe_notify(logger: Any, action: str, callback: Callable[[], object | None]) -> None:
    try:
        callback()
    except Exception as exc:  # noqa: BLE001 - keep crawler progress independent from Feishu.
        logger.warning("Unable to send Feishu %s notification: %s", action, exc)


def _should_send_progress(processed_count: int, total_count: int, interval: int) -> bool:
    if processed_count <= 0:
        return False
    if total_count > 0 and processed_count >= total_count:
        return True
    return interval > 0 and processed_count % interval == 0


def _count_rows_to_run(
    rows: list[dict[str, str]],
    *,
    existing_rows_by_key: dict[str, dict[str, str]],
    review_window: ReviewWindow,
    sort_to_use: str,
    max_products: int,
) -> int:
    scoped_rows = rows[:max_products] if max_products else rows
    if not existing_rows_by_key:
        return len(scoped_rows)
    return sum(
        1
        for row in scoped_rows
        if not (
            (existing_row := existing_rows_by_key.get(_row_key(row)))
            and _row_is_finished(
                existing_row,
                review_window=review_window,
                sort_to_use=sort_to_use,
            )
        )
    )


def _count_error_rows(rows: list[dict[str, Any]] | list[dict[str, str]]) -> int:
    return sum(1 for row in rows if _row_error_text(row))


def _build_error_summary(rows: list[dict[str, Any]], output_path: Path, max_items: int = 10) -> str:
    error_rows = [row for row in rows if _row_error_text(row)]
    lines = [
        f"Batch finished with {len(error_rows)} row error(s).",
        f"Output CSV: {output_path}",
        "First error rows:",
    ]
    for row in error_rows[:max_items]:
        sku = str(row.get("sku") or "").strip() or extract_sku_from_product_url(
            str(row.get("product_url") or "")
        ) or "<missing>"
        detail_id = str(row.get("detail_id") or "").strip() or "-"
        lines.append(f"- {detail_id} {sku}: {_truncate_for_notification(_row_error_text(row), max_length=180)}")
    if len(error_rows) > max_items:
        lines.append(f"... {len(error_rows) - max_items} more; see recent_review_error in the CSV.")
    return "\n".join(lines)


def _build_row_failure_text(*, row_index: int, product_url: str, error_text: str) -> str:
    lines = [
        f"Row: {row_index}",
        f"Error: {error_text}",
    ]
    if product_url:
        lines.append(f"URL: {product_url}")
    return "\n".join(lines)


def _is_rate_limit_error(error_text: str) -> bool:
    lowered = str(error_text or "").lower()
    return "http 429" in lowered or "too many requests" in lowered


def _row_error_text(row: dict[str, Any] | dict[str, str]) -> str:
    return str(row.get("recent_review_error") or "").strip()


def _truncate_for_notification(value: str, max_length: int) -> str:
    cleaned = str(value or "").strip().replace("\r", " ").replace("\n", " ")
    if len(cleaned) <= max_length:
        return cleaned
    return f"{cleaned[: max_length - 3]}..."


def resolve_review_seed(
    row: dict[str, Any],
    node_cache: dict[str, dict[str, str]],
    template,
    timeout_seconds: int,
    save_html_dir: Path | None,
    proxy_url: str | None = None,
    enable_playwright_fallback: bool = True,
    playwright_headful: bool = False,
    playwright_slow_mo_ms: int = 0,
    playwright_scroll_steps: int = 8,
    playwright_wait_ms: int = 1500,
    logger: Any | None = None,
) -> ReviewSeed | None:
    product_url = str(row.get("product_url") or "").strip()
    sku = str(row.get("sku") or "").strip() or extract_sku_from_product_url(product_url) or ""
    cache_key = _cache_key(row)

    # First reuse any previously discovered node id so we do not reopen / refetch the PDP.
    cached = node_cache.get(cache_key or "")
    if cached and cached.get("node_id"):
        return ReviewSeed(
            product_url=product_url,
            sku=sku or None,
            node_id=str(cached["node_id"]),
            node_id_source=str(cached.get("node_id_source") or "cache"),
        )

    if not product_url:
        return None

    html_text = fetch_product_html(
        product_url=product_url,
        template=template,
        timeout_seconds=timeout_seconds,
        proxy_url=proxy_url,
    )
    if save_html_dir is not None:
        save_html_dir.mkdir(parents=True, exist_ok=True)
        destination = save_html_dir / f"{sku or f'product_{abs(hash(product_url))}'}.html"
        destination.write_text(html_text, encoding="utf-8")

    seed = extract_review_seed_from_html(html_text, product_url=product_url)
    if seed and cache_key:
        node_cache[cache_key] = {
            "node_id": seed.node_id,
            "node_id_source": seed.node_id_source,
        }
        return seed

    if enable_playwright_fallback:
        if logger:
            logger.info(
                "Static PDP HTML did not expose review node id; trying Playwright fallback: sku=%s url=%s",
                sku or "<missing>",
                product_url,
            )
        seed = _resolve_review_seed_with_playwright(
            product_url=product_url,
            template=template,
            timeout_seconds=timeout_seconds,
            save_html_dir=save_html_dir,
            proxy_url=proxy_url,
            headful=playwright_headful,
            slow_mo_ms=playwright_slow_mo_ms,
            scroll_steps=playwright_scroll_steps,
            wait_ms=playwright_wait_ms,
            logger=logger,
        )
        if seed and cache_key:
            node_cache[cache_key] = {
                "node_id": seed.node_id,
                "node_id_source": seed.node_id_source,
            }
    return seed


def _resolve_review_seed_with_playwright(
    *,
    product_url: str,
    template,
    timeout_seconds: int,
    save_html_dir: Path | None,
    proxy_url: str | None,
    headful: bool,
    slow_mo_ms: int,
    scroll_steps: int,
    wait_ms: int,
    logger: Any | None,
) -> ReviewSeed | None:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        pass
    else:
        if logger:
            logger.warning("Playwright fallback skipped because an event loop is already running")
        return None

    return asyncio.run(
        _resolve_review_seed_with_playwright_async(
            product_url=product_url,
            template=template,
            timeout_seconds=timeout_seconds,
            save_html_dir=save_html_dir,
            proxy_url=proxy_url,
            headful=headful,
            slow_mo_ms=slow_mo_ms,
            scroll_steps=scroll_steps,
            wait_ms=wait_ms,
            logger=logger,
        )
    )


async def _resolve_review_seed_with_playwright_async(
    *,
    product_url: str,
    template,
    timeout_seconds: int,
    save_html_dir: Path | None,
    proxy_url: str | None,
    headful: bool,
    slow_mo_ms: int,
    scroll_steps: int,
    wait_ms: int,
    logger: Any | None,
) -> ReviewSeed | None:
    from playwright.async_api import async_playwright

    from config import load_config
    from crawler.browser import close_browser_session, create_browser_context

    config = load_config()
    if template.user_agent:
        config.browser.user_agent = template.user_agent
    if template.accept_language:
        config.browser.locale = template.accept_language.split(",", 1)[0]
    config.browser.headless = not headful
    config.browser.slow_mo_ms = slow_mo_ms
    config.browser.timeout_ms = max(config.browser.timeout_ms, timeout_seconds * 1000)
    config.browser.navigation_timeout_ms = max(config.browser.navigation_timeout_ms, timeout_seconds * 1000)

    normalized_url = normalize_product_url_for_request(product_url) or product_url
    captured_seed: ReviewSeed | None = None

    playwright = None
    session = None
    session_logger = logger or configure_logger(name="review_recent_6m.playwright")

    def on_request(request) -> None:
        nonlocal captured_seed
        if captured_seed is not None:
            return
        if request.method != "POST" or "federation/graphql" not in request.url:
            return
        raw_payload = request.post_data or ""
        try:
            payload = json.loads(raw_payload)
        except json.JSONDecodeError:
            return
        seed = extract_review_seed_from_graphql_payload(
            payload,
            product_url=product_url,
            node_id_source="playwright_graphql_request",
        )
        if seed:
            captured_seed = seed
            if logger:
                logger.info(
                    "Playwright fallback captured %s node id for sku=%s",
                    WAYFAIR_REVIEW_OPERATION_NAME,
                    seed.sku or extract_sku_from_product_url(product_url) or "<missing>",
                )

    try:
        playwright = await async_playwright().start()
        session = await create_browser_context(
            playwright,
            config,
            session_logger,
            proxy_url=proxy_url,
        )
        context = session.context
        page = session.page
        page.on("request", on_request)

        if template.cookie_header:
            await context.add_cookies(build_playwright_cookies(template.cookie_header, normalized_url))

        await page.goto(normalized_url, wait_until="domcontentloaded")
        await page.wait_for_timeout(max(500, wait_ms))

        await _nudge_reviews_graphql_request(page, scroll_steps=scroll_steps, wait_ms=wait_ms)

        html_text = await page.content()
        if save_html_dir is not None:
            save_html_dir.mkdir(parents=True, exist_ok=True)
            sku = extract_sku_from_product_url(product_url)
            destination = save_html_dir / f"{sku or f'product_{abs(hash(product_url))}'}_playwright.html"
            destination.write_text(html_text, encoding="utf-8")

        if captured_seed:
            return captured_seed

        return extract_review_seed_from_html(html_text, product_url=product_url)
    finally:
        if session:
            await close_browser_session(session, session_logger)
        elif playwright:
            await playwright.stop()


async def _nudge_reviews_graphql_request(page, *, scroll_steps: int, wait_ms: int) -> None:
    selectors = [
        '[data-rtl-id="reviewsHeaderButton"]',
        '[data-enzyme-id*="review"]',
        'a[href*="review"]',
        'button:has-text("Reviews")',
        'a:has-text("Reviews")',
    ]
    for selector in selectors:
        try:
            locator = page.locator(selector)
            if await locator.count() > 0:
                await locator.first.click(timeout=1_500)
                await page.wait_for_timeout(max(500, wait_ms))
                break
        except Exception:
            continue

    for _ in range(max(1, scroll_steps)):
        try:
            await page.mouse.wheel(0, 1800)
        except Exception:
            await page.evaluate("window.scrollBy(0, Math.max(800, window.innerHeight || 800))")
        await page.wait_for_timeout(max(250, wait_ms))


def load_node_cache(path: Path) -> dict[str, dict[str, str]]:
    if not path.exists():
        return {}

    if path.suffix.lower() == ".json":
        payload = json.loads(path.read_text(encoding="utf-8"))
        return _normalize_node_cache_payload(payload)

    rows, _ = read_rows_csv(path)
    cache: dict[str, dict[str, str]] = {}
    for row in rows:
        cache_key = _cache_key(row)
        node_id = str(row.get("review_node_id") or row.get("node_id") or "").strip()
        if cache_key and node_id:
            cache[cache_key] = {
                "node_id": node_id,
                "node_id_source": str(row.get("review_node_id_source") or row.get("node_id_source") or "cache").strip(),
            }
    return cache


def save_node_cache(path: Path, node_cache: dict[str, dict[str, str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(node_cache, ensure_ascii=False, indent=2), encoding="utf-8")


def read_rows_csv(path: Path) -> tuple[list[dict[str, str]], list[str]]:
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        rows = list(reader)
        return rows, list(reader.fieldnames or [])


def write_rows_csv(rows: list[dict[str, Any]], fieldnames: list[str], destination: Path) -> None:
    with destination.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow(row)


def _merged_fieldnames(source_fieldnames: list[str]) -> list[str]:
    fieldnames: list[str] = []
    for field_name in source_fieldnames:
        if field_name in DROPPED_REVIEW_FIELDS:
            continue
        normalized_field_name = LEGACY_REVIEW_FIELD_ALIASES.get(field_name, field_name)
        if normalized_field_name not in fieldnames:
            fieldnames.append(normalized_field_name)
    for field_name in REVIEW_6M_FIELDS:
        if field_name not in fieldnames:
            fieldnames.append(field_name)
    return fieldnames


def _normalize_review_field_aliases(row: dict[str, Any] | dict[str, str]) -> dict[str, Any]:
    normalized = dict(row)
    for field_name in DROPPED_REVIEW_FIELDS:
        normalized.pop(field_name, None)
    for legacy_field, current_field in LEGACY_REVIEW_FIELD_ALIASES.items():
        legacy_value = normalized.pop(legacy_field, "")
        if current_field not in normalized or normalized.get(current_field) in (None, ""):
            normalized[current_field] = legacy_value
    return normalized


def _build_persisted_rows(
    source_rows: list[dict[str, str]],
    output_rows: list[dict[str, Any]],
    current_index: int,
) -> list[dict[str, Any]]:
    remaining_rows = [_normalize_review_field_aliases(row) for row in source_rows[current_index:]]
    return list(output_rows) + remaining_rows


def _normalize_node_cache_payload(payload: Any) -> dict[str, dict[str, str]]:
    if isinstance(payload, dict):
        normalized: dict[str, dict[str, str]] = {}
        for key, value in payload.items():
            if not isinstance(value, dict):
                continue
            node_id = str(value.get("node_id") or "").strip()
            if node_id:
                normalized[str(key)] = {
                    "node_id": node_id,
                    "node_id_source": str(value.get("node_id_source") or "cache").strip(),
                }
        return normalized

    if isinstance(payload, list):
        normalized: dict[str, dict[str, str]] = {}
        for item in payload:
            if not isinstance(item, dict):
                continue
            node_id = str(item.get("node_id") or "").strip()
            if not node_id:
                continue
            cache_key = _cache_key(item)
            if cache_key:
                normalized[cache_key] = {
                    "node_id": node_id,
                    "node_id_source": str(item.get("node_id_source") or "cache").strip(),
                }
        return normalized

    return {}


def _cache_key(row: dict[str, Any]) -> str | None:
    sku = str(row.get("sku") or "").strip().upper()
    if sku:
        return f"sku:{sku}"

    product_url = str(row.get("product_url") or "").strip()
    if product_url:
        return f"url:{product_url}"
    return None


def _row_key(row: dict[str, Any]) -> str:
    return _cache_key(row) or f"row:{hash(json.dumps(row, ensure_ascii=False, sort_keys=True, default=str))}"


def _row_is_finished(
    row: dict[str, Any],
    review_window: ReviewWindow,
    sort_to_use: str,
) -> bool:
    if str(row.get("review_sort_used") or "").strip().upper() != sort_to_use.upper():
        return False
    if str(row.get("recent_review_window_mode") or "").strip() != review_window.mode:
        return False
    if str(row.get("recent_review_window_start") or "").strip() != review_window.start_date.isoformat():
        return False
    if str(row.get("recent_review_window_end") or "").strip() != review_window.end_date.isoformat():
        return False

    return str(row.get("recent_review_complete") or "").strip().upper() == "TRUE" or bool(
        str(row.get("recent_review_count_6m") or "").strip()
    )


def _stringify(value: Any) -> str:
    return "" if value is None else str(value)


def _stringify_date(value) -> str:
    return "" if value is None else value.isoformat()


def _resolve_interval_range_ms(
    fixed_ms: int,
    min_ms: int | None,
    max_ms: int | None,
) -> tuple[int, int]:
    if min_ms is None and max_ms is None:
        normalized_fixed_ms = max(0, int(fixed_ms))
        return normalized_fixed_ms, normalized_fixed_ms

    resolved_min = max(0, int(min_ms if min_ms is not None else fixed_ms))
    resolved_max = max(0, int(max_ms if max_ms is not None else resolved_min))
    if resolved_max < resolved_min:
        raise ValueError("Interval max must be greater than or equal to interval min")
    return resolved_min, resolved_max


def _sleep_between_products(interval_range_ms: tuple[int, int]) -> None:
    min_ms, max_ms = interval_range_ms
    if max_ms <= 0:
        return

    # A little randomness between product visits makes the batch feel closer to
    # organic browsing behavior than a perfectly regular fixed interval.
    sleep_ms = min_ms if min_ms == max_ms else random.randint(min_ms, max_ms)
    if sleep_ms > 0:
        time.sleep(sleep_ms / 1000)


if __name__ == "__main__":
    raise SystemExit(main())
