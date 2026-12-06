## Remote Credentials Management

When running the Play Store MCP server with `streamable-http` transport, you can dynamically update credentials without restarting the server. This is useful for:

- Multi-tenant deployments where different clients use different service accounts
- Rotating credentials without downtime
- Testing with different accounts
- Remote server deployments where file access is restricted

### Starting the Server

Start the server with HTTP transport:

```bash
play-store-mcp --transport streamable-http --host 127.0.0.1 --port 8000
```

Or with environment variables:

```bash
export MCP_TRANSPORT=streamable-http
export MCP_HOST=127.0.0.1
export MCP_PORT=8000
play-store-mcp
```

### Updating Credentials

The server exposes a `/credentials` endpoint that accepts POST requests with credentials in various formats.

> **Access control:** By default the `/credentials` endpoint only accepts requests from
> localhost (loopback addresses). **Behind a reverse proxy this loopback check is not
> sufficient** — proxied requests arrive from the proxy (a loopback address), so the
> check would pass for every remote client. When exposing the endpoint through a proxy,
> set the `PLAY_STORE_MCP_ADMIN_TOKEN` environment variable: with it set, the endpoint
> requires an `Authorization: Bearer <token>` header (compared in constant time) and
> accepts authenticated requests from any host.

#### Method 1: Send Credentials JSON Object

Send the service account credentials directly as a JSON object:

```bash
curl -X POST http://localhost:8000/credentials \
  -H "Content-Type: application/json" \
  -d '{
    "credentials": {
      "type": "service_account",
      "project_id": "your-project-id",
      "private_key_id": "your-key-id",
      "private_key": "-----BEGIN PRIVATE KEY-----\n...\n-----END PRIVATE KEY-----\n",
      "client_email": "your-service-account@your-project.iam.gserviceaccount.com",
      "client_id": "123456789",
      "auth_uri": "https://accounts.google.com/o/oauth2/auth",
      "token_uri": "https://oauth2.googleapis.com/token",
      "auth_provider_x509_cert_url": "https://www.googleapis.com/oauth2/v1/certs",
      "client_x509_cert_url": "https://www.googleapis.com/oauth2/v1/certs/your-service-account"
    }
  }'
```

#### Method 2: Send Credentials JSON String

Send the credentials as a JSON string:

```bash
CREDS=$(cat /path/to/service-account.json | jq -c .)
curl -X POST http://localhost:8000/credentials \
  -H "Content-Type: application/json" \
  -d "{\"credentials\": \"$CREDS\"}"
```

#### Method 3: Send Base64-Encoded Credentials

Send the credentials as a base64-encoded string (useful for environment variables):

```bash
CREDS_B64=$(cat /path/to/service-account.json | base64 -w 0)
curl -X POST http://localhost:8000/credentials \
  -H "Content-Type: application/json" \
  -d "{\"credentials_base64\": \"$CREDS_B64\"}"
```

### Response Codes

- `200 OK`: Credentials updated successfully
- `400 Bad Request`: Invalid request format or malformed JSON
- `401 Unauthorized`: Credentials are invalid or cannot be authenticated
- `500 Internal Server Error`: Server error during credential update

### Success Response

```json
{
  "success": true,
  "message": "Credentials updated successfully"
}
```

### Error Response

```json
{
  "success": false,
  "error": "Error description"
}
```

### Python Example

```python
import json
import requests

# Load credentials from file
with open('/path/to/service-account.json') as f:
    credentials = json.load(f)

# Update server credentials
response = requests.post(
    'http://localhost:8000/credentials',
    json={'credentials': credentials}
)

if response.status_code == 200:
    print("Credentials updated successfully")
else:
    print(f"Error: {response.json()['error']}")
```

### Security Considerations

1. **Use HTTPS in production**: Always use HTTPS when sending credentials over the network
2. **Authenticate the endpoint**: Behind a reverse proxy the built-in localhost check is
   bypassed (the peer is the proxy), so set `PLAY_STORE_MCP_ADMIN_TOKEN` and require an
   `Authorization: Bearer` header. Proxy-level auth (e.g. `auth_basic`) is a useful extra
   layer but must not be the *only* gate.
3. **Network isolation**: Run the server in a private network or use VPN
4. **Credential rotation**: Regularly rotate service account keys and the admin token
5. **Audit logging**: Monitor credential update requests
6. **Use a strong token and rate-limit**: Generate a high-entropy token (e.g.
   `openssl rand -hex 32`) and throttle repeated invalid `Authorization` attempts at the
   reverse proxy (e.g. nginx `limit_req`), since the endpoint itself does not rate-limit.
   The server logs a startup warning if `PLAY_STORE_MCP_ADMIN_TOKEN` is shorter than 16
   characters.
7. **Only Google's token endpoint is accepted**: credentials, whether sent to
   `/credentials` or in an `X-Google-Credentials` header, are rejected unless their
   `token_uri` is absent or exactly `https://oauth2.googleapis.com/token`. This stops a
   caller from pointing the server's OAuth token refresh at a URL they control.

### Example with Authentication

Set an admin token on the server:

```bash
export PLAY_STORE_MCP_ADMIN_TOKEN="$(openssl rand -hex 32)"
play-store-mcp --transport streamable-http --host 127.0.0.1 --port 8000
```

Then send it with each request:

```bash
curl -X POST https://your-server.com/credentials \
  -H "Authorization: Bearer $PLAY_STORE_MCP_ADMIN_TOKEN" \
  -H "Content-Type: application/json" \
  -d @credentials.json
```

Behind nginx, forward the `Authorization` header to the app (optionally layering
`auth_basic` on top for defence in depth):

```nginx
location /credentials {
    proxy_set_header Authorization $http_authorization;
    proxy_pass http://localhost:8000;
}
```

### Troubleshooting

**Error: "Missing 'credentials' or 'credentials_base64' in request body"**
- Ensure your request includes either `credentials` or `credentials_base64` field

**Error: "Invalid JSON in credentials string"**
- Verify the credentials JSON is properly formatted
- Use `jq` to validate: `cat credentials.json | jq .`

**Error: "Invalid credentials"**
- Verify the service account has the necessary permissions
- Check that the credentials file is not corrupted
- Ensure the service account is enabled in Google Cloud Console

**Error: "credentials must be a string or object"**
- The `credentials` field must be either a JSON object or a JSON string
- Don't send other types like numbers or arrays
