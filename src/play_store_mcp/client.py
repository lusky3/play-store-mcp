"""Google Play Developer API client."""

from __future__ import annotations

import contextlib
import functools
import http.client
import json
import os
import random
import re
import ssl
import tempfile
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeVar

import structlog
from google.auth.exceptions import GoogleAuthError
from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaFileUpload, MediaIoBaseDownload

from play_store_mcp.console_reports import (
    MAX_DOWNLOAD_BYTES,
    MAX_PAGE_ROWS,
    STORAGE_READ_ONLY_SCOPE,
    parse_page_token,
    read_report_page,
    report_object,
    validate_bucket,
)
from play_store_mcp.models import (
    AccessResult,
    Apk,
    AppDetails,
    AppImage,
    AppRecovery,
    AppRecoveryResult,
    BatchDeploymentResult,
    Bundle,
    DataSafetyResult,
    DeobfuscationFile,
    DeploymentResult,
    DeviceTierConfig,
    DownloadResult,
    ExpansionFile,
    ExternalTransaction,
    GeneratedApksDownload,
    Grant,
    ImageDeleteResult,
    InAppProduct,
    InAppProductActionResult,
    InternalAppSharingArtifact,
    Listing,
    ListingImagesReplaceResult,
    ListingUpdateResult,
    OneTimeProduct,
    OneTimeProductActionResult,
    OneTimeProductOffer,
    OperationResult,
    Order,
    OrderLineItem,
    OrderRefundResult,
    ProductPurchase,
    ProductPurchaseActionResult,
    ProductPurchaseV2,
    Release,
    Review,
    ReviewReplyResult,
    SubscriptionActionResult,
    SubscriptionCatalogResult,
    SubscriptionOffer,
    SubscriptionProduct,
    SubscriptionPurchase,
    SystemApkVariant,
    TesterInfo,
    TrackInfo,
    TrackReleaseSummary,
    User,
    ValidationResult,
    VitalsMetricSet,
    VitalsMetricsPage,
    VitalsQuery,
    VitalsTimeline,
    VoidedPurchase,
)

if TYPE_CHECKING:
    from googleapiclient._apis.androidpublisher.v3 import AndroidPublisherResource
    from googleapiclient._apis.storage.v1 import StorageResource

    from play_store_mcp.console_reports import ReportPage, ReportSpec

logger = structlog.get_logger(__name__)

# API scopes required for Play Developer API
SCOPES = ["https://www.googleapis.com/auth/androidpublisher"]

_REPORTING_SCOPE = "https://www.googleapis.com/auth/playdeveloperreporting"

# The path uses Google's camelCase metric-set ID. Discovery exposes lower-case
# Python resources, with error counts nested under vitals.errors.
_VITALS_METRIC_SETS: dict[VitalsMetricSet, str] = {
    "crash_rate": "crashRate",
    "anr_rate": "anrRate",
    "slow_start_rate": "slowStartRate",
    "slow_rendering_rate": "slowRenderingRate",
    "excessive_wakeup_rate": "excessiveWakeupRate",
    "stuck_background_wakelock_rate": "stuckBackgroundWakelockRate",
    "error_count": "errorCount",
    "lmk_rate": "lmkRate",
    "anon_rss_and_swap_memory_usage": "anonRssAndSwapMemoryUsage",
    "bitmap_memory_usage": "bitmapMemoryUsage",
}

# The fixed OAuth token endpoint Google issues in every service account JSON
# key. Enforced in _build_credentials_from_info to prevent a spoofed
# token_uri (e.g. from an untrusted per-request credential header) from
# being used as an SSRF primitive during credential refresh.
_GOOGLE_OAUTH_TOKEN_URI = "https://oauth2.googleapis.com/token"  # noqa: S105 # nosec B105 — endpoint URL, not a credential

_ResultT = TypeVar("_ResultT", bound=OperationResult)

# Retry configuration
MAX_RETRIES = 3
INITIAL_BACKOFF = 1.0  # seconds
MAX_BACKOFF = 32.0  # seconds

# Standard tracks, and the form-factor track prefixes
# (developers.google.com/android-publisher/tracks) used as
# "<prefix>:<standard track>", e.g. "wear:production".
_STANDARD_TRACKS = ("internal", "alpha", "beta", "production")
_FORM_FACTOR_TRACK_PREFIXES = ("wear", "automotive", "tv", "android_xr", "google_play_games_pc")

# Package name: two or more dot-separated segments, each starting with a letter.
# Always matched with ``fullmatch`` (``match`` with ``$`` accepts a trailing newline).
_PACKAGE_NAME_PATTERN = re.compile(r"[a-zA-Z][a-zA-Z0-9_]*(\.[a-zA-Z][a-zA-Z0-9_]*)+")

# Characters that change the request URL when a track name is placed in a
# resource path (``{+parent}`` is not percent-escaped): path, query, fragment
# and percent-escape markers, plus control characters and line separators.
_TRACK_UNSAFE_CHARS = re.compile(r"[/?#%\x00-\x1f\x7f-\x9f\u2028\u2029]")

# Play Console's app title limit, in characters.
_TITLE_MAX_CHARS = 30

# Prefix of ReleaseSummary.releaseLifecycleState values, dropped from results.
_RELEASE_LIFECYCLE_PREFIX = "RELEASE_LIFECYCLE_STATE_"

# voidedpurchases.list ``type``: 1 returns subscription voids as well as in-app
# product voids (0, Google's default, returns in-app product voids only).
_VOIDED_TYPE_WITH_SUBSCRIPTIONS = 1

# The ``apk_type`` values ``list_generated_apks`` reports and accepts as a filter,
# each with the generatedapks.list response fields holding its APKs. Rows are
# emitted in this order. Every field is a list, except the single universal APK.
_GENERATED_APK_TYPES: dict[str, tuple[str, ...]] = {
    "split": ("generatedSplitApks", "unprotectedGeneratedSplitApks"),
    "standalone": ("generatedStandaloneApks", "unprotectedGeneratedStandaloneApks"),
    "asset_pack_slice": ("generatedAssetPackSlices",),
    "recovery": ("generatedRecoveryModules",),
    "universal": ("generatedUniversalApk",),
}

# Google's AppImageType enum: the ``imageType`` values of edits.images.*, as in
# the bundled API definition. The first is the enum's "unspecified" placeholder,
# which the client library accepts, so it is not rejected here; error messages
# name the eight usable types only.
_IMAGE_TYPES = (
    "appImageTypeUnspecified",
    "phoneScreenshots",
    "sevenInchScreenshots",
    "tenInchScreenshots",
    "tvScreenshots",
    "wearScreenshots",
    "icon",
    "featureGraphic",
    "tvBanner",
)

# Google's refusal of the legacy ``inappproducts`` API for an app that has moved
# to one-time products (matched lower-cased), and the hint appended to it.
_LEGACY_IAP_REFUSAL = "migrate to the new publishing api"
_LEGACY_IAP_HINT = (
    "Google no longer serves the legacy in-app products API for this app; use the "
    "one-time product tools (list_one_time_products, get_one_time_product, "
    "batch_get_one_time_products, patch_one_time_product, delete_one_time_product, ...)."
)

# Content types for release artifact uploads
_MIME_TYPE_AAB = "application/octet-stream"
_MIME_TYPE_APK = "application/vnd.android.package-archive"

# Default schema version for regional pricing data
DEFAULT_REGIONS_VERSION = "2022/02"

# HTTP methods whose requests are safe to retry on an ambiguous server error
# (500/503): repeating them cannot create a duplicate side effect. Non-idempotent
# requests (POST: create, upload, acknowledge, consume, refund, revoke, defer,
# commit, ...) are only retried on 429 (throttled, so never applied).
_IDEMPOTENT_HTTP_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "PUT", "DELETE"})

# Connection-level failures that never produced an HTTP response, typically a
# pooled keep-alive socket that Google closed while idle (BrokenPipeError,
# ConnectionResetError, SSL EOF). Retried on the same terms as a 500/503: the
# request may already have reached the server, so only idempotent ones.
_TRANSPORT_ERRORS: tuple[type[BaseException], ...] = (
    ConnectionError,
    ssl.SSLError,
    TimeoutError,
    http.client.HTTPException,
)

_STORAGE_CONNECTION_ERRORS: tuple[type[BaseException], ...] = (
    GoogleAuthError,
    *_TRANSPORT_ERRORS,
)

_REPORTING_CONNECTION_ERRORS: tuple[type[BaseException], ...] = (
    GoogleAuthError,
    *_TRANSPORT_ERRORS,
)

# Revocation contexts for subscription refunds (Purchases.subscriptionsv2.revoke)
_REVOCATION_CONTEXTS: dict[str, dict[str, dict]] = {
    "full": {"fullRefund": {}},
    "prorated": {"proratedRefund": {}},
}


# Env var selecting what ``edits.commit`` does when the app has a change in
# review. Unset, this client states Google's own default (cancel the change in
# review and submit everything); ``error`` opts in to refusing the commit instead.
CHANGES_IN_REVIEW_ENV = "PLAY_STORE_MCP_CHANGES_IN_REVIEW"
_CHANGES_IN_REVIEW_DEFAULT = "CANCEL_IN_REVIEW_AND_SUBMIT"
_CHANGES_IN_REVIEW_REFUSE = "ERROR_IF_IN_REVIEW"
_CHANGES_IN_REVIEW_BEHAVIORS = {
    "cancel": _CHANGES_IN_REVIEW_DEFAULT,
    "error": _CHANGES_IN_REVIEW_REFUSE,
}


def changes_in_review_behavior() -> str:
    """Resolve ``changesInReviewBehavior`` for ``edits.commit`` from the environment.

    ``PLAY_STORE_MCP_CHANGES_IN_REVIEW`` unset, empty or ``cancel`` gives
    ``CANCEL_IN_REVIEW_AND_SUBMIT``, Google's own default: a commit cancels any
    change already in review and submits everything. ``error`` opts in to the
    safe mode, ``ERROR_IF_IN_REVIEW``: while any change for the app is in review,
    every edit-based commit is refused. Case-insensitive, surrounding whitespace
    ignored. Process-wide, not per call.

    Any other value also gives ``ERROR_IF_IN_REVIEW``, with a warning each time
    it is resolved. The only reason to set the variable is to opt in to the safe
    mode, so a typo must fail to the non-destructive choice rather than silently
    cancel a review.
    """
    raw = os.environ.get(CHANGES_IN_REVIEW_ENV, "")
    value = raw.strip().lower()
    if not value:
        return _CHANGES_IN_REVIEW_DEFAULT
    behavior = _CHANGES_IN_REVIEW_BEHAVIORS.get(value)
    if behavior is None:
        logger.warning(
            "Unrecognized changes-in-review setting; refusing commits while a change is in review",
            env=CHANGES_IN_REVIEW_ENV,
            value=raw,
            using=_CHANGES_IN_REVIEW_REFUSE,
        )
        return _CHANGES_IN_REVIEW_REFUSE
    return behavior


class PlayStoreClientError(Exception):
    """Base exception for Play Store client errors."""


def _http_error_reason(error: HttpError) -> str:
    """Google's message for an HttpError, plus any machine-readable reason codes.

    ``HttpError.reason`` is only the error's ``message``; a code such as
    ``CHANGES_ALREADY_IN_REVIEW`` lives in ``error.details[].reason`` (a
    ``google.rpc.ErrorInfo`` entry) and would otherwise be dropped from the
    caller-facing message. Only ErrorInfo entries are used, so the legacy
    ``error.errors[].reason`` codes (``forbidden``, ``notFound``) leave the
    message unchanged.
    """
    reason = error.reason
    details = error.error_details if isinstance(error.error_details, list) else []
    codes = [code for code in map(_error_info_code, details) if code and code not in reason]
    return f"{reason} [{', '.join(codes)}]" if codes else reason


def _error_info_code(detail: Any) -> str | None:
    """The non-empty ``reason`` of a ``google.rpc.ErrorInfo`` detail, else None."""
    if not isinstance(detail, dict) or not str(detail.get("@type", "")).endswith("ErrorInfo"):
        return None
    code = detail.get("reason")
    return code if isinstance(code, str) and code else None


_REPORT_TOO_LARGE = "The Play Console export exceeds the supported 32 MiB download limit."


def _console_report_http_error(error: HttpError) -> PlayStoreClientError:
    status = error.resp.status
    message = f"Google Play report download (HTTP {status}): {_http_error_reason(error)}"
    if status == 403:
        message += (
            " Check the export's bucket and month. In Play Console, the service account needs "
            "account-level View app information and download bulk reports for app statistics "
            "or View financial data for financial reports."
        )
    elif status == 404:
        message += " This report or generation is unavailable. Check the month or start a new page sequence."
    return PlayStoreClientError(message)


def _vitals_timeline(timeline: VitalsTimeline) -> dict[str, Any]:
    """Translate aligned calendar dates or UTC hours to a Reporting API timeline."""
    aggregation_period = timeline.aggregation_period
    if aggregation_period == "DAILY":
        date_format, expected_format = "%Y-%m-%d", "YYYY-MM-DD"
    elif aggregation_period == "HOURLY":
        date_format, expected_format = "%Y-%m-%dT%H:00Z", "YYYY-MM-DDTHH:00Z"
    else:
        raise PlayStoreClientError("aggregation_period must be DAILY or HOURLY")

    start_time, end_time = timeline.start_time, timeline.end_time
    try:
        start = datetime.strptime(start_time, date_format)
        end = datetime.strptime(end_time, date_format)
    except ValueError as e:
        raise PlayStoreClientError(
            f"{aggregation_period} start_time and end_time must use {expected_format}"
        ) from e
    if len(start_time) != len(expected_format) or len(end_time) != len(expected_format):
        raise PlayStoreClientError(
            f"{aggregation_period} start_time and end_time must use {expected_format}"
        )
    if end <= start:
        raise PlayStoreClientError("end_time must be after start_time")

    def as_google_datetime(value: datetime) -> dict[str, Any]:
        result: dict[str, Any] = {"year": value.year, "month": value.month, "day": value.day}
        if aggregation_period == "HOURLY":
            result.update(hours=value.hour, timeZone={"id": "UTC"})
        return result

    return {
        "aggregationPeriod": aggregation_period,
        "startTime": as_google_datetime(start),
        "endTime": as_google_datetime(end),
    }


def _vitals_http_error(error: HttpError) -> PlayStoreClientError:
    status = error.resp.status
    message = f"Google Play Developer Reporting API (HTTP {status}): {_http_error_reason(error)}"
    if status == 403:
        message += (
            " Check that the Google Play Developer Reporting API is enabled and that "
            "the service account has View app information (read-only) for the app in Play Console."
        )
    return PlayStoreClientError(message)


def _wanted_generated_apk_types(apk_type: str | None) -> tuple[str, ...]:
    """The apk types to report for a ``list_generated_apks`` filter (None: all).

    Raises:
        PlayStoreClientError: if ``apk_type`` is not one of the known types.
    """
    if apk_type is None:
        return tuple(_GENERATED_APK_TYPES)
    if apk_type not in _GENERATED_APK_TYPES:
        raise PlayStoreClientError(
            f"Invalid apk_type '{apk_type}'; must be one of: {', '.join(_GENERATED_APK_TYPES)}"
        )
    return (apk_type,)


def _generated_apk_download_ids(entry: dict[str, Any], apk_type: str) -> list[str]:
    """Download IDs of the ``apk_type`` APKs in one signing-key entry.

    Sub-entries without a ``downloadId`` are skipped.
    """
    download_ids: list[str] = []
    for field_name in _GENERATED_APK_TYPES[apk_type]:
        value = entry.get(field_name) or []
        subs = value if isinstance(value, list) else [value]
        download_ids.extend(sub["downloadId"] for sub in subs if sub.get("downloadId"))
    return download_ids


def _validate_image_type(image_type: str) -> None:
    """Reject an ``image_type`` that is not a value of Google's AppImageType enum.

    The Google client library raises a bare ``TypeError`` for such a value, and
    only once the request is built, after an edit has been opened.

    Raises:
        PlayStoreClientError: naming the valid image types.
    """
    if image_type not in _IMAGE_TYPES:
        raise PlayStoreClientError(
            f"Invalid image_type '{image_type}'; must be one of: {', '.join(_IMAGE_TYPES[1:])}"
        )


def _validated_image_sets(
    images: dict[str, dict[str, list[str]]],
) -> list[tuple[str, str, list[str]]]:
    """Flatten ``{language: {image_type: [path]}}`` and check it before any API call.

    Raises:
        PlayStoreClientError: naming the first invalid type, empty set or missing file.
    """
    image_sets = [
        (language, image_type, paths)
        for language, by_type in images.items()
        for image_type, paths in by_type.items()
    ]
    if not image_sets:
        raise PlayStoreClientError("No images given")
    for language, image_type, paths in image_sets:
        _validate_image_type(image_type)
        if not paths:
            raise PlayStoreClientError(
                f"No images given for {language} {image_type}; use delete_all_images to clear it"
            )
        for path in paths:
            if not Path(path).is_file():
                raise PlayStoreClientError(f"Image file not found: {path}")
    return image_sets


def _with_legacy_iap_hint(message: str) -> str:
    """``message``, plus where to go when Google refuses the legacy in-app products API.

    Google answers ``inappproducts`` calls with HTTP 403 "Please migrate to the
    new publishing API." for an app that has moved to one-time products. Any
    other message is returned unchanged.
    """
    if _LEGACY_IAP_REFUSAL in message.lower():
        return f"{message} {_LEGACY_IAP_HINT}"
    return message


def _unsafe_track_name_reason(track: str) -> str | None:
    """Why ``track`` cannot be used as a track name in a request path, or None.

    Custom closed-testing track names are free-form (spaces, colons, dashes,
    unicode letters), so this only rejects what would alter the request URL.
    """
    if not track.strip():
        return "must not be empty"
    if track in {".", ".."}:
        return "must not be '.' or '..'"
    if _TRACK_UNSAFE_CHARS.search(track):
        return "must not contain '/', '?', '#', '%' or control characters"
    return None


def _parse_timestamp(value: dict[str, Any] | None) -> datetime | None:
    """Parse a protobuf Timestamp {seconds, nanos} to datetime, or None."""
    if not value:
        return None
    seconds = value.get("seconds")
    if seconds is None:
        return None
    try:
        nanos = int(value.get("nanos", 0) or 0)
        return datetime.fromtimestamp(int(seconds) + nanos / 1_000_000_000, tz=UTC)
    except (TypeError, ValueError, OSError):
        return None


def _millis_to_datetime(value: str | int | None) -> datetime | None:
    """Convert an epoch-milliseconds value (int64 JSON strings included) to UTC.

    Returns None for a missing, malformed or out-of-range value.
    """
    if not value:
        return None
    try:
        return datetime.fromtimestamp(int(value) / 1000, tz=UTC)
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _parse_rfc3339(value: str | None) -> datetime | None:
    """Parse an RFC3339 timestamp string (e.g. "2024-10-02T15:01:23Z") to datetime.

    The subscriptions v2 API returns RFC3339 strings rather than the protobuf
    {seconds, nanos} form handled by ``_parse_timestamp``.
    """
    if not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None


def _voided_purchases_query(
    package_name: str,
    max_results: int,
    start_time_millis: int | None,
    end_time_millis: int | None,
    include_subscriptions: bool,
    include_partial_refunds: bool,
) -> dict[str, Any]:
    """Build the voidedpurchases.list parameters that are the same for every page."""
    query: dict[str, Any] = {"packageName": package_name, "maxResults": max_results}
    if include_subscriptions:
        query["type"] = _VOIDED_TYPE_WITH_SUBSCRIPTIONS
    # startTime/endTime are int64 query parameters: send them as strings.
    if start_time_millis is not None:
        query["startTime"] = str(start_time_millis)
    if end_time_millis is not None:
        query["endTime"] = str(end_time_millis)
    if include_partial_refunds:
        query["includeQuantityBasedPartialRefund"] = True
    return query


def _parse_review(review_data: dict[str, Any]) -> Review | None:
    """Parse a Reviews API resource into a Review, or None if it has no user comment."""
    user_comment = None
    dev_comment = None
    for comment in review_data.get("comments", []):
        if "userComment" in comment:
            user_comment = comment["userComment"]
        if "developerComment" in comment:
            dev_comment = comment["developerComment"]

    if not user_comment:
        return None

    # The API sends androidOsVersion as an integer SDK level (e.g. 34); the model
    # keeps it as a string, so convert rather than fail validation of the whole review.
    android_version = user_comment.get("androidOsVersion")

    return Review(
        review_id=review_data.get("reviewId", ""),
        author_name=review_data.get("authorName", "Anonymous"),
        star_rating=user_comment.get("starRating", 0),
        comment=user_comment.get("text", ""),
        language=user_comment.get("reviewerLanguage", "en"),
        device=user_comment.get("device"),
        android_version=str(android_version) if android_version is not None else None,
        app_version_code=user_comment.get("appVersionCode"),
        app_version_name=user_comment.get("appVersionName"),
        last_modified=_parse_timestamp(user_comment.get("lastModified")),
        developer_reply=dev_comment.get("text") if dev_comment else None,
        developer_reply_time=(
            _parse_timestamp(dev_comment.get("lastModified")) if dev_comment else None
        ),
    )


def _is_retryable_status(status: int, *, retry_server_errors: bool) -> bool:
    """Whether an HTTP error status should be retried.

    429 (rate limited) is always retryable: the request was throttled, not
    applied, so repeating it is safe for any HTTP method. 500/503 are retried
    only when ``retry_server_errors`` is set (idempotent requests), because the
    server may have already applied a non-idempotent request before erroring.
    """
    if status == 429:
        return True
    return retry_server_errors and status in (500, 503)


def _is_retryable_error(error: BaseException, *, retry_server_errors: bool) -> bool:
    """Whether a failed request should be retried.

    Transport errors follow the same rule as 500/503: retried only when
    ``retry_server_errors`` is set, since the request may already have been
    applied before the connection failed.
    """
    if isinstance(error, HttpError):
        return _is_retryable_status(error.resp.status, retry_server_errors=retry_server_errors)
    return retry_server_errors and isinstance(error, _TRANSPORT_ERRORS)


def _run_with_backoff(call, *, retry_server_errors=True):  # type: ignore[no-untyped-def]
    """Run ``call`` with exponential-backoff retries on transient errors."""
    retries = 0
    backoff = INITIAL_BACKOFF

    while retries < MAX_RETRIES:
        try:
            return call()
        except (HttpError, *_TRANSPORT_ERRORS) as e:
            if not _is_retryable_error(e, retry_server_errors=retry_server_errors):
                raise
            retries += 1
            if retries >= MAX_RETRIES:
                raise

            # Add jitter to prevent thundering herd
            sleep_time = backoff * (0.5 + random.random())  # noqa: S311 # nosec B311 — non-crypto jitter for retry backoff
            logger.warning(
                "API error, retrying",
                status=e.resp.status if isinstance(e, HttpError) else None,
                error=type(e).__name__,
                retry=retries,
                sleep=sleep_time,
            )
            time.sleep(sleep_time)
            backoff = min(backoff * 2, MAX_BACKOFF)

    # The loop above always returns or raises while MAX_RETRIES >= 1. This
    # guards against a misconfigured MAX_RETRIES so a call can never fall
    # through and implicitly return None.
    raise PlayStoreClientError(  # pragma: no cover - only reachable if MAX_RETRIES <= 0
        "Retry attempts exhausted without a result"
    )


def retry_with_backoff(func):  # type: ignore[no-untyped-def]
    """Decorator to retry a call on transient errors (429/500/503, transport errors).

    For idempotent operations only (e.g. building the API service). Individual
    Play API requests go through ``PlayStoreClient._execute``, which decides
    whether to retry server errors based on the request's HTTP method.
    """

    @functools.wraps(func)
    def wrapper(*args, **kwargs):  # type: ignore[no-untyped-def]
        return _run_with_backoff(lambda: func(*args, **kwargs), retry_server_errors=True)

    return wrapper


class PlayStoreClient:
    """Client for interacting with Google Play Developer API."""

    def __init__(
        self,
        credentials_path: str | None = None,
        credentials_json: str | dict[str, Any] | None = None,
        application_name: str = "Play Store MCP Server",
        download_dir: str | None = None,
    ) -> None:
        """Initialize the Play Store client.

        Args:
            credentials_path: Path to service account JSON key.
                             Defaults to GOOGLE_APPLICATION_CREDENTIALS env var.
            credentials_json: JSON string or dictionary with service account credentials.
                             Defaults to GOOGLE_PLAY_STORE_CREDENTIALS env var.
            application_name: Application name for API requests.
            download_dir: Directory that download destinations are confined to.
                             Defaults to the PLAY_STORE_MCP_DOWNLOAD_DIR env var,
                             and to the current working directory when neither is
                             set. Downloads are always confined — a destination
                             that resolves outside this directory is rejected.
        """
        self._credentials_path = credentials_path or os.environ.get(
            "GOOGLE_APPLICATION_CREDENTIALS"
        )
        self._credentials_json = credentials_json or os.environ.get("GOOGLE_PLAY_STORE_CREDENTIALS")
        self._application_name = application_name
        self._download_dir = (
            download_dir
            if download_dir is not None
            else os.environ.get("PLAY_STORE_MCP_DOWNLOAD_DIR")
        )
        self._service: AndroidPublisherResource | None = None
        self._storage_service: StorageResource | None = None
        # The last Play Console export read, keyed by (bucket, object, generation).
        # A generation's bytes never change, so later pages reuse them instead of
        # downloading the whole export again. Clients are per credential source,
        # so one caller never sees an export read with another's credentials.
        self._report_cache: tuple[tuple[str, str, str], bytes] | None = None
        self._report_cache_lock = threading.Lock()
        self._vitals_service: Any = None
        # Serializes API I/O on this client's single (non-thread-safe) httplib2
        # transport. The shared fallback client is used across concurrent tool
        # worker threads; per-request header clients each get their own lock.
        self._http_lock = threading.Lock()
        # Guards the check-then-build sequence in _get_service so concurrent
        # first calls (MCP tools dispatch to worker threads) don't each
        # redundantly resolve credentials and build() a service. Separate from
        # _http_lock since that guards the transport call itself, which this
        # never touches.
        self._service_lock = threading.Lock()
        self._logger = logger.bind(component="PlayStoreClient")

    # =========================================================================
    # Validation Helpers
    # =========================================================================

    def validate_package_name(self, package_name: str) -> list[ValidationResult]:
        """Validate package name format.

        Args:
            package_name: Package name to validate.

        Returns:
            List of validation errors (empty if valid).
        """
        errors: list[ValidationResult] = []

        if not package_name:
            errors.append(
                ValidationResult(
                    field="package_name",
                    message="Package name cannot be empty",
                    value=package_name,
                )
            )
            return errors

        # Check format: must contain at least one dot
        if "." not in package_name:
            errors.append(
                ValidationResult(
                    field="package_name",
                    message="Package name must contain at least one dot (e.g., com.example.app)",
                    value=package_name,
                )
            )

        # Check for invalid characters
        if not _PACKAGE_NAME_PATTERN.fullmatch(package_name):
            errors.append(
                ValidationResult(
                    field="package_name",
                    message="Package name segments must start with a letter and contain only letters, numbers, underscores, and dots",
                    value=package_name,
                )
            )

        return errors

    def validate_track(self, track: str, allow_custom: bool = False) -> list[ValidationResult]:
        """Validate track name.

        Standard tracks (internal, alpha, beta, production) and form-factor
        tracks written ``<prefix>:<standard track>`` (e.g. ``wear:production``)
        are always valid. Closed-testing tracks can have custom names, which are
        only accepted when ``allow_custom`` is True and the name is safe to put
        in a request path (see ``_unsafe_track_name_reason``).

        Args:
            track: Track name to validate.
            allow_custom: Accept any other usable name (custom closed track).

        Returns:
            List of validation errors (empty if valid).
        """
        prefix, _, base = track.partition(":")
        is_form_factor = prefix in _FORM_FACTOR_TRACK_PREFIXES and base in _STANDARD_TRACKS
        unsafe_reason = _unsafe_track_name_reason(track)
        is_custom = allow_custom and unsafe_reason is None

        if track in _STANDARD_TRACKS or is_form_factor or is_custom:
            return []

        hint = (
            "Track must be one of: "
            f"{', '.join(_STANDARD_TRACKS)}, or <prefix>:<track> with prefix one of: "
            f"{', '.join(_FORM_FACTOR_TRACK_PREFIXES)}"
        )
        if allow_custom:
            hint += f"; a custom track name {unsafe_reason}"
        else:
            hint += " (pass allow_custom=true for a custom closed-testing track name)"
        return [ValidationResult(field="track", message=hint, value=track)]

    def validate_listing_text(
        self,
        title: str | None = None,
        short_description: str | None = None,
        full_description: str | None = None,
    ) -> list[ValidationResult]:
        """Validate store listing text lengths.

        Args:
            title: App title (max 30 chars).
            short_description: Short description (max 80 chars).
            full_description: Full description (max 4000 chars).

        Returns:
            List of validation errors (empty if valid).
        """
        errors: list[ValidationResult] = []

        if title and len(title) > _TITLE_MAX_CHARS:
            errors.append(
                ValidationResult(
                    field="title",
                    message=f"Title must be {_TITLE_MAX_CHARS} characters or less",
                    value=f"{len(title)} characters",
                )
            )

        if short_description and len(short_description) > 80:
            errors.append(
                ValidationResult(
                    field="short_description",
                    message="Short description must be 80 characters or less",
                    value=f"{len(short_description)} characters",
                )
            )

        if full_description and len(full_description) > 4000:
            errors.append(
                ValidationResult(
                    field="full_description",
                    message="Full description must be 4000 characters or less",
                    value=f"{len(full_description)} characters",
                )
            )

        return errors

    def _resolve_credentials_from_json(self) -> Any | None:
        """Resolve credentials from ``self._credentials_json`` (JSON string, file path, or dict)."""
        if not self._credentials_json:
            return None

        if isinstance(self._credentials_json, dict):
            return self._build_credentials_from_info(self._credentials_json)

        if not isinstance(self._credentials_json, str):
            return None

        try:
            # Check if it's actually JSON or a path to a file
            if self._credentials_json.strip().startswith("{"):
                creds_info = json.loads(self._credentials_json)
                return self._build_credentials_from_info(creds_info)
            if Path(self._credentials_json).exists():
                return self._build_credentials_from_file(self._credentials_json)
        except json.JSONDecodeError:
            # If it's not JSON, maybe it's a path that doesn't exist?
            self._logger.warning(
                "credentials_json string is not valid JSON and not a valid file path",
            )
        return None

    def _resolve_credentials_from_path(self) -> Any | None:
        """Resolve credentials from ``self._credentials_path``, if it exists."""
        if not self._credentials_path:
            return None
        creds_path = Path(self._credentials_path)
        if not creds_path.exists():
            return None
        return self._build_credentials_from_file(str(creds_path))

    def _build_credentials_from_file(self, path: str) -> Any:
        """Load a service account JSON key file and build validated credentials."""
        with Path(path).open(encoding="utf-8") as f:
            creds_info = json.load(f)
        return self._build_credentials_from_info(creds_info)

    def _build_credentials_from_info(self, creds_info: dict[str, Any]) -> Any:
        """Build service-account credentials, rejecting a spoofed ``token_uri``.

        Every service account key Google issues has a fixed, well-known
        ``token_uri`` (``https://oauth2.googleapis.com/token``). This client
        also accepts per-request credentials from untrusted HTTP headers
        (``X-Google-Credentials``/``X-Google-Credentials-Base64`` in
        server.py's ``get_client_from_context``), so without this check a
        caller could supply a spoofed ``token_uri`` and turn the OAuth
        refresh request google-auth makes internally into an SSRF primitive
        (an outbound request to an attacker-chosen URL, on this server's
        network, triggered by any tool call).
        """
        token_uri = creds_info.get("token_uri")
        if token_uri is not None and token_uri != _GOOGLE_OAUTH_TOKEN_URI:
            raise PlayStoreClientError(
                f"Invalid token_uri in service account credentials: {token_uri!r} "
                f"(expected {_GOOGLE_OAUTH_TOKEN_URI!r})"
            )
        return service_account.Credentials.from_service_account_info(creds_info, scopes=SCOPES)

    def _resolve_credentials(self) -> Any:
        """Resolve credentials, trying credentials_json before credentials_path."""
        credentials = self._resolve_credentials_from_json() or self._resolve_credentials_from_path()
        if not credentials:
            raise PlayStoreClientError(
                "No valid credentials found. Set GOOGLE_APPLICATION_CREDENTIALS (path) "
                "or GOOGLE_PLAY_STORE_CREDENTIALS (JSON or path)."
            )
        return credentials

    @retry_with_backoff
    def _get_service(self) -> AndroidPublisherResource:
        """Get or create the API service instance.

        Double-checked locking: MCP tools are plain ``def``s, so FastMCP
        dispatches concurrent tool calls to worker threads. Without the lock,
        two threads could both pass the first None-check before either
        assigns ``self._service``, each redundantly resolving credentials and
        calling ``build()``.
        """
        if self._service is not None:
            return self._service

        with self._service_lock:
            if self._service is not None:
                return self._service

            self._logger.info("Initializing Google Play Developer API client")

            try:
                credentials = self._resolve_credentials()
                self._service = build(
                    "androidpublisher",
                    "v3",
                    credentials=credentials,
                    cache_discovery=False,
                )
                self._logger.info("API client initialized successfully")
                return self._service  # type: ignore[return-value]
            except Exception as e:
                if isinstance(e, PlayStoreClientError):
                    raise
                self._logger.exception("Failed to initialize API client", error=str(e))
                raise PlayStoreClientError(f"Failed to initialize API client: {e}") from e

    def _get_storage_service(self) -> StorageResource:
        """Lazily initialize the service for downloading Play Console exports."""
        with self._service_lock:
            if self._storage_service is None:
                credentials = self._resolve_credentials().with_scopes([STORAGE_READ_ONLY_SCOPE])
                self._storage_service = build(
                    "storage", "v1", credentials=credentials, cache_discovery=False
                )
            return self._storage_service  # type: ignore[return-value]

    def _cached_report(self, key: tuple[str, str, str]) -> bytes | None:
        with self._report_cache_lock:
            if self._report_cache is not None and self._report_cache[0] == key:
                return self._report_cache[1]
            return None

    def _report_export(self, bucket: str, name: str, generation: str | None) -> tuple[bytes, str]:
        """Return an export's bytes and generation, downloading only on a cache miss."""
        if generation is not None and (data := self._cached_report((bucket, name, generation))):
            return data, generation
        objects = self._get_storage_service().objects()
        metadata = self._execute(
            objects.get(bucket=bucket, object=name, fields="generation,size", generation=generation)
        )
        # Fetch the generation checked here even if Google refreshes the export.
        generation = str(metadata["generation"])
        key = (bucket, name, generation)
        if (data := self._cached_report(key)) is not None:
            return data, generation
        if int(metadata["size"]) > MAX_DOWNLOAD_BYTES:
            raise PlayStoreClientError(_REPORT_TOO_LARGE)
        data = self._execute(objects.get_media(bucket=bucket, object=name, generation=generation))
        if len(data) > MAX_DOWNLOAD_BYTES:
            raise PlayStoreClientError(_REPORT_TOO_LARGE)
        with self._report_cache_lock:
            self._report_cache = (key, data)
        return data, generation

    def get_play_console_report(
        self,
        report: ReportSpec,
        *,
        csv_file: str | None = None,
        bucket: str | None = None,
        limit: int = 50,
        page_token: str | None = None,
    ) -> ReportPage:
        """Read a page of rows from a Google Play Console CSV or ZIP export."""
        if report.package_name is not None and (
            errors := self.validate_package_name(report.package_name)
        ):
            raise PlayStoreClientError(errors[0].message)
        if not 1 <= limit <= MAX_PAGE_ROWS:
            raise PlayStoreClientError(f"limit must be 1-{MAX_PAGE_ROWS}.")

        try:
            generation, offset = parse_page_token(page_token)
            bucket = validate_bucket(
                bucket if bucket is not None else os.getenv("PLAY_STORE_MCP_REPORT_BUCKET")
            )
            name = report_object(*report)
            data, generation = self._report_export(bucket, name, generation)
            return read_report_page(data, name, generation, offset, limit, csv_file)
        except HttpError as exc:
            raise _console_report_http_error(exc) from exc
        except _STORAGE_CONNECTION_ERRORS as exc:
            raise PlayStoreClientError(
                "Unable to authenticate or connect to Cloud Storage for Play Console reports."
            ) from exc
        except ValueError as exc:
            raise PlayStoreClientError(str(exc)) from exc

    @retry_with_backoff
    def _get_vitals_service(self) -> Any:
        """Lazily build the Reporting API client with its own OAuth scope."""
        with self._service_lock:
            if self._vitals_service is None:
                try:
                    credentials = self._resolve_credentials().with_scopes([_REPORTING_SCOPE])
                    self._vitals_service = build(
                        "playdeveloperreporting",
                        "v1beta1",
                        credentials=credentials,
                        cache_discovery=False,
                    )
                except PlayStoreClientError:
                    raise
                except (HttpError, *_TRANSPORT_ERRORS):
                    raise
                except Exception as e:
                    raise PlayStoreClientError(
                        "Failed to initialize Google Play Developer Reporting API client"
                    ) from e
            return self._vitals_service

    def _vitals_metric_set(self, package_name: str, metric_set: VitalsMetricSet) -> tuple[Any, str]:
        if errors := self.validate_package_name(package_name):
            raise PlayStoreClientError(errors[0].message)
        metric_set_id = _VITALS_METRIC_SETS.get(metric_set)
        if metric_set_id is None:
            raise PlayStoreClientError(
                f"metric_set must be one of: {', '.join(_VITALS_METRIC_SETS)}"
            )

        vitals = self._get_vitals_service().vitals()
        resource = (
            vitals.errors().counts()
            if metric_set == "error_count"
            else getattr(vitals, metric_set_id.lower())()
        )
        return resource, f"apps/{package_name}/{metric_set_id}MetricSet"

    def get_vitals_freshness(
        self, package_name: str, metric_set: VitalsMetricSet
    ) -> dict[str, Any]:
        """Get the latest available end time for each aggregation period."""
        try:
            resource, name = self._vitals_metric_set(package_name, metric_set)
            result: dict[str, Any] = self._execute(resource.get(name=name))
            return result
        except HttpError as e:
            raise _vitals_http_error(e) from e
        except _REPORTING_CONNECTION_ERRORS as e:
            raise PlayStoreClientError(
                "Unable to authenticate or connect to the Google Play Developer Reporting API"
            ) from e

    def query_vitals_metrics(
        self, package_name: str, metric_set: VitalsMetricSet, query: VitalsQuery
    ) -> VitalsMetricsPage:
        """Query one page of Android vitals metrics."""
        body: dict[str, Any] = {
            "timelineSpec": _vitals_timeline(query.timeline),
            "metrics": query.metrics,
            "pageSize": query.page_size,
        }
        if query.dimensions is not None:
            body["dimensions"] = query.dimensions
        if query.filter_expression is not None:
            body["filter"] = query.filter_expression
        if query.page_token is not None:
            body["pageToken"] = query.page_token

        try:
            resource, name = self._vitals_metric_set(package_name, metric_set)
            # This POST reads metrics only, so retrying on a transient error is safe.
            result = self._execute(resource.query(name=name, body=body), retry_ambiguous=True)
            return VitalsMetricsPage(
                rows=result.get("rows", []), next_page_token=result.get("nextPageToken") or None
            )
        except HttpError as e:
            raise _vitals_http_error(e) from e
        except _REPORTING_CONNECTION_ERRORS as e:
            raise PlayStoreClientError(
                "Unable to authenticate or connect to the Google Play Developer Reporting API"
            ) from e

    def _execute(self, request: Any, *, retry_ambiguous: bool | None = None) -> Any:
        """Execute a googleapiclient request with retry/backoff.

        All Play API calls go through here. 429 (rate limited) is always
        retried; 500/503 and transport errors (a dead keep-alive socket, SSL
        EOF) are retried only for idempotent HTTP methods. A non-idempotent
        request (POST: create, upload, acknowledge, consume, refund, revoke,
        defer, commit, ...) is not retried on those, because the server may have
        already applied it and a retry could duplicate the side effect. Pass
        ``retry_ambiguous=True`` for a POST whose duplicate is harmless.
        Non-transient errors (e.g. 400/403/404) propagate to each caller's own
        ``except HttpError`` handling.
        """
        if retry_ambiguous is None:
            method = (getattr(request, "method", "") or "").upper()
            retry_ambiguous = method in _IDEMPOTENT_HTTP_METHODS

        def _locked_execute() -> Any:
            # Hold the lock only around the actual transport call, not the
            # backoff sleep between attempts, so retries don't serialize waits.
            with self._http_lock:
                try:
                    return request.execute()
                except _TRANSPORT_ERRORS:
                    self._drop_pooled_connections(request)
                    raise

        return _run_with_backoff(_locked_execute, retry_server_errors=retry_ambiguous)

    def _drop_pooled_connections(self, request: Any) -> None:
        """Close the transport's pooled connections after a transport error.

        httplib2 re-raises a send-side socket error (e.g. BrokenPipeError on a
        socket Google closed while idle) without discarding that connection,
        so every later request on the shared transport would fail the same way.
        Closing the pool makes the retry, or the next call, reconnect. Callers
        must hold ``_http_lock`` (``Http.close`` is not thread-safe).
        """
        close = getattr(getattr(request, "http", None), "close", None)
        if callable(close):
            close()
            self._logger.warning("Transport error; dropped pooled connections")

    def _create_edit(self, package_name: str) -> str:
        """Create a new edit for the package.

        Args:
            package_name: App package name.

        Returns:
            Edit ID.
        """
        service = self._get_service()
        try:
            # edits.insert is a POST, but a duplicate uncommitted edit is
            # harmless, and this is the first call after an idle period for most
            # edit-based tools, so let it retry a dead keep-alive socket.
            result = self._execute(
                service.edits().insert(packageName=package_name, body={}),
                retry_ambiguous=True,
            )
        except HttpError as e:
            self._logger.exception("Failed to create edit", error=str(e))
            raise PlayStoreClientError(f"Failed to create edit: {e.reason}") from e
        edit_id: str = result["id"]
        self._logger.debug("Created edit", package_name=package_name, edit_id=edit_id)
        return edit_id

    def _commit_edit(self, package_name: str, edit_id: str) -> None:
        """Commit an edit.

        ``changesInReviewBehavior`` is always sent explicitly and follows
        ``PLAY_STORE_MCP_CHANGES_IN_REVIEW`` (see ``changes_in_review_behavior``).
        By default the commit cancels any change the app has in review and
        submits everything (Google's own default); with the variable set to
        ``error`` the commit is rejected instead, whatever the edit changes.

        Args:
            package_name: App package name.
            edit_id: Edit ID to commit.
        """
        service = self._get_service()
        self._execute(
            service.edits().commit(
                packageName=package_name,
                editId=edit_id,
                changesInReviewBehavior=changes_in_review_behavior(),
            )
        )
        self._logger.debug("Committed edit", package_name=package_name, edit_id=edit_id)

    def _delete_edit(self, package_name: str, edit_id: str) -> None:
        """Delete an edit without committing.

        Args:
            package_name: App package name.
            edit_id: Edit ID to delete.
        """
        service = self._get_service()
        try:
            self._execute(service.edits().delete(packageName=package_name, editId=edit_id))
            self._logger.debug("Deleted edit", package_name=package_name, edit_id=edit_id)
        except HttpError as e:
            # Edit may have already been committed or expired
            self._logger.debug("Edit cleanup failed", error=str(e))

    def _fail_result(
        self,
        result_cls: type[_ResultT],
        context: str,
        error: Exception,
        *,
        edit_id: str | None = None,
        package_name: str | None = None,
        **extra_fields: Any,
    ) -> _ResultT:
        """Log an operation failure, clean up any open edit, and build its Result.

        Collapses the ``except HttpError`` / ``except Exception`` pair that
        nearly every write method used to repeat: both branches log, clean up,
        and construct the same Result -- differing only in how the failure
        reason is derived (HttpError.reason vs str(error)). Pass this as the
        single ``except Exception as e`` handler's body via
        ``return self._fail_result(...)``.

        Args:
            result_cls: The OperationResult subclass to construct.
            context: Prefixes the log event and the message, e.g. "Deployment
                failed" -- the constructed message is f"{context}: {reason}".
                Named `context`, not `action`, since several result_cls have
                their own `action` field (e.g. "acknowledge"/"consume") that
                would otherwise collide with this parameter as a kwarg.
            error: The caught exception.
            edit_id: Open edit to clean up, if any (skipped when None -- e.g.
                edit creation itself failed, so there's nothing to delete).
            package_name: Used for edit cleanup (alongside edit_id) and,
                since nearly every result_cls has a package_name field,
                forwarded into the constructed result too. Omit entirely for
                a result_cls with no package_name field (e.g. AccessResult)
                and no edit to clean up.
            **extra_fields: Additional fields for result_cls (e.g. track,
                version_code, action).

        Returns:
            result_cls(success=False, message=..., error=str(error), **extra_fields).
        """
        reason = _http_error_reason(error) if isinstance(error, HttpError) else str(error)
        self._logger.exception(context, error=str(error))
        if edit_id is not None and package_name is not None:
            self._delete_edit(package_name, edit_id)
        if package_name is not None:
            extra_fields = {"package_name": package_name, **extra_fields}
        return result_cls(
            success=False,
            message=f"{context}: {reason}",
            error=str(error),
            **extra_fields,
        )

    # =========================================================================
    # Publishing API
    # =========================================================================

    def get_releases(self, package_name: str) -> list[TrackInfo]:
        """Get release information for all tracks.

        Args:
            package_name: App package name.

        Returns:
            List of track information with releases.
        """
        self._logger.info("Fetching releases", package_name=package_name)
        service = self._get_service()
        edit_id = self._create_edit(package_name)

        try:
            result = self._execute(
                service.edits().tracks().list(packageName=package_name, editId=edit_id)
            )

            tracks: list[TrackInfo] = []
            for track_data in result.get("tracks", []):
                releases: list[Release] = []
                for release_data in track_data.get("releases", []):
                    # Extract release notes
                    release_notes: dict[str, str] = {}
                    for note in release_data.get("releaseNotes", []):
                        release_notes[note.get("language", "en-US")] = note.get("text", "")

                    releases.append(
                        Release(
                            package_name=package_name,
                            track=track_data.get("track", "unknown"),
                            status=release_data.get("status", "unknown"),
                            version_codes=[int(vc) for vc in release_data.get("versionCodes", [])],
                            version_name=release_data.get("name"),
                            rollout_percentage=(release_data.get("userFraction", 1.0) * 100),
                            release_notes=release_notes,
                        )
                    )

                tracks.append(
                    TrackInfo(
                        track=track_data.get("track", "unknown"),
                        releases=releases,
                    )
                )

            return tracks
        except HttpError as e:
            self._logger.exception("Failed to fetch releases", error=str(e))
            raise PlayStoreClientError(f"Failed to fetch releases: {e.reason}") from e
        finally:
            self._delete_edit(package_name, edit_id)

    def list_track_releases(self, package_name: str, track: str) -> list[TrackReleaseSummary]:
        """List a track's releases with their review (lifecycle) state.

        Wraps ``applications.tracks.releases.list``. Google returns at most 20
        releases and omits obsolete ones. Unlike ``get_releases`` this needs no
        edit and reports whether a release is in review, approved or rejected.

        Args:
            package_name: App package name.
            track: Track name (e.g. ``production``, ``wear:production`` or a
                custom closed-testing track name).

        Returns:
            Release summaries; ``lifecycle_state`` is Google's
            ``releaseLifecycleState`` without the ``RELEASE_LIFECYCLE_STATE_``
            prefix (DRAFT, NOT_SENT_FOR_REVIEW, IN_REVIEW, APPROVED_NOT_PUBLISHED,
            NOT_APPROVED, PUBLISHED).

        Raises:
            PlayStoreClientError: If ``package_name`` is not a valid package
                name, if ``track`` is empty, ``.``/``..`` or contains ``/``,
                ``?``, ``#``, ``%`` or a control character (both are placed
                unescaped in the resource path), or if the API call fails.
        """
        if not _PACKAGE_NAME_PATTERN.fullmatch(package_name):
            raise PlayStoreClientError(
                f"Invalid package name {package_name!r}: expected dot-separated segments "
                "that start with a letter (e.g. com.example.app)"
            )
        unsafe_reason = _unsafe_track_name_reason(track)
        if unsafe_reason:
            raise PlayStoreClientError(f"Invalid track name {track!r}: {unsafe_reason}")
        self._logger.info("Listing track releases", package_name=package_name, track=track)
        service = self._get_service()

        try:
            result = self._execute(
                service.applications()
                .tracks()
                .releases()
                .list(parent=f"applications/{package_name}/tracks/{track}")
            )
        except HttpError as e:
            self._logger.exception("Failed to list track releases", error=str(e))
            raise PlayStoreClientError(f"Failed to list track releases: {e.reason}") from e

        return [
            TrackReleaseSummary(
                release_name=item.get("releaseName"),
                track=item.get("track"),
                lifecycle_state=(
                    (item.get("releaseLifecycleState") or "").removeprefix(
                        _RELEASE_LIFECYCLE_PREFIX
                    )
                    or None
                ),
                active_artifacts=item.get("activeArtifacts", []),
            )
            for item in result.get("releases", [])
        ]

    @staticmethod
    def _build_release_body(
        version_code: int,
        rollout_percentage: float,
        release_notes: str | dict[str, str] | None,
        release_notes_language: str,
    ) -> dict[str, Any]:
        """Build the release body for edits().tracks().update() from upload results."""
        release_body: dict[str, Any] = {"versionCodes": [str(version_code)]}

        if rollout_percentage < 100:
            release_body["status"] = "inProgress"
            release_body["userFraction"] = rollout_percentage / 100.0
        else:
            release_body["status"] = "completed"

        # Handle release notes - support both string and dict formats
        if release_notes:
            if isinstance(release_notes, dict):
                # Multi-language release notes
                release_body["releaseNotes"] = [
                    {"language": lang, "text": text} for lang, text in release_notes.items()
                ]
            else:
                # Single language release notes
                release_body["releaseNotes"] = [
                    {"language": release_notes_language, "text": release_notes}
                ]

        return release_body

    def deploy_app(
        self,
        package_name: str,
        track: str,
        file_path: str,
        release_notes: str | dict[str, str] | None = None,
        release_notes_language: str = "en-US",
        rollout_percentage: float = 100.0,
    ) -> DeploymentResult:
        """Deploy an APK or AAB to a track.

        Args:
            package_name: App package name.
            track: Target track (internal, alpha, beta, production).
            file_path: Path to APK or AAB file.
            release_notes: Release notes text (string for single language) or
                          dict mapping language codes to release notes for multiple languages.
            release_notes_language: Language code for release notes (used only if release_notes is a string).
            rollout_percentage: Rollout percentage (0-100).

        Returns:
            Deployment result.
        """
        self._logger.info(
            "Deploying app",
            package_name=package_name,
            track=track,
            file_path=file_path,
            rollout_percentage=rollout_percentage,
        )

        file_path_obj = Path(file_path)
        if not file_path_obj.exists():
            return DeploymentResult(
                success=False,
                package_name=package_name,
                track=track,
                message=f"File not found: {file_path}",
                error="FileNotFoundError",
            )

        edit_id: str | None = None
        try:
            service = self._get_service()
            edit_id = self._create_edit(package_name)

            # Determine content type and upload method
            is_bundle = file_path.lower().endswith(".aab")
            content_type = _MIME_TYPE_AAB if is_bundle else _MIME_TYPE_APK

            media = MediaFileUpload(file_path, mimetype=content_type, resumable=True)

            if is_bundle:
                upload_response = self._execute(
                    service.edits()
                    .bundles()
                    .upload(packageName=package_name, editId=edit_id, media_body=media)
                )
            else:
                upload_response = self._execute(
                    service.edits()
                    .apks()
                    .upload(packageName=package_name, editId=edit_id, media_body=media)
                )

            uploaded_version_code = int(upload_response.get("versionCode", 0))
            self._logger.info("Upload complete", version_code=uploaded_version_code)

            release_body = self._build_release_body(
                uploaded_version_code, rollout_percentage, release_notes, release_notes_language
            )

            # Update track
            track_body = {"releases": [release_body]}
            self._execute(
                service.edits()
                .tracks()
                .update(
                    packageName=package_name,
                    editId=edit_id,
                    track=track,
                    body=track_body,
                )
            )

            # Commit
            self._commit_edit(package_name, edit_id)

            return DeploymentResult(
                success=True,
                edit_id=edit_id,
                package_name=package_name,
                track=track,
                version_code=uploaded_version_code,
                message=f"Successfully deployed version {uploaded_version_code} to {track}",
            )

        except Exception as e:
            return self._fail_result(
                DeploymentResult,
                "Deployment failed",
                e,
                edit_id=edit_id,
                package_name=package_name,
                track=track,
            )

    def promote_release(
        self,
        package_name: str,
        from_track: str,
        to_track: str,
        version_code: int,
        rollout_percentage: float = 100.0,
    ) -> DeploymentResult:
        """Promote a release from one track to another.

        Args:
            package_name: App package name.
            from_track: Source track.
            to_track: Destination track.
            version_code: Version code to promote.
            rollout_percentage: Rollout percentage for the target track.

        Returns:
            Deployment result.
        """
        self._logger.info(
            "Promoting release",
            package_name=package_name,
            from_track=from_track,
            to_track=to_track,
            version_code=version_code,
        )

        edit_id: str | None = None
        try:
            service = self._get_service()
            edit_id = self._create_edit(package_name)

            # Get source track info
            source_track = self._execute(
                service.edits()
                .tracks()
                .get(packageName=package_name, editId=edit_id, track=from_track)
            )

            # Find the release with matching version code
            source_release = None
            for release in source_track.get("releases", []):
                version_codes = [int(vc) for vc in release.get("versionCodes", [])]
                if version_code in version_codes:
                    source_release = release
                    break

            if not source_release:
                self._delete_edit(package_name, edit_id)
                return DeploymentResult(
                    success=False,
                    package_name=package_name,
                    track=to_track,
                    version_code=version_code,
                    message=f"Version {version_code} not found in {from_track}",
                    error="VersionNotFound",
                )

            # Create new release for target track
            new_release: dict[str, Any] = {
                "versionCodes": [str(version_code)],
                "releaseNotes": source_release.get("releaseNotes", []),
            }

            if rollout_percentage < 100:
                new_release["status"] = "inProgress"
                new_release["userFraction"] = rollout_percentage / 100.0
            else:
                new_release["status"] = "completed"

            # Update target track
            self._execute(
                service.edits()
                .tracks()
                .update(
                    packageName=package_name,
                    editId=edit_id,
                    track=to_track,
                    body={"releases": [new_release]},
                )
            )

            self._commit_edit(package_name, edit_id)

            return DeploymentResult(
                success=True,
                edit_id=edit_id,
                package_name=package_name,
                track=to_track,
                version_code=version_code,
                message=f"Successfully promoted version {version_code} from {from_track} to {to_track}",
            )

        except Exception as e:
            return self._fail_result(
                DeploymentResult,
                "Promotion failed",
                e,
                edit_id=edit_id,
                package_name=package_name,
                track=to_track,
                version_code=version_code,
            )

    def halt_release(self, package_name: str, track: str, version_code: int) -> DeploymentResult:
        """Halt a staged rollout.

        Args:
            package_name: App package name.
            track: Track with the release to halt.
            version_code: Version code to halt.

        Returns:
            Deployment result.
        """
        self._logger.info(
            "Halting release",
            package_name=package_name,
            track=track,
            version_code=version_code,
        )

        edit_id: str | None = None
        try:
            service = self._get_service()
            edit_id = self._create_edit(package_name)

            # Get current track info
            current_track = self._execute(
                service.edits().tracks().get(packageName=package_name, editId=edit_id, track=track)
            )

            # Find and update the release
            releases = current_track.get("releases", [])
            updated = False
            for release in releases:
                version_codes = [int(vc) for vc in release.get("versionCodes", [])]
                if version_code in version_codes:
                    release["status"] = "halted"
                    updated = True
                    break

            if not updated:
                self._delete_edit(package_name, edit_id)
                return DeploymentResult(
                    success=False,
                    package_name=package_name,
                    track=track,
                    version_code=version_code,
                    message=f"Version {version_code} not found in {track}",
                    error="VersionNotFound",
                )

            # Update track
            self._execute(
                service.edits()
                .tracks()
                .update(
                    packageName=package_name,
                    editId=edit_id,
                    track=track,
                    body={"releases": releases},
                )
            )

            self._commit_edit(package_name, edit_id)

            return DeploymentResult(
                success=True,
                edit_id=edit_id,
                package_name=package_name,
                track=track,
                version_code=version_code,
                message=f"Successfully halted version {version_code} on {track}",
            )

        except Exception as e:
            return self._fail_result(
                DeploymentResult,
                "Halt failed",
                e,
                edit_id=edit_id,
                package_name=package_name,
                track=track,
                version_code=version_code,
            )

    def update_rollout(
        self,
        package_name: str,
        track: str,
        version_code: int,
        rollout_percentage: float,
    ) -> DeploymentResult:
        """Update the rollout percentage for a staged release.

        Args:
            package_name: App package name.
            track: Track with the staged release.
            version_code: Version code to update.
            rollout_percentage: New rollout percentage (0-100).

        Returns:
            Deployment result.
        """
        self._logger.info(
            "Updating rollout",
            package_name=package_name,
            track=track,
            version_code=version_code,
            rollout_percentage=rollout_percentage,
        )

        edit_id: str | None = None
        try:
            service = self._get_service()
            edit_id = self._create_edit(package_name)

            # Get current track info
            current_track = self._execute(
                service.edits().tracks().get(packageName=package_name, editId=edit_id, track=track)
            )

            # Find and update the release
            releases = current_track.get("releases", [])
            updated = False
            for release in releases:
                version_codes = [int(vc) for vc in release.get("versionCodes", [])]
                if version_code in version_codes:
                    if rollout_percentage >= 100:
                        release["status"] = "completed"
                        release.pop("userFraction", None)
                    else:
                        release["status"] = "inProgress"
                        release["userFraction"] = rollout_percentage / 100.0
                    updated = True
                    break

            if not updated:
                self._delete_edit(package_name, edit_id)
                return DeploymentResult(
                    success=False,
                    package_name=package_name,
                    track=track,
                    version_code=version_code,
                    message=f"Version {version_code} not found in {track}",
                    error="VersionNotFound",
                )

            # Update track
            self._execute(
                service.edits()
                .tracks()
                .update(
                    packageName=package_name,
                    editId=edit_id,
                    track=track,
                    body={"releases": releases},
                )
            )

            self._commit_edit(package_name, edit_id)

            return DeploymentResult(
                success=True,
                edit_id=edit_id,
                package_name=package_name,
                track=track,
                version_code=version_code,
                message=f"Successfully updated rollout to {rollout_percentage}% for version {version_code}",
            )

        except Exception as e:
            return self._fail_result(
                DeploymentResult,
                "Rollout update failed",
                e,
                edit_id=edit_id,
                package_name=package_name,
                track=track,
                version_code=version_code,
            )

    def get_app_details(self, package_name: str, language: str = "en-US") -> AppDetails:
        """Get app details.

        Args:
            package_name: App package name.
            language: Language code for localized content.

        Returns:
            App details. ``developer_name`` is always None: Google's
            edits.details API does not provide the developer name.
        """
        self._logger.info("Fetching app details", package_name=package_name, language=language)
        service = self._get_service()
        edit_id = self._create_edit(package_name)

        try:
            # Get app details
            details = self._execute(
                service.edits().details().get(packageName=package_name, editId=edit_id)
            )

            # Get listings for the specified language
            try:
                listing = self._execute(
                    service.edits()
                    .listings()
                    .get(packageName=package_name, editId=edit_id, language=language)
                )
            except HttpError:
                listing = {}

            return AppDetails(
                package_name=package_name,
                title=listing.get("title"),
                short_description=listing.get("shortDescription"),
                full_description=listing.get("fullDescription"),
                default_language=details.get("defaultLanguage"),
                developer_name=None,  # edits.details API has no developer name field
                developer_email=details.get("contactEmail"),
                developer_website=details.get("contactWebsite"),
            )
        except HttpError as e:
            self._logger.exception("Failed to fetch app details", error=str(e))
            raise PlayStoreClientError(f"Failed to fetch app details: {e.reason}") from e
        finally:
            self._delete_edit(package_name, edit_id)

    # =========================================================================
    # Reviews API
    # =========================================================================

    def get_reviews(
        self,
        package_name: str,
        max_results: int = 100,
        translation_language: str | None = None,
    ) -> list[Review]:
        """Get app reviews.

        Args:
            package_name: App package name.
            max_results: Maximum number of reviews to return.
            translation_language: Language to translate reviews to.

        Returns:
            List of reviews.
        """
        self._logger.info(
            "Fetching reviews",
            package_name=package_name,
            max_results=max_results,
        )
        service = self._get_service()

        try:
            reviews: list[Review] = []
            # reviews.list paginates via tokenPagination.nextPageToken and caps
            # each page at ~100; loop until max_results collected (or exhausted).
            per_page = min(max_results, 100)
            token: str | None = None
            while len(reviews) < max_results:
                kwargs: dict[str, Any] = {"packageName": package_name, "maxResults": per_page}
                if translation_language:
                    kwargs["translationLanguage"] = translation_language
                if token:
                    kwargs["token"] = token
                result = self._execute(service.reviews().list(**kwargs))
                for review_data in result.get("reviews", []):
                    review = _parse_review(review_data)
                    if review is not None:
                        reviews.append(review)
                token = result.get("tokenPagination", {}).get("nextPageToken")
                if not token:
                    break

            return reviews[:max_results]

        except HttpError as e:
            self._logger.exception("Failed to fetch reviews", error=str(e))
            raise PlayStoreClientError(f"Failed to fetch reviews: {e.reason}") from e

    def get_review(
        self,
        package_name: str,
        review_id: str,
        translation_language: str | None = None,
    ) -> Review:
        """Get a single review by ID.

        Args:
            package_name: App package name.
            review_id: Review ID.
            translation_language: Optional language to translate the review to.

        Returns:
            The review.
        """
        self._logger.info("Fetching review", package_name=package_name, review_id=review_id)
        service = self._get_service()

        try:
            kwargs: dict[str, Any] = {"packageName": package_name, "reviewId": review_id}
            if translation_language:
                kwargs["translationLanguage"] = translation_language
            result = self._execute(service.reviews().get(**kwargs))

            review = _parse_review(result)
            if review is None:
                raise PlayStoreClientError(f"Review {review_id} has no user comment")
            return review

        except HttpError as e:
            self._logger.exception("Failed to fetch review", error=str(e))
            raise PlayStoreClientError(f"Failed to fetch review: {e.reason}") from e

    def reply_to_review(
        self,
        package_name: str,
        review_id: str,
        reply_text: str,
    ) -> ReviewReplyResult:
        """Reply to a review.

        Args:
            package_name: App package name.
            review_id: Review ID to reply to.
            reply_text: Reply text.

        Returns:
            Reply result.
        """
        self._logger.info(
            "Replying to review",
            package_name=package_name,
            review_id=review_id,
        )
        service = self._get_service()

        try:
            self._execute(
                service.reviews().reply(
                    packageName=package_name,
                    reviewId=review_id,
                    body={"replyText": reply_text},
                )
            )

            return ReviewReplyResult(
                success=True,
                review_id=review_id,
                message="Reply posted successfully",
            )

        except Exception as e:
            return self._fail_result(
                ReviewReplyResult,
                "Failed to reply",
                e,
                review_id=review_id,
            )

    # =========================================================================
    # Subscriptions API
    # =========================================================================

    def list_subscriptions(self, package_name: str) -> list[SubscriptionProduct]:
        """List subscription products for an app.

        Args:
            package_name: App package name.

        Returns:
            List of subscription products. ``status`` is always None: Google's
            API has no product-level status. Each base plan's ``state`` (DRAFT,
            ACTIVE or INACTIVE) says whether that plan is live.
        """
        self._logger.info("Listing subscriptions", package_name=package_name)
        service = self._get_service()

        try:
            subscriptions: list[SubscriptionProduct] = []
            page_token: str | None = None
            while True:
                kwargs: dict[str, Any] = {"packageName": package_name}
                if page_token:
                    kwargs["pageToken"] = page_token
                result = self._execute(service.monetization().subscriptions().list(**kwargs))
                subscriptions.extend(
                    SubscriptionProduct(
                        product_id=sub_data.get("productId", ""),
                        package_name=package_name,
                        base_plans=sub_data.get("basePlans", []),
                    )
                    for sub_data in result.get("subscriptions", [])
                )
                page_token = result.get("nextPageToken")
                if not page_token:
                    break

            return subscriptions

        except HttpError as e:
            self._logger.exception("Failed to list subscriptions", error=str(e))
            raise PlayStoreClientError(f"Failed to list subscriptions: {e.reason}") from e

    def get_subscription_purchase(
        self,
        package_name: str,
        subscription_id: str,
        token: str,
    ) -> SubscriptionPurchase:
        """Get subscription purchase status.

        Args:
            package_name: App package name.
            subscription_id: Subscription product ID.
            token: Purchase token.

        Returns:
            Subscription purchase details.
        """
        self._logger.info(
            "Getting subscription status",
            package_name=package_name,
            subscription_id=subscription_id,
        )
        service = self._get_service()

        try:
            # Use v2 API for subscriptions
            result = self._execute(
                service.purchases().subscriptionsv2().get(packageName=package_name, token=token)
            )

            line_items = result.get("lineItems", [])
            auto_renewing = any(
                item.get("productId") == subscription_id
                and item.get("autoRenewingPlan", {}).get("autoRenewEnabled", False)
                for item in line_items
            )

            # Expiry and order id are per line item; use the one for this
            # subscription. If no line item matches, the purchase isn't for this
            # subscription id, so leave both unset rather than reporting another
            # product's values (keeps them consistent with auto_renewing above).
            item: dict[str, Any] = next(
                (i for i in line_items if i.get("productId") == subscription_id), {}
            )

            return SubscriptionPurchase(
                package_name=package_name,
                subscription_id=subscription_id,
                purchase_token=token,
                order_id=item.get("latestSuccessfulOrderId"),
                etag=result.get("etag"),
                subscription_state=result.get("subscriptionState"),
                auto_renewing=auto_renewing,
                start_time=_parse_rfc3339(result.get("startTime")),
                expiry_time=_parse_rfc3339(item.get("expiryTime")),
            )

        except HttpError as e:
            self._logger.exception("Failed to get subscription status", error=str(e))
            raise PlayStoreClientError(f"Failed to get subscription status: {e.reason}") from e

    def list_voided_purchases(
        self,
        package_name: str,
        max_results: int = 100,
        start_time_millis: int | None = None,
        end_time_millis: int | None = None,
        include_subscriptions: bool = True,
        include_partial_refunds: bool = False,
    ) -> list[VoidedPurchase]:
        """List voided purchases.

        Args:
            package_name: App package name.
            max_results: Maximum results to return.
            start_time_millis: Only voids at or after this epoch-millisecond time. Google's
                API definition says it cannot be older than 30 days; the value is not
                clamped, so any error from Google surfaces as ``PlayStoreClientError``
                carrying Google's message. This filter and ``end_time_millis`` apply to
                when Google recorded the void, which can differ from the returned
                ``voided_time``.
            end_time_millis: Only voids at or before this epoch-millisecond time.
            include_subscriptions: Also return subscription voids (``type=1``). When False
                ``type`` is omitted and Google returns in-app product voids only.
                Subscription voids can share a ``purchase_token``, so identify a void by
                its ``order_id`` rather than the token.
            include_partial_refunds: Also return quantity-based partial refunds. One order
                can then appear in several rows (one per refund), so do not collapse rows
                on ``order_id`` alone; ``voided_quantity`` is None on the refund of the
                final remaining quantity.

        Returns:
            List of voided purchases.
        """
        self._logger.info("Listing voided purchases", package_name=package_name)
        service = self._get_service()

        try:
            voided: list[VoidedPurchase] = []
            query = _voided_purchases_query(
                package_name,
                max_results,
                start_time_millis,
                end_time_millis,
                include_subscriptions,
                include_partial_refunds,
            )
            # voidedpurchases.list paginates via tokenPagination.nextPageToken;
            # loop until max_results collected (or the results are exhausted).
            token: str | None = None
            while len(voided) < max_results:
                kwargs = {**query, "token": token} if token else query
                result = self._execute(service.purchases().voidedpurchases().list(**kwargs))
                voided.extend(
                    VoidedPurchase(
                        package_name=package_name,
                        purchase_token=purchase.get("purchaseToken", ""),
                        order_id=purchase.get("orderId"),
                        voided_reason=purchase.get("voidedReason"),
                        voided_source=purchase.get("voidedSource"),
                        voided_quantity=purchase.get("voidedQuantity"),
                        purchase_time=_millis_to_datetime(purchase.get("purchaseTimeMillis")),
                        voided_time=_millis_to_datetime(purchase.get("voidedTimeMillis")),
                    )
                    for purchase in result.get("voidedPurchases", [])
                )
                token = result.get("tokenPagination", {}).get("nextPageToken")
                if not token:
                    break

            return voided[:max_results]

        except HttpError as e:
            self._logger.exception("Failed to list voided purchases", error=str(e))
            raise PlayStoreClientError(f"Failed to list voided purchases: {e.reason}") from e

    def get_product_purchase(
        self,
        package_name: str,
        product_id: str,
        token: str,
    ) -> ProductPurchase:
        """Get the status of an in-app product purchase.

        Args:
            package_name: App package name.
            product_id: In-app product SKU.
            token: Purchase token.

        Returns:
            Product purchase details.
        """
        self._logger.info(
            "Getting product purchase", package_name=package_name, product_id=product_id
        )
        service = self._get_service()

        try:
            result = self._execute(
                service.purchases()
                .products()
                .get(packageName=package_name, productId=product_id, token=token)
            )

            return ProductPurchase(
                package_name=package_name,
                product_id=product_id,
                purchase_token=token,
                order_id=result.get("orderId"),
                purchase_state=result.get("purchaseState"),
                consumption_state=result.get("consumptionState"),
                acknowledgement_state=result.get("acknowledgementState"),
                purchase_time=_millis_to_datetime(result.get("purchaseTimeMillis")),
                purchase_type=result.get("purchaseType"),
                quantity=result.get("quantity"),
                region_code=result.get("regionCode"),
                developer_payload=result.get("developerPayload"),
            )

        except HttpError as e:
            self._logger.exception("Failed to get product purchase", error=str(e))
            raise PlayStoreClientError(f"Failed to get product purchase: {e.reason}") from e

    def acknowledge_product_purchase(
        self,
        package_name: str,
        product_id: str,
        token: str,
        developer_payload: str | None = None,
    ) -> ProductPurchaseActionResult:
        """Acknowledge an in-app product purchase.

        Args:
            package_name: App package name.
            product_id: In-app product SKU.
            token: Purchase token.
            developer_payload: Optional payload to attach to the purchase.

        Returns:
            Action result with success status.
        """
        self._logger.info(
            "Acknowledging product purchase", package_name=package_name, product_id=product_id
        )
        service = self._get_service()
        body = {"developerPayload": developer_payload} if developer_payload else {}

        try:
            self._execute(
                service.purchases()
                .products()
                .acknowledge(
                    packageName=package_name,
                    productId=product_id,
                    token=token,
                    body=body,
                )
            )

            return ProductPurchaseActionResult(
                success=True,
                package_name=package_name,
                product_id=product_id,
                purchase_token=token,
                action="acknowledge",
                message="Purchase acknowledged successfully",
            )

        except Exception as e:
            return self._fail_result(
                ProductPurchaseActionResult,
                "Failed to acknowledge product purchase",
                e,
                package_name=package_name,
                product_id=product_id,
                purchase_token=token,
                action="acknowledge",
            )

    def consume_product_purchase(
        self,
        package_name: str,
        product_id: str,
        token: str,
    ) -> ProductPurchaseActionResult:
        """Consume an in-app product purchase.

        Args:
            package_name: App package name.
            product_id: In-app product SKU.
            token: Purchase token.

        Returns:
            Action result with success status.
        """
        self._logger.info(
            "Consuming product purchase", package_name=package_name, product_id=product_id
        )
        service = self._get_service()

        try:
            self._execute(
                service.purchases()
                .products()
                .consume(
                    packageName=package_name,
                    productId=product_id,
                    token=token,
                )
            )

            return ProductPurchaseActionResult(
                success=True,
                package_name=package_name,
                product_id=product_id,
                purchase_token=token,
                action="consume",
                message="Purchase consumed successfully",
            )

        except Exception as e:
            return self._fail_result(
                ProductPurchaseActionResult,
                "Failed to consume product purchase",
                e,
                package_name=package_name,
                product_id=product_id,
                purchase_token=token,
                action="consume",
            )

    def refund_order(
        self,
        package_name: str,
        order_id: str,
        revoke: bool = False,
    ) -> OrderRefundResult:
        """Refund an order, optionally revoking the entitlement.

        Args:
            package_name: App package name.
            order_id: Order ID to refund.
            revoke: If True, also revoke the user's entitlement.

        Returns:
            Refund result with success status.
        """
        self._logger.info("Refunding order", package_name=package_name, order_id=order_id)
        service = self._get_service()

        try:
            self._execute(
                service.orders().refund(packageName=package_name, orderId=order_id, revoke=revoke)
            )

            message = "Order refunded successfully"
            if revoke:
                message += " and entitlement revoked"
            return OrderRefundResult(
                success=True,
                package_name=package_name,
                order_id=order_id,
                revoked=revoke,
                message=message,
            )

        except Exception as e:
            return self._fail_result(
                OrderRefundResult,
                "Failed to refund order",
                e,
                package_name=package_name,
                order_id=order_id,
                revoked=False,
            )

    def cancel_subscription_purchase(
        self,
        package_name: str,
        token: str,
        cancellation_type: str = "USER_REQUESTED_STOP_RENEWALS",
    ) -> SubscriptionActionResult:
        """Cancel a subscription purchase.

        Args:
            package_name: App package name.
            token: Purchase token.
            cancellation_type: One of USER_REQUESTED_STOP_RENEWALS,
                DEVELOPER_REQUESTED_STOP_PAYMENTS, CANCELLATION_TYPE_UNSPECIFIED.

        Returns:
            Action result with success status.
        """
        self._logger.info("Cancelling subscription purchase", package_name=package_name)
        service = self._get_service()

        try:
            self._execute(
                service.purchases()
                .subscriptionsv2()
                .cancel(
                    packageName=package_name,
                    token=token,
                    body={"cancellationContext": {"cancellationType": cancellation_type}},
                )
            )

            return SubscriptionActionResult(
                success=True,
                package_name=package_name,
                purchase_token=token,
                action="cancel",
                message="Subscription cancellation scheduled",
            )

        except Exception as e:
            return self._fail_result(
                SubscriptionActionResult,
                "Failed to cancel subscription",
                e,
                package_name=package_name,
                purchase_token=token,
                action="cancel",
            )

    def defer_subscription_purchase(
        self,
        package_name: str,
        token: str,
        defer_duration: str,
        etag: str,
    ) -> SubscriptionActionResult:
        """Defer a subscription purchase's next renewal.

        Args:
            package_name: App package name.
            token: Purchase token.
            defer_duration: Duration to defer, e.g. "604800s" (7 days).
            etag: Current etag of the subscription purchase.

        Returns:
            Action result with success status and new expiry details.
        """
        self._logger.info("Deferring subscription purchase", package_name=package_name)
        service = self._get_service()

        try:
            result = self._execute(
                service.purchases()
                .subscriptionsv2()
                .defer(
                    packageName=package_name,
                    token=token,
                    body={"deferralContext": {"deferDuration": defer_duration, "etag": etag}},
                )
            )

            return SubscriptionActionResult(
                success=True,
                package_name=package_name,
                purchase_token=token,
                action="defer",
                message="Subscription deferred",
                details={"itemExpiryTimeDetails": result.get("itemExpiryTimeDetails", [])},
            )

        except Exception as e:
            return self._fail_result(
                SubscriptionActionResult,
                "Failed to defer subscription",
                e,
                package_name=package_name,
                purchase_token=token,
                action="defer",
            )

    def revoke_subscription_purchase(
        self,
        package_name: str,
        token: str,
        refund_type: str = "full",
    ) -> SubscriptionActionResult:
        """Revoke (refund) a subscription purchase.

        Args:
            package_name: App package name.
            token: Purchase token.
            refund_type: "full" or "prorated".

        Returns:
            Action result with success status.
        """
        self._logger.info(
            "Revoking subscription purchase", package_name=package_name, refund_type=refund_type
        )
        if refund_type not in _REVOCATION_CONTEXTS:
            return SubscriptionActionResult(
                success=False,
                package_name=package_name,
                purchase_token=token,
                action="revoke",
                message=(
                    f"Invalid refund_type '{refund_type}'; must be one of: "
                    f"{', '.join(sorted(_REVOCATION_CONTEXTS))}"
                ),
                error="InvalidRefundType",
            )
        service = self._get_service()

        try:
            self._execute(
                service.purchases()
                .subscriptionsv2()
                .revoke(
                    packageName=package_name,
                    token=token,
                    body={"revocationContext": _REVOCATION_CONTEXTS[refund_type]},
                )
            )

            return SubscriptionActionResult(
                success=True,
                package_name=package_name,
                purchase_token=token,
                action="revoke",
                message=f"Subscription revoked ({refund_type} refund)",
            )

        except Exception as e:
            return self._fail_result(
                SubscriptionActionResult,
                "Failed to revoke subscription",
                e,
                package_name=package_name,
                purchase_token=token,
                action="revoke",
            )

    def get_product_purchase_v2(
        self,
        package_name: str,
        token: str,
    ) -> ProductPurchaseV2:
        """Get the status of an in-app product purchase (v2 API).

        Args:
            package_name: App package name.
            token: Purchase token (identifies the purchase; no product ID needed).

        Returns:
            Product purchase (v2) details.
        """
        self._logger.info("Getting product purchase (v2)", package_name=package_name)
        service = self._get_service()

        try:
            result = self._execute(
                service.purchases()
                .productsv2()
                .getproductpurchasev2(packageName=package_name, token=token)
            )

            return ProductPurchaseV2(
                package_name=package_name,
                purchase_token=token,
                order_id=result.get("orderId"),
                acknowledgement_state=result.get("acknowledgementState"),
                purchase_completion_time=result.get("purchaseCompletionTime"),
                region_code=result.get("regionCode"),
                product_line_items=result.get("productLineItem", []),
                obfuscated_external_account_id=result.get("obfuscatedExternalAccountId"),
                obfuscated_external_profile_id=result.get("obfuscatedExternalProfileId"),
                test_purchase="testPurchaseContext" in result,
            )

        except HttpError as e:
            self._logger.exception("Failed to get product purchase (v2)", error=str(e))
            raise PlayStoreClientError(f"Failed to get product purchase: {e.reason}") from e

    # =========================================================================
    # Batch Operations
    # =========================================================================

    def batch_deploy(
        self,
        package_name: str,
        file_path: str,
        tracks: list[str],
        release_notes: str | dict[str, str] | None = None,
        rollout_percentages: dict[str, float] | None = None,
    ) -> BatchDeploymentResult:
        """Deploy to multiple tracks in a single operation.

        Args:
            package_name: App package name.
            file_path: Path to APK or AAB file.
            tracks: List of tracks to deploy to (e.g., ["internal", "alpha"]).
            release_notes: Release notes (string or dict for multi-language).
            rollout_percentages: Optional dict mapping track to rollout percentage.

        Returns:
            Batch deployment result with individual results.
        """
        self._logger.info(
            "Starting batch deployment",
            package_name=package_name,
            tracks=tracks,
        )

        results: list[DeploymentResult] = []
        successful = 0
        failed = 0

        for track in tracks:
            rollout = 100.0
            if rollout_percentages and track in rollout_percentages:
                rollout = rollout_percentages[track]

            result = self.deploy_app(
                package_name=package_name,
                track=track,
                file_path=file_path,
                release_notes=release_notes,
                rollout_percentage=rollout,
            )

            results.append(result)
            if result.success:
                successful += 1
            else:
                failed += 1

        all_success = failed == 0
        message = f"Deployed to {successful}/{len(tracks)} tracks successfully"
        if failed > 0:
            message += f" ({failed} failed)"

        return BatchDeploymentResult(
            success=all_success,
            results=results,
            successful_count=successful,
            failed_count=failed,
            message=message,
        )

    # =========================================================================
    # In-App Products API
    # =========================================================================

    def list_in_app_products(self, package_name: str) -> list[InAppProduct]:
        """List in-app products for an app.

        Args:
            package_name: App package name.

        Returns:
            List of in-app products.
        """
        self._logger.info("Listing in-app products", package_name=package_name)
        service = self._get_service()

        try:
            products: list[InAppProduct] = []
            # inappproducts.list paginates via tokenPagination.nextPageToken
            # (the older shape), not a top-level nextPageToken.
            token: str | None = None
            while True:
                kwargs: dict[str, Any] = {"packageName": package_name}
                if token:
                    kwargs["token"] = token
                result = self._execute(service.inappproducts().list(**kwargs))
                products.extend(
                    self._parse_in_app_product(package_name, product_data)
                    for product_data in result.get("inappproduct", [])
                )
                token = result.get("tokenPagination", {}).get("nextPageToken")
                if not token:
                    break

            return products

        except HttpError as e:
            self._logger.exception("Failed to list in-app products", error=str(e))
            raise PlayStoreClientError(
                _with_legacy_iap_hint(f"Failed to list in-app products: {e.reason}")
            ) from e

    def get_in_app_product(self, package_name: str, sku: str) -> InAppProduct:
        """Get details of a specific in-app product.

        Args:
            package_name: App package name.
            sku: Product SKU.

        Returns:
            In-app product details.
        """
        self._logger.info("Getting in-app product", package_name=package_name, sku=sku)
        service = self._get_service()

        try:
            product_data = self._execute(
                service.inappproducts().get(packageName=package_name, sku=sku)
            )
            return self._parse_in_app_product(package_name, product_data)

        except HttpError as e:
            self._logger.exception("Failed to get in-app product", error=str(e))
            raise PlayStoreClientError(
                _with_legacy_iap_hint(f"Failed to get in-app product: {e.reason}")
            ) from e

    @staticmethod
    def _parse_in_app_product(package_name: str, product_data: dict[str, Any]) -> InAppProduct:
        """Parse an InappProduct API resource into an InAppProduct model."""
        # Get default price if available
        default_price = None
        if "defaultPrice" in product_data:
            default_price = product_data["defaultPrice"]

        # Get localized listings
        listings = product_data.get("listings", {})
        default_listing = listings.get(product_data.get("defaultLanguage", "en-US"), {})

        return InAppProduct(
            sku=product_data.get("sku", ""),
            package_name=package_name,
            product_type=product_data.get("purchaseType", "managedProduct"),
            status=product_data.get("status"),
            default_language=product_data.get("defaultLanguage"),
            title=default_listing.get("title"),
            description=default_listing.get("description"),
            default_price=default_price,
        )

    def create_in_app_product(self, package_name: str, product: dict[str, Any]) -> InAppProduct:
        """Create a new in-app product.

        Args:
            package_name: App package name.
            product: In-app product body (InAppProduct resource).

        Returns:
            The created in-app product.
        """
        self._logger.info("Creating in-app product", package_name=package_name)
        service = self._get_service()

        try:
            result = self._execute(
                service.inappproducts().insert(packageName=package_name, body=product)
            )
            return self._parse_in_app_product(package_name, result)

        except HttpError as e:
            self._logger.exception("Failed to create in-app product", error=str(e))
            raise PlayStoreClientError(
                _with_legacy_iap_hint(f"Failed to create in-app product: {e.reason}")
            ) from e

    def update_in_app_product(
        self,
        package_name: str,
        sku: str,
        product: dict[str, Any],
        auto_convert_missing_prices: bool = False,
    ) -> InAppProduct:
        """Update (replace) an existing in-app product.

        Args:
            package_name: App package name.
            sku: Product SKU.
            product: In-app product body (InAppProduct resource).
            auto_convert_missing_prices: If True, auto-convert prices for regions
                without a specified price based on the default price.

        Returns:
            The updated in-app product.
        """
        self._logger.info("Updating in-app product", package_name=package_name, sku=sku)
        service = self._get_service()

        try:
            result = self._execute(
                service.inappproducts().update(
                    packageName=package_name,
                    sku=sku,
                    autoConvertMissingPrices=auto_convert_missing_prices,
                    body=product,
                )
            )
            return self._parse_in_app_product(package_name, result)

        except HttpError as e:
            self._logger.exception("Failed to update in-app product", error=str(e))
            raise PlayStoreClientError(
                _with_legacy_iap_hint(f"Failed to update in-app product: {e.reason}")
            ) from e

    def patch_in_app_product(
        self, package_name: str, sku: str, product: dict[str, Any]
    ) -> InAppProduct:
        """Partially update an existing in-app product.

        Args:
            package_name: App package name.
            sku: Product SKU.
            product: Partial in-app product body (InAppProduct resource).

        Returns:
            The patched in-app product.
        """
        self._logger.info("Patching in-app product", package_name=package_name, sku=sku)
        service = self._get_service()

        try:
            result = self._execute(
                service.inappproducts().patch(packageName=package_name, sku=sku, body=product)
            )
            return self._parse_in_app_product(package_name, result)

        except HttpError as e:
            self._logger.exception("Failed to patch in-app product", error=str(e))
            raise PlayStoreClientError(
                _with_legacy_iap_hint(f"Failed to patch in-app product: {e.reason}")
            ) from e

    def delete_in_app_product(self, package_name: str, sku: str) -> InAppProductActionResult:
        """Delete an in-app product.

        Args:
            package_name: App package name.
            sku: Product SKU.

        Returns:
            Action result with success status.
        """
        self._logger.info("Deleting in-app product", package_name=package_name, sku=sku)
        service = self._get_service()

        try:
            self._execute(service.inappproducts().delete(packageName=package_name, sku=sku))

            return InAppProductActionResult(
                success=True,
                package_name=package_name,
                sku=sku,
                message=f"In-app product {sku} deleted successfully",
            )

        except Exception as e:
            result = self._fail_result(
                InAppProductActionResult,
                "Failed to delete in-app product",
                e,
                package_name=package_name,
                sku=sku,
            )
            result.message = _with_legacy_iap_hint(result.message)
            return result

    def batch_get_in_app_products(self, package_name: str, skus: list[str]) -> list[InAppProduct]:
        """Get details for multiple in-app products.

        Args:
            package_name: App package name.
            skus: List of product SKUs to retrieve.

        Returns:
            List of in-app products, in the same order as the request.
        """
        self._logger.info(
            "Batch getting in-app products", package_name=package_name, count=len(skus)
        )
        service = self._get_service()

        try:
            result = self._execute(
                service.inappproducts().batchGet(packageName=package_name, sku=skus)
            )

            return [
                self._parse_in_app_product(package_name, product_data)
                for product_data in result.get("inappproduct", [])
            ]

        except HttpError as e:
            self._logger.exception("Failed to batch get in-app products", error=str(e))
            raise PlayStoreClientError(
                _with_legacy_iap_hint(f"Failed to batch get in-app products: {e.reason}")
            ) from e

    def batch_delete_in_app_products(
        self, package_name: str, skus: list[str]
    ) -> InAppProductActionResult:
        """Delete multiple in-app products in a single operation.

        Args:
            package_name: App package name.
            skus: List of product SKUs to delete.

        Returns:
            Action result with success status.
        """
        self._logger.info(
            "Batch deleting in-app products", package_name=package_name, count=len(skus)
        )
        service = self._get_service()

        try:
            self._execute(
                service.inappproducts().batchDelete(
                    packageName=package_name,
                    body={"requests": [{"packageName": package_name, "sku": s} for s in skus]},
                )
            )

            return InAppProductActionResult(
                success=True,
                package_name=package_name,
                sku=None,
                message=f"Deleted {len(skus)} in-app product(s) successfully",
            )

        except Exception as e:
            result = self._fail_result(
                InAppProductActionResult,
                "Failed to batch delete in-app products",
                e,
                package_name=package_name,
                sku=None,
            )
            result.message = _with_legacy_iap_hint(result.message)
            return result

    # =========================================================================
    # One-Time Product Catalog API
    # =========================================================================

    @staticmethod
    def _parse_one_time_product(package_name: str, data: dict[str, Any]) -> OneTimeProduct:
        """Parse a OneTimeProduct API resource into a OneTimeProduct model."""
        return OneTimeProduct(
            product_id=data.get("productId", ""),
            package_name=package_name,
            listings=data.get("listings", []),
            purchase_options=data.get("purchaseOptions", []),
            offer_tags=data.get("offerTags", []),
            restricted_payment_countries=data.get("restrictedPaymentCountries"),
        )

    def get_one_time_product(self, package_name: str, product_id: str) -> OneTimeProduct:
        """Get details of a specific one-time product.

        Args:
            package_name: App package name.
            product_id: One-time product ID.

        Returns:
            One-time product details.
        """
        self._logger.info(
            "Getting one-time product", package_name=package_name, product_id=product_id
        )
        service = self._get_service()

        try:
            data = self._execute(
                service.monetization()
                .onetimeproducts()
                .get(packageName=package_name, productId=product_id)
            )
            return self._parse_one_time_product(package_name, data)

        except HttpError as e:
            self._logger.exception("Failed to get one-time product", error=str(e))
            raise PlayStoreClientError(f"Failed to get one-time product: {e.reason}") from e

    def list_one_time_products(self, package_name: str) -> list[OneTimeProduct]:
        """List one-time products for an app.

        Args:
            package_name: App package name.

        Returns:
            List of one-time products.
        """
        self._logger.info("Listing one-time products", package_name=package_name)
        service = self._get_service()

        try:
            products: list[OneTimeProduct] = []
            page_token: str | None = None
            while True:
                kwargs: dict[str, Any] = {"packageName": package_name}
                if page_token:
                    kwargs["pageToken"] = page_token
                result = self._execute(service.monetization().onetimeproducts().list(**kwargs))
                products.extend(
                    self._parse_one_time_product(package_name, data)
                    for data in result.get("oneTimeProducts", [])
                )
                page_token = result.get("nextPageToken")
                if not page_token:
                    break

            return products

        except HttpError as e:
            self._logger.exception("Failed to list one-time products", error=str(e))
            raise PlayStoreClientError(f"Failed to list one-time products: {e.reason}") from e

    def batch_get_one_time_products(
        self, package_name: str, product_ids: list[str]
    ) -> list[OneTimeProduct]:
        """Get details for multiple one-time products.

        Args:
            package_name: App package name.
            product_ids: List of one-time product IDs to retrieve.

        Returns:
            List of one-time products.
        """
        self._logger.info(
            "Batch getting one-time products", package_name=package_name, count=len(product_ids)
        )
        service = self._get_service()

        try:
            result = self._execute(
                service.monetization()
                .onetimeproducts()
                .batchGet(packageName=package_name, productIds=product_ids)
            )

            return [
                self._parse_one_time_product(package_name, data)
                for data in result.get("oneTimeProducts", [])
            ]

        except HttpError as e:
            self._logger.exception("Failed to batch get one-time products", error=str(e))
            raise PlayStoreClientError(f"Failed to batch get one-time products: {e.reason}") from e

    def patch_one_time_product(
        self,
        package_name: str,
        product_id: str,
        product: dict[str, Any],
        update_mask: str,
        regions_version: str = DEFAULT_REGIONS_VERSION,
    ) -> OneTimeProduct:
        """Create or update a one-time product (patch is create-or-update).

        Args:
            package_name: App package name.
            product_id: One-time product ID.
            product: Partial OneTimeProduct resource body.
            update_mask: Comma-separated list of fields to update.
            regions_version: Version of available regions to use for regional prices.

        Returns:
            The patched one-time product.
        """
        self._logger.info(
            "Patching one-time product", package_name=package_name, product_id=product_id
        )
        service = self._get_service()

        try:
            result = self._execute(
                service.monetization()
                .onetimeproducts()
                .patch(
                    packageName=package_name,
                    productId=product_id,
                    updateMask=update_mask,
                    regionsVersion_version=regions_version,
                    body=product,
                )
            )
            return self._parse_one_time_product(package_name, result)

        except HttpError as e:
            self._logger.exception("Failed to patch one-time product", error=str(e))
            raise PlayStoreClientError(f"Failed to patch one-time product: {e.reason}") from e

    def delete_one_time_product(
        self, package_name: str, product_id: str
    ) -> OneTimeProductActionResult:
        """Delete a one-time product.

        Args:
            package_name: App package name.
            product_id: One-time product ID.

        Returns:
            Action result with success status.
        """
        self._logger.info(
            "Deleting one-time product", package_name=package_name, product_id=product_id
        )
        service = self._get_service()

        try:
            self._execute(
                service.monetization()
                .onetimeproducts()
                .delete(packageName=package_name, productId=product_id)
            )

            return OneTimeProductActionResult(
                success=True,
                package_name=package_name,
                product_id=product_id,
                message=f"One-time product {product_id} deleted successfully",
            )

        except Exception as e:
            return self._fail_result(
                OneTimeProductActionResult,
                "Failed to delete one-time product",
                e,
                package_name=package_name,
                product_id=product_id,
            )

    def batch_update_one_time_products(
        self, package_name: str, requests: list[dict[str, Any]]
    ) -> list[OneTimeProduct]:
        """Update multiple one-time products in a single operation.

        Args:
            package_name: App package name.
            requests: List of UpdateOneTimeProductRequest bodies.

        Returns:
            List of updated one-time products.
        """
        self._logger.info(
            "Batch updating one-time products", package_name=package_name, count=len(requests)
        )
        service = self._get_service()

        try:
            result = self._execute(
                service.monetization()
                .onetimeproducts()
                .batchUpdate(packageName=package_name, body={"requests": requests})
            )

            return [
                self._parse_one_time_product(package_name, data)
                for data in result.get("oneTimeProducts", [])
            ]

        except HttpError as e:
            self._logger.exception("Failed to batch update one-time products", error=str(e))
            raise PlayStoreClientError(
                f"Failed to batch update one-time products: {e.reason}"
            ) from e

    def batch_delete_one_time_products(
        self, package_name: str, requests: list[dict[str, Any]]
    ) -> OneTimeProductActionResult:
        """Delete multiple one-time products in a single operation.

        Args:
            package_name: App package name.
            requests: List of DeleteOneTimeProductRequest bodies.

        Returns:
            Action result with success status.
        """
        self._logger.info(
            "Batch deleting one-time products", package_name=package_name, count=len(requests)
        )
        service = self._get_service()

        try:
            self._execute(
                service.monetization()
                .onetimeproducts()
                .batchDelete(packageName=package_name, body={"requests": requests})
            )

            return OneTimeProductActionResult(
                success=True,
                package_name=package_name,
                product_id=None,
                message=f"Deleted {len(requests)} one-time product(s) successfully",
            )

        except Exception as e:
            return self._fail_result(
                OneTimeProductActionResult,
                "Failed to batch delete one-time products",
                e,
                package_name=package_name,
                product_id=None,
            )

    # =========================================================================
    # One-Time Product Purchase Options API
    # =========================================================================

    def batch_delete_purchase_options(
        self, package_name: str, product_id: str, requests: list[dict[str, Any]]
    ) -> OneTimeProductActionResult:
        """Delete multiple purchase options from a one-time product in a single operation.

        Args:
            package_name: App package name.
            product_id: Parent one-time product ID.
            requests: List of DeletePurchaseOptionRequest bodies.

        Returns:
            Action result with success status.
        """
        self._logger.info(
            "Batch deleting purchase options",
            package_name=package_name,
            product_id=product_id,
            count=len(requests),
        )
        service = self._get_service()

        try:
            self._execute(
                service.monetization()
                .onetimeproducts()
                .purchaseOptions()
                .batchDelete(
                    packageName=package_name,
                    productId=product_id,
                    body={"requests": requests},
                )
            )

            return OneTimeProductActionResult(
                success=True,
                package_name=package_name,
                product_id=product_id,
                message=f"Deleted {len(requests)} purchase option(s) successfully",
            )

        except Exception as e:
            return self._fail_result(
                OneTimeProductActionResult,
                "Failed to batch delete purchase options",
                e,
                package_name=package_name,
                product_id=product_id,
            )

    def batch_update_purchase_option_states(
        self, package_name: str, product_id: str, requests: list[dict[str, Any]]
    ) -> list[OneTimeProduct]:
        """Activate or deactivate multiple purchase options in a single operation.

        Args:
            package_name: App package name.
            product_id: Parent one-time product ID.
            requests: List of UpdatePurchaseOptionStateRequest bodies (each with a
                nested activatePurchaseOptionRequest or deactivatePurchaseOptionRequest).

        Returns:
            The updated one-time products, one per request in order.
        """
        self._logger.info(
            "Batch updating purchase option states",
            package_name=package_name,
            product_id=product_id,
            count=len(requests),
        )
        service = self._get_service()

        try:
            result = self._execute(
                service.monetization()
                .onetimeproducts()
                .purchaseOptions()
                .batchUpdateStates(
                    packageName=package_name,
                    productId=product_id,
                    body={"requests": requests},
                )
            )

            return [
                self._parse_one_time_product(package_name, data)
                for data in result.get("oneTimeProducts", [])
            ]

        except HttpError as e:
            self._logger.exception("Failed to batch update purchase option states", error=str(e))
            raise PlayStoreClientError(
                f"Failed to batch update purchase option states: {e.reason}"
            ) from e

    # =========================================================================
    # One-Time Product Purchase Option Offers API
    # =========================================================================

    @staticmethod
    def _parse_one_time_product_offer(data: dict[str, Any]) -> OneTimeProductOffer:
        """Parse a OneTimeProductOffer API resource into a OneTimeProductOffer model."""
        return OneTimeProductOffer(
            package_name=data.get("packageName", ""),
            product_id=data.get("productId", ""),
            purchase_option_id=data.get("purchaseOptionId", ""),
            offer_id=data.get("offerId", ""),
            state=data.get("state"),
            offer_tags=[
                tag["tag"] for tag in data.get("offerTags", []) if tag.get("tag") is not None
            ],
            regions_version=data.get("regionsVersion", {}).get("version"),
        )

    def list_purchase_option_offers(
        self, package_name: str, product_id: str, purchase_option_id: str
    ) -> list[OneTimeProductOffer]:
        """List all offers for a one-time product purchase option.

        Args:
            package_name: App package name.
            product_id: Parent one-time product ID ('-' wildcard allowed).
            purchase_option_id: Parent purchase option ID ('-' wildcard allowed).

        Returns:
            List of one-time product offers.
        """
        self._logger.info(
            "Listing purchase option offers",
            package_name=package_name,
            product_id=product_id,
            purchase_option_id=purchase_option_id,
        )
        service = self._get_service()

        try:
            offers: list[OneTimeProductOffer] = []
            page_token: str | None = None
            while True:
                kwargs: dict[str, Any] = {
                    "packageName": package_name,
                    "productId": product_id,
                    "purchaseOptionId": purchase_option_id,
                }
                if page_token:
                    kwargs["pageToken"] = page_token
                result = self._execute(
                    service.monetization()
                    .onetimeproducts()
                    .purchaseOptions()
                    .offers()
                    .list(**kwargs)
                )
                offers.extend(
                    self._parse_one_time_product_offer(offer)
                    for offer in result.get("oneTimeProductOffers", [])
                )
                page_token = result.get("nextPageToken")
                if not page_token:
                    break

            return offers

        except HttpError as e:
            self._logger.exception("Failed to list purchase option offers", error=str(e))
            raise PlayStoreClientError(f"Failed to list purchase option offers: {e.reason}") from e

    def batch_get_purchase_option_offers(
        self,
        package_name: str,
        product_id: str,
        purchase_option_id: str,
        requests: list[dict[str, Any]],
    ) -> list[OneTimeProductOffer]:
        """Get details for multiple one-time product offers in a single operation.

        Args:
            package_name: App package name.
            product_id: Parent one-time product ID ('-' wildcard allowed).
            purchase_option_id: Parent purchase option ID ('-' wildcard allowed).
            requests: List of GetOneTimeProductOfferRequest bodies.

        Returns:
            List of one-time product offers.
        """
        self._logger.info(
            "Batch getting purchase option offers",
            package_name=package_name,
            product_id=product_id,
            purchase_option_id=purchase_option_id,
            count=len(requests),
        )
        service = self._get_service()

        try:
            result = self._execute(
                service.monetization()
                .onetimeproducts()
                .purchaseOptions()
                .offers()
                .batchGet(
                    packageName=package_name,
                    productId=product_id,
                    purchaseOptionId=purchase_option_id,
                    body={"requests": requests},
                )
            )
            return [
                self._parse_one_time_product_offer(offer)
                for offer in result.get("oneTimeProductOffers", [])
            ]

        except HttpError as e:
            self._logger.exception("Failed to batch get purchase option offers", error=str(e))
            raise PlayStoreClientError(
                f"Failed to batch get purchase option offers: {e.reason}"
            ) from e

    def activate_purchase_option_offer(
        self, package_name: str, product_id: str, purchase_option_id: str, offer_id: str
    ) -> OneTimeProductOffer:
        """Activate a one-time product offer.

        Args:
            package_name: App package name.
            product_id: Parent one-time product ID.
            purchase_option_id: Parent purchase option ID.
            offer_id: One-time product offer ID to activate.

        Returns:
            The updated one-time product offer.
        """
        self._logger.info(
            "Activating purchase option offer",
            package_name=package_name,
            product_id=product_id,
            purchase_option_id=purchase_option_id,
            offer_id=offer_id,
        )
        service = self._get_service()

        try:
            result = self._execute(
                service.monetization()
                .onetimeproducts()
                .purchaseOptions()
                .offers()
                .activate(
                    packageName=package_name,
                    productId=product_id,
                    purchaseOptionId=purchase_option_id,
                    offerId=offer_id,
                    body={
                        "packageName": package_name,
                        "productId": product_id,
                        "purchaseOptionId": purchase_option_id,
                        "offerId": offer_id,
                    },
                )
            )
            return self._parse_one_time_product_offer(result)

        except HttpError as e:
            self._logger.exception("Failed to activate purchase option offer", error=str(e))
            raise PlayStoreClientError(
                f"Failed to activate purchase option offer: {e.reason}"
            ) from e

    def deactivate_purchase_option_offer(
        self, package_name: str, product_id: str, purchase_option_id: str, offer_id: str
    ) -> OneTimeProductOffer:
        """Deactivate a one-time product offer.

        Args:
            package_name: App package name.
            product_id: Parent one-time product ID.
            purchase_option_id: Parent purchase option ID.
            offer_id: One-time product offer ID to deactivate.

        Returns:
            The updated one-time product offer.
        """
        self._logger.info(
            "Deactivating purchase option offer",
            package_name=package_name,
            product_id=product_id,
            purchase_option_id=purchase_option_id,
            offer_id=offer_id,
        )
        service = self._get_service()

        try:
            result = self._execute(
                service.monetization()
                .onetimeproducts()
                .purchaseOptions()
                .offers()
                .deactivate(
                    packageName=package_name,
                    productId=product_id,
                    purchaseOptionId=purchase_option_id,
                    offerId=offer_id,
                    body={
                        "packageName": package_name,
                        "productId": product_id,
                        "purchaseOptionId": purchase_option_id,
                        "offerId": offer_id,
                    },
                )
            )
            return self._parse_one_time_product_offer(result)

        except HttpError as e:
            self._logger.exception("Failed to deactivate purchase option offer", error=str(e))
            raise PlayStoreClientError(
                f"Failed to deactivate purchase option offer: {e.reason}"
            ) from e

    def cancel_purchase_option_offer(
        self, package_name: str, product_id: str, purchase_option_id: str, offer_id: str
    ) -> OneTimeProductOffer:
        """Cancel a one-time product offer (e.g. a pre-order offer).

        Args:
            package_name: App package name.
            product_id: Parent one-time product ID.
            purchase_option_id: Parent purchase option ID.
            offer_id: One-time product offer ID to cancel.

        Returns:
            The updated one-time product offer.
        """
        self._logger.info(
            "Cancelling purchase option offer",
            package_name=package_name,
            product_id=product_id,
            purchase_option_id=purchase_option_id,
            offer_id=offer_id,
        )
        service = self._get_service()

        try:
            result = self._execute(
                service.monetization()
                .onetimeproducts()
                .purchaseOptions()
                .offers()
                .cancel(
                    packageName=package_name,
                    productId=product_id,
                    purchaseOptionId=purchase_option_id,
                    offerId=offer_id,
                    body={
                        "packageName": package_name,
                        "productId": product_id,
                        "purchaseOptionId": purchase_option_id,
                        "offerId": offer_id,
                    },
                )
            )
            return self._parse_one_time_product_offer(result)

        except HttpError as e:
            self._logger.exception("Failed to cancel purchase option offer", error=str(e))
            raise PlayStoreClientError(f"Failed to cancel purchase option offer: {e.reason}") from e

    def batch_update_purchase_option_offers(
        self,
        package_name: str,
        product_id: str,
        purchase_option_id: str,
        requests: list[dict[str, Any]],
    ) -> list[OneTimeProductOffer]:
        """Create or update multiple one-time product offers in a single operation.

        Args:
            package_name: App package name.
            product_id: Parent one-time product ID ('-' wildcard allowed).
            purchase_option_id: Parent purchase option ID ('-' wildcard allowed).
            requests: List of UpdateOneTimeProductOfferRequest bodies.

        Returns:
            List of updated one-time product offers.
        """
        self._logger.info(
            "Batch updating purchase option offers",
            package_name=package_name,
            product_id=product_id,
            purchase_option_id=purchase_option_id,
            count=len(requests),
        )
        service = self._get_service()

        try:
            result = self._execute(
                service.monetization()
                .onetimeproducts()
                .purchaseOptions()
                .offers()
                .batchUpdate(
                    packageName=package_name,
                    productId=product_id,
                    purchaseOptionId=purchase_option_id,
                    body={"requests": requests},
                )
            )
            return [
                self._parse_one_time_product_offer(offer)
                for offer in result.get("oneTimeProductOffers", [])
            ]

        except HttpError as e:
            self._logger.exception("Failed to batch update purchase option offers", error=str(e))
            raise PlayStoreClientError(
                f"Failed to batch update purchase option offers: {e.reason}"
            ) from e

    def batch_update_purchase_option_offer_states(
        self,
        package_name: str,
        product_id: str,
        purchase_option_id: str,
        requests: list[dict[str, Any]],
    ) -> list[OneTimeProductOffer]:
        """Activate, deactivate or cancel multiple one-time product offers at once.

        Args:
            package_name: App package name.
            product_id: Parent one-time product ID ('-' wildcard allowed).
            purchase_option_id: Parent purchase option ID ('-' wildcard allowed).
            requests: List of UpdateOneTimeProductOfferStateRequest bodies (each with a
                nested activate/deactivate/cancel one-time product offer request).

        Returns:
            The updated one-time product offers, one per request in order.
        """
        self._logger.info(
            "Batch updating purchase option offer states",
            package_name=package_name,
            product_id=product_id,
            purchase_option_id=purchase_option_id,
            count=len(requests),
        )
        service = self._get_service()

        try:
            result = self._execute(
                service.monetization()
                .onetimeproducts()
                .purchaseOptions()
                .offers()
                .batchUpdateStates(
                    packageName=package_name,
                    productId=product_id,
                    purchaseOptionId=purchase_option_id,
                    body={"requests": requests},
                )
            )
            return [
                self._parse_one_time_product_offer(offer)
                for offer in result.get("oneTimeProductOffers", [])
            ]

        except HttpError as e:
            self._logger.exception(
                "Failed to batch update purchase option offer states", error=str(e)
            )
            raise PlayStoreClientError(
                f"Failed to batch update purchase option offer states: {e.reason}"
            ) from e

    def batch_delete_purchase_option_offers(
        self,
        package_name: str,
        product_id: str,
        purchase_option_id: str,
        requests: list[dict[str, Any]],
    ) -> OneTimeProductActionResult:
        """Delete multiple one-time product offers in a single operation.

        Args:
            package_name: App package name.
            product_id: Parent one-time product ID ('-' wildcard allowed).
            purchase_option_id: Parent purchase option ID ('-' wildcard allowed).
            requests: List of DeleteOneTimeProductOfferRequest bodies.

        Returns:
            Action result with success status.
        """
        self._logger.info(
            "Batch deleting purchase option offers",
            package_name=package_name,
            product_id=product_id,
            purchase_option_id=purchase_option_id,
            count=len(requests),
        )
        service = self._get_service()

        try:
            self._execute(
                service.monetization()
                .onetimeproducts()
                .purchaseOptions()
                .offers()
                .batchDelete(
                    packageName=package_name,
                    productId=product_id,
                    purchaseOptionId=purchase_option_id,
                    body={"requests": requests},
                )
            )

            return OneTimeProductActionResult(
                success=True,
                package_name=package_name,
                product_id=product_id,
                message=f"Deleted {len(requests)} one-time product offer(s) successfully",
            )

        except Exception as e:
            return self._fail_result(
                OneTimeProductActionResult,
                "Failed to batch delete purchase option offers",
                e,
                package_name=package_name,
                product_id=product_id,
            )

    # =========================================================================
    # Subscription Catalog API
    # =========================================================================

    @staticmethod
    def _parse_subscription(package_name: str, data: dict[str, Any]) -> SubscriptionProduct:
        """Parse a Subscription API resource into a SubscriptionProduct model.

        ``status`` is always None: the Subscription resource has no status field.
        Each base plan carries its own ``state`` instead.
        """
        return SubscriptionProduct(
            product_id=data.get("productId", ""),
            package_name=package_name,
            status=None,
            base_plans=data.get("basePlans", []),
        )

    def get_subscription(self, package_name: str, product_id: str) -> SubscriptionProduct:
        """Get details of a specific subscription product.

        Args:
            package_name: App package name.
            product_id: Subscription product ID.

        Returns:
            Subscription product details. ``status`` is always None: Google's
            API has no product-level status. Each base plan's ``state`` (DRAFT,
            ACTIVE or INACTIVE) says whether that plan is live.
        """
        self._logger.info("Getting subscription", package_name=package_name, product_id=product_id)
        service = self._get_service()

        try:
            data = self._execute(
                service.monetization()
                .subscriptions()
                .get(packageName=package_name, productId=product_id)
            )
            return self._parse_subscription(package_name, data)

        except HttpError as e:
            self._logger.exception("Failed to get subscription", error=str(e))
            raise PlayStoreClientError(f"Failed to get subscription: {e.reason}") from e

    def create_subscription(
        self,
        package_name: str,
        product_id: str,
        subscription: dict[str, Any],
        regions_version: str = DEFAULT_REGIONS_VERSION,
    ) -> SubscriptionProduct:
        """Create a new subscription product.

        Args:
            package_name: App package name.
            product_id: Subscription product ID (query param).
            subscription: Subscription resource body.
            regions_version: Version of available regions to use for regional prices.

        Returns:
            The created subscription product.
        """
        self._logger.info("Creating subscription", package_name=package_name, product_id=product_id)
        service = self._get_service()

        try:
            result = self._execute(
                service.monetization()
                .subscriptions()
                .create(
                    packageName=package_name,
                    productId=product_id,
                    regionsVersion_version=regions_version,
                    body=subscription,
                )
            )
            return self._parse_subscription(package_name, result)

        except HttpError as e:
            self._logger.exception("Failed to create subscription", error=str(e))
            raise PlayStoreClientError(f"Failed to create subscription: {e.reason}") from e

    def patch_subscription(
        self,
        package_name: str,
        product_id: str,
        subscription: dict[str, Any],
        update_mask: str,
        regions_version: str = DEFAULT_REGIONS_VERSION,
    ) -> SubscriptionProduct:
        """Partially update an existing subscription product.

        Args:
            package_name: App package name.
            product_id: Subscription product ID.
            subscription: Partial Subscription resource body.
            update_mask: Comma-separated list of fields to update.
            regions_version: Version of available regions to use for regional prices.

        Returns:
            The patched subscription product.
        """
        self._logger.info("Patching subscription", package_name=package_name, product_id=product_id)
        service = self._get_service()

        try:
            result = self._execute(
                service.monetization()
                .subscriptions()
                .patch(
                    packageName=package_name,
                    productId=product_id,
                    updateMask=update_mask,
                    regionsVersion_version=regions_version,
                    body=subscription,
                )
            )
            return self._parse_subscription(package_name, result)

        except HttpError as e:
            self._logger.exception("Failed to patch subscription", error=str(e))
            raise PlayStoreClientError(f"Failed to patch subscription: {e.reason}") from e

    def delete_subscription(self, package_name: str, product_id: str) -> SubscriptionCatalogResult:
        """Delete a subscription product.

        Args:
            package_name: App package name.
            product_id: Subscription product ID.

        Returns:
            Action result with success status.
        """
        self._logger.info("Deleting subscription", package_name=package_name, product_id=product_id)
        service = self._get_service()

        try:
            self._execute(
                service.monetization()
                .subscriptions()
                .delete(packageName=package_name, productId=product_id)
            )

            return SubscriptionCatalogResult(
                success=True,
                package_name=package_name,
                product_id=product_id,
                message=f"Subscription {product_id} deleted successfully",
            )

        except Exception as e:
            return self._fail_result(
                SubscriptionCatalogResult,
                "Failed to delete subscription",
                e,
                package_name=package_name,
                product_id=product_id,
            )

    def batch_get_subscriptions(
        self, package_name: str, product_ids: list[str]
    ) -> list[SubscriptionProduct]:
        """Get details for multiple subscription products.

        Args:
            package_name: App package name.
            product_ids: List of subscription product IDs to retrieve.

        Returns:
            List of subscription products.
        """
        self._logger.info(
            "Batch getting subscriptions", package_name=package_name, count=len(product_ids)
        )
        service = self._get_service()

        try:
            result = self._execute(
                service.monetization()
                .subscriptions()
                .batchGet(packageName=package_name, productIds=product_ids)
            )

            return [
                self._parse_subscription(package_name, data)
                for data in result.get("subscriptions", [])
            ]

        except HttpError as e:
            self._logger.exception("Failed to batch get subscriptions", error=str(e))
            raise PlayStoreClientError(f"Failed to batch get subscriptions: {e.reason}") from e

    def batch_update_subscriptions(
        self, package_name: str, requests: list[dict[str, Any]]
    ) -> list[SubscriptionProduct]:
        """Update multiple subscription products in a single operation.

        Args:
            package_name: App package name.
            requests: List of UpdateSubscriptionRequest bodies.

        Returns:
            List of updated subscription products.
        """
        self._logger.info(
            "Batch updating subscriptions", package_name=package_name, count=len(requests)
        )
        service = self._get_service()

        try:
            result = self._execute(
                service.monetization()
                .subscriptions()
                .batchUpdate(packageName=package_name, body={"requests": requests})
            )

            return [
                self._parse_subscription(package_name, data)
                for data in result.get("subscriptions", [])
            ]

        except HttpError as e:
            self._logger.exception("Failed to batch update subscriptions", error=str(e))
            raise PlayStoreClientError(f"Failed to batch update subscriptions: {e.reason}") from e

    # =========================================================================
    # Subscription Base Plans API
    # =========================================================================

    def activate_base_plan(
        self, package_name: str, product_id: str, base_plan_id: str
    ) -> SubscriptionProduct:
        """Activate a subscription base plan.

        Args:
            package_name: App package name.
            product_id: Parent subscription product ID.
            base_plan_id: Base plan ID to activate.

        Returns:
            The updated subscription product.
        """
        self._logger.info(
            "Activating base plan",
            package_name=package_name,
            product_id=product_id,
            base_plan_id=base_plan_id,
        )
        service = self._get_service()

        try:
            result = self._execute(
                service.monetization()
                .subscriptions()
                .basePlans()
                .activate(
                    packageName=package_name,
                    productId=product_id,
                    basePlanId=base_plan_id,
                    body={
                        "packageName": package_name,
                        "productId": product_id,
                        "basePlanId": base_plan_id,
                    },
                )
            )
            return self._parse_subscription(package_name, result)

        except HttpError as e:
            self._logger.exception("Failed to activate base plan", error=str(e))
            raise PlayStoreClientError(f"Failed to activate base plan: {e.reason}") from e

    def deactivate_base_plan(
        self, package_name: str, product_id: str, base_plan_id: str
    ) -> SubscriptionProduct:
        """Deactivate a subscription base plan.

        Args:
            package_name: App package name.
            product_id: Parent subscription product ID.
            base_plan_id: Base plan ID to deactivate.

        Returns:
            The updated subscription product.
        """
        self._logger.info(
            "Deactivating base plan",
            package_name=package_name,
            product_id=product_id,
            base_plan_id=base_plan_id,
        )
        service = self._get_service()

        try:
            result = self._execute(
                service.monetization()
                .subscriptions()
                .basePlans()
                .deactivate(
                    packageName=package_name,
                    productId=product_id,
                    basePlanId=base_plan_id,
                    body={
                        "packageName": package_name,
                        "productId": product_id,
                        "basePlanId": base_plan_id,
                    },
                )
            )
            return self._parse_subscription(package_name, result)

        except HttpError as e:
            self._logger.exception("Failed to deactivate base plan", error=str(e))
            raise PlayStoreClientError(f"Failed to deactivate base plan: {e.reason}") from e

    def delete_base_plan(
        self, package_name: str, product_id: str, base_plan_id: str
    ) -> SubscriptionCatalogResult:
        """Delete a subscription base plan.

        Args:
            package_name: App package name.
            product_id: Parent subscription product ID.
            base_plan_id: Base plan ID to delete.

        Returns:
            Action result with success status.
        """
        self._logger.info(
            "Deleting base plan",
            package_name=package_name,
            product_id=product_id,
            base_plan_id=base_plan_id,
        )
        service = self._get_service()

        try:
            self._execute(
                service.monetization()
                .subscriptions()
                .basePlans()
                .delete(
                    packageName=package_name,
                    productId=product_id,
                    basePlanId=base_plan_id,
                )
            )

            return SubscriptionCatalogResult(
                success=True,
                package_name=package_name,
                product_id=product_id,
                message=f"Base plan {base_plan_id} deleted successfully",
            )

        except Exception as e:
            return self._fail_result(
                SubscriptionCatalogResult,
                "Failed to delete base plan",
                e,
                package_name=package_name,
                product_id=product_id,
            )

    def migrate_base_plan_prices(
        self,
        package_name: str,
        product_id: str,
        base_plan_id: str,
        request: dict[str, Any],
    ) -> dict[str, Any]:
        """Migrate subscribers to the current base plan prices.

        Args:
            package_name: App package name.
            product_id: Parent subscription product ID.
            base_plan_id: Base plan ID whose prices to migrate.
            request: MigrateBasePlanPricesRequest body.

        Returns:
            The raw MigrateBasePlanPricesResponse dict.
        """
        self._logger.info(
            "Migrating base plan prices",
            package_name=package_name,
            product_id=product_id,
            base_plan_id=base_plan_id,
        )
        service = self._get_service()

        try:
            result: dict[str, Any] = self._execute(
                service.monetization()
                .subscriptions()
                .basePlans()
                .migratePrices(
                    packageName=package_name,
                    productId=product_id,
                    basePlanId=base_plan_id,
                    body=request,
                )
            )
            return result

        except HttpError as e:
            self._logger.exception("Failed to migrate base plan prices", error=str(e))
            raise PlayStoreClientError(f"Failed to migrate base plan prices: {e.reason}") from e

    def batch_migrate_base_plan_prices(
        self,
        package_name: str,
        product_id: str,
        requests: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """Migrate prices for multiple base plans in a single operation.

        Args:
            package_name: App package name.
            product_id: Parent subscription product ID.
            requests: List of MigrateBasePlanPricesRequest bodies.

        Returns:
            The raw BatchMigrateBasePlanPricesResponse dict.
        """
        self._logger.info(
            "Batch migrating base plan prices",
            package_name=package_name,
            product_id=product_id,
            count=len(requests),
        )
        service = self._get_service()

        try:
            result: dict[str, Any] = self._execute(
                service.monetization()
                .subscriptions()
                .basePlans()
                .batchMigratePrices(
                    packageName=package_name,
                    productId=product_id,
                    body={"requests": requests},
                )
            )
            return result

        except HttpError as e:
            self._logger.exception("Failed to batch migrate base plan prices", error=str(e))
            raise PlayStoreClientError(
                f"Failed to batch migrate base plan prices: {e.reason}"
            ) from e

    def batch_update_base_plan_states(
        self,
        package_name: str,
        product_id: str,
        requests: list[dict[str, Any]],
    ) -> list[SubscriptionProduct]:
        """Activate or deactivate multiple base plans in a single operation.

        Args:
            package_name: App package name.
            product_id: Parent subscription product ID.
            requests: List of UpdateBasePlanStateRequest bodies (each with a
                nested activateBasePlanRequest or deactivateBasePlanRequest).

        Returns:
            The updated subscriptions, one per request in order.
        """
        self._logger.info(
            "Batch updating base plan states",
            package_name=package_name,
            product_id=product_id,
            count=len(requests),
        )
        service = self._get_service()

        try:
            result = self._execute(
                service.monetization()
                .subscriptions()
                .basePlans()
                .batchUpdateStates(
                    packageName=package_name,
                    productId=product_id,
                    body={"requests": requests},
                )
            )
            return [
                self._parse_subscription(package_name, sub)
                for sub in result.get("subscriptions", [])
            ]

        except HttpError as e:
            self._logger.exception("Failed to batch update base plan states", error=str(e))
            raise PlayStoreClientError(
                f"Failed to batch update base plan states: {e.reason}"
            ) from e

    # =========================================================================
    # Subscription Offers API
    # =========================================================================

    @staticmethod
    def _parse_subscription_offer(offer_data: dict[str, Any]) -> SubscriptionOffer:
        """Parse a SubscriptionOffer API resource into a SubscriptionOffer model."""
        return SubscriptionOffer(
            package_name=offer_data.get("packageName", ""),
            product_id=offer_data.get("productId", ""),
            base_plan_id=offer_data.get("basePlanId", ""),
            offer_id=offer_data.get("offerId", ""),
            state=offer_data.get("state"),
            offer_tags=[
                tag["tag"] for tag in offer_data.get("offerTags", []) if tag.get("tag") is not None
            ],
            phases=offer_data.get("phases", []),
            regions_version=offer_data.get("regionsVersion", {}).get("version"),
        )

    def get_subscription_offer(
        self, package_name: str, product_id: str, base_plan_id: str, offer_id: str
    ) -> SubscriptionOffer:
        """Get details of a specific subscription offer.

        Args:
            package_name: App package name.
            product_id: Parent subscription product ID.
            base_plan_id: Parent base plan ID.
            offer_id: Subscription offer ID.

        Returns:
            The subscription offer details.
        """
        self._logger.info(
            "Getting subscription offer",
            package_name=package_name,
            product_id=product_id,
            base_plan_id=base_plan_id,
            offer_id=offer_id,
        )
        service = self._get_service()

        try:
            data = self._execute(
                service.monetization()
                .subscriptions()
                .basePlans()
                .offers()
                .get(
                    packageName=package_name,
                    productId=product_id,
                    basePlanId=base_plan_id,
                    offerId=offer_id,
                )
            )
            return self._parse_subscription_offer(data)

        except HttpError as e:
            self._logger.exception("Failed to get subscription offer", error=str(e))
            raise PlayStoreClientError(f"Failed to get subscription offer: {e.reason}") from e

    def list_subscription_offers(
        self, package_name: str, product_id: str, base_plan_id: str
    ) -> list[SubscriptionOffer]:
        """List all offers for a subscription base plan.

        Args:
            package_name: App package name.
            product_id: Parent subscription product ID.
            base_plan_id: Parent base plan ID ('-' wildcard allowed).

        Returns:
            List of subscription offers.
        """
        self._logger.info(
            "Listing subscription offers",
            package_name=package_name,
            product_id=product_id,
            base_plan_id=base_plan_id,
        )
        service = self._get_service()

        try:
            offers: list[SubscriptionOffer] = []
            page_token: str | None = None
            while True:
                kwargs: dict[str, Any] = {
                    "packageName": package_name,
                    "productId": product_id,
                    "basePlanId": base_plan_id,
                }
                if page_token:
                    kwargs["pageToken"] = page_token
                result = self._execute(
                    service.monetization().subscriptions().basePlans().offers().list(**kwargs)
                )
                offers.extend(
                    self._parse_subscription_offer(offer)
                    for offer in result.get("subscriptionOffers", [])
                )
                page_token = result.get("nextPageToken")
                if not page_token:
                    break

            return offers

        except HttpError as e:
            self._logger.exception("Failed to list subscription offers", error=str(e))
            raise PlayStoreClientError(f"Failed to list subscription offers: {e.reason}") from e

    def create_subscription_offer(
        self,
        package_name: str,
        product_id: str,
        base_plan_id: str,
        offer_id: str,
        offer: dict[str, Any],
        regions_version: str = DEFAULT_REGIONS_VERSION,
    ) -> SubscriptionOffer:
        """Create a new subscription offer.

        Args:
            package_name: App package name.
            product_id: Parent subscription product ID.
            base_plan_id: Parent base plan ID.
            offer_id: Subscription offer ID (query param).
            offer: SubscriptionOffer resource body.
            regions_version: Version of available regions to use for regional prices.

        Returns:
            The created subscription offer.
        """
        self._logger.info(
            "Creating subscription offer",
            package_name=package_name,
            product_id=product_id,
            base_plan_id=base_plan_id,
            offer_id=offer_id,
        )
        service = self._get_service()

        try:
            result = self._execute(
                service.monetization()
                .subscriptions()
                .basePlans()
                .offers()
                .create(
                    packageName=package_name,
                    productId=product_id,
                    basePlanId=base_plan_id,
                    offerId=offer_id,
                    regionsVersion_version=regions_version,
                    body=offer,
                )
            )
            return self._parse_subscription_offer(result)

        except HttpError as e:
            self._logger.exception("Failed to create subscription offer", error=str(e))
            raise PlayStoreClientError(f"Failed to create subscription offer: {e.reason}") from e

    def patch_subscription_offer(
        self,
        package_name: str,
        product_id: str,
        base_plan_id: str,
        offer_id: str,
        offer: dict[str, Any],
        update_mask: str,
        regions_version: str = DEFAULT_REGIONS_VERSION,
    ) -> SubscriptionOffer:
        """Partially update an existing subscription offer.

        Args:
            package_name: App package name.
            product_id: Parent subscription product ID.
            base_plan_id: Parent base plan ID.
            offer_id: Subscription offer ID.
            offer: Partial SubscriptionOffer resource body.
            update_mask: Comma-separated list of fields to update.
            regions_version: Version of available regions to use for regional prices.

        Returns:
            The patched subscription offer.
        """
        self._logger.info(
            "Patching subscription offer",
            package_name=package_name,
            product_id=product_id,
            base_plan_id=base_plan_id,
            offer_id=offer_id,
        )
        service = self._get_service()

        try:
            result = self._execute(
                service.monetization()
                .subscriptions()
                .basePlans()
                .offers()
                .patch(
                    packageName=package_name,
                    productId=product_id,
                    basePlanId=base_plan_id,
                    offerId=offer_id,
                    updateMask=update_mask,
                    regionsVersion_version=regions_version,
                    body=offer,
                )
            )
            return self._parse_subscription_offer(result)

        except HttpError as e:
            self._logger.exception("Failed to patch subscription offer", error=str(e))
            raise PlayStoreClientError(f"Failed to patch subscription offer: {e.reason}") from e

    def activate_subscription_offer(
        self, package_name: str, product_id: str, base_plan_id: str, offer_id: str
    ) -> SubscriptionOffer:
        """Activate a subscription offer.

        Args:
            package_name: App package name.
            product_id: Parent subscription product ID.
            base_plan_id: Parent base plan ID.
            offer_id: Subscription offer ID to activate.

        Returns:
            The updated subscription offer.
        """
        self._logger.info(
            "Activating subscription offer",
            package_name=package_name,
            product_id=product_id,
            base_plan_id=base_plan_id,
            offer_id=offer_id,
        )
        service = self._get_service()

        try:
            result = self._execute(
                service.monetization()
                .subscriptions()
                .basePlans()
                .offers()
                .activate(
                    packageName=package_name,
                    productId=product_id,
                    basePlanId=base_plan_id,
                    offerId=offer_id,
                    body={
                        "packageName": package_name,
                        "productId": product_id,
                        "basePlanId": base_plan_id,
                        "offerId": offer_id,
                    },
                )
            )
            return self._parse_subscription_offer(result)

        except HttpError as e:
            self._logger.exception("Failed to activate subscription offer", error=str(e))
            raise PlayStoreClientError(f"Failed to activate subscription offer: {e.reason}") from e

    def deactivate_subscription_offer(
        self, package_name: str, product_id: str, base_plan_id: str, offer_id: str
    ) -> SubscriptionOffer:
        """Deactivate a subscription offer.

        Args:
            package_name: App package name.
            product_id: Parent subscription product ID.
            base_plan_id: Parent base plan ID.
            offer_id: Subscription offer ID to deactivate.

        Returns:
            The updated subscription offer.
        """
        self._logger.info(
            "Deactivating subscription offer",
            package_name=package_name,
            product_id=product_id,
            base_plan_id=base_plan_id,
            offer_id=offer_id,
        )
        service = self._get_service()

        try:
            result = self._execute(
                service.monetization()
                .subscriptions()
                .basePlans()
                .offers()
                .deactivate(
                    packageName=package_name,
                    productId=product_id,
                    basePlanId=base_plan_id,
                    offerId=offer_id,
                    body={
                        "packageName": package_name,
                        "productId": product_id,
                        "basePlanId": base_plan_id,
                        "offerId": offer_id,
                    },
                )
            )
            return self._parse_subscription_offer(result)

        except HttpError as e:
            self._logger.exception("Failed to deactivate subscription offer", error=str(e))
            raise PlayStoreClientError(
                f"Failed to deactivate subscription offer: {e.reason}"
            ) from e

    def delete_subscription_offer(
        self, package_name: str, product_id: str, base_plan_id: str, offer_id: str
    ) -> SubscriptionCatalogResult:
        """Delete a subscription offer.

        Args:
            package_name: App package name.
            product_id: Parent subscription product ID.
            base_plan_id: Parent base plan ID.
            offer_id: Subscription offer ID to delete.

        Returns:
            Action result with success status.
        """
        self._logger.info(
            "Deleting subscription offer",
            package_name=package_name,
            product_id=product_id,
            base_plan_id=base_plan_id,
            offer_id=offer_id,
        )
        service = self._get_service()

        try:
            self._execute(
                service.monetization()
                .subscriptions()
                .basePlans()
                .offers()
                .delete(
                    packageName=package_name,
                    productId=product_id,
                    basePlanId=base_plan_id,
                    offerId=offer_id,
                )
            )

            return SubscriptionCatalogResult(
                success=True,
                package_name=package_name,
                product_id=product_id,
                message=f"Subscription offer {offer_id} deleted successfully",
            )

        except Exception as e:
            return self._fail_result(
                SubscriptionCatalogResult,
                "Failed to delete subscription offer",
                e,
                package_name=package_name,
                product_id=product_id,
            )

    def batch_get_subscription_offers(
        self,
        package_name: str,
        product_id: str,
        base_plan_id: str,
        requests: list[dict[str, Any]],
    ) -> list[SubscriptionOffer]:
        """Get details for multiple subscription offers in a single operation.

        Args:
            package_name: App package name.
            product_id: Parent subscription product ID.
            base_plan_id: Parent base plan ID ('-' wildcard allowed).
            requests: List of GetSubscriptionOfferRequest bodies.

        Returns:
            List of subscription offers.
        """
        self._logger.info(
            "Batch getting subscription offers",
            package_name=package_name,
            product_id=product_id,
            base_plan_id=base_plan_id,
            count=len(requests),
        )
        service = self._get_service()

        try:
            result = self._execute(
                service.monetization()
                .subscriptions()
                .basePlans()
                .offers()
                .batchGet(
                    packageName=package_name,
                    productId=product_id,
                    basePlanId=base_plan_id,
                    body={"requests": requests},
                )
            )
            return [
                self._parse_subscription_offer(offer)
                for offer in result.get("subscriptionOffers", [])
            ]

        except HttpError as e:
            self._logger.exception("Failed to batch get subscription offers", error=str(e))
            raise PlayStoreClientError(
                f"Failed to batch get subscription offers: {e.reason}"
            ) from e

    def batch_update_subscription_offers(
        self,
        package_name: str,
        product_id: str,
        base_plan_id: str,
        requests: list[dict[str, Any]],
    ) -> list[SubscriptionOffer]:
        """Update multiple subscription offers in a single operation.

        Args:
            package_name: App package name.
            product_id: Parent subscription product ID.
            base_plan_id: Parent base plan ID ('-' wildcard allowed).
            requests: List of UpdateSubscriptionOfferRequest bodies.

        Returns:
            List of updated subscription offers.
        """
        self._logger.info(
            "Batch updating subscription offers",
            package_name=package_name,
            product_id=product_id,
            base_plan_id=base_plan_id,
            count=len(requests),
        )
        service = self._get_service()

        try:
            result = self._execute(
                service.monetization()
                .subscriptions()
                .basePlans()
                .offers()
                .batchUpdate(
                    packageName=package_name,
                    productId=product_id,
                    basePlanId=base_plan_id,
                    body={"requests": requests},
                )
            )
            return [
                self._parse_subscription_offer(offer)
                for offer in result.get("subscriptionOffers", [])
            ]

        except HttpError as e:
            self._logger.exception("Failed to batch update subscription offers", error=str(e))
            raise PlayStoreClientError(
                f"Failed to batch update subscription offers: {e.reason}"
            ) from e

    def batch_update_subscription_offer_states(
        self,
        package_name: str,
        product_id: str,
        base_plan_id: str,
        requests: list[dict[str, Any]],
    ) -> list[SubscriptionOffer]:
        """Activate or deactivate multiple subscription offers in a single operation.

        Args:
            package_name: App package name.
            product_id: Parent subscription product ID.
            base_plan_id: Parent base plan ID ('-' wildcard allowed).
            requests: List of UpdateSubscriptionOfferStateRequest bodies (each with a
                nested activateSubscriptionOfferRequest or
                deactivateSubscriptionOfferRequest).

        Returns:
            The updated subscription offers, one per request in order.
        """
        self._logger.info(
            "Batch updating subscription offer states",
            package_name=package_name,
            product_id=product_id,
            base_plan_id=base_plan_id,
            count=len(requests),
        )
        service = self._get_service()

        try:
            result = self._execute(
                service.monetization()
                .subscriptions()
                .basePlans()
                .offers()
                .batchUpdateStates(
                    packageName=package_name,
                    productId=product_id,
                    basePlanId=base_plan_id,
                    body={"requests": requests},
                )
            )
            return [
                self._parse_subscription_offer(offer)
                for offer in result.get("subscriptionOffers", [])
            ]

        except HttpError as e:
            self._logger.exception("Failed to batch update subscription offer states", error=str(e))
            raise PlayStoreClientError(
                f"Failed to batch update subscription offer states: {e.reason}"
            ) from e

    # =========================================================================
    # Store Listings API
    # =========================================================================

    def get_listing(self, package_name: str, language: str = "en-US") -> Listing:
        """Get store listing for a specific language.

        Args:
            package_name: App package name.
            language: Language code (e.g., en-US, es-ES).

        Returns:
            Store listing information.
        """
        self._logger.info("Getting store listing", package_name=package_name, language=language)
        service = self._get_service()
        edit_id = self._create_edit(package_name)

        try:
            listing_data = self._execute(
                service.edits()
                .listings()
                .get(packageName=package_name, editId=edit_id, language=language)
            )

            return Listing(
                language=language,
                title=listing_data.get("title"),
                full_description=listing_data.get("fullDescription"),
                short_description=listing_data.get("shortDescription"),
                video=listing_data.get("video"),
            )
        except HttpError as e:
            self._logger.exception("Failed to get store listing", error=str(e))
            raise PlayStoreClientError(f"Failed to get store listing: {e.reason}") from e
        finally:
            self._delete_edit(package_name, edit_id)

    def update_listing(
        self,
        package_name: str,
        language: str,
        title: str | None = None,
        full_description: str | None = None,
        short_description: str | None = None,
        video: str | None = None,
    ) -> ListingUpdateResult:
        """Update store listing for a specific language.

        Args:
            package_name: App package name.
            language: Language code (e.g., en-US, es-ES).
            title: App title (max 30 characters).
            full_description: Full description (max 4000 characters).
            short_description: Short description (max 80 characters).
            video: YouTube video URL.

        Returns:
            Update result.
        """
        self._logger.info("Updating store listing", package_name=package_name, language=language)
        edit_id: str | None = None
        try:
            service = self._get_service()
            edit_id = self._create_edit(package_name)

            # Get current listing
            try:
                current_listing = self._execute(
                    service.edits()
                    .listings()
                    .get(packageName=package_name, editId=edit_id, language=language)
                )
            except HttpError:
                current_listing = {}

            # Build update body with only provided fields
            update_body: dict[str, Any] = {}
            if title is not None:
                update_body["title"] = title
            else:
                update_body["title"] = current_listing.get("title", "")

            if full_description is not None:
                update_body["fullDescription"] = full_description
            else:
                update_body["fullDescription"] = current_listing.get("fullDescription", "")

            if short_description is not None:
                update_body["shortDescription"] = short_description
            else:
                update_body["shortDescription"] = current_listing.get("shortDescription", "")

            if video is not None:
                update_body["video"] = video

            # Update listing
            self._execute(
                service.edits()
                .listings()
                .update(
                    packageName=package_name,
                    editId=edit_id,
                    language=language,
                    body=update_body,
                )
            )

            self._commit_edit(package_name, edit_id)

            return ListingUpdateResult(
                success=True,
                package_name=package_name,
                language=language,
                message=f"Successfully updated listing for {language}",
            )

        except Exception as e:
            return self._fail_result(
                ListingUpdateResult,
                "Failed to update listing",
                e,
                edit_id=edit_id,
                package_name=package_name,
                language=language,
            )

    def list_all_listings(self, package_name: str) -> list[Listing]:
        """List all store listings for all languages.

        Args:
            package_name: App package name.

        Returns:
            List of store listings.
        """
        self._logger.info("Listing all store listings", package_name=package_name)
        service = self._get_service()
        edit_id = self._create_edit(package_name)

        try:
            result = self._execute(
                service.edits().listings().list(packageName=package_name, editId=edit_id)
            )

            listings: list[Listing] = [
                Listing(
                    language=listing_data.get("language", ""),
                    title=listing_data.get("title"),
                    full_description=listing_data.get("fullDescription"),
                    short_description=listing_data.get("shortDescription"),
                    video=listing_data.get("video"),
                )
                for listing_data in result.get("listings", [])
            ]

            return listings
        except HttpError as e:
            self._logger.exception("Failed to list store listings", error=str(e))
            raise PlayStoreClientError(f"Failed to list store listings: {e.reason}") from e
        finally:
            self._delete_edit(package_name, edit_id)

    # =========================================================================
    # Testers API
    # =========================================================================

    def get_testers(self, package_name: str, track: str) -> TesterInfo:
        """Get the Google Groups that are testers for a specific track.

        Args:
            package_name: App package name.
            track: Track name (internal, alpha, beta).

        Returns:
            The track and ``google_groups``, the email addresses of the Google
            Groups whose members are testers. Google's API does not support
            individual tester emails, so none are returned. The list is empty
            when the track has no tester groups (Google answers 404).
        """
        self._logger.info("Getting testers", package_name=package_name, track=track)
        service = self._get_service()
        edit_id = self._create_edit(package_name)

        try:
            testers_data = self._execute(
                service.edits().testers().get(packageName=package_name, editId=edit_id, track=track)
            )

            return TesterInfo(
                track=track,
                # API limitation: only returns googleGroups[], not individual tester emails
                google_groups=testers_data.get("googleGroups", []),
            )
        except HttpError as e:
            if e.resp.status == 404:
                # No testers configured
                return TesterInfo(track=track, google_groups=[])
            raise PlayStoreClientError(f"Failed to get testers: {e.reason}") from e
        finally:
            self._delete_edit(package_name, edit_id)

    def update_testers(
        self,
        package_name: str,
        track: str,
        google_groups: list[str],
    ) -> dict[str, Any]:
        """Update testers for a specific track.

        Args:
            package_name: App package name.
            track: Track name (internal, alpha, beta).
            google_groups: List of Google Group email addresses.

        Returns:
            Update result dict.
        """
        self._logger.info(
            "Updating testers",
            package_name=package_name,
            track=track,
            count=len(google_groups),
        )
        edit_id: str | None = None
        try:
            service = self._get_service()
            edit_id = self._create_edit(package_name)

            self._execute(
                service.edits()
                .testers()
                .update(
                    packageName=package_name,
                    editId=edit_id,
                    track=track,
                    body={"googleGroups": google_groups},
                )
            )

            self._commit_edit(package_name, edit_id)

            return {"success": True, "track": track, "google_groups": google_groups}

        except Exception as e:
            self._logger.exception("Failed to update testers", error=str(e))
            if edit_id is not None:
                self._delete_edit(package_name, edit_id)
            return {"success": False, "track": track, "error": str(e)}

    # =========================================================================
    # Orders API
    # =========================================================================

    @staticmethod
    def _parse_order(package_name: str, order_data: dict[str, Any]) -> Order:
        """Parse an Orders API resource into an Order model.

        The v3 Order resource carries product IDs inside ``lineItems`` and the
        order status in ``state`` (a string enum); it has no top-level
        ``productId`` or ``purchaseState``.
        """
        line_items = [
            OrderLineItem(
                product_id=item.get("productId"),
                product_title=item.get("productTitle"),
            )
            for item in order_data.get("lineItems", [])
        ]
        return Order(
            order_id=order_data.get("orderId", ""),
            package_name=package_name,
            state=order_data.get("state"),
            line_items=line_items,
            product_ids=[li.product_id for li in line_items if li.product_id],
            purchase_token=order_data.get("purchaseToken"),
            create_time=_parse_rfc3339(order_data.get("createTime")),
        )

    def get_order(self, package_name: str, order_id: str) -> Order:
        """Get order details.

        Args:
            package_name: App package name.
            order_id: Order ID.

        Returns:
            Order information.
        """
        self._logger.info("Getting order", package_name=package_name, order_id=order_id)
        service = self._get_service()

        try:
            order_data = self._execute(
                service.orders().get(packageName=package_name, orderId=order_id)
            )

            order = self._parse_order(package_name, order_data)
            # The response normally echoes orderId; fall back to the requested id.
            if not order.order_id:
                order.order_id = order_id
            return order

        except HttpError as e:
            self._logger.exception("Failed to get order", error=str(e))
            raise PlayStoreClientError(f"Failed to get order: {e.reason}") from e

    def batch_get_orders(self, package_name: str, order_ids: list[str]) -> list[Order]:
        """Get details for multiple orders.

        Args:
            package_name: App package name.
            order_ids: List of order IDs to retrieve.

        Returns:
            List of orders.
        """
        self._logger.info("Batch getting orders", package_name=package_name, count=len(order_ids))
        service = self._get_service()

        try:
            # NOTE: googleapiclient method is lowercase "batchget" (per the discovery doc).
            result = self._execute(
                service.orders().batchget(packageName=package_name, orderIds=order_ids)
            )

            return [
                self._parse_order(package_name, order_data)
                for order_data in result.get("orders", [])
            ]

        except HttpError as e:
            self._logger.exception("Failed to batch get orders", error=str(e))
            raise PlayStoreClientError(f"Failed to batch get orders: {e.reason}") from e

    # =========================================================================
    # Expansion Files API
    # =========================================================================

    def get_expansion_file(
        self,
        package_name: str,
        version_code: int,
        expansion_file_type: str = "main",
    ) -> ExpansionFile:
        """Get expansion file information.

        Google answers 404 both when the version has no expansion file and when
        the version code does not exist. Both cases return an ``ExpansionFile``
        with neither ``file_size`` nor ``references_version`` rather than raising, so they cannot be told apart
        here; use ``list_bundles`` / ``list_apks`` to confirm the version code.

        Args:
            package_name: App package name.
            version_code: APK version code.
            expansion_file_type: Type of expansion file (main or patch).

        Returns:
            Expansion file information. ``file_size`` is None when Google found
            no expansion file for that version code.
        """
        self._logger.info(
            "Getting expansion file",
            package_name=package_name,
            version_code=version_code,
            type=expansion_file_type,
        )
        service = self._get_service()
        edit_id = self._create_edit(package_name)

        try:
            expansion_data = self._execute(
                service.edits()
                .expansionfiles()
                .get(
                    packageName=package_name,
                    editId=edit_id,
                    apkVersionCode=version_code,
                    expansionFileType=expansion_file_type,
                )
            )

            return ExpansionFile(
                version_code=version_code,
                expansion_file_type=expansion_file_type,
                file_size=expansion_data.get("fileSize"),
                references_version=expansion_data.get("referencesVersion"),
            )

        except HttpError as e:
            if e.resp.status == 404:
                # No expansion file, or no such version code: Google answers
                # 404 for both.
                return ExpansionFile(
                    version_code=version_code,
                    expansion_file_type=expansion_file_type,
                )
            self._logger.exception("Failed to get expansion file", error=str(e))
            raise PlayStoreClientError(f"Failed to get expansion file: {e.reason}") from e
        finally:
            self._delete_edit(package_name, edit_id)

    # =========================================================================
    # Edit Uploads API (apks, bundles, deobfuscation files, expansion files)
    # =========================================================================

    def list_apks(self, package_name: str) -> list[Apk]:
        """List the APKs currently attached to a new edit.

        Args:
            package_name: App package name.

        Returns:
            List of APKs with their version codes and binary hashes.
        """
        self._logger.info("Listing APKs", package_name=package_name)
        service = self._get_service()
        edit_id = self._create_edit(package_name)

        try:
            result = self._execute(
                service.edits().apks().list(packageName=package_name, editId=edit_id)
            )
            apks: list[Apk] = []
            for apk_data in result.get("apks", []):
                binary = apk_data.get("binary") or {}
                apks.append(
                    Apk(
                        package_name=package_name,
                        version_code=int(apk_data.get("versionCode", 0)),
                        sha1=binary.get("sha1"),
                        sha256=binary.get("sha256"),
                    )
                )
            return apks
        except HttpError as e:
            self._logger.exception("Failed to list APKs", error=str(e))
            raise PlayStoreClientError(f"Failed to list APKs: {e.reason}") from e
        finally:
            self._delete_edit(package_name, edit_id)

    def list_bundles(self, package_name: str) -> list[Bundle]:
        """List the app bundles currently attached to a new edit.

        Args:
            package_name: App package name.

        Returns:
            List of app bundles with their version codes and hashes.
        """
        self._logger.info("Listing bundles", package_name=package_name)
        service = self._get_service()
        edit_id = self._create_edit(package_name)

        try:
            result = self._execute(
                service.edits().bundles().list(packageName=package_name, editId=edit_id)
            )
            return [
                Bundle(
                    package_name=package_name,
                    version_code=int(bundle_data.get("versionCode", 0)),
                    sha1=bundle_data.get("sha1"),
                    sha256=bundle_data.get("sha256"),
                )
                for bundle_data in result.get("bundles", [])
            ]
        except HttpError as e:
            self._logger.exception("Failed to list bundles", error=str(e))
            raise PlayStoreClientError(f"Failed to list bundles: {e.reason}") from e
        finally:
            self._delete_edit(package_name, edit_id)

    def upload_apk(self, package_name: str, apk_path: str) -> Apk:
        """Upload an APK to a new edit and commit it.

        Args:
            package_name: App package name.
            apk_path: Local path to the APK file.

        Returns:
            The uploaded APK with its version code and binary hashes.
        """
        self._logger.info("Uploading APK", package_name=package_name, apk_path=apk_path)
        service = self._get_service()
        edit_id = self._create_edit(package_name)

        try:
            media = MediaFileUpload(
                apk_path,
                mimetype=_MIME_TYPE_APK,
                resumable=True,
            )
            data = self._execute(
                service.edits()
                .apks()
                .upload(packageName=package_name, editId=edit_id, media_body=media)
            )
            self._commit_edit(package_name, edit_id)
            binary = data.get("binary") or {}
            return Apk(
                package_name=package_name,
                version_code=int(data.get("versionCode", 0)),
                sha1=binary.get("sha1"),
                sha256=binary.get("sha256"),
            )
        except HttpError as e:
            self._logger.exception("Failed to upload APK", error=str(e))
            self._delete_edit(package_name, edit_id)
            raise PlayStoreClientError(f"Failed to upload APK: {_http_error_reason(e)}") from e
        except Exception as e:
            self._logger.exception("Failed to upload APK", error=str(e))
            self._delete_edit(package_name, edit_id)
            raise PlayStoreClientError(f"Failed to upload APK: {e}") from e

    def upload_bundle(self, package_name: str, bundle_path: str) -> Bundle:
        """Upload an app bundle (.aab) to a new edit and commit it.

        Args:
            package_name: App package name.
            bundle_path: Local path to the app bundle (.aab) file.

        Returns:
            The uploaded app bundle with its version code and hashes.
        """
        self._logger.info("Uploading bundle", package_name=package_name, bundle_path=bundle_path)
        service = self._get_service()
        edit_id = self._create_edit(package_name)

        try:
            media = MediaFileUpload(
                bundle_path,
                mimetype=_MIME_TYPE_AAB,
                resumable=True,
            )
            data = self._execute(
                service.edits()
                .bundles()
                .upload(packageName=package_name, editId=edit_id, media_body=media)
            )
            self._commit_edit(package_name, edit_id)
            return Bundle(
                package_name=package_name,
                version_code=int(data.get("versionCode", 0)),
                sha1=data.get("sha1"),
                sha256=data.get("sha256"),
            )
        except HttpError as e:
            self._logger.exception("Failed to upload bundle", error=str(e))
            self._delete_edit(package_name, edit_id)
            raise PlayStoreClientError(f"Failed to upload bundle: {_http_error_reason(e)}") from e
        except Exception as e:
            self._logger.exception("Failed to upload bundle", error=str(e))
            self._delete_edit(package_name, edit_id)
            raise PlayStoreClientError(f"Failed to upload bundle: {e}") from e

    def upload_deobfuscation_file(
        self,
        package_name: str,
        version_code: int,
        file_path: str,
        deobfuscation_file_type: str = "proguard",
    ) -> DeobfuscationFile:
        """Upload a deobfuscation (mapping/symbol) file for an APK version.

        Args:
            package_name: App package name.
            version_code: APK version code the file applies to.
            file_path: Local path to the deobfuscation file.
            deobfuscation_file_type: Type of file (proguard or nativeCode).

        Returns:
            The uploaded deobfuscation file configuration.
        """
        self._logger.info(
            "Uploading deobfuscation file",
            package_name=package_name,
            version_code=version_code,
            type=deobfuscation_file_type,
        )
        service = self._get_service()
        edit_id = self._create_edit(package_name)

        try:
            media = MediaFileUpload(file_path, mimetype=_MIME_TYPE_AAB, resumable=True)
            data = self._execute(
                service.edits()
                .deobfuscationfiles()
                .upload(
                    packageName=package_name,
                    editId=edit_id,
                    apkVersionCode=version_code,
                    deobfuscationFileType=deobfuscation_file_type,
                    media_body=media,
                )
            )
            self._commit_edit(package_name, edit_id)
            deobfuscation_file = data.get("deobfuscationFile") or {}
            return DeobfuscationFile(
                package_name=package_name,
                version_code=version_code,
                symbol_type=deobfuscation_file.get("symbolType"),
            )
        except HttpError as e:
            self._logger.exception("Failed to upload deobfuscation file", error=str(e))
            self._delete_edit(package_name, edit_id)
            raise PlayStoreClientError(
                f"Failed to upload deobfuscation file: {_http_error_reason(e)}"
            ) from e
        except Exception as e:
            self._logger.exception("Failed to upload deobfuscation file", error=str(e))
            self._delete_edit(package_name, edit_id)
            raise PlayStoreClientError(f"Failed to upload deobfuscation file: {e}") from e

    def upload_expansion_file(
        self,
        package_name: str,
        version_code: int,
        file_path: str,
        expansion_file_type: str = "main",
    ) -> ExpansionFile:
        """Upload an APK expansion file for an APK version.

        Args:
            package_name: App package name.
            version_code: APK version code the file applies to.
            file_path: Local path to the expansion file.
            expansion_file_type: Type of expansion file (main or patch).

        Returns:
            The uploaded expansion file information.
        """
        self._logger.info(
            "Uploading expansion file",
            package_name=package_name,
            version_code=version_code,
            type=expansion_file_type,
        )
        service = self._get_service()
        edit_id = self._create_edit(package_name)

        try:
            media = MediaFileUpload(file_path, mimetype=_MIME_TYPE_AAB, resumable=True)
            data = self._execute(
                service.edits()
                .expansionfiles()
                .upload(
                    packageName=package_name,
                    editId=edit_id,
                    apkVersionCode=version_code,
                    expansionFileType=expansion_file_type,
                    media_body=media,
                )
            )
            self._commit_edit(package_name, edit_id)
            expansion_file = data.get("expansionFile") or {}
            return ExpansionFile(
                version_code=version_code,
                expansion_file_type=expansion_file_type,
                file_size=expansion_file.get("fileSize"),
                references_version=expansion_file.get("referencesVersion"),
            )
        except HttpError as e:
            self._logger.exception("Failed to upload expansion file", error=str(e))
            self._delete_edit(package_name, edit_id)
            raise PlayStoreClientError(
                f"Failed to upload expansion file: {_http_error_reason(e)}"
            ) from e
        except Exception as e:
            self._logger.exception("Failed to upload expansion file", error=str(e))
            self._delete_edit(package_name, edit_id)
            raise PlayStoreClientError(f"Failed to upload expansion file: {e}") from e

    # =========================================================================
    # Store Listing Images API (edits.images)
    # =========================================================================

    @staticmethod
    def _parse_app_image(
        package_name: str,
        language: str,
        image_type: str,
        data: dict[str, Any],
    ) -> AppImage:
        """Parse an Image API resource into an AppImage model."""
        return AppImage(
            package_name=package_name,
            language=language,
            image_type=image_type,
            image_id=data.get("id"),
            url=data.get("url"),
            sha1=data.get("sha1"),
            sha256=data.get("sha256"),
        )

    def list_images(
        self,
        package_name: str,
        language: str,
        image_type: str,
    ) -> list[AppImage]:
        """List the store-listing images for a language and image type.

        Args:
            package_name: App package name.
            language: Language localization code (BCP-47 tag, e.g. "en-US").
            image_type: Image type (e.g. phoneScreenshots, icon, featureGraphic).

        Returns:
            List of images with their IDs, URLs and hashes.

        Raises:
            PlayStoreClientError: if ``image_type`` is not a valid image type
                (raised before an edit is opened), or if the API call fails.
        """
        _validate_image_type(image_type)
        self._logger.info(
            "Listing images",
            package_name=package_name,
            language=language,
            image_type=image_type,
        )
        service = self._get_service()
        edit_id = self._create_edit(package_name)

        try:
            result = self._execute(
                service.edits()
                .images()
                .list(
                    packageName=package_name,
                    editId=edit_id,
                    language=language,
                    imageType=image_type,
                )
            )
            return [
                self._parse_app_image(package_name, language, image_type, image_data)
                for image_data in result.get("images", [])
            ]
        except HttpError as e:
            self._logger.exception("Failed to list images", error=str(e))
            raise PlayStoreClientError(f"Failed to list images: {e.reason}") from e
        finally:
            self._delete_edit(package_name, edit_id)

    def _upload_image_to_edit(
        self,
        package_name: str,
        edit_id: str,
        language: str,
        image_type: str,
        image_path: str,
    ) -> dict[str, Any]:
        """Append one image to an open edit, without committing it.

        Returns the API's Image resource.
        """
        mimetype = "image/png" if image_path.lower().endswith(".png") else "image/jpeg"
        media = MediaFileUpload(image_path, mimetype=mimetype, resumable=True)
        data = self._execute(
            self._get_service()
            .edits()
            .images()
            .upload(
                packageName=package_name,
                editId=edit_id,
                language=language,
                imageType=image_type,
                media_body=media,
            )
        )
        image: dict[str, Any] = data.get("image") or {}
        return image

    def upload_image(
        self,
        package_name: str,
        language: str,
        image_type: str,
        image_path: str,
    ) -> AppImage:
        """Upload a store-listing image to a new edit and commit it.

        Args:
            package_name: App package name.
            language: Language localization code (BCP-47 tag, e.g. "en-US").
            image_type: Image type (e.g. phoneScreenshots, icon, featureGraphic).
            image_path: Local path to the image file (PNG or JPEG).

        Returns:
            The uploaded image with its ID, URL and hashes.

        Raises:
            PlayStoreClientError: if ``image_type`` is not a valid image type
                (raised before an edit is opened), or if the upload fails.
        """
        _validate_image_type(image_type)
        self._logger.info(
            "Uploading image",
            package_name=package_name,
            language=language,
            image_type=image_type,
            image_path=image_path,
        )
        edit_id = self._create_edit(package_name)

        try:
            image = self._upload_image_to_edit(
                package_name, edit_id, language, image_type, image_path
            )
            self._commit_edit(package_name, edit_id)
            return self._parse_app_image(package_name, language, image_type, image)
        except HttpError as e:
            self._logger.exception("Failed to upload image", error=str(e))
            self._delete_edit(package_name, edit_id)
            raise PlayStoreClientError(f"Failed to upload image: {_http_error_reason(e)}") from e
        except Exception as e:
            self._logger.exception("Failed to upload image", error=str(e))
            self._delete_edit(package_name, edit_id)
            raise PlayStoreClientError(f"Failed to upload image: {e}") from e

    def delete_image(
        self,
        package_name: str,
        language: str,
        image_type: str,
        image_id: str,
    ) -> ImageDeleteResult:
        """Delete a single store-listing image by ID and commit the edit.

        Args:
            package_name: App package name.
            language: Language localization code (BCP-47 tag, e.g. "en-US").
            image_type: Image type the image belongs to.
            image_id: Unique identifier of the image to delete.

        Returns:
            Delete result with success status.

        """
        self._logger.info(
            "Deleting image",
            package_name=package_name,
            language=language,
            image_type=image_type,
            image_id=image_id,
        )
        edit_id: str | None = None
        try:
            # Inside the try so an invalid type is reported as a failed result,
            # like every other failure of this tool, before any edit is opened.
            _validate_image_type(image_type)
            service = self._get_service()
            edit_id = self._create_edit(package_name)

            self._execute(
                service.edits()
                .images()
                .delete(
                    packageName=package_name,
                    editId=edit_id,
                    language=language,
                    imageType=image_type,
                    imageId=image_id,
                )
            )
            self._commit_edit(package_name, edit_id)
            return ImageDeleteResult(
                success=True,
                package_name=package_name,
                language=language,
                image_type=image_type,
                deleted_count=1,
                message=f"Deleted image {image_id}",
            )
        except Exception as e:
            return self._fail_result(
                ImageDeleteResult,
                "Failed to delete image",
                e,
                edit_id=edit_id,
                package_name=package_name,
                language=language,
                image_type=image_type,
                deleted_count=0,
            )

    def delete_all_images(
        self,
        package_name: str,
        language: str,
        image_type: str,
    ) -> ImageDeleteResult:
        """Delete all store-listing images for a language and image type.

        Args:
            package_name: App package name.
            language: Language localization code (BCP-47 tag, e.g. "en-US").
            image_type: Image type to clear all images for.

        Returns:
            Delete result with the number of images deleted.

        """
        self._logger.info(
            "Deleting all images",
            package_name=package_name,
            language=language,
            image_type=image_type,
        )
        edit_id: str | None = None
        try:
            # Inside the try so an invalid type is reported as a failed result,
            # like every other failure of this tool, before any edit is opened.
            _validate_image_type(image_type)
            service = self._get_service()
            edit_id = self._create_edit(package_name)

            result = self._execute(
                service.edits()
                .images()
                .deleteall(
                    packageName=package_name,
                    editId=edit_id,
                    language=language,
                    imageType=image_type,
                )
            )
            self._commit_edit(package_name, edit_id)
            deleted_count = len(result.get("deleted", []))
            return ImageDeleteResult(
                success=True,
                package_name=package_name,
                language=language,
                image_type=image_type,
                deleted_count=deleted_count,
                message=f"Deleted {deleted_count} image(s)",
            )
        except Exception as e:
            return self._fail_result(
                ImageDeleteResult,
                "Failed to delete all images",
                e,
                edit_id=edit_id,
                package_name=package_name,
                language=language,
                image_type=image_type,
                deleted_count=0,
            )

    def replace_listing_images(
        self,
        package_name: str,
        images: dict[str, dict[str, list[str]]],
    ) -> ListingImagesReplaceResult:
        """Replace whole sets of store-listing images in a single edit.

        Each named language and image type is cleared and refilled in the given
        order. Sets that are not named keep their images. Everything is committed
        at once, so a failure anywhere leaves the live listing as it was.

        Args:
            package_name: App package name.
            images: Local image paths (PNG or JPEG) by language, then image type.

        Returns:
            Result with the number of images deleted and uploaded.
        """
        self._logger.info("Replacing listing images", package_name=package_name)
        edit_id: str | None = None
        try:
            # Checked up front: one bad path must not surface after many uploads.
            image_sets = _validated_image_sets(images)
            service = self._get_service()
            edit_id = self._create_edit(package_name)

            deleted_count = 0
            uploaded_count = 0
            for language, image_type, paths in image_sets:
                cleared = self._execute(
                    service.edits()
                    .images()
                    .deleteall(
                        packageName=package_name,
                        editId=edit_id,
                        language=language,
                        imageType=image_type,
                    )
                )
                deleted_count += len(cleared.get("deleted", []))
                for path in paths:
                    self._upload_image_to_edit(package_name, edit_id, language, image_type, path)
                    uploaded_count += 1
            self._commit_edit(package_name, edit_id)
            return ListingImagesReplaceResult(
                success=True,
                package_name=package_name,
                deleted_count=deleted_count,
                uploaded_count=uploaded_count,
                message=(
                    f"Replaced {len(image_sets)} image set(s): "
                    f"deleted {deleted_count}, uploaded {uploaded_count} image(s)"
                ),
            )
        except Exception as e:
            return self._fail_result(
                ListingImagesReplaceResult,
                "Failed to replace listing images",
                e,
                edit_id=edit_id,
                package_name=package_name,
            )

    # =========================================================================
    # External Transactions API (alternative billing)
    # =========================================================================

    @staticmethod
    def _parse_external_transaction(
        package_name: str,
        external_transaction_id: str,
        data: dict[str, Any],
    ) -> ExternalTransaction:
        """Parse an ExternalTransaction API resource into an ExternalTransaction model.

        The API's externalTransactionId is the full resource-name suffix; we prefer
        the caller-supplied external_transaction_id for a stable, plain identifier.
        """
        return ExternalTransaction(
            package_name=package_name,
            external_transaction_id=external_transaction_id,
            transaction_state=data.get("transactionState"),
            create_time=data.get("createTime"),
            current_pre_tax_amount=data.get("currentPreTaxAmount"),
            original_pre_tax_amount=data.get("originalPreTaxAmount"),
            test_purchase="testPurchase" in data,
        )

    def get_external_transaction(
        self,
        package_name: str,
        external_transaction_id: str,
    ) -> ExternalTransaction:
        """Get an external (alternative billing) transaction.

        Args:
            package_name: App package name.
            external_transaction_id: External transaction ID.

        Returns:
            The external transaction.
        """
        self._logger.info(
            "Getting external transaction",
            package_name=package_name,
            external_transaction_id=external_transaction_id,
        )
        service = self._get_service()
        name = f"applications/{package_name}/externalTransactions/{external_transaction_id}"

        try:
            data = self._execute(service.externaltransactions().getexternaltransaction(name=name))
            return self._parse_external_transaction(package_name, external_transaction_id, data)

        except HttpError as e:
            self._logger.exception("Failed to get external transaction", error=str(e))
            raise PlayStoreClientError(f"Failed to get external transaction: {e.reason}") from e

    def create_external_transaction(
        self,
        package_name: str,
        external_transaction_id: str,
        transaction: dict[str, Any],
    ) -> ExternalTransaction:
        """Create an external (alternative billing) transaction.

        Args:
            package_name: App package name.
            external_transaction_id: External transaction ID to assign.
            transaction: ExternalTransaction resource body.

        Returns:
            The created external transaction.
        """
        self._logger.info(
            "Creating external transaction",
            package_name=package_name,
            external_transaction_id=external_transaction_id,
        )
        service = self._get_service()
        parent = f"applications/{package_name}"

        try:
            data = self._execute(
                service.externaltransactions().createexternaltransaction(
                    parent=parent,
                    externalTransactionId=external_transaction_id,
                    body=transaction,
                )
            )
            return self._parse_external_transaction(package_name, external_transaction_id, data)

        except HttpError as e:
            self._logger.exception("Failed to create external transaction", error=str(e))
            raise PlayStoreClientError(f"Failed to create external transaction: {e.reason}") from e

    def refund_external_transaction(
        self,
        package_name: str,
        external_transaction_id: str,
        refund: dict[str, Any],
    ) -> ExternalTransaction:
        """Refund an external (alternative billing) transaction.

        Args:
            package_name: App package name.
            external_transaction_id: External transaction ID to refund.
            refund: RefundExternalTransactionRequest body (e.g. refundTime plus
                fullRefund or partialRefund).

        Returns:
            The refunded external transaction.
        """
        self._logger.info(
            "Refunding external transaction",
            package_name=package_name,
            external_transaction_id=external_transaction_id,
        )
        service = self._get_service()
        name = f"applications/{package_name}/externalTransactions/{external_transaction_id}"

        try:
            data = self._execute(
                service.externaltransactions().refundexternaltransaction(name=name, body=refund)
            )
            return self._parse_external_transaction(package_name, external_transaction_id, data)

        except HttpError as e:
            self._logger.exception("Failed to refund external transaction", error=str(e))
            raise PlayStoreClientError(f"Failed to refund external transaction: {e.reason}") from e

    # =========================================================================
    # Device Tier Configs API
    # =========================================================================

    @staticmethod
    def _parse_device_tier_config(package_name: str, data: dict[str, Any]) -> DeviceTierConfig:
        """Parse a DeviceTierConfig API resource into a DeviceTierConfig model."""
        return DeviceTierConfig(
            package_name=package_name,
            device_tier_config_id=data.get("deviceTierConfigId"),
            device_groups=data.get("deviceGroups", []),
            device_tier_set=data.get("deviceTierSet"),
            user_country_sets=data.get("userCountrySets", []),
        )

    def get_device_tier_config(
        self,
        package_name: str,
        device_tier_config_id: str,
    ) -> DeviceTierConfig:
        """Get a device tier config.

        Args:
            package_name: App package name.
            device_tier_config_id: Device tier config ID.

        Returns:
            The device tier config.
        """
        self._logger.info(
            "Getting device tier config",
            package_name=package_name,
            device_tier_config_id=device_tier_config_id,
        )
        service = self._get_service()

        try:
            data = self._execute(
                service.applications()
                .deviceTierConfigs()
                .get(packageName=package_name, deviceTierConfigId=device_tier_config_id)
            )
            return self._parse_device_tier_config(package_name, data)

        except HttpError as e:
            self._logger.exception("Failed to get device tier config", error=str(e))
            raise PlayStoreClientError(f"Failed to get device tier config: {e.reason}") from e

    def list_device_tier_configs(self, package_name: str) -> list[DeviceTierConfig]:
        """List device tier configs for an app.

        Args:
            package_name: App package name.

        Returns:
            List of device tier configs.
        """
        self._logger.info("Listing device tier configs", package_name=package_name)
        service = self._get_service()

        try:
            configs: list[DeviceTierConfig] = []
            page_token: str | None = None
            while True:
                kwargs: dict[str, Any] = {"packageName": package_name}
                if page_token:
                    kwargs["pageToken"] = page_token
                result = self._execute(service.applications().deviceTierConfigs().list(**kwargs))
                configs.extend(
                    self._parse_device_tier_config(package_name, config_data)
                    for config_data in result.get("deviceTierConfigs", [])
                )
                page_token = result.get("nextPageToken")
                if not page_token:
                    break

            return configs

        except HttpError as e:
            self._logger.exception("Failed to list device tier configs", error=str(e))
            raise PlayStoreClientError(f"Failed to list device tier configs: {e.reason}") from e

    def create_device_tier_config(
        self,
        package_name: str,
        config: dict[str, Any],
        allow_unknown_devices: bool = False,
    ) -> DeviceTierConfig:
        """Create a new device tier config.

        Args:
            package_name: App package name.
            config: DeviceTierConfig resource body (deviceGroups, deviceTierSet,
                userCountrySets).
            allow_unknown_devices: If True, accept device IDs unknown to Play's
                catalog rather than rejecting them.

        Returns:
            The created device tier config.
        """
        self._logger.info("Creating device tier config", package_name=package_name)
        service = self._get_service()

        try:
            data = self._execute(
                service.applications()
                .deviceTierConfigs()
                .create(
                    packageName=package_name,
                    allowUnknownDevices=allow_unknown_devices,
                    body=config,
                )
            )
            return self._parse_device_tier_config(package_name, data)

        except HttpError as e:
            self._logger.exception("Failed to create device tier config", error=str(e))
            raise PlayStoreClientError(f"Failed to create device tier config: {e.reason}") from e

    # =========================================================================
    # Account Access API (users & grants)
    # =========================================================================

    @staticmethod
    def _parse_user(developer_id: str, data: dict[str, Any]) -> User:
        """Parse a User API resource into a User model.

        The email is preferred from the response body; if absent it is derived
        from the resource name suffix (developers/{developerId}/users/{email}).
        """
        email = data.get("email")
        if email is None and (name := data.get("name")):
            email = name.rsplit("/", 1)[-1]
        return User(
            developer_id=developer_id,
            email=email,
            access_state=data.get("accessState"),
            expiration_time=data.get("expirationTime"),
            developer_account_permissions=data.get("developerAccountPermissions", []),
        )

    @staticmethod
    def _parse_grant(developer_id: str, email: str, data: dict[str, Any]) -> Grant:
        """Parse a Grant API resource into a Grant model.

        The package name is preferred from the response body; if absent it is
        derived from the resource name suffix
        (developers/{developerId}/users/{email}/grants/{packageName}).
        """
        package_name = data.get("packageName")
        if package_name is None and (name := data.get("name")):
            package_name = name.rsplit("/", 1)[-1]
        return Grant(
            developer_id=developer_id,
            email=email,
            package_name=package_name,
            app_level_permissions=data.get("appLevelPermissions", []),
        )

    def list_users(self, developer_id: str) -> list[User]:
        """List users with access to a developer account.

        Args:
            developer_id: Developer account ID.

        Returns:
            List of users.
        """
        self._logger.info("Listing users", developer_id=developer_id)
        service = self._get_service()
        parent = f"developers/{developer_id}"

        try:
            users: list[User] = []
            page_token: str | None = None
            while True:
                kwargs: dict[str, Any] = {"parent": parent}
                if page_token:
                    kwargs["pageToken"] = page_token
                result = self._execute(service.users().list(**kwargs))
                users.extend(
                    self._parse_user(developer_id, user_data)
                    for user_data in result.get("users", [])
                )
                page_token = result.get("nextPageToken")
                if not page_token:
                    break

            return users

        except HttpError as e:
            self._logger.exception("Failed to list users", error=str(e))
            raise PlayStoreClientError(f"Failed to list users: {e.reason}") from e

    def create_user(self, developer_id: str, user: dict[str, Any]) -> User:
        """Grant a user access to a developer account.

        Args:
            developer_id: Developer account ID.
            user: User resource body (email, developerAccountPermissions,
                expirationTime, grants).

        Returns:
            The created user.
        """
        self._logger.info("Creating user", developer_id=developer_id)
        service = self._get_service()
        parent = f"developers/{developer_id}"

        try:
            data = self._execute(service.users().create(parent=parent, body=user))
            return self._parse_user(developer_id, data)

        except HttpError as e:
            self._logger.exception("Failed to create user", error=str(e))
            raise PlayStoreClientError(f"Failed to create user: {e.reason}") from e

    def update_user(
        self,
        developer_id: str,
        email: str,
        user: dict[str, Any],
        update_mask: str,
    ) -> User:
        """Update a user's account access.

        Args:
            developer_id: Developer account ID.
            email: Email of the user to update.
            user: User resource body with the fields to update.
            update_mask: Comma-separated list of fields to update (e.g.
                "developerAccountPermissions,expirationTime").

        Returns:
            The updated user.
        """
        self._logger.info("Updating user", developer_id=developer_id, email=email)
        service = self._get_service()
        name = f"developers/{developer_id}/users/{email}"

        try:
            data = self._execute(
                service.users().patch(name=name, updateMask=update_mask, body=user)
            )
            return self._parse_user(developer_id, data)

        except HttpError as e:
            self._logger.exception("Failed to update user", error=str(e))
            raise PlayStoreClientError(f"Failed to update user: {e.reason}") from e

    def delete_user(self, developer_id: str, email: str) -> AccessResult:
        """Remove a user's access to a developer account.

        Args:
            developer_id: Developer account ID.
            email: Email of the user to remove.

        Returns:
            Access result with success status.
        """
        self._logger.info("Deleting user", developer_id=developer_id, email=email)
        service = self._get_service()
        name = f"developers/{developer_id}/users/{email}"

        try:
            self._execute(service.users().delete(name=name))

            return AccessResult(
                success=True,
                message=f"User {email} removed successfully",
            )

        except Exception as e:
            return self._fail_result(AccessResult, "Failed to delete user", e)

    def create_grant(self, developer_id: str, email: str, grant: dict[str, Any]) -> Grant:
        """Grant a user app-level access.

        Args:
            developer_id: Developer account ID.
            email: Email of the user to grant access to.
            grant: Grant resource body (packageName, appLevelPermissions).

        Returns:
            The created grant.
        """
        self._logger.info("Creating grant", developer_id=developer_id, email=email)
        service = self._get_service()
        parent = f"developers/{developer_id}/users/{email}"

        try:
            data = self._execute(service.grants().create(parent=parent, body=grant))
            return self._parse_grant(developer_id, email, data)

        except HttpError as e:
            self._logger.exception("Failed to create grant", error=str(e))
            raise PlayStoreClientError(f"Failed to create grant: {e.reason}") from e

    def update_grant(
        self,
        developer_id: str,
        email: str,
        package_name: str,
        grant: dict[str, Any],
        update_mask: str,
    ) -> Grant:
        """Update a user's app-level access.

        Args:
            developer_id: Developer account ID.
            email: Email of the user the grant belongs to.
            package_name: App package name the grant applies to.
            grant: Grant resource body with the fields to update.
            update_mask: Comma-separated list of fields to update (e.g.
                "appLevelPermissions").

        Returns:
            The updated grant.
        """
        self._logger.info(
            "Updating grant",
            developer_id=developer_id,
            email=email,
            package_name=package_name,
        )
        service = self._get_service()
        name = f"developers/{developer_id}/users/{email}/grants/{package_name}"

        try:
            data = self._execute(
                service.grants().patch(name=name, updateMask=update_mask, body=grant)
            )
            return self._parse_grant(developer_id, email, data)

        except HttpError as e:
            self._logger.exception("Failed to update grant", error=str(e))
            raise PlayStoreClientError(f"Failed to update grant: {e.reason}") from e

    def delete_grant(self, developer_id: str, email: str, package_name: str) -> AccessResult:
        """Remove a user's app-level access.

        Args:
            developer_id: Developer account ID.
            email: Email of the user the grant belongs to.
            package_name: App package name the grant applies to.

        Returns:
            Access result with success status.
        """
        self._logger.info(
            "Deleting grant",
            developer_id=developer_id,
            email=email,
            package_name=package_name,
        )
        service = self._get_service()
        name = f"developers/{developer_id}/users/{email}/grants/{package_name}"

        try:
            self._execute(service.grants().delete(name=name))

            return AccessResult(
                success=True,
                message=f"Grant for {package_name} removed successfully",
            )

        except Exception as e:
            return self._fail_result(AccessResult, "Failed to delete grant", e)

    # =========================================================================
    # Data Safety API
    # =========================================================================

    def set_data_safety(
        self,
        package_name: str,
        safety_labels: dict[str, Any],
    ) -> DataSafetyResult:
        """Write the data safety labels declaration of an app.

        Args:
            package_name: App package name.
            safety_labels: SafetyLabelsUpdateRequest resource body. Contains a
                ``safetyLabels`` string with the contents of the Data Safety CSV.

        Returns:
            The result of the update.
        """
        self._logger.info("Setting data safety labels", package_name=package_name)
        service = self._get_service()

        try:
            self._execute(
                service.applications().dataSafety(
                    packageName=package_name,
                    body=safety_labels,
                )
            )
            return DataSafetyResult(
                success=True,
                package_name=package_name,
                message="Data safety labels updated",
            )

        except Exception as e:
            return self._fail_result(
                DataSafetyResult,
                "Failed to update data safety labels",
                e,
                package_name=package_name,
            )

    # =========================================================================
    # App Recovery API
    # =========================================================================

    @staticmethod
    def _parse_app_recovery(package_name: str, data: dict[str, Any]) -> AppRecovery:
        """Parse an AppRecoveryAction API resource into an AppRecovery model."""
        return AppRecovery(
            package_name=package_name,
            app_recovery_id=data.get("recoveryId") or data.get("appRecoveryId"),
            status=data.get("recoveryStatus") or data.get("status"),
            targeting=data.get("targeting"),
            create_time=data.get("createTime"),
        )

    def list_app_recoveries(self, package_name: str, version_code: int) -> list[AppRecovery]:
        """List app recovery actions for an app version.

        Args:
            package_name: App package name.
            version_code: App version code the recovery actions target (required
                by the API).

        Returns:
            List of app recovery actions.
        """
        self._logger.info(
            "Listing app recoveries", package_name=package_name, version_code=version_code
        )
        service = self._get_service()

        try:
            result = self._execute(
                service.apprecovery().list(packageName=package_name, versionCode=version_code)
            )

            return [
                self._parse_app_recovery(package_name, recovery_data)
                for recovery_data in result.get("recoveryActions", [])
            ]

        except HttpError as e:
            self._logger.exception("Failed to list app recoveries", error=str(e))
            raise PlayStoreClientError(f"Failed to list app recoveries: {e.reason}") from e

    def create_app_recovery(
        self,
        package_name: str,
        recovery: dict[str, Any],
    ) -> AppRecovery:
        """Create a draft app recovery action.

        Args:
            package_name: App package name.
            recovery: CreateDraftAppRecoveryRequest resource body (e.g.
                ``remoteInAppUpdate`` plus ``targeting``).

        Returns:
            The created app recovery action.
        """
        self._logger.info("Creating app recovery", package_name=package_name)
        service = self._get_service()

        try:
            data = self._execute(
                service.apprecovery().create(packageName=package_name, body=recovery)
            )
            return self._parse_app_recovery(package_name, data)

        except HttpError as e:
            self._logger.exception("Failed to create app recovery", error=str(e))
            raise PlayStoreClientError(f"Failed to create app recovery: {e.reason}") from e

    def deploy_app_recovery(
        self,
        package_name: str,
        app_recovery_id: str,
    ) -> AppRecoveryResult:
        """Deploy an app recovery action to users.

        Args:
            package_name: App package name.
            app_recovery_id: App recovery action ID.

        Returns:
            The result of the deploy action.
        """
        self._logger.info(
            "Deploying app recovery",
            package_name=package_name,
            app_recovery_id=app_recovery_id,
        )
        service = self._get_service()

        try:
            self._execute(
                service.apprecovery().deploy(
                    packageName=package_name,
                    appRecoveryId=app_recovery_id,
                    body={},
                )
            )
            return AppRecoveryResult(
                success=True,
                package_name=package_name,
                app_recovery_id=app_recovery_id,
                message="App recovery deployed",
            )

        except Exception as e:
            return self._fail_result(
                AppRecoveryResult,
                "Failed to deploy app recovery",
                e,
                package_name=package_name,
                app_recovery_id=app_recovery_id,
            )

    def cancel_app_recovery(
        self,
        package_name: str,
        app_recovery_id: str,
    ) -> AppRecoveryResult:
        """Cancel an app recovery action.

        Args:
            package_name: App package name.
            app_recovery_id: App recovery action ID.

        Returns:
            The result of the cancel action.
        """
        self._logger.info(
            "Canceling app recovery",
            package_name=package_name,
            app_recovery_id=app_recovery_id,
        )
        service = self._get_service()

        try:
            self._execute(
                service.apprecovery().cancel(
                    packageName=package_name,
                    appRecoveryId=app_recovery_id,
                    body={},
                )
            )
            return AppRecoveryResult(
                success=True,
                package_name=package_name,
                app_recovery_id=app_recovery_id,
                message="App recovery canceled",
            )

        except Exception as e:
            return self._fail_result(
                AppRecoveryResult,
                "Failed to cancel app recovery",
                e,
                package_name=package_name,
                app_recovery_id=app_recovery_id,
            )

    def add_app_recovery_targeting(
        self,
        package_name: str,
        app_recovery_id: str,
        targeting: dict[str, Any],
    ) -> AppRecoveryResult:
        """Add targeting to an app recovery action.

        Args:
            package_name: App package name.
            app_recovery_id: App recovery action ID.
            targeting: AddTargetingRequest resource body (e.g. a
                ``targetingUpdate`` object).

        Returns:
            The result of the add-targeting action.
        """
        self._logger.info(
            "Adding app recovery targeting",
            package_name=package_name,
            app_recovery_id=app_recovery_id,
        )
        service = self._get_service()

        try:
            self._execute(
                service.apprecovery().addTargeting(
                    packageName=package_name,
                    appRecoveryId=app_recovery_id,
                    body=targeting,
                )
            )
            return AppRecoveryResult(
                success=True,
                package_name=package_name,
                app_recovery_id=app_recovery_id,
                message="App recovery targeting added",
            )

        except Exception as e:
            return self._fail_result(
                AppRecoveryResult,
                "Failed to add app recovery targeting",
                e,
                package_name=package_name,
                app_recovery_id=app_recovery_id,
            )

    # =========================================================================
    # Generated APKs API
    # =========================================================================

    def list_generated_apks(
        self,
        package_name: str,
        version_code: int,
        apk_type: str | None = None,
    ) -> list[GeneratedApksDownload]:
        """List the downloadable APKs generated from an app bundle version.

        Google Play generates split, standalone, universal, asset-pack-slice,
        and recovery APKs from an uploaded app bundle. This flattens the
        per-signing-key response into one item per downloadable APK.

        The unfiltered list can run to hundreds of rows for a single bundle.
        Pass ``apk_type`` to keep one kind only: ``apk_type="universal"``
        returns only the universal APK (one per signing key, usually a single
        row).

        Args:
            package_name: App package name.
            version_code: Version code of the app bundle.
            apk_type: Return only APKs of this type: split, standalone,
                universal, asset_pack_slice or recovery. None (the default)
                returns every type.

        Returns:
            List of downloadable generated APKs, each with its download ID and type.

        Raises:
            PlayStoreClientError: if ``apk_type`` is not one of the types above
                (raised before any API call), or if the API call fails.
        """
        wanted_types = _wanted_generated_apk_types(apk_type)
        self._logger.info(
            "Listing generated APKs",
            package_name=package_name,
            version_code=version_code,
            apk_type=apk_type,
        )
        service = self._get_service()

        try:
            result = self._execute(
                service.generatedapks().list(packageName=package_name, versionCode=version_code)
            )

            # Each signing-key entry holds several sub-lists (plus optional
            # unprotected variants) and a single universal APK object; every
            # sub-entry carries a "downloadId". Flatten them all.
            return [
                GeneratedApksDownload(
                    package_name=package_name,
                    version_code=version_code,
                    download_id=download_id,
                    apk_type=kind,
                )
                for entry in result.get("generatedApks", [])
                for kind in wanted_types
                for download_id in _generated_apk_download_ids(entry, kind)
            ]

        except HttpError as e:
            self._logger.exception("Failed to list generated APKs", error=str(e))
            raise PlayStoreClientError(f"Failed to list generated APKs: {e.reason}") from e

    def _confine_download_path(self, destination_path: str) -> str:
        """Validate and canonicalize a download destination.

        Downloads are **always** confined to a base directory — the resolved
        destination must stay within it, or a :class:`PlayStoreClientError` is
        raised (path-traversal / arbitrary-file-overwrite protection). The base
        is ``PLAY_STORE_MCP_DOWNLOAD_DIR`` when set, otherwise the server's
        current working directory. There is no "write anywhere" mode: a caller
        can never write outside the base in a single call; point the base
        elsewhere via the env var if a different location is needed.

        Returns the realpath-canonicalized, confinement-checked destination.
        """
        base_real = os.path.realpath(self._download_dir or Path.cwd())
        dest_real = os.path.realpath(destination_path)
        try:
            within = os.path.commonpath([base_real, dest_real]) == base_real
        except ValueError:
            # Different drives / mixed path kinds — treat as outside.
            within = False
        if not within:
            self._logger.warning(
                "Blocked download outside the allowed directory",
                destination=destination_path,
                allowed_dir=base_real,
            )
            raise PlayStoreClientError(
                f"destination_path must be within the download directory ({base_real}); "
                "set PLAY_STORE_MCP_DOWNLOAD_DIR to change it"
            )
        return dest_real

    def _download_to_file(self, request: Any, destination_path: str) -> None:
        """Stream a media download request to ``destination_path`` atomically.

        The destination is first confined via :meth:`_confine_download_path`, so
        both the temporary ``.part`` file and the final file are written only to
        a validated location (never straight from user-controlled input).

        Writes to a temporary file in the same directory and renames it onto the
        destination only after the download completes successfully, so a failed
        or unauthorized download never truncates an existing file or leaves a
        partial one in its place.

        Each ``next_chunk()`` is guarded by ``_http_lock`` (per chunk, not for
        the whole download) so a download shares the non-thread-safe httplib2
        transport safely with concurrent calls on the shared client, without
        serializing an entire multi-hundred-MB download under one held lock.
        """
        safe_path = self._confine_download_path(destination_path)
        dest = Path(safe_path)
        tmp_fd, tmp_name = tempfile.mkstemp(
            dir=str(dest.parent), prefix=f".{dest.name}.", suffix=".part"
        )
        succeeded = False
        try:
            with os.fdopen(tmp_fd, "wb") as fh:
                downloader = MediaIoBaseDownload(fh, request)
                done = False
                while not done:
                    with self._http_lock:
                        try:
                            _status, done = downloader.next_chunk()
                        except _TRANSPORT_ERRORS:
                            self._drop_pooled_connections(request)
                            raise
            Path(tmp_name).replace(safe_path)
            succeeded = True
        finally:
            if not succeeded:
                with contextlib.suppress(OSError):
                    Path(tmp_name).unlink()

    def download_generated_apk(
        self,
        package_name: str,
        version_code: int,
        download_id: str,
        destination_path: str,
    ) -> DownloadResult:
        """Download a single generated APK to a local file.

        Args:
            package_name: App package name.
            version_code: Version code of the app bundle.
            download_id: Download ID identifying the generated APK (from
                :meth:`list_generated_apks`).
            destination_path: Local path to stream the APK bytes to.

        Returns:
            Download result with success status and destination path.
        """
        self._logger.info(
            "Downloading generated APK",
            package_name=package_name,
            version_code=version_code,
            download_id=download_id,
            destination_path=destination_path,
        )
        service = self._get_service()

        try:
            request = service.generatedapks().download(
                packageName=package_name,
                versionCode=version_code,
                downloadId=download_id,
                alt="media",
            )

            self._download_to_file(request, destination_path)

            return DownloadResult(
                success=True,
                destination_path=destination_path,
                message=f"Downloaded generated APK to {destination_path}",
            )

        except HttpError as e:
            return self._fail_result(
                DownloadResult,
                "Failed to download generated APK",
                e,
                destination_path=destination_path,
            )
        except OSError as e:
            return self._fail_result(
                DownloadResult,
                f"Failed to write generated APK to {destination_path}",
                e,
                destination_path=destination_path,
            )

    # =========================================================================
    # System APK Variants API
    # =========================================================================

    @staticmethod
    def _parse_system_apk_variant(
        package_name: str,
        version_code: int,
        data: dict[str, Any],
    ) -> SystemApkVariant:
        """Parse a Variant API resource into a SystemApkVariant model."""
        return SystemApkVariant(
            package_name=package_name,
            version_code=version_code,
            variant_id=data.get("variantId"),
            device_spec=data.get("deviceSpec"),
            options=data.get("options"),
        )

    def get_system_apk_variant(
        self,
        package_name: str,
        version_code: int,
        variant_id: int,
    ) -> SystemApkVariant:
        """Get a previously created system APK variant.

        Args:
            package_name: App package name.
            version_code: Version code of the app bundle.
            variant_id: ID of the system APK variant.

        Returns:
            The system APK variant.
        """
        self._logger.info(
            "Getting system APK variant",
            package_name=package_name,
            version_code=version_code,
            variant_id=variant_id,
        )
        service = self._get_service()

        try:
            data = self._execute(
                service.systemapks()
                .variants()
                .get(
                    packageName=package_name,
                    versionCode=version_code,
                    variantId=variant_id,
                )
            )
            return self._parse_system_apk_variant(package_name, version_code, data)

        except HttpError as e:
            self._logger.exception("Failed to get system APK variant", error=str(e))
            raise PlayStoreClientError(f"Failed to get system APK variant: {e.reason}") from e

    def list_system_apk_variants(
        self,
        package_name: str,
        version_code: int,
    ) -> list[SystemApkVariant]:
        """List previously created system APK variants for an app bundle version.

        Args:
            package_name: App package name.
            version_code: Version code of the app bundle.

        Returns:
            List of system APK variants.
        """
        self._logger.info(
            "Listing system APK variants",
            package_name=package_name,
            version_code=version_code,
        )
        service = self._get_service()

        try:
            result = self._execute(
                service.systemapks()
                .variants()
                .list(packageName=package_name, versionCode=version_code)
            )

            return [
                self._parse_system_apk_variant(package_name, version_code, variant_data)
                for variant_data in result.get("variants", [])
            ]

        except HttpError as e:
            self._logger.exception("Failed to list system APK variants", error=str(e))
            raise PlayStoreClientError(f"Failed to list system APK variants: {e.reason}") from e

    def create_system_apk_variant(
        self,
        package_name: str,
        version_code: int,
        variant: dict[str, Any],
    ) -> SystemApkVariant:
        """Create a system APK variant from an uploaded app bundle.

        Args:
            package_name: App package name.
            version_code: Version code of the app bundle.
            variant: Variant resource body (e.g. ``deviceSpec`` and ``options``).

        Returns:
            The created system APK variant.
        """
        self._logger.info(
            "Creating system APK variant",
            package_name=package_name,
            version_code=version_code,
        )
        service = self._get_service()

        try:
            data = self._execute(
                service.systemapks()
                .variants()
                .create(
                    packageName=package_name,
                    versionCode=version_code,
                    body=variant,
                )
            )
            return self._parse_system_apk_variant(package_name, version_code, data)

        except HttpError as e:
            self._logger.exception("Failed to create system APK variant", error=str(e))
            raise PlayStoreClientError(f"Failed to create system APK variant: {e.reason}") from e

    def download_system_apk_variant(
        self,
        package_name: str,
        version_code: int,
        variant_id: int,
        destination_path: str,
    ) -> DownloadResult:
        """Download a previously created system APK variant to a local file.

        Args:
            package_name: App package name.
            version_code: Version code of the app bundle.
            variant_id: ID of the system APK variant (from
                :meth:`list_system_apk_variants`).
            destination_path: Local path to stream the APK bytes to.

        Returns:
            Download result with success status and destination path.
        """
        self._logger.info(
            "Downloading system APK variant",
            package_name=package_name,
            version_code=version_code,
            variant_id=variant_id,
            destination_path=destination_path,
        )
        service = self._get_service()

        try:
            request = (
                service.systemapks()
                .variants()
                .download(
                    packageName=package_name,
                    versionCode=version_code,
                    variantId=variant_id,
                    alt="media",
                )
            )

            self._download_to_file(request, destination_path)

            return DownloadResult(
                success=True,
                destination_path=destination_path,
                message=f"Downloaded system APK variant to {destination_path}",
            )

        except HttpError as e:
            return self._fail_result(
                DownloadResult,
                "Failed to download system APK variant",
                e,
                destination_path=destination_path,
            )
        except OSError as e:
            return self._fail_result(
                DownloadResult,
                f"Failed to write system APK variant to {destination_path}",
                e,
                destination_path=destination_path,
            )

    # =========================================================================
    # Internal App Sharing API
    # =========================================================================

    @staticmethod
    def _parse_internal_app_sharing_artifact(
        package_name: str,
        data: dict[str, Any],
    ) -> InternalAppSharingArtifact:
        """Parse an InternalAppSharingArtifact API resource into a model."""
        return InternalAppSharingArtifact(
            package_name=package_name,
            download_url=data.get("downloadUrl"),
            certificate_fingerprint=data.get("certificateFingerprint"),
            sha256=data.get("sha256"),
        )

    def upload_internal_app_sharing_apk(
        self,
        package_name: str,
        apk_path: str,
    ) -> InternalAppSharingArtifact:
        """Upload an APK to internal app sharing.

        Args:
            package_name: App package name.
            apk_path: Local path to the APK file.

        Returns:
            The uploaded internal app sharing artifact.
        """
        self._logger.info(
            "Uploading internal app sharing APK",
            package_name=package_name,
            apk_path=apk_path,
        )
        service = self._get_service()

        try:
            media = MediaFileUpload(
                apk_path,
                mimetype=_MIME_TYPE_APK,
                resumable=True,
            )
            data = self._execute(
                service.internalappsharingartifacts().uploadapk(
                    packageName=package_name, media_body=media
                )
            )
            return self._parse_internal_app_sharing_artifact(package_name, data)

        except HttpError as e:
            self._logger.exception("Failed to upload internal app sharing APK", error=str(e))
            raise PlayStoreClientError(
                f"Failed to upload internal app sharing APK: {e.reason}"
            ) from e

    def upload_internal_app_sharing_bundle(
        self,
        package_name: str,
        bundle_path: str,
    ) -> InternalAppSharingArtifact:
        """Upload an app bundle (.aab) to internal app sharing.

        Args:
            package_name: App package name.
            bundle_path: Local path to the app bundle (.aab) file.

        Returns:
            The uploaded internal app sharing artifact.
        """
        self._logger.info(
            "Uploading internal app sharing bundle",
            package_name=package_name,
            bundle_path=bundle_path,
        )
        service = self._get_service()

        try:
            media = MediaFileUpload(
                bundle_path,
                mimetype=_MIME_TYPE_AAB,
                resumable=True,
            )
            data = self._execute(
                service.internalappsharingartifacts().uploadbundle(
                    packageName=package_name, media_body=media
                )
            )
            return self._parse_internal_app_sharing_artifact(package_name, data)

        except HttpError as e:
            self._logger.exception("Failed to upload internal app sharing bundle", error=str(e))
            raise PlayStoreClientError(
                f"Failed to upload internal app sharing bundle: {e.reason}"
            ) from e
