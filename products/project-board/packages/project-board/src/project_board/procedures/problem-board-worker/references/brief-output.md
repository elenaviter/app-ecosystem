---
id: project-board.skill-reference.brief-output
title: Read Brief Output
summary: How a worker reads a pb receipt, an ERROR and a ref in brief output, and what it does after an outcome-unknown response.
tags: [procedure, problem-board, worker, brief-output, receipt, idempotency]
keywords: [format brief, state applied, state refused, replayed, observed_revision, ERROR, outcome unknown, idempotency_key, same key, fresh key, ref, UNREADABLE, pb render]
see_also:
  - ./delivery-and-recovery.md
  - ./collaboration.md
---

# Read Brief Output

Open this before any retry of a command that returned `ERROR`, when a receipt
is unclear, or when a ref has to be copied.

## The shape

Every `pb` command accepts `--format brief` anywhere on the line, and
`PB_FORMAT=brief` makes it the session default. Brief output starts with `OK`
or `ERROR <code>`. Delivery and mutation output is the complete handling
ledger: bodies and each follow-up command (`lease-read`, `settle`, and for a
question or request the correlated `send`) print with the refs and this
session's runtime flags. Read-heavy `worker context`, `worker journal-search`,
`source status`, `project.plan.search`, `project.plan.index`,
`project.plan.item`, and `assignment.list` print bounded decision summaries
instead: an index page is two lines per item, and an item shows its note and
attachment counts with the first three files, and the commands that read them
(`plan.notes.list`, `pb worker item-attachment-list`, which pages file names and
refs without links, and `pb worker item-attachment-read`). Every displayed
ref, id, key, cursor, commit and path is whole. An `assignment.list` row names
the item's current owner apart from the worker the implementation was assigned
to, and says when the board does not report the owner. `pb render --file <path>`
applies the same brief rendering to saved output.

When one of those summaries omits a field or clips prose that the decision
actually needs, rerun the same narrow command with `--format json` and read the
full envelope directly, but only when it carries no attachments. A full
envelope of an item or message with attachments can hold each file's signed
download link, which works as a credential, and printing it puts that
credential in your context. For such an item or message, read the brief view,
which withholds the link and names the file listing and read commands. When an
item field you need is clipped there, the brief view names the safe full read,
`pb worker item-read --project-ref <project-ref> --item-key <Wn> --field <name>`:
it prints the field whole at the item's revision, with attachment names and refs
and never a link, so you go on without waiting for anyone to quote it (W563,
from W459). A clipped note is read the same way, whole and alone: `pb worker note-read --project-ref <project-ref> --item-key <Wn> --note-ref <ref>`, which the notes brief names. Never print an attachment block from JSON. Do not broaden or page a query to compensate, and do
not write a JSON parser. A result retained from an earlier decision boundary
is not current evidence: rerun the targeted read.

## Bounded output is the session default

Export it once, before the first `pb` command of the session, so no command
has to remember the flag:

```bash
export PB_FORMAT=brief
```

Settle, send and report print their receipt in brief too. Each of them is one
more JSON envelope otherwise, and an envelope printed into the model's context
is read whole, receipt, details and all, where brief output would have
rendered its handling facts in a few lines.

Why this is written down: on 2026-09-23 a Codex agent compacted every few turns.
Its own words: "I also amplified it by letting settlement commands print full
JSON bodies instead of --format brief; that was my tooling mistake. I'm
switching every remaining PB command to bounded brief output." The operator
asked that the rule live here, in the procedure every worker installs, and not
in one worker's habit.

## A governed mutation's receipt

A `pb coordinate` receipt names its outcome in `state`, and that is the field
to read.

- `state: applied`, with `(replayed)` after it when the service replayed an
  earlier attempt under the same `idempotency_key`. The receipt is the original
  one, and nothing was written twice.
- `state: refused`, with `reason` and `summary`, and where the service gave one
  an `error.code`, `error.message` and `error.details`. The refusal is definite:
  nothing applied. The service keeps it under its `idempotency_key`: the same
  request under that key repeats the refusal, and any changed request under it
  is refused `work_operation_idempotency_conflict`. So a retry that changes the
  request, such as a note sent again at the current `expected_revision` after
  `work_item_revision_conflict`, is a new request under a new key. That is safe
  only because the refusal proves nothing applied; after an unknown outcome
  (below) only the same request under the same key is safe (W718).
- `observed_revision` is in every receipt, applied or refused. It says which
  revision the service saw, not that anything conflicted. An empty `error` slot
  is not printed.

Why this is written down: on 2026-09-23 a caller read `error = {}` printed
beside `observed_revision` on fourteen successful `plan.note.append` receipts
as fourteen conflicts and retried each under a fresh `idempotency_key`, writing
fourteen notes (W276). The renderer now prints `state` first and drops the
empty slot, and the rule stands on its own: the outcome is in `state`, not in
another field's presence.

## `ERROR <code>` is not a refusal, and its code decides the retry

An `ERROR` envelope carries no receipt. It carries a code, and the code says
which of three things happened. Read it before any retry.

- The write never reached the service, and the error proves it. A coordinate
  request cancelled before any relay claimed it exits as
  `work_coordinate_relay_unavailable`, after the client has checked that no
  claim happened, and a channel still reconnecting refuses with
  `work_coordinate_channel_reconnecting` before anything is sent. The outcome
  is known, nothing applied. Follow the reason (let the channel reopen, read
  `pb worker inspect`), then send again. That is a new decision, not a replay.
- The request was refused before any write, on its shape or its admission:
  `work_value_required`, a `field_*_invalid` code, an authorization refusal,
  `work_item_revision_conflict`. Nothing applied. Fix what the code names.
  Repeating the same request repeats the refusal. A changed request (for example
  a note at the current `expected_revision` after `work_item_revision_conflict`)
  is a new request under a new `idempotency_key`; under the old key it is refused
  `work_operation_idempotency_conflict`, because the refused request stays bound
  to its key (W718). On the `pb coordinate` path, `work_coordinate_shape_invalid` comes from the
  operation catalog before anything is sent, and names the corrected command;
  an operation pb's copy does not name is sent, and the board decides.
- The outcome is unknown: the request may have applied and its response been
  lost, or it may never have arrived. `work_coordinate_outcome_unknown` names
  this class on the `pb coordinate` path (the relay claimed the request and no
  correlated result arrived by the deadline), `data_bus_outcome_unknown` names
  it on the bus, and a deadline is the usual way into it. The recovery is the same
  request under the same `idempotency_key`. That is safe whatever happened: if
  the write applied, the replay returns the original receipt marked
  `(replayed)` and writes nothing, and if it did not, it applies once. A fresh
  key is a second write, and after an unknown outcome it is the one thing that
  can double the effect. On `pb coordinate`, run the same command unchanged:
  the client keeps each key's exact request, returns the receipt when the late
  response arrived (`recovery.source` names where it came from), and otherwise
  first reads the board's durable receipt (`operation.receipt.get`, W574).
  `applied` returns the stored receipt and `refused` its code, with nothing
  sent; `in_progress` means the board holds the request, and nothing is sent.
  Only `no_record` ("not admitted at the time of this read", never "no
  effect") or a board that cannot confirm the outcome leads to a resend of
  that exact request, and only because you ran the command again. The relay
  never resends on its own. A different request under a key already sent is
  refused locally as `work_coordinate_idempotency_key_reused`, naming the
  original request, before anything is sent.
  `work_coordinate_response_too_large` is in this class too: the operation may
  have applied and only its result did not fit the queue. Every error that
  prints `recovery` and `retry` fields is in this class, and the key stays
  held for that exact request until a receipt settles it, or until every
  attempt sent under it is proved to have had no effect. A refusal of a later
  attempt says nothing about an earlier one, and `recovery.attempts` shows
  each attempt's outcome.

The envelope's shape alone cannot tell these apart, so the reader does not
classify by `ERROR`. It classifies by the code, and a code it does not know is
treated as outcome unknown until the reference or the operation's own text
says otherwise.

An operation whose recovery is more than a repeat says so in its own error. A
deadline on `pb worker report` exits nonzero as
`field_assignment_report_outcome_unknown`, names the outbox ID and prints
`pb worker outbox-status --outbox-id <id>`: read that row first, then retry the
same report unchanged (the skill's Work, Report, And Journal section). Changed
content or an invented source event is a different report, not recovery.

## Refs are copied, never assembled

Do not write a JSON reader for `pb` output: hand-written readers exited
silently on unexpected shapes and truncated copied refs. Brief output cannot be
silent. An error envelope renders as `ERROR`, and text that is not an envelope
renders as `UNREADABLE` followed by the text itself, exit code 2. A ref is
copied as a whole line or obtained from a rendered command, never assembled,
never taken from a wrapped fragment, and never composed from a key and a
title: `project.plan.item` prints the `identity_ref` to copy.
