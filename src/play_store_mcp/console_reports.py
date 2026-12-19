"""Paths and CSV decoding for Google Play Console bulk report exports."""

import codecs
import csv
import io
import json
import re
import zipfile
from datetime import date
from itertools import islice
from typing import Literal, NamedTuple, TypedDict

ReportType = Literal["installs", "store_performance", "estimated_sales", "earnings"]
ReportBreakdown = Literal[
    "country",
    "app_version",
    "carrier",
    "device",
    "language",
    "os_version",
    "overview",
    "traffic_source",
]

STORAGE_READ_ONLY_SCOPE = "https://www.googleapis.com/auth/devstorage.read_only"
MAX_DOWNLOAD_BYTES = 32 * 1024 * 1024
_MAX_CSV_BYTES = 64 * 1024 * 1024
_MAX_PAGE_BYTES = 200_000
MAX_PAGE_ROWS = 200

_BULK_BUCKET = re.compile(r"pubsite_prod_(?:rev_)?[0-9]+")
_INSTALL_BREAKDOWNS = {
    "country",
    "app_version",
    "carrier",
    "device",
    "language",
    "os_version",
    "overview",
}
_PERFORMANCE_BREAKDOWNS = {"country", "traffic_source"}
_FINANCIAL_PATHS = {
    "estimated_sales": "sales/salesreport_{month}.zip",
    "earnings": "earnings/earnings_{month}.zip",
}


class ReportSpec(NamedTuple):
    """Which monthly export to read."""

    report_type: ReportType
    month: str
    package_name: str | None = None
    breakdown: ReportBreakdown | None = None


class ReportPage(TypedDict):
    object_name: str
    csv_file: str
    csv_files: list[str]
    columns: list[str]
    rows: list[list[str]]
    next_page_token: str | None


def parse_page_token(page_token: str | None) -> tuple[str | None, int]:
    """Split a token from a previous page into the export generation and row offset."""
    if page_token is None:
        return None, 0
    match = re.fullmatch(r"([0-9]+):([0-9]+)", page_token)
    if match is None:
        raise ValueError("page_token must be the next_page_token returned by a previous page.")
    return match[1], int(match[2])


def validate_bucket(bucket: str | None) -> str:
    if not bucket or not _BULK_BUCKET.fullmatch(bucket):
        raise ValueError(
            "Provide the Google Play reports bucket name (pubsite_prod_rev_… or pubsite_prod_…) "
            "as bucket or set PLAY_STORE_MCP_REPORT_BUCKET."
        )
    return bucket


def _month_key(month: str) -> str:
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}", month):
        raise ValueError("month must use YYYY-MM format.")
    try:
        date.fromisoformat(f"{month}-01")
    except ValueError as exc:
        raise ValueError("month must be a valid calendar month in YYYY-MM format.") from exc
    return month.replace("-", "")


def _stats_object(
    report_type: ReportType,
    month_key: str,
    package_name: str | None,
    breakdown: ReportBreakdown | None,
) -> str:
    if package_name is None:
        raise ValueError("package_name is required for app statistics reports.")
    dimension = breakdown or "country"
    allowed = _INSTALL_BREAKDOWNS if report_type == "installs" else _PERFORMANCE_BREAKDOWNS
    if dimension not in allowed:
        raise ValueError(
            f"breakdown for {report_type} must be one of {', '.join(sorted(allowed))}."
        )
    return f"stats/{report_type}/{report_type}_{package_name}_{month_key}_{dimension}.csv"


def report_object(
    report_type: ReportType,
    month: str,
    package_name: str | None,
    breakdown: ReportBreakdown | None,
) -> str:
    month_key = _month_key(month)
    if report_type not in _FINANCIAL_PATHS:
        return _stats_object(report_type, month_key, package_name, breakdown)
    if package_name is not None or breakdown is not None:
        raise ValueError("Financial exports cover the account. Omit package_name and breakdown.")
    return _FINANCIAL_PATHS[report_type].format(month=month_key)


def _csv_members(archive: zipfile.ZipFile) -> list[zipfile.ZipInfo]:
    files = [info for info in archive.infolist() if info.filename.lower().endswith(".csv")]
    if not files:
        raise ValueError("The Google Play report archive has no CSV files.")
    return files


def _select_csv_member(
    archive: zipfile.ZipFile, csv_file: str | None
) -> tuple[bytes, str, list[str]]:
    files = _csv_members(archive)
    members = {info.filename: info for info in files}
    selected = files[0] if csv_file is None else members.get(csv_file)
    if selected is None:
        raise ValueError(
            "csv_file is missing from the export archive. Read it without csv_file to list members."
        )
    if selected.file_size > _MAX_CSV_BYTES:
        raise ValueError("The expanded Play Console CSV exceeds the supported 64 MiB limit.")
    return archive.read(selected), selected.filename, list(members)


def _csv_content(
    data: bytes, object_name: str, csv_file: str | None
) -> tuple[bytes, str, list[str]]:
    if object_name.endswith(".zip"):
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            return _select_csv_member(archive, csv_file)
    filename = object_name.rsplit("/", 1)[-1]
    if csv_file is not None and csv_file != filename:
        raise ValueError(f"This export contains only {filename}.")
    return data, filename, [filename]


def read_report_page(
    data: bytes,
    object_name: str,
    generation: str,
    offset: int,
    limit: int,
    csv_file: str | None,
) -> ReportPage:
    """Preserve the original report headers and cells, including decimal precision."""
    try:
        content, filename, filenames = _csv_content(data, object_name, csv_file)
        encoding = (
            "utf-16"
            if content.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE))
            else "utf-8-sig"
        )
        reader = csv.reader(io.StringIO(content.decode(encoding), newline=""), strict=True)
        columns = next(reader, [])
        rows: list[list[str]] = []
        page_size = len(json.dumps(columns, ensure_ascii=False).encode())
        next_offset = None
        for row in islice(reader, offset, offset + limit + 1):
            row_size = len(json.dumps(row, ensure_ascii=False).encode())
            if len(rows) == limit or page_size + row_size > _MAX_PAGE_BYTES:
                if not rows:
                    raise ValueError("A CSV row exceeds the supported tool response size.")
                next_offset = offset + len(rows)
                break
            rows.append(row)
            page_size += row_size
    except (csv.Error, UnicodeDecodeError, zipfile.BadZipFile) as exc:
        raise ValueError("Google returned an invalid Play Console report archive or CSV.") from exc

    return {
        "object_name": object_name,
        "csv_file": filename,
        "csv_files": filenames,
        "columns": columns,
        "rows": rows,
        "next_page_token": None if next_offset is None else f"{generation}:{next_offset}",
    }
