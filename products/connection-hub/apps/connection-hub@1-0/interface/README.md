---
id: connection-hub-interface
title: Connection Hub Interface
summary: Documents the authenticated operations, public proof/OAuth/admission routes, user-owned external MCP proxy, named-service provider, and browser widget exposed by the Connection Hub app.
tags:
  - connection-hub
  - interface
keywords:
  - Connection Hub operations
  - OAuth routes
  - named-service provider
  - external MCP proxy
  - invocation policy
updated_at: 2026-09-24
see_also:
  - ./connection-hub.openapi.yaml
  - ../../../../../docs/connection-hub/connection-hub-architecture.md
  - ../../../../../docs/connection-hub/frontend/application/README.md
---

# Connection Hub Interface

`connection-hub@1-0` exposes authenticated `operations` aliases, public
proof/auth/OAuth/admission routes, one `connections` named-service provider,
one delegated external-MCP proxy, and one widget.
The OpenAPI file
[connection-hub.openapi.yaml](connection-hub.openapi.yaml) documents the
operations and callback routes in detail; this README is the human contract.

Every POST `operations` body is wrapped as `{ "data": { ... } }` by frontend
callers. Responses are platform-wrapped; unwrap the property named by the
operation alias.

The semantic distinctions, storage authorities, and trust boundaries are
canonical in the
[Connection Hub architecture](../../../../../docs/connection-hub/connection-hub-architecture.md).

## Browser surfaces

The Connections settings widget is a separate React/Redux browser app served from
`ui/widgets/connections` and controlled by `ui.widgets.connections_settings`:

```text
/api/integrations/bundles/{tenant}/{project}/connection-hub@1-0/widgets/connections_settings
```

The widget reads/writes through the operations below. It shows connection
edges, connected accounts, delegated caller cards, invocation policy, and
user-owned external MCP connectors while keeping their semantics separate. It
never returns provider or connector credentials; it only submits them into
Hub-owned server-side stores.

## Connection-edge vs delegated account contract

```text
connection edge
  provider + provider_subject -> platform_user_id
  purpose: prove and route the platform principal

delegated account connection
  platform_user_id + provider account -> token/claim
  purpose: let automation act for the user
```

`identity_resolve` returns a principal envelope. The `role_resolution` field is
reserved for a platform principal/role resolver. The app's configured
`identity.role_bindings` mode is a local fixture only; consumers must not treat
Connection Hub as the final role authority.

The current manual connection-edge form is a development/onboarding fixture. A
production auth bridge must first verify the external proof (OAuth profile,
Telegram login signature, signed app webhook, etc.) and only then call
`identity_resolve` for that verified `provider + provider_subject`.

## API aliases (operations route)

All are authenticated (`PlatformAuth`) and visibility-gated by
`visibility.api.<alias>.{user_types,roles}`.

| Alias | Method | Route | Purpose |
| --- | --- | --- | --- |
| `named_service` | POST | operations | Serves the whole `connections` named-service contract (provider/about/capabilities, object list/get/action/resolve, `connection.get_token`, start/disconnect). |
| `connection_edges_list` | GET | operations | List external identities linked to the current platform user. |
| `connection_edge_remove` | POST | operations | Remove one external connection edge from the current platform user. |
| `connection_edge_challenge_create` | POST | operations | Create a short-lived one-time proof challenge for the current platform user. |
| `connection_edge_challenge_status` | POST | operations | Read a proof challenge without claiming it. Platform-first challenges are limited to their platform user; provider-first pending challenges can be previewed by the currently signed-in platform user before explicit confirmation. |
| `identity_resolve` | POST | operations | Resolve a verified external identity (`provider`, `provider_subject`) to a platform principal envelope. |
| `identity_family_resolve` | POST | operations | Resolve the current actor/platform user to the linked identity family: platform authority identity, provider/integration identities, and canonical user ids for aggregation. |
| `delegated_identity_scope_resolve` | POST | operations | Resolve a verified delegated credential envelope to the grantor user ids allowed by its delegation edge and identity scope. |
| `authenticators_list` | GET | operations | List Connection Hub authenticator modules/configured rows and secret-reference status. Secret values are never returned. |
|`authorities_describe`|GET|operations|Administrator: the deployment's sign-in authorities. The platform's app-defined selection (`assembly.yaml` `auth.connection_hub.provider_id`), the runtime authenticator built from it, its login lane, referenced authenticator and accepted pools (mixed mode); every authority and provider of this app's `authority_registry` with its descriptor path; and the authenticators apps registered at load. Read-only; no token, cookie name or secret reference is returned.|
|`authority_provider_validate`|POST|operations|Administrator: check an editing buffer (one provider block as YAML) before applying it: parsed, secret-bearing keys merged from the file where the buffer says `<unchanged>`, validated as a provider the platform can resolve, and rendered as the pane shows it. Writes nothing.|
|`authority_provider_set`|POST|operations|Administrator, CSRF: apply the buffer to the staged `bundles.yaml` through the platform's descriptor editor: one provider block replaced under a file lock, comments and every other key kept, a `.bak-<stamp>` beside the file, secret-bearing keys merged from the file; refuses a dropped secret key unless `allow_secret_removal`. Publishes a value-free `auth/providers` platform-settings event. `activation` is `live` when ingress received it, `refresh` when no listener did, and `none` when the file already held the submitted block.|
|`platform_sign_in_set`|POST|operations|Administrator, CSRF: select another app-defined sign-in provider by changing `auth.connection_hub.provider_id` under a file lock in the staged `assembly.yaml` (backup beside it). It also restores `auth.type: bundle` if needed. The operation publishes an `auth/lane` platform-settings event for observability; the lane applies on a runtime refresh by design.|
| `authenticators_upsert` | POST | operations | Create/update a Postgres-backed authenticator metadata row. Accepts authenticator selector metadata, `role_providing`, and `secret_ref`; rejects secret values. |
| `authenticators_remove` | POST | operations | Soft-delete a Postgres-backed authenticator metadata row. Descriptor-defined rows are not removed through this API. |
| `dcr_allowlist_get` | GET | operations | Admin: read the OAuth dynamic-client-registration redirect allowlist (configured, effective, defaults). |
| `dcr_allowlist_set` | POST | operations | Admin: replace the DCR redirect allowlist. Absolute URIs only; `http` restricted to loopback hosts; empty list falls back to defaults. |
| `delegated_to_kdcube_catalog` | GET | operations | Catalog of providers → connector apps → user accounts, with connected/configured flags. |
| `delegated_to_kdcube_start_oauth` | POST | operations | Begin OAuth for `provider` + `connector_app_id`; optional selected claims. Returns an authorize URL. |
| `delegated_to_kdcube_connect_credential` | POST | operations | Store a non-OAuth credential, such as an iCloud app-specific password, as a user-scoped connected account delegated to KDCube. |
| `mailbox_connect` | POST | operations | Verify an Other mailbox over TLS before connecting it to the signed-in person. |
| `delegated_to_kdcube_disconnect` | POST | operations | Disconnect a user account (`provider`, `account_id`). |
| `delegated_to_kdcube_reach` | POST | operations | What a provider's app may open with one connected account (`account_id`), read with that person's own key: `login`, `setup_url` (the provider's page that installs the app) and `owners`, each with `settings_url`, `all` and `repositories` (`name`, `private`, and `read_only` where the person may not save). `creates`: the app may create a repository for this owner. `unread`: the provider told nothing about this owner; `more`: the list was cut. Only for a provider where signing in and opening are two steps (GitHub), else `reach_not_available`. |
| `delegated_to_kdcube_create_repository` | POST | operations | Creates one private, empty repository (`name`) in the person's own GitHub account (`account_id`), at their press: `repository` with `name` and `private`. GitHub is asked once. Nothing was made with `name_invalid`, `name_refused`, `try_later` (GitHub's limit for calls) or `creation_not_allowed` (then GitHub's own form is the way); with `outcome_unknown` it may exist, so read `delegated_to_kdcube_reach` before asking again. |
| `delegated_to_kdcube_resolve` | POST | operations | Resolve a delegated-to-KDCube credential for code acting on behalf of the current authenticated user. Secret values are returned only to server-side callers. |
| `delegated_access_list` | GET | operations | List automation credentials and the configured resource/grant catalog. Named-service resources include their descriptor-backed namespace operation tree and provider-declared connected-account requirements. Each item also carries `caller_profile` and `stable_identity` for a resident agent card, `resource_acceptance` (the descriptor revision and digests each resource was accepted at), `resource_offers` (which other resources may join the card and why the rest may not), and `catalog_drift.resources` plus `catalog_drift.changed` for per-resource drift and suspended operations. With the query `invocation_policies=omit` the items carry no `invocation_policies`. |
| `delegated_access_create` | POST | operations | Mint a short-lived KDCube automation bearer bounded by exact `resource_grants`, `resource_operations`, optional `named_service_operations`, and bounded Card `properties`. Application API selections use app-scoped operation references in `resource_operations["*"]`, a selected delegated role in `resource_grants["*"]`, and the `kdcube.application_operations` policy marker. The flat top-level `operations` list is derived for compatibility. |
| `delegated_access_update` | POST | operations | Replace or preserve the selected dimensions and bounded `properties` of an existing owner-scoped Card in place. The credential remains bound to the same `access_id`. A descriptor-synchronized app-agent Card accepts either `selected_capabilities` or `reset_to_control_defaults: true` with `expected_card_revision`; reset restores the linked descriptor Control Card's current defaults while preserving user-connected MCP resources and account scope. Worker Agent Cards reject reset because their Control Card is a ceiling rather than their default. An Agent Card's save changes the defaults for new conversations and keeps what was already granted, so a conversation that chose a permission keeps it; with `revoke: true` the save also withdraws every permission the selection leaves out, from every conversation of that agent at once (the widget's "Save and revoke unticked", after a confirmation). `revoke` is not accepted with `reset_to_control_defaults`. A descriptor Control is held by its application, not by a user: a platform administrator reads and saves an application's shared descriptor Control by naming its holder in `holder_subject` (`application-authority:<digest>`), which Connection Hub checks against the Control's own issuer reference; `control_card_get` and `control_card_update` take the same field. A platform administrator sends `return_to_descriptor: true` with `expected_card_revision` on an administrator-edited descriptor Control Card to hand it back to its descriptor: the edited mark is cleared and the accepted descriptor evidence is marked stale in one Control revision, and the application's next publication (its deployment or reload, an administrator opening the Control, or a user's turn the Hub refuses as not current) seeds the Control from the current descriptor. Optional `accepted_operations` (`{resource: [operation]}`) accepts a changed descriptor for exactly those selected operations; every other changed selected operation stays suspended. Application API edits preserve the explicit selection marker, including when the reviewed selection is empty. An owner's Save of an agent Card keeps held choices outside its Control unless `removed_outside_control` (`{resource: {namespace: [operation]}}`) names them; it is refused with `agent_capability_control_unavailable` (retryable) when the Control cannot be read. |
| `descriptor_controls_migrate` | POST | operations | Platform administrator only (`platform_admin_required`). Moves a deployment from per-user descriptor Control copies to the one shared Control per agent. The default is a dry run: `shared_controls`, `per_user_copies`, `administrator_edited_copies`, `shared_to_publish` (agents with copies but no shared Control yet), and `copies`, each with `agent`, `owner`, `control_id`, `administrator_edited`, `differs_from_shared`, `bound_agent_cards`, `expired_agent_cards` (of those, the expired ones) and `own_connectors_lost`. An apply (only in the Card-writer process, else `card_writer_process_required`) asks each `shared_to_publish` agent's application to publish its shared Control (the row's `shared_publication` and the `shared_publication_<outcome>` count say how it went; that agent's copies are kept until the next run), and rebinds every unexpired Agent Card still on its owner's copy to an existing shared Control and revokes the copy; an expired Card is left for its owner's next sync, which renews it onto the shared Control; `counts` names `agent_cards_rebound`, `agent_cards_left_expired`, `copies_revoked` and `copies_revoked_with_expired_cards`. Copies are listed, never carried over; a second apply finds nothing. Each dry-run row also carries `changes`, per differing field: `{gains, loses}` for `resource_grants`, `resource_operations` and `named_service_operations`, and `{changed}` (names only) for `properties`. The dry run returns `report_digest`; the apply requires it as `expected_digest` (else `migration_digest_required`, 400). The apply reads the store once, refuses with `migration_state_changed` (409, with the current `report_digest`) and writes nothing when that read's digest differs, and plans every write from that read: each rebind commits at the Agent Card's read revision and reserves the source copy and the shared Control at their read revisions in the same transaction; each revoke commits at the copy's read revision and only while no unexpired Agent Card is bound to it, checked inside the copy's mutation section. A write that does not hold is skipped (`rebind_skipped_changed`, `revoke_skipped_changed`, `revoke_skipped_bound`; the row names `card_changed_since_review`, `source_copy_changed_since_review`, `shared_control_changed_since_review`, `copy_changed_since_review` or `copy_bound_since_review`). Copies of an agent whose shared Control the apply published are kept for the next run (`skipped_shared_published_this_run`). An applied report echoes `reviewed_digest`. Each apply is logged with the administrator, the digest, the outcome and the counts. |
| `control_cards_list` | GET | operations | Any signed-in user. The Control cards tab: `native` (`{shared, copies}`, the descriptor Controls; `null` unless the viewer is a platform administrator) and `managed` (the other active Control Cards the viewer may read: their own, and for a platform administrator also an application's). Each row has `control_id`, `label`, `issuer_kind`, `issuer_ref`, `holder` (`application`, `you`, `user`), `revision` and `bound_agent_cards`; a shared row adds `unused`, a copy adds `owner`. Never a credential. |
| `project_person_control_get` | POST | operations | Read one project-held live-person or pending-invitation Control Card. Live coordinates are `project_ref` + `target_subject`; pending coordinates are `project_ref` + `invitation_ref` + deterministic `control_id`. The authenticated actor is authorized by the host-bound `ProjectAuthorizationPort`; payload identity or role claims confer no authority. |
| `project_person_controls_get` | POST | operations | Read several live people's project Control Cards in one read: `project_ref` + `target_subjects` (at most 200). Each person is authorized and answered exactly as `project_person_control_get` answers that person, in `people[]` in the order asked; the answers share the viewer's authority, each membership, and one read of the active catalog and of each saved catalog version, so a read of one person and of ten makes the same catalog reads and every Card is shown against the same catalog. Nothing is kept after the read. |
| `project_person_control_create` | POST | operations | Create a deterministic project-held Control Card with an exact initial catalog selection. A live-person request supplies `target_subject`; the lifecycle records the identity edge and creates a My Card with the same selection as the Control Card, which the person may later narrow. A pending request supplies `invitation_ref` and `target_email`; only the normalized email digest is retained, and no person Card or edge exists before binding. Composition is fixed to `and`. Live-person `migration` and `project_creation` origins admit their one-shot My Card seed. |
| `project_person_control_update` | POST | operations | Replace selected dimensions of one live-person or pending-invitation Control Card under Card and catalog revision preconditions. The authorization decision supplies the exact delegable ceiling. A live target cannot update her own Card; a pending invitation has no target identity. Composition remains fixed to `and`, and every applied change records an immutable field-level audit event. |
| `project_person_control_revoke` | POST | operations | Revoke one live-person or unbound invitation Control Card under the same exact host decision. Live revocation ends the identity edge and both Cards stop contributing authority. Pending revocation consumes no identity and prevents later binding. |
| `project_person_control_bind_invitation` | POST | operations | Bind a provider-verified pending invitation to the signed-in person. Exact project, invitation, pending Card id, person, and email-digest evidence are required. A compare-and-swap first consumes the pending Card with durable binding evidence; only the winning claim may create the deterministic live Control Card, the person's initial My Card with the full reviewed selection, and the project identity edge. Exact retries repair person-side writes after a successful claim without resetting later user narrowing. |
| `project_person_control_bind_project` | POST | operations | Bind one existing person's project Control Card under the project's Control Card, which the project host names in its decision (`project.person_control.bind_project`); the request names only `project_ref` and `target_subject`. Idempotent; the answer names this person's `outcome`: `bound`, `already_bound`, or a refusal such as `p_conflict` (bound to another live project Control) or `p_invalid`. |
| `project_person_my_card_seed` | POST | operations | Replace the selection in an untouched My Card for an existing-person migration or a new-project creator. The authenticated actor must be a project administrator, and the Control Card must carry exactly one immutable `migration` or `project_creation` origin. Connection Hub reconciles the submitted selection with the active catalog, intersects every resource, operation, named-service, and account dimension with the current Control Card, and writes no unrelated Card field. Revision 1 plus a durable seed marker makes the operation one-shot and exactly replayable. Every newly created My Card otherwise begins with its Control Card's selection. |
| `project_person_github_key_link` | POST | operations | Link the signed-in person's GitHub connection (the `github.app` provider) to their My Card for `project_ref`; `account_id` chooses when more than one is connected. The agents this person owns use it while they attend the project. The link names the account, never a token. Refusals: `github_not_connected` (with the `connect` hint), `github_account_choice_required`, `github_provider_not_configured`. |
| `project_person_github_key_unlink` | POST | operations | Remove the GitHub link from the person's My Card for `project_ref`. The GitHub connection itself stays. |
| `project_person_github_key_status` | POST | operations | For `project_ref`: `connection_state` `connected`, `needs_reconnect` or `not_connected`; the login; the refresh expiry; the commit email; and, for the `repositories` given (`owner/name`), per owner whether the App is installed, each repository `covered`, `missing`, `not_installed` or `unknown`, and the `install_url` that fixes a gap. |
| `project_person_commit_email_set` | POST | operations | Set the commit email on a My Card for `project_ref`; an empty `email` clears it. The person sets their own. A project administrator may set another person's with `target_subject`; the project policy decides as for a Control Card change, and the value records who set it. |
| `project_operation_authorize` | POST | operations | Evaluate one exact project resource operation for the authenticated session subject against the active catalog, current per-person Control Card, and current My Card. `ok: true` means the evaluation completed; `allowed` is its allow or deny verdict, with named blocking-boundary evidence. Evaluation failures use `ok: false`. Payload identity, Card, revision, and catalog claims confer no authority. |
| `project_operations_authorize` | POST | operations | The same evaluation for a list of operations of one person and project, in ONE exchange: the chain and active catalog are resolved once, so the cost does not grow with the number of operations. `data.operations` is `[{operation, required_grants?, request_resource?}]` (at most 2000); `decisions` answers each in order, exactly as `project_operation_authorize` would alone. A malformed or oversized list returns `operation_batch_invalid` (400) before any read. |
|`delegated_access_renew`|POST|operations|Renew a card's credential. `mode: prolong` extends the credential a connected app holds (refresh token, access binding, card expiry) without touching the client; `mode: reissue` (default) issues a fresh token on a manual card, expired or live, retiring the previous one and returning the new one once. Every grant, selection, account binding and policy stays. Optional `ttl_seconds`, 7 days at most. Without it, `reissue` takes the card's previous lifetime, and `prolong` gives the usual end, which every later renewal moves on. With it, `prolong` ends the access at that time, and no renewal moves it; that needs `connections.card_transactions.enabled`, and without it the call is refused. Refusals: `delegated_access_revoked`, `delegated_access_credential_expired`, `delegated_access_prolong_unsupported`, `delegated_access_chosen_end_unsupported`, `delegated_access_renew_unsupported`.|
| `delegated_agent_grant_create` | POST | operations | Merge or replace exact authority on a hosted-agent or existing external-client card. On a hosted-agent card, `extras` (a list of `{resource, claims, resource_operations?, named_service_operations?}`) joins further per-resource grants to the request's own in one Card transaction; it is refused with `replace`. A request-bound recovery submission must return the opaque signed `request_approval_ticket`; the server verifies it before atomically adding the exact operation and selecting `once` or `always`. Its `connections.consent.granted` events carry the resulting Card's `granted_account_scope` and no Card id as an account. |
| `delegated_invocation_policies_read` | POST | operations | The `once` or `always` policies of up to 50 of the signed-in person's own Cards, named by `access_ids`, as `invocation_policies` by access id. |
| `delegated_invocation_policy_set` | POST | operations | Set `once` or `always` for one already-granted resource operation, optionally scoped to a selected provider account. |
| `delegated_access_revoke` | POST | operations | Revoke one Card owned by the current user. Externally issuer-managed Cards require both `expected_access_id` and positive integer `expected_card_revision`; a replacement before load or durable commit refuses without effects. Issuer request and context remain server-owned. Ordinary unmanaged writes may omit both preconditions. Descriptor-managed hosted Agent Cards retain their stable identity and reject this operation; their holder can restore the current Control defaults through `delegated_access_update`. |
| `remote_mcp_connectors_list` | GET | operations | List the current user's external MCP connectors and descriptor metadata without secret values. `describes_sign_in: true` advertises the read-only sign-in description for a new public address. |
| `remote_mcp_connector_create` | POST | operations | Validate an endpoint, store an optional bearer/header credential server-side, discover tools, and create the first accepted connector revision. |
| `remote_mcp_connector_start_oauth` | POST | operations | Discover upstream OAuth and return an authorization URL using a single-use PKCE transaction. With `describe_only`, return public sign-in and secret destinations and the configured callback URL without registering or saving a transaction. |
| `remote_mcp_connector_refresh` | POST | operations | Rediscover tools under an optimistic connector revision and record descriptor drift without accepting it. |
| `remote_mcp_connector_accept_descriptor` | POST | operations | Promote the pending discovered descriptor to the accepted revision. Newly accepted tools remain ungranted on caller cards. |
| `remote_mcp_connector_rename` | POST | operations | Give one connector another name (`label`), its service one for all of the person's connectors to that address (`service_label`), or both. The sign-in, the tools and what was allowed stay. |
| `remote_mcp_connector_set_enabled` | POST | operations | Enable or disable the connector under an optimistic revision precondition. |
| `remote_mcp_connector_update_credential` | POST | operations | Replace the server-side upstream credential, rediscover, and record any resulting descriptor drift. |
| `remote_mcp_connector_delete` | POST | operations | Commit a deleted connector revision and remove its upstream credential. `provider_access` says what its service answered when it was asked to end the access, for at most 10 seconds: `ended` or `not_confirmed`; missing when there was nothing to ask. |
| `email_accounts_status` | GET | operations | Older iCloud account status route retained only for the older email integration surface. |
| `email_connect_app_password` | POST | operations | Older iCloud app-password route retained only for the older email integration surface. |
| `email_disconnect_account` | POST | operations | Older iCloud disconnect route retained only for the older email integration surface. |
| `connections_settings` | GET | operations | Thin widget data alias (also the `@ui_widget` alias). |

> Gmail, Slack, and iCloud-style app-password accounts are now configured under
> `connections.delegated_to_kdcube`. OAuth providers use
> `delegated_to_kdcube_start_oauth` and the public
> `delegated_to_kdcube_oauth_callback`; non-OAuth providers use
> `delegated_to_kdcube_connect_credential`.

### Membership authority

Project-person Control Card administration asks the descriptor's named
`membership` authority:

```yaml
authorities:
  membership:
    bundle_id: project-host@1-0
    operation: project_membership_resolve
    administrative_roles: [owner, admin]
```

Connection Hub calls the named operation through the request-bound local
bundle bridge with the current platform session and validates its canonical
membership response. An unconfigured authority returns the named
`project_membership_resolver_missing` refusal. The legacy
`project_membership.provider` block is deprecated: it is still read, but only
when the descriptor has no `authorities` block. The Card and identity-edge
lifecycle, provider response contract, and enforcement order are canonical in
[Delegated Access Cards](../../../../../docs/connection-hub/package/delegated-cards.md#project-held-control-cards-for-people).

Pre-membership invitation binding uses a second descriptor-owned provider:

```yaml
project_invitation_binding:
  provider:
    bundle_id: project-host@1-0
    operation: project_invitation_binding_resolve
```

The provider runs under the current signed-in session and returns current,
canonical evidence for the exact invitation being accepted. Connection Hub
validates that evidence against the pending Card before creating any person
identity. Binding consumes the pending Card before it creates person-side
authority. The pending lifecycle, privacy boundary, full initial My Card, and
retry rules are owned by
[Delegated Access Cards](../../../../../docs/connection-hub/package/delegated-cards.md#pending-invitations).

### Externally managed credentialless Card writes

`connections.delegated_credentials.issuer_authorities.<opaque-kind>` selects a
trusted remote issuer adapter with `bundle_id`, `operation`, `service_id`,
`peer_proof_secret_ref` and `adapter_id`. Optional `prepare_operation` and
`finalize_operation` provide server-only actual-candidate context and outcome
reporting. The host uses its existing bundle-secret provider and authenticated
public POST bridge, not a browser-supplied proof or forwarded person credential.
No new secret is provisioned by this configuration parser.

Update/revoke of an externally managed credentialless Card requires the exact
issuer decision in addition to ordinary Card checks. Missing/invalid authority
configuration fails closed; an owner or administrator alone cannot bypass it.
Legacy managed snapshots return `issuer_snapshot_requires_explicit_migration`
before repair or mutation. Public payloads cannot supply `_issuer_decision`,
`_issuer_context_ref`, workload identity or a service proof to authorize a write.
Unconfirmed remote terminal recording is explicit as
`issuer_outcome_confirmed: false`, including after a successful local commit.
Caller-recorded revoke preconditions are not issuer decisions. Invalid or
incomplete pairs return `delegated_access_revoke_precondition_invalid` (400);
missing managed preconditions or a changed target return a 409 refusal.
`delegated_card_revision_conflict` with `retryable: false` requires caller
reconciliation, not a retry against the replacement revision. No cross-owner
or legacy multi-Card lifecycle authority is added.
See the [portable issuer contract](../../../../../docs/connection-hub/issuer-managed-writes.md)
for request binding, expiry, lock-local revalidation and qualification boundaries.

### Protected issuer full snapshots

`issuer_managed_card_snapshots` is POST on the operations route, restricted to
the actual registered/privileged platform human and runtime tenant/project,
with CSRF protection. Its body is `{data: {context_ref, request_id, targets}}`;
the two targets contain exactly `owner_subject`, `access_id`, `issuer_kind`,
and `issuer_ref`. Extra query fields cannot select an actor, policy or export.
Context movement while constructing the request-local service refuses.
The caller must be trusted server orchestration wrapping its request-bound SDK
call in the public `bind_issuer_snapshot_orchestration()` scope. Direct browser
and HTTP calls refuse; headers cannot supply this scope. It grants no issuer
authority, and the calling app must never return the raw result to a browser.

The trusted issuer row must explicitly configure `full_snapshot_operation`.
The separately signed `issuer-snapshot.v1` protocol rechecks fresh policy before
and after a fenced raw storage read. Identity-read or write configuration never
implies this capability. Both complete original authorities and their full
fingerprints are returned, or neither; credential-shaped material refuses the
whole pair instead of being redacted. This is an internal orchestration result,
not a widget/Team listing API. The
[full-snapshot contract](../../../../../docs/connection-hub/issuer-full-snapshot.md)
owns the wire, credential-refusal and qualification boundaries.

### Protected exact issuer update

`issuer_managed_card_update` is POST on the operations route, with CSRF and
actual registered/privileged human/runtime context. The trusted server must
wrap its existing request-bound SDK call with the public
`bind_issuer_update_orchestration()` scope; direct HTTP calls refuse. Raw
updated authority stays inside that server.

The body is `{data: {context_ref, request_id, target, delta}}`. `target` binds
owner, Card ID, issuer coordinates, exact revision and full original
fingerprint. `delta` binds one resource's final sorted unique `operations` and
`grants`; only widening is supported. Every other Card field and all live
credential handles remain unchanged. The configured write issuer authorizes
the complete server-built candidate; caller-supplied context is not approval.

Identical mutation-key retry recovers the original durable outcome, never a
second revision. Changed replay refuses. `202` may mean committed with serving
or issuer-finalization work pending, not no write. The
[portable issuer contract](../../../../../docs/connection-hub/issuer-managed-writes.md)
owns storage visibility, deadline, recovery and qualification boundaries.

### Public OAuth routes

A browser redirect target, not a JSON op — reached by the external provider after
the user authorizes. One delegated-to-KDCube callback is shared by OAuth
providers such as Gmail and Slack:

| Alias | Method | Route | Redirect URI to register |
| --- | --- | --- | --- |
| `delegated_to_kdcube_oauth_callback` | GET | public | `…/connection-hub@1-0/public/delegated_to_kdcube_oauth_callback` |
| `delegated_to_kdcube_setup_return` | GET | public | No redirect URI: the **Setup URL** of a GitHub App, `…/connection-hub@1-0/public/delegated_to_kdcube_setup_return`, with **Redirect on update** on and **Request user authorization (OAuth) during installation** off. It reads nothing of its address and only tells the open pages to look again. |
| `remote_mcp_oauth_callback` | GET | public | `…/connection-hub@1-0/public/remote_mcp_oauth_callback` |
| `remote_mcp_oauth_client_metadata` | GET | public | Client metadata document; its own address is the URL-based OAuth client id. Used when the authorization server advertises that method and takes no dynamic registration. |

It accepts `code`, `state`, `error` and completes the hub-owned flow. The
`state` is opaque: a random single-use reference signed with
`connections.delegated_to_kdcube.oauth_state_secret`. The provider sees
nothing of the connection in it. The callback verifies the signature and
consumes the state from the state store once; the user, provider, connector
app, claims, account and return target come from that stored record. A state
that is not opaque is refused; a connect left half-way is started again.

`delegated_to_kdcube_start_oauth` takes two wishes more: `then_setup: true` lets the same window go on from the sign-in to the provider's page
that installs its app, where the app may open nothing yet; `choose_account: true` makes the provider ask which account signs in.

The remote-MCP callback consumes a random single-use state. Its durable
pointer contains only a digest, owner, secret reference, and expiry. PKCE,
dynamic-client credentials, and discovered token endpoints remain in the
referenced user secret until the callback claims it. The callback exchanges
the code and creates the owner connector without returning OAuth tokens to the
browser.

### User-owned external MCP proxy

The connector operations above manage remote streamable-HTTP MCP services for
the signed-in owner. The public MCP surface is:

```text
/api/integrations/bundles/{tenant}/{project}/connection-hub@1-0/public/mcp/remote_mcp_proxy
```

It uses managed delegated-client authentication. `tools/list` returns only
tools selected on the caller's exact live card. `tools/call` resolves the card,
current connector state, accepted and observed descriptor of the exact tool,
and current invocation policy before Connection Hub injects the owner-held
upstream credential and dispatches the call.

Connector records expose `credential_mode`, optional non-secret header name,
and `credential_present`. They never expose `credential_value` or the internal
credential reference. Endpoint policy is descriptor-owned under
`connections.remote_mcp.outbound`; a user-supplied URL cannot enable HTTP or
private-network access for itself.

OAuth mode follows MCP protected-resource and authorization-server discovery
and PKCE. It can use the public Client ID Metadata Document, dynamic client
registration, or a client the owner registered in the provider console. The
provider-console client id and optional secret enter only the authenticated
start operation and are retained with the connector's server-side OAuth
credential. Browser responses expose only the non-secret client-source marker.
Expiring access tokens refresh under a connector-scoped cross-worker lock.
Ordinary reconnect reuses a provider-console client; explicit replacement can
select another provider-console client or automatic registration. Caller OAuth
into `remote_mcp_proxy` remains an independent credential and card.

A tools/call request may carry a stable id in MCP metadata at
`connection_hub/invocation_id`. The proxy derives a digest from the upstream
tool name and arguments. Standard clients that omit the metadata receive a new
generated id for that call. A `once` policy consumes one new id. Repeating an
explicit id with the same arguments replays the stored terminal result without
calling the upstream server again; changing the arguments under that id is
denied.

### Direct protected-service admission

`delegated_admission` lets a registered backend that is not behind a KDCube
REST/MCP door evaluate one opaque delegated bearer against current authority.
It is disabled by default.

| Alias | Method | Route | Purpose |
| --- | --- | --- | --- |
| `project_agent_github_token_issue` | POST | public | An attending agent's Card bearer, sent in `Authorization` after the deployment publishes and grants the exact `project_agent_github_token_issue` operation, or in the legacy `X-Connection-Hub-Card-Bearer` header, asks for its owner's GitHub token for one `repository` (`owner/name`) of `project_ref`. The route authenticates the live Card for identity only; the owner and the Card come from its verified facts. The project host, the descriptor's `credential_release` authority, decides attendance, the Card's `project.github.use` and whether the repository is on the project card, answering a question Connection Hub signs with `peer_proof_secret_ref`. Then the owner's My Card link issues the token through the broker. Returns `token`, `expires_at`, `login` and `commit_email`. The audit log line never holds the token. Named refusals include `github_not_linked`, `commit_email_not_set`, `github_reconnect_required`, `project_github_peer_proof_not_configured`, `project_github_board_update_required`, and the host's `not_attending`, `repository_not_on_card`, `card_denies`, `worker_unknown` and `grantor_mismatch`. |
| `delegated_admission` | POST | public | Authenticate the protected service, reject replay, resolve the opaque bearer to its current card, intersect it with the active catalog and optional account scope, then return a bounded allow/deny decision. |

```http
POST /api/integrations/bundles/{tenant}/{project}/connection-hub@1-0/public/delegated_admission
Authorization: Bearer <opaque-kst1-token>
X-Connection-Hub-Service-Id: crm-api
X-Connection-Hub-Timestamp: 1788048000
X-Connection-Hub-Nonce: 4b38d173e0864ee891f23f17
X-Connection-Hub-Signature: <base64url-hmac-sha256>
Content-Type: application/json

{
  "resource": "https://api.example.test/customers",
  "operation": "customers.search",
  "invocation_id": "customer-search-0185",
  "request_digest": "<64-lowercase-hex-sha256>",
  "approval_context": {"application_id": "crm-console@1-0"},
  "account": {
    "provider_id": "salesforce",
    "account_id": "account-17",
    "claims": ["contacts:read"]
  }
}
```

The service signature binds its id, timestamp, nonce, SHA-256 of the bearer,
and SHA-256 of the canonical semantic request. Service secrets contain at
least 32 bytes. The default timestamp window is 300 seconds and the default
single-use nonce lifetime is 600 seconds.

The response carries `connection_hub.delegated_admission.v1`, a correlation
id, a service-scoped pairwise user id, a separate service-scoped pairwise
caller-profile id, effective resource/operation/grants, optional account scope,
card/catalog provenance including `access_id`, expiry, and invocation-policy
state when one exists. It never returns the internal platform user id, raw
OAuth client id, bearer, identity-family scope, or provider credential.

`invocation_id` and `request_digest` are optional together and required for a
`once` policy. A registered request-bound operation also binds those values,
the approval context, card revision, and catalog revision into a short-lived
signed browser ticket. The widget carries the ticket opaquely, and the server
verifies it before issuing the exact `Once` permit or committing `Always`.
Connection Hub records and may replay the admission decision. A state-changing
protected service remains responsible for applying its own domain effect once
under that invocation id.

The complete signing input, response schema, registration shape, and trust
boundary are in
[Direct Protected-Service Admission](../../../../../docs/connection-hub/connection-hub-architecture.md#direct-protected-service-admission).

### Public Telegram proof route

Telegram proof routes are not platform-login routes. They validate Telegram
Mini App `initData`; the platform user is supplied only by an authenticated
KDCube session.

There are two directions:

```text
Platform-first:
  KDCube session creates challenge -> host-specific provider proof surface completes it.

Telegram-first:
  host-specific provider surface creates provider proof -> KDCube session claims it.
```

| Alias | Method | Route | Purpose |
| --- | --- | --- | --- |
| `telegram_connection_edge_start` | POST | public | Validate Telegram Mini App `initData`, create a pending provider proof, and return `platform_claim_url`. |
| `telegram_connection_edge_status` | GET | public | Validate Telegram Mini App `initData` and report whether that Telegram subject is already linked. |
| `telegram_connection_edge_remove` | POST | public | Validate Telegram Mini App `initData` and unlink that Telegram subject from its platform user. |
| `telegram_connection_edge_complete` | POST | public | Validate Telegram Mini App `initData` and complete a pending Telegram connection-edge challenge. |
| `federated_data_bus_claim` | POST | public | Validate promoted request auth context and issue a short-lived Socket.IO token for the Connection Hub widget live channel. |
| `request_authenticate` | POST | public | Gateway/app selector endpoint: authenticate a request envelope through configured authenticators and return linked authority. |

The caller must send signed Telegram Mini App initData in
`X-Telegram-Init-Data`. KDCube-controlled callers should also send the
non-secret selector headers `X-KDCube-Auth-Authority-ID: <authority_id>` and
`X-KDCube-Auth-Authenticator-ID: <authenticator_id>`.
`telegram_connection_edge_complete` also requires body
`{ "data": { "challenge_id": "..." } }`.

`request_authenticate` is the generic request-authenticator operation. It is
not user-facing login UI. Gateway/middleware and app/channel handlers call it
with a normalized request envelope. The provider proof implementations are
Connection Hub modules: they can read Connection Hub connection-edge storage,
app config, and app secrets, while callers stay provider-neutral.

Authenticator admin APIs store metadata only. A row can say
`id: telegram.support` and
`secret_ref: identity.authenticators.telegram_support.bot_token`, but the token itself must be
stored through `bundles.secrets.yaml` or the configured bundle secrets provider.
Posting fields such as `secret_value`, `bot_token`, `client_secret`,
`signing_secret`, or `api_key` is rejected. `role_providing` is false for
linked external providers such as Telegram; platform roles come from the linked
platform principal.

```json
{
  "data": {
    "request": {
      "method": "POST",
      "path": "/api/integrations/...",
      "headers": {
        "x-telegram-init-data": "<Telegram.WebApp.initData>"
      },
      "query": {},
      "cookies": {}
    }
  }
}
```

Example response:

```json
{
  "ok": true,
  "authenticated": true,
  "provider": "telegram",
  "provider_subject": "314062490",
  "actor_user_id": "telegram_314062490",
  "platform_user_id": "02e...",
  "identity_authority": {
    "actor_user_id": "telegram_314062490",
    "platform_user_id": "02e...",
    "economics_user_id": "02e...",
    "platform_roles": ["kdcube:role:super-admin"],
    "budget_bypass": true
  }
}
```

## Request payload shapes

### Peer candidate registration

`POST card_candidate_set_register` uses peer admission and a single-use nonce.
It accepts the exact signed lifecycle plan with its Hub-only attestation, a
project incarnation, business request ID and deadline. Its authenticated
reply carries the bounded sealed set reference. Registration defaults to
disabled. See [Card transactions](../../../../../docs/connection-hub/package/card-transactions.md#sealing-write-candidates-for-a-compact-authority-response).

`delegated_to_kdcube_start_oauth`:

```json
{
  "data": {
    "provider_id": "slack",
    "connector_app_id": "demo",
    "claims": ["slack:search"],
    "return_hint": ""
  }
}
```

`delegated_to_kdcube_disconnect`:

```json
{ "data": { "provider": "slack", "account_id": "<workspace_account_id>" } }
```

The authenticated user's account store supplies the provider; the payload's
`provider` is not authority. Before removing a connected account, the handler
requires the grant-pruning service to confirm the complete result with
`ok: true`, an empty `not_pruned` list and consistent `pruned` / `grants` fields.
An unreadable account, unavailable service, partial pruning, or incomplete
response returns `ok: false`, `removed: false`,
`error: account_binding_not_pruned`, `status: 409` and `retryable: true` without
calling disconnect. An already absent account returns the ordinary not-removed
result without a destructive call. Successful removals retain
`bindings_cleared` and `bindings_cleared_grants` when bindings were pruned.

When the provider can be told that the access ends (GitHub), a removal also
returns `provider_access`: `ended` once the provider confirmed it, or
`not_confirmed` with `provider_settings_url`, the provider's own page where the
person ends it, and a `message` for the person. The account is removed in both
cases.

Pruning may already have narrowed some grants before a refusal. Retry only
after the reported dependency or pending Card operation is resolved. This
ordering does not atomically fence a concurrent new binding or account
replacement, and a later disconnect failure does not undo completed pruning.
Those cases require the shared prepare/decision/recovery participant boundary.
Re-approval through **Reconnect**, without disconnecting, keeps existing
bindings.

`delegated_to_kdcube_connect_credential` (iCloud):

```json
{
  "data": {
    "provider_id": "icloud_mail",
    "connector_app_id": "app_password",
    "claims": ["email:read", "email:send"],
    "email": "user@icloud.com",
    "external_subject": "user@icloud.com",
    "display_name": "User",
    "credential": {
      "app_password": "<apple-app-specific-password>"
    }
  }
}
```

Provider claim policy is configured on Connection Hub. Application tool claim
policy is configured next to the tool that needs the external account. A tool
references the provider and connector app directly; it does not need an
intermediate capability id.

`mailbox_connect` requires Project Accounts mail to be enabled, the signed-in
person's session and a CSRF token. When mail is off, the catalog lists Other mailbox
as disabled so existing mailboxes still offer Disconnect. Send
`email`, `host`, and `password` in the data envelope to connect an Other
mailbox. To replace the password, send `account_id` and `password`. The Hub
keeps the original address and server for that account.

The Hub verifies IMAP login over TLS on port 993 before saving. The response
includes the public account with provider `mailbox`, claim `email:read` and
the server hostname in `workspace`. It never contains the password or raw
server text. The existing disconnect operation removes the account. A project
needs the account owner's separate approval before their agents can search
and read its inbox. Search can combine filters with one UTF-8 search value.
A rejected stored password pauses calls until the person replaces it.
Temporary server sign-in refusals can be retried. Search results carry the server's INBOX generation when
available. If it changes, search again before reading a message. The Hub
connection catalog marks the provider as using its own connection operation
so the generic account screen offers only disconnect for existing mailboxes.

```yaml
connections:
  delegated_to_kdcube:
    providers:
      slack:
        claims:
          slack:post:
            label: Post to Slack
            provider_scopes: [chat:write]
        connector_apps:
          demo:
            allowed_claims: [slack:post]
```

An app that offers "Connect" for these providers needs no list of its own. For each provider the answer of
`delegated_to_kdcube_catalog` says:

- `label`: its name for people, and `position`: its place in the order of the settings.
- `sign_in`: `window` (the provider's own page asks), `password` (Connection Hub's page takes one), `form` (typed in
  the app itself) or empty (nobody can connect it).
- at each claim, `first_sign_in: true`: asked for at a first account. Mark reading only. An app asks for nothing that
  isn't marked; without a mark it can't offer the provider.
- at each claim, `opens_mailbox: true`: it opens the person's mailbox. It is asked for from who connects a mailbox.

Application bundle/tool config owns the tool boundary:

```yaml
tools:
  report.post_to_slack:
    label: Post report to Slack
    connections:
      delegated_to_kdcube:
        connected_accounts:
          - provider_id: slack
            connector_app_id: demo
            claims: [slack:post]
```

Server-side application code parses the local tool config and passes that policy
to `DelegatedToKdcubeClient.ensure_tool_claims(...)`:

```python
from connection_hub.delegated_to_kdcube import (
    ToolClaimPolicy,
)

policy = ToolClaimPolicy.from_tool_config("report.post_to_slack", tool_config)
result = await delegated_to_kdcube_client.ensure_tool_claims(policy=policy)
```

Connection Hub can derive a "which tools ask for which provider claims" catalog
by scanning bundle descriptors, but that catalog is derived metadata. The source
of truth remains the application bundle/tool definition.

Named services do not need a second per-tool declaration. Their provider spec
publishes `metadata.connected_accounts`, and the delegated MCP resource owns the
allowed namespace/tool/grant tree under `resources[].named_services`. The
automation-access list projects those two existing declarations directly:

```text
delegated_access_list.resources[].named_services[]
  tools / operations / grants       <- delegated MCP resource descriptor
  connected_accounts               <- named-service provider discovery metadata
```

The descriptor and provider projection is read-only source data, but its
existing namespace operations are selectable when creating automation access.
The request sends `named_service_operations[resource][namespace][]`; the
backend validates that selection and stores a narrowed copy of the same
`named_services` policy in the token's `GrantStore` record. Action variants such
as `object.action.post_message` are selectable only when the descriptor declares
those exact identifiers; Connection Hub does not infer variants from provider
code or action payloads. Provider credentials are never copied into the
automation bearer. The widget uses the existing provider/connector/claims deep
link to continue in **Delegated to KDCube**.

`delegated_to_kdcube_resolve` resolves one explicit provider claim:

```json
{
  "data": {
    "provider_id": "slack",
    "connector_app_id": "demo",
    "claim": "slack:post"
  }
}
```

`named_service` (standard envelope; serves the whole `connections` contract):

```json
{
  "data": {
    "operation": "connection.get_token",
    "namespace": "connections",
    "payload": { "provider": "slack" }
  }
}
```

`connection_edge_challenge_create`:

```json
{ "data": { "provider": "telegram" } }
```

Example response:

```json
{
  "ok": true,
  "challenge": {
    "challenge_id": "one-time-token",
    "provider": "telegram",
    "platform_user_id": "02e...",
    "status": "pending",
    "expires_at": 1780000000
  }
}
```

This operation creates a server-side challenge only. The host surface that owns a
specific Telegram Mini App is responsible for opening that Mini App and carrying
the challenge id; Connection Hub does not derive a generic Telegram destination.

`telegram_connection_edge_start`:

```http
POST /api/integrations/bundles/{tenant}/{project}/connection-hub@1-0/public/telegram_connection_edge_start
X-Telegram-Init-Data: <Telegram.WebApp.initData>
Content-Type: application/json

{ "data": {} }
```

Example response:

```json
{
  "ok": true,
  "provider": "telegram",
  "provider_subject": "314062490",
  "challenge": {
    "challenge_id": "one-time-token",
    "provider": "telegram",
    "provider_subject": "314062490",
    "status": "pending_platform_claim",
    "expires_at": 1780000000
  },
  "platform_claim_url": "https://.../public/widgets/connections_settings?claim_challenge=one-time-token"
}
```

When the caller wants a no-poll completion signal, include the Connection Hub
live session id returned by `federated_data_bus_claim`:

```json
{ "data": { "live_event_session_id": "socket-session-id" } }
```

Connection Hub stores that session id on the challenge and emits
`connection_hub.edge.changed` to it after
`connection_edge_challenge_claim` succeeds.

`federated_data_bus_claim`:

```http
POST /api/integrations/bundles/{tenant}/{project}/connection-hub@1-0/public/federated_data_bus_claim
X-Telegram-Init-Data: <Telegram.WebApp.initData>
X-KDCube-Auth-Authority-ID: telegram.kdcube_ref
X-KDCube-Auth-Authenticator-ID: telegram.kdcube_ref.init_data
Content-Type: application/json

{ "data": {} }
```

Example response:

```json
{
  "ok": true,
  "schema": "kdcube.federated_token_claim.v1",
  "federated_token": "kst-fed...",
  "session_id": "federated-session-id",
  "expires_at": 1780000000,
  "bundle_id": "connection-hub@1-0"
}
```

`connection_edge_challenge_claim`:

```http
POST /api/integrations/bundles/{tenant}/{project}/connection-hub@1-0/operations/connection_edge_challenge_claim
Content-Type: application/json

{ "data": { "challenge_id": "one-time-token", "confirmed": true } }
```

This route requires the user to be authenticated in KDCube and requires
`confirmed=true`. The browser claim page must call
`connection_edge_challenge_status` first, show the Telegram identity and current
KDCube user, and only then call this route after the user explicitly confirms.
It links the verified Telegram identity from the pending challenge to the
current platform user.

`telegram_connection_edge_complete`:

```http
POST /api/integrations/bundles/{tenant}/{project}/connection-hub@1-0/public/telegram_connection_edge_complete
X-Telegram-Init-Data: <Telegram.WebApp.initData>
Content-Type: application/json

{ "data": { "challenge_id": "one-time-token" } }
```

`identity_resolve`:

```json
{
  "data": {
    "provider": "telegram",
    "provider_subject": "314062490"
  }
}
```

Example response:

```json
{
  "ok": true,
  "connection_edge": {
    "provider": "telegram",
    "provider_subject": "314062490",
    "platform_user_id": "02e..."
  },
  "principal": {
    "platform_user_id": "02e...",
    "roles": [],
    "permissions": [],
    "role_resolution": {
      "status": "platform_resolver_not_wired",
      "source": "platform.principal_role_resolver"
    }
  }
}
```

`identity_family_resolve`:

```json
{
  "data": {
    "input_user_id": "telegram_314062490"
  }
}
```

Example response:

```json
{
  "ok": true,
  "schema": "connection_hub.identity_family.v1",
  "linked": true,
  "platform_user_id": "02e...",
  "authority": {
    "kind": "authority",
    "authority_id": "platform",
    "provider": "platform",
    "user_id": "02e..."
  },
  "identities": [
    {
      "kind": "authority",
      "authority_id": "platform",
      "provider": "platform",
      "user_id": "02e..."
    },
    {
      "kind": "integration",
      "provider": "telegram",
      "provider_subject": "314062490",
      "user_id": "telegram_314062490",
      "integration_id": "telegram.kdcube_ref"
    }
  ],
  "memory_user_ids": ["02e...", "telegram_314062490"]
}
```

Consumers such as the memories app should use `memory_user_ids` server-side
when aggregating records across linked identities. The widget/client must not
provide arbitrary memory owner ids.

`delegated_identity_scope_resolve`:

```json
{
  "data": {
    "credential": {
      "schema": "kdcube.credential.v1",
      "credential_kind": "delegated_client_access",
      "issuer_authority_id": "delegated_client",
      "issuer_authenticator_id": "delegated_client.bearer",
      "subject": "integration:claude:02e...",
      "audience": "kdcube:delegated_client",
      "attrs": {
        "grantor_subject": "02e...",
        "client_id": "claude",
        "resource": "https://runtime/api/integrations/bundles/demo/demo/user-memories@2026-06-26/public/mcp/memories",
        "scopes": ["memories:read"],
        "tools": ["memory_search", "memory_get"],
        "identity_scope": "grantor_identity_family"
      }
    }
  }
}
```

Example response:

```json
{
  "ok": true,
  "schema": "connection_hub.delegated_identity_scope.v1",
  "delegate_identity": "integration:claude:02e...",
  "grantor_user_id": "02e...",
  "identity_scope": "grantor_identity_family",
  "memory_user_ids": ["02e...", "telegram_314062490"]
}
```

This is for already-verified delegated credentials. Product surfaces should use
it instead of parsing `grantor_subject` directly.

## Config keys that control these surfaces

Non-secret deploy props (see [../config/bundles.template.yaml](../config/bundles.template.yaml)):

- `connections.oauth.public_base_url` — public base for the shared connection
  callback (empty → derived from request host).
- `connections.delegated_to_kdcube.oauth.{public_base_url,callback_path}` — where
  a provider such as Google returns. `public_base_url` is the host people are
  signed in at. `callback_path` is an optional short path, such as
  `/sites/connect/account`; the Hub's site serves it through
  `ui.main_view.site.paths` (`account: delegated_to_kdcube_oauth_callback`).
  Register the new address with every provider's app before you set it. A sign-in
  that began with the full address still ends.
- `connections.delegated_to_kdcube.providers.<provider>.connector_apps` —
  connector apps, MANY per provider. This is the place where per-user external
  accounts become connectable; with no enabled connector app the provider is
  unconfigured.
- `identity.role_resolver.mode` — usually `platform`; `configured` is only for
  local demos until a platform principal/role resolver is wired.
- `identity.role_bindings` — optional local fixture used only when
  `identity.role_resolver.mode=configured`.
- `connections.delegated_to_kdcube.providers.icloud_mail.connector_apps` —
  configure app-password style mail connections such as iCloud.
- `ui.widgets.connections_settings.{enabled, src_folder, build_command}` — the
  widget build.
- `visibility.api.<alias>.*` / `visibility.widget.connections_settings.*` — access.
- `connections.delegated_credentials.admission.enabled` — expose direct
  protected-service admission and advertise it in protected-resource metadata.
- `connections.delegated_credentials.admission.services.<service_id>` — bind
  one authenticated service to catalog resource selectors through `secret_ref`.
  It does not redeclare operations or grants.
- `connections.delegated_credentials.admission.{max_clock_skew_seconds,nonce_ttl_seconds}`
  — signed-request freshness and replay retention.
- `connections.remote_mcp.{read_timeout_seconds,max_result_bytes}` — upstream
  MCP response bounds.
- `connections.remote_mcp.oauth.{enabled,client_name,public_base_url,state_ttl_seconds,expiry_leeway_seconds}`
  — owner browser authorization, callback origin, transaction lifetime, and
  proactive token refresh window for generic OAuth-protected MCP connectors.
- `connections.remote_mcp.outbound.{allow_http,allow_private_networks,allowed_hosts}`
  — deployment-owned endpoint policy. Public HTTPS is the default.

Deploy secret KEYS (see [../config/bundles.secrets.template.yaml](../config/bundles.secrets.template.yaml)):

- `connections.delegated_to_kdcube.oauth_state_secret` — signs the OAuth
  `state` for delegated-to-KDCube providers such as Gmail and Slack.
- `connections.delegated_to_kdcube.providers.<provider>.connector_apps.<connector_app_id>.client_secret`
  — per connector app (e.g.
  `connections.delegated_to_kdcube.providers.google.connector_apps.gmail.client_secret`,
  `connections.delegated_to_kdcube.providers.slack.connector_apps.demo.client_secret`).
- iCloud needs no deploy secret (the user's app-password is user-scoped state).
- `connections.delegated_credentials.admission.identity_projection_secret` —
  derives stable pairwise user and caller-profile ids for registered services.
- `connections.delegated_credentials.admission.services.<service_id>.signing_secret`
  — authenticates signed requests from one protected service.

No user credentials live in any descriptor. User OAuth tokens, app-passwords,
and external MCP upstream credentials are user-scoped secret state created
through these flows.

## Prerequisites

The hub requires external operator/user setup before a connection can work.
**Full step-by-step setup (Google Cloud Console, Slack app, iCloud) is in
[the integration guides](../../../../../docs/connection-hub/frontend/application/integrations/README.md)
(one article per provider).**
A summary follows:

### Slack (delegated-to-KDCube provider)

- A workspace admin creates an OAuth app in the Slack workspace.
- Configure the resulting OAuth client as a connector app:
  - Client ID → `connections.delegated_to_kdcube.providers.slack.connector_apps.<connector_app_id>.client_id`
  - Client Secret → secret `connections.delegated_to_kdcube.providers.slack.connector_apps.<connector_app_id>.client_secret`
- Add the redirect URI to the Slack app:
  `…/connection-hub@1-0/public/delegated_to_kdcube_oauth_callback`
- Request scopes: `search:read`.
- Set `connections.delegated_to_kdcube.oauth_state_secret` so OAuth `state` can be signed.

### Gmail (delegated-to-KDCube provider)

Gmail rides the **delegated-to-KDCube** framework (Google OAuth), same as Slack
— it gets per-connect claims, token refresh, and brokered credential
resolution for code acting on behalf of the current user.

- The Google OAuth client must have the delegated-to-KDCube callback added as
  an authorized redirect URI:
  `…/connection-hub@1-0/public/delegated_to_kdcube_oauth_callback`.
- Configure the client as a Google connector app:
  - Client ID → `connections.delegated_to_kdcube.providers.google.connector_apps.<connector_app_id>.client_id`
  - Client Secret → secret `connections.delegated_to_kdcube.providers.google.connector_apps.<connector_app_id>.client_secret`
- Scopes: `openid email profile gmail.readonly gmail.send` (send is needed for
  task email delivery). `connections.delegated_to_kdcube.oauth_state_secret`
  signs the state.

### iCloud Mail (delegated-to-KDCube — app-password)

- No admin/OAuth setup. The user creates an Apple **app-specific password** and
  enters it via `delegated_to_kdcube_connect_credential` through the
  `icloud_mail` provider and `app_password` connector app.

### Runtime

- The runtime must be refreshed so the new app loads, registers its
  named-service provider in discovery, and builds the `connections_settings`
  widget.

> Full step-by-step provider setup is in
> [the integration guides](../../../../../docs/connection-hub/frontend/application/integrations/README.md)
> (one article per provider).
