"""Android vitals query, authentication, and tool discovery tests."""

import json
from typing import get_args
from unittest.mock import MagicMock, patch

import httplib2
import pytest
from fastmcp import FastMCP
from googleapiclient.discovery import build

from play_store_mcp import server
from play_store_mcp.client import SCOPES, PlayStoreClient, PlayStoreClientError
from play_store_mcp.models import VitalsMetricSet, VitalsQuery, VitalsTimeline

PACKAGE = "com.example.myapp"
REPORTING_SCOPE = "https://www.googleapis.com/auth/playdeveloperreporting"
DAILY_TIMELINE = VitalsTimeline(start_time="2026-06-01", end_time="2026-06-03")
DAILY_QUERY = {
    "package_name": PACKAGE,
    "metric_set": "crash_rate",
    "timeline": {"start_time": "2026-06-01", "end_time": "2026-06-03"},
    "metrics": ["userPerceivedCrashRate"],
}


def daily_query(**fields: object) -> VitalsQuery:
    return VitalsQuery(timeline=DAILY_TIMELINE, metrics=["userPerceivedCrashRate"], **fields)


@pytest.fixture
def reporting_http(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    """Use the client's bundled Reporting discovery document with an offline transport."""
    http = MagicMock(spec=httplib2.Http)
    http.request.return_value = (httplib2.Response({"status": "200"}), b"{}")
    reporting = build("playdeveloperreporting", "v1beta1", http=http, cache_discovery=False)
    monkeypatch.setattr(PlayStoreClient, "_get_vitals_service", lambda _self: reporting)
    return http


@pytest.mark.parametrize("metric_set", get_args(VitalsMetricSet))
def test_vitals_freshness_exposes_all_bundled_metric_sets(
    metric_set: VitalsMetricSet, reporting_http: MagicMock
) -> None:
    metadata = {
        "freshnessInfo": {
            "freshnesses": [
                {
                    "aggregationPeriod": "DAILY",
                    "latestEndTime": {
                        "year": 2026,
                        "month": 6,
                        "day": 3,
                        "timeZone": {"id": "America/Los_Angeles"},
                    },
                }
            ]
        }
    }
    reporting_http.request.return_value = (
        httplib2.Response({"status": "200"}),
        json.dumps(metadata).encode(),
    )
    assert PlayStoreClient().get_vitals_freshness(PACKAGE, metric_set) == metadata
    args = reporting_http.request.call_args.args
    assert args[0].startswith(
        f"https://playdeveloperreporting.googleapis.com/v1beta1/apps/{PACKAGE}/"
    )
    assert "MetricSet" in args[0]
    assert args[1] == "GET"


def test_vitals_query_uses_bundled_api_and_continuation_token(reporting_http: MagicMock) -> None:
    row = {"metrics": [{"metric": "userPerceivedCrashRate", "decimalValue": {"value": "0.012"}}]}
    reporting_http.request.side_effect = [
        (
            httplib2.Response({"status": "200"}),
            json.dumps({"rows": [row], "nextPageToken": "next"}).encode(),
        ),
        (httplib2.Response({"status": "200"}), b"{}"),
    ]
    client = PlayStoreClient()
    options = {
        "page_size": 1,
        "dimensions": ["versionCode"],
        "filter_expression": "versionCode = 42",
    }
    first = client.query_vitals_metrics(PACKAGE, "crash_rate", daily_query(**options))
    second = client.query_vitals_metrics(
        PACKAGE, "crash_rate", daily_query(**options, page_token=first.next_page_token)
    )
    assert first.model_dump() == {"rows": [row], "next_page_token": "next"}
    assert second.model_dump() == {"rows": [], "next_page_token": None}

    first_call, second_call = reporting_http.request.call_args_list
    assert first_call.args[0] == (
        f"https://playdeveloperreporting.googleapis.com/v1beta1/apps/{PACKAGE}/crashRateMetricSet:query?"
        "alt=json"
    )
    assert first_call.args[1] == second_call.args[1] == "POST"
    body = {
        "timelineSpec": {
            "aggregationPeriod": "DAILY",
            "startTime": {"year": 2026, "month": 6, "day": 1},
            "endTime": {"year": 2026, "month": 6, "day": 3},
        },
        "metrics": ["userPerceivedCrashRate"],
        "dimensions": ["versionCode"],
        "filter": "versionCode = 42",
        "pageSize": 1,
    }
    assert json.loads(first_call.kwargs["body"]) == body
    assert json.loads(second_call.kwargs["body"]) == {**body, "pageToken": "next"}


def test_vitals_hourly_query_uses_aligned_utc(reporting_http: MagicMock) -> None:
    timeline = VitalsTimeline(
        start_time="2026-06-01T23:00Z", end_time="2026-06-02T00:00Z", aggregation_period="HOURLY"
    )
    PlayStoreClient().query_vitals_metrics(
        PACKAGE, "anr_rate", VitalsQuery(timeline=timeline, metrics=["anrRate"])
    )
    timeline = json.loads(reporting_http.request.call_args.kwargs["body"])["timelineSpec"]
    assert timeline == {
        "aggregationPeriod": "HOURLY",
        "startTime": {"year": 2026, "month": 6, "day": 1, "hours": 23, "timeZone": {"id": "UTC"}},
        "endTime": {"year": 2026, "month": 6, "day": 2, "hours": 0, "timeZone": {"id": "UTC"}},
    }


@pytest.mark.parametrize(
    ("start", "end", "period", "error"),
    [
        ("2026-2-01", "2026-02-02", "DAILY", "YYYY-MM-DD"),
        ("2026-02-30", "2026-03-05", "DAILY", "YYYY-MM-DD"),
        ("2026-06-01", "2026-06-01", "DAILY", "must be after"),
        ("2026-06-01T11:30Z", "2026-06-01T13:00Z", "HOURLY", "YYYY-MM-DDTHH:00Z"),
        ("2026-06-01T11:00+02:00", "2026-06-01T13:00Z", "HOURLY", "YYYY-MM-DDTHH:00Z"),
    ],
)
def test_invalid_vitals_boundaries_fail_before_http(
    start: str, end: str, period: str, error: str, reporting_http: MagicMock
) -> None:
    with pytest.raises(PlayStoreClientError, match=error):
        timeline = VitalsTimeline(start_time=start, end_time=end, aggregation_period=period)
        PlayStoreClient().query_vitals_metrics(
            PACKAGE, "crash_rate", VitalsQuery(timeline=timeline, metrics=["crashRate"])
        )
    reporting_http.request.assert_not_called()


def test_invalid_vitals_package_fails_before_http(reporting_http: MagicMock) -> None:
    with pytest.raises(PlayStoreClientError, match="Package name"):
        PlayStoreClient().get_vitals_freshness("com.example.app/../other", "crash_rate")
    reporting_http.request.assert_not_called()


def test_reporting_scope_is_isolated_and_lazy(_mock_credentials: MagicMock) -> None:
    with patch("play_store_mcp.client.build") as build_api:
        client = PlayStoreClient(credentials_json={"type": "service_account"})
        client._get_service()
        _mock_credentials.return_value.with_scopes.assert_not_called()
        client._get_vitals_service()
        client._get_vitals_service()

    _mock_credentials.assert_called_with({"type": "service_account"}, scopes=SCOPES)
    _mock_credentials.return_value.with_scopes.assert_called_once_with([REPORTING_SCOPE])
    publisher, reporting = build_api.call_args_list
    assert publisher.args == ("androidpublisher", "v3")
    assert publisher.kwargs["credentials"] is _mock_credentials.return_value
    assert reporting.args == ("playdeveloperreporting", "v1beta1")
    assert (
        reporting.kwargs["credentials"] is _mock_credentials.return_value.with_scopes.return_value
    )


def test_vitals_permission_error_has_google_status_and_setup_guidance(
    reporting_http: MagicMock,
) -> None:
    reporting_http.request.return_value = (
        httplib2.Response({"status": "403"}),
        b'{"error": {"message": "Permission denied"}}',
    )
    with pytest.raises(PlayStoreClientError, match=r"HTTP 403.*Permission denied.*Play Console"):
        PlayStoreClient().get_vitals_freshness(PACKAGE, "crash_rate")


def test_vitals_post_retries_on_transient_google_failure(reporting_http: MagicMock) -> None:
    reporting_http.request.side_effect = [
        (httplib2.Response({"status": "503"}), b"{}"),
        (httplib2.Response({"status": "200"}), b"{}"),
    ]
    assert PlayStoreClient().query_vitals_metrics(PACKAGE, "crash_rate", daily_query()).rows == []
    assert reporting_http.request.call_count == 2


async def test_vitals_tools_run_read_only_with_request_credentials(
    monkeypatch: pytest.MonkeyPatch, reporting_http: MagicMock
) -> None:
    monkeypatch.setattr(server, "READ_ONLY", True)
    monkeypatch.setattr(
        server, "get_http_headers", lambda: {"x-google-credentials": '{"type":"service_account"}'}
    )
    result = await server.mcp.call_tool("query_vitals_metrics", DAILY_QUERY)
    assert result.structured_content == {"rows": [], "next_page_token": None}
    reporting_http.request.assert_called_once()


async def test_vitals_code_mode_discovery_and_execution(
    monkeypatch: pytest.MonkeyPatch, reporting_http: MagicMock
) -> None:
    monkeypatch.setenv("CODE_MODE", "1")
    monkeypatch.setattr(server, "READ_ONLY", True)
    monkeypatch.setitem(server._shared_state, "client", PlayStoreClient())
    probe = FastMCP("vitals probe", transforms=server._build_transforms())
    probe.tool(server.get_vitals_freshness)
    probe.tool(server.query_vitals_metrics)

    tools = ["get_vitals_freshness", "query_vitals_metrics"]
    result = await probe.call_tool("get_schema", {"tools": tools, "detail": "full"})
    assert all(tool in str(result.content) for tool in tools)
    result = await probe.call_tool(
        "execute",
        {"code": f"return await call_tool('query_vitals_metrics', {DAILY_QUERY!r})"},
    )
    assert "next_page_token" in str(result.content)
    reporting_http.request.assert_called_once()
