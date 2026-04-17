from __future__ import annotations

import importlib
from datetime import datetime
from pathlib import Path
from typing import Any

import pandas as pd

from config import build_job_id, load_config
from crawler.detail_crawl import DetailCrawlConfig, crawl_all_details
from crawler.review_common import build_review_window, load_curl_template, normalize_review_sort
from crawler.review_recent_6m import load_node_cache, save_node_cache
from models.product import ProductRecord
from run_detail_crawl import DETAIL_RESULT_FIELD_ORDER
from storage.writer import deduplicate_records
from utils.merge_list_detail import merge_list_detail
from utils.sku_dedupe import deduplicate_rows_by_sku, read_rows_csv, write_rows_csv

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None


class NotebookRunner:
    def __init__(self, project_root: Path | None = None) -> None:
        root = Path(project_root or Path.cwd()).resolve()
        if not (root / "main.py").exists():
            root = Path(__file__).resolve().parent
        self.project_root = root

        self.category_name = "Kitchen & Dining Chairs"
        self.category_url = "https://www.wayfair.com/furniture/sb1/kitchen-dining-chairs-c416892.html"
        self.source_site = "wayfair"

        self.list_html_dir = self.project_root / "html" / "list_page"
        self.list_csv = self.project_root / "output" / "kitchen_dining_chairs_list_result.csv"
        self.detail_csv = self.project_root / "output" / "detail" / "kitchen_dining_chairs_detail_result.csv"
        self.merged_csv = self.project_root / "output" / "kitchen_dining_chairs_merged_result.csv"
        self.curl_file = self.project_root / "txt" / "wayfair.txt"
        self.node_cache = self.project_root / "output" / "detail" / "review_node_cache.json"
        self.save_html_dir: Path | None = None

        self.list_page_limit = 0
        self.detail_max_products = 5
        self.proxy: str | None = "http://127.0.0.1:10809"
        self.headless = False
        self.slow_mo_ms = 100
        self.request_interval_ms = 5000
        self.scroll_steps = 8
        self.window_mode = "rolling_6m"
        self.window_end: str | None = None
        self.review_sort = "DATE_DESC"
        self.review_batch_size = 10
        self.review_timeout_seconds = 30
        self.challenge_wait_timeout_seconds = 120

        self.list_records: list[ProductRecord] = []
        self.list_rows: list[dict[str, Any]] = []
        self.detail_results: list[dict[str, Any]] = []
        self.merged_rows: list[dict[str, Any]] = []

        self.list_parse_summary = pd.DataFrame()
        self.list_df = pd.DataFrame()
        self.detail_df = pd.DataFrame()
        self.merged_df = pd.DataFrame()

        pd.set_option("display.max_columns", None)
        pd.set_option("display.width", 200)
        pd.set_option("display.max_colwidth", 100)

    def run_list_stage(self) -> pd.DataFrame:
        records, summary = self._parse_list_pages()
        rows = [record.to_dict() for record in records]
        deduped_rows, fieldnames = deduplicate_rows_by_sku(rows)
        write_rows_csv(deduped_rows, fieldnames, self.list_csv)

        self.list_records = records
        self.list_rows = deduped_rows
        self.list_parse_summary = summary
        self.list_df = pd.DataFrame(deduped_rows)

        print(f"List records: {len(records)}")
        print(f"List rows after SKU dedupe: {len(deduped_rows)}")
        print(f"Saved: {self.list_csv}")
        return self.list_df

    def run_detail_stage(self) -> pd.DataFrame:
        list_rows = self.list_rows or self._load_rows(self.list_csv)
        if not list_rows:
            raise ValueError("No list rows available. Run the list stage first or make sure list_csv exists.")

        template = load_curl_template(self.curl_file)
        browser_config = load_config()
        if template.user_agent:
            browser_config.browser.user_agent = template.user_agent
        if template.accept_language:
            browser_config.browser.locale = template.accept_language.split(",", 1)[0]
        browser_config.browser.headless = self.headless
        browser_config.browser.slow_mo_ms = self.slow_mo_ms

        review_window = build_review_window(
            window_end=self.window_end or self._default_window_end(browser_config.browser.timezone_id),
            mode=self.window_mode,
        )
        review_sort = normalize_review_sort(self.review_sort, fallback=template.default_sort)
        node_cache = load_node_cache(self.node_cache) if self.node_cache.exists() else {}

        crawl_config = DetailCrawlConfig(
            max_products=self.detail_max_products,
            request_interval_ms=self.request_interval_ms,
            scroll_steps=self.scroll_steps,
            save_html=bool(self.save_html_dir),
            save_html_dir=self.save_html_dir,
            headless=self.headless,
            challenge_wait_timeout_ms=max(0, self.challenge_wait_timeout_seconds) * 1000,
            review_batch_size=self.review_batch_size,
            review_timeout_seconds=self.review_timeout_seconds,
        )

        print(f"Review window: {review_window.start_date} ~ {review_window.end_date}")
        print(f"Review sort: {review_sort}")
        print(f"Proxy: {self.proxy or '<none>'}")

        detail_results = crawl_all_details(
            deduped_rows=list_rows,
            template=template,
            review_window=review_window,
            review_sort=review_sort,
            browser_config=browser_config,
            risk_config=browser_config.risk,
            crawl_config=crawl_config,
            proxy_url=self.proxy,
            node_cache=node_cache,
        )

        fieldnames = self._ordered_fieldnames(detail_results, DETAIL_RESULT_FIELD_ORDER)
        write_rows_csv(detail_results, fieldnames, self.detail_csv)
        save_node_cache(self.node_cache, node_cache)

        self.list_rows = list_rows
        self.detail_results = detail_results
        self.detail_df = pd.DataFrame(detail_results)

        print(f"Detail rows: {len(detail_results)}")
        print(f"Saved: {self.detail_csv}")
        return self.detail_df

    def run_merge_stage(self) -> pd.DataFrame:
        list_rows = self.list_rows or self._load_rows(self.list_csv)
        detail_results = self.detail_results or self._load_rows(self.detail_csv)
        if not list_rows:
            raise ValueError("No list rows available. Run the list stage first or make sure list_csv exists.")
        if not detail_results:
            raise ValueError("No detail rows available. Run the detail stage first or make sure detail_csv exists.")

        merged_rows, fieldnames = merge_list_detail(list_rows, detail_results)
        write_rows_csv(merged_rows, fieldnames, self.merged_csv)

        self.list_rows = list_rows
        self.detail_results = detail_results
        self.merged_rows = merged_rows
        self.merged_df = pd.DataFrame(merged_rows)

        print(f"Merged rows: {len(merged_rows)}")
        print(f"Saved: {self.merged_csv}")
        return self.merged_df

    def show_list(self, limit: int = 5) -> pd.DataFrame:
        if self.list_df.empty:
            self.list_df = pd.DataFrame(self.list_rows or self._load_rows(self.list_csv))
        self._display(self.list_parse_summary)
        self._display(
            self._fill_stats(
                self.list_df,
                ["brand", "current_price", "original_price", "rating_value", "review_count", "main_image_url"],
            )
        )
        preview = self.list_df[
            [col for col in ["page_no", "rank_on_page", "product_name", "brand", "current_price", "rating_value", "review_count", "is_sponsored"] if col in self.list_df.columns]
        ].head(limit)
        self._display(preview)
        return preview

    def show_detail(self, limit: int = 20) -> pd.DataFrame:
        if self.detail_df.empty:
            self.detail_df = pd.DataFrame(self.detail_results or self._load_rows(self.detail_csv))
        self._display(
            self._fill_stats(
                self.detail_df,
                [
                    "detail_brand",
                    "detail_current_price",
                    "detail_rating_value",
                    "detail_review_count",
                    "review_node_id",
                    "recent_review_count_6m",
                    "detail_error",
                    "recent_review_error",
                ],
            )
        )
        preview = self.detail_df[
            [col for col in ["sku", "detail_product_name", "detail_brand", "detail_current_price", "detail_rating_value", "detail_review_count", "review_node_id", "recent_review_count_6m", "detail_error", "recent_review_error"] if col in self.detail_df.columns]
        ].head(limit)
        self._display(preview)
        return preview

    def show_merged(self, limit: int = 20) -> pd.DataFrame:
        if self.merged_df.empty:
            self.merged_df = pd.DataFrame(self.merged_rows or self._load_rows(self.merged_csv))
        self._display(
            self._fill_stats(
                self.merged_df,
                ["product_name", "brand", "current_price", "rating_value", "total_review_count", "recent_6m_review_count", "product_url"],
            )
        )
        preview = self.merged_df[
            [col for col in ["sku", "product_name", "brand", "current_price", "rating_value", "total_review_count", "recent_6m_review_count", "product_url"] if col in self.merged_df.columns]
        ].head(limit)
        self._display(preview)
        return preview

    def _parse_list_pages(self) -> tuple[list[ProductRecord], pd.DataFrame]:
        local_html, product_parser = self._reload_list_modules()
        records: list[ProductRecord] = []
        summary_rows: list[dict[str, Any]] = []
        crawl_time = datetime.now().astimezone().isoformat(timespec="seconds")
        job_id = build_job_id("kitchen_dining_chairs")

        for page_no, html_path in self._list_html_files():
            html_text = html_path.read_text(encoding="utf-8", errors="replace")
            raw_cards = local_html.extract_raw_cards_from_html(html_text)
            context = product_parser.ProductParseContext(
                job_id=job_id,
                source_site=self.source_site,
                category_name=self.category_name,
                category_url=self.category_url,
                page_no=page_no,
                crawl_time=crawl_time,
            )
            parsed = [
                product_parser.parse_product_card(card, idx, context)
                for idx, card in enumerate(raw_cards, start=1)
            ]
            kept = deduplicate_records(parsed)
            records.extend(kept)
            summary_rows.append(
                {
                    "page_no": page_no,
                    "raw_cards": len(raw_cards),
                    "parsed": len(parsed),
                    "kept": len(kept),
                }
            )

        return records, pd.DataFrame(summary_rows)

    def _list_html_files(self) -> list[tuple[int, Path]]:
        files: list[tuple[int, Path]] = []
        for path in sorted(self.list_html_dir.glob("*.html")):
            page_no = self._page_no_from_name(path.name)
            if page_no is not None:
                files.append((page_no, path))
        if self.list_page_limit:
            return files[: self.list_page_limit]
        return files

    @staticmethod
    def _reload_list_modules():
        cleaners = importlib.import_module("parser.cleaners")
        local_html = importlib.import_module("parser.local_html")
        product_parser = importlib.import_module("parser.product_parser")

        importlib.reload(cleaners)
        importlib.reload(local_html)
        importlib.reload(product_parser)
        return local_html, product_parser

    @staticmethod
    def _page_no_from_name(name: str) -> int | None:
        digits = "".join(ch for ch in name if ch.isdigit())
        return int(digits) if digits else None

    @staticmethod
    def _ordered_fieldnames(rows: list[dict[str, Any]], preferred: list[str] | tuple[str, ...]) -> list[str]:
        fieldnames = list(preferred)
        seen = set(fieldnames)
        for row in rows:
            for key in row.keys():
                if key not in seen:
                    fieldnames.append(key)
                    seen.add(key)
        return fieldnames

    @staticmethod
    def _load_rows(csv_path: Path) -> list[dict[str, Any]]:
        if not csv_path.exists():
            return []
        return read_rows_csv(csv_path)[0]

    @staticmethod
    def _fill_stats(df: pd.DataFrame, columns: list[str]) -> pd.DataFrame:
        if df.empty:
            return pd.DataFrame(columns=["column", "filled", "total", "fill_rate"])
        stats: list[dict[str, Any]] = []
        for column in columns:
            if column not in df.columns:
                continue
            filled = int(df[column].fillna("").astype(str).str.strip().ne("").sum())
            stats.append(
                {
                    "column": column,
                    "filled": filled,
                    "total": len(df),
                    "fill_rate": round(filled / len(df), 4) if len(df) else 0,
                }
            )
        return pd.DataFrame(stats)

    @staticmethod
    def _display(value: Any) -> None:
        try:
            from IPython.display import display

            display(value)
        except Exception:
            print(value)

    @staticmethod
    def _default_window_end(timezone_id: str) -> str:
        if ZoneInfo is None:
            return datetime.now().date().isoformat()
        try:
            return datetime.now(ZoneInfo(timezone_id)).date().isoformat()
        except Exception:
            return datetime.now().date().isoformat()
