"""列表 + 详情合并导出。

按 SKU 匹配列表页数据与详情页数据，调用 compact_merged_rows 精简字段，
导出合并 CSV。
"""
from __future__ import annotations

import re
from typing import Any

from utils.sku_dedupe import compact_merged_rows

REVIEW_PASSTHROUGH_FIELDS = {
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
}


def merge_list_detail(
    deduped_rows: list[dict[str, Any]],
    detail_results: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[str]]:
    """合并列表页与详情页数据，返回 (compacted_rows, compacted_fieldnames)。

    合并逻辑：
    - 按 SKU 或 product_url 匹配
    - 三种状态：matched / list_only / detail_only
    - 调用 compact_merged_rows 精简合并字段
    """
    # 构建 SKU → detail_result 映射
    detail_by_sku: dict[str, dict[str, Any]] = {}
    for row in detail_results:
        key = _merge_key(row)
        if key:
            detail_by_sku[key] = row

    # 合并：为每条列表记录匹配详情数据
    merged_rows: list[dict[str, Any]] = []
    for list_row in deduped_rows:
        key = _merge_key(list_row)

        merged = dict(list_row)
        detail_row = detail_by_sku.get(key)
        merged["sku"] = (
            _normalize_sku((detail_row or {}).get("sku"))
            or _normalize_sku(list_row.get("sku"))
            or _extract_sku_from_url(list_row.get("product_url"))
            or _extract_sku_from_url((detail_row or {}).get("product_url"))
        )
        if detail_row:
            merged["merge_status"] = "matched"
            for detail_key, detail_value in detail_row.items():
                if detail_key in ("sku", "product_url"):
                    continue
                merged[detail_key] = detail_value
        else:
            merged["merge_status"] = "list_only"

        merged_rows.append(merged)

    # 添加仅出现在详情页的记录
    list_keys: set[str] = set()
    for list_row in deduped_rows:
        key = _merge_key(list_row)
        list_keys.add(key)

    for detail_row in detail_results:
        sku = str(detail_row.get("sku") or "").strip().upper()
        url = str(detail_row.get("product_url") or "").strip()
        key = _merge_key(detail_row)
        if key not in list_keys:
            merged = {"merge_status": "detail_only"}
            for k, v in detail_row.items():
                if k.startswith("detail_") or k in REVIEW_PASSTHROUGH_FIELDS:
                    merged[k] = v
                else:
                    merged[f"detail_{k}"] = v if k not in ("sku", "product_url") else ""
            merged["sku"] = sku
            merged["product_url"] = url
            merged_rows.append(merged)

    # 使用 compact_merged_rows 精简合并字段
    compacted_rows, compacted_fieldnames = compact_merged_rows(
        merged_rows, include_rollup_fields=True
    )

    # 打印合并统计
    matched = sum(1 for r in merged_rows if r.get("merge_status") == "matched")
    list_only = sum(1 for r in merged_rows if r.get("merge_status") == "list_only")
    detail_only = sum(1 for r in merged_rows if r.get("merge_status") == "detail_only")
    print(f"合并结果: {len(compacted_rows)} 条")
    print(f"  matched: {matched}")
    print(f"  list_only: {list_only}")
    print(f"  detail_only: {detail_only}")

    return compacted_rows, compacted_fieldnames


def _merge_key(row: dict[str, Any]) -> str:
    sku = _normalize_sku(row.get("sku")) or _extract_sku_from_url(row.get("product_url"))
    if sku:
        return f"sku:{sku}"

    url = str(row.get("product_url") or "").strip()
    return f"url:{url}" if url else ""


def _normalize_sku(value: Any) -> str:
    return str(value or "").strip().upper()


def _extract_sku_from_url(value: Any) -> str:
    url = str(value or "").strip()
    if not url:
        return ""
    match = re.search(r"-([A-Za-z]+\d+)\.html", url, flags=re.IGNORECASE)
    return match.group(1).upper() if match else ""
