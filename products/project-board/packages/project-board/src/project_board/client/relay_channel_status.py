"""Each relay channel's last attendance poll and last success, for its readers (W456).

W456 criterion 6: "each channel's last attendance poll, last success and
backoff are visible on the board or in `pb worker inspect`". The backoff is the
pacing record (``relay_pacing``), kept only while a channel fails. This module
keeps the other two, per channel, in the relay's memory, and the relay writes a
snapshot to ``relay-channels.json`` beside the host config at most every
``WRITE_INTERVAL_SECONDS``, in a thread: no file I/O on the event loop for it
(criterion 4). The file holds times, outcomes and codes, never a secret.

W459 C4: the same snapshot carries one ``local_work_scanner`` block, the relay's
scanner counters (``LocalWorkScanner.stats``). Only the known numeric fields are
written, so nothing else the scanner might hold can reach the file.
"""

from __future__ import annotations

import calendar
import json
import os
import time
from pathlib import Path
from typing import Any, Callable, Mapping

CHANNEL_STATUS_FILENAME = "relay-channels.json"
CHANNEL_STATUS_SCHEMA = "problem-board.relay-channel-status.v1"
WRITE_INTERVAL_SECONDS = 15.0
# W1198: the projects each channel attends, as the relay last read them from the board, so `pb agents` can list
# this machine's agents per project with the board down. Written when the set changes, and its read time at most
# this often otherwise (never on every attendance poll: per-cycle work times ~20 channels was most of a core).
PROJECTS_READ_REFRESH_SECONDS = 300.0
SCANNER_FIELDS = (
    "scans_started", "scans_joined", "waits_cancelled", "scans_completed", "scans_failed",
    "scans_refused_closed", "in_flight", "scanner_threads_alive", "last_scan_ms", "max_scan_ms", "closed",
)


def _scanner_block(stats: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """The scanner's known numeric fields only; anything else is dropped."""

    if not isinstance(stats, Mapping):
        return None
    block: dict[str, Any] = {}
    for name in SCANNER_FIELDS:
        value = stats.get(name)
        if name == "closed":
            if type(value) is bool:
                block[name] = value
        elif type(value) in (int, float) and value >= 0:
            block[name] = value
    return block


def _iso(epoch: float | None) -> str:
    if not epoch:
        return ""
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(epoch))


def _epoch(text: str) -> float | None:
    """An ISO UTC time this module wrote (``_iso``) as seconds, else None."""

    try:
        return float(calendar.timegm(time.strptime(text, "%Y-%m-%dT%H:%M:%SZ")))
    except (ValueError, OverflowError):
        return None


class ChannelStatusBook:
    """The relay's in-memory record; every method is a dictionary update."""

    def __init__(self, *, clock: Callable[[], float] = time.time) -> None:
        self._clock = clock
        self._channels: dict[str, dict[str, Any]] = {}
        self._changed = False
        self._written_at = 0.0

    def seed_projects(self, config_path: str | Path) -> int:
        """W1198 (claude-test's review of #1297): each channel's projects as the relay last wrote them, kept until a read
        succeeds, so a relay restarted while the board is down doesn't write them away. A first successful read
        replaces them. Returns how many channels were seeded."""

        path = Path(config_path).expanduser().parent / CHANNEL_STATUS_FILENAME
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return 0
        channels = data.get("channels") if isinstance(data, Mapping) else None
        seeded = 0
        for name, record in (channels.items() if isinstance(channels, Mapping) else ()):
            if not isinstance(record, Mapping) or not isinstance(record.get("projects"), list):
                continue
            read_at = _epoch(str(record.get("projects_read_at") or ""))
            if read_at is None:
                continue   # never read: nothing known to keep
            target = self._channels.setdefault(str(name), {})
            target.setdefault("projects", sorted(str(ref) for ref in record["projects"] if str(ref or "")))
            target.setdefault("projects_read_at", read_at)
            seeded += 1
        return seeded

    def note_attendance_poll(self, name: str) -> None:
        self._channels.setdefault(name, {})["last_attendance_poll_at"] = self._clock()
        self._changed = True

    def note_turn(self, name: str, outcome: str, code: str = "") -> None:
        record = self._channels.setdefault(name, {})
        now = self._clock()
        record["last_turn_at"] = now
        record["last_outcome"] = str(outcome or "")
        record["last_code"] = str(code or "")
        if outcome == "succeeded":
            record["last_success_at"] = now
        self._changed = True

    def note_project_cards_unavailable(self, name: str, project_refs: list[str]) -> None:
        """W1116: the further projects whose own Card is not connected now (sorted refs; empty when all are)."""

        refs = sorted(str(ref) for ref in project_refs if str(ref or ""))
        record = self._channels.setdefault(name, {})
        if record.get("project_cards_unavailable", []) != refs:
            record["project_cards_unavailable"] = refs
            self._changed = True

    def note_projects_refused(self, name: str, project_refs: list[str]) -> None:
        """W1140: the projects whose calls the board refuses for this agent's Card now (sorted refs)."""

        refs = sorted(str(ref) for ref in project_refs if str(ref or ""))
        record = self._channels.setdefault(name, {})
        if record.get("projects_refused", []) != refs:
            record["projects_refused"] = refs
            self._changed = True

    def note_projects(self, name: str, project_refs: list[str]) -> None:
        """W1198: the projects this channel attends, from the relay's last successful attendance read (sorted refs)."""

        refs = sorted({str(ref) for ref in project_refs if str(ref or "")})
        record = self._channels.setdefault(name, {})
        now = self._clock()
        read_at = record.get("projects_read_at")
        if record.get("projects") != refs or not read_at or now - float(read_at) >= PROJECTS_READ_REFRESH_SECONDS:
            record["projects"] = refs
            record["projects_read_at"] = now
            self._changed = True

    def forget(self, name: str) -> None:
        if self._channels.pop(name, None) is not None:
            self._changed = True

    def due(self) -> bool:
        return self._changed and self._clock() - self._written_at >= WRITE_INTERVAL_SECONDS

    def take_snapshot(self, *, local_work_scanner: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """The record to write now; marks it written."""

        now = self._clock()
        self._changed = False
        self._written_at = now
        snapshot = {
            "schema": CHANNEL_STATUS_SCHEMA,
            "recorded_at": _iso(now),
            "channels": {
                name: {
                    "last_attendance_poll_at": _iso(record.get("last_attendance_poll_at")),
                    "last_success_at": _iso(record.get("last_success_at")),
                    "last_turn_at": _iso(record.get("last_turn_at")),
                    "last_outcome": str(record.get("last_outcome") or ""),
                    "last_code": str(record.get("last_code") or ""),
                    "project_cards_unavailable": list(record.get("project_cards_unavailable") or []),
                    "projects_refused": list(record.get("projects_refused") or []),
                    "projects": list(record.get("projects") or []),
                    "projects_read_at": _iso(record.get("projects_read_at")),
                }
                for name, record in sorted(self._channels.items())
            },
        }
        scanner = _scanner_block(local_work_scanner)
        if scanner is not None:
            snapshot["local_work_scanner"] = scanner
        return snapshot


def write_channel_status(config_path: str | Path, snapshot: Mapping[str, Any]) -> None:
    """Replace the file atomically; run it in a thread."""

    path = Path(config_path).expanduser().parent / CHANNEL_STATUS_FILENAME
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(snapshot, sort_keys=True), encoding="utf-8")
    os.replace(temporary, path)


def channel_status(config_path: str | Path, worker_name: str) -> dict[str, Any] | None:
    """One channel's recorded status, with when the relay wrote it; None when absent."""

    path = Path(config_path).expanduser().parent / CHANNEL_STATUS_FILENAME
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    channels = data.get("channels") if isinstance(data, Mapping) else None
    record = channels.get(worker_name) if isinstance(channels, Mapping) else None
    if not isinstance(record, Mapping):
        return None
    return {**dict(record), "recorded_at": str(data.get("recorded_at") or "")}


def local_work_scanner_status(config_path: str | Path) -> dict[str, Any] | None:
    """The relay's scanner counters as last written, with when; None when absent (W459 C4)."""

    path = Path(config_path).expanduser().parent / CHANNEL_STATUS_FILENAME
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    block = _scanner_block(data.get("local_work_scanner") if isinstance(data, Mapping) else None)
    if block is None:
        return None
    return {**block, "recorded_at": str(data.get("recorded_at") or "")}


__all__ = [
    "CHANNEL_STATUS_FILENAME",
    "ChannelStatusBook",
    "PROJECTS_READ_REFRESH_SECONDS",
    "SCANNER_FIELDS",
    "WRITE_INTERVAL_SECONDS",
    "channel_status",
    "local_work_scanner_status",
    "write_channel_status",
]
