# Card transactions

A Card edit that must agree with another application's state (the project app's
project roles, its last usable administrator) commits as one transaction
across both, through the v2 kernel in `service_foundation.coordination`.
This page lists what the Hub provides, how it is configured, and what must
hold before it is switched on. Everything here is **off by default**:
`connections.card_transactions.enabled` is false unless it is exactly `true`.

## What the Hub provides

| Piece | Where | What it does |
|---|---|---|
| Hub participant | `cards/card_participant.py` | Stages one Card change behind a fence, and commits or aborts it on the coordinator's decision. |
| Read reservations | `cards/transaction_store.py` | `card:<sh>:<id>` = revision and `card-absent:<sh>:<id>` = 1 hold the Cards an initiator's check read, from prepare until the decision. |
| Catalog reservation | `catalog/reservations.py` | `catalog-active:<sha256(canonical {content_hash, version})>` = 1 holds the active catalog. `ensure_delegated_catalog` refuses `catalog_reserved` (retryable) meanwhile. |
| Participant endpoint | `card_transaction_participant` (route public) | Another application's coordinator drives `prepare`, `finish`, `read_pending` and `list_prepared`. Every authenticated answer is signed. |
| Census read | `card_census_read` (route public) | A signed, optimistic read of a project's person Cards, their full Control chains and the active catalog, for the initiator's business check. `card-census-read.v2` may also name up to four stored catalog versions the answered Cards were saved with. |
| Invitation census | `card_invitation_census_read` (route public) | A signed read of one managed project's invitation Controls. The caller names the scope and the Hub reads that project partition. Each Card has its exact revision and state (`pending`, `withdrawn`, `redeemed`), sorted with a `root` digest. If any Card in the partition is part of an undecided transaction or has pending effects, the Hub refuses the whole census with `card_invitation_census_in_transaction` before checking that Card's issuer or identity. The Hub separately refuses an invitation-issuer Card with `card_invitation_census_identity_invalid` if its identity is malformed, names another project, or names a different Control Card. The caller is responsible for fencing the read set and the invitation decision. Direct writes are refused. Peer authentication and the `census_scope_prefix` entitlement match the census read. |
| Lifecycle plan | `card_lifecycle_plan` (route public) | A signed, non-writing plan of one Card lifecycle change (a new project's P, C and My; a person joining; an invitation's redemption): the exact Card candidates the initiator freezes into its transaction. Same peer authentication as the census read; a caller plans only under its descriptor's `plan_scope_prefix`. |
| Card version save | `card_version` (route public), `cards/participant_card_version.py` | The project app's STAGE, PUBLISH and ROLLBACK of one Card save. See "Saving a Card version" below. |
| Plan authorization | `cards/lifecycle_plan_authorization.py` | Before planning, the Hub asks the calling application's own host (`project_lifecycle_plan_authorize` on its authority bundle) for one decision per step. The body is `actor_subject`, `project_ref`, `request_id`, the plan's `request_digest` and the ordered `steps`, signed with the descriptor's authority request signer under protocol `card-lifecycle-plan-authorize.v1`. A missing, extra, repeated or mismatched step, or a step decision for another plan's digest, refuses the plan. |
| Managed Card edit forward | `managed_card_edit_forward.py` | A managed edit a direct writer refuses is forwarded, signed, to the project host that plans its scope (`project_card_edit`), which makes it in its own transaction. |
| Decision routing | `RoutedDecisionPort` | A Card staged by another application's transaction reads its decision from that application's authority. |
| Recovery | cron `card-transaction-recover` | Finishes or presumes-aborts in-doubt Hub transactions, page by page, with the cursor kept in Redis. With Card transactions off it does only this, for a Save by hand. |

### Calls made while a Card is reserved

A change reserves its Card from prepare until the decision, and a reserved
Card is refused everywhere. A change may run inside a request made with that
same Card (an agent joining a project, for example), so the calls between the
two applications during that time must not be checked against it. These
operations therefore declare `caller_proof="service"`: the platform makes the
call as the calling application, with no surrounding user or Card, and the
signature in the body is what authenticates it.

| Operation | Called while the Card is reserved |
|---|---|
| `card_transaction_participant` | yes: `prepare`'s re-read, `read_pending`, `finish` |
| `card_census_read` | yes: the check repeated before the decision |
| `card_candidate_set_read_prepared` | yes: the prepared set is read back |
| the coordinator's decision read (the project app: `project_card_transaction_authority`) | yes: the Hub asks for the intent and the decision |
| `card_lifecycle_plan`, `card_invitation_census_read` | no: both run before anything is reserved |
| `card_version` | no: it reserves the Card only inside one PUBLISH, never between two calls |

An operation that is not in the first group stays checked against the
surrounding request. On a platform older than the argument both applications
still load, and these calls stay checked against the surrounding Card: a change
to that very Card then doesn't finish. The platform's rule is in its "Calls An
App Makes As Itself" documentation.

### Who releases a catalog fence

A transaction that names a catalog version holds its fence until it is decided
and finished; no time limit ends it, and the Hub never decides a transaction
another application coordinates. The Hub's `card-transaction-recover` only
materializes a decision: for a transaction the project app coordinates it reads
that app's decision (`RoutedDecisionPort`) and keeps the fence while that is
undecided. The fence is released when the coordinator decides and sends
FINISH, so a coordinator must run its own recovery: it presumes ABORT for an
undecided transaction past its intent's expiry, and finishes a decided one.

The project app's side of this is its `card-business-recovery` cron,
which runs `recover_current` each minute for every project whose fence names
an active transaction. Before it existed, a project transaction left in
`preparing` (a project deleted while its first Card transaction was in
flight) was never aborted: its Hub receipt stayed `prepared`, its catalog
fence stayed, and every reload that changed the delegated catalog failed with
`catalog_reserved`.
To see who holds the catalog: `CatalogReservations(store).holders()` lists the
fences, each naming its transaction id (for a Card group, a member id whose
receipt's `group.transaction_id` is the coordinator's transaction).

### Invocation policy markers after a process interruption

An invocation-policy effect places a `PREPARED` marker at STAGE. A later policy
save for the same authority first validates its requested mode and expected
revision, then resolves that marker through the exact Card transaction named by
`<transaction id>:<authority key>`. A recorded COMMIT is FINISHed so its earlier
policy takes effect before the new save. A `COMMITTED` policy marker alone does
not prove that FINISH completed: the process may have stopped after publishing
the policy but before recording its Card effect. The next save replays FINISH
before replacing that marker, so the Card's serving fence is cleared only after
its effect is acknowledged. For a Hub-owned transaction without a
terminal decision, the Hub may record ABORT only when its decision store says
the transaction expired; FINISH then releases the marker. For a transaction
staged by another application, the Hub reads that caller's configured decision
authority and FINISHes only its terminal decision. It does not decide ABORT for
the caller.

If the decision remains live or its authority, intent, or receipt cannot be
verified, the save returns retryable
`invocation_policy_earlier_change_undecided` after a bounded wait. Its
`transaction_ref.member_transaction_id` names the exact Card receipt; when
that receipt is readable, `transaction_ref.decision_transaction_id` names the
decision to recover (the group transaction ID for a group member). Both are
bounded non-secret transaction IDs. If the receipt is unavailable, only the
member ID can be returned until recovery can read it. The marker
continues to fence use of the policy; it is never cleared by elapsed time in
the policy store. A stale `expected_revision` is refused before recovery work.
Operators should recover the named Card transaction at its decision authority,
then retry the policy save. A direct save's earlier `PREPARED` marker follows
the separate direct-save supersession rule and needs no Card recovery.

Hosts composing policy effects must bind `InvocationPolicyService` to their
durable recovery route with `bind_transaction_settler`, as the Hub application
does. This also applies to test hosts that compose OAuth issuance with policy
effects. An already-finished transaction is replay-safe through that route;
without it, a transaction-owned marker fails closed, because `COMMITTED` alone
cannot distinguish a completed FINISH from an unacknowledged effect.

Disabling `card_transactions` stops new Card transactions but leaves the Hub's
recovery binding available for transaction-owned policy markers. On the next
policy change, the Hub checks the marker's exact owner, authority, mode and
revision against the durable Card effect, replays a terminal FINISH if needed,
and retires only that marker after the effect and FINISH are proved. A missing
or unreachable persistence or decision authority returns
`invocation_policy_earlier_change_undecided` and keeps the marker; the flag and
the marker's `COMMITTED` state alone never prove that its effects finished.
Turning the flag off no longer requires a manual marker settle when the
existing decision authority remains available.
A host that never enabled transactions has no such markers and is unaffected.

CardVersion Saves use their own completion proof, not legacy Card receipts.
The Hub binds this path directly to its guarded Card store, including the
scope's activated PostgreSQL pointer/marker rows. It runs before constructing
legacy persistence, participant callers or a decision coordinator: unavailable
legacy authority must not block a completed CardVersion Save. Bare 64-hex
legacy transaction ids still use their original decision-authority route.
For a `COMMITTED` policy marker, the settler follows at most 64 immutable
`version_record.base` predecessor links from that Card's current version, by exact name,
to find the marker's transaction. It derives OUTCOME's exact link, time and
caller/scope binding from that version. The full Card checksum, revision,
owner and access id must agree, the authoritative transaction marker must be
absent, and OUTCOME must prove `published`. Under D2, PUBLISH removes its
marker only after all effects and cleanup; ROLLBACK removes unpublished
versions before the marker. The policy service then rechecks the unchanged
policy marker and current policy mode/revision under its mutation lock before
retiring the marker. No policy effect is applied by this recovery path.
A request-supplied transaction-shaped change id or `COMMITTED` state alone
is not proof. A change id can be request-supplied: retiring an already-applied
COMMITTED marker applies no undecided effect, even for a forged id. PREPARED
markers, incomplete publication, mismatched or missing evidence, and a
transaction beyond the 64-predecessor bound remain undecided. For historical
versions with no record or base, recovery may enumerate only that Card's own
revision names, refusing beyond 256 directory entries or ambiguous revision
numbers. It reads records only within the same 64-predecessor range and then
runs the identical exact publication proof. Direct Card-service writes,
including OAuth issuance/rotation, now record their own timestamp and base
link, never the preceding version's transaction id. No additional Card
snapshot, effect history or tombstone is retained.

**How the Hub calls a host's signed operation.** This applies to plan
authorization, the transaction authority fetch (`cards/authority_transport.py`)
and the managed Card edit forward:

- **Send.** The signed body travels whole under the operation's `data`
  argument, with `user_id` and `fingerprint` given as `null`. Otherwise the
  platform fills those two from the signed-in session, and the host's
  exact-body check refuses the extra field.
- **Read.** The answer is read through `normalize_bundle_operation_result`.
  Inside a request, the operation route wraps it as
  `{status: ok, <operation>: answer}`; a local call returns it bare. A
  wrapper outside that contract is an invalid answer, never an allow or a
  refusal.

## Saving a Card version

### Whole-Card screen Save

The screen sends its complete editable Card and the render-time Card and
catalog pins once. `invocation_modes` is a separate closed map
`{resource: {added_operation: "once" | "always"}}`, not Card authority or a
caller-provided effect payload. There is no browser transaction/request id.

The Hub re-reads durable current, checks the Card pin first, then checks the
supplied catalog pin independently of `accepted_operations`. A moved catalog
answers `consent_catalog_changed` with expected and active catalog versions.
Every screen Save requires this pin; omission answers
`consent_catalog_version_required` after the Card pin check, never a silent Save.
Only then does the Hub expand outer-operation and named-service `*` into
concrete, grant-authorized current catalog operations, compare visible fields,
and identify net additions. A stored named-service All is compared against its
stored boundary, not redefined from the current catalog. Equal content
answers `{ok: true, unchanged: true}` without forwarding or writing a revision.
Held operations cannot reset their policies; missing added-operation choices
answer `invocation_mode_required` before forwarding. Controls, the application
API resource, and application-owned operations never carry invocation modes.
A screen Save keeps a Card's properties as stored, with two exceptions: the
owner's own Card that no Control governs may change its conversation
applications, and a shared descriptor Control may change its preset (the
capability defaults and conversation applications an administrator edits),
within the descriptor's capability ceiling
(`agent_capability_defaults_outside_ceiling` otherwise). Any other property
change answers `managed_card_edit_fields_unsupported`.

A changed managed Card travels as ONE signed `managed-card-edit.v1` request.
The project app carries the exact mode map beside the selection in its STAGE update. The
Hub derives the actual policies from its original/candidate Cards and catalog,
pins current policy revisions, and prepares them inside CardVersion STAGE under
`<txn>:<authority.key>`. The base reservation and marker already exist before
any prepare. The separate policy store is retained; no Card schema/migration
or second decision protocol is introduced.

PUBLISH commits each prepared policy through the real policy service and
records all effect outcomes. The durable readiness fence prevents an incomplete
new Card from being read, served, or included in history. A failure retains the
original transaction for exact PUBLISH re-drive; pre-decision ABORT releases all
prepares, including a partial k-of-N preparation. Only the project app's coordinator owns
the irrevocable COMMIT; it never compensates a DECIDED manual Save.

An owner's My Card can include its closed personal settings, permissions and
rename in the same next revision. Non-settings properties are retained; settings
audits are rebuilt from authenticated STAGE time, never browser audit fields.
The existing settings-only API remains a closed, separate legacy request shape.

A Save by hand that no project plans uses the Hub's own one-participant Card
coordinator, on every install with a PostgreSQL database: with
`connections.card_transactions.enabled` on it is the bound one; with it off
the Hub builds one for a changed Save only. The switch turns on only what
concerns other applications (participant routes, managed plan scopes, the guard
against direct writes), so with it off every other writer stays as it was, and a
project's Card is saved by the same local step. Where credentials are kept
(`delegated_credentials.authority.backend`) makes no difference. Its policy choices are effects of that one durable decision, with
no direct-write fallback. Current, history and ready-cache reads remain fenced
until every effect is recorded; internal FINISH re-drives the same COMMIT.
Credential issuance's internal candidate check is bound to the exact committed
receipt, transaction pointer and immutable hash, not a public pending-revision
read. Effect bindings omit mutable state and reason; FINISH loads the durable
receipt, matches all sealed immutable fields, and checks its committed state.
Without the coordinator, a changed Save refuses
`whole_card_save_transaction_unavailable` and keeps the draft. Without a
database the answer also carries the reason `postgresql_required`.

A descriptor-issued hosted Agent Card's owner edit is decided in the Hub.
The Hub verifies the resident id and client, grantor partition, deployment,
application and agent against the canonical stored descriptor Control. The
Control must be active, credentialless, carry descriptor evidence and an exact
snapshot. The Control is one per agent, held by its application
([delegated-cards](delegated-cards.md#one-descriptor-control-per-agent)), so it
changes for every user: the edit is checked against the live Control and re-pins
the resident binding to its revision. The local participant reserves that
Control revision and the active catalog's version plus content hash until the
decision, and includes any invocation-policy effects in the same commit. When
the Control moves between the read and the commit, the attempt aborts and the
Hub retries once against the new Control; a write an issuer or caller gate
decided is not retried.
New selections outside the current Control refuse by name. Stored Control
administrator edits and configured issuer/caller policies keep their gates.
Project-managed Cards retain their configured project route; an unknown issuer
is refused. A known application binding without a project route keeps its
ordinary writer rules. Recognizing a descriptor binding does not exempt other
writers from the direct-write guard.

An edit that keeps a live resident bearer uses unchanged credential handles. A descriptor
sync never writes the Control: it reserves the shared Control it read and
writes only the resident, advancing the binding to that exact current Control.
The Control is written alone by its publication (the application's deployment,
compare-and-set on its revision) or by a platform administrator's Save, each
through the configured Control issuer and caller gates. Configured resident
writer policies are revalidated before the decision. The administrator edit marker
and label survive a descriptor refresh.
An issuance policy refusal keeps its non-retryable code after an actual ABORT;
it is not reported as a retryable service outage. The lifecycle still finishes
that ABORT before it may commit an independent Control narrowing.

Passive sync preserves the owner's stored standard restrictions, including a
removed outer named-service bridge even when an inner choice remains selected.
It does not add claims or operations from the descriptor ceiling. Creation and
an explicit selection save may add authority through the normal owner and
Control checks. Unchanged sets retain their stored order so a refresh does not
commit a new Card revision just to reorder consent.
Control withdrawal still closes effective access immediately. A previously
selected hidden choice stays stored and can become effective when restored;
that is different from granting a new descriptor default to an existing Card.

First creation and credential rotation use an immutable resident-original
plan in the existing issuance table. Each member carries linked original and
candidate versions; a changed Control is a member and an unchanged Control is
a held read. The planner pins the PostgreSQL planning clock, Card expiry,
catalog digest and ordered effects, and begins and binds the one decision
before the SDK prepares an inactive original. A retry reuses that original
while the outcome is uncertain. The SDK access-only delivery deadline is the
Card lease, rather than the shorter external OAuth delivery interval.
An existing resident member uses `renew` at planning, policy and Hub STAGE;
its Control member remains `update`. The generic action shape checks still
pin identity and reject an expiry change presented as an ordinary update.
Group `renew` requires a descriptor resident and its matching original-issuance
credential effect. A Control member or an owner-edit group without that effect
cannot use it.

After COMMIT, the credential effect activates and installs that same original
through resident custody. Only after installation does the following effect
retire the pinned previous session and grant. A custody cut keeps the Card
fenced; FINISH recovers the same bearer. Fixed Card expiry never creates a
replacement credential. If the Card lease ends after SQL activation but before
custody completes, FINISH records `superseded` without installing the expired
original. Recovery reports that recorded effect outcome even though the SQL
slot retains its earlier activated state. A prepared original left before STAGE is retired only
after an actual ABORT. The bounded cleanup page acknowledges completed work
in the existing plan row, leaving its immutable plan and real decision intact.

A user's sync no longer changes the Control, so the case below, kept for the
issuance plan's own members, no longer arises from a sync. A changed
Control can still commit with the existing resident when issuance
fails, if the plan never began or its actual ABORT has finished. An uncertain
or committed issuance stays fenced. This fallback advances the binding while
retaining the resident's prior positive authority; the response identifies
the Cards actually committed and the pending issuance code. New positive
standard grants still require the owner's delegability, independently of
the Control ceiling. With no dedicated descriptor issuer registration, a fresh
Control is issued locally under the group's absence fence; configured update/revoke issuer policies continue to
govern changes to an existing Control.
Only this descriptor lifecycle's fallback policy reads the durable current
resident when its lease has ended; other enlisted writers keep their existing
serving read. It does not prepare a credential re-wrap for an ended candidate;
the old expired metadata remains unusable, and later renewal uses the ordinary
resident issuance path.

Project ports `authorities.control_card` and `authorities.agent_card` do not
govern descriptor creation. A separate explicit registration at
`connections.delegated_credentials.issuer_authorities.kdcube_agent_descriptor`
does govern that issuer. Its current update/revoke contract has no create
action, so that exceptional first-create case refuses by name as
`agent_descriptor_control_creation_authority_unsupported`, including an
unavailable registered adapter, until a create contract is supplied.

Focused consent on a live descriptor resident uses the same local edit path
and keeps its existing bearer. The merged standard grants and the aligned
capability selection are persisted in one Card revision, so a subsequent sync
reads the consented selection. An explicit replacement can remove a selection;
sync does not union removed choices back into it.

Consent and selection on a missing or expired credential use the enlisted
resident issuance path. Consent before descriptor sync refuses
`agent_descriptor_resident_sync_required`; it cannot invent the Control or
fall through to an active minter.

The explicit capability-selection endpoint uses the same held-Control and
catalog decision for a live resident, with a named refusal for additions
above the ceiling. Explicit named-service and resource selections align their
standard grants and operations in that same revision, using the current
stored Control and active provider catalog. Hidden preferences and unrelated
resources are preserved. MCP routing comes from the Control's stored metadata;
an old missing mapping refuses `agent_capability_standard_mapping_refresh_required`
until a paired descriptor sync refreshes it. Owner Save does not use the raw
consumer descriptor as another ACL.
An unknown legacy named-service selection remains unchanged on ordinary sync.
A checkbox edit refuses `agent_capability_named_selection_review_required`
until an explicit reviewed Card edit resolves the ambiguous boundary.

Transaction refusals carry bounded error/reason codes and explicit retryability
through the SDK provider, typed runtime exception, app response and workspace
state/logs. Payloads, exception text and consent URLs are excluded from that
error boundary. These draft implementations require exact paired-head review
and the full qualified off-host gate before merge or deployment. The paired
resident fixture file must execute with zero skips, including real PostgreSQL
decision/session/handle stores, file custody, Redis, expiry and recovery cuts.

Implementation checkpoint: managed preflight, wire, candidate composition and
real filesystem policy/coordinator failure-cut checks exist. Productive
The project app's database and browser qualification is still required; these local checks
do not assert release readiness.

The opt-in [read-only Save impact preview](card-save-preview.md) adds a separate
v2 contract for agent Saves and role follow. The v1 protocol below stays
compatible.

`card_version` serves the project app's save. The project app calls the Hub, and the Hub calls
nothing back during the save. It has the same peer authentication and
`plan_scope_prefix` entitlement as `card_lifecycle_plan`. The request schema is
`card-version-request.v1`, and every authenticated answer is signed
(`card-version-answer.v1`, `AnswerContract.CARD_VERSION`). The answer echoes
only `op`, `request_echo`, `scope` and `txn`. Its `request_digest` binds the
whole request, so no edit value is repeated.

**Scope binds the target, not a second entitlement registry.** One configured
participant may serve multiple projects. The descriptor prefix admits a
namespace; it is not a per-caller list of projects. Every signed-scope operation
still binds its targets to the requested scope using the existing verified
intent, loaded Card identity, or scope-derived storage key:

| Operation/path | Existing target binding |
| --- | --- |
| `card_version` STAGE and `card_lifecycle_plan` | The shared planner checks C/My person identity, P's application issuer, an agent's stored P binding, or an invitation's identity. Creation derives the new identity from scope and validates any named parent. |
| `card_version` replay, PUBLISH, ROLLBACK, OUTCOME and COMPENSATE | Caller plus scope must equal the STAGE marker's binding. With the marker removed, linked published versions carry that same binding; the store verifies it before returning their outcome or restoring content. |
| `card_transaction_participant` | The authority-verified intent's configured scope field and the locally recorded caller/scope binding must match. Prepared-list results and cursors are partitioned by that caller/scope. |
| `card_census_read` | C and My ids derive from scope plus person; a complete chain follows only validated stored bindings. |
| `card_invitation_census_read` | The storage partition derives from scope; every returned invitation identity must name that project. |
| `card_read_collection_register` | Uses the census's derived targets. Its collection id binds caller/scope/request/deadline; the sealed header retains the scope, actor and request. |

A person `role_selection` checks the loaded C/My identity **before** computing
its delta: an unchanged or invalid delta must not disclose another project's
stored policy through an `already_applied` or `card_plan_role_operation_unknown`
answer. The existing planner refusal is `card_plan_update_scope_invalid`;
STAGE keeps its established `edit_invalid` mapping. This is a pure check over
the Card already read, with no added Redis/DB read, remote call or callback.
An authenticated scope refusal consumes the operation's existing single-use
nonce, as other authenticated refusals do; no Card, marker or effect is written.

- **`op: stage`.** The request carries `txn`, `request_id`, `at` (the
  request's own time, ISO 8601 with an offset; a retry sends the same), the `catalog`
  (`version`, `content_hash`) the project app authorized under, the actor, the project app's
  `delegable_grants`, the project Control locator, and the planner's
  `creations` and `updates`. An update's `original_revision` is the base
  version.
  - The project app authorized the save by role before STAGE. The Hub turns the project app's grants into
    one allow per step and builds the new versions with `plan_card_lifecycle`.
    A base that moved is `card_changed`, and another catalog is
    `stage_catalog_moved`.
  - **A join's invitation seed.** Redeeming an invitation creates the
    person's C with `seed_origin: "invitation"`. That creation's
    `identity.invitation` also carries `email_digest`: the
    `normalized_email_digest` of the redeemer's provider-verified email. The project app's
    join admission matched that email to the invitation.
    - `stage_authorization` lifts the digest out of the identity, so the planner
      sees the identity it always checked. It puts the digest in that one
      step's evidence: `{source: card-version-stage, request_digest,
      invitation_ref, invitation_email_digest}`.
    - The planner still compares it with the pending invitation Card's own
      target digest. A mismatch is `project_invitation_binding_email_mismatch`
      (`edit_invalid` on the wire), and nothing is written.
    - `email_digest` anywhere else (another kind, another step, or the identity
      top level) is refused `card_plan_invitation_email_digest_misplaced`. A
      malformed digest is refused `card_plan_invitation_seed_invalid`.
    - Every other STAGE body, and its decisions, stays byte-identical. This is
      the evidence the legacy PLAN callback gave, with the same trust: the
      STAGE request is authenticated as the project app's.
  - The Card store then writes each version once, not yet final, under the
    Card's lock. It compares a retry by the STAGE digest: every request field
    except the per-call `request_echo`. A different edit under the same `txn`
    is refused `stage_txn_conflict`.
  - A person's C or My that already exists on its stable id, revoked or
    active, is created again at its next revision. It is fenced on the version
    the planner read, so a racing save refuses `card_changed` and the inviter's
    retry overwrites the Card at that stable ID.
  - The answer holds only links: `{card: {subject_hash, access_id}, version,
    checksum, base_version}`. `base_version` is the exact version STAGE fenced,
    or null for a creation or an upsert. PUBLISH's links omit it.
- **My Reset (`reset_to_control`).** One `updates` entry: `kind`,
  `target_subject`, the My Card's `access_id`, `subject_hash` and
  `original_revision`, the `resource`, the `display_digest` the person saw, and
  `control: {access_id, subject_hash}`. No selection travels.
  - The Hub reads My and its effective Control and recomputes the display with
    `managed_card_reset_display`.
  - A different digest is refused `card_changed`
    (`card_plan_reset_display_moved`), and so is another Control
    (`card_plan_reset_control_moved`).
  - The new My takes that one service's selection from the Control; everything
    else is unchanged.
  - C is read, never written.
- **Owner My settings (`set_person_properties`).** One update names the
  caller's own My Card, its exact `original_revision`, and
  `selection: {properties: <patch>}`. The nonempty patch contains only
  `connection_hub.github` (a non-secret `{provider_id, account_id, login}`
  connected-account reference) and/or `connection_hub.commit_email`
  (`{email}`). `null` removes a key. No grant, operation, account scope,
  acceptance, label or composition edit may accompany it.
  - Authenticated `stage_authorization` gives only this step evidence
    `{source: card-version-stage, request_digest, person_settings_at: at}`.
    Every other step's request and decision remain unchanged. The planner
    requires the matching digest and immutable, offset-bearing STAGE time;
    it never invents this audit time from its wall clock or trusts a supplied
    `linked_at`, `set_by` or `set_at`.
  - The candidate changes only these properties and the revision. The Hub
    rebuilds `linked_at` or `set_by`/`set_at` from the authenticated owner and
    STAGE time. All other fields, properties, grants, bindings and acceptance
    remain unchanged. Its opt-in plan display shows the real before/after
    values of only these two keys; ordinary plan displays remain unchanged.
  - A malformed or mixed patch, another person's My Card, missing STAGE
    evidence, or a moved revision refuses by name and writes nothing.
    This is not a general properties editor or a new authorization callback.
- **Protected grants on a manual edit.** A person Control or My `reselect` may
  carry `protected_grants: {<resource>: [<grant>, ...]}` (at most 4 resources x
  16 grants). The project app sends `{<its resource>: ["work:admin"]}`.
  - The Hub compares, for each listed grant, whether the original Card holds it
    and whether the candidate does. Any difference refuses
    `card_edit_admin_grant_role_only`, a fixed signed refusal code (409) with no
    free text.
  - Only `role_selection` changes those grants.
- **An addition beyond what the saver may add.** STAGE refuses it
  `delegated_access_grants_not_delegable` (409). This is the one signed refusal
  that may carry a fourth field, `grants`: the refused permission names, plain
  names only (no values, no request content), sorted, at most 32. The project app names them
  to the person. Without names the refusal keeps its fixed `{kind, code,
  status}` shape. Release order: the project app must accept the optional field before the
  Hub sends it.
- **Actions selected without the grants they declare.** STAGE refuses
  it `invalid_named_service_operation_selection` (409) instead of
  `edit_invalid`. When the selection lacks grants (for example a Docs action
  that lists or uploads Drive files, which declares `drive:read` or
  `drive:write`), the refusal carries one more field, `operations`: one row per
  such action, `{namespace, operation, grants}`, where `grants` are the names it
  lacks. Plain names only, rows distinct and sorted, at most 32. The project app names each
  action and what it lacks. An unknown namespace or operation keeps the fixed
  `{kind, code, status}` shape. Release order: the project app must accept the optional
  field before the Hub sends it.
- **An invitation's pending Card (`project_invitation_control`).** One
  `creations` entry: `ref`, `kind`, `identity: {invitation_ref, target_email,
  label?, manage_url?}`, `selection` (the project app's role preselection, resolved under
  the project app's delegable grants), and `parent: null`. The step is
  `project.invitation_control.create`, and its target is the `invitation_ref`.
  - The Hub builds exactly the Card the direct create builds: credentialless,
    AND, issued to the invitation, bound to its identity, snapshot `created`,
    and audited.
  - An existing Card on that id refuses `card_plan_target_exists`. A pending
    invitation Card is never overwritten.
- **A role change's Cards (`role_selection`).** One `updates` entry per Card (C, or
  C and My): `kind`, `target_subject`, `access_id`, `subject_hash`,
  `original_revision: 0`, the project app's `resource`, and `add_grants` and
  `add_operations` (a promotion), or `remove_operations` plus `operation_grants`
  (a demotion), or both in one entry when a demotion also adds the
  member defaults the Card is missing. The project app sends a fixed policy delta, never Card
  content. An operation is never both removed and added, and any removal carries
  `operation_grants`.
  - The Hub reads the current Card (its version becomes the base), binds its
    project and person identity even for a no-op, applies the delta to that one
    resource, and builds the candidate with the ordinary reselect builder.
  - With a removal, the operations become (current minus removed) plus added,
    and the Hub recomputes the resource's grants over that whole set through
    the project app's map. An operation missing from it is refused
    (`card_plan_role_operation_unknown`).
  - An unchanged Card stays a read.
  - The Hub knows nothing about roles or admins.
- **A deleted project's Control (`retire_project_control`).** One
  `updates` entry: `kind`, `target_subject` (the project ref), `access_id`
  (P's id), `subject_hash`, and P's exact `original_revision`, never 0
  (read-current) and never a `parent`. Its step is `project.delete`, and the
  host's decision must name that operation, this project as target, the actor
  and the request, with the `project_control` locator naming exactly this P.
  - The Hub checks that the Card is the project's own root Control (its id
    derives from `application` + project + holder, no parent) and revokes it.
    The revision carries the audit `retired_by_project_deletion: {schema:
    connection-hub.project-retirement.v1, project_ref, actor_subject,
    request_id, at}`.
  - A P already revoked by this same project's retirement request is already
    applied (no write); a P revoked any other way, or by another request, is
    refused `card_plan_revoke_not_active`.
  - The host sends P alone in the first chunk, then agents (`detach_agent`),
    invitations (`revoke`) and people (`remove_person`, C and My together; the
    actor and the owner last), in chunks of at most 8, each at its frozen
    revision. A Card that moved since
    is refused `card_changed` and is never retired at its new revision. The
    host owns that order and its recovery; the project app's side is not active until
    project deletion ships.
- **A deleted project's resident Cards (`retire_resident_card`).** A
  resident Card is the OAuth Card a machine's relay gets from a project admin's
  device approval, to serve one project's PM Center. One `updates` entry per
  Card: `kind`, `target_subject` (the project ref), `access_id`, the
  grantor's `subject_hash`, and `original_revision` (0 reads the current
  revision, because the host records the id, not the revision). Never a
  `parent`. Its step is `project.delete`, with the same decision as P's.
  - No field the Hub vouches for names a resident Card's project: its id is
    the grantor's and the client's, and the client's `kdcube_project_ref` is
    self-asserted. So the host names the Card from its own record of the link
    a project admin confirmed, and the Hub retires only a Card that is exactly
    a resident Card: `card_kind` `automation`, `source` `oauth`, no Control
    and no `scope_ref`, at least one resource, every resource declaring the
    `resident` authorization profile in the active catalog, and the client's
    metadata saying `resident` (a consistency check, never the authority).
    Anything else is refused `resident_card_not_exact`, before the catalog is
    read when the Card's own shape is wrong.
  - It is revoked with the same audit as P (`retired_by_project_deletion`),
    shown in the plan as `resident_card`. A resident Card that is already not
    active (revoked by its person, or by an earlier retirement) counts as
    already applied, so it never holds the retirement back; unlike P, no
    project identity rides on it.
  - The host sends the resident Cards after P, beside the owner's Cards.
- **The host keeps P following the catalog.** The project app itself
  starts an ordinary `reselect_project_control` STAGE, with no Hub-forwarded
  edit, when an owner's or admin's read of P shows operations new to the
  catalog. Its input is this Hub's drift of P: `catalog_drift.added.outer_operations`
  (offered now, not at P's last save, from P's `resource_acceptance`) and
  `resources[r].removed_operations`. It is fenced on P's revision and on
  `expected_catalog_version` like any P edit, so a moved catalog refuses
  `stage_catalog_moved`. The Hub is unchanged; the host's selection is bounded
  by its delegable grants as always.
- **Already applied (v6.3 item 6).** When every update of a STAGE already
  holds (each `role_selection` Card already equals its target, each
  `remove_person` Card sent with `original_revision: 0`, or fenced at exactly
  its current revision, is already revoked and is that person's C or My
  in this scope), and the STAGE creates nothing, the
  Hub writes nothing, records no txn, and answers the signed result
  `{kind: already_applied}`. This is the same-request retry after a PUBLISH
  whose answer the project app lost: the project app then commits the role or membership change under
  its row lock and CAS, without PUBLISH. No marker is left, so `outcome` for
  that txn answers `unknown_txn`: the signed `already_applied` answer is itself
  the evidence, and the project app keeps it rather than asking `outcome` later. A STAGE
  where some updates are no-ops
  and others are not is staged as usual, without the no-op Cards. Any other
  STAGE that changes nothing is refused (`edit_invalid`).
- **`op: stage_with_drift`.** An authenticated project app participant
  can opt in once its client supports this result. The request uses the
  same fields and storage digest as `stage`. The ordinary `stage` request
  and member links keep their existing shapes.
  - The signed staged result adds `drift_evidence`, a list beside
    `members`. Each evidence row repeats the exact staged member link
    and adds `resource`, `accepted_catalog_version`,
    `accepted_resource_revision` and `drift_added`. The catalog version is
    the original Card's saved version. The resource revision is the Card's
    accepted descriptor revision or null. Use the catalog version for
    catalog history. Operation names compare the verified saved catalog's
    complete project app resource with the plan's catalog, which the signed
    request pins by version and hash. Operations already known to the Card
    stay out of the delta. The evidence carries no Card body, grants or
    account data.
  - A member without reliable saved-catalog evidence has no row. A row
    with an empty `drift_added` list records a comparison with no new
    operations. Only updates and attachments of continuing Cards qualify.
    Creations, stable-ID recreations, revocations, unrelated resources and
    refused or already-applied saves produce no evidence. Persist this
    receipt before issuing PUBLISH.
    The evidence is an input to the caller's policy decision.
- **`op: publish` and `op: rollback`.** PUBLISH carries `txn` alone, because the
  store's transaction marker names its members. ROLLBACK also carries `links`,
  the `{card, version, checksum}` links from STAGE's answer (the project app keeps them),
  or `[]` when STAGE never answered, and STAGE's `at`, from which the version
  file name derives. A completed PUBLISH removes the marker,
  and a version file that its link finds and that carries this txn is
  published history. ROLLBACK answers `rolled_back`, `already_published` or
  `unknown_txn`.
- **`op: outcome` and `op: compensate` (v6.3 items 5 and 7).** Both carry
  `txn`, STAGE's `links` (as returned, `base_version` included) and STAGE's
  `at`. `compensate` also carries `compensation_at`, a 16th request field that
  is null for every other op and outside the stage digest; the other STAGE
  fields are null.
  - OUTCOME writes nothing. Under the linked Cards' locks it answers `{kind:
    outcome, state, members}`, where `state` is `published`, `staged`,
    `staging` or `unknown_txn`, and each member link adds `current`: whether
    that Card's current version is this txn's. `links` may be `[]` when STAGE
    never answered.
  - COMPENSATE runs only after the project app has conclusively not committed, under its
    row lock. It restores each Card's pre-txn content as a new version, only
    while every Card's current version is exactly this txn's. It answers
    `{kind: compensation, state: compensated | already_compensated, members}`.
    A successor version refuses `compensation_superseded`; a version with no
    recorded base, or a credential-bearing Card, refuses
    `compensation_unsupported`; a link that is not its version file refuses
    `card_version_link_mismatch`. Each is 409, and nothing is written.
  - A store without these ports answers `storage_unavailable`.
- **Store.** The endpoint binds piece 1's `ServiceCardVersionStore` over the
  Card service and the catalog store, so STAGE re-reads the active catalog
  under the Card locks. Without either one, the endpoint answers unavailable.
- **Binding.** STAGE records the authenticated caller and scope in the
  marker. A replay, PUBLISH or ROLLBACK from another caller or scope is
  refused `request_scope_invalid` and touches nothing.
- **Effects.** A person Card save has none. An edited agent Card has only
  `handle_binding`:
  - its row identity is checked, and an agent's re-wrap prepared, at STAGE;
  - it is applied at PUBLISH only while `current.json` names this txn's
    version, and is otherwise `superseded`;
  - a ROLLBACK of a staged txn discards the prepared re-wrap.

  Any other effect kind refuses the save (`edit_invalid`). The store records
  each effect's named result in the marker, so a retried PUBLISH applies
  nothing twice.

  **Publication readiness.** Moving `current.json` is not permission to
  serve the new Card while an effect is unrecorded. Current reads, history
  reads and ready-cache resolution consult the durable transaction binding;
  an unfinished new version is hidden from history and current resolution
  refuses `card_version_effects_pending`. That refusal is temporary: it is in
  `AUTHORITY_UPDATE_REASONS`, so a guarded surface answers it as
  `agent_authority_updating`, retryable. This requires direct current/version/
  marker reads on cache hits, never a history scan or coordinator decision
  call. The immutable version record also fences recovery of older publishers
  that deleted a sidecar before effects. Publication retains sidecars until
  every effect outcome is recorded. A failed PUBLISH retains its updating
  cache fence, and the same transaction can finish the remaining effects.
  OUTCOME refuses `effects_pending` rather than reporting `published` while
  effects are unrecorded. This store/readiness rule does not by itself wire
  invocation-policy effects or qualify the project app's durable-decision path.

  **Reserve before the decision.** Before answering the existing signed
  `staged` links, STAGE durably reserves every member's observed base using
  one per-Card locator-hash slot in the existing marker store. The slot holds
  only the transaction, Card locator and base revision name, not Card values.
  Option P uses the existing guarded row/CAS authority and row-era hint
  rules, not a parallel filesystem-only permission. A second STAGE or any
  ordinary pointer writer refuses `card_version_base_reserved` before a
  competing decision (`card_changed` on the participant wire). A publication
  still completing effects/cleanup refuses `effects_pending`. Own-txn
  publication may replace its base; it releases only its own slots after all
  effects finish. ABORT releases every prepared effect, durably retires the
  possibility of publication, removes candidate files and releases its own
  slots, including interrupted k-of-N preparation. Cuts during abort cleanup
  can be re-driven but cannot revive the retired Save. The signed envelope
  and STAGE link shape are unchanged; no second prepare call is introduced.

## The person Control under the project Control (C -> P)

A person's project Control Card C (the per-person Card a project admin edits)
is bound under the project's own Control Card P, the application Control its
creator holds at `control_card_id_for_issuer("application", <project>, grantor_subject=<creator>)`.
The chain is then My -> C -> P, and a project-level AND in P denies what any
lower OR would allow.

- **The host names P.** The project app answers P's `control_id` and
  `holder_subject` from its own stored link, in the membership answer behind
  every project-person decision and in the invitation binding evidence
  (`ProjectControlLocator`). Nothing in a request selects P. The derived id is
  a consistency check only: a locator that is not P's derived id is refused
  `project_control_locator_mismatch`.
- **No unbound C.** Create and invitation redemption write C already bound
  under P in its first revision (`project_control_binding.bound_at_creation`):
  the same binding an attach records, the whole chain composed before the
  write, and the write gated as a `create` of a bound Card, so the binding's
  writer policy decides it. P is checked before anything is written, so an
  absent P (`project_control_absent`), an ended or foreign one, or a P under
  another Card (`project_control_not_root`) refuses with no C written and no
  invitation consumed.
- **An existing C** (found by create, an exact redemption retry, or the repair
  operation `project_person_control_bind_project`) is bound through
  `project_control_binding.bind_project_control`, which attaches through
  `attach_control_card`: the caller-writer gate decides it as an attach.
- **The qualified edge.** C -> P crosses holders (C is held by the project
  authority subject, P by its creator). Only that exact edge is qualified:
  P's id, holder, `application` issuer kind and project must match the binding,
  and P's own operation (AND or OR) applies. Any other cross-holder edge keeps
  the generic rule (an OR there is refused `control_card_foreign_holder_requires_and`).
- **P is the top boundary** (Root, option (a)). A P with a parent is refused at
  bind, and a bound C whose P gains a parent is invalid
  (`project_control_not_root`), never extended. No other application Control
  is restricted.
- **Idempotent, no reset.** The same P again is `already_bound`. A C bound to
  another live P is `p_conflict`; it moves only after that P has ended. Editing
  P never rebinds C. Nothing detaches an ancestor or resets a person's
  selections.
- **Repair report.** `project_person_control_bind_project` (operation
  `project.person_control.bind_project`, decided by the host) answers each
  person's `outcome`: `bound`, `already_bound`, or a refusal (`p_conflict`,
  `p_invalid`, `control_missing`, `not_bound`), so a migration can show every
  person bound.

The census stays generic: a chain that ends at C is `complete` [C], and the
initiator's provider decides whether that chain is anchored at its P.

## Proposing a Card group without changing saved Cards

`plan_card_lifecycle` in `delegated_credentials/card_lifecycle_plan.py` builds
the Hub's `connection-hub.card-group.v1` candidate and participant input from
one authorized project scope. The caller supplies catalog selections without
placing project roles in the Hub;
the Hub resolves them against its active catalog and constructs the same P
and C authority values used by the live constructors. The request has local
creation refs, kinds `application_control`, `project_person_control`, and
`project_person_my_card`, and parents that name either an earlier planned ref
or a live `{access_id, holder_subject}`. Updates name an exact current Card
revision and either revoke it or attach an existing C under P.

The planner returns canonical sorted members, the active catalog digest, and
every live parent outside the group as a present read at its actual revision.
New Card slots are group targets with absent originals; they are never
dependency reads. An existing target carries its actual original revision.
The Hub composes the entire proposed Control graph, including parents being
created in the same group, before returning the plan. A missing, ended,
foreign, cyclic, or otherwise invalid parent refuses the proposal. Staging
checks that graph and all read/catalog dependencies again under the Card
transaction fences; the proposal itself reserves nothing.

This lets one group carry C and My joining a live P, P/C/My genesis with
no temporary live P, C/My creation plus pending invitation Card revoke, or a
qualified repair attach. It does not save a Card, issue a credential, consume
an invitation, write a project role, or rewrite a person's existing My Card.
The signed plan operation binds the complete request digest to a
`LifecyclePlanAuthorization` envelope. Each creation ref and each
`update:<index>` has its own exact operation, target and bounded
`ProjectAuthorizationDecision`; a P step's grants cannot enlarge C's or My's.
The planner matches the envelope's complete step list before reading the
catalog and builds each candidate under only its own step's grants, platform
flag and P locator. The caller binds the signed proposal to its transaction.
A successful plan is input to prepare, not permission to commit.

**Moving an agent to a new Card.** When an agent moves from its Card
Y to a new Card X, the project host sends one plan with two updates:
`attach_agent` X under the project Control P, and `revoke_replaced_agent` Y
(the common agent fields, `original_revision: 0` to plan against Y's current
revision, authorized as `project.agent_card.revoke_replaced`). Y's member is
one `revoke` candidate that both clears Y's Control binding and ends it. The
planner accepts it only when Y is an agent or automation Card bound under this
project's P and the same plan attaches a different Card of the same owner
under that P; otherwise it refuses `agent_plan_replacement_invalid` (or the
agent step's usual target and Control refusals). A Y that has already ended
is checked as this agent's Card and then planned as nothing: a retry of the
committed move (X already bound under P, Y ended) answers
`card_plan_already_applied`. Y's credentials end with its Card: the refresh
grant and the bearer guard both read the live Card, and a revoked Card serves
neither.

**An agent's further projects.** An agent that attends several
projects of its owner keeps its own Card for its first project, linked and
unlinked with `attach_agent` and `detach_agent` as above. Each further project
gets a new Card, which the owner approves on their own device (the usual
device authorization). That Card exists for one project only, which it records
in `scope_ref`:

- **Linking.** `attach_scoped_agent` (`project.agent_card.attach_scoped`, with
  `parent` P) binds the new Card under P and stamps P's project as its
  `scope_ref`, in one `attach` candidate.
  - The planner accepts it only when the plan's actor is the Card's owner
    (else `agent_plan_scoped_actor_not_owner`).
  - The Card must be new: unbound, unscoped and never touched by a project
    agent step, whose audit its provenance would carry (else
    `agent_plan_scoped_card_not_new`).
- **Leaving.** `revoke_scoped_agent` (`project.agent_card.revoke_scoped`) clears
  the binding of a Card scoped to this project and ends it, in one `revoke`
  candidate (`agent_plan_scoped_card_scope_mismatch` for any other Card). A
  repeat of a committed unlink answers `card_plan_already_applied`. The Card's
  credentials end at once, not at token expiry: the refresh grant and the
  bearer guard both resolve the caller's live Card, and a revoked Card serves
  neither.
- **Removing an agent from one project.** `remove_agent`
  (`project.agent_card.remove`) is the one step a project host sends. It names
  the agent's Card and the project, never the Card's kind, and the planner
  reads the Card it holds:
  - a Card scoped to this project is planned as `revoke_scoped_agent`, one
    `revoke` candidate;
  - the agent's own unscoped Card is planned as `detach_agent`, one `detach`
    candidate, and stays live for its other projects;
  - a Card scoped to another project is refused,
    `agent_plan_scoped_card_scope_mismatch`.
  
  A person's removal counts a `remove_agent` that ends a Card scoped to the
  project like `revoke_scoped_agent`. The old steps stay for plans already in
  flight. The operator, 18 Dec 2026 20:27Z, on a host that tried the scoped
  revoke and then, refused, the detach: "the only what this operation must
  require is the logged in user. what is teh second way? what is the first
  way?"
- **Never by the other steps.** `attach_agent`, `detach_agent` and
  `revoke_replaced_agent` refuse a scoped Card
  (`agent_plan_scoped_card_step_invalid`): it is linked and ended only by its
  own steps, never merely unlinked or replaced.
- **The record and the gate.** `scope_ref` is opaque to the Hub and written
  only when set, so every unscoped record is unchanged.
  - A scoped Card is an agent or automation Card bound only under the
    application Control its scope names (checked on every record).
  - The caller-writer gate lets only an `attach` stamp it, once, and only on a
    Card that was unbound and never linked by a project
    (`caller_writer_scope_ref_card_not_new`).
  - No write may change or clear it (`caller_writer_scope_ref_changed`).
- **When the owner leaves.** A `remove_person` plan must also end, in the same
  decision, every live agent Card the person owns that is scoped to this
  project. The Hub reads the person's current Cards itself and refuses a plan
  that leaves one out (`card_plan_remove_person_agents_incomplete`). Their
  first project's own Card is unlinked by the host's `detach_agent` and stays
  live. A Card scoped to another project is untouched.

## Editing a managed Card from the Hub

The Hub participant's durable single/group intents store only exact Card
version links, reuse the same candidate at STAGE, and retire after all FINISH
duties succeed. The manifest, compatibility and terminal binding contract is
in [Card version store](card-version-store.md#hub-transaction-intent-links-and-retirement).

While enabled, a Save of a managed Card is not written by the Hub. The Hub
forwards it to the project host that plans that scope, and the host makes it
in its own transaction. The managed Cards are a person Control bound under a
project's Control (`project_person_control_update` for a person), a pending
invitation's Control, a project agent Card, the project's Control (P), and
a person's own project My Card (`update_access` by its owner). A
focused grant on a My Card or an agent Card is forwarded too, and
so is the owner's own whole Save of a project-linked agent Card.

- **What travels.** `{schema: managed-card-edit.v1, actor_subject, project_ref,
  request_id, target: {kind, principal_key, original_revision}, selection}`,
  plus the optional fields described below. The actor is the person the Hub
  authenticated, from the platform session only. `selection` holds only the
  fields the person changed (`resource_grants`, `resource_operations`,
  `named_service_operations`, `account_scope`); the host keeps every other
  field of the revision-fenced original, never an empty default. A Save that
  names no revision refuses before anything is sent. Properties do not travel
  on an ordinary selection edit; the closed owner-settings exception below
  has its own owning codec. The composition and label edits have their own
  bounded fields described below.
- **"Accept update".** When the person ticked "Accept update" for
  catalog rows that changed since the Card accepted them, the body also carries
  `accepted_operations: {resource: [operation, ...]}` (canonical, sorted) and,
  when the editor provides it, `expected_catalog_version`: the catalog the
  person reviewed. The host passes both to the Hub's STAGE beside the
  selection. The Hub applies
  them with the same `next_resource_acceptance` the direct path uses, so the
  committed revision records the accepted rows. An acceptance alone is a real
  edit, and `selection` may then be empty. When `expected_catalog_version` is
  given and is no longer the active catalog, the Hub refuses
  `stage_catalog_moved` and writes nothing; an acceptance sent without it is
  applied to the active catalog. A body without
  an acceptance carries neither field and is byte-identical to before.
- **A person's own My Card.** `target.kind` is `person_my` and
  `principal_key` is the acting person's own `user:` key. Any other person is
  refused by both the Hub (it forwards only its owner's Save) and the host
  (`card_edit_actor_role_denied`). The host makes it a reselect of that
  person's My Card. The Hub keeps refusing every direct authority write to a
  bound My Card, including after a refused forward: there is no direct
  fallback. A My Card Save without a route `request_id` gets one derived from
  the actor, the Card, its expected revision, the selection, the acceptance
  and the reviewed catalog, so a retry after a refusal under a changed catalog
  is a new request.
- **GitHub link/unlink and commit email on My.** These use the same
  signed `managed-card-edit.v1` body with `target.kind: person_my`, the
  authenticated person's own `user:` key, current exact revision, and only
  the closed `selection.properties` patch above. The Hub validates the owner
  account before linking; no OAuth credential enters the Card or forward.
  The project host uses its link-only save coordinator and committed
  membership to authorize the owner, then sends `set_person_properties` to
  STAGE. A semantic no-op is a read with no forward or new revision. Missing
  forwarding/link-only configuration, pending/aborted saves and direct-write
  refusals are named responses, never direct-write fallbacks. The token
  issuer subsequently reads the published My revision: a relink changes its
  account reference and an unlink stops new issuance.
- **How it is sent.** The signed body travels whole under the operation's
  `data` argument, with `user_id` and `fingerprint` given as `null`. The
  platform otherwise fills those two arguments from the signed-in session, and
  the host's exact-body check refuses the extra field
  (`work_managed_card_edit_request_invalid`).
- **How it is signed.** The Hub's admission proof under the caller
  descriptor's authority request signer, with its own protocol
  (`managed-card-edit.v1`) and operation (`project_card_edit`), so it never
  verifies as a plan authorization or an authority answer. The host checks the
  signer, the exact body and a single-use nonce, then decides the person's
  role and Card authority itself.
- **What comes back.** `{ok: true, outcome: {schema: managed-card-edit-outcome.v1,
  request_id, state, transaction_id, card_revision}}`, read from inside the
  operation route's envelope (`{status: ok, project_card_edit: …}`). A refusal
  keeps the host's own code, status and message. The Hub logs the target kind,
  that code and that status. Only `committed` saved
  the edit. `aborted` and `pending` keep the person's draft. A lost answer is
  `managed_card_edit_outcome_unknown`: retrying the same `request_id` with the
  same edit replays the host's one decision; a different edit under that
  `request_id` refuses.
- **Without a forwarder** (no plan scope, or the signer secret unavailable)
  the writer keeps refusing `card_transactions_direct_write_refused`.

**The per-service Reset to Control** is not a Hub operation: it is a button
on the person's own card in the project app, and the project host makes it in
its own transaction. The Hub supplies only the pure, shared
`managed_card_reset.managed_card_reset_display`, so the host computes the
exact shown result with the Hub's own composition and `reset_candidate`.

The editor sends a Card's properties back with every Save: only a copy equal
to the stored person Control may travel with a forwarded edit.

**A project agent Card's Save** (`project_agent_card_update`, once the host
authorized the person) is forwarded the same way with `{kind: agent_card,
access_id, subject_hash, original_revision}` when the stored Card is bound
under a Control. Only its selection travels; a changed label, composition or
properties refuses before anything is sent. The host plans it with
`reselect_agent_card` (`managed_card_selection_plan.py`), which accepts only a
Card bound directly under the scope's project Control, and its display kind is
`agent_card`. The binding alone never decides it: `managed_target_kind`
also requires an agent's own Card (kind agent or automation, an `integration:`
delegate that is not its owner, source oauth or agent), read from the Card the
plan already loaded, so a person's C or My Card, whatever binding row the host
sends, refuses `card_plan_agent_card_target_not_agent` with no extra read and no
write. A role change on an agent Card goes through the same check. `reselect_project_control` plans an edit of the project Control
itself under `project.control.update`.

**Removing a person from the Hub's Cards screen.** While enabled, `project_person_control_revoke`
for a live person (`target_subject`) is forwarded the same way, as the project's removal of that person, with
`{kind: person_removal, principal_key: "user:<person>", original_revision}` and an empty `selection` (no
acceptance travels). `original_revision` is the person's Control revision the Hub reads now; the request id is
derived from the actor, project, person and that revision, so a retry replays the host's one decision. A
retry whose first answer was lost reads the Control after the host's removal revoked it, one revision on. The
removal at the revision read is sent first, as always, also for a member whose Control was revoked some other
way. For that member the planner reads the revoked Control, fenced at the revision sent,
as already applied. The host's one decision ends the membership and revokes My Card only. Control is not revoked again.
With both Cards already revoked the Hub writes no Card and answers the signed `already_applied`, and the host
still ends the membership once. Only if the host refuses it as `removal_target_invalid` and the Control is revoked does the Hub
send the first body again (the revision before, its request id); the host replays that only from the request's
own audit row, else its refusal stands. A re-invited person's later removal, or another admin's, is a new
request id. The
host runs its existing removal for the person the Hub authenticated, in ONE decision: the membership ends and
the person's Control and My Card are revoked. The Hub screen's Remove confirmation is the person's
confirmation, so the host previews and confirms the same proposal in that call; its admin and target rules
are unchanged (an owner or admin removes another non-owner person). STAGE fences the person's Control at
`original_revision`, so a moved Control refuses and nothing is written. Without a forwarder, or for a pending
invitation (`invitation_ref`), the Hub keeps refusing `card_transactions_direct_write_refused`.

**The project access rule.** On the project Control (P) alone, the AND/OR rule
(`composition_mode`) also travels, as an exact, signed top-level field of the body, only when it
differs from P's durable current revision (never the serving projection). The host sends it in its
`reselect_project_control` update, and the planner changes exactly that field of P (any other kind
carrying it is refused `card_plan_update_invalid`). A rule change alone is a real edit; a Save that
changes nothing answers `{ok: true, unchanged: true}` without a write, so an AND sent to an AND P is
not an error. On the project path (`project_control_card_update`) the edit names the person the Hub
authenticated, never P's storage owner. Every body without the field is byte-identical to before.

**Renaming a managed Card.** A Card's `label` is a display field, not authority. On every managed
kind (a person's Control, their My Card, a project agent Card, the project Control P, a pending invitation's
Control) a changed label travels as an exact, signed top-level `label` field of the managed edit, only when it
differs from the stored name; the planner changes exactly that field, so a rename alone is a real edit and
the Card's authority stays byte-identical. Every body without it is unchanged.

**Renewing a managed Card.** A Control (P, C) and a person's My Card never carry an expiry: the Card
model refuses one. Renewing one answers `delegated_access_managed_card_does_not_expire` (409); there is
nothing to renew. A project agent Card renews by its own source: an agent's credential renews itself; an
OAuth client's Card is prolonged through its binding's caller-writer policy, expiry forward only. A
manual bearer bound under a project Control is not reissued: a reissue replaces the Card's credentials,
which the Hub refuses for a bound Card (`card_transactions_direct_write_refused`). Unlink it from the project
first, then reissue it.

**Retiring an agent.** An agent is retired only when it is stopped and in
exactly one project (the operator, 18 Dec 2026 20:42Z). The project host removes it from that project with
`remove_agent`. A Card scoped to the project ends there; the agent's own Card is detached, and its owner then
revokes it with the ordinary `delegated_access_revoke`, which the Hub allows for an unbound Card.

**The owner's Save of their own project-linked agent Card** goes out as
the owner's ordinary `delegated_access_update`. The screen
takes the `project_agent_card_update` path only for another person's agent;
`projectAgentCardUpdateTarget` is null for `via: owner`. `update_access`
therefore forwards it after the P and own-My forwards: when Card transactions
are on and the Card is an agent Card bound under a project Control (not a My
Card and not the P), the project named by the Card's own `control_card`
decides through `ProjectAgentCardAccess.authorize_write`, and the Save goes as
one `agent_card` managed edit with the screen's whole-Save fields. A Save
without a route request id gets a stable one (`agent-card-save:` plus a digest
of actor, Card, the revision read and the selection), so a retried Save
replays the project's one decision. A project admin's `project_agent_card_update`
already forwards on its own; its fallback write (with `_caller_actor_subject`)
is never forwarded a second time.

**A focused grant ("add permission")** is the Cards screen's
`delegated_agent_grant_create` for one newly ticked operation, sent after the
editor's own Save. On the caller's own My Card, or on an agent Card bound under
a project Control, it is forwarded the same way: as `person_my`, or as
`agent_card` once the project host authorized the person for that Card
(`ProjectAgentCardAccess.authorize_write`, the same decision
`project_agent_card_update` asks for). It is sent for that Card's bound project.

- **Selection.** Its `selection` is the Card's whole resulting selection: the
  grant's existing merge (`extend_client_access`, or `create_access` for an
  existing agent Card) applied to the durable current Card. A serving
  projection that is still behind the editor's Save is never the base.
- **Revision.** The request carries `expected_card_revision`, the revision the
  screen last saw. A managed target without it refuses
  `managed_card_edit_revision_required` and sends nothing. Every other Card
  ignores it and keeps its direct write unchanged.
- **The screen's revision chain.** The screen pins the revision from each
  committed write's answer (`pinAfterCommit`): the base Save's
  `managed_card_edit.card_revision`, then each grant's. Each grant is made
  against the revision the previous one left.
- **Invocation mode.** A grant that carries an invocation mode keeps the policy
  order: prepare the policy change, forward the grant, and commit the policy
  only when the project answers `committed`.
  - If the Card committed but the policy commit then failed, the answer is the
    policy failure plus `outcome: card_committed_policy_pending`, `access_id`
    and the Card. Retrying the exact same change replays the project's one
    decision and completes the policy.
  - **Screen recovery** (`focusedGrantRecovery.ts`). The grant thunk keeps a
    policy-pending answer as an object; it is not turned into an error string.
    - The editor moves its pin to that answer's Card revision.
    - It keeps a resume point: the committed base Save's arguments, the grants
      already added, and the pending grant's exact arguments. Those are the
      original invocation change id and the original `expected_card_revision`.
    - Retry Save first replays the pending grant unchanged, before anything
      can change the Card selection its request id is derived from.
    - Then it resends the base Save, but only if that part of the draft
      changed, and adds the operations still missing on the advanced pin.
    - It never relies on a background list refresh for the revision.
- **No direct fallback.** There is no direct write. Without a forwarder, or
   without the project's authorization path, the Hub keeps refusing.

**A pending invitation's Control Save** (`project_person_control_update` with
`invitation_ref`) is forwarded the same way with `{kind: invitation_control,
access_id, subject_hash, original_revision}`; the host plans it with
`reselect_invitation_control` under `project.invitation_control.update`, and
the Card keeps its invitation identity marker. Without a forwarder the writer
loads nothing and keeps refusing.

The project Control's own Save is not forwarded yet; it stays refused while
enabled.

## Disconnecting a connected account

While enabled, a person's disconnect of a connected account is one durable
transaction, and the account is deleted only after its COMMIT:

- **The account is fenced first.** The Hub reads the account's incarnation,
  fences the account for this transaction, and lists the Cards that bind it
  again. A Card that gained the binding meanwhile aborts the disconnect
  (`card_account_binding_changed`, retryable). While the fence stands, a write
  that would add this account to any Card refuses `card_account_reserved`.
- **When Cards bind the account**, each unbound Card is a member of a
  `connection-hub.card-group` with its candidate minus that account, and the
  group carries the `account_delete` effect. A Card bound under a Control
  refuses the whole disconnect: its owner's transaction must change it.
- **When no Card binds it**, the same decision carries the effect alone, as
  the versioned `connection-hub.card-effects` input
  (`cards/card_effects.py`). Its candidate is
  `{"schema": "connection-hub.card-effects.v1", "subject_hash", "effects"}`:
  one owner and 1 to 4 `account_delete` effects, sorted by key, each with an
  empty `access_id`. The projection has `action` `effect`, both revisions 1,
  and no dependencies. An empty input or any other effect kind is refused,
  and a peer's authority can never send it.
- **STAGE** holds the exact incarnation, so a reconnection refuses
  `account_disconnect_pending` until the decision. **COMMIT** deletes only
  that incarnation and pins the outcome. **FINISH** releases the fence only
  after the deletion (or, on ABORT, after the hold is released). A replay
  returns the pinned outcome and never deletes a later reconnection.
- **Account records share one lock**, a Redis key per user and account
  (`RedisAccountLock`, taken by the app and by every bundle through
  `from_connection_hub`). A wait that times out refuses the write
  (`account_lock_timeout`), and a section that overruns its budget is
  interrupted. Each logs one WARNING, `[connection-hub.account-lock]`, with
  the key digest only, so lock contention shows in the logs.

## Issuing an OAuth client's original credentials

While enabled, an authorization-code exchange grants its Card (or changes it)
and issues that Card's credentials under one decision. No credential is usable
before that decision commits and its effects apply. The Hub never receives a
bearer, an authorization code or a PKCE verifier.

1. **`begin_oauth_issuance`** plans the Card that `record_oauth_grant` would
   write, using the same code and the same consent inputs. It stores the plan
   once and begins the decision from it.
   - The plan is in `connection_hub_oauth_issuance_plans`. The first writer wins,
     and every deadline is read from PostgreSQL's clock.
   - A first consent is a one-member `connection-hub.card-group` with action
     `create`. A later consent is the single-Card transaction with action
     `oauth_grant`.
   - The plan carries two `credential_issue` effects, `access` and `refresh`,
     each `{access_id, slot, expires_at, card_revision}`.
   - It returns an `OAuthIssuancePlan`:
     - the transaction and intent digest;
     - the Card, grantor, client, credential issuer and credential subject;
     - the base and planned revisions, the planned revision's expiry and
       content hash;
     - each slot's effect digest;
     - two deadlines: `delivery_deadline`, the earlier of the Card's expiry and
       600 seconds after `begin` (`ISSUANCE_DELIVERY_SECONDS`), and
       `reserved_until`, never later than the decision's own expiry.

   The same original request with the same inputs returns the same plan,
   deadlines included. Other inputs refuse `issuance_replay_changed`.
2. **`reserve_oauth_issuance`** stores one minted credential's SHA-256 digest
   and its non-secret record in `connection_hub_oauth_issuance_reservations`,
   one row per `(transaction, slot)`.
   - Only the plan's `transaction_id` selects. Any other differing field
     refuses `issuance_plan_mismatch`, and every trusted value is copied from
     the stored plan.
   - The record must name the planned Card, issuer, credential subject, grantor
     and client, and carry no secret field.
   - Readers take authority from the record and its credential envelope, so
     both must carry exactly the plan's `operations`, `resource_grants` and
     `resource_operations`. That is the candidate Card's own declared-key
     snapshot, fixed at `begin`. A missing, malformed, wider or concrete-URL
     value refuses `issuance_record_authority_mismatch`.
   - A reservation is in no table a reader looks at.
   - It is refused once the decision is decided or `reserved_until` has
     passed, and a retry never renews either.
3. **`complete_oauth_issuance`** prepares, commits and finishes the decision.
   - Completions of one transaction are serialized across processes and
     machines by a short claim on its plan row. The claim (`completing_owner`,
     `completing_until`) is taken, renewed and released by single committed
     statements, so no database connection is held across the completion's
     own calls.
     - Another live claim answers `pending` at once; a dead holder's claim
       lapses after 60 seconds.
     - The holder renews the claim before COMMIT and before ABORT. A lost
       claim decides nothing.
   - Only a named refusal records ABORT. Any other failure leaves the decision
     undecided for a retry or for recovery.
   - The decision passes through the enlisted caller-writer gate exactly as
     `record_oauth_grant`'s write does.
   - **STAGE** binds each reservation to its effect; a missing one refuses, and
     the decision aborts.
   - **COMMIT** activates each reservation: it inserts the real family and
     generation, or the access binding, under the Card's family lock. It does
     this only while the authoritative Card is exactly the committed revision
     (its content hash), active and unexpired. Otherwise the slot ends
     `superseded` and nothing is created, even when the Card has no family.
   - A token's expiry is its reservation instant plus the minter's lifetime,
     capped by the Card's expiry, so a late activation never extends it.
   - **ABORT** releases every reservation, and a reservation STAGE never bound
     expires at its deadline (`expire_oauth_issuance_reservations`, a
     scheduled sweep).
   - It returns an `OAuthIssuanceResult` naming the same transaction and intent
     digest: `committed` (with the Hub's committed receipt digest) only once
     every slot has applied, `aborted`, or `pending`. On `pending` the caller
     calls again; it never mints again.

**`read_oauth_issuance`** (and `read_oauth_issuance_plan`) return the
outcome (and the plan) as they stand. They are read only: they never prepare,
decide, finish or claim, so a caller recovering an uncertain response can read
before every slot is reserved without aborting the issuance.

**`read_oauth_issuance_plan_by_request`** returns the same plan for a
caller that lost `begin`'s answer before it kept the transaction id. It takes
only the plan's `decision_request_id`, the field-tagged hash of
`(scope, grantor_subject, client_id, original_request_id)` that the caller
keeps before `begin`. It never takes candidate inputs and is equally read only.
No stored plan for that request answers `issuance_plan_unknown`. A plan whose
decision `begin` never bound answers `issuance_plan_unbound`, and nothing can
be reserved or completed for it.

`delivery_deadline` bounds only the recovery of the original response to a
consumed exchange. The authorization code itself lives 60 seconds and is
validated on the first exchange. Keeping the raw bearers in encrypted custody
until that deadline is the SDK's part. So is activating the platform session
only after a committed result.

## A consent in a conversation: the conversation slice effect

A hosted agent's consent given from a conversation changes two things: the
Agent Card (the permission becomes a default for new conversations) and that
conversation's slice (it works in this conversation at once); see
[conversation slices](delegated-cards.md#conversation-slices). Both commit in
the Agent Card edit's one coordinated decision, with the slice change as the
`conversation_slice` effect, so either both apply or neither does. The
consent names its conversation by the turn token it was given in; the slice
gains exactly what the consent added to the Card, including the bridge tools
of a consented named-service operation. Without the transaction machinery the
edit refuses `agent_capability_transaction_unavailable` (503, retryable) and
changes nothing.

- **STAGE** writes a prepared marker beside the slice, checked against the
  slice revision the consent read. A slice that moved meanwhile refuses the
  decision (`card_effect_target_revision_moved`); a slice another undecided
  transaction holds refuses it too (`card_effect_target_busy`).
- **While undecided**, a direct slice write (the conversation picker) waits,
  bounded, and then answers `agent_authority_updating`, retryable. Governed
  calls are not refused: the guard narrows them by the committed slice and
  every prepared one together, so a consent (a widening) takes effect only
  once committed, and an unreadable marker refuses the call
  (`conversation_slice_marker_unreadable`, retryable).
- **COMMIT** writes the prepared slice as the next revision, tagged with the
  transaction's change id, so a replayed COMMIT finds its own revision and
  writes nothing twice.
- **ABORT**, or the recovery cron's presumed abort of an expired undecided
  transaction, removes only this change's marker; the committed slice stays
  as it was.

## Configuration

All of it lives in the Hub's bundle props under `connections.card_transactions`.
Secret values are referenced by secret path; they are never inlined.

```yaml
connections:
  card_transactions:
    enabled: false                     # other applications take part; true only in an approved activation window
    callers:
      <peer service id>:               # the admission proof's service_id, e.g. the project app's
        request_secret_ref: <secret path>     # verifies the peer's admission proof
        receipt_secret_ref: <secret path>     # signs the Hub's answers (may be the same key)
        receipt_signer_id: <Hub signer id>
        audience: project-app@1-0           # the peer's bundle, bound into every answer
        hub_resource: connection-hub@1-0      # the Hub bundle the peer's proof names
        scope_field: project_ref              # intent payload key = request scope
        census_scope_prefix: "work:project:"  # scopes the peer may census-read; absent = none
        authority:
          service_id: <peer authority signer id>
          audience: connection-hub@1-0
          secret_ref: <secret path>           # verifies the peer authority's responses
          request_signer_id: <Hub service id>
          request_secret_ref: <secret path>   # signs the Hub's requests to the authority
          binding:
            bundle_id: project-app@1-0
            operation: project_card_transaction_authority
            response_key: authority
            refusals: {<peer code>: <Hub reason>, ...}
            request_fields: {}               # optional fixed request fields; never the scope_field
```

A caller whose descriptor is malformed, or whose secret is missing or shorter
than 32 bytes, is left out. Its requests are then refused as an unknown caller.

## Sealing write candidates for a compact authority response

The peer-only `card_candidate_set_register` operation accepts the exact
Hub-signed result of the lifecycle planner, its Hub-only attestation, and the
admitted peer's signed registration. Registration binds the project incarnation, business request,
deadline and the digest of the signed plan. It returns the set ID, count and
root under an authenticated reply. The planner still returns a proposal
without writing Card versions. Sealing writes hidden versions only.

A compact decision's `participant_candidate_sets` field names the sealed set.
The authority response uses `card-transaction-authority.v3` and signs that
reference together with the exact frozen intent and participant projection.
The Hub verifies the response, set, Card versions and effects before the
existing PREPARE path adopts the same files. Existing inline decisions use
the v2 reader and signature frame. FINISH uses the authenticated decision and
durable receipts. See [candidate set custody](card-version-store.md#candidate-set-custody).

Registration requires `connections.card_transactions.candidate_registration_enabled`
and the Hub-only `candidate_registration_attestation_secret_ref` in the same
config object. The deployment's key stays in the Hub's secret provider.
It is separate from the keys shared with callers. The planner stays usable
when registration is disabled, which is the default.
Production intent writers continue to write the existing inline form while
both readers are deployed.

## Activation conditions

Before `enabled: true`, every one of these must be true. They are qualification
obligations, not optional checks.

1. **PostgreSQL authority.** The Hub's delegated authority uses PostgreSQL. The
   decision store (`connection_hub_card_decisions`) is created on first
   authenticated use.
2. **The peer's side is live and pinned.** The project app's writer uses the v2
   authority (`{ok, authority}`), its consumer verifies the shared vectors,
   and its census provider and admin check use the ACTIVE catalog and emit
   the `catalog-active` key.
3. **End-to-end test passes.** A commit started by the project app, an abort, a refused
   prepare followed by abort, and crash recovery all succeed through
   `card_transaction_participant` on the deployed Hub.
4. **Unbound Card stores fail closed.** `RoutedDecisionPort` is bound only where
   `card_transaction_coordinator` runs. A Card store built outside it reads a
   Card staged by the project app as `card_transaction_undecided` until the Hub
   finishes it. That is fail closed, not wrong, but it means a reader may see
   "being created / undecided" briefly.
5. **Catalog publication may wait.** While a transaction holds the active
   catalog, a deploy that would publish another version fails with
   `catalog_reserved`, logging the holding transaction ids. Retry after the
   transaction is decided. A crashed publisher's marker is cleared by the
   next publication, or by the recovery cron once the runner lock is stale.
6. **Census completeness and decoding are the caller's.** `card_census_read`
   answers only for the persons named. The initiator takes the person list
   from its own fenced membership census, and a missing person must fail its
   check. An answer is capped at 512 KiB minus 4 KiB: anything larger is a
   signed 413 `card_census_too_large`, and the caller subdivides its persons.
   The caller must decode every person state the Hub signs, tested from the
   Hub's own projection: edge `valid`, `invalid` or `missing`, and chain
   `complete`, `missing`, `in_transaction`, `unavailable` (retry) or
   `invalid` (persistent: that person is not usable).
7. **A Card's own catalog version.** `card-census-read.v2` with its
   `card-census-answer.v2` (the shared helper's `CENSUS_V2` contract) adds
   `catalog_versions`: a sorted, unique list of at most four version names.
   The answer's `result.catalogs` maps each name, on its own, to one of:
   - `{version, content_hash, document}` when a My Card, Control Card or
     chain Card in the same answer was saved with it;
   - `{"state": "unnamed"}` when no Card in this answer names it (a Card was
     re-saved since the caller read it): its document is never returned, the
     rest of the census still arrives, and the caller asks again with the
     Card's current version;
   - `{"state": "same_as_active"}` when it is the active catalog this answer
     already carries in `result.catalog` (`include_catalog`);
   - `{"state": "omitted_too_large"}` when its document would push the answer
     over the 512 KiB bound: documents are kept in request order while they
     fit, and the caller asks for the rest on their own;
   - `null` when the Hub no longer stores it.
   The read reserves and authorizes
   nothing: names are for display, so a caller can name each Card's operations
   from the version it was saved with (operator, 4 Dec 2026: "the descriptions
   of the opertations belong to the version of catalog which was saved along
   with the card when it was saved last time"). v1 is unchanged byte for byte.
8. **Person-owned settings never travel.** The census sends only properties
   classified as authorization in `card_property_classes`. A new property
   key must be classified before it can travel.
9. **Every person is bound under P first** (EMain R2). Create and redemption
   bind C under P is deployed first; then the repair binds every existing
   person and its per-person report shows each one `bound` or
   `already_bound`; only then is this switched on. Until then a census chain
   ends at an unbound C, which the initiator's anchoring check refuses.
10. **Managed project Card writes go through the project's transaction.**
   While enabled, the Hub's direct managed writers refuse finitely, before
   writing anything, with
   `card_transactions_direct_write_refused`, never retryable: status 409 with a
   message from a writer's own guard, or status 403 with no message from the
   shared persist check (`_persist_record`, which covers bound Cards and a
   managed P). A caller keys on the error code, not the status:
   - `project_person_control_create`, `project_person_control_update` and
     `project_person_control_revoke`, for a person and for a pending
     invitation;
   - `project_person_control_bind_project` and
     `project_person_control_bind_invitation`;
   - `project_person_my_card_seed`;
   - `revoke_access` of any Card bound under a Control (a person's My Card,
     a project-bound agent Card);
   - any other write to a Card bound under a Control, before or after the
     write, that creates it, replaces its credentials, moves its expiry back
     or changes an authority field (grants, operations, named services,
     account scope, identity scope, properties, composition, binding, state,
     identity). A prolongation and an edit of display fields still pass, and
     a bound Control's legacy snapshot migration is used in memory only;
   - every direct write of a project's Control Card P: `control_card_create`
     (including starting or repairing an existing P), `control_card_update`
     and the `project_control_card_update` alias, `control_card_revoke`,
     `update_access` and `revoke_access` of P, and attaching or detaching P
     (above or below another Card, `project_control_card_attach` and
     `project_control_card_detach` included). P is the stored application
     Control at the id derived from its project and holder, in a scope a
     configured caller plans (its `plan_scope_prefix`). An application
     Control outside every such scope is unchanged, and reading P stays a
     read.

   These writes are made only by a transaction the project host coordinates:
   it plans with `card_lifecycle_plan`, then prepares and finishes through
   `card_transaction_participant`. A person-Control Save reaches that
   transaction through the managed Card edit forward (above). That coordinated path must be live before
   this is switched on. Until then, enabling refuses these edits.

   **The one exception: the legacy binding repair at bundle load** (P0, 10 Oct 2026). Live, this was
   switched on before rule 8's repair had run, so every person's C still had no binding. The Card-edit
   PLAN (`existing_card_selection_plan._target_identity`, unchanged) then refused every save with
   `card_plan_update_scope_invalid`. `on_bundle_load` now runs
   `legacy_binding_repair.repair_legacy_project_bindings`. For a project with exactly one active root P,
   it binds each active unbound C under that P through `bind_project_control`, then refreshes each active
   My Card's pointer with the repair `ensure()` makes. Only that run sets
   `automation_access.LEGACY_BINDING_REPAIR`; no operation, request or descriptor can. While it is set,
   the Hub allows exactly two things: attaching an unbound C to its own project's root P, and a write to a
   bound Card whose only changed authority field is `control_card`. Both write the binding a new Card
   gets at creation. A My Card is repaired only when its project has exactly one root P and its C is
   bound to that P. Writes stay fenced, it logs counts only, and a failure never blocks the load. A run
   that leaves nothing outstanding writes `legacy-binding-repair.complete.json` beside the Card store;
   every later load reads only that file and no Card. Any skip, refusal or error leaves it unwritten, so
   the next load retries.
11. **Removing v1 waits.** The v1 authority path is removed only after the peer's
   writer switch.

Turning it on, changing secrets or peer ids, and restarting are a coordinated
runtime window, approved by the operator.
## Prepared candidate read

The project app can read the immutable adopted Card versions before its SQL
COMMIT. The signed peer request identifies the exact project incarnation,
business request, set reference, transaction ID, and intent digest. The Hub
checks the adopted manifest and version hashes before sending its signed
answer. The read remains available for in-flight compact decisions if
registration is disabled. FINISH uses its terminal receipts and can retire
the file manifest.
