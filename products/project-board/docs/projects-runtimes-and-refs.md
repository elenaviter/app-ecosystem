---
id: project-board-projects-runtimes-and-refs
title: Projects, Runtimes And Refs
summary: The three kinds of Project Board project and what each declares - its instructions, repositories and runtimes - so one worker procedure serves them all.
tags:
  - project-board
  - projects
  - runtimes
keywords:
  - project record
  - runtime profile
  - repository refs
see_also:
  - ./README.md
  - ./concepts.md
---

# Projects, Runtimes And Refs

Project Board serves three kinds of project (operator, 2026-09-22):

1. **KDCube maintainer:** KDCube itself changes, and the team refreshes and
   reloads a KDCube deployment.
2. **App builder:** agents build an app on a KDCube deployment, and configure,
   reconfigure and reload that app.
3. **Independent project:** nothing to do with KDCube, and not running on it.

The worker procedure is the same for all three. What differs is data the
project declares: its instructions, its repositories and its runtimes. This
page defines the four concepts that data is made of, shows each case as a
worked example, and names where a project's setup lives.

## Four concepts

1. **Runtime (service locality).** A named place where the project's system
   runs and the team acts on it: a KDCube deployment, a staging server, a
   device, or none. For each runtime the project declares its actions
   (refresh, reload, restart, deploy, test), who may trigger each one, and the
   host it is triggered from. A runtime names a **profile**: the procedure
   document with the commands for that kind of runtime. The generic worker
   procedure carries no runtime's commands.
2. **The integration point is a git ref.** Work from many agents on many
   machines converges on a ref (a branch or a tag) pushed where the
   coordinator and every runtime's machine can fetch it. Keeping that ref
   coherent is the coordinator's job. The rule is the same on one machine and
   on many: a checkout is not the ref until it is pushed and fetched.
3. **A runtime action releases a named ref.** "Refresh from tag X", "reload
   bundle Y at the commit `origin/main` names". The ref is fetched onto the
   runtime's machine first, and the action loads the commit it names, never
   whatever a working tree holds at that moment. The action's result names the
   ref and the commit that loaded; a result that names another commit is a
   failed action.
4. **Sources are addressed by repository alias plus commit, never by path.**
   `repo:<alias>/<path>` at a commit means the same thing on every host.
   Agents explore the project through their own checkout of a ref and through
   what the board carries (mail, attachments, journals, plan items). Nothing
   crosses machines as if on a shared filesystem unless the project publishes
   it that way.

## Worked examples

**KDCube maintainer.** Runtime `maintainer-host`, kind `kdcube`, host
`maintainer-host`, profile: the KDCube maintainer profile.
Actions `refresh` (a platform rebuild with package selectors) and
`bundle-reload`, each triggered by the coordinator from `origin/main` of its
repository. A change is live when the coordinator has integrated it onto
`main`, pushed it, fetched it on `maintainer-host`, and the action's receipt
names that commit. Workers on other hosts never act on `maintainer-host`: they
push, and ask.

**App builder.** Runtime `staging`, kind `kdcube`, the host that runs the
app's KDCube deployment, profile: the KDCube app-builder profile, which knows
bundle reload and descriptor apply but not a platform rebuild. Action
`bundle-reload` from the app repository's `release` branch, triggered by the
coordinator or the app's owner. The platform itself is someone else's.

**Independent project.** A library with no deployment declares no runtime:
its workers receive no refresh, reload or bundle instruction, and "live" means
merged and released through the project's own pipeline. A project with a
device or a server declares that runtime with its own kind and profile, for
example `deploy` from a tag, triggered by the operator from a build host.

## Where a project's setup lives

The target home is the project's **Control Card**, which already carries the
project's access rule. Until setup is configured
there, a person sets it up by hand: the instructions file and the runtimes go
in `project-setup.json` at the root of the project's journal home, reviewed
like any journal change, and `pb worker context` returns them. The Card will
hold the same fields, so only where they are read from changes.

| Setting | What it gives | Today |
| --- | --- | --- |
| **Project instructions** (one file per project) | Every participant reads the same project rules on attending (`project_instructions_ref`), whatever repositories it touches. Repository `AGENTS.md` files keep describing how to work in their code. | `instructions_ref` in `project-setup.json` |
| **Repositories of the project** | Aliases, so `repo:<alias>/...` resolves to each worker's own clone, `<workspace>/<alias>`; assignments carry and validate repository plus base commit; each repository's integration ref, from which runtime actions release; a per-host check that the repositories and Git access exist; which repositories are in scope. | assignment bindings and each worker's workspace clones; each runtime action's `releases`: a repository alias and its integration ref |
| **Additional skills** | Project-specific know-how installed for every participant, such as a runtime profile. | each runtime's `profile_ref`, read from `pb worker context` |
| **Runtimes** | Where the project's systems run, their actions, who may trigger them, from which ref. | `runtimes` in `project-setup.json` |
| **Journal home** | Where the project's decisions and history are kept, and where this setup file sits: a folder in a repository (`repo:<alias>/<path>`), or a folder on one of the project's machines (`host:<machine id>:<path>`, see below). | a project setting already (`pb worker context`) |
| **Participants' default Card** | The operations a new worker starts with. | the profile the operator authorizes each worker with |

### A journal kept on a machine

A project whose data stays on one machine, with no upstream, keeps its journal
home in a folder there: `host:<machine id>:<path>`, the path absolute or under
`~/`.

- **On that machine,** an agent reads and writes the folder in place. No clone
  is made and nothing is fetched. The machine is the one whose own host id the
  place names, read from its relay configuration. The folder must be inside the
  folders the machine's owner approved for project work
  (`pb host configure --add-allow-root`).
- **On any other machine,** journal commands are refused as
  `location_on_another_machine`, with one sentence naming the machine. Nothing
  is relayed.
- **A plain folder has no upstream,** so nothing in it was published or
  verified. Its entries are admitted as written, and the index answer and
  `pb worker journal-search` mark each one `admitted: written (no upstream)`.
  A running entry is admitted the same way, since there is no history to check
  it against. A folder that is a git working tree keeps the usual checks.
- **Links:** nothing in the folder is read through a link. An entry named
  through a link is refused (`journal_entry_link_refused`). The index skips a
  linked file and reports it as an exclusion, never reading what it points to.

### `project-setup.json`

```json
{
  "schema": "problem-board.project-setup.v1",
  "instructions_ref": "repo:<alias>/<path>/project-instructions.md",
  "runtimes": [
    {
      "name": "maintainer-host",
      "host": "maintainer-host",
      "kind": "kdcube",
      "profile_ref": "repo:app-ecosystem/products/kdcube/procedures/runtime-profile-maintainer.md",
      "actions": {
        "refresh": {"who": ["coordinator"], "releases": [
          {"repository": "kdcube", "ref": "origin/main"},
          {"repository": "app-ecosystem", "ref": "origin/main"}
        ]},
        "bundle-reload": {"who": ["coordinator"], "releases": [
          {"repository": "applications", "ref": "origin/main"}
        ]}
      }
    }
  ]
}
```

Every action must name `who` and `releases`: each repository it loads, by alias, and the git ref it releases there, so its result can name the commit that loaded in each. An entry that cannot be read is
left out and named in `project_setup_issues`; a missing file gives empty
fields. Neither ever fails `pb worker context`.

An action written with the older `from_ref` key instead of `releases` is not
read: it is left out and named in `project_setup_issues`.

### Where a worker reads the project's setup

Each worker reads its project's setup, and all other project state, from its
own clone of the repository: `<workspace>/<alias>`, where `<workspace>` is the
folder `pb worker context` names for that worker and `<alias>` is the
repository's alias on the project card. That holds for every worker,
coordinator included, and for every read and write of project state:

- **`pb worker context`** reads `project-setup.json`, `project-facts.md`,
  `project-environment.md`, the instructions file and each runtime's profile
  through the worker's clones, and returns `journal_home_commit` (the commit of
  the worker's clone they were read at) and `journal_clone`: the alias, the
  folder, and how current the clone is against `origin/<branch>` (the declared
  branch, else the remote's default) as last fetched: `current`, `ahead`,
  `behind`, `diverged` or `no_upstream`. The context compares local refs only;
  it never fetches.
- **A lag is named, never fatal.** A clone that is behind puts one line in
  `project_setup_issues` with the fetch and fast-forward that fixes it. A clone
  that is missing makes `journal_state` `unavailable` with
  `journal_repository_root_missing`, naming the alias and the folder. In
  neither case is another checkout read instead.
- **The journal is the worker's too.** When a journal repository is configured,
  entries are authored in an item-scoped feature worktree, not the clean clone
  or a shared cross-feature journal tree. After review and merge, the worker
  fetches and fast-forwards its own clean clone; `pb worker journal-index` and
  `pb worker journal-search` use an index of that worker's own, under the
  host's journal root in `workers/<worker-name>/`; and a journal view the
  board asks a worker's relay for is read from that clone, with its commit and
  clone state beside the result.
- **Update or supersede (W1031).** An indexed entry whose file was amended under
  the same `entry_ref` (a reviewed, merged change) is indexed again with
  `pb worker journal-index ... --update`. Without the flag the command refuses
  it with `field_journal_receipt_conflict`, naming both routes in
  `update_action` and `required_action`. A real replacement is still a new entry
  whose `supersedes_ref` names the old one, and the old entry stays hidden as
  before. `--update` indexes only a published version: the commit on the clean
  clone's HEAD whose file equals the entry. An older version restored in the
  working tree is refused; a committed revert is a new version. The receipt
  advances only from a version published before the target: its commit, or its
  hash for a receipt written before this change. So an older operation never
  overwrites a newer receipt (`journal_update_stale`). Equal bytes published
  again at a newer commit move the receipt's commit, and a receipt without a
  commit is stamped with one (`materialize`). Retrying the same commit
  replays the operation, and the same text published again later at a new
  commit is a new one. On a host with no receipt yet, an unflagged run indexes
  the published version as before and records that host's step as
  `materialize`. A deliberate amendment commit carries `Journal-Update:
  <entry_ref>` and `Journal-Worker: <stable worker name>` in its message's final
  paragraph. `pb worker journal-history --repository-journal-ref ...` pages the
  entry's published versions from Git, and shows a version without those
  trailers with intent and worker `unknown`. A missing `--repository-journal-ref`
  prints its form, `repo:<alias>/<path to the entry>`.
- **Running entries are append-only for every reader (W1031).** A running
  entry is one file per feature per UTC month at
  `journal/features/<feature>/<YYYY-MM>.md`, holding `pb-record` sections.
  Search, catalog browse, refresh and `journal-index` all read it through one
  check against its Git history. Each published version must keep every record
  of the last accepted version, byte for byte and in order, and only append. A
  version that rewrites or removes a record is reported
  (`journal_running_entry_rewritten`, naming the served and observed commits),
  readers keep getting the accepted version, and `journal-index` refuses it. A
  later commit that restores the accepted records and appends a correction is
  accepted again. Running status is sticky: dropping `kind: running` from the
  front matter does not lift the check. An entry whose history is shallow,
  missing or not in Git is left out (`journal_running_history_unavailable`)
  rather than served unverified.
- **Search freshness follows the local source, not only the binding.** CLI
  journal search and ordinary relay reconciliation share a locked freshness
  check. Clone HEAD, binding revision, source identity and journal file
  metadata identify the indexed generation. An unchanged generation does not
  reread journal bodies; a clone advance, edit, addition or removal refreshes
  the disposable index automatically. No panel-open request or manual reindex
  is needed after an ordinary merge and clone update. This check never fetches:
  `current_local_source` certifies the worker's local source only, and the
  accompanying clone state compares the last fetched remote ref, not live
  upstream availability.
- **Heartbeat maintenance never waits on the shared relay loop.** Each worker
  channel owns one reusable background journal job, shared by its transient
  attendance adapters. While it is running, heartbeats return `refresh_pending`
  and controls and peer channels continue normally; repeated heartbeats do not
  queue jobs. A later heartbeat applies only the matching binding's result and
  reports any local failure. Polling and the view lock stay on the event loop;
  completed incident/field writes use the channel's separate store executor.
  Slow journal work never occupies that serialized field-I/O queue. The job
  uses separate index connections and a
  cooperative 30-second maintenance budget, including cancellable catalog and
  index lock waits. Channel shutdown cancels pending work and drains the tracked
  job before replacement; it never abandons a thread that can still mutate the
  index. An already-running OS/index operation must finish before that drain
  completes, so cancellation is not a claim of hard preemption.
- **Requested journal views use that same owned executor.** Catalog searches,
  browsing, document reads and clone stamps never run synchronously on the
  shared loop. One view at a time follows any tracked refresh; heartbeats do
  not queue more jobs behind it. The cooperative 30-second view budget covers
  scheduling and cancellable lock waits. Cancelling a request or closing its
  channel fences and drains its tracked work before releasing it; no late
  result is published. Only the loop publishes the completed response.
- **Remote views disclose their snapshot limits.** Updated relays publish
  `source_commit` plus a bounded `snapshot_status` on the existing expiring
  view. It gives the index state/time, local-source freshness, issue and
  exclusion counts with fixed summary codes, and checkout comparison against
  the last fetched remote ref. It never transfers local paths, diagnostic
  messages, raw source receipts or secrets. `current_local_source` does not
  certify live origin freshness. Legacy publishers have unknown freshness,
  not an implicitly current index. A catalog hash binds its rows, cursor,
  source commit and status; replay cannot replace a ready view's status or
  source commit. Closing or expiring the view erases its status metadata.
  The existing table gains an additive JSONB column; deploying that schema
  remains a separately governed runtime action.
- **Serving selection is not author selection.** The reader offers online,
  active, linked workers with `journal-view` capability, invalidates a selected
  worker when these structured facts change, and fences late responses from
  the old selection. The server applies the same eligibility check. Selecting
  all offered journal statuses sends no status restriction, including historic
  status values absent from the buttons. An empty page describes this local
  snapshot and its filters; it does not claim the current project journal is
  empty. Partial, unavailable and legacy status are visible beside results.
  A separate product-work hold is not inferred from a worker's free-text info
  line and does not authorize resuming that worker.
- **An empty result is not a freshness diagnosis.** Search returns an `index`
  status with its source commits, recording time, compatibility issues and
  exclusions. A skipped invalid entry makes the index `partial`; historical
  compatibility warnings remain `ready_with_issues`. A changed source is
  `stale` until refresh succeeds. An unavailable source, a source changing
  during refresh or an index failure refuses the search with an explicit
  error and records unverified freshness. An inaccessible source is not synced
  as an empty collection; the previous source receipt remains diagnostic
  evidence, and an interrupted or failed write is never certified as ready.
  It never borrows another worker's checkout. These are LOCAL
  diagnostics; they do not publish journal bodies or absolute source paths to
  the board. A restart reuses the persisted generation check rather than
  trusting an old `ready` label.
- **A relay channel never depends on a clone.** A missing clone is reported
  for the project whose journal needs it; controls keep flowing.

A host-wide checkout is never a source of project state, however current it
looks: another worker's or a person's checkout lags, or carries edits nobody
else can see, and a setup read there looks like no setup.

The host's repository map (`journal_workspace.source_repositories` in the host
relay config, `pb setup --source-repo`, and its `read_root` and `read_ref`
entries) is no longer read for project state. It is still parsed, validated
against the approved roots and shown by `pb host inspect`, so existing host
configurations keep loading; the relay's housekeeping still advances a
configured read root, which nothing reads any more. Its removal is tracked as
a separate change. `source_repository_urls`, which lets the board link
portable `repo:` refs, is unaffected.
