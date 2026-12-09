"""A project's files live in its repositories; the card lists where (W370).

Operator ruling, 2026-09-27: project files (instructions, facts, environment,
and any others the person lists) live in the project's repositories, never in
the board's database. The card lists each as a repository alias and a path,
three with a purpose. The board sends ``files`` and ``files_revision`` in the
project record and ``files_edit_allowed`` (this worker's Card check of
``project.files.edit``) on the heartbeat. ``pb worker context`` turns the list
into this agent's local paths with a state; the purpose files decide the
instructions, facts and environment refs; connect-project names what is
missing; the relay serves the card's view of a listed file from its own
per-project copy at the default branch's newest commit (W794).
"""

from __future__ import annotations

import json

import asyncio
import dataclasses
import hashlib
import os
from pathlib import Path
from typing import Any

import pytest

from project_board.client import relay
from project_board.client.io import content_hash
from project_board.client.store import SharedFieldStore
from project_board.contract.errors import DomainError
from test_commit_identity import IdentityBoard, _host
from test_workspace_report import _cli, _git, _remote
from procedure_reference import reference_text

PROJECT_ID = "demo-project-0a1b2c3d"
PROJECT_REF = "work:project:" + PROJECT_ID
FILES = [
    {"purpose": "instructions", "alias": "applications", "path": "docs/project-instructions.md", "description": "How we work"},
    {"purpose": "facts", "alias": "applications", "path": "docs/project-facts.md", "description": ""},
    {"purpose": "environment", "alias": "kdcube", "path": "docs/environment.md", "description": ""},
    {"purpose": "", "alias": "applications", "path": "docs/release-notes.md", "description": "What shipped"},
    {"purpose": "", "alias": "applications", "path": "docs/not-here.md", "description": ""},
]


class FilesBoard(IdentityBoard):
    """A W370 board: the files list in the project record, the edit permission on the heartbeat."""

    def __init__(self, recipient, remote, *, files=None, revision=2, edit_allowed=True, facts=False) -> None:
        super().__init__(recipient, remote)
        self.files = files
        self.files_revision = revision
        self.edit_allowed = edit_allowed
        self.facts = facts

    async def action(self, *, object_ref: str, action: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        answer = await super().action(object_ref=object_ref, action=action, payload=payload)
        if action == "worker.heartbeat" and (payload or {}).get("project_ref"):
            project = answer["object"]["assignment_project"]
            if self.facts:
                # Released 2247 facts, still sent read-only for one release.
                project.update({"facts": [{"label": "Old", "value": "pair"}], "facts_revision": 1})
            if self.files is not None:
                project.update({"files": self.files, "files_revision": self.files_revision})
                answer["object"]["files_edit_allowed"] = self.edit_allowed
        return answer


def _seeded_remote(root: Path, name: str, files: dict[str, str]) -> Path:
    remote = _remote(root, name)
    seed = root / f"{name}-seed"
    for relative, text in files.items():
        target = seed / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        _git("add", relative, cwd=seed)
    _git("-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", "files", cwd=seed)
    _git("push", "-q", str(remote), "main", cwd=seed)
    return remote


def _setup(tmp_path, monkeypatch, **board: Any):
    identity, field, config, workspace = _host(tmp_path, monkeypatch)
    remote = _seeded_remote(
        tmp_path / "remotes",
        "applications",
        {
            "docs/project-instructions.md": "# Instructions\n",
            "docs/project-facts.md": "# Facts\n",
            "docs/release-notes.md": "# Notes\n",
        },
    )
    files_board = FilesBoard(identity.worker_name, remote, **board)
    adapter = relay.ProblemBoardHostRelayAdapter(config=config, field=field, client=files_board)
    asyncio.run(adapter.poll_attendances_once())
    asyncio.run(adapter.poll_attendances_once())
    _git("clone", "-q", str(remote), str(workspace / "applications"), cwd=tmp_path)
    return identity, field, config, workspace, adapter, files_board


def test_context_lists_each_file_in_this_agents_clone_and_the_purposes_decide_the_refs(tmp_path, monkeypatch):
    identity, field, config, workspace, adapter, board = _setup(tmp_path, monkeypatch, files=FILES, facts=True)
    context = _cli(identity, "context", "--project-ref", PROJECT_REF)

    assert context["project_instructions_ref"] == "repo:applications/docs/project-instructions.md"
    assert context["local_project_instructions"] == str(workspace / "applications" / "docs/project-instructions.md")
    assert context["project_instructions_state"] == "present"
    assert context["project_facts_ref"] == "repo:applications/docs/project-facts.md"
    assert context["project_facts_state"] == "present"
    # kdcube is not cloned here.
    assert context["project_environment_ref"] == "repo:kdcube/docs/environment.md"
    assert context["project_environment_state"] == "not_cloned"

    further = {row["path"]: row for row in context["project_files"]}
    assert set(further) == {"docs/release-notes.md", "docs/not-here.md"}
    assert further["docs/release-notes.md"]["state"] == "present"
    assert further["docs/release-notes.md"]["description"] == "What shipped"
    assert further["docs/not-here.md"]["state"] == "missing"
    assert context["project_files_revision"] == 2
    assert context["project_files_editable"] is True
    # The label/value facts retire once the list is known.
    assert context["project_card"] == "known" and "project_facts" not in context
    assert context["project_goal"] == "Onboard agents."


def test_the_direction_purpose_has_its_own_refs_and_an_unknown_purpose_stays_a_further_file(tmp_path):
    from project_board.client.project_files import files_context

    workspace = tmp_path / "ws"
    (workspace / "notes" / ".git").mkdir(parents=True)
    (workspace / "notes" / "direction.md").write_text("# Direction\n", encoding="utf-8")
    record = {"files_revision": 4, "edit_allowed": False, "files": [
        {"purpose": "direction", "alias": "notes", "path": "direction.md", "description": ""},
        {"purpose": "roadmap", "alias": "notes", "path": "roadmap.md", "description": "Later plans"},
    ]}
    fields = files_context(str(workspace), record)
    assert fields["project_direction_ref"] == "repo:notes/direction.md"
    assert fields["local_project_direction"] == str(workspace / "notes" / "direction.md")
    assert fields["project_direction_state"] == "present"
    assert [row["path"] for row in fields["project_files"]] == ["roadmap.md"]
    assert fields["project_files"][0]["state"] == "missing"


def test_an_empty_slot_is_empty_and_never_falls_back_to_the_journal(tmp_path, monkeypatch):
    only_further = [{"purpose": "", "alias": "applications", "path": "docs/release-notes.md", "description": ""}]
    identity, *_ = _setup(tmp_path, monkeypatch, files=only_further, edit_allowed=False)
    context = _cli(identity, "context", "--project-ref", PROJECT_REF)
    for key in ("project_direction_ref", "project_instructions_ref", "project_facts_ref", "project_environment_ref",
                "project_architecture_ref"):
        assert context[key] == ""
    assert context["project_files_editable"] is False


def test_a_board_that_predates_the_list_keeps_todays_behaviour(tmp_path, monkeypatch):
    # A 2247 board: facts sent, no files list.
    identity, *_ = _setup(tmp_path, monkeypatch, files=None, facts=True)
    context = _cli(identity, "context", "--project-ref", PROJECT_REF)
    assert "project_files" not in context and "project_files_editable" not in context
    assert context["project_facts"] == [{"label": "Old", "value": "pair"}]


def test_the_list_is_kept_by_revision_and_the_permission_follows_every_answer(tmp_path):
    field = SharedFieldStore(tmp_path / "field")
    field.create_project(project_id=PROJECT_ID, title="Demo", goal="Demo", owner="control-plane")
    assert field.sync_project_files(PROJECT_ID, files=FILES, revision=2, edit_allowed=False, worker_name="codex-a") is True
    # An older list never replaces a newer one; the permission changes at any revision.
    assert field.sync_project_files(PROJECT_ID, files=[], revision=1, edit_allowed=False, worker_name="codex-a") is False
    assert len(field.read_project_files(PROJECT_ID)["files"]) == 5
    assert field.sync_project_files(PROJECT_ID, files=FILES, revision=2, edit_allowed=True, worker_name="codex-a") is True
    assert field.read_project_files(PROJECT_ID, worker_name="codex-a")["edit_allowed"] is True
    # A path leaving its repository is dropped; a second use of a purpose loses the purpose.
    risky = [
        {"purpose": "facts", "alias": "applications", "path": "../outside.md"},
        {"purpose": "facts", "alias": "applications", "path": "/etc/passwd"},
        {"purpose": "facts", "alias": "applications", "path": "./docs/a.md"},
        {"purpose": "facts", "alias": "applications", "path": "docs/b.md"},
    ]
    assert field.sync_project_files(PROJECT_ID, files=risky, revision=3) is True
    kept = field.read_project_files(PROJECT_ID)["files"]
    assert [(row["purpose"], row["path"]) for row in kept] == [("facts", "docs/a.md"), ("", "docs/b.md")]


def test_the_store_keeps_every_purpose_the_board_lists_and_context_imports_the_direction(tmp_path, monkeypatch):
    """The direction purpose was set on the board and came back with none: the local store kept only the three
    purposes it knew. It keeps any well-formed purpose the board lists now, once each, and context reads it."""

    field = SharedFieldStore(tmp_path / "field")
    field.create_project(project_id=PROJECT_ID, title="Demo", goal="Demo", owner="control-plane")
    listed = [
        {"purpose": "direction", "alias": "applications", "path": "docs/direction.md"},
        {"purpose": "instructions", "alias": "applications", "path": "docs/instructions.md"},
        {"purpose": "later-purpose", "alias": "applications", "path": "docs/later.md"},
        {"purpose": "direction", "alias": "applications", "path": "docs/second-direction.md"},
        {"purpose": "Not A Purpose!", "alias": "applications", "path": "docs/odd.md"},
    ]
    assert field.sync_project_files(PROJECT_ID, files=listed, revision=2) is True
    kept = [(row["purpose"], row["path"]) for row in field.read_project_files(PROJECT_ID)["files"]]
    assert kept == [
        ("direction", "docs/direction.md"),
        ("instructions", "docs/instructions.md"),
        ("later-purpose", "docs/later.md"),
        ("", "docs/second-direction.md"),
        ("", "docs/odd.md"),
    ]

    files = [{"purpose": "direction", "alias": "applications", "path": "docs/roadmap.md", "description": ""}]
    identity, *_ = _setup(tmp_path / "ctx", monkeypatch, files=files, edit_allowed=False)
    context = _cli(identity, "context", "--project-ref", PROJECT_REF)
    assert context["project_direction_ref"].endswith("docs/roadmap.md")


def test_a_list_kept_lossily_at_the_same_revision_is_repaired_and_an_older_one_still_never_wins(tmp_path):
    """A host that stored revision 6 with an older client (the direction purpose dropped) repairs its copy from the
    board's next answer at the same revision; an unchanged answer writes nothing; an older revision never wins."""

    field = SharedFieldStore(tmp_path / "field")
    field.create_project(project_id=PROJECT_ID, title="Demo", goal="Demo", owner="control-plane")
    listed = [{"purpose": "direction", "alias": "applications", "path": "docs/direction.md"},
              {"purpose": "instructions", "alias": "applications", "path": "docs/instructions.md"}]
    path = field._project_dir(PROJECT_ID) / "files.json"  # noqa: SLF001
    lossy = [{"purpose": "", "alias": "applications", "path": "docs/direction.md", "description": ""},
             {"purpose": "instructions", "alias": "applications", "path": "docs/instructions.md", "description": ""}]
    path.write_text(json.dumps({"files": lossy, "files_revision": 6, "goal": ""}), encoding="utf-8")

    assert field.sync_project_files(PROJECT_ID, files=listed, revision=6) is True
    assert [row["purpose"] for row in field.read_project_files(PROJECT_ID)["files"]] == ["direction", "instructions"]
    assert field.sync_project_files(PROJECT_ID, files=listed, revision=6) is False, "nothing changed, nothing written"
    assert field.sync_project_files(PROJECT_ID, files=listed[:1], revision=5) is False
    assert len(field.read_project_files(PROJECT_ID)["files"]) == 2


def test_connect_project_names_every_listed_file_it_does_not_find(tmp_path, monkeypatch):
    identity, field, config, workspace, adapter, board = _setup(tmp_path, monkeypatch, files=FILES)
    result = _cli(identity, "connect-project", "--ssh-dir", str(tmp_path / "ssh"))
    missing = {(row["alias"], row["path"], row["state"]) for row in result["project_files_missing"]}
    assert ("applications", "docs/not-here.md", "missing") in missing
    assert ("kdcube", "docs/environment.md", "not_cloned") in missing
    assert "applications:docs/not-here.md (missing)" in result["next"]


class ViewClient:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def action(self, *, object_ref: str, action: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        self.calls.append({"object_ref": object_ref, "action": action, "payload": dict(payload or {})})
        return {"ok": True, "object": {}}


def test_the_coordinator_relay_no_longer_shows_or_edits_project_files():
    """The project's files are viewed and edited through the serving machine (test_resident_project_files): the
    coordinator relay has no file view or edit of its own any more, and none is a default control kind."""

    assert "project.file.read" not in relay.DEFAULT_CONTROL_KINDS
    assert "project.file.edit" not in relay.DEFAULT_CONTROL_KINDS
    assert not hasattr(relay.ProblemBoardHostRelayAdapter, "_serve_file_view")
    assert not hasattr(relay.ProblemBoardHostRelayAdapter, "_serve_file_edit")
    # A PM Center console read is still allowed by default (test_relay_core_view).
    assert "core.view" in relay.DEFAULT_CONTROL_KINDS


def _files_signal(identity) -> dict[str, Any] | None:
    received = _cli(identity, "receive")
    return next((s for s in received.get("signals") or [] if s.get("kind") == "project.files.changed"), None)


def test_receive_names_the_files_that_changed_until_the_agent_reads_them_again(tmp_path, monkeypatch):
    """Operator, 2026-09-27: when a file changes or joins the list, agents are told on their next check."""

    identity, field, config, workspace, adapter, board = _setup(tmp_path, monkeypatch, files=FILES)
    # Never read yet: every listed file is new to this agent.
    first = _files_signal(identity)
    assert first and {c["change"] for c in first["changes"]} == {"added"}
    assert "reread the files named here" in first["next"]

    _cli(identity, "context", "--project-ref", PROJECT_REF)
    assert _files_signal(identity) is None

    # A content change that reached this agent's clone is named, and repeats until context is read.
    facts = workspace / "applications" / "docs" / "project-facts.md"
    facts.write_text("# Facts\n\nA new ruling.\n", encoding="utf-8")
    changed = _files_signal(identity)
    assert changed["changes"] == [{"ref": "repo:applications/docs/project-facts.md", "change": "changed"}]
    assert _files_signal(identity) is not None
    _cli(identity, "context", "--project-ref", PROJECT_REF)
    assert _files_signal(identity) is None

    # A file added to the list is named too.
    SharedFieldStore(config.field_root).sync_project_files(
        PROJECT_ID,
        files=[*FILES, {"purpose": "", "alias": "applications", "path": "docs/monthly-routine.md", "description": "One monthly pass"}],
        revision=3,
    )
    added = _files_signal(identity)
    assert {"ref": "repo:applications/docs/monthly-routine.md", "change": "added"} in added["changes"]


def test_the_procedures_explain_project_files_in_the_operators_words():
    """W370 acceptance (operator, 2026-09-27): not done until the procedures say it as plainly as this."""

    from project_board.client.procedures import source_package_path

    root = source_package_path()

    def text(relative: str) -> str:
        return " ".join(reference_text(root / relative).split())

    skill = text("SKILL.md")
    workspace = text("references/project-workspace.md")
    coordinator = text("references/coordinator.md")
    create = " ".join((root.parent / "create-a-project.md").read_text(encoding="utf-8").split())
    shared = "Project files are the project's shared, current knowledge."
    for piece in (
        shared,
        "Every agent of the project is told where they are, reads them in its own clone, and follows them",
        "**Read them first, before any work.**",
        "The descriptions are a table of contents, not a reading list.",
        "when a file changes, or one is added to the list, agents are told on their next check and reread it.",
        "One edit changes what every agent on every machine does.",
        "rulings live in project files, not in any agent's private memory",
        "project files are the current truth (what applies now), and every project has them. A journal is history (what happened and why), and it stays optional.",
        "what the project is, its rules and conventions, how work is done there",
        "the decisions and rulings in force now",
        "machines, runtimes, how to test and deploy",
        "propose the change to the coordinator",
    ):
        assert piece in workspace, piece
    assert "project files are the project's shared, current knowledge" in skill
    assert "read a further file when its description fits the task at hand" in skill
    assert "`project.files.changed`" in skill
    assert "writes it into Facts" in coordinator and "rulings live in project files" in coordinator
    for piece in ("`instructions.md`", "`facts.md`", "`environment.md`", "A journal is optional.", "**Project files**"):
        assert piece in create, piece


class HookedClient(ViewClient):
    """A Data Bus client that keeps the relay's keyed push hooks (W794)."""

    def __init__(self) -> None:
        super().__init__()
        self.hooks: dict[str, Any] = {}

    def set_event_hook(self, key, hook) -> None:
        if hook is None:
            self.hooks.pop(key, None)
        else:
            self.hooks[key] = hook


def _available(project_ref: str = PROJECT_REF) -> dict[str, Any]:
    return {"type": "problem_board.worker.event.v1", "data": {"kind": "control.available", "refs": {"project_ref": project_ref}}}


def test_a_queued_control_is_pulled_at_once_not_at_the_end_of_the_turn(tmp_path, monkeypatch):
    # W794 (operator, 2026-10-13: "why requesting the doc should care if coord busy or no at all"): the board's
    # control.available push pulls and serves controls now, while the attendance turn may still be running.
    identity, field, config, workspace, adapter, board = _setup(tmp_path, monkeypatch, files=FILES)
    client = HookedClient()
    scoped_config = dataclasses.replace(config, project_id=PROJECT_ID, workspace=str(workspace))
    first = relay.ProblemBoardHostRelayAdapter(config=scoped_config, field=field, client=client)
    second = relay.ProblemBoardHostRelayAdapter(config=scoped_config, field=field, client=client)
    # Adapters are rebuilt every discovery turn: one hook per project, the newest.
    # W1068: the console's live input hook sits beside the controls hook; W1183: and the agent terminal's input hook;
    # W1218: and the answer to this agent's own PM Center read.
    assert list(client.hooks) == [f"problem-board.controls:{PROJECT_ID}",
                                  f"problem-board.core-view-input:work:project:{PROJECT_ID}",
                                  f"problem-board.agent-terminal:work:project:{PROJECT_ID}",
                                  f"problem-board.core-view-answer:work:project:{PROJECT_ID}"]
    assert client.hooks[f"problem-board.controls:{PROJECT_ID}"] == second._on_push_event  # noqa: SLF001
    pulls: list[str] = []
    release = asyncio.Event()

    async def pull(*, project_ref=None, control_ref=""):
        pulls.append(project_ref or control_ref or "project")
        await release.wait()
        return {}

    monkeypatch.setattr(second, "_pull_controls", pull)

    async def scenario():
        turn_lock = second._pull_lock()  # noqa: SLF001
        assert turn_lock is first._pull_lock()  # noqa: SLF001 - one lock per project on the client
        hook = client.hooks[f"problem-board.controls:{PROJECT_ID}"]
        hook({"data": {"kind": "mail.available", "refs": {"project_ref": PROJECT_REF}}})
        hook(_available("work:project:another-project"))
        assert second._immediate_pull is None  # noqa: SLF001
        hook(_available())
        hook(_available())  # one pull in flight at a time
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert pulls == ["project"]
        release.set()
        await second._immediate_pull  # noqa: SLF001

    asyncio.run(scenario())
    assert pulls == ["project"]


def test_the_attendance_channel_registers_only_the_direct_push_hook(tmp_path, monkeypatch):
    # W875: direct controls (no project_ref) are claimed by the attendance adapter; projects keep their own hooks.
    identity, field, config, workspace, adapter, board = _setup(tmp_path, monkeypatch, files=FILES)
    client = HookedClient()
    attendance = relay.ProblemBoardHostRelayAdapter(
        config=dataclasses.replace(config, project_id="attendance"), field=field, client=client
    )
    assert client.hooks == {"problem-board.controls:direct": attendance._on_direct_push_event}  # noqa: SLF001


def test_each_worker_reads_its_own_edit_permission_and_the_shared_file_holds_none(tmp_path):
    """W943 F2-D: the permission was kept in the shared files.json, so every worker on a
    host read whichever worker's channel beat last, and the file flipped between them."""

    field = SharedFieldStore(tmp_path / "field")
    field.create_project(project_id=PROJECT_ID, title="Demo", goal="Demo", owner="control-plane")
    shared = field._project_dir(PROJECT_ID) / "files.json"
    for _ in range(3):
        field.sync_project_files(PROJECT_ID, files=FILES, revision=2, edit_allowed=True, worker_name="coordinator")
        field.sync_project_files(PROJECT_ID, files=FILES, revision=2, edit_allowed=False, worker_name="worker")

    assert field.read_project_files(PROJECT_ID, worker_name="coordinator")["edit_allowed"] is True
    assert field.read_project_files(PROJECT_ID, worker_name="worker")["edit_allowed"] is False
    # A worker whose channel never reported a permission, or no worker at all, may not edit.
    assert field.read_project_files(PROJECT_ID, worker_name="someone-else")["edit_allowed"] is False
    assert field.read_project_files(PROJECT_ID)["edit_allowed"] is False
    assert "edit_allowed" not in json.loads(shared.read_text())
    # An unchanged permission writes nothing: alternating workers no longer rewrite the shared file.
    before = shared.stat().st_mtime_ns
    assert field.sync_project_files(PROJECT_ID, files=FILES, revision=2, edit_allowed=True, worker_name="coordinator") is False
    assert field.sync_project_files(PROJECT_ID, files=FILES, revision=2, edit_allowed=False, worker_name="worker") is False
    assert shared.stat().st_mtime_ns == before


def test_a_shared_permission_written_by_an_older_client_is_dropped(tmp_path):
    field = SharedFieldStore(tmp_path / "field")
    field.create_project(project_id=PROJECT_ID, title="Demo", goal="Demo", owner="control-plane")
    shared = field._project_dir(PROJECT_ID) / "files.json"
    field.sync_project_files(PROJECT_ID, files=FILES, revision=2)
    record = json.loads(shared.read_text())
    record["edit_allowed"] = True
    shared.write_text(json.dumps(record))

    assert field.read_project_files(PROJECT_ID, worker_name="worker")["edit_allowed"] is False
    field.sync_project_files(PROJECT_ID, files=FILES, revision=2, edit_allowed=False, worker_name="worker")
    assert "edit_allowed" not in json.loads(shared.read_text())
