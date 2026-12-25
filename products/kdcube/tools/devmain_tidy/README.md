# dev-main tidy

Keeps a maintainer's local KDCube host (the `dev-main` host) from filling its disk with what the board teams create:
agent workspaces and scratchpads, Docker build cache and images, runtime logs, backups. It sits next to the
[dev-main watch](../devmain_watch/README.md) as its own launchd agent (`tech.kdcube.devmain-tidy`): the watch runs
every minute, reads and has two bounded actions; the tidy runs twice a day.

Twice a day it **records** (phase 1): it measures the folders the teams fill, and Docker's own accounting by type, and
appends one line to `~/.kdcube/devmain-tidy/growth.jsonl`; `report` compares the records and names what grew most.
Then it **tidies** (phase 2): it removes, by rule, what the teams fill and nobody uses, and appends what it freed to
`tidy.jsonl`. Installed without `--live` the tidy is a dry run: it says what it would remove and changes nothing.

## What it measures

| What | How |
| --- | --- |
| Free disk on the data volume | `shutil.disk_usage` |
| The teams' folders (`ROOTS` in `devmain_tidy/record.py`): agent workspaces, runtime projects, Claude accounts and IDE versions child by child; backups, test runners, the host vault, caches, deploy and review worktrees, Docker's disk image | `du -sk`, 180 s per folder |
| Agent scratchpads and task output, per workspace | `du -sk` under `/private/tmp/claude-<uid>/` |
| Docker by type: images, containers, volumes, build cache (count, active, size, reclaimable) | `docker system df` |

A person's own checkouts and documents are not listed, so they are never read. A folder that cannot be measured or
listed in time is recorded as unknown, never as zero, and the record is still written. In `report` a folder that
appeared counts its whole size (`new`), one that disappeared its loss (`gone`), and an unknown one is listed apart and
never counted. A folder that could not be listed makes every folder under it unknown in that comparison, never `gone`
or `new`. Every outcome is logged on stderr as
`devmain_tidy.<step> outcome=<code>`, with paths only, never contents.

## Use

```bash
python install.py              # show the launchd agent it would install (nothing changes)
python install.py --apply      # install it: records and tidies (a dry run) at 07:00 and 19:00 local, and once at load
python install.py --remove     # remove it; the records stay

python -m devmain_tidy.run record    # one record now
python -m devmain_tidy.run report    # what grew most over the last 7 days (--days, --top)
```

Install from a clean export of one commit, as the watch is installed.

## Phase 2: what the tidy removes, and what it never touches

- **Removed, by rule** (`devmain_tidy/tidy.py`):
  - Docker build cache beyond the newest 2 GB (`docker builder prune --reserved-space 2GB`). The cache regrows by
    several GB with each platform rebuild, so an age limit alone would not bound it;
  - dangling images (`docker image prune`, never `-a`: a tagged image no container uses can still be a tool's, such
    as a database client);
  - watch and tidy source folders beyond the two newest, never the one a launchd agent runs from;
  - agent scratchpad folders (`/private/tmp/claude-<uid>/<workspace>/<session>/`) with nothing written for 3 days, no
    file open in them, and no session transcript written for 3 days. When the open files cannot be listed (`lsof`
    failed, timed out or listed nothing), no scratchpad is removed that run (`tidy_open_files_unknown`).
- **Reported only, for a person:** Docker volumes; stopped containers, with their compose project label; agent
  workspaces (`git gc` at most); board backups (each project prunes its own after an ALL CLEAR); the host vault's
  audit log (its owners rotate it); a person's IDE folders; agent session transcripts, which are never deleted.
- **Never touched:** a person's own checkouts and files, the deploy worktrees, a runtime's data folders, other
  projects' containers and volumes, anything outside the user's own folders.
- **Never during a window:** it does not act while the watch's `WINDOW` lock exists or a `kdcube`, compose or build
  process runs (`skipped`, with the reason). While it acts it writes that lock itself
  (`<project> <item> <start> <end>`, the watch's format; the installer's `--window <project> <item>` names them) and removes it after, only if it is still its own line.
- Every removal is logged on stderr (`devmain_tidy.<rule> outcome=removed`, with the path and size), every refusal
  with its code; each run adds one line to `tidy.jsonl`.

```bash
python -m devmain_tidy.run tidy            # what it would remove now (nothing changes)
python -m devmain_tidy.run tidy --live     # remove now
python install.py --apply --live           # the agent records, then tidies for real, at 07:00 and 19:00
```
