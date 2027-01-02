# dev-main watch

A health watch for a maintainer's local KDCube runtime that also serves the Problem Board (the `dev-main` host).
Every minute it checks the runtime read-only, decides, runs **at most one safe recovery action** (`kdcube start` on the built images, or a Docker Desktop restart), records the
incident and alerts. It needs no credential and no third-party package.
It also keeps the shared Go build cache under its cap (below). Docker's build cache is capped by the
[dev-main tidy](../devmain_tidy/README.md), which runs twice a day.

## What it checks

| Check | Problem code | Safe action |
| --- | --- | --- |
| Docker engine answers, and every Docker call of the pass finishes in time; the VM's network is not hung (`virtio_net … TX timeout`, `no route to host`) | `docker_unreachable` | `docker desktop restart`, on the third consecutive pass, announced before and after (the operator answered "yes": it also stops her other local stack) |
| Memory: `vm_stat`, `sysctl vm.swapusage`, the kernel pressure level, `fseventsd`'s resident size (read by its exact PIDs) | `memory_pressure` (swap ≥ 90 %, `fseventsd` ≥ 2 GB, or the kernel at warning or above) | none: alert. It also **withholds the Docker restart**, as does memory that cannot be read: on 2–3 Dec a restart did not relieve an `fseventsd` and swap hang; a person restarts `fseventsd` (Quickstart, "Docker hung under memory pressure") |
| The referent stack's app containers are Up, whatever their health (chat-proc, chat-ingress, metrics, web-proxy) | `stack_down` | `kdcube start --workdir <referent>` on the images already built, on the third consecutive pass |
| chat-proc and kdcube-secrets are healthy | `service_unhealthy` | none: a person decides |
| No Redis `Too many connections` in chat-ingress over the last two minutes | `redis_pool_exhausted` | none: alert |
| The board answers: its public endpoint, asked without credentials, returns the board's own 401 (no worker session needed) | `board_down` | none: alert |
| The public tunnel, where one is set up (`~/.kdcube/ngrok/site-app.Caddyfile` exists): Caddy answers on port 18080 and ngrok's local list (`127.0.0.1:4040`) has the tunnel to it. Both are asked on this machine, so the check costs the board nothing | `tunnel_down` | none: alert. macOS brings the tunnel back when it runs as services |
| Host-vault certificates: critical at 7 days or less | `vault_cert_critical` | none: renewal is a person's step |
| Host-vault certificates: 8 to 30 days left | warning `vault_cert_expiring` | none, ever |
| Free space on the host's data volume below 20 GiB (2^30 bytes) | `disk_low`, an incident in `ACTIVE` for both coordinators, raised again each time free space crosses a lower band (10 GiB, then 5 GiB) and never on a pass that stays in its band; cleared when free space is back above 20 GiB (a band is left only 1 GiB above its threshold, so a reading at a threshold does not flap) | none, ever (the Go build cache cap below is separate): free space is a person's step, by the runtime profile's "After a refresh: reclaim and record". While free space is under 20 GiB the alert names the shared Go build cache's size (`go env GOCACHE`, read with `du` at most every 10 minutes): on 14 Dec 2026 the disk filled and cleaning that cache freed about 15 GiB (never a git tree a runtime's `install-meta.json` names as `repo_root`). Below 10 GiB the runtime profile's pre-refresh gate refuses a window. On 13 Dec 2026 the disk filled while this was a warning raised once, on the watch's first pass (W288) |
| The system's open files, `kern.num_files` against `kern.maxfiles`: 60 % or more | `file_handles_high`, cleared below 55 % | none, ever: alert. The incident names the processes that hold the most (below) |
| The open files of Docker's virtual machine, one process with a limit of 184,320: 150,000 or more | `docker_files_high`, cleared below 140,000 | none, ever: alert. The clean-up below starts at 120,000; this says that it was not enough |
| The system's file entries (vnodes) that can be reused, `kern.free_vnodes` against `kern.maxvnodes`: under 20 % | `vnodes_low`, cleared at 25 % | none, ever: as the row above. `kern.num_vnodes` is not used: it sits at its maximum on a healthy Mac |
| Docker's own disk (on Docker Desktop the VM's fixed-size disk), read with `df` inside chat-proc: below 14 GB (decimal), the free space a refresh needs before it starts (the runtime profile's pre-refresh gate) | warning `vm_disk_low` | none, ever: reclaiming is the runtime profile's "After a refresh: reclaim and record" |
| The shared Go build cache (`go env GOCACHE`), read with `du` at most every 10 minutes | none: housekeeping | `go clean -cache` with the Go build cache over 2 GB (decimal), at most every 10 minutes, and only outside a window (no `WINDOW` lock, no window process), in a pass that ran no recovery action, and while no Go build runs: no `go build|test|vet|run|install` started less than 10 minutes ago, read from `ps -axo etime=,command=` (a `go run` stays alive as its program's parent, so one that has served for hours, such as a PM Center viewer, is not a build); when the process list cannot be read, nothing is trimmed. The agent's `PATH` includes `go`'s folder (`install.py`), or the cache could not be read and the cap would never act. It removes only rebuildable compiler output. It never touches the module cache (`go clean -modcache` is never run), a worktree or checkout, or any other user's home: it trims only the cache `go env GOCACHE` names for the user the watch runs as. Each trim is one line in `go_cache_trims.jsonl` (size before and after, freed, exit code, duration). On 17 Dec 2026 the agents' Go build cache grew about 4 GiB in 20 minutes, partly from review `go test` runs, while a platform refresh needs 20 GiB free (W365) |

A check that could not be made (for example no `curl`) is unknown, never read as down.

The Board probe uses the URL in `devmain_watch/board-url.txt` by default. To use another deployment's public endpoint, pass `--board-url` to `install.py` or to `python -m devmain_watch.run` for a single pass.

### Who fills the disk (W335)

While `disk_low` or `vm_disk_low` is raised, the watch also reads, at most every 10 minutes, the largest temporary
folders, so a coordinator can ask each owner at once instead of searching by hand (on 16 Dec 2026 the disk fell four
times in a day, each time to agents' folders under `/private/tmp`).

- **What it lists:** the top-level folders of `/private/tmp`. A Claude Code folder (`claude-<uid>`) is listed by
  what is inside it: each session scratchpad, `claude-<uid>/s/<id>`, and each other folder (a working folder's task output,
  `tasks`, `bash-edit-diff`), all sized by one more `du -d 2`. The largest 8 are kept, largest first.
- **For each:** `path`; `gb`, decimal GB, from `du -k -x -d 1` on `/private/tmp` (one argument, however many folders
  it holds) and `du -d 2` on each `claude-*`, all within one 60 s deadline; `last_write`, the newest mtime of the
  folder and its direct entries; `user`, its POSIX owner; and `agents`, the agent aliases it can be traced to, never
  guessed. An owner that can't be read stays empty.
- **Who an agent is (W471).** On dev-main every agent runs as one user, so `user` names nobody to ask. An alias comes
  from, in this order:
  - **a Claude Code scratchpad:** its `<id>` is derived from its session id (the first 16 hex digits of the
    session id's SHA-256, as an integer, modulo 10^12). The session folder `claude-<uid>/<cwd slug>/<session id>/`
    names the session's working folder, as a slug, every character other than a letter or digit turned into `-`.
    When that slug is a pb workspace's path, under `~/.kdcube/pb/workspaces` or `~/.pb/workspaces`, the workspace
    folder's name is the agent's alias. The record also carries the scratchpad's `session`;
  - **a working folder's task output** (`claude-<uid>/<cwd slug>/`), the same way;
  - **a path or a worktree's `.git` gitdir** that names `.../pb/workspaces/<alias>/`.

  This is Claude Code's own layout, read on 21 Dec 2026, not a documented contract. If it changes, a folder names
  no agent, never a wrong one. A folder made with `mktemp` names no agent.
- **Where it goes:** the field `temp_folders` of each incident pass record, the last reading in `temp_folders.json`,
  and the largest three on the `ACTIVE` line of a lower disk band and in the `vm_disk_low` warning.
- **What it never does:** it is read after the pass's action, so it never delays one; a `du` that times out reads as
  unknown, never as empty; and it never removes, moves or changes anything. Freeing the space stays the owner's step.

### Who holds the open files

On 22 Dec 2026 dev-main answered "too many open files in system", and minutes later macOS panicked and restarted. It
had 63 % of `kern.maxfiles` in use. The likely limit was the smaller table of file entries, so the watch reads both.

While `file_handles_high`, `docker_files_high` or `vnodes_low` is raised, every pass also counts the open files of each process:

- **Where it goes:** `file_holders` in each incident pass record: the 5 largest (`pid`, `name`, `open_files`), the total
  counted, and `unread_processes`. The largest three are on the `ACTIVE` line.
- **What it cannot see:** another user's processes, the system's own among them. They are counted in
  `unread_processes`, so compare `counted` with `open_files` before naming a culprit.
- **What it holds back:** both safe actions, `kdcube start` and the Docker restart, for as long as either problem is
  raised. With the table full, `docker info` cannot even start, which looks the same as a Docker that does not answer.
- **What it never does:** it reads no file name and no content, and it ends no process. A Docker restart, which
  releases what Docker's virtual machine holds, stays a person's decision: it stops the board for every project.

**Every command is bounded.** Each runs in its own process group, its output read through a pipe (a probe needs no
disk); at its deadline the whole group is killed and the watch waits at most 2 more seconds for it, then goes on (a
process stuck in the kernel on a full disk can outlive the kill). **Nothing written before the action can stop it:** a
Go cache reading or a restart announcement that cannot be saved on a full disk is skipped, and the pass still decides
and acts. A Docker call that runs out of time makes the pass `docker_unreachable`, even after
a quick `docker info`: an engine that answers `info` and then hangs on `ps` must not read as the stack being down.

**Never:** a refresh, a rollback, a prune or any removal (the Go build cache trim above is the one removal), a descriptor change, a Card change, a relay or container
restart (Docker Desktop itself is the one restart, as above). Those are runtime windows agreed with the other teams, or the operator's decision.

### Docker's open files are kept low

Docker Desktop's Linux keeps every shared file open on the Mac for as long as it remembers it, so ordinary reading of
the board's data fills Docker's process, and macOS allows one process 184,320. At **120,000** the watch makes that Linux
forget the unused ones, once: `echo 2 > /proc/sys/vm/drop_caches`, in a short container with full rights. No file is
deleted and nothing stops. On 23 Dec 2026 it took dev-main from 165,733 to 127,017 in 13 seconds.

- **Switch it on:** `touch ~/.kdcube/devmain-watch/DOCKER_FILES_ON`, only with the operator's yes. **Off:** remove that
  file. In dry-run mode it only writes what it would have done.
- **At most once an hour, with one second try, and never** while a window is open, in a pass that ran a safe action, or while Docker does not
  answer. It writes the reason once.
- **The second try** comes five minutes after a run that worked but freed less than 10,000: something was reading many
  files just then. It happened on 24 Dec 2026, when a search over a shared folder ran at the same moment, and the next
  turn would have been an hour away. A second try that frees little doesn't count towards the stop below.
- **From 150,000 it does not wait for the hour,** once `DOCKER_FILES_URGENT_ON` lies beside the other switch, and only with the
  operator's yes to that too. It then runs at most once a minute until the count is lower, also when the hourly runs
  stopped themselves. Such a run is marked `urgent` in the record and judges nothing.
- **The record:** one line for each run in `docker_files.jsonl`: time, count before, count at least a minute after,
  seconds, exit code. A count more than 5 minutes late is written down, but judges nothing.
- **It stops itself** when two hourly runs in a row freed less than 10,000, with the warning `docker_files_stopped`. To let it
  try again, remove `docker_files.json`.
- **The image** is one exact `alpine`, named by its digest in `docker_files.py`, because it runs with full rights. It has
  to be on the machine and is never fetched; without it a run fails, and two of those stop it.
- **It ends** when fewer folders are shared with the containers. It is not the repair.

## Limits

- At most one action per pass, and never the same action again within 15 minutes, also when all was well in between. Another action may follow at once: after
  a restart of the host, the Docker restart is followed by `kdcube start` as soon as the stack has been down for three
  passes (22 Dec 2026: a cooldown shared by both kept the stack down for 13 minutes, until a person started it).
- After three actions in one incident it stops and hands the incident to a person (`handed_off`).
- A Docker Desktop restart is bounded at 150 s (a restart that works takes under a minute). When it runs out of time
  the watch hands the incident to a person at once (`handed_off` in `ACTIVE`, with "timed out"), and never restarts
  Docker again in that incident. On 14 Dec 2026 a restart on a full disk ran out its old 300 s bound and was recorded
  only as `rc=124`, while a person was already restarting Docker by hand.
- It only observes while `~/.kdcube/devmain-watch/WINDOW` exists. Any team's installer writes it at a runtime
  window's announcement and removes it at the ALL CLEAR, as one line:
  `<project> <item or correlation id> <start ISO> <expected-end ISO>`. A lock more than 30 minutes past its
  expected end is stale: the watch alerts (`window_lock_stale`) and still never acts. A lock whose line doesn't
  parse (empty, free text, a bad date) still holds the watch to observing, but it raises `window_lock_malformed`
  and is taken to end 4 hours after the file was written (its mtime), so it goes stale like any other lock. It also only observes while any `kdcube refresh|start|stop|reload|bundle`,
  `docker compose` or `docker build` process runs on the host. That's an implicit window: another team may be
  mid-refresh.
- **A pass under a window never counts.** The consecutive-pass counters start again at zero on every window pass, so
  an action needs its full three passes after the window ends. On 4 Dec Docker hung during the other team's reload,
  and one pass fell between their two locks while the count stood at 9: a live watch would have restarted Docker in
  the middle of their own recovery.
- **A window holds its lock across its whole recovery.** The reset above only covers passes under a lock: three
  passes (about three minutes) with no lock and Docker still down allow a restart. So a team that, for example, takes a
  backup, reloads and then restarts Docker keeps one lock from the announcement to the ALL CLEAR, never two locks with
  a gap between them. Extend the expected end in the same line when the recovery runs long.

## Records and alerts

Under `~/.kdcube/devmain-watch/`:
- `incidents/<id>.json`: every pass of an incident, with its checks, verdict and action receipt (command name, exit
  code, duration). It never holds command output or values.
- `ACTIVE`: one line while an incident is open. Coordinators check it in their recurring guard turn, and relay it
  session to session. The watch never writes to a session socket and sends no board mail, because a launchd job has
  no worker session.
- `state.json`, `warnings.json` and `go_cache.json` (the last Go build cache reading and trim): what the watch remembers between passes.
- `go_cache_trims.jsonl`: one line per Go build cache trim, in dry-run mode what it would have trimmed.
- `docker_files.json`, `docker_files.jsonl`: the last run on Docker's open files, and one line for each.
- `temp_folders.json`: the last reading of the largest temporary folders and their owners, taken only while the disk
  is low (above).

On an incident, an action, a recovery or a lower disk band it shows a macOS notification and rewrites `ACTIVE`;
so it does when a problem appears in an open incident or clears while the incident stays open (a low disk can hold one
open for days, and a Docker outage inside it must still be heard). A
warning alerts once when it appears or changes. In dry-run mode every alert says "(dry run)".

## Install

```sh
cd products/kdcube/tools/devmain_watch
python3 install.py                 # show what would be installed
python3 install.py --apply         # install, dry-run passes only (decides and records, never acts)
python3 install.py --apply --live  # allow the safe actions
python3 install.py --remove        # uninstall; records stay
python3 -m devmain_watch.run --dry-run --home /tmp/watch   # one pass by hand
```

**On a Mac, from an agent that Project Board started, the installer changes nothing and says so.** macOS lets such a
program unload a start item, but not load one, so the watch would stay off. To give a running watch new code there,
keep a copy of the folder its start item names, put the new files into that folder, and write the commit into `VERSION`
beside `install.py`. The next pass, within a minute, uses them.

## Tests

```sh
python3 -m unittest discover -s tests
```

The tests replay four real outages: a restart of the host after which Docker came back and the stack did not, expired host-vault certificates, and a Docker VM network hang followed by
exited app containers and a relay in backoff, and a Docker that hangs (a fake Docker CLI on `PATH` that answers
`info` and then hangs with a grandchild holding its output, and a restart that runs out of time). They also cover the limits, the window lock, the warning alerts, the Go build cache cap (and that this README and the runtime profile name the same cap) and
the safe-action set, and that the temporary-folder reading names owners, is bounded and changes nothing.
