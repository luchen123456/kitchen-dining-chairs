from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from config import QualityConfig, RiskConfig
from models.product import CORE_FIELDS, ProductRecord

if TYPE_CHECKING:
    from playwright.async_api import Page


class CrawlStop(RuntimeError):
    """Base exception for intentional fail-fast stops."""


class ChallengeDetected(CrawlStop):
    """Raised when the page appears to be a challenge or block page."""


class EmptyPageError(CrawlStop):
    """Raised when no usable records were extracted."""


class DataQualityError(CrawlStop):
    """Raised when extracted data quality falls below thresholds."""


@dataclass(slots=True)
class QualityReport:
    record_count: int
    core_field_fill_rate: float
    field_fill_rates: dict[str, float]

    def to_log_string(self) -> str:
        details = ", ".join(f"{field}={rate:.0%}" for field, rate in self.field_fill_rates.items())
        return f"records={self.record_count}, core_fill_rate={self.core_field_fill_rate:.0%}, {details}"


async def assert_page_not_challenge(page: "Page", risk_config: RiskConfig) -> None:
    if not risk_config.stop_on_challenge:
        return

    title = (await page.title() or "").lower()
    body_text = await page.evaluate(
        "() => (document.body && document.body.innerText ? document.body.innerText : '').slice(0, 12000)"
    )
    html_text = await page.evaluate(
        "() => (document.documentElement ? document.documentElement.outerHTML : '').slice(0, 20000)"
    )
    haystack = f"{title}\n{body_text}\n{html_text}".lower()

    for keyword in risk_config.challenge_keywords:
        if keyword.lower() in haystack:
            raise ChallengeDetected(f"Detected challenge keyword: {keyword}")


def assert_records_or_raise(records: list[ProductRecord], quality_config: QualityConfig) -> QualityReport:
    if not records:
        raise EmptyPageError("No product records extracted")

    report = build_quality_report(records)

    if len(records) < quality_config.min_card_count:
        raise DataQualityError(
            f"Only {len(records)} records extracted; below minimum threshold {quality_config.min_card_count}"
        )
    if report.core_field_fill_rate < quality_config.min_core_field_fill_rate:
        raise DataQualityError(
            f"Core field fill rate {report.core_field_fill_rate:.0%} below threshold "
            f"{quality_config.min_core_field_fill_rate:.0%}"
        )
    if 1 - report.field_fill_rates["product_name"] > quality_config.max_missing_product_name_ratio:
        raise DataQualityError("product_name missing ratio is too high")
    if 1 - report.field_fill_rates["product_url"] > quality_config.max_missing_product_url_ratio:
        raise DataQualityError("product_url missing ratio is too high")

    return report


def build_quality_report(records: list[ProductRecord]) -> QualityReport:
    field_fill_rates: dict[str, float] = {}
    for field_name in CORE_FIELDS:
        filled = sum(1 for record in records if record.is_filled(field_name))
        field_fill_rates[field_name] = filled / len(records)

    total_core_cells = len(records) * len(CORE_FIELDS)
    filled_core_cells = sum(
        1
        for record in records
        for field_name in CORE_FIELDS
        if record.is_filled(field_name)
    )
    core_field_fill_rate = filled_core_cells / total_core_cells

    return QualityReport(
        record_count=len(records),
        core_field_fill_rate=core_field_fill_rate,
        field_fill_rates=field_fill_rates,
    )
