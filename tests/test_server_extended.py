"""Extended tests for server.py — covers MCP tool handlers and lifespan."""

from __future__ import annotations

import base64
import json
import os
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from play_store_mcp.client import PlayStoreClient, PlayStoreClientError
from play_store_mcp.models import (
    AppDetails,
    BatchDeploymentResult,
    DeploymentResult,
    ExpansionFile,
    InAppProduct,
    Listing,
    ListingUpdateResult,
    Order,
    Release,
    Review,
    ReviewReplyResult,
    SubscriptionProduct,
    SubscriptionPurchase,
    TesterInfo,
    TrackInfo,
    ValidationResult,
    VoidedPurchase,
)
from play_store_mcp.server import (
    batch_deploy,
    deploy_app,
    deploy_app_multilang,
    get_app_details,
    get_expansion_file,
    get_in_app_product,
    get_listing,
    get_order,
    get_releases,
    get_reviews,
    get_testers,
    halt_release,
    list_all_listings,
    list_in_app_products,
    list_subscriptions,
    list_voided_purchases,
    mcp,
    promote_release,
    reply_to_review,
    update_listing,
    update_rollout,
    update_testers,
    validate_listing_text,
    validate_package_name,
    validate_track,
)


def test_server_uses_fastmcp_and_registers_all_tools() -> None:
    """The server is built on the standalone fastmcp package with all 120 tools.

    Depends on conftest.py pinning CODE_MODE=0 for the test process, since
    `server.mcp` is a module-level singleton built once at import time and
    CODE_MODE now defaults to enabled (meta-tool surface) in production.
    """
    import asyncio

    import fastmcp

    from play_store_mcp import server

    assert isinstance(server.mcp, fastmcp.FastMCP)
    tools = asyncio.run(server.mcp.list_tools())  # Sequence[Tool]
    assert len(tools) == 120


@pytest.fixture
def mock_client() -> MagicMock:
    """Create a mock PlayStoreClient."""
    return MagicMock(spec=PlayStoreClient)


@pytest.fixture
def tmp_apk(tmp_path: Any) -> str:
    """Create a temporary APK file for deploy tests."""
    apk = tmp_path / "app.apk"
    apk.write_bytes(b"fake apk")
    return str(apk)


@pytest.fixture
def tmp_aab(tmp_path: Any) -> str:
    """Create a temporary AAB file for deploy tests."""
    aab = tmp_path / "app.aab"
    aab.write_bytes(b"fake aab")
    return str(aab)


@pytest.fixture(autouse=True)
def _patch_mcp_context(mock_client: MagicMock, monkeypatch: pytest.MonkeyPatch) -> None:
    """Route get_client_from_context to the mock client for tool tests."""
    from play_store_mcp import server

    monkeypatch.setattr(server, "get_http_headers", dict)
    monkeypatch.setitem(server._shared_state, "client", mock_client)


# =========================================================================
# Lifespan
# =========================================================================


class TestLifespan:
    """Test server lifespan."""

    @pytest.mark.asyncio
    async def test_lifespan_success(self) -> None:
        """Test successful lifespan initialization."""
        from play_store_mcp.server import lifespan

        mock_server = MagicMock()

        with (
            patch("play_store_mcp.server.PlayStoreClient") as MockClient,
            patch("play_store_mcp.server.PlayStoreClientError", PlayStoreClientError),
        ):
            instance = MockClient.return_value
            instance._get_service.return_value = MagicMock()

            async with lifespan(mock_server) as ctx:
                assert "client" in ctx
                assert ctx["client"] is instance

    @pytest.mark.asyncio
    async def test_lifespan_credentials_failure(self) -> None:
        """Test lifespan when credentials fail."""
        from play_store_mcp.server import lifespan

        mock_server = MagicMock()

        with (
            patch("play_store_mcp.server.PlayStoreClient") as MockClient,
            patch("play_store_mcp.server.PlayStoreClientError", PlayStoreClientError),
        ):
            instance = MockClient.return_value
            instance._get_service.side_effect = PlayStoreClientError("bad creds")

            async with lifespan(mock_server) as ctx:
                assert "client" in ctx
                # Client should be None on failure
                assert ctx["client"] is None


# =========================================================================
# Publishing tools
# =========================================================================


class TestDeployAppTool:
    """Test deploy_app server tool."""

    def test_deploy_app(self, mock_client: MagicMock, tmp_apk: str) -> None:
        """Test deploy_app tool."""
        mock_client.deploy_app.return_value = DeploymentResult(
            success=True,
            package_name="com.example.app",
            track="internal",
            version_code=100,
            message="Deployed",
        )

        result = deploy_app("com.example.app", "internal", tmp_apk)

        mock_client.deploy_app.assert_called_once_with(
            package_name="com.example.app",
            track="internal",
            file_path=tmp_apk,
            release_notes=None,
            release_notes_language="en-US",
            rollout_percentage=100.0,
        )
        assert result["success"] is True
        assert result["version_code"] == 100

    def test_deploy_app_multilang(self, mock_client: MagicMock, tmp_aab: str) -> None:
        """Test deploy_app_multilang tool."""
        mock_client.deploy_app.return_value = DeploymentResult(
            success=True,
            package_name="com.example.app",
            track="beta",
            version_code=101,
            message="Deployed",
        )

        notes = {"en-US": "Notes", "es-ES": "Notas"}
        result = deploy_app_multilang(
            "com.example.app",
            "beta",
            tmp_aab,
            notes,
        )

        mock_client.deploy_app.assert_called_once_with(
            package_name="com.example.app",
            track="beta",
            file_path=tmp_aab,
            release_notes=notes,
            rollout_percentage=100.0,
        )
        assert result["success"] is True


class TestPromoteReleaseTool:
    """Test promote_release server tool."""

    def test_promote_release(self, mock_client: MagicMock) -> None:
        """Test promote_release tool."""
        mock_client.promote_release.return_value = DeploymentResult(
            success=True,
            package_name="com.example.app",
            track="production",
            version_code=100,
            message="Promoted",
        )

        result = promote_release("com.example.app", "beta", "production", 100)

        mock_client.promote_release.assert_called_once_with(
            package_name="com.example.app",
            from_track="beta",
            to_track="production",
            version_code=100,
            rollout_percentage=100.0,
        )
        assert result["success"] is True


class TestGetReleasesTool:
    """Test get_releases server tool."""

    def test_get_releases(self, mock_client: MagicMock) -> None:
        """Test get_releases tool."""
        mock_client.get_releases.return_value = [
            TrackInfo(
                track="production",
                releases=[
                    Release(
                        package_name="com.example.app",
                        track="production",
                        status="completed",
                        version_codes=[100],
                    )
                ],
            )
        ]

        result = get_releases("com.example.app")

        mock_client.get_releases.assert_called_once_with("com.example.app")
        assert len(result) == 1
        assert result[0]["track"] == "production"


class TestHaltReleaseTool:
    """Test halt_release server tool."""

    def test_halt_release(self, mock_client: MagicMock) -> None:
        """Test halt_release tool."""
        mock_client.halt_release.return_value = DeploymentResult(
            success=True,
            package_name="com.example.app",
            track="production",
            version_code=100,
            message="Halted",
        )

        result = halt_release("com.example.app", "production", 100)

        mock_client.halt_release.assert_called_once_with(
            package_name="com.example.app",
            track="production",
            version_code=100,
        )
        assert result["success"] is True


class TestUpdateRolloutTool:
    """Test update_rollout server tool."""

    def test_update_rollout(self, mock_client: MagicMock) -> None:
        """Test update_rollout tool."""
        mock_client.update_rollout.return_value = DeploymentResult(
            success=True,
            package_name="com.example.app",
            track="production",
            version_code=100,
            message="Updated",
        )

        result = update_rollout("com.example.app", "production", 100, 50.0)

        mock_client.update_rollout.assert_called_once_with(
            package_name="com.example.app",
            track="production",
            version_code=100,
            rollout_percentage=50.0,
        )
        assert result["success"] is True


class TestGetAppDetailsTool:
    """Test get_app_details server tool."""

    def test_get_app_details(self, mock_client: MagicMock) -> None:
        """Test get_app_details tool."""
        mock_client.get_app_details.return_value = AppDetails(
            package_name="com.example.app",
            title="My App",
        )

        result = get_app_details("com.example.app")

        mock_client.get_app_details.assert_called_once_with("com.example.app", "en-US")
        assert result["title"] == "My App"


# =========================================================================
# Reviews tools
# =========================================================================


class TestReviewsTools:
    """Test review server tools."""

    def test_get_reviews(self, mock_client: MagicMock) -> None:
        """Test get_reviews tool."""
        mock_client.get_reviews.return_value = [
            Review(
                review_id="r1",
                author_name="User",
                star_rating=5,
                comment="Great!",
                language="en",
            )
        ]

        result = get_reviews("com.example.app")

        mock_client.get_reviews.assert_called_once_with(
            package_name="com.example.app",
            max_results=50,
            translation_language=None,
        )
        assert len(result) == 1
        assert result[0]["star_rating"] == 5

    def test_get_reviews_with_options(self, mock_client: MagicMock) -> None:
        """Test get_reviews with max_results and translation."""
        mock_client.get_reviews.return_value = []

        result = get_reviews("com.example.app", max_results=10, translation_language="es")

        assert result == []
        mock_client.get_reviews.assert_called_once_with(
            package_name="com.example.app",
            max_results=10,
            translation_language="es",
        )

    def test_get_reviews_caps_at_100(self, mock_client: MagicMock) -> None:
        """Test that max_results is capped at 100."""
        mock_client.get_reviews.return_value = []

        get_reviews("com.example.app", max_results=200)

        mock_client.get_reviews.assert_called_once_with(
            package_name="com.example.app",
            max_results=100,
            translation_language=None,
        )

    def test_reply_to_review(self, mock_client: MagicMock) -> None:
        """Test reply_to_review tool."""
        mock_client.reply_to_review.return_value = ReviewReplyResult(
            success=True,
            review_id="r1",
            message="Replied",
        )

        result = reply_to_review("com.example.app", "r1", "Thanks!")

        mock_client.reply_to_review.assert_called_once_with(
            package_name="com.example.app",
            review_id="r1",
            reply_text="Thanks!",
        )
        assert result["success"] is True


# =========================================================================
# Subscription tools
# =========================================================================


class TestSubscriptionTools:
    """Test subscription server tools."""

    def test_list_subscriptions(self, mock_client: MagicMock) -> None:
        """Test list_subscriptions tool."""
        mock_client.list_subscriptions.return_value = [
            SubscriptionProduct(
                product_id="premium",
                package_name="com.example.app",
            )
        ]

        result = list_subscriptions("com.example.app")

        mock_client.list_subscriptions.assert_called_once_with("com.example.app")
        assert len(result) == 1
        assert result[0]["product_id"] == "premium"

    @staticmethod
    def _subscription_with_regional_prices() -> SubscriptionProduct:
        regional = [
            {"regionCode": code, "price": {"currencyCode": "USD", "units": "4"}}
            for code in ("US", "CA", "GB")
        ]
        return SubscriptionProduct(
            product_id="premium",
            package_name="com.example.app",
            base_plans=[
                {
                    "basePlanId": "monthly",
                    "state": "ACTIVE",
                    "otherRegionsConfig": {"usdPrice": {"units": "4"}},
                    "regionalConfigs": regional,
                },
                {"basePlanId": "draft", "state": "DRAFT"},
            ],
        )

    def test_list_subscriptions_summarizes_regional_prices_by_default(
        self, mock_client: MagicMock
    ) -> None:
        """The ~170-region price table is replaced with a count to keep results small."""
        mock_client.list_subscriptions.return_value = [self._subscription_with_regional_prices()]

        monthly, draft = list_subscriptions("com.example.app")[0]["base_plans"]

        assert "regionalConfigs" not in monthly
        assert monthly["regionalConfigCount"] == 3
        assert monthly["basePlanId"] == "monthly"
        assert monthly["otherRegionsConfig"] == {"usdPrice": {"units": "4"}}
        assert draft == {"basePlanId": "draft", "state": "DRAFT"}

    def test_list_subscriptions_can_include_regional_prices(self, mock_client: MagicMock) -> None:
        mock_client.list_subscriptions.return_value = [self._subscription_with_regional_prices()]

        monthly = list_subscriptions("com.example.app", include_regional_prices=True)[0][
            "base_plans"
        ][0]

        assert len(monthly["regionalConfigs"]) == 3
        assert "regionalConfigCount" not in monthly

    def test_get_subscription_status(self, mock_client: MagicMock) -> None:
        """Test get_subscription_status tool."""
        from play_store_mcp.server import get_subscription_status

        mock_client.get_subscription_purchase.return_value = SubscriptionPurchase(
            package_name="com.example.app",
            subscription_id="premium",
            purchase_token="tok123",
            auto_renewing=True,
        )

        result = get_subscription_status("com.example.app", "premium", "tok123")

        mock_client.get_subscription_purchase.assert_called_once_with(
            package_name="com.example.app",
            subscription_id="premium",
            token="tok123",
        )
        assert result["auto_renewing"] is True

    def test_list_voided_purchases(self, mock_client: MagicMock) -> None:
        """Test list_voided_purchases tool."""
        mock_client.list_voided_purchases.return_value = [
            VoidedPurchase(
                package_name="com.example.app",
                purchase_token="tok1",
            )
        ]

        result = list_voided_purchases("com.example.app")

        mock_client.list_voided_purchases.assert_called_once_with(
            package_name="com.example.app",
            max_results=100,
            start_time_millis=None,
            end_time_millis=None,
            include_subscriptions=True,
            include_partial_refunds=False,
        )
        assert len(result) == 1

    def test_list_voided_purchases_tool_passes_new_params(self, mock_client: MagicMock) -> None:
        """The tool forwards the time filters and the subscription/partial flags."""
        mock_client.list_voided_purchases.return_value = []

        list_voided_purchases(
            "com.example.app",
            max_results=5,
            start_time_millis=1700000000000,
            end_time_millis=1700086400000,
            include_subscriptions=False,
            include_partial_refunds=True,
        )

        mock_client.list_voided_purchases.assert_called_once_with(
            package_name="com.example.app",
            max_results=5,
            start_time_millis=1700000000000,
            end_time_millis=1700086400000,
            include_subscriptions=False,
            include_partial_refunds=True,
        )


# =========================================================================
# In-App Products tools
# =========================================================================


class TestInAppProductsTools:
    """Test in-app products server tools."""

    def test_list_in_app_products(self, mock_client: MagicMock) -> None:
        """Test list_in_app_products tool."""
        mock_client.list_in_app_products.return_value = [
            InAppProduct(
                sku="premium",
                package_name="com.example.app",
                product_type="managedProduct",
            )
        ]

        result = list_in_app_products("com.example.app")

        mock_client.list_in_app_products.assert_called_once_with("com.example.app")
        assert len(result) == 1

    def test_get_in_app_product(self, mock_client: MagicMock) -> None:
        """Test get_in_app_product tool."""
        mock_client.get_in_app_product.return_value = InAppProduct(
            sku="premium",
            package_name="com.example.app",
            product_type="managedProduct",
            title="Premium",
        )

        result = get_in_app_product("com.example.app", "premium")

        mock_client.get_in_app_product.assert_called_once_with("com.example.app", "premium")
        assert result["title"] == "Premium"


# =========================================================================
# Store Listings tools
# =========================================================================


class TestListingsTools:
    """Test store listings server tools."""

    def test_get_listing(self, mock_client: MagicMock) -> None:
        """Test get_listing tool."""
        mock_client.get_listing.return_value = Listing(
            language="en-US",
            title="My App",
        )

        result = get_listing("com.example.app")

        mock_client.get_listing.assert_called_once_with("com.example.app", "en-US")
        assert result["title"] == "My App"

    def test_update_listing(self, mock_client: MagicMock) -> None:
        """Test update_listing tool."""
        mock_client.update_listing.return_value = ListingUpdateResult(
            success=True,
            package_name="com.example.app",
            language="en-US",
            message="Updated",
        )

        result = update_listing("com.example.app", "en-US", title="New Title")

        mock_client.update_listing.assert_called_once_with(
            package_name="com.example.app",
            language="en-US",
            title="New Title",
            full_description=None,
            short_description=None,
            video=None,
        )
        assert result["success"] is True

    def test_list_all_listings(self, mock_client: MagicMock) -> None:
        """Test list_all_listings tool."""
        mock_client.list_all_listings.return_value = [
            Listing(language="en-US", title="My App"),
            Listing(language="es-ES", title="Mi App"),
        ]

        result = list_all_listings("com.example.app")

        mock_client.list_all_listings.assert_called_once_with("com.example.app")
        assert len(result) == 2


# =========================================================================
# Testers tools
# =========================================================================


class TestTestersTools:
    """Test testers server tools."""

    def test_get_testers(self, mock_client: MagicMock) -> None:
        """Test get_testers tool."""
        mock_client.get_testers.return_value = TesterInfo(
            track="beta",
            google_groups=["test@example.com"],
        )

        result = get_testers("com.example.app", "beta")

        mock_client.get_testers.assert_called_once_with("com.example.app", "beta")
        assert len(result["google_groups"]) == 1

    def test_update_testers(self, mock_client: MagicMock) -> None:
        """Test update_testers tool."""
        mock_client.update_testers.return_value = {
            "success": True,
            "package_name": "com.example.app",
            "track": "beta",
            "message": "Updated",
        }

        result = update_testers("com.example.app", "beta", ["test@example.com"])

        mock_client.update_testers.assert_called_once_with(
            "com.example.app", "beta", ["test@example.com"]
        )
        assert result["success"] is True


# =========================================================================
# Orders tools
# =========================================================================


class TestOrdersTools:
    """Test orders server tools."""

    def test_get_order(self, mock_client: MagicMock) -> None:
        """Test get_order tool."""
        mock_client.get_order.return_value = Order(
            order_id="order-123",
            package_name="com.example.app",
            product_id="premium",
        )

        result = get_order("com.example.app", "order-123")

        mock_client.get_order.assert_called_once_with("com.example.app", "order-123")
        assert result["order_id"] == "order-123"


# =========================================================================
# Expansion Files tools
# =========================================================================


class TestExpansionFilesTools:
    """Test expansion files server tools."""

    def test_get_expansion_file(self, mock_client: MagicMock) -> None:
        """Test get_expansion_file tool."""
        mock_client.get_expansion_file.return_value = ExpansionFile(
            version_code=100,
            expansion_file_type="main",
            file_size=104857600,
        )

        result = get_expansion_file("com.example.app", 100)

        mock_client.get_expansion_file.assert_called_once_with("com.example.app", 100, "main")
        assert result["file_size"] == 104857600


# =========================================================================
# Validation tools
# =========================================================================


class TestValidationTools:
    """Test validation server tools."""

    def test_validate_package_name_valid(self, mock_client: MagicMock) -> None:
        """Test validate_package_name with valid name."""
        mock_client.validate_package_name.return_value = []

        result = validate_package_name("com.example.app")

        mock_client.validate_package_name.assert_called_once_with("com.example.app")
        assert result["valid"] is True
        assert result["errors"] == []

    def test_validate_package_name_invalid(self, mock_client: MagicMock) -> None:
        """Test validate_package_name with invalid name."""
        mock_client.validate_package_name.return_value = [
            ValidationResult(field="package_name", message="Bad name", value="bad")
        ]

        result = validate_package_name("bad")

        mock_client.validate_package_name.assert_called_once_with("bad")
        assert result["valid"] is False
        assert len(result["errors"]) == 1

    def test_validate_track_valid(self, mock_client: MagicMock) -> None:
        """Test validate_track with valid track."""
        mock_client.validate_track.return_value = []

        result = validate_track("production")

        mock_client.validate_track.assert_called_once_with("production", allow_custom=False)
        assert result["valid"] is True

    def test_validate_track_tool_forwards_allow_custom(self, mock_client: MagicMock) -> None:
        """allow_custom is passed through to the client validator."""
        mock_client.validate_track.return_value = []

        result = validate_track("My Closed Track", allow_custom=True)

        mock_client.validate_track.assert_called_once_with("My Closed Track", allow_custom=True)
        assert result["valid"] is True

    def test_validate_listing_text(self, mock_client: MagicMock) -> None:
        """Test validate_listing_text."""
        mock_client.validate_listing_text.return_value = []

        result = validate_listing_text(title="My App")

        mock_client.validate_listing_text.assert_called_once_with("My App", None, None)
        assert result["valid"] is True


# =========================================================================
# Batch deploy tool
# =========================================================================


class TestBatchDeployTool:
    """Test batch_deploy server tool."""

    def test_batch_deploy(self, mock_client: MagicMock, tmp_apk: str) -> None:
        """Test batch_deploy tool."""
        mock_client.batch_deploy.return_value = BatchDeploymentResult(
            success=True,
            results=[],
            successful_count=2,
            failed_count=0,
            message="All good",
        )

        result = batch_deploy(
            "com.example.app",
            tmp_apk,
            ["internal", "alpha"],
        )

        mock_client.batch_deploy.assert_called_once_with(
            package_name="com.example.app",
            file_path=tmp_apk,
            tracks=["internal", "alpha"],
            release_notes=None,
            rollout_percentages=None,
        )
        assert result["success"] is True
        assert result["successful_count"] == 2


# =========================================================================
# Server main entry point
# =========================================================================


class TestServerMain:
    """Test server main function."""

    def test_main_runs_stdio_by_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """main() runs the stdio transport with no host/port kwargs."""
        from play_store_mcp import server

        calls: dict[str, Any] = {}
        monkeypatch.setattr(server.mcp, "run", lambda **kw: calls.update(kw))
        server.main(["--transport", "stdio"])
        assert calls == {"transport": "stdio"}

    def test_main_passes_host_port_for_network_transport(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A network transport forwards transport/host/port to _run_http()."""
        from play_store_mcp import server

        calls: dict[str, Any] = {}

        def fake_run_http(transport: str, host: str, port: int) -> None:
            calls.update(transport=transport, host=host, port=port)

        monkeypatch.setattr(server, "_run_http", fake_run_http)
        server.main(["--transport", "streamable-http", "--host", "192.168.1.10", "--port", "9999"])
        assert calls["transport"] == "streamable-http"
        assert calls["host"] == "192.168.1.10"
        assert calls["port"] == 9999

    def test_get_subscription_status_tool(self, mock_client: MagicMock) -> None:
        """Test get_subscription_status tool."""
        from play_store_mcp.server import get_subscription_status

        mock_client.get_subscription_purchase.return_value = SubscriptionPurchase(
            package_name="com.example.app",
            subscription_id="sub1",
            purchase_token="tok",
        )

        result = get_subscription_status("com.example.app", "sub1", "tok")

        mock_client.get_subscription_purchase.assert_called_once_with(
            package_name="com.example.app",
            subscription_id="sub1",
            token="tok",
        )
        assert result["subscription_id"] == "sub1"


# =========================================================================
# _run_http — DNS-rebinding protection via TrustedHostMiddleware
# =========================================================================


def test_run_http_adds_trusted_host_middleware(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    """Without the disable env var, _run_http attaches TrustedHostMiddleware."""
    from starlette.middleware.trustedhost import TrustedHostMiddleware

    from play_store_mcp import server

    monkeypatch.delenv("PLAY_STORE_MCP_DISABLE_DNS_REBINDING", raising=False)
    monkeypatch.setenv("PLAY_STORE_MCP_DOWNLOAD_DIR", str(tmp_path))
    captured: dict[str, Any] = {}

    def fake_http_app(**kwargs: Any) -> str:
        captured.update(kwargs)
        return "ASGI_APP"

    class FakeUvicorn:
        @staticmethod
        def run(*args: Any, **kwargs: Any) -> None:
            captured["served"] = (args, kwargs)

    monkeypatch.setattr(server.mcp, "http_app", fake_http_app)
    monkeypatch.setattr(server, "uvicorn", FakeUvicorn)

    server._run_http("streamable-http", "127.0.0.1", 8000)

    classes = [m.cls for m in captured["middleware"]]
    assert TrustedHostMiddleware in classes


def test_run_http_skips_middleware_when_disabled(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    """With the disable env var set, _run_http attaches no middleware."""
    from play_store_mcp import server

    monkeypatch.setenv("PLAY_STORE_MCP_DISABLE_DNS_REBINDING", "1")
    monkeypatch.setenv("PLAY_STORE_MCP_DOWNLOAD_DIR", str(tmp_path))
    captured: dict[str, Any] = {}

    def fake_http_app(**kwargs: Any) -> str:
        captured.update(kwargs)
        return "ASGI_APP"

    class FakeUvicorn:
        @staticmethod
        def run(*_args: Any, **_kwargs: Any) -> None:
            pass

    monkeypatch.setattr(server.mcp, "http_app", fake_http_app)
    monkeypatch.setattr(server, "uvicorn", FakeUvicorn)

    server._run_http("streamable-http", "127.0.0.1", 8000)
    assert captured.get("middleware") in (None, [])


def test_run_http_wildcard_bind_stays_localhost_only(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    """A wildcard bind (0.0.0.0) must not put the literal wildcard in allowed_hosts."""
    from play_store_mcp import server

    monkeypatch.delenv("PLAY_STORE_MCP_DISABLE_DNS_REBINDING", raising=False)
    monkeypatch.setenv("PLAY_STORE_MCP_DOWNLOAD_DIR", str(tmp_path))
    captured: dict[str, Any] = {}

    def fake_http_app(**kwargs: Any) -> str:
        captured.update(kwargs)
        return "ASGI_APP"

    class FakeUvicorn:
        @staticmethod
        def run(*_args: Any, **_kwargs: Any) -> None:
            pass

    monkeypatch.setattr(server.mcp, "http_app", fake_http_app)
    monkeypatch.setattr(server, "uvicorn", FakeUvicorn)

    server._run_http("streamable-http", "0.0.0.0", 8000)  # noqa: S104 — exercising wildcard branch

    allowed = captured["middleware"][0].kwargs["allowed_hosts"]
    assert "0.0.0.0" not in allowed  # noqa: S104
    assert "localhost" in allowed
    assert "127.0.0.1" in allowed


def test_run_http_warns_without_download_dir_but_starts(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without PLAY_STORE_MCP_DOWNLOAD_DIR a network transport warns but still starts.

    Downloads are confined by the client regardless (defaulting to the working
    directory), so the server must not crash on boot when the var is unset.
    """
    from play_store_mcp import server

    monkeypatch.delenv("PLAY_STORE_MCP_DOWNLOAD_DIR", raising=False)
    monkeypatch.delenv("PLAY_STORE_MCP_DISABLE_DNS_REBINDING", raising=False)
    captured: dict[str, Any] = {}

    def fake_http_app(**kwargs: Any) -> str:
        captured.update(kwargs)
        return "ASGI_APP"

    class FakeUvicorn:
        @staticmethod
        def run(*_args: Any, **_kwargs: Any) -> None:
            captured["served"] = True

    monkeypatch.setattr(server.mcp, "http_app", fake_http_app)
    monkeypatch.setattr(server, "uvicorn", FakeUvicorn)

    # Must not raise SystemExit; the server proceeds to serve.
    server._run_http("streamable-http", "127.0.0.1", 8000)
    assert captured.get("served") is True


def _stub_run_http_startup(monkeypatch: pytest.MonkeyPatch, server: Any) -> None:
    """Stub out the ASGI app/uvicorn bits of _run_http so it returns immediately."""

    def fake_http_app(**_kwargs: Any) -> str:
        return "ASGI_APP"

    class FakeUvicorn:
        @staticmethod
        def run(*_args: Any, **_kwargs: Any) -> None:
            pass

    monkeypatch.setattr(server.mcp, "http_app", fake_http_app)
    monkeypatch.setattr(server, "uvicorn", FakeUvicorn)


@pytest.mark.parametrize("admin_token", ["short", "a" * 15])
def test_run_http_warns_on_weak_admin_token(
    admin_token: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    """A PLAY_STORE_MCP_ADMIN_TOKEN under the recommended minimum length logs a warning."""
    from play_store_mcp import server

    monkeypatch.setenv("PLAY_STORE_MCP_ADMIN_TOKEN", admin_token)
    monkeypatch.setenv("PLAY_STORE_MCP_DOWNLOAD_DIR", str(tmp_path))
    _stub_run_http_startup(monkeypatch, server)

    with patch.object(server.logger, "warning") as mock_warning:
        server._run_http("streamable-http", "127.0.0.1", 8000)

    messages = [call.args[0] for call in mock_warning.call_args_list]
    assert any("PLAY_STORE_MCP_ADMIN_TOKEN is shorter than recommended" in m for m in messages)


def test_run_http_no_warning_for_strong_admin_token(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    """An admin token at or above the recommended minimum length logs no warning."""
    from play_store_mcp import server

    monkeypatch.setenv("PLAY_STORE_MCP_ADMIN_TOKEN", "a" * 32)
    monkeypatch.setenv("PLAY_STORE_MCP_DOWNLOAD_DIR", str(tmp_path))
    _stub_run_http_startup(monkeypatch, server)

    with patch.object(server.logger, "warning") as mock_warning:
        server._run_http("streamable-http", "127.0.0.1", 8000)

    messages = [call.args[0] for call in mock_warning.call_args_list]
    assert not any("PLAY_STORE_MCP_ADMIN_TOKEN" in m for m in messages)


def test_run_http_no_warning_when_admin_token_unset(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    """No admin token configured logs no admin-token warning (loopback-only mode is not weak)."""
    from play_store_mcp import server

    monkeypatch.delenv("PLAY_STORE_MCP_ADMIN_TOKEN", raising=False)
    monkeypatch.setenv("PLAY_STORE_MCP_DOWNLOAD_DIR", str(tmp_path))
    _stub_run_http_startup(monkeypatch, server)

    with patch.object(server.logger, "warning") as mock_warning:
        server._run_http("streamable-http", "127.0.0.1", 8000)

    messages = [call.args[0] for call in mock_warning.call_args_list]
    assert not any("PLAY_STORE_MCP_ADMIN_TOKEN" in m for m in messages)


@pytest.mark.parametrize(
    ("host", "expected"),
    [
        ("0.0.0.0", True),  # noqa: S104 — testing wildcard detection
        ("::", True),
        ("", True),
        ("127.0.0.1", False),
        ("192.168.1.10", False),
        ("localhost", False),  # non-IP hostname → ValueError → not wildcard
    ],
)
def test_is_wildcard_bind(host: str, expected: bool) -> None:
    """_is_wildcard_bind flags unspecified/unset binds, not concrete hosts or names."""
    from play_store_mcp import server

    assert server._is_wildcard_bind(host) is expected


# =========================================================================
# get_client_from_context — header-based credentials
# =========================================================================


class TestGetClientFromContext:
    """get_client_from_context resolves per-request headers, then the shared client."""

    def test_json_header_credentials(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from play_store_mcp import server

        monkeypatch.setattr(
            server,
            "get_http_headers",
            lambda: {"x-google-credentials": '{"type": "service_account"}'},
        )
        created = {}

        def fake_client(credentials_json=None):
            created["creds"] = credentials_json
            return "CLIENT"

        monkeypatch.setattr(server, "PlayStoreClient", fake_client)
        assert server.get_client_from_context() == "CLIENT"
        assert created["creds"] == {"type": "service_account"}

    def test_invalid_json_header_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from play_store_mcp import server

        monkeypatch.setattr(
            server, "get_http_headers", lambda: {"x-google-credentials": "not-json"}
        )
        with pytest.raises(server.PlayStoreClientError, match="Invalid JSON"):
            server.get_client_from_context()

    def test_base64_header_credentials(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from play_store_mcp import server

        b64 = base64.b64encode(b'{"type":"service_account"}').decode()
        monkeypatch.setattr(
            server, "get_http_headers", lambda: {"x-google-credentials-base64": b64}
        )
        created = {}

        def fake_client(credentials_json=None):
            created["creds"] = credentials_json
            return "CLIENT"

        monkeypatch.setattr(server, "PlayStoreClient", fake_client)
        assert server.get_client_from_context() == "CLIENT"
        assert created["creds"] == {"type": "service_account"}

    def test_invalid_base64_header_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from play_store_mcp import server

        monkeypatch.setattr(
            server,
            "get_http_headers",
            lambda: {"x-google-credentials-base64": "!!!not-base64!!!"},
        )
        with pytest.raises(server.PlayStoreClientError, match="Invalid base64 or JSON"):
            server.get_client_from_context()

    def test_falls_back_to_shared_client(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from play_store_mcp import server

        monkeypatch.setattr(server, "get_http_headers", dict)
        monkeypatch.setitem(server._shared_state, "client", "SHARED")
        assert server.get_client_from_context() == "SHARED"

    def test_no_credentials_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from play_store_mcp import server

        monkeypatch.setattr(server, "get_http_headers", dict)
        monkeypatch.setitem(server._shared_state, "client", None)
        with pytest.raises(server.PlayStoreClientError, match="No credentials"):
            server.get_client_from_context()

    def test_json_header_with_spoofed_token_uri_blocked_on_first_use(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """End-to-end SSRF regression test for the X-Google-Credentials header.

        get_client_from_context() takes headers from any unauthenticated
        request and builds a real PlayStoreClient from them (unlike
        /credentials, which is gated). Confirm a spoofed token_uri is
        rejected the first time the resulting client is actually used
        (_get_service(), called at the top of every client method), before
        any outbound request using it could occur.
        """
        from play_store_mcp import server

        monkeypatch.setattr(
            server,
            "get_http_headers",
            lambda: {
                "x-google-credentials": (
                    '{"type": "service_account", "client_email": "test@example.com", '
                    '"token_uri": "https://attacker.example.com/steal"}'
                )
            },
        )

        client = server.get_client_from_context()
        with pytest.raises(server.PlayStoreClientError, match="Invalid token_uri"):
            client._get_service()


# =========================================================================
# Tool validation error returns
# =========================================================================


class TestToolValidationErrors:
    """Test that tools return {"error": ...} on validation failure."""

    def test_deploy_app_bad_extension(self, tmp_path: Any) -> None:
        """deploy_app rejects a non-apk/aab file."""
        bad = tmp_path / "app.txt"
        bad.write_text("x")

        result = deploy_app("com.example.app", "internal", str(bad))

        assert result["error"] == "file_path must be a .apk or .aab file"

    def test_deploy_app_file_not_found(self, tmp_path: Any) -> None:
        """deploy_app rejects a missing file."""
        missing = str(tmp_path / "missing.apk")

        result = deploy_app("com.example.app", "internal", missing)

        assert "File not found" in result["error"]

    def test_deploy_app_rollout_out_of_range(self, tmp_apk: str) -> None:
        """deploy_app rejects an out-of-range rollout percentage."""
        result = deploy_app("com.example.app", "internal", tmp_apk, rollout_percentage=150.0)

        assert result["error"] == "rollout_percentage must be between 0.0 and 100.0"

    def test_deploy_app_multilang_bad_extension(self, tmp_path: Any) -> None:
        """deploy_app_multilang rejects a non-apk/aab file."""
        bad = tmp_path / "app.txt"
        bad.write_text("x")

        result = deploy_app_multilang("com.example.app", "internal", str(bad), {"en-US": "notes"})

        assert result["error"] == "file_path must be a .apk or .aab file"

    def test_deploy_app_multilang_rollout_out_of_range(self, tmp_apk: str) -> None:
        """deploy_app_multilang rejects an out-of-range rollout percentage."""
        result = deploy_app_multilang(
            "com.example.app", "internal", tmp_apk, {"en-US": "notes"}, rollout_percentage=-1.0
        )

        assert result["error"] == "rollout_percentage must be between 0.0 and 100.0"

    def test_promote_release_rollout_out_of_range(self) -> None:
        """promote_release rejects an out-of-range rollout percentage."""
        result = promote_release("com.example.app", "beta", "production", 100, 200.0)

        assert result["error"] == "rollout_percentage must be between 0.0 and 100.0"

    def test_update_rollout_out_of_range(self) -> None:
        """update_rollout rejects an out-of-range rollout percentage."""
        result = update_rollout("com.example.app", "production", 100, 101.0)

        assert result["error"] == "rollout_percentage must be between 0.0 and 100.0"

    def test_batch_deploy_bad_extension(self, tmp_path: Any) -> None:
        """batch_deploy rejects a non-apk/aab file."""
        bad = tmp_path / "app.txt"
        bad.write_text("x")

        result = batch_deploy("com.example.app", str(bad), ["internal"])

        assert result["error"] == "file_path must be a .apk or .aab file"

    def test_batch_deploy_per_track_rollout_out_of_range(self, tmp_apk: str) -> None:
        """batch_deploy validates each per-track rollout percentage."""
        result = batch_deploy(
            "com.example.app",
            tmp_apk,
            ["internal", "alpha"],
            rollout_percentages={"internal": 50.0, "alpha": 150.0},
        )

        assert "alpha" in result["error"]
        assert "between 0.0 and 100.0" in result["error"]

    def test_batch_deploy_per_track_rollout_all_valid(
        self, mock_client: MagicMock, tmp_apk: str
    ) -> None:
        """batch_deploy proceeds when all per-track rollout percentages are valid."""
        mock_client.batch_deploy.return_value = BatchDeploymentResult(
            success=True,
            results=[],
            successful_count=2,
            failed_count=0,
            message="All good",
        )

        result = batch_deploy(
            "com.example.app",
            tmp_apk,
            ["internal", "alpha"],
            rollout_percentages={"internal": 50.0, "alpha": 100.0},
        )

        assert result["success"] is True
        mock_client.batch_deploy.assert_called_once_with(
            package_name="com.example.app",
            file_path=tmp_apk,
            tracks=["internal", "alpha"],
            release_notes=None,
            rollout_percentages={"internal": 50.0, "alpha": 100.0},
        )


# =========================================================================
# HTTP endpoints — health check and localhost enforcement
# =========================================================================


class TestHealthCheck:
    """Test the /health endpoint."""

    @pytest.mark.asyncio
    async def test_health_check(self) -> None:
        """health_check returns a healthy status payload."""
        from play_store_mcp.server import health_check

        response = await health_check(MagicMock())

        assert response.status_code == 200
        data = json.loads(response.body)
        assert data["status"] == "healthy"
        assert data["service"] == "play-store-mcp"


class TestCredentialsEndpointExtra:
    """Additional /credentials endpoint branch coverage."""

    @pytest.mark.asyncio
    async def test_non_loopback_rejected(self) -> None:
        """A non-loopback client is rejected with 403."""
        from starlette.requests import Request

        from play_store_mcp.server import update_credentials

        mock_request = MagicMock(spec=Request)
        mock_request.client.host = "8.8.8.8"

        response = await update_credentials(mock_request)

        assert response.status_code == 403
        data = json.loads(response.body)
        assert data["success"] is False
        assert "localhost" in data["error"]

    @pytest.mark.asyncio
    async def test_no_client_host_rejected(self) -> None:
        """A request with no client (None host) is rejected with 403."""
        from starlette.requests import Request

        from play_store_mcp.server import update_credentials

        mock_request = MagicMock(spec=Request)
        mock_request.client = None

        response = await update_credentials(mock_request)

        assert response.status_code == 403

    @pytest.mark.asyncio
    async def test_malformed_host_rejected(self) -> None:
        """A malformed host (invalid IP) hits the ValueError branch and is rejected."""
        from starlette.requests import Request

        from play_store_mcp.server import update_credentials

        mock_request = MagicMock(spec=Request)
        mock_request.client.host = "not-an-ip-address"

        response = await update_credentials(mock_request)

        assert response.status_code == 403

    @pytest.mark.asyncio
    async def test_base64_invalid_decoded_json(self) -> None:
        """Base64 that decodes to invalid JSON returns 400."""
        from starlette.requests import Request

        from play_store_mcp.server import update_credentials

        # Valid base64 decoding to text that is not JSON.
        b64 = base64.b64encode(b"this is not json").decode("utf-8")
        mock_request = MagicMock(spec=Request)
        mock_request.client.host = "127.0.0.1"
        mock_request.json = AsyncMock(return_value={"credentials_base64": b64})

        response = await update_credentials(mock_request)

        assert response.status_code == 400
        data = json.loads(response.body)
        assert data["success"] is False
        assert "base64-decoded" in data["error"]

    @pytest.mark.asyncio
    async def test_generic_exception_returns_500(self) -> None:
        """An unexpected error inside the handler returns 500."""
        from starlette.requests import Request

        from play_store_mcp.server import update_credentials

        mock_request = MagicMock(spec=Request)
        mock_request.client.host = "127.0.0.1"
        # Raise a non-JSONDecodeError to hit the generic Exception handler.
        mock_request.json = AsyncMock(side_effect=RuntimeError("boom"))

        response = await update_credentials(mock_request)

        assert response.status_code == 500
        data = json.loads(response.body)
        assert data["success"] is False
        # Generic message; the raw exception detail must not leak to the client.
        assert data["error"] == "Internal server error"
        assert "boom" not in data["error"]

    @pytest.mark.asyncio
    async def test_success_updates_module_shared_state(self) -> None:
        """A successful update writes the new client into module-level _shared_state."""
        from starlette.requests import Request

        from play_store_mcp import server
        from play_store_mcp.server import update_credentials

        creds = {"type": "service_account", "project_id": "test"}

        with patch("play_store_mcp.client.PlayStoreClient._get_service") as mock_service:
            mock_service.return_value = MagicMock()

            mock_request = MagicMock(spec=Request)
            mock_request.client.host = "127.0.0.1"
            mock_request.json = AsyncMock(return_value={"credentials": creds})

            response = await update_credentials(mock_request)

        assert response.status_code == 200
        data = json.loads(response.body)
        assert data["success"] is True
        assert server._shared_state["credentials_updated"] is True
        assert server._shared_state["client"] is not None


# =========================================================================
# main() entry point branches
# =========================================================================


class TestMainEntryPoint:
    """Test main() argument handling branches."""

    def test_main_sets_credentials_env(self, monkeypatch: Any) -> None:
        """--credentials sets GOOGLE_PLAY_STORE_CREDENTIALS."""
        from play_store_mcp.server import main

        monkeypatch.delenv("GOOGLE_PLAY_STORE_CREDENTIALS", raising=False)

        with patch.object(mcp, "run") as mock_run:
            main(["--credentials", "/path/to/creds.json"])

        assert os.environ["GOOGLE_PLAY_STORE_CREDENTIALS"] == "/path/to/creds.json"
        mock_run.assert_called_once()


# =========================================================================
# CODE_MODE flag + transform building
# =========================================================================


@pytest.mark.parametrize(
    ("val", "expected"),
    [
        ("1", True),
        ("true", True),
        ("YES", True),
        ("on", True),
        ("", True),
        ("anything-else", True),
        ("0", False),
        ("false", False),
        ("NO", False),
        ("off", False),
    ],
)
def test_code_mode_flag_parsing(monkeypatch: pytest.MonkeyPatch, val: str, expected: bool) -> None:
    """CODE_MODE defaults to enabled; only an explicit opt-out value disables it."""
    from play_store_mcp import server

    monkeypatch.setenv("CODE_MODE", val)
    assert server._code_mode_enabled() is expected


def test_code_mode_enabled_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """With CODE_MODE unset, the code-mode transform is built (meta-tool surface)."""
    from play_store_mcp import server

    monkeypatch.delenv("CODE_MODE", raising=False)
    assert server._code_mode_enabled() is True
    assert len(server._build_transforms()) == 1


def test_code_mode_disabled_via_opt_out(monkeypatch: pytest.MonkeyPatch) -> None:
    """CODE_MODE=0 opts out, falling back to the classic tool list (no transforms)."""
    from play_store_mcp import server

    monkeypatch.setenv("CODE_MODE", "0")
    assert server._code_mode_enabled() is False
    assert server._build_transforms() == []


def test_build_transforms_enabled_wraps_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    """When enabled, _build_transforms() yields a CodeMode that exposes meta-tools."""
    import asyncio

    from fastmcp import FastMCP

    from play_store_mcp import server

    monkeypatch.delenv("CODE_MODE", raising=False)
    transforms = server._build_transforms()
    assert len(transforms) == 1

    probe = FastMCP("probe", transforms=transforms)

    @probe.tool
    def sample(x: int) -> int:
        return x

    names = {t.name for t in asyncio.run(probe.list_tools())}
    assert names == {"search", "get_schema", "execute"}


def test_code_mode_preserves_read_only_end_to_end(monkeypatch: pytest.MonkeyPatch) -> None:
    """A write tool invoked through the code-mode sandbox is still blocked in read-only mode.

    Registers the REAL refund_order wrapper (whose first statement is
    _read_only_block) on a code-mode server and drives it through the sandbox's
    call_tool, so this exercises the real guard through the real Monty sandbox
    (requires the code-mode extra, present in dev).
    """
    import asyncio

    from fastmcp import FastMCP

    from play_store_mcp import server

    monkeypatch.setenv("CODE_MODE", "1")
    monkeypatch.setattr(server, "READ_ONLY", True)

    probe = FastMCP("probe", transforms=server._build_transforms())
    probe.tool(server.refund_order)

    result = asyncio.run(
        probe.call_tool(
            "execute",
            {
                "code": "return await call_tool('refund_order', "
                "{'package_name': 'com.x', 'order_id': 'GPA.1'})"
            },
        )
    )

    text = result.content[0].text
    assert "read-only" in text.lower()
    assert "refund_order" in text


# =========================================================================
# Download destination-path confinement (PLAY_STORE_MCP_DOWNLOAD_DIR)
# =========================================================================


class TestDownloadPathConfinement:
    """The client always confines download destinations to a base directory."""

    def test_unset_confines_to_cwd(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
        # No download_dir set: the base defaults to the current working directory.
        monkeypatch.chdir(tmp_path)
        client = PlayStoreClient(download_dir=None)
        # A path under cwd is allowed and canonicalized...
        assert client._confine_download_path("app.apk") == os.path.realpath(
            str(tmp_path / "app.apk")
        )
        # ...but a path outside cwd is rejected (no "write anywhere" mode).
        with pytest.raises(PlayStoreClientError, match="download directory"):
            client._confine_download_path("/etc/passwd")

    def test_allows_path_within_dir(self, tmp_path: Any) -> None:
        client = PlayStoreClient(download_dir=str(tmp_path))
        target = tmp_path / "app.apk"
        assert client._confine_download_path(str(target)) == os.path.realpath(str(target))

    def test_allows_the_dir_itself(self, tmp_path: Any) -> None:
        client = PlayStoreClient(download_dir=str(tmp_path))
        assert client._confine_download_path(str(tmp_path)) == os.path.realpath(str(tmp_path))

    def test_rejects_path_outside_dir(self, tmp_path: Any) -> None:
        allowed = tmp_path / "allowed"
        allowed.mkdir()
        client = PlayStoreClient(download_dir=str(allowed))
        with pytest.raises(PlayStoreClientError, match="PLAY_STORE_MCP_DOWNLOAD_DIR"):
            client._confine_download_path(str(tmp_path / "evil.apk"))

    def test_rejects_traversal_escape(self, tmp_path: Any) -> None:
        allowed = tmp_path / "allowed"
        allowed.mkdir()
        client = PlayStoreClient(download_dir=str(allowed))
        with pytest.raises(PlayStoreClientError, match="PLAY_STORE_MCP_DOWNLOAD_DIR"):
            client._confine_download_path(str(allowed / ".." / "evil.apk"))

    def test_mismatched_paths_treated_as_outside(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Any
    ) -> None:
        # commonpath raises ValueError for e.g. different drives; treat as outside.
        client = PlayStoreClient(download_dir=str(tmp_path))

        def _raise(_paths: Any) -> str:
            raise ValueError("different drives")

        monkeypatch.setattr(os.path, "commonpath", _raise)
        with pytest.raises(PlayStoreClientError, match="PLAY_STORE_MCP_DOWNLOAD_DIR"):
            client._confine_download_path(str(tmp_path / "app.apk"))

    def test_download_to_file_blocks_outside_dir_before_writing(self, tmp_path: Any) -> None:
        allowed = tmp_path / "allowed"
        allowed.mkdir()
        client = PlayStoreClient(download_dir=str(allowed))
        evil = tmp_path / "evil.apk"
        evil_path = str(evil)
        mock_request = MagicMock()
        with pytest.raises(PlayStoreClientError, match="PLAY_STORE_MCP_DOWNLOAD_DIR"):
            client._download_to_file(mock_request, evil_path)
        # Nothing written, and no stray .part file left in the parent.
        assert not evil.exists()
        assert not list(tmp_path.glob(".evil.apk.*.part"))

    def test_reads_dir_from_env_when_not_passed(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Any
    ) -> None:
        monkeypatch.setenv("PLAY_STORE_MCP_DOWNLOAD_DIR", str(tmp_path))
        client = PlayStoreClient()
        with pytest.raises(PlayStoreClientError, match="PLAY_STORE_MCP_DOWNLOAD_DIR"):
            client._confine_download_path("/outside/app.apk")
