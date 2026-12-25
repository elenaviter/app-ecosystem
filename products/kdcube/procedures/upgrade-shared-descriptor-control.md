---
id: kdcube.procedures.upgrade-shared-descriptor-control
title: "Upgrade a Runtime to the Shared Descriptor Control"
summary: "The steps for the agents who bring a KDCube runtime up on the release that moves Connection Hub from per-user descriptor Control copies to one shared Control per agent: read-only checks before the window, the refresh and reload, the conversation-state index the platform creates, the descriptor_controls_migrate dry run and apply, what to check after, and why a rollback after the apply needs a decision."
status: current
tags: [procedure, kdcube, maintainer, runtime, upgrade, migration, connection-hub, descriptor-control]
keywords: [descriptor_controls_migrate, card_writer_process_required, report_digest, expected_digest, migration_state_changed, Control cards tab, chat-proc, shared descriptor Control, per-user copies, shared_to_publish, own_connectors_lost, administrator_edited, agent_cards_rebound, copies_revoked, agent_cards_left_expired, conversation state, conv_messages, idx_conv_state_one, conv_artifact_edges, duplicate state rows, named_services:use, conv:read, lg-react, platform administrator, dry run, apply, rollback]
see_also:
  - ./runtime-profile-maintainer.md
  - ./maintainer-rebuild.md
  - ../../../docs/connection-hub/package/delegated-cards.md
---

# Upgrade a Runtime to the Shared Descriptor Control

## When this applies

Use this page for a runtime that was **upgraded in place** from a release in
which Connection Hub kept **one descriptor Control per user and agent**
(a per-user copy) to the release in which each hosted agent has **one shared
descriptor Control** that every user's Agent Card is bound to. It moves both
halves together:

- the KDCube platform: the conversation-state index and the SDK that imports
  the new Connection Hub contract;
- the Connection Hub package and app.

A runtime installed fresh on the new release has no per-user copies; its
dry run (step 5) reports `per_user_copies: 0` and nothing is applied.

**How a change reaches the runtime** (refresh with package selectors, app
reload from a deploy worktree, receipts, attestation) is owned by the
[runtime profile](./runtime-profile-maintainer.md). This page adds only what
this upgrade needs before, during and after that window.

## Who does what

| Step | Who |
| --- | --- |
| Read-only checks (1) | any agent with read access to the runtime |
| Window: refresh, reload, verify (2–4) | the installer named for the machine, as the runtime profile says |
| Migration dry run and apply (5, 6) | **a platform administrator**, signed in to the runtime: the operation refuses anyone else (`platform_admin_required`), and an agent never holds a person's session |
| Decisions on the dry-run report (5) | the project admin who owns the runtime |
| Checks after (7) | an independent verifier |

## 1. Before the window: read-only checks

Run these against the runtime **as it is now**. None of them changes
anything.

### 1a. Every agent descriptor the Hub must accept

The new Hub refuses an agent descriptor whose delegated door asks for a scope
that no catalog entry grants. An agent whose descriptor is refused never
becomes ready, and its shared Control cannot be published, so its users keep
their per-user copies. The known case is the lg-react app (ported LangGraph
agents): its named-services door must ask only for `named_services:use`.

Read the runtime's `config/bundles.yaml` as YAML, not with `grep`. A door's
`scopes` can sit many lines below its name, so a line window misses it. Run
this with any Python that has PyYAML (the host `kdcube` CLI's interpreter
does):

```bash
# The runtime's workdir; set your own (this one is an example).
WORKDIR="$HOME/.kdcube/kdcube-runtime/demo-tenant__demo-project"
python3 - "$WORKDIR/config/bundles.yaml" <<'EOF'
import sys, yaml

doc = yaml.safe_load(open(sys.argv[1]))
doors = bad = 0
for item in (doc.get("bundles") or {}).get("items") or []:
    agents = (((item.get("config") or {}).get("surfaces") or {}).get("as_consumer") or {}).get("agents") or {}
    for agent, spec in agents.items():
        for tool in (spec or {}).get("tools") or []:
            if not tool.get("delegated"):
                continue
            doors += 1
            scopes = list(tool.get("scopes") or [])
            if "named_services" in str(tool.get("resource", "")) or "named_services:use" in scopes:
                verdict = "OK" if scopes == ["named_services:use"] else "FIX"
            else:
                verdict = "CHECK"
            bad += verdict == "FIX"
            print(f"{verdict} {item.get('id')} agent={agent} door={tool.get('name')} scopes={scopes}")
if not doors:
    sys.exit("no delegated door found: read the file by hand before the window")
sys.exit(1 if bad else 0)
EOF
```

It prints every delegated door of every agent app, with its full `scopes`:

| Verdict | Meaning | What to do |
| --- | --- | --- |
| `OK` | a named-services door that asks only for `named_services:use` | nothing |
| `FIX` | a named-services door that asks for more, for example `conv:read`; the command exits 1 | correct the descriptor before the window, and apply it with `kdcube bundle config apply` or the app's reload. Namespace access belongs in the agent's roster, not in the door's scopes |
| `CHECK` | any other delegated door | each of its scopes must be one the catalog grants; read them against the Connection Hub catalog |

"No delegated door found" also exits 1. It means the file isn't shaped the
way the check expects, so read it by hand.

### 1b. Duplicate conversation-state rows

The platform keeps **one conversation-state row per user and conversation**.
That row registers the conversation (its owner and application) for Connection
Hub. The new release enforces this with a unique index, created when the
platform's schema step runs:

1. it deletes the older duplicates and keeps the newest one;
2. it keeps any duplicate that an artifact edge references;
3. **if such a duplicate remains, it warns and does not create the index**, and
   inserts keep the old behaviour.

Check each project schema, read only (a schema is `kdcube_<tenant>_<project>`
with `-` turned to `_`). First list the schemas:

```sql
SELECT table_schema FROM information_schema.tables
WHERE table_name = 'conv_messages' ORDER BY 1;
```

Then, for each schema `S`:

```sql
WITH st AS (
  SELECT id, user_id, conversation_id, ts,
         row_number() OVER (PARTITION BY user_id, conversation_id ORDER BY ts DESC, id DESC) AS rn
  FROM S.conv_messages
  WHERE role = 'artifact' AND tags @> ARRAY['artifact:conversation.state']::text[]
)
SELECT
  (SELECT count(*) FROM st) AS state_rows,
  (SELECT count(*) FROM (SELECT 1 FROM st GROUP BY user_id, conversation_id HAVING count(*) > 1) g) AS duplicate_groups,
  (SELECT count(*) FROM st WHERE rn > 1) AS older_rows,
  (SELECT count(*) FROM st WHERE rn > 1 AND EXISTS (
     SELECT 1 FROM S.conv_artifact_edges e WHERE e.from_id = st.id OR e.to_id = st.id)) AS edge_referenced_older_rows;
```

- **Expected:** `edge_referenced_older_rows = 0`. Then the index will be
  created, and `older_rows` is the number of rows the schema step deletes.
- **Otherwise:** the upgrade still works, but without the index. Record the
  schema and the count on the window's packet, and decide with the project
  admin before the window.

### 1c. Backups

As the runtime profile requires: a copy of `config/` with a sha256 per file,
and, on a runtime that serves the Problem Board, the board's table dump.

## 2. Window: the source

Both halves come from **merged commits**: `kdcube` at the commit or release
that carries the new SDK, and `app-ecosystem` at the commit that carries the
new Connection Hub.

- **The platform** must import a Connection Hub that has the new contract. A
  refresh from a release installs Connection Hub from PyPI, so the
  `connection-hub` floor in the platform's `requirements-chat*.txt` must name
  a published release that carries it.
- **A maintainer refresh** stages it with `--maintainer-local-python-package`
  for every App Ecosystem distribution the images import, each from a clean
  export of the same `app-ecosystem` commit (runtime profile, "Which action").

## 3. Window: the steps

Order matters: the server goes before the client, and the app's deploy
worktree is checked out before the refresh.

1. **Hub app:** check out the Connection Hub deploy worktree at the
   `app-ecosystem` commit, without a reload.
2. **Platform:** `kdcube refresh --path <deploy worktree or clean export> --build`,
   with the package selectors from step 2. The schema step (1b) runs as the
   platform starts.
3. **Hub app:** `kdcube bundle reload connection-hub@1-0`. The receipt must
   read "mounted tree at head `<commit>`, clean".
4. **Agent apps** whose descriptors changed in 1a: reload each one.

## 4. Window: verify the platform half

- **Attestation:** `kdcube info --workdir "$WORKDIR"` matches the platform
  commit, and `kdcube bundle status connection-hub@1-0 --live` shows
  Source Attestation MATCH.
- **The index, per schema** (the name is `idx_` + schema + `_conv_state_one`):

  ```sql
  SELECT to_regclass('S.idx_S_conv_state_one') IS NOT NULL AS index_exists;
  ```

  - **Expected:** `true`.
  - **`false`:** the platform log has the warning "conversation-state rows
    referenced by artifact edges are duplicated in schema …"; see 1b.
- **Every agent app is ready:** `kdcube bundle status <id> --live`. An agent
  app that is not ready cannot publish its shared Control in step 6.

## 5. Migration: the dry run

A platform administrator, signed in to the runtime, calls the Connection Hub
operation:

```
POST https://<runtime public host>/api/integrations/bundles/<tenant>/<project>/connection-hub@1-0/operations/descriptor_controls_migrate
{"apply": false}
```

Use the runtime's public address, which the web proxy sends to chat-proc (the
same route the apply in step 6 needs).

The dry run **reads only**. Record the whole report on the window's item. It
carries ids, counts and field names, never a credential. Keep its
`report_digest`: the apply in step 6 sends it back. The Connection Hub page's
**Control cards** tab runs the same dry run and shows each row's `changes`.

| Field | What it means | What to do |
| --- | --- | --- |
| `per_user_copies` | the per-user copies still in use | `0`: nothing to migrate; skip step 6 |
| `shared_to_publish` | agents that have copies but no shared Control yet | the apply publishes these; each must be ready (step 4). Their copies move in the next dry run and apply |
| `copies[].differs_from_shared` | how the copy differs from the shared Control; `shared_control_not_published` when there is none yet | information: copies are listed, **never carried over** |
| `copies[].administrator_edited` | an administrator narrowed their own copy | **the narrowing is not kept.** Tell that administrator; they set it again on the shared Control if they still want it |
| `copies[].own_connectors_lost` | the owner's own remote MCP or A2A connectors on the copy, which the agent loses after the move because its descriptor declares no resource families | **stop for a decision** if not empty: declare the resource families in the agent's descriptor first, or accept the loss and tell the owner |
| `copies[].bound_agent_cards`, `expired_agent_cards` | Agent Cards on the copy, and how many of them have expired | expired Cards stay as they are (step 7) |
| `copies[].changes` | per differing field, what the owner `gains` and `loses` (properties: the names that differ) | information for the owners and the decisions above |
| `report_digest` | a hash of everything the apply acts on | send it as `expected_digest` in step 6 |

**The console script (steps 5 and 6).** Signed in to the runtime as a platform
administrator, open the browser's developer console (F12) on any page of the
runtime's public address and paste the script below. With `APPLY = false` it
runs the dry run, prints the report, copies it to the clipboard and remembers
its `report_digest`. With `APPLY = true` it applies exactly that dry run,
sending the digest. A runtime older than the digest returns no
`report_digest`; the script then sends the apply without one, which that
runtime takes.

```js
(async () => {
  // The runtime's tenant and project, as its bundles.yaml names them. Placeholders: replace both.
  const TENANT = 'TENANT';
  const PROJECT = 'PROJECT';
  // false = dry run (reads only; remembers its digest). true = apply exactly the last reviewed dry run.
  const APPLY = false;

  const url = `${location.origin}/api/integrations/bundles/${encodeURIComponent(TENANT)}/${encodeURIComponent(PROJECT)}`
    + '/connection-hub@1-0/operations/descriptor_controls_migrate';
  const read = async (r) => { const t = await r.text(); try { return JSON.parse(t); } catch { return { raw: t }; } };
  const data = { apply: APPLY };
  if (APPLY) {
    if (!window.__kdcubeMigrationReviewed) { console.error('Run the dry run first (APPLY = false) and review it.'); return; }
    // A runtime older than the digest returns none; it takes the apply without one.
    if (window.__kdcubeMigrationDigest) data.expected_digest = window.__kdcubeMigrationDigest;
    else console.warn('This runtime returned no report_digest: applying without one.');
  }

  const c = await fetch(`${url}/csrf`, { credentials: 'include', cache: 'no-store', headers: { Accept: 'application/json' } });
  const csrf = await read(c);
  if (!c.ok) { console.error('CSRF step failed', c.status, csrf); return; }
  const headers = { Accept: 'application/json', 'Content-Type': 'application/json' };
  if (csrf.csrf_required) headers['X-KDCube-CSRF-Token'] = csrf.csrf_token;

  const r = await fetch(url, { method: 'POST', credentials: 'include', headers, body: JSON.stringify({ data }) });
  const body = await read(r);
  const report = body.descriptor_controls_migrate ?? body;
  if (!APPLY && report.ok === true) {
    window.__kdcubeMigrationReviewed = true;
    window.__kdcubeMigrationDigest = report.report_digest;
  }
  // Applied or refused, the reviewed dry run is spent: the next apply needs a new one.
  if (APPLY) { window.__kdcubeMigrationReviewed = false; window.__kdcubeMigrationDigest = undefined; }
  console.log(`HTTP ${r.status}`, APPLY ? 'APPLY' : 'DRY RUN', report);
  if (typeof copy === 'function') { copy(JSON.stringify(report, null, 2)); console.log('The report is in the clipboard.'); }
})();
```

## 6. Migration: the apply

Run it only when the dry run's decisions are made.

**The apply runs only in chat-proc, the Card-writer process.** In any other
process it refuses with `card_writer_process_required` (status 409), even for a
platform administrator. Call it through the runtime's public address, where the
web proxy sends `/api/integrations/bundles/…` to chat-proc. Never call
chat-ingress's port, or any other service's, directly.

```
POST https://<runtime public host>/api/integrations/bundles/<tenant>/<project>/connection-hub@1-0/operations/descriptor_controls_migrate
{"apply": true, "expected_digest": "<the dry run's report_digest>"}
```

Or run the console script from step 5 again with `APPLY = true`.

The apply acts only on the dry run you reviewed. It reads the Card store once;
if that read's digest is not the reviewed one (any Control or bound Agent Card
changed since), it refuses with `migration_state_changed` (status 409) and
writes nothing: run step 5 again and review the new report. Without
`expected_digest` it refuses with `migration_digest_required` (status 400). The
Control cards tab sends the digest of the dry run on screen.

Every write is then planned from that same read and conditioned at commit on
what it recorded. A rebind holds the Agent Card, its source copy and the shared
Control at their reviewed revisions; a revoke holds the copy at its reviewed
revision and requires that no unexpired Agent Card is bound to it. A write whose
condition fails is not made, is counted (`rebind_skipped_changed`,
`revoke_skipped_changed`, `revoke_skipped_bound`) and is named in its row; the
Agent Cards stay on the copy. A copy that appears during the apply is not in the
read and is not touched.

**A `card_writer_process_required` answer** means the call reached the wrong
process. Nothing was written: correct the address and call again.

**What it does, in order:**
1. publishes the shared Control of each agent in `shared_to_publish`. Those
   agents' copies are kept in this run (`skipped_shared_published_this_run`),
   since the reviewed read has no shared Control for them; the next dry run
   and apply moves them;
2. rebinds every unexpired Agent Card on a copy to the shared Control, through
   the owner's own Card edit, one transaction per Card, at the Card's and the
   shared Control's reviewed revisions;
3. revokes each copy no unexpired Card is bound to any more, at its reviewed
   revision.

**Read `counts`:**
- `agent_cards_rebound` and `copies_revoked` should account for the dry run's
  rows;
- `revoke_refused`, `skipped_shared_not_published`, `skipped_invalid_agent`,
  `skipped_shared_not_canonical`, and any `rebind_error_…` or `revoke_error_…`
  should be absent. A row that names one says why;
- `skipped_shared_published_this_run`: expected when `shared_to_publish` was not
  empty. Run step 5 and this step again for those agents;
- `rebind_skipped_changed`, `revoke_skipped_changed`, `revoke_skipped_bound`: a
  Card changed, or an Agent Card was bound to a copy, during the apply; that
  write was not made. Run step 5 and this step again;
- `shared_publication_<outcome>` per agent: `unavailable`, `busy` or a refusal
  leaves that agent's copies in place.

**Then run the dry run again.**
- **Expected:** `per_user_copies: 0`, or only the rows the apply explained.
- The apply is idempotent: a second apply finds nothing to rebind or revoke,
  and it publishes and rebinds what an earlier run could not. Each apply needs
  the digest of its own dry run.

## 7. After: what to check, and what is expected

- **An agent turn works:** one hosted agent turn (for example lg-react)
  binds its tools, with no error in chat-proc.
- **The Control editor opens:** an administrator opens an agent's Control in
  Connection Hub, and it shows the shared Control.
- **Expected, not a defect:** an Agent Card whose owner was absent stays
  bound to its revoked copy until the owner's next turn, and may show "Control
  card unresolvable" until then. The same holds for an expired Card
  (`agent_cards_left_expired`). The owner's next sync renews it onto the
  shared Control.

## Rollback

| When | How |
| --- | --- |
| **Before the apply** | as the runtime profile says: the previous platform commit and a refresh, the previous Connection Hub commit in its deploy worktree and a reload, and `config/` from the backup. The deleted duplicate state rows are not restored, but readers only ever read the newest one |
| **After the apply** | **needs a decision first.** The copies are revoked and the Cards point at the shared Control, which the previous Connection Hub does not know. Rolling back the code alone leaves those Cards unresolvable. Prefer a forward fix |
