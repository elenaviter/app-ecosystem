# Read-only Card Save impact evidence

`card_version` offers an explicit v2 path for one project agent's manual
`reselect_agent_card` Save or add-only `role_selection` follow. The unchanged
v1 path remains available to existing clients, including person Control/My
follow. Installing this code enables no project coordinator transition.

## Trusted opt-in and exact wire

The existing trusted participant caller descriptor may set
`connections.card_transactions.callers.<service_id>.save_impact_resource`.
Its default is empty: v2 returns the signed `save_preview_unsupported`
refusal. The request's `impact_resource` must equal that configured value.
Beside it, `save_impact_profiles` names two authorization profiles that the
resource's active owner descriptor declares:

```yaml
save_impact_resource: <resource>
save_impact_profiles: {ordinary: <profile>, protected: <profile>}
```

The preview tells whether a Save changes what only the protected profile may
do. A request never supplies the policy or the names. Without the setting, with
a name the resource doesn't declare, or when the protected profile has no
operation of its own (for example with the two names swapped), a preview is
refused with `save_preview_policy_unavailable`. A malformed setting is logged
and counts as missing; the caller's other operations go on.

**Set it before you install a version that reads it:** an application that
previews every Save can't save a Card without it. Earlier versions ignore it.

`card-version-request.v2` has exactly the sixteen v1 fields plus
`impact_resource` and `preview_binding`. Only `preview` and `stage_bound`
are valid. Both carry the same complete server-built STAGE input, zero
creations and exactly one agent update. `links` and `compensation_at` are
null. Agent follow retains `original_revision: 0`; the Hub fences the
positive revision it actually read. Person follow uses v1.

The fixed `AnswerContract.CARD_VERSION_V2` signs
`card-version-answer.v2`. Each call retains admission authentication, a
single-use nonce, its fresh `request_echo`, audience, direction, scope,
transaction and full request digest. The outer response remains
`{ok, participant_answer}`. V1 field sets, schemas, defaults, signatures and
terminal operations are unchanged.

## Successful preview

`preview_binding` is null on `preview`. The signed result is exactly
`{kind: preview | no_change, binding: ...}`. Its closed
`card-save-preview.v1` binding contains:

- `binding_id`, `caller_service_id`, `scope`, `txn`, `request_id`,
  `logical_digest`, and `request_at`;
- `catalog: {version, content_hash}` and
  `policy: {resource, content_hash}` from active owner semantics;
- one member with `card: {subject_hash, access_id}`, `base_version`,
  `base_checksum`, and `candidate_checksum`;
- sorted unique read dependencies with `card`, `version`, and `checksum`;
- `effect_plan_digest`, `coordinator_authority_changed`, its finite
  `reason`, `observed_at`, and `expires_at`.

A reader also takes the neutral name of that field,
`protected_authority_changed`, with the reasons `protected_authority_changed`
and `protected_authority_unchanged`. A binding holds exactly one of the two
names, with the reason that belongs to it; both or neither is refused. The
owner still writes `coordinator_authority_changed`. A consumer validates the
answer with `preview_binding` and then asks `protected_authority_changed(binding)`
instead of reading the field, so that it works before and after the owner
writes the neutral name.

`binding_id` hashes canonical binding content excluding itself. The logical
digest uses the existing STAGE semantic identity; grantor proofs remain
verified attestations. Full canonical base and candidate Card hashes and the
full sorted effect blueprint are bound. Handle identity, preparation time,
policy targets and expected policy revisions are included. Card bodies,
effect payloads and credentials do not leave the Hub.

The actual Save planner supplies the observation. It uses the original
STARTED time for construction and audit timestamps. Admission, grantor proof
expiry, current eligibility and evidence timestamps use the current clock.
Preview writes no Card, reservation, transaction marker or prepared effect;
its authenticated nonce is still consumed.

An explicit successful unchanged observation yields `no_change`: full base
and candidate checksums are equal and the effect plan is the canonical empty
list. Planner errors and exception strings never become no-change evidence.
A no-change token cannot authorize `stage_bound`.

Protected impact compares effective authority after the existing Control
hierarchy composition. Operations selected in both profiles do not alone
make an unrelated Save protected-affecting. A change to effective operations
that only the protected profile has, their applicable scope/account/parent/state
or requested invocation mode does. The project host separately checks exact
holder, home and pending-transition dependencies; Hub classification cannot
replace those domain checks or authorize a role move.

## Bounds and freshness

The v1-shaped unsigned STAGE input and complete signed preview envelope are
independently limited to 65,536 canonical UTF-8 bytes. The entire compact v2
request, including its authentication proof, is limited to 135,168 bytes.
This accommodates both maximum inner transport values. Existing planner and
store dependency limits also apply; overflow refuses without truncation.

New stages expire at `observed_at + 120` seconds, shortened by applicable
trusted Card, handle or grantor-proof expiry. Rejection starts at
`now >= expires_at`. Policy changes, dependency discovery, catalog movement
or any nondeterministic full candidate/effect difference also refuse before
new staging. No undocumented semantic field stripping is used.

## Fenced stage and uncertain recovery

`stage_bound` carries the exact signed preview envelope. Every call is
separately authenticated. Under the existing transaction fence and sorted
member/read Card fences, the owner first checks exact durable identity:

```
sha256(canonical({schema: "card-save-bound-stage.v1",
                  logical_digest, binding_id}))
```

An exact staged marker replays its recorded links without replanning or
checking new-stage freshness. Completed publication retains a compact terminal
identity under the transaction key, as well as identity in the immutable
version record. It returns its historical published outcome, including whether
the version is still current. A different binding for that transaction conflicts. A partial staging
or unfinished publication returns `effects_pending` for authoritative
outcome/rollback recovery. It never silently refreshes evidence.

For a new stage the owner checks the signed evidence, current clock, full
planner output, exact versions and checksums, active catalog/policy and full
effect blueprint while holding the signed fences. A newly discovered
Card dependency refuses instead of expanding an unlocked set. These checks
precede marker creation and effect preparation. A final deadline check runs
immediately before first durable admission, after storage read/catalog/base
checks have completed. Existing effect-target
compare-and-set checks still apply during preparation.

Bound rollback retains a terminal marker identity after releasing effects
and deleting hidden versions. A late retry returns `txn_closed`; expiry
cannot restart an aborted Save. V1 rollback retains its existing cleanup
behavior. V1 OUTCOME after a bound rollback still returns `unknown_txn` with
no members, while the internal terminal identity rejects late bound stages. Bound terminal identities are not TTL-expired by this path.

A project host must persist immutable evidence and a possible-dispatch marker
before `stage_bound`, release SQL locks for network calls, preserve unknown
custody after dispatch and recover the exact owner outcome. Required-preview
clients fail closed on unsupported, unsigned or malformed evidence. They
never fall back to v1 STAGE. Flag-off and old clients keep v1 against a new
Hub. Deployment and activation require coordinated mixed-version and recovery
proof; this protocol is not an activation instruction.
