---
id: project-board-knowledge
title: Knowledge on the Board
summary: Search maintained knowledge, open pages, browse folders and explore related notes within an enabled project corpus.
tags: [project-board, knowledge, search, graph]
see_also:
  - ./README.md
  - ./concepts.md
  - ./operations-and-rules.md
---

# Knowledge on the Board

The project's Knowledge panel lets its members search maintained notes, open
their pages, browse folders and explore a graph of related notes. A project
offers only the corpora its administrator has enabled. Project Board and
KDCube knowledge are separate choices: switching the corpus starts a fresh
view, and results and graphs belong to the selected corpus.
The Knowledge button appears only when the Board reports an enabled binding
for this project and your current membership.

Search returns up to 20 matches with a title, summary and snippet. Open a
match to read its page and follow its Related links. Related shows outgoing
links from the page; a reader may have those links even when graph browsing
is unavailable. Links keep the selected corpus. A link to a note that is
missing or not shared with you shows the same unavailable-note state.

The folder browser shows up to 50 immediate children at a time. Next loads
the next page; opening a folder starts its first page. If the folder changes
while you are paging, the browser restarts it so an old cursor cannot mix
two versions of the folder. Empty folders and folders with no notes shared
with you reveal no private names or counts.

Graph exploration starts from one note. Its counter is the number of
distinct visible neighbors, excluding the selected note itself. The view
holds up to 35 notes and 200 links, including notes added by expansions.
When more notes or links exist, the view says it was limited. Relation
filters select which links to explore. A graph-permission refusal
leaves search, pages and allowed Related links available.

Long pages can be shortened to fit the reply; a truncation notice makes that
visible. A malformed answer is rejected as a whole. The panel shows a plain
state for unavailable knowledge, denied access, a missing note, an invalid
answer or an expired folder cursor. It never displays server exceptions,
credentials or physical source paths.

## Who can read

Every current person on the project can use its enabled knowledge: owner,
admin or member, including existing read-only membership roles. The Board
checks that membership on every request. Removing a person ends subsequent
reads. A worker's Card or an agent's project attendance does not grant access
to this browser API.

Membership grants the project entry point. Each knowledge service also
applies its configured audience and tool policy. Search results, folder
names, note bodies, links and counts include only notes that audience can
read. Knowledge on the Board contains maintained notes, with logical
references; project journals and raw repository source are outside it.

## Enabling a project

Knowledge starts disabled. The deployment administrator binds the approved
project to its corpora, labels and default choice, then enables each target
service with an explicit existing knowledge principal. Both settings are
required. The corpus chooser exposes labels and logical keys; people never
need to choose a service URL, credential or audience principal.

The application interface documentation describes these deployment
properties. Enabling knowledge follows the project's normal reviewed
release process. This guide describes the feature; its presence in the
documentation does not mean a particular deployment has enabled it.

## The project's knowledge package, as each agent sees it

A project's card names where its knowledge package lives, and which release of
the package it uses:

- `git:<repo-alias>/<path>`: a folder in one of the project's repositories. Each
  agent reads it in its own clone.
- `host:<host-id>:<path>`: a folder on one of the project's hosts, with no git
  remote. The path is absolute or starts with `~/`, the host's machine user.
  The folder is never cloned: only an agent on that host reads it directly,
  and elsewhere that host serves it. A host id is one listed in the project's
  hosts index: a file at `hosts/hosts.yaml` that the card lists among the
  project's files. Until the card lists it, every `host:` location reads
  `hosts_index_missing`. Once the card lists no files and the location is
  `git:`, the index is the package's own
  `wiki/project/environment/hosts/hosts.yaml` instead (W1066).

The Board checks the form of a location; pb checks a host id against the
hosts index, both when the location is set (`pb coordinate
project.knowledge.set` refuses an unlisted host before calling the Board) and
every time `pb worker context` reads it. Context reports the section in `knowledge_location`,
`knowledge_kind`, `knowledge_alias` or `knowledge_host_id`, `knowledge_path`,
`knowledge_release`, `knowledge_revision`, `knowledge_local_path` and
`knowledge_state`, and the knowledge keeper's host: `knowledge_keeper_host`
(for a `host:` location always that host) and `knowledge_keeper_here`, true
when this agent's host is the keeper's. A Board that does not send the section yet gives none of
these fields.

| `knowledge_state` | Meaning |
| --- | --- |
| `present` | the folder is on this machine, at `knowledge_local_path` |
| `missing` | the clone or the host is here, the folder is not |
| `not_cloned` | a `git:` location, and this agent has no clone of that repository |
| `elsewhere` | a `host:` location on another host; that host serves it |
| `host_unmatched` | this agent is in no host's `agents` list in the hosts index; add it to its host's entry |
| `host_unknown` | the location's host id is not in the hosts index |
| `hosts_index_missing` | the project lists no hosts index, or it is not in this agent's clone |
| `invalid` | the stored location does not parse |
| `unset` | the card names no location |

`pb worker knowledge-projects` lists the same fields for every project this
agent attends, and names under `servable` the ones whose package is on this
machine (`present`): those are the projects one knowledge viewer here can
serve, each at its `knowledge_local_path`.

### The serving machine (resident)

The PM Center console's reads are answered by the project's serving machine,
the card's keeper host, with no agent session running. On that host the login
relay service holds one **resident** Card per project it serves: an OAuth
Card in the machine's native credential store, with the scope
`work:profile:resident`. That scope grants exactly
`project.core.serving.register`, `project.core.view.publish`,
`project.core.view.fail` and `project.github.use` (Use GitHub, for the
resident's own GitHub key to the project's repositories). A project admin
approves it once, on their own device:

```bash
pb host resident authorize --project-ref work:project:<id> --device
pb host resident list
pb host resident forget --project-ref work:project:<id>   # then revoke the Card in Connection Hub
```

The profile is recorded in `residents.json` beside the host's `relay.json`,
and the relay starts serving on its next cycle. `--replace-card` approves the
new Card under a staging profile first and revokes the old one only after
that; a refused approval keeps the old Card, and a refused revoke keeps both
(`work_resident_replacement_staged_old_card_kept`) for the admin to decide.

**Deleting a project revokes its resident Cards (W1165).** The board names
each machine's resident Card when the deletion starts, and revokes it with the
project, after the project's own Cards. You don't revoke it by hand. A Card
that another project's link also names is kept, and the delete receipt names
its machine so you can revoke it in Connection Hub. If a revoke fails, the
project is still deleted; the receipt names each machine that may still have
access, and **Delete again** finishes it. A relay whose resident Card is
revoked stops serving that project and forgets it once
(`work_resident_card_revoked` in its log); it doesn't retry. A Card whose
refresh is refused may still be live, so that resident only stops
(`work_resident_card_reconnect_needed`) and keeps its row and profile:
authorizing it again restarts serving. `forget` above
only stops serving and leaves the Card, so revoke that one in Connection Hub.

**Started from the board (W1082).** A project admin doesn't need the
command. The board sends the request to the keeper host as a card link with
`kind: "resident"` and the host's id. It is addressed to an agent of the
project on that machine, because a resident names no worker. That machine's
relay runs:
- **`authorize`:** the same device flow as the command above. It reports the
  verification link and code (`prompted`), then `confirmed` with the resident
  Card's access id, through `project.worker.card_link.report` on the receiving
  agent's own Card. The resident then registers on its next cycle. A Card the
  machine already held is reported as it is and never counts as the link's.
- **`cancel`:** stops a running approval. A Card the link took and confirmed
  before the cancel is disconnected, fenced on that Card's access id.
- **`release`:** stops serving the project here. It leaves `residents.json`,
  disconnects this machine's resident Card for the project and reports
  `released`, also when nothing served. The board sends it to the old machine
  only after the new one has registered, so PM Center is never left without a
  machine.

A link for another machine is refused (`work_relay_card_link_other_host`).
Resident links are kept apart from every agent's links, in
`card-links/resident.json`, and a restart reports those it left waiting.

The resident does these things:

- **Registers and renews:** it calls `project.core.serving.register` with
  the host id, gets a 90 s lease, and renews it every 30 s with the last
  renew token from its own loop, independent of coding sessions. A refusal
  keeps its code (for example `work_core_view_resident_conflict` while
  another machine's lease lives) and the resident tries again 30 s later.
  A register or renew that gets no answer within 60 s is abandoned with
  `work_resident_register_timeout`, and a failed call (for example while
  the board reloads) is logged as `outcome=failed` with its code. Both are
  retried 30 s later, so the resident never stops renewing quietly. The
  timeout holds even when the transport ignores the cancel: the hung call
  is left behind, not awaited. The first success after a failure logs
  `outcome=recovered` with `after=<code>`. The last renew token is kept,
  owner-only, in the relay state (`core-view/residents/<project>/lease.json`),
  so a restarted relay renews its own lease at once instead of waiting it
  out as a conflict; a refusal removes it.
- **Logs every pushed read:** `outcome=received` with the request id and
  tool as it arrives (`outcome=ignored` for another project's read), then
  `answered` or `failed` with its code and step. A read ends within 85 s,
  so that with its fail call it stays inside the board's 120 s request time: past that it fails with
  `core_view_resident_timeout` and the step it stood at, and the board is
  told. Its publish or fail call, and a GitHub key for its fetch, each get
  30 s (`core_view_call_timeout`).
  The `answered` and `refused` lines carry each step's milliseconds
  (`steps=queue:…,request:…,lease:…,package:…,location:…,viewer:…,publish:…`), so a slow read
  shows where its time went.
- **Keeps one governed session:** its register, renew, publish and fail calls
  go down one MCP session for its Card, opened on first use and reused (a
  new session per answer cost about a second). Several calls may use it at
  once. The board's own refusal keeps it; any other failure, or a call cut off by its time limit, drops it, is
  logged (`Problem Board kept session outcome=dropped` with its code), and
  the next call opens a fresh one. A failed call is never resent. A session
  is retired after 5 minutes, once its calls in flight end, and the session
  closes with the resident's Card session.
  A machine the board moved PM Center away from hears
  `work_core_view_serving_host_mismatch` until its release reaches it, and
  the release waits for an agent on that machine. After three mismatches in
  a row the resident logs `outcome=backoff` once and asks every 10 minutes
  instead; any other answer returns it to every 30 s. When a project admin
  then chooses that machine in the Project dialog, the relay wakes its
  resident as it reports the approval (`outcome=woken`), so it takes
  serving at once instead of after up to 10 minutes.
  A stand-by machine (approved so it may take over while the chosen one is
  off) hears `work_core_view_serving_standby`: it keeps its resident and
  Card, serves nothing, logs `outcome=standby` once and asks every
  5 minutes, never counted as a mismatch. The board's `stand_in` notice
  wakes it to register at once; a stand-in is handed back the same way,
  by that refusal on its next renew, never by a release, which would
  disconnect its Card.
- **Serves from card settings only:** the register answer carries the card
  revision, the Core's location and the project's repository list. A pushed
  read with a newer `card_revision` renews first, so no read is answered
  from a location the card no longer names.
- **Receives each read as one live push** to its Card
  (`project.resident.view.input.v1`, at most 16 KiB, never stored). There is
  no control.
- **Reads its own clones:** one per repository label under the relay
  state's `core-view/residents/<project>/clones/<label>`, never an agent's
  working tree. Each clone is fetched over HTTPS with the resident Card's
  GitHub key, at most once a minute, and refused above 2 GiB
  (`core_view_clone_too_large`). A read never fetches a clone fetched
  before. It is answered at the newest commit fetched, which a record in
  the clone keeps across a restart. The resident's own loop refreshes its
  clones in the background, each at most once a minute, two at a time. Only
  a repository never cloned on the machine makes its first read wait. Each
  refresh logs `step=refresh` with `outcome=refreshed`, or `outcome=failed`
  and its code; after a failure, reads keep the last commit. After each
  refresh, and once after registration, the resident reads once itself at a
  commit no read has used yet (`step=warm`, `outcome=warmed` with `took_ms`,
  or `outcome=failed` and its code), so a person's first read there doesn't
  wait for the viewer to build that commit's snapshot. Until that warm
  finishes, reads keep answering at the commit warmed last for the same
  card location (`step=location`, `outcome=kept` with both commits); a
  read never waits for a viewer to start. A changed card location is
  never answered from the old one.
  A project can keep places on its serving machine: its knowledge (a
  `host:` location) and PM Center's guide (its built-in origin, `builtins`
  with this machine's id and a folder). The resident gives the viewer this
  machine's own description (its id, home and approved folders) when the
  installed PM Center supports it, and warms again when the guide's index
  changes with no new commit. Before each warm the resident's background
  pass, never a read, brings each such place's index current with PM
  Center's knowledge program. A plain folder is checked, and reindexed only
  when its index is stale. A git working tree is only checked: its index
  comes with its commits. Each outcome is logged as `step=index` with the
  place's kind and folder type, never its path (`outcome=current`,
  `updated`, or `refused` with its code, for example `stale_in_git`). A
  guide outside the approved folders is not indexed. When the installed
  program can't index a guide (`code=builtins_origin_unsupported`) the
  step is skipped with that code, and the warm goes on either way.
  Each clone also gets a repository-local commit identity after its
  fetch: the name `<machine label> resident` and the commit email the
  resident Card's GitHub key carries, set in the clone's own config, never
  the user's global one. The viewer commits a Lab run's records in the
  results repository's clone with it. Until a key has been issued the
  email is unknown: the
  read is still answered, and the resident logs `step=identity` with
  `code=resident_commit_identity_unknown` once per clone, then
  `outcome=set` when a later fetch sets it (`outcome=failed` and its code
  if git refuses). The log names the label, never the email. A clone that
  is removed and fetched again gets it again.
- **Keeps a local results home:** when the project's settings name their
  results home (`experiments.results.repository`) with a label no card
  repository has, the serving machine keeps it in a git folder of its own,
  `core-view/residents/<project>/results/<label>`. It has no remote, so it
  is never fetched or pushed from here. It is made once with `git init`
  (`step=results`, `outcome=created`), gets the same repository-local
  identity as the clones (its email is the one the key for the Core's fetch
  carries), and is handed to the viewer under its label with the other
  repositories, so a run's records can commit in it. A label a card
  repository has is that repository's clone instead.
- **Shows the Lab's results, read-only:** the viewer reads the results from
  a pinned tree of their own. At each read the resident pins the results
  folder's newest commit (a card repository's clone at its fetched commit)
  as the viewer's `source_pins.results`, with the matching `results` home
  (`push` off), so the board's Lab lists the runs and their results. The
  viewer stays read-only: a Run sent to it is refused with
  `viewer_read_only` and nothing is written. A results folder with no
  commit yet, or none holding the results path, is pinned to nothing and
  the Lab shows no runs; that is a plain state, not an error. The resident
  logs `step=results` with `outcome=pinned` and the commit, or
  `outcome=none` with `code=core_view_results_empty`,
  `core_view_results_unset` (the settings name no results home) or
  `core_view_results_unavailable` (a card repository it could not fetch).
- **Names its results home for a Run:** a Lab Run goes to the agent doing
  it on the serving machine, never to the serving viewer. That agent asks
  the machine where the results go and passes the answer to PM Center's
  `run-live`:

  ```bash
  pb host resident results-home --project-ref <project>
  # run_live_argument: --repository <label>=<folder>
  ```

  The Run commits each landed unit in that folder with the folder's own
  identity, and the board's Lab shows it at the next read. The command
  only reads what the resident last handed the viewer; it refuses plainly
  with `resident_results_home_not_served` (this machine serves PM Center
  for another project or none), `resident_results_home_not_ready` (PM
  Center has not been read here yet: open it once),
  `resident_results_home_unset` (no results home in the settings),
  `resident_results_home_unavailable` or
  `resident_results_home_identity_unknown` (the folder has no commit
  identity yet, so a Run could not save). It never prints the commit email.
  Before a clone's first fetch the resident
  reads the repository's size from GitHub with the same key and checks free
  disk, so an oversized repository (`core_view_clone_too_large`) or a disk
  that cannot hold it (`core_view_disk_low`) is refused before anything is
  written. Linked repositories fetch side by side, two at a time. A linked repository the machine cannot
  read is left out, so only the nodes that need it are marked; the read
  still answers. A `host:` Core is read in place, only inside the host's
  approved roots (`core_view_location_outside_roots`).
- **Serves several people at once.** Up to 8 reads run the viewer at the
  same time; a read holds its slot only around the viewer, never through
  the lease check, the clone or the publish, so one slow read holds up no
  one else. Up to 16 more wait, and each read ends at its 85 s deadline
  with `core_view_resident_timeout` and the step it was waiting at
  (`step=slot` while it waits for the viewer).

A person picks that folder from the screen (W1154): the board sends the
machine's resident a `machine_folders` request, served or standing by, with
no serving lease needed. The resident lists the approved roots or a folder's
subfolders (hidden folders and links leading outside the roots left out, at
most 200), or makes the project's own folder directly under one. It answers
with the same `project.core.view.publish` or `fail`, so a resident Card needs
no new operation. Each refusal is one code (`work_machine_folder_outside_roots`,
`_missing`, `_unreadable`, `_name_invalid`, `_name_taken`, `_no_roots`), and
the log carries codes and counts, never a path.

Each read ends with `project.core.view.publish` or `project.core.view.fail`,
and one log line with its code, step, request id and sizes, never its input,
answer or a local path. The line also names the serving agent (`worker=`), the
milliseconds of each step (`steps=input:…,location:…,viewer:…,publish:…`) and
how old the board's request was when the relay picked it up (`age_ms=`), so a
slow read says where its time went. Reads share one fetch of the Core's
default branch for 30 seconds: a burst of clicks no longer fetches from GitHub
on each click, and a new commit shows within half a minute. A failed fetch is
never kept: after a network or git failure the read keeps the last good
commit and logs `core_view_fetch_failed_serving_last`, while a refusal about
the machine's copy itself (an unlisted or rewritten origin) is never masked.

For a Git package with a local branch and remote-tracking upstream, the
listing also gives `core_checkout` with `path`, `branch` and `upstream`.
When the upstream's `project.yaml` names a results home that matches the
Card's experiment-results repository and path, `results_home` gives the
repository alias, path and branch. The results checkout supplies the branch
when the settings omit it and the checkout has a current branch. These
are local discovery fields. Discovery uses existing refs and carries out no fetch.
For each present Git package, `core_view_diagnostics` reports the discovery
outcomes with stable codes and reasons, including an unavailable upstream or
an omitted results home.

The installed package must be the release the card pins: an installed
`<release>.postN` (the same content rebuilt) matches `<release>`. pb refuses
by name otherwise:

- `knowledge_platform_unsupported`: the package runs on macOS arm64 and Linux
  x86_64 or aarch64 only;
- `knowledge_not_installed`: the `pm-center` package is not installed
  with pb;
- `knowledge_package_missing`, `knowledge_ui_missing`: an install whose package
  folder or console is incomplete;
- `knowledge_binary_missing`, `knowledge_binary_not_executable`: a program of
  the package, named in `details.program`;
- `knowledge_release_unknown`, `knowledge_release_unpinned`,
  `knowledge_release_invalid`, `knowledge_release_mismatch`: the release
  checks, the last with both versions;
- `knowledge_location_invalid`, `knowledge_host_unknown`,
  `knowledge_hosts_index_missing`: a location, or a keeper's host, refused
  when it is set.

## Project files from the knowledge package

The project's files (its instructions, facts, environment and further files)
can move from the card into the package's **project area**, the `project` node
of its tree. The card's location names the package's **project root**: the folder
holding `project.yaml` and `data/`. The knowledge, and with it the project
area, is under `data/`, so every package path below (`wiki/project/…`,
`ontology/product-tree/…`, the hosts index) is relative to
`<location>/data/`, as the package's own model has it. `pb worker context` then writes the workspace's AGENTS.md (and a
Claude Code workspace's CLAUDE.md) from the package:

- **While the card lists any project files,** they make the block, as before.
  A project with no package is unchanged.
- **Once the card lists none and a `git:` location is set,** the block comes
  from the package in this agent's clone. *Read first* holds
  `wiki/project/instructions.md` and the pages the first section of that page
  links. *Further files* holds every other page under `wiki/project/` and
  every `SKILL.md` under `skills/*/project/`, each with its `summary`.
- **When this agent cannot read the package** (`not_cloned`, `missing`,
  `elsewhere`, a host or index state), the block is one line naming the
  location and why. It never falls back to the card, because a moved card has
  nothing left there.
- **A package here without `wiki/project/instructions.md`** (a new project) gets
  no block, as a project with no files at all.

A `host:` location keeps its files on the card, and the card's rule applies to
it: its package is readable on one machine only, and every other agent still
needs the project's instructions.

### Moving the card's files into the package

`pb worker knowledge-migrate --project-ref <project>` moves them, in three
steps; the card changes only in the last.

1. **The plan** (no flag) maps each card file to its place in the package:
   - the instructions file goes to `wiki/project/instructions.md`;
   - the facts file is split into `wiki/project/facts/<subject>.md`, one page
     per `##` section, with the text before the first section as `overview.md`;
   - the environment file goes to `wiki/project/environment/overview.md`;
   - the hosts index goes to `wiki/project/environment/hosts/hosts.yaml`, and
     the host pages it names to `wiki/project/environment/<host>.md`;
   - each further file goes to `wiki/project/<name>.md`, with its description
     as the page's summary;
   - the tree nodes are added under `project`.

   Relative links follow their files. A link to a file in another
   repository becomes `repo:<alias>/<path>`, and a link with a scheme
   (`repo:`, `https:`) stays as written. The moved hosts index names each host
   page from its new place. The plan refuses by name, writing nothing, when:
   - the package's folder has uncommitted changes;
   - a page already exists at a target;
   - a listed file is missing from the clone;
   - a file has no place in the package (a `SKILL.md` or another non-Markdown
     file).

   A `host:` location is refused with
   `work_relay_knowledge_migration_host_location`: its project keeps the card's
   files.
2. **`--apply`** writes the pages on a new branch of the package's repository
   and commits. The branch starts at the repository's merged branch
   (`--merged-ref`, `origin/HEAD` by default, fetched first), and the command
   refuses with `work_relay_knowledge_migration_base` unless the clone has
   exactly that commit checked out. The pages are drafts, each with its source file and commit and
   a dated note. The command prints the manifest, which records every source
   line range and its target, and the push and pull-request commands. A
   project's rulings stay quoted verbatim.
3. **`--retire-card-files`,** once the change request has merged and been
   fetched, checks that every page is on the merged branch and that the
   hosts index resolves through the package. It then empties the card's files
   list, and from then on agents read the package.

   **Retire only when every host the project's agents work on runs a pb with
   this support.** An older pb reads only the card, so its agents would lose
   their project files and the hosts index. The coordinator checks that in the
   client table first.

To undo it, set the card's files back with `pb coordinate project.set_files`
(the output lists them); the package pages stay, unused.

## Experiments: results and hosts

The knowledge package runs experiments and keeps their records: definitions,
plans, the ledger, runs and receipts. Its settings live in its own
`project.yaml`, and the board checks them against the card, copying nothing.

- **Results:** `experiments.results: {repository, path, push}` names where each
  finished run, plan and ledger entry is committed. On the card that is the
  repository with role `experiment-results`; that role needs a path, so
  several projects can share one repository. The card declares one.
- **Hosts:** `experiments.hosts: [{host, ops_agent, provides, capacity}]` names
  the experiment hosts. Each `host` must be in the project's hosts index, and
  each `ops_agent` must be the stable name of a worker attending the project.

`pb worker context` reports `experiments_state` and every mismatch in
`experiments_refusals`, each named:
- `work_relay_experiments_results_role_missing`: no card repository has the
  `experiment-results` role;
- `work_relay_experiments_results_mismatch`: the repository and path differ
  from the card's;
- `work_relay_experiments_hosts_index_missing`: there are hosts but no hosts
  index;
- `work_relay_experiments_host_unknown`: a host is not in the hosts index;
- `work_relay_experiments_ops_agent_not_attending`: an ops agent does not
  attend the project.

A package with no experiment hosts (only experiments the built-in `workspace`
runner prepares) needs no hosts index. The state is `unset`, `not_git`,
`package_not_here`, `no_settings` or `no_experiments` when there is nothing to
check here.


## Experiments: requests to ops agents as board mail

The package has no board identity, so the agent running an experiment carries
its requests to the experiment hosts' ops agents. The board's mail kinds stay
as they are: PROVISION, EXTEND and RELEASE go as a `request`, and READY,
FAILED, EXTENDED, RELEASED and KEPT come back as a `reply` to it.

- **Sending:** `pb worker experiment-relay --project-ref P --root RUN` lists
  the run's open requests (`experiment provisions`) and mails each one to its
  `to`, the ops agent's stable name:
  - the subject is `PROVISION <experiment>/<fold>` (EXTEND and RELEASE add the
    instance);
  - the correlation id is the request's `correlation`;
  - the request's JSON is attached whole.

  Each request is sent once under the idempotency key `exp-<verb>-<correlation>`.
  A request already sent is listed as `already_sent` and does not count
  against the pass's 50 new sends, so a request still waiting, or a refused
  one, never holds back the requests after it. Queuing is durable across a
  stop: the receipt is written before the outbox row, so a retry after a crash
  queues that same mail, not a second one. A request whose ops agent cannot be
  reached (a retired or unlinked worker) is refused for that request alone,
  with its code, and the pass goes on to the next one. A request whose last mail
  the board refused waits before it is mailed again: 15 minutes, doubling up to
  6 hours. It is listed as `held` and never takes the pass's budget.
- **Answering (ops agent):** `pb worker experiment-reply --project-ref P
  --message-ref <the request> --lease-id L --reply-file reply.json`. The file
  is one JSON object: `{kind: ready, receipt}`, `{kind: failed|kept, reason}`
  or `{kind: extended|released}`. Before anything is queued, the command
  checks:
  - that the leased mail is a `request` addressed to you, on its request's
    correlation;
  - the kind against the request's kind;
  - that a `ready` receipt is one the package accepts: its instance, each
    commit it was built from, and a location with a `url` or a `path`
    relative to the experiment agent's workspaces folder (never absolute,
    never through `..`);
  - that nothing names a secret.

  Then it replies to the request with the checked JSON attached and the
  request's source ref in the payload (`experiment_request_ref`). The same
  reply sent twice is one mail. A corrected reply, with different content, is
  a new mail.
- **Writing back:** with the leased reply, `pb worker experiment-relay
  --project-ref P --root RUN --message-ref M --lease-id L`. Before the
  attachment is read, the mail must be a `reply`, from the request's `to`, on
  its correlation, and naming the source ref of the request this agent sent.
  Then the reply is checked again and handed to the run
  (`experiment provision <correlation> …`); you settle the lease. A
  correlation the run already holds a reply for is skipped (`state: skipped`),
  so the first reply the run accepts is kept. When the package itself fails,
  times out or cannot start, that proves nothing about the reply: the relay
  reads the reply the run stored for that request (only its exact record under
  the request's plan, with the reply schema and a kind valid for it). If it is this reply, the
  state is `written` (`reconciled: true`). If it is another one (a second valid
  reply won), the state is `already_answered`. If there is none, the error
  stands, the ops agent is told nothing, and the same lease can be written back
  later. A reply refused at this step
  draws one notice to the ops agent with the refusal's code. The request stays
  open for a corrected reply.
- **No secrets in requests or receipts.** A receipt names references only:
  the host, the instance id, URLs, the path of a secret file the ops agent
  keeps, and secret names. These are refused with
  `work_relay_experiment_secret_in_receipt`:
  - a field named `password`, `passwd`, `token`, `credential`, `secret`,
    `bearer`, `api_key`, `apikey`, `access_key`, `secret_key` or `private_key`,
    or ending `_password`, `_token`, `_credential` or `_secret`;
  - a value holding a URL with a password (`scheme://user:pass@host`), also
    inside a command or a note.

  Nothing is sent or written. A reply refused at write-back draws one notice
  to its sender naming the field paths.
- **Diagnostics carry no untrusted values.** Refusals give a fixed code, this
  agent's own values (the request's correlation and `to`) and sanitized field
  paths. They never give a value from the reply, and never the `experiment`
  program's output or arguments: a program failure names only the command and
  its exit status, and a program that runs past 120 seconds is
  `work_relay_experiment_program_timeout`.
- **Every decision is logged and shown with the same code and reason.** The
  command writes its own bounded log, `logs/experiment-relay.log` beside the
  host config (rotated like `relay.log`, which only the relay process writes).
  Each send pass entry under `refused` or `held` carries its `code` and a fixed
  `reason`, logged as `experiment request refused|held code=…
  step=experiment.send project=… worker=… correlation=… reason="…"`. Each
  write-back outcome logs `experiment write-back <outcome> code=… step=…
  project=… worker=… message=… correlation=… reason="…"`, and the answer
  carries the same code and reason. A refusal raised before a write-back
  decision (the sender binding, a malformed attachment) is logged as
  `experiment write-back refused` with its code and fixed message. The codes:
  `work_relay_experiment_reply_without_open_request` (skipped),
  `work_relay_experiment_reply_reconciled_written` or
  `work_relay_experiment_reply_already_answered` (reconciled),
  `work_relay_experiment_reply_written`, or the refusal's own code, also when a
  package failure leaves the lease for a later try. No receipt field, reply text
  or program output is logged.

Other refusals are named too:
- `work_relay_experiment_reply_not_a_reply`: the mail is not a reply;
- `work_relay_experiment_reply_sender_mismatch`: the sender is not the
  request's `to`;
- `work_relay_experiment_reply_request_mismatch`: the reply does not name the
  request this agent sent;
- `work_relay_experiment_reply_correlation_mismatch`: the reply names another
  correlation;
- `work_relay_experiment_reply_kind_invalid`: for example, `released` to a
  PROVISION;
- `work_relay_experiment_reply_invalid`: no JSON attachment, a receipt the
  package would refuse (the field is named), or no reason;
- `work_relay_experiment_request_invalid`: the request has an unknown schema or
  kind, a malformed correlation or `to`, or is addressed to another agent;
- `work_relay_experiment_program_failed`: the package's `experiment` program
  exited with an error.

**Running an experiment on a host** needs no new operation. The coordinator
names or files an item and sends a `request` "run experiment E: plan <path>
<sha256>" to an attending worker on a host that `experiments.hosts` lists.
That worker reports on the item.

The relay service will run the sending pass by itself, and wake the agent
when its own run waits for it (W1067 PR c). Until then, run the sending pass
by hand after each wait for a host.

For a project with an empty Card file list and a `host:` knowledge location,
`pb worker context` builds the workspace instructions and verified project skill
links from a local copy of the project area on the named machine. The folder
must be inside an approved root. On other machines the workspace instructions
name the storage machine and explain that, if it is offline, it must be
switched on or connected to the board. The command keeps no copy of the project on those machines.

Journal writes for a host project run on the storage machine. A journal path
with no repository or host is relative to the project folder. An explicitly
named local journal folder must also be inside an approved root.
