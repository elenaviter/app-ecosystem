---
id: project-board-storage-and-retention
title: Project Board Storage And Retention
summary: Where Project Board state lives, remote and on each machine, how mailbox reconciliation receipts are published, the rules that keep each relay's local state bounded, how the owner-worker conversation and the project timeline are kept, and how a worker, its mail and its projects continue across long-running work.
tags: [project-board, storage, timeline, retention, conversation]
keywords: [artifact uri, mailbox link, conversation turns, postgres, local field, git journal, relay local state, retention, pending folder, hour partition, cold tier, event archive, mail archive, hot_days]
see_also:
  - ./README.md
  - ./domain-model-and-activity.md
  - ./topology-and-flows.md
  - repo:app-ecosystem/products/project-board/packages/project-board/src/project_board/procedures/operator.md
---

# Project Board Storage And Retention

Project Board separates operational coordination, owner-worker conversation,
active local work, and versioned project work. A months-long project can grow
without requiring one agent process or one browser session to remain alive.
This page keeps what an operator of a worker host needs: what is stored where,
what the relay publishes, and what survives a process ending. The application
that serves the board owns its table layout and its plan storage contract in
its own documentation.

[Domain model and activity evidence](domain-model-and-activity.md) maps the
project, participant, item and delivery relationships, separates mutable
presence snapshots from historical facts, and states which governed queries
can investigate one agent's activity.

## Storage Map

```text
REMOTE: KDCube

  Project Board Postgres
    projects + attendance + assignments + ownership versions
    controls + leases + delivery/handling/discard state
    authoritative work-item and note rows + atomic generation
    plan mutation receipts + complete ranked-search snapshots
    operator inbox rows + read/reply state
    short service events + portable refs
               |
               | read-time union by project and time
               v
    paged project timeline
      artifact_ref on every row
      mailbox_ref on owner <-> worker turns

  platform conversation storage + index
    one owner-visible conversation per native worker session
    one turn per owner or worker message
    hosted_uri + attachment records + searchable text

  runtime-selected bundle storage
    immutable content-addressed work-item and note bodies
    object refs + SHA-256 hashes + byte counts bound by Postgres rows

  Redis shared-write dashboard
    one expiring status per project worker
    current coordination state only; no durable history

LOCAL: each participating machine

  target/tenant-project/app/host field
    direct worker mailbox
    project/worker inboxes, outboxes, leases, bounded context, receipts
    ignored pre-receipt mail + post-receipt discard notices
    private repository aliases and approved path resolution

  Git checkouts
    source branches + commits + selected artifacts
    canonical project journal Markdown
    revisioned agent-readable plan export
```

## Optional role assignments

PostgreSQL owns role declarations and their revision fences, plus current
several-holder assignments. Lab membership retains the logical host id chosen
at assignment time; a scoped unique index prevents two assignments on one
host, and a constraint refuses Lab rows without a valid logical host. These
are operator-chosen logical ids, never hostnames, paths or machine fingerprints.

Departure, retirement, loss of presence or a worker host change does not erase
that binding. Role views retain the unavailable assignment for explicit
removal. Removal deletes the current member row; undeclaration deletes all
current members in the same revision/event transaction. The attributable role
service events preserve assignment history, and redeclaration revives no old
assignment. See [Optional project roles](concepts.md#optional-project-roles).

## Mailbox Reconciliation Receipts

A host-local mailbox reconciliation run that archives mail, sends a failure
notice or hits a reporting failure writes a complete local receipt. A run that
changes nothing writes no receipt: it updates one small per-worker marker with
its time and counts (rule LS1 below). The receipt records the run interval,
reporter identity, directory and archive counts, every mailbox disposition,
each archive result, each failure-notice delivery and recipient, and every
reporting failure with its code and reason. It records operational metadata and
references. Message bodies remain in the private local field.

**Once per owner view.** The board answers each heartbeat with the recipients
the worker's owner may see: the project team plus that owner's retired
workers. Channels of different owners on one host therefore receive different
lists, by design. Each list is stored per owner view, under
`projects/<id>/mail-recipients/<view>.json`, never in one shared file (the
project-wide `mail-recipients.json` of earlier clients is removed at the first
view write), and a
run for one owner decides only the mailboxes whose reader belongs to that
owner. A mailbox whose reader's owner is not recorded on the host is decided
against all views merged, the freshest row per worker winning, so it stays
while any view lists its reader as live. A durable marker per view
(`projects/<id>/mail-reconciliation/<view>.json`, written under that view's
file lock) makes the run happen once per change of the view, or of the local
worker records, and otherwise once per `relay.mailbox_reconcile_interval_seconds`
(default 300). A channel that finds the view current, or its lock held,
skips the run and recovers only its own unpublished receipts. Rerunning is
safe: each archived record carries its own sender-notice state, so a rerun
never notifies a sender twice.

The relay divides that receipt into independently retryable publications no
larger than 48 KiB. PostgreSQL stores a receipt header, publication-batch
ledger, and normalized evidence rows. One transaction accepts each batch,
checks idempotency, prunes expired rows, and exposes the receipt as completed
only after the declared batch and evidence counts reconstruct the receipt's
content hash. Interrupted and out-of-order publication therefore cannot expose
a partial run as complete.

`mail.reconciliation.list` pages completed headers newest first.
`mail.reconciliation.read` pages one receipt's evidence. Both operations read
PostgreSQL only; they never inspect host mailbox files. A human caller needs a
project-reader role. A worker caller must be active and currently linked to the
project. Both responses state the retention policy and return an opaque cursor
bound to the caller, project, query, and last row.

Completed remote receipts have a rolling 14-day window measured from
`published_at`. Incomplete remote publications have a seven-day recovery
window. A new publication prunes both windows in the same transaction.

A run keeps a receipt only when it carries information: it archived mail,
delivered a failure notice, or hit a report failure. A run whose only
information is the same set of report failures (the same originals, the same
codes) that the last stored receipt holds keeps no new receipt until that
receipt is a day old. A retirement notice that stays pending, for example, is
recorded once a day, not on every run. The marker still counts every run.
Only the original and the code make a failure the same: new wording or another
notice recipient for them is a repeat. A run with no report failures ends the
repeat, so a failure that clears and comes back is recorded again at once.

Locally, a receipt waits in its worker's `pending/` folder until every
publication batch is terminal, then moves to the hour folder of the run and
names the outcome in its file name: `published` or `refused`. The host removes
hour folders of published receipts after 14 days. A refused receipt is kept:
its evidence never reached the service. A publication needs
`mail.reconciliation.publish` on the worker's Card.

## Relay Local State

Why this section exists: until W287 the relay kept a receipt for every
reconciliation run, empty or not, filed refused publications with sent ones,
and re-read that whole history after every restart. On 2026-09-23 one host held
51,855 empty receipts and 54,827 settled outbox rows, and each relay restart
stalled for about four minutes before its first cycle finished.

Five rules govern every store the relay keeps on a host. Code cites them by id
at the place it enforces them.

| Rule | Statement |
| --- | --- |
| LS1 | A record is written only when it carries information. A run that changed nothing updates a marker in place. |
| LS2 | Every local store has a retention bound and a size bound, enforced by the relay. |
| LS3 | Startup and per-cycle work is proportional to in-flight work, never to history. |
| LS4 | A fact that gates expensive work (recovery done, retention due) is kept in the field, never in process memory. |
| LS5 | Nothing whose cost grows with history runs on the relay's main loop. |
| LS6 | Retention never holds a lock writers need for longer than one day of one agent's history. |

Retention takes its inventory of hour folders (names and sizes) without any
lock, then holds the store's own lock one day at a time for that day's
removals and index rebuild; the host-wide outbox lock is not taken. This is
safe because retention is the only remover of hour folders, and writers only
add records: a writer puts a record in its creation hour, which can be an old
one, but an hour past the cutoff is expired by its name whatever was added,
and a stale inventory under-counts, so the size bounds remove fewer hours than
a locked pass would, never more. Each hour is listed again under the lock
before it is removed. Two passes at once are safe: a folder already gone is
skipped. Readers of settled history treat a folder or record removed between
their listing and their read as expired.

A row in flight longer than the retention window is settled into its creation
hour, which is already expired, so the next pass removes its history record.
Nothing in flight is lost, and a resend replays under the same idempotency key,
but `pb worker outbox-status` and mail replay then report the row expired, not
settled. A retry bound shorter than the retention window removes the case.

Records in flight live in a `pending/` folder, and recovery reads only that
folder. Finished records live in hour folders,
`<store>/<agent>/<yyyy>/<mm>/<dd>/<hh>/`, and a record's file name starts with
its UTC time range, so retention removes whole folders by name and a listing
sorts by time without opening a file. Housekeeping (retention and the one-time
cleanup of pre-W287 flat directories) runs in a thread beside the relay cycle
on its own schedule, and records in the field when retention last ran.
Writes append one lookup entry without reading retained history. Background
housekeeping rebuilds each day index from retained filenames, deduplicates
stable-key rewrites, and counts the compacted index bytes toward the same
per-agent cap as record bodies.

### Local store audit

The path keys match each operation's lookup dimensions. `-` is the agent key
for a project-level record whose API does not take a worker. Byte and record
caps are per agent. Pending folders contain current work and are bounded by the
number of operations in flight.

| Store | Path and record key | Pending/read path | Terminal bound | Normal read cost |
| --- | --- | --- | --- | --- |
| reconciliation receipts | project, reporter, creation hour, receipt id | reporter `pending/`; marker is overwritten | published: 14 days, 50 MiB, 50,000 records; refused evidence is retained and emits a bound error | recovery reads reporter `pending/` |
| outbox | project, worker, creation hour, outbox id | worker `pending/` and `leased/` | 30 days, 200 MiB, 100,000 records | claim reads only in-flight rows; id lookup opens one indexed day or encoded hour |
| service events | project, actor, creation hour, event id | none | 30 days, 100 MiB, 50,000 records | tails open newest hours only; activity reads the newest file name |
| mail idempotency | project, sender, creation hour, request hash | none | 30 days, 100 MiB, 50,000 records | exact hash lookup inside the retained day indexes |
| event/report idempotency | project, worker (or `-`), creation hour, request hash | none | 30 days, 50 MiB, 50,000 records | exact hash lookup; assignment compatibility checks two exact hashes |
| handled mail | unscoped, worker, message id | none | 30 days, 100 MiB, 50,000 records | exact message-id lookup |
| mailbox inbox and leases | project, recipient, message id | `inbox/` and `leased/` | in-flight work only | receive and lease recovery read these folders only |
| processed, ignored and control-pointer mail | project, recipient, creation hour, message or control hash | none | 30 days, 100 MiB, 50,000 records | exact message/control lookup; reconciliation never lists it |
| undeliverable mail | project, original recipient, message id | recipient `pending/` until its sender notice is terminal | 30 days, 100 MiB, 50,000 records | reconciliation reads pending notices only |
| mail quarantine | project, recipient, message id | `quarantine/` | 1,000 records; overflow remains retryable and emits a bound error | listed only by the quarantine command |
| source-scope leases | project, worker, lease id | worker `pending/` while active | 30 days, 50 MiB, 50,000 records | conflict checks active pending rows only |
| journal receipts (the current hash and `commit`, plus at most 100 `local_operations` labelled `scope: local`; the durable content history is the entry's Git history, W1031) | project, `-`, entry id | none | 90 days, 100 MiB, 50,000 records | exact entry lookup or newest-hour listing |
| journal-index operations | `-`, operation id; step pointers use step, field and value hash | `-/pending/` until complete | 30 days, 50 MiB, 25,000 operations | operation and status-by-outbox are exact lookups |
| assignments | project, worker, assignment id | worker `pending/` | active projection only | observers and sync read pending assignments only |
| agent sessions | project, worker, session id | mutable current-state rows | detached rows: 90 days; 1,000 rows per worker | bounded current-state listing |
| worker, project and reconciliation markers | stable identity | one mutable row per identity | overwritten in place | one exact read |

Every partition walk goes through the shared read recorder. It logs one line
per agent and updates the summary carried by the relay heartbeat:

```text
relay store read worker=<agent> store=<store> op=<operation> range=<pending/|first-hour..last-hour> partitions=<count> records=<count> ms=<elapsed> [project=<project>] [key=<id>] [removed=<count>]
```

The trailing fields name the store's other dimensions when they apply:

- `project=`: the project whose tree was read (a store under `projects/<id>/`).
- `key=`: the id a lookup asked for (a record, an assignment, a lease).
- `removed=`: records a retention pass removed, for the age and size bounds together; always present on `op=retention`.

The heartbeat's `store_reads` summary carries the same fields. It rides on the
next project heartbeat when the last read of a store changed; a read that
differs only in `ms` or `at` is not sent again. To a Board that reads it, the relay
sends only the changed stores, as `store_reads_changed`, which the Board merges
into the stored map ([request compaction](heartbeat-reply.md#request-compaction-w827-s2b)).

Reads the relay makes on every cycle or wake log at debug level: exact keyed lookups and in-flight folder listings (`lookup`, `pending`, `pending-list`, `leased-list`, `lease-recovery`). At info they flooded the rotating relay log, lookups on 2026-09-24 and the outbox in-flight listings at the W287 switch (about 1,100 lines a minute). Their latest summary still appears in the heartbeat. Listings of history, startup recovery and retention log at info level.

Two tests in `tests/test_relay_local_state.py` guard startup and the cycle
against a large history: one over 50,000 flat pre-partition records, one over
50,000 records already in hour folders. Each asserts no history folder is
listed and the time stays bounded.

A refused `mail.reconciliation.publish` row keeps its receipt under `refused`.
When the refusal is a Card whose operation list predates the operation
(`work_worker_operation_not_granted`), the settled row's `remote_result` also
names `permission_group`, `why` and the `fix`: a project admin presses
Fit to role on the agent's row in Team > Agents (for a worker or the
coordinator alike), which keeps the same Card, client and session
(W420). The relay row counts these
as `reconciliation_publications_refused`.

A refused receipt is published again once the Card holds the grant
(`client/reconciliation_replay.py`). The relay cannot read the Card, so
housekeeping asks the service:

- **Probe.** At most once an hour per project and agent, the oldest refused receipt is queued again. A refused probe is quiet: a `relay store replay … op=probe outcome=refused` log line, and no board notice.
- **Batch.** A published probe proves the grant. Up to 100 refused receipts are then queued again on each pass, until none is left.

Replayed batches get new outbox ids (`<content id>_r<n>`), because the content id already names the refused row. Batches the service accepted keep their ids. The per-agent marker `replay.json` keeps the probe's state across restarts, and is removed once nothing refused is left.

Housekeeping migrates legacy history in batches of at most 1,000 records per
store and agent. A target `<store>/<agent>/.migration.json` records cumulative
counts and completion. Moving a file is the durable cursor, so a restart
continues with the files that remain. A normal exact lookup checks one exact
legacy filename after a partition miss until migration completes; it never
lists a legacy history directory. Unreadable input moves to
`.legacy-unreadable/` and remains available for inspection.

The outbox lives per project and agent, under
`projects/<project>/outbox/<agent>/`: rows in flight in `pending/` and
`leased/`, their attachment files in `attachments/<outbox_id>/`, and each
settled row in the hour it was created, named
`<created>_<outbox_id>__<state>-<kind>.json`, so the outcome (`sent`,
`ignored`, `refused`) reads from the name. A row that belongs to no project
lives under `unscoped/outbox/<agent>/`. A claim reads only rows in flight, and a
lookup by id never lists the settled history. Settled rows and attachment
folders are removed 30 days after the row was created, per agent. Rows from
before this layout are moved into it once by housekeeping, and are found by id
in the old flat folders until then.

Mail attachments between workers use the same Board-backed storage as
operator uploads. The sender snapshots each file into its own outbox,
including a byte size and SHA-256; equal display names have separate snapshot
directories. The relay uploads the bytes, and the Board stores them on a turn
in the recipient's conversation before committing the control with a signed
download manifest. The receiving relay verifies and materializes its own copy;
no sender-local path travels in the Board envelope. A content-bound retry
reuses the committed control and links instead of creating another message.
Staged mail inputs remain subject to staging expiry so an outcome-unknown
retry can use the same upload or an identical newly staged file.

The signed upload slot carries the filename. The client sends the original
bytes as `application/octet-stream` when the file's media type would invoke
KDCube's JSON or multipart operation parser. The signed upload handler still
checks and stages the file.

`worker forward` requires the original message's exact unexpired session
lease and verifies its local file manifest before creating a new outbox
snapshot. It records the original message, sender and kind as provenance,
not as authority. Settling the original does not erase either retained copy.
Both mailbox lanes allow ten files of at most 25 MiB each and enforce the
shared `no-executable-binary` content rule; source and scripts remain allowed.

The journal-index lock files follow their operation. Housekeeping removes a
lock after the operation's retained record expires. A migration never deletes
an unreadable record.

### Disk and workspace size

Finished worktrees filled a host disk before anyone saw it (2026-09-30). The
relay's heartbeat carries `disk_usage`: the host's free and total bytes for
the file system that holds the agent's workspace (one `statvfs` per beat) and
the workspace's own size. The size walks the tree, which takes tens of seconds
on a large workspace (time follows the file count more than the bytes). So a
background task re-measures it at most every 15 minutes, in a child process,
with at most two walks at once per relay, and the heartbeat never waits for
it. Two slots, not one, let the other channels' walks pass a long one at
relay startup: each beat carries the last
measured size, or none until the first walk lands (the card then shows
"measuring"). The board keeps the latest report per
agent, shows it on the agent card ("disk … free (…%) · workspace …") and in
the project team context, and drops a malformed report with a
`worker.disk_usage_dropped` event instead of failing the heartbeat.

When a host crosses below the alert threshold (default 10% free; the board's
bundle property `disk_alert_free_percent` changes it), the board alerts the
owners of the agents on that host, naming the machine, its largest agent
workspaces and `pb worker workspace --sweep` (W991). The board has no machine
owner: the people of a host are the owners of its agents that are not retired
(a suspended agent's owner counts; an agent whose relay reports no host id
alerts only its own owner). Each owner gets a `decision` message from the board
in their own inbox, outside any project, so Telegram reaches only that person.
People an agent is shared with are not owners and get nothing. The heartbeat
needs no project for this: an idle host alerts too.

A project's operator and acting coordinator get the alert only when every owner
of the agents on that host turned on "Share my machines' low-disk alerts with
this project" on their own row in Team > People for that project. It is off by
default, only the person changes it, and on a machine where several people's
agents run, one person who has not turned it on keeps it private. Operator,
2026-10-25: "a. disk alerts for a person's own machine to go only to its owner,
unless the owner opts in;", recipients "R1", opt-in O1 + L1 "agree".

One alert per host crossing and recipient, however many agents run there: the
state is kept per host, and a report above the threshold from any of its agents
re-arms it. A host is critical when its free share is below half the alert
threshold (5% at the default), and the alert's subject says so.

Each sweep (`pb worker workspace --sweep`, and the automatic sweeps at
session start, idle and a review decision) also writes
`.problem-board/sweep-summary.json` in the agent's own workspace. It holds
counts only: worktrees, unregistered, orphan, ended but kept, would remove,
and scratch runs kept, with the sweep's own `observed_at`. Never a path, a
name or a file list (W547). The heartbeat carries it as `disk_usage.sweep`,
which is one small file read and never a walk. The board accepts only those
bounded counts and drops a malformed `sweep` by itself, with a
`worker.disk_usage_dropped` event, keeping the disk bytes.

Where it is seen:

- **The operator:** on the agent card.
- **The agent's owners:** the low-disk alert above.
- **The coordinator:** the low-disk alert, only when the host's owners shared it
  with the project. Since W877 the heartbeat team view carries no other agent's
  disk, so a teammate's `disk` line in `pb worker context` is no longer filled.

An agent that has not swept yet shows "sweep not reported": unknown, never
zero. The coordinator's team status asks an agent with unregistered or orphan
folders, or on a host whose shared low-disk alert it received, to sweep. It never sweeps or
deletes for that agent (the coordinator procedure, "Reconcile the work, not
the inbox").

## Owner And Worker Conversation

Every enrolled worker has one conversation with its owner. The worker may be
idle or attend one current project. A direct message carries an empty project
ref. A project-context message carries that current attendance and appears in
the same conversation with that context attached. Linking to another project
is refused until the owner unlinks the worker from its current project.

The platform conversation store records the text and attachment association
for each turn. Its search index records the turn's `hosted_uri`, worker,
message ref, kind, and optional project tag. The bundle property
`conversation_retention_days` controls indexed retention; the default is
3,650 days and accepted values are clamped to 30 through 36,500 days.

The platform keeps the most recent window of that index hot and moves older
rows, embeddings included, to a verified cold tier in bundle storage; a
date-filtered read reaches them by time (KDCube conversation retention). The
window is the assembly property `routines.conversation_store.hot_days`
(default 90 days), and the platform's `conversation-archive` job moves rows
once a day at 02:20 UTC; `routines.conversation_store.archive_enabled: false`
turns it off. Archived rows are written per UTC day under
`conversation-cold/<yyyy>/<mm>/<dd>/` with a manifest holding each part's
SHA-256, and are deleted from Postgres only after the part is read back and
checked. KDCube's conversation list and an opened conversation still include
archived messages within their own rolling window.

Unlinking and relinking keep the conversation. The agent's owner may choose,
on unlink, to delete their own messages with the agent in that project, or, on
retirement, their whole conversation with it (`delete_conversations: true`).
Other people's exchanges with the agent stay. The choice
is offered only to the owner and checked before anything changes; the platform
deletes the hot rows, the archived records and the stored bodies, and records
the deletion with its actor, time, scope and counts. A failed deletion never
undoes the unlink or retirement and is reported in the result; asking again
with the same choice runs only the deletion, also for an agent that already
left the project.

The Project Board inbox row owns unread/read/replied state and preserves a
bounded envelope for rendering and recovery. Controls own delivery and model
handling state. These operational records let a mailbox render its latest
window even while conversation indexing is temporarily unavailable.

Discard does not delete the original control or conversation turn. It adds a
discard request and receiving-host outcome to the control. A message suppressed
before receipt remains visible to its sender as `discarded`; a message already
received retains its delivery and handling result as well as
`discard_state=already_received`. The receiving host stores one direct notice
for the model when sender intent changed after receipt.

## Project Network

Project attendance gives a worker the project's source and journal context and
makes it addressable by the project's other workers. Worker-to-worker mail is
a project artifact. It appears in the project timeline and in the addressed
worker's LOCAL project inbox. The owner's personal mailbox receives only turns
where the owner is sender or recipient.

```text
owner <---------------- direct conversation ----------------> worker

project A members
  coordinator <------ project mail + assignments ----------> worker 1
       |                                                     |
       +--------------- project mail ----------------------> worker 2
```

Workers publish imminent shared-environment changes to the Redis-backed
shared-write dashboard, one expiring status per project worker. It is
deliberately separate from durable project mail, events, and timeline history.

## Timeline Projection

The project timeline reads the existing artifact records in time order:

```text
problem_board_controls -----+
problem_board_inbox ---------+--> filter + order + page --> timeline rows
problem_board_service_events-+
```

It supports text, date range, status, and worker filters. Project/time indexes
bound normal paging, and each API page is capped at 100 rows; the widget uses
30. The timeline creates no second project-history table.

A search ranks the complete match set once and keeps that ranking as a
snapshot, so later pages follow the same order and `matched_count` is exact:

- **A snapshot holds ranks, not copies.** Each matched entry is one rank row in
  `problem_board_timeline_search_snapshot_items`: rank, `artifact_ref` and the
  search scores. A page rebuilds its entries (at most 100) from the live rows
  by ref, under the same project scope and inbox visibility as the ranking. An
  archived event has no live row, so its rank row keeps the entry itself.
- **A page whose row is gone** (deleted, or no longer visible to the caller)
  reads as incomplete, and its cursor answers `collection_cursor_stale` (409).
  A new search starts again.
- **Snapshots expire** 15 minutes after the search. The board's
  `timeline-snapshot-sweep` job deletes expired ones every 10 minutes, one
  instance per tenant and project, and each search deletes them too.
  `enabled.cron.timeline-snapshot-sweep: false` turns the job off.
- **One person keeps at most three** live snapshots per project: a new search
  deletes their older ones, and a cursor into a deleted snapshot answers 409.
- **An open search is not re-ranked by board activity.** The Timeline keeps its
  snapshot and page while the board polls; activity after the search was
  ranked shows "New activity since this search" with a Refresh, which re-runs
  the same search from page 1. Search, Reset or a project change re-rank.

The snapshot tables are a cache. Emptying them loses no data; open cursors
answer 409 until the next search.

Each row has an `artifact_ref`, which is the stable URI of the underlying
control, inbox message, or event. A row also has `mailbox_ref` when the
artifact belongs to the owner-worker conversation. Selecting that row opens
the worker mailbox, applies the project filter when present, scrolls to the
exact turn, and highlights it. Service events and worker-to-worker controls
retain their artifact URI and stay in the project timeline.

Incoming worker mail is projected from its inbox row. The corresponding
`mail.inbox` service event remains useful for operational accounting and is
excluded from timeline results, so one message appears once.

## Service-Event Archive

Service events, inbox mail and controls older than their hot window move from
Postgres to the board's bundle storage. Project owners and admins can set
**Retention days** in the Project dialog. Projects that use the board default
and direct mail use the bundle property `event_archive_hot_days`, **14 days**
by default. An invalid bundle value stops the job and logs an error.
The `event-archive` job runs once a day at 02:40 UTC per tenant and deployment
project. Each project override applies to its own rows, including undelivered
control expiry. Archive records remain available to dated reads.

```text
<board bundle storage>/events/<project-id>/<yyyy>/<mm>/<dd>/
  <batch-id>.jsonl.gz        the day's events, one JSON record per line
  <batch-id>.manifest.json   row count, event ids, time range, SHA-256
```

Each batch is recorded in `problem_board_event_archive_batches` before
anything is deleted. The job reads the part back, checks its SHA-256 and its
exact event set against the manifest, and only then deletes those events and
marks the batch `pruned`. An event is deleted only while its kind, summary,
metadata and content hash still equal the archived copy; one that changed after
the part was written stays and moves later in its new version. A failed check
deletes nothing and records the error on the batch; an interrupted run resumes
from the ledger.

One bad batch never stops the night. Its error stays on the ledger
(`error`, `updated_at`), a warning is logged, and the run goes on; a batch
that fails again in the same run has its rows skipped for the rest of that run,
so newer rows still move. The next night rewrites the same batch, which heals a
missing or corrupt part. A stuck batch whose rows another batch has since
archived is `retired` ("superseded by …") and its files are removed; a stuck
batch with rows that are neither hot nor archived anywhere else stays
`written` and is logged as possible data loss. What a night archived is the
ledger, never a listing of the storage folder: a crash between writing a part
and recording it can leave an unread file.

Rows move whole: nothing of an archived event stays in Postgres but a small
index row (`problem_board_events_archived`: its identity, actor and source
ref, kind, time and a content fingerprint; no summary or metadata). With it a
replay of an archived event stays a replay, as for a live one: the same content
is answered as already recorded, other content is an idempotency conflict. So
an agent's latest runtime-account change, which every heartbeat repeats, moves
like any event. Events archived before this index existed get their index rows
at the start of a run, before that run archives anything (each batch records
`keys_indexed`), up to 50 such batches per run. A larger legacy set is
indexed over a few nights; until its batch is indexed, a re-sent copy of an
event that lives only in that part is not recognised as a replay (on
dev-main, 2026-10-08: 110 legacy batches; that night's two runs indexed 50
each, and the remaining 10 wait for the next run).

One kind of event stays past the window: each agent's latest tooling notice
of each kind in each project, the status its Card there shows (the operator,
2026-10-08: "its \"lates status\" so latest status is always only one"). Every
older notice moves. `worker.retired` moves too: the Archive page reads a
retired agent's projects and former role back through the one cold reader,
by agent and kind, and the retired-agent lists use the index rows.

**Reading the archive: one place.** The operator, 2026-10-08: "it must be the
single place where this is done. where data is requested for date range." Old
events are read back only through `archived_events`: by a date range with the
cold layout's filters (project, agent), or, for the Archive page, one agent's
events of one kind. A Timeline search
whose range starts before the newest archived event reads the archived days in
that range; a search without dates reads Postgres only. No other reader goes
to the archive, and there is no full-text search over it. An event in two
archived parts is returned once, from the newest.

## Mail Archive

The same daily job also moves inbox mail (`problem_board_inbox`, mail an
agent sent a person) and controls (`problem_board_controls`, mail a person or
an agent sent an agent) older than the hot window to bundle storage. The
steps are the same as for events: write the part, read it back and verify
it, and only then delete the rows. Each batch is a row in
`problem_board_mail_archive_batches`. One part holds one project's, one
conversation's (one agent's) and one UTC day's messages, each record a
whole row:

```text
<board bundle storage>/mail/<project-id>/<agent>/<yyyy>/<mm>/<dd>/
  <batch-id>.jsonl.gz        the day's messages, one JSON record per line
  <batch-id>.manifest.json   row count, message ids, time range, SHA-256
```

Read or unread makes no difference: every inbox message older than the window
moves (the operator, 2026-10-07: "what is the difference between the message
someone read or no … it is still blowup the postgres").

Rows move whole. Each agent's latest notice of a kind stays past the window
(its current status). Mail an agent never received does not wait forever: the
operator, 2026-10-08: "(B) expire it, tell the sender, and move it." The same
nightly job marks a control still pending, or leased with a lapsed lease,
older than the window `expired`; it is never delivered afterwards. Its sender
is told, once per run, in ONE summary per project listing every message of
theirs that expired (subject, reference and recipient; the first 20 and how
many more) and why (the operator, 2026-10-08: "(B) the same summary, but
without waking the agent"). An agent gets it as a quiet notice, read at its
next receive without a wake; a person gets one Inbox message. Each summary has
a fixed id, so a rerun sends nothing twice. Once the notice is recorded, the expired control moves like
any other row on a later run. A settled control moves even when an active
assignment or a retirement still names it: both read its index row (its ref,
routing, sender and payload hash; its payload was erased at settlement).

A message and the control that answered it move together. A row is deleted
only while it equals its archived copy in every column; a reply or an edit
that lands after the part was written keeps it in Postgres, and a later night
moves the new version. Assignments and their ownership history are the
board's current state and are not archived by age.

An archived message leaves a small index row in Postgres
(`problem_board_inbox_archived`, `problem_board_controls_archived`). It holds
the message's identity, its dedupe key, the fields that decide who may read
it, and its time; the body and payload are in the archive. With that row:
- a resent message is still answered as a replay, so there is no second row
  and no second Telegram post;
- a reply to an archived control still finds its sender;
- thread counts and the Inbox's dated worker search include archived mail.

Reading archived mail back, only for a request with a date range (the one
place, as for events):
- Archived mail is retrievable by date range, project, worker (agent) and the
  person it is addressed to (`archived_mail`); there is no full-text search
  over the archive. A part that cannot be read or does not verify is named
  under `unavailable` and the rest is returned. A message in two parts is read
  once, in its newest version, and a restore (the maintainer's way back)
  returns only that newest version.
- A dated Timeline search reads the archived days in its range, like events.
- A part that cannot be read, does not verify, or whose manifest no longer
  matches the SHA-256 the ledger recorded is never shown as if the result were
  complete: the Timeline and the Inbox's dated search return the days they
  could not read (`cold_unavailable`) and the board says "Some archived days
  could not be read (...); these results may be incomplete."
- An Inbox conversation pages only its live messages; its message count still
  includes archived mail. A dated search of the conversation pages live and
  archived messages together, newest first.
- Both mark an archived row `storage: cold`; the board shows it as
  **Cold archive**.
- An Inbox conversation's search with dates and no text lists that
  conversation's messages in the range, newest first, live and archived alike.
  It reads the board's own thread (`inbox.thread.page` with `date_from` and
  `date_to`), not the platform's turn catalog, which holds only live turns.
  A search with text still uses the platform's ranked search, which reaches
  archived turns through its own cold arm.

### Original role hand-overs

The current authorized holder uses `project.role.handover.read` to read one
pending original by the role listing's full hand-over reference. The Board
links that row to the durable mail envelope across delivery attempts and
sender retirement. Cold originals use the same verified date-range reader
with the original persisted timestamp and actual archive partition. The
read leaves delivery, queue, and archive state intact.

A missing verified link is reported as unverified. An indexed archive part
that cannot be read or verified is reported as unavailable. A failed lookup
alone does not establish permanent loss. Some originals predate durable
worker mail. Keep a historical hand-over queued when its original is
proven lost, with the gap recorded. Recover historical originals only when
their identity, payload and integrity can be verified through a scoped review.

Attachment descriptors record the original files. Adding the exact
`file_ref` to the read asks the Board to verify custody and issue one download
link after rechecking the current holder and Card. The link has a 24-hour
token lifetime. Losing the role or Card blocks new links. An issued link is
still governed by its existing token validation and expiration.

**The way back.** Code without the mail archive cannot read archived
messages. A rollback past it would hide them, although they stay in their
parts and index rows. So before such a rollback, the board's
`mail-archive-restore` job returns them:

- **Where it runs.** Inside the board, with the board's own database and
  storage, so no credential leaves the runtime.
- **When it runs.** Its schedule (`mail_archive_restore_cron`) is `disable`
  until the runtime maintainer sets one near-term minute, the same way an
  archive tick is run.
- **In `check` mode, the default.** It reads and verifies every part, and
  names any required column a part lacks. It changes nothing.
- **In `apply` mode.** It restores, but only when that check passes, no
  archive run is unfinished, and `mail_archive_restore_apply_date` names
  today's UTC date. The date makes `apply` one-shot: a schedule left behind
  cannot restore again the next day, after the nightly archive moved the
  mail back. In one transaction per batch, it re-inserts the
  rows into the live tables (a row already live stays as it is, and a column
  the part lacks takes its default), then deletes their index rows and the
  batch's ledger row.

The parts stay in storage. Running it twice on the same day changes nothing.

**Running it now.** The operator wants each archive run checked right after a
deploy, not at night. The job runs on demand by setting its schedule
(`event_archive_cron`) to a near-term UTC minute, reloading, reading back the
scheduled job, and restoring `40 2 * * *` afterwards; the steps are in the
board's `docs/event-archive-schedule.md`. Never call the job directly.

The bundle property `enabled.cron.event-archive: false` turns the job off.
Deleting rows makes their space reusable for new rows; it does not shrink the
table file, which only `VACUUM FULL` or an equivalent rewrite returns to the
disk.

## Plan Rows, Mutation Receipts, And Notes

The active plan and note index are authoritative PostgreSQL rows. Browser,
Named Services, MCP, and Data Bus callers enter the same guarded CRUD service;
plan changes are not addressed to a publishing machine. Item and note bodies
are immutable content-addressed objects whose refs, hashes, and byte counts are
owned by those rows.

Every mutation carries a stable idempotency key. The service stores a receipt
with the canonical request hash and original result in the same transaction as
the mutation and plan-generation advance. An exact retry returns that receipt
before applying revision or generation fences. Reusing the key for different
content is a conflict.

Work-item attachment refs and their count live with the stable item's current
body and row. The bytes use the platform attachment store. No download link is
stored or returned by a read: `work.attachment.link` issues one per download
(W485, [delivery](delivery.md)).

`plan.notes.list` pages note rows by stable order and materializes only the
selected page's body objects. A missing object is reported separately from an
unavailable storage backend. No expiring relay view or plan-host attendance is
needed to read current note history.

`pb plan cutover-local` is the only command that consumes a legacy local active
plan. Its read-only preview exposes every URI rewrite and recoverable assignment
outcome, and its commit accepts only that reviewed content hash. It imports the
complete current state with a generation fence and stable retry key, reads
every item and note back through governed PostgreSQL operations, and removes
local plan storage only after exact comparison. The Git export is regenerated
from PostgreSQL with `pb plan sync` after the cutover succeeds.

## Runtime-Window Database Backups

A runtime window's database backup lives in one folder per host and project,
`<backup root>/<project id>`, readable only by the host user. The operator sets
the root with `pb host configure --backup-root <path>`. It must lie outside
every Git working tree, and until it is set nothing is created. A
`manifest.json` in the folder lists each backup the coordinator recorded: the
file, its format, size and SHA-256, a label, who recorded it, and its check.

| Command | What it does |
| --- | --- |
| `pb worker backup --project-ref P --new --dump-format F` | prints the file to write the next backup to (coordinator) |
| `pb worker backup --project-ref P --record FILE --dump-format F --label L` | checks the file and adds it to the manifest (coordinator) |
| `pb worker backup --project-ref P --prune --all-clear E [--apply]` | after a verified ALL CLEAR, keeps the newest verified backup and deletes older entries that name files in the backup folder (coordinator) |
| `pb worker backup --project-ref P` | lists the backups, newest first, and files the manifest does not list (anyone) |

The check depends on the format:

- **`plain-sql-gzip`** (`pg_dump | gzip`): the whole gzip stream is read, so its
  CRC and length are checked. The dump must carry pg_dump's header, its
  completion marker (a truncated dump has none) and at least one table.
- **`pg-custom`** (`pg_dump -Fc`): the `PGDMP` header is checked, and
  `pg_restore --list` must read the table of contents.

Both record `restore_proof: false`. Only restoring into a scratch database
proves a backup restores.

Pruning refuses without the ALL CLEAR evidence, and refuses when the newest
backup failed its check or no longer matches its recorded hash. It deletes
only files the manifest lists, and never a symbolic link.

## Continuation And Growth

Worker identity is runtime provider plus native resumable session ID. The
per-machine relay, remote worker registration, project attendance, and pending
mail survive the model process ending. Resuming the same native session
reattaches to the same worker identity; a new native session enrolls as a new
worker.

Unlinking removes the current attendance and withdraws unsettled controls for
that project; those instructions are not converted into direct mail. It does
not delete the worker registration, credential binding, owner conversation,
project records, assignments, mail history, controls, service events, journal
receipts, or Git journals. Relinking creates a new attendance row for the same
worker. The link and unlink service events provide the historical membership
timeline. Each event commits in the same transaction as its attendance change,
so deleting the live row on unlink does not delete the evidence that it
existed. The new row's creation time describes the new attendance rather than
pretending the earlier row never ended.

Retirement is represented by a retained worker tombstone rather than row
deletion. It records the stable worker and native-session identity, owner,
machine, retirement actor, time, and bounded reason, and where revoking the
session's own Connection Hub Card stands (`card_revocation_state`: `pending`,
`revoked`, `failed` with the reason and attempt count, `no_card`, or empty for
a worker retired before this was recorded). The active pool omits that
worker, its project attendance and access are removed, undelivered controls are
withdrawn, and unfinished assignment ownership is advanced before closure.
Conversation turns, delivery and settlement evidence, project events, and Git
journals keep their original worker attribution. The matching local worker
record and mailbox files remain as history while its relay channel is disabled.
The same native session cannot use a later join instruction to erase the
tombstone or return to the pool; returning capacity starts as a new session.

Retired workers stay readable in **Workpool > Archive** (`workers.archive`): a person sees their own retired agents and a platform admin may ask for everyone's. The board filters by alias or name and retirement date, pages one list with a cursor, or returns the last N per machine or per project the agent attended, so the browser never loads the whole retired population. Asked with `worker_name`, it returns one read-only archived card (retirement, host, runtime, provider account history, Card revocation, the projects attended and the last assignments), which is where historical attribution links resolve. Only projects the viewer is a member of are named, on the card and as project groups; the rest are counted, never named, each agent once however many of those projects it attended. Grouped reads return at most 50 groups, and a searched `%` or `_` is literal text.

A worker retired before its Card was ended by retirement is found by `workers.card_reconciliation`: it proposes the retired agents whose session Card the board has not ended, with a confirmation token for the exact selection, and revokes only when that token comes back for exactly those agents. Only an agent's owner can confirm: Connection Hub revokes a Card only as its owner, so a platform admin's everyone view shows the proposal read-only. When Connection Hub reports no active Card of the owner with that id, the board asks it, as the owner, for the owner's live Cards: a Card absent from that list is ended and recorded `revoked`. Otherwise the state is `not_active`, which is not proof the board revoked it and does not unlock deletion; the owner resolves it by retiring the agent again or through reconciliation, which proposes it again. Permanent deletion (`worker.delete`) is a separate, explicit action, never part of retirement: the owner types the agent's name and "delete permanently", and only a retired agent whose Card is revoked, or that never held one (including one retired before this was recorded), qualifies. The row stays as an attributable tombstone (stable name, alias, ref and identity; provider account and store reads cleared), is left out of the Archive, and a historical link to it shows the tombstone, opening no card. Reconciliation and deletion each record an audit event.

The current mailbox widget selects its latest window and returns it oldest to
newest. Its existing `inbox.thread` path caps the index query but still walks
the stored conversation while hydrating payloads. The prepared
`inbox.thread.page` backend path is bounded end to end: it keyset-pages the
authoritative platform conversation index by `(timestamp, row id)` and reads
only the selected page's exact stored message objects. Its opaque cursor is
bound to the owner, worker conversation, project filter, agent, retention
window, and ordering. The widget migration is a separate post-recording change.

Project history uses server-side pages and indexed filters. The journal browser
reads 25 Git-backed catalog entries at a time. Its ordinary browse path orders
timestamped file names before parsing and returns a cursor for the next page;
author and date filters are applied while that page is selected. An explicit
text search first synchronizes the disposable lexical index with Git, then
pages that current result generation. Complete source and journal history
continues through Git, while another machine can rebuild its journal workspace
from project bindings and accepted repository revisions.

One bounded LOCAL project-context packet carries only its 20 newest journal
receipts. A receive result includes that shared packet once rather than
repeating it for every leased message. The packet selects those files by
modification time before parsing them, and a new receipt is visible on the next
read. Journal writes also emit the service event used for worker-activity
calculation, so activity projection does not reread the receipt history.

Controls, inbox rows and plan rows remain in Postgres for the life of the
deployment. Conversation-index retention and the service-event archive are
described above. Both use the platform's one hot window and the tenant and
project's bundle storage. Archiving message bodies is not built yet. Whether
it uses that same window or a board property of its own, and which key layout
it uses, is still to be decided. A future archival policy can remove old
operational rows only after its mailbox and audit projections preserve the
referenced conversation artifacts.
