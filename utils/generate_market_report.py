from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
import winreg
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any

from utils import market_analysis

DEFAULT_INPUT_PATH = Path("output/kitchen_dining_chairs_result.csv")
DEFAULT_ANALYSIS_XLSX_PATH = Path("output/analysis/kitchen_dining_chairs_market_analysis.xlsx")
DEFAULT_REPORT_INPUT_PATH = Path("output/analysis/kitchen_dining_chairs_market_report_input.json")
DEFAULT_REPORT_MD_PATH = Path("output/analysis/kitchen_dining_chairs_market_report.md")
DEFAULT_REPORT_RAW_PATH = Path("output/analysis/kitchen_dining_chairs_market_report_response.json")
DEFAULT_TOP_N = 150
DEFAULT_MODEL = "qwen-plus"
DEFAULT_BASE_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions"

REVIEW_THEME_PATTERNS: list[tuple[str, list[str]]] = [
    ("舒适", ["comfort", "comfortable", "comfy", "soft", "cozy"]),
    ("易安装", ["easy assembly", "easy to assemble", "assembly", "assembled"]),
    ("款式/颜值", ["stylish", "design", "modern", "look", "beautiful", "appearance"]),
    ("颜色", ["color", "colour"]),
    ("材质手感", ["material", "fabric", "velvet", "linen", "leather", "boucle"]),
    ("质量/做工", ["quality", "well-made", "sturdy", "durable"]),
    ("尺寸空间", ["small space", "size", "height", "wide seat", "seat", "fit"]),
    ("稳定性", ["stability", "stable", "wobble", "sturdy"]),
    ("旋转功能", ["swivel", "rotation", "360"]),
    ("坐感偏硬", ["firm", "hard"]),
    ("配送/包装", ["delivery", "packaging", "packed"]),
    ("脚凳/收纳", ["ottoman", "storage"]),
]

SELLING_POINT_PATTERNS: list[tuple[str, list[str]]] = [
    ("现代风格", ["modern", "minimalist", "contemporary"]),
    ("中古风格", ["mid-century", "mid century"]),
    ("旋转", ["swivel", "360"]),
    ("脚凳组合", ["ottoman"]),
    ("小空间友好", ["small space", "compact"]),
    ("金属框架", ["metal frame", "metal legs", "metal base"]),
    ("实木框架", ["solid wood", "wood frame", "wood legs"]),
    ("耐用稳固", ["durable", "sturdy", "stable", "support"]),
    ("免安装/易安装", ["no assembly", "easy assembly", "assembly required"]),
    ("套装", ["set of 2", "2-piece", "two-piece"]),
    ("靠枕/额外抱枕", ["extra pillow", "lumbar pillow", "pillow"]),
    ("人体工学/包裹感", ["ergonomic", "curved back", "sheltering", "supportive"]),
]


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Generate a JSON summary and LLM-written markdown market report."
    )
    parser.add_argument("--input", default=str(DEFAULT_INPUT_PATH), help="Input result CSV path")
    parser.add_argument(
        "--analysis-xlsx",
        default=str(DEFAULT_ANALYSIS_XLSX_PATH),
        help="Existing analysis workbook path for reference in metadata",
    )
    parser.add_argument("--report-input", default=str(DEFAULT_REPORT_INPUT_PATH), help="Output JSON summary path")
    parser.add_argument("--report-md", default=str(DEFAULT_REPORT_MD_PATH), help="Output markdown report path")
    parser.add_argument("--raw-response", default=str(DEFAULT_REPORT_RAW_PATH), help="Output raw LLM response path")
    parser.add_argument("--model", default=DEFAULT_MODEL, help="DashScope model name")
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL, help="DashScope compatible endpoint")
    parser.add_argument("--top-n", type=int, default=DEFAULT_TOP_N, help="Top hot products to analyze")
    parser.add_argument("--skip-llm", action="store_true", help="Only write the structured report input JSON")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    input_path = Path(args.input).expanduser().resolve()
    analysis_xlsx_path = Path(args.analysis_xlsx).expanduser().resolve()
    report_input_path = Path(args.report_input).expanduser().resolve()
    report_md_path = Path(args.report_md).expanduser().resolve()
    raw_response_path = Path(args.raw_response).expanduser().resolve()

    report_input_path.parent.mkdir(parents=True, exist_ok=True)
    report_md_path.parent.mkdir(parents=True, exist_ok=True)
    raw_response_path.parent.mkdir(parents=True, exist_ok=True)

    summary = build_report_input(
        input_path=input_path,
        analysis_xlsx_path=analysis_xlsx_path,
        top_n=args.top_n,
    )
    report_input_path.write_text(
        json.dumps(summary, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(f"Wrote report input JSON to {report_input_path}")

    if args.skip_llm:
        return 0

    prompt = _build_prompt(summary)

    try:
        api_key = _load_dashscope_api_key()
        response_payload = _call_dashscope_chat_completion(
            api_key=api_key,
            model=args.model,
            base_url=args.base_url,
            prompt=prompt,
        )
        raw_response_path.write_text(
            json.dumps(response_payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        report_text = _extract_report_text(response_payload)
        if not report_text.strip():
            raise RuntimeError("DashScope response did not include report content")
    except Exception as exc:  # noqa: BLE001
        report_text = _build_fallback_report(summary, error_text=str(exc))
        raw_response_path.write_text(
            json.dumps({"error": str(exc)}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    report_md_path.write_text(report_text, encoding="utf-8")
    print(f"Wrote markdown report to {report_md_path}")
    print(f"Wrote raw LLM response to {raw_response_path}")
    return 0


def build_report_input(*, input_path: Path, analysis_xlsx_path: Path, top_n: int) -> dict[str, Any]:
    df = market_analysis._load_dataset(input_path)
    overview_sections = market_analysis._build_market_overview_sections(df)
    price_band_summary = market_analysis._build_price_band_summary(df)
    chair_material_matrix = market_analysis._build_chair_material_matrix(df)
    brand_competition = market_analysis._build_brand_competition(df)
    top_hot_products = market_analysis._build_top_hot_products(df, top_n=top_n)

    review_theme_counts = _count_themes(df["review_summary"].fillna("").astype(str), REVIEW_THEME_PATTERNS)
    selling_point_counts = _count_themes(
        (
            df["feature_bullets"].fillna("").astype(str)
            + " | "
            + df["product_description"].fillna("").astype(str)
        ),
        SELLING_POINT_PATTERNS,
    )

    summary = {
        "metadata": {
            "generated_at": datetime.now().isoformat(timespec="seconds"),
            "source_csv": str(input_path),
            "analysis_workbook": str(analysis_xlsx_path),
            "product_count": int(len(df)),
            "brand_count": int(df["品牌"].nunique(dropna=True)),
            "sheet_names": [
                "市场总览表",
                "价格带汇总表",
                "椅型×材质交叉表",
                "品牌竞争表",
                market_analysis._top_hot_products_sheet_name(top_n),
            ],
        },
        "data_quality": {
            "missing_current_price": int(df["current_price"].isna().sum()),
            "missing_rating": int(df["rating_value"].isna().sum()),
            "missing_recent_6m_review_count": int(df["recent_6m_review_count"].isna().sum()),
            "missing_upholstery_material": int(df["upholstery_material"].eq("").sum()),
            "missing_chair_design": int(df["chair_design"].eq("").sum()),
            "composite_chair_design_rows": int(df["chair_design"].str.contains(",", regex=False, na=False).sum()),
            "composite_upholstery_material_rows": int(
                df["upholstery_material"].str.contains(",", regex=False, na=False).sum()
            ),
        },
        "market_overview": {
            title: _dataframe_to_records(section_df)
            for title, section_df in overview_sections
        },
        "price_band_summary": _dataframe_to_records(price_band_summary),
        "chair_material_matrix_top30": _dataframe_to_records(chair_material_matrix.head(30)),
        "brand_competition_top30": _dataframe_to_records(brand_competition.head(30)),
        "top_hot_products": _dataframe_to_records(top_hot_products),
        "review_theme_counts": review_theme_counts,
        "selling_point_theme_counts": selling_point_counts,
        "notable_examples": {
            "highest_recent_review_products": _dataframe_to_records(
                top_hot_products[
                    [
                        "排名",
                        "品牌",
                        "商品名",
                        "当前价格",
                        "近6个月评论数",
                        "总评论数",
                        "主椅型",
                        "主面料",
                    ]
                ].head(10)
            ),
            "top_brands_by_recent_reviews": _dataframe_to_records(
                brand_competition[
                    ["品牌", "商品数", "平均价格", "平均评分", "近6个月评论量", "平均近6个月评论数"]
                ].head(10)
            ),
            "top_price_bands_by_recent_reviews": _dataframe_to_records(
                price_band_summary[["价格带", "商品数", "平均价格", "平均评分", "平均近6个月评论数"]]
            ),
        },
    }
    return summary


def _dataframe_to_records(dataframe) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for raw_record in dataframe.to_dict(orient="records"):
        cleaned: dict[str, Any] = {}
        for key, value in raw_record.items():
            if value is None:
                cleaned[str(key)] = ""
            elif isinstance(value, float) and (value != value):
                cleaned[str(key)] = ""
            else:
                cleaned[str(key)] = value
        records.append(cleaned)
    return records


def _count_themes(texts, patterns: list[tuple[str, list[str]]]) -> list[dict[str, Any]]:
    counter: Counter[str] = Counter()
    text_count = 0
    for text in texts:
        normalized = _normalize_text(text)
        if not normalized:
            continue
        text_count += 1
        matched_labels: set[str] = set()
        for label, keywords in patterns:
            if any(keyword in normalized for keyword in keywords):
                matched_labels.add(label)
        for label in matched_labels:
            counter[label] += 1

    ranked = counter.most_common()
    return [
        {
            "主题": label,
            "命中商品数": count,
            "覆盖率": f"{(count / text_count):.1%}" if text_count else "0.0%",
        }
        for label, count in ranked
    ]


def _normalize_text(value: str) -> str:
    return re.sub(r"\s+", " ", str(value or "").strip().lower())


def _load_dashscope_api_key() -> str:
    api_key = os.getenv("DASHSCOPE_API_KEY")
    if api_key:
        return api_key

    for root, subkey in (
        (winreg.HKEY_CURRENT_USER, r"Environment"),
        (winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"),
    ):
        try:
            with winreg.OpenKey(root, subkey) as key:
                value, _ = winreg.QueryValueEx(key, "DASHSCOPE_API_KEY")
                if value:
                    return str(value)
        except FileNotFoundError:
            continue

    raise RuntimeError("DASHSCOPE_API_KEY was not found in process, user, or machine environment")


def _build_prompt(summary: dict[str, Any]) -> str:
    summary_text = json.dumps(summary, ensure_ascii=False, indent=2)
    return (
        "你是一名资深电商市场分析师，正在基于 Wayfair Kitchen & Dining Chairs 类目数据撰写市场调研报告。\n"
        "请严格基于我提供的 JSON 数据写中文 Markdown 报告，不要编造没有在数据中出现的事实。\n"
        "要求：\n"
        "1. 报告标题为《Wayfair Kitchen & Dining Chairs 市场调研报告》。\n"
        "2. 必须包含这些章节：执行摘要、市场盘子、价格带分析、热卖款画像、品牌竞争格局、用户关注点 vs 商家卖点、广告位 vs 自然位、机会点与建议。\n"
        "3. 每个章节尽量引用明确数字或排序结果，不要只写空泛判断。\n"
        "4. 机会点至少给出 5 条，并说明依据。\n"
        "5. 如果某个结论证据不足，要明确写“当前数据不足以证明”。\n"
        "6. 语言务实、像真正给业务看的分析稿，不要写成提示词或模型自述。\n\n"
        "以下是结构化分析输入：\n"
        f"{summary_text}"
    )


def _call_dashscope_chat_completion(
    *,
    api_key: str,
    model: str,
    base_url: str,
    prompt: str,
) -> dict[str, Any]:
    payload = {
        "model": model,
        "temperature": 0.3,
        "max_tokens": 4000,
        "messages": [
            {
                "role": "system",
                "content": "You are a rigorous ecommerce market analyst. Use only provided evidence.",
            },
            {
                "role": "user",
                "content": prompt,
            },
        ],
    }

    curl_binary = shutil.which("curl.exe") or shutil.which("curl")
    if curl_binary:
        return _call_dashscope_with_curl(
            curl_binary=curl_binary,
            api_key=api_key,
            base_url=base_url,
            payload=payload,
        )
    return _call_dashscope_with_urllib(api_key=api_key, base_url=base_url, payload=payload)


def _call_dashscope_with_curl(
    *,
    curl_binary: str,
    api_key: str,
    base_url: str,
    payload: dict[str, Any],
) -> dict[str, Any]:
    completed = subprocess.run(
        [
            curl_binary,
            "--silent",
            "--show-error",
            "--location",
            base_url,
            "--header",
            f"Authorization: Bearer {api_key}",
            "--header",
            "Content-Type: application/json",
            "--data-binary",
            "@-",
        ],
        input=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        capture_output=True,
        check=False,
    )
    if completed.returncode != 0:
        raise RuntimeError(completed.stderr.decode("utf-8", errors="ignore").strip() or "curl request failed")
    response_text = completed.stdout.decode("utf-8", errors="ignore")
    response_payload = json.loads(response_text)
    if "error" in response_payload:
        raise RuntimeError(json.dumps(response_payload["error"], ensure_ascii=False))
    return response_payload


def _call_dashscope_with_urllib(
    *,
    api_key: str,
    base_url: str,
    payload: dict[str, Any],
) -> dict[str, Any]:
    request = urllib.request.Request(
        url=base_url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=120) as response:
            response_text = response.read().decode("utf-8", errors="ignore")
    except urllib.error.HTTPError as exc:
        message = exc.read().decode("utf-8", errors="ignore")
        raise RuntimeError(f"HTTP {exc.code}: {message[:400]}") from exc
    response_payload = json.loads(response_text)
    if "error" in response_payload:
        raise RuntimeError(json.dumps(response_payload["error"], ensure_ascii=False))
    return response_payload


def _extract_report_text(response_payload: dict[str, Any]) -> str:
    choices = response_payload.get("choices") or []
    if not choices:
        return ""
    message = choices[0].get("message") or {}
    content = message.get("content") or ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        text_chunks = []
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text":
                text_chunks.append(str(item.get("text") or ""))
            elif isinstance(item, str):
                text_chunks.append(item)
        return "\n".join(chunk for chunk in text_chunks if chunk)
    return str(content)


def _build_fallback_report(summary: dict[str, Any], error_text: str) -> str:
    meta = summary["metadata"]
    price_bands = summary["price_band_summary"][:4]
    brands = summary["brand_competition_top30"][:5]
    hot_products = summary["top_hot_products"][:5]
    review_themes = summary["review_theme_counts"][:5]
    selling_themes = summary["selling_point_theme_counts"][:5]

    def fmt_rows(rows: list[dict[str, Any]], columns: list[str]) -> str:
        lines = []
        for row in rows:
            parts = [f"{column}: {row.get(column, '')}" for column in columns]
            lines.append("- " + " | ".join(parts))
        return "\n".join(lines)

    return (
        "# Wayfair Kitchen & Dining Chairs 市场调研报告\n\n"
        f"> 说明：本次百炼调用失败，以下为基于结构化结果自动生成的保底版报告。错误信息：`{error_text}`\n\n"
        "## 执行摘要\n"
        f"- 本次样本共覆盖 {meta['product_count']} 个商品、{meta['brand_count']} 个品牌。\n"
        "- 从价格带和近6个月评论数看，主流热度集中在中低价至中价段。\n"
        "- 热卖结构组合和品牌竞争格局已经可以初步判断，但用户关注点与卖点关系仍建议结合后续 LLM 深度解读。\n\n"
        "## 价格带分析\n"
        f"{fmt_rows(price_bands, ['价格带', '商品数', '平均价格', '平均评分', '平均近6个月评论数'])}\n\n"
        "## 品牌竞争格局\n"
        f"{fmt_rows(brands, ['品牌', '商品数', '平均价格', '平均评分', '近6个月评论量'])}\n\n"
        "## 热卖款画像\n"
        f"{fmt_rows(hot_products, ['排名', '品牌', '商品名', '当前价格', '近6个月评论数', '主椅型', '主面料'])}\n\n"
        "## 用户关注点 vs 商家卖点\n"
        "### 用户关注点\n"
        f"{fmt_rows(review_themes, ['主题', '命中商品数', '覆盖率'])}\n\n"
        "### 商家卖点\n"
        f"{fmt_rows(selling_themes, ['主题', '命中商品数', '覆盖率'])}\n"
    )


if __name__ == "__main__":
    raise SystemExit(main())
