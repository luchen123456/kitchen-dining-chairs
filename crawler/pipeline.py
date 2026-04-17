from __future__ import annotations

import argparse
import asyncio
import json
import logging
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from config import AppConfig, build_job_id, load_config
from crawler.risk_guard import CrawlStop, assert_records_or_raise
from parser.detail_page import extract_detail_fields_from_html
from parser.local_html import extract_raw_cards_from_html
from parser.product_parser import ProductParseContext, parse_product_card
from storage.snapshot import save_page_html, save_page_screenshot
from storage.writer import (
    build_detail_parse_csv_path,
    build_final_result_csv_path,
    build_final_result_images_dir,
    build_final_result_xlsx_path,
    build_job_paths,
    build_merged_aggregate_csv_path,
    build_merged_parse_csv_path,
    build_list_parse_csv_path,
    deduplicate_records,
    read_rows_csv,
    resolve_list_parse_csv_path,
    write_csv,
    write_json,
    write_rows_csv,
)
from utils.logger import configure_logger
from utils.final_result import build_final_result_rows, write_rows_xlsx
from utils.sku_dedupe import deduplicate_rows_by_sku

LIST_HTML_FILE_RE = re.compile(r"^(?:list(?:_page)?|page)(\d{1,2})\.html$", re.IGNORECASE)
DETAIL_HTML_FILE_RE = re.compile(r"^(?:detail(?:_page)?)(\d{2})(\d{1,2})\.html$", re.IGNORECASE)
DETAIL_HTML_SIMPLE_FILE_RE = re.compile(r"^(\d{1,2})\.html$", re.IGNORECASE)
LIST_DIR_RE = re.compile(r"^list(\d{1,2})$", re.IGNORECASE)

LIST_RESULT_FIELDS = [
    "list_id",
    "source_html",
    "job_id",
    "source_site",
    "category_name",
    "category_url",
    "page_no",
    "rank_on_page",
    "is_sponsored",
    "product_name",
    "brand",
    "current_price",
    "original_price",
    "discount_text",
    "rating_value",
    "review_count",
    "delivery_text",
    "variant_summary",
    "product_url",
    "main_image_url",
    "crawl_time",
]

DETAIL_RESULT_FIELDS = [
    "list_id",
    "detail_id",
    "source_html",
    "available_fields",
    "sku",
    "product_name",
    "brand",
    "category_path",
    "current_price",
    "original_price",
    "discount_text",
    "rating_value",
    "review_count",
    "product_description",
    "feature_bullets",
    "material",
    "dimensions",
    "overall_dimensions",
    "overall_product_weight",
    "weight_capacity",
    "upholstery_material",
    "frame_material",
    "upholstery_color",
    "leg_color_finish",
    "variant_info",
    "more_image_urls",
    "review_summary",
    "main_image_url",
    "product_url",
    "field_status",
]

MERGED_RESULT_SUMMARY_FIELDS = [
    "list_id",
    "page_no",
    "rank_on_page",
    "detail_id",
    "sku",
    "is_sponsored",
    "product_name",
    "brand",
    "current_price",
    "original_price",
    "discount_text",
    "rating_value",
    "review_count",
    "product_url",
    "main_image_url",
]

PRESERVED_DEDUP_FIELDS = (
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
    "recent_review_latest_seen",
    "recent_review_error",
)

INVALID_DETAIL_SKUS = {"DISPLAYLISTINGID"}
INVALID_DETAIL_TITLE_MARKERS = (
    "rearranged some furniture",
    "access denied",
    "just a moment",
    "verify you are human",
    "captcha",
)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Wayfair offline-first parse pipeline")
    parser.add_argument("--config", help="Path to JSON config file")
    parser.add_argument("--input-list-html", help="Path to a local list HTML file, such as html/list_page/list01.html")
    parser.add_argument("--input-list-dir", help="Path to a local list HTML directory, such as html/list_page")
    parser.add_argument("--input-html", help="Legacy alias for offline list HTML input")
    parser.add_argument("--input-detail-html", help="Path to a local detail HTML file, such as html/detail_page/list01/detail0101.html")
    parser.add_argument("--input-detail-dir", help="Path to a local detail HTML directory, such as html/detail_page/list01")
    parser.add_argument("--detail-test-from", help="Path to a list-results JSON file for small-sample detail-page testing")
    parser.add_argument("--detail-sample-size", type=int, help="Number of detail pages to test from the pool (max 5)")
    parser.add_argument("--url", help="Override category URL")
    parser.add_argument("--category-name", help="Override category name")
    parser.add_argument("--max-pages", type=int, help="Reserved for future use; current MVP still only processes page 1")
    parser.add_argument("--headed", action="store_true", help="Run Chromium in headed mode for the secondary online path")
    parser.add_argument("--no-json", action="store_true", help="Disable JSON output in the secondary online path")
    return parser.parse_args()


def apply_cli_overrides(config: AppConfig, args: argparse.Namespace) -> AppConfig:
    if args.url:
        config.category_url = args.url
    if args.category_name:
        config.category_name = args.category_name
    if args.max_pages is not None:
        config.max_pages = args.max_pages
    if args.headed:
        config.browser.headless = False
    if args.no_json:
        config.output.save_json = False
    if args.detail_sample_size is not None:
        config.detail_test.sample_size = args.detail_sample_size
    return config


def make_crawl_time() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


async def run() -> int:
    args = parse_args()
    config = apply_cli_overrides(load_config(args.config), args)
    job_id = build_job_id(config.job_prefix)

    if args.input_detail_dir:
        return run_offline_detail_dir(config=config, input_dir_path=Path(args.input_detail_dir))

    if args.input_detail_html:
        return run_offline_detail_file(config=config, input_html_path=Path(args.input_detail_html))

    if args.input_list_dir:
        return run_offline_list_inputs(config=config, job_id=job_id, input_path=Path(args.input_list_dir))

    if args.input_list_html:
        return run_offline_list_inputs(config=config, job_id=job_id, input_path=Path(args.input_list_html))

    if args.input_html:
        return run_offline_list_inputs(config=config, job_id=job_id, input_path=Path(args.input_html))

    if args.detail_test_from:
        from crawler.detail_page_test import run_detail_sample_test

        return await run_detail_sample_test(
            config=config,
            job_id=job_id,
            pool_path=Path(args.detail_test_from),
            sample_size=args.detail_sample_size,
        )

    return await run_online(config=config, job_id=job_id)


def run_offline_list_inputs(config: AppConfig, job_id: str, input_path: Path) -> int:
    logger = configure_logger(log_file=None, console=True, name="wayfair.offline.list")
    try:
        list_files = _resolve_list_html_files(input_path)

        for list_file in list_files:
            html_text = list_file.read_text(encoding="utf-8")
            raw_cards = extract_raw_cards_from_html(html_text)
            list_id = _extract_list_id_from_list_html(list_file)
            page_no = _page_no_from_list_id(list_id)

            logger.info("Parsing list %s from %s", list_id, list_file)
            logger.info("List %s raw cards: %s", list_id, len(raw_cards))

            parse_context = ProductParseContext(
                job_id=job_id,
                source_site=config.source_site,
                category_name=config.category_name,
                category_url=config.category_url,
                page_no=page_no,
                crawl_time=make_crawl_time(),
            )
            records = [
                parse_product_card(raw_card=raw_card, rank_on_page=index + 1, context=parse_context)
                for index, raw_card in enumerate(raw_cards)
            ]
            report = assert_records_or_raise(records, config.quality)
            unique_records = deduplicate_records(records)
            rows = [_build_list_row(list_id, list_file, record) for record in unique_records]
            rows.sort(key=lambda row: int(row.get("rank_on_page") or 0))
            output_path = build_list_parse_csv_path(config.project_root, config.output, page_no)
            write_rows_csv(rows, output_path, LIST_RESULT_FIELDS)

            logger.info(
                "List %s finished with %s unique records; %s",
                list_id,
                len(unique_records),
                report.to_log_string(),
            )
            logger.info("List CSV written: %s", output_path)

        return 0

    except Exception:
        logger.exception("Unhandled offline list parser failure")
        return 1
    finally:
        _close_logger(logger)


def run_offline_detail_file(config: AppConfig, input_html_path: Path) -> int:
    logger = configure_logger(log_file=None, console=True, name="wayfair.offline.detail.file")
    try:
        detail_file = _resolve_detail_html_file(input_html_path)
        list_id = _extract_list_id_from_detail_path(detail_file)
        detail_id = _extract_detail_id_from_detail_html(detail_file)
        row = _parse_detail_file(detail_file, logger)
        output_path = build_detail_parse_csv_path(config.project_root, config.output, list_id)
        existing_rows = [item for item in read_rows_csv(output_path) if item.get("detail_id") != detail_id]
        if row:
            existing_rows.append(row)
        existing_rows.sort(key=lambda item: item.get("detail_id") or "")
        write_rows_csv(existing_rows, output_path, DETAIL_RESULT_FIELDS)
        logger.info("Detail CSV written: %s", output_path)
        if not row:
            logger.info("Invalid detail row removed from CSV if present: %s/%s", list_id, detail_id)
        merged_output_path = _maybe_write_merged_csv(config, list_id, existing_rows, logger)
        if merged_output_path:
            logger.info("Merged CSV written: %s", merged_output_path)
        return 0

    except Exception:
        logger.exception("Unhandled offline detail-file parser failure")
        return 1
    finally:
        _close_logger(logger)


def run_offline_detail_dir(config: AppConfig, input_dir_path: Path) -> int:
    logger = configure_logger(log_file=None, console=True, name="wayfair.offline.detail.dir")
    try:
        detail_files = _resolve_detail_html_dir(input_dir_path)
        rows = [row for row in (_parse_detail_file(detail_file, logger) for detail_file in detail_files) if row]
        list_ids = {_extract_list_id_from_detail_path(detail_file) for detail_file in detail_files}
        if len(list_ids) != 1:
            raise ValueError(f"Expected one list_id in detail directory, got {sorted(list_ids)}")

        list_id = next(iter(list_ids))
        rows.sort(key=lambda item: item.get("detail_id") or "")
        output_path = build_detail_parse_csv_path(config.project_root, config.output, list_id)
        write_rows_csv(rows, output_path, DETAIL_RESULT_FIELDS)
        logger.info("Detail CSV written: %s", output_path)
        merged_output_path = _maybe_write_merged_csv(config, list_id, rows, logger)
        if merged_output_path:
            logger.info("Merged CSV written: %s", merged_output_path)
        return 0

    except Exception:
        logger.exception("Unhandled offline detail-directory parser failure")
        return 1
    finally:
        _close_logger(logger)


def _build_list_row(list_id: str, source_html: Path, record) -> dict[str, Any]:
    row = record.to_dict()
    row["list_id"] = list_id
    row["source_html"] = str(source_html)
    return row


def _parse_detail_file(detail_file: Path, logger: logging.Logger) -> dict[str, Any] | None:
    html_text = detail_file.read_text(encoding="utf-8")
    detail_fields = extract_detail_fields_from_html(html_text)
    list_id = _extract_list_id_from_detail_path(detail_file)
    detail_id = _extract_detail_id_from_detail_html(detail_file)
    if _is_invalid_detail_payload(detail_fields.to_dict()):
        logger.warning("Skipping invalid detail %s/%s from %s", list_id, detail_id, detail_file)
        return None
    row = _build_detail_row(list_id, detail_id, detail_file, detail_fields.to_dict(), detail_fields.available_fields())
    logger.info(
        "Parsed detail %s/%s from %s with fields: %s",
        list_id,
        detail_id,
        detail_file,
        row["available_fields"] or "none",
    )
    return row


def _build_detail_row(
    list_id: str,
    detail_id: str,
    source_html: Path,
    detail_fields: dict[str, Any],
    available_fields: list[str],
) -> dict[str, Any]:
    row: dict[str, Any] = {
        "list_id": list_id,
        "detail_id": detail_id,
        "source_html": str(source_html),
        "available_fields": " | ".join(available_fields),
    }
    for field_name in DETAIL_RESULT_FIELDS[4:-1]:
        row[field_name] = _serialize_csv_value(detail_fields.get(field_name))
    row["field_status"] = json.dumps(detail_fields.get("field_status") or {}, ensure_ascii=False, sort_keys=True)
    return row


def _maybe_write_merged_csv(
    config: AppConfig,
    list_id: str,
    detail_rows: list[dict[str, Any]],
    logger: logging.Logger,
) -> Path | None:
    detail_rows = [row for row in detail_rows if not _is_invalid_detail_row(row)]
    page_no = _page_no_from_list_id(list_id)
    list_path = resolve_list_parse_csv_path(config.project_root, config.output, page_no)
    if not list_path.is_file():
        logger.warning("Skipping merged CSV because list CSV was not found: %s", list_path)
        return None

    list_rows = read_rows_csv(list_path)
    merged_rows, fieldnames = _merge_list_and_detail_rows(list_rows, detail_rows)
    output_path = build_merged_parse_csv_path(config.project_root, config.output, list_id)
    write_rows_csv(merged_rows, output_path, fieldnames)
    _refresh_merged_aggregate_csv(config, logger)
    return output_path


def _refresh_merged_aggregate_csv(config: AppConfig, logger: logging.Logger) -> None:
    merged_dir = config.project_root / config.output.runs_dir / "merged_list"
    aggregate_path = build_merged_aggregate_csv_path(config.project_root, config.output)
    deduplicated_aggregate_path = aggregate_path.with_name(f"{aggregate_path.stem}_dedup_by_sku.csv")
    final_result_path = build_final_result_csv_path(config.project_root, config.output)
    final_result_xlsx_path = build_final_result_xlsx_path(config.project_root, config.output)
    final_result_images_dir = build_final_result_images_dir(config.project_root, config.output)
    legacy_paths = (
        aggregate_path.with_name(f"{aggregate_path.stem}_compact.csv"),
        aggregate_path.with_name(f"{aggregate_path.stem}_compact_latest.csv"),
    )
    if not merged_dir.is_dir():
        for path in (aggregate_path, deduplicated_aggregate_path, final_result_path, final_result_xlsx_path, *legacy_paths):
            _unlink_if_exists(path, logger)
        return

    merged_files = sorted(path for path in merged_dir.glob("merged_result*.csv") if re.fullmatch(r"merged_result\d{2}\.csv", path.name, flags=re.IGNORECASE))
    if len(merged_files) <= 1:
        removed_any = False
        for path in (aggregate_path, deduplicated_aggregate_path, final_result_path, final_result_xlsx_path, *legacy_paths):
            if _unlink_if_exists(path, logger):
                removed_any = True
        if removed_any:
            logger.info("Merged aggregate CSV removed because only %d merged page file exists", len(merged_files))
        return

    aggregated_rows: list[dict[str, Any]] = []
    fieldnames: list[str] = []
    seen_fields: set[str] = set()

    for merged_file in merged_files:
        rows = read_rows_csv(merged_file)
        if not rows:
            continue
        for field_name in rows[0].keys():
            if field_name in seen_fields:
                continue
            seen_fields.add(field_name)
            fieldnames.append(field_name)
        aggregated_rows.extend(rows)

    if not aggregated_rows:
        for path in (aggregate_path, deduplicated_aggregate_path, final_result_path, final_result_xlsx_path, *legacy_paths):
            _unlink_if_exists(path, logger)
        return

    for path in legacy_paths:
        _unlink_if_exists(path, logger)

    aggregated_rows.sort(key=_merged_sort_key)
    write_rows_csv(aggregated_rows, aggregate_path, fieldnames)
    logger.info("Merged aggregate CSV written: %s", aggregate_path)
    deduplicated_rows, deduplicated_fieldnames = deduplicate_rows_by_sku(aggregated_rows)
    preserved_rows = read_rows_csv(deduplicated_aggregate_path)
    deduplicated_rows, deduplicated_fieldnames = _preserve_existing_deduplicated_fields(
        deduplicated_rows,
        deduplicated_fieldnames,
        preserved_rows,
    )
    write_rows_csv(deduplicated_rows, deduplicated_aggregate_path, deduplicated_fieldnames)
    logger.info("Merged aggregate CSV written with SKU deduplication: %s", deduplicated_aggregate_path)
    final_result_rows, final_result_fieldnames = build_final_result_rows(deduplicated_rows, final_result_images_dir)
    write_rows_csv(final_result_rows, final_result_path, final_result_fieldnames)
    logger.info("Final merged result CSV written: %s", final_result_path)
    write_rows_xlsx(final_result_rows, final_result_fieldnames, final_result_xlsx_path)
    logger.info("Final merged result XLSX written: %s", final_result_xlsx_path)


def _preserve_existing_deduplicated_fields(
    rows: list[dict[str, Any]],
    fieldnames: list[str],
    preserved_rows: list[dict[str, str]],
) -> tuple[list[dict[str, Any]], list[str]]:
    if not rows or not preserved_rows:
        return rows, fieldnames

    preserved_by_key = {
        key: row
        for row in preserved_rows
        if (key := _deduplicated_row_key(row))
    }
    merged_rows: list[dict[str, Any]] = []
    merged_fieldnames = list(fieldnames)

    for row in rows:
        merged_row = dict(row)
        preserved_row = preserved_by_key.get(_deduplicated_row_key(row))
        if preserved_row:
            for field_name in PRESERVED_DEDUP_FIELDS:
                if merged_row.get(field_name) not in (None, ""):
                    continue
                preserved_value = preserved_row.get(field_name)
                if preserved_value in (None, ""):
                    continue
                merged_row[field_name] = preserved_value
                if field_name not in merged_fieldnames:
                    merged_fieldnames.append(field_name)
        merged_rows.append(merged_row)

    return merged_rows, merged_fieldnames


def _deduplicated_row_key(row: dict[str, Any]) -> str | None:
    sku = str(row.get("sku") or "").strip().upper()
    if sku:
        return f"sku:{sku}"

    product_url = str(row.get("product_url") or "").strip()
    if product_url:
        return f"url:{product_url}"
    return None


def _unlink_if_exists(path: Path, logger: logging.Logger) -> bool:
    if not path.exists():
        return False
    try:
        path.unlink()
        return True
    except OSError:
        logger.warning("Unable to remove stale output file because it is in use: %s", path)
        return False


def _merge_list_and_detail_rows(
    list_rows: list[dict[str, Any]],
    detail_rows: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[str]]:
    list_fields = list(list_rows[0].keys()) if list_rows else list(LIST_RESULT_FIELDS)
    detail_fields = list(detail_rows[0].keys()) if detail_rows else list(DETAIL_RESULT_FIELDS)
    list_sku_index: dict[str, list[int]] = {}
    list_identity_index: dict[tuple[str, str], list[int]] = {}
    used_list_indexes: set[int] = set()

    for index, list_row in enumerate(list_rows):
        list_sku = _extract_sku_from_url(list_row.get("product_url"))
        if list_sku:
            list_sku_index.setdefault(list_sku, []).append(index)

        identity = _product_identity(list_row.get("product_name"), list_row.get("brand"))
        if identity:
            list_identity_index.setdefault(identity, []).append(index)

    merged_rows: list[dict[str, Any]] = []
    for detail_row in detail_rows:
        matched_index = _find_matching_list_index(detail_row, list_sku_index, list_identity_index, used_list_indexes)
        matched_list_row = list_rows[matched_index] if matched_index is not None else None
        merged_rows.append(_build_merged_row(matched_list_row, detail_row, list_fields, detail_fields))

    for index, list_row in enumerate(list_rows):
        if index in used_list_indexes:
            continue
        merged_rows.append(_build_merged_row(list_row, None, list_fields, detail_fields))

    merged_rows.sort(key=_merged_sort_key)
    fieldnames = (
        list(MERGED_RESULT_SUMMARY_FIELDS)
        + ["list_sku"]
        + [f"list_{field}" for field in list_fields]
        + [f"detail_{field}" for field in detail_fields]
    )
    return merged_rows, fieldnames


def _find_matching_list_index(
    detail_row: dict[str, Any],
    list_sku_index: dict[str, list[int]],
    list_identity_index: dict[tuple[str, str], list[int]],
    used_list_indexes: set[int],
) -> int | None:
    detail_sku = _normalize_sku(detail_row.get("sku"))
    if detail_sku:
        matched_index = _pop_unused_index(list_sku_index.get(detail_sku), used_list_indexes)
        if matched_index is not None:
            return matched_index

    identity = _product_identity(detail_row.get("product_name"), detail_row.get("brand"))
    if identity:
        matched_index = _pop_unused_index(list_identity_index.get(identity), used_list_indexes)
        if matched_index is not None:
            return matched_index

    return None


def _pop_unused_index(candidates: list[int] | None, used_list_indexes: set[int]) -> int | None:
    if not candidates:
        return None

    while candidates and candidates[0] in used_list_indexes:
        candidates.pop(0)

    if not candidates:
        return None

    matched_index = candidates.pop(0)
    used_list_indexes.add(matched_index)
    return matched_index


def _build_merged_row(
    list_row: dict[str, Any] | None,
    detail_row: dict[str, Any] | None,
    list_fields: list[str],
    detail_fields: list[str],
) -> dict[str, Any]:
    list_row = list_row or {}
    detail_row = detail_row or {}
    list_sku = _extract_sku_from_url(list_row.get("product_url")) or ""
    detail_sku = _normalize_sku(detail_row.get("sku")) or ""
    list_id = _preferred_value(list_row.get("list_id"), detail_row.get("list_id"))

    row: dict[str, Any] = {
        "list_id": list_id,
        "page_no": _preferred_value(list_row.get("page_no"), _page_no_from_list_id(str(list_id or ""))),
        "rank_on_page": _preferred_value(list_row.get("rank_on_page"), ""),
        "detail_id": _preferred_value(detail_row.get("detail_id"), ""),
        "sku": _preferred_value(detail_sku, list_sku),
        "is_sponsored": _preferred_value(list_row.get("is_sponsored"), ""),
        "merge_status": "matched" if list_row and detail_row else "list_only" if list_row else "detail_only",
        "product_name": _preferred_value(detail_row.get("product_name"), list_row.get("product_name")),
        "brand": _preferred_value(detail_row.get("brand"), list_row.get("brand")),
        "current_price": _preferred_value(detail_row.get("current_price"), list_row.get("current_price")),
        "original_price": _preferred_value(detail_row.get("original_price"), list_row.get("original_price")),
        "discount_text": _preferred_value(detail_row.get("discount_text"), list_row.get("discount_text")),
        "rating_value": _preferred_value(detail_row.get("rating_value"), list_row.get("rating_value")),
        "review_count": _preferred_value(detail_row.get("review_count"), list_row.get("review_count")),
        "product_url": _preferred_value(list_row.get("product_url"), detail_row.get("product_url")),
        "main_image_url": _preferred_value(detail_row.get("main_image_url"), list_row.get("main_image_url")),
        "list_sku": list_sku,
    }

    for field_name in list_fields:
        row[f"list_{field_name}"] = list_row.get(field_name, "")
    for field_name in detail_fields:
        row[f"detail_{field_name}"] = detail_row.get(field_name, "")
    return row


def _extract_sku_from_url(url: Any) -> str | None:
    cleaned = str(url or "").strip()
    if not cleaned:
        return None
    match = re.search(r"-([A-Za-z]+\d+)\.html", cleaned, flags=re.IGNORECASE)
    if not match:
        return None
    return match.group(1).upper()


def _normalize_sku(value: Any) -> str | None:
    cleaned = str(value or "").strip().upper()
    return cleaned or None


def _is_invalid_detail_payload(detail_fields: dict[str, Any]) -> bool:
    return _is_invalid_detail_signature(
        sku=detail_fields.get("sku"),
        product_name=detail_fields.get("product_name"),
    )


def _is_invalid_detail_row(detail_row: dict[str, Any]) -> bool:
    return _is_invalid_detail_signature(
        sku=detail_row.get("sku"),
        product_name=detail_row.get("product_name"),
    )


def _is_invalid_detail_signature(sku: Any, product_name: Any) -> bool:
    normalized_sku = _normalize_sku(sku)
    if normalized_sku in INVALID_DETAIL_SKUS:
        return True

    normalized_name = _normalize_text(product_name)
    return any(marker in normalized_name for marker in INVALID_DETAIL_TITLE_MARKERS)


def _product_identity(product_name: Any, brand: Any) -> tuple[str, str] | None:
    normalized_name = _normalize_text(product_name)
    normalized_brand = _normalize_text(brand)
    if not normalized_name:
        return None
    return normalized_name, normalized_brand


def _normalize_text(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip().casefold()


def _preferred_value(*values: Any) -> Any:
    for value in values:
        if value not in (None, ""):
            return value
    return ""


def _merged_sort_key(row: dict[str, Any]) -> tuple[int, int, str]:
    return (
        _safe_int(row.get("page_no"), default=999_999),
        _safe_int(row.get("rank_on_page"), default=999_999),
        str(row.get("detail_id") or ""),
    )


def _safe_int(value: Any, default: int) -> int:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


def _serialize_csv_value(value: Any) -> Any:
    if isinstance(value, list):
        return " | ".join(str(item) for item in value)
    if isinstance(value, dict):
        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    return value


def _resolve_list_html_files(input_path: Path) -> list[Path]:
    resolved = input_path.expanduser().resolve()
    if resolved.is_file():
        if not LIST_HTML_FILE_RE.match(resolved.name):
            raise ValueError(f"List HTML file should match listNN.html or list_pageN.html: {resolved.name}")
        return [resolved]
    if resolved.is_dir():
        candidates = sorted(
            (path for path in resolved.iterdir() if path.is_file() and LIST_HTML_FILE_RE.match(path.name)),
            key=lambda path: _extract_list_id_from_list_html(path),
        )
        if not candidates:
            raise ValueError(f"No list HTML files found under {resolved}")
        return candidates
    raise FileNotFoundError(f"List input path not found: {resolved}")


def _resolve_detail_html_file(input_path: Path) -> Path:
    resolved = input_path.expanduser().resolve()
    if not resolved.is_file():
        raise FileNotFoundError(f"Detail HTML file not found: {resolved}")
    _parse_detail_file_identity(resolved)
    return resolved


def _resolve_detail_html_dir(input_dir: Path) -> list[Path]:
    resolved = input_dir.expanduser().resolve()
    if not resolved.is_dir():
        raise FileNotFoundError(f"Detail HTML directory not found: {resolved}")
    candidates = sorted(
        (path for path in resolved.iterdir() if path.is_file() and _is_supported_detail_html_file(path)),
        key=lambda path: _detail_sort_key(path),
    )
    if not candidates:
        raise ValueError(f"No detail HTML files found under {resolved}")
    return candidates


def _extract_list_id_from_list_html(path: Path) -> str:
    match = LIST_HTML_FILE_RE.match(path.name)
    if not match:
        raise ValueError(f"Unable to derive list_id from list HTML file name: {path.name}")
    return f"list{int(match.group(1)):02d}".lower()


def _extract_list_id_from_detail_path(path: Path) -> str:
    list_no, _ = _parse_detail_file_identity(path)
    return f"list{list_no:02d}".lower()


def _extract_detail_id_from_detail_html(path: Path) -> str:
    list_no, detail_no = _parse_detail_file_identity(path)
    return f"detail{list_no:02d}{detail_no:02d}".lower()


def _detail_sort_key(path: Path) -> tuple[int, int]:
    return _parse_detail_file_identity(path)


def _is_supported_detail_html_file(path: Path) -> bool:
    try:
        _parse_detail_file_identity(path)
    except ValueError:
        return False
    return True


def _parse_detail_file_identity(path: Path) -> tuple[int, int]:
    match = DETAIL_HTML_FILE_RE.match(path.name)
    if match:
        list_no = int(match.group(1))
        detail_no = int(match.group(2))
        parent_match = LIST_DIR_RE.match(path.parent.name)
        if parent_match and int(parent_match.group(1)) != list_no:
            raise ValueError(f"Detail file {path.name} does not match parent directory {path.parent.name}")
        return list_no, detail_no

    parent_match = LIST_DIR_RE.match(path.parent.name)
    simple_match = DETAIL_HTML_SIMPLE_FILE_RE.match(path.name)
    if parent_match and simple_match:
        return int(parent_match.group(1)), int(simple_match.group(1))

    raise ValueError(f"Unsupported detail HTML naming pattern: {path}")


def _page_no_from_list_id(list_id: str) -> int:
    match = re.search(r"(\d{2})$", list_id)
    if not match:
        return 1
    return int(match.group(1))


async def run_online(config: AppConfig, job_id: str) -> int:
    from playwright.async_api import async_playwright

    from crawler.browser import close_browser_session, create_browser_context
    from crawler.list_page import WayfairListPageCrawler
    from crawler.pagination import WayfairPaginationPlanner

    planner = WayfairPaginationPlanner()
    page_targets = planner.build_targets(config.category_url, config.max_pages)
    job_paths = build_job_paths(config.project_root, config.output, job_id, [target.page_no for target in page_targets])
    logger = configure_logger(log_file=job_paths.log_file, console=True, name="wayfair.online")

    if config.max_pages > 1:
        logger.warning(
            "max_pages=%s requested, but current planner intentionally keeps only page 1 enabled.",
            config.max_pages,
        )

    crawler = WayfairListPageCrawler(config=config, logger=logger)
    all_records = []
    playwright = None
    page = None
    session = None

    logger.info("Job %s started for %s", job_id, config.category_url)
    logger.info("Artifacts will be written under %s", job_paths.run_dir)

    try:
        playwright = await async_playwright().start()
        session = await create_browser_context(playwright, config, logger)
        page = session.page

        for target in page_targets:
            logger.info("Crawling page %s: %s", target.page_no, target.url)
            records = await crawler.crawl_page(
                page=page,
                parse_context=ProductParseContext(
                    job_id=job_id,
                    source_site=config.source_site,
                    category_name=config.category_name,
                    category_url=config.category_url,
                    page_no=target.page_no,
                    crawl_time=make_crawl_time(),
                ),
            )
            report = assert_records_or_raise(records, config.quality)

            if config.output.save_html:
                await save_page_html(page, job_paths.html_files[target.page_no])
            if config.output.save_screenshot:
                await save_page_screenshot(page, job_paths.screenshot_files[target.page_no])

            all_records.extend(records)
            logger.info("Page %s extracted %s records", target.page_no, len(records))
            logger.info("Page %s quality: %s", target.page_no, report.to_log_string())

        unique_records = deduplicate_records(all_records)
        write_csv(unique_records, job_paths.csv_file)
        logger.info("CSV written: %s", job_paths.csv_file)

        if config.output.save_json:
            write_json(unique_records, job_paths.json_file)
            logger.info("JSON written: %s", job_paths.json_file)

        logger.info("Job %s finished with %s unique records", job_id, len(unique_records))
        return 0

    except CrawlStop:
        logger.exception("Crawler stopped by risk guard")
        if page:
            await _capture_failure_artifacts(config, job_paths, page, page_targets, logger)
        return 1
    except Exception:
        logger.exception("Unhandled crawler failure")
        if page:
            await _capture_failure_artifacts(config, job_paths, page, page_targets, logger)
        return 1
    finally:
        if session:
            await close_browser_session(session, logger)
        elif playwright:
            await _safe_close("playwright", playwright.stop, logger)
        _close_logger(logger)


async def _capture_failure_artifacts(
    config: AppConfig,
    job_paths,
    page,
    page_targets: Iterable,
    logger: logging.Logger,
) -> None:
    first_target = next(iter(page_targets), None)
    if first_target is None:
        return
    if page.is_closed():
        logger.warning("Skipping failure artifact capture because the page is already closed")
        return
    page_no = first_target.page_no
    try:
        if config.output.save_html:
            await save_page_html(page, job_paths.html_files[page_no])
        if config.output.save_screenshot:
            await save_page_screenshot(page, job_paths.screenshot_files[page_no])
        logger.info("Failure artifacts captured for page %s", page_no)
    except Exception:
        logger.exception("Failed to capture failure artifacts")


async def _safe_close(name: str, close_fn, logger: logging.Logger) -> None:
    try:
        await close_fn()
    except Exception:
        logger.debug("Failed to close %s cleanly", name, exc_info=True)


def _close_logger(logger: logging.Logger) -> None:
    handlers = list(logger.handlers)
    for handler in handlers:
        handler.close()
        logger.removeHandler(handler)


def main() -> int:
    return asyncio.run(run())


if __name__ == "__main__":
    raise SystemExit(main())
