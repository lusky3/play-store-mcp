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


@pytest.mark.parametrize(
    ("release", "expected"),
    [
        # An unprefixed value passes through unchanged.
        ({"releaseLifecycleState": "IN_REVIEW"}, "IN_REVIEW"),
        # A prefixed value this client does not know is still stripped.
        ({"releaseLifecycleState": "RELEASE_LIFECYCLE_STATE_SOMETHING_NEW"}, "SOMETHING_NEW"),
        # Missing or empty is None.
        ({}, None),
        ({"releaseLifecycleState": ""}, None),
    ],
)
def test_list_track_releases_lifecycle_state_mapping(release: dict, expected: str | None):
    service = MagicMock()
    _releases_list(service).return_value.execute.return_value = {"releases": [release]}

    result = _client(service).list_track_releases("com.example.app", "production")

    assert result[0].lifecycle_state == expected


def test_list_track_releases_empty():
    service = MagicMock()
    _releases_list(service).return_value.execute.return_value = {}

    assert _client(service).list_track_releases("com.example.app", "production") == []


def test_list_track_releases_http_error():
    service = MagicMock()
    _releases_list(service).return_value.execute.side_effect = _make_http_error("nope")

    with pytest.raises(PlayStoreClientError, match="nope"):
        _client(service).list_track_releases("com.example.app", "production")


@pytest.mark.parametrize(
    "track",
    [
        "",
        "  ",
        ".",
        "..",
        "a/b",
        "/",
        "production/../other",
        "production?x=1",
        "production#",
        "a%2Fb",
        "prod\n",
        "prod\x00",
    ],
)
def test_list_track_releases_rejects_unsafe_track(track: str):
    service = MagicMock()
    client = _client(service)
    client._get_service = MagicMock(return_value=service)  # type: ignore[method-assign]

    with pytest.raises(PlayStoreClientError, match="track"):
        client.list_track_releases("com.example.app", track)

    client._get_service.assert_not_called()
    assert service.mock_calls == []


@pytest.mark.parametrize(
    "package_name",
    ["", "com.a/b", "com.a.b#", "com.a.b?x=1", "com", "com.a.b\n", "com.a.b/tracks/x"],
)
def test_list_track_releases_rejects_invalid_package_name(package_name: str):
    service = MagicMock()
    client = _client(service)
    client._get_service = MagicMock(return_value=service)  # type: ignore[method-assign]

    with pytest.raises(PlayStoreClientError, match="package name"):
        client.list_track_releases(package_name, "production")

    client._get_service.assert_not_called()
    assert service.mock_calls == []


@pytest.mark.parametrize("track", ["wear:production", "My Closed Track", "qa-team_2", "tést"])
def test_list_track_releases_accepts_custom_and_form_factor_tracks(track: str):
    service = MagicMock()
    _releases_list(service).return_value.execute.return_value = {}

    assert _client(service).list_track_releases("com.example.app", track) == []

    _releases_list(service).assert_called_once_with(
        parent=f"applications/com.example.app/tracks/{track}"
    )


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
