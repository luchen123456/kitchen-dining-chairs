from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

from crawler.review_common import (
    DEFAULT_CURL_TEMPLATE_PATH,
    DEFAULT_RECENT_REVIEW_SORT,
    DEFAULT_TIMEOUT_SECONDS,
    build_review_window,
    count_recent_reviews,
    extract_sku_from_product_url,
    load_curl_template,
    normalize_review_sort,
)
from utils.final_result import (
    FINAL_IMAGES_DIR_NAME,
    FINAL_RESULT_DEFAULT_NAME,
    FINAL_RESULT_XLSX_NAME,
    build_final_result_rows,
    read_rows_csv,
    write_rows_csv,
    write_rows_xlsx,
)
from utils.logger import configure_logger


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Backfill recent_review_earliest_seen into the SKU-deduplicated CSV and rebuild final outputs."
    )
    parser.add_argument("--input", default="output/merged_result_all_dedup_by_sku.csv", help="Input CSV path")
    parser.add_argument("--output", help="Output CSV path; defaults to updating --input in place")
    parser.add_argument("--final-output", help="Final merged CSV path; defaults to <input-dir>/merged_result.csv")
    parser.add_argument("--xlsx-output", help="Final merged XLSX path; defaults to <input-dir>/merged_result.xlsx")
    parser.add_argument("--images-dir", help="Final merged image dir; defaults to <input-dir>/merged_result_images")
    parser.add_argument("--curl-file", default=str(DEFAULT_CURL_TEMPLATE_PATH), help="Path to wayfair.txt")
    parser.add_argument(
        "--window-mode",
        choices=("rolling_6m", "rolling_180", "calendar_6m"),
        help="Override review window mode; defaults to each row's value when present",
    )
    parser.add_argument("--window-end", help="Override window end date in YYYY-MM-DD")
    parser.add_argument("--sort", help="Override review sort; defaults to each row's review_sort_used")
    parser.add_argument("--batch-size", type=int, default=10, help="Review page size")
    parser.add_argument("--max-pages-per-product", type=int, default=0, help="Optional page cap per product")
    parser.add_argument("--timeout-seconds", type=int, default=DEFAULT_TIMEOUT_SECONDS, help="Per-request timeout")
    parser.add_argument("--proxy", action="append", dest="proxies", help="HTTP(S) proxy URL; repeat to add more")
    parser.add_argument("--proxy-file", help="Text file with one proxy per line")
    parser.add_argument(
        "--skip-existing",
        action="store_true",
        help="Skip rows where recent_review_earliest_seen already has a value",
    )
    parser.add_argument(
        "--flush-every",
        type=int,
        default=10,
        help="Persist the working CSV every N updated rows; 1 writes after every updated row",
    )
    parser.add_argument("--max-products", type=int, default=0, help="Stop after N processed products; 0 means all")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    input_path = Path(args.input).expanduser().resolve()
    output_path = Path(args.output).expanduser().resolve() if args.output else input_path
    final_output_path = (
        Path(args.final_output).expanduser().resolve()
        if args.final_output
        else input_path.with_name(FINAL_RESULT_DEFAULT_NAME)
    )
    xlsx_output_path = (
        Path(args.xlsx_output).expanduser().resolve()
        if args.xlsx_output
        else input_path.with_name(FINAL_RESULT_XLSX_NAME)
    )
    images_dir = (
        Path(args.images_dir).expanduser().resolve()
        if args.images_dir
        else input_path.with_name(FINAL_IMAGES_DIR_NAME)
    )

    log_path = input_path.with_name(f"{output_path.stem}_backfill_recent_review_earliest_seen.log")
    logger = configure_logger(log_path)
    rows, fieldnames = read_rows_csv(input_path)
    template = load_curl_template(Path(args.curl_file))
    proxies = _load_proxies(args.proxy_file, args.proxies)

    processed = 0
    updated = 0
    skipped = 0
    last_flushed_updated = 0

    if "recent_review_earliest_seen" not in fieldnames:
        insertion_after = "recent_review_stop_reason"
        if insertion_after in fieldnames:
            insert_index = fieldnames.index(insertion_after) + 1
            fieldnames.insert(insert_index, "recent_review_earliest_seen")
        else:
            fieldnames.append("recent_review_earliest_seen")

    for index, row in enumerate(rows, start=1):
        if args.max_products and processed >= args.max_products:
            break

        if args.skip_existing and str(row.get("recent_review_earliest_seen") or "").strip():
            skipped += 1
            continue

        product_url = str(row.get("product_url") or "").strip()
        node_id = str(row.get("review_node_id") or "").strip()
        if not product_url or not node_id:
            row["recent_review_earliest_seen"] = ""
            skipped += 1
            logger.warning("Row %s skipped because product_url or review_node_id is missing", index)
            continue

        row_window_mode = str(row.get("recent_review_window_mode") or "").strip() or "rolling_6m"
        row_window_end = str(row.get("recent_review_window_end") or "").strip() or None
        row_sort = str(row.get("review_sort_used") or "").strip() or DEFAULT_RECENT_REVIEW_SORT
        review_window = build_review_window(
            window_end=args.window_end or row_window_end,
            mode=args.window_mode or row_window_mode,
        )
        sort_to_use = normalize_review_sort(args.sort or row_sort, fallback=template.default_sort)
        proxy_url = proxies[processed % len(proxies)] if proxies else None
        sku = str(row.get("sku") or "").strip() or extract_sku_from_product_url(product_url) or ""

        logger.info(
            "Backfilling row %s: sku=%s proxy=%s window=%s..%s sort=%s",
            index,
            sku or "<missing>",
            proxy_url or "<none>",
            review_window.start_date,
            review_window.end_date,
            sort_to_use,
        )
        stats = count_recent_reviews(
            template=template,
            node_id=node_id,
            review_window=review_window,
            product_url=product_url,
            sort=sort_to_use,
            batch_size=args.batch_size,
            max_pages=args.max_pages_per_product,
            timeout_seconds=args.timeout_seconds,
            proxy_url=proxy_url,
        )
        row["recent_review_earliest_seen"] = _stringify_date(stats.earliest_review_date)
        processed += 1
        updated += 1

        if args.flush_every > 0 and updated - last_flushed_updated >= args.flush_every:
            write_rows_csv(rows, fieldnames, output_path)
            last_flushed_updated = updated
            logger.info("Flushed working CSV after %s updated rows", updated)

    write_rows_csv(rows, fieldnames, output_path)
    final_rows, final_fieldnames = build_final_result_rows(rows, images_dir)
    write_rows_csv(final_rows, final_fieldnames, final_output_path)
    write_rows_xlsx(final_rows, final_fieldnames, xlsx_output_path)

    print(
        f"Backfilled recent_review_earliest_seen for {updated} rows "
        f"(skipped={skipped}) into {output_path}"
    )
    print(f"Rebuilt final merged CSV at {final_output_path}")
    print(f"Rebuilt final merged XLSX at {xlsx_output_path}")
    return 0


def _load_proxies(proxy_file: str | None, proxy_args: list[str] | None) -> list[str]:
    raw_values: list[str] = []
    for raw_proxy in proxy_args or []:
        cleaned = str(raw_proxy or "").strip()
        if cleaned:
            raw_values.append(cleaned)

    if proxy_file:
        proxy_path = Path(proxy_file).expanduser().resolve()
        if proxy_path.is_file():
            for line in proxy_path.read_text(encoding="utf-8").splitlines():
                cleaned = line.strip()
                if cleaned and not cleaned.startswith("#"):
                    raw_values.append(cleaned)

    proxies: list[str] = []
    for raw_value in raw_values:
        if raw_value not in proxies:
            proxies.append(raw_value)
    return proxies


def _stringify_date(value: Any) -> str:
    if value is None:
        return ""
    try:
        return value.isoformat()
    except AttributeError:
        return str(value)


if __name__ == "__main__":
    raise SystemExit(main())
