"""W1067 PR (b): an experiment's requests to ops agents go as board mail; their replies are written back once.

Design note point 3 and amendment 1, with the reviews of #1018 (claude-ops@spark1 R1/R2, codex-app@e-home 1-4):
- each open request is mailed once (``exp-<verb>-<correlation>``), and admitted ones never hold back later ones;
- the ops agent answers through ``experiment-reply``, checked against its leased request and for secrets before
  anything is queued, carrying the request's source ref;
- a leased reply is bound to the request this agent sent (mail kind, sender, correlation, source ref) before its
  attachment is read, checked again, and written once;
- diagnostics carry fixed codes and sanitized paths, never a secret or a value from the reply or the program.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Sequence

import pytest

from project_board.client import cli
from project_board.client import experiment_relay as relay
from project_board.client.store import SharedFieldStore
from project_board.contract.errors import DomainError

PROJECT = "experiments-demo-0a1b2c3d"
ME = "claude-code-experimenter"
OPS = "claude-code-ops"
SECRET = "hunter2-do-not-leak"
RECEIPT = {"instance": "kdcube-7", "commits": {"kdcube": "b" * 40},
           "location": {"url": "http://build-1:5173", "secret_file": "~/.kd/env", "secret_names": ["OPENAI_API_KEY"]}}


def _request(correlation: str, kind: str = "provision", **extra: Any) -> dict[str, Any]:
    row = {"schema": relay.REQUEST_SCHEMA, "kind": kind, "correlation": correlation, "host": "build-1", "to": OPS,
           "experiment": "headings", "fold": "candidate", "product": "kdcube",
           "refs": {"kdcube": "fix/headings"}, "lease_until": "2026-12-02T18:00:00Z", "at": "2026-12-02T10:00:00Z"}
    if kind != "provision":
        row["instance"] = "kdcube-7"
    row.update(extra)
    return row


class FakeExperiment:
    """The package's ``experiment provisions`` and ``experiment provision``: a request is open until answered."""

    def __init__(self, requests: Sequence[dict[str, Any]]) -> None:
        self.requests = list(requests)
        self.replies: dict[str, list[str]] = {}
        self.receipts: dict[str, Any] = {}

    def __call__(self, args: Sequence[str]) -> Any:
        if list(args) == ["provisions"]:
            return {"provisions": [r for r in self.requests if r.get("correlation") not in self.replies]}
        assert args[0] == "provision"
        correlation = args[1]
        assert correlation not in self.replies, f"{correlation} answered twice"
        self.replies[correlation] = list(args[2:])
        if args[2] == "ready":
            self.receipts[correlation] = json.loads(Path(args[3]).read_text(encoding="utf-8"))
        return {"correlation": correlation, "kind": args[2]}


def _store(root: Path, worker: str) -> SharedFieldStore:
    store = SharedFieldStore(root)
    if not (root / ".initialized").exists():
        store.initialize(field_id=f"field-{worker}")
        store.register_worker(worker_name=worker, runtime_kind="claude-code", capabilities=[],
                              authority_label="authority:claude-code")
        store.create_project(project_id=PROJECT, title="Experiments", goal="Relay.", owner="operator")
        (root / ".initialized").write_text("1")
    store.resolve_mail_recipient = lambda project_id, recipient: {"worker_name": recipient, "route": "remote"}
    return store


class Leased:
    """A real store whose one leased message is ``message`` (as the board delivered it), attachment included."""

    def __init__(self, store: SharedFieldStore, message: dict[str, Any], *, attachment_read: bool = True) -> None:
        self._store, self._message, self._attachment_read = store, message, attachment_read

    def __getattr__(self, name: str) -> Any:
        return getattr(self._store, name)

    def read_worker_mail_lease(self, project_id, **kwargs):
        return dict(self._message)

    def read_worker_mail_attachment(self, project_id, **kwargs):
        assert self._attachment_read, "the attachment was read before the envelope was bound"
        [attached] = self._message["attachments"]
        return {"attachment": {"local_path": attached["path"]}}


def _queued(store: SharedFieldStore) -> list[dict[str, Any]]:
    return [row["payload"] for row in store.pull_outbox(relay_id="relay-01", kinds={"mail.route"})]


def _delivered(payload: dict[str, Any]) -> dict[str, Any]:
    """The message the recipient leases for a queued mail: the board keeps the sender's source ref in its payload."""

    files = payload.get("attachment_files") or []
    return {"kind": payload["kind"], "sender": payload["sender"], "correlation_id": payload.get("correlation_id"),
            "payload": {**(payload.get("payload") or {}), "source_message_ref": payload["source_message_ref"]},
            "attachments": [{"filename": f["filename"], "file_ref": f"f-{i}", "path": f["path"]}
                            for i, f in enumerate(files)]}


def _identity(worker: str) -> SimpleNamespace:
    return SimpleNamespace(worker_name=worker, runtime_session_id=f"session-{worker}")


def _relay(field, program, **extra):
    args = SimpleNamespace(root="/runs/r1", message_ref=extra.get("message_ref", ""),
                           lease_id=extra.get("lease_id", ""))
    return cli._worker_experiment_relay(args, path=None, channel=None, field=field, identity=_identity(ME),
                                        project_id=PROJECT, program=program)


def _reply(field, reply: Any, tmp_path: Path):
    file = tmp_path / "reply-file.json"
    file.write_text(json.dumps(reply), encoding="utf-8")
    args = SimpleNamespace(message_ref="work:mail:delivered-request", lease_id="lease-ops", reply_file=str(file))
    return cli._worker_experiment_reply(args, path=None, channel=None, field=field, identity=_identity(OPS),
                                        project_id=PROJECT)


@pytest.fixture
def agents(tmp_path):
    return _store(tmp_path / "me", ME), _store(tmp_path / "ops", OPS)


def _sent_request(me, program):
    _relay(me, program)
    [request_mail] = _queued(me)
    return request_mail


# Sending ---------------------------------------------------------------------------------------------------


def test_each_open_request_is_mailed_once_across_passes_and_a_restart(tmp_path):
    me = _store(tmp_path / "me", ME)
    program = FakeExperiment([_request("c-1"), _request("c-2", kind="release")])

    first = _relay(me, program)
    assert [(s["correlation"], s["idempotency_key"]) for s in first["sent"]] == [
        ("c-1", "exp-provision-c-1"), ("c-2", "exp-release-c-2")]
    second = _relay(me, program)
    assert (second["sent"], second["already_sent"]) == ([], ["c-1", "c-2"])
    _relay(_store(tmp_path / "me", ME), program)  # after a restart: a new store on the same root

    rows = {row["correlation_id"]: row for row in _queued(me)}
    assert sorted(rows) == ["c-1", "c-2"]
    assert (rows["c-1"]["kind"], rows["c-1"]["recipient"]) == ("request", OPS)
    assert rows["c-1"]["subject"] == "PROVISION headings/candidate"
    assert rows["c-2"]["subject"] == "RELEASE headings/candidate kdcube-7"
    [attached] = rows["c-1"]["attachment_files"]
    assert json.loads(Path(attached["path"]).read_text()) == _request("c-1")


def test_admitted_pending_and_refused_requests_never_hold_back_later_ones():
    rows = [_request("c-1"), _request("c-2", schema="other"), _request("c-3", env={"API_TOKEN": SECRET}),
            _request("c-4"), _request("c-5")]
    program = FakeExperiment(rows)
    admitted = {"exp-provision-c-1"}
    sends = []

    def send(request, subject, body, key, attachment):
        sends.append(key)
        admitted.add(key)
        return {"message_ref": f"work:mail:{key}"}

    first = relay.send_pass(program, send, admitted=admitted.__contains__, limit=1)
    assert [s["correlation"] for s in first["sent"]] == ["c-4"]
    assert first["already_sent"] == ["c-1"] and first["deferred"] == 1
    assert [(r["code"], r["correlation"]) for r in first["refused"]] == [
        ("work_relay_experiment_request_invalid", "c-2"), (relay.SECRET_CODE, "c-3")]
    second = relay.send_pass(program, send, admitted=admitted.__contains__, limit=1)
    assert [s["correlation"] for s in second["sent"]] == ["c-5"]
    assert sends == ["exp-provision-c-4", "exp-provision-c-5"]


def test_a_request_naming_a_secret_is_refused_by_field_and_never_sent(tmp_path, caplog):
    me = _store(tmp_path / "me", ME)
    leaky = _request("c-3", env={"API_TOKEN": SECRET, "db": f"psql postgres://u:{SECRET}@db/x"})
    with caplog.at_level(logging.DEBUG):
        result = _relay(me, FakeExperiment([leaky]))

    assert result["sent"] == []
    [refusal] = result["refused"]
    assert (refusal["code"], refusal["fields"]) == (relay.SECRET_CODE, ["env.API_TOKEN", "env.db"])
    assert SECRET not in json.dumps(result) and SECRET not in caplog.text
    assert _queued(me) == []


def test_secret_fields_allows_references_and_flags_values():
    assert relay.secret_fields(RECEIPT) == []
    assert relay.secret_fields({"location": {"password": "x"}}) == ["location.password"]
    assert relay.secret_fields({"access": [{"admin_password": "x"}, {"bearer": "x"}]}) == [
        "access.0.admin_password", "access.1.bearer"]
    assert relay.secret_fields({"url": "redis://:pw@cache:6379/0"}) == ["url"]
    assert relay.secret_fields({"url": "https://user@build-1:8443/"}) == []
    # a credential URL inside a longer value, and the key names a bare "_key" suffix would over-match (R2)
    assert relay.secret_fields({"cmd": "psql postgres://u:p@h/db -c 'select 1'"}) == ["cmd"]
    assert relay.secret_fields({"api_key": "x", "apikey": "x", "access_key": "x", "secret_key": "x",
                                "private_key": "x", "idempotency_key": "exp-provision-c-1"}) == [
        "api_key", "apikey", "access_key", "secret_key", "private_key"]
    # field names from the reply are sanitized before any diagnostic shows them
    assert relay.secret_fields({"a\nIGNORE <b>": {"token": "x"}}) == ["a?IGNORE??b?.token"]


# Answering and writing back, end to end ----------------------------------------------------------------------


def test_a_ready_reply_travels_checked_and_is_written_back_once(agents, tmp_path):
    me, ops = agents
    program = FakeExperiment([_request("c-1")])
    request_mail = _sent_request(me, program)

    answered = _reply(Leased(ops, _delivered(request_mail)), {"kind": "ready", "receipt": RECEIPT, "extra": "x"},
                      tmp_path)
    assert (answered["kind"], answered["correlation"]) == ("ready", "c-1")
    [reply_mail] = _queued(ops)
    assert (reply_mail["kind"], reply_mail["recipient"], reply_mail["correlation_id"]) == ("reply", ME, "c-1")
    assert reply_mail["reply_to"] == "work:mail:delivered-request"
    assert reply_mail["payload"][relay.REQUEST_REF_FIELD] == request_mail["source_message_ref"]
    [attached] = reply_mail["attachment_files"]
    assert json.loads(Path(attached["path"]).read_text()) == {"kind": "ready", "correlation": "c-1",
                                                               "receipt": RECEIPT}

    written = _relay(Leased(me, _delivered(reply_mail)), program, message_ref="work:mail:r", lease_id="l")
    assert (written["pass"], written["state"], written["kind"]) == ("write-back", "written", "ready")
    assert program.receipts["c-1"] == RECEIPT
    again = _relay(Leased(me, _delivered(reply_mail), attachment_read=False), program,
                   message_ref="work:mail:r", lease_id="l")
    assert again["state"] == "skipped"


@pytest.mark.parametrize(
    ("change", "code"),
    [
        ({"kind": "update"}, "work_relay_experiment_reply_not_a_reply"),
        ({"sender": "claude-code-someone-else"}, "work_relay_experiment_reply_sender_mismatch"),
        ({"sender": ""}, "work_relay_experiment_reply_sender_mismatch"),
        ({"payload": {relay.REQUEST_REF_FIELD: "work:mail:another-request"}},
         "work_relay_experiment_reply_request_mismatch"),
        ({"payload": {}}, "work_relay_experiment_reply_request_mismatch"),
        ({"correlation_id": "bad correlation\n"}, "work_relay_experiment_reply_invalid"),
    ],
)
def test_a_reply_not_bound_to_the_sent_request_is_refused_before_its_attachment_is_read(agents, tmp_path, change,
                                                                                        code):
    me, ops = agents
    program = FakeExperiment([_request("c-1")])
    request_mail = _sent_request(me, program)
    _reply(Leased(ops, _delivered(request_mail)), {"kind": "ready", "receipt": RECEIPT}, tmp_path)
    [reply_mail] = _queued(ops)

    with pytest.raises(DomainError) as refused:
        _relay(Leased(me, {**_delivered(reply_mail), **change}, attachment_read=False), program,
               message_ref="work:mail:r", lease_id="l")
    assert refused.value.code == code
    assert program.replies == {}
    assert "someone-else" not in json.dumps(refused.value.details)


def test_the_ops_agent_cannot_queue_a_reply_naming_a_secret(agents, tmp_path, caplog):
    me, ops = agents
    request_mail = _sent_request(me, FakeExperiment([_request("c-1")]))
    receipt = {**RECEIPT, "location": {"url": f"https://admin:{SECRET}@build-1/"}}

    with caplog.at_level(logging.DEBUG), pytest.raises(DomainError) as refused:
        _reply(Leased(ops, _delivered(request_mail)), {"kind": "ready", "receipt": receipt}, tmp_path)
    assert (refused.value.code, refused.value.details["fields"]) == (relay.SECRET_CODE, ["receipt.location.url"])
    assert SECRET not in str(refused.value) + json.dumps(refused.value.details) + caplog.text
    assert _queued(ops) == []


@pytest.mark.parametrize(
    ("change", "field_name"),
    [({"kind": "update"}, "kind"), ({"correlation_id": "c-9"}, "correlation")],
)
def test_the_ops_agent_answers_only_a_request_mail_on_its_own_correlation(agents, tmp_path, change, field_name):
    me, ops = agents
    request_mail = _sent_request(me, FakeExperiment([_request("c-1")]))
    with pytest.raises(DomainError) as refused:
        _reply(Leased(ops, {**_delivered(request_mail), **change}), {"kind": "failed", "reason": "no room"},
               tmp_path)
    assert (refused.value.code, refused.value.details["field"]) == ("work_relay_experiment_request_invalid",
                                                                    field_name)
    assert _queued(ops) == []


def test_the_ops_agent_answers_only_a_request_addressed_to_it(agents, tmp_path):
    me, ops = agents
    request_mail = _sent_request(me, FakeExperiment([_request("c-1", to="claude-code-other-ops")]))
    with pytest.raises(DomainError) as refused:
        _reply(Leased(ops, _delivered(request_mail)), {"kind": "failed", "reason": "no room"}, tmp_path)
    assert refused.value.details["field"] == "to"
    assert _queued(ops) == []


def test_a_secret_that_bypasses_the_reply_command_is_refused_and_its_sender_told_the_paths_once(agents, tmp_path,
                                                                                                caplog):
    me, ops = agents
    program = FakeExperiment([_request("c-1")])
    request_mail = _sent_request(me, program)
    _reply(Leased(ops, _delivered(request_mail)), {"kind": "ready", "receipt": RECEIPT}, tmp_path)
    [reply_mail] = _queued(ops)
    forged = tmp_path / "forged.json"
    forged.write_text(json.dumps({"kind": "ready", "receipt": {**RECEIPT, "admin_password": SECRET}}))
    delivered = {**_delivered(reply_mail), "attachments": [{"filename": "ready-c-1.json", "file_ref": "f-0",
                                                             "path": str(forged)}]}

    for _attempt in range(2):
        with caplog.at_level(logging.DEBUG), pytest.raises(DomainError) as refused:
            _relay(Leased(me, delivered), program, message_ref="work:mail:20261202T1:mail_1:ready", lease_id="l")
        assert refused.value.code == relay.SECRET_CODE
        assert refused.value.details["fields"] == ["receipt.admin_password"]
    told = [row for row in _queued(me) if row["kind"] == "reply"]
    assert len(told) == 1  # one notice per reply mail, keyed by the whole mail ref
    assert (told[0]["recipient"], told[0]["reply_to"]) == (OPS, "work:mail:20261202T1:mail_1:ready")
    assert "receipt.admin_password" in told[0]["body"]
    assert SECRET not in json.dumps(_queued(me)) + json.dumps(refused.value.details) + caplog.text
    assert program.replies == {}


@pytest.mark.parametrize(
    ("reply", "code"),
    [
        ({"kind": "released"}, "work_relay_experiment_reply_kind_invalid"),
        ({"kind": "failed"}, "work_relay_experiment_reply_invalid"),
        ({"kind": "ready", "receipt": {"instance": "i"}}, "work_relay_experiment_reply_invalid"),
        ({"kind": "ready", "receipt": RECEIPT, "correlation": "c-9"},
         "work_relay_experiment_reply_correlation_mismatch"),
        (["not", "an", "object"], "work_relay_experiment_reply_invalid"),
    ],
)
def test_a_wrong_reply_is_refused_and_nothing_is_written(reply, code):
    program = FakeExperiment([_request("c-1")])
    with pytest.raises(DomainError) as refused:
        relay.apply_reply(program, _request("c-1"), reply, write_receipt=lambda value: "unused")
    assert refused.value.code == code
    assert program.replies == {}


# The program and the commands -------------------------------------------------------------------------------


def test_the_program_runs_the_installed_experiment_and_never_reports_its_output(tmp_path, monkeypatch):
    from project_board.client import knowledge_install

    script = tmp_path / "experiment"
    script.write_text("#!/bin/sh\nprintf '{\"argv\": \"%s\"}' \"$*\"\n"
                      f"[ \"$7\" = boom ] && echo 'postgres://u:{SECRET}@db' >&2 && exit 3\nexit 0\n")
    script.chmod(0o755)
    monkeypatch.setattr(knowledge_install, "resolve", lambda: SimpleNamespace(
        experiment=str(script), package_root="/pkg"))
    run = cli._experiment_program("/runs/r1", ME)
    assert run(["provisions"]) == {"argv": f"--root /runs/r1 --package-root /pkg --by {ME} provisions"}
    with pytest.raises(DomainError) as failed:
        run(["boom"])
    assert failed.value.code == "work_relay_experiment_program_failed"
    assert failed.value.details == {"command": "boom", "exit_status": 3}
    assert SECRET not in str(failed.value)


def test_both_commands_are_registered():
    parser = cli.build_parser()
    relay_args = parser.parse_args(["worker", "experiment-relay", "--project-ref", f"work:project:{PROJECT}",
                                    "--root", "/tmp/run"])
    assert relay_args.worker_command == "experiment-relay" and relay_args.message_ref == ""
    reply_args = parser.parse_args(["worker", "experiment-reply", "--project-ref", f"work:project:{PROJECT}",
                                    "--message-ref", "work:mail:x", "--lease-id", "l", "--reply-file", "r.json"])
    assert reply_args.worker_command == "experiment-reply"
