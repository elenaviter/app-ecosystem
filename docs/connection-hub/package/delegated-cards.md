---
id: connection-hub/package/delegated-cards
title: "Delegated Access Cards: Storage, Rendering, And Enforcement"
summary: "Canonical lifecycle of Connection Hub Cards: credential-backed callers, credentialless Control Cards, live composition and enforcement, and descriptor-drift reconciliation."
status: active
tags: ["sdk", "solutions", "connections", "connection-hub", "delegated-access", "cards", "grants", "mcp", "named-services"]
keywords: ["Delegated by KDCube", "AutomationAccessRecord", "resource_grants", "resource_operations", "application operations", "delegated role", "named_service_operations", "account_scope", "registry_access_id", "card authority", "control card", "My Card", "project identity edge", "effective authority", "descriptor drift", "grant lifecycle", "stable resident identity", "resource_acceptance", "multi-resource card", "card read model", "conversation slice", "turn token", "agent_capability.turn", "deletion epoch", "revoke unticked"]
updated_at: 2026-12-17
see_also:
  - ./delegated-authority-and-admission.md
  - ./oauth-delegated-credential-protocol.md
  - ../testing/end-to-end-acceptance.md
  - https://github.com/kdcube/kdcube/blob/main/app/ai-app/docs/sdk/solutions/connections/connection-hub-solution-README.md
  - https://github.com/kdcube/kdcube/blob/main/app/ai-app/docs/sdk/solutions/connections/delegated-accounts/delegated-accounts-README.md
---
# Delegated Access Cards

A Connection Hub Card is the user-visible form of one server-side
authorization record. A credential-backed caller Card answers:

- which user granted access;
- which agent, connected app, or manual automation received it;
- which KDCube resources, grants, and operations that caller may use;
- which connected provider accounts and claims that caller may use;
- when the grant was created, when it expires, and how it is revoked.

The card is the user's live delegated-authority record, not a cached
illustration of a token. Pointer-backed credentials identify the card, and the
managed guard resolves its current contents on each call. Editing or revoking
the card therefore changes the next call made with an already-issued bearer.
The deployment descriptor, published as the delegated catalog, is the ceiling
around that user decision: every governed call intersects the card with the
active catalog, so a withdrawn capability is denied without editing the card.
Any caller or credentialless Control Card may link one credentialless Card. The link
gives that Card its **control** role. The two Cards compose with `and` by
default or with `or` when the grantor selects it; the active catalog still
bounds the result.

The card is also not a copy of the entire current service catalog. It stores
the user's selected authority. Connection Hub separately reads the live
descriptor and provider catalogs to render choices around that stored
selection.

This page covers every Card owned by Connection Hub: manual automations,
hosted agents, external OAuth/MCP clients, project-person My Cards, and
credentialless Control Cards.
Cards in **Delegated to
KDCube** represent connected provider accounts and use a different storage
lifecycle; see [Delegated Accounts](https://github.com/kdcube/kdcube/blob/main/app/ai-app/docs/sdk/solutions/connections/delegated-accounts/delegated-accounts-README.md)
and [Connection Hub Token Storage](https://github.com/kdcube/kdcube/blob/main/app/ai-app/docs/sdk/solutions/connections/connection-hub-token-storage-README.md).
Connection-edge and authenticator administration cards likewise project their
own stores; they are not delegated-access records.

```text
stored card selection                 current deployment catalogs
  what this user granted                what can be granted now
  resource_grants                       resources and grants
  resource_operations                   protected and application operations
  named_service_operations              namespaces and operations
  account_scope                         connected accounts and claims
  control_card                          optional link to another Card
             \                           /
              +---- Connection Hub -----+
                         |
                         +-- read-only card: stored decision, live labels
                         +-- create/edit form: live choices + stored selection
                         +-- runtime guard: composed Cards AND active catalog
```

## A Person Acting In A Project

A signed-in person's platform session proves who the person is. Project
membership identifies the project in which they are acting. Neither fact alone
authorizes a project operation. Connection Hub represents their relationship as
an inspectable project identity edge with four coordinates:

- the authenticated person's subject;
- the target project reference and project authority subject;
- the project-owned, per-person **Control Card** reference and revision;
- the person-owned **My Card** reference and revision.

The two Cards are positive selections. The upstream Control chooses AND or OR
for each canonical resource; AND is the compatibility default. My Card remains
the person's stored selection, even when a current Control change narrows or
widens effective authority. An AND Control is a ceiling; an OR Control may
contribute its own authority within every ancestor AND ceiling.
The effective decision for one exact resource, operation, and required grant is:

```text
active catalog
  AND current effective Control hierarchy composed with My Card
```

The active catalog is evaluated first as the deployment ceiling. Removing an
operation from the descriptor denies it on the next guarded call, including
calls from old sessions whose Cards still contain the operation. A missing,
revoked, updating, unavailable, stale-revision, wrong-owner, or wrong-project
Card produces a named default-closed denial. The allow or denial carries the
non-secret edge evidence so the caller can inspect who, which project, and
which two Card revisions were evaluated.

Capability requirements and administrative-role configuration accept only
string values in their declared string collections. A mapping, arbitrary
object, or non-string member is invalid input and fails closed by name; it is
never normalized into an empty requirement.

The host derives the person subject from its authenticated session and resolves
both Card references through authoritative Connection Hub storage. A public
caller never supplies a trusted subject, Card authority, revision, or catalog
version. Cross-owner project edges use this dedicated exact-identity evaluator; they do
not relax the same-grantor invariant of ordinary caller-to-Control-Card
composition.

Named denials identify `active_catalog`, `control_card`, `my_card`, or
`project_identity_edge` as the blocking boundary. The per-person Control Card
governs one person's project operations. A **Project Control Card** governs
hosted agents for the project through its descriptor projection and lifecycle.
The administrator lifecycle for the per-person Card is documented under
[Project-held Control Cards for people](#project-held-control-cards-for-people).

## Card Families

All five families use `AutomationAccessRecord`, the same immutable revision
format, and the same lifecycle implementation. Their purpose and credential
retention differ. The four person-or-caller-owned families appear in the
central **Delegated by KDCube** list. A Control Card is opened by exact id from the application
that gave it its control role; a future central listing is a view over the same
records, not another store or migration. A descriptor-controlled agent's
Control Card is an administrator surface. That access boundary is independent
of an ordinary user's right to edit their own Agent Card.

| `source` | Represents | How it is created | Credential material retained in the card record |
| --- | --- | --- | --- |
| `manual` | A script, service, or external automation whose operator copies a bearer. | `delegated_access_create`. | The raw bearer is returned once and is not retained. The record keeps `session_id` and `last_four` for revocation and identification. |
| `agent` | An agent with deterministic identity `kdcube-agent:<app>:<agent>`, usable from a hosted runtime or as an external MCP caller. | Demand-driven consent, or descriptor synchronization for a resident agent whose Card selects from a Control Card. | Every Agent Card retains its reusable access token server-side. The hosted runtime presents it for resident calls; an external instance presents the same Card credential over the network. List views expose non-secret metadata. |
| `oauth` | An external OAuth/MCP client. | Automatically on initial token issuance and every refresh rotation. | Current access- and refresh-token handles are retained server-side so revoke can invalidate both. They are never returned by list. |
| `project-person` | A signed-in person's positive My Card selection for one project identity edge. | Created with the current Control Card selection for both direct membership and invitation binding. Approved migration/project-creation origins may replace the untouched initial selection once. The person may later narrow it within the current project and catalog ceilings. | None. It is durable and person-owned, but the platform session supplies identity; the Card retains no bearer, refresh token, session, or expiry. |
| `control` | A reusable authorization rule linked to one or more caller Cards. | An owner-scoped `control_card_create`, normally initiated by the application that will link it. | None. It has no delegate, bearer, refresh token, session, or expiry. |

An OAuth client and an agent are both delegated callers. Hosted execution keeps
the Agent Card credential under trusted runtime custody, while external
execution places that Card credential with the client. The source field records
how the credential lifecycle is managed under the same authorization model.

A Control Card is the same Card aggregate without credential handles. It uses
the same catalog choices, revisions, current pointer, drift calculation,
editor, update path, and revoke lifecycle. Connection Hub owns it physically
and durably. A descriptor-controlled agent gives the Card an exact application
and agent target. There is one descriptor Control per agent, for every user of
the agent (see [One descriptor Control per agent](#one-descriptor-control-per-agent)).
The application's deployment publishes it; Connection Hub stores the Card. The
descriptor seeds the first Card and defines its maximum authority. An administrator's Save writes one new Card
revision; it does not also write bundle properties. A refused Save leaves both
the Card and descriptor unchanged. The stored Card is the only place an
administrator's narrowing lives: later descriptor synchronization keeps the
saved selection within the current descriptor and catalog ceilings, and an
`agent_capability_control_overrides` entry an older write-through left in
bundle properties neither seeds nor narrows it. Without an administrator edit,
a publication can still adopt changed descriptor defaults.

#### One descriptor Control per agent

The descriptor Control is held by the application, not by a user: it lives
under the synthetic subject `application-authority:<digest>` (the digest of
tenant, project and application), as a project's Cards live under
`project-authority:<digest>`. No request authenticates as that subject. Its
Card id is the deterministic Control id for the agent and that holder. Every
user's Agent Card binds to it with `control_card.holder_subject` set to the
holder; the guard computes both from the binding's `issuer_ref` and refuses a
descriptor binding that names any other holder or id
(`descriptor_control_edge_invalid`). The descriptor's resource families (the
user's own MCP and A2A connectors) admit resources only on that exact edge.

Exactly three writers change it:

| Writer | How | Recorded actor |
| --- | --- | --- |
| The application's deployment | `agent_capability.publish` (local-only), when the app deploys and when a user's sync finds the descriptor revision unpublished; the platform binds the calling app, which must be the descriptor's application. A publication of a revision already stored writes nothing; a concurrent one of the same revision is a no-op. It meets every configured issuer and caller gate. | the application holder |
| A platform administrator | The Card editor and whole-Card Save on the shared Control; the editor names it by `holder_subject`, which the Hub checks against the Control's own `issuer_ref`. **Return to descriptor** takes the same route. | the administrator |
| The Hub, after another application moved the catalog | A re-pin or a re-expansion (below), never a change of the descriptor's evidence. It runs before any Card key, in the reader of the Control, as one Card decision that reserves the active catalog version and re-checks it before the commit. An issuer- or caller-governed Control is never written this way. | the application holder, with `hub_catalog_repin` provenance |

A user's sync, Save or consent never writes the Control's authority: the Hub's
re-pin keeps it as it is, and its re-expansion follows the descriptor's own
`object.action` rule. An administrator's edit therefore reaches every user's
next governed call at once.

**When another application moves the catalog.** A descriptor Control is pinned
to the catalog version it was written under, and any application's deployment
that changes the catalog's content moves the active version. Before it reads
the Control for an owner's Save, a picker selection, a consent, a sync, a
conversation slice or the administrator's editor, the Hub brings it to the
active version:

| The Control | The Hub |
| --- | --- |
| no `object.action` parent, or saved by an administrator (an explicit list) | **re-pins** it: the same authority, validated strictly under the active catalog, written as a new revision with the active `catalog_version`. A descriptor's tools `"*"` stays as it was expanded at publication. |
| an `object.action` parent under the descriptor's defaults | **re-expands** it: every action the active catalog now offers for that namespace joins the standard part (with the door grants and bridge operations the catalog names, as a publication resolves them) and the capability ceiling, in the same revision |
| an entry or action the active catalog no longer offers, a namespace that no longer resolves to one resource, or an issuer- or caller-governed Control | leaves it as it is and refuses retryably with `agent_descriptor_control_needs_publication`; enforcement clamps meanwhile |

The refusal clears itself: the agent application's post-ready ensure, its next
publication or deployment, or the owner's Save publishes the Control again. An
owner's Save (and a picker selection) in the Hub app that meets
`agent_descriptor_control_needs_publication` asks the agent's application to
publish first, once per agent at a time, and saves again; when that publication
narrowed the Control under the owner's choice, the Save answers
`descriptor_control_changed` (409, not retryable) and names in `removed` each
entry the new Control no longer holds (`resource`, `dimension`, `value`). A
sync never asks the application to publish: a sync that finds only the catalog
moved re-pins or re-expands, and otherwise answers
`agent_descriptor_control_not_current`, as before. A sync of the same
descriptor revision whose evidence digest differs only because an
`object.action` parent now resolves to more actions is current when the stored
Control is exactly what that descriptor resolves to under the active catalog.

Each re-pin or re-expansion records `hub_catalog_repin` provenance: the
versions it moved `from` and `to`, the actions it `expanded`, the revision it
wrote and the last catalog version a person or the application wrote
(`acknowledged_catalog_version`). [Drift](#descriptor-and-catalog-drift) keeps
its baseline there, so an addition under an administrator's list stays shown as
newly available after any number of re-pins. A later publication or
administrator Save advances the revision, and the record no longer applies.

**Publications follow the catalog's rule.** The deployment and an on-demand
request publish one at a time under the application's
`descriptor-control-publish` lock on its storage root and re-read the
effective props from the authority inside it, as the active catalog's
publication re-reads its `connections` inside its critical section (see
[Catalog ownership and versioning](#catalog-ownership-and-versioning)): a
publisher that captured an earlier descriptor publishes what is current, not
its own snapshot. A user's sync may also publish when the Hub has no current
descriptor, outside the lock, and only when its descriptor equals the
authority's before and after; if a newer publication lands in between, the
older one stands until a current runtime's next sync, which the Hub refuses as
not current and which publishes again. The Hub does not order descriptor revisions by content;
`descriptor_revision` is a digest and tells only "the same or not". One case
stays open, for the Control and the catalog alike: while an old and a new
version of the application's code run side by side during a rollout, their
code defaults differ, and the last publisher's defaults stand until a current
process publishes again (its next deployment or reload, or an administrator
opening the Control).

**The application publishes first.** Before an administrator opens the shared
Control (`control_card_get`) or saves it (`delegated_access_update`), both with
its `holder_subject`, the Hub asks the platform to publish the agent's current
descriptor, through the publisher the platform binds only for requests routed
to the Hub (`get_current_descriptor_control_publisher()` in the SDK). The agent
comes from the stored Control's `issuer_ref`, never from the request. The call
is made outside any Card key; under one it is refused with
`card_lock_order_violation`. The application publishes as its own deployment
(the application holder is the recorded actor), from its effective props, and
only when it is ready in that process.

| Answer | The read | The Save |
| --- | --- | --- |
| `published` (the Control changed) | shows the new Control and says "The agent's descriptor changed; review the new Control" | refused, `descriptor_control_changed` (409); nothing is written and the editor stays pinned until the Control is reloaded |
| `unchanged`, or `recent` (the same agent was answered within 10 s under the same catalog version; only an open is debounced) | shows the Control | saved |
| `busy` (a deployment is publishing), `unavailable` (the app is not ready here), `not_bound` (the platform has no publisher), `failed`, `refused:<reason>` | shows the stored Control with its revision and the time it was written, and says it may be older than the descriptor | saved against the stored Control, as before |

Each read reports the answer as `descriptor_publication` (`state`, `current`,
`control_changed`, `published_revision`, `published_at`). Concurrent asks for
one agent in a Hub process share one call to the application; across processes
the application's publication lock serializes them, and the later ones answer
`unchanged`. The open then brings the Control to the active catalog as above,
so another application's catalog move shows at once.

An Agent Card write (an owner's Save, a picker selection, a consent) is checked
against the live Control and re-pins the Card to its revision. That revision is
reserved through the Card decision; when the Control moves between the read and
the commit, the attempt aborts and the Hub retries once against the new
Control. A write an issuer or caller gate decided is not retried.

This holds for a Card whose lease lapsed (AWAITING SYNC) too. Such a write
renews the lease through resident issuance, and the issuance first pins the
Card to the live Control it is checked against
(`descriptor_resident_issuance.pinned_to_live_control`). After an administrator
changed the Control, the owner therefore saves an unsynced Card, or changes its
selection, with no agent message in between. Only a binding behind the same
Control moves: a binding ahead of it, or to another Control, is still refused.
When the Control moves again during the Save and the Hub answers
`agent_capability_control_revision_conflict`, the editor sends the Save once
more; if that is refused too it says "The app's settings for this agent changed
while you were editing. Your choices are kept; press Save again.", never the
code.

`descriptor_controls_migrate` (platform administrator) moves a deployment from
the earlier per-user copies: a dry run lists each copy, its owner, whether an
administrator edited it and how it differs from the shared Control, and names
in `shared_to_publish` the agents that have copies but no shared Control yet;
the apply asks each of those agents' applications to publish its shared Control
(as opening the Control does), and rebinds every Agent Card still on its owner's
copy to an existing shared Control and revokes the copy. The copies of an agent
whose shared Control was published in that run are moved by the next dry run
and apply, since the reviewed read did not hold that Control. A runtime upgraded in place can
hold copies without a shared Control because a deployment skips its resource
step for an application whose source and props did not change. An agent whose
application cannot publish (`unavailable`, `busy`, a refusal) keeps its copy;
its report row says why, and a later apply publishes and rebinds it. Copies are listed, never carried over. A Card the
migration misses moves on its owner's next sync.

Each dry-run row also says what the move changes for that owner, field by field
(`changes`): the resources, operations and named-service actions they `gains` and
`loses`, and the names of the properties that differ (never their values). The dry
run carries `report_digest`, a hash of everything the apply acts on (each row, and
the revision of every Control and bound Agent Card). The apply must send it back as
`expected_digest`. The apply reads the Card store once: when that read's digest is
not the reviewed one it refuses with `migration_state_changed` (status 409) and
writes nothing; an apply without the digest is refused with
`migration_digest_required` (status 400). Every write is planned from that same
read and conditioned at commit on what that read recorded:
- a rebind commits only at the Agent Card's revision, and reserves the source
  copy and the shared Control at their reviewed revisions in the same Card
  transaction (prepare refuses with `card_dependency_moved` and fences both until
  the decision); it is not retried against a newer Control;
- a revoke commits only at the copy's reviewed revision and only while no
  unexpired Agent Card is bound to the copy, both checked inside the copy's
  mutation section before the revoked revision commits. A Hub write that binds a
  descriptor Agent Card reserves its Control in its own transaction, which needs
  that section, so none can bind meanwhile.

A Card that changed is left alone and counted (`rebind_skipped_changed`,
`revoke_skipped_changed`, `revoke_skipped_bound`); its Agent Cards stay on the
copy. A copy that appeared is not in the read. Each apply,
refused or not, is logged with the administrator, the digest and the counts.
The Connection Hub page's **Control cards** tab runs the same dry run and apply,
showing each row's changes before Apply is offered.
The maintainer steps for a runtime upgraded in place, before, during and after
the window, are in
[Upgrade a runtime to the shared descriptor Control](../../../products/kdcube/procedures/upgrade-shared-descriptor-control.md).

An expired Agent Card is not rebound: a Card transaction never writes an
expired Card, and renewing it would give an owner who stopped using the agent a
fresh lease. Each row counts `expired_agent_cards` among its
`bound_agent_cards`; the apply leaves those Cards as they are
(`agent_cards_left_expired`) and still revokes the copy when no unexpired Card
is bound to it (`copies_revoked_with_expired_cards`). An expired Card grants
nothing; its owner's next sync renews it onto the shared Control, even though
the copy it names is revoked.

### Credential delivery and resource reach

How a caller receives a credential and how many card resources it can use are
independent properties:

| Card presentation | Credential delivery | Resource reach |
| --- | --- | --- |
| Hosted agent | Kept by the KDCube agent runtime | Multiple resources selected on one card |
| Connected app | OAuth client receives access and refresh tokens | The MCP or API resource through which it connected |
| Connected client | OAuth delivers a credential to a custom external client | Multiple resources selected on one card |
| Issued token | User creates a token and receives its bearer once | Multiple resources selected on one card |

An ordinary MCP client is a connected app. It knows the MCP endpoint it
connected to, so its card editor stays on that endpoint and the account choices
used by it. This is the established OAuth/MCP behavior.

A custom client may declare `kdcube_credential_use=multi_resource` in its
validated public OAuth metadata. The declaration changes only which catalog
the card editor presents. It grants nothing. The authorization endpoint is the
delivery route; after the user saves the card, the same credential can be
presented to any selected resource, where the normal live card, catalog, and
operation checks still run.

Agent and automation credentials represent that whole Card. Their OAuth
profile, access credential, and refresh record carry no entry resource; each
surface resolves its own exact grant from the Card's resource maps. Connector
credentials represent one MCP connection and retain its protected resource in
the profile, token exchange, refresh record, and stable identity.

## Stable Card Identity

Every Card persists an explicit `card_kind`. That field selects the identity
formula; an ID prefix, source label, selected resource, or request route never
selects it. The formulas live in
`connection_hub.delegated_credentials.cards.identity`:

| Card kind | Stable identity | Resource meaning |
| --- | --- | --- |
| `agent` | grantor + client | One hosted-agent profile can hold several compatible resources. |
| `automation` | grantor + client | One issued or OAuth-delivered automation profile can hold several compatible resources. |
| `connector` | grantor + client + entry resource | One external MCP connection represents one entry point. |
| `control` | issuer-owned credentialless coordinate | The issuing application owns its stable reference and lifecycle. |

Tenant and project scope are implied by the Card store. For a hosted agent,
the client is `kdcube-agent:<application>:<agent>`. A manual automation first
mints its client id and then derives the Card id from the grantor and that
client. Two separately registered external clients have different client ids
even when their display labels match.

Selected resources, operations, accounts, and acting scope are Card contents.
They do not change the `access_id`. Agent and automation resources must share
one compatible `identity_scope`; an incompatible addition is refused before a
revision is written. Connector Cards keep their entry resource in the key
because the connection itself is that resource-specific profile.

Create and consent first search all current Card pointers, including revoked
history, for the kind's identity tuple. One matching Card is reused. Multiple
matches are an explicit collision and fail closed; runtime code never merges
their authority. `ResidentCallerProfile` and `stable_card_access_id()` expose
the shared formulas to Projection, OAuth issuance, and Gateway code.

A refresh rotation does not repeat that search. It names the Card its consent
was bound to, and only that Card is read; the search runs only when there is no
such Card or its stored tuple is a different one. A refresh therefore does not
look for a second Card with the same identity; the next consent does, and
refuses it. The cost of an hourly refresh
does not grow with the number of Cards its owner has.

A refresh names a Card that must still be active. When the Card is not, or
cannot be read at that moment, the refresh is refused (`card_not_active`), the
Card stays as it is, and the token route withdraws the access key it had just
made. Only a reviewed consent makes such a Card active again. A Card that was
only unreadable for a moment renews at the next try, with the same key.

Pre-v7 revisions remain readable through bounded compatibility
classification. New revisions require `card_kind`. The reviewed migration
below rewrites retained history to v7 and removes runtime dependence on that
classification.

## Stored Record

### Durable record and live cache

Connection Hub bundle storage is the durable source of truth. Redis is the
TTL-managed live projection of the latest committed card revision:

```text
delegated-cards/v1/
  grantors/<subject_hash>/
    cards/<access_id>/
      revisions/card_revision_2026-08-11-14-32-07-123_00000001_8f21c47a93bd.json
      revisions/card_revision_2026-08-11-15-04-19-881_00000002_b9d06ee7124a.json
      current.json

Redis delegated-access:card:<access_id>
  latest committed live projection, or a short-lived updating/revoked marker

Redis delegated-access:cards-by-grantor:<subject_hash>
  sorted set of access_id -> expiry score for discovery
  credentialless Cards use +inf

Redis delegated-access:cards-epoch
  the Redis run_id whose projection sweep completed (see Redis rollback)

Redis delegated-access:cards-reconcile-lock
  <run_id>|<owner token> while one worker sweeps

delegated-cards/v1/holds/<source>/<subject_hash>.json
  a person whom this source holds now (see A hold on a person)

Redis delegated-access:holds
  "known", and the subject_hash of everybody held
```

The older `delegated-access:automation:<access_id>` and
`delegated-access:automation-by-grantor:<subject_hash>` records are
compatibility mirrors for pre-migration readers. They are not the durable
source or the current serving cache described in this section.

Each immutable revision contains the complete authorization decision,
`card_revision`, `catalog_version`, lifecycle state, timestamps, and non-secret
fingerprints. It never contains raw access tokens, refresh tokens, provider
credentials, or reusable session secrets. Those remain only in their bounded
live stores. The reconstructable Redis card projection likewise contains the
non-secret authority and lifecycle fields. A durable cache restore does not
reconstruct a credential handle; the OAuth, grant, or session owner resolves
that bounded state separately and returns its normal reconnect/reissue denial
when it is gone. `current.json` points to the latest committed revision and
carries its filename, integer `card_revision`, and full content hash.

#### The live record has two packed parts

Every check reads the live Card and the Controls above it. Most of a Card is
what its owner accepted per tool (`resource_acceptance`), and a check does not
decide on that. So the one record of a Card holds two parts, each canonical
JSON, compressed and written as text:

| Field | Holds | Who gets it |
| --- | --- | --- |
| `check` | the Card without `resource_acceptance` | every check |
| `rest` | `resource_acceptance` | only a reader of the whole Card |

Beside them stand only the fields that the Redis scripts read: `kind`,
`card_revision` and `control_id`, the Control above. Both parts are written,
replaced and removed together, because they are one value under one key. It is
no second copy: every check reads it fresh.

- **A check gets a `CheckedCard`,** for the Card and for each Control. Redis
  sends `check` and only says that `rest` is there. A `CheckedCard` is not a
  Card with an empty acceptance: reading `resource_acceptance`, storing it,
  hashing it or turning it into a record raises `CheckedCardIncomplete`. So a
  Card from a check can never be saved back without what its owner accepted.
- **Everyone else reads the whole `CardAuthority`:** saves, the settings and
  consent pages, the drift display, and the gateway for a person's connected
  tools, which stops a tool that changed since its owner accepted it.
- **A damaged record allows nothing:** a part that is missing, a `check` that
  cannot be unpacked whole, or outer fields that say something else. An owner
  of the durable store reads the durable Card. If only the content of `rest`
  is damaged, a check does not see it and goes on, because `rest` gives no
  right; every reader of the whole Card refuses the record.
- **An earlier record,** packed in one part or not packed, is read as before.
  The first check that reads it replaces exactly what it read by the form of
  today and keeps its expiry. Anything written since stays.
- A version of this package from before the two parts takes such a record for a
  damaged one. With the durable store it serves from there, with more reads;
  without it, it answers unavailable. This is the state while replicas of both
  versions run.
- **Going back** to such a version needs one step more, because it cannot
  replace a record of the same revision. Start it, then run
  [`clear_packed_card_records.lua`](../../../products/connection-hub/tools/clear_packed_card_records.lua)
  with `redis-cli --eval`, for each tenant and project, taken from the version
  you leave. Each Card is then read from the durable store once and written in
  the older form.

#### A check that names its operations gets only those

A Card lists every operation its owner selected, often well over a hundred,
and a check asks about one or two. A check that knows them calls
`resolve_live_grant_for` and names them:

```python
grant = await resolve_live_grant_for(redis, operations=["mail.receive"], tenant=..., project=...,
                                     access_id=..., card_store=...)
grant.operations_among(["mail.receive"], resource=RESOURCE)   # the ones it has, and "*" if it has that
```

- **Same Cards, same moment, same decision.** The script reads the same
  records together and searches the named operations in Redis. The same code
  combines them with the Controls. Nothing is kept.
- **It can't be mistaken for a whole Card.** The answer has no list of
  operations and no named services. A question about an operation that was not
  named raises `OperationNotAsked`; it is never a "no".
- **The record gets two more fields,** `who` (what every decision reads) and
  `ops` (the operations of each resource as text a script can search). Every
  write of a Card stores them in the same Redis step as the rest, so the first
  check after a change already gets only the named operations. A record
  written before gets them from the first check that names its operations,
  which replaces exactly what it read and keeps its expiry. Every other reader
  gets what it got before, and an earlier version of this package reads such a
  record as before, so there is nothing to clean on the way back.
- **The whole list is still read** where its length or the named services can
  decide: under an agent's descriptor Control, for a person's own connectors
  (both can limit the number of tools), and for a Card whose selection of named
  services is open-ended or isn't in its own tree.
- **One difference is meant:** named services are not combined. Two Cards whose
  named services don't fit each other are refused by the other functions for
  everything, and by this one not for the named operations.

#### A change is announced

After a Card's projection is committed, revoked, repaired or dropped, the cache
publishes one message on the Redis channel
`<tenant>:<project>:kdcube:delegated-access:changed`:

- `{"access_id": "<id>"}` when one Card changed;
- `{}` when a Control changed, because a Control can stand over many Cards.

The message says that it is worth asking again, never what changed. A host that
holds an open connection for a Card reads the live Card then, and ends the
connection on a refusal. It is sent after the change is readable. Nobody has to
listen, and Redis may lose it, so no decision may depend on hearing it: a guard
still reads the live Card for every request. A failure to publish is logged and
does not fail the change. A read that only refills the cache announces nothing.

**A renewal writes the Card once a day.** An agent gets a new key many times a day. Both keys only name the
Card, and every use of either reads the Card live. So when a refresh changes nothing but the key, and would move
the Card's end by less than 24 hours (or a quarter of the Card's life, when that is shorter), Connection Hub
writes no new Card version and announces nothing: `record_oauth_grant` answers with the Card as it is. The next
refresh past that limit moves the end. This means:

- the Card's end can be up to a day earlier than now plus its full life, never later;
- `last_issued_at` can be up to a day old;
- ending or changing the Card still ends or changes both keys at their next use;
- a Card whose store holds the key itself, and a Card with a write policy of its own, are written every time.

**A renewal is not announced.** When a usable Card only gets a new key and a later
end, it allows what it did before, so there is nothing to read anew. A Card that
had already ended is announced: its new key allows again what it no longer did.

**The same change also goes into a stream,**
`<tenant>:<project>:kdcube:delegated-access:changes`, with these fields:

| Field | Holds |
| --- | --- |
| `card` | the access id of the Card, or empty |
| `control` | the id of the Control, or empty |
| `ended` | `1` when no usable Card is left (revoked, retired together with another, or deleted so that the durable read denies), else `0` |
| `renewed` | `1` on a renewal, absent on every other change. An open connection still asks again |

A change with neither `card` nor `control` may concern any Card of the scope.
**The entry is written by the change's own Redis script,** so a change exists
only with its entry and nothing can come between them. `with_change_entries`
wraps a transition script, and `change_entry_args` gives the arguments it reads
after the script's own; the stream is the script's last key. A value of another
type at the stream's key is removed first, so the entry cannot fail once the
change is made. The stream keeps a change for `CHANGES_KEPT_SECONDS` (600):
Redis trims it by age, never by count, and may keep an entry longer, never
shorter.

A server process that holds connections reads it with an
`AuthorityChangeReader` from `connection_hub.delegated_credentials.change_signal`,
one per scope. The reader keeps only where it stopped, when it last read and
which run of Redis it read from. It starts at the newest change, because a
process that just started holds no connection.

- **`read()`** waits for the changes after the last one, as a `ChangeBatch`.
- **`close_all`** in the batch means a change may have been missed, so every
  connection of the scope closes and signs in again. That is a read after which
  Redis has another run id (it was restarted; a client may reconnect without
  raising, so the run id is compared after every read), and a read more than
  `CHANGES_GAP_SECONDS` (540) after the last one, when the change may have been
  trimmed.
- **`takes_commands()`** is false while the last read is more than
  `CHANGES_STALE_SECONDS` (10) old, or after a Redis error until the next read.
  The connections must not act then; their commands get a retryable answer and
  are never dropped.

#### A hold on a person

An application can hold a person who may not use the deployment now, and lift
the hold when they may again (`hold_grantor` and `lift_grantor` in
`connection_hub.delegated_credentials.cards.holds`). A hold changes no Card and
ends no credential.

- **Who is held:** the grantor of the Card that makes the call. A Card stays
  usable when only the owner of a Control above it is held.
- **What a held Card answers:** `grantor_held`, as unavailability (503), never
  as revoked. The OAuth token route answers `temporarily_unavailable`, so a
  client keeps its login, and it works again after the lift. A credential whose
  time runs out meanwhile still ends.
- **Where it is asked:** in each check of a Card, in the Redis transaction that
  reads the Card, and wherever a Card is loaded to allow a call or to give out
  its access. A caller that names no grantor learns the person from the Card, so
  it asks in one more read. The owner's own list and edits don't ask.
- **Each source holds for itself.** A person is held while any source holds
  them. A lift takes away only its own source's hold.
- **`subjects`** are all forms the person's id has on Cards. The application
  knows them; Connection Hub doesn't join ids.
- **The files are the truth, Redis has a copy.** A hold is written to Redis
  first and then to its file, a lift to the file first. What stops in between
  leaves the person held, and the caller repeats it. The caller keeps a note of
  its own until the call returned: a hold that never reached its file is gone
  with a lost Redis.
- **A set without `known` says nothing about anybody.** Every check then answers
  `card_projection_reconciling`, and the sweep writes the set anew from the
  files (see Redis rollback). This also happens once, at the first start with a
  version that knows holds.
- **Each hold and lift writes a change entry that names no Card,** so a host asks
  again for every open connection and closes those of the held person.
- `card_states` doesn't know holds: its answer allows nothing, and the next call
  is refused.

**Server cost:** per agent per minute nothing; per user nothing; per hold or
lift one or two files, one or two Redis scripts, and one new read for each open
connection of the scope; per check one set lookup within the same round trip.

#### A pass for a connection

`connection_hub.delegated_credentials.access_pass` signs and checks what was
decided for one connection, so that another process can check it by
calculation alone.

- **`sign_pass(key, claims, key_id=…)`** makes a compact ES256 JWS with a P-256
  key. `conn` (the connection), `iat` and `exp` (whole seconds) are required;
  the other claims are the caller's.
- **`verify_pass(token, keys=…, connection_id=…)`** gives the claims back, or
  raises `PassRefused`. Its `code` never repeats what the pass holds:

| Code | When |
| --- | --- |
| `pass_malformed` | not three base64url parts of JSON, or longer than 4,096 characters |
| `pass_header_refused` | the header is anything but `alg` `ES256` and a `kid` |
| `pass_key_unknown` | no P-256 key of that `kid` |
| `pass_signature_invalid` | the signature does not hold for the header and claims |
| `pass_claims_incomplete` | `conn`, `iat` or `exp` missing, of the wrong type, or `exp` not after `iat` |
| `pass_not_yet_valid`, `pass_expired` | outside `iat` to `exp`, with `PASS_SKEW_SECONDS` (5) either way |
| `pass_other_connection` | signed for another connection |

The pass cannot choose its algorithm or its key: there is one algorithm, and
the key comes from the caller's list.

#### One question for many Cards

A host that reports for many resting callers at once has to know which of them
must ask for themselves. `card_states(redis, tenant=…, project=…, marks=…)` in
`connection_hub.delegated_credentials.card_states` answers it. `marks` holds an
access id for each Card, with the mark of the last answer or an empty one. Every
Card and the Controls above it are read at that moment, and only those with news
come back:

| Answer | When | What the caller does |
| --- | --- | --- |
| not in the answer | the whole chain is there, at the revisions of the mark | nothing |
| `changed`, with a new mark | a Card or Control of the chain was edited, or there was no mark | fetches again, on its own Card |
| `ended` | a Card or Control of the chain was withdrawn | its next call is refused, as always |
| `unknown` | a record is missing, being saved, damaged, or of an earlier form | makes one call of its own, soon |

- **The answer allows nothing.** Each call is still checked on its own Card.
  Neither an answer nor a mark may stand in for that check.
- **A missing record is `unknown`, never `ended` and never left out.** An expired
  Card is missing, because its record goes away at its expiry. So is a Card
  withdrawn longer ago than its tombstone lasts, and a valid Card whose record
  was lost. Only the caller's own check can tell them apart, and it restores the
  valid one.
- **Many can be `unknown` at once,** after a Redis that lost its records. Let
  those callers ask one after the other, not all together.
- **`ready` is false** when Redis can't be asked, or restarted and its records
  aren't checked yet. Then nothing is known about any Card. Ask again later, and
  wake nobody for it.
- **A mark is 40 hexadecimal digits** and is kept by whoever asks, never here. A
  mark of another Card, or anything that isn't a mark, counts as none.
- **What it doesn't see:** a caller's credential that ended while the Card stands.
- Redis serves nobody else while the script runs, so one script takes at most
  100 Cards; a longer list is asked in several.

### Resident bearer custody contract

The portable destination contract for a resident Card's reusable bearer keeps
non-secret handle metadata in PostgreSQL and the recoverable bearer in a
host-owned expiring secret store. `ResidentCardSecretService` first reserves a
fresh reference with a PostgreSQL prepared intent, then creates the host-secret
record, and finally consumes that intent in the metadata installation
transaction. The intent contains the access id, Card revision, fingerprint,
envelope creation time, and expiry; bearer material remains exclusively in the
secret store. Resolution verifies the envelope against the access id, Card
revision, fingerprint, and expiry. The service generates a fresh 128-bit opaque
reference for each attempt, and the host create operation atomically refuses a
live collision without overwriting the existing envelope. Changing a bound
Card revision, fingerprint, or expiry requires a fresh reference. If a stale
database snapshot ever names a reference that now contains another envelope,
the binding checks fail closed rather than returning that bearer.

A refused host create moves its prepared intent irreversibly into cleanup and
schedules retry. It does not delete the intent or the colliding host record.
Cleanup keeps verifying the foreign envelope and retains the durable address
until that bounded record expires, after which idempotent deletion can settle
the intent.

Rotation records the outgoing reference durably in the same PostgreSQL
transaction that installs the replacement, and returns that exact cleanup row
to the caller. Cleanup reads and verifies the outgoing envelope, deletes it
from host custody, and only then acknowledges the cleanup row. A
metadata-commit response loss is reconciled through the prepared intent: a
committed installation consumed it atomically, while an uncommitted operation
left it available for verified cleanup. A secret-create response loss likewise
retains the intent and opaque reference. Prepared cleanup reads current
metadata before touching host custody and refuses to delete a current
reference. Once a host binds both ports, PostgreSQL plus its secret provider
form the complete resident-bearer custody boundary, while that host may use
Redis for rebuildable, non-secret Card projections.

Cleanup selection is durable before any host-secret I/O. A prepared intent
moves irreversibly from `installable` to `cleanup`, which prevents a delayed
installer from adopting a reference after deletion starts. New intents receive
a five-minute reconciliation grace; definitive installation failures may claim
their exact intent immediately. Prepared, rotated, and terminal references use
bounded PostgreSQL claims. A failed read, verification, deletion, or
acknowledgement clears the claim, records the reason, and schedules exponential
retry from five seconds up to one hour. Due scans use `FOR UPDATE SKIP LOCKED`,
so one failing row does not block later work. Only the current claim token may
acknowledge or reschedule a row. The three queue tables retain
`cleanup_attempts`, `cleanup_next_attempt_at`, and `cleanup_last_error` as the
durable diagnostic record; claim timestamps show work currently leased without
exposing the claim token through the service result.

Revision filenames follow the same timestamped, content-addressed convention
as catalog versions:

```text
card_revision_<UTC timestamp with milliseconds>_<8-digit card_revision>_<first 12 hash chars>.json
```

The timestamp and hash are mandatory. The zero-padded integer mirrors the
record field used for optimistic concurrency; it supplements rather than
replaces the common versioned-resource naming convention.

Create, edit, and revoke use a per-card shared critical section. Before writing
a new durable revision, the writer replaces the Redis live value with an
updating marker so requests cannot continue under the previous authority. It
then writes and validates the immutable revision, advances `current.json`, and
installs the new Redis projection. A cache miss loads the durable current
revision and repopulates Redis only when the card is active and unexpired. The
conditional Redis installer compares `card_revision`: delayed recovery cannot
overwrite a newer revision, an updating marker, or a revoked tombstone. The
mutation finalizer may replace the marker carrying its own mutation id, or an
ordinary projection whose revision it strictly supersedes — a read-through
refills the key when the marker's residency lapses before the commit completes.
It never displaces another mutation's marker, a revoked tombstone, or an equal
or newer revision.

Expiration deletes a credential-backed Card's Redis projection. The durable
revision remains and `expires_at` prevents cache restoration or use. A
descriptor-synchronized capability Card keeps its bearer under trusted runtime
custody, and its `expires_at` is also an inactivity lease with the same expiry
gate. A Control Card (`source=control`) has neither a bearer nor an expiry, so
its projection remains until an update or revocation replaces it. Revocation
commits a new durable `revoked` revision
before live credential cleanup; it does not delete history. Open is Redis-first:
it reads the live-card projection by `access_id` and computes drift against
Redis-cached `active.json`. List decides membership from durable storage on
every call, because a partially lost index cannot be detected without reading
it; the grantor index accelerates discovery and carries expiry scores, using
`+inf` for expiry-free Control Cards. The index itself has no fixed seven-day expiry; expired
members are pruned by score. Every candidate is resolved through the card
cache/store: one that no longer resolves is pruned, and a durable member the
index lost is re-admitted. A missing projection is rebuilt from durable
`current.json` and the referenced timestamped revision, repopulating active,
unexpired caller Cards and active expiry-free Control Cards. Retention of
card history is an explicit administrative policy separate from authorization
TTL.

The relevant cache lifetimes have different meanings:

| Projection | Lifetime | Cache hit | Expiry or eviction |
| --- | --- | --- | --- |
| Live card | Credential-backed or descriptor-synchronized capability Card: remaining authorization or inactivity lifetime, `expires_at - now`. Expiry-free Control Card: no TTL. | Does not extend authorization. | Read the durable current revision; re-cache an active Card when its lifecycle permits use. |
| Grantor card index | No fixed whole-key TTL; expiring members are scored by `expires_at`, expiry-free Control Cards by `+inf`. | Prune expired members. | Rebuild active members from durable current revisions. |
| Updating/revoked marker | Short descriptor-owned safety or negative-cache TTL. | Deny or return temporary unavailability as appropriate. | Resolve durable current state; never infer authority from marker expiry. |

Redis outage is not a reason to bypass this serving and coordination layer with
process memory. Requests return structured unavailability. Durable-storage
outage blocks cache-miss recovery and every mutation; a governed request whose
validated card and active catalog are already hot in Redis does not perform a
durable read.

### Redis rollback

A Redis that restarts from an older snapshot does not lose Card projections, it
brings back older ones. A missing projection is safe because the reader reads
through to durable state (see "A missing projection" below). An older one is not: a present projection is served without
reading the durable pointer, so a projection one revision behind keeps serving
superseded authority, and a projection from before a revocation keeps a revoked
Card usable. On 2026-09-21 three worker Card projections came back one revision
behind their durable `current.json`, and every reconnect then failed the
mutation fence below.

Two mechanisms close this.

**Each mutation repairs its own Card first.** Inside the critical section, after
the durable expected-revision check and before the updating marker is claimed,
the writer compares the projection with the durable current revision. A `card`
projection or revoked tombstone strictly older than it is replaced with the
durable projection, or deleted when the durable revision is revoked or expired.
The marker fence compares the projection's revision, so after this step the
fence and the durable check read the same revision. Markers and equal or newer
values are never touched.

**Projections are served only after the current Redis run is swept.** Redis
reports a `run_id` that changes on every restart. `cards-epoch` records the
`run_id` whose sweep completed with no failure, and a restore from an older
snapshot brings back an older value or none. Each authority read compares the
epoch and Card key in one transaction on a connection with a proven run ID.
The first epoch-bound transaction on a Redis connection fetches `INFO server`
alongside its reads. Later transactions reuse that run ID only on the same
connection. Reconnect clears the cached ID, and an operation that crosses a
reconnect discards its result. The host must provide a direct Redis connection
whose reconnect follows a backend switch. Redis adapters without a usable
connection pool keep the transaction-level INFO check. Until the epoch
matches the live `run_id`:

| Reader | Behaviour |
| --- | --- |
| A store-owning resolver (Connection Hub requests, the durable-backed guard, OAuth token refresh, Data Bus publish and worker, live sessions) | Runs the sweep itself, then serves. When the sweep cannot complete, or another worker of this run holds the lock, it returns `card_projection_reconciling` as unavailability (503). |
| A reader without the durable store or the grantor (the cache-only guard branch, a live-session record written before it kept the grantor) | Fails closed with `card_projection_reconciling`. It cannot sweep. |
| The agent-grant picker probe | Reads as pending. |

The sweep compares every Card projection of the tenant and project with its
durable `current.json` and repairs the ones behind, as a mutation does. A
projection with no durable Card behind it is deleted, because durable storage is
the source of truth. A revoked tombstone is deleted too: it names no grantor to
find the durable pointer by, one restored from before a re-consent would deny
the active Card, and without it readers go to the durable revision, which
denies a revoked Card. Updating markers are skipped. Before the Cards, the sweep writes the set of held people anew from the
files, because a set from the older snapshot may lack a hold. The epoch is
recorded only when every projection was checked without failure, and only while
the sweeping worker still owns the lock, so an interrupted or failed sweep runs
again.

The lock value carries the `run_id` and an owner token. A lock restored from an
older run is replaced, the owner renews it during a long sweep, and release and
epoch recording compare the owner token, so an owner whose lock expired cannot
delete or record over its successor.

The Connection Hub app's `card-projection-reconcile` cron runs once a minute and
is the guaranteed sweep owner, so readers without the durable store recover
without waiting for a store-owning request. They wait at most about a minute.

Legacy project Control Cards (`delegated-access:control-card:<id>`) live only
in Redis, with no durable revision a rollback could be checked against, so no
path uses them as authority: the live guard, named-service admission, Control
Card attachment and the owner's effective-authority view all resolve Control
Cards from durable revisions only. A Card still bound to a legacy one fails
closed with `control_card_unresolvable`, and the owner view reports it as
unavailable.

**A missing projection.** The sweep repairs the projections that exist; it does
not list durable Cards, so it does not recreate one that is missing. A missing
projection is restored by the reader: every Card lookup that knows the Card's
grantor carries the durable Card store, reads the durable `current.json` and
the revision it names, serves an active and unexpired Card, and restores its
projection. That restoration is the only write, and the lost projection is what
causes it. A reader without the durable store or the grantor cannot tell a
missing projection from a revoked Card, so it answers `card_projection_missing`
as unavailability (503 with `Retry-After` on the OAuth token route), never as
revoked. A revoked tombstone and a revoked or expired durable Card still deny.
Why: on 2026-09-21 the Card identity migration removed every moved Card's
projection, and the OAuth token route and the Data Bus read the absence as
"revoked", so every relay refresh was refused as `invalid_grant`.

A Redis that reports no `run_id` cannot prove its run, so it serves no Card
projection. The epoch and the lock are not durable state: losing either costs
one sweep.

### Record fields

| Field | Meaning | Public list response |
| --- | --- | --- |
| `access_id` | Stable id of this card. It selects authority; it is not the caller's identity. | yes |
| `card_kind` | Persisted identity family: `agent`, `automation`, `connector`, or `control`. It selects the stable-ID formula. | yes |
| `label`, `client_id` | Human name and delegated caller-profile identity. | yes |
| `grantor_subject`, `delegate_subject` | User who granted and integration principal that acts. | yes; list is also owner-scoped to the authenticated grantor. |
| `resource_grants` | Exact selected KDCube claims per resource. | yes |
| `resource_operations` | Exact selected outer API/MCP operation names per resource. This is the operation authority. | yes |
| `operations` | Compatibility union derived from `resource_operations`. It is not an independent authority source. | yes |
| `named_service_operations` | The card's selection: caller Cards may carry catalog-bound `"*"`; Control Cards carry only `{}` or an exact resource -> namespace -> operation map. | yes, verbatim |
| `named_services` | Materialized boundary tree derived from the descriptor and `named_service_operations`. The proc-side bridge consumes it. | no; its expansion surfaces as `effective_named_service_operations` |
| `effective_named_service_operations` | The selection expanded under the catalog version the card was saved against. Derived, never authority. | yes when the card covers any operation |
| `catalog_version`, `card_revision` | The catalog generation this card was last saved against, and its monotonic revision. | yes |
| `account_scope` | Provider -> account -> exact connected-account claims this caller may use. | yes when non-empty |
| `entry_resource` | The protected resource represented by a connector Card. Agent, automation, manual, resident-agent, and control Cards leave it empty because their authority is the Card's resource maps. | yes when non-empty |
| `identity_scope` | Which identity boundary the delegated resource uses. | yes |
| `created_at`, `expires_at`, `last_issued_at` | Lifecycle timestamps. | yes when present |
| `last_four`, `source` | Token fingerprint and card family. | yes |
| `issuer_ref`, `issuer_kind`, `issuer_label`, `manage_url` | Bounded coordinates for the application that created or presents a credentialless Card. They drive ownership UX, not authority. | yes when present |
| `composition_mode` | How this Card contributes when linked as a control: `and` (intersection, the default) or `or` (union). The field has no control effect until a caller Card links it. | yes when present |
| `properties` | Bounded, non-secret, operator-reviewed application policy stored with this Card revision. | yes when present |
| `resource_acceptance` | Per resource: the descriptor authority (`kind` `catalog` or `remote_mcp`, `provider`), the `revision` and `digest` accepted at the last save, the claims seen, and one digest per offered operation. Drift is judged against it, resource by resource. | yes when present |
| `provenance` | Non-secret lineage written by the resident-profile migration: the legacy records folded into this card, when, and any operation dropped because its one-use permit was spent. | yes when present |
| `caller_profile`, `stable_identity` | List-only: the resident profile behind an agent card and whether the card already lives under the profile's stable id. | yes for agent cards |
| `resource_offers` | List-only: owner-visible delegable resources that may join this card, each with `compatible` and a `reason` (`already_on_card`, `identity_scope_incompatible`, `admin_only`). An admin-only row is compatible for any approver it offers grants to; `admin_only` names one that offers this approver none. | yes |
| `control_card` | Optional reference from a credential-backed caller Card to one credentialless Card. The caller Card remains unchanged; live admission resolves the current linked revision and composes both Cards. | yes when present |
| `project_control` | Compatibility name in older list/describe responses for the resolved linked-Control-Card view. New code treats it as a generic Control Card relationship. | yes when a link is present |
| `session_id`, `access_token`, `refresh_token` | Internal credential/revocation handles, according to source. | no |

Every authority and lifecycle field above is copied into the immutable durable
revision except `session_id`, `access_token`, and `refresh_token`. Those three
live only in dedicated TTL-managed stores, separate from the reconstructable
card-authority projection.

`to_public_dict()` removes all token material, `session_id`, and the internal
`named_services` boundary. A public card exposes the selection, never the
provider credential or the materialized enforcement tree.

The selection is retained verbatim, so a refetch preserves the difference
between the four states:

| Stored | Meaning |
| --- | --- |
| `"*"` | Caller Cards only: every named-service operation present in the referenced `catalog_version`. Operations added later are not included. A Control Card never persists this form. |
| `{}` | No named-service operation. |
| exact map | That resource -> namespace -> operation selection. |
| field absent | A record written before this encoding. Its prior set is derived from the materialized boundary. |

Card authority schema `connection_hub.delegated_card_authority.v7` requires
the explicit `card_kind` used by identity selection. V6 adds credentialless
Card coordinates, composition, and properties. V5 adds the
optional `control_card` reference. V4 adds bounded client metadata; v3 stores
outer operations as `resource_operations` and adds `resource_acceptance` and
`provenance`. Older revisions remain readable and the next successful write
uses v6. The resource qualification matters when two protected resources
expose the same operation name: selecting the operation on one resource grants
nothing on the other, and an invocation policy is keyed to the resource as
well. A v1 card with only the flat `operations` field is read with its prior
semantics by projecting that set onto each resource already selected by the
card; a v2 card reads without acceptance, and every resource of it reports
`unknown` per-resource state until the next save stamps it. A pre-resource
OAuth record is projected to
the wildcard resource `"*"`, preserving its former all-matching-resource
interpretation without making the flat union authoritative for new cards.

Connected provider credentials are stored by the delegated-to-KDCube account
system, not in these cards. `account_scope` contains ids and claims only.

Invocation policy is also not a card field. The policy registry is keyed to
the card's `access_id`, exact resource and operation, and optional connected
account. `delegated_access_list` joins current policies into each public item
as `invocation_policies` so the editor can render `Always` or `Once`, but card
revision history remains a record of delegated capability rather than a usage
counter. A manual automation mints a client id and derives its stable Card id
from that client and the grantor.

## What List And Rendering Read

### Configuration vocabulary

The two top-level collections under
`connections.delegated_credentials.oauth` answer different questions:

| Descriptor node | Question it answers | Card effect |
| --- | --- | --- |
| `capabilities[]` | **Which grant tokens exist, and may this signed-in user delegate each one?** Each row defines a `grant`, its display metadata, delegation roles/permissions, and optional connected-account requirements. | The current user's authority is evaluated against these definitions to produce `grant_options`. A capability is primarily vocabulary and a delegation rule; it is not itself an endpoint or callable operation. |
| `resources[]` | **Which protected doors exist, and what may be reached through each door?** Each row defines a resource URL/pattern, its grants, outer tools, optional named-service boundary, identity scope, and admin restriction. | The live resource catalog supplies the selectable doors and the claims, outer tools, namespaces, and inner operations beneath them. Selected claims persist in `resource_grants`. |

`resources[].grants` is the claim ceiling shown for that door. When it is not
written explicitly, the parser derives it from the grants required by the
resource's outer tools and nested named-service operations. Every grant token
used there should have a matching `capabilities[]` definition so Connection
Hub can decide whether the current user may delegate it and provide its label.

For a provider-backed named-service operation, the operation row may name both
the KDCube door grant and the provider claim it needs. Connection Hub presents
those requirements in separate scopes. The door grant is stored in
`resource_grants`; the provider claim is selected on a specific connected
account in `account_scope`. Admission treats that exact account binding as
effective satisfaction of the provider-claim prerequisite, without copying the
provider claim into `resource_grants`. It does not add an operation to
`named_service_operations`; the user selects that operation independently.

`capabilities[].tools` remains a compatibility/fallback source of outer tool
metadata when no resource-specific tool catalog matches; current Connection
Hub descriptors define protected operations under `resources[].tools`.

There are also two different operation layers:

| Layer | Canonical descriptor shape | Example | List/card representation |
| --- | --- | --- | --- |
| Outer surface operation | `resources[].tools.<name>` | `named_services_schema` | The list response calls these `resources[].operations`; the card stores the exact resource -> operation selection in `resource_operations` and returns its flat `operations` union for compatibility. They are API/MCP entry operations at the protected resource. The parser also accepts `operations`, `allowed_tools`, and `actions` as input aliases, but `tools` is the canonical descriptor spelling. |
| Inner named-service operation | `resources[].named_services.namespaces.<namespace>.tools.<tool>.operation`, or the nested `<tool>.operations.<operation>` map | namespace `linkedin`, operation `object.schema` or `object.action.publish_post` | The exact user selection is stored in `named_service_operations`; the derived bridge policy is stored internally in `named_services`. These are the ontologic operations inside the named-services door. |

**Operation groups.** A service declares how a Card editor groups its
operations, beside the operations themselves: `group: <key>` on a
`resources[].tools.<name>` entry, on a named-service tool, or on a nested
named-service operation; and `operation_groups: {<key>: {label, order}}` (a bare
string is the label) on the resource row or on the namespace. Connection Hub
publishes both (`resources[].operations[].group`, `resources[].operation_groups`
sorted by `order`, the same inside `named_services`) and its Card editor shows
the operations under their groups in that order, keeping catalog order inside
a group; an operation with no group goes under "Other", and a service that
declares none keeps its plain list. Grouping is presentation only: `group` and
`operation_groups` are left out of every descriptor digest, so regrouping never
raises catalog drift or suspends a selection. Every client, the service's own
included, gets the grouped view by declaring it, not by building one.

```yaml
resources:
  - resource: project_app
    operation_groups:
      review: {label: Review, order: 10}
      work: {label: Work, order: 20}
    tools:
      review.approve: {label: Approve a review, grants: [work:review], group: review}
      work.report: {label: Report work, grants: [work:observe], group: work}
```

The word `capabilities` can also occur as a named-service tool key, for
example `tools.capabilities.operation: provider.capabilities`. That is merely
an inner callable operation. It is unrelated to the top-level
`oauth.capabilities[]` grant vocabulary.

### Application operations and delegated role

The Card editor also projects the current KDCube bundle catalog as
**Application APIs**. These rows are authority, not descriptive inventory.
The Card stores two independent choices on the wildcard application resource:

```text
resource_grants["*"]       selected delegated platform role
                            used as the default projection, for example
                            kdcube:role:registered

resource_operations["*"]   selected canonical application operations
                            for example
                            urn:kdcube:application-operation:reports%401-0:report.read

properties["kdcube.application_operations"]
                            the same default role plus optional exact-operation
                            role overrides
```

The canonical reference is
`urn:kdcube:application-operation:<application-id>:<operation-id>`, with both
components percent-encoded. Application scope prevents the same alias in two
apps from colliding. KDCube derives a distinct default operation id from an
API's route, HTTP method, and alias. An app may instead declare one explicit
`operation_id` on several transport exposures when they perform the same
governed action. Connection Hub stores the resulting app-scoped reference;
REST, Data Bus, or another adapter does not add its own permission identity.

At runtime, the application declaration and Card both narrow the call:

```text
selected app-scoped operation
  AND exact operation override OR selected default platform role
  AND current application visibility and auth policy
  = effective application call
```

The selected role is the delegate's execution role. The resource descriptor's
role is a maximum, so a single `kdcube:role:super-admin` ceiling admits lower
registered, paid, and privileged projections. It does not add the application
resource to a Card that did not select that resource. A super-admin may choose
`kdcube:role:registered`; the resulting call is registered and does not inherit
the grantor's unselected admin role. One selected operation may override that
default with a stronger role when both the grantor and resource ceiling permit
it. The stronger role exists only for that invocation and cannot raise a
sibling operation.

An explicit selection is marked in Card `properties` so a reviewed empty list
continues to mean no application operations:

```json
{
  "kdcube.application_operations": {
    "schema": "kdcube.application_operations.v2",
    "mode": "selected",
    "default_role": "kdcube:role:registered",
    "operation_roles": {
      "urn:kdcube:application-operation:reports%401-0:report.delete":
        "kdcube:role:super-admin"
    }
  }
}
```

Version 1 marked only the reviewed operation selection and infers one default
from the historical resource grants. Version 2 makes the default and overrides
explicit. Cards created before either marker may already contain an empty
wildcard operation row for another purpose. They keep their previous behavior
until the owner changes an Application API choice. New Cards that include the
wildcard application resource carry version 2 from creation. OAuth consent,
manual Card creation, resident-card updates, Card edits, refresh rotation, and
Control Card creation all preserve it. This explicit migration boundary avoids
turning an old empty row into an accidental deny-all policy during upgrade.

When a pre-marker caller is linked to an exact Control Card with `and`, the
caller's historical platform role remains a ceiling and the Control Card's
reviewed operation list supplies the finite operation set. An empty reviewed
Control Card list therefore grants no application operations. With `or`, two
Cards that both contribute the application resource carry explicit policies so
their operation-to-role mappings can be combined without introducing
unbounded historical authority. An application-policy property on a Card that
does not carry the application resource is metadata only and is omitted from
the effective Card.

### Live-services source fusion

The card editor does not obtain one preassembled "live services" object from
one store. Connection Hub joins configured ceilings, current user authority,
live provider requirements, connected-account state, and any stored card
selection:

```text
CONFIGURED DELEGATION CEILING                         CURRENT USER FACTS
connections.delegated_credentials.oauth
|
+-- capabilities[]                                   signed-in roles/permissions
|     grant + label                                             |
|     delegable_roles/permissions                               v
|     optional connected_accounts -----------> PlatformAuthorityInventoryProvider
|                                                          |
|                                                          +--> grant_options[]
|                                                               grants this user
|                                                               may delegate now
|
+-- resources[] ------------------------------------------> resources[] (doors)
      resource URL/pattern
      label / identity_scope / admin_only
      grants[] -------------------------------------------> claim rows
      tools{} --------------------------------------------> outer operation rows
        named_services_schema                                 |
          grants: [named_services:use]                        +--> card.resource_operations
                                                                 [resource] -> operation[]
                                                                 + flat card.operations union
                                                                   for compatibility
      named_services
        namespaces
          linkedin
            tools
              schema.operation: object.schema --------+
              call.operations:                        |
                object.action.publish_post -----------+--> NamedServiceBoundaryCatalog
                                                            |
                                                            +--> namespace/operation rows
                                                                 |
                                                                 +--> selected exact subset
                                                                      card.named_service_operations
                                                                      card.named_services
                                                                      (derived internal tree)

LIVE NAMED-SERVICE PROVIDER DISCOVERY
provider spec.metadata.connected_accounts ----------------> requirement annotations
  provider_id / connector_app_id / claims                    for descriptor namespaces
  claims_by_operation                                        only; adds no operation
                                                             and grants no authority

DELEGATED-TO-KDCUBE CONFIG + ACCOUNT STORE
provider and connector-app labels -------------------------> account-picker vocabulary
signed-in user's connected account rows -------------------> accounts, status, held claims
                                                                 |
                                                                 +--> selected exact binding
                                                                      card.account_scope

EXISTING CARD items[] --------------------------------------> seeds edit selections
PENDING DEMAND / DEEP LINK ---------------------------------> focuses requested rows only
                                                             (never grants by itself)
```

The namespace and operation tree is descriptor-owned. Specifically,
`NamedServiceBoundaryCatalog` projects only
`resources[].named_services.namespaces`; provider discovery does not invent a
namespace, add an operation, or make an operation callable. It contributes
the live provider's `metadata.connected_accounts` requirements, including
operation-specific provider claims such as `claims_by_operation`, so the UI
can explain which connected account is needed for a selected operation.

Declare each named-service namespace on one protected resource where you can; it
is easier to read. When two resources declare the same namespace, the composed
boundary keeps the operations of both, and the Card's selection says for which
resource each one was chosen. An operation chosen for one resource is refused on
the other. Where both declare the same operation, its policy is the later one.
"Everything" and records without a selection don't distinguish the resources.
A Card saved before this rule can lack an action of the first resource until it
is saved again.

Those provider-account requirements are not impossible to express in configuration. They are
currently provider-owned runtime metadata because they describe what the
registered provider implementation needs, and sourcing them there avoids
copying the same provider contract into every delegated-resource descriptor.
This is distinct from `capabilities[].connected_accounts`, which is a
descriptor-owned mapping from a door grant such as `mail:read` to the provider
claim that satisfies that grant. If provider discovery is unavailable, the
descriptor namespace/operation rows still render, but the account-requirement
guidance is absent; no authority is broadened.

The delegated-to-KDCube catalog then contributes provider and connector-app
labels plus the signed-in user's current account rows, held claims, and
connection status. It powers account selection and connect/reconnect/approve
guidance. Provider credentials never enter the card or its list response.

### Projection into a saved card

At create or edit time, the server combines the selections with the current
catalogs in this order:

```text
selected door + claims
  -> resource exists in current resources[]
  -> every claim belongs to that door
  -> every claim is currently delegable by this user via capabilities[]

selected namespace operations
  -> namespace and operation exist in that door's NamedServiceBoundaryCatalog
  -> operation membership is selected explicitly; neither resource_grants nor
     account_scope imply an operation
  -> KDCube door grants are present in the selected resource claims
  -> provider-backed grants may instead be present on an exact account_scope
     binding identified by the namespace's connected-account requirements;
     they are effective for this operation without being copied into
     resource_grants

selected accounts
  -> normalize explicit provider -> account -> provider-claim binding
  -> live broker later verifies the account and held claim on provider use

successful projection
  -> resource_grants             exact selected door claims
  -> operations                  eligible outer surface tool names
  -> named_service_operations    exact selected inner operations
  -> named_services              narrowed descriptor tree for the bridge
  -> account_scope               exact connected-account binding
```

Resource, grant, and named-operation membership are validated during this
projection. `account_scope` is shape-normalized here; current account
existence and provider-claim possession are enforced by the connected-account
broker when the provider operation is attempted.

The manual create form sends an explicit namespace map for every selected
resource, including `{}` when no named-service operation was checked. Its UI
therefore starts named-service access closed. At the service API level,
omitting `named_service_operations` still has legacy/full-policy semantics;
that distinction, and the current failure to persist explicit-empty durably,
are described under edit semantics below.

`delegated_access_list` is a composite response. Its three top-level parts
come from different sources:

| Response field | Source | Purpose |
| --- | --- | --- |
| `items` | Persisted `AutomationAccessRecord` rows for the authenticated grantor. | What the user already granted. |
| `grant_options` | Live `PlatformAuthorityInventoryProvider` over configured capabilities and the current user's delegable authority. | Claims the user may grant now, with labels and descriptions. |
| `resources` | Live `connections.delegated_credentials.oauth.resources` descriptor parsed by `OAuthDelegatedClientConfig`. | Resources, top-level tools, grants, admin restrictions, and named-service catalogs available now. |

For each resource with a `named_services` block, Connection Hub projects the
current namespace and operation tree through `NamedServiceBoundaryCatalog`.
It enriches namespace rows with connected-account prerequisites from live
named-service provider discovery. The separate delegated-to-KDCube catalog
supplies the user's currently connected accounts and their claims to the
account picker.

This produces two deliberately different views:

### Read-only card

- Doors and access claims come from stored `resource_grants`.
- The Services row comes from stored `named_service_operations`.
- Account bindings come from stored `account_scope`.
- Current catalogs provide friendly labels when a match still exists.
- A missing connected account is displayed as a stale binding; no provider
  token is fetched merely to render the card.

### Create or edit form

- Available resources, claims, namespaces, and operations come from the live
  descriptor-backed catalogs.
- Check states begin from the stored card selection during edit.
- Claim editing unions the card's stored claims with the current resource claim
  catalog, so a removed stored claim remains visible and can be unchecked.
- Named-service operation rows come from the live catalog, ticked from the
  card's coverage (`effective_named_service_operations`) intersected with what
  the catalog still offers. An operation the catalog added after the card was
  saved appears unchecked.
- The picker is offered for every card family.
- Account rows come from current connected accounts. A disconnected account is
  visible in read-only mode but is not seeded into the edit picker.

The direct answer to "where does the Services list come from?" is therefore:

```text
read-only Services row    -> card.effective_named_service_operations (coverage)
create/edit Services rows -> resources[].named_services (live descriptor catalog)
edit check states         -> coverage ∩ what the catalog still offers
provider prerequisites    -> live named-service discovery metadata
account choices           -> live delegated-to-KDCube account catalog
```

## Creation Lifecycle

### Manual automation

```text
authenticated user opens create form
  -> list returns live resources and grant choices
  -> user selects resource grants, namespace operations, and account scope
  -> create validates every selection against current config and authority
  -> selected named-service operations narrow the descriptor policy
  -> bearer and access-grant binding are minted with registry_access_id
  -> card record is stored and indexed
  -> raw bearer is returned once
```

### Hosted agent

```text
agent attempts a governed operation
  -> denial names the deterministic kdcube-agent:<app>:<agent> client, the
     namespace and the operation it was refused
  -> user approves the demand in Connection Hub, with that operation pre-selected
  -> create_access addresses the profile's ONE stable card (grantor + app + agent);
     legacy resource-dependent records fold into it first
  -> approval merges exactly the approved authority; a new resource joins the
     same card
  -> explicit edit uses replace semantics
  -> reusable agent bearer and card are stored server-side
```

A descriptor-controlled resident agent uses the same stable profile Card ID
with a different credential contract. Descriptor synchronization creates a
Card whose `kdcube.agent_capability_selection` property stores the user's
positive default selection and whose linked Control Card stores the
descriptor-owned ceiling and administrator defaults. The hosted runtime keeps
the Agent Card's reusable bearer under trusted runtime custody. Its seven-day
`expires_at` also acts as an inactivity lease for capability projection. Every
agent message synchronizes before projecting tools. While the Card remains
current, an unchanged sync writes nothing. After the lease lapses, the Card
grants nothing; the next message writes a renewed revision under the same
`access_id`, preserves the selected capability base, renews the credential,
and only then projects tools. The owner therefore keeps one legible Card and
selection across revisions without abandoned authority remaining live
forever. The sync reads the shared Control and writes only the user's Agent
Card; it answers `agent_descriptor_control_not_published` or
`agent_descriptor_control_not_current` instead of writing the Control, and the
runtime then publishes that descriptor revision itself (only when its
descriptor equals the props authority's) and syncs once more. A Control is
current only while both its descriptor evidence and the catalog it was
published under match: another application's deployment can change the active
catalog without touching this descriptor, and the next publication of the
unchanged descriptor then re-pins the Control to the active catalog, keeping an
administrator's narrowing within the new ceiling.

Connection Hub persists the Control and Agent Cards, their revisions, links,
leases, and positive selections. KDCube owns the synchronization-field
semantics, default-fill rules, conversation projection, live intersection, and
descriptor write path; see
[Agent Capability Control And Selection](https://github.com/kdcube/kdcube/blob/main/app/ai-app/docs/sdk/solutions/user-settings/capabilities-README.md).

The Card read model applies that contract to the resource picker. A
descriptor-backed Control Card offers only named-service and MCP catalog rows
that the host can serialize back into the descriptor. It omits global aggregate
choices such as **All platform and application APIs**, management-only rows,
and user-owned connector instances. Managed named-service and MCP permissions,
tools, and actions remain in the standard Card resource sections rather than
appearing again as empty KDCube metadata groups.

A linked hosted Agent Card stores the exact standard resources represented by
its own positive selection, bounded by the Control's ceiling. Every
synchronization reconciles those two views as one change: capability metadata
and the `resource_grants`, `resource_operations`, and
`named_service_operations` materialized under the current live Control Card
describe the same choice. The reconciliation replaces only resources managed
by that Control Card. User-connected MCP resources and account bindings remain
on the Agent Card unchanged. The descriptor initializes and caps the Control
Card; the Agent Card reconciles against the Control Card, not directly against
the descriptor.

The synchronization checks each named-service operation of the Agent Card by
the same rule as a Save (see [Projection into a saved card](#projection-into-a-saved-card)):
an operation is backed by its door grants or by provider-backed grants bound on
the Agent Card's own `account_scope`. The descriptor Control Card is
credentialless and has no account binding, so its ceiling is resolved from door
grants only. The two are separate entry points
(`resolve_descriptor_control_ceiling`, `resolve_agent_card_standard_authority`)
over one shared check. The agent entry point takes the Card's binding, `{}`
when it binds no account. The agent's requested selection is resolved before
any Card is loaded, so it uses `{}`; the Card's own binding is applied when the
Card is projected and aligned in the same sync.

#### Named-service actions on a descriptor Control

A descriptor Control holds the named-service actions twice: in its standard
part (`named_service_operations`) and in its capability ceiling
(`kdcube.agent_capability_authority`). Both read the agent's descriptor by the
ceiling rule that KDCube documents for `allowed`
([capabilities README](https://github.com/kdcube/kdcube/blob/main/app/ai-app/docs/sdk/solutions/user-settings/capabilities-README.md#named-service-actions-in-the-ceiling)):
`object.action` stands for every action the active catalog offers for the
namespace, with or without listed actions beside it; listed actions alone are
the ceiling as they stand. The synchronization expands the capability ceiling,
the defaults and the requested selection from the catalog with the same code
as the standard part, so the Card editor, the consent review, the base, the
picker and the next synchronization offer and keep the same actions. The
parent `object.action` stays in the ceiling while the namespace keeps any
action.

An administrator Save on a descriptor Control is an explicit list. It narrows
the standard part and the capability ceiling alike in the same Save, and every
later synchronization bounds the ceiling by the saved standard part. Actions a
service adds after that Save are not included until the administrator selects
them and saves again. Under the descriptor's defaults, an action a service adds
joins the Control as soon as the Hub next reads it (a re-expansion, see
[One descriptor Control per agent](#one-descriptor-control-per-agent)), with no
publication; a user's own selection still does not gain it by itself. The Control editor states which of these applies under
Service actions.

An MCP server with individually declared tool capabilities stores the selected
tools. A server exposed only as one capability selects the operations declared
for that server; it does not become an empty resource merely because no child
tool rows exist in the capability policy. In both forms, a write adds nothing
the live Control Card excludes. An operation the Agent Card already holds stays
when an administrator removes it from the Control: the Control applies at every
governed call, so the operation is refused while it is removed and works again,
in every conversation, once the Control is restored, with no new Save.

**What the picker offers.** The synchronization answer's `authority` and
`states` are the descriptor ceiling as the live Control allows it: an operation
an administrator removed from the Control's standard part reads
`not_allowed`, and KDCube's refusal names the administrator, not the user. Only
what the standard part can express is narrowed this way. An operation the Hub
catalog does not offer for any resource (served outside it, such as
`object.host_file`) stays as the descriptor allows it. The stored ceiling
(`kdcube.agent_capability_authority`) is not rewritten, so restoring the Control
needs no publication. A held choice the picker shows as not permitted is
hidden, not removed: a Save that omits it keeps it, and a Save cannot select it
anew (`agent_capability_selection_outside_control`).

**What the Card does not hold yet.** `states` say only whether the selection
includes a permitted capability (`allowed_selected`, `allowed_unselected`). The
Agent Card may hold a grant its selection leaves out, since a defaults Save
never removes grants. So the answer also carries `card_uncovered`,
`{category: {capability: resource}}`: each permitted named-service operation,
resource operation or MCP tool operation that the Agent Card's own grants do not
cover, with the resource whose Card grant would cover it
(`card_uncovered_capabilities`). Only what the Card's standard part governs is
named; an operation served outside the Hub catalog never is. KDCube's picker
marks these rows "Needs approval" and, after a Save that turned one on, opens
the Agent Card consent for it.

#### Two classes of authority

A hosted Agent Card holds two classes of authority, each with its own bound.
**Application capability** (named services, tools, models, skills, the
application's MCP servers) is bounded by the application's descriptor Control.
**User-owned resources** (the user's custom MCP connectors,
`urn:connection-hub:remote-mcp:<id>`, and connected provider accounts) are
granted only by the user's own Card. They are bounded by the descriptor's
resource-family ceiling (`delegated_resource_families`, selected as
`resource_families` in the capability policy) and its on/off, and in a project
by the project Control's External MCP switch. A Control never contributes one:
every "within the Control" check, the Save's
`agent_capability_selection_outside_control` among them, compares a connector
with its family, never with the Control's grant list, and composition ignores
a connector the Control lists and a descriptor Control's `account_scope`. Two
rules follow, stated here once:

- **The discovery container is never Card authority.** A permitted family
  contributes a container such as **My MCP connectors** (a selection route)
  and the owner's matching exact connector resources. The exact connectors are
  the authority. The editor does not submit the container on a hosted Agent
  Card or on a descriptor Control, and the Hub drops a container row from a
  hosted Agent Card Save before validation, as defence in depth, instead of
  refusing it or admitting it into the Control. A connected app or client
  Card, whose caller enters through the route, keeps the route as its own
  authority row.
- **An application's descriptor Control takes no connected accounts.** Each
  user binds accounts on their own Agent Card. The descriptor Control's
  editor offers no account binding, and a descriptor Control Save that would
  leave a non-empty `account_scope` is refused
  `agent_descriptor_control_account_scope_not_allowed` (400). In that editor
  a declared family's container is shown read-only; its only editable part is
  the family's on/off under **Resource families** in the administrator preset
  (what that switch changes is said next).

Turning a family off gates the user's connectors without deleting them, and
turning it back on returns the same connectors. The gate is the family's
presence in the Control's ceiling and in the Agent Card's own selection
(and a conversation's slice). The administrator preset's **Resource
families** choice writes the Control's defaults, which seed new selections; it
does not narrow a selection an existing Agent Card already holds.

Connector credentials remain owned by the user's Agent Card. Only
a platform administrator may read or mutate the descriptor Control Card;
direct access by an ordinary user is denied without returning its authority
payload.

The descriptor-synchronized app-agent Card editor offers **Reset to Control
defaults** to its holder. The revision-checked action replaces the complete
positive Agent selection with the linked descriptor Control Card's current
defaults intersected with its current ceiling. It also replaces the standard
named-service and managed-MCP authority represented by that selection.
User-connected MCP resources and account scope remain unchanged. New
conversations start from the reset selection; existing conversations retain
their saved positive choices and remain intersected with the live Control Card
at every governed operation. A project app's worker Agent Cards do not offer the
action: their linked Control Card is a ceiling, while their owner grant is the
starting selection. A descriptor-managed hosted Agent Card has a stable
identity, so Connection Hub refuses direct revocation; the reset action
restores its starting selection without destroying that identity.

The owner's Save of a hosted Agent Card in this editor changes its
**defaults**, the selection new conversations and calls outside a
conversation start from, and keeps the permissions already **granted**, so a
conversation that chose a permission keeps it after the owner unticks it. The editor shows the defaults; the permissions existing conversations keep
beyond them are listed apart, so reopening it never ticks a permission the owner
turned off.
**Save and revoke unticked** (`delegated_access_update` with `revoke: true`,
after a confirmation) writes the submitted selection as the grants as well:
every unticked permission is withdrawn from every conversation of that agent
at once. Every other write path (an agent's own Card write, a profile change)
writes exactly what it submits.

### Conversation slices

A hosted agent works in many conversations of one user, and each
conversation may choose its own permissions within the Agent Card. Connection
Hub keeps that choice as the conversation's **slice** and enforces it at the
operation boundary: a governed call made in a conversation is allowed only
within `slice ∩ Agent Card ∩ Control`. A slice only narrows; it never adds
authority the Card and its Control do not give. It holds only what the guard
decides (operations, resources, named-service operations, resource-family
switches), never a credential, an account or a model choice. Slices are
stored beside the Agent Card under the bundle-storage Card root, one
revision file per change; the path uses a digest of the conversation id.
Every slice write (the picker, seeding, a consent's STAGE, COMMIT and ABORT)
runs in the slice's section of the Card mutation lock, key kind `slice`
(`card-version-store.md`, Option R). The section is the innermost one: a
consent's STAGE takes the Card's section and then the slice's, and a Card
section is refused inside a slice section (`card_lock_order_violation`). It
waits 5 s and then refuses `card_mutation_lock_timeout`, retryable. Under
that lock, revision N+1 is claimed by creating `slice_revision_N+1.claim`
exclusively, which is the slice's compare-and-set even where the lock lets
two writers in; the revision is then written to a durable temporary file and
moved onto `slice_revision_N+1.json`. Readers see only `.json` files. A claim
whose revision was never written is taken over by the next write after three
minutes; until then a write or a STAGE expecting that revision is refused,
retryable. The store needs no hard links.

- **Turn token** (`agent_capability.turn`, local only). At turn start the
  runtime names the application, agent, conversation and turn; the signed-in
  user is the host's binding. Connection Hub answers a token bound to (Agent
  Card, conversation, turn). It is not a bearer: a call presents it together
  with the Card bearer. It lives ten minutes, is renewed only for the same
  turn while KDCube reports that turn running, and never past a two-hour cap.
  A call with a token is narrowed by that conversation's slice; a call
  without one (outside any conversation, such as an automation run) by the
  Agent Card's defaults.
- **Named-service checks name the turn by id** (`agent_grant.check`, from the
  host process or relayed from an isolated runtime). There is no Card bearer
  on that path to pair a token with: the caller is the platform-carried actor.
  The call names `conversation_id` and `turn_id`, and on every call Connection
  Hub checks in KDCube's registry that the conversation is the Card grantor's,
  of the agent's application and not being deleted, and that the named turn is
  its live turn; it then narrows by that conversation's slice, seeding a
  missing slice through the same path and checks as the turn start. Naming one
  id without the other is refused (`conversation_turn_incomplete`); a call
  that names no conversation gets the Agent Card's defaults within the
  Control. The audit records the conversation, the turn and
  `conversation_verified: registry`.
- **Seeding.** A slice is created once, from the Agent Card's defaults, never
  from a selection the runtime supplies. The defaults follow the owner's
  selection and keep a held choice the live Control excludes; the Control
  narrows the slice at each call, so a conversation seeded while an
  administrator had removed an operation gets it back once the Control is
  restored. Before
  seeding, Connection Hub checks KDCube's conversation registry once: the
  conversation must belong to the Card's grantor in this application. A new
  Agent Card generation (revoke and create again) seeds again. A conversation
  being deleted does not exist for the registry, so it gets no token and no
  slice.
- **Deletion epoch.** Conversation ids are chosen by the client, so a deleted
  conversation's id can come back. The slice records the conversation's
  deletion epoch at seeding (the start of its latest completed deletion, 0
  when never deleted); the runtime names the current epoch with each token
  request and picker write, and a different epoch seeds the slice again from
  the Card defaults. A request without an epoch uses the slice as it is.
- **Picker** (`agent_capability.conversation`, local only). The conversation picker
  replaces the slice's selection, from the next call; KDCube's capability
  selection is converted within the Control's ceiling, keeping what the Card
  holds, and the live Control applies at each call. A picker write before the
  first turn seeds the slice first. While a Card transaction on the agent is
  undecided the write waits, bounded, and then answers
  `agent_authority_updating` to retry.
- **Consent in a conversation** writes the Agent Card (the new default) and
  that conversation's slice in one Card transaction; the slice change is the
  transaction's `conversation_slice` effect, so both apply or neither does.
  Other existing conversations do not get the permission. The approval names
  the conversation by `conversation_id` (and `conversation_epoch` when the
  link knows it): every consent link a hosted agent's demand produces carries
  the conversation the demand was raised in, taken from the demand's request
  context (a resident gateway call names it in `x-connection-hub-conversation`
  beside its turn token), never from what the UI has open. Before the
  transaction, Connection Hub checks the conversation in KDCube's registry (the
  Card grantor's, of the agent's application; no live turn is needed) and
  seeds its slice if missing. The slice gains what the Card gains: the
  operation, its bridge tools, and the claims. A conversation that no longer
  exists (deleted, being deleted, or created again under the same id since the
  demand) leaves the grant on the Card only and the answer says
  `conversation_slice: {updated: false, reason: consent_conversation_gone}`; a
  conversation of another application refuses the whole consent
  (`consent_conversation_mismatch`) and nothing is written. The registry is
  read for the Card's grantor, so another user's conversation id reads as not
  available too (the same Card-only answer; nothing reaches that user). A
  consent a ReAct subagent asks for names its own child conversation, so it
  reaches the Card and the child, not the parent conversation where the user
  works; until subagents resolve to their parent conversation, the user ticks
  it in the parent conversation's picker. A link without an
  epoch (links built in the runtime do not know it) uses the registry's: a
  conversation created again under the same id between the request and the
  Approve receives the grant.

A slice left behind by a deleted conversation grants nothing beyond its Card
and Control, and a conversation created again under the id never uses it
(the epoch differs).

An administrator's Save submits one revision-checked Control Card update. The
Card records that the administrator edited its selection; from then on a
descriptor refresh only narrows it. **Return to descriptor** on such a Control
is the explicit way back: one revision-checked Control update, through the same
administrator Save, clears the edited mark and marks the accepted descriptor
evidence stale (it stays well formed, so the agent Card transaction that
validates the stored Control keeps passing), and the next publication of the
agent's descriptor (its deployment, or a user's sync that finds the Control not
current) seeds the Control from the current descriptor as for a new Control. An administrator
narrowing treats a user's Agent Card like a descriptor narrowing does: a saved
choice the Control no longer allows stays on the Agent Card as provenance,
grants nothing, and applies again once the Control allows it. The owner
removes such a choice only explicitly: the editor's **Remove from card** on
the row, or unticking the row, sends it in `removed_outside_control`; it
leaves the grants too, even on a plain Save that otherwise keeps what
older conversations were granted, and the claims only that
operation needed go with it (when every kept operation on that resource maps
to its claims in the catalog; if one does not, every held claim the Control
lacks is kept for that resource, as before). A Save while the Control cannot be read is
refused, retryably (`agent_capability_control_unavailable`), rather than read
as a removal. The editor reads `object.action` in a Control by the Hub's one
rule (`object_action_ceiling.selection_matches`; shared test cases in the
widget's `tests/fixtures/object-action-ceiling-cases.json`). The Card read
names those choices (`control_card.outside_control`, with `by` naming the
administrator's list or the descriptor), and the editor lists them under "Not
in this agent's Control". `by` is `administrator` when an administrator saved
the Control, with one exception: a user connector the Card lost that no
resource family the descriptor still declares admits is the descriptor's. A
publication replaces the Control's declared families, an administrator's Save
never does, so the editor says "No longer offered by this app" when the app
withdrew the family. A dropped named-service operation cannot be told apart
this way and stays the administrator's on an edited Control. A refused descriptor synchronization changes no Card;
its code and time are kept per owner and agent (`agent_sync_refusal` on the
Agent Card and the Control read) until the next successful synchronization. Descriptor and
bundle properties stay unchanged; on a later descriptor revision, sync keeps
the saved Card choice within the refreshed descriptor and catalog ceilings.
The linked KDCube capability document remains the source for descriptor-owned
fields and for seeding a Control Card before its first administrator edit.

A capability picker can open the resident Card directly with
`tab=delegated_by_kdcube&access_id=<resident-card-id>`; the Connection Hub
surface resolves and edits that exact Card.

The capability editor preserves the descriptor's hierarchy. Tool groups own
their tools, MCP servers own their tools, named services own their operations,
and resources own their operations. Each parent is a scannable group and each
child shows its declared label and description in that context. The stored
selection remains the same positive category/member policy; grouping is its
owner-facing projection, not another authority representation.

The focused consent view projects that one denied invocation into an
always-expanded review. It keeps four selections separate:

1. the exact outer operation, plus the named-service namespace and operation
   when the request enters that inner subsystem;
2. whether the exact outer operation is allowed once or always;
3. the KDCube door grants required by that operation;
4. the required provider claim on a specific connected account.

The full service catalog remains an optional editor beneath this focused
review. The requested operation and its relevant KDCube grants are selected as
a proposal. The relevant provider is expanded and every matching connected
account is visible. When the denial identifies an exact account and claim, only
that account/claim pair is proposed; a second account is never inferred or
selected. When no account is identified, no new account binding is proposed and
the user chooses the account.

Every checked value names its authority state. `Already granted` means it is in
the current card. `Pending - not granted yet` means the current form proposes
adding it. Pressing `Allow once` or `Allow always` persists the selected
operation, initial invocation policy, door grants, and account binding as one
fail-closed change. An operation demand cannot be submitted while its operation
or a required door/account selection is absent. Provider claims remain
prerequisites only: selecting or already holding one never selects a tool
operation.

### OAuth/MCP client

```text
external client completes OAuth consent
  -> consent submits its contract version, the catalog version it was rendered
     from, and the operation selection
  -> authorization code carries that selection
  -> token endpoint issues access/refresh material
  -> record_oauth_grant writes one card per grantor + client + resource, born
     with the submitted selection and the catalog version
     (with Card transactions enabled, the same Card and its original
     credentials are issued under one decision: begin_oauth_issuance,
     reserve_oauth_issuance, complete_oauth_issuance; see card-transactions.md)
  -> refresh rotation updates token handles, expiry and last_issued_at only
     (written at most once a day: see "A renewal writes the Card once a day")
  -> user edits or revokes the same visible card later
```

A reconnecting dynamic client may receive a new client id. Connection Hub can
supersede a matching older card, carry its account binding forward, and revoke
the old token handles.

### Consent view model

Connection Hub builds one view model per authorize request and hands it to
whichever renderer serves the page — the built-in one or a bundle-hosted
`consent_ui`. A custom renderer changes presentation, never the authorization
contract.

```text
consent_contract.version
catalog_version
platform_grants
tools                       (outer operations)
named_service_operations    (namespace, operation, required claims, held)
connected_accounts
seeded_account_scope
seeded_named_service_operations
request / oauth_request     (client and PKCE metadata)
```

`seeded_named_service_operations` is what the client's card covers today, read
from its materialized boundary — so a wildcard card seeds the expansion it is
pinned to, not the current catalog. Each `named_service_operations` row carries
`held` for the same fact per row. A submission REPLACES the card's selection,
so a renderer that cannot tell a held operation from a newly offered one cannot
offer an informed choice: it would present an empty picker whose quiet
submission removes the whole grant.

#### Descriptor-owned authorization profiles

A resource can declare named first-consent proposals under
`authorization_profiles`. Each profile has a request-only OAuth `scope`, a
human label, and either an explicit operation list or `operations: ["*"]`.
The declaration lives beside the resource's operation catalog:

```yaml
authorization_profiles:
  worker:
    scope: work:profile:worker
    label: Project worker
    kind: agent
    operations: [worker.publish, worker.heartbeat]
  coordinator:
    scope: work:profile:coordinator
    label: Project coordinator
    kind: agent
    operations: ["*"]
```

`kind` is optional: `machine` or `agent`, what the profile is for. The page after a device approval uses it to say what
was connected. It is only a word there: no right depends on it, and it is in no digest, so declaring it changes no Card. Any other word is left out.

The profile scope selects a proposal; it is not Card authority. Connection Hub
expands the profile against that resource's active operation catalog, derives
the operations' real grants, and checks those rows in the editable consent.
The operator may narrow that proposal. A submitted resource, operation, or
grant outside the requested profile is refused, even if a client constructs
the submission without using the consent UI. The resulting Card stores only
the selected catalog operations and their real grants, never the profile
scope.

An explicit operation list is stable when the catalog grows: a new operation
does not enter that profile until the descriptor names it. `operations: ["*"]`
means the resource's whole active operation catalog, so new operations enter
that proposal when the descriptor is published. In both cases the active
catalog remains the runtime ceiling.

The initial selection source is explicit. A first consent with an
authorization profile starts from that profile. A first consent without one
starts from the resources and operations covered by the client's requested
OAuth grants. A re-consent starts from the exact current Card, including a Card
intentionally narrowed to zero operations, and lists new catalog operations
separately and unchecked. Reconnect therefore keeps the existing Card. A
profile is applied again either by a replacement Card or, keeping the Card, by
its grantor with
[`delegated_access_apply_profile`](#re-apply-a-profile-in-place-delegated_access_apply_profile). The
screen states the requested role or grants once in its request summary instead
of maintaining a second, read-only authority list beside the editable one.

Provider-account bindings are a different decision and remain default-closed.
Neither a requested service grant nor a preselected operation chooses one of
the user's accounts or its provider claims. Only explicit account selections
enter `account_scope`.

A renderer returns the contract version it implements alongside its HTML. An
absent or mismatched version is refused with `consent_ui_contract_mismatch`
before the page is shown, so a page that never rendered a dimension cannot
report a choice about it.

The submitted form carries `consent_contract_version`,
`expected_catalog_version`, and the operation selection:

| Submitted | Result |
| --- | --- |
| Every offered operation selected | `"*"`, bound to the catalog version shown on the page. |
| Some operations selected | That exact selection, re-validated against the catalog. |
| None selected | `{}`. The operator explicitly narrowed a first proposal to no named-service access, or removed every held operation during re-consent. Both can be widened later in Connection Hub. |
| `consent_contract_version` absent | No authorization code and no card. |
| `expected_catalog_version` no longer active | `consent_catalog_changed`; authorization restarts rather than reinterpreting the selection. |

The consent card of the Connection Hub page sends the same pin with its
decision, and a moved catalog refuses Approve the same way, with nothing
saved. There the waiting request stays open: the page reads it and the
access-cards list again by itself, shows the current choices with one
sentence saying they changed and have to be looked at again, and its next
Approve names the version it now shows. A selection is never carried over to
a catalog the person did not see.

## Edit Semantics

The card's selected authority is changed in place. No new manual token is
issued, and a pointer-backed caller observes the change on its next request.

Authority is changed by the grantor, under their KDCube identity, wherever the
edit was initiated from. A caller authenticated as the delegate
(`integration:<client>:<grantor>`) is refused with
`delegated_access_requires_grantor`.

### Hosted Agent Card consent review

A hosted demand opens the requesting Agent Card with
`tab=delegated_by_kdcube&pending_agent_grant=1&agent_card_consent=1`.
The request names `agent_client_id`, `resource`, the missing door `claims`,
and, when known, `namespace`, `operation` and `outer_operation`. An SDK
account-binding demand can instead name `account_provider_id`,
`account_claim` and an optional proposed `account_id`, with no door claims.
These are review inputs. The app resolves the owner's current single Card;
an optional `access_id` must match it. An absent, ambiguous or mismatched
Card refuses the request.

The review highlights the requested capability and provider permission at
the Card's account picker. A sole capable account can be proposed; several
eligible accounts require the owner to choose. The current Control ceiling
limits selectable operations. One **Approve** sends the current Card revision,
capability selection and `account_scope` through
`delegated_agent_grant_create` together. There is no second normal Card Save.
An omitted account scope preserves the stored binding; an explicit empty
scope binds no accounts. Current provider capability and Control checks
remain authoritative at commit and use time. A consent merge that adds a named-service
operation also adds the MCP bridge tool the agent calls it with (for example
`named_services_action` for an `object.action.*` operation) when the Card lacks
it and the linked Control allows it. A passive sync never re-creates a bridge
the owner removed, so without this the agent would hold the operation and
nothing to call it with; bridges for operations the request did not name are
left as they are. The Card editor does the same when the owner ticks a
named-service operation whose bridge the draft lacks and the Control allows: it
ticks the bridge and says which operation needs it. The bridge's Once or Every
time choice stays the owner's, as for any added permission.

The review can also add more than the request, within the Control, and only
add: one merge grant per resource touched, chained by revision. A provider
permission no account holds is requested at its provider after a save. See
[More access in the same consent](../frontend/application/README.md#more-access-in-the-same-consent).

Hosted chat demands carry `agent_card_consent: true` and omit the direct
resource-only `grant` shortcut. The served URL and structured scene-open
parameters preserve the same account-only request, including empty door
claims. Provider claims never become door grants merely because they appear
in the banner.

Consent completion uses the resulting Card's `granted_account_scope`, not its
Card id as a provider account id. It publishes `connections.consent.granted`
only when the requested capability and account claim are covered. A named
operation resolves current connected-account requirements; unavailable or
ambiguous requirements leave the demand pending. Explicit account requests
match that exact account. An approval for another account cannot close them.
The event remains passive conversation context and starts no turn.
The turn-start provider-preflight fallback cannot announce Agent Card
completion: provider availability alone proves neither capability nor binding.

An outside-Control refusal keeps code
`agent_capability_selection_outside_control` and adds bounded
`details.outside` catalog coordinates (`resource`, optional `namespace`,
`operation`, `grant`), a total count and truncation flag. The warning log uses
the same coordinates, with no account bodies or credential material.

### Any card: `delegated_access_update`

One source-neutral edit serves all three families. The card keeps its
`access_id` and its credential material — an agent's reusable bearer, an OAuth
client's token handles, a manual card's client-side token — and the new
authority applies on the caller's next request, with no re-mint and no
re-authorization.

`delegated_access_update` validates and rewrites the record with this contract:

| Input | Meaning |
| --- | --- |
| `resource_grants` | Required full replacement. No remaining grant means revoke, not update. |
| `named_service_operations` omitted | Preserve the stored narrowing. |
| `named_service_operations: {}` | Disable all named-service operations for the selected resources. |
| `named_service_operations: "*"` | Caller Cards: select every named-service operation in the current catalog and bind that choice to the saved catalog version. Control Card updates reject this input and require the exact map shown to the operator. |
| `named_service_operations` with content | Replace with that exact resource -> namespace -> operation selection. |
| `account_scope` omitted | Preserve the current account binding. |
| `account_scope: {}` | Bind no provider account; provider-backed use is default-closed. |
| `account_scope` with content | Replace with the exact provider -> account -> claim selection. |
| `label` | Rename without changing omitted dimensions. |
| `accepted_operations` | Per resource, the selected operations whose CHANGED descriptor the grantor reviewed and accepts with this save. Other changed selected operations keep their previous accepted digest; omission accepts nothing. Their execution effect follows [per-resource authority](#per-resource-accepted-state), not omission alone. |

The update recomputes outer operations and the materialized `named_services`
tree from the active catalog available to Connection Hub. For a stored `"*"`,
that materialized tree contains the exact operation set present at Save time;
governed execution can therefore intersect the card with current
`active.json.connections` without loading catalog history.

For credential-backed caller Cards, the persisted
`named_service_operations` field carries the complete policy:

| Stored value | Meaning |
| --- | --- |
| `"*"` | Permit every named-service operation reachable through the card's selected resources in its referenced `catalog_version`. Later additions are not included. |
| `{}` | Permit no named-service operation. |
| Resource/namespace/operation map | Permit exactly the named entries. |

The list response retains both `"*"` and `{}`. New caller records always persist
one of the three forms. Control Cards use the stricter exact-snapshot contract
below and persist only an exact map or `{}`.

Omission means different things per direction:

| Direction | Omitted `named_service_operations` |
| --- | --- |
| create | `{}`. Claims do not select operations; `"*"` is stored only when the user chose every operation the current catalog offers. |
| update | Preserve the card's own policy. A preserved `"*"` is written out as the exact set it already meant, so an unrelated save cannot re-pin it to a newer catalog. |

A **pre-migration card record** is an ordinary card written before
`catalog_version`, `card_revision`, and this encoding were introduced. Its prior
set is derived from the persisted materialized `named_services` boundary; GET
does not mutate it. Where that derivation would change authority silently, the
server reports `migration_confirmation_required` and refuses a save that carries
no explicit selection:

| Condition | Why it is not derivable |
| --- | --- |
| The boundary names no operation. | Deriving yields `{}`, indistinguishable from a deliberate empty selection. |
| The derived set is empty against the active catalog. | The migration would revoke without an operator decision. |
| The card holds more than one named-service resource. | The boundary is stored as one merged tree; per-resource attribution is not recoverable. |

When an existing credential-backed `"*"` card is saved after catalog drift without an explicit
new wildcard choice, the backend expands the wildcard against the saved
catalog version and persists the surviving exact set before advancing
`catalog_version`. An explicitly submitted `"*"` selects all operations shown
from the current catalog and binds that wildcard to the new version.

### Consent demands on agent and external-client Cards

An agent card has a second entrance: the consent demand. It MERGES exactly the
capability that was refused — the namespace and operation the demand names, with
the claims and account binding they need — into the card's existing selection.
The card's own side is frozen into what it already meant before the merge, so a
one-click approval never re-pins a `"*"` to a newer catalog.

The same accumulation applies to an existing external OAuth client Card.
Its focused demand supplies only the new operation; the server unions it with
the stored selection per resource and namespace before resolving the complete
authority. Held operations on other namespaces and resources remain selected.

`delegated_agent_grant_create` merges by default, so separate approved demands
accumulate. With `replace: true` the submitted resource claims replace that
resource's selection; omitted `account_scope` and `named_service_operations`
preserve their stored values, and explicit empty maps clear those dimensions.

When the same request also chooses `once` or `always`, the operation merge and
policy write form one cross-registry transaction. A prepared policy marker
closes invocation first, the card merge runs second, and the policy commits
last. If the final commit is interrupted, calls remain denied until the same
change id is retried. This avoids a visible card grant with an absent or older
usage policy.

#### An agent Card under a project

An agent attending a project has its Card bound under the project's Control
P, and a Save is made by the project's own Card transaction. An agent attending
several projects of its owner has a further Card for each project after its
first, scoped to that project ([card transactions](card-transactions.md),
"An agent's further projects"). Its bound is
split by resource:

- **What the project governs** (the resources P lists) is bounded by the
  project's own authorization, as for any project Card edit.
- **Every other resource** is bounded by the Card owner's own authority.
  The project host cannot know it, so Connection Hub proves it: when the
  owner saves their own agent Card from their own authenticated session, the
  Hub signs a short-lived *grantor proof* holding the owner's platform roles
  and permissions, bound to that Card, its revision, the exact edit and the
  Save's request, and adds it to the edit it forwards. The host relays it
  unchanged and cannot make one. The planner verifies it against the stored
  Card and the exact submitted edit before anything is staged, and checks
  the other resources' grants against it. It states admission-time
  authority: what the owner held when they saved.
- **Without a proof** (an admin's Save, or a deployment that has not set the
  signing secret), adding a grant outside what the project governs is refused
  `card_grantor_inventory_unavailable`. Keeping or removing what the Card
  already carries is not refused. A proof that does not verify, for another
  actor or edit, expired or signed with another key, is refused
  `card_grantor_proof_invalid`.

The signing secret is Connection Hub's own,
`connections.delegated_credentials.grantor_authority_secret` in the Hub's
`bundles.secrets.yaml` (32 bytes or longer); it is never shared with a project
host.

#### A project Control Card Save

A project's own Control P is saved by its project the same way, with the
split by resource made explicit by the project: its Card transaction names
the resources its decision bounds (`governed_resources` on that P edit, its
own service). Those are bounded by the project's authorization; every other
resource on P is bounded by the *saver's* own authority, from a grantor proof
the Hub signs for the person saving P from their own session, whoever stores
P. That proof is typed (`target_kind` `project_control`, an agent Card's is
`agent_card`) and covers the whole P edit, its access rule and switches
included; a proof for one kind never verifies as the other. Without a proof
an addition outside the governed resources is refused
`card_grantor_inventory_unavailable`; keeping or removing what P carries is
not refused. A P edit without `governed_resources` is bounded entirely by the
project's authorization, as before.

The Hub issues a project Control proof only when
`connections.delegated_credentials.control_saver_proof` is `true` (default
off), because a project host that predates it refuses a P Save that carries
one. Turn it on once the project host relays the proof. The proof schema is
`connection_hub.grantor_authority_proof.v2`; a v1 proof still in flight when
the Hub is updated is refused `card_grantor_proof_invalid` for at most one
proof lifetime, and the person saves again. Personal MCP connectors are further reserved to their owner: see
[the External MCP switch](../custom-mcp-connector.md#36-in-a-project-the-external-mcp-switch).

### OAuth card

`extend_client_access` merges a one-click extension or replaces one resource's
claims, and merges or replaces `account_scope`. It resolves authority through
the same path as every other save, so it also rewrites
`named_service_operations`, the materialized boundary, and the catalog stamp.

Re-authorization is not required to change an OAuth card: the edit rewrites the
live card and the existing pointer-backed bearer sees the new authority on its
next call. A refresh rotation updates credential handles, expiry, and
`last_issued_at` only — it neither restores an older operation selection nor
widens one.

#### The client's one door

An MCP client such as Claude Code, Hermes or OpenClaw is configured with one
URL and connects to that protected resource only; it cannot learn another
door exists, let alone call it. The card records that resource as
`entry_resource`, and the editor offers it only what consent at that door
offers: the door's own selection rows (a proxy door's connectors), computed
by `_reachable_through_door` from the same `resource_selection_rows` the
consent screen uses. Every other catalog row comes back in `resource_offers`
with reason `outside_client_door`, and the editor hides those instead of
listing doors the client will never call, naming the door once. A door
without `resource_selection` reaches nothing else. Manual and resident cards
pass no reachable set and keep every delegable door, because their callers
address doors by configuration. The read-only card leads with the entry door,
badged `client door`, and shows the rest as served through it.

The entry door is part of a connector Card's identity (owner, client, kind,
`entry_resource`), not an editable grant, so every save carries it unchanged:
a rename or a changed selection in the editor keeps it. A refresh family
issued by the original exchange records only `resources` and takes its
resource from the Card, so a Card without its door could never refresh again.
A write therefore never removes the door. When the revision a write replaces
held an `entry_resource`, a live connector candidate without one is refused
as `card_identity_entry_resource_missing`. This holds at every durable write:
the ordinary commit (`DelegatedCardService.commit`), a staged transaction
(`transaction_store.stage`) and a Card version member. A Card that is already
without its door (older connector Cards, or Cards an editor Save emptied
before this rule) stays writable by every writer, so refresh, disconnect and
revoke still work on it. A new authorization at its door writes the door back
(`record_oauth_grant`), which repairs it. A revoked candidate is never
refused.

### Re-apply a profile in place: `delegated_access_apply_profile`

The Card lever: one action
gives an agent's Card the coordinator operation set, and one returns it to the
default worker set. Before it, a raise revoked the Card and consented a new
one, which changed the access id and with it the agent's principal.

```text
POST delegated_access_apply_profile
  access_id               the Card
  profile                 a profile name the Card's resource declares (worker, coordinator)
  expected_card_revision  optional precondition, as for delegated_access_update
  resources               optional scope: declared resource selectors that take the profile
```

- **Who:** the Card's grantor, the same ownership `delegated_access_update`
  requires. Only an OAuth Card: any other family is refused with
  `delegated_access_profile_requires_oauth_card`.
- **What it selects:** for each resource on the Card that declares the
  profile, exactly what a first consent with that profile would propose
  against the active catalog: the profile's operations and their real grants.
  `worker` is therefore the declared worker list, never what the Card held
  before a raise. A resource that does not declare the profile keeps its
  selection. When no Card resource declares it, the call is refused with
  `delegated_access_profile_not_declared` and `available_profiles`.
- **Scope:** with `resources`, only the Card resources whose key or
  governing selector is listed take the profile. Every other resource keeps
  its selection, even one that declares a profile of the same name, so one
  service's worker refresh never resets another service's permissions. A
  scope the Card holds none of is refused with
  `delegated_access_profile_resource_not_on_card` (the scope named). An
  empty list is refused with `delegated_access_profile_resource_scope_empty`.
  Without `resources`, every declaring resource takes the profile, as before.
  The project app's worker and coordinator levers always send their own
  resource. `project_agent_card_apply_profile` takes the same field.
- **How it saves:** through `delegated_access_update`, so the precondition,
  catalog pruning and every refusal of an ordinary edit apply. The Card keeps
  its access id and credential, and the change applies on its next call.
- **What it records:** the new revision's `provenance.authorization_profile_audit`
  (`connection_hub.authorization_profile.audit.v1`) names the profile, the
  resources and operations applied, the scope when one was given
  (`resource_scope`), the actor, the request id, the time, the revisions
  before and after, and the operations before and after.

## Multi-Resource Cards

One card carries several resources under one identity. The mutation contract:

| Mutation | Behavior |
| --- | --- |
| Create with several resources | One card; every resource carries its own claims, exact operations, and acceptance. |
| Incremental consent (`delegated_agent_grant_create`, `create_access(client_id=...)`) | Merges exactly one resource/operation into the profile's stable card. A resource the card did not hold is added with its own operations; the other resources are untouched. |
| Ordinary edit (`delegated_access_update`) | Replaces the complete submitted contents. A resource absent from the submission is removed. |
| Removing one resource | The other resources, their invocation policies, the account binding, the credential binding, `access_id`, `created_at`, and provenance stay intact. Policies keyed to the removed resource are left in the policy registry; they grant nothing while the card does not hold the operation. |
| Removing the final resource | Refused (`delegated_access_requires_resource_grants`). Ending a card is a revoke, decided explicitly. The editor offers Revoke instead of Save. |
| Incompatible identity scope | Refused before any write, naming the scopes. No second resident card is created. |
| Re-adding a removed resource or operation | Lands on the same card. A consumed one-use policy for that operation is still consumed: the policy registry is keyed by card, resource, and operation, so a spent permit never comes back to life through a card edit, and a revoked card is not reactivated. |

Equal operation names on different resources remain independent throughout:
`search` on memories and `search` on tasks are two operations, two acceptances,
and two policies.

## Migration Of Resource-Dependent Resident Records

Records written under the earlier resource-dependent agent id are folded into
the profile's stable card. The fold runs before a grant lands on the stable
card (`create_access` with a client id) and can be run on its own through
`AutomationAccessService.migrate_resident_profile`. Its rules are fail-closed:

- candidates are the grantor's own active agent cards with this exact client
  id, excluding the target; no other profile's record can be a candidate;
- source cards must agree on acting identity scope, otherwise
  `identity_scope_conflict` and nothing changes;
- two records holding the same resource must agree on its claims and
  operations, otherwise `resident_profile_migration_conflict`
  (`resource_selection_conflict`) and nothing changes;
- non-empty account bindings must be identical across every record folded,
  including the target; a binding one card made for its resource is not
  extended to another card's resource (`account_scope_conflict`);
- the folded card expires when the earliest of its sources would;
- invocation policies move with their operation: `always` and an unconsumed
  `once` are re-declared on the stable card before the card is written, a
  consumed `once` drops the operation from the folded card so a spent permit
  cannot revive, and a target policy of a different mode is a conflict. Without
  a configured policy service the fold refuses (`invocation_policies_unverifiable`);
- the target card is persisted with a fresh reusable bearer bound to the stable
  id, then the legacy cards are revoked, which invalidates their bearers. The
  legacy resource-specific resolver remains compatible before the fold; the
  unified Gateway runtime uses only the stable exact id and therefore waits for
  migration;
- replay is a no-op: a second pass finds no candidates, and a concurrent
  worker loses the card's revision precondition and skips;
- `provenance.migrated_from` on the stable card names the source records and
  their revisions, `migrated_at` the moment, and `dropped_consumed_once` any
  operation the fold left out. No credential value appears anywhere.

A conflict is reported to the caller with the candidate records and a recovery
action: review those cards in Connection Hub, revoke or edit the ones that
should not carry over, then grant again.

## Control Cards And Effective Authority

A caller or credentialless Control Card may link at most one credentialless Card. Both
are ordinary Connection Hub Cards. The link, not a separate Card type, gives
the credentialless Card its control role:

### A Control that leaves accounts to the caller

Under AND a Control also intersects the caller Card's provider accounts
(`account_scope`) with its own, so a Control that holds no accounts removes
every account. A Control may instead declare that it governs application
capability only:

```json
{"properties": {"account_scope_policy": "caller"}}
```

Under AND such a Control leaves the caller's accounts as they are: they stay
the caller's own choice, still enforced by each selected operation's live
grants. It never adds an account, and OR is unchanged. This is the rule a
descriptor Control already follows (below), as a property any Control may
carry.

- **Per Control.** The policy is a Control's own and is never inherited
  through composition. In a chain, each link applies its own, so a link
  without it still intersects: the application that manages a chain sets it
  on every Control it composes. The project app sets it on a project's Control
  P, a person's project Control C and an invitation's Control.
- **Who sets it.** Only the Control's own transaction writes it: the managing
  application's Card transaction, on a Control it creates (in the creation's
  selection `properties`) or on its own edit of that Control. A direct write
  that sets or changes it is refused
  `account_scope_policy_requires_control_transaction`; keeping or removing it
  is allowed, because removing only narrows.
- **Codec.** The only value is `"caller"`, and only a Control Card carries it
  (`control_card_account_scope_policy_invalid`,
  `account_scope_policy_requires_control_card`).
- **Existing Controls** keep today's intersection until their application sets
  the property through that transaction.

For a descriptor-controlled resident agent, capability composition has one
positive projection. The Control Card contributes the descriptor-owned ceiling
and the resident Agent Card contributes the user's selection. Connection Hub
derives conventional admission properties, including
`kdcube.conversation_targets`, from that effective projection. Those properties
are transport views for established guards, not additional selections and not
independent sources of authority.

The current Control Card is resolved at the governed operation boundary, so a
removed capability stops contributing authority to old and new conversations
without a Card re-mint. KDCube owns the retained-selection, restoration,
default, and conversation-layer semantics; see
[Agent Capability Control And Selection](https://github.com/kdcube/kdcube/blob/main/app/ai-app/docs/sdk/solutions/user-settings/capabilities-README.md).

The complete human acceptance sequence, including a real Slack side effect,
administrator write-through, non-administrator denial, existing-conversation
revocation and restart durability, is in
[Connection Hub And Governed MCP End-To-End Acceptance](../testing/end-to-end-acceptance.md#resident-agent-control-card-agent-card-and-conversation-projection).

```text
presented credential
        |
        v
caller Card -- optional control_card link --> current linked Card
        |                                      |
        +---------- configured AND or OR ------+
                           |
                           v
                     active catalog
                           |
                           v
                  effective caller Card
                           |
                           v
                  requested operation
```

No link means the caller Card is used unchanged. A present link is an explicit
authorization dependency: a missing, unreadable, updating, revoked, or
mismatched linked Card fails closed and is never treated as no link.

On a project chain, a caller's own custom MCP connectors are not folded by AND
or OR: the project Control's External MCP switch decides them, and no Control
contributes one. See
[the External MCP switch](../custom-mcp-connector.md#36-in-a-project-the-external-mcp-switch).

### Current parent hierarchy and service modes

The host-neutral `controls.hierarchy.compose_control_hierarchy` resolves the
entire current parent chain, at most 32 Control dependencies. Its loader receives
exact `(grantor_subject, control_id)` coordinates. The ordinary owner/holder
checks remain; the project-person adapter admits only the exact derived
person/Control identity. A cycle, wrong issuer/holder, missing/revoked parent,
invalid exact snapshot, storage failure, or dependency change during the final
re-read refuses the attempt. It never falls back to an old linked snapshot.

The upstream Control owns `properties.service_composition_modes`, a map from
canonical Card resource IDs to `and` or `or`. An omitted entry uses that
Control's `composition_mode`. Resource grants, outer operations, application
operation policy and named-service namespaces use their resource's mode.
Card-wide account scope, conversation targets and descriptor capability
properties retain the existing Card-wide conjunction; they have no independent
per-resource selector. Do not infer account authority from a resource OR.

Composing a Control with its parent preserves that Control's own downstream
mode map, exact identity, credentialless state and revision. Each upstream
operation applies to the entire downstream subtree. For Controls P and C and
My Card M, the expression is `P op_P (C op_C M)`, using each upstream's mode
for that resource, not `(P op_P C) op_C M`. Thus an ancestor AND caps its
subtree, while an ancestor OR contributes to the complete lower result even
when a lower AND excludes that capability. An unrelated foreign-holder link
or descriptor-controlled agent still refuses OR, including a per-service OR
override of a global AND default.

The result contains the raw immediate `control_card`, the derived current
`effective_control_card`, `effective_card`, and ordered current `dependencies`.
The automation service, live-grant path and signed-in human evaluator consume
this same resolver/composer. Readers and Control edits never rewrite My Card,
normalize its selections or increment its stored revision. An explicit
single-service reset is a separate writer and uses the effective current
Control, not its raw pre-parent selection.

A live-grant check reads the Card and every Control above it once, in one Redis
script that follows the stored links (`read_chain_in_current_run`). All of them
are the state of one moment, so this check needs no second read, and nothing is
kept for the next one: a Card or Control changed, revoked or expired is refused
by the very next check. The script decides nothing. The composer validates every
link, and the durable serving fence still runs for each Card. When a value is
missing, damaged, expired or being changed, the step-by-step path with its final
re-read takes over; it restores what can be restored and names the refusal.

Dependency re-reading is a read-side stale-result check, not an atomic
multi-realm transaction. Business participation, publication barriers and
all-writer fencing remain the hosting application's separate integration.

`and` intersects resource grants, outer operations, named-service operations,
connected accounts, and account claims. `or` unions the two Card selections.
The active catalog is applied after either composition, so an option removed
by the deployment cannot be restored by either Card. The default is `and`.
Both Cards must use the same `identity_scope`, preserving the ordinary Card
invariant that all effective resources act through one identity boundary. A
mismatch is refused when the link is created and fails closed if a later Card
revision introduces it.

The linked Card has no credential and cannot be presented to a service. It has
no expiry. It stops contributing only when the owner revokes it or removes the
link. Unlinking restores the unchanged caller Card; it never resurrects a
caller Card that was already revoked.

Control Card choices come from the current catalog, but the saved authority is
an **exact snapshot**. On first creation, **Select all** means enumerate every
entry selected from that active catalog generation. It never means "this entry
and everything published under it later." The immutable revision stores those
exact values and the basis `catalog_version`; it stores no authority wildcard
in `resource_grants`, `resource_operations`, `named_service_operations`, or
`account_scope`. The wildcard application resource key `"*"` remains its
stable resource identifier, while its role and operation lists are exact and
its `kdcube.application_operations` policy is explicitly default-closed.

The Card records this contract in bounded properties:

```json
{
  "connection_hub.control_snapshot": {
    "schema": "connection_hub.control_snapshot.v1",
    "mode": "exact",
    "state": "exact",
    "basis_catalog_version": "delegated_catalog_<timestamp>_<hash>",
    "origin": "created"
  }
}
```

A caller Card may supply the initially checked values at creation, including
authority-defining bounded properties such as the application-operation policy
marker. Explicit values supplied by the issuing application override equal
seed-property keys. The seed is not retained as a maximum, but the exact
selection created from it is the Control Card's first catalog snapshot. Later
saves may select any option the current catalog and grantor allow and write a
new exact revision with the current catalog as its basis.

Resources and operations published after the basis version are listed as
newly available with `selected: false`. They remain outside the Control Card
until the owner selects them and saves. Selecting every currently displayed
entry performs one bounded inclusion for that catalog generation; it does not
install a future wildcard. The editor shows **Exact catalog snapshot**, the
basis and current versions, catalog drift, and any unresolved migration
dimension, so an exact all-selected state is visibly different from a legacy
open-ended state.

Runtime composition first verifies the exact marker and rejects every
authority wildcard. AND and OR preview applies the same check and produces an
empty effective authority for an unmarked or wildcard control. This keeps the
preview and the admission decision on the same stored sets.

### Project-held Control Cards for people

A project may hold one Control Card for each person whose project access it
governs. The Card lives in a deterministic project authority partition, while
its bounded `connection_hub.project_person_control` property names the exact
`project_ref`, target platform subject, and project authority subject. Its Card
id is deterministic from project plus target. The target person is therefore
an explicit subject of the rule, not the Card's owner and not a storage key.

The lifecycle is exposed through `project_person_control_create`,
`project_person_control_get`, `project_person_control_update`, and
`project_person_control_revoke`. Those operations accept either live-person
coordinates or pre-membership invitation coordinates. Connection Hub takes the
actor from the authenticated platform session. The request's project and target
identify the Card being managed; they grant nothing. Every operation asks an async
`ProjectAuthorizationPort` for a decision bound to that exact actor, project,
target, operation, and host request id. A missing port, a missing policy answer,
a malformed or mismatched decision, and a named denial all fail closed.
Connection Hub never reads an application's membership store or infers project
authority from platform roles.

`project_person_controls_get` reads several live people's Cards in one request:
`project_ref` plus `target_subjects`, at most 200. Each person is authorized
and answered exactly as `project_person_control_get` answers them, in
`people[]` in the order asked, and a refusal stays that person's. What does
not depend on the person is read once for the whole answer: the viewer's
authority, each membership, the active catalog, and each catalog version a Card
was saved with (`catalog/shared_reads.py`). So every Card of one answer is shown
against the same catalog, and a read of one person and of ten makes the same
catalog reads. These answers live only in the request's context and end with it;
nothing is kept between requests.

The standard resolver-backed port asks an application-owned membership
operation for typed evidence for the actor and target. The Connection Hub
descriptor names who it asks, by name, in its `authorities` block:
`membership` (roles in a scope, plus the `administrative_roles` that may
administer per-person Control Cards), `agent_card`, `control_card`, and
`credential_release` (which carries the `peer_proof_secret_ref`, because no
person session travels with it). Each is an in-platform app operation,
`kind: app_operation`, the default, and names both its `bundle_id` and
`operation`:

```yaml
authorities:
  membership:
    bundle_id: project-app@1-0
    operation: project_membership_resolve
    administrative_roles: [owner, admin]
  agent_card: {bundle_id: project-app@1-0, operation: project_agent_card_authorize}
  control_card: {bundle_id: project-app@1-0, operation: project_control_card_authorize}
  credential_release:
    bundle_id: project-app@1-0
    operation: project_agent_github_authorize
    peer_proof_secret_ref: project_membership.peer_proof_secret
```

The membership call runs through the request-bound bundle-operation bridge under the same
signed-in person's session. Its request is
`{"scope_ref": "...", "project_ref": "...", "subject": "..."}`. A successful answer contains
`{"ok": true, "membership": null}` for no membership, or a membership object
with matching `project_ref` and `subject`, a non-empty `role`, the actor's
`delegable_grants`, and optional non-secret `evidence`. A provider refusal,
malformed response, or mismatched project or subject is a named denial. When
the descriptor names no membership authority, authorization returns
`project_membership_resolver_missing`; platform roles remain outside this
project-membership decision.

**Scope fields during the descriptor transition.** Every unsigned authority call
(`membership`, `agent_card`, `control_card`) names its scope twice, as `scope_ref`
and as `project_ref`, with one value. `scope_ref` is the generic name; `project_ref`
is what older hosts read. Connection Hub never parses the value: only the host
knows what its scopes look like. A host reads `scope_ref`, else `project_ref`, and
refuses a request naming both with different values. In the membership answer
the host may echo either field, or both; an answer naming both with different
values is refused as `scope_ref_mismatch` (never one chosen), and the value it names
must equal the one asked for exactly, as before
(`project_membership_project_ref_mismatch`). Once every host reads `scope_ref`, a
later slice stops sending `project_ref`. The signed `credential_release` question
still signs `project_ref` until its proof v2 slice.

A name the `authorities` block leaves out is unconfigured, and its port
refuses by name. `kind: https` is reserved for an external authority and
refused as `authority_kind_unsupported` until it is implemented. An unknown
name, kind, field, or role list is refused as `authority_name_unknown`,
`authority_kind_invalid`, `authority_config_invalid`, or
`authority_administrative_roles_invalid`. An `agent_card`, `control_card` or
`credential_release` authority missing its `bundle_id` or `operation` is
refused as `authority_target_incomplete`; no default operation name is ever
applied to a named authority.

**Deprecated: `project_membership.provider`.** Older descriptors
name the same host in one legacy block:

```yaml
project_membership:
  provider:
    bundle_id: project-app@1-0
    operation: project_membership_resolve
    agent_card_operation: project_agent_card_authorize
    control_card_operation: project_control_card_authorize
    github_authorize_operation: project_agent_github_authorize
    peer_proof_secret_ref: project_membership.peer_proof_secret
  administrative_roles: [owner, admin]
```

It is still read exactly as before, legacy default operation names included,
but only when the descriptor has no `authorities` block (or an empty one). A
non-empty `authorities` block replaces it for all four ports, and the two are
never mixed. New descriptors, including the shipped template, use
`authorities`.

Missing actor membership, a non-administrative project role, mismatched
evidence, and an unbound resolver return named denials. Live-person create,
read, and update also require current target membership. Invitation operations
require the actor's current administrative membership and use the invitation
reference as the policy target because no person membership exists yet. Revoke
works after target membership removal, allowing an administrator to close the
project-held Card without preserving a stale membership row or relying on a
crash-sensitive ordering. Membership authority therefore stays with the
application that owns the canonical membership record.

Creating a new per-person Control Card also creates a stable project identity
edge and a durable, credential-free My Card in the person's Card partition.
The new My Card starts with the Control Card's current selection and the person
may narrow it afterward.
The edge marker records stable project, person, Control Card, and My Card
coordinates; authorization resolves both current Card revisions from durable
storage instead of trusting the marker's initial revisions. Repeating create
repairs a missing companion My Card without creating another identity.

Two explicit project lifecycle origins may replace an untouched My Card's
initial selection once: `migration` preserves an existing person's prior
selection during cutover, and `project_creation` establishes the new project's
creator with the project's reviewed administrator selection. The create request
may declare one origin. It is recorded immutably on the Control Card, and the
seed marker records which origin was consumed. The seed reconciles against the
active catalog and intersects every selection dimension with the current
Control Card before committing. Changing either request after the first seed is
a conflict.

#### Pending invitations

A project administrator can establish the reviewed Control Card before an
invited person has a project identity. The pending Card is addressed by
`project_ref` plus the application-owned `invitation_ref`; its deterministic id
is derived from those two values. Its bounded
`connection_hub.project_invitation_control` marker carries the project,
invitation, project authority subject, and a SHA-256 digest of the normalized
invitation email. The raw email and a person subject are absent from durable
Card state. Creating the pending Card creates neither a project identity edge
nor a My Card.

The same standard Card editor reads and updates the pending selection. Its deep
link carries `control_card_id`, `project_ref`, and `invitation_ref`. Only a
current project administrator can open or mutate it. Composition is fixed to
AND, catalog reconciliation and descriptor drift behave exactly as on the live
per-person Card, and each create, update, or revoke writes an immutable
`connection_hub.project_invitation_control.audit.v1` event.

The Connection Hub descriptor names the application operation that resolves a
current invitation binding under the signed-in session:

```yaml
project_invitation_binding:
  provider:
    bundle_id: project-app@1-0
    operation: project_invitation_binding_resolve
```

`project_person_control_bind_invitation` sends the exact project and invitation
to that request-bound provider. A successful provider answer carries the
canonical project, invitation, pending Control Card id, signed-in person
subject, and invitation email. Connection Hub requires all coordinates to
match the request and requires the normalized email digest to match the pending
Card. Missing, stale, malformed, cross-project, cross-invitation,
wrong-person, and wrong-email evidence fails closed before person authority is
created.

One successful bind performs a one-way identity transition. The first durable
write is the claim: a compare-and-swap revokes the pending Card and records its
binding and audit evidence. Only the request that wins that claim can create
person-side authority:

```text
pending invitation Control Card (project + invitation)
  -> pending Card atomically claimed as revoked with binding and audit evidence
  -> deterministic live Control Card (project + person), same reviewed selection
  -> person-owned My Card, full same reviewed selection
  -> current project identity edge linking those two live Cards
```

The full initial My Card makes the invitation's reviewed capabilities usable as
soon as the person joins, matching the direct-member rule that a new My Card
starts equal to its Control Card. The person may narrow My Card afterward. A
concurrent bind or revoke competes on the same pending Card revision, so exactly
one transition wins and a losing bind creates no person authority. An exact bind
retry returns the same stable Cards and preserves later narrowing. The
transition records the same non-secret binding marker on the live Control Card,
My Card, and consumed pending Card. A retry after a durable claim repairs any
missing live Control Card, My Card, or identity edge; a pre-existing live Control
Card without that exact marker is an identity conflict and is never adopted.

Every governed operation still evaluates the active catalog first, then the
current live per-person Control Card, then the current My Card. Consuming an
invitation therefore creates no authority beyond the current deployment
catalog, and a later descriptor/catalog withdrawal closes the capability for
old and new sessions alike.

Revocation ends the edge by revoking the person's My Card before revoking the
project-held Control Card. A retry completes either partially applied step;
an ended edge remains an explicit closed project relationship.

The standard Card editor opens the live lifecycle when its deep link carries
the Card's `control_card_id` together with `project_ref` and `target_subject`;
the pending form uses `invitation_ref` in place of `target_subject`. Those
coordinates survive the standalone-site iframe boundary. The editor loads,
saves, and revokes through the project-person operations while every ordinary
Card continues to use its owner-scoped operations.

A project-held per-person Control Card uses the upstream-owned conjunction and
current hierarchy described above. The portable create/update lifecycle accepts
AND and OR without mutating My Card. The application's existing editor and
published person-Control schema remain AND-only surfaces until their separate
interface update; a displayed default is not evidence of the full effective
per-service policy. Pending-invitation and one-time migration-seed restrictions
are unchanged by the hierarchy resolver.

Creation uses that same port. A project creator receives bootstrap authority
only when the project application's canonical membership lifecycle returns it;
there is no caller-authored `creator`, `admin`, application, or role flag.
Live-person updates and revocation have an additional invariant: the target
person cannot mutate her own project-held Card, even if a policy adapter
accidentally returns allow. Pending invitation Cards have no target person and
remain administrator-owned until binding. The project policy decision also
supplies the exact delegable grant ceiling used by the catalog-aware Card
editor, so an administrator cannot save a capability outside the project's
decision. Another administrator manages an administrator's own Control Card;
a sole project creator remains at the bootstrap ceiling selected by the
project policy.

The authenticated operation `project_operation_authorize` is the application
boundary for an exact check. Its payload supplies `project_ref`, `resource`,
`operation`, optional `required_grants`, `request_resource`, and `surface`.
Connection Hub derives the person subject from the current session, resolves
the edge and both Cards, loads the active catalog, and returns the project
evaluator's decision. Callers cannot supply a trusted person subject, Card,
revision, or catalog document. The decision names the blocking boundary and is
retryable only for an explicitly unavailable current authority.

Every successful live-person create, update, or revocation stamps the immutable
Card revision with `connection_hub.project_person_control.audit.v1` evidence;
the pending lifecycle uses
`connection_hub.project_invitation_control.audit.v1`. Both carry authenticated
actor, project, target, host request id, UTC time, before and after revision,
and the exact changed authorization fields. The current revision exposes its
evidence to the administrator; durable revision history retains the evidence
for every earlier edit. A save that changes no authorization field is refused
rather than creating an empty audit event. Revocation records the
active-to-revoked state change in the revoked durable revision itself, then
removes live authority.

### Legacy Control Card freeze

The owner-facing read of an unmarked Control Card freezes it once into a new
immutable revision. Migration reads the first unambiguous immutable revision,
verifies its content-addressed filename, and materializes any historical
wildcard only from that revision's accepted catalog evidence and materialized
boundary. It never expands against the active catalog because doing so would
silently ratify capabilities added after creation. Every later-added capability
therefore remains excluded until the owner explicitly selects it in the
current catalog.

If the first revision lacks evidence for one authority dimension, migration
does not guess. That dimension becomes an exact empty selection and metadata
state becomes `review_required`, naming what the owner must inspect. A confirmed
absence of usable history creates an editable deny-all snapshot. Ambiguous,
corrupt, or unreadable history refuses migration instead of choosing one
candidate; runtime remains closed until storage is repaired or the operator
performs an explicit recovery.

Connection Hub owns creation, immutable revisions, the current pointer,
catalog drift, editing, update, revoke, linking, and live composition. The
application that requested the Card supplies issuer coordinates and may store
only its Card reference plus observed status facts. Application-specific
policy belongs in the Card's bounded `properties`; for example, a project app
uses `properties.coordination.version_control.{model,reason}`.

The exact Card editor uses the ordinary resource, operation, named-service,
and per-account controls. It also exposes `and`/`or`, and places **Revoke**
beside **Save** and **Cancel**. The Card need not be copied into an
application-specific editor. The owner-scoped operations are
`control_card_create`, `control_card_get`, `control_card_attach`,
`control_card_detach`, and `control_card_revoke`; edits use the ordinary
`delegated_access_update` path. The older project-control operation aliases
remain compatibility adapters for already-staged callers.

`control_card_create` starts the Card from one of two optional sources, never
both: `initial_selection_access_id`, a caller Card of the same person whose
selection is copied as the initially checked values, or `initial_profile`, a
descriptor authorization profile name (such as `coordinator`), which selects
what first consent proposes for that profile on every catalog resource that
declares it. The profile start reads no other Card, so an application can
create its Control Card before any caller Card exists; the Card records it in
`provenance.control_card_initial_selection.profile`. An undeclared profile is
refused `control_card_initial_profile_not_declared`, and both sources together
`control_card_initial_selection_ambiguous`.
Every create answer names the start in `started_from` (the profile, the seeding
Card, or `{}` for none), so a caller can refuse a Card that selects nothing.
A Card created with no start and nothing selected since, as a Connection Hub
before `initial_profile` made it, is started from the profile once when a create
names one (`started: true`, a new revision through the ordinary Control Card
edit); its id is fixed per issuer and person, so it cannot be replaced.

## Runtime Enforcement Lifecycle

The cross-surface flow from a card and active catalog through managed REST/MCP,
plain account-backed tools, named-service admission, direct dispatch, and Data
Bus relay is owned by
[Delegated Authority And Admission](./delegated-authority-and-admission.md).
This section continues with the card-specific pointer resolution performed by
the managed guard.

Pointer-backed credentials carry `registry_access_id` in the access-grant
binding. The managed guard treats that id as a pointer, not as authority by
itself. Its concrete delegated path is:

```text
request bearer
  -> authenticate bundle/OAuth token
  -> load access-grant binding
  -> read registry_access_id
  -> resolve card from delegated-access store
  -> verify expected client, grantor, delegate, expiry, and record shape
  -> when control_card is present, resolve its current live projection
  -> compose caller and linked Card with the linked Card's and/or mode
  -> intersect the composed authority with the active catalog
  -> copy current card facts into the request-local grant
       resource_grants
       flattened grants/scopes
       operations
       account_scope
       named_services materialized boundary, always set
  -> enforce outer resource/tool gate
  -> enforce named-service namespace/operation boundary
  -> resolve a permitted connected account and its claims, when required
  -> call provider
```

Missing, expired, malformed, unavailable, or identity-mismatched pointer
authority fails closed. Revocation commits a durable revoked revision, replaces
the live serving state, and invalidates the source-specific session/token
records. An already-issued bearer therefore sees revoked current state on its
next invocation. An invocation that already received its singular admission
decision completes under that decision.

If durable revocation commits but publishing its tombstone or index state
fails, source-specific session/token invalidation still runs. The operation
then returns a retryable `503 delegated_card_serving_state_unavailable` naming
the committed card; it does not report that revocation failed or leave the
credential cleanup behind the failed serving-state write.

Legacy bindings without `registry_access_id` retain embedded-snapshot semantics
for the card's own facts; the active-catalog intersection still applies to them.

The named-service boundary is always carried, including when it is empty. An
absent boundary would leave the descriptor as the only ceiling, so a card that
materialized nothing permits nothing.

## Descriptor And Catalog Drift

Stored consent and current deployment policy are different facts:

```text
stored selection       = what the user approved
current catalog        = what the deployment offers now
effective authority    = never more than both permit
```

### Behavior on a descriptor change

| Descriptor change | Card/list behavior | Runtime behavior |
| --- | --- | --- |
| A claim or operation is added | It appears in the live create/edit catalog, unchecked. Existing cards do not select it automatically. | Existing selections do not gain it; a card holding `"*"` is bound to the catalog version it was saved against. |
| A stored top-level claim is removed | Drift marks it removed; the claim editor still renders it so it can be unticked, and Save prunes it. | The governed call intersects the card with the active catalog and denies it. |
| A stored named-service operation is removed | Drift marks it removed and states that it is already ineffective. | Denied immediately, even while provider code still implements the operation. |
| A whole stored resource is removed | Drift marks the resource removed; Save prunes it, and a card left with no authority is revoked rather than kept. | Denied immediately. |

Two mechanisms hold that together:

1. **Enforcement clamps immediately.** A governed call reads complete cached
   `active.json` from Redis and intersects its embedded `connections` mapping
   with the card. A Redis TTL miss reads through to the committed durable
   `active.json` and repopulates Redis with the configured fixed TTL. It returns
   `503 temporarily_unavailable` when that document cannot be obtained or its
   `content_hash` does not match its embedded mapping.
2. **The editor explains and repairs stored drift.** List and edit return a
   server-computed drift projection. The UI shows **Service access changed since
   this grant was last saved**, with details: removed selections are already
   ineffective and are removed on save; newly available choices stay unchecked
   until explicitly granted.

Save reconciles in this order:

```text
stored selection
  -> retain stale entries long enough to explain them
  -> prune entries absent from the current catalog
  -> validate every remaining selection strictly
  -> persist the reconciled explicit selection
  -> rebuild the materialized boundary
  -> stamp the active catalog_version
  -> clear the warning
```

GET must not silently rewrite the user's record. Enforcement may narrow
immediately, while the stale stored value remains available as evidence until
the user saves or revokes.

### Catalog ownership and versioning

Connection Hub owns one central history of the delegable catalog. A card never
stores a catalog copy. It stores only `catalog_version`, referring to the
immutable catalog version active when that card was created or last saved.

The catalog source is the existing effective, non-secret `connections` mapping
from Connection Hub bundle props:

```python
connections = copy.deepcopy(entrypoint.bundle_props.get("connections") or {})
```

Each immutable version document stores that parsed mapping under its
`connections` field in the existing shape. The surrounding object adds only
`version`, `content_hash`, and `created_at`. It is not normalized, flattened,
or enriched. Existing configuration readers remain responsible for
interpreting OAuth capabilities and resources, outer operations, named-service
boundaries, and delegated-to-KDCube configuration. Current provider discovery,
user accounts, roles, held provider claims, and connection status remain live
rendering and enforcement inputs; they are not copied into catalog history.

The shared store contains immutable versions and one self-contained active
document:

```text
delegated-catalog/v1/
  versions/<version>.json   immutable catalog document
  active.json               complete active catalog document
```

Both document forms contain:

```json
{
  "version": "delegated_catalog_2026-08-11-10-30-00-123_d4e5f6a7b8c9",
  "content_hash": "<full lowercase SHA-256>",
  "created_at": "2026-08-11T10:30:00.123Z",
  "connections": {"...": "exact effective props mapping"}
}
```

Canonical JSON is used only to calculate `content_hash` from `connections` for
change detection, deduplication, and integrity validation. It does not create a
second catalog shape. Publication copies current `connections`, enters a shared
critical section, rereads and rehashes the mapping inside that section, writes
the immutable version, and atomically replaces complete `active.json`. The
shared-operation signature is written from that same in-section hash, not from
the snapshot captured before the lock. The version name combines a sortable
UTC timestamp with a content-hash suffix.

Durable storage and request serving have one clear boundary:

```text
durable Connection Hub bundle storage
  versions/<version>.json + complete active.json
  authoritative history and recovery source
                         |
                         v
Redis serving projection
  delegated card:<access_id>             card + catalog_version
  delegated catalog:active               complete active.json, with TTL
  delegated catalog:check                what one access check reads: index + one entry per row
  delegated catalog:version:<version>    one key per historical version, with TTL
```

There is no process catalog cache. `on_app_deploy` already owns the effective
`connections` object in memory, and re-reads it inside the shared critical
section before publishing, so a publisher that captured an earlier generation
registers what is current rather than its own snapshot under a later version
stamp. It writes the durable version and complete `active.json`, caches the
immutable version in Redis, and atomically caches the complete active document.
A matching durable version is not enough to declare deployment ready: the Redis
active document must also be present. If a cache
entry later expires, the relevant request uses the validated durable
read-through and stores it again with the configured TTL.

Many immutable `catalog:version:<version>` keys can coexist. Every write or
read-through restoration assigns the configured historical-catalog cache TTL;
a cache hit does not extend it. When an entry expires, the next list/open that
needs that exact version validates its durable version document and caches it
again. Catalog-cache lifetime is independent of card lifetime.

The active catalog uses the same fixed-residency rule: publication or validated
read-through assigns its descriptor-owned TTL, while ordinary request hits do
not extend it. Catalog TTL expiry is cache eviction, not a catalog change. A
new `on_app_deploy` publication atomically replaces `catalog:active` and leaves
all immutable historical keys untouched.

Connection Hub publishes through the fleet-coordinated `on_app_deploy`
readiness barrier. That barrier reconciles every deployment-scoped resource for
the current source/effective-props generation, including app-owned catalog and
index builders plus the platform-owned deployed UI inventory and artifacts. It
commits the app generation only after every required resource is ready. Each
resource family has its own signature, so repeated deployment reuses unchanged
artifacts while props can still attach, remove, or reconfigure UI components.
There is one deployed widget-delivery contract and no delivery-mode branch.

The lifecycle rule is independent of resource type: `on_app_deploy` ensures
that all resources of the app generation are ready. App hooks and platform
reconcilers are implementation participants beneath that single contract.

A props-update event may separately call `on_props_changed` on a cached
instance for process-local reconciliation; `on_bundle_load` remains
per-process initialization and does not publish catalog state. The same event
also invokes coordinated `on_app_deploy` regardless of singleton mode.

Card list/create/update and governed-operation paths never publish or modify
durable catalog history. They may restore an expired Redis cache entry from an already
committed document. They consume the registered active catalog represented by
cached `active.json`.
Effective props participate only in `on_app_deploy` alignment; they are not a
request-time authorization or drift input.

Every governed request reads the live card and the active catalog from Redis
and computes `intersect(active catalog, card)`. It does not inspect effective
props or consult catalog history. Card list, create and update read the
TTL-cached complete `active.json` and validate
`content_hash == hash(connections)`.

A governed request does not need the complete document, which is mostly text
for people and rows of other resources. It reads `catalog:check`, a Redis hash
written in the same atomic step as `catalog:active` and with the same TTL:

- `index` names the version, the Redis run, and every row's pattern and
  `entry_bound` flag in catalog order, each with a digest of its entry;
- one field per row holds what decides access: grants, tools with their
  grants, named services, and the row's flags. It is packed, because a row with
  many operations is mostly their names and every check of it reads them.

The request reads the index and, in the same transaction, the end of
`catalog:active`, which names the active version. The form answers only when
both name the same version: a writer that does not know this form replaces only
`catalog:active`, and what it withdrew is refused by the very next request. It
then lets the catalog's own matching choose the rows
that can answer for its resource, and reads those. Both reads are fresh on
every request and nothing is kept between requests. The second read names the
publication it belongs to, so rows of two generations are never combined.

When the check form is absent, belongs to another Redis run or to a version
that is not the active one, was replaced between the two reads, or a row does
not fit its digest, the request reads the
complete document as before. It logs `whole catalog read for one check` with
the reason, so these reads can be counted, and writes the check form again.
Asking the check form about a row that was not read raises an error; it never
answers "not offered" for something it has not seen.

The decisions about a person in a project (`project_operation_authorize`, its
batch, and through them "may read" and "may edit" a person's Control) read the
catalog the same way. The view of a Control Card shows labels, drift and offers,
so it needs the complete document: it reads it once and uses it for all three.

If cached `active.json` expired, the request may read complete committed
durable `active.json`, validate it, and atomically cache that complete document
with a TTL. This restores the Redis serving projection; it does not create a
version or change durable catalog history. The Redis update refuses to replace
a newer sortable catalog version with an older delayed restoration.

That no-downgrade comparison protects only the single Redis `catalog:active`
key. It does not compare a card's saved version with the active version.
Governed execution never loads the card's historical catalog; list/open uses
the separate `catalog:version:<card.catalog_version>` key only for drift.

List/open computes `diff(active.json, card)`. When it must distinguish a newly
added option from one that already existed but was left unselected, it reads
the historical Redis document named by `card.catalog_version`. If that cache
entry expired, it reads exactly the corresponding durable
`versions/<card.catalog_version>.json` and repopulates Redis. This historical
read is only for drift explanation; governed execution uses the exact
materialized authority already stored in the card.

The historical key is shared by every card on that version and its TTL is
fixed when the key is populated. A miss performs the durable read-through and
repopulates the key with a fresh configured TTL; requests after repopulation
reuse it until the next expiry. Multiple historical versions remain cached
under distinct keys.

Failure to obtain or validate a required active or historical document returns
structured unavailability. No coroutine or lock exists per catalog entry; the
async request simply awaits Redis and, on TTL miss, durable storage.

To say that an operation is **new since the last grant**, list compares the
card's referenced immutable version with complete `active.json`. Comparing only
the current catalog with selected operations can find removed selected values,
but cannot distinguish a newly added operation from one that was already
available and deliberately left unchecked.

### Per-resource accepted state

Every card resource has its own descriptor authority. A static catalog row
follows the deployment catalog version; a user-owned connector follows its own
descriptor revision and does not appear in catalog history at all. Comparing a
card only against the catalog version therefore had two failures: an unrelated
catalog change made an unchanged connector's grants read as newly available
(the baseline document never contained the overlay row), and a changed
connector tool under an unchanged catalog version read as current.

The card now records `resource_acceptance` at every save:

```text
resource_acceptance[<resource>]
  kind        catalog | remote_mcp        which authority describes it
  provider    ""      | remote_mcp
  revision    catalog version | connector descriptor revision
  digest      row digest (grants, tools, named services, identity)
              | connector descriptor digest
  grants      the claim ceiling seen
  operations  <operation> -> descriptor digest, for every offered operation
```

`catalog.descriptors` digests a static row from its published projection,
deliberately excluding the catalog version, and reads a connector row's own
evidence from the overlay (`remote_mcp.catalog.RemoteMCPResourceRow`). Drift
(`catalog.drift.card_drift`) then judges each resource against its acceptance
and returns a `resources` block with one entry per resource
(`current`, `changed`, `removed`, or `unknown` for a card written before this
evidence existed), and a `changed.outer_operations` block for selected
operations whose descriptor changed. The effect follows the authority that
enforces the accepted descriptor:

- `catalog`: a changed selected operation carries `in_effect_review`. The
  deployment's current catalog, Card selection and grants decide execution;
  an old accepted operation digest does not itself suspend the operation.
- `remote_mcp`: a changed selected tool carries `suspended_until_accepted`.
  It stays selected on the Card but cannot run until the grantor accepts
  exactly that change through `accepted_operations` on save, because the
  proxy enforces the accepted tool digest on each call.

An operation's name, label, description and grants all contribute to its
descriptor digest. A wording-only change can therefore produce drift without
changing capability selection; it is not a universal consent exemption.
Capability and grant changes still require checking the current catalog,
selected operations, grant ceilings and the resource's enforcement contract.
A newly advertised operation is reported under `added` and stays ungranted;
accepting one changed operation does not grant a new sibling. An unrelated
catalog change leaves an unchanged resource `current`.

### Drift projection and Save concurrency

`delegated_access_list` computes drift on the server and returns one status per
card:

| Status | Meaning |
| --- | --- |
| `current` | The card references the active catalog version. |
| `changed` | A relevant resource, claim, outer operation, or named operation changed, including a selected operation whose descriptor changed on its own authority. |
| `no_relevant_change` | The global catalog advanced without changing anything represented by this card. |
| `baseline_missing` | The card predates `catalog_version`, or its referenced durable version document is confirmed absent, so exact additions since the previous Save cannot be identified. |
| `unavailable` | Complete cached `active.json`, or a historical version required for drift, cannot be obtained from Redis or restored from committed durable state; or a catalog document fails content-hash validation. The comparison is unavailable, not a claim that the Card is current. Create/update and governed calls remain closed when the unavailable document is required for their decision. |

`catalog_drift.current_version` is the active catalog the Hub read for the
editor, not the Card's older saved `catalog_version`. When a historical
baseline read fails **after** the active catalog was obtained, the unavailable
drift retains that known active pin and its failure reason. Confirmed absence
of a historical baseline is different: normal drift reports
`baseline_confirmed_absent` and the active pin. When the active catalog itself
cannot be read, unavailable drift contains no invented current version.
The same preservation applies to a refreshed precondition-conflict response.
An unrelated Control Card resource-offer read failure returns no offers but
does not replace a completed drift comparison or its pin.

The list parses each catalog document once per call: the active catalog, and
each distinct historical baseline its Cards were saved against. Every Card's
drift and named-service rows read those parsed documents. Parsing a
deployment's catalog costs milliseconds, so parsing it again for each Card
made an owner with a few hundred Cards wait seconds for the list. The
invocation policies come the same way: one listing of the owner's policy
folders, then a read only for the Cards that have one. Most Cards have no
policy, so most cost no storage read; listing each Card's own folder took
over a second for 84 Cards on a local runtime. The owner's Cards themselves
are read the same way as their control views: each Card's current revision
is its own few reads, so the listing reads several Cards at once, in listing
order, and one unreadable Card still makes the whole listing unavailable. A call that
takes a second or more logs one line,
`[connection-hub.delegated_access_list] slow phases`, with the Card counts and
the milliseconds of each phase (Card read, drift, catalog, resource options,
control views, rows, agent-sync reads, grant options, invocation policies).

Preserving this render pin does not establish that the historical comparison
succeeded and does not authorize a Save. The server still requires the exact
rendered-active pin and checks current Card and catalog state before comparing
or changing a Card. A pin equal only to the Card's older saved catalog is not
accepted as current. This rule changes no widget behaviour.

The drift object contains ready-to-render `removed` and `added` entries.
Removed selected entries stay visible as disabled/stale rows and are already
ineffective. Added entries are current options but remain unchecked. Current
provider/account requirements are rendered from live discovery instead of
catalog history.

An edit submits `expected_card_revision` and
`expected_catalog_version`. Save returns `409` with a refreshed projection
if either the card or catalog changed after the editor loaded. Otherwise the
server prunes stale selections, validates every survivor against the active
catalog, rebuilds `operations` and `named_services`, increments
`card_revision`, and stamps the active `catalog_version` atomically.

Create and Save write the durable revision before the projection, the grantor
index, and the credential handles. A failure in any of those three returns
`503 delegated_card_serving_state_unavailable` and names the `access_id`: the
committed revision is the authority and a read that misses its projection
reloads it, but the caller's own step did not complete, so a client holding
credential material it never received can name the card that exists without it.

Runtime applies the same ceiling before Save:

```text
effective resource claims       = stored claims intersect active claims
effective outer operations      = stored operations intersect active operations
effective named operations      = stored selections intersect active namespace operations
effective account-backed access = stored account_scope checked against current requirements
```

What each row bounds, when its block is empty or absent:

| Dimension | Rule |
| --- | --- |
| Resource claims | Bounded by the row's `grants`, which the parser derives from its tools and namespace operations when they are not written. A row that publishes no claim publishes none. |
| Outer operations | The all-resource row `*` carries no ceiling: its operations come from endpoint policy, not the catalog, and it answers only a card whose own selector is `*`. Every other row is bounded by the tools it publishes, and a block that was emptied or deleted publishes none. |
| Named-service operations | Bounded by the published namespaces always. An absent or empty block publishes nothing; unlike outer tools there is no second source for an inner operation. |

Emptying a block and deleting it are one withdrawal written two ways, and the
guard answers them identically. Drift reads each dimension the same way the
guard does, so a capability the deployment withdrew is both refused at the call
and shown on the card as repairable.

A governed request returns different structured outcomes for policy change and
catalog failure:

| Condition | Response |
| --- | --- |
| Current `active.json` cannot be obtained or validated. | HTTP `503`, `temporarily_unavailable`, retryable after shared-state recovery. |
| The requested capability is present in the card's exact stored authority but absent from current `active.json.connections`. | HTTP `403`, `delegated_capability_no_longer_available`, non-retryable until discovery, card, or service configuration changes. |
| The capability is current but absent from the card. | HTTP `403` using the existing missing-grant/consent denial. |

The removed-capability response names the failed dimension, resource,
namespace/operation where applicable, `card_catalog_version`,
`active_catalog_version`, and a recovery action to refresh discovery or review
delegated access. It does not emit a consent action because additional user
consent cannot restore a capability removed by current service configuration.

Its structured `requested_capability` object contains the complete path:

| `kind` | Required fields |
| --- | --- |
| `resource` | Configured `resource`; concrete `request_resource` when available. |
| `resource_claim` | `resource`, `claim`; `request_resource` when available. |
| `outer_operation` | `resource`, `surface`, `outer_operation`; `request_resource` when available. |
| `named_service_namespace` | `resource`, `surface`, `namespace`; outer/request fields when applicable. |
| `named_service_operation` | `resource`, `surface`, `namespace`, `operation`; outer/request fields when applicable. |

`resource` is the matched card/catalog selector. `request_resource` is the
concrete URL or resource identifier supplied by the transport. Both are
returned when wildcard matching was involved.

The response also carries `reason`, opaque `access_id`, `card_revision`, both
catalog version ids, and structured recovery with `retry_same_request: false`.
An operation name alone is insufficient because the same operation can exist
under multiple resources or namespaces.

Those fields come from three request-time inputs:

| Field | Source |
| --- | --- |
| Card ids/revision/saved catalog version | The resolved live card. |
| Active catalog version and current resource policy | Complete validated `active.json`. |
| Configured resource selector | Canonical matching across card and active catalog. |
| Concrete request resource and outer operation | REST/MCP request target and operation dispatch. |
| Named-service namespace and inner operation | Parsed `NamedServiceRequest`, before provider invocation. |
| Claim | The exact current resource/operation policy check that failed. |

The managed REST/MCP guard checks resource, claims, and outer operation. Every
common named-service dispatcher then requires explicit admission after request
decoding and before provider selection:

| Entrance | Admission construction and inner check |
| --- | --- |
| Managed MCP door | The guard retains a sanitized immutable snapshot of the exact live card and `ActiveCatalogCapabilities` already accepted for this singular request. The bridge reuses that snapshot at the common dispatcher for the decoded namespace and effective operation. |
| Native hosted-agent tool | Each `_call` constructs delegated admission from trusted source bundle, agent, client, and user identity. Direct execution asks Connection Hub once for that invocation; a relayed execution carries the selector and resolves it once at the target. |
| Data Bus relay target | The handler validates the typed selector against the restored actor, resolves the exact current card/catalog decision through Connection Hub, binds its account scope, and invokes the provider. |
| Application-owned callers | The trusted call site constructs `NamedServiceAdmission.application(...)` and dispatches under application authority. |

The inner check uses the decoded `NamedServiceRequest`; tool names remain outer
surface routing. Admission is platform-owned dispatch state and stays separate
from request context and provider payloads.

For a bearer-authenticated delegated client, the request/session projection
carries `identity_authority.delegated_card_binding` with the exact `access_id`,
delegated client, grantor, delegate, and expiry metadata established by the
managed guard. A relay selector must match that binding. Connection Hub then
loads that exact card rather than selecting another card owned by the same
user. The binding records authenticated identity; current grants are resolved
again for each invocation.

No historical catalog body is required on this request path. Exact membership
in the card proves the capability belonged to its stored selection; absence
from complete current `active.json.connections` proves it is no longer exposed.
The version ids provide provenance. Historical catalog content is loaded only
for list/open drift details.

The clamp applies to pointer-backed card records and to older managed grant
bindings still accepted by compatibility paths. The generic guard consumes a
catalog-resolver interface and does not know which storage technology or bundle
produced the current projection.

There is no delegated-card selector meaning "all current and future operations
in this namespace." New operations therefore remain ungranted. Platform
administrator authority is a separate concept and must not be inferred as a
future-operation wildcard on a granular card.

Immutable card revisions are required for durable authority and provenance.
They do not expose rollback: restoring old authority would be a new explicit
grant operation, not a pointer move to a historical revision.

## Read Model For Gateway And Projection

`connection_hub.delegated_credentials.cards.read_model` is the one portable
view of a card that its consumers read. Gateway lists and routes tools from
it; Projection intersects it with descriptor and conversation ceilings. Neither
parses persistence records nor reproduces identity, acceptance, or migration
rules.

```text
DelegatedCardView
  caller_kind                   resident | oauth | manual | credentialless
  profile                       ResidentCallerProfile for a resident card
  access_id, card_revision, catalog_version, state, source, label
  created_at, expires_at, identity_scope
  resources[]
    resource, kind, provider, label, identity_scope, state
    grants
    operations[]                name, state (current|changed|removed|unknown),
                                accepted_digest, current_digest, policy (public)
    accepted_revision, current_revision, accepted_digest, current_digest
    named_service_operations    namespace -> operations
  account_scope
  control_card                   optional link to one credentialless Card
  project_control                compatibility name for its resolved live view
  provenance
```

`AutomationAccessService.describe_card(user, access_id=...)` returns the view of
a card its grantor owns; `resident_profile_card(grantor_subject, client_id)`
returns the view of one resident profile's card (the stable card first, else a
single not-yet-folded legacy record, else nothing).
`compatible_resource_offers` lists which owner-visible catalog resources may
join a Card and why the others may not. Every field is non-secret.

## Revocation And Expiry

- An expired card ceases to resolve: Redis drops its live projection and the
  resolver refuses the durable revision, so no guard, gateway or picker sees
  it. The durable revision itself remains, with every grant, selection,
  account binding and policy the card held.
- The owner's list (`delegated_access_list`) keeps showing an expired card,
  flagged `expired: true`, until it is revoked. Why: the grants are the
  grantor's work and the token is only the key, so expiry must not cost the
  work. The list reads durable membership through `list_current`, which
  admits expired cards and excludes revoked ones; guards and pickers keep
  reading `list_active`.
- **Renewal** (`delegated_access_renew`, `AutomationAccessService.renew_access`)
  brings a card's credential back, two ways, chosen by `mode`:
  - `prolong` keeps the credential a connected app already holds and
    extends its life: the card's `expires_at`, the app's refresh token and
    its current access binding get `ttl_seconds` more (default: the card's
    previous lifetime). Nothing on the client changes, which is the point
    for a client whose token is buried in its own configuration. It works
    only while the refresh token still exists; an ended one answers
    `delegated_access_credential_expired` (reconnect from the client, onto
    the same card). A manual or agent bearer carries its own end date inside
    the token, so it is never prolonged (`delegated_access_prolong_unsupported`).
  - `reissue` issues a fresh bearer on an existing manual card, expired or
    live, keeping the card, its `access_id` and everything it holds. It
    reads the durable current revision through `load_current` (any state),
    refuses a revoked card (`delegated_access_revoked`) and another owner's
    card (`delegated_access_not_found`), mints the new bearer with the
    card's own authority, commits the next revision with the new
    `expires_at`, `last_issued_at` and `last_four`, retires the previous
    session, and returns the token once, as at creation. Only manual cards
    reissue here (`delegated_access_renew_unsupported` otherwise).
  Both count in `provenance` (`prolongations`, `renewals`). Editing a card
  is independent of its expiry: `delegated_access_update` works on an
  expired card, and the credential comes back by renewal.

## Implementation Map

| Concern | Implementation |
| --- | --- |
| Capability/resource vocabulary and parser aliases | `connection_hub.delegated_credentials.oauth.config` |
| Card operations and authority orchestration | `connection_hub.delegated_credentials.automation_access` |
| Authority resolution shared by every save | `automation_access.AutomationAccessService._resolve_card_authority` |
| Durable revisions and current pointer | `...delegated_credentials.cards.store.DelegatedCardStore` over Connection Hub bundle storage |
| Resident bearer metadata, host-secret custody, rotation, and cleanup | `...delegated_credentials.cards.handle_authority`, `.handle_metadata`, and `.resident_secrets` |
| Persistence port, TTL live projection and read-through | `...delegated_credentials.cards.persistence`, `.cache`, `.handles`, `.resolver` |
| Stored selection states and card model | `...delegated_credentials.cards.model` |
| Credentialless Card creation, historical exact-snapshot migration, and Card composition | `...delegated_credentials.controls.snapshot`, `.model`, and `.effective`; current serving uses the ordinary Card persistence/cache |
| Stable resident caller identity | `...delegated_credentials.cards.identity` |
| Per-resource accepted descriptor state | `...delegated_credentials.catalog.descriptors` |
| Portable card read model and compatible-resource offers | `...delegated_credentials.cards.read_model` |
| Resident-profile fold of legacy records | `automation_access.AutomationAccessService.migrate_resident_profile` |
| Renewal of a manual card, expired or live | `automation_access.AutomationAccessService.renew_access`; owner reads that see expired cards: `cards.persistence.DurableCardPersistence.load_current`, `.list_current` |
| Pre-encoding record interpretation | `...delegated_credentials.cards.migration` |
| Durable catalog history and publication | `...delegated_credentials.catalog.store` and `.publisher`, immutable version documents and complete `active.json` |
| Current catalog resolution and read-through recovery | `...delegated_credentials.catalog.resolver` |
| Current-capability denial shaping | `...delegated_credentials.catalog.authorization.authorize_current_capability` and `card_boundary_denial` |
| Save-time drift and reconciliation | `...delegated_credentials.catalog.drift`, `.reconcile` |
| OAuth consent view model and contract | `...delegated_credentials.oauth.consent`, `.http.routes` |
| Named-service strict narrowing and materialization | `...delegated_credentials.named_service_policy` |
| Descriptor namespace/operation projection | `...solutions.named_services_providers.boundary_policy.NamedServiceBoundaryCatalog` |
| Live provider requirement enrichment | `automation_access.AutomationAccessService._named_service_options` plus provider discovery `spec.metadata.connected_accounts` |
| Pointer-backed live card resolution | `...delegated_credentials.live_grant` |
| Which of many Cards have news | `...delegated_credentials.card_states` |
| Once-or-always policy and invocation idempotency | `connection_hub.invocation_policy` |
| Owner-scoped external MCP resource overlay | `connection_hub.remote_mcp.catalog` |
| Managed request projection | `...delegated_credentials.oauth.surface_guard._live_grant_record` |
| Generic named-service admission contract | `...solutions.named_services_providers.admission` |
| Connection Hub admission resolvers and managed snapshot | `...solutions.connections.named_service_admission` |
| Relayed selector validation and target resolution | `...solutions.named_services_providers.relay` |
| Connection Hub operations and descriptor binding | [`products/connection-hub/apps/connection-hub@1-0/entrypoint.py`](../../../products/connection-hub/apps/connection-hub@1-0/entrypoint.py) |
| List/create/edit UI and account-requirement fusion | `connection-hub@1-0/ui/widgets/connections/src/features/delegatedAccess` |
| Connected-account credential resolution | delegated-to-KDCube broker and provider adapters |
