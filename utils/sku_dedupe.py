from __future__ import annotations

import argparse
import csv
import re
from pathlib import Path
from typing import Any, Iterable, Sequence

SKU_FIELDS = ("sku", "detail_sku", "list_sku")
PRODUCT_URL_FIELDS = ("product_url", "detail_product_url", "list_product_url")
EXTRA_FIELDS = (
    "appearance_count",
    "all_page_nos",
    "all_ranks",
    "appeared_as_sponsored",
    "appeared_as_organic",
    "original_page_no",
    "original_rank_on_page",
)
MERGED_STYLE_MARKERS = {
    "merge_status",
    "list_product_name",
    "detail_product_name",
    "list_source_html",
    "detail_source_html",
}
COMPACT_COMMON_MERGED_FIELDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("detail_id", ("detail_id", "detail_detail_id")),
    ("sku", ("sku", "detail_sku", "list_sku")),
    ("is_sponsored", ("is_sponsored", "list_is_sponsored")),
    ("job_id", ("job_id", "list_job_id")),
    ("category_name", ("category_name", "list_category_name")),
    ("category_url", ("category_url", "list_category_url")),
    ("product_name", ("product_name", "detail_product_name", "list_product_name")),
    ("brand", ("brand", "detail_brand", "list_brand")),
    ("category_path", ("category_path", "detail_category_path")),
    ("current_price", ("current_price", "detail_current_price", "list_current_price")),
    ("original_price", ("original_price", "detail_original_price", "list_original_price")),
    ("discount_text", ("discount_text", "detail_discount_text", "list_discount_text")),
    ("rating_value", ("rating_value", "detail_rating_value", "list_rating_value")),
    ("total_review_count", ("recent_review_total_count_api", "total_review_count", "review_count", "detail_review_count", "list_review_count")),
    ("recent_6m_review_count", ("recent_review_count_6m", "recent_6m_review_count")),
    ("review_summary", ("review_summary", "detail_review_summary")),
    ("delivery_text", ("delivery_text", "list_delivery_text")),
    ("variant_summary", ("variant_summary", "list_variant_summary")),
    ("chair_design", ("chair_design", "detail_chair_design")),
    ("arms_included", ("arms_included", "detail_arms_included")),
    ("upholstery_material", ("upholstery_material", "detail_upholstery_material")),
    ("frame_material", ("frame_material", "detail_frame_material")),
    ("leg_color_finish", ("leg_color_finish", "detail_leg_color_finish")),
    ("product_description", ("product_description", "detail_product_description")),
    ("feature_bullets", ("feature_bullets", "detail_feature_bullets")),
    ("overall_dimensions", ("overall_dimensions", "detail_overall_dimensions")),
    ("overall_product_weight", ("overall_product_weight", "detail_overall_product_weight")),
    ("weight_capacity", ("weight_capacity", "detail_weight_capacity")),
    ("product_url", ("product_url", "list_product_url", "detail_product_url")),
    ("main_image_url", ("main_image_url", "detail_main_image_url", "list_main_image_url")),
    ("more_image_urls", ("more_image_urls", "detail_more_image_urls")),
)
COMPACT_ROLLUP_FIELDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("appeared_as_organic", ("appeared_as_organic",)),
)
MERGE_STATUS_PRIORITY = {
    "matched": 3,
    "detail_only": 2,
    "list_only": 1,
}


def deduplicate_rows_by_sku(rows: Sequence[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[str]]:
    if not rows:
        return [], list(EXTRA_FIELDS)

    grouped_rows: dict[str, list[dict[str, Any]]] = {}
    for index, row in enumerate(rows):
        key = _row_dedup_key(row, fallback_index=index)
        grouped_rows.setdefault(key, []).append(row)

    deduplicated_rows = [_decorate_group_rows(group_rows) for group_rows in grouped_rows.values()]
    if _looks_like_merged_rows(rows):
        deduplicated_rows, fieldnames = compact_merged_rows(deduplicated_rows, include_rollup_fields=True)
    else:
        if _looks_like_list_rows(rows):
            deduplicated_rows = _sort_list_rows_by_original_position(deduplicated_rows)
        fieldnames = _build_fieldnames(rows[0].keys())
    return deduplicated_rows, fieldnames


def read_rows_csv(path: Path) -> tuple[list[dict[str, str]], list[str]]:
    if not path.is_file():
        raise FileNotFoundError(f"CSV file not found: {path}")
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        rows = list(reader)
        return rows, list(reader.fieldnames or [])


def write_rows_csv(rows: Sequence[dict[str, Any]], fieldnames: Sequence[str], destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    with destination.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(fieldnames), extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow(row)


def _build_fieldnames(existing_fieldnames: Iterable[str]) -> list[str]:
    fieldnames = list(existing_fieldnames)
    for field in EXTRA_FIELDS:
        if field not in fieldnames:
            fieldnames.append(field)
    return fieldnames


def _looks_like_list_rows(rows: Sequence[dict[str, Any]]) -> bool:
    if not rows:
        return False
    row_keys = set(rows[0].keys())
    return "page_no" in row_keys and "rank_on_page" in row_keys


def _looks_like_merged_rows(rows: Sequence[dict[str, Any]]) -> bool:
    if not rows:
        return False
    row_keys = set(rows[0].keys())
    return bool(row_keys & MERGED_STYLE_MARKERS)


def compact_merged_rows(
    rows: Sequence[dict[str, Any]],
    include_rollup_fields: bool = False,
) -> tuple[list[dict[str, Any]], list[str]]:
    field_pairs = _compact_merged_field_pairs(include_rollup_fields)
    fieldnames = [field_name for field_name, _ in field_pairs]
    if not rows:
        return [], fieldnames
    return [_compact_merged_row(row, field_pairs) for row in rows], fieldnames


def _compact_merged_field_pairs(include_rollup_fields: bool) -> tuple[tuple[str, tuple[str, ...]], ...]:
    if not include_rollup_fields:
        return COMPACT_COMMON_MERGED_FIELDS
    return COMPACT_COMMON_MERGED_FIELDS[:6] + COMPACT_ROLLUP_FIELDS + COMPACT_COMMON_MERGED_FIELDS[6:]


def _compact_merged_row(
    row: dict[str, Any],
    field_pairs: Sequence[tuple[str, Sequence[str]]],
) -> dict[str, Any]:
    compact_row: dict[str, Any] = {}
    for field_name, candidate_fields in field_pairs:
        compact_row[field_name] = _pick_first_populated_value(row, candidate_fields)
    _fill_variant_attributes(row, compact_row)
    if "appeared_as_sponsored" in row:
        compact_row["is_sponsored"] = _pick_first_populated_value(
            row,
            ("appeared_as_sponsored", "is_sponsored", "list_is_sponsored"),
        )
    _normalize_review_count_fields(compact_row, row)
    return compact_row


def _pick_first_populated_value(row: dict[str, Any], candidate_fields: Sequence[str]) -> Any:
    for field_name in candidate_fields:
        value = row.get(field_name)
        if value not in (None, ""):
            return value
    return ""


def _fill_variant_attributes(source_row: dict[str, Any], compact_row: dict[str, Any]) -> None:
    variant_info = _pick_first_populated_value(source_row, ("variant_info", "detail_variant_info"))
    material = _pick_first_populated_value(source_row, ("material", "detail_material"))
    product_name = _pick_first_populated_value(source_row, ("product_name", "detail_product_name"))
    chair_design_candidates = [str(product_name or "")]
    arms_candidates = [str(product_name or ""), str(variant_info or ""), str(material or "")]

    if not compact_row.get("chair_design"):
        compact_row["chair_design"] = (
            _extract_pipe_labeled_value(variant_info, "Chair Design")
            or _infer_chair_design_from_texts(chair_design_candidates)
        )
    if not compact_row.get("arms_included"):
        compact_row["arms_included"] = (
            _extract_pipe_labeled_value(variant_info, "Arms Included")
            or _infer_arms_included_from_texts(arms_candidates)
        )
    if not compact_row.get("upholstery_material"):
        compact_row["upholstery_material"] = (
            _extract_pipe_labeled_value(variant_info, "Upholstery Material")
            or _extract_pipe_labeled_value(material, "Upholstery Material")
        )
    if not compact_row.get("frame_material"):
        compact_row["frame_material"] = (
            _extract_pipe_labeled_value(variant_info, "Frame Material")
            or _extract_pipe_labeled_value(material, "Frame Material")
            or _extract_pipe_labeled_value(material, "Chair Frame Material")
        )
    if not compact_row.get("leg_color_finish"):
        compact_row["leg_color_finish"] = (
            _extract_pipe_labeled_value(variant_info, "Leg Color / Finish")
            or _extract_pipe_labeled_value(variant_info, "Leg Color")
            or _extract_pipe_labeled_value(material, "Leg Color / Finish")
            or _extract_pipe_labeled_value(material, "Leg Color")
        )


def _infer_chair_design_from_texts(text_candidates: Sequence[str]) -> str:
    normalized = " | ".join(_normalize_text(value) for value in text_candidates if str(value).strip())
    if not normalized:
        return ""

    keyword_groups: list[tuple[str, tuple[str, ...]]] = [
        ("Parsons Chair", ("parsons chair", "parson chair")),
        ("Windsor Chair", ("windsor",)),
        ("Ladder Back Chair", ("ladder back",)),
        ("Cross Back Chair", ("cross back", "x back")),
        ("Slat Back Chair", ("slat back",)),
        ("Barrel Chair", ("barrel",)),
        ("Wingback Chair", ("wingback",)),
        ("Swivel Chair", ("swivel chair", "swivel")),
        ("Armchair", ("armchair", "arm chair")),
        ("Side Chair", ("side chair",)),
        ("Dining Chair", ("dining chair", "kitchen chair")),
    ]
    for label, keywords in keyword_groups:
        if any(keyword in normalized for keyword in keywords):
            return label
    return ""


def _infer_arms_included_from_texts(text_candidates: Sequence[str]) -> str:
    normalized = " | ".join(_normalize_text(value) for value in text_candidates if str(value).strip())
    if not normalized:
        return ""

    negative_keywords = ("armless", "without arms", "no arms", "side chair", "parsons chair", "parson chair")
    if any(keyword in normalized for keyword in negative_keywords):
        return "No"

    positive_keywords = ("armchair", "arm chair", "with arms", "arms included: yes")
    if any(keyword in normalized for keyword in positive_keywords):
        return "Yes"

    return ""


def _normalize_review_count_fields(compact_row: dict[str, Any], source_row: dict[str, Any]) -> None:
    api_total = _to_int_like(_pick_first_populated_value(source_row, ("recent_review_total_count_api",)))
    recent_6m = _to_int_like(_pick_first_populated_value(source_row, ("recent_review_count_6m", "recent_6m_review_count")))
    merged_total = _to_int_like(compact_row.get("total_review_count"))

    preferred_total = api_total if api_total is not None else merged_total
    if preferred_total is None and recent_6m is None:
        return

    if preferred_total is None:
        preferred_total = recent_6m
    elif recent_6m is not None and recent_6m > preferred_total:
        preferred_total = recent_6m

    if preferred_total is not None:
        compact_row["total_review_count"] = str(preferred_total)
    if recent_6m is not None:
        compact_row["recent_6m_review_count"] = str(recent_6m)


def _to_int_like(value: Any) -> int | None:
    text = str(value or "").strip()
    if not text:
        return None
    text = text.replace(",", "")
    try:
        return int(float(text))
    except ValueError:
        return None


def _extract_pipe_labeled_value(value: Any, label: str) -> str:
    expected = _normalize_label(label)
    for part in str(value or "").split("|"):
        if ":" not in part:
            continue
        key, raw_value = part.split(":", 1)
        if _normalize_label(key) == expected:
            return re.sub(r"\s+", " ", raw_value).strip()
    return ""


def _normalize_label(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "").strip()).casefold()


def _decorate_group_rows(group_rows: Sequence[dict[str, Any]]) -> dict[str, Any]:
    representative = dict(_choose_representative_row(group_rows))
    representative["original_page_no"] = _row_page_no(representative)
    representative["original_rank_on_page"] = _row_rank(representative)
    representative["appearance_count"] = len(group_rows)
    representative["all_page_nos"] = " | ".join(_ordered_unique(_row_page_no(row) for row in group_rows))
    representative["all_ranks"] = " | ".join(_ordered_unique(_row_rank(row) for row in group_rows))

    sponsored_flags = [_row_is_sponsored(row) for row in group_rows]
    representative["appeared_as_sponsored"] = "TRUE" if any(sponsored_flags) else "FALSE"
    representative["appeared_as_organic"] = "TRUE" if any(not flag for flag in sponsored_flags) else "FALSE"
    return representative


def _choose_representative_row(group_rows: Sequence[dict[str, Any]]) -> dict[str, Any]:
    best_row = group_rows[0]
    best_score = _row_score(best_row)
    for row in group_rows[1:]:
        row_score = _row_score(row)
        if row_score > best_score:
            best_row = row
            best_score = row_score
    return best_row


def _row_score(row: dict[str, Any]) -> tuple[int, int, int, int]:
    merge_status = str(row.get("merge_status") or "").strip().lower()
    non_empty_fields = sum(1 for value in row.values() if value not in (None, ""))
    has_explicit_sku = 1 if _row_sku(row) else 0
    has_product_url = 1 if _row_product_url(row) else 0
    return (
        MERGE_STATUS_PRIORITY.get(merge_status, 0),
        non_empty_fields,
        has_explicit_sku,
        has_product_url,
    )


def _row_dedup_key(row: dict[str, Any], fallback_index: int) -> str:
    sku = _row_sku(row)
    if sku:
        return f"sku:{sku}"

    product_url = _row_product_url(row)
    if product_url:
        return f"url:{product_url}"

    product_name = _normalize_text(row.get("product_name") or row.get("detail_product_name") or row.get("list_product_name"))
    brand = _normalize_text(row.get("brand") or row.get("detail_brand") or row.get("list_brand"))
    page_no = _row_page_no(row)
    rank = _row_rank(row)
    return f"fallback:{product_name}|{brand}|{page_no}|{rank}|{fallback_index}"


def _row_sku(row: dict[str, Any]) -> str | None:
    for field_name in SKU_FIELDS:
        normalized = _normalize_sku(row.get(field_name))
        if normalized:
            return normalized
    return _extract_sku_from_url(_row_product_url(row))


def _row_product_url(row: dict[str, Any]) -> str | None:
    for field_name in PRODUCT_URL_FIELDS:
        cleaned = str(row.get(field_name) or "").strip()
        if cleaned:
            return cleaned
    return None


def _row_page_no(row: dict[str, Any]) -> str:
    for field_name in ("page_no", "list_page_no"):
        cleaned = str(row.get(field_name) or "").strip()
        if cleaned:
            return cleaned
    return ""


def _row_rank(row: dict[str, Any]) -> str:
    for field_name in ("rank_on_page", "list_rank_on_page"):
        cleaned = str(row.get(field_name) or "").strip()
        if cleaned:
            return cleaned
    return ""


def _row_is_sponsored(row: dict[str, Any]) -> bool:
    for field_name in ("is_sponsored", "list_is_sponsored"):
        value = row.get(field_name)
        if value in (None, ""):
            continue
        return _as_bool(value)
    return False


def _ordered_unique(values: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    unique_values: list[str] = []
    for value in values:
        cleaned = str(value or "").strip()
        if not cleaned or cleaned in seen:
            continue
        seen.add(cleaned)
        unique_values.append(cleaned)
    return unique_values


def _extract_sku_from_url(url: str | None) -> str | None:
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


def _normalize_text(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip().casefold()


def _as_bool(value: Any) -> bool:
    cleaned = str(value or "").strip().casefold()
    return cleaned in {"1", "true", "t", "yes", "y"}


def _sort_list_rows_by_original_position(rows: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    if not rows:
        return []

    return sorted(
        (dict(row) for row in rows),
        key=lambda row: (_to_sortable_int(row.get("original_page_no")), _to_sortable_int(row.get("original_rank_on_page"))),
    )


def _to_sortable_int(value: Any) -> int:
    cleaned = str(value or "").strip()
    if not cleaned:
        return 10**9
    try:
        return int(float(cleaned))
    except (TypeError, ValueError):
        return 10**9


def main() -> int:
    parser = argparse.ArgumentParser(description="Deduplicate a CSV by SKU and keep appearance metadata.")
    parser.add_argument("--input", required=True, help="Source CSV path")
    parser.add_argument("--output", help="Output CSV path; defaults to <input>_dedup_by_sku.csv")
    args = parser.parse_args()

    input_path = Path(args.input).expanduser().resolve()
    output_path = (
        Path(args.output).expanduser().resolve()
        if args.output
        else input_path.with_name(f"{input_path.stem}_dedup_by_sku.csv")
    )

    rows, _ = read_rows_csv(input_path)
    deduplicated_rows, deduplicated_fieldnames = deduplicate_rows_by_sku(rows)
    write_rows_csv(deduplicated_rows, deduplicated_fieldnames, output_path)

    print(f"Wrote {len(deduplicated_rows)} deduplicated rows to {output_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
