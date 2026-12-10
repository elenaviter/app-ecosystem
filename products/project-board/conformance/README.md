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
- A declaration records the tree's HEAD as its base; ending a job keeps its reason
  and time; a consumer's pin is recorded and forgotten by `--unpin`.
- The sweep never removes a tree that no clone lists, with or without `--apply`,
  and says why it keeps it.
- With a real clone, its worktree and a local bare origin, the sweep removes a
  worktree only once its job has a recorded end and it is clean and pushed; an
  untracked file keeps it; the clone itself stays.
- With a host backup root, a worker lists the project's (empty) backup folder,
  and still cannot take a backup.

## Fixture compatibility and coverage gaps

The worker and workspace cases seed the current client's local storage directly,
and the workspace cases add the worker's `working_directory` to the setup
configuration. It
writes `problem-board.shared-field.v1` and `problem-board.local-mail.v1`
records under `.problem-board/`. The runner is independent of the client's
implementation language, but this fixture depends on that storage layout.
A client with different local storage needs the fake board to seed mail
through its public delivery interface.

The fake board observes setup discovery only. Remote relay dispatch and
delivery, a send leaving the outbox, the board's settlement receipt, and
remote attachment transfer still need cases. The suite has been run
against the existing client. A second client implementation has yet to
be tested.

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
