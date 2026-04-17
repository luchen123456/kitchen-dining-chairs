from __future__ import annotations

import argparse
import csv
import json
import time
from pathlib import Path
from typing import Any

from crawler.review_common import (
    WAYFAIR_REVIEW_OPERATION_NAME,
    ReviewSeed,
    extract_review_seed_from_graphql_payload,
    extract_review_seed_from_html,
    extract_sku_from_product_url,
)
from crawler.review_recent_6m import load_node_cache, save_node_cache


DEFAULT_INPUT_PATH = Path("output/review/failed_review_node_id_urls.csv")
DEFAULT_OUTPUT_PATH = Path("output/review/drission_review_node_capture.csv")
DEFAULT_NODE_CACHE_PATH = Path("output/review/review_node_cache.json")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Capture Wayfair review node ids from live browser GraphQL traffic with DrissionPage."
    )
    parser.add_argument("--input", default=str(DEFAULT_INPUT_PATH), help="CSV with sku and product_url columns")
    parser.add_argument("--output", default=str(DEFAULT_OUTPUT_PATH), help="CSV capture report path")
    parser.add_argument("--node-cache", default=str(DEFAULT_NODE_CACHE_PATH), help="JSON node cache to update")
    parser.add_argument("--max-products", type=int, default=0, help="Stop after N input rows; 0 means all rows")
    parser.add_argument("--timeout-seconds", type=float, default=30, help="Per product listen timeout")
    parser.add_argument("--wait-ms", type=int, default=1500, help="Pause after navigation and page nudges")
    parser.add_argument("--scroll-steps", type=int, default=8, help="How many scroll nudges to trigger reviews")
    parser.add_argument("--no-skip-existing", action="store_true", help="Re-capture rows already present in cache")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    input_path = Path(args.input).expanduser().resolve()
    output_path = Path(args.output).expanduser().resolve()
    node_cache_path = Path(args.node_cache).expanduser().resolve()

    rows = _read_rows(input_path)
    node_cache = load_node_cache(node_cache_path) if node_cache_path.exists() else {}
    output_rows: list[dict[str, Any]] = []

    page = _build_drission_page()
    _listen_start(page)

    scoped_rows = rows[: args.max_products] if args.max_products else rows
    for index, row in enumerate(scoped_rows, start=1):
        product_url = str(row.get("product_url") or "").strip()
        sku = str(row.get("sku") or "").strip() or extract_sku_from_product_url(product_url) or ""
        cache_key = f"sku:{sku}" if sku else f"url:{product_url}"

        if not product_url:
            result = _build_result_row(index, row, None, "missing product_url")
        elif not args.no_skip_existing and node_cache.get(cache_key, {}).get("node_id"):
            result = _build_result_row(
                index,
                row,
                ReviewSeed(
                    product_url=product_url,
                    sku=sku or None,
                    node_id=str(node_cache[cache_key]["node_id"]),
                    node_id_source=str(node_cache[cache_key].get("node_id_source") or "cache"),
                ),
                "",
            )
        else:
            print(f"[{index}/{len(scoped_rows)}] capture sku={sku or '<missing>'} url={product_url}", flush=True)
            seed, error = _capture_seed_for_url(
                page,
                product_url=product_url,
                timeout_seconds=args.timeout_seconds,
                wait_ms=args.wait_ms,
                scroll_steps=args.scroll_steps,
            )
            if seed:
                node_cache[cache_key] = {
                    "node_id": seed.node_id,
                    "node_id_source": seed.node_id_source,
                }
                save_node_cache(node_cache_path, node_cache)
            result = _build_result_row(index, row, seed, error)

        output_rows.append(result)
        _write_rows(output_path, output_rows)

    save_node_cache(node_cache_path, node_cache)
    return 0


def _build_drission_page():
    try:
        from DrissionPage import Chromium

        return Chromium().latest_tab
    except Exception:
        from DrissionPage import ChromiumPage

        return ChromiumPage()


def _listen_start(page) -> None:
    try:
        page.listen.start("/federation/graphql", method="POST")
    except TypeError:
        page.listen.start("/federation/graphql")


def _capture_seed_for_url(
    page,
    *,
    product_url: str,
    timeout_seconds: float,
    wait_ms: int,
    scroll_steps: int,
) -> tuple[ReviewSeed | None, str]:
    deadline = time.monotonic() + max(1, timeout_seconds)
    _listen_start(page)

    try:
        page.get(product_url)
    except Exception as exc:
        return None, f"page.get failed: {exc}"

    _sleep_ms(wait_ms)
    seed = _drain_listener_for_seed(page, product_url, deadline)
    if seed:
        return seed, ""

    _click_reviews_like_element(page)
    _sleep_ms(wait_ms)
    seed = _drain_listener_for_seed(page, product_url, deadline)
    if seed:
        return seed, ""

    for _ in range(max(1, scroll_steps)):
        _scroll_page(page)
        _sleep_ms(wait_ms)
        seed = _drain_listener_for_seed(page, product_url, deadline)
        if seed:
            return seed, ""

    html_seed = _extract_seed_from_live_html(page, product_url)
    if html_seed:
        return html_seed, ""
    return None, "Failed to capture review node id from DrissionPage"


def _drain_listener_for_seed(page, product_url: str, deadline: float) -> ReviewSeed | None:
    while time.monotonic() < deadline:
        remaining = max(0.2, min(2.0, deadline - time.monotonic()))
        try:
            packet_or_packets = page.listen.wait(timeout=remaining, fit_count=False)
        except TypeError:
            packet_or_packets = page.listen.wait(timeout=remaining)
        except Exception:
            return None

        if not packet_or_packets:
            return None
        packets = packet_or_packets if isinstance(packet_or_packets, list) else [packet_or_packets]
        for packet in packets:
            seed = _seed_from_packet(packet, product_url)
            if seed:
                return seed
    return None


def _seed_from_packet(packet: Any, product_url: str) -> ReviewSeed | None:
    post_data = getattr(packet, "postData", None)
    if post_data is None:
        request = getattr(packet, "request", None)
        post_data = getattr(request, "postData", None) if request else None

    payload = post_data
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except json.JSONDecodeError:
            return None
    if isinstance(payload, list):
        for item in payload:
            if isinstance(item, dict):
                seed = extract_review_seed_from_graphql_payload(
                    item,
                    product_url=product_url,
                    node_id_source="drission_graphql_request",
                )
                if seed:
                    return seed
        return None
    if not isinstance(payload, dict):
        return None

    operation_name = str(payload.get("operationName") or "")
    if operation_name and operation_name != WAYFAIR_REVIEW_OPERATION_NAME:
        return None
    return extract_review_seed_from_graphql_payload(
        payload,
        product_url=product_url,
        node_id_source="drission_graphql_request",
    )


def _click_reviews_like_element(page) -> None:
    script = """
    const items = Array.from(document.querySelectorAll('button,a,[role="button"]'));
    const target = items.find(el => {
      const text = (el.innerText || el.textContent || '').toLowerCase();
      return text.includes('review') || text.includes('rating');
    });
    if (target) {
      target.scrollIntoView({block: 'center'});
      target.click();
      return true;
    }
    return false;
    """
    _run_js(page, script)


def _scroll_page(page) -> None:
    try:
        page.scroll.to_bottom()
        return
    except Exception:
        pass
    _run_js(page, "window.scrollBy(0, Math.max(1000, window.innerHeight || 1000));")


def _run_js(page, script: str) -> Any:
    for method_name in ("run_js", "run_js_loaded"):
        method = getattr(page, method_name, None)
        if method:
            try:
                return method(script)
            except Exception:
                return None
    return None


def _extract_seed_from_live_html(page, product_url: str) -> ReviewSeed | None:
    html_text = ""
    try:
        html_text = str(getattr(page, "html", "") or "")
    except Exception:
        html_text = ""
    if not html_text:
        return None
    return extract_review_seed_from_html(html_text, product_url=product_url)


def _sleep_ms(wait_ms: int) -> None:
    time.sleep(max(0, wait_ms) / 1000)


def _read_rows(path: Path) -> list[dict[str, str]]:
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        return list(csv.DictReader(handle))


def _write_rows(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fieldnames = [
        "row_index",
        "sku",
        "product_url",
        "node_id",
        "node_id_source",
        "capture_error",
    ]
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def _build_result_row(
    row_index: int,
    source_row: dict[str, Any],
    seed: ReviewSeed | None,
    error: str,
) -> dict[str, Any]:
    product_url = str(source_row.get("product_url") or "")
    sku = str(source_row.get("sku") or "").strip() or extract_sku_from_product_url(product_url) or ""
    return {
        "row_index": row_index,
        "sku": sku,
        "product_url": product_url,
        "node_id": seed.node_id if seed else "",
        "node_id_source": seed.node_id_source if seed else "",
        "capture_error": error,
    }


if __name__ == "__main__":
    raise SystemExit(main())
