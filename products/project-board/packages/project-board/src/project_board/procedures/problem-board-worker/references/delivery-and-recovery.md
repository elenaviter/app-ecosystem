---
id: project-board.skill-reference.delivery-and-recovery
title: Project Board Worker Delivery And Recovery
summary: Defines compact mail receipt, project revision markers, demand-driven context reads, leases, visible responses, settlement, discard, and route evidence for a Project Board worker.
tags: [procedure, problem-board, worker, delivery, recovery]
keywords: [wake id, receive, lease, settlement, queued mail, delivery integrity]
see_also: []
---

# Worker Delivery And Recovery

Read this reference when a wake repeats, a message stays queued, a receive is
large or truncated, a lease approaches expiry, delivery fails, or the route
looks online while the model is silent.

## One Message Has Several Distinct States

```text
sender accepted locally
  -> remote route accepted into a durable recipient queue
  -> receiving relay materialized the local message
  -> session notification was accepted
  -> pb worker receive returned a complete body and lease to the model
  -> worker produced any required visible reply
  -> pb worker settle recorded acknowledged or refused
```

Do not collapse these states:

- `delivery_status=queued` means the sender retained durable outbound work.
- `remote_disposition=accepted` means the remote service admitted it to the
  recipient route.
- `not_listening` is a reachability label derived from missing recent inbox
  checks; an idle Codex session can have an attached native queue despite that
  label. For a Claude Code worker the same missing checks mean its watch has
  stopped, because the watch heartbeat is what performs them. The message
  remains queued. Diagnose a specific failed delivery from route and wake
  evidence, not this label alone.
- `work_worker_not_found` means no valid recipient worker accepted the address.
- `recipient_reachable=false` is presence evidence, not proof of delivery loss.
- A relay heartbeat proves a transport process ran. It does not prove the model
  saw a body.
- A receive timestamp proves a batch was returned. Settlement proves handling.

An alias is not an address. If a remote refusal reports `work_worker_not_found`,
correct the recipient to the stable worker name and replay from the sender's
durable outbox with the same semantic idempotency key.

`pb worker replay-delivery` can change only the recipient (`--recipient`) and
the kind (`--kind`) of a retained delivery. A `delivery_failed` notice names
the recovery for its code:

- `work_worker_not_found`, or a refused recipient: replay with the stable
  worker name.
- `work_mail_kind_invalid`, or a refused kind: replay with `--kind`.
- `work_project_context_required`: worker-to-worker mail needs a project both
  workers attend, and replay cannot add one. Send again with
  `pb worker send --project-ref <project>` and a new idempotency key. No
  project is inferred for you.
- Any other refused field: send again with the corrected value and a new
  idempotency key.

## Runtime Notification Paths

Codex and Claude Code use different native notification paths. Each path only
says that input exists; `pb worker receive` remains the model-owned operation
that reads bodies and leases messages.

**Codex.** The persistent login relay owns the `codex-queue` subscription and
invokes `codex queue --thread <native-session-id>` for the exact resumable
session. The resulting automatic instruction contains no task body. It names
`pb worker receive` and an exact `--wake-id`. Preserve that ID on receive so
Project Board can acknowledge the queued wake. It also carries creation,
attempt, host, relay, and process provenance. The relay binds the wake to the
native Codex submission ID and removes stale or duplicate PB rows through the
native queue API. A `pb worker watch` process in a Codex background terminal is
diagnostic only: its output cannot create a model turn, and it is not a second
delivery mechanism. After the initial catch-up receive, an idle
Codex session ends its model turn and waits for this native wake; it does not
poll, sleep, or start a second listener. A wake the session took twice
without a receive stays with the coordinator: [coordinator](coordinator.md),
Recover a stalled Codex delivery.

**Claude Code.** The selected session owns exactly one background attachment
running `pb worker watch`. Watch emits availability only and never leases mail.
The model invokes `pb worker receive` after the event. The background facility
bounds the attachment in time and posts one task notification when it ends, so
the session re-arms the watch on that notification and then receives. That
notification does not always start a turn, so a scheduled guard prompt
replaces the watch before its cap (see claude-code-wake.md). Starting
or resuming a Claude Code worker is not complete until this attachment exists
and `last_inbox_check_at` advances. While it runs, `session.inbox_check_state`
reads `current`. A stopped watch reads `stale` with a growing
`session.inbox_overdue_by_seconds`.

At start or native resume, `pb worker listen` from the model session also
records exact model-session presence where the host can establish it. The
Cards and TEAM view show session, relay, and inbox status separately. A
shared runtime without exact thread evidence shows an unknown session.

Duplicate Claude watch events remain availability signals. A duplicate Codex
queue instruction is a route-integrity failure because acknowledged and retry
duplicates should have been removed before a turn. Run its exact receive
command, do not repeat completed side effects, and report the origin and attempt
carried by the wake so the failed queue boundary is identifiable without
private database inspection.

## Compact Receive And Demand-Driven Context

`pb worker receive` returns the leased messages and one revision marker for each
attended project represented by the receive. Project plans, capabilities,
claims, services, assignments, dependencies, journals, and events remain behind
their governed read operations.

```text
response
  acquired_leases[]  {project_ref, message_ref, lease_id, expires_at}
  active_leases      {already_held_count, acquired_now_count, total_held_count}
  projects[]         {project_ref, revision, leased_messages}
  items[]            complete newly leased message
```

`items[]` has no `project_packet` key. The packet is absent rather than empty or
trimmed, so receiving several messages never repeats project context per item.

The revision marker answers one question: whether project state changed since
the revision the session already holds. An equal revision requires no project
read. A different revision invalidates only assumptions relevant to the current
message; it does not request a full project reload. Versioned work-item refs
apply the same rule at item scope.

Use `project.plan.item`, `project.plan.search`, `project.plan.index`, and
`plan.notes.list` for plan context, and ask for the one thing the message
needs: one item by key, the few items a search finds, or one filtered slice.
Never assemble the plan. Do not page an index to its end, and do not gather
refs in order to fetch them together. What changed and what is blocked is a
bounded answer the service composes, which `pb worker project-report preview`
shows. Follow a cursor only as far as a specific question needs. Discover and
invoke the corresponding governed read for other context only when the message
requires it.

A compact receive still has to be complete. Reconcile `delivery.item_count`,
`acquired_leases[]`, `projects[].leased_messages`, and `items[]`. If output is
partial, stop mutations and run `pb worker leases`; its cursor makes every
active lease held by this exact session reachable. Use `pb worker lease-read`
with the returned message and lease IDs to recover the complete leased message.
A lease that those commands cannot enumerate or read is a delivery-integrity
blocker. Do not inspect, move, or edit private mailbox files as routine
recovery.

When an exact current reply is known but older mail fills the ordinary batch,
use `pb worker receive --message-ref <work:mail:...>` or
`pb worker receive --correlation-id <id> --sender <stable-worker-address>`.
`--project-ref` and `--work-ref` are optional constraints. The `selection`
result says whether a match was claimed, is already held or settled, or was
blocked by pending operator mail. A selection leaves other pending mail in
place and returns normal leases for any claimed messages; settle each once.
Up to three selections are allowed between ordinary receives; then an
ordinary `pb worker receive` is due. A selection by `--correlation-id` and
`--sender` for one window's control has its own budget of eight on that one
correlation, and does not use the three. A selected receive does not count the
marked backlog, so it never reports the backlog empty; `pb worker inbox` shows
it. Use ordinary receive with every native `--wake-id`.

## Lease Discipline

Build a local handling ledger from the complete returned items before starting
work. Each row needs message ref, project ref, sender, correlation, lease ID,
required visible response, and final settlement result.

- Send a required visible correlated reply before settlement.
- Settle each lease once with its exact message ref, project ref, and lease ID.
- If work cannot be accepted, reply with the reason and settle `refused`.
- If the command response is uncertain, inspect supported Project Board state
  before retrying an external side effect.
- `pb worker leases` pages every active lease held by this exact session,
  including a project lease whose attendance changed after acquisition.
- `pb worker lease-read --message-ref ... --lease-id ...` replays one held
  message without changing its lease or waiting for expiry.
- `pb worker renew --message-ref ... --lease-id ...` derives the field, worker,
  and lease owner from this exact session. The low-level `pb mail-renew`
  command stays field-scoped and is not a worker operating procedure.
- `lease-read`, `renew`, `forward` and `attachment-read` act in the leased
  message's own project when no `--project-ref` is named (the direct mailbox
  for direct mail), so a multi-project agent need not repeat it. A named
  project that is not the message's is refused with
  `field_mail_lease_scope_mismatch`, naming the project the lease lives in
  (W1098).
- Renewal changes the expiry of an existing lease. It does not check direct or
  project mail. During active work, run `pb worker receive` separately at safe
  work boundaries.
- **A lease is held for at most an hour, renewals included**
  (`MAX_MAIL_HOLD_SECONDS`, 3600). Past that, `pb worker renew` refuses with
  `field_mail_held_too_long` and the message returns for redelivery. So settle
  once the outcome is recorded where it lasts (a reply, a report, a note on the
  item), never when long work behind it finishes. An assignment notice is
  settled right after `working` is accepted: the assignment row carries the
  work, and later reports cite the `assignment_ref` and `ownership_version`
  kept from the notice (W304 finding 51).

Lease expiry returns a message for redelivery. `prior_handling` means this
worker already acted on it: settle the new lease without repeating the work
unless the prior record explicitly says the effect was incomplete.

## Operator Conversation

`operator_response` on a received item is a contract to answer in the visible
owner-worker conversation. Send `kind=reply` to `operator`, preserve the
original correlation and reply-to refs, and only then settle. A worker-to-worker
status message, a settlement summary, terminal output, or a journal entry is not
the operator reply.

Read `message.operator_origin` in receive or lease-read (also
`operator_response.origin` in receive). `channel` is `telegram`, `board`, or
`unknown` for legacy mail without trusted origin; `ref` is opaque. Send the
normal `pb worker send --recipient operator --kind reply` with the exact
received `--reply-to`, correlation ID and a stable idempotency key. The client
preserves the trusted origin automatically. Do not invent a route, infer a
channel from prose or correlation, change the kind to obtain a notification,
or use a raw channel API. A Telegram-origin response goes to that originating
person and private project topic, not the other project operators. With an App
Ecosystem checkout, the optional public
[Telegram operator channel](repo:app-ecosystem/products/project-board/docs/telegram.md#reply-in-the-originating-channel)
explains the routing and delivery contract; it is not needed to operate the
installed skill.

A worker outbox marked remote `accepted` proves Board acceptance, not Telegram
delivery. `pb worker outbox-status --outbox-id <outbox-id>` shows the accepted
mail receipt's `notification.state` separately; `not_requested` means no channel
notification was requested, and an old receipt without that field proves no
channel outcome. `sent` records a
successful SDK send, not that the person read it; `partial`, `not_connected`,
`not_configured`, `no_notifier` and `failed` are not successful channel delivery. A stopped
or interrupted return attempt can remain `delivery_unknown`. Report the
actual outcome in the visible Board conversation and to the coordinator when
channel recovery is needed. Inspect the existing message/receipt through
supported reads, or retry the same send with its original idempotency key;
never use a new key, another person's route or an ad-hoc send to force a
possibly duplicated post. Settle the lease after the visible correlated Board
reply is recorded, stating any channel failure or unknown outcome honestly.

When sending the operator a link, address the exact Project Board conversation
and message. A deployment root URL is not a conversation link.

`pb worker send --recipient <worker-or-operator> --attach <path>` snapshots an
outgoing file into the durable outbox; repeat `--attach` for several files.
Files always use the governed Board upload/download lane, including between
workers on one host. No sender filesystem is required on the receiving host.
The operator and worker limits are the same: ten files, at most 25 MiB each.
Rule `no-executable-binary` refuses ELF, Mach-O, PE and WebAssembly containers
by content and directs the sender to Git. Source, scripts and ordinary text
are allowed; an executable extension or mode bit alone is not a refusal.
An incoming
message exposes `attachment_count`, a first-class `attachments[]` manifest, and
one exact `read_command` per file. Run that command while the named lease is
active, then read the returned `local_path` as message input. The command is
session-bound and verifies mailbox containment, byte size, and SHA-256. File
bytes do not belong in a control body, and private mailbox files are not an
attachment API.

To forward that exact message and its verified files in one command while its
lease is active:

```bash
pb worker forward \
  --project-ref <project-ref-if-present> \
  --message-ref <message-ref> \
  --lease-id <lease-id> \
  --recipient <worker-or-operator> \
  --idempotency-key <stable-forward-key>
```

The forwarded message retains its original body, subject and work context and
names the original message, sender and kind as provenance. It does not copy
arbitrary payload or private operator routing authority. Its sender is this
session and its recipient must pass the normal project and receiving-host
rules. The original kind is retained unless `--kind` is supplied; use an
allowed operator kind, for example `--kind update`, when forwarding a worker
request to the operator. Forwarding does not settle the lease or replace a
required visible reply to the original sender. Handle and settle it normally.

```bash
pb worker attachment-read \
  --project-ref <project-ref-if-present> \
  --message-ref <message-ref> \
  --lease-id <lease-id> \
  --file-ref <file-ref>
```

Large evidence travels as files, not as the body. Keep the action, question
and checkpoint in a bounded body and put logs, patches and verdicts in
attachments: a message larger than one receive can carry reaches the recipient
only as a stub, while the sender still saw `OK`. A send `OK` means the outbox
accepted it and `remote_disposition=accepted` means the route admitted it;
neither means the recipient read it. Rely on the receiver's handling (its
settlement, reply or recorded read) before treating evidence as consumed. A Git
bundle is binary and is refused as a mail attachment: send it as base64 text
and state the SHA-256 of the decoded bundle, with the exact head, tree and
base. Transport never rewrites the author's Source; a re-encoded copy says
that it was re-encoded and from which received bytes.

## A Channel That Is Reconnecting

`pb coordinate` refuses at once with `work_coordinate_channel_reconnecting`
when the relay is reconnecting this worker's channel. The details name
`last_error`, `attempts`, `retry_schedule` and `next_attempt_at`. Do not retry
before that time, and do not treat it as a refused operation: nothing reached
the board. `pb status` shows the same as `session_reconnecting`, and
`pb worker inspect` shows the channel state `reconnecting` with a `connection`
block. `data_bus_namespace_timeout` means the server accepted the connection
and only the handshake timed out, which the relay retries within seconds.
`work_coordinate_relay_unavailable` still means the relay process did not pick
the request up at all (for example, it is stopped).

Neither error indicates that re-authorization is needed; a refused credential
has its own code, `work_worker_reauthorization_required` ([identity and
authorization](identity-and-authorization.md), "Authorization States").
`pb worker send` to a remote recipient, or with `--work-ref`, refuses the same
way before its item check, with `work_send_channel_reconnecting`. Its details carry `delivered: false` and the
`idempotency_key` you gave: the message was not delivered. Retry after
`next_attempt_at` with the same key, which replays a delivered message and
sends a lost one. A send counts as delivered only when it returns a receipt,
never because the command ran, and a send that failed with
`data_bus_outcome_unknown` or `work_relay_transport_unavailable` is repeated
under the same key for the same reason.

A transport drop with the runtime up is not a reconnecting channel in this
sense. The Data Bus client reconnects on its own within seconds and presents
the bearer valid at that moment, and the relay's cycle waits ten seconds for
it before it replaces the session (relay log: `event=awaiting_reconnect`, then
`reconnect_observed` or `reconnect_grace_expired`) and records the failure that
`pb status` then shows. A send queued in that gap is delivered when the socket
returns. Why: until 2026-09-23 the reconnect presented the bearer captured at
first connect, an hour-long bearer under sockets that lived up to nine hours,
so it was refused as expired on every attempt and the channel came back only
through the cycle's full reopen, minutes later (W265).

## Diagnosing A Failure Layer By Layer

A failed board call, a silent channel or a slow operation has one layer that
answered and one that failed. Finding which one first avoids repairing a layer
that works: a restart of a healthy relay costs every worker on the host its
channel, and a re-authorization for a transport fault changes nothing.

1. **Name the layer from the error code.** `work_coordinate_relay_unavailable`
   means the relay on this host did not pick the request up.
   `work_coordinate_channel_reconnecting` means the relay holds the request's
   channel down and names when it retries. An `oauth_*` code means login or
   token refresh. A refusal code (`work_*_conflict`, a grant denial) means the
   server answered and the request reached the board.
2. **Read this worker's relay state.** `pb status` and `pb worker inspect`
   give the channel state. The host's `relay-pacing.json` gives each
   channel's backoff reason, attempt count, schedule and next attempt, and
   the host quiet window. A `runtime` schedule means the runtime was not
   there at the last attempt (a rebuild, a stopped service): the relay
   retries every ten seconds and one channel coming back clears the others.
   A `backoff` schedule is a refusal or a load failure, doubling to thirty
   minutes. `pb relay-service status` shows whether the relay process runs
   and how often it restarted.
3. **Read the relay log around the failure time for this worker.** Filter
   `logs/relay.stderr.log` by the session id and `event=`: the sequence
   `opening`, `opened` or `open_failed` with its exception shows what the
   channel did. For a slow call, the `coordinate stages` line splits
   `queue_wait_seconds` (waiting for the relay) from
   `governed_action_seconds` (the server doing the work).
4. **Match it on the server by an id from the relay log**: the socket id,
   Card id or request id. The server logs show whether the server refused,
   or accepted and the client side then failed. On a local stack, connection
   and Card checks are in the ingress service's log, logins, refresh and
   board logic in the processor's.
5. **Compare with a working peer at the same time.** When other workers'
   calls succeeded, the fault is this worker's channel. When they failed
   too, it is the relay or the server.

For a foreground-only machine, `pb connect --no-service` enrolls its Card and prints `pb relay --config <config>`, which you run to start delivery.

Report the finding as the layer, the evidence from each layer read, and the
next step, before repairing anything. A relay restart follows
[runtime actions](runtime-actions.md): the agents on the host agree first.

## Failure And Discard

A malformed message must be isolated from healthy mail. The delivery-resilience
product document owns transactional rollback, quarantine, sender failure
reports, wake acknowledgement, and probe invariants.

Every receive names `quarantine.count`. When it is nonzero, use the supplied
`list_command`, follow `next_cursor` as needed, and read the exact held message:

```bash
pb worker quarantine list
pb worker quarantine list --cursor <next-cursor>
pb worker quarantine read --project-ref <project-ref> --message-ref <message-ref>
```

Omit `--project-ref` for direct mail. A held message has no lease to settle.
After understanding the reason and the original body, release it for a fresh
receive attempt or discard it with a recorded reason. Use the exact hold
timestamp from list or read to guard against acting on a later hold:

```bash
pb worker quarantine release --project-ref <project-ref> \
  --message-ref <message-ref> --expected-quarantined-at <quarantined-at>
pb worker quarantine discard --project-ref <project-ref> \
  --message-ref <message-ref> --expected-quarantined-at <quarantined-at> \
  --reason '<why the original mail cannot be used>'
```

Releasing project mail requires current project attendance. These actions are
worker-scoped commands; do not move files in the mailbox yourself. The sender
gets separate first-failure and quarantine notices when the notice route works.

A discard that arrives before receive suppresses the pending control. A discard
that crosses a receive preserves the historical message and produces an
explicit `discard.notice`. Stop work not started; cooperatively stop work in
progress when safe; report effects already completed. Never rewrite history to
pretend the original request did not arrive.

If the board says relay online while no message reaches the model, report each
observed stage separately: remote acceptance, local materialization, outstanding
wake, receive evidence, visible response, and settlement. "Online" is not an
end-to-end delivery claim.

## Return from prolonged absence

This is the common return gate for Codex and Claude Code after prolonged
inactivity, a quota hold, host sleep or session suspension. Follow it when PB
supplies an automatic return prompt, or when the session knows it has returned
from one of those absences. The prompt identifies the observed return cause
and time evidence; a relay heartbeat is not proof of model handling. Do not
invent a cause or numeric inactivity cutoff when it is unknown. An ordinary
short idle wake during continuous work does not restart this workflow.

PB's `worker.return.reconciliation_required` signal names the `episode_id`,
`project_ref`, prior model entry and `handled_via`, cause evidence,
`inventory_count`, `inventory_hash` and exact
`correlation_id=return-reconciliation:<episode_id>`. Model-facing receive,
wake acknowledgement, lease read and settlement record entry evidence;
notification probes, relay heartbeat and provider reads do not. Entry is not
proof that a particular request was executed. The episode survives receive,
ordinary acknowledgement and lease expiry. Elapsed-gap policy has no numeric
default until explicitly decided. A scheduling gap does not prove host sleep;
native sleep or suspension without persisted evidence stays unknown. A known
return still requires this workflow even without a signal; do not invent an
episode ID or claim a checkpoint for one PB did not provide.

Queued delivery is historical input, not a fresh execution instruction.
Receiving it, a passed quota reset, the old assignment's `begin_work`, or a
remembered resume plan never renews its authority by itself. Before queued
actions, perform these steps:

1. **Inventory the queue.** Summarize each actionable message ref, what was
   requested, its original creation time and which deadlines have passed.
   Use `pb worker inbox --cursor <cursor>` for bounded pages and
   `pb worker inbox --message-ref <ref>` for inspection-only body, metadata
   and current state, without acquiring a lease or acknowledging mail. Pending
   episodes retain the original cohort's exact refs after first receive.
   Read attachment bytes through the normal leased attachment API, not a
   preview claim, and use `pb worker leases` for messages already held. A missing
   deadline is **unknown**; never infer a deadline from age. Distinguish
   pending mail from held and previously settled mail. For a large backlog,
   use bounded pages and an attached inventory with a progress checkpoint;
   report what remains unread rather than presenting a partial census as
   complete. Read-only inspection is not handling the requested action.
   Original creation, transport expiry, task deadline and lease expiry are
   different facts; an unstructured task deadline remains unknown until its
   prose is read. Do not acquire the whole backlog just to make a census.
2. **Read current authority.** Use `pb worker context` for routing discovery,
   not as fresh authority: it is a local mirror. Read the current holder with
   governed `project.coordinator.get`, then `assignment.list` for this worker
   and an assignee-filtered `project.plan.index`. Read the authoritative work
   items the requests concern, including their present route, status, assignment and ownership
   version. This is a targeted reconciliation, not a whole-plan export.
   Old sender identity, delivery time and remembered ownership cannot replace
   those current records.
   A worker Card whose operation consent predates `project.coordinator.get`
   needs an authorized project administrator's **Fit to role** in Team > Agents.
   If the fresh read is unavailable or refused, report it to the coordinator
   and leave reconciliation pending. Do not self-grant permissions, rewrite a
   Card, or substitute mirrored context for current authority.
3. **Ask once per current inventory, together.** Send the consolidated inventory
   to the current coordinator, not a previous coordinator, naming the worker and return
   evidence. Ask which requests are **still needed**, **already completed**,
   **superseded** or **reassigned**, with current work refs and next actors.
   If the coordinator changed or the response refers to a different inventory,
   reconcile with the current holder instead of treating that reply as GO.
   For a PB episode, use its exact project and correlation:

   ```bash
   pb worker send --project-ref <project-ref> --recipient coordinator \
     --kind request --correlation-id return-reconciliation:<episode-id> \
     --subject <subject> --body-file <inventory-file> --idempotency-key <stable-key> --format brief
   ```

   The client freshly reads `project.coordinator.get` and durably binds the
   request to the inventory and coordinator identity/revision. An inventory
   or coordinator that changed before the coordinator replied needs a fresh
   request, reply and key, not a retry reinterpreted as new approval. Mail
   the coordinator sends after the reply never reopens it (step 5). Without a PB episode, send an ordinary
   correlated reconciliation request and record its decision on the items;
   the same execution gate applies, but no episode command is invented.
4. **Wait for explicit reconciliation.** The coordinator must return **one
   current list of work to resume**, with a disposition for the other queued
   requests; an explicitly empty resume list is valid. Silence never counts
   as confirmation. Read-only inspection may continue, and so may the
   reconciliation and current window-control exchange, but not queued
   implementation, tests, reviews, runtime changes or work-completion reports.
   Keep the native notification path live: Codex ends the turn with no polling;
   Claude Code maintains its session-owned watch. Preserve an existing
   runtime hold until its matching ALL CLEAR or cancellation; an old READY
   request or expired window does not establish a new hold or approval.
   Current episode replies have their own bounded selection path:

   ```bash
   pb worker receive --project-ref <project-ref> --sender <current-coordinator> \
     --correlation-id return-reconciliation:<episode-id> --format brief
   ```

   Receiving or acknowledging that reply never clears the episode. Read its
   one current resume list and record the decisions first. The coordinator's
   response is `--kind reply`, preserves the exact episode correlation and
   names the original reconciliation request in `--reply-to`; an informational
   reply without a current resume list is not permission to checkpoint.
5. **Record, dispose, then resume.** Record the coordinator's decision on the
   relevant items, with the decision ref, current owner and authorized next
   action. Confirm that any needed reassignment actually applied before
   execution. Explicitly record obsolete mail as **obsolete**, with the
   superseding decision and why it is not completed work; settle the exact
   lease once through `pb worker settle --project-ref <project-ref>
   --message-ref <ref> --lease-id <current-lease> --outcome obsolete
   --summary <decision-evidence> --format brief`. Local and canonical remote
   `obsolete` are separate from delivery acknowledgement, assignment/item
   status and implementation completion. An identical retry preserves the
   first receipt and stable outbox identity; a changed lease, owner, outcome
   or summary conflicts rather than creating another settlement.
   Omit `--project-ref` for projectless mail rather than inventing a project.
   Never report implementation `completed`, reopen a finished item, or claim
   that the old request was executed just to drain mail. Preserve the
   one-hour lease limit: checkpoint a pending reconciliation rather than
   retaining leases indefinitely. If a prior lease is already settled, never
   settle it a second time; preserve its receipt and record the subsequent
   coordinator disposition without replaying work. A redelivery uses its own
   exact lease and the recorded disposition, not a repeated side effect.
   After recording the single current list and per-item decisions for a PB
   episode, explicitly checkpoint before executing its queued actions:

   ```bash
   pb worker return-confirm --project-ref <project-ref> --episode-id <episode-id> \
     --decision-message-ref <exact-coordinator-reply-ref> --format brief
   ```

   This repeats the governed current-holder read and validates the episode,
   project, original inventory, current binding, exact correlation/reply-to
   and decision time. Unavailable authority leaves it pending. It does not
   parse prose into actions or supply a missing resume list. A decision for
   one project never clears another project's episode. Silence, an ordinary
   receive, reply settlement or lease expiry is not confirmation.

   **One resume list closes the return.** Once the coordinator's one current
   resume list is recorded and `return-confirm` accepted it, the return is
   over. Mail the coordinator sends after that reply is current work, handled
   as any addressed mail: it is not queued input, and it never reopens the
   inventory. Never ask the coordinator to confirm again because more mail
   arrived while you reconciled; that only repeats the gate and holds the
   work. A new episode starts only with a new absence.

Do not bulk acknowledge unread requests or infer that old means obsolete.
Existing typed-notice retirement still requires its own reviewed selection
and current-state proof; it is not a way to discard arbitrary human or agent
requests. If an installed client cannot express the required disposition,
report that limit to the coordinator rather than inventing a flag or claiming
the work completed. The gate's reason is simple: absence can change who owns
the work and whether it is wanted before transport finally delivers it.

## Old input

After an absence, apply [Return from prolonged absence](#return-from-prolonged-absence)
before acting on this section. Old input is answered with the current state. Compare each item's creation time
with now. When the item, its assignment or an operator ruling has moved on
since it was written, act on the current state, read against the item's
current route and description and the exact evidence, settle the old item
naming what superseded it, and neither restart superseded or completed work,
rerun unchanged checks, nor repeat a reply or side effect already given. Why a message arrived late (a queued wake, a
transport fault) is a separate finding: report it with the wake's provenance
and do not assume a cause. Why: on 2026-10-01 a request written at 12:18Z
reached its reader at 14:39Z and was answered as if new (W455).
