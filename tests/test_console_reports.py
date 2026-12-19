"""Tests for Play Console bulk report paths and CSV pages."""

import io
import zipfile
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlsplit

import httplib2
import pytest
from fastmcp import FastMCP
from googleapiclient.discovery import build

from play_store_mcp import server
from play_store_mcp.client import SCOPES, PlayStoreClient, PlayStoreClientError
from play_store_mcp.console_reports import (
    STORAGE_READ_ONLY_SCOPE,
    ReportSpec,
    read_report_page,
    report_object,
    validate_bucket,
)

PACKAGE = "com.example.app"
BUCKET = "pubsite_prod_rev_1234567"
REPORT = {"report_type": "installs", "month": "2026-11", "package_name": PACKAGE}
SPEC = ReportSpec("installs", "2026-11", PACKAGE)
CSV = b"Country,Installs\nCA,12\nDE,7\n"
METADATA = (httplib2.Response({"status": "200"}), b'{"size":"29","generation":"123"}')
MEDIA = (httplib2.Response({"status": "200"}), CSV)


@pytest.fixture
def storage_http(monkeypatch):
    http = MagicMock(spec=httplib2.Http)
    http.request.side_effect = [METADATA, MEDIA]
    storage = build("storage", "v1", http=http, cache_discovery=False)
    monkeypatch.setattr(PlayStoreClient, "_get_storage_service", lambda _self: storage)
    monkeypatch.setenv("PLAY_STORE_MCP_REPORT_BUCKET", BUCKET)
    return http


@pytest.mark.parametrize(
    ("report_type", "package_name", "breakdown", "expected"),
    [
        ("installs", PACKAGE, None, "stats/installs/installs_com.example.app_202611_country.csv"),
        (
            "store_performance",
            PACKAGE,
            "traffic_source",
            "stats/store_performance/store_performance_com.example.app_202611_traffic_source.csv",
        ),
        ("estimated_sales", None, None, "sales/salesreport_202611.zip"),
        ("earnings", None, None, "earnings/earnings_202611.zip"),
    ],
)
def test_report_object(report_type, package_name, breakdown, expected):
    assert report_object(report_type, "2026-11", package_name, breakdown) == expected


@pytest.mark.parametrize("month", ["202611", "2026-1", "2026-13", "2026-00", "0000-12"])
def test_invalid_month(month):
    with pytest.raises(ValueError, match="month"):
        report_object("installs", month, PACKAGE, "country")


def test_report_selectors_are_type_specific():
    with pytest.raises(ValueError, match="breakdown for store_performance"):
        report_object("store_performance", "2026-11", PACKAGE, "os_version")
    with pytest.raises(ValueError, match="package_name is required"):
        report_object("installs", "2026-11", None, None)
    with pytest.raises(ValueError, match="Financial exports cover the account"):
        report_object("earnings", "2026-11", PACKAGE, None)


def test_bucket_must_be_a_play_console_bucket_name():
    assert validate_bucket("pubsite_prod_rev_1234567") == "pubsite_prod_rev_1234567"
    assert validate_bucket("pubsite_prod_0123456") == "pubsite_prod_0123456"
    with pytest.raises(ValueError, match="PLAY_STORE_MCP_REPORT_BUCKET"):
        validate_bucket("pubsite_prod_rev_123/acquisition")


def test_utf16_report_paginates_without_changing_csv_values():
    name = "stats/installs/installs_com.example.app_202611_country.csv"
    content = 'Date,Country,Rate\r\n2026-11-01,"São Tomé, CI",0.1250\r\n2026-11-02,CA,0.250\r\n'
    first = read_report_page(content.encode("utf-16"), name, "7", 0, 1, None)
    assert first == {
        "object_name": name,
        "csv_file": name.rsplit("/", 1)[-1],
        "csv_files": [name.rsplit("/", 1)[-1]],
        "columns": ["Date", "Country", "Rate"],
        "rows": [["2026-11-01", "São Tomé, CI", "0.1250"]],
        "next_page_token": "7:1",
    }
    last = read_report_page(content.encode("utf-16"), name, "7", 1, 1, None)
    assert last["rows"] == [["2026-11-02", "CA", "0.250"]]
    assert last["next_page_token"] is None


def test_financial_zip_can_select_csv_member():
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as archive:
        archive.writestr("earnings.csv", "Currency,Amount\r\nEUR,12.40\r\n".encode("utf-8-sig"))
        archive.writestr("adjustments.csv", "Currency,Amount\r\nEUR,-1.40\r\n")
        archive.writestr("README.txt", "ignored")
    result = read_report_page(
        output.getvalue(), "earnings/earnings_202611.zip", "1", 0, 10, "adjustments.csv"
    )
    assert result["rows"] == [["EUR", "-1.40"]]
    assert result["csv_files"] == ["earnings.csv", "adjustments.csv"]
    assert result["csv_file"] == "adjustments.csv"


def test_malformed_zip_has_clear_error():
    with pytest.raises(ValueError, match="invalid Play Console report archive"):
        read_report_page(b"invalid", "sales/salesreport_202611.zip", "1", 0, 10, None)


def test_storage_scope_is_separate_and_lazy():
    credentials_data = {"type": "service_account"}
    with (
        patch(
            "play_store_mcp.client.service_account.Credentials.from_service_account_info"
        ) as creds,
        patch("play_store_mcp.client.build") as build_api,
    ):
        client = PlayStoreClient(credentials_json=credentials_data)
        client._get_service()
        creds.return_value.with_scopes.assert_not_called()
        client._get_storage_service()
        client._get_storage_service()

    creds.assert_called_with(credentials_data, scopes=SCOPES)
    creds.return_value.with_scopes.assert_called_once_with([STORAGE_READ_ONLY_SCOPE])
    assert [call.args for call in build_api.call_args_list] == [
        ("androidpublisher", "v3"),
        ("storage", "v1"),
    ]


def test_report_uses_documented_object_and_checked_generation(storage_http):
    result = PlayStoreClient().get_play_console_report(SPEC)
    assert result["rows"] == [["CA", "12"], ["DE", "7"]]
    assert result["next_page_token"] is None
    meta, media = [urlsplit(call.args[0]) for call in storage_http.request.call_args_list]
    assert meta.path == media.path
    assert f"/b/{BUCKET}/o/stats%2Finstalls%2Finstalls_{PACKAGE}_202611_country.csv" in meta.path
    assert parse_qs(meta.query)["fields"] == ["generation,size"]
    assert parse_qs(media.query)["generation"] == ["123"]
    assert parse_qs(media.query)["alt"] == ["media"]


def test_overlarge_report_is_rejected_before_download(storage_http):
    storage_http.request.side_effect = [
        (httplib2.Response({"status": "200"}), b'{"size":"40000000","generation":"123"}')
    ]
    with pytest.raises(PlayStoreClientError, match="32 MiB"):
        PlayStoreClient().get_play_console_report(SPEC)
    storage_http.request.assert_called_once()


def test_storage_permission_error_explains_required_play_console_grant(storage_http):
    storage_http.request.side_effect = [
        (httplib2.Response({"status": "403"}), b'{"error":{"message":"Permission denied"}}')
    ]
    with pytest.raises(PlayStoreClientError, match=r"HTTP 403.*account-level.*bulk reports"):
        PlayStoreClient().get_play_console_report(SPEC)


def test_next_page_reuses_the_downloaded_export(storage_http):
    client = PlayStoreClient()
    first = client.get_play_console_report(SPEC, limit=1)
    assert first["rows"] == [["CA", "12"]]
    assert first["next_page_token"] == "123:1"
    second = client.get_play_console_report(SPEC, limit=1, page_token=first["next_page_token"])
    assert second["rows"] == [["DE", "7"]]
    assert second["next_page_token"] is None
    assert storage_http.request.call_count == 2


def test_page_token_pins_generation_when_export_is_not_cached(storage_http):
    PlayStoreClient().get_play_console_report(SPEC, limit=1, page_token="123:1")
    meta, media = [urlsplit(call.args[0]) for call in storage_http.request.call_args_list]
    assert parse_qs(meta.query)["generation"] == ["123"]
    assert parse_qs(media.query)["generation"] == ["123"]


def test_refreshed_export_is_downloaded_again(storage_http):
    refreshed = (httplib2.Response({"status": "200"}), b'{"size":"29","generation":"124"}')
    storage_http.request.side_effect = [METADATA, MEDIA, refreshed, MEDIA]
    client = PlayStoreClient()
    client.get_play_console_report(SPEC)
    client.get_play_console_report(SPEC)
    assert storage_http.request.call_count == 4


@pytest.mark.parametrize("token", ["1", "1:-2", "abc:1", "1:2:3"])
def test_invalid_page_token_fails_before_http(storage_http, token):
    with pytest.raises(PlayStoreClientError, match="next_page_token"):
        PlayStoreClient().get_play_console_report(SPEC, page_token=token)
    storage_http.request.assert_not_called()


async def test_report_tool_runs_in_read_only_code_mode(monkeypatch, storage_http):
    monkeypatch.setenv("CODE_MODE", "1")
    monkeypatch.setattr(server, "READ_ONLY", True)
    monkeypatch.setitem(server._shared_state, "client", PlayStoreClient())
    probe = FastMCP("bulk reports probe", transforms=server._build_transforms())
    probe.tool(server.get_play_console_report)

    schema = await probe.call_tool(
        "get_schema", {"tools": ["get_play_console_report"], "detail": "full"}
    )
    assert "get_play_console_report" in str(schema.content)
    result = await probe.call_tool(
        "execute", {"code": f"return await call_tool('get_play_console_report', {REPORT!r})"}
    )
    assert "202611_country.csv" in str(result.content)
    assert storage_http.request.call_count == 2
