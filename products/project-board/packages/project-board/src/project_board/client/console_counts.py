"""How many messages a person typed into an agent's console, from the agent's own local transcript.

The operator, 6 Dec 2026 (W1173), on the Performance numbers: "right but this never included how many messages i wrote
to the agents in consoles and i write to them in consoles. others may do other way around." The board sees a person's
mail and actions; this counts what they typed into the agent's own console, which the board never sees.

Two uses, one rule:
  - the relay calls ``count_person_messages(runtime_kind, session_id, now=...)`` for a session's heartbeat (W1175) and
    gets ``{"last_hour": n, "last_day": n, "hours": {"2026-12-06T14": n, ...}}`` (the last day's counts per UTC hour,
    which the board sums exactly into days and weeks), or None when the transcript cannot be found or read (never 0 for
    that);
  - ``python -m project_board.client.console_counts <transcripts or folders> [--since ISO] [--json]`` reports per
    session and per hour.

Counted:
  - typed: a prompt the person typed (Claude Code marks it origin "human" / promptSource "typed"; Codex records it as a
    user_message event);
  - commands: a slash command the person ran in the console (/login, /compact ...);
  - unmarked (report only): a plain prompt in a Claude Code transcript too old to carry the typed marker; shown apart and
    never added to typed or to the relay's counts.
Never counted, reported by reason: tool results, task and monitor notifications, system reminders and other injected
text, scheduled and cron prompts (the watch guard), compaction summaries, automatic continuations, interrupted-request
markers, a command's own output, and the relay's Codex wake prompt ("pb worker receive --wake-id ...").

It reads transcripts and never writes them, and it returns counts and times only, never a message's text.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path

# A UTC hour as transcripts write it: the first 13 characters of an ISO timestamp.
HOUR_KEY = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}$")

TAG = re.compile(r"^\s*<([a-z][a-z0-9_-]*)>")
NOTIFICATION = re.compile(r"^\s*\[SYSTEM NOTIFICATION")
INTERRUPTED = re.compile(r"^\s*\[Request interrupted")
CODEX_WAKE = re.compile(r"\bpb worker receive --wake-id [A-Za-z0-9_-]+\b")
COMMAND_TAGS = {"command-name", "command-message", "command-args"}


@dataclass
class Session:
    session_id: str
    runtime: str
    counted: Counter = field(default_factory=Counter)  # typed, commands, unmarked
    excluded: Counter = field(default_factory=Counter)  # reason -> count
    by_hour: dict[str, Counter] = field(default_factory=lambda: defaultdict(Counter))
    first: str = ""
    last: str = ""

    def count(self, kind: str, when: str) -> None:
        self.counted[kind] += 1
        if when:
            self.by_hour[when[:13] + ":00Z"][kind] += 1
            self.first = min(self.first or when, when)
            self.last = max(self.last, when)


def text_of(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(p.get("text", "") for p in content if isinstance(p, dict) and isinstance(p.get("text"), str))
    return ""


def claude_kind(record: dict) -> str:
    """What one Claude Code user record is: typed, commands, unmarked, or excluded:<reason>."""

    message = record.get("message") if isinstance(record.get("message"), dict) else {}
    content = message.get("content")
    if isinstance(content, list) and content and all(isinstance(p, dict) and p.get("type") == "tool_result" for p in content):
        return "excluded:tool-result"
    if record.get("isCompactSummary"):
        return "excluded:compaction-summary"
    if record.get("scheduledTaskId") or record.get("scheduledFireId"):
        return "excluded:scheduled-prompt"
    origin = (record.get("origin") or {}).get("kind") if isinstance(record.get("origin"), dict) else None
    source = record.get("promptSource")
    text = text_of(content)
    tag = TAG.match(text)
    if origin == "task-notification" or (tag and tag.group(1) == "task-notification"):
        return "excluded:task-notification"
    if origin == "auto-continuation":
        return "excluded:auto-continuation"
    if INTERRUPTED.match(text):
        return "excluded:interrupted-marker"
    if tag and tag.group(1) in COMMAND_TAGS:
        return "commands"
    if tag and tag.group(1).startswith("local-command"):
        return "excluded:command-output"
    # The person marker decides before the heuristics below: a typed prompt may itself start with a tag (pasted HTML).
    if origin == "human" or source == "typed":
        return "typed"
    if record.get("isMeta"):
        return "excluded:injected"
    if NOTIFICATION.match(text) or tag:
        return "excluded:injected"
    if origin is None and source is None and text.strip():
        return "unmarked"
    return "excluded:other"


def codex_kind(record: dict) -> str | None:
    """What one Codex record is, or None for records that are not a user's turn at all."""

    payload = record.get("payload") if isinstance(record.get("payload"), dict) else {}
    if record.get("type") != "event_msg" or payload.get("type") != "user_message":
        return None
    text = str(payload.get("message") or "")
    if CODEX_WAKE.search(text):
        return "excluded:relay-wake"
    if INTERRUPTED.match(text) or NOTIFICATION.match(text):
        return "excluded:injected"
    if TAG.match(text):
        return "excluded:injected"
    if text.lstrip().startswith("/"):
        return "commands"
    return "typed" if text.strip() else "excluded:other"


def runtime_of(first_records: list[dict]) -> str:
    for record in first_records:
        if record.get("type") in ("session_meta", "response_item", "event_msg", "turn_context"):
            return "codex"
        if record.get("type") in ("user", "assistant", "system"):
            return "claude-code"
    return "unknown"


def read(paths: list[Path], since: str = "") -> list[Session]:
    sessions: dict[str, Session] = {}
    for path in paths:
        records = []
        with path.open(encoding="utf-8", errors="replace") as handle:
            for line in handle:
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                if isinstance(record, dict):
                    records.append(record)
        runtime = runtime_of(records[:20])
        default_id = path.stem
        if runtime == "codex":
            meta = next((r.get("payload") or {} for r in records if r.get("type") == "session_meta"), {})
            default_id = str(meta.get("id") or default_id)
        for record in records:
            when = str(record.get("timestamp") or "")
            if since and when and when < since:
                continue
            if runtime == "claude-code":
                if record.get("type") != "user" or record.get("isSidechain"):
                    continue
                kind = claude_kind(record)
                sid = str(record.get("sessionId") or default_id)
            elif runtime == "codex":
                kind = codex_kind(record)
                if kind is None:
                    continue
                sid = default_id
            else:
                continue
            session = sessions.setdefault(sid, Session(sid, runtime))
            if kind.startswith("excluded:"):
                session.excluded[kind.split(":", 1)[1]] += 1
            else:
                session.count(kind, when)
    return sorted(sessions.values(), key=lambda s: s.first or "~")


# ---- the relay's call ----

TAIL_CHUNK = 1 << 20


def _candidate_transcripts(runtime_kind: str, session_id: str, home: Path) -> list[Path]:
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", session_id or ""):
        return []
    if runtime_kind == "codex":
        root = home / ".codex" / "sessions"
        return sorted(root.rglob(f"rollout-*{session_id}*.jsonl")) if root.is_dir() else []
    folders: list[Path] = []
    if os.environ.get("CLAUDE_CONFIG_DIR"):
        folders.append(Path(os.environ["CLAUDE_CONFIG_DIR"]).expanduser())
    folders.append(home / ".claude")
    try:
        from .claude_profile import read_registry

        folders += [Path(row["config_dir"]).expanduser() for row in read_registry(home).values() if row.get("config_dir")]
    except Exception:  # an unreadable registry only narrows the search
        pass
    found: list[Path] = []
    for folder in folders:
        projects = folder / "projects"
        if projects.is_dir():
            found += sorted(projects.glob(f"*/{session_id}.jsonl"))
    return found


def transcripts_of(runtime_kind: str, session_id: str, home: str | Path | None = None) -> list[Path]:
    """This session's own transcript files on this machine (W1226: the work measures read the same ones)."""

    return _candidate_transcripts(runtime_kind, session_id, Path(home).expanduser() if home else Path.home())


def _tail_records(path: Path, since: str) -> list[dict]:
    """The records at or after ``since``, read backwards from the end in chunks, so a long transcript costs only its
    last day."""

    records: list[dict] = []
    with path.open("rb") as handle:
        handle.seek(0, os.SEEK_END)
        position, remainder, done = handle.tell(), b"", False
        while position > 0 and not done:
            step = min(TAIL_CHUNK, position)
            position -= step
            handle.seek(position)
            data = handle.read(step) + remainder
            lines = data.split(b"\n")
            remainder = lines.pop(0) if position > 0 else b""
            for line in reversed(lines):
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(record, dict):
                    continue
                when = str(record.get("timestamp") or "")
                if when and when < since:
                    done = True
                    break
                records.append(record)
    records.reverse()
    return records


def count_person_messages(runtime_kind: str, session_id: str, *, now: dt.datetime,
                          transcript: str | Path | None = None, home: str | Path | None = None) -> dict | None:
    """{"last_hour": n, "last_day": n, "hours": {"YYYY-MM-DDTHH": n}}: typed prompts and console commands in this session's
    own transcript, the hours keyed by UTC hour over the last day (an hour with none is absent); None when the
    transcript is not found or cannot be read."""

    paths = [Path(transcript)] if transcript else _candidate_transcripts(
        runtime_kind, session_id, Path(home).expanduser() if home else Path.home())
    paths = [p for p in paths if p.is_file()]
    if not paths:
        return None
    day_ago = (now - dt.timedelta(days=1)).astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    hour_ago = (now - dt.timedelta(hours=1)).astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    counts: dict = {"last_hour": 0, "last_day": 0}
    hours: dict[str, int] = {}
    try:
        for path in paths:
            records = _tail_records(path, day_ago)
            runtime = runtime_of(records[:20]) if records else ("codex" if runtime_kind == "codex" else "claude-code")
            for record in records:
                kind = _kind(runtime, record, session_id)
                if kind in ("typed", "commands"):
                    when = str(record.get("timestamp") or "")
                    counts["last_day"] += 1
                    if when >= hour_ago:
                        counts["last_hour"] += 1
                    if HOUR_KEY.match(when[:13]):
                        hours[when[:13]] = hours.get(when[:13], 0) + 1
    except OSError:
        return None
    counts["hours"] = dict(sorted(hours.items()))
    return counts


def _kind(runtime: str, record: dict, session_id: str = "") -> str | None:
    if runtime == "claude-code":
        if record.get("type") != "user" or record.get("isSidechain"):
            return None
        if session_id and record.get("sessionId") and record.get("sessionId") != session_id:
            return None
        return claude_kind(record)
    if runtime == "codex":
        return codex_kind(record)
    return None


def as_row(s: Session) -> dict:
    return {
        "session": s.session_id,
        "runtime": s.runtime,
        "first": s.first or None,
        "last": s.last or None,
        "typed": s.counted["typed"],
        "commands": s.counted["commands"],
        "unmarked": s.counted["unmarked"],
        "excluded": dict(sorted(s.excluded.items())),
        "by_hour": {hour: dict(counts) for hour, counts in sorted(s.by_hour.items())},
    }


def render(rows: list[dict]) -> str:
    out = []
    for r in rows:
        out.append(f"session {r['session']} ({r['runtime']})  {r['first'] or '-'} .. {r['last'] or '-'}")
        out.append(f"  typed by a person {r['typed']:>6}")
        out.append(f"  console commands  {r['commands']:>6}")
        if r["unmarked"]:
            out.append(f"  unmarked prompts  {r['unmarked']:>6}  (too old to carry the typed marker; not added to typed)")
        out.append("  not counted       " + (", ".join(f"{k} {v:,}" for k, v in r["excluded"].items()) or "-"))
        if r["by_hour"]:
            out.append("  per hour (UTC)")
            for hour, counts in r["by_hour"].items():
                out.append(f"    {hour}  " + ", ".join(f"{k} {v}" for k, v in sorted(counts.items())))
        out.append("")
    return "\n".join(out)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m project_board.client.console_counts", description=__doc__.splitlines()[0])
    parser.add_argument("paths", nargs="+", type=Path, help="transcript .jsonl files, or folders of them (searched recursively)")
    parser.add_argument("--since", default="", help="count only records at or after this ISO time (UTC)")
    parser.add_argument("--json", action="store_true", help="print JSON instead of text")
    args = parser.parse_args(argv)
    files: list[Path] = []
    for path in args.paths:
        files.extend(sorted(path.rglob("*.jsonl")) if path.is_dir() else [path])
    if not files or any(not p.is_file() for p in files):
        print("console_counts: no transcript found", file=sys.stderr)
        return 2
    rows = [as_row(s) for s in read(files, args.since)]
    print(json.dumps(rows, indent=2) if args.json else render(rows))
    return 0


if __name__ == "__main__":
    sys.exit(main())
