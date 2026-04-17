"""Terminal entrypoint for PDP detail crawl only."""
from __future__ import annotations

import argparse
import os
import sys
import time
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover - Python < 3.9 fallback
    ZoneInfo = None

sys.path.insert(0, str(Path(__file__).resolve().parent))

from config import load_config
from crawler.detail_crawl import DetailCrawlConfig, crawl_all_details
from crawler.review_common import build_review_window, load_curl_template, normalize_review_sort
from crawler.review_recent_6m import load_node_cache, save_node_cache
from utils.notifications import (
    DEFAULT_NOTIFICATION_CONFIG_PATH,
    FeishuJobNotifier,
    load_notification_config,
)
from utils.sku_dedupe import deduplicate_rows_by_sku, read_rows_csv, write_rows_csv

PROJECT_ROOT = Path(__file__).resolve().parent
DEFAULT_CURL_TEMPLATE_PATH = PROJECT_ROOT / "txt" / "wayfair.txt"
DEFAULT_LIST_CSV = PROJECT_ROOT / "output" / "kitchen_dining_chairs_list_result.csv"
DETAIL_OUTPUT_DIR = PROJECT_ROOT / "output" / "detail"
DEFAULT_DETAIL_CSV = DETAIL_OUTPUT_DIR / "kitchen_dining_chairs_detail_result.csv"
DEFAULT_NODE_CACHE = DETAIL_OUTPUT_DIR / "review_node_cache.json"

DETAIL_RESULT_FIELD_ORDER = [
    "detail_id",
    "product_url",
    "sku",
    "detail_product_name",
    "detail_brand",
    "detail_current_price",
    "detail_original_price",
    "detail_discount_text",
    "detail_rating_value",
    "detail_review_count",
    "detail_category_path",
    "detail_product_description",
    "detail_feature_bullets",
    "detail_material",
    "detail_dimensions",
    "detail_overall_dimensions",
    "detail_overall_product_weight",
    "detail_weight_capacity",
    "detail_upholstery_material",
    "detail_frame_material",
    "detail_leg_color_finish",
    "detail_variant_info",
    "detail_more_image_urls",
    "detail_review_summary",
    "detail_main_image_url",
    "detail_capture_source",
    "detail_fallback_error",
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
    "detail_error",
]


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Crawl Wayfair PDP detail fields and recent 6 month review counts."
    )
    parser.add_argument("--input", default=str(DEFAULT_LIST_CSV), help="Input list CSV path")
    parser.add_argument("--curl-file", default=str(DEFAULT_CURL_TEMPLATE_PATH), help="Path to wayfair.txt")
    parser.add_argument("--detail-output", default=str(DEFAULT_DETAIL_CSV), help="Detail result CSV output path")
    parser.add_argument(
        "--node-cache",
        default=str(DEFAULT_NODE_CACHE),
        help="JSON node cache path for reusing discovered review node ids",
    )
    parser.add_argument(
        "--window-mode",
        choices=("rolling_6m", "rolling_180", "calendar_6m"),
        default="rolling_6m",
        help="How to define the recent review window",
    )
    parser.add_argument(
        "--window-end",
        help="Window end date in YYYY-MM-DD; defaults to today's date in the browser timezone",
    )
    parser.add_argument("--sort", default="DATE_DESC", help="Review sort, e.g. DATE_DESC or latest")
    parser.add_argument("--max-products", type=int, default=5, help="Number of products to crawl; 0 means all")
    parser.add_argument(
        "--resume",
        action="store_true",
        help="Resume from the existing detail output file and skip rows already written there",
    )
    parser.add_argument("--headless", action="store_true", help="Run browser in headless mode")
    parser.add_argument("--slow-mo-ms", type=int, default=100, help="Playwright action delay in milliseconds")
    parser.add_argument(
        "--request-interval-ms",
        type=int,
        default=20_000,
        help="Sleep between products in milliseconds",
    )
    parser.add_argument("--scroll-steps", type=int, default=8, help="How many scrolls to trigger on each PDP")
    parser.add_argument(
        "--challenge-wait-timeout-seconds",
        type=int,
        default=120,
        help="When headed and challenge is detected, wait up to N seconds for manual solve",
    )
    parser.add_argument(
        "--review-batch-size",
        type=int,
        default=10,
        help="How many reviews to request per GraphQL page",
    )
    parser.add_argument(
        "--review-timeout-seconds",
        type=int,
        default=30,
        help="Per-request timeout for review GraphQL calls",
    )
    parser.add_argument(
        "--detail-http-timeout-seconds",
        type=int,
        default=30,
        help="Timeout for the initial direct HTTP detail fetch",
    )
    parser.add_argument(
        "--challenge-retry-waits-minutes",
        default="2,10,30",
        help="Comma-separated cooldowns for detail-page challenge retries",
    )
    parser.add_argument(
        "--review-retry-waits-minutes",
        default="2,10,30",
        help="Comma-separated cooldowns for review API 429/challenge retries",
    )
    parser.add_argument(
        "--products-per-batch",
        type=int,
        default=10,
        help="How many products to crawl in each batch; 0 means run all pending rows in one batch",
    )
    parser.add_argument(
        "--batch-interval-minutes",
        type=int,
        default=10,
        help="How many minutes to wait between batches; only applies when products-per-batch > 0",
    )
    parser.add_argument(
        "--notification-config",
        default=str(DEFAULT_NOTIFICATION_CONFIG_PATH),
        help="Feishu notification config path; defaults to txt/notification.txt",
    )
    parser.add_argument("--disable-notifications", action="store_true", help="Disable Feishu batch notifications")
    parser.add_argument("--proxy", help="Optional HTTP(S) proxy URL for browser and review requests")
    parser.add_argument(
        "--cdp-url",
        help="Optional CDP endpoint for attaching to an existing browser, e.g. http://127.0.0.1:9222 or 146.148.195.47:9222",
    )
    parser.add_argument(
        "--save-html-dir",
        help="Optional directory for saving raw detail HTML fetched during the run",
    )
    parser.add_argument(
        "--firecrawl-api-key",
        help="Optional Firecrawl API key; can also be supplied via FIRECRAWL_API_KEY",
    )
    parser.add_argument(
        "--firecrawl-api-url",
        help="Optional Firecrawl API root, defaults to config firecrawl.api_url",
    )
    parser.add_argument(
        "--firecrawl-timeout-ms",
        type=int,
        help="Firecrawl scrape timeout in milliseconds",
    )
    parser.add_argument(
        "--firecrawl-wait-for-ms",
        type=int,
        help="How long Firecrawl should wait for page rendering before capture",
    )
    parser.add_argument(
        "--firecrawl-only-main-content",
        action="store_true",
        help="Ask Firecrawl to return only the main content block",
    )
    return parser.parse_args()


def _parse_wait_schedule_minutes(raw_value: str) -> tuple[int, ...]:
    values: list[int] = []
    for chunk in str(raw_value or "").split(","):
        cleaned = chunk.strip()
        if not cleaned:
            continue
        minutes = float(cleaned)
        values.append(max(0, int(minutes * 60_000)))
    return tuple(values)


def main() -> int:
    args = parse_args()
    input_path = Path(args.input).expanduser().resolve()
    curl_file_path = Path(args.curl_file).expanduser().resolve()
    detail_output_path = Path(args.detail_output).expanduser().resolve()
    node_cache_path = Path(args.node_cache).expanduser().resolve()
    save_html_dir = Path(args.save_html_dir).expanduser().resolve() if args.save_html_dir else None

    template = load_curl_template(curl_file_path)
    browser_config = load_config()
    if template.user_agent:
        browser_config.browser.user_agent = template.user_agent
    if template.accept_language:
        browser_config.browser.locale = template.accept_language.split(",", 1)[0]
    browser_config.browser.headless = args.headless
    browser_config.browser.slow_mo_ms = args.slow_mo_ms
    browser_config.browser.cdp_url = str(args.cdp_url or "").strip()
    firecrawl_api_key = str(args.firecrawl_api_key or "").strip() or os.getenv("FIRECRAWL_API_KEY", "").strip()
    if firecrawl_api_key:
        browser_config.firecrawl.api_key = firecrawl_api_key
    if args.firecrawl_api_url:
        browser_config.firecrawl.api_url = str(args.firecrawl_api_url).strip()
    if args.firecrawl_timeout_ms is not None:
        browser_config.firecrawl.timeout_ms = max(1_000, args.firecrawl_timeout_ms)
    if args.firecrawl_wait_for_ms is not None:
        browser_config.firecrawl.wait_for_ms = max(0, args.firecrawl_wait_for_ms)
    if args.firecrawl_only_main_content:
        browser_config.firecrawl.only_main_content = True
    browser_config.firecrawl.enabled = bool(
        browser_config.firecrawl.enabled or browser_config.firecrawl.api_key
    )

    window_end = args.window_end or _default_window_end(browser_config.browser.timezone_id)
    review_window = build_review_window(window_end=window_end, mode=args.window_mode)
    review_sort = normalize_review_sort(args.sort, fallback=template.default_sort)

    source_rows, _ = read_rows_csv(input_path)
    deduped_source_rows, _ = deduplicate_rows_by_sku(source_rows)
    existing_detail_rows = _load_existing_detail_rows(detail_output_path) if args.resume else []
    pending_rows = _filter_pending_rows(deduped_source_rows, existing_detail_rows)
    run_rows = _limit_rows_for_this_run(pending_rows, args.max_products)
    node_cache = load_node_cache(node_cache_path) if node_cache_path.exists() else {}
    notifier = _build_notifier(args, detail_output_path)
    challenge_retry_waits_ms = _parse_wait_schedule_minutes(args.challenge_retry_waits_minutes)
    review_retry_waits_ms = _parse_wait_schedule_minutes(args.review_retry_waits_minutes)

    crawl_config = DetailCrawlConfig(
        max_products=0,
        request_interval_ms=args.request_interval_ms,
        scroll_steps=args.scroll_steps,
        save_html=bool(save_html_dir),
        save_html_dir=save_html_dir,
        headless=args.headless,
        challenge_wait_timeout_ms=max(0, args.challenge_wait_timeout_seconds) * 1000,
        challenge_retry_waits_ms=challenge_retry_waits_ms or DetailCrawlConfig.challenge_retry_waits_ms,
        review_batch_size=args.review_batch_size,
        detail_http_timeout_seconds=max(5, args.detail_http_timeout_seconds),
        review_timeout_seconds=args.review_timeout_seconds,
        review_retry_waits_ms=review_retry_waits_ms or DetailCrawlConfig.review_retry_waits_ms,
    )

    batch_size = _resolve_batch_size(args.products_per_batch, len(run_rows))

    print(f"Input rows: {len(source_rows)}")
    print(f"Rows after SKU dedupe: {len(deduped_source_rows)}")
    if args.resume:
        print(f"Existing detail rows loaded: {len(existing_detail_rows)}")
        print(f"Pending rows to crawl: {len(pending_rows)}")
    print(f"Rows to crawl in this run: {len(run_rows)}")
    print(f"Review window: {review_window.start_date} ~ {review_window.end_date}")
    print(f"Review sort: {review_sort}")
    print(f"Proxy: {args.proxy or '<none>'}")
    print(f"CDP: {browser_config.browser.cdp_url or '<none>'}")
    print(
        "Firecrawl fallback: "
        + (
            f"enabled ({browser_config.firecrawl.api_url})"
            if browser_config.firecrawl.enabled
            else "disabled"
        )
    )
    print(
        "Detail challenge retry waits: "
        + ", ".join(f"{wait_ms // 60000}m" for wait_ms in crawl_config.challenge_retry_waits_ms)
    )
    print(
        "Review retry waits: "
        + ", ".join(f"{wait_ms // 60000}m" for wait_ms in crawl_config.review_retry_waits_ms)
    )
    print(f"Products per batch: {batch_size if run_rows else 0}")
    print(f"Batch interval minutes: {max(0, args.batch_interval_minutes)}")

    if not run_rows:
        print("\nNo pending rows to crawl.")
        if existing_detail_rows:
            _print_summary(existing_detail_rows)
        return 0

    all_detail_results = list(existing_detail_rows)
    cursor = 0
    batch_index = 0

    while cursor < len(run_rows):
        batch_index += 1
        batch_rows = run_rows[cursor : cursor + batch_size]
        start_row_no = cursor + 1
        end_row_no = cursor + len(batch_rows)
        print(f"\nStarting batch {batch_index}: pending rows {start_row_no}-{end_row_no} / {len(run_rows)}")

        try:
            batch_results = crawl_all_details(
                deduped_rows=batch_rows,
                template=template,
                review_window=review_window,
                review_sort=review_sort,
                browser_config=browser_config,
                risk_config=browser_config.risk,
                crawl_config=replace(crawl_config),
                proxy_url=args.proxy,
                node_cache=node_cache,
            )
        except Exception as exc:
            _persist_results(all_detail_results, detail_output_path, node_cache_path, node_cache)
            _safe_notify(
                "fatal batch failure",
                lambda exc=exc, batch_index=batch_index, cursor=cursor: notifier.send_failure(
                    exception_text=_build_fatal_failure_text(
                        batch_index=batch_index,
                        processed_count=len(all_detail_results),
                        total_count=len(deduped_source_rows),
                        pending_count=max(0, len(run_rows) - cursor),
                        error_text=str(exc),
                    ),
                    processed_count=len(all_detail_results),
                    total_count=len(deduped_source_rows),
                )
                if notifier
                else None,
            )
            raise

        processed_in_batch = len(batch_results)
        if processed_in_batch <= 0:
            _persist_results(all_detail_results, detail_output_path, node_cache_path, node_cache)
            error_text = (
                f"Batch {batch_index} returned 0 rows for {len(batch_rows)} requested rows. "
                "Stopping to avoid an endless retry loop."
            )
            _safe_notify(
                "empty batch",
                lambda error_text=error_text, batch_index=batch_index: notifier.send_failure(
                    exception_text=error_text,
                    processed_count=len(all_detail_results),
                    total_count=len(deduped_source_rows),
                )
                if notifier
                else None,
            )
            raise RuntimeError(error_text)

        all_detail_results.extend(batch_results)
        _persist_results(all_detail_results, detail_output_path, node_cache_path, node_cache)

        cursor += processed_in_batch
        batch_error_rows = _count_error_rows(batch_results)
        overall_error_rows = _count_error_rows(all_detail_results)
        overall_completed = len(all_detail_results)
        overall_pending = max(0, len(deduped_source_rows) - overall_completed)

        print(
            f"Batch {batch_index} finished: {processed_in_batch} rows, "
            f"batch error rows {batch_error_rows}, overall {overall_completed}/{len(deduped_source_rows)}"
        )
        if processed_in_batch < len(batch_rows):
            print(
                "Batch ended early before consuming the full slice. "
                "The remaining rows stay pending and will be retried in the next batch."
            )

        _safe_notify(
            "batch success",
            lambda batch_index=batch_index, processed_in_batch=processed_in_batch, overall_completed=overall_completed,
            overall_pending=overall_pending, overall_error_rows=overall_error_rows,
            batch_error_rows=batch_error_rows: notifier.send_success(
                processed_count=overall_completed,
                total_count=len(deduped_source_rows),
                error_count=overall_error_rows,
                batch_error_count=batch_error_rows,
                cumulative_error_count=overall_error_rows,
                output_path=detail_output_path,
                completion_text=_build_batch_success_text(
                    batch_index=batch_index,
                    batch_count=processed_in_batch,
                    overall_completed=overall_completed,
                    overall_total=len(deduped_source_rows),
                    overall_pending=overall_pending,
                ),
            )
            if notifier
            else None,
        )

        if batch_error_rows > 0:
            _safe_notify(
                "batch error summary",
                lambda batch_index=batch_index, batch_results=batch_results, overall_completed=overall_completed: notifier.send_failure(
                    exception_text=_build_batch_error_summary(
                        batch_index=batch_index,
                        batch_results=batch_results,
                        output_path=detail_output_path,
                    ),
                    processed_count=overall_completed,
                    total_count=len(deduped_source_rows),
                )
                if notifier
                else None,
            )

        if cursor < len(run_rows) and args.batch_interval_minutes > 0:
            wait_seconds = max(0, args.batch_interval_minutes) * 60
            next_batch_no = batch_index + 1
            print(
                f"Waiting {args.batch_interval_minutes} minute(s) before batch {next_batch_no}. "
                f"Remaining rows in this run: {len(run_rows) - cursor}"
            )
            time.sleep(wait_seconds)

    print(f"\nDetail results saved: {detail_output_path}")
    print(f"Node cache saved: {node_cache_path}")
    _print_summary(all_detail_results)
    return 0


def _default_window_end(browser_timezone_id: str) -> str:
    if ZoneInfo is None:
        return datetime.now().date().isoformat()

    try:
        return datetime.now(ZoneInfo(browser_timezone_id)).date().isoformat()
    except Exception:
        return datetime.now().date().isoformat()


def _detail_fieldnames(detail_results: list[dict[str, object]]) -> list[str]:
    fieldnames = list(DETAIL_RESULT_FIELD_ORDER)
    seen = set(fieldnames)
    for row in detail_results:
        for field_name in row.keys():
            if field_name in seen:
                continue
            fieldnames.append(field_name)
            seen.add(field_name)
    return fieldnames


def _load_existing_detail_rows(detail_output_path: Path) -> list[dict[str, str]]:
    if not detail_output_path.exists():
        return []
    existing_rows, _ = read_rows_csv(detail_output_path)
    return existing_rows


def _filter_pending_rows(
    deduped_rows: list[dict[str, str]],
    existing_detail_rows: list[dict[str, str]],
) -> list[dict[str, str]]:
    if not existing_detail_rows:
        return deduped_rows

    completed_urls = {
        str(row.get("product_url") or "").strip()
        for row in existing_detail_rows
        if not _row_has_error(row)
        if str(row.get("product_url") or "").strip()
    }
    completed_detail_ids = {
        str(row.get("detail_id") or "").strip()
        for row in existing_detail_rows
        if not _row_has_error(row)
        if str(row.get("detail_id") or "").strip()
    }

    pending_rows: list[dict[str, str]] = []
    for row in deduped_rows:
        detail_id = _build_detail_id_from_list_row(row)
        product_url = str(row.get("product_url") or "").strip()
        if detail_id and detail_id in completed_detail_ids:
            continue
        if product_url and product_url in completed_urls:
            continue
        pending_rows.append(row)
    return pending_rows


def _build_detail_id_from_list_row(row: dict[str, str]) -> str:
    page_no = _safe_int(row.get("page_no"))
    rank_on_page = _safe_int(row.get("rank_on_page"))
    if page_no is None or rank_on_page is None:
        return ""
    return f"detail{page_no:02d}{rank_on_page:02d}"


def _safe_int(value: object) -> int | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return int(float(text))
    except (TypeError, ValueError):
        return None


def _limit_rows_for_this_run(rows: list[dict[str, str]], max_products: int) -> list[dict[str, str]]:
    if max_products <= 0:
        return rows
    return rows[:max_products]


def _resolve_batch_size(products_per_batch: int, total_rows: int) -> int:
    if total_rows <= 0:
        return 0
    if products_per_batch <= 0:
        return total_rows
    return max(1, min(products_per_batch, total_rows))


def _persist_results(
    detail_results: list[dict[str, object]],
    detail_output_path: Path,
    node_cache_path: Path,
    node_cache: dict[str, dict[str, str]],
) -> None:
    detail_output_path.parent.mkdir(parents=True, exist_ok=True)
    write_rows_csv(detail_results, _detail_fieldnames(detail_results), detail_output_path)
    save_node_cache(node_cache_path, node_cache)


def _build_notifier(args: argparse.Namespace, detail_output_path: Path) -> FeishuJobNotifier | None:
    if args.disable_notifications:
        print("Feishu notifications disabled by CLI.")
        return None

    config_path = Path(args.notification_config).expanduser()
    try:
        notification_config = load_notification_config(config_path)
    except Exception as exc:  # noqa: BLE001 - notifications must not stop the run.
        print(f"Unable to load Feishu notification config from {config_path}: {exc}")
        return None

    if not notification_config.enabled:
        print(f"Feishu notifications disabled; no targets found in {config_path}")
        return None

    print(f"Feishu notifications enabled from {config_path}")
    return FeishuJobNotifier(
        notification_config,
        job_name=f"Wayfair detail crawl: {detail_output_path.stem}",
    )


def _safe_notify(action: str, callback: Any) -> None:
    try:
        callback()
    except Exception as exc:  # noqa: BLE001 - notifications must never block crawling.
        print(f"Unable to send Feishu {action} notification: {exc}")


def _count_error_rows(rows: list[dict[str, object]] | list[dict[str, str]]) -> int:
    return sum(1 for row in rows if _row_has_error(row))


def _row_has_error(row: dict[str, object] | dict[str, str]) -> bool:
    return bool(_row_error_text(row))


def _row_error_text(row: dict[str, object] | dict[str, str]) -> str:
    detail_error = str(row.get("detail_error") or "").strip()
    review_error = str(row.get("recent_review_error") or "").strip()
    normalized_review_error = review_error.lower()
    if normalized_review_error.endswith("review node id"):
        review_error = ""
    if str(row.get("recent_review_stop_reason") or "").strip() == "review_node_id_unavailable":
        review_error = ""
    if detail_error and review_error:
        return f"detail_error={detail_error}; recent_review_error={review_error}"
    return detail_error or review_error


def _build_batch_success_text(
    *,
    batch_index: int,
    batch_count: int,
    overall_completed: int,
    overall_total: int,
    overall_pending: int,
) -> str:
    return (
        f"第 {batch_index} 批完成，本批 {batch_count} 条，"
        f"累计 {overall_completed}/{overall_total}，剩余 {overall_pending}"
    )


def _build_batch_error_summary(
    *,
    batch_index: int,
    batch_results: list[dict[str, object]],
    output_path: Path,
    max_items: int = 5,
) -> str:
    error_rows = [row for row in batch_results if _row_has_error(row)]
    lines = [
        f"Batch: {batch_index}",
        f"Batch rows: {len(batch_results)}",
        f"Batch error rows: {len(error_rows)}",
        f"Output CSV: {output_path}",
        "First errors:",
    ]
    for row in error_rows[:max_items]:
        detail_id = str(row.get("detail_id") or "").strip() or "-"
        sku = str(row.get("sku") or "").strip() or "-"
        lines.append(f"- {detail_id} {sku}: {_truncate_text(_row_error_text(row), max_length=180)}")
    if len(error_rows) > max_items:
        lines.append(f"... {len(error_rows) - max_items} more rows; check the CSV for full details.")
    return "\n".join(lines)


def _build_fatal_failure_text(
    *,
    batch_index: int,
    processed_count: int,
    total_count: int,
    pending_count: int,
    error_text: str,
) -> str:
    lines = [
        f"Batch: {batch_index}",
        f"Processed: {processed_count}/{total_count}",
        f"Pending in this run: {pending_count}",
        f"Error: {error_text}",
    ]
    return "\n".join(lines)


def _truncate_text(value: str, max_length: int) -> str:
    cleaned = str(value or "").strip().replace("\r", " ").replace("\n", " ")
    if len(cleaned) <= max_length:
        return cleaned
    return f"{cleaned[: max_length - 3]}..."


def _print_summary(detail_results: list[dict[str, object]]) -> None:
    total = len(detail_results)
    with_node_id = sum(1 for row in detail_results if str(row.get("review_node_id") or "").strip())
    with_recent_review = sum(
        1 for row in detail_results if str(row.get("recent_review_count_6m") or "").strip()
    )
    detail_errors = sum(1 for row in detail_results if str(row.get("detail_error") or "").strip())
    review_errors = sum(
        1
        for row in detail_results
        if str(row.get("recent_review_error") or "").strip()
        and str(row.get("recent_review_stop_reason") or "").strip() != "review_node_id_unavailable"
        and not str(row.get("recent_review_error") or "").strip().lower().endswith("review node id")
    )

    print("\nRun summary:")
    print(f"  detail rows: {total}")
    print(f"  with review_node_id: {with_node_id}")
    print(f"  with recent 6m review count: {with_recent_review}")
    print(f"  detail errors: {detail_errors}")
    print(f"  review errors: {review_errors}")


if __name__ == "__main__":
    raise SystemExit(main())
