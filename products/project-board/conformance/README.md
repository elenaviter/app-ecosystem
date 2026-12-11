# Client conformance suite

Run from this directory with Go 1.22 or later:

```sh
PB_CLIENT=/absolute/path/to/pb go test -count=1 -v ./...
```

The runner invokes the executable without importing client code. Each case
uses a temporary home and a loopback fake board.

## What the suite checks

- Setup discovers the board through MCP and writes the expected configuration.
  It refuses an endpoint that does not identify itself as the board.
- The worker receives a synthetic message and acquires one lease. Lease
  inventory and lease-read expose the same message. After settlement, the
  lease is gone, lease-read returns the settled-lease error, and receive
  does not deliver the message again.
- Send queues a board mail operation. Retrying with the same idempotency
  key returns the original outbox ID.
- Attachment-read resolves the leased file and returns its verified bytes.
  A same-size edit to the file triggers the integrity refusal.

- Source status reports the initial selection. Selecting a temporary Git checkout
  whose ref moved from the approved commit is refused without changing that selection.
- Procedure install and verify agree on the digest in a temporary Codex profile.
  Changing the installed entrypoint produces the verification refusal.
- Workspace declarations: a path that is not a directory is refused by name and
  records nothing; a declaration is listed, filtered by `--item`, and forgotten by
  `--clear` with its assignment, while `--clear` alone is refused.
- A worker without a workspace folder sweeps nothing and cannot use scratch.
- A scratch run needs a purpose, lives at `scratch/<item>/<run>/` in the workspace,
  records each file's hash, size and maker, and closes only with where its findings
  are published.
- Backups: listing without a host backup root, and taking one as anyone but the
  coordinator, are refused by name.
- Git's credential helper answers nothing on stdout, with exit 0, for another host
  or a repository not on the project card, and names the refusal on stderr;
  store and erase are silent no-ops.
- The workspace report is refused by name until the relay has written the
  project's repository list.
- The workspace migration prints its plan and moves nothing without `--apply`.

- Worker context reads project instructions from an approved folder on the named
  host and shows a waiting state when the project names a different host.

- The LOCAL journal commands work on a disposable Git repository with no
  board: workspace init, bind with a new journal home, refresh, search (a
  hit and a miss), read by repository journal reference, and project
  context. A committed edit changes the read content hash and the search
  result. A reference that leaves the repository and a source repository
  without `NAME=` are refused with their error codes.

## Fixture compatibility and coverage gaps

The worker and workspace cases seed the current client's local storage directly,
and the workspace cases add the worker's `working_directory` to the setup
configuration. It
writes `problem-board.shared-field.v1` and `problem-board.local-mail.v1`
records under `.problem-board/`. The runner is independent of the client's
implementation language, but this fixture depends on that storage layout.
A client with different local storage needs the fake board to seed mail
through its public delivery interface.

The worker mail case runs no relay. A send leaving the outbox, the board's
settlement receipt and a sent file's upload are covered on the relay fixture
below. A file the board delivers is not covered yet.

## Running against a client that hands commands on

A client may answer some commands itself and hand the rest to another
client. The cases set a minimal environment for each command, so give
`PB_CLIENT` a small launcher that supplies the hand-off itself. To record
which client answered, have the launcher and the client it hands to each
append a line per command to a log:

```sh
#!/bin/sh
# launcher, given as PB_CLIENT
printf 'invoked\t%.70s\n' "$*" >> /abs/answered.log
HANDOFF_VARIABLE=/abs/handoff exec /abs/new-client "$@"
```

```sh
#!/bin/sh
# handoff: the client the new one hands commands to
printf 'handed-on\t%.70s\n' "$*" >> /abs/answered.log
exec /abs/existing-client "$@"
```

A command logged as invoked with no handed-on line was answered by the new
client. Give the run with its count of each.

## Optional source activation

Provide a disposable App Ecosystem checkout and two full, installable commit
IDs. The client creates its package environments under the test's temporary
home and must be able to resolve package build and runtime dependencies.

```sh
PB_CLIENT=/absolute/path/to/pb \
PB_SOURCE_REPOSITORY=/absolute/path/to/disposable/app-ecosystem \
PB_SOURCE_FIRST_COMMIT=<full-commit-a> \
PB_SOURCE_SECOND_COMMIT=<full-commit-b> \
go test -count=1 -run '^TestSourceActivationAndSwitchBack$' -v
```

The case selects A, then B, then A again and checks status and the reported
restart requirement after each selection. The fixture has no installed relay
service. Published release activation, service-manager calls, relay restart
and other procedure profiles remain outside coverage.

## Relay fixture

`newRelayFixture` prepares a temporary client home and a loopback board.
The fake board answers setup's MCP discovery, and plays Connection Hub too:
an authorization server that registers the client, approves a device login at
once, and issues one Card bearer. It also serves the board's Data Bus as the
relay meets it, Socket.IO 5 over Engine.IO 4 on a WebSocket at `/socket.io/`.
The fake is written with the standard library only.

`newAdmittedRelayFixture` adds one Codex worker channel through the client's
own commands. `worker listen` enrolls the session, and `worker authorize
--device` stores the Card in the client's native store. On Linux that store
is a private Secret Service: a session bus and an unlocked keyring daemon
that live only in the test's home. The cases need `dbus-daemon` and
`gnome-keyring-daemon`, and skip without them.

The board admits a Card in the namespace handshake when its
`delegated_bearer_token` is the bearer it issued and `client_role` is
`service`; otherwise it refuses with a `connect_error` naming a code. Each
operation arrives as `data_bus.publish` with an acknowledgement, and its
outcome goes back as a `chat_service` event: `kdcube.data_bus.result` or
`kdcube.data_bus.error`. A case scripts the answer per operation with
`answer` or `script`. An operation with no scripted answer is refused as
`conformance_unscripted`. The board records every admission, refusal and
publish for the case to check.

`PB_RELAY` names the relay under test and defaults to `PB_CLIENT`. Both run
against the same home, configuration and state. A case can therefore pair
one client's commands with the other client's relay.

```sh
PB_CLIENT=/absolute/path/to/pb PB_RELAY=/absolute/path/to/other/pb \
go test -count=1 -run '^TestRelay' -v
```

The relay cases check three things:

- **No channels:** one foreground cycle with no channels.
- **Admission and transport:** the Card stored by device login is admitted on
  the Data Bus. The relay publishes the worker, then pulls its controls, each
  as its own correlated operation, and reports the channel active.
- **Refusal:** a Card the board refuses is refreshed once and presented again.
  Nothing is published, and the relay names the refusal. A revoked Card ends
  the channel; another refusal leaves it pending.
- **A sent mail leaves the outbox:** `worker send` queues the mail, and the
  next cycle publishes it as `mail.route` on the Card's worker stream, aimed at
  the project, carrying what was sent and its idempotency key. The board's
  receipt marks the outbox row `sent` and `accepted`.

  A send needs three things the board gives first, each through a relay
  cycle: the worker's attendance of the project (`worker.publish` answers
  `attendances`), the project itself (`worker.heartbeat` answers
  `assignment_project`), and the recipient in the project's directory (the
  same answer's `mail_recipients`). Without the first the client refuses with
  `field_mail_sender_not_attending`; without the directory, with
  `field_worker_not_found`. The relay heartbeats a project only while the
  agent's program runs on the machine, so the case starts a stand-in process
  the relay recognises (`codex ... resume <session>`).
- **A settlement goes back to the board:** the board delivers a request as a
  leased control (`control.pull`, its `payload_hash` the sha256 of the
  payload's canonical JSON), `worker receive` leases it as the board sent it,
  and after `worker settle` the next cycle publishes `control.worker_settle` on
  that control, with the worker's outcome, summary, session and the delivered
  message as its result.
- **A sent file goes up before its mail:** the relay asks the board for an
  upload slot in the mail's project (`attachment.request_upload`), posts the
  file's bytes to the slot's `upload_url`, and the `mail.route` it publishes
  names the slot's staged ref, never the machine's file path. The fake board
  takes such posts under `/conformance-upload/<slot>` and records each, and
  refuses a `mail.route` whose file isn't uploaded yet, so a relay that routes
  first fails the case; the file is posted exactly once.

Not yet covered:

- the token refresh before the bearer expires;
- the transport's reconnect after a drop;
- the board's pushed events and controls;
- macOS, whose native store is the Keychain.
