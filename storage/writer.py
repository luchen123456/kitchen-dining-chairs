from __future__ import annotations

import csv
import json
import re
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Sequence

import pandas as pd

from config import OutputConfig
from models.product import ProductRecord


@dataclass(slots=True)
class JobPaths:
    job_id: str
    run_dir: Path
    log_file: Path
    csv_file: Path
    json_file: Path
    html_files: dict[int, Path]
    screenshot_files: dict[int, Path]


def build_job_paths(
    project_root: Path,
    output_config: OutputConfig,
    job_id: str,
    page_numbers: Iterable[int],
) -> JobPaths:
    output_root = project_root / output_config.runs_dir
    run_dir = output_root / job_id
    _reset_run_dir(output_root=output_root, run_dir=run_dir)

    log_dir = run_dir / output_config.logs_dir
    csv_dir = run_dir / output_config.csv_dir
    json_dir = run_dir / output_config.json_dir
    html_dir = run_dir / output_config.html_dir
    screenshot_dir = run_dir / output_config.screenshots_dir

    for directory in (run_dir, log_dir, csv_dir, json_dir, html_dir, screenshot_dir):
        directory.mkdir(parents=True, exist_ok=True)

    page_numbers = sorted(set(page_numbers))
    return JobPaths(
        job_id=job_id,
        run_dir=run_dir,
        log_file=log_dir / "run.log",
        csv_file=csv_dir / "results.csv",
        json_file=json_dir / "results.json",
        html_files={page_no: html_dir / f"page{page_no}.html" for page_no in page_numbers},
        screenshot_files={page_no: screenshot_dir / f"page{page_no}.png" for page_no in page_numbers},
    )


def build_list_parse_csv_path(project_root: Path, output_config: OutputConfig, page_no: int) -> Path:
    return project_root / output_config.runs_dir / output_config.list_parse_dir / f"list_result{page_no}.csv"


def build_legacy_list_parse_csv_path(project_root: Path, output_config: OutputConfig, page_no: int) -> Path:
    return project_root / output_config.runs_dir / output_config.list_parse_dir / f"list_result{page_no:02d}.csv"


def resolve_list_parse_csv_path(project_root: Path, output_config: OutputConfig, page_no: int) -> Path:
    preferred = build_list_parse_csv_path(project_root, output_config, page_no)
    legacy = build_legacy_list_parse_csv_path(project_root, output_config, page_no)
    if preferred.is_file() or not legacy.is_file():
        return preferred
    return legacy


def build_detail_parse_csv_path(project_root: Path, output_config: OutputConfig, list_id: str) -> Path:
    page_no = _page_no_from_list_id(list_id)
    return project_root / output_config.runs_dir / output_config.detail_parse_dir / f"detail_result{page_no:02d}.csv"


def build_merged_parse_csv_path(project_root: Path, output_config: OutputConfig, list_id: str) -> Path:
    page_no = _page_no_from_list_id(list_id)
    return project_root / output_config.runs_dir / "merged_list" / f"merged_result{page_no:02d}.csv"


def build_merged_aggregate_csv_path(project_root: Path, output_config: OutputConfig) -> Path:
    return project_root / output_config.runs_dir / "merged_result_all.csv"


def build_final_result_csv_path(project_root: Path, output_config: OutputConfig) -> Path:
    return project_root / output_config.runs_dir / "merged_result.csv"


def build_final_result_xlsx_path(project_root: Path, output_config: OutputConfig) -> Path:
    return project_root / output_config.runs_dir / "merged_result.xlsx"


def build_final_result_images_dir(project_root: Path, output_config: OutputConfig) -> Path:
    return project_root / output_config.runs_dir / "merged_result_images"


def _reset_run_dir(output_root: Path, run_dir: Path) -> None:
    output_root = output_root.resolve()
    run_dir = run_dir.resolve()

    if output_root == run_dir or output_root not in run_dir.parents:
        raise ValueError(f"Unsafe run directory: {run_dir}")

    output_root.mkdir(parents=True, exist_ok=True)
    if run_dir.exists():
        shutil.rmtree(run_dir)


def deduplicate_records(records: list[ProductRecord]) -> list[ProductRecord]:
    seen: set[str] = set()
    unique_records: list[ProductRecord] = []
    for record in records:
        sku = _extract_sku_from_url(record.product_url)
        key = sku or record.product_url or f"{record.page_no}:{record.rank_on_page}:{record.product_name or ''}"
        if key in seen:
            continue
        seen.add(key)
        unique_records.append(record)
    return unique_records


def write_csv(records: list[ProductRecord], destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    frame = pd.DataFrame([record.to_dict() for record in records])
    frame.to_csv(destination, index=False, encoding="utf-8-sig")


def write_rows_csv(rows: list[dict[str, Any]], destination: Path, fieldnames: Sequence[str]) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    with destination.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(fieldnames), extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow(row)


def read_rows_csv(destination: Path) -> list[dict[str, str]]:
    if not destination.is_file():
        return []
    with destination.open("r", encoding="utf-8-sig", errors="replace", newline="") as handle:
        return list(csv.DictReader(handle))


def write_json(records: list[ProductRecord], destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    payload = [record.to_dict() for record in records]
    destination.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _page_no_from_list_id(list_id: str) -> int:
    digits = "".join(ch for ch in list_id if ch.isdigit())
    return int(digits[-2:]) if digits else 1


def _extract_sku_from_url(url: str | None) -> str | None:
    cleaned = str(url or "").strip()
    if not cleaned:
        return None
    match = re.search(r"-([A-Za-z]+\d+)\.html", cleaned, flags=re.IGNORECASE)
    if not match:
        return None
    return match.group(1).upper()
