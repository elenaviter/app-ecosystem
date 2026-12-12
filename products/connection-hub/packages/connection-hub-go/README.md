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
| `oauth_profile_sessions.authorize(name=, endpoint=, scope=, default_scope=, client_name=, client_metadata=, provisioned_client_id=, client_metadata_url=, whole_card=, callback_port=, device=, device_presenter=, timeout_seconds=, browser_opener=)` | `OAuthProfileSessions.Authorize(ctx, AuthorizeOptions{...})`, the same fields, returns `OAuthProfileAuthorizationResult{Profile, Probe}` |
| `oauth_profile_sessions.reconnect(profile_name, callback_port=, device=, device_presenter=, timeout_seconds=, browser_opener=)` | `OAuthProfileSessions.Reconnect(ctx, name, ReconnectOptions{...})` |
| `oauth_profile_sessions.verify_credential_store` | `OAuthProfileSessions.VerifyCredentialStore(ctx)` |
| `probe_remote_tools`, `ProbeResult` | `ProbeRemoteTools(ctx, endpoint, bearer)`, `ProbeResult` |
| `pkce.code_challenge`, `generate_pkce`, `PKCEParameters` | `CodeChallenge`, `GeneratePKCE`, `PKCEParameters` (the verifier stays unexported) |
| `LoopbackCallbackServer(expected_state=, expected_issuer=, issuer_required=, port=)`, `.redirect_uri`, `.wait`, `.close`, `AuthorizationCallback` | `NewLoopbackCallbackServer(state, issuer, issuerRequired, port)`, `.RedirectURI()`, `.Wait(ctx, timeout)`, `.Close()`, `AuthorizationCallback` (the code stays unexported) |
| `DeviceAuthorizationPrompt` (the device presenter's argument) | `DeviceAuthorizationPrompt`, `DevicePresenter` (the device code stays unexported) |
| the command line's `--no-open` printer and device prompt | `PrintAuthorizationURL(w)`, `PrintDeviceAuthorization(w)`; `DefaultBrowserOpener` stands in for `webbrowser.open` |

Inside, the sign-in ports what `authorize` and `reconnect` use, unexported:
authorization server metadata with its device and CIMD fields, the MCP
endpoint discovery's scope choice, `OAuthClient` (native client
registration by DCR, a provisioned client or a client metadata document,
device client registration, the authorization URL, the code and device-code
exchanges, device authorization, revocation), `OAuthClientRegistration`,
`BrowserAuthorizationFlow.authorize_discovered`,
`DeviceAuthorizationFlow.authorize_discovered` (polling with
`authorization_pending` and `slow_down`), `client_uses_full_card_catalog`, and
Python's `parse_qs`, `unquote`, `urlencode`, `html.escape` and
`secrets.compare_digest` where the callback needs their exact behaviour.

A sign-in in a Go process:

```go
sessions := caller.BuildCallerServices(caller.StatePaths{}).OAuthProfileSessions
result, err := sessions.Authorize(ctx, caller.AuthorizeOptions{
    Name: "relay", Endpoint: "https://hub.example/mcp",
    BrowserOpener: caller.PrintAuthorizationURL(os.Stderr), // or nil: DefaultBrowserOpener
})
// Device login instead:
// caller.AuthorizeOptions{..., Device: true, DevicePresenter: caller.PrintDeviceAuthorization(os.Stderr)}
```

It writes the same `profiles.json` record and credential-store entry as the
Python caller, under the same locks
(`profiles.json.<name>.oauth.authorize.lock`, the transaction lock and the
credential lock), and revokes a grant it can't store, exactly where Python
does.

Every call that can wait takes a `context.Context`. Its cancellation stops the
wait, with two exceptions, the same as in Python: a token refresh that has
reached the token endpoint finishes and stores the rotated token even after its
caller has gone. The server has rotated the token, so the replacement is the
only copy. Call `DrainPendingRefreshes` before a process exits. And a sign-in
cancelled after the server issued its grant revokes the grant to completion
before it returns, unless the grant is already stored.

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
  4 KB, and must be printable ASCII: `find-generic-password -w` prints any
  other value as hex. A control character (a line break above all, which
  would start a second `security` command) is refused on write. A Keychain item that Python created may ask the person
  once to allow `security` to read it.
- **Windows:** not supported yet (`unsupported_credential_store`), and
  neither are the state-file locks there.

Tests and other stores use `WithNativeBackend`. `NewMemoryBackend` is an
in-memory store with the same addressing.

## Not ported yet

Planned for a later change:

- `ProfileStore.remove_matching`;
- `oauth_profile_sessions.credential_present_bounded`, `probe`, `revoke`,
  `retire_*`;
- `profile_service.probe_profile`, `disconnect` (with `force`) and
  `retire_revoked`;
- the installations and host stores.

Left out because sign-in doesn't use them:

- the OAuth session store (`oauth-sessions.json`, `OAuthSessionStore`,
  `OAuthSessionRepository`): only `BrowserAuthorizationFlow.authorize_and_store`
  writes it, and profile sign-in goes through `authorize_discovered`;
- `BrowserAuthorizationFlow.authorize_and_store` and the flows' own discovery
  entry points (`authorize`, `DeviceAuthorizationFlow.authorize`); the sign-in
  discovers through the MCP endpoint first, as Python's profile sign-in does.

Profile names are validated and canonicalized the way `validate_name` does
(surrounding whitespace stripped, then `^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$`) at
every entry point that takes a name, before any lock path, pending-refresh key
or file is derived. A rejected name returns `invalid_name` and touches nothing.
This is stricter than Python's `ProfileStore.get`, which looks a name up as
given: `Get(" relay ")` finds `relay` in Go and nothing in Python.

Other differences:

- **Protocol version:** the MCP handshake is the Streamable HTTP
  `initialize` at protocol `2025-11-25`, which Connection Hub accepts. The
  Python SDK tries the modern `2026-07-28` discovery first. Tool-list change
  subscriptions aren't ported. Server notifications reach `WithMessageHandler`.
- **Request records:** lock and request spans (Python's `lock_spans` and
  `request_records` telemetry, log lines only) aren't written.
- **Failure kinds:** an unreachable OAuth endpoint's `failure_kind` uses
  httpx's class names (`ConnectError`, `ConnectTimeout`, `ReadTimeout`) as
  closely as Go's errors allow.

Differences in sign-in:

- **Defaults:** `AuthorizeOptions.ClientName` `""` means `DefaultClientName`
  (`Connection Hub CLI`); Python's explicit `client_name=""` is refused with
  `oauth_value_invalid` when it registers a client. `Timeout` 0 means
  300 seconds; Python's `timeout_seconds=0` waits one second. A negative
  `Timeout` waits one second, as Python's does.
- **A cancelled commit:** once the credential and its profile start to be
  stored, a cancellation of `ctx` no longer interrupts them, and `Authorize`
  returns the stored profile. Python stores both too, then raises the
  cancellation.
- **Lock files that can't be opened:** an authorization lock that fails for
  another reason than a timeout returns `oauth_profile_lock_failed`; Python
  raises the raw `OSError`.
- **One message:** `oauth_reconnect_device_client_unauthorized` says "the Card
  continuity check" where Python's message names an internal work item before
  "Card"; the fixture generator leaves that word out of the expected message.
- **The loopback callback's HTTP:** it answers HTTP/1.1 with
  `Connection: close` and no `Server` header; Python's `http.server` answers
  HTTP/1.0 and names itself. The status, the HTML body and the other headers
  (`Cache-Control: no-store`, `Pragma: no-cache`,
  `X-Content-Type-Options: nosniff`) are Python's. A method other than GET gets
  501 with a short body rather than `send_error`'s page, and a request Go's
  HTTP server can't parse is refused by it (400) before the handler, where
  `http.server` sends its own error page. A response whose state or issuer
  isn't ASCII gets no response at all, as in Python, where
  `secrets.compare_digest` raises.
- **The default browser:** `DefaultBrowserOpener` runs `/usr/bin/open` on
  macOS and `xdg-open` on Linux when `DISPLAY` or `WAYLAND_DISPLAY` is set,
  and returns false elsewhere. Python's `webbrowser` also reads `BROWSER` and
  tries console browsers. Pass `PrintAuthorizationURL` where no browser is.

One behaviour is the same in both but easy to miss: a token endpoint that
answers `device_authorization_restart_required` over HTTP isn't recognized,
because the code isn't in the registered token error codes, so the device
login ends with `oauth_token_request_failed` rather than
`oauth_device_authorization_restart_required`.

## Conformance fixtures

`testdata/*.json` is written by `conformance/generate.py`, which runs the
Python caller itself. It covers:

- state paths, URL parsing and validation, profile records, and the exact
  `profiles.json` bytes;
- token JSON, bearer normalization, the refresh form, and both Retry-After
  parsers;
- token-error sanitizing, OAuth discovery metadata, and the MCP error mapping;
- the keyring records both stores write through a fake backend;
- sign-in (`signin.json`, `signin_flows.json`, written by
  `conformance/signin_fixtures.py`): PKCE, query parsing, authorization server
  metadata and its refusals, client registration requests and responses, the
  authorization URL, the code, device and revocation forms, device prompts and
  polling (`authorization_pending`, `slow_down`, `expired_token`,
  `access_denied` and the other refusals, the deadline), the loopback callback
  driven over a socket (state mismatch, provider errors, issuer checks, paths,
  strict query parsing), and whole sign-ins and reconnects against a fake
  authorization server, with the `profiles.json` bytes and the
  credential-store records they leave.

The Go sign-in tests run the same sign-ins against an `httptest` server and
compare the profile, the stored files, the credential records and every
request with the fixture.

The Go tests read the fixtures. Regenerate them after the Python caller
changes; a changed fixture is a behaviour the Go port must follow.

**The regeneration environment is pinned.** `conformance/regenerate.sh` runs
the generator in a fixed environment:

- the `python:3.11-slim` image, pinned by digest (Python 3.11.18);
- the third-party versions in `conformance/constraints.txt` (platformdirs
  4.12.3, mcp 2.0.0, keyring 25.7.0 and the rest);
- connection-hub, app-foundation and service-foundation from the same
  checkout, so the fixtures follow the commit they sit in.

The generator runs with an empty environment apart from `PATH`. Each path case
runs in a child process whose `HOME`, `XDG_CONFIG_HOME`, `XDG_CACHE_HOME` and
`CONNECTION_HUB_STATE_DIR` are the case's own, so the host's values never
reach a fixture. Two runs give identical files. From this directory (it needs
Docker and network access for the pinned packages):

```bash
conformance/regenerate.sh            # writes testdata/
go test ./...
```

The patch level matters: CPython 3.12.3 treats an IPv4-mapped `::ffff:127.0.0.1`
as not loopback, while 3.11.18 and 3.12.4 and later treat it as loopback. The
Go port follows the current releases and the pinned environment.

**Path cases are per platform.** `paths.json` holds cases for `linux` and
`darwin`. The darwin cases come from platformdirs' macOS code, which the
generator drives by importing platformdirs with `sys.platform` set to
`darwin`. `TestConformancePaths` runs the cases for `runtime.GOOS` through the
public functions, and skips with a message on a platform the fixture lacks.
`TestConformancePathsEveryPOSIXPlatform` runs both platforms' cases through the
per-platform selection, so a Linux run checks the macOS rules too. Windows
cases aren't generated: platformdirs reads the Windows shell folder through
`ctypes`, which a Linux run can't drive.

Three live checks are opt-in:

- **MCP:** `conformance/live_mcp_server.py` serves the Python MCP SDK's
  Streamable HTTP server; `TestLivePythonMCPServer` runs against it (see the
  script's docstring).
- **Keyring:** `conformance/live_keyring.sh <python> <go test binary> <empty dir>`
  starts a throwaway session bus and keyring. In it, the Python caller writes,
  the Go caller reads, replaces and removes, the Python caller checks, and a
  locked keyring is refused at once.
- **Keychain (macOS):** `CONNECTION_HUB_GO_LIVE_KEYCHAIN=1 go test ./caller -run
  TestLiveThrowawayKeychain` creates a keychain in a temporary folder and runs
  the backend's writes, replaces, reads and removes against it, then removes
  it. Every command names that file, so the login keychain is never used, and
  the test fails if the user's keychain search list or default keychain
  changed. Each call has 20 seconds; a call that doesn't answer is taken as a
  Keychain dialog. Python's `keyring` can't be pointed at another keychain, so
  Python and Go sharing items is not part of this check.
