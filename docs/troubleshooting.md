# Troubleshooting

Common errors and how to resolve them.

## Authentication Errors

### "No credentials provided"

```
PlayStoreClientError: No credentials provided. Set GOOGLE_APPLICATION_CREDENTIALS
environment variable or pass credentials_path.
```

!!! success "Fix"
    Set the environment variable pointing to your service account JSON key:

    ```bash
    export GOOGLE_APPLICATION_CREDENTIALS=/path/to/service-account.json
    ```

    Make sure this is set in your MCP client configuration's `env` block as well.

### "Credentials file not found"

```
PlayStoreClientError: Credentials file not found: /path/to/key.json
```

!!! success "Fix"
    Verify the file exists and the path is correct:

    ```bash
    ls -la $GOOGLE_APPLICATION_CREDENTIALS
    ```

### "The caller does not have permission"

!!! success "Fix"
    1. Go to [Play Console](https://play.google.com/console/) → **Users and permissions**
    2. Find the service account email
    3. Grant the required permissions (see [Getting Started](getting-started.md#2-grant-play-console-access))

---

## API Errors

### "Package name not found"

The app doesn't exist in Play Console, or the service account doesn't have access to it.

!!! success "Fix"
    - Verify the package name is correct (use `validate_package_name` to check format)
    - Ensure the app exists in Play Console
    - Confirm the service account has access to the app

### "File not found"

```
File not found: /path/to/app.aab
```

!!! success "Fix"
    Provide the absolute path to the APK or AAB file. Relative paths may not resolve correctly in the MCP server context.

### "CHANGES_ALREADY_IN_REVIEW"

```
Deployment failed: ... [CHANGES_ALREADY_IN_REVIEW]
```

This only happens when the server runs with
`PLAY_STORE_MCP_CHANGES_IN_REVIEW=error` (an unrecognized value is treated as
`error` too). The app has a change in review, and the commit (HTTP 400,
`FAILED_PRECONDITION`) was refused. In this mode any change in review blocks
every edit-based commit for the app, not only a write that would cancel that
release: `halt_release` and `update_rollout` are refused too, even on another
track, as are deploy, promote, listing, testers, uploads and image deletes.

By default (the variable unset, or `cancel`) this error does not occur: the
commit cancels the change in review and submits everything.

!!! success "Fix"
    This client deletes the edit when a commit fails, so nothing is half-applied.
    Wait for the review to finish and re-run the tool, or run the server with
    `PLAY_STORE_MCP_CHANGES_IN_REVIEW` unset or set to `cancel`, which cancels
    the change in review and submits the new one. The setting is server-wide: the
    variable is set in the server's environment and applies to the whole server
    (it cannot be set per call), changing it means restarting the server with the
    new value, and on a hosted server only the operator can change it. See
    [Configuration](configuration.md).

### Rate Limiting (HTTP 429)

The server automatically retries with exponential backoff on rate limit errors. If you're hitting limits frequently:

- Space out batch operations
- Reduce `max_results` on list operations
- The server retries up to 3 times with increasing delays

### Server Errors (HTTP 500/503)

Transient Google API errors. The server retries automatically. If persistent:

- Check [Google Cloud Status](https://status.cloud.google.com/) for outages
- Try again after a few minutes

### Connection Errors After an Idle Period

A long-running server can find that Google closed an idle keep-alive connection
(`Broken pipe`, `Connection reset`, `SSL: UNEXPECTED_EOF`). Reads and idempotent
writes retry automatically on a fresh connection. A non-idempotent write such as
`upload_bundle` or `refund_order` is **not** retried, because it may already have
been applied, so check the result (for example with a `list_*` or `get_*` call)
before you repeat it. See [Retry Behavior](configuration.md#retry-behavior).

### A Tool Call Looks Successful but Did Nothing

MCP clients log that a tool call *completed*, not what it returned, so a tool that
answers `{"error": ...}` looks like a success in the client log. Turn on the
[tool-failure log](configuration.md#tool-failure-log) to see why each failed call
failed.

---

## Additional Tools

### get_order

Get detailed order/transaction information.

| Parameter | Type | Required | Description |
|---|---|---|---|
| `package_name` | string | Yes | App package name |
| `order_id` | string | Yes | Order ID to retrieve |

```python
get_order("com.example.myapp", order_id="GPA.1234-5678-9012")
```

Returns: `order_id`, `product_id`, `purchase_time`, `purchase_state`, `purchase_token`, `quantity`

### get_expansion_file

Get APK expansion file information. Used for large apps (especially games) exceeding the 100MB APK limit.

| Parameter | Type | Required | Default | Description |
|---|---|---|---|---|
| `package_name` | string | Yes | — | App package name |
| `version_code` | int | Yes | — | APK version code |
| `expansion_file_type` | string | No | `main` | `main` or `patch` |

```python
get_expansion_file("com.example.myapp", version_code=42, expansion_file_type="main")
```

Returns: `version_code`, `expansion_file_type`, `file_size`, `references_version`

A result with neither `file_size` nor `references_version` means Google found
no expansion file for that version code (`references_version` alone means the
APK reuses another version's expansion file). That also happens when the version code itself does not exist:
Google answers 404 in both cases and the tool returns the same empty result
rather than an error. Use `list_bundles` / `list_apks` to confirm the version
code.

---

## Debug Logging

Enable debug logging for more detailed output:

```bash
export PLAY_STORE_MCP_LOG_LEVEL=DEBUG
```

Logs are written to stderr and include structured information about API calls, retries, and errors.

---

## Getting Help

- [Open a bug report](https://github.com/lusky3/play-store-mcp/issues/new?template=bug_report.yml)
- [Request a feature](https://github.com/lusky3/play-store-mcp/issues/new?template=feature_request.yml)
- [Security issues](https://github.com/lusky3/play-store-mcp/security/advisories/new) — report privately
