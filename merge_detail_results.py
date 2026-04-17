"""Merge list CSV and detail CSV into the final merged result."""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from utils.final_result import build_final_result_rows, write_rows_xlsx
from utils.merge_list_detail import merge_list_detail
from utils.sku_dedupe import deduplicate_rows_by_sku, read_rows_csv, write_rows_csv

PROJECT_ROOT = Path(__file__).resolve().parent
DEFAULT_LIST_CSV = PROJECT_ROOT / "output" / "kitchen_dining_chairs_list_result.csv"
DEFAULT_DETAIL_CSV = PROJECT_ROOT / "output" / "detail" / "kitchen_dining_chairs_detail_result.csv"
DEFAULT_MERGED_CSV = PROJECT_ROOT / "output" / "kitchen_dining_chairs_merged_result.csv"
DEFAULT_MERGED_XLSX = PROJECT_ROOT / "output" / "kitchen_dining_chairs_merged_result.xlsx"
DEFAULT_IMAGES_DIR = PROJECT_ROOT / "output" / "kitchen_dining_chairs_merged_result_images"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Merge list CSV and detail CSV into the final merged result."
    )
    parser.add_argument("--list-input", default=str(DEFAULT_LIST_CSV), help="Input list CSV path")
    parser.add_argument("--detail-input", default=str(DEFAULT_DETAIL_CSV), help="Input detail CSV path")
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
    merged_output_path = Path(args.merged_output).expanduser().resolve()
    images_dir = Path(args.images_dir).expanduser().resolve()
    merged_xlsx_output = (
        Path(args.merged_xlsx_output).expanduser().resolve()
        if args.merged_xlsx_output
        else DEFAULT_MERGED_XLSX
    )

    source_rows, _ = read_rows_csv(list_input_path)
    deduped_rows, _ = deduplicate_rows_by_sku(source_rows)
    detail_rows, _ = read_rows_csv(detail_input_path)

    print(f"List input rows: {len(source_rows)}")
    print(f"List rows after SKU dedupe: {len(deduped_rows)}")
    print(f"Detail input rows: {len(detail_rows)}")

    merged_rows, merged_fieldnames = merge_list_detail(deduped_rows, detail_rows)
    merged_output_path.parent.mkdir(parents=True, exist_ok=True)
    write_rows_csv(merged_rows, merged_fieldnames, merged_output_path)

    print(f"\nMerged results saved: {merged_output_path}")
    print(f"Merged row count: {len(merged_rows)}")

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


if __name__ == "__main__":
    main()
