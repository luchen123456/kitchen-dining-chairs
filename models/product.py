from __future__ import annotations

from dataclasses import asdict, dataclass

CORE_FIELDS = (
    "product_name",
    "current_price",
    "rating_value",
    "review_count",
    "product_url",
    "main_image_url",
)


@dataclass(slots=True)
class ProductRecord:
    job_id: str
    source_site: str
    category_name: str
    category_url: str
    page_no: int
    rank_on_page: int
    is_sponsored: bool = False
    product_name: str | None = None
    brand: str | None = None
    current_price: float | None = None
    original_price: float | None = None
    discount_text: str | None = None
    rating_value: float | None = None
    review_count: int | None = None
    delivery_text: str | None = None
    variant_summary: str | None = None
    product_url: str | None = None
    main_image_url: str | None = None
    crawl_time: str | None = None

    def to_dict(self) -> dict:
        return asdict(self)

    def is_filled(self, field_name: str) -> bool:
        value = getattr(self, field_name)
        return value not in (None, "")
