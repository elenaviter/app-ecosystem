# connection-hub-go

The Go caller for Connection Hub. A Go process uses it to open the same local
caller profiles that the Python caller (`connection_hub.caller`) and the
`connection-hub` command line write, and to call a Connection Hub MCP endpoint
with them. It reads and writes the same `profiles.json`, the same native
credential-store entries, the same lock files, and returns the same error codes.

```go
import "github.com/elenaviter/app-ecosystem/products/connection-hub/packages/connection-hub-go/caller"

services := caller.BuildCallerServices(caller.StatePaths{}) // zero value: the default state directory
remote, err := services.ConnectProfileTools(ctx, "my-profile")
if err != nil {
    if e, ok := caller.AsError(err); ok {
        log.Printf("%s (HTTP %d, retry after %v)", e.Code, e.HTTPStatus, e.RetryAfterSeconds)
    }
    return err
}
defer remote.Close()
tools, err := remote.ListTools(ctx, "")
result, err := remote.CallTool(ctx, "echo", map[string]any{"text": "hello"})
```

## Install

The module lives in a subdirectory of the App Ecosystem repository, so a
release is tagged `products/connection-hub/packages/connection-hub-go/vX.Y.Z`.
Until the first tag exists, pin a commit:

```bash
go get github.com/elenaviter/app-ecosystem/products/connection-hub/packages/connection-hub-go@<commit>
```

It needs Go 1.22 or later. Its one dependency is `github.com/godbus/dbus/v5`,
for the Linux Secret Service.

## What it ports

The Go names mirror the Python ones.

| Python (`connection_hub.caller`) | Go (`caller`) |
| --- | --- |
| `StatePaths(root)`, `StatePaths.default()`, `.root`, `.profiles` | `NewStatePaths(root)`, `DefaultStatePaths()`, `.Root`, `.Profiles()` (and `.Installations()`, `.Host()`, `.OAuthSessions()`) |
| `build_caller_services(paths=...)` | `BuildCallerServices(paths, options...)` returns `Profiles`, `Credentials`, `OAuthProfileSessions` |
| `ProfileStore.get`, `require`, `list`, `add`, `update`, `remove` | `ProfileStore.Get`, `Require`, `List`, `Add`, `Update`, `Remove` |
| profile fields `name`, `endpoint`, `access_id`, `auth_type`, `oauth.client_id` | `CallerProfile.Name`, `Endpoint`, `AccessID`, `AuthType`, `OAuth.ClientID` (and the rest of the record) |
| `resolve_profile_bearer` | `CallerServices.ResolveProfileBearer`, which returns an opaque `Bearer` |
| `oauth_profile_sessions.access_token`, `refresh_access_token`, `access_token_expiry` | `OAuthProfileSessions.AccessToken`, `RefreshAccessToken`, `AccessTokenExpiry` |
| `drain_pending_refreshes(timeout)` | `DrainPendingRefreshes(timeout)` |
| `connect_profile_tools`, `connect_remote_tools(endpoint, bearer)` | `CallerServices.ConnectProfileTools`, `ConnectRemoteTools(ctx, endpoint, bearer)` |
| `ConnectionHubClientError`, `CredentialError`, `UpstreamError` (and the other kinds) | `*Error`, with `Kind`, `Code`, `Message`, `HTTPStatus`, `RetryAfterSeconds`, `Details` |
| `normalize_bearer`, `validate_name`, `validate_endpoint`, `validate_access_id` | `NormalizeBearer`, `ValidateName`, `ValidateEndpoint`, `ValidateAccessID` |

Every call that can wait takes a `context.Context`. Its cancellation stops the
wait, with one exception, the same as in Python: a token refresh that has
reached the token endpoint finishes and stores the rotated token even after its
caller has gone. The server has rotated the token, so the replacement is the
only copy. Call `DrainPendingRefreshes` before a process exits.

### The credential stays opaque

- A `Bearer` prints, formats and encodes as `[redacted]`. It leaves the value
  only through `Bearer.Authorize(request)`, which sets the `Authorization`
  header, and through `Reveal()`, for a transport this package doesn't own.
- `OAuthTokenSet` never exposes its refresh token.
- Errors carry codes, statuses and safe server reasons, never a token. A token
  endpoint's `error_description` is shown only when it can't echo a submitted
  value, the same check the Python caller makes.

### Errors

The codes are the Python caller's. The MCP connection codes are
`mcp_authorization_rejected`, `mcp_rate_limited`, `mcp_busy`,
`mcp_connection_timeout`, `mcp_endpoint_unreachable` and
`mcp_connection_failed`:

- a 429, or a 503 that names a wait, sets `HTTPStatus` and `RetryAfterSeconds`,
  with the same values in `Details` (`status`, `retry_after_seconds`);
- a token-endpoint failure (`oauth_token_request_failed`) carries `HTTPStatus`,
  `RetryAfterSeconds` and `Details` (`method`, `url`, `request_id`, `status`,
  `oauth_error`, `server_reason`).

After the connection is open:

- a tool's own failure is a `CallToolResult` with `IsError` set;
- a request the server refuses is an `*RPCError`;
- a transport failure is an `*Error` with the same codes as above.

### The native credential store

Values are stored exactly as Python's `keyring` stores them, under the same
services:

- `tech.kdcube.connection-hub.delegated-caller` holds the raw static bearer;
- `tech.kdcube.connection-hub.oauth-profile` holds the OAuth token JSON;
- the account is the profile's `credential_ref`.

A value either caller writes, the other reads.

- **Linux:** the default Secret Service collection over D-Bus, with the same
  item attributes and label as Python's `keyring`. Like the Python caller, it
  refuses a locked or missing collection at once
  (`credential_store_locked`, `credential_store_missing`) and never prompts.
- **macOS:** the login Keychain through `/usr/bin/security`. The value goes on
  standard input, never in a process argument. A value is limited to about
  4 KB. A Keychain item that Python created may ask the person once to allow
  `security` to read it.
- **Windows:** not supported yet (`unsupported_credential_store`), and
  neither are the state-file locks there.

Tests and other stores use `WithNativeBackend`. `NewMemoryBackend` is an
in-memory store with the same addressing.

## Not ported yet

Planned for a second change:

- `ProfileStore.remove_matching`;
- `oauth_profile_sessions.authorize` (browser and device sign-in),
  `reconnect`, `credential_present_bounded`, `probe`, `revoke`, `retire_*`;
- `profile_service.probe_profile`, `disconnect` (with `force`) and
  `retire_revoked`;
- the installations, host and OAuth session stores.

A Go process can't create a profile or sign in yet. It uses profiles that
`connection-hub` or `pb` created.

Other differences:

- **Protocol version:** the MCP handshake is the Streamable HTTP
  `initialize` at protocol `2025-11-25`, which Connection Hub accepts. The
  Python SDK tries the modern `2026-07-28` discovery first. Tool-list change
  subscriptions aren't ported. Server notifications reach `WithMessageHandler`.
- **Request records:** lock and request spans (Python's `lock_spans` and
  `request_records` telemetry) aren't written.
- **Failure kinds:** an unreachable OAuth endpoint's `failure_kind` uses
  httpx's class names (`ConnectError`, `ConnectTimeout`, `ReadTimeout`) as
  closely as Go's errors allow.

## Conformance fixtures

`testdata/*.json` is written by `conformance/generate.py`, which runs the
Python caller itself. It covers:

- state paths, URL parsing and validation, profile records, and the exact
  `profiles.json` bytes;
- token JSON, bearer normalization, the refresh form, and both Retry-After
  parsers;
- token-error sanitizing, OAuth discovery metadata, and the MCP error mapping;
- the keyring records both stores write through a fake backend.

The Go tests read the fixtures. Rerun the generator after the Python caller
changes; a changed fixture is a behaviour the Go port must follow. From the
repository root:

```bash
D=$PWD
PYTHONPATH=$D/products/connection-hub/packages/connection-hub/src:$(ls -d $D/packages/*/src | tr '\n' ':') \
  python products/connection-hub/packages/connection-hub-go/conformance/generate.py
cd products/connection-hub/packages/connection-hub-go && go test ./...
```

Two live checks are opt-in:

- **MCP:** `conformance/live_mcp_server.py` serves the Python MCP SDK's
  Streamable HTTP server; `TestLivePythonMCPServer` runs against it (see the
  script's docstring).
- **Keyring:** `conformance/live_keyring.sh <python> <go test binary> <empty dir>`
  starts a throwaway session bus and keyring. In it, the Python caller writes,
  the Go caller reads, replaces and removes, the Python caller checks, and a
  locked keyring is refused at once.
