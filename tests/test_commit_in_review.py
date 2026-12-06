"""Tests for the changes-in-review commit policy.

``edits.commit`` takes ``changesInReviewBehavior``. Google's default silently
cancels a release already in review to submit the new one; this client refuses
instead (``ERROR_IF_IN_REVIEW``) unless ``PLAY_STORE_MCP_CHANGES_IN_REVIEW=cancel``.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

import pytest
from googleapiclient.errors import HttpError

import play_store_mcp.client as client_module
from play_store_mcp.client import (
    CHANGES_IN_REVIEW_ENV,
    PlayStoreClient,
    PlayStoreClientError,
    changes_in_review_behavior,
)

if TYPE_CHECKING:
    from pathlib import Path


def _deploy(client: PlayStoreClient, service: MagicMock, tmp_path: Path) -> Any:
    """Run deploy_app against a mocked service and return its result."""
    apk = tmp_path / "app.apk"
    apk.write_bytes(b"fake apk")
    edits = service.edits.return_value
    edits.insert.return_value.execute.return_value = {"id": "edit-123"}
    edits.apks.return_value.upload.return_value.execute.return_value = {"versionCode": 100}
    edits.tracks.return_value.update.return_value.execute.return_value = {}
    return client.deploy_app("com.example.app", "internal", str(apk))


def _in_review_error() -> HttpError:
    """The 400 FAILED_PRECONDITION Google returns when a release is in review."""
    body = {
        "error": {
            "code": 400,
            "message": "Changes cannot be committed while a release is in review.",
            "status": "FAILED_PRECONDITION",
            "details": [
                {
                    "@type": "type.googleapis.com/google.rpc.ErrorInfo",
                    "reason": "CHANGES_ALREADY_IN_REVIEW",
                }
            ],
        }
    }
    resp = MagicMock()
    resp.status = 400
    return HttpError(resp, json.dumps(body).encode())


_ERROR_INFO = "type.googleapis.com/google.rpc.ErrorInfo"


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        # No details at all: just Google's message.
        ({"error": {"message": "plain"}}, "plain"),
        # Details that are not a list of ErrorInfo dicts are ignored.
        ({"error": {"message": "plain", "details": "text"}}, "plain"),
        (
            {"error": {"message": "plain", "details": ["x", {"@type": _ERROR_INFO, "reason": ""}]}},
            "plain",
        ),
        # A non-string reason must not raise (this runs inside an error handler).
        (
            {"error": {"message": "plain", "details": [{"@type": _ERROR_INFO, "reason": 5}]}},
            "plain",
        ),
        # A detail that is not an ErrorInfo (no/other @type) is ignored.
        (
            {"error": {"message": "plain", "details": [{"reason": "A"}]}},
            "plain",
        ),
        (
            {
                "error": {
                    "message": "plain",
                    "details": [{"@type": "type.googleapis.com/google.rpc.Help", "reason": "A"}],
                }
            },
            "plain",
        ),
        # Legacy error.errors[] codes (permission / not-found / rate limit) leave
        # the message unchanged.
        (
            {
                "error": {
                    "code": 403,
                    "message": "The caller does not have permission",
                    "errors": [
                        {
                            "message": "The caller does not have permission",
                            "domain": "global",
                            "reason": "forbidden",
                        }
                    ],
                    "status": "PERMISSION_DENIED",
                }
            },
            "The caller does not have permission",
        ),
        # A code already named in the message is not repeated.
        (
            {
                "error": {
                    "message": "got CODE_A",
                    "details": [{"@type": _ERROR_INFO, "reason": "CODE_A"}],
                }
            },
            "got CODE_A",
        ),
        # Distinct ErrorInfo codes are appended.
        (
            {
                "error": {
                    "message": "m",
                    "details": [
                        {"@type": _ERROR_INFO, "reason": "A"},
                        {"@type": _ERROR_INFO, "reason": "B"},
                    ],
                }
            },
            "m [A, B]",
        ),
    ],
)
def test_http_error_reason_appends_only_new_codes(body: dict[str, Any], expected: str) -> None:
    resp = MagicMock()
    resp.status = 400
    error = HttpError(resp, json.dumps(body).encode())

    assert client_module._http_error_reason(error) == expected


def test_commit_defaults_to_error_if_in_review(
    client: PlayStoreClient,
    _mock_service: MagicMock,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(CHANGES_IN_REVIEW_ENV, raising=False)
    edits = _mock_service.edits.return_value
    edits.commit.return_value.execute.return_value = {}

    result = _deploy(client, _mock_service, tmp_path)

    assert result.success is True
    edits.commit.assert_called_once_with(
        packageName="com.example.app",
        editId="edit-123",
        changesInReviewBehavior="ERROR_IF_IN_REVIEW",
    )


def test_commit_honours_cancel_env(
    client: PlayStoreClient,
    _mock_service: MagicMock,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(CHANGES_IN_REVIEW_ENV, "cancel")
    edits = _mock_service.edits.return_value
    edits.commit.return_value.execute.return_value = {}

    _deploy(client, _mock_service, tmp_path)

    edits.commit.assert_called_once_with(
        packageName="com.example.app",
        editId="edit-123",
        changesInReviewBehavior="CANCEL_IN_REVIEW_AND_SUBMIT",
    )


def test_unset_env_is_the_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(CHANGES_IN_REVIEW_ENV, raising=False)
    assert changes_in_review_behavior() == "ERROR_IF_IN_REVIEW"


def test_env_cancel_selects_google_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(CHANGES_IN_REVIEW_ENV, "cancel")
    assert changes_in_review_behavior() == "CANCEL_IN_REVIEW_AND_SUBMIT"


def test_env_error_selects_refusal(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(CHANGES_IN_REVIEW_ENV, "error")
    assert changes_in_review_behavior() == "ERROR_IF_IN_REVIEW"


@pytest.mark.parametrize("value", ["CANCEL", "Cancel", "  cancel  "])
def test_env_value_is_case_insensitive(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv(CHANGES_IN_REVIEW_ENV, value)
    assert changes_in_review_behavior() == "CANCEL_IN_REVIEW_AND_SUBMIT"


def test_unknown_env_value_falls_back_and_warns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(CHANGES_IN_REVIEW_ENV, "bogus")
    log = MagicMock()
    monkeypatch.setattr(client_module, "logger", log)

    assert changes_in_review_behavior() == "ERROR_IF_IN_REVIEW"

    log.warning.assert_called_once()


def test_commit_rejected_for_review_reports_google_reason(
    client: PlayStoreClient,
    _mock_service: MagicMock,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(CHANGES_IN_REVIEW_ENV, raising=False)
    edits = _mock_service.edits.return_value
    edits.commit.return_value.execute.side_effect = _in_review_error()

    result = _deploy(client, _mock_service, tmp_path)

    assert result.success is False
    assert "CHANGES_ALREADY_IN_REVIEW" in result.message
    # The rejected commit leaves the edit to be cleaned up, not committed.
    edits.delete.assert_called_once()


def _forbidden_error() -> HttpError:
    """An ordinary 403 with no ErrorInfo detail."""
    body = {"error": {"code": 403, "message": "The caller does not have permission"}}
    resp = MagicMock()
    resp.status = 403
    return HttpError(resp, json.dumps(body).encode())


_UPLOADS: list[tuple[str, tuple[Any, ...], str]] = [
    ("upload_apk", ("com.example.app", "/data/app.apk"), "Failed to upload APK: "),
    ("upload_bundle", ("com.example.app", "/data/app.aab"), "Failed to upload bundle: "),
    (
        "upload_deobfuscation_file",
        ("com.example.app", 7, "/data/mapping.txt"),
        "Failed to upload deobfuscation file: ",
    ),
    (
        "upload_expansion_file",
        ("com.example.app", 7, "/data/main.obb"),
        "Failed to upload expansion file: ",
    ),
    (
        "upload_image",
        ("com.example.app", "en-US", "icon", "/data/icon.png"),
        "Failed to upload image: ",
    ),
]


@pytest.mark.parametrize(("method", "args", "prefix"), _UPLOADS)
def test_upload_commit_rejected_for_review_reports_google_reason(
    client: PlayStoreClient,
    _mock_service: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
    method: str,
    args: tuple[Any, ...],
    prefix: str,
) -> None:
    monkeypatch.delenv(CHANGES_IN_REVIEW_ENV, raising=False)
    monkeypatch.setattr(client_module, "MediaFileUpload", MagicMock())
    edits = _mock_service.edits.return_value
    edits.insert.return_value.execute.return_value = {"id": "edit-123"}
    edits.commit.return_value.execute.side_effect = _in_review_error()

    with pytest.raises(PlayStoreClientError) as excinfo:
        getattr(client, method)(*args)

    assert str(excinfo.value) == (
        f"{prefix}Changes cannot be committed while a release is in review. "
        "[CHANGES_ALREADY_IN_REVIEW]"
    )
    edits.delete.assert_called_once()


@pytest.mark.parametrize(("method", "args", "prefix"), _UPLOADS)
def test_upload_ordinary_http_error_message_is_unchanged(
    client: PlayStoreClient,
    _mock_service: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
    method: str,
    args: tuple[Any, ...],
    prefix: str,
) -> None:
    monkeypatch.setattr(client_module, "MediaFileUpload", MagicMock())
    edits = _mock_service.edits.return_value
    edits.insert.return_value.execute.return_value = {"id": "edit-123"}
    edits.commit.return_value.execute.side_effect = _forbidden_error()

    with pytest.raises(PlayStoreClientError) as excinfo:
        getattr(client, method)(*args)

    assert str(excinfo.value) == f"{prefix}The caller does not have permission"
