---
id: kdcube.procedures.runtime-profile-maintainer
title: "KDCube Maintainer Runtime Profile"
summary: "The commands for a runtime of kind kdcube that this team maintains: which action makes a change live by the tree it is in (platform refresh with package selectors, bundle reload, descriptor apply, app deploy worktree), how a board operation goes live, how each action's receipt proves it loaded the commit its ref names, and the disk a refresh needs before it and reclaims after it."
status: current
tags: [procedure, kdcube, maintainer, runtime, runtime-profile, refresh, reload, deploy]
keywords: [disk, VM disk, free space, pre-refresh gate, superseded images, builder prune, max-used-space, build cache, runtime profile, kind kdcube, releases, kdcube info, bundle status --live, pb source status, MATCH MISMATCH UNKNOWN, relative gitdir, no git evidence, kdcube refresh, --build, maintainer-local-python-package, bundle reload, bundle config apply, bundles.yaml, bundles.template.yaml, sync_board_descriptor, descriptor sync, deploy worktree, activation block, app behind its package, Connection Hub app worktree, --local-path, widget dist, eviction count, board operations, receipt names the commit]
see_also:
  - ./maintainer-rebuild.md
  - ./platform-suite.md
  - ./upgrade-shared-descriptor-control.md
---

# KDCube Maintainer Runtime Profile

## What this is

This is the profile for a runtime of kind `kdcube` that this team maintains:
a KDCube deployment whose platform, SDK and apps the team changes, refreshes
and reloads. The generic Project Board worker procedure carries no runtime's
commands; they are here. The concepts (runtime, ref, profile, repository
alias) are in the Project Board client's documentation, "Projects, runtimes
and refs".

A worker reaches this page through its project: `pb worker context` returns
`runtimes`, and a runtime of this kind names this document as its
`profile_ref` (`repo:app-ecosystem/products/kdcube/procedures/runtime-profile-maintainer.md`),
with `local_profile` the path to it on this host. A project that declares no
such runtime never needs this page.

**Every action releases, in each repository it loads, the commit its ref
names** (`releases`: a platform refresh loads `kdcube` and the `app-ecosystem`
packages it stages, an app reload its app's repository, a client switch
`applications` for the client and `app-ecosystem` for the packages it depends
on). Before it, the coordinator integrates the
commits to go live onto each ref, pushes it and fetches it on the runtime's
machine (worker procedure, coordinator reference, Reload, refresh, restart,
step 1). The action then loads that commit: the
exports a refresh stages are clean exports of it, and an app's deploy worktree
is checked out at it. **Its receipt names each of those commits**, and a receipt
that names another commit is a failed action, reported as failed with both commits.
A reload is always addressed to a commit: an app's path is its deploy
worktree at that commit, never a working checkout, whose tree at the instant
of a reload is whatever it holds.

## Which action, by the tree the change is in

Name the action by the tree the change is in; the wrong one reports a fix as
live that has never executed. The exact refresh command and its selectors are
in [the maintainer rebuild procedure](repo:app-ecosystem/products/kdcube/procedures/maintainer-rebuild.md);
use the KDCube release's own operating documentation for the exact refresh
flags supported by that installed version.

| You changed | It reaches the runtime when | Not enough |
| --- | --- | --- |
| Platform or SDK Python (`kdcube_ai_app/...`), including server-rendered OAuth consent pages | `kdcube refresh --path "$REPO" --build`, with `$REPO` a clean **git worktree** checked out at the commit the ref names (a plain export is refused: `init --path requires a local git repo`) | bare `refresh --build`, which rebuilds the old staged copy; restarting containers |
| Every `app-ecosystem` distribution the images import (read the list from the runtime's requirements files, `requirements-chat*.txt`, and what they declare, never from memory) | the same refresh, with every such distribution staged in the SAME build through `--maintainer-local-python-package DIST=SOURCE`, SOURCE a clean export of the commit the ref names, as [the maintainer rebuild procedure](repo:app-ecosystem/products/kdcube/procedures/maintainer-rebuild.md) shows | rebuilding without the selector, which keeps the published version |
| Widget `src/` | the app deploy below for the widget's bundle; the pipeline builds `dist/`, and the reload returns before that build finishes | editing `src/` alone, building widgets by hand, or reading the reload receipt as the widget being live |
| Descriptor content (`bundles.yaml`) | `bundle config apply` or `bundle reload <bundle-id>`. A prop change on a live app is a widget-wide readiness change: the deployed widget manifest records a fingerprint of all the app's props, and serving answers `widget_artifact_stale` (`application_properties_mismatch`) for every user until the app is prepared again with the new props, so make it with `bundle config apply --descriptors-location <dir> --reload`, inside a window | `refresh`, which preserves `$WORKDIR/config`; a prop edit without the reload that prepares the app; a per-user or per-agent switch kept in a deployment prop (it belongs in app state or user props) |
| An app under `apps/` | the app's **deploy worktree**, a git worktree used for nothing but deploying, is the app's only path: `git -C <deploy-worktree> checkout --detach <approved-sha>`, then `kdcube bundle reload <bundle-id>`, whose receipt must read `Loaded: mounted tree at head <approved-sha>, clean`. An app whose entry names a commit (`activation.commit`) keeps answering during the reload and follows [its own steps](#an-app-at-a-commit-a-reload-without-a-gap). In both ways web requests, the Data Bus workers and a restart load the same commit. The deploy worktrees and commits are on the project facts page. Setting or moving an app's folder is `kdcube bundle <bundle-id> --tenant <t> --project <p> --local-path <container-path>`, then a reload | a reload of an app whose path is a working checkout, which stages whatever that checkout holds at that instant; moving the deploy worktree alone when the entry names a commit, because the named commit loads and not the folder; `--local-path`, which keeps an existing `activation` block |
| A change that adds, removes or renames a board operation | the app deploy above, by itself: the board's folder holds both halves, the declaration in `config/operations.json` and the handler in `services/operation_dispatch.py` (applications), so one reload brings both. Compare the halves at the commit to deploy first ([below](#does-this-change-move-board-operations)) | a platform refresh, which carries nothing of the board; a new `pb` client before the board that knows the operation |

The Project Board host's own actions (relay restart, client source, procedure
install) are in the worker procedure's runtime actions (in the Project Board client's procedures, `problem-board-worker/references/runtime-actions.md`);
a bundle reload never restarts the relay, and a relay restart never moves a
bundle.

Copying a file into a container and restarting a container are not actions
this team has: a container-local patch is invisible to everyone, vanishes
without warning, and makes the running system disagree with the repository
while every test still passes.

## Does This Change Move Board Operations?

A board operation has two halves, and the board's folder holds both: its
declaration in `config/operations.json` and its handler in
`services/operation_dispatch.py`. One board reload brings both, without a
platform refresh. When it loads, the board compares them
(`reconcile_operation_handlers`):

- **A declared operation without a handler:** the board **refuses to start**.
- **A handler without a declaration:** the board starts, doesn't serve that
  operation, and names it in the log.

So compare the halves at the commit to deploy before planning the window. In
the applications checkout, in bash or zsh:

```bash
BOARD='playground/domain-solution/apps/problem-board@1-0'
declared() {
  git show "$1:$BOARD/config/operations.json" |
    python3 -c 'import json, sys; print("\n".join(sorted(json.load(sys.stdin)["operations"])))'
}
handled() {
  git show "$1:$BOARD/services/operation_dispatch.py" |
    grep -oE '^ +"[a-z][a-z0-9_.]*": _' | cut -d'"' -f2 | LC_ALL=C sort
}

diff <(declared <target-commit>) <(handled <target-commit>) && echo "both halves agree"
diff <(declared <running-commit>) <(declared <target-commit>)
```

The first comparison must print `both halves agree`. A line with `<` is an
operation without a handler: fix the change before any window. A line with `>`
is a handler that would not be served. The second comparison names what the
reload adds (`>`) and removes (`<`), for the window's packet.

The `pb` client keeps its own copy of the declarations and learns a new
operation with its release. The board goes first.

## Before the action (coordinator step 4)

Immediately before, besides the generic `git status --porcelain` and
`pb worker receive`: when the range touches `bundles.template.yaml`, diff the
touched entry against the live `config/bundles.yaml` first: a fix whose
descriptor is behind it deploys and cannot run. For the board, that diff is the
sync tool's dry run (Execute, below). Identical blocks sit under
different bundle ids in that file, so edit the live descriptor by locating the
bundle id, never by the first match of a block.

### Enough disk for the build: the pre-refresh gate

A refresh with `--build` needs room in **Docker's own disk**, which on Docker
Desktop is the VM's fixed-size disk, not the host's free space. Read it from
inside any running container of the stack:

```bash
docker exec <compose project>-chat-proc-1 df -kP / | awk 'NR==2 {printf "%.1f GB free\n", $4*1024/1e9}'
```

GB here is decimal (10^9 bytes), as in the dev-main watch; `df -h` prints
GiB, so its `13G` is 14 GB. **Start a refresh only with at least 14 GB free
there**; otherwise reclaim first (the two steps in "After a refresh: reclaim
and record", below), then read it again. The figure is measured: a refresh
that staged the App Ecosystem packages took Docker's disk from 14.0 GB free
down to 3.3 GB on 2026-12-06, a peak of about 10.7 GB, and the gate keeps the
bottom of such a build above 3 GB. During the build, watch the same reading,
and stop and roll back if it falls under 3 GB.

**The host's own disk too: refuse a window below 10 GiB free.** Before any
runtime window (refresh, reload or deploy), read the host's data volume:

```bash
python3 -c 'import os, shutil; print(round(shutil.disk_usage(os.path.expanduser("~/.kdcube")).free / 2**30, 1), "GiB free")'
```

It reads the volume the runtime writes, on macOS and on Linux alike. Below
10 GiB (2^30 bytes) do not start: free space first, and only your own
rebuildable files (clean pushed worktrees, scratch builds, caches; steps 4
and 5 of "After a refresh: reclaim and record"), then read it again. On 13 Dec 2026 dev-main's data volume filled (311 MiB free): Docker's
VM hit I/O errors and stopped answering, Git commits and agents' commands
failed, and relays dropped (W288). The dev-main watch raises `disk_low` in
`ACTIVE` below 20 GiB and again at 10 and 5 GiB, but it never acts on disk;
this gate is where a window stops.

### A deploy worktree the container can read

The receipt's git evidence comes from inside the container, which sees the
deploy worktree at its bundle path (`/bundles/...`), not at the host path.
`git worktree add` writes an **absolute host path** into the worktree's `.git`
file (`gitdir: /Users/.../<checkout>/.git/worktrees/<name>`), which does not
exist in the container, so the reload loads the tree but its receipt reads
`(no git evidence: bundle_path_not_a_repository)` and names no commit
(W262 line 4 proof, dev-main 2026-09-26). Give every deploy worktree a
**relative** gitdir, which resolves on the host and in the container alike as
long as the checkout's `.git` is mounted beside it at the same relative place:

- git 2.48 or later: `git -C <checkout> worktree add --relative-paths
  <deploy-worktree> <sha>`, or for an existing one `git -C <checkout> worktree
  repair --relative-paths <deploy-worktree>`.
- Before 2.48 (dev-main runs 2.43): after `git worktree add`, rewrite the
  worktree's `.git` file with the path relative to the worktree:
  `printf 'gitdir: %s\n' "$(python3 -c 'import os,sys; print(os.path.relpath(sys.argv[1], sys.argv[2]))' <checkout>/.git/worktrees/<name> <deploy-worktree>)" > <deploy-worktree>/.git`.
  The checkout's own back-link (`<checkout>/.git/worktrees/<name>/gitdir`)
  stays a host path, which only the host reads, and `git status` on the host
  stays clean.

**Check before the window**, for each deploy worktree the window moves:
`head -1 <deploy-worktree>/.git` starts with `gitdir: ../`, never
`gitdir: /`, and `git -C <deploy-worktree> rev-parse HEAD` answers on the
host. A worktree that fails either is fixed before the window, not after its
receipt comes back without evidence.

### A runtime that sees only some source folders

A runtime can mount only the folders its apps load from, instead of the whole
`paths.host_bundles_path`: an extra compose file, named in `COMPOSE_FILE` of
`config/.env`, puts an empty folder at `/bundles` and each needed folder inside
it. On a Mac, Docker holds a file open for every file it has shown a container,
so a smaller share keeps that number down.

**An app from another folder needs its mount first.** Before its entry in
`bundles.yaml` points there, add one line for the folder to that compose file,
and one for the checkout that holds the git data of its deploy worktree. Then
stop and start the runtime. Without the first the app does not load; without
the second it loads, and its next reload cannot name a commit.

- **Does this runtime do it?** `docker inspect <chat-proc> --format '{{range
  .Mounts}}{{.Source}} -> {{.Destination}}{{"\n"}}{{end}}'` shows more than one
  mount under `/bundles`.
- **The compose file lies in the runtime's `config/`,** named by its full path.
  A refresh stages the platform's source anew, so a file inside `repo/` would be
  gone, and the runtime would not start. `config/` stays, and a refresh keeps
  the lines it doesn't know in `config/.env`, `COMPOSE_FILE` among them.
- **`host_bundles_path` stays the whole folder.** The platform also finds a
  folder's path on the host by it, for code that runs in a container of its own.
- **Commits kept for a reload without a gap** are not touched: they lie in the
  runtime's managed bundles folder, which has its own mount.

### The host `kdcube` CLI is current

The attestations below are printed by the host's `kdcube` CLI, not by the
platform. A CLI older than the platform's attestation commits prints no
"Source Attestation" section and no per-service comparison at all, which
reads like missing evidence rather than an old tool (dev-main 2026-09-26: an
editable install from a checkout 45 commits behind). **Before the window:**
the CLI's source is at the platform commit the window releases (for an
editable install, `git -C <kdcube checkout> rev-parse HEAD` equals it and
`git -C <kdcube checkout> status --porcelain --untracked-files=no` is empty (tracked changes only: an operator's untracked files do not change the installed CLI), since a dirty
checkout is the same risk as a stale one; for a package, its version is that
release), and `kdcube bundle status <bundle-id>
--live --workdir <workdir>` on an app already loaded prints a "Source
Attestation" line. Advance the CLI first when either fails.

## Execute (coordinator step 5)

Execute the action the table names for the tree, at the commit the ref names:

- **An app:** first read its entry in the staged `config/bundles.yaml`
  (located by bundle id). Without an `activation` block:
  `git -C <deploy-worktree> checkout --detach <sha>` and
  `kdcube bundle reload <bundle-id>`. With one, follow
  [An app at a commit](#an-app-at-a-commit-a-reload-without-a-gap).
- **The board's descriptor entry**, in every window that reloads
  `problem-board@1-0`: after the deploy worktree checkout and any
  `kdcube refresh`, and before `kdcube bundle reload problem-board@1-0`, run
  the sync tool from the deploy worktree, so it reads the template of the
  commit being deployed. Before planning the window, select an existing
  prepared Python interpreter with PyYAML and verify the import. If that
  precondition fails, stop before the window until the prepared environment
  is supplied; dependency installation is not a window step:

  ```bash
  SYNC_PY=<absolute-path-to-prepared-python>
  "$SYNC_PY" -c 'import yaml'
  DA=<board deploy worktree>
  "$SYNC_PY" "$DA/playground/domain-solution/tools/sync_board_descriptor.py" \
    --deployed <workdir>/config/bundles.yaml            # prints the difference
  "$SYNC_PY" "$DA/playground/domain-solution/tools/sync_board_descriptor.py" \
    --deployed <workdir>/config/bundles.yaml --apply    # backup, then writes
  ```

  The template is the truth for the entry,
  except the deployment's own values the tool names (path, public URLs,
  integrations); it writes only the board's lines and checks every other app
  is unchanged. A refusal names a live key the template lacks: settle it in a
  pull request, never by hand-editing the entry. After the reload run
  `kdcube bundle catalog check --workdir <workdir>`. Report descriptor drift
  according to resource authority: for `catalog`, changed selected operations
  are `in_effect_review`; for `remote_mcp`, they are
  `suspended_until_accepted`. Wording changes affect digests, but are not
  themselves a catalog authorization decision. For capability or grant changes,
  verify Card selection, the project Control Card and resource-enforced grants;
  new operations are not granted by descriptor sync or by accepting unrelated
  changes. Name actual refusals, suspensions and required owner actions in the
  announcement, using Connection Hub's owning
  [per-resource accepted-state contract](repo:app-ecosystem/docs/connection-hub/package/delegated-cards.md#per-resource-accepted-state).
  Why: the entry was hand-synced
  twice on 2026-09-26 by two different scratch scripts and still differed
  from the template (W353).
- **The platform:** `kdcube refresh --path <clean git worktree of the KDCube
  commit the ref names> --build`, with the package selectors above, each
  selector's SOURCE a clean export of the App Ecosystem commit the ref names.
  The runtime's `config/install-meta.json` `repo_root` must name that worktree,
  because `kdcube info` attests the running images against it. From the host
  CLI release that contains kdcube #520 on, the refresh records it once the
  images are built; with an older host CLI, set it by hand after the refresh.
  Either way the worktree stays in place, since later commands read it.
  **What is down, and when:** from the host CLI release that contains
  kdcube #556 on, the refresh builds every image while the running stack
  keeps serving, and stops it only for the swap. The board is then down from
  the stop to a healthy `chat-proc`, not for the whole build, and a failed
  build leaves the running stack untouched. Record that swap interval (the
  CLI's `Docker compose stopped.` line to `chat-proc` healthy) in the receipt.
  With an older host CLI the stack is stopped before the build, so the
  window's notice names the whole build as down time. The build now runs next
  to the running stack: the pre-refresh disk gate above is unchanged, but
  memory is shared with the running services.
- **The Project Board client** on the same host: select only the approved
  commits, the client's package from applications and the packages it depends
  on from App Ecosystem, under the host agreement in the worker procedure's
  client source selection (runtime actions):

  ```bash
  pb source use-code \
    --repository <app-ecosystem-repository> \
    --ref <released-ref> \
    --expect <approved-app-ecosystem-sha> \
    --applications-repository <applications-repository> \
    --applications-ref <released-applications-ref> \
    --expect-applications <approved-applications-sha>
  ```

  Use the full approved commit. This selects the command and relay together,
  not the KDCube platform or host CLI. Verify their source evidence separately:
  the platform's `kdcube info --workdir <workdir>` attestation and the host
  CLI precondition above; the client has `pb source status` and its matching
  relay startup record below.

Why the deploy worktree: it is the app's only path, read by web requests, the
Data Bus workers and a restart alike, and nobody edits it, so the commit
checked out there is what every process loads and a restart keeps it. The
working checkouts are never an app's path.

### An app at a commit: a reload without a gap

An app loaded from its folder stops answering while its new version is
prepared, because the folder's files change in place. An app whose entry
names a commit is exported at that commit into a folder of its own, so its
present version answers until the new one is ready.

**Before you use it:** the running platform contains kdcube #697 (the present
version goes on answering), kdcube #702 (it also does when only settings
change, as the board's sync tool changes them before the reload) and kdcube
#706 (old exports are removed). For the board, the deploy worktree's `sync_board_descriptor.py` keeps `activation`
(W556); earlier versions refuse the entry.

1. Fetch the commit and check out the deploy worktree at it, as always. The
   export reads the worktree's repository, and the board's sync tool reads its
   template from the worktree. For the board, run the sync tool now.
2. Name the full commit in the app's entry, and change nothing else in it:

   ```yaml
   path: "/bundles/..."          # the deploy worktree, as before
   activation:
     commit: "<approved-sha>"
   ```

   Write the file beside the old one and exchange it in one step, since the
   running processes read it at any moment.
3. `kdcube bundle reload <bundle-id>`.

**The receipt** reads `Loaded: snapshot of` with the commit's first 12
characters and the origin `descriptor`, and `Durable: yes`. `Loaded: mounted tree` means the entry names
no commit. The reload answers at once; the switch comes when the new version is
ready. The server's log then says `Application switched to its new version`,
once in each server process.

**The way back:** the same three steps with the previous commit, the board's
sync tool included, so that it doesn't run with the newer template. The two
newest exports are kept.

**What to know**

- **The first reload that adds the block has the usual gap.** The version
  before it was loaded from the folder. So has every restart, and so has a
  reload at the commit that already runs, because nothing else can answer.
- **A platform refresh loads the named commit.** When a window refreshes the
  platform and moves the app, change `activation.commit` before the refresh,
  together with the worktree. The worktree alone moves nothing.
- **The present version stops at once, as before,** when the app has its own
  Python environment, runs a sidecar, or imports a module of its own by a plain
  name. The board and Connection Hub do none of these.
- **An export holds the app's folder only.** Code that reads files elsewhere in
  the repository doesn't find them there.

Seen on a real server on 24 December 2026, not yet on dev-main: the board took
56 s to prepare and Connection Hub 7 s, and no call to either failed in that
time (W556).

**When one window refreshes the platform and moves an app**, check the app's
deploy worktree out at its approved commit, and name that commit in the entry's
`activation.commit` where it has one, **before** `kdcube refresh --build`, then
refresh. The refresh restarts the process, and the process loads the app at
startup: the named commit, or without one the worktree. A bundle reload afterwards evicts the
bundle but not submodules already cached, so the process can run new code
against old modules. That happened on 2026-09-25: the board failed with
`ImportError: card_delegable_grants` from 11:23 to 11:27Z, until a restart
(W304 U3).

**When a refresh stages App Ecosystem at a commit, the apps from that commit
move with it.** Connection Hub is both a package the images import and an app
(`connection-hub@1-0`) loaded from its own deploy worktree, and the two are
moved by different actions. A refresh that stages the package at a commit or
tag leaves the app's deploy worktree where it was, so the app keeps running an
older commit against the newer package, and every app-side change between the
two is missing from the runtime. The receipt does not show it: the package
attestation and the app's `--live` MATCH are both true, each for its own
commit. So:

1. **The window's packet names both heads:** the App Ecosystem commit the
   refresh stages (for a tag, the commit it names:
   `git -C <checkout> rev-parse <tag>^{commit}`) and
   `git -C <hub deploy worktree> rev-parse HEAD`.
2. **If they differ, the same window moves the app to the staged commit:**
   `git -C <hub deploy worktree> checkout --detach <staged commit>`, and the
   entry's `activation.commit` where it has one,
   **before** the refresh, as above, so the refresh's restart loads it. Not a
   reload afterwards, which can keep cached submodules.
3. **The receipt proves it:** `kdcube bundle status connection-hub@1-0 --live`
   reads Source Attestation MATCH at the staged commit, the same commit as the
   staged package. A MATCH at another commit is a failed activation.

The same holds for any other app whose package the refresh stages from the
same repository: the packet lists each, with both heads.

Then **check the receipt against the approved candidate**: for an app the
reload's line reads `Loaded: mounted tree at head <sha>, clean`, or, for an
entry that names a commit, `Loaded: snapshot of` with its first 12 characters; the other of the two is
a failed activation, a `Loaded: mounted tree` line with `(no git evidence: ...)` is a failed
proof because it names no commit (fix the worktree's gitdir, above, and reload
again), and `git -C <deploy-worktree> rev-parse HEAD` is the commit on disk;
the commits the refresh exported each equal the announced commit. Compare both
with the approved candidate before anything else. A receipt that names another
commit is a failed activation: report it as failed, with both commits, and
stop there.

A bundle reload returns before the widget build finishes, and a widget has
three states after a reload: build pending, no build because the signature
was unchanged and the artifact is already current, and no build because it
broke. The receipt does not tell them apart, only the verification below does.

### A narrow platform rebuild: one package fix, nothing else

When only one change in an App Ecosystem package must reach the image (a
fix the operator needs now), a refresh from `main` would also stage every
other package change since the image was built. Build the narrow candidate
from the image's own base instead:

1. **Find the commit the image was built from**, from the running artifact:
   copy each imported package out of the container (`docker cp
   <chat-proc>:/opt/venv/lib/python3.12/site-packages/<package> ...`), hash
   every `.py` as a git blob, and find the App Ecosystem commit whose package
   trees match with zero differences (`git ls-tree -r <commit> -- <package src>`
   for each candidate commit). Check all imported packages at once; they were
   staged from one commit.
2. **Cherry-pick only the reviewed fix onto that commit**, push it as a
   release branch, and show its changed lines equal the merged change's
   (`git range-diff` or a sorted line-set diff).
3. **Run the package suites inside a throwaway container of the running
   image**, pinned by its ID, never by the `latest` tag (a local build can
   move the tag while the running stack keeps an older image):
   `IMAGE_ID=$(docker inspect --format '{{.Image}}' <running chat-proc container>)`,
   then `docker run --rm --entrypoint sh -v <release tree>:/src:ro "$IMAGE_ID" ...`,
   with the release tree's package sources first on `PYTHONPATH`, so the tests
   see exactly the running image's dependencies. Record `IMAGE_ID` in the
   window ledger.
4. **Refresh with the deployed platform commit, not a newer one:**
   `kdcube refresh --path <git worktree of the deployed KDCube commit> --build`
   plus `--maintainer-local-python-package` for every imported distribution,
   each from a clean export of the release commit. `--path` must be a **git
   worktree**: a plain export is refused before anything runs
   (`init --path requires a local git repo`).
5. When the same window moves an app, check its deploy worktree out, and name
   the commit in the entry's `activation.commit` where it has one, before the
   refresh (above).

**After the refresh**, relay channels fail with `oauth_challenge_not_advertised`
and 502/503 for about three minutes while chat-proc warms up, then reopen.
That is expected; a failure that continues past that is not. `kdcube info`
compares the *selected* with the *deployed* platform version; a mismatch that
predates the window (the selection moved without a refresh) is reported as
such, not as this window's failure.

## Verify in the running artifact (coordinator step 6)

Verify with the platform's attestations, which compare versions and symbols,
never timestamps (W31). Run all three after every window that moved anything,
for the tenant and project's workdir
(`~/.kdcube/kdcube-runtime/<tenant>__<project>`):

1. **Platform containers:** `kdcube info --workdir <workdir>` (add `--json`
   for a script). For each
   running service it compares the configured image, the latest recorded
   build and the running container's image ID, and the selected platform
   source version with the one recorded for the running image. A service
   whose source is not the commit the refresh released, or that reads
   `UNKNOWN` (an image built before the receipts existed, or one this CLI did
   not build or pull), is a failed proof.
2. **Each app the window moved**, at least `problem-board@1-0` and
   `connection-hub@1-0` when they moved: `kdcube bundle status <bundle-id>
   --live --json --workdir <workdir>`. It compares the staged descriptor's
   commit with the commit chat-proc prepared and with the commit embedded in
   the published widget (`descriptor.commit`, `chat-proc.source.commit`,
   `widget.source.commit`). **`MATCH`** is the proof; **`MISMATCH`** (the
   command exits nonzero) or **`UNKNOWN`** (evidence missing, for example a
   widget build still running) is a stop: report the fields and values it
   names and do not call the window done. **A descriptor-only apply** (a
   config change with the commit unchanged) is not proven by `MATCH`, which
   compares commits: when the change touches `delegated_catalog`, run
   `kdcube bundle catalog check --workdir <workdir>`, and otherwise read the changed config value
   back from the running bundle and name it.
   **When it adds operations,** they reach an agent of a project that has a
   Control Card only once that Control Card includes them: a project Control
   Card caps every agent Card on the project (AND), and a Card refresh is
   capped by it too; a project without one gets them on the next refresh. After the catalog
   check passes, a project admin ticks the new operations on the project Control
   Card (Team > People), and only then are agents' Cards refreshed (Refresh
   coordinator Card, Make coordinator or Make worker). Otherwise the operation
   is refused with `work_worker_operation_withheld_by_control_card`, which
   names that Control Card.
3. **The Project Board host client**, on each host whose client moved:
   `pb source status`, and the relay's first stamped startup line
   (`source=snapshot`, `app_ecosystem=<sha>`): both equal the
   App Ecosystem commit the client switch released. The platform source is
   proved separately by step 1, not by a client-selection argument.

These replace the hand checks this section used to prescribe (a symbol asked
of the process, `dist/` read inside the container): the attestations read the
same evidence from what is running and name what they compared. A reload's
eviction count is still no proof of anything outside the bundle: it says
nothing about platform packages, so a reload never applies a change to one.
For a change whose effect the attestations cannot see (a behaviour, an
endpoint), also probe that endpoint unauthenticated or ask the running process,
and name what you asked.

Say what loaded (coordinator step 7): per repository the ref, the commit it
named, and the commit range; the attestation results (`MATCH` per bundle, the
source per service, the client commits); and the eviction count or the
restarted containers.

## After a refresh: reclaim and record

Every refresh with `--build` leaves its superseded images and new build cache
behind, and on a fixed-size VM disk they add up to a failed build within a few
refreshes. So after the checks above pass, as part of the window:

1. **Remove the images the refresh superseded,** by ID. Before the refresh,
   record the ID of each image KDCube builds outside Compose (the code
   execution image, `py-code-exec`):
   `docker image inspect --format '{{.Id}}' py-code-exec:latest`. After it,
   when the tag names a new ID, remove the recorded one if nothing uses it:
   `docker ps -a -q --filter ancestor=<old id>` prints nothing, then
   `docker image rm <old id>`, never `--force`. Compose-built images that
   became dangling are pruned by the CLI's own after-build maintenance (its
   prune is scoped to KDCube's compose projects). From the host CLI release
   that labels its images (`tech.kdcube.built-by=kdcube-cli`) and removes the
   superseded image itself, check that it did, and stop recording IDs by
   hand. Never remove an image another project's container uses, and never
   run `docker system prune` or `docker image prune -a`.
2. **Bound the build cache:** `docker builder prune -f --max-used-space 8GB`.
   Step 1 frees almost nothing on its own: an image's layers stay on disk
   while the build cache still holds them (on 2026-12-06 two removed 3 GB
   images freed 0 bytes, and this prune then freed about 10 GB). BuildKit's cache
   carries no labels, so this prune touches every team's cache on the host:
   tell the other teams that use the host first, and run it only when
   `docker buildx history ls` shows no `Running` build. Read Docker's build
   history for that, not a process-name match: the `docker-buildx` plugin
   also runs for Docker Desktop's views and for `docker buildx du`. Volumes,
   containers and named images are never part of it.
3. **Record the VM's free space in the receipt,** with the reading from the
   pre-refresh gate, before and after this step: the next window's installer
   then knows whether it can start without reclaiming first.
4. **Free the host's disk only from what you made and can rebuild,** and
   **never remove a git tree a runtime names as its platform source.** Before
   removing any git tree on the host, check that no runtime's
   `install-meta.json` names it as `repo_root`:
   `grep -h '"repo_root"' ~/.kdcube/kdcube-runtime/*/config/install-meta.json`.
   On 13 Dec 2026 a disk tidy on dev-main removed a review tree that the
   runtime named there, and it had to be restored as a standalone clone
   (W288). The dev-main watch's `disk_low` incident points here.
5. **Bound the shared Go build cache at 2 GB.** Go trims its build cache
   only after five days unused and has no size cap, and the Go client's
   checks build on the host many times a day. On 14 Dec 2026 dev-main's disk
   filled, and `go clean -cache` freed about 15 GiB; on 17 Dec it grew about
   4 GiB in 20 minutes, partly from review `go test` runs. On dev-main the
   watch does this step: it trims the cache with `go clean -cache` when it is
   over 2 GB, at most every 10 minutes, only outside a window and while no Go
   build runs, and records each trim in `go_cache_trims.jsonl` (the watch's
   README; Quickstart works asked for it to live there, W365). By hand, where
   no watch runs: read its size with `du -sh "$(go env GOCACHE)"`; over 2 GB,
   and only when no Go build is running (`pgrep -fl 'go (build|test|vet|run|install)'`
   lists nothing but a long-lived `go run`, such as a viewer), run `go clean -cache`. It removes only rebuildable
   compiler output, never the module cache (`go clean -modcache` is not part
   of this step). After your own Go build or test on a shared host, run
   `go clean -cache` too. The dev-main watch names the cache's size in its
   `disk_low` alerts.

## Who clears a refresh

`kdcube refresh --build` rebuilds the operator's stack, so it is theirs to
clear, like a host service definition. Restarting a service whose definition
exists is a coordinated runtime action and needs no more than the
coordinator's list.

## Incidents this profile carries

- **2026-12-20, the Connection Hub app behind its package.** Two platform
  refreshes staged the Connection Hub package from App Ecosystem tag
  `2026.12.20.1945` and left the app's deploy worktree at an older commit. Both
  receipts were green: the package attestation and the app's `--live` MATCH
  were each true for their own commit. Two app-side changes merged that day
  stayed missing until a separate reload moved the worktree. A refresh that
  stages App Ecosystem now names the app's worktree head in its packet and
  moves it in the same window (Execute, above).
- **2026-12-03 23:53Z, both host-vault certificates expired.** The vault's
  server certificate and the deployment's client certificate had the same
  90-day life and lapsed together; after the next restart the secrets backend
  was unavailable and the board went down. Recovery now:
  1. **Check:** `kdcube info --workdir <workdir>` ("Host Vault Certificates"),
     `kdcube secrets backend host-vault renew --dry-run`, or the broker's
     `/health` detail (`server_certificate_expired`,
     `client_certificate_expired`).
  2. **Renew:** `kdcube secrets backend host-vault renew --yes --workdir
     <workdir>`. It renews both certificates from the same CA, keeps the old
     files, restarts the vault it started itself, and keeps the old client
     certificate valid until the new one is installed.
  3. **Restart:** `kdcube stop` then `kdcube start` (a runtime window on a
     shared host), so the secrets container presents the new client
     certificate.
  4. **Verify:** `kdcube info` and `/health` show both certificates `ok`.

  Early warning: `kdcube start`, `refresh` and `init` warn within 30 days;
  `pb status` names the certificates ("kdcube host-vault certificates"); the
  dev-main watch records `vault_cert_expiring`. The command and its options
  are owned by the host-vault README (kdcube
  `app/ai-app/docs/service/secrets/host-vault-README.md`, "Renew the
  certificates").
- **2026-09-22 23:52Z, a rebuild without announcement.** The coordinator
  merged KDCube #261 and ran `kdcube refresh --build` straight after, because
  the operator was waiting; three workers were mid-flight and two lost their
  channels for about five minutes. A refresh is announced and ready is
  collected before it runs, whoever is waiting.
- **2026-09-23 03:43Z, a bare rebuild took the published connection-hub.**
  `kdcube refresh --build` without `--maintainer-local-python-package` for
  every first-party package installed the published connection-hub, which has
  no `server_side_login`. chat-ingress and chat-processor died, the web proxy
  answered 502, and every relay channel reported
  `oauth_challenge_not_advertised` for thirteen minutes. The rebuild command
  is the documented maintainer one, and exit 0 is not verification.
- **2026-09-25 11:23-11:27Z, `ImportError: card_delegable_grants`:** a reload
  after a refresh kept cached submodules (Execute, above).
- **2026-10-06 15:38-15:47Z, a narrow package rebuild.** A Connection Hub
  package fix had to go live while `main` carried many unqualified package
  changes. The image's base was found by matching its installed package files
  to one commit, the fix was cherry-picked onto it, and the refresh used the
  deployed platform commit (A narrow platform rebuild, above). The first
  attempt passed a plain export as `--path` and was refused before any change.
- **2026-10-06 15:47:56Z, a reload during an operator's live test.** A
  seconds-long board reload, announced to agents, coincided with the operator
  pressing Edit on a Card. The Hub's permission check got the board's
  `ApplicationNotReadyError` and showed the operator as read-only. Tell the
  operator before a reload when they are testing, and treat "the board is
  restarting" as its own state in the UI.
- **2026-09-26 03:32-03:36Z, W326:** a board reload alone met the image's old
  operation contract. Since 10 December 2026 the board brings its own (Does
  This Change Move Board Operations?, above), so a reload no longer depends on the image for it.
