"""console_counts: a person's typed console messages, counted from an agent's transcript, never anything injected."""

from __future__ import annotations

import datetime as dt
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from project_board.client import console_counts as cc

SECRET = "never-print-5e1d"
NOW = dt.datetime(2026, 12, 6, 14, 0, tzinfo=dt.timezone.utc)
# The last day's counts per UTC hour: typed at 12:10, typed at 13:20 and /login at 13:21 (W1175).
CLAUDE_HOURS = {"2026-12-06T12": 1, "2026-12-06T13": 2}


def claude_user(when, content, **extra):
    return {"type": "user", "sessionId": "s1", "timestamp": when, "message": {"role": "user", "content": content}, **extra}


CLAUDE = [
    claude_user("2026-12-05T10:00:00.000Z", f"old typed {SECRET}", origin={"kind": "human"}, promptSource="typed"),
    claude_user("2026-12-06T12:10:00.000Z", f"typed {SECRET}", origin={"kind": "human"}, promptSource="typed"),
    claude_user("2026-12-06T13:20:00.000Z", f"typed again {SECRET}", origin={"kind": "human"}, promptSource="typed"),
    claude_user("2026-12-06T13:21:00.000Z", "<command-name>/login</command-name>"),
    claude_user("2026-12-06T13:21:01.000Z", f"<local-command-stdout>{SECRET}</local-command-stdout>"),
    claude_user("2026-12-06T13:22:00.000Z", f"<task-notification>{SECRET}</task-notification>",
                origin={"kind": "task-notification"}, promptSource="system"),
    claude_user("2026-12-06T13:23:00.000Z", f"guard {SECRET}", isMeta=True, promptSource="system", scheduledTaskId="t1"),
    claude_user("2026-12-06T13:24:00.000Z", f"summary {SECRET}", isCompactSummary=True),
    claude_user("2026-12-06T13:25:00.000Z", "continue", isMeta=True, origin={"kind": "auto-continuation"}, promptSource="system"),
    claude_user("2026-12-06T13:26:00.000Z", [{"type": "text", "text": "[Request interrupted by user]"}]),
    claude_user("2026-12-06T13:27:00.000Z", [{"type": "tool_result", "tool_use_id": "x", "content": SECRET}]),
    claude_user("2026-12-06T13:28:00.000Z", f"<system-reminder>{SECRET}</system-reminder>", isMeta=True),
    claude_user("2026-12-06T13:29:00.000Z", f"sidechain {SECRET}", isSidechain=True, origin={"kind": "human"}),
    {"type": "assistant", "sessionId": "s1", "timestamp": "2026-12-06T13:30:00.000Z", "message": {"content": SECRET}},
]

CODEX = [
    {"timestamp": "2026-12-06T12:00:00.000Z", "type": "session_meta", "payload": {"id": "c1"}},
    {"timestamp": "2026-12-06T12:05:00.000Z", "type": "response_item",
     "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": f"<user_instructions>{SECRET}"}]}},
    {"timestamp": "2026-12-06T12:30:00.000Z", "type": "event_msg", "payload": {"type": "user_message", "message": f"typed {SECRET}"}},
    {"timestamp": "2026-12-06T13:30:00.000Z", "type": "event_msg", "payload": {"type": "user_message", "message": "/status"}},
    {"timestamp": "2026-12-06T13:31:00.000Z", "type": "event_msg",
     "payload": {"type": "user_message", "message": "Run pb worker receive --wake-id wake_abc123 in this session."}},
    {"timestamp": "2026-12-06T13:32:00.000Z", "type": "event_msg",
     "payload": {"type": "user_message", "message": f"<environment_context>{SECRET}</environment_context>"}},
]


class ConsoleCountsTest(unittest.TestCase):
    def write(self, name, records, junk=True):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / name
        path.write_text("\n".join(json.dumps(r) for r in records) + ("\nnot json\n" if junk else "\n"), encoding="utf-8")
        return path

    def test_claude_code_counts_only_what_a_person_typed(self):
        row = cc.as_row(cc.read([self.write("s1.jsonl", CLAUDE)])[0])
        self.assertEqual((row["runtime"], row["typed"], row["commands"], row["unmarked"]), ("claude-code", 3, 1, 0))
        self.assertEqual(row["excluded"], {
            "auto-continuation": 1, "command-output": 1, "compaction-summary": 1, "injected": 1,
            "interrupted-marker": 1, "scheduled-prompt": 1, "task-notification": 1, "tool-result": 1})
        self.assertEqual(row["by_hour"]["2026-12-06T13:00Z"], {"commands": 1, "typed": 1})

    def test_a_typed_prompt_that_starts_with_a_tag_is_still_typed(self):
        rows = cc.read([self.write("s1.jsonl", [
            claude_user("2026-12-06T13:00:00Z", f"<div>{SECRET}</div> please fix", origin={"kind": "human"}, promptSource="typed"),
            claude_user("2026-12-06T13:01:00Z", f"<div>{SECRET}</div>"),
        ])])
        self.assertEqual((rows[0].counted["typed"], rows[0].excluded["injected"]), (1, 1))

    def test_a_plain_prompt_without_the_typed_marker_is_reported_apart(self):
        rows = cc.read([self.write("s1.jsonl", [claude_user("2026-10-05T11:00:00Z", "hello")])])
        self.assertEqual((rows[0].counted["typed"], rows[0].counted["unmarked"]), (0, 1))

    def test_codex_counts_user_messages_but_not_the_relay_wake_or_injected_text(self):
        row = cc.as_row(cc.read([self.write("rollout-2026-12-06-c1.jsonl", CODEX)])[0])
        self.assertEqual((row["session"], row["runtime"], row["typed"], row["commands"]), ("c1", "codex", 1, 1))
        self.assertEqual(row["excluded"], {"injected": 1, "relay-wake": 1})

    def test_the_relay_call_counts_the_last_hour_and_day(self):
        path = self.write("s1.jsonl", CLAUDE)
        self.assertEqual(cc.count_person_messages("claude-code", "s1", now=NOW, transcript=path),
                         {"last_hour": 2, "last_day": 3, "hours": CLAUDE_HOURS})
        codex = self.write("rollout-c1.jsonl", CODEX)
        self.assertEqual(cc.count_person_messages("codex", "c1", now=NOW, transcript=codex), {"last_hour": 1, "last_day": 2,
                                                                                          "hours": {"2026-12-06T12": 1, "2026-12-06T13": 1}})

    def test_a_record_without_a_usable_timestamp_counts_in_the_day_but_in_no_hour(self):
        records = [claude_user("2026-12-06T13:40:00.000Z", "typed", origin={"kind": "human"}, promptSource="typed"),
                   claude_user("2026-12-06 13:41", "typed", origin={"kind": "human"}, promptSource="typed")]
        path = self.write("s1.jsonl", records)
        counts = cc.count_person_messages("claude-code", "s1", now=NOW, transcript=path)
        self.assertEqual(counts["hours"], {"2026-12-06T13": 1})

    def test_the_relay_call_reads_only_the_tail_in_chunks(self):
        old = [claude_user(f"2026-11-{day:02d}T10:00:00Z", "x" * 500, origin={"kind": "human"}, promptSource="typed")
               for day in range(1, 29)]
        path = self.write("s1.jsonl", old + CLAUDE, junk=False)
        saved = cc.TAIL_CHUNK
        cc.TAIL_CHUNK = 97  # lines span chunk borders
        try:
            self.assertEqual(cc.count_person_messages("claude-code", "s1", now=NOW, transcript=path),
                             {"last_hour": 2, "last_day": 3, "hours": CLAUDE_HOURS})
        finally:
            cc.TAIL_CHUNK = saved

    def test_the_relay_call_finds_a_session_by_id_or_returns_none(self):
        with tempfile.TemporaryDirectory() as home:
            folder = Path(home) / ".claude" / "projects" / "-w"
            folder.mkdir(parents=True)
            (folder / "s1.jsonl").write_text("\n".join(json.dumps(r) for r in CLAUDE) + "\n", encoding="utf-8")
            self.assertEqual(cc.count_person_messages("claude-code", "s1", now=NOW, home=home), {"last_hour": 2, "last_day": 3, "hours": CLAUDE_HOURS})
            self.assertIsNone(cc.count_person_messages("claude-code", "nobody", now=NOW, home=home))
            self.assertIsNone(cc.count_person_messages("claude-code", "../s1", now=NOW, home=home))
            self.assertIsNone(cc.count_person_messages("codex", "s1", now=NOW, home=home))

    def test_the_report_never_prints_a_message(self):
        paths = [self.write("s1.jsonl", CLAUDE), self.write("rollout-c1.jsonl", CODEX)]
        for extra in ([], ["--json"]):
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(cc.main([*map(str, paths), *extra]), 0)
            self.assertNotIn(SECRET, out.getvalue())
            self.assertNotIn("wake_abc123", out.getvalue())


if __name__ == "__main__":
    unittest.main()
