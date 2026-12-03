"""Commands on a leased message act in the message's own project (W1098 audit: lease-read, renew, forward,
attachment-read).

The operator, 2 Dec 2026 ~23:09Z: "i want it to be able to normally work in all projects where it attends." A
leased message names its project, so a multi-project agent need not repeat it: with no project named, the lease is
read where it lives and the command acts there. A project named that is not the message's is still refused, with
the project it lives in.
"""

from __future__ import annotations

import logging
from pathlib import Path
from types import SimpleNamespace

import pytest

from project_board.client import cli
from project_board.client.store import SharedFieldStore
from project_board.contract.errors import DomainError

WORKER = "codex-11111111-1111-4111-8111-111111111111"
PEER = "codex-22222222-2222-4222-8222-222222222222"
PROJECTS = ("project-one", "project-two")


@pytest.fixture
def field(tmp_path: Path) -> SharedFieldStore:
    store = SharedFieldStore(tmp_path / "shared-field")
    store.initialize(field_id="test-field")
    for name in (WORKER, PEER):
        store.register_worker(worker_name=name, runtime_kind="codex", capabilities=[], authority_label=f"a:{name}")
        store.listen_worker(name)
    for project in PROJECTS:
        store.create_project(project_id=project, title=project, goal="Mail.", owner="operator")
    store.sync_worker_attendances(WORKER, [f"work:project:{project}" for project in PROJECTS])
    store.sync_worker_attendances(PEER, [f"work:project:{project}" for project in PROJECTS])
    return store


def _held(field, project):
    field.send_mail(project, sender=PEER, recipient=WORKER, kind="update", subject="s", body="b",
                    idempotency_key=f"k-{project}")
    [held] = field.pull_mail(project, worker_name=WORKER, lease_owner=WORKER)
    return held


def test_a_further_projects_lease_is_read_where_it_lives_when_no_project_is_named(field):
    held = _held(field, PROJECTS[1])
    lease = field.read_worker_mail_lease("", worker_name=WORKER, message_ref=held["message_ref"],
                                         lease_id=held["lease"]["lease_id"], lease_owner=WORKER)
    assert lease["message_ref"] == held["message_ref"]
    assert lease["lease_project_ref"] == "work:project:project-two"


def test_a_project_named_that_is_not_the_messages_is_still_refused(field):
    held = _held(field, PROJECTS[1])
    with pytest.raises(DomainError) as refused:
        field.read_worker_mail_lease(PROJECTS[0], worker_name=WORKER, message_ref=held["message_ref"],
                                     lease_id=held["lease"]["lease_id"], lease_owner=WORKER)
    assert refused.value.code == "field_mail_lease_scope_mismatch"
    assert refused.value.details["actual_project_ref"] == "work:project:project-two"


def test_renew_forward_and_attachment_read_take_the_messages_project(field, caplog):
    held = _held(field, PROJECTS[1])
    identity = SimpleNamespace(worker_name=WORKER, runtime_session_id=WORKER)
    args = SimpleNamespace(message_ref=held["message_ref"], lease_id=held["lease"]["lease_id"], worker_command="renew")
    with caplog.at_level(logging.INFO, logger=cli.__name__):
        assert cli._leased_message_project(field, identity, args, "") == "project-two"
    assert any("source=message project=work:project:project-two command=renew" in r.getMessage() for r in caplog.records)
    assert cli._leased_message_project(field, identity, args, "project-one") == "project-one", "a named one is kept"
    renewed = field.renew_mail_lease("project-two", worker_name=WORKER, message_ref=held["message_ref"],
                                     lease_id=held["lease"]["lease_id"], lease_owner=WORKER, lease_seconds=600)
    assert renewed["message_ref"] == held["message_ref"]


def test_the_commands_use_the_resolved_project():
    import inspect

    source = inspect.getsource(cli._worker_command)
    assert "_leased_message_project(field, identity, args, project_id)," in source.split('"renew"', 1)[1][:300]
    assert "_leased_message_project(field, identity, args, project_id)," in source.split('"attachment-read"', 1)[1][:300]
    forward = source.split('args.worker_command == "forward"', 1)[1][:1200]
    assert 'project_id = project_id or (parse_ref(lived).object_id' in forward


def test_services_and_the_workspace_commands_take_the_folders_project():
    """Audit rows services/service-call and workspace-report/connect-project: the folder's project decides (the
    resolver itself is tested in test_w1098_folder_project)."""

    import inspect

    services = inspect.getsource(cli._worker_agent_services)
    assert "card_project_ref = _folder_project_ref(config, identity, SharedFieldStore(config.field_root))" in services
    assert '**({"card_project_ref": card_project_ref} if card_project_ref else {})' in services
    workspace = inspect.getsource(cli._project_workspace)
    assert "project_ref = _resolve_project_ref(args, config, field, identity, required=True)" in workspace
    assert "_attended_project_ref(" not in workspace
