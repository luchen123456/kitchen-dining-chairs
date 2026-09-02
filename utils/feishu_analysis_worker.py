from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any


DEFAULT_INPUT_CSV = Path("output/kitchen_dining_chairs_result.csv")
DEFAULT_INPUT_XLSX = Path("output/kitchen_dining_chairs_result.xlsx")
DEFAULT_ANALYSIS_XLSX = Path("output/analysis/kitchen_dining_chairs_market_analysis.xlsx")
DEFAULT_REPORT_MD = Path("output/analysis/kitchen_dining_chairs_market_report.md")
DEFAULT_REPORT_INPUT_JSON = Path("output/analysis/kitchen_dining_chairs_market_report_input.json")
DEFAULT_REPORT_RAW_JSON = Path("output/analysis/kitchen_dining_chairs_market_report_response.json")
DEFAULT_FOLDER_CACHE = Path("output/analysis/feishu_kitchen_dining_chairs_folder_token.json")

DEFAULT_STATUS_FIELD = "分析状态"
DEFAULT_PROGRESS_FIELD = "分析进程"
DEFAULT_ALL_PRODUCTS_FIELD = "全部产品数据"
DEFAULT_MARKET_ANALYSIS_FIELD = "市场分析表"
DEFAULT_AI_REPORT_FIELD = "AI解读报告"
DEFAULT_ERROR_FIELD = "错误信息"
DEFAULT_TASK_NAME_FIELD = "任务名称"
DEFAULT_UPDATED_AT_FIELD = "更新时间"

DEFAULT_READY_STATUS = "待执行"
DEFAULT_RUNNING_STATUS = "分析中"
DEFAULT_DONE_STATUS = "已完成"
DEFAULT_FAILED_STATUS = "失败"

DEFAULT_POLL_INTERVAL_SECONDS = 30
DEFAULT_PAGE_SIZE = 100
DEFAULT_SUBFOLDER_NAME = "kitchen-dining-chairs"
DEFAULT_BASE_URL = "https://open.feishu.cn"

JSON_HEADERS = {"Content-Type": "application/json; charset=utf-8"}
URL_KEYS = ("url", "alternate_url", "download_url", "preview_url", "web_url")
TOKEN_KEYS = ("token", "file_token", "folder_token", "document_id")


class FeishuApiError(RuntimeError):
    def __init__(self, *, message: str, status_code: int | None = None, payload: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.payload = payload or {}


@dataclass
class RuntimeConfig:
    app_id: str
    app_secret: str
    app_token: str
    table_id: str
    folder_token: str
    subfolder_name: str
    folder_cache_path: Path
    input_csv: Path
    input_xlsx: Path
    analysis_xlsx: Path
    report_md: Path
    report_input_json: Path
    report_raw_json: Path
    status_field: str
    progress_field: str
    all_products_field: str
    market_analysis_field: str
    ai_report_field: str
    error_field: str
    task_name_field: str
    updated_at_field: str
    ready_status: str
    running_status: str
    done_status: str
    failed_status: str
    poll_interval_seconds: int
    once: bool
    limit: int
    record_id: str | None
    regenerate: bool
    dry_run: bool


class FeishuClient:
    def __init__(self, *, app_id: str, app_secret: str, base_url: str = DEFAULT_BASE_URL) -> None:
        self._app_id = app_id
        self._app_secret = app_secret
        self._base_url = base_url.rstrip("/")
        self._tenant_access_token: str | None = None

    def get_tenant_access_token(self) -> str:
        if self._tenant_access_token:
            return self._tenant_access_token

        payload = {"app_id": self._app_id, "app_secret": self._app_secret}
        response = self._request_json(
            method="POST",
            url=f"{self._base_url}/open-apis/auth/v3/tenant_access_token/internal",
            payload=payload,
            include_auth=False,
        )
        token = str(response.get("tenant_access_token") or "").strip()
        if not token:
            raise FeishuApiError(message="Feishu auth response did not include tenant_access_token", payload=response)
        self._tenant_access_token = token
        return token

    def list_bitable_fields(self, *, app_token: str, table_id: str) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        page_token = ""
        while True:
            response = self._request_json(
                method="GET",
                url=f"{self._base_url}/open-apis/bitable/v1/apps/{app_token}/tables/{table_id}/fields",
                query={
                    "page_size": str(DEFAULT_PAGE_SIZE),
                    **({"page_token": page_token} if page_token else {}),
                },
            )
            data = response.get("data") or {}
            items.extend(list(data.get("items") or []))
            if not data.get("has_more"):
                return items
            page_token = str(data.get("page_token") or "").strip()
            if not page_token:
                return items

    def list_bitable_records(self, *, app_token: str, table_id: str, page_size: int = DEFAULT_PAGE_SIZE) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        page_token = ""
        while True:
            response = self._request_json(
                method="GET",
                url=f"{self._base_url}/open-apis/bitable/v1/apps/{app_token}/tables/{table_id}/records",
                query={
                    "page_size": str(page_size),
                    **({"page_token": page_token} if page_token else {}),
                },
            )
            data = response.get("data") or {}
            items.extend(list(data.get("items") or []))
            if not data.get("has_more"):
                return items
            page_token = str(data.get("page_token") or "").strip()
            if not page_token:
                return items

    def update_bitable_record(
        self,
        *,
        app_token: str,
        table_id: str,
        record_id: str,
        fields: dict[str, Any],
    ) -> dict[str, Any]:
        return self._request_json(
            method="PUT",
            url=f"{self._base_url}/open-apis/bitable/v1/apps/{app_token}/tables/{table_id}/records/{record_id}",
            payload={"fields": fields},
        )

    def ensure_folder(self, *, parent_folder_token: str, folder_name: str) -> dict[str, Any]:
        existing = self._find_child_folder(parent_folder_token=parent_folder_token, folder_name=folder_name)
        if existing:
            return existing

        errors: list[str] = []
        candidates: list[tuple[str, dict[str, Any]]] = [
            (
                f"{self._base_url}/open-apis/drive/v1/files/create_folder",
                {"name": folder_name, "folder_token": parent_folder_token},
            ),
            (
                f"{self._base_url}/open-apis/drive/explorer/v2/folder/{parent_folder_token}",
                {"title": folder_name},
            ),
        ]
        for url, payload in candidates:
            try:
                response = self._request_json(method="POST", url=url, payload=payload)
                data = response.get("data") or {}
                token = _find_first_string(data, TOKEN_KEYS)
                name = _find_first_string(data, ("name", "title")) or folder_name
                if token:
                    return {"token": token, "name": name, "raw": response}
            except FeishuApiError as exc:
                errors.append(str(exc))

        existing = self._find_child_folder(parent_folder_token=parent_folder_token, folder_name=folder_name)
        if existing:
            return existing

        raise FeishuApiError(message="Unable to create or locate target Feishu folder: " + " | ".join(errors))

    def upload_file(self, *, folder_token: str, file_path: Path) -> dict[str, Any]:
        file_path = file_path.expanduser().resolve()
        if not file_path.is_file():
            raise FileNotFoundError(f"Local file not found: {file_path}")

        errors: list[str] = []
        for endpoint in (
            f"{self._base_url}/open-apis/drive/v1/medias/upload_all",
            f"{self._base_url}/open-apis/drive/v1/files/upload_all",
        ):
            try:
                response = self._upload_file_with_curl(url=endpoint, folder_token=folder_token, file_path=file_path)
                data = response.get("data") or {}
                return {
                    "token": _find_first_string(data, TOKEN_KEYS),
                    "url": _find_first_string(data, URL_KEYS),
                    "raw": response,
                }
            except FeishuApiError as exc:
                errors.append(str(exc))
        raise FeishuApiError(message="Unable to upload file to Feishu drive: " + " | ".join(errors))

    def find_file_in_folder(
        self,
        *,
        folder_token: str,
        file_token: str = "",
        file_name: str = "",
    ) -> dict[str, Any]:
        normalized_name = file_name.strip().lower()
        normalized_token = file_token.strip()
        for item in self.list_folder_items(folder_token=folder_token):
            token = str(item.get("token") or item.get("file_token") or "").strip()
            name = str(item.get("name") or item.get("title") or "").strip()
            item_type = str(item.get("type") or item.get("file_type") or "").strip().lower()
            if item_type and "file" not in item_type:
                continue
            if normalized_token and token == normalized_token:
                return {"token": token, "url": _find_first_string(item, URL_KEYS), "raw": item}
            if normalized_name and name.lower() == normalized_name:
                return {"token": token, "url": _find_first_string(item, URL_KEYS), "raw": item}
        raise FeishuApiError(
            message="Unable to locate uploaded file in Feishu folder"
            + (f" by token {file_token}" if file_token else "")
            + (f" or name {file_name}" if file_name else "")
        )

    def _find_child_folder(self, *, parent_folder_token: str, folder_name: str) -> dict[str, Any] | None:
        normalized_target = folder_name.strip().lower()
        for item in self.list_folder_items(folder_token=parent_folder_token):
            name = str(item.get("name") or item.get("title") or "").strip()
            token = str(item.get("token") or item.get("folder_token") or "").strip()
            item_type = str(item.get("type") or item.get("file_type") or "").strip().lower()
            if name.lower() != normalized_target:
                continue
            if item_type and "folder" not in item_type:
                continue
            if token:
                return {"token": token, "name": name, "raw": item}
        return None

    def list_folder_items(self, *, folder_token: str) -> list[dict[str, Any]]:
        errors: list[str] = []
        candidates = [
            (
                f"{self._base_url}/open-apis/drive/v1/files",
                {"folder_token": folder_token, "page_size": str(DEFAULT_PAGE_SIZE)},
            ),
            (
                f"{self._base_url}/open-apis/drive/v1/folders/{folder_token}/children",
                {"page_size": str(DEFAULT_PAGE_SIZE)},
            ),
            (
                f"{self._base_url}/open-apis/drive/explorer/v2/folder/{folder_token}/children",
                {"page_size": str(DEFAULT_PAGE_SIZE)},
            ),
        ]
        for url, query in candidates:
            try:
                response = self._request_json(method="GET", url=url, query=query)
                data = response.get("data") or {}
                if isinstance(data.get("items"), list):
                    return list(data["items"])
                if isinstance(data.get("files"), list):
                    return list(data["files"])
                if isinstance(data.get("children"), list):
                    return list(data["children"])
            except FeishuApiError as exc:
                errors.append(str(exc))
        if errors:
            raise FeishuApiError(message="Unable to list Feishu folder items: " + " | ".join(errors))
        return []

    def _upload_file_with_curl(self, *, url: str, folder_token: str, file_path: Path) -> dict[str, Any]:
        curl_binary = shutil.which("curl.exe") or shutil.which("curl")
        if not curl_binary:
            raise FeishuApiError(message="curl is required for Feishu multipart upload but was not found")

        completed = subprocess.run(
            [
                curl_binary,
                "--silent",
                "--show-error",
                "--location",
                url,
                "--header",
                f"Authorization: Bearer {self.get_tenant_access_token()}",
                "--form",
                f"file_name={file_path.name}",
                "--form",
                "parent_type=explorer",
                "--form",
                f"parent_node={folder_token}",
                "--form",
                f"size={file_path.stat().st_size}",
                "--form",
                f"file=@{str(file_path)}",
            ],
            capture_output=True,
            check=False,
        )
        if completed.returncode != 0:
            stderr = completed.stderr.decode("utf-8", errors="ignore").strip()
            raise FeishuApiError(message=stderr or "curl upload failed")
        payload = _decode_json_payload(completed.stdout)
        _raise_for_feishu_payload(payload, status_code=200)
        return payload

    def _request_json(
        self,
        *,
        method: str,
        url: str,
        payload: dict[str, Any] | None = None,
        query: dict[str, str] | None = None,
        include_auth: bool = True,
    ) -> dict[str, Any]:
        if query:
            query_string = urllib.parse.urlencode(query)
            separator = "&" if "?" in url else "?"
            url = f"{url}{separator}{query_string}"

        headers = dict(JSON_HEADERS)
        if include_auth:
            headers["Authorization"] = f"Bearer {self.get_tenant_access_token()}"

        data = None
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")

        request = urllib.request.Request(url=url, data=data, headers=headers, method=method.upper())
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                response_payload = _decode_json_payload(response.read())
        except urllib.error.HTTPError as exc:
            body = exc.read()
            payload = _decode_json_payload(body, allow_plain_text=True)
            _raise_for_feishu_payload(payload, status_code=exc.code)
            raise FeishuApiError(message=f"HTTP {exc.code} calling {url}", status_code=exc.code, payload=payload) from exc
        except urllib.error.URLError as exc:
            raise FeishuApiError(message=f"Network error calling {url}: {exc.reason}") from exc

        _raise_for_feishu_payload(response_payload, status_code=200)
        return response_payload


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Poll Feishu Bitable tasks and write analysis links back to the table.")
    parser.add_argument("--app-id", default=os.getenv("FEISHU_APP_ID", ""), help="Feishu app id")
    parser.add_argument("--app-secret", default=os.getenv("FEISHU_APP_SECRET", ""), help="Feishu app secret")
    parser.add_argument("--app-token", default=os.getenv("FEISHU_BITABLE_APP_TOKEN", ""), help="Bitable app token")
    parser.add_argument("--table-id", default=os.getenv("FEISHU_BITABLE_TABLE_ID", ""), help="Bitable table id")
    parser.add_argument("--folder-token", default=os.getenv("FEISHU_REPORT_FOLDER_TOKEN", ""), help="Feishu drive folder token")
    parser.add_argument("--subfolder-name", default=DEFAULT_SUBFOLDER_NAME, help="Subfolder name under the target folder")
    parser.add_argument("--folder-cache", default=str(DEFAULT_FOLDER_CACHE), help="Local cache file for the created subfolder token")
    parser.add_argument("--input-csv", default=str(DEFAULT_INPUT_CSV), help="Source result CSV path")
    parser.add_argument("--input-xlsx", default=str(DEFAULT_INPUT_XLSX), help="Source result XLSX path")
    parser.add_argument("--analysis-xlsx", default=str(DEFAULT_ANALYSIS_XLSX), help="Generated analysis workbook path")
    parser.add_argument("--report-md", default=str(DEFAULT_REPORT_MD), help="Generated markdown report path")
    parser.add_argument("--report-input-json", default=str(DEFAULT_REPORT_INPUT_JSON), help="Generated report input json path")
    parser.add_argument("--report-raw-json", default=str(DEFAULT_REPORT_RAW_JSON), help="Generated raw model response json path")
    parser.add_argument("--poll-interval-seconds", type=int, default=DEFAULT_POLL_INTERVAL_SECONDS, help="Seconds between polling rounds")
    parser.add_argument("--limit", type=int, default=1, help="How many ready records to process per round")
    parser.add_argument("--record-id", default="", help="Optional specific record id to process")
    parser.add_argument("--loop", action="store_true", help="Keep polling instead of exiting after one round")
    parser.add_argument("--skip-generate", action="store_true", help="Reuse existing local analysis files without regenerating")
    parser.add_argument("--dry-run", action="store_true", help="Do not write back to Feishu")
    return parser.parse_args()


def build_config(args: argparse.Namespace) -> RuntimeConfig:
    app_id = str(args.app_id or "").strip()
    app_secret = str(args.app_secret or "").strip()
    app_token = str(args.app_token or "").strip()
    table_id = str(args.table_id or "").strip()
    folder_cache_path = Path(args.folder_cache).expanduser().resolve()
    folder_token = str(args.folder_token or "").strip() or _load_folder_token_from_cache(folder_cache_path)

    missing = [
        label
        for label, value in (
            ("FEISHU_APP_ID/--app-id", app_id),
            ("FEISHU_APP_SECRET/--app-secret", app_secret),
            ("FEISHU_BITABLE_APP_TOKEN/--app-token", app_token),
            ("FEISHU_BITABLE_TABLE_ID/--table-id", table_id),
            ("FEISHU_REPORT_FOLDER_TOKEN/--folder-token", folder_token),
        )
        if not value
    ]
    if missing:
        raise SystemExit("Missing required Feishu settings: " + ", ".join(missing))

    return RuntimeConfig(
        app_id=app_id,
        app_secret=app_secret,
        app_token=app_token,
        table_id=table_id,
        folder_token=folder_token,
        subfolder_name=str(args.subfolder_name or DEFAULT_SUBFOLDER_NAME).strip() or DEFAULT_SUBFOLDER_NAME,
        folder_cache_path=folder_cache_path,
        input_csv=Path(args.input_csv).expanduser().resolve(),
        input_xlsx=Path(args.input_xlsx).expanduser().resolve(),
        analysis_xlsx=Path(args.analysis_xlsx).expanduser().resolve(),
        report_md=Path(args.report_md).expanduser().resolve(),
        report_input_json=Path(args.report_input_json).expanduser().resolve(),
        report_raw_json=Path(args.report_raw_json).expanduser().resolve(),
        status_field=DEFAULT_STATUS_FIELD,
        progress_field=DEFAULT_PROGRESS_FIELD,
        all_products_field=DEFAULT_ALL_PRODUCTS_FIELD,
        market_analysis_field=DEFAULT_MARKET_ANALYSIS_FIELD,
        ai_report_field=DEFAULT_AI_REPORT_FIELD,
        error_field=DEFAULT_ERROR_FIELD,
        task_name_field=DEFAULT_TASK_NAME_FIELD,
        updated_at_field=DEFAULT_UPDATED_AT_FIELD,
        ready_status=DEFAULT_READY_STATUS,
        running_status=DEFAULT_RUNNING_STATUS,
        done_status=DEFAULT_DONE_STATUS,
        failed_status=DEFAULT_FAILED_STATUS,
        poll_interval_seconds=max(5, int(args.poll_interval_seconds)),
        once=not bool(args.loop),
        limit=max(1, int(args.limit)),
        record_id=str(args.record_id or "").strip() or None,
        regenerate=not bool(args.skip_generate),
        dry_run=bool(args.dry_run),
    )


class AnalysisWorker:
    def __init__(self, config: RuntimeConfig) -> None:
        self.config = config
        self.client = FeishuClient(app_id=config.app_id, app_secret=config.app_secret)
        self._error_field_available = False
        self._updated_at_field_available = False

    def run(self) -> int:
        while True:
            processed = self._run_once()
            if self.config.once:
                return 0
            if processed == 0:
                time.sleep(self.config.poll_interval_seconds)

    def _run_once(self) -> int:
        fields = self.client.list_bitable_fields(app_token=self.config.app_token, table_id=self.config.table_id)
        field_names = {str(item.get("field_name") or "").strip() for item in fields}
        self._error_field_available = self.config.error_field in field_names
        self._updated_at_field_available = self.config.updated_at_field in field_names
        self._assert_required_fields(field_names)

        records = self.client.list_bitable_records(app_token=self.config.app_token, table_id=self.config.table_id)
        ready_records = self._select_ready_records(records)
        if not ready_records:
            print("No matching Feishu records are ready.")
            return 0

        processed = 0
        for record in ready_records[: self.config.limit]:
            processed += 1
            self._process_record(record)
        return processed

    def _assert_required_fields(self, field_names: set[str]) -> None:
        required = {
            self.config.task_name_field,
            self.config.status_field,
            self.config.progress_field,
            self.config.all_products_field,
            self.config.market_analysis_field,
            self.config.ai_report_field,
        }
        missing = sorted(name for name in required if name not in field_names)
        if missing:
            raise FeishuApiError(message="Bitable is missing required fields: " + ", ".join(missing))

    def _select_ready_records(self, records: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if self.config.record_id:
            for record in records:
                if str(record.get("record_id") or "").strip() == self.config.record_id:
                    return [record]
            return []

        selected: list[dict[str, Any]] = []
        for record in records:
            record_fields = record.get("fields") or {}
            status = _stringify_cell(record_fields.get(self.config.status_field)).strip()
            if status == self.config.ready_status:
                selected.append(record)
        return selected

    def _process_record(self, record: dict[str, Any]) -> None:
        record_id = str(record.get("record_id") or "").strip()
        record_fields = record.get("fields") or {}
        task_name = _stringify_cell(record_fields.get(self.config.task_name_field)).strip() or record_id

        print(f"Processing record {record_id} ({task_name})")
        try:
            self._update_record(record_id, {self.config.status_field: self.config.running_status, self.config.progress_field: "开始处理"})
            self._update_record(record_id, {self.config.progress_field: "生成分析文件"})
            self._ensure_local_artifacts()

            self._update_record(record_id, {self.config.progress_field: "准备云空间目录"})
            remote_folder = self._ensure_remote_subfolder()

            self._update_record(record_id, {self.config.progress_field: "上传文件"})
            uploaded = self._upload_outputs(task_name=task_name, remote_folder_token=remote_folder["token"])

            link_fields = {
                self.config.all_products_field: uploaded["all_products"]["display_link"],
                self.config.market_analysis_field: uploaded["market_analysis"]["display_link"],
                self.config.ai_report_field: uploaded["ai_report"]["display_link"],
                self.config.progress_field: "回写完成",
                self.config.status_field: self.config.done_status,
            }
            if self._error_field_available:
                link_fields[self.config.error_field] = ""
            self._update_record(record_id, link_fields)
            print(f"Completed record {record_id}")
        except Exception as exc:  # noqa: BLE001
            error_text = str(exc)
            print(f"Failed record {record_id}: {error_text}", file=sys.stderr)
            self._update_record(
                record_id,
                {
                    self.config.status_field: self.config.failed_status,
                    self.config.progress_field: "执行失败",
                    **({self.config.error_field: error_text[:500]} if self._error_field_available else {}),
                },
            )

    def _update_record(self, record_id: str, fields: dict[str, Any]) -> None:
        payload_fields = dict(fields)
        if self._updated_at_field_available and self.config.updated_at_field not in payload_fields:
            payload_fields[self.config.updated_at_field] = _current_timestamp_millis()
        if self.config.dry_run:
            print(f"[dry-run] update {record_id}: {json.dumps(payload_fields, ensure_ascii=False)}")
            return
        self.client.update_bitable_record(
            app_token=self.config.app_token,
            table_id=self.config.table_id,
            record_id=record_id,
            fields=payload_fields,
        )

    def _ensure_local_artifacts(self) -> None:
        if self.config.regenerate:
            self._run_generation_step(
                progress_label="market_analysis",
                command=[
                    sys.executable,
                    "-m",
                    "utils.market_analysis",
                    "--input",
                    str(self.config.input_csv),
                    "--output",
                    str(self.config.analysis_xlsx),
                ],
            )
            self._run_generation_step(
                progress_label="market_report",
                command=[
                    sys.executable,
                    "-m",
                    "utils.generate_market_report",
                    "--input",
                    str(self.config.input_csv),
                    "--analysis-xlsx",
                    str(self.config.analysis_xlsx),
                    "--report-input",
                    str(self.config.report_input_json),
                    "--report-md",
                    str(self.config.report_md),
                    "--raw-response",
                    str(self.config.report_raw_json),
                ],
            )

        required_paths = [self.config.input_xlsx, self.config.analysis_xlsx, self.config.report_md]
        missing = [str(path) for path in required_paths if not path.is_file()]
        if missing:
            raise FileNotFoundError("Required local output files are missing: " + ", ".join(missing))

    def _run_generation_step(self, *, progress_label: str, command: list[str]) -> None:
        completed = subprocess.run(command, capture_output=True, text=True, check=False)
        if completed.returncode != 0:
            raise RuntimeError(
                f"{progress_label} generation failed: "
                f"{completed.stderr.strip() or completed.stdout.strip() or 'unknown error'}"
            )

    def _ensure_remote_subfolder(self) -> dict[str, Any]:
        cache_token = self._read_cached_folder_token()
        if cache_token:
            return {"token": cache_token, "name": self.config.subfolder_name}

        folder_info = self.client.ensure_folder(
            parent_folder_token=self.config.folder_token,
            folder_name=self.config.subfolder_name,
        )
        token = str(folder_info.get("token") or "").strip()
        if token:
            self._write_cached_folder_token(token)
        return folder_info

    def _read_cached_folder_token(self) -> str:
        if not self.config.folder_cache_path.is_file():
            return ""
        try:
            payload = json.loads(self.config.folder_cache_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return ""
        return str(payload.get("folder_token") or "").strip()

    def _write_cached_folder_token(self, folder_token: str) -> None:
        self.config.folder_cache_path.parent.mkdir(parents=True, exist_ok=True)
        self.config.folder_cache_path.write_text(
            json.dumps({"folder_token": folder_token, "subfolder_name": self.config.subfolder_name}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    def _upload_outputs(self, *, task_name: str, remote_folder_token: str) -> dict[str, dict[str, str]]:
        prefix = _sanitize_filename(task_name)
        return {
            "all_products": self._upload_single_file(
                local_path=self.config.input_xlsx,
                remote_folder_token=remote_folder_token,
                remote_name=f"{prefix}_{self.config.input_xlsx.name}",
            ),
            "market_analysis": self._upload_single_file(
                local_path=self.config.analysis_xlsx,
                remote_folder_token=remote_folder_token,
                remote_name=f"{prefix}_{self.config.analysis_xlsx.name}",
            ),
            "ai_report": self._upload_single_file(
                local_path=self.config.report_md,
                remote_folder_token=remote_folder_token,
                remote_name=f"{prefix}_{self.config.report_md.name}",
            ),
        }

    def _upload_single_file(self, *, local_path: Path, remote_folder_token: str, remote_name: str) -> dict[str, str]:
        temp_path = self._maybe_rename_for_upload(local_path=local_path, remote_name=remote_name)
        try:
            uploaded = self.client.upload_file(folder_token=remote_folder_token, file_path=temp_path)
            file_token = str(uploaded.get("token") or "").strip()
            file_url = str(uploaded.get("url") or "").strip()
            if file_token and not file_url:
                listed = self.client.find_file_in_folder(
                    folder_token=remote_folder_token,
                    file_token=file_token,
                    file_name=remote_name,
                )
                file_url = str(listed.get("url") or "").strip()
            if not file_url:
                raise FeishuApiError(message=f"Feishu upload succeeded but no preview URL was returned for {remote_name}")
            return {"token": file_token, "url": file_url, "display_link": file_url}
        finally:
            if temp_path != local_path and temp_path.exists():
                temp_path.unlink()

    def _maybe_rename_for_upload(self, *, local_path: Path, remote_name: str) -> Path:
        if local_path.name == remote_name:
            return local_path
        temp_path = local_path.parent / remote_name
        shutil.copy2(local_path, temp_path)
        return temp_path
def main() -> int:
    config = build_config(parse_args())
    worker = AnalysisWorker(config)
    return worker.run()


def _decode_json_payload(raw_bytes: bytes, *, allow_plain_text: bool = False) -> dict[str, Any]:
    text = raw_bytes.decode("utf-8", errors="ignore").strip()
    if not text:
        return {}
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        if allow_plain_text:
            return {"raw_text": text}
        raise
    if not isinstance(payload, dict):
        return {"data": payload}
    return payload


def _raise_for_feishu_payload(payload: dict[str, Any], *, status_code: int) -> None:
    code = payload.get("code")
    if code in (0, "0", None):
        return
    message = str(payload.get("msg") or payload.get("message") or payload.get("error") or "Feishu API returned an error").strip()
    raise FeishuApiError(message=message, status_code=status_code, payload=payload)


def _find_first_string(value: Any, keys: tuple[str, ...]) -> str:
    if isinstance(value, dict):
        for key in keys:
            if key in value and isinstance(value[key], str) and value[key].strip():
                return value[key].strip()
        for nested in value.values():
            found = _find_first_string(nested, keys)
            if found:
                return found
    elif isinstance(value, list):
        for item in value:
            found = _find_first_string(item, keys)
            if found:
                return found
    return ""


def _stringify_cell(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return " ".join(part for part in (_stringify_cell(item) for item in value) if part)
    if isinstance(value, dict):
        for key in ("text", "name", "title", "value"):
            if key in value:
                inner = _stringify_cell(value[key])
                if inner:
                    return inner
        return json.dumps(value, ensure_ascii=False)
    return str(value)


def _sanitize_filename(value: str) -> str:
    text = re.sub(r"[\\/:*?\"<>|]+", "_", str(value or "").strip())
    text = re.sub(r"\s+", "_", text)
    text = text.strip("._")
    return text[:120] or "kitchen_dining_chairs_task"


def _load_folder_token_from_cache(cache_path: Path) -> str:
    try:
        payload = json.loads(cache_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return ""
    return str(payload.get("folder_token") or "").strip()


def _current_timestamp_millis() -> int:
    return int(time.time() * 1000)


if __name__ == "__main__":
    raise SystemExit(main())
