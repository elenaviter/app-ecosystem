"""Commands on a leased message act in the message's own project; services go with the named project's Card (W1098).

The operator, 2 Dec 2026 ~23:09Z: "i want it to be able to normally work in all projects where it attends." A
leased message names its project, so a multi-project agent need not repeat it: with no project named, the lease is
read where it lives and lease-read, renew, forward and attachment-read act there. A project named that is not the
message's is refused with ``field_mail_lease_scope_mismatch`` and the project it lives in. A service call carries
the Card of the project it names, or whose folder it runs in; the relay sends it with that project's Card or refuses
it. Every resolution and refusal is logged (the operator's logging rule, 2 Dec 2026 20:46Z).

Review of #1048 (codex-app, claude-app@spark1): these are behaviour tests through the store, the CLI command and the
relay dispatch, never source-text checks.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from project_board.client import cli, coordinate_queue, host_config
from project_board.client.agent_services import LIST_ACTION
from project_board.client.io import component
from project_board.client.store import SharedFieldStore
from project_board.contract.errors import DomainError
from project_board.contract.refs import parse_ref
from relay_helpers import StableClient, make_host, make_supervisor, submit_request
from test_relay_coordinate_beside_cycle import _bound_session

PEER = "codex-22222222-2222-4222-8222-222222222222"
PROJECTS = ("project-one", "project-two")
B = "work:project:project-two"


@pytest.fixture
def host(tmp_path: Path):
    """A host whose enrolled worker attends both projects, with a peer to send it mail."""

    config, identity, channel = make_host(tmp_path)
    store = SharedFieldStore(config.field_root)
    for name, kind in ((identity.worker_name, identity.runtime_kind), (PEER, "codex")):
        store.register_worker(worker_name=name, runtime_kind=kind, capabilities=[], authority_label=f"a:{name}")
        store.listen_worker(name)
    for project in PROJECTS:
        store.create_project(project_id=project, title=project, goal="Mail.", owner="operator")
    for name in (identity.worker_name, PEER):
        store.sync_worker_attendances(name, [f"work:project:{project}" for project in PROJECTS])
    return SimpleNamespace(config=config, identity=identity, channel=channel, field=store)


def _held(host, project, key="k"):
    field, worker = host.field, host.identity.worker_name
    field.send_mail(project, sender=PEER, recipient=worker, kind="update", subject="s", body="b",
                    idempotency_key=f"{key}-{project}")
    [held] = field.pull_mail(project, worker_name=worker, lease_owner=host.identity.runtime_session_id)
    return held


def _attach(host, project, held, data=b"one project's file\n"):
    """Store one real attachment for a held message in its own project's mailbox, as delivery does."""

    root = host.field._mail_root(project, host.identity.worker_name)
    path = root / "attachments" / "note.txt"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    row_path = root / "leased" / f"{component(parse_ref(held['message_ref']).object_id)}.json"
    row = json.loads(row_path.read_text(encoding="utf-8"))
    file_ref = "pbfile:test/note.txt"
    row["attachments"] = [{
        "schema": "problem-board.local-mail-attachment.v1", "filename": "note.txt", "mime": "text/plain",
        "size": len(data), "sha256": hashlib.sha256(data).hexdigest(), "file_ref": file_ref,
        "local_path": str(path),
    }]
    row_path.write_text(json.dumps(row), encoding="utf-8")
    return file_ref


def _command(host, *argv):
    args = cli.build_parser().parse_args([
        "worker", *argv[:1], "--config", str(host.config.path),
        "--runtime-kind", host.identity.runtime_kind, "--runtime-session-id", host.identity.runtime_session_id,
        *argv[1:],
    ])
    return cli._worker_command(args)  # noqa: SLF001 - the command under test


def _lease_args(held, command="renew"):
    return SimpleNamespace(message_ref=held["message_ref"], lease_id=held["lease"]["lease_id"], worker_command=command)


# --- The store reads a lease where it lives -------------------------------------------------------------------


def test_a_further_projects_lease_is_read_where_it_lives_when_no_project_is_named(host):
    held = _held(host, PROJECTS[1])
    lease = host.field.read_worker_mail_lease("", worker_name=host.identity.worker_name,
                                              message_ref=held["message_ref"], lease_id=held["lease"]["lease_id"],
                                              lease_owner=host.identity.runtime_session_id)
    assert lease["message_ref"] == held["message_ref"]
    assert lease["lease_project_ref"] == B


def test_a_project_named_that_is_not_the_messages_is_refused_and_logged(host, caplog):
    held = _held(host, PROJECTS[1])
    with caplog.at_level(logging.WARNING, logger="problem_board.local.store"), pytest.raises(DomainError) as refused:
        host.field.read_worker_mail_lease(PROJECTS[0], worker_name=host.identity.worker_name,
                                          message_ref=held["message_ref"], lease_id=held["lease"]["lease_id"],
                                          lease_owner=host.identity.runtime_session_id)
    assert refused.value.code == "field_mail_lease_scope_mismatch"
    assert refused.value.details["actual_project_ref"] == B
    [logged] = [r.getMessage() for r in caplog.records if "field_mail_lease_scope_mismatch" in r.getMessage()]
    assert f"message_ref={held['message_ref']}" in logged and f"actual_project={B}" in logged
    assert "requested_project=work:project:project-one" in logged


def test_the_stores_attachment_read_and_forward_use_the_leases_project_when_none_is_named(host):
    held = _held(host, PROJECTS[1])
    file_ref = _attach(host, PROJECTS[1], held)
    common = dict(worker_name=host.identity.worker_name, message_ref=held["message_ref"],
                  lease_id=held["lease"]["lease_id"], lease_owner=host.identity.runtime_session_id)
    read = host.field.read_worker_mail_attachment("", file_ref=file_ref, **common)
    assert Path(read["attachment"]["local_path"]).read_bytes() == b"one project's file\n"
    forwarded = host.field.forward_worker_mail("", recipient=PEER, idempotency_key="fwd", **common)
    assert host.field._outbox.read(forwarded["outbox_id"])["project_ref"] == B


# --- renew and attachment-read: the lease is always read -----------------------------------------------------


def test_with_no_project_the_leased_message_project_is_found_and_logged(host, caplog):
    held = _held(host, PROJECTS[1])
    with caplog.at_level(logging.INFO, logger=cli.__name__):
        assert cli._leased_message_project(host.field, host.identity, _lease_args(held), "") == "project-two"
    assert any(f"source=message project={B} command=renew" in r.getMessage() for r in caplog.records)
    renewed = host.field.renew_mail_lease("project-two", worker_name=host.identity.worker_name,
                                          message_ref=held["message_ref"], lease_id=held["lease"]["lease_id"],
                                          lease_owner=host.identity.runtime_session_id, lease_seconds=600)
    assert renewed["message_ref"] == held["message_ref"]


def test_a_wrong_named_project_is_refused_with_the_real_one_never_read_as_an_ended_lease(host):
    held = _held(host, PROJECTS[1])
    with pytest.raises(DomainError) as refused:
        cli._leased_message_project(host.field, host.identity, _lease_args(held), "project-one")
    assert refused.value.code == "field_mail_lease_scope_mismatch"
    assert refused.value.details["actual_project_ref"] == B
    assert cli._leased_message_project(host.field, host.identity, _lease_args(held), "project-two") == "project-two"


def test_renew_with_a_wrong_named_project_is_refused_through_the_command(host):
    held = _held(host, PROJECTS[1])
    with pytest.raises(DomainError) as refused:
        _command(host, "renew", "--project-ref", "work:project:project-one",
                 "--message-ref", held["message_ref"], "--lease-id", held["lease"]["lease_id"])
    assert refused.value.code == "field_mail_lease_scope_mismatch"


def test_a_direct_message_resolves_to_the_direct_mailbox_and_says_so(host, caplog):
    worker = host.identity.worker_name
    host.field.send_mail("", sender="control-plane", recipient=worker, kind="request", subject="s", body="b",
                         idempotency_key="direct-one")
    [held] = host.field.pull_mail("", worker_name=worker, lease_owner=host.identity.runtime_session_id)
    with caplog.at_level(logging.INFO, logger=cli.__name__):
        assert cli._leased_message_project(host.field, host.identity, _lease_args(held), "") == ""
    assert any("source=message project=direct command=renew" in r.getMessage() for r in caplog.records)


# --- lease-read: the lease's project for its files, its project_ref and its follow-up commands -----------------


def test_lease_read_with_no_project_acts_in_the_leases_project_with_its_attachment(host, caplog):
    held = _held(host, PROJECTS[1])
    file_ref = _attach(host, PROJECTS[1], held)
    with caplog.at_level(logging.INFO, logger=cli.__name__):
        result = _command(host, "lease-read", "--message-ref", held["message_ref"],
                          "--lease-id", held["lease"]["lease_id"])
    assert result["project_ref"] == B
    [attachment] = result["message"]["attachments"]
    assert attachment["file_ref"] == file_ref
    command = attachment["read_command"]
    assert command[command.index("--project-ref") + 1] == B, "the follow-up command names the message's project"
    assert any(f"source=message project={B} command=lease-read" in r.getMessage() for r in caplog.records)
    read = _command(host, *command[2:3], *command[3 + 4 * (host.identity.runtime_kind == "claude-code"):])
    assert Path(read["attachment"]["local_path"]).read_bytes() == b"one project's file\n"


def test_lease_read_naming_the_wrong_project_is_refused(host):
    held = _held(host, PROJECTS[1])
    with pytest.raises(DomainError) as refused:
        _command(host, "lease-read", "--project-ref", "work:project:project-one",
                 "--message-ref", held["message_ref"], "--lease-id", held["lease"]["lease_id"])
    assert refused.value.code == "field_mail_lease_scope_mismatch"


def test_forward_with_no_project_goes_out_in_the_messages_project_and_logs_it(host, monkeypatch, caplog):
    held = _held(host, PROJECTS[1])
    monkeypatch.setattr(cli, "require_plan_item", lambda *a, **k: None)
    with caplog.at_level(logging.INFO, logger=cli.__name__):
        forwarded = _command(host, "forward", "--message-ref", held["message_ref"],
                             "--lease-id", held["lease"]["lease_id"], "--recipient", PEER,
                             "--idempotency-key", "fwd-cli")
    assert host.field._outbox.read(forwarded["outbox_id"])["project_ref"] == B
    assert any(f"source=message project={B} command=forward" in r.getMessage() for r in caplog.records)


# --- services: the CLI names the project, the relay sends it with that project's Card ----------------------------


def _services_setup(tmp_path, monkeypatch, *, profiles):
    config, identity, channel = make_host(tmp_path)
    channel = replace(channel, project_profiles=dict(profiles))
    root = tmp_path / "agents" / "ops"
    for folder in ("project-two/clone", "first-clone"):
        (root / folder).mkdir(parents=True, exist_ok=True)
    (tmp_path / "elsewhere").mkdir(exist_ok=True)
    monkeypatch.setattr(cli, "agent_workspace", lambda config, **_: (str(root), "recorded"))
    field = SharedFieldStore(config.field_root)
    field.register_worker(worker_name=identity.worker_name, runtime_kind=identity.runtime_kind, capabilities=[],
                          authority_label="a:worker")
    field.sync_worker_attendances(identity.worker_name, ["work:project:project-one", B])
    probe = SimpleNamespace(worker=lambda ident: channel, field_root=config.field_root)
    return probe, identity, channel, root


def test_a_multi_project_agents_service_call_names_its_folders_project(tmp_path, monkeypatch, caplog):
    config, identity, channel, root = _services_setup(tmp_path, monkeypatch, profiles={B: "p-two"})
    monkeypatch.chdir(root / "project-two" / "clone")
    with caplog.at_level(logging.INFO, logger=cli.__name__):
        assert cli._agent_services_project(SimpleNamespace(project_ref=""), config, identity, channel,
                                           LIST_ACTION) == B
    assert any(f"source=service project={B} action={LIST_ACTION}" in r.getMessage() for r in caplog.records)


def test_outside_its_folder_a_multi_project_agent_must_name_the_project(tmp_path, monkeypatch, caplog):
    config, identity, channel, _root = _services_setup(tmp_path, monkeypatch, profiles={B: "p-two"})
    monkeypatch.chdir(tmp_path / "elsewhere")
    with caplog.at_level(logging.WARNING, logger=cli.__name__), pytest.raises(DomainError) as refused:
        cli._agent_services_project(SimpleNamespace(project_ref=""), config, identity, channel, LIST_ACTION)
    assert refused.value.code == "field_project_ref_required"
    assert set(refused.value.details["attended_project_refs"]) == {"work:project:project-one", B}
    assert any("code=field_project_ref_required step=attended" in r.getMessage() for r in caplog.records)
    named = cli._agent_services_project(SimpleNamespace(project_ref=B), config, identity, channel, LIST_ACTION)
    assert named == B


def test_a_single_project_agents_service_call_keeps_its_own_card(tmp_path, monkeypatch, caplog):
    config, identity, channel, _root = _services_setup(tmp_path, monkeypatch, profiles={})
    monkeypatch.chdir(tmp_path / "elsewhere")
    with caplog.at_level(logging.INFO, logger=cli.__name__):
        assert cli._agent_services_project(SimpleNamespace(project_ref=""), config, identity, channel,
                                           LIST_ACTION) == ""
    assert any("source=own_card project=own" in r.getMessage() for r in caplog.records)


def test_the_service_commands_take_a_project():
    parser = cli.build_parser()
    for argv in (["services"], ["service-describe", "search"], ["service-call", "search"]):
        assert parser.parse_args(["worker", *argv, "--project-ref", B]).project_ref == B


class _Services(StableClient):
    def __init__(self, name):
        super().__init__()
        self.name, self.asked = name, []

    async def agent_services(self, action, payload):
        self.asked.append(action)
        return {"services": [{"name": self.name}]}


def _serve(tmp_path, *, project_clients, project_profiles, **request):
    host, identity, channel = make_host(tmp_path)
    for project, profile in project_profiles.items():
        # The session must match the channel's recorded project Cards, or the relay will not carry its requests.
        host_config.set_worker_project_profile(host.path, identity=identity, project_ref=project, profile=profile)
    host = host_config.HostRelayConfig.load(host.path)
    channel = host.worker(identity)
    queue = coordinate_queue.CoordinateQueue(host.field_root)
    own = _Services("own")
    supervisor = make_supervisor(host)
    session = _bound_session(host, channel, supervisor, own)
    session.project_clients, session.project_profiles = project_clients, project_profiles
    supervisor._sessions[channel.worker_name] = session

    async def scenario():
        sent = submit_request(queue, channel, action=LIST_ACTION, object_ref="", payload={}, **request)
        supervisor.serve_coordinate_once()
        await asyncio.gather(*supervisor._coordinate_draining.values())
        return queue.take_response(worker_name=channel.worker_name, request_id=sent["request_id"])

    return asyncio.run(scenario()), own


def test_the_relay_sends_a_further_projects_service_call_with_that_projects_card(tmp_path, caplog):
    two = _Services("two")
    with caplog.at_level(logging.INFO, logger="project_board.client.relay"):
        response, own = _serve(tmp_path, project_clients={B: two}, project_profiles={B: "p-two"}, card_project_ref=B)
    assert response is not None and response["ok"] is True, response
    assert response["result"] == {"services": [{"name": "two"}]}
    assert two.asked == [LIST_ACTION] and own.asked == [], "never the agent's own Card for project two"
    assert any(f"card={B}" in r.getMessage() for r in caplog.records)


def test_the_relay_refuses_a_service_call_whose_project_card_is_not_open(tmp_path, caplog):
    with caplog.at_level(logging.WARNING, logger="project_board.client.relay"):
        response, own = _serve(tmp_path, project_clients={}, project_profiles={B: "p-two"}, card_project_ref=B)
    assert response is not None and response["ok"] is False
    assert response["error"]["code"] == "work_relay_project_card_unavailable"
    assert own.asked == [], "a project's call is never sent with another Card"
    assert any("code=work_relay_project_card_unavailable" in r.getMessage() for r in caplog.records)


def test_the_relay_sends_a_call_naming_no_project_with_the_agents_own_card(tmp_path):
    two = _Services("two")
    response, own = _serve(tmp_path, project_clients={B: two}, project_profiles={B: "p-two"})
    assert response is not None and response["ok"] is True, response
    assert own.asked == [LIST_ACTION] and two.asked == []
