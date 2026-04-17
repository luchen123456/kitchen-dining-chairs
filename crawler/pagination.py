from __future__ import annotations

from dataclasses import dataclass


@dataclass(slots=True)
class PageTarget:
    page_no: int
    url: str


class WayfairPaginationPlanner:
    """
    The planner is future-facing, but the current MVP intentionally keeps only page 1 enabled.
    Future multi-page support should be added here after a separate compliance and stability review.
    """

    def build_targets(self, category_url: str, max_pages: int) -> list[PageTarget]:
        if max_pages < 1:
            raise ValueError("max_pages must be >= 1")
        return [PageTarget(page_no=1, url=category_url)]
