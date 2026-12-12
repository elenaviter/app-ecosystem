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

- The worker's state commands, over the relay: `worker info` writes and clears
  the agent's line, the next heartbeat carries it as `worker_info`, and `show`
  says `on_board` only once the board echoes it; `worker idle` queues one
  `worker.idle` project event the relay carries, keyed by the worker and since
  when; `worker busy-until` sends `worker.estimate` (a time without `--note` is
  refused before anything is sent, `--clear` sends an empty time); `coordinate`
  passes an operation through the Card and returns the board's object or its
  refusal code; `worker report` sends `assignment.report` through the outbox,
  and the same report again replays its row and sends nothing.

The mail fixture turns transcription off (`host configure --transcribe off`):
on a machine whose client ships the speech programs, a relay with transcription
on prepares its model when a channel connects, and a foreground cycle would wait
for that download.

The worker mail case runs no relay. A send leaving the outbox, the board's
settlement receipt and a sent file's upload are covered on the relay fixture
below. A file the board delivers is covered there too: the relay fetches it
from its signed link before the mail lands, the leased mail names it without
the link, attachment-read returns its verified bytes, and a file that fails the
checksum the board recorded is never delivered.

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

## Transcription in the relay

`relay_transcription_test.go` checks the relay's side of transcription jobs.
Its cases run the relay as the service does, cycle after cycle, and stop it
with SIGTERM: a drain runs beside the channel's turn, so `relay --once` ends
before it. The speech programs are a deterministic stand-in for the
kdcube-speech wheel. It has the wheel's layout (`kdcube_speech/bin/speech`,
`whisper-server` and `ffmpeg`) and its `paths()`, and is put on `PYTHONPATH`
ahead of an installed wheel. Its `speech` records each command line and each
job read from stdin, and needs no model, audio or network. A client that
finds the programs another way needs only `newSpeechStub` changed.

- **Switched off:** after `host configure --transcribe off`, the worker's
  capabilities carry `transcriber-off`, never `transcriber` or
  `transcriber-preparing`. No job is claimed and speech never runs. A
  `transcription_job_available` notice is refused (`control.refuse`, with
  `result.transcriber.declined` set to `switched_off`) and never reaches the
  inbox.
- **One job, one result:** with the model present, the relay publishes
  `transcriber`, and a connection drains the attended project. The first
  `transcriber.job.claim` answers a `pb.transcriber.dispatch.v1`. Speech reads
  it as a `speech.job.v1` whose `audio.url` is the recording, and runs with
  `--download=false`, reading stdin. One `transcriber.job.result` goes back on
  the Card's worker stream, carrying the dispatch and lease ids and speech's
  outcome as it was. The next claim answers no dispatch and the drain ends.
- **A notice:** while the machine is ready, the relay acknowledges the notice
  itself (`control.acknowledge` with the notice's lease), with no inbox file,
  and drains its project.
- **Handed back:** a speech that ends without an outcome, and a lease too
  short to run in (under 10 s once 30 s is kept for the result), each return
  a failed outcome whose error starts `machine_not_run: `. The short lease
  runs no speech.
- **Preparing:** without the model, `transcriber-preparing` is published
  before `transcriber`, and speech downloads the model once.

In every case, the recording URL reaches nothing but speech's stdin: no
publish, no relay output and no file under the client's home holds it.

The stand-in agent the relay cases start is found by its name in the
process table, so two runs of the suite on one machine at once see each
other's agents. Run one at a time.

Not yet covered:

- transcription on macOS, and the real speech programs (the
  speech module has its own tests);
- the token refresh before the bearer expires;
- the transport's reconnect after a drop;
- the board's pushed events and controls;
- macOS, whose native store is the Keychain.
