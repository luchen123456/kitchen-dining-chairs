from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Sequence
from urllib.request import Request, urlopen

DEFAULT_NOTIFICATION_CONFIG_PATH = Path("txt/notification.txt")
SUCCESS_MARKER = "\u8fd0\u884c\u6210\u529f\u63d0\u793a"
FAILURE_MARKER = "\u8fd0\u884c\u5931\u8d25\u63d0\u793a"
REFERENCE_MARKER = "\u53c2\u8003\u4e0b\u9762\u4ee3\u7801"


@dataclass(slots=True)
class NotificationTarget:
    webhook_url: str
    secret: str | None = None


@dataclass(slots=True)
class NotificationConfig:
    success: NotificationTarget | None = None
    failure: NotificationTarget | None = None

    @property
    def enabled(self) -> bool:
        return self.success is not None or self.failure is not None


class FeishuJobNotifier:
    def __init__(
        self,
        config: NotificationConfig,
        job_name: str,
        timeout_seconds: int = 15,
    ) -> None:
        self.config = config
        self.job_name = job_name
        self.timeout_seconds = timeout_seconds

    def send_progress(
        self,
        *,
        processed_count: int,
        total_count: int,
        error_count: int,
        recent_sku: str | None = None,
    ) -> dict[str, object] | None:
        if self.config.success is None:
            return None

        progress_ratio = "0.0%"
        if total_count > 0:
            progress_ratio = f"{(processed_count / total_count) * 100:.1f}%"

        lines = [
            f"**\u6267\u884c\u65f6\u95f4\uff1a** {_current_time_text()}",
            f"**\u8fd0\u884c\u72b6\u6001\uff1a** \u8fd0\u884c\u4e2d",
            f"**\u5904\u7406\u8fdb\u5ea6\uff1a** {processed_count} / {total_count} ({progress_ratio})",
            f"**\u5931\u8d25\u6761\u6570\uff1a** {error_count}",
        ]
        if recent_sku:
            lines.append(f"**\u6700\u8fd1 SKU\uff1a** {recent_sku}")

        return self._send_card(
            self.config.success,
            title=f"{self.job_name}-\u8fd0\u884c\u8fdb\u5ea6",
            tag_text="\u8fd0\u884c\u4e2d",
            tag_color="blue",
            template="blue",
            body_lines=lines,
        )

    @staticmethod
    def _progress_ratio_text(processed_count: int, total_count: int) -> str:
        if total_count <= 0:
            return "0.0%"
        return f"{(processed_count / total_count) * 100:.1f}%"

    def send_success(
        self,
        *,
        processed_count: int,
        total_count: int,
        error_count: int,
        batch_error_count: int | None = None,
        cumulative_error_count: int | None = None,
        output_path: Path | None = None,
        completion_text: str = "\u5168\u90e8\u8fd0\u884c\u5b8c\u6210",
    ) -> dict[str, object] | None:
        if self.config.success is None:
            return None
        progress_ratio = self._progress_ratio_text(processed_count, total_count)

        lines = [
            f"**\u6267\u884c\u65f6\u95f4\uff1a** {_current_time_text()}",
            f"**\u8fd0\u884c\u6210\u529f\uff1a** {completion_text}",
            f"**\u5904\u7406\u6761\u6570\uff1a** {processed_count} / {total_count} ({progress_ratio})",
        ]
        if batch_error_count is not None or cumulative_error_count is not None:
            lines.append(f"**\u672c\u6279\u9519\u8bef\u6570\uff1a** {0 if batch_error_count is None else batch_error_count}")
            lines.append(
                f"**\u7d2f\u8ba1\u5386\u53f2\u9519\u8bef\u6570\uff1a** "
                f"{error_count if cumulative_error_count is None else cumulative_error_count}"
            )
        else:
            lines.append(f"**\u5931\u8d25\u6761\u6570\uff1a** {error_count}")
        if output_path is not None:
            lines.append(f"**\u7ed3\u679c\u6587\u4ef6\uff1a** {output_path}")

        return self._send_card(
            self.config.success,
            title=f"{self.job_name}-\u8fd0\u884c\u6210\u529f",
            tag_text="\u8fd0\u884c\u6210\u529f",
            tag_color="blue",
            template="blue",
            body_lines=lines,
        )

    def send_failure(
        self,
        *,
        exception_text: str,
        processed_count: int,
        total_count: int,
        sku: str | None = None,
    ) -> dict[str, object] | None:
        if self.config.failure is None:
            return None
        progress_ratio = self._progress_ratio_text(processed_count, total_count)

        lines = [
            f"**\u6267\u884c\u65f6\u95f4\uff1a** {_current_time_text()}",
            f"**\u5904\u7406\u8fdb\u5ea6\uff1a** {processed_count} / {total_count} ({progress_ratio})",
        ]
        if sku:
            lines.append(f"**\u5931\u8d25 SKU\uff1a** {sku}")
        lines.append(f"**\u9519\u8bef\u539f\u56e0\uff1a** {_truncate_text(exception_text, max_length=1500)}")

        return self._send_card(
            self.config.failure,
            title=f"{self.job_name}-\u9519\u8bef\u63d0\u793a",
            tag_text="\u8fd0\u884c\u5931\u8d25",
            tag_color="red",
            template="red",
            body_lines=lines,
        )

    def send_warning(
        self,
        *,
        exception_text: str,
        processed_count: int,
        total_count: int,
        sku: str | None = None,
    ) -> dict[str, object] | None:
        if self.config.failure is None:
            return None
        progress_ratio = self._progress_ratio_text(processed_count, total_count)

        lines = [
            f"**\u6267\u884c\u65f6\u95f4\uff1a** {_current_time_text()}",
            f"**\u5904\u7406\u8fdb\u5ea6\uff1a** {processed_count} / {total_count} ({progress_ratio})",
        ]
        if sku:
            lines.append(f"**\u76f8\u5173 SKU\uff1a** {sku}")
        lines.append(f"**\u63d0\u9192\u539f\u56e0\uff1a** {_truncate_text(exception_text, max_length=1500)}")

        return self._send_card(
            self.config.failure,
            title=f"{self.job_name}-\u8fd0\u884c\u63d0\u9192",
            tag_text="\u53ef\u7ee7\u7eed\u8fd0\u884c",
            tag_color="yellow",
            template="yellow",
            body_lines=lines,
        )

    def _send_card(
        self,
        target: NotificationTarget,
        *,
        title: str,
        tag_text: str,
        tag_color: str,
        template: str,
        body_lines: Sequence[str],
    ) -> dict[str, object]:
        normalized_title = _normalize_display_text(title)
        normalized_tag_text = _normalize_display_text(tag_text)
        normalized_body_lines = [_normalize_display_text(line) for line in body_lines]

        card = {
            "schema": "2.0",
            "config": {
                "update_multi": True,
                "style": {
                    "text_size": {
                        "normal_v2": {
                            "default": "normal",
                            "pc": "normal",
                            "mobile": "heading",
                        }
                    }
                },
            },
            "body": {
                "direction": "vertical",
                "horizontal_spacing": "8px",
                "vertical_spacing": "8px",
                "horizontal_align": "left",
                "vertical_align": "top",
                "elements": [_markdown_line_element(line) for line in normalized_body_lines],
            },
            "header": {
                "title": {
                    "tag": "plain_text",
                    "content": normalized_title,
                },
                "subtitle": {
                    "tag": "plain_text",
                    "content": "",
                },
                "text_tag_list": [
                    {
                        "tag": "text_tag",
                        "text": {
                            "tag": "plain_text",
                            "content": normalized_tag_text,
                        },
                        "color": tag_color,
                    }
                ],
                "template": template,
                "padding": "12px 8px 12px 8px",
            },
        }

        payload: dict[str, object] = {
            "msg_type": "interactive",
            "card": card,
        }

        if target.secret:
            timestamp = str(int(time.time()))
            payload["timestamp"] = timestamp
            payload["sign"] = _build_feishu_sign(timestamp, target.secret)

        request = Request(
            target.webhook_url,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json; charset=utf-8"},
            method="POST",
        )
        with urlopen(request, timeout=self.timeout_seconds) as response:
            body = response.read().decode("utf-8", errors="replace")

        decoded: dict[str, object] = json.loads(body) if body else {}
        if int(decoded.get("code", 0) or 0) != 0:
            raise ValueError(f"Feishu webhook rejected the request: {decoded}")
        return decoded


def load_notification_config(path: Path | str = DEFAULT_NOTIFICATION_CONFIG_PATH) -> NotificationConfig:
    resolved_path = Path(path)
    if not resolved_path.exists():
        return NotificationConfig()

    lines = resolved_path.read_text(encoding="utf-8").splitlines()
    return NotificationConfig(
        success=_parse_target(lines, SUCCESS_MARKER),
        failure=_parse_target(lines, FAILURE_MARKER),
    )


def _parse_target(lines: Sequence[str], marker: str) -> NotificationTarget | None:
    start_index: int | None = None
    for index, line in enumerate(lines):
        if marker in line:
            start_index = index
            break
    if start_index is None:
        return None

    webhook_url = ""
    secret = ""
    for line in lines[start_index + 1 :]:
        cleaned = line.strip()
        if not cleaned:
            continue
        if cleaned.startswith(SUCCESS_MARKER) or cleaned.startswith(FAILURE_MARKER):
            break
        if cleaned.startswith(REFERENCE_MARKER):
            break
        if not webhook_url and cleaned.startswith("http"):
            webhook_url = cleaned
            continue
        if webhook_url and not secret:
            secret = cleaned
            continue

    if not webhook_url:
        return None
    return NotificationTarget(webhook_url=webhook_url, secret=secret or None)


def _build_feishu_sign(timestamp: str, secret: str) -> str:
    string_to_sign = f"{timestamp}\n{secret}"
    hmac_code = hmac.new(string_to_sign.encode("utf-8"), digestmod=hashlib.sha256).digest()
    return base64.b64encode(hmac_code).decode("utf-8")


def _markdown_line_element(content: str) -> dict[str, object]:
    return {
        "tag": "column_set",
        "horizontal_align": "left",
        "columns": [
            {
                "tag": "column",
                "width": "weighted",
                "elements": [
                    {
                        "tag": "markdown",
                        "content": content,
                        "text_align": "left",
                        "text_size": "normal_v2",
                    }
                ],
                "vertical_spacing": "8px",
                "horizontal_align": "left",
                "vertical_align": "top",
                "weight": 1,
            }
        ],
    }


def _current_time_text() -> str:
    return datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S %z")


def _truncate_text(value: str, max_length: int) -> str:
    cleaned = str(value or "").strip()
    if len(cleaned) <= max_length:
        return cleaned
    return f"{cleaned[: max_length - 3]}..."


def _normalize_display_text(value: object) -> str:
    text = str(value or "")
    return _repair_utf8_mojibake(text)


def _repair_utf8_mojibake(text: str) -> str:
    if not text or _contains_cjk(text) or not _looks_like_utf8_mojibake(text):
        return text

    for source_encoding in ("latin1", "cp1252"):
        try:
            repaired = text.encode(source_encoding).decode("utf-8")
        except UnicodeError:
            continue
        if _contains_cjk(repaired) or repaired.count("\ufffd") < text.count("\ufffd"):
            return repaired
    return text


def _looks_like_utf8_mojibake(text: str) -> bool:
    suspicious_markers = ("Ã", "Â", "â", "æ", "ä", "ç", "é", "è", "ï", "¿", "½", "€", "™")
    return any(marker in text for marker in suspicious_markers)


def _contains_cjk(text: str) -> bool:
    return any("\u4e00" <= ch <= "\u9fff" for ch in text)
