"""Tests for the list_track_releases tool (applications.tracks.releases.list)."""

from __future__ import annotations

import asyncio
from unittest.mock import MagicMock

import pytest
from googleapiclient.errors import HttpError

import play_store_mcp.server as server
from play_store_mcp.client import PlayStoreClient, PlayStoreClientError
from play_store_mcp.models import TrackReleaseSummary


def _make_http_error(reason: str = "boom") -> HttpError:
    resp = MagicMock()
    resp.status = 400
    resp.reason = reason
    err = HttpError(resp, b"{}")
    err.reason = reason
    return err


def _client(service: MagicMock) -> PlayStoreClient:
    client = PlayStoreClient(credentials_json={"type": "service_account"})
    client._service = service
    return client


def _releases_list(service: MagicMock) -> MagicMock:
    return service.applications.return_value.tracks.return_value.releases.return_value.list


def test_track_release_summary_model_defaults():
    summary = TrackReleaseSummary()
    assert summary.release_name is None
    assert summary.track is None
    assert summary.lifecycle_state is None
    assert summary.active_artifacts == []


def test_list_track_releases_maps_states():
    service = MagicMock()
    _releases_list(service).return_value.execute.return_value = {
        "releases": [
            {
                "releaseName": "1.0 (10)",
                "track": "production",
                "releaseLifecycleState": "RELEASE_LIFECYCLE_STATE_IN_REVIEW",
                "activeArtifacts": [{"versionCode": "10"}],
            },
            {
                "releaseName": "0.9 (9)",
                "track": "production",
                "releaseLifecycleState": "RELEASE_LIFECYCLE_STATE_PUBLISHED",
            },
        ]
    }

    result = _client(service).list_track_releases("com.example.app", "production")

    _releases_list(service).assert_called_once_with(
        parent="applications/com.example.app/tracks/production"
    )
    assert [r.lifecycle_state for r in result] == ["IN_REVIEW", "PUBLISHED"]
    assert result[0].release_name == "1.0 (10)"
    assert result[0].track == "production"
    assert result[0].active_artifacts == [{"versionCode": "10"}]
    assert result[1].active_artifacts == []


def test_list_track_releases_missing_state_stays_none():
    service = MagicMock()
    _releases_list(service).return_value.execute.return_value = {"releases": [{"track": "beta"}]}

    result = _client(service).list_track_releases("com.example.app", "beta")

    assert result[0].lifecycle_state is None
    assert result[0].release_name is None


def test_list_track_releases_empty():
    service = MagicMock()
    _releases_list(service).return_value.execute.return_value = {}

    assert _client(service).list_track_releases("com.example.app", "production") == []


def test_list_track_releases_http_error():
    service = MagicMock()
    _releases_list(service).return_value.execute.side_effect = _make_http_error("nope")

    with pytest.raises(PlayStoreClientError, match="nope"):
        _client(service).list_track_releases("com.example.app", "production")


@pytest.mark.parametrize("track", ["production/../other", "a/b", "/"])
def test_list_track_releases_rejects_slash_in_track(track: str):
    service = MagicMock()

    with pytest.raises(PlayStoreClientError, match="track"):
        _client(service).list_track_releases("com.example.app", track)

    _releases_list(service).assert_not_called()
    service.applications.assert_not_called()


def test_server_tool_returns_dicts(monkeypatch: pytest.MonkeyPatch):
    mock_client = MagicMock(spec=PlayStoreClient)
    mock_client.list_track_releases.return_value = [
        TrackReleaseSummary(
            release_name="1.0",
            track="production",
            lifecycle_state="APPROVED_NOT_PUBLISHED",
            active_artifacts=[{"versionCode": "1"}],
        )
    ]
    monkeypatch.setattr(server, "get_client_from_context", lambda: mock_client)

    result = server.list_track_releases("com.example.app", "production")

    mock_client.list_track_releases.assert_called_once_with("com.example.app", "production")
    assert result == [
        {
            "release_name": "1.0",
            "track": "production",
            "lifecycle_state": "APPROVED_NOT_PUBLISHED",
            "active_artifacts": [{"versionCode": "1"}],
        }
    ]


def test_tool_is_registered_in_classic_surface():
    tools = asyncio.run(server.mcp.list_tools())
    assert "list_track_releases" in {t.name for t in tools}
    assert len(tools) == 118
