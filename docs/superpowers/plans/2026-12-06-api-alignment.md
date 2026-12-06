# Google Play API Alignment Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Close the gaps found by the 2026-12-06 alignment audit between this MCP and the live `androidpublisher` v3 API, without removing or renaming any existing tool.

**Architecture:** Seven independently shippable tasks, each its own PR to `main`. Task 1 bumps the library so the bundled API definition is current and adds a permanent test that every API call chain in `client.py` exists in that definition. Tasks 2–6 fix one behavior each in `client.py`/`server.py`/`models.py`. Task 7 is the docs, changelog and release sweep.

**Tech Stack:** Python 3.11+, `google-api-python-client`, FastMCP 4, pydantic, `structlog`, `pytest`, `ruff`, `mypy`, `uv` 0.13.6.

**Spec:** the 2026-12-06 alignment audit (a diff of every API call chain in `client.py` against Google's live discovery document, plus four research reports on Google's documentation), as summarized by the tasks below, and the live discovery document `https://androidpublisher.googleapis.com/$discovery/rest?version=v3` (revision `20261203`). Re-fetch the discovery document when in doubt; it is the source of truth for every request and response name below.

## Decisions for the maintainer (answer before executing Tasks 2 and 3)

- **D1 — commit default (Task 2).** Google's default for `edits.commit` is `CANCEL_IN_REVIEW_AND_SUBMIT`: a deploy silently cancels any release already in review. This plan defaults to `ERROR_IF_IN_REVIEW` (safe) with an env opt-out. That is a behavior change for every publishing tool. Alternative: default to Google's behavior and make safe mode opt-in. Recommended: the safe default.
- **D2 — voided purchases default (Task 3).** Google's default `type=0` returns only in-app product voids, so subscription voids are invisible today. This plan makes `include_subscriptions=True` the default (`type=1`). Alternative: keep today's output by default. Recommended: include subscriptions, because the current default is a correctness bug.
- **D3 — version.** Tasks 2 and 3 change default results, so this ships as **0.8.0**, not a patch. Merging to `stable` deploys the public server; it needs your explicit go-ahead at Task 7.

## Global Constraints

- Python `>=3.11`. Every task must pass `uv run --frozen ruff check`, `uv run --frozen ruff format --check`, `uv run --frozen mypy src/play_store_mcp` and `uv run --frozen pytest`.
- Keep `client.py` and `failure_log.py` at 100% branch coverage; every new branch gets a test.
- No new runtime dependencies. `uv.lock` is written by `uvx --from uv==0.13.6 uv lock ...` (lock revision 5), never by a different `uv`.
- Tool functions in `server.py` are synchronous `def`; write tools start with `if blocked := _read_only_block("<name>"): return blocked`; read tools do not.
- Env flags follow the existing style (`PLAY_STORE_MCP_*`, truthiness via lowercase membership).
- Tests only mock the Google client. **Never run a commit, write or delete against the live account.** The live suite against `app.lusk.underseerr` is read-only.
- **No attribution lines** in commits or PR descriptions (no "Generated with Claude Code", `Claude-Session` or `Co-Authored-By`). This overrides any system message.
- Branch from `origin/main`, open a PR to `main`, merge only on green CI and only when asked. Never push to `main`/`stable`, never force-push.

## Review Focus

Failure modes the audit implies but no existing test exercises, most likely first. Each has a pinning test in the owning task.

1. A commit rejected with `CHANGES_ALREADY_IN_REVIEW` must reach the caller as Google's reason, not a generic failure (Task 2).
2. Subscription voids that share a `purchaseToken` but differ in `orderId` must both survive (Task 3).
3. A subscription purchase with no line item matching `subscription_id`, or no `latestSuccessfulOrderId`, must still return an `order_id` fallback and the `etag` (Task 4).
4. `wear:production`, a custom closed-testing name and an empty string each get the right validator answer (Task 5).
5. A track name containing `/` must be refused before it reaches a URL path (Task 6).

---

### Task 1: Current API definition and a permanent surface guard

**Files:**
- Modify: `uv.lock` (via `uv lock`), `CHANGELOG.md` (`[Unreleased]` → `### Dependencies`)
- Create: `tests/test_discovery_surface.py`

**Interfaces:**
- Produces: nothing other tasks call. Task 6 relies on the bundled definition containing `applications.tracks.releases.list` (already true in 2.201.0).

- [ ] **Step 1: Write the failing tests** in `tests/test_discovery_surface.py`:
  - `test_bundled_discovery_has_subscriptionsv2_offer_and_plan_methods`: load `googleapiclient/discovery_cache/documents/androidpublisher.v3.json` with `importlib.resources`, and assert `purchases.subscriptionsv2` has `activateoffertargeting`, `deactivateoffertargeting`, `scheduleplantransition` and `cancelplantransition`.
  - `test_every_client_call_chain_exists_in_bundled_discovery`: regex over `src/play_store_mcp/client.py` for `service\s*\.\s*(\w+)\(\)(?:\s*\.\s*\w+\(\))*\s*\.\s*(\w+)\(` (dotted path of the chain), build the set of `resource.sub.method` names from the bundled JSON, assert chains ⊆ methods. Include the offending chains in the assertion message.
  - `test_no_client_call_uses_a_deprecated_method`: assert no chain maps to a method whose bundled definition has `"deprecated": true`.
- [ ] **Step 2: Run** `uv run --frozen pytest tests/test_discovery_surface.py -v`. Expected: the first test FAILS (2.201.0 lacks the four methods); the other two pass.
- [ ] **Step 3: Bump the library:** `uvx --from uv==0.13.6 uv lock --upgrade-package google-api-python-client`. Expected resolved version `2.203.0` or newer. Leave the `pyproject.toml` floor (`>=2.180.0`) unchanged; Task 7 does not raise it either, because no tool added by this plan needs the four new methods.
- [ ] **Step 4: Verify** `uvx --from uv==0.13.6 uv lock --check`, then the full suite, then the read-only live suite (`tests/run_integration_tests.sh`). Expected: all pass; the new bundled revision is `>= 20261117`.
- [ ] **Step 5: Commit** `deps: bump google-api-python-client to <version> and guard the API surface`.

### Task 2: Commit policy for in-review releases (needs D1)

**Files:**
- Modify: `src/play_store_mcp/client.py` (`_commit_edit`, near line 608; new module-level helper), `docs/configuration.md` and `README.md` (env var tables), `CHANGELOG.md`
- Test: `tests/test_commit_in_review.py`

**Interfaces:**
- Produces: `CHANGES_IN_REVIEW_ENV = "PLAY_STORE_MCP_CHANGES_IN_REVIEW"` and `def changes_in_review_behavior() -> str` in `client.py`, returning `"ERROR_IF_IN_REVIEW"` or `"CANCEL_IN_REVIEW_AND_SUBMIT"`. `_commit_edit(package_name, edit_id) -> None` keeps its signature, so all 13 callers (deploy, promote, halt, rollout, listing, testers, uploads, image deletes) inherit the policy.

- [ ] **Step 1: Write the failing tests:**
  - `test_commit_defaults_to_error_if_in_review`: after `deploy_app` (mocked service), `service.edits().commit` was called with `changesInReviewBehavior="ERROR_IF_IN_REVIEW"`.
  - `test_env_cancel_selects_google_default` (`PLAY_STORE_MCP_CHANGES_IN_REVIEW=cancel` → `"CANCEL_IN_REVIEW_AND_SUBMIT"`), `test_env_value_is_case_insensitive`, `test_unknown_env_value_falls_back_and_warns` (assert the default and exactly one warning log).
  - `test_commit_rejected_for_review_reports_google_reason`: the mocked `commit` raises `HttpError` 400 whose content carries `CHANGES_ALREADY_IN_REVIEW`; assert the `DeploymentResult` from `deploy_app` has `success is False` and its message contains `CHANGES_ALREADY_IN_REVIEW`. Follow the existing HttpError helper in `tests/test_client.py`.
- [ ] **Step 2: Run** `uv run --frozen pytest tests/test_commit_in_review.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement** `changes_in_review_behavior()` (`error`→`ERROR_IF_IN_REVIEW`, `cancel`→`CANCEL_IN_REVIEW_AND_SUBMIT`, unset→the D1 default, anything else→the default plus one `structlog` warning) and pass `changesInReviewBehavior=` from `_commit_edit`. If the existing deploy error path drops Google's reason text, include `e.reason`/the error content in the message, as `get_subscription_purchase` already does.
- [ ] **Step 4: Run** the new tests and the full suite. Expected: PASS, `client.py` at 100%.
- [ ] **Step 5: Docs:** add the variable to the env tables in `README.md` and `docs/configuration.md` and a short note under Troubleshooting: a rejected commit does not invalidate the edit; set `cancel` to restore the old behavior. Add a `### Changed` entry marked **Breaking**. Commit `feat: refuse to cancel an in-review release on commit by default`.

### Task 3: Voided purchases include subscriptions and time filters (needs D2)

**Files:**
- Modify: `src/play_store_mcp/client.py` (`list_voided_purchases`, ~line 1451), `src/play_store_mcp/server.py` (`list_voided_purchases`, ~line 622), `src/play_store_mcp/models.py` (`VoidedPurchase`), `docs/tools/` (the page listing it), `CHANGELOG.md`
- Test: `tests/test_client_extended.py` (extend the existing voided tests), `tests/test_server_extended.py`

**Interfaces:**
- Produces: `list_voided_purchases(self, package_name: str, max_results: int = 100, start_time_millis: int | None = None, end_time_millis: int | None = None, include_subscriptions: bool = True, include_partial_refunds: bool = False) -> list[VoidedPurchase]`. The server tool takes the same four new parameters with the same defaults. `VoidedPurchase` gains `voided_quantity: int | None` and `purchase_time: datetime | None`.

- [ ] **Step 1: Write the failing tests:**
  - `test_voided_default_requests_type_1`: the `voidedpurchases().list` kwargs contain `type=1`; with `include_subscriptions=False` the key is absent.
  - `test_voided_time_filters_are_sent_as_strings`: `startTime="1700000000000"`, `endTime="1700086400000"`; omitted when `None`.
  - `test_voided_partial_refund_flag`: `includeQuantityBasedPartialRefund=True` only when requested.
  - `test_voided_maps_quantity_and_purchase_time`: `voidedQuantity: 2` and `purchaseTimeMillis` become `voided_quantity == 2` and a UTC `purchase_time`.
  - `test_voided_keeps_rows_sharing_a_purchase_token`: two rows, same `purchaseToken`, different `orderId`; both returned (Review Focus 2).
  - Server: `test_list_voided_purchases_tool_passes_new_params`.
- [ ] **Step 2: Run** them. Expected: FAIL.
- [ ] **Step 3: Implement** the signature above. Reuse the existing millisecond→UTC conversion used for `voided_time` (extract a private helper if it is inline). Pass int64 query values as `str(value)`. Do not clamp `start_time_millis`; Google rejects values older than 30 days and that error should surface.
- [ ] **Step 4: Run** the tests, the full suite, then one read-only live call to `list_voided_purchases` through the MCP against `app.lusk.underseerr`. Expected: succeeds (an empty list is fine).
- [ ] **Step 5: Docs/Commit:** document the parameters, that `type=1` rows should be keyed by `order_id`, and the 30-day limit. `CHANGELOG.md` `### Fixed`. Commit `fix: include subscription voids and expose time filters in list_voided_purchases`.

### Task 4: Subscription status returns the etag and a non-deprecated order id

**Files:**
- Modify: `src/play_store_mcp/client.py` (`get_subscription_purchase`, ~line 1388), `src/play_store_mcp/models.py` (`SubscriptionPurchase`), `src/play_store_mcp/server.py` (docstrings of `get_subscription_status` and `defer_subscription_purchase`), `docs/tools/subscriptions.md`, `CHANGELOG.md`
- Test: `tests/test_client_extended.py` (near the existing `latestOrderId` tests at ~lines 650 and 673)

**Interfaces:**
- Produces: `SubscriptionPurchase` gains `etag: str | None` and `subscription_state: str | None`. New private `def _latest_order_id(result: dict[str, Any], line_items: list[dict[str, Any]], subscription_id: str) -> str | None` in `client.py`: the matching line item's `latestSuccessfulOrderId`, else the top-level `latestOrderId` (present until Google's 2027-08-31 shutdown), else `None`.

- [ ] **Step 1: Write the failing tests:**
  - `test_order_id_prefers_line_item_latest_successful_order_id`.
  - `test_order_id_falls_back_to_top_level_latest_order_id` (existing tests keep passing).
  - `test_order_id_none_when_neither_present_and_no_matching_line_item` (Review Focus 3, including that `etag` is still returned).
  - `test_status_returns_etag_and_state`: `etag="e1"`, `subscriptionState="SUBSCRIPTION_STATE_ACTIVE"` appear on the model.
- [ ] **Step 2: Run** them. Expected: FAIL.
- [ ] **Step 3: Implement** `_latest_order_id` and the two new fields; map `result.get("etag")` and `result.get("subscriptionState")`.
- [ ] **Step 4: Run** the tests and the full suite. Expected: PASS.
- [ ] **Step 5: Docs/Commit:** state in the `defer_subscription_purchase` docstring and docs that `etag` comes from `get_subscription_status`. `CHANGELOG.md` `### Fixed`. Commit `fix: return the etag and read the non-deprecated order id in subscription status`.

### Task 5: Validators match Play's current rules

**Files:**
- Modify: `src/play_store_mcp/client.py` (`validate_package_name` ~321, `validate_track` ~364, `validate_listing_text` ~387), `src/play_store_mcp/server.py` (`validate_track` ~3441 and the deploy/update-listing docstrings that say "50 chars" or list four tracks), `docs/` and `README.md` mentions, `CHANGELOG.md`
- Test: `tests/test_client.py` (extend the existing validator tests), `tests/test_server_extended.py`

**Interfaces:**
- Produces: `validate_track(self, track: str, allow_custom: bool = False) -> list[ValidationResult]`; the server `validate_track(track: str, allow_custom: bool = False)` mirrors it. The package-name regex becomes `^[a-zA-Z][a-zA-Z0-9_]*(\.[a-zA-Z][a-zA-Z0-9_]*)+$`. The title limit becomes 30 characters.

- [ ] **Step 1: Write the failing tests:**
  - `test_package_name_accepts_mixed_case`: `com.Example.MyApp` valid; `1com.example` and `com` still invalid.
  - `test_title_limit_is_30`: 30 chars valid, 31 invalid, message says 30; short (80) and full (4000) limits unchanged.
  - `test_track_accepts_form_factor_prefixes`: `wear:production`, `automotive:beta`, `tv:internal`, `android_xr:alpha`, `google_play_games_pc:production` valid; `bogus:production` invalid.
  - `test_track_custom_name_requires_allow_custom`: `"My Closed Track"` invalid by default, valid with `allow_custom=True`; `""` and whitespace-only invalid in both modes; `prod` stays invalid by default.
  - Server: `test_validate_track_tool_forwards_allow_custom`.
- [ ] **Step 2: Run** them. Expected: FAIL.
- [ ] **Step 3: Implement** the three changes. A form-factor track is `<prefix>:<standard track>` where prefix is one of `wear`, `automotive`, `tv`, `android_xr`, `google_play_games_pc` (the prefixes in `developers.google.com/android-publisher/tracks`).
- [ ] **Step 4: Run** the tests and the full suite. Update every docstring and doc that says "max 50" or lists only four tracks (`grep -rn "50 char\|50 chars" src docs README.md`).
- [ ] **Step 5: Commit** `fix: align validators with Play's title limit, track names and package-name rules`. These validators only back the three `validate_*` tools; they do not gate deploys.

### Task 6: `list_track_releases` tool (release review state)

**Files:**
- Modify: `src/play_store_mcp/client.py` (new method near `get_releases`), `src/play_store_mcp/models.py` (new model), `src/play_store_mcp/server.py` (new read tool), `tests/test_server.py` (expected tool names), `tests/test_server_extended.py:77` (tool count 117 → 118), docs, README and wiki mentions of "117"
- Test: `tests/test_track_releases.py`

**Interfaces:**
- Produces: model `TrackReleaseSummary(release_name: str | None, track: str | None, lifecycle_state: str | None, active_artifacts: list[dict[str, Any]])`, where `lifecycle_state` is Google's `releaseLifecycleState` with the `RELEASE_LIFECYCLE_STATE_` prefix removed (`DRAFT`, `NOT_SENT_FOR_REVIEW`, `IN_REVIEW`, `APPROVED_NOT_PUBLISHED`, `NOT_APPROVED`, `PUBLISHED`). `PlayStoreClient.list_track_releases(self, package_name: str, track: str) -> list[TrackReleaseSummary]`. Server tool `list_track_releases(package_name: str, track: str) -> list[dict[str, Any]]`, a read tool with no read-only block.

- [ ] **Step 1: Write the failing tests:**
  - `test_list_track_releases_maps_states`: the mocked `applications().tracks().releases().list` is called with `parent="applications/com.example.app/tracks/production"`; two summaries map, prefix stripped.
  - `test_list_track_releases_empty`; `test_list_track_releases_http_error` raises `PlayStoreClientError`.
  - `test_list_track_releases_rejects_slash_in_track`: a track containing `/` raises `PlayStoreClientError` before any API call (Review Focus 5).
  - Server: the tool is registered, and `len(tools) == 118` in the classic (non-code-mode) surface.
- [ ] **Step 2: Run** them. Expected: FAIL.
- [ ] **Step 3: Implement** with the existing `_execute`, error handling and logging pattern. The API returns at most 20 releases and excludes obsolete ones; say so in the docstring.
- [ ] **Step 4: Run** the full suite, then a read-only live call for `production` on `app.lusk.underseerr`. Expected: succeeds. Update every "117" (`grep -rn "117" README.md docs tests src`) and the wiki (Task 7).
- [ ] **Step 5: Commit** `feat: add list_track_releases to show release review state`.

### Task 7: Docs, wiki, changelog and release

**Files:**
- Modify: `CHANGELOG.md` (`## [0.8.0] - <date>`, folding the `[Unreleased]` entries), `pyproject.toml` (`version = "0.8.0"`), `uv.lock` (project line only), `docs/`, `README.md`; wiki repo `lusky3/play-store-mcp.wiki` (separate clone)

- [ ] **Step 1:** Confirm each task's docs landed; `grep -rn "117" README.md docs` returns nothing stale. Run `NO_MKDOCS_2_WARNING=1 uvx --from mkdocs-material mkdocs build --strict -d <scratch>`. Expected: builds.
- [ ] **Step 2:** Wiki: update `Tools-Reference.md` and `Home.md` (118 tools), `Configuration.md` (new env var), the page for subscriptions/purchases (voided parameters, etag), `Validation.md` (title 30, tracks, package name) and `Publishing-and-Deployment.md` (`list_track_releases`, commit behavior). Push only after the user confirms; the wiki is public.
- [ ] **Step 3:** Cut 0.8.0 with the main → stable promotion procedure recorded in `memory/branch-strategy.md` (worktree off `stable`, `git merge --no-ff --no-commit origin/main`, restore the eight `branches: [stable]` workflow triggers, **`git add` them**, verify `git diff <base> HEAD`). **Stop and ask before merging into `stable`**: it deploys the public MCP server. After the user approves, tag `v0.8.0`, then open and merge the back-merge PR on green.

## Not in this plan (and why)

- **`orders.reviewrefund`, `subscriptionsv2` offer-targeting and plan-transition, `convertRegionPrices`, `subscriptions.acknowledge`, etag on cancel/revoke, `itemBasedRefund`:** new write tools that each need read-only gating, response models and (for the four `subscriptionsv2` methods) a `google-api-python-client>=2.203.0` floor. Separate plan once wanted.
- **`edits.validate`:** edits are opened and committed inside a single tool call, so a standalone validate step has nothing to validate.
- **`appsigning.*`, `appstoreappsreview.*`, `appstorecatalog.*`:** self-hosted-KMS signing and alternative-app-store operator APIs; not applicable to ordinary developers.
- **Vitals via the Play Developer Reporting API (`v1beta1`, scope `playdeveloperreporting`):** a second service, scope and credential requirement; needs its own spec.
- **Removing the never-populated v1 fields on `SubscriptionPurchase`** (`payment_state`, `cancel_reason`, `price_*`): a breaking model change; separate decision.
