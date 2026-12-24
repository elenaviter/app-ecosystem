---
id: connection-hub/frontend/application
title: "Connection Hub Design"
summary: "KDCube-hosted application composition for connection-hub@1-0: connection edges, connected accounts, delegated credentials, direct admission, OAuth callbacks, named-service boundaries, and the Connections widget."
status: active
tags: ["app", "connection-hub", "identity", "connections", "named-services", "mcp", "oauth", "delegated-credentials", "email", "design"]
keywords: ["connection hub app", "delegated access", "connected accounts", "client metadata", "grant mutation csrf", "live grant authority"]
updated_at: 2026-09-11
see_also:
  - ../../connection-hub-architecture.md
  - ../../package/extraction-architecture.md
  - ../../package/delegated-cards.md
  - ../../package/oauth-delegated-credential-protocol.md
  - https://github.com/kdcube/kdcube/blob/main/app/ai-app/docs/sdk/bundle/bundle-platform-integration-README.md
---

# Connection Hub Design

`connection-hub@1-0` is the KDCube-hosted Connection Hub app for connecting
external identities and provider accounts to KDCube, and for delegating bounded
KDCube access back out to external clients.

Connection Hub owns the portable storage contracts, rendering source, edit,
enforcement, revocation, and descriptor-drift semantics for the **Delegated by
KDCube** cards this app renders. KDCube supplies the concrete storage and
runtime adapters. This page owns the KDCube-hosted application composition;
the [Connection Hub architecture](../../connection-hub-architecture.md) owns
the cross-surface semantic and storage map.

A whole-Card Save sends permission selections together with only the property
choices the person changed. The editor compares its complete property projection
with the same projection of the saved editor seed, including hosted-agent
capability selections and descriptor Control defaults. Rebuilding those values
does not add a property edit to a permission-only Save. Explicit property changes
still reach the backend for validation and its supported-field checks.

It has three responsibilities that must stay separate:

```text
connection edges
  external proof -> platform user id
  examples: google:person@example.com, telegram:314062490, bundle:app:user-77
  used by: auth bridges, inbound hooks, cross-channel user routing

delegated account connections
  platform user id -> external account credential with approved provider claims
  examples: Gmail OAuth token, Slack workspace OAuth token, iCloud app password
  used by: automation that acts for the user

delegated client credentials
  platform user -> external automation allowed into selected KDCube boundaries
  examples: MCP OAuth connector, manual script/agent bearer
  used by: external clients acting for the approving KDCube user

protected-service admission
  registered external backend + opaque delegated bearer -> live decision
  used by: a backend that enforces its own operation without a KDCube door
```

Do not infer platform roles from delegated accounts. The long-term authority is:

```text
verified external identity
  -> Connection Hub connection edge
  -> platform principal/role resolver
  -> platform user id + roles/permissions
```

## What it is

A user-scoped hub that:

- stores external connection edges for the current platform user;
- creates short-lived connection-edge challenges for proof flows such as
  Telegram Mini App linking;
- resolves a verified external identity to a platform principal envelope;
- resolves a current actor/platform user to its linked identity family and
  canonical user ids for aggregation surfaces such as memories;
- serves the public `connections` named-service contract over HTTP via the
  `named_service` op, and registers that provider into discovery so other apps
  can resolve delegated tokens (`bundle_registry` transport);
- owns the single shared OAuth callback route used by all providers/apps;
- offers a Connections settings widget for users to link identities and
  connect/disconnect accounts;
- issues and revokes external-client credentials through OAuth consent or
  **Delegated by KDCube -> Create automation access**;
- presents bounded client-reported metadata on connected-app Cards, and lets
  the owner search all metadata text or filter by an exact key and value;
- renders exact named-service namespace operations for manual automation access,
  validates them against the descriptor, and persists the narrowed policy in
  the delegated grant record.
- authenticates a registered external protected service and evaluates its
  bearer/resource/operation request against the same current card and active
  catalog used by KDCube-managed REST/MCP guards.

Client metadata is folded by default because registration documents may carry
many fields. The filter's metadata-key menu is the sorted union of keys on the
Cards currently returned to the owner; its value input uses case-insensitive
substring matching. The panel labels this data as client-reported. It never
uses it to decide authority, and it does not manufacture a machine, session,
connector alias, or worker identity that the OAuth client did not report.

## Building blocks it wires

- **SDK `connections.hub.connection_edges`** — connection-edge storage and the temporary
  principal-resolution fixture, plus one-time connection-edge challenges. This
  module deliberately returns a
  `role_resolution` envelope that points to the future platform principal/role
  resolver instead of treating the app as the role authority.
- **SDK `connections.hub.resolver`** — identity-family resolver. Given the current
  actor/platform user id, it returns platform authority identity,
  provider/integration identities, and `memory_user_ids` for server-side
  aggregation.
- **`integrations/connections`** — `ConnectionStore` (user-scoped, shared-tokens),
  `ConnectionsProviderBase`, and the connection registry of `ConnectionProvider`s.
  Importing the providers package registers the built-ins (Slack, …).
- **SDK `connections.hub.provider_impl`** — `ConnectionHubProvider`, the concrete
  `connections` provider. It makes the STORAGE CHOICE explicit (user-scoped
  `ConnectionStore`) and resolves the per-request user from the named-service
  context. `get_token` auto-picks only when exactly one account is connected,
  otherwise raises `AmbiguousConnectionAccount`.
- **SDK `connections.hub.authenticators`** — authenticator modules for request
  authentication. Telegram proof verification is implemented. Slack, OIDC,
  Google, webhook HMAC, and API-key providers are explicit module slots, not
  role authority shortcuts.
- **SDK `connections.hub.authenticator_store`** — Postgres store for
  widget-managed request-authenticator metadata. It stores `secret_ref`, never
  secret values. See [storage/README.md](storage/README.md).
- **`integrations/email`** — iCloud app-password settings, exposed through
  dedicated `email_*` ops. Gmail is not handled here; it is a `connections`
  provider.
- **`connections_settings` widget** — built from `ui/widgets/connections`.
- **Platform sign-in administration** — the Authenticators tab validates and
  writes only the enabled staged descriptor sections. Provider edits publish
  KDCube's value-free platform-settings notification; the response says
  whether active ingress subscribers received it or a runtime refresh is
  required. The sign-in lane itself remains refresh-only.

> Current correction: Gmail rides the `connections` framework. The email
> integration serves iCloud app-password settings only.

## The three-level model

```text
provider (mechanics, no creds)
  -> connector app (operator app config; MANY per provider; carries client_id/secret + claim ceiling)
     -> user account (one credential, records connector_app_id and approved claims)
```

Providers are dynamic (registry-driven). Connector apps are deploy config under
`connections.delegated_to_kdcube.providers.<provider>.connector_apps`.
Accounts are user state created by the OAuth or credential flow. The delegated
integration OAuth callback is shared by the OAuth providers and signed by
`connections.delegated_to_kdcube.oauth_state_secret`.

Application tool claim policy is not stored as a separate capability registry.
A tool declares its own provider/connector/claims requirements beside the tool
definition, for example under `tool_claims.<tool>.connections.delegated_to_kdcube.connected_accounts`.
The SDK resolves those declarations into `ToolClaimPolicy` objects.

The first runtime integration is agent preflight: when a ReAct agent starts a
turn, it checks all configured tool claim policies for that agent against the
current platform user's connected accounts. If something is missing, the
workflow emits a structured `needs_connected_account_consent` chat step with a
Connection Hub URL. The chat UI shows a banner, the user opens Connection Hub
to connect/upgrade the account, and then retries the request. Later tool-level
runtime checks can reuse the same payload shape.

Connection Hub may scan tool declarations for admin visibility, but the
application bundle/tool definition remains the source of truth for which
provider claims a tool needs.

### A hosted agent's consent opens its own Agent Card

When a hosted agent is refused because its Card does not allow a provider
account permission (`agent_account_binding_required`) or a named-service
operation, the consent opens on **that agent's Card**, not on a separate
pending page. Operator, 2026-11-07 (W1018): "W1018 - A". The alternative of an
account section in the pending page was deferred: "this woyld be cleaner but
this is one extra hop and can wait".

Both entrances carry the same request: the chat's one-click Grant (as
`connections.hub.open` params) and the SDK's account-binding link (as URL
params). The marker `agent_card_consent=1` selects Card consent review. A
hosted agent's pending request (`agent_client_id` starting `kdcube-agent:`)
opens Card review even from an older link without the marker, and the pending
page never renders or commits for a hosted caller. Operator, 2026-11-07: "W1018
i am sure all must go via card". An external client's pending request keeps
the pending page and its grant contract.

| Field | Meaning |
| --- | --- |
| `agent_card_consent=1` | Review on the agent's Card. The pending page and a normal Card Save are not both shown. |
| `agent_client_id`, `resource` | The agent and the resource the refusal named. |
| `account_claim`, `account_provider_id` | The per-account permission the agent lacks, and its provider when the request names no operation (an account-only demand). |
| `account_id` | The account the refusal saw, when it saw one. |
| `namespace`, `operation`, `claims` | The named-service operation and claims the refusal named, when it named them. |
| `access_id` | Optional. It must be the Card resolved for the agent, or nothing opens. |

Every field is a proposal, never authority:

- The Card is the viewer's one active Card whose `client_id` is the agent's.
  None, several, or a named `access_id` of another agent opens nothing and says
  why.
- The account is the named one if it can do the claim, else the only
  connected account of that provider that can. When several can, none is
  preselected and the owner chooses.
- An operation is offered only inside the agent's Control (its Card's linked
  Control). Outside it, the operation is shown "not in this agent's Control",
  unticked and disabled, and is never sent; the same holds on the older
  pending page. A refusal that still names entries outside the Control
  (`details.outside`) is shown by those bounded identifiers only.

The review shows the Card's id, revision, Control and what it holds. One
**Approve on this Card** sends one `delegated_agent_grant_create` on that Card
at the shown revision, with the requested operation and the exact
`account_scope`, in the existing Card transaction. There is no second Save.

A request that names an outer (MCP/REST) operation keeps the pending page's
contract inside that one approval: the owner chooses **Once** or **Always**
beside the operation (or the request's `invocation_policy` presets it), and the
mode, `invocation_change_id` and any request-bound proof
(`request_bound`, `request_digest`, `request_approval_ticket`,
`request_card_revision`, `request_authority_revision`,
`approval_application_id`) travel unchanged in the same focused grant. A
policy asked without a change id cannot be approved here.

The `connections.consent.granted` event the grant authors carries the
resulting Card's account scope (`granted_account_scope`), so the SDK closes an
account-binding demand only when the account is covered; the Card's own id is
never passed as an account. When the installed SDK's matcher cannot take that
scope, no event is authored (logged as
`sdk_completion_without_account_scope`): a scope-blind match would close a
demand whose account is still unbound. The approval itself still commits.

#### More access in the same consent

Under the request, a closed section **Give this agent more access (optional)**
offers everything the agent's Control allows, not only what was asked:

- the named-service operations of every catalog resource, one group per
  service (namespace);
- its permissions (claims), one group per service prefix (`slack`, `docs`);
- its tools;
- every connected account's provider permissions, one group per provider.

Every group opens on its own; its head shows how many entries are requested,
selected, can be added and are already on the Card. **All** and **None** on a
group select or clear its addable entries only: never what the Card holds,
what the Control does not allow, or what the agent asked for. What the agent
asked for also appears in its group, selected, fixed and marked
**requested**.

The selection rules:

- nothing beyond the request is preselected;
- entries the Card holds are shown ticked and cannot be changed;
- entries outside the Control are shown disabled with the reason and are
  never sent.

The review only adds to the Card. Removing access is done in the Card's own
Edit (`replace`).

The agent's request is answered first. What the agent asked for (its service
operation or tool) is shown selected and cannot be removed in the review.
While an account the request asks for is not chosen, or an asked once/always
choice is not made, **Approve on this Card** stays disabled, whatever else is
selected: the extras are saved only together with the answered request. When
the Card already holds everything asked for, the review says so and only the
extras remain to approve.

An operation added here may need a provider permission on an account (for
example `sheets:write` for a spreadsheet write). Until such a permission is
bound on an account in this review, the review names it with the operations
that need it and **Approve on this Card** stays disabled; Connection Hub would
refuse the operation otherwise.

An operation brings the door grants it needs. Provider permissions that the
Card's held or selected operations need are marked **needed** on each account
that can hold them; they are never ticked for the owner.

One **Approve on this Card** sends one `delegated_agent_grant_create`: the
request's own grant, carrying the Card-wide `account_scope` and whatever was
added on the requested resource (a focused once/always grant keeps its policy
on exactly that operation), and every further resource the selection touches
as `extras`. Connection Hub writes all of it in one Card transaction, at the
revision the review shows, so either everything commits or nothing does.

A refusal changes nothing and is shown. When the Control refused an extra
(it narrowed meanwhile), the review names it and offers **Approve without what
the Control does not allow**, which sends the same approval without those
entries, from the Card revision the refusal reported. The agent's own request
is never dropped this way.

A provider permission that this consent needs and no connected account holds
gets a button: one the request itself asks for, or one an operation selected
here needs. What the Card already held before this consent is not offered
there.

- Once the request is answered, the button is **Save and request in
  <provider>** (**Save and connect a <provider> account** when none is
  connected). It first saves the answered request and everything selected that
  does not depend on the permission being requested, as Approve does, and
  only then opens that provider's consent on the Accounts tab with the agent
  hand-off (`agent_client_id`, `agent_resource`). Operations that need that
  permission are chosen again after the provider grants it. A refused save
  stays on the review.
- While the request cannot be answered (no account can do what it asks), the
  button only opens the provider (**Request in <provider>**, **Connect a
  <provider> account**) and saves nothing. After the provider approves, **Continue -
grant it to <agent>** returns to this review for the new permission. Nothing
selected is held in the browser across that step: it is already on the Card.

## Delegated automation and provider-backed named services

The generic named-services MCP resource has two authorization layers and may
have a third provider prerequisite:

```text
managed MCP boundary
  resource + generic MCP tool + named_services:use
        |
        v
named-service boundary
  namespace + selected operation + namespace grants
        |
        v
connected provider boundary (only when declared)
  grantor's account + provider claims
```

The manual **Create automation access** screen projects the first two layers
from `connections.delegated_credentials.oauth.resources[]`. For a resource with
`named_services`, it submits:

```text
named_service_operations
  <resource>
    <namespace>
      [<existing descriptor operation>, ...]
```

`AutomationAccessService` validates the exact selection and stores a narrowed
copy of the descriptor's `named_services` policy in `GrantStore`. KDCube
Services uses that stored policy for its runtime `NamedServiceBoundaryCatalog`,
so unselected namespaces and operations are denied without a second registry.
Pointer-backed OAuth and `kst1` credentials resolve this record on
every managed call and refresh. Missing, expired, malformed, unavailable, or
mismatched live authority fails closed; a pointed credential does not recover
its older embedded grant snapshot.

A provider may separately publish `metadata.connected_accounts`. Connection
Hub renders those requirements and links to **Delegated to KDCube**, preserving
flat or operation-specific claim structure. This is presentation and consent
guidance only: provider discovery metadata and provider credentials are never
copied into the automation grant. The provider resolves the grantor's connected
account at call time.

## Project agent launch consent

A Project Board administrator selects their own account in Project Settings
and opens Manage launch consent in Connection Hub. The form grants the
project's current coordinator permission for the machines, runtime accounts,
and actions the person chooses. Set the maximum number of concurrent agents
and, optionally, when the consent expires.

**Hand over the coordinator role** lets the coordinator make another of the
person's agents coordinator. It is off until the person ticks it, and a consent
saved before this option existed does not include it. The form shows it only
when the project host answers `may_hand_over: true` for this person, and
Connection Hub refuses to save it otherwise
(`agent_launch_consent_hand_over_not_allowed`).
It goes with at least one launch action. The choice is stored in its own
column, not in the scope, so an earlier version of Connection Hub still reads
every consent and only leaves this action off.

Connection Hub records a new consent version on each save or revoke. The
project host asks for a decision for a specific machine, runtime account, and
action. Connection Hub checks the latest consent and the owner's live project
Cards. The coordinator uses its own Card.

**The consent stands until the person withdraws it or it expires.** It covers
what they approved, as the catalog version they approved it under described it.
When the catalog changes later, a start goes on and nobody is asked again:

| What changed since the approval | What the new Card gets |
| --- | --- |
| Only wording or grouping | everything that was approved |
| An operation or grant was added to the profile | everything that was approved; the new one is left out |
| One was removed | the rest |
| One is defined differently: it needs a grant nobody approved, or its grant means something else now | the rest |

Connection Hub names the approved rights that still stand, and the platform
keeps the new Card within them. The start is refused with
`consent_catalog_changed`, naming the change, when the saved catalog version
can't be read back, when nothing of the approval is left, when the terms of the
whole resource changed (`entry_bound`, `admin_only`, `identity_scope` and every
field that isn't compared right by right), or when the platform under the app
is an older one that can't keep a Card within a limit. A person who saves the
consent again approves the profile as it is then.

## Surfaces

- `named_service` (operations) — the whole `connections` contract.
- `connection_edges_list`, `connection_edge_upsert`, `connection_edge_remove`,
  `connection_edge_challenge_create`, `connection_edge_challenge_status`,
  `identity_resolve`, `identity_family_resolve`,
  `delegated_identity_scope_resolve` (operations) — connection-edge management,
  proof challenges, principal resolution, linked-family user-id expansion, and
  delegated credential identity-scope resolution.
- `telegram_connection_edge_complete` (public) — validates Telegram Mini App
  `initData` and completes a pending Telegram link challenge.
- `telegram_connection_edge_status`, `telegram_connection_edge_start`,
  `telegram_connection_edge_remove` (public) — Telegram-first Mini App linking:
  read current link, create a provider-proof challenge, and unlink the current
  Telegram subject.
- `federated_data_bus_claim` (public) — validates the promoted request auth
  context and returns a short-lived Socket.IO token for the Connection Hub
  widget's own live channel.
- `request_authenticate` (public) — platform/app request-auth selector endpoint:
  request envelope in, verified provider identity plus linked platform authority
  out.
- `authenticators_list`, `authenticators_upsert`, `authenticators_remove`
  (operations) — admin/widget APIs for request-authenticator metadata. These
  APIs reject secret values; use `secret_ref` and bundle secrets. Controlled
  surfaces carry `X-KDCube-Auth-Authority-ID` and
  `X-KDCube-Auth-Authenticator-ID`.
- `delegated_to_kdcube_catalog`, `delegated_to_kdcube_start_oauth`,
  `delegated_to_kdcube_connect_credential`, `delegated_to_kdcube_disconnect`,
  `delegated_to_kdcube_resolve` (operations) — current widget and server-side
  broker helpers for delegated external accounts.
  Disconnect requires verified complete grant pruning before removing the
  account; partial or unavailable pruning returns the retryable
  `account_binding_not_pruned` refusal and keeps the account connected. Some
  bindings may already have been narrowed. See the
  [disconnect response contract](../../../../products/connection-hub/apps/connection-hub@1-0/interface/README.md#request-payload-shapes)
  for response fields and the remaining concurrent/atomicity limits.
- `delegated_to_kdcube_oauth_callback` (public) — the shared OAuth browser
  redirect for delegated to KDCube providers such as Gmail and Slack.
- `delegated_admission` (public, disabled by default) — direct operation-level
  admission for a registered external backend. It requires an opaque delegated
  bearer plus a separate signed service proof and returns a service-scoped
  principal without provider credentials.
- `delegated_access_list`, `delegated_access_create`,
  `delegated_agent_grant_create`, `delegated_access_revoke` (operations) —
  list, issue, extend, and revoke delegated access. State-changing Connection
  Hub operations opt into proc's one-time CSRF contract for
  cookie-authenticated browsers, including grant, connected-account,
  connection-edge, authenticator, DCR-allowlist, email-account, and generic
  named-service mutations. Every effective POST operation is classified in
  `CSRF_PROTECTED_OPERATION_ALIASES` or
  `CSRF_EXEMPT_POST_OPERATION_ALIASES`; public protocol POSTs have a separate
  explicit exemption inventory. Explicit token and authenticated internal
  calls keep their existing request proof. Manual named-service access accepts the exact
  `named_service_operations[resource][namespace][]` selector.
- **A request the platform's limit refuses (W435).** The platform limits a
  person's requests per minute and per hour, Connection Hub and the board
  together, and answers 429 with `Burst limit exceeded (n/limit)` or
  `Hourly limit exceeded (n/limit)`. In the browser each CSRF-protected
  operation costs two requests: the one-time token, then the POST. When a
  Card link opened beside the board (a person's Control Card, from Team) is
  refused this way, the panel heads the notice **Too many requests.** and
  says the Card was not loaded because this account reached its request
  limit for one minute (or the hour), with the platform's reason, and to wait
  and try again. It says nothing about the Card itself: a refused request
  shows neither that the Card is missing nor that it exists. Every other
  failure keeps "does not exist or is not visible to this account" with
  Connection Hub's reason. The widget does not retry on its own. What the
  board side costs is in the Project Board client's own architecture
  documentation.
- **A provider sign-in tab opens inside the click (W435).** Every Connect asks
  Connection Hub to start the sign-in (a one-time token, then the start call)
  before it knows the provider's address. Safari blocks a window opened after
  those awaits, silently, so the tab is reserved first:
  `openPendingAuthorizationWindow` (`features/oauthWindow.ts`) opens a blank
  tab during the click, cuts its opener, and sends it to the provider when the
  address arrives. A failed start closes the blank tab, so none is left behind.
  When the blank tab itself was refused, one direct open follows; it reports
  "blocked" only when the browser really refused it (an open with the
  `noopener` feature returns no handle even when it succeeds, so the opener is
  cut on the handle instead). My Card's GitHub section then says to allow
  pop-ups for the site and press Connect again. My Card's GitHub section, the
  delegated-account panel and provider connections use it; the remote MCP
  panel reserves its tab the same way.
- `project_agent_card_get`, `project_agent_card_update`,
  `project_agent_card_apply_profile` (operations, W319) — open and change an
  agent's Card as someone other than its owner. The project host
  (`project_agent_card_authorize`) answers for the owner, a project admin, and
  a platform admin (read only); an owner's share is decided here. Every
  change is written under the owner's storage key with the acting person in a
  `project_agent_card_audit` provenance entry. A deployment without a project
  host answers 503 `project_agent_card_authorization_unavailable` (reason
  `project_agent_card_provider_not_configured`), not a denial.
- `project_control_card_get`, `project_control_card_update` (operations,
  W260) — read and change a project's Control Card as someone other than the
  person who created it (the creator's own `control_card_get` and
  `control_card_update` find only the creator's Cards). The project host
  (`project_control_card_authorize`) answers under the person's session with
  `via` `owner`, `project_admin` (a person whose project Card holds
  `project.control.update`) or `project_member` (read only), and names the
  Card's creator. Every change is written under the creator's storage key
  with the acting person in a `project_control_card_audit` provenance entry.
  - **The creator changes it here too** (W562 F3). On the creator's own path
    (`control_card_update`, `delegated_access_update`, applying a profile or
    adding operations) a W260 project Control Card (`issuer_kind` `project`,
    stored under its creator) is refused with 409
    `card_transactions_direct_write_refused` ("This project's Control Card is
    changed through its project: open it from the project in Problem Board.")
    and nothing changes, so every change is one the project allowed and is
    bounded by what the acting person may delegate. Only the creation's own
    first selection (`control_card_create` with `initial_profile`, while the
    Card is still at its creation revision) is written on the creator's path; the project's own writers (a person's Control, a
    Reset to the Control, an issuer-decided write) are unchanged. A managed project Control (`issuer_kind`
    `application`) is unchanged: its save goes through the project's own
    transaction (W578, W638).
  - **A save is refused only for what it adds.** On every project-held Card
    (the project Control Card, a person's Control Card, their My Card seed),
    the save keeps the grants the stored Card already carries and is refused
    only for a grant it adds beyond what the acting person may delegate. A
    grant counts as added when the Card did not carry it, or when an
    operation newly selected on the Card carries it. Removing permissions,
    renaming and accepting a changed descriptor need nothing beyond it. The
    refusal (`delegated_access_grants_not_delegable`) names those grants; on
    a person's Control Card it also carries the project host's reason
    (`reason`, from the membership answer's `delegation_bound`). The same
    holds for the platform roles of the Card's application-operations
    policy (`kdcube.application_operations`): a role the stored policy
    already carries stays (the project Control Card carries
    `kdcube:role:super-admin`), and only a role the save adds is refused
    (`application_roles_not_delegable`). When the Hub refuses a STAGE for a
    planner reason, it logs that reason's code beside the transaction.
  - **The save runs without the acting person's platform roles.** A Card
    offering a resource that only a role may choose (an admin-only resource)
    cannot be saved on this path; the creator's own path is unaffected.
  - A deployment without a project host answers 503
    `project_control_card_authorization_unavailable` (reason
    `project_control_card_provider_not_configured`), not a denial.
- **Who edits which Card in a project.** Cards held by a Project Board project
  (the project Control Card, each person's Control Card, each agent's project
  Card) are changed by that Project Board project's admins (the project's own
  admin role, not a KDCube user role), here in Connection Hub, which is the
  only Card editor: the board links to each Card and builds no editor of its
  own. A member changes only their own My Card, within their Control Card.
  Every other Control Card keeps its normal editing here. The full Project Board
  page comes with the public Project Board documentation (W340). The mechanics
  on this side:
  - `project_person_control_get` (W260) answers `viewer: {can_edit, reason}`
    from the same policy question an edit asks. A project admin gets
    `can_edit: true` and edits the Card here; the save goes through
    `project_person_control_update`. Anyone else reads it
    (`project_person_control_decided_by_admin`), and the editor says so up
    front: no Edit, Save disabled, the reason shown. The same up-front
    read-only view applies to another person's agent Card and to a project's
    Control Card reached through a project.
  - `project_control_card_attach`, `project_control_card_detach` (operations,
    W260) attach or detach a project's Control Card on an agent's Card that
    another person owns. Two host answers are needed: the project host's
    `project_control_card_authorize` with action `attach` (it names the
    Card's creator) and W319's agent answer (it names the owner; a project
    admin linking an agent that does not attend yet is accepted here and for
    no other agent-Card change).
    The Control Card side is the project host's `attach` answer: the owner or
    a project admin, or (W260) the agent's owner while linking their own agent
    (`owner_linking`, accepted by attach only; attaching only narrows) or
    while unlinking it (`owner_unlinking`, accepted by detach only, as part of
    leaving the project). Any other pairing is refused
    (`decision_via_cannot_bind`).
    The attach and detach questions name the agent Card (`access_id`) beside
    `control_id`, `project_ref` and `action`, so the host can check that the
    asker owns that agent; read and write questions do not.
  - The binding then records `holder_subject`, the Control Card's creator, and
    admission resolves the Control Card under it. Only the project path writes
    it, a foreign holder requires `and` composition (the Control Card only
    narrows), and the agent's owner cannot detach or replace it on the plain
    path (`control_card_held_by_project`). Bindings without a holder keep the
    rule that the Control Card is the Card grantor's own.
- `agent_card_share`, `agent_card_unshare`, `agent_card_shares` (operations,
  W319) — the owner shares an agent's Card with a named person at `view`
  (open read-only) or `edit` (also change it, and apply a profile such as
  coordinator), stops sharing, and lists the shares. The share is stored next
  to the Card (`cards/<access_id>/shares/`); an unshare leaves a `revoked`
  record, so it takes effect at once and the person is told why.
- `agent_card_shared_with_me` (operation, CSRF-exempt read, W319) — the
  agents shared with the signed-in person, and the shares revoked since;
  the project host reads it under the person's session for their pool. A
  widget link with `shared=1` opens a shared Card without a project.
- `email_accounts_status`, `email_connect_app_password`, `email_disconnect_account`
  (operations) — older iCloud-only email integration surface.
- `connections_settings` (widget) — the React/Redux settings UI.
- `site_config` (public) — what the standalone site shell needs before any
  user is signed in: the application id, site alias, widget alias, tenant,
  project, and the platform endpoints it bootstraps from. Nothing
  user-specific.

## Standalone site

Connection Hub also ships as its own site. The application declares a main
view (`ui/main`: `index.html`, `site.js`, `site-routing.js`, `styles.css`,
copied as-is at build)
and registers it as an application site:

```yaml
ui:
  main_view:
    src_folder: ui/main
    build_command: cp index.html site.js site-routing.js styles.css <VI_BUILD_DEST_ABSOLUTE_PATH>/
    site:
      enabled: true
      alias: connections     # served at /sites/connections/
      default: false         # true would also make it the runtime's root site
      hosts: []              # public hostnames that resolve to this site at /
      title: Connection Hub
```

The platform serves the shell at `/sites/<alias>/` (and at the root of every
host in `hosts`), sets `<base href>` accordingly, and injects a
`#kdcube-site-context` script carrying tenant, project, and application id.
The platform requires `proxy.route_prefix` to be non-root while any site is
enabled.

What the shell owns, and what it does not:

- It owns the page chrome (brand, tenant/project scope, identity, sign in and
  sign out, a link back to the platform) and the signed-out state. It
  bootstraps from `public/site_config`, then `/api/cp-frontend-config` and
  `/profile`, and re-probes on `kdcube-auth-changed`.
- Sign out posts the platform logout, then follows the `upstreamLogoutUrl` it
  answers (only an `http`/`https` address) to the identity provider's
  sign-out, which returns through the platform's signed-out route to the site.
  This is the same order as the platform chat, the board, and **Switch
  account**: without the provider sign-out, the provider's live session signs
  the next sign-in straight back in as the same account. With no provider
  sign-out the shell shows its signed-out state at once. Either way the
  sign-in card waits for a click and never signs in by itself.
- It hosts the `connections_settings` widget in an iframe served from the
  widget's own bundle route, so the widget resolves tenant, project, and
  application from its URL exactly as in every other host. The shell passes
  the widget's allowlisted direct-link fields into that iframe. A `?tab=` (or
  `#tab`) selects the tab, and an exact delegated Card selector such as
  `access_id`, `manual_access_id`, or `control_card_id` opens that Card. For
  example, `/sites/connections/?tab=delegatedAccess&access_id=<id>` opens the
  named Card. Unknown fields are not copied into the iframe URL.
- A `control_card_id` link also names how the Card is reached, and the widget
  reads and saves it on that path:
  - `control_card_id` alone: the creator's own Control Card
    (`control_card_get`, `control_card_update`). For a project's Control Card
    that save answers `card_transactions_direct_write_refused`; it is opened and
    saved from the project's link below (W562 F3).
  - `control_card_id` + `project_ref`: a project's Control Card, through the
    project (`project_control_card_get`, `project_control_card_update`), so
    any project admin can open and change it, not only its creator; a project
    member reads it.
  - `control_card_id` + `project_ref` + `target_subject` (or `invitation_ref`):
    a person's Control Card in the project (`project_person_control_get`).
- A `control_card_id` link opens with ONE server read. If it does not answer
  within 45 s the widget shows "Card unavailable. Connection Hub did not answer
  in time. Try again." with **Try again**; it never re-reads by itself. An
  answer that arrives later, while that open is still current, still opens the
  Card. **Try again**, or leaving the Card, retires the outstanding read: it no
  longer holds the editor busy, and its late answer or refusal changes nothing
  (it can never replace a newer Card the retry opened). A late refusal of the
  current read shows its own reason, not the timeout text.
- The **Open Control Card** button on a composed Card (W424) is keyed by the
  binding's `control_id`:
  - On a person's My Card (`source` `project-person`), the binding is
    project-held when its `issuer_kind` is `project` and its `issuer_ref` is
    a `work:project:` ref. Such a binding is read through the project and
    the person with `project_person_control_get`: `project_ref` is the
    binding's `issuer_ref`, `target_subject` is the My Card's
    `grantor_subject` (the viewer on their own Card, the linked person from a
    Team link). Without them, it opens nothing.
  - Any other binding keeps `control_card_get`.
  - The widget opens the result only when its id equals the binding's
    `control_id`, because `project_person_control_get` does not check it.
  - The label, the UUID and the My Card's own `access_id` never select the
    Card. On a My Card the head reads "Card composed with Control Card (AND)".
  - A stored issuer label that is only an account id or UUID is never shown
    as a Control Card's name.
- Because the widget route is authenticated and an iframe request is not a
  top-level navigation, the shell mounts the widget only after `/profile`
  confirms a session. Signed out, it sends the visitor to the platform
  sign-in page with `next` set to the site URL (`/signin/` by default, the
  page the platform's own widget bounce uses; `site.sign_in_url` overrides
  it) - automatically once per page load, so an expired session cookie heals
  without a click, and again on the Sign in button. The session itself is
  owned by the platform frontend; the shell only reads `/profile`.
- It answers the widget's `CONFIG_REQUEST` with the runtime configuration and
  relays `kdcube-auth-required` into the login flow.

Directly opening the widget as a page still works without the site:
`/api/integrations/bundles/<tenant>/<project>/connection-hub@1-0/widgets/connections_settings?tab=<tab>`
bounces a signed-out top-level navigation through the platform sign-in.

## Telegram Mini App embedding

Workspace hosts the Connection Hub widget in its Telegram Mini App Connect tab.
This uses the same widget handshake as scene-hosted widgets:

```text
Connection Hub iframe
  -> CONFIG_REQUEST(identity=CONNECTIONS_WIDGET)
Workspace Telegram host
  -> CONFIG_RESPONSE(config.authContext.headers)
Connection Hub iframe
  -> public Connection Hub APIs with promoted authContext.headers
```

The child iframe does not read `window.parent.Telegram`, does not know bot
tokens, and does not call Workspace APIs for Connection Hub work. It receives
an opaque header map and promotes it onto its own requests. Connection Hub then
validates the request through its authenticator modules.

For link completion, the child iframe creates a Connection Hub live channel:

```text
iframe -> federated_data_bus_claim
       -> short-lived Data Bus token backed by an actor UserSession
       -> Socket.IO session scoped to connection-hub@1-0
       -> telegram_connection_edge_start(live_event_session_id)
browser claim -> connection_edge_challenge_status
       -> explicit user confirmation
       -> connection_edge_challenge_claim(confirmed=true)
       -> connection_hub.edge.changed to the iframe session
       -> iframe reclaims/reconnects and refreshes link status
```

There is no polling in this flow. The browser-side claim returns normally for
the browser user, and Connection Hub separately signals the original Telegram
Mini App iframe that initiated the provider-proof challenge.

The Data Bus claim is owned by Connection Hub, not the host app. For unlinked
Telegram users it creates a low-authority actor session such as
`telegram_100200300`. After a link exists, the next claim keeps that actor id
and projects the linked platform authority into `session.identity_authority`.

The standalone browser claim page performs its own KDCube platform sign-in using
`/api/cp-frontend-config`; it does not depend on website auth code. The dated
implementation history is cataloged in the
[public journal pointer](../../../../journal/README.md).

See [the app interface](../../../../products/connection-hub/apps/connection-hub@1-0/interface/README.md) for the full contract and
prerequisites, [storage/README.md](storage/README.md) for storage boundaries,
and the [public journal pointer](../../../../journal/README.md) for build decisions.
