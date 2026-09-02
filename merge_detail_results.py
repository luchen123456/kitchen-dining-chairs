"""Clean detail CSV failures, then merge list and detail into the final merged result."""
from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any, Sequence

sys.path.insert(0, str(Path(__file__).resolve().parent))

from utils.final_result import build_final_result_rows, write_rows_xlsx
from utils.merge_list_detail import merge_list_detail
from utils.sku_dedupe import deduplicate_rows_by_sku, read_rows_csv, write_rows_csv

PROJECT_ROOT = Path(__file__).resolve().parent
DEFAULT_LIST_CSV = PROJECT_ROOT / "output" / "kitchen_dining_chairs_list_result.csv"
DEFAULT_DETAIL_CSV = PROJECT_ROOT / "output" / "detail" / "kitchen_dining_chairs_detail_result.csv"
DEFAULT_CLEANED_DETAIL_CSV = (
    PROJECT_ROOT / "output" / "detail" / "kitchen_dining_chairs_detail_result_cleaned.csv"
)
DEFAULT_FAILED_DETAIL_CSV = (
    PROJECT_ROOT / "output" / "detail" / "kitchen_dining_chairs_detail_failed_removed.csv"
)
DEFAULT_MERGED_CSV = PROJECT_ROOT / "output" / "kitchen_dining_chairs_merged_result_cleaned.csv"
DEFAULT_MERGED_XLSX = PROJECT_ROOT / "output" / "kitchen_dining_chairs_merged_result_cleaned.xlsx"
DEFAULT_IMAGES_DIR = PROJECT_ROOT / "output" / "kitchen_dining_chairs_merged_result_images"
TARGET_CATEGORY_NAME = "Kitchen & Dining Chairs"
TARGET_CATEGORY_URL = "https://www.wayfair.com/furniture/sb0/kitchen-dining-chairs-c46130.html"
TARGET_CATEGORY_PATH = (
    "Furniture > Kitchen & Dining Furniture > Dining Tables & Seating > Kitchen & Dining Chairs"
)
DROPPED_MERGED_FIELDS: set[str] = set()
MISSING_RATE_THRESHOLD = 0.20
MISSING_FIELD_IGNORE = {
    "job_id",
    "delivery_text",
    "variant_summary",
    "chair_design",
    "arms_included",
    "review_summary",
    "more_image_urls",
    "recent_review_total_count_api",
    "appeared_as_organic",
}


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Clean failed detail rows and merge list/detail into a usable merged CSV."
    )
    parser.add_argument("--list-input", default=str(DEFAULT_LIST_CSV), help="Input list CSV path")
    parser.add_argument("--detail-input", default=str(DEFAULT_DETAIL_CSV), help="Input detail CSV path")
    parser.add_argument(
        "--cleaned-detail-output",
        default=str(DEFAULT_CLEANED_DETAIL_CSV),
        help="Cleaned detail CSV output path",
    )
    parser.add_argument(
        "--failed-detail-output",
        default=str(DEFAULT_FAILED_DETAIL_CSV),
        help="Optional CSV output path for removed failed detail rows",
    )
    parser.add_argument("--merged-output", default=str(DEFAULT_MERGED_CSV), help="Merged result CSV output path")
    parser.add_argument(
        "--write-xlsx",
        action="store_true",
        help="Also export the merged result as XLSX",
    )
    parser.add_argument(
        "--merged-xlsx-output",
        help=f"Optional merged XLSX output path; defaults to {DEFAULT_MERGED_XLSX.name} when enabled",
    )
    parser.add_argument(
        "--images-dir",
        default=str(DEFAULT_IMAGES_DIR),
        help="Image directory placeholder used by optional XLSX export",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    list_input_path = Path(args.list_input).expanduser().resolve()
    detail_input_path = Path(args.detail_input).expanduser().resolve()
    cleaned_detail_output_path = Path(args.cleaned_detail_output).expanduser().resolve()
    failed_detail_output_path = Path(args.failed_detail_output).expanduser().resolve()
    merged_output_path = Path(args.merged_output).expanduser().resolve()
    images_dir = Path(args.images_dir).expanduser().resolve()
    merged_xlsx_output = (
        Path(args.merged_xlsx_output).expanduser().resolve()
        if args.merged_xlsx_output
        else DEFAULT_MERGED_XLSX
    )

    source_rows, _ = read_rows_csv(list_input_path)
    deduped_rows, _ = deduplicate_rows_by_sku(source_rows)
    detail_rows, detail_fieldnames = read_rows_csv(detail_input_path)

    cleaned_detail_rows, failed_detail_rows = _split_cleaned_and_failed_detail_rows(detail_rows)

    write_rows_csv(cleaned_detail_rows, detail_fieldnames, cleaned_detail_output_path)
    write_rows_csv(failed_detail_rows, detail_fieldnames, failed_detail_output_path)

    merged_rows, merged_fieldnames = merge_list_detail(deduped_rows, cleaned_detail_rows)
    merged_rows = _normalize_merged_rows(merged_rows)
    merged_rows, merged_fieldnames = _drop_merged_fields(
        merged_rows,
        merged_fieldnames,
        DROPPED_MERGED_FIELDS,
    )
    merged_output_path.parent.mkdir(parents=True, exist_ok=True)
    write_rows_csv(merged_rows, merged_fieldnames, merged_output_path)

    obvious_missing_fields = _find_obvious_missing_fields(merged_rows, merged_fieldnames)

    print(f"List input rows: {len(source_rows)}")
    print(f"List rows after SKU dedupe: {len(deduped_rows)}")
    print(f"Original detail rows: {len(detail_rows)}")
    print(f"Removed failed detail rows: {len(failed_detail_rows)}")
    print(f"Cleaned detail rows: {len(cleaned_detail_rows)}")
    print(f"Cleaned detail CSV saved: {cleaned_detail_output_path}")
    print(f"Removed failed detail CSV saved: {failed_detail_output_path}")
    print(f"Merged rows: {len(merged_rows)}")
    print(f"Merged CSV saved: {merged_output_path}")
    if obvious_missing_fields:
        print("Fields with obvious missing values (>20% blank):")
        for field_name, missing_count, total_count, missing_rate in obvious_missing_fields:
            print(f"  - {field_name}: {missing_count}/{total_count} blank ({missing_rate:.1%})")
    else:
        print("Fields with obvious missing values (>20% blank): none")

    if not args.write_xlsx:
        return

    final_rows, final_fieldnames = build_final_result_rows(merged_rows, images_dir)
    write_rows_xlsx(
        final_rows,
        final_fieldnames,
        merged_xlsx_output,
        image_render_mode="path",
    )
    print(f"Merged XLSX saved: {merged_xlsx_output}")


def _split_cleaned_and_failed_detail_rows(
    detail_rows: Sequence[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    cleaned_rows: list[dict[str, Any]] = []
    failed_rows: list[dict[str, Any]] = []
    for row in detail_rows:
        copied = dict(row)
        if _is_failed_detail_row(copied):
            failed_rows.append(copied)
        else:
            _normalize_detail_row(copied)
            cleaned_rows.append(copied)
    return cleaned_rows, failed_rows


def _is_failed_detail_row(row: dict[str, Any]) -> bool:
    detail_error = str(row.get("detail_error") or "").strip()
    review_error = str(row.get("recent_review_error") or "").strip()
    if detail_error:
        return True
    if not review_error:
        return False
    return not _is_review_node_id_unavailable(row)


def _is_review_node_id_unavailable(row: dict[str, Any]) -> bool:
    stop_reason = str(row.get("recent_review_stop_reason") or "").strip()
    review_error = str(row.get("recent_review_error") or "").strip().lower()
    return stop_reason == "review_node_id_unavailable" or review_error.endswith("review node id")


def _normalize_detail_row(row: dict[str, Any]) -> None:
    if _is_review_node_id_unavailable(row):
        row["recent_review_stop_reason"] = "review_node_id_unavailable"
        row["recent_review_error"] = ""
        if str(row.get("recent_review_complete") or "").strip() == "":
            row["recent_review_complete"] = "TRUE"
    _backfill_detail_fields_from_material(row)


def _normalize_merged_rows(rows: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    normalized_rows: list[dict[str, Any]] = []
    for row in rows:
        normalized = dict(row)
        normalized["category_name"] = TARGET_CATEGORY_NAME
        normalized["category_url"] = TARGET_CATEGORY_URL
        if not str(normalized.get("category_path") or "").strip():
            normalized["category_path"] = TARGET_CATEGORY_PATH
        normalized_rows.append(normalized)
    return normalized_rows


def _backfill_detail_fields_from_material(row: dict[str, Any]) -> None:
    material = str(row.get("detail_material") or "").strip()
    if not material:
        return

    if not str(row.get("detail_upholstery_material") or "").strip():
        row["detail_upholstery_material"] = _extract_pipe_labeled_value(material, "Upholstery Material")
    if not str(row.get("detail_frame_material") or "").strip():
        row["detail_frame_material"] = (
            _extract_pipe_labeled_value(material, "Frame Material")
            or _extract_pipe_labeled_value(material, "Chair Frame Material")
        )
    if not str(row.get("detail_leg_color_finish") or "").strip():
        row["detail_leg_color_finish"] = (
            _extract_pipe_labeled_value(material, "Leg Color / Finish")
            or _extract_pipe_labeled_value(material, "Leg Color")
        )


def _extract_pipe_labeled_value(value: Any, label: str) -> str:
    expected = _normalize_label(label)
    for part in str(value or "").split("|"):
        if ":" not in part:
            continue
        key, raw_value = part.split(":", 1)
        if _normalize_label(key) == expected:
            return " ".join(str(raw_value).split()).strip()
    return ""


def _normalize_label(value: Any) -> str:
    return " ".join(str(value or "").split()).casefold()


def _find_obvious_missing_fields(
    rows: Sequence[dict[str, Any]],
    fieldnames: Sequence[str],
) -> list[tuple[str, int, int, float]]:
    if not rows:
        return []

    obvious_fields: list[tuple[str, int, int, float]] = []
    total_count = len(rows)
    for field_name in fieldnames:
        if field_name in MISSING_FIELD_IGNORE:
            continue
        missing_count = sum(1 for row in rows if str(row.get(field_name) or "").strip() == "")
        missing_rate = missing_count / total_count
        if missing_rate >= MISSING_RATE_THRESHOLD:
            obvious_fields.append((field_name, missing_count, total_count, missing_rate))
    obvious_fields.sort(key=lambda item: (-item[3], item[0]))
    return obvious_fields


def _drop_merged_fields(
    rows: Sequence[dict[str, Any]],
    fieldnames: Sequence[str],
    dropped_fields: set[str],
) -> tuple[list[dict[str, Any]], list[str]]:
    kept_fieldnames = [field_name for field_name in fieldnames if field_name not in dropped_fields]
    trimmed_rows: list[dict[str, Any]] = []
    for row in rows:
        trimmed_rows.append({field_name: row.get(field_name, "") for field_name in kept_fieldnames})
    return trimmed_rows, kept_fieldnames


if __name__ == "__main__":
    main()
