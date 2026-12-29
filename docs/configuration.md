# Configuration

## MCP Client Setup

=== "Claude Desktop"

    Add to your `claude_desktop_config.json`:

    ```json
    {
      "mcpServers": {
        "play-store": {
          "command": "uvx",
          "args": ["play-store-mcp"],
          "env": {
            "GOOGLE_APPLICATION_CREDENTIALS": "/path/to/service-account.json"
          }
        }
      }
    }
    ```

=== "Kiro"

    Add to `.kiro/settings/mcp.json`:

    ```json
    {
      "mcpServers": {
        "play-store": {
          "command": "uvx",
          "args": ["play-store-mcp"],
          "env": {
            "GOOGLE_APPLICATION_CREDENTIALS": "/path/to/service-account.json"
          }
        }
      }
    }
    ```

=== "Gemini CLI / Other"

    Most MCP clients use the same configuration format:

    ```json
    {
      "mcpServers": {
        "play-store": {
          "command": "uvx",
          "args": ["play-store-mcp"],
          "env": {
            "GOOGLE_APPLICATION_CREDENTIALS": "/path/to/service-account.json"
          }
        }
      }
    }
    ```

## Docker

```bash
docker run -e GOOGLE_APPLICATION_CREDENTIALS=/creds/key.json \
  -v /path/to/service-account.json:/creds/key.json:ro \
  ghcr.io/lusky3/play-store-mcp:latest
```

For HTTP transport with Docker:

```bash
docker run -p 8000:8000 \
  -e GOOGLE_APPLICATION_CREDENTIALS=/creds/key.json \
  -v /path/to/service-account.json:/creds/key.json:ro \
  ghcr.io/lusky3/play-store-mcp:latest \
  --transport streamable-http --host 0.0.0.0 --port 8000
```

> **Warning:** `--host 0.0.0.0` binds the MCP tool-invocation endpoint (`/mcp`) itself,
> which has **no built-in authentication** — only `/credentials` is gated (see
> [Per-Request Credentials](#per-request-credentials) below). Exposing this port
> directly, as above, gives anyone with network access to it full read/write access to
> the Google Play account configured via `GOOGLE_APPLICATION_CREDENTIALS`. Put a reverse
> proxy with its own authentication in front before exposing this port beyond
> localhost/a private network.

## Environment Variables

| Variable | Description | Required | Default |
|---|---|---|---|
| `GOOGLE_APPLICATION_CREDENTIALS` | Path to service account JSON key file | Yes (or use per-request credentials) | — |
| `GOOGLE_PLAY_STORE_CREDENTIALS` | Inline JSON credentials string | Alternative to file path | — |
| `PLAY_STORE_MCP_LOG_LEVEL` | Log level: `DEBUG`, `INFO`, `WARNING`, `ERROR` | No | `INFO` |
| `PLAY_STORE_MCP_DISABLE_DNS_REBINDING` | Disable DNS rebinding protection (for cloud/reverse-proxy deployments) | No | — |
| `PLAY_STORE_MCP_ADMIN_TOKEN` | Require `Authorization: Bearer <token>` on the `/credentials` endpoint (needed behind a reverse proxy, where the localhost check is insufficient) | No | — |
| `PLAY_STORE_MCP_READ_ONLY` | Disable all write operations | No | — |
| `PLAY_STORE_MCP_DOWNLOAD_DIR` | Directory that APK/AAB downloads are confined to (guards against path traversal / arbitrary-file overwrite). Downloads are **always** confined; a destination outside this directory is rejected. **Recommended** for network/hosted deployments (`sse`/`streamable-http`) — the server warns if it is unset and falls back to the working directory, which may be read-only on some hosts (e.g. set it to `/tmp/play-store-downloads` on Render). | No (defaults to cwd) | cwd |
| `PLAY_STORE_MCP_REPORT_BUCKET` | Default Google Play Console bulk report bucket, from **Copy Cloud Storage URI**. Set `bucket` on a tool call when the export uses a different bucket. | No | — |
| `CODE_MODE` | Set to `0` to opt out of the code-mode transform and use the classic tool list | No | on |
| `PLAY_STORE_MCP_CHANGES_IN_REVIEW` | What an edit-based commit does when the app has a change in review. `cancel` (the default, `CANCEL_IN_REVIEW_AND_SUBMIT`, Google's own behavior): the commit cancels any change already in review and submits everything. With the default, a deploy or listing update while a release is in review cancels that review. `error` (`ERROR_IF_IN_REVIEW`) opts in to refusing instead: while any change for the app is in review, every edit-based commit fails with `CHANGES_ALREADY_IN_REVIEW`, including `halt_release` and `update_rollout` on another track. Case-insensitive; an unrecognized value is treated as `error` with a warning, so a typo cannot silently cancel a review. Applies to every edit-based write (deploy, promote, halt, rollout, listing, testers, uploads, image deletes). Server-wide: set in the server's environment (restart the server with the new value to change it), not settable per call, and controlled by the operator of a hosted server | No | `cancel` |
| `PLAY_STORE_MCP_FAILURE_LOG` | Set to `1` to record failed tool calls to a JSON-lines file (see [Tool-Failure Log](#tool-failure-log)) | No | off |
| `PLAY_STORE_MCP_FAILURE_LOG_PATH` | Where the tool-failure log is written | No | `$XDG_STATE_HOME/play-store-mcp/tool-failures.jsonl` (else `~/.local/state/...`) |

## HTTP Transport

For remote access or public deployments:

```bash
play-store-mcp --transport streamable-http --host 0.0.0.0 --port 8000
```

The server exposes a `/health` endpoint for monitoring.

See [Remote Credentials](remote-credentials.md) for per-request credential configuration.

## Per-Request Credentials

For multi-tenant deployments, clients can pass their own Google service account credentials on each request via HTTP headers. This is the primary mechanism for public instances where each user brings their own credentials.

| Header | Description |
|---|---|
| `X-Google-Credentials-Base64` | Base64-encoded service account JSON key (recommended) |
| `X-Google-Credentials` | Raw JSON service account key string |

To encode your credentials:

```bash
base64 -w 0 < service-account.json
```

Configure your MCP client to send the header:

```json
{
  "mcpServers": {
    "play-store": {
      "url": "https://your-server.com/mcp",
      "transport": "http",
      "headers": {
        "X-Google-Credentials-Base64": "YOUR_BASE64_ENCODED_CREDENTIALS"
      }
    }
  }
}
```

Per-request credentials are isolated — each request uses only the credentials provided in its headers. **This isolation applies only to the per-request header path.** If you also configure a server-side fallback (the `GOOGLE_PLAY_STORE_CREDENTIALS` env var, or a `/credentials` POST), that fallback client is process-global and is shared by every request that does *not* send a credential header — such a request executes under the shared identity rather than failing. For multi-tenant or public deployments, do **not** configure fallback credentials, so a request missing its credential header fails closed instead of using another identity.

## Read-Only Mode

Enable read-only mode to guarantee the server performs no writes against the Play Developer API — useful for demos, audits, or pointing at a production app. When active, all write/mutating tools (deploy, promote, rollout control, review replies, listing/tester updates, catalog create/update/delete, purchase management, uploads, etc.) return an error and never contact the API; all read and validation tools work normally.

Enable it with the CLI flag:

```bash
play-store-mcp --read-only
```

Or the environment variable (truthy values: `1`, `true`, `yes`, `on`):

```bash
export PLAY_STORE_MCP_READ_ONLY=1
```

## Code Mode (Experimental, enabled by default)

!!! warning "Experimental — enabled by default"
    Code mode wraps the tool surface in FastMCP's experimental code-mode
    transform, and is **enabled by default** (breaking change from earlier
    releases, which shipped it opt-in). Set `CODE_MODE=0` to opt out.

Code mode replaces the individual tools with three meta-tools — `search`,
`get_schema`, and `execute` — so the client discovers tools on demand and runs a
short script that calls them in a sandbox, rather than receiving the full tool
list on every request. This cuts the per-request tool-list token overhead.

!!! warning "Pair with read-only unless you need writes"
    Under code mode a single `execute` call can invoke up to 50 tool calls —
    including mutating operations (`deploy_app`, `refund_order`, `delete_*`,
    `batch_*`) — behind one approval, rather than the client approving each call.
    Read-only enforcement still applies inside the sandbox, so if the deployment
    does not need writes, run code mode with `--read-only` /
    `PLAY_STORE_MCP_READ_ONLY=1` to block those operations.

The `execute` meta-tool runs in the Monty sandbox, which is a base
dependency — no extra install needed; a plain `pip install play-store-mcp`
or `uvx play-store-mcp` includes it.

**To opt out** and get the classic full tool surface instead, set the
environment variable to an opt-out value (`0`, `false`, `no`, or `off`,
case-insensitive):

```bash
export CODE_MODE=0
```

`CODE_MODE` is an environment variable only — there is no CLI flag — because the
transform is fixed when the server is constructed (before command-line arguments
are parsed).

## Logging

Logs are written to stderr (stdout is reserved for MCP JSON-RPC communication). The server uses `structlog` for structured logging.

To enable debug logging:

```bash
export PLAY_STORE_MCP_LOG_LEVEL=DEBUG
```

Or set it in your MCP client config:

```json
{
  "mcpServers": {
    "play-store": {
      "command": "uvx",
      "args": ["play-store-mcp"],
      "env": {
        "GOOGLE_APPLICATION_CREDENTIALS": "/path/to/service-account.json",
        "PLAY_STORE_MCP_LOG_LEVEL": "DEBUG"
      }
    }
  }
}
```

## Tool-Failure Log

MCP clients log that a tool call *completed*, not what it returned, so a tool
that answers `{"error": ...}` looks like a success in every client log. The
tool-failure log records each failed call to a JSON-lines file. It's **off by
default** for every transport:

```bash
export PLAY_STORE_MCP_FAILURE_LOG=1
# optional; default $XDG_STATE_HOME/play-store-mcp/tool-failures.jsonl,
# else ~/.local/state/play-store-mcp/tool-failures.jsonl
export PLAY_STORE_MCP_FAILURE_LOG_PATH=/path/to/tool-failures.jsonl
```

Each line records `ts`, `tool`, `kind`, `error_type`, `error` and `arguments`.
`kind` is one of:

- `raised`: the tool raised (including argument-validation failures).
- `returned_error`: the tool returned a result with `success: false` or an
  `error`, including read-only refusals.
- `error_result`: the tool returned an MCP error result.

With code-mode on, calls made inside `execute` are recorded under their own
tool names, and a failing `execute` is recorded too.

- **Redaction:** arguments whose names contain `token`, `secret`, `password`,
  `credential`, `apikey`, `privatekey`, `accesskey` or `authorization` (case and
  `_`/`-` ignored) are replaced with `[redacted]`. Their values are also removed
  from the error text, since API errors can echo a purchase token in the URL.
  Long strings and lists are truncated. Successful calls and result payloads are
  never written.
- **File:** created with mode `0600`. It rotates at 5MB, keeping one older copy
  (`tool-failures.jsonl.1`).
- **Never breaks a call:** writing is best-effort. If the path isn't writable,
  the server logs one warning to stderr and stops trying that path.

## Retry Behavior

The client automatically retries failed API calls with exponential backoff:

- Always retries HTTP 429 (rate limit) errors
- Retries HTTP 500/503 errors and connection-level failures (a dropped keep-alive
  socket, SSL EOF, timeout) only for idempotent requests (`GET`, `HEAD`,
  `OPTIONS`, `PUT`, `DELETE`). A `POST` (create, upload, acknowledge, consume,
  refund, revoke, defer, commit) is not retried on these, because the server may
  already have applied it and a retry could duplicate the side effect. The one
  exception is opening an edit, since a duplicate empty edit is harmless
- After a connection-level failure the client discards its pooled connections, so the
  next call opens a fresh one instead of reusing a dead socket
- Maximum 3 retries per request
- Calls time out after 60 seconds without a response; file uploads wait up to 10 minutes,
  because Google processes the file before answering
- Backoff starts at 1 second, doubles each retry (max 32 seconds)
- Random jitter is added to prevent thundering herd

## Docker Environment Variables

When running in Docker, the following additional environment variables control the MCP transport:

| Variable | Description | Default |
|---|---|---|
| `MCP_TRANSPORT` | Transport mode: `stdio`, `sse`, or `streamable-http` | `stdio` |
| `MCP_HOST` | Host address to bind to | `0.0.0.0` |
| `MCP_PORT` | Port to listen on | `8000` |

Note: `MCP_HOST` and `MCP_PORT` only apply when using a network transport (`streamable-http` or `sse`). The Dockerfile defaults to `stdio`.
