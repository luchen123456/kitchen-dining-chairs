from __future__ import annotations

import argparse
from io import BytesIO
import math
import re
from pathlib import Path
from typing import Iterable

import pandas as pd
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

try:
    from openpyxl.drawing.image import Image as OpenpyxlImage
except ImportError:  # pragma: no cover
    OpenpyxlImage = None

try:
    from PIL import Image as PILImage
except ImportError:  # pragma: no cover
    PILImage = None

DEFAULT_INPUT_PATH = Path("output/kitchen_dining_chairs_result.csv")
DEFAULT_OUTPUT_PATH = Path("output/analysis/kitchen_dining_chairs_market_analysis.xlsx")
DEFAULT_TOP_N = 150
TOP_HOT_PRODUCTS_IMAGE_COLUMN = "产品缩略图"
TOP_HOT_PRODUCTS_IMAGE_SIZE = (96, 96)
TOP_HOT_PRODUCTS_IMAGE_COLUMN_WIDTH = 14

PRICE_BAND_ORDER = ["0-199", "200-399", "400-599", "600+", "未知"]
CHAIR_PATTERNS: list[tuple[str, list[str]]] = [
    ("Parsons Chair", ["parsons chair", "parson chair"]),
    ("Windsor Chair", ["windsor"]),
    ("Ladder Back Chair", ["ladder back"]),
    ("Cross Back Chair", ["cross back", "x back"]),
    ("Slat Back Chair", ["slat back"]),
    ("Wingback Chair", ["wingback"]),
    ("Barrel Chair", ["barrel"]),
    ("Side Chair", ["side chair"]),
    ("Lounge Chair", ["lounge chair", "lounge"]),
    ("Slipper Chair", ["slipper"]),
    ("Club Chair", ["club chair"]),
    ("Papasan Chair", ["papasan"]),
    ("Convertible Chair", ["convertible"]),
    ("Armless Chair", ["armless"]),
    ("Swivel Chair", ["swivel chair"]),
    ("Armchair", ["armchair", "arm chair"]),
    ("Dining Chair", ["dining chair", "kitchen chair"]),
]
MATERIAL_PATTERNS: list[tuple[str, list[str]]] = [
    ("Top Grain Leather", ["top grain leather"]),
    ("Faux Leather", ["faux leather", "pu leather", "vegan leather", "polyurethane"]),
    ("Leather", ["genuine leather", "leather"]),
    ("Linen Blend", ["linen blend"]),
    ("Polyester Blend", ["polyester blend"]),
    ("Faux Fur", ["faux fur"]),
    ("Corduroy", ["corduroy"]),
    ("Chenille", ["chenille"]),
    ("Boucle", ["boucle"]),
    ("Velvet", ["velvet"]),
    ("Teddy", ["teddy"]),
    ("Linen", ["linen"]),
    ("Polyester", ["polyester"]),
    ("Cotton", ["cotton"]),
    ("Fabric", ["fabric", "upholstered"]),
]


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Build a multi-sheet market analysis workbook from the final kitchen dining chairs result CSV."
    )
    parser.add_argument("--input", default=str(DEFAULT_INPUT_PATH), help="Input result CSV path")
    parser.add_argument("--output", default=str(DEFAULT_OUTPUT_PATH), help="Output XLSX path")
    parser.add_argument("--top-n", type=int, default=DEFAULT_TOP_N, help="How many hot products to include")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    input_path = Path(args.input).expanduser().resolve()
    output_path = Path(args.output).expanduser().resolve()
    output_path.parent.mkdir(parents=True, exist_ok=True)

    df = _load_dataset(input_path)
    sections = _build_market_overview_sections(df)
    price_band_summary = _build_price_band_summary(df)
    chair_material_matrix = _build_chair_material_matrix(df)
    brand_competition = _build_brand_competition(df)
    top_hot_products = _build_top_hot_products(df, top_n=args.top_n)

    workbook = Workbook()
    default_sheet = workbook.active
    workbook.remove(default_sheet)

    _write_top_hot_products_sheet(workbook, _top_hot_products_sheet_name(args.top_n), top_hot_products)
    overview_sheet = workbook.create_sheet("市场总览表")
    current_row = 1
    for title, section_df in sections:
        current_row = _write_titled_dataframe(overview_sheet, title, section_df, start_row=current_row)
        current_row += 2

    _style_sheet(overview_sheet, filter_rows=[])
    _write_table_sheet(workbook, "价格带汇总表", price_band_summary)
    _write_table_sheet(workbook, "椅型×材质交叉表", chair_material_matrix)
    _write_table_sheet(workbook, "品牌竞争表", brand_competition)

    workbook.save(output_path)
    print(f"Wrote market analysis workbook to {output_path}")
    return 0


def _load_dataset(path: Path) -> pd.DataFrame:
    df = pd.read_csv(path, encoding="utf-8-sig")
    df.columns = [str(column).strip() for column in df.columns]

    numeric_columns = [
        "current_price",
        "original_price",
        "rating_value",
        "total_review_count",
        "recent_6m_review_count",
    ]
    for column in numeric_columns:
        df[column] = _to_numeric_series(df.get(column))

    for column in (
        "brand",
        "chair_design",
        "upholstery_material",
        "frame_material",
        "product_name",
        "variant_summary",
        "review_summary",
        "product_url",
        "arms_included",
        "main_image_local_path",
        "product_description",
    ):
        df[column] = df.get(column, "").fillna("").astype(str).str.strip()

    df["is_sponsored_flag"] = _to_bool_series(df.get("is_sponsored"))
    df["appeared_as_organic_flag"] = _to_bool_series(df.get("appeared_as_organic"))
    df["价格带"] = df["current_price"].apply(_classify_price_band)
    df["价格带"] = pd.Categorical(df["价格带"], categories=PRICE_BAND_ORDER, ordered=True)
    df["主椅型"] = df.apply(
        lambda row: _normalize_by_patterns(
            primary_text=row.get("chair_design", ""),
            fallback_texts=[row.get("product_name", "")],
            patterns=CHAIR_PATTERNS,
            unknown_label="未知",
        ),
        axis=1,
    )
    df["主面料"] = df.apply(
        lambda row: _normalize_by_patterns(
            primary_text=row.get("upholstery_material", ""),
            fallback_texts=[row.get("product_name", ""), row.get("product_description", "")],
            patterns=MATERIAL_PATTERNS,
            unknown_label="未知",
        ),
        axis=1,
    )
    df["是否套装"] = df["product_name"].str.contains(
        r"set of 2|set of two|2-piece|2 piece|two-piece|two piece",
        case=False,
        regex=True,
        na=False,
    )
    df["广告类型"] = df["is_sponsored_flag"].map({True: "广告位", False: "自然位"})
    df["品牌"] = df["brand"].where(df["brand"].ne(""), "未标注品牌")
    return df


def _build_market_overview_sections(df: pd.DataFrame) -> list[tuple[str, pd.DataFrame]]:
    product_count = len(df)
    brand_count = df["品牌"].nunique(dropna=True)
    sponsored_count = int(df["is_sponsored_flag"].sum())
    organic_count = int(df["appeared_as_organic_flag"].sum())
    set_count = int(df["是否套装"].sum())

    core_metrics = pd.DataFrame(
        [
            {"指标": "商品总数", "值": product_count},
            {"指标": "品牌数", "值": brand_count},
            {"指标": "广告位商品数", "值": sponsored_count},
            {"指标": "广告位占比", "值": _format_pct(sponsored_count / product_count if product_count else 0)},
            {"指标": "自然位商品数", "值": organic_count},
            {"指标": "自然位占比", "值": _format_pct(organic_count / product_count if product_count else 0)},
            {"指标": "平均价格", "值": _round_value(df["current_price"].mean())},
            {"指标": "价格中位数", "值": _round_value(df["current_price"].median())},
            {"指标": "平均评分", "值": _round_value(df["rating_value"].mean(), 2)},
            {"指标": "平均总评论数", "值": _round_value(df["total_review_count"].mean())},
            {"指标": "平均近6个月评论数", "值": _round_value(df["recent_6m_review_count"].mean())},
            {"指标": "套装商品数", "值": set_count},
            {"指标": "套装商品占比", "值": _format_pct(set_count / product_count if product_count else 0)},
        ]
    )

    price_distribution = (
        df.groupby("价格带", dropna=False, observed=True)
        .agg(
            商品数=("sku", "count"),
            商品占比=("sku", lambda values: _format_pct(len(values) / product_count if product_count else 0)),
            平均价格=("current_price", "mean"),
            平均近6个月评论数=("recent_6m_review_count", "mean"),
        )
        .reset_index()
        .rename(columns={"价格带": "价格带"})
    )
    price_distribution["平均价格"] = price_distribution["平均价格"].apply(_round_value)
    price_distribution["平均近6个月评论数"] = price_distribution["平均近6个月评论数"].apply(_round_value)

    chair_distribution = (
        df.groupby("主椅型", dropna=False)
        .agg(
            商品数=("sku", "count"),
            商品占比=("sku", lambda values: _format_pct(len(values) / product_count if product_count else 0)),
            平均价格=("current_price", "mean"),
            平均近6个月评论数=("recent_6m_review_count", "mean"),
        )
        .reset_index()
        .rename(columns={"主椅型": "主椅型"})
        .sort_values(["商品数", "平均近6个月评论数"], ascending=[False, False])
    )
    chair_distribution["平均价格"] = chair_distribution["平均价格"].apply(_round_value)
    chair_distribution["平均近6个月评论数"] = chair_distribution["平均近6个月评论数"].apply(_round_value)

    material_distribution = (
        df.groupby("主面料", dropna=False)
        .agg(
            商品数=("sku", "count"),
            商品占比=("sku", lambda values: _format_pct(len(values) / product_count if product_count else 0)),
            平均价格=("current_price", "mean"),
            平均近6个月评论数=("recent_6m_review_count", "mean"),
        )
        .reset_index()
        .rename(columns={"主面料": "主面料"})
        .sort_values(["商品数", "平均近6个月评论数"], ascending=[False, False])
    )
    material_distribution["平均价格"] = material_distribution["平均价格"].apply(_round_value)
    material_distribution["平均近6个月评论数"] = material_distribution["平均近6个月评论数"].apply(_round_value)

    ad_comparison = (
        df.groupby("广告类型", dropna=False)
        .agg(
            商品数=("sku", "count"),
            平均价格=("current_price", "mean"),
            平均评分=("rating_value", "mean"),
            平均总评论数=("total_review_count", "mean"),
            平均近6个月评论数=("recent_6m_review_count", "mean"),
        )
        .reset_index()
        .sort_values("商品数", ascending=False)
    )
    for column in ("平均价格", "平均评分", "平均总评论数", "平均近6个月评论数"):
        ad_comparison[column] = ad_comparison[column].apply(_round_value)

    return [
        ("核心指标", core_metrics),
        ("价格带分布", price_distribution),
        ("椅型分布", chair_distribution),
        ("面料分布", material_distribution),
        ("广告位 vs 自然位", ad_comparison),
    ]


def _build_price_band_summary(df: pd.DataFrame) -> pd.DataFrame:
    product_count = len(df)
    summary = (
        df.groupby("价格带", dropna=False, observed=True)
        .agg(
            商品数=("sku", "count"),
            商品占比=("sku", lambda values: _format_pct(len(values) / product_count if product_count else 0)),
            平均价格=("current_price", "mean"),
            平均评分=("rating_value", "mean"),
            平均总评论数=("total_review_count", "mean"),
            平均近6个月评论数=("recent_6m_review_count", "mean"),
        )
        .reset_index()
        .rename(columns={"价格带": "价格带"})
    )
    for column in ("平均价格", "平均评分", "平均总评论数", "平均近6个月评论数"):
        summary[column] = summary[column].apply(_round_value)
    return summary


def _build_chair_material_matrix(df: pd.DataFrame) -> pd.DataFrame:
    matrix = (
        df.groupby(["主椅型", "主面料"], dropna=False)
        .agg(
            商品数=("sku", "count"),
            平均价格=("current_price", "mean"),
            平均评分=("rating_value", "mean"),
            平均总评论数=("total_review_count", "mean"),
            平均近6个月评论数=("recent_6m_review_count", "mean"),
        )
        .reset_index()
        .rename(columns={"主椅型": "椅型", "主面料": "面料"})
        .sort_values(["商品数", "平均近6个月评论数"], ascending=[False, False])
    )
    for column in ("平均价格", "平均评分", "平均总评论数", "平均近6个月评论数"):
        matrix[column] = matrix[column].apply(_round_value)
    return matrix


def _build_brand_competition(df: pd.DataFrame) -> pd.DataFrame:
    product_count = len(df)
    competition = (
        df.groupby("品牌", dropna=False)
        .agg(
            商品数=("sku", "count"),
            商品占比=("sku", lambda values: _format_pct(len(values) / product_count if product_count else 0)),
            平均价格=("current_price", "mean"),
            平均评分=("rating_value", "mean"),
            总评论量=("total_review_count", "sum"),
            近6个月评论量=("recent_6m_review_count", "sum"),
            平均近6个月评论数=("recent_6m_review_count", "mean"),
        )
        .reset_index()
        .sort_values(["近6个月评论量", "商品数"], ascending=[False, False])
        .rename(columns={"品牌": "品牌"})
    )
    for column in ("平均价格", "平均评分", "总评论量", "近6个月评论量", "平均近6个月评论数"):
        competition[column] = competition[column].apply(_round_value)
    return competition


def _build_top_hot_products(df: pd.DataFrame, top_n: int) -> pd.DataFrame:
    hot_products = (
        df.sort_values(
            by=["recent_6m_review_count", "total_review_count", "rating_value"],
            ascending=[False, False, False],
            na_position="last",
        )
        .head(top_n)
        .copy()
    )
    hot_products.insert(0, "排名", range(1, len(hot_products) + 1))
    hot_products["是否广告位"] = hot_products["is_sponsored_flag"].map({True: "是", False: "否"})
    hot_products["是否套装"] = hot_products["是否套装"].map({True: "是", False: "否"})

    selected = hot_products[
        [
            "排名",
            "main_image_local_path",
            "品牌",
            "product_name",
            "current_price",
            "价格带",
            "rating_value",
            "total_review_count",
            "recent_6m_review_count",
            "主椅型",
            "主面料",
            "frame_material",
            "arms_included",
            "是否套装",
            "是否广告位",
            "variant_summary",
            "review_summary",
            "product_url",
        ]
    ].rename(
        columns={
            "main_image_local_path": TOP_HOT_PRODUCTS_IMAGE_COLUMN,
            "product_name": "商品名",
            "current_price": "当前价格",
            "rating_value": "评分",
            "total_review_count": "总评论数",
            "recent_6m_review_count": "近6个月评论数",
            "frame_material": "框架材质",
            "arms_included": "是否带扶手",
            "variant_summary": "颜色/变体",
            "review_summary": "评论摘要",
            "product_url": "商品链接",
        }
    )
    for column in ("当前价格", "评分", "总评论数", "近6个月评论数"):
        selected[column] = selected[column].apply(_round_value)
    return selected


def _write_table_sheet(workbook: Workbook, sheet_name: str, dataframe: pd.DataFrame) -> None:
    worksheet = workbook.create_sheet(sheet_name)
    _write_dataframe(worksheet, dataframe, start_row=1)
    _style_sheet(worksheet, filter_rows=[1])


def _write_top_hot_products_sheet(workbook: Workbook, sheet_name: str, dataframe: pd.DataFrame) -> None:
    worksheet = workbook.create_sheet(sheet_name)
    columns = list(dataframe.columns)

    for column_index, column_name in enumerate(columns, start=1):
        worksheet.cell(row=1, column=column_index, value=column_name)

    image_column_index = columns.index(TOP_HOT_PRODUCTS_IMAGE_COLUMN) + 1
    for row_offset, (_, row) in enumerate(dataframe.iterrows(), start=1):
        excel_row = 1 + row_offset
        for column_index, column_name in enumerate(columns, start=1):
            value = row[column_name]
            if pd.isna(value):
                value = ""
            if column_name == TOP_HOT_PRODUCTS_IMAGE_COLUMN:
                worksheet.cell(row=excel_row, column=column_index, value="")
            else:
                worksheet.cell(row=excel_row, column=column_index, value=value)

        image_path = Path(str(row.get(TOP_HOT_PRODUCTS_IMAGE_COLUMN, "") or "").strip())
        if _embed_thumbnail_image(
            worksheet=worksheet,
            row_index=excel_row,
            column_index=image_column_index,
            image_path=image_path,
        ):
            worksheet.row_dimensions[excel_row].height = 78

    _style_sheet(worksheet, filter_rows=[1])
    worksheet.column_dimensions[get_column_letter(image_column_index)].width = TOP_HOT_PRODUCTS_IMAGE_COLUMN_WIDTH


def _top_hot_products_sheet_name(top_n: int) -> str:
    return f"热卖款画像表TOP{int(top_n)}"


def _write_titled_dataframe(worksheet, title: str, dataframe: pd.DataFrame, start_row: int) -> int:
    title_cell = worksheet.cell(row=start_row, column=1, value=title)
    title_cell.font = Font(bold=True, size=12)
    title_cell.fill = PatternFill(fill_type="solid", fgColor="D9EAF7")
    title_cell.alignment = Alignment(vertical="center")

    header_row = start_row + 1
    _write_dataframe(worksheet, dataframe, start_row=header_row)
    _style_header_row(worksheet, header_row, dataframe.shape[1])
    return header_row + len(dataframe)


def _write_dataframe(worksheet, dataframe: pd.DataFrame, start_row: int) -> None:
    columns = list(dataframe.columns)
    for column_index, column_name in enumerate(columns, start=1):
        worksheet.cell(row=start_row, column=column_index, value=column_name)
    for row_offset, (_, row) in enumerate(dataframe.iterrows(), start=1):
        for column_index, column_name in enumerate(columns, start=1):
            value = row[column_name]
            if pd.isna(value):
                value = ""
            worksheet.cell(row=start_row + row_offset, column=column_index, value=value)


def _style_sheet(worksheet, filter_rows: Iterable[int]) -> None:
    for row_index in filter_rows:
        _style_header_row(worksheet, row_index, worksheet.max_column)
        worksheet.auto_filter.ref = f"A{row_index}:{get_column_letter(worksheet.max_column)}{worksheet.max_row}"
        worksheet.freeze_panes = f"A{row_index + 1}"

    for row in worksheet.iter_rows():
        for cell in row:
            cell.alignment = Alignment(vertical="top", wrap_text=True)

    for column_cells in worksheet.columns:
        max_length = 0
        column_letter = get_column_letter(column_cells[0].column)
        for cell in column_cells:
            value = "" if cell.value is None else str(cell.value)
            if len(value) > max_length:
                max_length = len(value)
        worksheet.column_dimensions[column_letter].width = min(max(max_length + 2, 12), 45)


def _style_header_row(worksheet, row_index: int, column_count: int) -> None:
    for column_index in range(1, column_count + 1):
        cell = worksheet.cell(row=row_index, column=column_index)
        cell.font = Font(bold=True)
        cell.fill = PatternFill(fill_type="solid", fgColor="EAF2F8")
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)


def _embed_thumbnail_image(worksheet, row_index: int, column_index: int, image_path: Path) -> bool:
    if OpenpyxlImage is None or PILImage is None or not image_path.is_file():
        return False

    try:
        image = OpenpyxlImage(_build_thumbnail_buffer(image_path))
    except Exception:
        return False

    worksheet.add_image(image, f"{get_column_letter(column_index)}{row_index}")
    return True


def _build_thumbnail_buffer(image_path: Path) -> BytesIO:
    with PILImage.open(image_path) as image:
        prepared = image.convert("RGBA") if image.mode in {"RGBA", "LA", "P"} else image.convert("RGB")
        if prepared.mode == "RGBA":
            canvas = PILImage.new("RGB", prepared.size, (255, 255, 255))
            canvas.paste(prepared, mask=prepared.getchannel("A"))
            prepared = canvas

        prepared.thumbnail(TOP_HOT_PRODUCTS_IMAGE_SIZE)
        buffer = BytesIO()
        prepared.save(buffer, format="JPEG", quality=70, optimize=True)
        buffer.seek(0)
        return buffer


def _to_numeric_series(series: pd.Series | None) -> pd.Series:
    if series is None:
        return pd.Series(dtype="float64")
    cleaned = (
        series.fillna("")
        .astype(str)
        .str.replace(",", "", regex=False)
        .str.replace(r"[^\d.\-]", "", regex=True)
        .replace("", pd.NA)
    )
    return pd.to_numeric(cleaned, errors="coerce")


def _to_bool_series(series: pd.Series | None) -> pd.Series:
    if series is None:
        return pd.Series(dtype="bool")
    return series.fillna("").astype(str).str.strip().str.upper().eq("TRUE")


def _classify_price_band(value: float | int | None) -> str:
    if value is None or (isinstance(value, float) and math.isnan(value)):
        return "未知"
    if value < 200:
        return "0-199"
    if value < 400:
        return "200-399"
    if value < 600:
        return "400-599"
    return "600+"


def _normalize_by_patterns(
    *,
    primary_text: str,
    fallback_texts: list[str],
    patterns: list[tuple[str, list[str]]],
    unknown_label: str,
) -> str:
    candidates = [primary_text, *fallback_texts]
    normalized_candidates = [_normalize_text(candidate) for candidate in candidates if str(candidate).strip()]
    for normalized in normalized_candidates:
        for label, keywords in patterns:
            if any(keyword in normalized for keyword in keywords):
                return label

    if primary_text:
        first_segment = re.split(r"[|,/]", str(primary_text), maxsplit=1)[0].strip()
        if first_segment:
            return first_segment
    return unknown_label


def _normalize_text(value: str) -> str:
    return re.sub(r"\s+", " ", str(value or "").strip().lower())


def _round_value(value: float | int | None, digits: int = 1) -> float | str:
    if value is None or (isinstance(value, float) and math.isnan(value)):
        return ""
    return round(float(value), digits)


def _format_pct(value: float) -> str:
    return f"{value:.1%}"


if __name__ == "__main__":
    raise SystemExit(main())
