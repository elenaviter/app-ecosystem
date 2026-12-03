"""W1067 PR (b): an experiment's requests to ops agents go as board mail; their replies are written back once.

Design note point 3 and amendment 1, with the reviews of #1018 (claude-ops@spark1, codex-app@e-home):
- each open request is mailed once (``exp-<verb>-<correlation>``), and admitted ones never hold back later ones;
- the ops agent answers through ``experiment-reply``, checked against its leased request, the package's receipt
  contract and for secrets before anything is queued, carrying the request's source ref;
- a leased reply is bound to the request this agent sent (mail kind, sender, correlation, source ref) before its
  attachment is read, checked again, and written once; a refused reply can be corrected by a new one;
- diagnostics carry fixed codes and sanitized paths, never a secret or a value from the reply or the program.

Mail travels as on the board: the sender's queued outbox row becomes a routed ``mail`` control that the recipient's
store materializes (``materialize_control``) and leases (``pull_mail``); both commands read those real leases.
"""

from __future__ import annotations

import hashlib
import json
import logging
import subprocess
from itertools import count
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Sequence

import pytest

from project_board.client import cli
from project_board.client import experiment_relay as relay
from project_board.client.io import content_hash
from project_board.client.store import SharedFieldStore
from project_board.contract.errors import DomainError

PROJECT = "experiments-demo-0a1b2c3d"
ME = "claude-code-experimenter"
OPS = "claude-code-ops"
SECRET = "hunter2-do-not-leak"
RECEIPT = {"instance": "kdcube-7", "commits": {"kdcube": "b" * 40},
           "location": {"url": "http://build-1:5173", "secret_file": "~/.kd/env", "secret_names": ["OPENAI_API_KEY"]}}
_controls = count(1)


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

    def __init__(self, requests: Sequence[dict[str, Any]], *, refuse: int = 0, timeout: str = "",
                 root: Path | None = None, winner: dict[str, Any] | None = None) -> None:
        self.requests = list(requests)
        self.replies: dict[str, list[str]] = {}
        self.receipts: dict[str, Any] = {}
        self.refuse = refuse  # how many provision calls the package refuses first
        self.timeout = timeout  # "after_write": stores the reply, then times out; "before_write": times out first
        self.root = root  # where the package keeps its stored replies (asks/<plan>/provision/<c>.reply.json)
        self.winner = winner  # another valid reply that lands first, as a race between two ops-agent replies

    def _store_reply(self, correlation: str, reply: dict[str, Any]) -> None:
        if self.root is None:
            return
        scope = next(r["experiment"] for r in self.requests if r["correlation"] == correlation)
        folder = self.root / "asks" / scope / "provision"  # the plan scope is the request's experiment
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{correlation}.reply.json").write_text(json.dumps(
            {"schema": "project-mgmt.provision-reply/v1", "correlation": correlation, **reply}))

    def __call__(self, args: Sequence[str]) -> Any:
        if list(args) == ["provisions"]:
            return {"provisions": [r for r in self.requests if r.get("correlation") not in self.replies]}
        assert args[0] == "provision"
        if self.refuse:
            self.refuse -= 1
            raise DomainError("work_relay_experiment_program_failed", "experiment provision exited with status 1.",
                              status=502, details={"command": "provision", "exit_status": 1})
        timed_out = DomainError("work_relay_experiment_program_timeout", "experiment provision did not finish.",
                                status=504, details={"command": "provision", "timeout_seconds": 120})
        if self.timeout == "before_write":
            self.timeout = ""
            raise timed_out
        correlation = args[1]
        if self.winner is not None:
            self._store_reply(correlation, self.winner)
            self.replies[correlation] = [self.winner["kind"]]
            self.winner = None
            raise DomainError("work_relay_experiment_program_failed", "experiment provision exited with status 1.",
                              status=502, details={"command": "provision", "exit_status": 1})
        assert correlation not in self.replies, f"{correlation} answered twice"
        self.replies[correlation] = list(args[2:])
        stored = {"kind": args[2]}
        if args[2] == "ready":
            stored["receipt"] = json.loads(Path(args[3]).read_text(encoding="utf-8"))
        elif len(args) > 3:
            stored["reason"] = args[3]
        self._store_reply(correlation, stored)
        if args[2] == "ready":
            self.receipts[correlation] = json.loads(Path(args[3]).read_text(encoding="utf-8"))
        if self.timeout == "after_write":
            self.timeout = ""
            raise timed_out
        return {"correlation": correlation, "kind": args[2]}


def _store(root: Path, worker: str) -> SharedFieldStore:
    store = SharedFieldStore(root)
    if not (root / ".initialized").exists():
        store.initialize(field_id=f"field-{worker}")
        store.register_worker(worker_name=worker, runtime_kind="claude-code", capabilities=[],
                              authority_label="authority:claude-code")
        store.listen_worker(worker)
        store.create_project(project_id=PROJECT, title="Experiments", goal="Relay.", owner="operator")
        store.sync_worker_attendances(worker, [f"work:project:{PROJECT}"])
        (root / ".initialized").write_text("1")
    store.resolve_mail_recipient = lambda project_id, recipient: {
        "worker_name": recipient, "route": "local" if recipient == worker else "remote"}
    return store


def _queued(store: SharedFieldStore) -> list[dict[str, Any]]:
    """Mail the relay would carry: claims every pending row, so each row is returned once."""

    return [row["payload"] for row in store.pull_outbox(relay_id="relay-01", kinds={"mail.route"})]


def _deliver(recipient_store: SharedFieldStore, recipient: str, routed: dict[str, Any], **change: Any) -> dict:
    """The board's delivery of one queued mail: a routed ``mail`` control, materialized and leased."""

    number = next(_controls)
    mail = {key: value for key, value in routed.items() if key != "attachment_files"}
    mail.update(change)
    folder = recipient_store._mail_root(PROJECT, recipient) / "attachments"
    folder.mkdir(parents=True, exist_ok=True)
    descriptors, local = [], {}
    for index, file in enumerate(routed.get("attachment_files") or []):
        data = Path(file["path"]).read_bytes()
        ref = f"pbfile:test/{number}/{index}/{file['filename']}"
        target = folder / f"{number}-{index}-{file['filename']}"
        target.write_bytes(data)
        descriptors.append({"filename": file["filename"], "mime": file["mime"], "size": len(data),
                            "file_ref": ref, "sha256": hashlib.sha256(data).hexdigest()})
        local[ref] = str(target)
    payload = {"mail": mail, "attachments": descriptors}
    recipient_store.materialize_control({
        "ref": f"work:control:20261202T130000Z:command_{number:08d}:experiment",
        "kind": "mail", "subject": mail["subject"], "project_ref": f"work:project:{PROJECT}",
        "recipient": recipient, "sender": mail["sender"], "payload": payload, "payload_hash": content_hash(payload),
        "attachment_local_paths": local,
    })
    [leased] = recipient_store.pull_mail(PROJECT, worker_name=recipient, lease_owner=f"session-{recipient}")
    return leased


def _identity(worker: str) -> SimpleNamespace:
    return SimpleNamespace(worker_name=worker, runtime_session_id=f"session-{worker}")


def _relay(field, program, leased: dict | None = None):
    args = SimpleNamespace(root=str(program.root) if getattr(program, "root", None) else "/runs/r1",
                           message_ref=leased["message_ref"] if leased else "",
                           lease_id=leased["lease"]["lease_id"] if leased else "")
    return cli._worker_experiment_relay(args, path=None, channel=None, field=field, identity=_identity(ME),
                                        project_id=PROJECT, program=program)


def _reply(field, leased: dict, reply: Any, tmp_path: Path):
    file = tmp_path / "reply-file.json"
    file.write_text(json.dumps(reply), encoding="utf-8")
    args = SimpleNamespace(message_ref=leased["message_ref"], lease_id=leased["lease"]["lease_id"],
                           reply_file=str(file))
    return cli._worker_experiment_reply(args, path=None, channel=None, field=field, identity=_identity(OPS),
                                        project_id=PROJECT)


@pytest.fixture
def agents(tmp_path):
    return _store(tmp_path / "me", ME), _store(tmp_path / "ops", OPS)


def _request_at_ops(me, ops, program, **change):
    _relay(me, program)
    [request_mail] = _queued(me)
    return request_mail, _deliver(ops, OPS, request_mail, **change)


def _reply_at_me(me, ops, leased_request, reply, tmp_path, **change):
    _reply(ops, leased_request, reply, tmp_path)
    [reply_mail] = _queued(ops)
    return reply_mail, _deliver(me, ME, reply_mail, **change)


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


# Answering and writing back, through real delivery and leases -----------------------------------------------


def test_a_ready_reply_travels_checked_through_real_delivery_and_is_written_back_once(agents, tmp_path):
    me, ops = agents
    program = FakeExperiment([_request("c-1")])
    request_mail, leased_request = _request_at_ops(me, ops, program)
    # The delivered envelope keeps the sender's payload nested and its source ref beside it.
    assert leased_request["payload"]["source_message_ref"] == request_mail["source_message_ref"]

    answered = _reply(ops, leased_request, {"kind": "ready", "receipt": RECEIPT, "extra": "x"}, tmp_path)
    assert (answered["kind"], answered["correlation"]) == ("ready", "c-1")
    [reply_mail] = _queued(ops)
    assert (reply_mail["kind"], reply_mail["recipient"], reply_mail["correlation_id"]) == ("reply", ME, "c-1")
    assert reply_mail["reply_to"] == leased_request["message_ref"]
    assert reply_mail["payload"] == {relay.REQUEST_REF_FIELD: request_mail["source_message_ref"]}
    [attached] = reply_mail["attachment_files"]
    assert json.loads(Path(attached["path"]).read_text()) == {"kind": "ready", "correlation": "c-1",
                                                               "receipt": RECEIPT}

    leased_reply = _deliver(me, ME, reply_mail)
    assert leased_reply["payload"]["payload"] == {relay.REQUEST_REF_FIELD: request_mail["source_message_ref"]}
    written = _relay(me, program, leased_reply)
    assert (written["pass"], written["state"], written["kind"]) == ("write-back", "written", "ready")
    assert program.receipts["c-1"] == RECEIPT
    again = _relay(me, program, _deliver(me, ME, reply_mail))
    assert again["state"] == "skipped"


@pytest.mark.parametrize(
    ("change", "code"),
    [
        ({"kind": "update"}, "work_relay_experiment_reply_not_a_reply"),
        ({"sender": "claude-code-someone-else"}, "work_relay_experiment_reply_sender_mismatch"),
        ({"payload": {relay.REQUEST_REF_FIELD: "work:mail:another-request"}},
         "work_relay_experiment_reply_request_mismatch"),
        ({"payload": {}}, "work_relay_experiment_reply_request_mismatch"),
        ({"correlation_id": "c-other"}, None),  # no open request: skipped, nothing read or written
    ],
)
def test_a_reply_not_bound_to_the_sent_request_is_refused_before_its_attachment_is_read(agents, tmp_path,
                                                                                        monkeypatch, change, code):
    me, ops = agents
    program = FakeExperiment([_request("c-1")])
    _request_mail, leased_request = _request_at_ops(me, ops, program)
    _reply_mail, leased_reply = _reply_at_me(me, ops, leased_request, {"kind": "ready", "receipt": RECEIPT},
                                             tmp_path, **change)

    def unread(*args, **kwargs):
        raise AssertionError("the attachment was read before the envelope was bound")

    monkeypatch.setattr(me, "read_worker_mail_attachment", unread)
    if code is None:
        assert _relay(me, program, leased_reply)["state"] == "skipped"
    else:
        with pytest.raises(DomainError) as refused:
            _relay(me, program, leased_reply)
        assert refused.value.code == code
        assert "someone-else" not in json.dumps(refused.value.details)
    assert program.replies == {}


@pytest.mark.parametrize("failure", ["refuse", "before_write"])
def test_a_package_failure_is_not_reported_as_a_refusal_and_the_lease_writes_later(agents, tmp_path, failure):
    """codex-app@e-home (0ce763b7) P2: a failed or timed-out package write proves nothing about the reply's content.
    No notice goes to the ops agent, the request stays open, and the same leased reply writes once the package
    works again; a later reply is skipped, so the run keeps the reply it accepted."""

    me, ops = agents
    program = FakeExperiment([_request("c-1")], refuse=1 if failure == "refuse" else 0,
                             timeout="before_write" if failure == "before_write" else "")
    _request_mail, leased_request = _request_at_ops(me, ops, program)
    _first, leased_first = _reply_at_me(me, ops, leased_request, {"kind": "ready", "receipt": RECEIPT}, tmp_path)

    with pytest.raises(DomainError) as failed:
        _relay(me, program, leased_first)
    assert failed.value.code.startswith("work_relay_experiment_program_")
    assert [row for row in _queued(me) if row["kind"] == "reply"] == []  # the ops agent is told nothing
    assert program.replies == {}
    assert _relay(me, program, leased_first)["state"] == "written"  # the same lease, once the package works
    assert program.receipts["c-1"] == RECEIPT
    _later, leased_later = _reply_at_me(me, ops, leased_request, {"kind": "failed", "reason": "later"}, tmp_path)
    assert _relay(me, program, leased_later)["state"] == "skipped"


def test_a_package_that_wrote_before_timing_out_is_reconciled_as_written(agents, tmp_path):
    me, ops = agents
    program = FakeExperiment([_request("c-1")], timeout="after_write", root=tmp_path / "run")
    _request_mail, leased_request = _request_at_ops(me, ops, program)
    _reply_mail, leased_reply = _reply_at_me(me, ops, leased_request, {"kind": "ready", "receipt": RECEIPT}, tmp_path)

    written = _relay(me, program, leased_reply)
    assert (written["state"], written["reconciled"]) == ("written", True)
    assert program.receipts["c-1"] == RECEIPT
    assert [row for row in _queued(me) if row["kind"] == "reply"] == []


def test_an_unreachable_ops_agent_is_refused_for_its_request_and_the_pass_goes_on(tmp_path):
    """P1: a request whose recipient cannot be resolved (a retired or unlinked agent) is reported by its code and
    correlation; the requests after it are still sent."""

    me = _store(tmp_path / "me", ME)
    known = me.resolve_mail_recipient

    def resolve(project_id, recipient):
        if recipient == "claude-code-retired-ops":
            raise DomainError("work_worker_not_found", "The address is not a stable worker name.", status=404)
        return known(project_id, recipient)

    me.resolve_mail_recipient = resolve
    program = FakeExperiment([_request("c-1", to="claude-code-retired-ops"), _request("c-2")])
    result = _relay(me, program)
    assert result["refused"] == [{"code": "work_worker_not_found", "reason": relay.reason_for("work_worker_not_found"),
                                  "correlation": "c-1"}]
    assert [s["correlation"] for s in result["sent"]] == ["c-2"]


def test_a_request_the_board_refused_is_held_back_and_never_takes_the_budget(tmp_path):
    """P1: a refusal releases the key, so without a record the same request would be mailed again on every pass."""

    me = _store(tmp_path / "me", ME)
    program = FakeExperiment([_request("c-1"), _request("c-2")])
    first = _relay(me, program)
    outbox_id = next(s["outbox_id"] for s in first["sent"] if s["correlation"] == "c-1")
    for row in me.pull_outbox(relay_id="relay-01", kinds={"mail.route"}):  # the board refuses c-1, delivers c-2
        me.settle_outbox(row["outbox_id"], relay_id="relay-01",
                         outcome="refused" if row["outbox_id"] == outbox_id else "sent",
                         remote_disposition="refused_by_board")

    again = _relay(me, program)
    assert again["sent"] == [] and again["already_sent"] == ["c-2"]
    assert again["held"] == [{"code": "work_relay_experiment_request_refused_by_board",
                              "reason": relay.reason_for("work_relay_experiment_request_refused_by_board"),
                              "correlation": "c-1"}]
    assert _relay(me, program)["held"] == again["held"]  # still held: one refusal counted, its wait running


def test_the_same_reply_sent_twice_is_one_mail(agents, tmp_path):
    me, ops = agents
    _request_mail, leased_request = _request_at_ops(me, ops, FakeExperiment([_request("c-1")]))
    first = _reply(ops, leased_request, {"kind": "failed", "reason": "capacity: 1 instance in use"}, tmp_path)
    second = _reply(ops, leased_request, {"kind": "failed", "reason": "capacity: 1 instance in use"}, tmp_path)
    assert first["message_ref"] == second["message_ref"]
    assert len(_queued(ops)) == 1


@pytest.mark.parametrize(
    ("receipt", "field_name"),
    [
        ({**RECEIPT, "commits": {"kdcube": ""}}, "receipt.commits"),
        ({**RECEIPT, "commits": {}}, "receipt.commits"),
        ({**RECEIPT, "location": {"env": {"A": "b"}}}, "receipt.location"),
        ({**RECEIPT, "location": {"path": "/srv/kdcube"}}, "receipt.location.path"),
        ({**RECEIPT, "location": {"path": "../outside"}}, "receipt.location.path"),
        ({**RECEIPT, "instance": ""}, "receipt.instance"),
    ],
)
def test_the_ops_agent_cannot_queue_a_receipt_the_package_would_refuse(agents, tmp_path, receipt, field_name):
    me, ops = agents
    _request_mail, leased_request = _request_at_ops(me, ops, FakeExperiment([_request("c-1")]))
    with pytest.raises(DomainError) as refused:
        _reply(ops, leased_request, {"kind": "ready", "receipt": receipt}, tmp_path)
    assert (refused.value.code, refused.value.details["field"]) == ("work_relay_experiment_reply_invalid",
                                                                    field_name)
    assert _queued(ops) == []
    ok = _reply(ops, leased_request, {"kind": "ready", "receipt": {**RECEIPT, "location": {"path": "kd/one"}}},
                tmp_path)
    assert ok["kind"] == "ready"


def test_the_ops_agent_cannot_queue_a_reply_naming_a_secret(agents, tmp_path, caplog):
    me, ops = agents
    _request_mail, leased_request = _request_at_ops(me, ops, FakeExperiment([_request("c-1")]))
    receipt = {**RECEIPT, "location": {"url": f"https://admin:{SECRET}@build-1/"}}

    with caplog.at_level(logging.DEBUG), pytest.raises(DomainError) as refused:
        _reply(ops, leased_request, {"kind": "ready", "receipt": receipt}, tmp_path)
    assert (refused.value.code, refused.value.details["fields"]) == (relay.SECRET_CODE, ["receipt.location.url"])
    assert SECRET not in str(refused.value) + json.dumps(refused.value.details) + caplog.text
    assert _queued(ops) == []


@pytest.mark.parametrize(
    ("change", "field_name"),
    [({"kind": "update"}, "kind"), ({"correlation_id": "c-9"}, "correlation")],
)
def test_the_ops_agent_answers_only_a_request_mail_on_its_own_correlation(agents, tmp_path, change, field_name):
    me, ops = agents
    _request_mail, leased_request = _request_at_ops(me, ops, FakeExperiment([_request("c-1")]), **change)
    with pytest.raises(DomainError) as refused:
        _reply(ops, leased_request, {"kind": "failed", "reason": "no room"}, tmp_path)
    assert (refused.value.code, refused.value.details["field"]) == ("work_relay_experiment_request_invalid",
                                                                    field_name)
    assert _queued(ops) == []


def test_the_ops_agent_answers_only_a_request_addressed_to_it(agents, tmp_path):
    me, ops = agents
    program = FakeExperiment([_request("c-1", to="claude-code-other-ops")])
    _relay(me, program)
    [request_mail] = _queued(me)
    leased = _deliver(ops, OPS, {**request_mail, "recipient": OPS})
    with pytest.raises(DomainError) as refused:
        _reply(ops, leased, {"kind": "failed", "reason": "no room"}, tmp_path)
    assert refused.value.details["field"] == "to"
    assert _queued(ops) == []


def test_a_secret_that_bypasses_the_reply_command_is_refused_and_its_sender_told_the_paths_once(agents, tmp_path,
                                                                                                caplog):
    me, ops = agents
    program = FakeExperiment([_request("c-1")])
    _request_mail, leased_request = _request_at_ops(me, ops, program)
    _reply(ops, leased_request, {"kind": "ready", "receipt": RECEIPT}, tmp_path)
    [reply_mail] = _queued(ops)
    forged_file = tmp_path / "ready-c-1.json"
    forged_file.write_text(json.dumps({"kind": "ready", "receipt": {**RECEIPT, "admin_password": SECRET}}))
    forged = {**reply_mail, "attachment_files": [{**reply_mail["attachment_files"][0], "path": str(forged_file)}]}
    leased = _deliver(me, ME, forged)

    for _attempt in range(2):
        with caplog.at_level(logging.DEBUG), pytest.raises(DomainError) as refused:
            _relay(me, program, leased)
        assert refused.value.code == relay.SECRET_CODE
        assert refused.value.details["fields"] == ["receipt.admin_password"]
    told = [row for row in _queued(me) if row["kind"] == "reply"]
    assert len(told) == 1  # one notice per reply mail, keyed by the whole mail ref
    assert (told[0]["recipient"], told[0]["reply_to"]) == (OPS, leased["message_ref"])
    assert "receipt.admin_password" in told[0]["body"]
    assert SECRET not in json.dumps(told) + json.dumps(refused.value.details) + caplog.text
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


def _program(tmp_path, monkeypatch, script_body: str):
    from project_board.client import knowledge_install

    script = tmp_path / "experiment"
    script.write_text("#!/bin/sh\n" + script_body)
    script.chmod(0o755)
    monkeypatch.setattr(knowledge_install, "resolve", lambda: SimpleNamespace(
        experiment=str(script), package_root="/pkg"))
    return cli._experiment_program("/runs/r1", ME)


def test_the_program_runs_the_installed_experiment_and_never_reports_its_output(tmp_path, monkeypatch):
    run = _program(tmp_path, monkeypatch, "printf '{\"argv\": \"%s\"}' \"$*\"\n"
                   f"[ \"$7\" = boom ] && echo 'postgres://u:{SECRET}@db' >&2 && exit 3\nexit 0\n")
    assert run(["provisions"]) == {"argv": f"--root /runs/r1 --package-root /pkg --by {ME} provisions"}
    with pytest.raises(DomainError) as failed:
        run(["boom"])
    assert failed.value.code == "work_relay_experiment_program_failed"
    assert failed.value.details == {"command": "boom", "exit_status": 3}
    assert SECRET not in str(failed.value)


def test_a_program_timeout_is_a_fixed_error_without_its_arguments_or_output(tmp_path, monkeypatch):
    run = _program(tmp_path, monkeypatch, f"echo 'postgres://u:{SECRET}@db' >&2\nsleep 5\n")
    monkeypatch.setattr(cli, "EXPERIMENT_PROGRAM_TIMEOUT_SECONDS", 0.2)
    reason = f"a free-text reason that mentions {SECRET}"
    with pytest.raises(DomainError) as failed:
        run(["provision", "c-1", "failed", reason])
    assert failed.value.code == "work_relay_experiment_program_timeout"
    assert failed.value.details == {"command": "provision", "timeout_seconds": 0.2}
    text = str(failed.value) + json.dumps(failed.value.details) + repr(failed.value.__cause__)
    assert SECRET not in text and "free-text" not in text
    assert failed.value.__suppress_context__ is True


def test_both_commands_are_registered():
    parser = cli.build_parser()
    relay_args = parser.parse_args(["worker", "experiment-relay", "--project-ref", f"work:project:{PROJECT}",
                                    "--root", "/tmp/run"])
    assert relay_args.worker_command == "experiment-relay" and relay_args.message_ref == ""
    reply_args = parser.parse_args(["worker", "experiment-reply", "--project-ref", f"work:project:{PROJECT}",
                                    "--message-ref", "work:mail:x", "--lease-id", "l", "--reply-file", "r.json"])
    assert reply_args.worker_command == "experiment-reply"


def test_subprocess_is_the_module_the_cli_runs():
    assert cli.subprocess is subprocess


def test_another_reply_that_won_first_is_reported_as_already_answered_never_as_written(agents, tmp_path):
    """codex-app@e-home (c541be81) P2: the request leaving the open list proves nothing; the package's stored
    reply decides. Another valid reply landed between binding and this write-back."""

    me, ops = agents
    program = FakeExperiment([_request("c-1")], root=tmp_path / "run",
                             winner={"kind": "failed", "reason": "capacity: 1 instance in use"})
    _request_mail, leased_request = _request_at_ops(me, ops, program)
    _reply_mail, leased_reply = _reply_at_me(me, ops, leased_request, {"kind": "ready", "receipt": RECEIPT}, tmp_path)

    outcome = _relay(me, program, leased_reply)
    assert (outcome["state"], outcome["reconciled"], outcome["stored_kind"]) == ("already_answered", True, "failed")
    assert [row for row in _queued(me) if row["kind"] == "reply"] == []


def test_the_refusal_hold_is_kept_per_sender_and_survives_concurrent_updates(tmp_path):
    """P1: several agents share a host's field, and two running the same plan make the same correlations."""

    import threading

    me = _store(tmp_path / "me", ME)
    a, b = cli._ExperimentSends(me, PROJECT, ME), cli._ExperimentSends(me, PROJECT, "claude-code-other")
    a.record("exp-provision-c-1", "outbox_a")
    b.record("exp-provision-c-1", "outbox_b")
    assert a._load()["exp-provision-c-1"]["outbox_id"] == "outbox_a"
    assert b._load()["exp-provision-c-1"]["outbox_id"] == "outbox_b"

    def write(prefix):
        for n in range(15):
            a.record(f"exp-provision-{prefix}-{n}", f"outbox_{prefix}_{n}")

    threads = [threading.Thread(target=write, args=(p,)) for p in ("x", "y", "z")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert len(a._load()) == 1 + 45  # no update lost


@pytest.mark.parametrize("evidence", ["other_plan", "wrong_schema", "invalid_kind", "symlink"])
def test_unusable_reply_evidence_keeps_the_original_failure(agents, tmp_path, evidence):
    """codex-app@e-home (a8dba735) P1: only the exact scoped, valid record is proof; anything else leaves the
    original sanitized failure, with no notice."""

    me, ops = agents
    root = tmp_path / "run"
    program = FakeExperiment([_request("c-1")], root=None, timeout="before_write")
    program.root = root  # the write-back reads here; the fake itself stores nothing
    _request_mail, leased_request = _request_at_ops(me, ops, program)
    _reply_mail, leased_reply = _reply_at_me(me, ops, leased_request, {"kind": "ready", "receipt": RECEIPT}, tmp_path)
    record = {"schema": "project-mgmt.provision-reply/v1", "correlation": "c-1", "kind": "ready", "receipt": RECEIPT}
    scoped = root / "asks" / "headings" / "provision"
    if evidence == "other_plan":
        target = root / "asks" / "another-plan" / "provision" / "c-1.reply.json"
    else:
        target = scoped / "c-1.reply.json"
        record = {**record, "schema": "something-else"} if evidence == "wrong_schema" else record
        record = {**record, "kind": "released"} if evidence == "invalid_kind" else record
    target.parent.mkdir(parents=True, exist_ok=True)
    if evidence == "symlink":  # a symlinked folder on the way: the package store refuses any symlink part
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        (elsewhere / "c-1.reply.json").write_text(json.dumps(record))
        target.parent.rmdir()
        target.parent.symlink_to(elsewhere, target_is_directory=True)
    else:
        target.write_text(json.dumps(record))

    with pytest.raises(DomainError) as failed:
        _relay(me, program, leased_reply)
    assert failed.value.code == "work_relay_experiment_program_timeout"
    assert [row for row in _queued(me) if row["kind"] == "reply"] == []


def test_an_oversized_or_non_regular_reply_record_is_no_proof(agents, tmp_path):
    """codex-app@e-home (3e4b74e7) P2: the read is bounded on the opened handle, and only a regular file counts."""

    root = tmp_path / "run"
    folder = root / "asks" / "headings" / "provision"
    folder.mkdir(parents=True)
    request = _request("c-1")
    record = {"schema": "project-mgmt.provision-reply/v1", "correlation": "c-1", "kind": "ready", "receipt": RECEIPT}
    (folder / "c-1.reply.json").write_text(json.dumps({**record, "padding": "x" * (1024 * 1024)}))
    assert cli._stored_ops_reply(str(root), request) is None  # over 1 MiB
    (folder / "c-1.reply.json").unlink()
    (folder / "c-1.reply.json").mkdir()  # not a regular file
    assert cli._stored_ops_reply(str(root), request) is None
    (folder / "c-1.reply.json").rmdir()
    import os
    import threading

    fifo = folder / "c-1.reply.json"
    os.mkfifo(fifo)  # a named pipe: opening it must not wait for a writer
    found = {}
    reader = threading.Thread(target=lambda: found.setdefault("value", cli._stored_ops_reply(str(root), request)),
                              daemon=True)
    reader.start()
    try:
        reader.join(timeout=5)
        assert not reader.is_alive() and found["value"] is None
    finally:
        if reader.is_alive():  # a regression: release the blocked open so the test process can finish
            try:
                os.close(os.open(fifo, os.O_WRONLY | os.O_NONBLOCK))
            except OSError:
                pass
            reader.join(timeout=5)
    (folder / "c-1.reply.json").unlink()
    (folder / "c-1.reply.json").write_text(json.dumps(record))
    assert cli._stored_ops_reply(str(root), request)["kind"] == "ready"



# The diagnostic contract: every per-request decision of a send pass, and every write-back outcome, logs its code,
# step, safe ids and a fixed reason, and the visible answer carries the same code and reason.
def _decision_lines(caplog, prefix):
    return [record.getMessage() for record in caplog.records if record.getMessage().startswith(prefix)]


def test_each_send_pass_refusal_and_hold_is_logged_with_the_code_and_reason_the_answer_shows(tmp_path, caplog):
    me = _store(tmp_path / "me", ME)
    known = me.resolve_mail_recipient

    def resolve(project_id, recipient):
        if recipient == "claude-code-retired-ops":
            raise DomainError("work_worker_not_found", "The address is not a stable worker name.", status=404)
        return known(project_id, recipient)

    me.resolve_mail_recipient = resolve
    invalid = _request("c-bad")
    invalid.pop("kind")
    secret = _request("c-secret", password=SECRET)
    program = FakeExperiment([invalid, secret, _request("c-gone", to="claude-code-retired-ops"), _request("c-ok")])
    with caplog.at_level(logging.INFO, logger=relay.__name__):
        result = _relay(me, program)
    lines = _decision_lines(caplog, "experiment request ")
    for entry in result["refused"]:
        assert entry["reason"] == relay.reason_for(entry["code"]) and entry["reason"]
        [line] = [line for line in lines if f"correlation={entry['correlation']}" in line]
        assert line.startswith("experiment request refused ")
        assert f"code={entry['code']} step=experiment.send project={PROJECT} worker={ME} " in line
        assert line.endswith(f'reason="{entry["reason"]}"')
    assert {e["code"] for e in result["refused"]} == {
        "work_relay_experiment_request_invalid", relay.SECRET_CODE, "work_worker_not_found"}
    assert SECRET not in caplog.text and "password" not in caplog.text

    for row in me.pull_outbox(relay_id="relay-01", kinds={"mail.route"}):  # the board refuses c-ok
        me.settle_outbox(row["outbox_id"], relay_id="relay-01", outcome="refused", remote_disposition="refused_by_board")
    caplog.clear()
    with caplog.at_level(logging.INFO, logger=relay.__name__):
        again = _relay(me, program)
    [held] = again["held"]
    assert held["reason"] == relay.reason_for(held["code"])
    assert (f"experiment request held code={held['code']} step=experiment.send project={PROJECT} worker={ME} "
            f'correlation=c-ok reason="{held["reason"]}"') in _decision_lines(caplog, "experiment request held ")


def test_each_write_back_outcome_is_logged_with_the_code_the_answer_shows(agents, tmp_path, caplog):
    me, ops = agents
    program = FakeExperiment([_request("c-1")], timeout="after_write", root=tmp_path / "run")
    _request_mail, leased_request = _request_at_ops(me, ops, program)
    _reply_mail, leased_reply = _reply_at_me(me, ops, leased_request, {"kind": "ready", "receipt": RECEIPT}, tmp_path)
    with caplog.at_level(logging.INFO, logger=cli.__name__):
        reconciled = _relay(me, program, leased_reply)
    assert reconciled["code"] == "work_relay_experiment_reply_reconciled_written" and reconciled["reason"]
    [line] = _decision_lines(caplog, "experiment write-back reconciled ")
    assert (f"code={reconciled['code']} step=experiment.write_back.reconcile project={PROJECT} worker={ME} "
            f"message={leased_reply['message_ref']} correlation=c-1 reason=\"{reconciled['reason']}\"") in line

    _later, leased_later = _reply_at_me(me, ops, leased_request, {"kind": "failed", "reason": "later"}, tmp_path)
    caplog.clear()
    with caplog.at_level(logging.INFO, logger=cli.__name__):
        skipped = _relay(me, program, leased_later)
    assert (skipped["state"], skipped["code"]) == ("skipped", "work_relay_experiment_reply_without_open_request")
    [line] = _decision_lines(caplog, "experiment write-back skipped ")
    assert f"code={skipped['code']} step=experiment.write_back project={PROJECT} worker={ME} " in line
    assert line.endswith(f'reason="{skipped["reason"]}"')
    assert json.dumps(RECEIPT["commits"]) not in caplog.text and "kdcube-7" not in caplog.text


def test_a_package_failure_left_for_a_later_try_is_logged_with_its_code(agents, tmp_path, caplog):
    me, ops = agents
    program = FakeExperiment([_request("c-1")], refuse=1)
    _request_mail, leased_request = _request_at_ops(me, ops, program)
    _first, leased = _reply_at_me(me, ops, leased_request, {"kind": "ready", "receipt": RECEIPT}, tmp_path)
    with caplog.at_level(logging.INFO, logger=cli.__name__), pytest.raises(DomainError) as failed:
        _relay(me, program, leased)
    [line] = _decision_lines(caplog, "experiment write-back left for a later try ")
    assert (f"code={failed.value.code} step=experiment.write_back.reconcile project={PROJECT} worker={ME} "
            f"message={leased['message_ref']} correlation=c-1") in line
    caplog.clear()
    with caplog.at_level(logging.INFO, logger=cli.__name__):
        written = _relay(me, program, leased)
    assert (written["state"], written["code"]) == ("written", "work_relay_experiment_reply_written")
    [line] = _decision_lines(caplog, "experiment write-back written ")
    assert f"code={written['code']} " in line and line.endswith(f'reason="{written["reason"]}"')



def _relay_with_host_log(field, program, leased, config: Path):
    args = SimpleNamespace(root=str(program.root) if getattr(program, "root", None) else "/runs/r1",
                           message_ref=leased["message_ref"] if leased else "",
                           lease_id=leased["lease"]["lease_id"] if leased else "")
    return cli._worker_experiment_relay(args, path=str(config), channel=None, field=field, identity=_identity(ME),
                                        project_id=PROJECT, program=program)


def test_the_command_itself_logs_every_decision_to_its_host_log_whatever_the_caller_configured(agents, tmp_path,
                                                                                              monkeypatch):
    """The worker CLI attaches its own bounded log beside the host config; nothing here raises a logging level.
    Refusals raised before a write-back decision (the sender binding, a malformed attachment) are logged too."""

    logging.getLogger().setLevel(logging.WARNING)
    for name in (cli.__name__, relay.__name__):
        monkeypatch.setattr(logging.getLogger(name), "level", logging.NOTSET)
    config = tmp_path / "host" / "config.toml"
    log_file = tmp_path / "host" / "logs" / cli.EXPERIMENT_RELAY_LOG_FILENAME
    me, ops = agents
    program = FakeExperiment([_request("c-1"), _request("c-secret", env={"API_TOKEN": SECRET})])
    sent = _relay_with_host_log(me, program, None, config)
    [secret] = sent["refused"]
    text = log_file.read_text(encoding="utf-8")
    assert (f"experiment request refused code={relay.SECRET_CODE} step=experiment.send project={PROJECT} worker={ME} "
            f'correlation=c-secret reason="{secret["reason"]}"') in text
    assert SECRET not in text

    _request_mail, leased_request = _request_at_ops(me, ops, program)
    reply_mail, leased_bad = _reply_at_me(me, ops, leased_request, {"kind": "ready", "receipt": RECEIPT}, tmp_path,
                                          sender="claude-code-someone-else")
    with pytest.raises(DomainError) as mismatch:
        _relay_with_host_log(me, program, leased_bad, config)
    text = log_file.read_text(encoding="utf-8")
    assert (f"experiment write-back refused code={mismatch.value.code} step=experiment.write_back project={PROJECT} "
            f'worker={ME} message={leased_bad["message_ref"]} reason="{mismatch.value}"') in text
    assert "claude-code-someone-else" not in text

    leased_reply = _deliver(me, ME, reply_mail)  # the same reply, now from its real sender
    not_json = tmp_path / "not-json.json"
    not_json.write_text("{ not json", encoding="utf-8")
    real_read = me.read_worker_mail_attachment
    monkeypatch.setattr(me, "read_worker_mail_attachment",
                        lambda *a, **k: {**real_read(*a, **k), "attachment": {"local_path": str(not_json)}})
    with pytest.raises(DomainError) as malformed:
        _relay_with_host_log(me, program, leased_reply, config)
    assert malformed.value.code == "work_relay_experiment_reply_invalid"
    text = log_file.read_text(encoding="utf-8")
    assert (f"experiment write-back refused code=work_relay_experiment_reply_invalid step=experiment.write_back "
            f'project={PROJECT} worker={ME} message={leased_reply["message_ref"]} reason="The attached reply is not '
            'JSON."') in text

    monkeypatch.setattr(me, "read_worker_mail_attachment", real_read)
    written = _relay_with_host_log(me, program, leased_reply, config)
    text = log_file.read_text(encoding="utf-8")
    assert (f"experiment write-back written code={written['code']} step=experiment.write_back project={PROJECT} "
            f'worker={ME} message={leased_reply["message_ref"]} correlation=c-1 reason="{written["reason"]}"') in text
    assert "kdcube-7" not in text and json.dumps(RECEIPT["commits"]) not in text
    assert logging.getLogger(cli.__name__).handlers == []  # the command detached its log



@pytest.mark.parametrize("bad_ref", ["work:mail:x\nforged line code=fake", "not-a-ref token=abc", "work:mail:" + "a" * 400])
def test_a_malformed_message_ref_is_logged_as_a_placeholder_before_the_lease_resolves(tmp_path, bad_ref):
    """The early-refusal line names only safe ids: a --message-ref the board never issued is not echoed."""

    config = tmp_path / "host" / "config.toml"
    log_file = tmp_path / "host" / "logs" / cli.EXPERIMENT_RELAY_LOG_FILENAME
    me = _store(tmp_path / "me", ME)
    args = SimpleNamespace(root="/runs/r1", message_ref=bad_ref, lease_id="lease_0123")
    with pytest.raises(DomainError):
        cli._worker_experiment_relay(args, path=str(config), channel=None, field=me, identity=_identity(ME),
                                     project_id=PROJECT, program=FakeExperiment([_request("c-1")]))
    text = log_file.read_text(encoding="utf-8")
    assert "experiment write-back refused code=" in text and " message=(invalid) " in text
    assert bad_ref not in text and "forged line" not in text and "token=abc" not in text
    assert len(text.strip().splitlines()) == 1
