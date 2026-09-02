from __future__ import annotations

import argparse
import csv
import hashlib
import http.client
from io import BytesIO
from pathlib import Path
from typing import Any, Sequence
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font
from openpyxl.utils import get_column_letter

from utils.sku_dedupe import deduplicate_rows_by_sku

try:
    from openpyxl.drawing.image import Image as OpenpyxlImage
except ImportError:  # pragma: no cover - openpyxl is already required at runtime
    OpenpyxlImage = None

try:
    from PIL import Image as PILImage

    PILLOW_AVAILABLE = True
except ImportError:
    PILImage = None
    PILLOW_AVAILABLE = False

DEFAULT_IMAGE_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)
SUPPORTED_IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp"}
FINAL_RESULT_IMAGE_FIELD = "main_image_local_path"
FINAL_RESULT_DEFAULT_NAME = "merged_result.csv"
FINAL_RESULT_XLSX_NAME = "merged_result.xlsx"
FINAL_IMAGES_DIR_NAME = "merged_result_images"
DEFAULT_XLSX_IMAGE_MODE = "thumbnail"
THUMBNAIL_MAX_SIZE = (120, 120)
THUMBNAIL_JPEG_QUALITY = 60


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


def write_rows_xlsx(
    rows: Sequence[dict[str, Any]],
    fieldnames: Sequence[str],
    destination: Path,
    image_field: str = FINAL_RESULT_IMAGE_FIELD,
    image_render_mode: str = DEFAULT_XLSX_IMAGE_MODE,
) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)

    workbook = Workbook()
    worksheet = workbook.active
    worksheet.title = "merged_result"
    worksheet.freeze_panes = "A2"
    worksheet.sheet_view.showGridLines = True

    header_font = Font(bold=True)
    header_alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
    body_alignment = Alignment(vertical="top", wrap_text=True)

    image_url_column_index = fieldnames.index("main_image_url") + 1 if "main_image_url" in fieldnames else None
    header_image_label = "main_image" if image_render_mode != "path" else image_field

    for column_index, field_name in enumerate(fieldnames, start=1):
        header_value = header_image_label if field_name == image_field else field_name
        cell = worksheet.cell(row=1, column=column_index, value=header_value)
        cell.font = header_font
        cell.alignment = header_alignment

    image_column_index = fieldnames.index(image_field) + 1 if image_field in fieldnames else None

    for row_index, row in enumerate(rows, start=2):
        worksheet.row_dimensions[row_index].height = 20
        for column_index, field_name in enumerate(fieldnames, start=1):
            value = row.get(field_name, "")
            cell = worksheet.cell(row=row_index, column=column_index, value="" if value is None else str(value))
            cell.alignment = body_alignment

        if image_column_index is not None:
            image_path = Path(str(row.get(image_field) or "").strip())
            image_cell = worksheet.cell(row=row_index, column=image_column_index)
            _render_image_cell(
                worksheet=worksheet,
                row_index=row_index,
                image_column_index=image_column_index,
                image_url_column_index=image_url_column_index,
                image_path=image_path,
                image_render_mode=image_render_mode,
                image_cell=image_cell,
            )

    worksheet.auto_filter.ref = worksheet.dimensions
    _set_column_widths(worksheet, fieldnames, rows, image_field)
    workbook.save(destination)


def build_final_result_rows(
    rows: Sequence[dict[str, Any]],
    images_dir: Path,
    image_column_position: int = 1,
) -> tuple[list[dict[str, Any]], list[str]]:
    normalized_rows = _normalize_source_rows(rows)
    final_rows: list[dict[str, Any]] = []

    ordered_source_fields: list[str] = []
    seen_fields: set[str] = set()

    for row in normalized_rows:
        final_row: dict[str, Any] = {
            FINAL_RESULT_IMAGE_FIELD: str(_build_image_destination(row, images_dir)),
        }
        for field_name, value in row.items():
            if field_name == "merge_status":
                continue
            if field_name not in seen_fields:
                seen_fields.add(field_name)
                ordered_source_fields.append(field_name)
            final_row[field_name] = value
        final_rows.append(final_row)

    insert_at = max(0, min(max(1, int(image_column_position)) - 1, len(ordered_source_fields)))
    fieldnames = list(ordered_source_fields)
    fieldnames.insert(insert_at, FINAL_RESULT_IMAGE_FIELD)
    return final_rows, fieldnames


def download_main_images(
    rows: Sequence[dict[str, Any]],
    images_dir: Path,
    timeout_seconds: int = 20,
    overwrite: bool = False,
    progress_every: int = 25,
) -> dict[str, int]:
    images_dir.mkdir(parents=True, exist_ok=True)
    stats = {
        "attempted": 0,
        "downloaded": 0,
        "skipped": 0,
        "failed": 0,
    }

    normalized_rows = _normalize_source_rows(rows)
    rows_with_images = [row for row in normalized_rows if str(row.get("main_image_url") or "").strip()]
    total = len(rows_with_images)

    for index, row in enumerate(rows_with_images, start=1):
        image_url = str(row.get("main_image_url") or "").strip()
        destination = _build_image_destination(row, images_dir)
        if destination.exists() and not overwrite:
            stats["skipped"] += 1
        else:
            stats["attempted"] += 1
            destination.parent.mkdir(parents=True, exist_ok=True)

            try:
                payload = _download_image_bytes(image_url=image_url, timeout_seconds=timeout_seconds)
                destination.write_bytes(payload)
                stats["downloaded"] += 1
            except (HTTPError, URLError, TimeoutError, OSError, http.client.IncompleteRead, ValueError):
                stats["failed"] += 1

        if total > 0 and (
            index == total
            or index == 1
            or (progress_every > 0 and index % progress_every == 0)
        ):
            print(
                f"[{index}/{total}] downloaded={stats['downloaded']} "
                f"skipped={stats['skipped']} failed={stats['failed']}"
            )

    return stats


def _download_image_bytes(image_url: str, timeout_seconds: int) -> bytes:
    last_error: Exception | None = None
    for _ in range(3):
        request = Request(
            image_url,
            headers={
                "User-Agent": DEFAULT_IMAGE_USER_AGENT,
                "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
            },
        )
        try:
            with urlopen(request, timeout=timeout_seconds) as response:
                payload = response.read()
            if not payload:
                raise ValueError("empty image payload")
            return payload
        except (HTTPError, URLError, TimeoutError, OSError, http.client.IncompleteRead, ValueError) as exc:
            last_error = exc
    if last_error is None:
        raise ValueError("unknown image download failure")
    raise last_error


def _try_embed_image(
    worksheet,
    row_index: int,
    column_index: int,
    image_path: Path,
    use_thumbnail: bool = False,
) -> bool:
    if not image_path.is_file() or not PILLOW_AVAILABLE or OpenpyxlImage is None:
        return False

    try:
        image_source = _build_thumbnail_image_source(image_path) if use_thumbnail else str(image_path)
        image = OpenpyxlImage(image_source)
    except Exception:
        return False

    max_height = 110
    if image.height and image.height > max_height:
        scale = max_height / float(image.height)
        image.height = int(image.height * scale)
        image.width = int(image.width * scale)

    worksheet.add_image(image, f"{get_column_letter(column_index)}{row_index}")
    worksheet.row_dimensions[row_index].height = max(84, min(140, image.height * 0.75))
    return True


def _build_thumbnail_image_source(image_path: Path):
    if not PILLOW_AVAILABLE or PILImage is None:
        return str(image_path)

    with PILImage.open(image_path) as image:
        prepared = image.convert("RGBA") if image.mode in {"RGBA", "LA", "P"} else image.convert("RGB")
        if prepared.mode == "RGBA":
            canvas = PILImage.new("RGB", prepared.size, (255, 255, 255))
            canvas.paste(prepared, mask=prepared.getchannel("A"))
            prepared = canvas

        prepared.thumbnail(THUMBNAIL_MAX_SIZE)
        buffer = BytesIO()
        prepared.save(buffer, format="JPEG", quality=THUMBNAIL_JPEG_QUALITY, optimize=True)
        buffer.seek(0)
        return buffer


def _render_image_cell(
    worksheet,
    row_index: int,
    image_column_index: int,
    image_url_column_index: int | None,
    image_path: Path,
    image_render_mode: str,
    image_cell,
) -> None:
    if image_render_mode in {"embed", "thumbnail"}:
        if _try_embed_image(
            worksheet,
            row_index,
            image_column_index,
            image_path,
            use_thumbnail=image_render_mode == "thumbnail",
        ):
            image_cell.value = ""
            image_cell.alignment = Alignment(horizontal="center", vertical="center")
        return

    if image_render_mode in {"formula", "hyperlink"} and image_url_column_index is not None:
        url_ref = f"${get_column_letter(image_url_column_index)}{row_index}"
        worksheet.row_dimensions[row_index].height = 84
        image_cell.alignment = Alignment(horizontal="center", vertical="center")
        if image_render_mode == "formula":
            image_cell.value = (
                f'=IF({url_ref}="","",IFERROR(IMAGE({url_ref}),HYPERLINK({url_ref},"查看图片")))'
            )
        else:
            image_cell.value = f'=IF({url_ref}="","",HYPERLINK({url_ref},"查看图片"))'
        return


def _set_column_widths(
    worksheet,
    fieldnames: Sequence[str],
    rows: Sequence[dict[str, Any]],
    image_field: str,
) -> None:
    for column_index, field_name in enumerate(fieldnames, start=1):
        column_letter = get_column_letter(column_index)
        if field_name == image_field:
            worksheet.column_dimensions[column_letter].width = 18
            continue

        max_length = len(field_name)
        for row in rows[:50]:
            value = str(row.get(field_name, "") or "")
            if len(value) > max_length:
                max_length = len(value)
        worksheet.column_dimensions[column_letter].width = min(max(max_length + 2, 12), 45)


def _normalize_source_rows(rows: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    if not rows:
        return []
    first_row_keys = set(rows[0].keys())
    if any(key.startswith("list_") for key in first_row_keys):
        normalized_rows, _ = deduplicate_rows_by_sku(rows)
        return normalized_rows
    return [dict(row) for row in rows]


def _build_image_destination(row: dict[str, Any], images_dir: Path) -> Path:
    image_url = str(row.get("main_image_url") or "").strip()
    stem = _preferred_image_stem(row)
    suffix = _image_suffix_from_url(image_url)
    return images_dir / f"{stem}{suffix}"


def _preferred_image_stem(row: dict[str, Any]) -> str:
    for field_name in ("sku", "detail_id", "product_name"):
        value = str(row.get(field_name) or "").strip()
        if value:
            return _sanitize_filename(value)
    image_url = str(row.get("main_image_url") or "").strip()
    if image_url:
        return hashlib.sha1(image_url.encode("utf-8")).hexdigest()[:16]
    return "image_missing"


def _image_suffix_from_url(image_url: str) -> str:
    suffix = Path(urlparse(image_url).path).suffix.lower()
    if suffix in SUPPORTED_IMAGE_SUFFIXES:
        return suffix
    return ".jpg"


def _sanitize_filename(value: str) -> str:
    cleaned = "".join(ch if ch.isalnum() or ch in {"-", "_"} else "_" for ch in value.strip())
    compacted = "_".join(part for part in cleaned.split("_") if part)
    return compacted[:120] or "image"


def main() -> int:
    parser = argparse.ArgumentParser(description="Build final result CSV and optionally download main images.")
    parser.add_argument("--input", required=True, help="Input CSV path")
    parser.add_argument("--output", help="Output CSV path; defaults to <input-dir>/merged_result.csv")
    parser.add_argument("--xlsx-output", help="Output XLSX path; defaults to <input-dir>/merged_result.xlsx")
    parser.add_argument(
        "--xlsx-image-mode",
        choices=("formula", "hyperlink", "embed", "thumbnail", "path"),
        default=DEFAULT_XLSX_IMAGE_MODE,
        help="How the XLSX image column should render product images",
    )
    parser.add_argument(
        "--image-column-position",
        type=int,
        default=1,
        help="1-based position for the image column in CSV/XLSX output; use 2 to place thumbnails in the second column",
    )
    parser.add_argument(
        "--images-dir",
        help="Directory for downloaded images; defaults to <input-dir>/merged_result_images",
    )
    parser.add_argument("--download-images", action="store_true", help="Download all main_image_url files")
    parser.add_argument("--overwrite-images", action="store_true", help="Re-download images that already exist")
    parser.add_argument("--timeout-seconds", type=int, default=20, help="Image download timeout in seconds")
    parser.add_argument(
        "--progress-every",
        type=int,
        default=25,
        help="Print download progress every N images when --download-images is enabled; 0 disables interval updates",
    )
    args = parser.parse_args()

    input_path = Path(args.input).expanduser().resolve()
    rows, _ = read_rows_csv(input_path)

    output_path = (
        Path(args.output).expanduser().resolve()
        if args.output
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

    if args.download_images:
        stats = download_main_images(
            rows=rows,
            images_dir=images_dir,
            timeout_seconds=args.timeout_seconds,
            overwrite=args.overwrite_images,
            progress_every=args.progress_every,
        )
        print(
            "Downloaded main images to "
            f"{images_dir} (attempted={stats['attempted']}, downloaded={stats['downloaded']}, "
            f"skipped={stats['skipped']}, failed={stats['failed']})"
        )

    final_rows, fieldnames = build_final_result_rows(
        rows,
        images_dir,
        image_column_position=args.image_column_position,
    )
    write_rows_csv(final_rows, fieldnames, output_path)
    write_rows_xlsx(final_rows, fieldnames, xlsx_output_path, image_render_mode=args.xlsx_image_mode)

    print(f"Wrote {len(final_rows)} final rows to {output_path}")
    print(f"Wrote {len(final_rows)} final rows to {xlsx_output_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
