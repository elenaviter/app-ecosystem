"""Measure the folders the board teams fill and Docker's own accounting; compare records over days.

Read-only: nothing here removes, moves or rewrites a file. Every outcome is logged on stderr with a code
(``devmain_tidy.<step> outcome=<code>``), never a file's content.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

DU_TIMEOUT_S = 180
DOCKER_TIMEOUT_S = 60
RECORD_FILE = "growth.jsonl"

# Paths relative to the user's home, and whether each is measured child by child (one line per agent workspace, per
# runtime project, per Claude account, per IDE version). Only folders the teams fill are listed: a person's own
# checkouts and documents are never read.
ROOTS: tuple[tuple[str, bool], ...] = (
    (".kdcube/pb/workspaces", True),
    (".kdcube/kdcube-runtime", True),
    (".kdcube/backups", False),
    (".kdcube/test-runners", False),
    (".kdcube/host-vault", False),
    (".kdcube/devmain-watch", False),
    (".kdcube/devmain-watch-src", False),
    (".kdcube/devmain-tidy", False),
    (".kdcube/ngrok", False),
    (".claude-accounts", True),
    (".claude", False),
    (".codex", False),
    (".cache", False),
    (".npm", False),
    ("go/pkg", False),
    ("src/kdcube/deploy", False),
    ("src/kdcube/reviews", False),
    ("src/products/deploy", False),
    ("Library/Caches/go-build", False),
    ("Library/Caches/ms-playwright", False),
    ("Library/Caches/Homebrew", False),
    ("Library/Caches/JetBrains", True),
    ("Library/Application Support/JetBrains", True),
    ("Library/Logs/JetBrains", False),
    ("Library/Containers/com.docker.docker/Data/vms", False),
)


def log(step: str, outcome: str, **fields: object) -> None:
    extra = "".join(f" {key}={value}" for key, value in fields.items())
    print(f"devmain_tidy.{step} outcome={outcome}{extra}", file=sys.stderr)


@dataclass
class Host:
    """What a pass reads from the machine; tests replace each part."""
    home: Path = field(default_factory=Path.home)
    # Agent scratchpads and task output: /private/tmp/claude-<uid>/<workspace>, one line per workspace.
    scratch: Path = field(default_factory=lambda: Path(f"/private/tmp/claude-{os.getuid()}"))
    run: Callable[..., subprocess.CompletedProcess] = subprocess.run
    disk_usage: Callable[[str], object] = shutil.disk_usage
    now: Callable[[], dt.datetime] = lambda: dt.datetime.now(dt.timezone.utc)
    roots: tuple[tuple[str, bool], ...] = ROOTS


def du_kib(host: Host, path: Path, label: str) -> Optional[int]:
    """Allocated size in KiB, or None when it could not be measured in time."""
    try:
        done = host.run(["du", "-sk", str(path)], capture_output=True, text=True, timeout=DU_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        log("du", "timeout", path=label)
        return None
    first = (done.stdout.split() or [""])[0]
    if not first.isdigit():
        log("du", "unreadable", path=label, exit=done.returncode)
        return None
    if done.returncode != 0:
        # du still prints a total when some entries cannot be read: the total is kept and the partial read logged.
        log("du", "partial", path=label, exit=done.returncode)
    return int(first)


def _children(root: Path, label: str) -> Optional[list[Path]]:
    """The children to measure one by one, or None when the folder cannot be listed (the root is then unknown)."""
    try:
        return [child for child in sorted(root.iterdir()) if not child.name.startswith(".") and not child.is_symlink()]
    except OSError as error:
        log("list", "unreadable", path=label, error=type(error).__name__)
        return None


def measure_folders(host: Host) -> dict[str, Optional[int]]:
    sizes: dict[str, Optional[int]] = {}
    for relative, split in host.roots:
        root = host.home / relative
        if not root.is_dir():
            continue
        if not split:
            sizes[relative] = du_kib(host, root, relative)
            continue
        children = _children(root, relative)
        if children is None:
            sizes[relative] = None
            continue
        for path in children:
            label = str(path.relative_to(host.home))
            sizes[label] = du_kib(host, path, label)
    if host.scratch.is_dir():
        children = _children(host.scratch, "scratch")
        if children is None:
            sizes["scratch"] = None
        for path in children or []:
            label = f"scratch/{path.name}"
            sizes[label] = du_kib(host, path, label)
    return sizes


def measure_docker(host: Host) -> Optional[dict[str, dict[str, str]]]:
    """Docker's own accounting by type (images, containers, volumes, build cache), as docker prints it."""
    try:
        done = host.run(["docker", "system", "df", "--format", "{{json .}}"], capture_output=True, text=True,
                        timeout=DOCKER_TIMEOUT_S)
    except FileNotFoundError:
        log("docker", "no_docker")
        return None
    except subprocess.TimeoutExpired:
        log("docker", "timeout")
        return None
    if done.returncode != 0:
        log("docker", "error", exit=done.returncode)
        return None
    found: dict[str, dict[str, str]] = {}
    for line in done.stdout.splitlines():
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            log("docker", "skipped_line")
            continue
        found[str(row.get("Type", ""))] = {key: str(row.get(key, "")) for key in ("TotalCount", "Active", "Size", "Reclaimable")}
    return found


def data_volume() -> str:
    return "/System/Volumes/Data" if Path("/System/Volumes/Data").is_dir() else "/"


def record(store: Path, host: Optional[Host] = None) -> dict:
    """Measure now and append one line to ``<store>/growth.jsonl``; returns the record."""
    host = host or Host()
    started = host.now()
    usage = host.disk_usage(data_volume())
    entry = {
        "at": started.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "disk": {"total_kib": usage.total // 1024, "free_kib": usage.free // 1024},
        "folders_kib": measure_folders(host),
        "docker": measure_docker(host),
    }
    entry["seconds"] = round((host.now() - started).total_seconds(), 1)
    store.mkdir(parents=True, exist_ok=True)
    with (store / RECORD_FILE).open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, sort_keys=True) + "\n")
    log("record", "ok", free_gb=f"{usage.free / 1024**3:.1f}", folders=len(entry["folders_kib"]), seconds=entry["seconds"])
    return entry


def load(store: Path, days: int, now: dt.datetime) -> list[dict]:
    path = store / RECORD_FILE
    if not path.is_file():
        return []
    since = now - dt.timedelta(days=days)
    rows: list[dict] = []
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        try:
            row = json.loads(line)
            at = dt.datetime.strptime(row["at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)
        except (json.JSONDecodeError, KeyError, ValueError, TypeError):
            log("report", "skipped_line", line=number)
            continue
        if at >= since:
            rows.append(row)
    return rows


def growth(first: dict, last: dict) -> list[tuple[int, str, Optional[int], Optional[int], str]]:
    """(change KiB, folder, before, after, kind), largest change first.

    kind is "new" or "gone" for a folder absent from one record (absent counts as 0 KiB: a new agent workspace is the
    main way the disk fills), "unknown" when either record could not measure it (never counted), else "".
    """
    before, after = first.get("folders_kib", {}), last.get("folders_kib", {})
    # A root that could not be listed is recorded as one unknown line instead of its children: its children are then
    # absent from that record, and absent must not read as "gone" (or "new"), so they are unknown too.
    unlisted = [name for name in set(before) | set(after) if (name in before and before[name] is None)
                or (name in after and after[name] is None)]
    changes = []
    for name in sorted(set(before) | set(after)):
        old_absent, new_absent = name not in before, name not in after
        old, new = before.get(name), after.get(name)
        under_unlisted = any(name.startswith(root + "/") for root in unlisted)
        if under_unlisted or (not old_absent and old is None) or (not new_absent and new is None):
            changes.append((0, name, old, new, "unknown"))
            continue
        kind = "new" if old_absent else "gone" if new_absent else ""
        changes.append(((new or 0) - (old or 0), name, old, new, kind))
    changes.sort(key=lambda item: (item[4] == "unknown", -abs(item[0]), item[1]))
    return changes


def report(store: Path, days: int = 7, top: int = 15, now: Optional[dt.datetime] = None) -> str:
    rows = load(store, days, now or dt.datetime.now(dt.timezone.utc))
    if len(rows) < 2:
        log("report", "too_few_records", records=len(rows))
        return f"Fewer than two records in the last {days} days; nothing to compare yet."
    first, last = rows[0], rows[-1]
    gib = 1024 ** 2

    def size(value: Optional[int]) -> str:
        return "?" if value is None else f"{value / gib:.2f} GB"

    lines = [f"From {first['at']} to {last['at']} ({len(rows)} records)",
             f"Free disk: {first['disk']['free_kib'] / gib:.1f} GB -> {last['disk']['free_kib'] / gib:.1f} GB",
             f"Largest changes (top {top}):"]
    for delta, name, old, new, kind in growth(first, last)[:top]:
        if kind == "unknown":
            lines.append(f"  unknown     {name}  (not measured in one of the records)")
            continue
        shown = {"new": f"new, {size(new)}", "gone": f"gone, was {size(old)}"}.get(kind, f"{size(old)} -> {size(new)}")
        lines.append(f"  {delta / gib:+7.2f} GB  {name}  ({shown})")
    log("report", "ok", records=len(rows))
    return "\n".join(lines)
