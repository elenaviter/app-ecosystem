---
id: connection-hub/frontend/application/storage
title: "Connection Hub Storage Map"
summary: "Physical storage map for connection-hub@1-0: descriptor and secret authority, shared app storage, user-scoped account state, Postgres metadata, and Redis durable-projection and live-protocol roles."
status: active
tags: ["connection-hub", "storage", "secrets", "postgres", "redis", "identity", "authenticators", "connections"]
keywords: ["connection edge projection", "platform principal cache", "delegated card storage", "capability catalog storage", "connected account secrets", "OAuth grant store", "Redis authority"]
updated_at: 2026-09-21
see_also:
  - ../../../connection-hub-architecture.md
  - ../../../package/delegated-cards.md
  - ../../../../../products/connection-hub/apps/connection-hub@1-0/interface/README.md
---

# Connection Hub Storage Map

This page owns the physical storage map. The semantic distinctions and surface
architecture are canonical in
[Connection Hub Architecture And Semantic Requirements](../../../connection-hub-architecture.md).

Connection Hub uses several storage surfaces on purpose. Do not collapse them
into one "connection store" or treat all Redis records as cache:

```text
bundles.yaml / descriptor authority
  non-secret deployment config:
    providers/apps, identity settings, active catalog source,
    descriptor authenticators, protected-service registrations

bundles.secrets.yaml / bundle secrets provider
  deployment secrets:
    OAuth client secrets, Telegram bot tokens, signing secrets,
    protected-service HMAC secrets, pairwise projection secret

Postgres
  request-authenticator metadata managed by the widget/admin API
    provider, row id, selector/verifier hints, secret_ref

shared app storage
  connection edges and link challenges in the current implementation
  immutable delegated-card revisions + current pointers
  immutable delegated-catalog versions + active pointer

user properties + user secrets
  connected-account metadata in properties
  provider access/refresh tokens and app-passwords in server-side user secrets

Redis
  live OAuth codes, clients, refresh/access bindings, credential handles
  digest-only, Redis-run-bound account-connect pointers
  replay/CSRF state, catalog/card projections, selector cache,
  named-service discovery, event delivery, coordination

deployment runtime secrets
  short-lived account-connect state and payload records
```

The security rule is strict: **Connection Hub metadata may reference a secret,
but must never store the secret value.** Secret values are read through the
bundle secret lifecycle with `get_secret("b:<path>")`.

## Ownership Matrix

| Object | Owner | Storage | Contains secrets? | Notes |
| --- | --- | --- | ---: | --- |
| Delegated integration connector app config | operator/admin | `bundles.yaml` effective app props | no | `connections.delegated_to_kdcube.providers.<provider>.connector_apps`, `identity.authenticators[]`, visibility config. |
| OAuth connector app secret | operator/admin | `bundles.secrets.yaml` or configured bundle secrets provider | yes | `connections.delegated_to_kdcube.providers.<provider>.connector_apps.<connector_app_id>.client_secret`. |
| Telegram bot token | operator/admin | `bundles.secrets.yaml` or configured bundle secrets provider | yes | Referenced from `identity.authenticators[].secret_ref`, e.g. `identity.authenticators.telegram_kdcube_ref.bot_token`. |
| Request-authenticator row | Connection Hub | Postgres | no | `connection_hub_request_authenticators`; stores metadata and `secret_ref` only. |
| Identity link | Connection Hub | shared app storage | no | Current implementation uses `connections/connection-edges.json`; maps a verified authority subject to a platform user. |
| Identity-link challenge | Connection Hub | shared app storage | no | Current implementation uses `connections/connection-edge-challenges.json` for short-lived proof flows. |
| Delegated card revision and current pointer | Connection Hub delegated authority | shared app storage | no | Immutable revisions under `delegated-cards/v1`; current pointer is the durable live authority. |
| Capability catalog version and active pointer | Connection Hub delegated authority | shared app storage | no | Immutable versions plus self-contained `active.json` under `delegated-catalog/v1`. |
| Connected-account metadata | Connection Hub delegated-to-KDCube | user properties | no | Provider, connector app, external subject, claims, status, and credential handle. |
| Connected-account credential | Connection Hub delegated-to-KDCube | server-side user secrets | yes | OAuth tokens and app-passwords use the same broker contract. They are never stored in descriptors or returned to browsers. |
| Account-connect OAuth attempt | Connection Hub delegated-to-KDCube | deployment runtime secret plus Redis pointer | yes, in runtime secret only | The short-lived secret contains the opaque signed state reference and the account-connect payload; the state the provider carries names nothing of the connection. Redis contains only the state digest, opaque secret reference, purpose, expiry, and creating Redis `run_id`; claim consumes the pointer once and a restarted or restored Redis run invalidates it. |
| External MCP upstream OAuth transaction | Connection Hub external-MCP connector | shared app storage pointer plus server-side user secret | yes, in user secret only | Shared storage contains the SHA-256 state digest, owner, secret reference, and expiry. PKCE, automatic-registration or provider-console client material, endpoints, and the raw transaction remain in the single-use user secret. |
| External MCP upstream OAuth credential | Connection Hub external-MCP connector | server-side user secrets | yes | Access token, refresh token, token endpoint, optional client secret, non-secret client-source marker, and revocation endpoint share the connector credential reference. Refresh rotation updates this secret under a connector lock. |
| OAuth authorization code, refresh record, and access-grant binding | Connection Hub delegated OAuth | Redis | yes, bounded protocol state | Codes are single use; refresh records rotate; opaque access tokens resolve through a hashed grant binding and current card pointer. |
| Delegated-card credential handle | Connection Hub delegated authority | Redis | yes, bounded live handle | Kept separately from durable card authority and expires with the card/credential. |
| Card/catalog serving projection | Connection Hub delegated authority | Redis | no | Rebuildable from committed shared app storage; active reads accept the current Redis run and sortable durable version. |
| Connection-edge principal projection | Connection Hub identity | Redis | no | Carries the live Redis run and monotonic durable edge revision; a miss reads through from `connection-edges.json`. |
| Authority-provider discovery generation | KDCube registry source-change and read-through adapter | Redis | no | One atomic, complete generation per bundle. Every record carries the live Redis run; a later generation removes declarations absent from the bundle manifest. |
| Direct-admission nonce | Connection Hub direct admission | Redis | no | Single-use `(service_id, nonce)` replay record; admission fails closed when this store is unavailable. |
| Protected-service registration | operator/admin | effective app props | no | Binds a service id and `secret_ref` to catalog resource selectors only. |
| Protected-service signing and identity-projection secrets | operator/admin | app secret provider | yes | Per-service HMAC secret plus separate deployment projection secret, each at least 32 bytes. |

## Request-Authenticator Metadata

The widget-managed request-authenticator table is provisioned by
`connection_hub.hub.authenticator_store` in
the tenant/project Postgres schema:

```text
<schema>.connection_hub_request_authenticators
  authenticator_id   text primary key
  tenant             text
  project            text
  bundle_id          text
  provider           text
  authority_id       text
  connection_id      text
  label              text
  enabled            boolean
  role_providing     boolean
  subject_namespace  text
  secret_ref         text
  selector           jsonb
  verifier           jsonb
  properties         jsonb
  created_at         timestamptz
  updated_at         timestamptz
  deleted_at         timestamptz
```

Example row:

```json
{
  "authenticator_id": "telegram.support",
  "provider": "telegram",
  "authority_id": "telegram.support",
  "connection_id": "telegram.support",
  "label": "Support bot",
  "enabled": true,
  "role_providing": false,
  "subject_namespace": "telegram",
  "secret_ref": "identity.authenticators.telegram_support.bot_token",
  "selector": {},
  "verifier": {},
  "properties": {
    "where": "built-in",
    "definition": {
      "bot_username": "support_bot"
    }
  }
}
```

`authority_id` is the identity/grant realm. KDCube-controlled surfaces should
carry `X-KDCube-Auth-Authority-ID` and `X-KDCube-Auth-Authenticator-ID`.
`role_providing` should be
`false` for linked external providers such as Telegram; platform roles come
from the linked platform principal, not from the Telegram-local role.

The corresponding secret value belongs in bundle secrets:

```yaml
bundles:
  items:
    - id: connection-hub@1-0
      secrets:
        identity:
          telegram:
            bot_token_support: "<TELEGRAM_BOT_TOKEN>"
```

`authenticators_upsert` rejects payloads that contain secret value fields such
as `secret_value`, `bot_token`, `client_secret`, `signing_secret`, or `api_key`.
The API accepts only `secret_ref`.

## Descriptor-Defined Authenticators

Operators can also define immutable deployment rows in app config:

```yaml
identity:
  authenticators:
    - id: telegram.kdcube_ref
      provider: telegram
      authority_id: telegram.kdcube_ref
      where: built-in
      enabled: true
      role_providing: false
      secret_ref: identity.authenticators.telegram_kdcube_ref.bot_token
      definition:
        label: KDCube Ref Telegram bot
        bot_name: kdcube-ref
        bot_username: kdcube_doc_bot
        web_app_auth_max_age_seconds: 86400
```

For compatibility, the app also reads:

```yaml
identity:
  telegram:
    authenticators:
      - id: telegram.kdcube_ref
        provider: telegram
        secret_ref: identity.authenticators.telegram_kdcube_ref.bot_token
        enabled: true
```

Runtime rows are the merge of descriptor rows and Postgres rows. When ids
collide, the Postgres row wins for runtime behavior. The UI marks descriptor
rows as `source=config` and Postgres rows as `source=postgres`.

## Connection Edges And Challenges

Identity links are the authority bridge:

```text
verified provider subject
  telegram:100200300
      |
      v
platform user id
  a1b2c3d4-...
```

The current implementation keeps connection edges and one-time challenges in
shared app storage through `connection_hub.hub.edges`. The active
issuer/subject-to-platform-user lookup is projected into tenant/project-scoped
Redis through `connection_hub.hub.edge_cache`, so every runtime worker sees
the same mapping without reading the JSON file on each request. The projection
key is the verified authority and subject rather than a token, so token rotation
keeps the same mapping. It is rebuildable and contains no token or user profile.
Connection-edge and challenge mutations require Redis and hold one
tenant/project mutation lock while updating the current shared JSON store.
Authentication cache misses wait on the same lock before reading that store;
ordinary projection hits are lock-free. Unlink removes the projection before
changing the durable edge, so another worker cannot serve a stale mapping
during the mutation.
Those records do not contain platform roles. Role/economics authority is
resolved after the link points at a platform principal.

The edge-store interface is replaceable. A host can move edges and challenges
to another durable store without changing their semantic contract. Do not move
secret values into the edge records.

## Delegated Accounts

Delegated account connections are separate from connection edges:

```text
platform user id
  -> Gmail/Slack/iCloud account token
```

These tokens let automation act on a user's connected account. They do not prove
platform identity and must not grant platform roles.

The portable Connection Hub store splits these records deliberately:

```text
user properties
  delegated_to_kdcube.account_index
  delegated_to_kdcube.accounts.<account-id>

server-side user secrets
  delegated_to_kdcube.credentials.<credential-id>
```

KDCube supplies the user-property and user-secret backend. Deployment OAuth
connector app secrets stay in app secrets and are not copied into user records.

## Delegated Cards And Catalog

Cards and the catalog are durable, versioned authority under the app storage
root:

```text
delegated-cards/v1/grantors/<subject-hash>/cards/<access-id>/
  revisions/card_revision_<stamp>_<revision>_<hash>.json
  current.json

delegated-catalog/v1/
  versions/<catalog-version>.json
  active.json
```

Card and catalog Redis rows are serving projections. A reader restores a
missing projection from the committed revision or version. Publishing and
editing commit durable state before projecting it.

The active catalog projection carries the Redis `run_id` beside its sortable
catalog version. `INFO`, the run id, and the active row are read in one Redis
transaction. A restored prior-run row is a miss, and durable read-through may
replace it even when the snapshot contains a lexically newer version. Within
one run, compare-and-set keeps a delayed older publication from replacing a
newer active catalog. Historical version keys remain immutable by version.

A changed catalog never leaves the previous one serving. Publication drops the
active row and its check form before it makes the new catalog durable; if that
drop fails, nothing is published. If installing the new projection then fails,
publication drops them again and fails; a reader goes to the durable copy,
which is the new catalog. Before this, a failed install kept the previous
catalog serving until its residency ran out (300 s by default), a kept answer
on a guarded surface.

Connection-edge projections use the same live-run boundary and add the
durable edge store revision. Publications compare revisions within the run;
authentication reads through to the durable edge under the shared mutation
lock after a miss. The edge store advances its revision for every upsert and
removal, including legacy rows whose initial revision derives from their
durable update timestamp.

Authority discovery is a complete bundle-manifest projection. Registry source
changes publish the changed provider generations and clear declarations removed
from the source. Each record carries one publication generation and Redis
`run_id`; per-bundle publication records carry the manifest digest. Authority
ids and bundle ids use SHA-256 key identities, preserving the full identifier
without key-name collisions. All keys for one tenant/project carry one Redis
Cluster hash tag, and replacement scripts receive every record key through
`KEYS`.

The complete-generation epoch carries the source digest, bundle ids, authority
ids, and Redis `run_id`. A reader obtains the member set, then reads `INFO`, the
epoch, and provider records in one Redis transaction. It recomputes the source
digest from those records and accepts the generation only when all parts agree.
A missing, incomplete, or prior-run generation reads through to the durable
registry manifests, returns that source view, and refills the projection.
Durable-source loading and complete reconciliation share one tenant/project
coordination lease so source-change and recovery writers cannot commit in
reverse order. V1 key-part records are removed during source reconciliation.

Credential handles are intentionally separate from card authority. A durable
card says what may be done; a bounded live handle is still required to prove a
current caller.

## Redis: Projection, Protocol State, And Coordination

Redis has three roles:

```text
rebuildable projections
  active card/catalog projections, authenticator selector cache

TTL-bounded protocol authority
  OAuth authorization codes, dynamic client registrations, refresh records,
  access-token grant bindings, card credential handles, consent CSRF,
  direct-admission replay nonces

run-bound secret pointers
  digest lookup for account-connect state; the payload remains in the
  deployment secret provider and an older Redis run cannot claim it

coordination and delivery
  discovery, events, locks, pending demand/event state
```

The second group is not reconstructable cache. Losing it invalidates the
affected OAuth credential or in-flight protocol. It must never produce an
implicit allow. Durable card/catalog state can restore authority documents,
but it cannot recreate a lost bearer binding or credential handle.

Account-connect state is a split record of two Redis keys, both with the
attempt's TTL:

- **The pointer**, `kdcube:connection-hub:{tenant}:{project}:delegated-to-kdcube:oauth-state:<state-sha256>`,
  keeps its established prefix. It is transactionally claimed once and records
  the creating Redis server `run_id`.
- **The payload**, `{tenant}:{project}:kdcube:connection-hub:delegated-to-kdcube:oauth-state:payload:account-connect:<ref>`,
  is new and app-owned, so it is scoped tenant-first through the platform's
  `ns_key`. It is sealed with AES-GCM under a key derived from the
  account-connect state secret (`connections.delegated_to_kdcube.oauth_state_secret`),
  using the platform's `RedisOneTimeStatePayloadStore` (namespace
  `account-connect`), and it is deleted after the claim.

An abandoned attempt simply expires. The payload is deliberately not kept in
the deployment's secret provider: a secret manager has no expiry and bills each
record for a month, so attempts nobody completes would accumulate there.

**Failure outcomes** are coded and safe. The start route returns
`{"ok": false, "error": <code>, "message": <reason>}`, and the callback page
shows the reason and `Reason code: <code>`. The server logs the code and the
error type, never the error text.

| Code | When | What the person does |
| --- | --- | --- |
| `account_connect_state_unavailable` | Redis is unreachable or errors, or the state secret is missing | Starts the connection again once the service recovers |
| `account_connect_state_secret_unavailable` | The account-connect state secret (`connections.delegated_to_kdcube.oauth_state_secret`) is not configured, so a state can be neither signed (start) nor verified (callback) | Waits for the operator to configure it |
| `account_connect_attempt_unavailable` | The attempt is unreadable, unknown, already used, fenced by a Redis restart, or was written by an older release | Starts the connection again |
| `account_connect_attempt_expired` | The signed state's own expiry has passed when the callback arrives | Starts the connection again |
| `account_connect_failed` | Any other callback failure, for example a state whose signature does not verify, or a provider exchange error. The page never shows the exception text, and the server log keeps the detail | Starts the connection again |

**Moving a deployment from an older release:**

- **Attempts in flight during the upgrade:** older releases kept the payload
  in the `login-attempts` runtime namespace of the secret provider. The pointer
  prefix is unchanged, so such an attempt is still found, but its payload is
  not in Redis. The callback answers `account_connect_attempt_unavailable`, and
  the person starts the connection again. No pointer moves, so nothing needs to
  drain.
- **The leftover `login-attempts` records** are no longer purged by anything:
  the purge ran through this store. The deployment's operator owns them and
  removes them once, after the release is live, by the bounded steps in the
  platform's
  [server-side login README](https://github.com/kdcube/kdcube/blob/main/app/ai-app/docs/service/auth/server-side-login-and-platform-session-README.md)
  ("Moving a deployment from an older release").

This version needs a platform release that ships
`kdcube_ai_app.infra.redis.one_time_state`. Deploy that platform first.

Connection Hub also uses Redis as a short-lived selector cache for
request-authenticator metadata:

```text
identity.authenticator_selector_cache
  enabled: true
  ttl_seconds: 30
```

The authenticator selector cached payload is only the merged metadata rows used for
candidate selection. It does not cache Telegram proof validation, connection-edge
resolution, platform roles, delegated-account tokens, or authorization results.
`authenticators_upsert`, `authenticators_remove`, and descriptor bootstrap
invalidate the cache.

## Direct Admission State

Externally managed credentialless Card mutations may also use descriptor-owned
`connections.delegated_credentials.issuer_authorities` ports. Only opaque provider
coordinates and secret references belong in that configuration. Actual-candidate
reservations, nonce replay claims and terminal receipts belong to the external
authority's shared/durable store, not a Hub module-level cache or browser payload.
The Hub retains the existing Card revision store and invokes fresh revalidation
inside its target mutation lock before effects. See [issuer-managed writes](../../../issuer-managed-writes.md)
for the separate store boundaries and unconfirmed terminal outcomes.

Direct protected-service admission adds no card or catalog store. It reads the
same access binding, current card, and active catalog used by managed REST/MCP
guards. Its additional state is:

- descriptor-owned service id, resource selectors, and `secret_ref`;
- per-service signing secret in app secrets;
- deployment pairwise-subject projection secret in app secrets;
- Redis replay nonce with bounded TTL;
- ordinary runtime decision logs without the bearer or secret values.

See the
[direct protected-service admission contract](../../../connection-hub-architecture.md#direct-protected-service-admission)
for the wire protocol and trust boundary.
