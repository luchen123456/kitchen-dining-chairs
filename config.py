from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent
WAYFAIR_BASE_URL = "https://www.wayfair.com"
DEFAULT_CATEGORY_URL = "https://www.wayfair.com/furniture/sb0/accent-chairs-c416225.html"


@dataclass(slots=True)
class BrowserConfig:
    headless: bool = True
    slow_mo_ms: int = 0
    viewport_width: int = 1440
    viewport_height: int = 2200
    timeout_ms: int = 45_000
    navigation_timeout_ms: int = 60_000
    wait_for_cards_timeout_ms: int = 30_000
    wait_after_load_ms: int = 2_500
    scroll_steps: int = 5
    scroll_pause_ms: int = 800
    locale: str = "en-US"
    timezone_id: str = "America/New_York"
    user_agent: str = ""
    cdp_url: str = ""


@dataclass(slots=True)
class OutputConfig:
    runs_dir: str = "output"
    list_parse_dir: str = "list_parse"
    detail_parse_dir: str = "detail_parse"
    logs_dir: str = "logs"
    csv_dir: str = "csv"
    json_dir: str = "json"
    html_dir: str = "html"
    screenshots_dir: str = "screenshots"
    save_json: bool = False
    save_html: bool = False
    save_screenshot: bool = False


@dataclass(slots=True)
class QualityConfig:
    min_card_count: int = 8
    min_core_field_fill_rate: float = 0.45
    max_missing_product_name_ratio: float = 0.50
    max_missing_product_url_ratio: float = 0.20


@dataclass(slots=True)
class RiskConfig:
    stop_on_challenge: bool = True
    stop_on_empty_page: bool = True
    stop_on_low_quality: bool = True
    challenge_keywords: list[str] = field(
        default_factory=lambda: [
            "captcha",
            "px-captcha",
            "verify you are human",
            "are you a robot",
            "access denied",
            "security challenge",
            "temporarily blocked",
            "request unsuccessful",
            "challenge",
            "denied",
        ]
    )


@dataclass(slots=True)
class DetailTestConfig:
    sample_size: int = 3
    max_sample_size: int = 5
    wait_after_load_ms: int = 2_500
    pause_between_samples_ms: int = 5_000


@dataclass(slots=True)
class FirecrawlConfig:
    enabled: bool = False
    api_url: str = "https://api.firecrawl.dev/v2"
    api_key: str = ""
    timeout_ms: int = 90_000
    wait_for_ms: int = 5_000
    only_main_content: bool = False
    max_age_ms: int = 0
    store_in_cache: bool = False
    zero_data_retention: bool = False


@dataclass(slots=True)
class AppConfig:
    source_site: str = "wayfair"
    job_prefix: str = "wayfair"
    category_name: str = "Accent Chairs"
    category_url: str = DEFAULT_CATEGORY_URL
    max_pages: int = 1
    browser: BrowserConfig = field(default_factory=BrowserConfig)
    output: OutputConfig = field(default_factory=OutputConfig)
    quality: QualityConfig = field(default_factory=QualityConfig)
    risk: RiskConfig = field(default_factory=RiskConfig)
    detail_test: DetailTestConfig = field(default_factory=DetailTestConfig)
    firecrawl: FirecrawlConfig = field(default_factory=FirecrawlConfig)

    @property
    def project_root(self) -> Path:
        return PROJECT_ROOT


def build_job_id(prefix: str) -> str:
    return f"{prefix}_{datetime.now().strftime('%Y%m%d')}"


def load_config(config_path: str | None = None) -> AppConfig:
    config = AppConfig()
    if not config_path:
        return config

    raw = json.loads(Path(config_path).read_text(encoding="utf-8"))
    _apply_overrides(config, raw)
    return config


def _apply_overrides(config: AppConfig, raw: dict[str, Any]) -> None:
    for key, value in raw.items():
        if key in {"browser", "output", "quality", "risk", "detail_test", "firecrawl"}:
            target = getattr(config, key)
            if not isinstance(value, dict):
                raise TypeError(f"Expected object for '{key}', got {type(value).__name__}")
            for nested_key, nested_value in value.items():
                setattr(target, nested_key, nested_value)
            continue
        setattr(config, key, value)
