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
For example:

```bash
go get github.com/elenaviter/app-ecosystem/products/connection-hub/packages/connection-hub-go@v0.2.2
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
| `remote.list_tools(params=)`, `remote.call_tool(name=, arguments=, meta=)` | `RemoteTools.ListTools(ctx, cursor)`, `CallTool(ctx, name, arguments)`, `CallToolWithMeta(ctx, name, arguments, meta)` |
| `ConnectionHubClientError`, `CredentialError`, `UpstreamError` (and the other kinds) | `*Error`, with `Kind`, `Code`, `Message`, `HTTPStatus`, `RetryAfterSeconds`, `Details` |
| `normalize_bearer`, `validate_name`, `validate_endpoint`, `validate_access_id` | `NormalizeBearer`, `ValidateName`, `ValidateEndpoint`, `ValidateAccessID` |
| `oauth_profile_sessions.authorize(name=, endpoint=, scope=, default_scope=, client_name=, client_metadata=, provisioned_client_id=, client_metadata_url=, whole_card=, callback_port=, device=, device_presenter=, timeout_seconds=, browser_opener=)` | `OAuthProfileSessions.Authorize(ctx, AuthorizeOptions{...})`, the same fields, returns `OAuthProfileAuthorizationResult{Profile, Probe}` |
| `oauth_profile_sessions.reconnect(profile_name, callback_port=, device=, device_presenter=, timeout_seconds=, browser_opener=)` | `OAuthProfileSessions.Reconnect(ctx, name, ReconnectOptions{...})` |
| `oauth_profile_sessions.verify_credential_store` | `OAuthProfileSessions.VerifyCredentialStore(ctx)` |
| `probe_remote_tools`, `ProbeResult` | `ProbeRemoteTools(ctx, endpoint, bearer)`, `ProbeResult` |
| `profile_service.probe_profile(name)` | `CallerServices.ProbeProfile(ctx, name)` |
| `profile_service.disconnect(name, force=)`, `ProfileRemoval` | `CallerServices.Disconnect(ctx, name, DisconnectOptions{Force})`, `ProfileRemoval{Profile, DanglingInstallations}` |
| `profile_service.retire_revoked(name, access_id=)` | `CallerServices.RetireRevoked(ctx, name, accessID)` |
| `oauth_profile_sessions.probe`, `credential_present_bounded` | `OAuthProfileSessions.Probe`, `CredentialPresentBounded` |
| `ProfileStore.remove_matching(name, expected)` | `ProfileStore.RemoveMatching(ctx, expected)` (the name is `expected.Name`) |
| `InstallationStore` (`list`, `for_profile`, `get`, `add`, `remove`), `ManagedInstallation`, `HelperLaunch`, `create_bridge`, `create_oauth` | `CallerServices.Installations` (`List`, `ForProfile`, `Get`, `Add`, `Remove`), `ManagedInstallation`, `HelperLaunch`, `NewBridgeInstallation`, `NewOAuthInstallation` |
| `read_native_store_selection`, `NativeStoreSelection` | `ReadNativeStoreSelection(root, goos)`, `NativeStoreSelection` (read by `BuildCallerServices` itself) |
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
// A Card that takes over from another caller of the same person, no wider than that one (device login only,
// at a server that announces device_succession_supported; any other is refused before it is asked):
// caller.AuthorizeOptions{..., Succeeds: &caller.Succession{ProofProfile: "own", PredecessorAccessID: "<access id>"}}
```

It writes the same `profiles.json` record and credential-store entry as the
Python caller, under the same locks
(`profiles.json.<name>.oauth.authorize.lock`, the transaction lock and the
credential lock), and revokes a grant it can't store, exactly where Python
does. On Linux, if Secret Service rejects the first credential write because
the session is gone, the caller opens a new store session and tries the same
write once. The existing grant and profile reference stay with that attempt.
A locked or refusing store, or a write with an uncertain result, follows the
ordinary failure path.

If a first sign-in fails and the grant cannot be revoked, the
`oauth_profile_cleanup_failed` error includes `first_failure_code` and
`cleanup_failure_code` in its details. They contain caller-defined categories.

### Disconnecting and forgetting a profile

- `Disconnect` revokes the profile's Card at its server, then removes its
  credential and record, under the profile's credential lock, so no refresh
  or reconnect runs in between. Under that lock it reads the record again:
  when the record is gone or now names another credential (the profile was
  forgotten and signed in again under the same name in the meantime), it
  revokes nothing and removes nothing (`profile_changed`). Otherwise it
  revokes and removes the record it read under the lock, and removes it only
  while it is still exactly that record. It revokes the refresh token (the access
  token when there is none) at the revocation endpoint recorded at sign-in,
  which the server must still publish (`oauth_profile_server_changed`
  otherwise). If the record can't be removed, the credential is put back
  (`oauth_profile_store_rollback_failed` when that fails too). A profile that
  MCP clients still name is refused with `profile_in_use`, unless
  `DisconnectOptions.Force`; the forced removal counts them in
  `DanglingInstallations` and leaves them in place.
- `RetireRevoked` forgets an OAuth profile whose Card was revoked in
  Connection Hub and whose credential is gone from this machine, given its
  exact recorded access_id. It makes no network call and never writes or
  removes a credential: a credential still in custody is refused
  (`oauth_profile_credential_present`), and so is a record that changed
  meanwhile (`profile_changed`).
- `ProbeProfile`, `Disconnect` and `RetireRevoked` return
  `oauth_profiles_unavailable` when the services have no OAuth sessions, as
  Python's `ProfileService` does. `ResolveProfileBearer` returns
  `oauth_profile_session_unavailable` there, as Python's
  `resolve_profile_bearer` does.

A credential-store read gives up after 30 seconds with
`oauth_credential_custody_timeout`, as Python's custody reads do (a locked
store waiting for a prompt nobody sees): `CredentialPresentBounded`,
`RetireRevoked`'s check, and the token read behind `AccessToken`. A write is
never abandoned.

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
  An item's lock state comes from the service's own search (its unlocked and
  locked lists), not from a property read. A call whose context ends returns
  at once, but its connection stays open until the store answers, at most
  `StoreReplyTimeout` (25 seconds): gnome-keyring 46.1 aborts, and comes back
  locked, when it answers a property read whose caller has already gone. A
  program calls `caller.DrainStoreCalls(timeout)` before it exits, so its exit
  doesn't close a waiting call either. A call still unanswered at either bound
  writes one line through `StoreCallNotice` (a code and an operation, never an
  item or a value): `store_call_unanswered`, or `store_call_pending_at_exit`.
- **macOS:** the login Keychain through `/usr/bin/security`. The value goes on
  standard input, never in a process argument. A value is limited to about
  4 KB, and must be printable ASCII: `find-generic-password -w` prints any
  other value as hex, so a value that is not ASCII is refused on write. A
  control character (a line break above all, which would start a second
  `security` command) is refused on write too. Every `security` call has
  20 seconds; one that doesn't answer is most likely waiting on a Keychain
  dialog, and is stopped and reported, never retried. A Keychain item that
  Python's `keyring` created may ask the person once to allow `security` to
  read it; the store selection below avoids that.
- **Windows:** not supported yet (`unsupported_credential_store`), and
  neither are the state-file locks there.

**Listing what a service holds.** `ListNativeAccounts(ctx, backend, service)`
returns the accounts stored under one service, sorted, each once, and never
a value. A program can use it to count what the store keeps and to find
entries nothing reads any more. A backend that can't list is refused with
`native_list_unsupported`; a backend written elsewhere implements the
optional `NativeLister` to list.

A store lists the names it writes: `CredentialStore.StoredAccounts` and
`OAuthCredentialStore.StoredAccounts` take the state root's selection into
account (a `macos-security-tool` root's names end in
`.macos-security-tool`), and during a transition list the old name too,
marked `Legacy`. Each name's accounts are split into the credential refs,
the count of chunks that belong to a listed ref's chunked value, and the
chunks whose ref is gone (`OrphanChunks`). `MultiGenerationRefs` names the
listed refs whose chunks carry more than one generation: a failed or
interrupted write left all but one, at least. Which is live is in the ref's
manifest, a value, so a listing names them and removes nothing. Listing a bare backend with a
base service name finds nothing on a `macos-security-tool` root: list
through the store.

A program that keeps the store clean opens one name with
`OpenNativeNamespace(service)`: `StoredAccounts` lists it the same way,
`Remove(ref)` deletes a value, and `RemoveOrphanChunk(account)` deletes one
chunk whose ref is gone. Both remove by name and never read a value: `Remove`
finds a chunked value's chunks in the listing (each chunk names its ref's
digest), deletes them, then the ref. It takes the name as given, so the
caller applies a root's selection itself (`NativeStoreSelection.Service`),
and it refuses a locked Linux store as the stores do.

**Removing what an unfinished write left.** `OAuthProfileSessions.UnfinishedWrites(ctx)`
lists the OAuth profile store once and returns the refs with chunks of more
than one generation. `RemoveUnfinishedWrite(ctx, profileName, found)` then
removes, for one profile, the listed chunks its current value does not use. It
removes nothing unless the current value is complete and is a readable
sign-in, and it refuses a listing younger than `UnfinishedWriteAge` (10
minutes) with `unfinished_write_too_recent`: until then a chunk may belong to
a write that is still under way. `found.Wait(time.Now())` is the time left.

- **Linux:** a Secret Service search by the `service` attribute alone; each
  item's `username` attribute is read, which works while the item is locked.
  An item without a `username` is left out; an item whose attributes can't
  be read fails the whole list.
- **macOS:** `security dump-keychain` without `-d`, which prints every item's
  attributes and no value. Only the generic passwords whose `svce` is the
  service are kept, and no other item's names leave the call. A listing that
  can't be read to its end is an error, never a short list.

**The store selection.** A state root may carry `native-store.json` beside
`profiles.json`, read by `BuildCallerServices` with the same rules as
Python's `read_native_store_selection`:

```json
{"format": "connection_hub.native_store.v1", "backend": "macos-security-tool"}
```

- No file, or `"backend": "default"`: the platform's default store and
  service names.
- `"macos-security-tool"`, on macOS only: every service name gets the
  suffix `.macos-security-tool`. A Keychain lookup is not scoped by state
  root, so the suffix keeps such a root off every item the default store
  wrote, and the other way round. Python then also stores through
  `/usr/bin/security`, so both callers reach the same items without an
  access prompt. Go always uses `/usr/bin/security` on macOS; the selection
  changes only its service names.
- On another platform that selection is `native_store_selection_unsupported`.
  Any other content (unreadable, not JSON, not exactly these two keys, another
  format or backend) is `native_store_selection_invalid`. Either way the
  credential stores are unavailable and nothing falls back to the default.

Tests and other stores use `WithNativeBackend`. `NewMemoryBackend` is an
in-memory store with the same addressing.

**Other service names.** `WithCredentialServiceNames(CredentialServiceNames{DelegatedCaller, OAuthProfile})`
stores a caller's values under its own service names instead of the two above.
An empty field keeps its default, and the store selection still adds its
suffix. Python has no such option, so a caller that uses it no longer shares
its items with the Python caller.

**Moving to other service names.** The stored values change after they are
written: a token refresh and a bearer replacement rewrite them. A one-time
copy would leave the old item holding a spent refresh token, and a rollback to
a release that reads the old names would fail its first sign-in. So a caller
that moves adds `WithLegacyCredentialServiceNames(old, report)` for as long as
an older release may still run or be rolled back to:

- **Read:** both names. This release writes both, so when the old name holds
  a value the new one lacks or differs from, an older release wrote it later,
  after a rollback. That value is the current one: it is written under the
  new name and read back there. So each item moves the first time it is used,
  and no list of items is needed. This costs one more store read per lookup,
  during the transition only. A move or an old-name read that fails is
  reported once and not tried again until the process starts again; the old
  value is still used, so nothing is lost. (A macOS Keychain that refused the
  move was otherwise asked again on every read, about twice a second.)
- **Write:** to the new name, then to the old one, so the old item stays
  current. A write the old name refuses is reported (`mirror_failed`), and the
  caller's write still stands. The old item is then removed, because it is
  stale: a rollback signs in again instead of using a spent token. If that
  removal fails too (`legacy_remove_failed` after `mirror_failed`), the stale
  item stays and the next read takes it as the newer value: act on that
  report, by fixing the store and signing the profile in again.
- **Remove:** from both names. A removal the old name refuses is returned, so
  a removed credential does not stay behind.
- **Report:** `report` receives each step (`moved`, `move_unverified`,
  `move_failed`, `legacy_read_failed`, `mirror_failed`,
  `legacy_remove_failed`, and, when the transition ends, `legacy_removed`) with the service
  names, the account (the `credential_ref`) and the store's code, never a
  value. `Cause` is the code under it when there is one (the reason a
  `native_secret_cleanup_failed` cleanup was needed) and `ExitCode` the
  native tool's exit code when the store gave one (the macOS `security`
  tool). `Printed` is a fixed label for what the tool printed when it failed,
  never the text, which may echo the value: `duplicate_item`, `item_not_found`,
  `interaction_not_allowed`, `auth_failed`, `keychain_locked`,
  `no_such_keychain`, `bad_command`, `write_permissions`, `other`, or
  `timeout` when it did not answer in time. `LineBytes` is the length of the
  `security -i` line, and `Part` the item of a chunked write that failed
  (`chunk 2 of 3`, `manifest`). For a cleanup failure, `CleanupCode`,
  `CleanupExitCode` and `CleanupPrinted` describe the cleanup's own failure
  the same way.

Empty fields in `old` keep the defaults above. A name equal to its new one is
no transition.

**Ending the transition.** A later release of the caller replaces the option
with `WithRetiredLegacyCredentialServiceNames(old, report)`, for the same old
names:

- **Read:** the new name's value whenever it holds one; the old item is then
  removed (`legacy_removed`). Once a release writes only the new name, an old
  value that differs is stale, so it never overwrites the new one, also when
  its removal failed. A value only the old name holds moves as above (copied
  and read back), and then the old item is removed. Nothing is removed unless
  the new name holds the value. Each account's old item is tried once per
  process: a removal that fails (`legacy_remove_failed`) is reported once, and
  the read still returns the new value.
- **Write:** the new name only.
- **Remove:** both names, as above.

Only items a caller reads are removed: an old-name item nobody reads stays. A
rollback to a release of the transition still finds every value, because it
reads the new name first; a rollback to a release from before the transition
would not.

## Not ported yet

Not needed by the callers of this package so far:

- `profile_service.add`, `replace_credential`, `remove` and
  `credential_present`, and `oauth_profile_sessions.credential_status`,
  `remove_local` and `retire_local`;
- the host store (`host.json`, `HostStore`);
- the MCP client configuration writers (`ManagedInstallation.to_entry` and
  `owns_entry`).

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

- **An abandoned read:** when a credential-store read passes its 30 seconds,
  Go cancels it (a running `security` command is stopped); Python leaves the
  read running on its own thread and drops its result.
- **An installation record's `args`:** a string, an absent value and a list
  of strings, integers (of any size), booleans and nulls read the same in both.
  Go refuses the rest as `invalid_installation_record`:
  - a JSON object, which Python reads as its keys in document order;
  - a list element that is a float, a list or an object, which Python turns
    into its own `str` (`1.0` gives `'1.0'`, `[1, 2]` gives `'[1, 2]'`,
    `{"a": 1}` gives `"{'a': 1}"`).
- **Cancelling a removal that has started:** `Disconnect` and `RetireRevoked`
  finish the removal of the credential and the record once it has begun, even
  when the context is cancelled, so neither is left half removed. They then
  return the removed profile. Python raises the cancellation after finishing.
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
  `access_denied` and the other refusals, a server that restarts, the
  deadline), the loopback callback
  driven over a socket (state mismatch, provider errors, issuer checks, paths,
  strict query parsing), and whole sign-ins and reconnects against a fake
  authorization server, with the `profiles.json` bytes and the
  credential-store records they leave.

- the profile operations (`profile_operations.json`, written by
  `conformance/profile_fixtures.py`): `probe_profile`, `disconnect` (with and
  without force, without a refresh token, refused, with a moved or
  unrecorded revocation endpoint), `revoke_and_retire` with the record
  replaced by a new sign-in or changed by a refresh between its read and the
  credential lock, `retire_revoked`,
  `credential_present_bounded` and `remove_matching`, each from the state a
  sign-in and a static profile left, with the requests sent and the
  `profiles.json`, `client-installations.json` and credential records after,
  and a `profiles.json` with trailing data, which both refuse; and the
  installation store's reads, writes and refusals. The `args` elements Go
  refuses (see "Other differences") are recorded with Python's reading and
  marked `go_refuses`; the Go test requires `invalid_installation_record` there.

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
