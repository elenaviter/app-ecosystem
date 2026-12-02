"""W1067 PR (b): an experiment's requests to ops agents go as board mail; their replies are written back once.

Design note point 3 and amendment 1 (GO by claude-ops@spark1): PROVISION, EXTEND and RELEASE go as ``request`` with
the request's correlation and its JSON attached; the idempotency key ``exp-<verb>-<correlation>`` makes a second pass,
or one after a restart, replay the first send; a reply is written back once; a request or reply that names a secret
(a secret-named field, or a URL carrying a password) is refused with ``work_relay_experiment_secret_in_receipt``,
naming the field and never its value.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Sequence

import pytest

from project_board.client import cli
from project_board.client import experiment_relay as relay
from project_board.client.store import SharedFieldStore
from project_board.contract.errors import DomainError

PROJECT = "experiments-demo-0a1b2c3d"
WORKER = "claude-code-experimenter"
OPS = "claude-code-ops"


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
            return {"provisions": [r for r in self.requests if r["correlation"] not in self.replies]}
        assert args[0] == "provision"
        correlation = args[1]
        if correlation in self.replies:
            raise AssertionError(f"{correlation} answered twice")
        self.replies[correlation] = list(args[2:])
        if args[2] == "ready":
            self.receipts[correlation] = json.loads(Path(args[3]).read_text(encoding="utf-8"))
        return {"correlation": correlation, "kind": args[2]}


@pytest.fixture
def field(tmp_path: Path) -> SharedFieldStore:
    return _store(tmp_path)


def _store(tmp_path: Path) -> SharedFieldStore:
    store = SharedFieldStore(tmp_path / "shared-field")
    if not (tmp_path / "shared-field" / ".initialized").exists():
        store.initialize(field_id="test-field")
        store.register_worker(worker_name=WORKER, runtime_kind="claude-code", capabilities=[],
                              authority_label="authority:claude-code")
        store.create_project(project_id=PROJECT, title="Experiments", goal="Relay.", owner="operator")
        (tmp_path / "shared-field" / ".initialized").write_text("1")
    store.resolve_mail_recipient = lambda project_id, recipient: {"worker_name": recipient, "route": "remote"}
    return store


def _args(root: Path, **extra: Any) -> SimpleNamespace:
    return SimpleNamespace(root=str(root), message_ref=extra.get("message_ref", ""),
                           lease_id=extra.get("lease_id", ""))


def _relay(field, program, tmp_path, **extra):
    identity = SimpleNamespace(worker_name=WORKER, runtime_session_id="session-1")
    return cli._worker_experiment_relay(_args(tmp_path / "run", **extra), path=None, channel=None, field=field,
                                        identity=identity, project_id=PROJECT, program=program)


def _queued(field: SharedFieldStore) -> list[dict[str, Any]]:
    return field.pull_outbox(relay_id="relay-01", kinds={"mail.route"})


def test_each_open_request_is_mailed_once_across_passes_and_a_restart(field, tmp_path):
    program = FakeExperiment([_request("c-1"), _request("c-2", kind="release")])

    first = _relay(field, program, tmp_path)
    assert [(s["correlation"], s["idempotency_key"]) for s in first["sent"]] == [
        ("c-1", "exp-provision-c-1"), ("c-2", "exp-release-c-2")]
    _relay(field, program, tmp_path)  # a second pass
    _relay(_store(tmp_path), program, tmp_path)  # a pass after the relay restarted: a new store on the same root

    rows = _queued(field)
    assert len(rows) == 2
    by_correlation = {row["payload"]["correlation_id"]: row["payload"] for row in rows}
    provision = by_correlation["c-1"]
    assert provision["kind"] == "request" and provision["recipient"] == OPS
    assert provision["subject"] == "PROVISION headings/candidate"
    assert by_correlation["c-2"]["subject"] == "RELEASE headings/candidate kdcube-7"
    [attached] = provision["attachment_files"]
    assert attached["filename"] == "provision-c-1.json"


def test_a_request_naming_a_secret_is_refused_by_field_and_never_sent(field, tmp_path):
    leaky = _request("c-3", refs={"kdcube": "main"}, env={"API_TOKEN": "abc", "db_url": "postgres://u:hunter2@db/x"})
    result = _relay(field, FakeExperiment([leaky]), tmp_path)

    assert result["sent"] == []
    [refusal] = result["refused"]
    assert refusal["code"] == "work_relay_experiment_secret_in_receipt"
    assert refusal["fields"] == ["env.API_TOKEN", "env.db_url"]
    assert "hunter2" not in json.dumps(result) and "abc" not in json.dumps(result)
    assert _queued(field) == []


def test_secret_fields_allows_references_and_flags_values():
    receipt = {"instance": "kdcube-7", "location": {"url": "https://user@build-1:8443/", "secret_file": "~/.kd/env",
               "secret_names": ["OPENAI_API_KEY"]}, "commits": {"kdcube": "a" * 40}}
    assert relay.secret_fields(receipt) == []
    assert relay.secret_fields({"location": {"password": "x"}}) == ["location.password"]
    assert relay.secret_fields({"access": [{"admin_password": "x"}, {"bearer": "x"}]}) == [
        "access.0.admin_password", "access.1.bearer"]
    assert relay.secret_fields({"url": "redis://:pw@cache:6379/0"}) == ["url"]
    # a credential URL inside a longer value, and the key names a bare "_key" suffix would over-match (review R2)
    assert relay.secret_fields({"cmd": "psql postgres://u:p@h/db -c 'select 1'"}) == ["cmd"]
    assert relay.secret_fields({"api_key": "x", "apikey": "x", "access_key": "x", "secret_key": "x",
                                "private_key": "x", "idempotency_key": "exp-provision-c-1"}) == [
        "api_key", "apikey", "access_key", "secret_key", "private_key"]


def test_a_ready_reply_is_written_back_once_with_its_receipt():
    program = FakeExperiment([_request("c-1")])
    receipt = {"instance": "kdcube-7", "commits": {"kdcube": "b" * 40}, "location": {"url": "http://build-1:5173"}}
    written = {}

    def write_receipt(value):
        path = Path(written.setdefault("dir", __import__("tempfile").mkdtemp())) / "receipt.json"
        path.write_text(json.dumps(value), encoding="utf-8")
        return str(path)

    result = relay.write_back(program, {"kind": "ready", "correlation": "c-1", "receipt": receipt},
                              sender=OPS.upper(), correlation="c-1", write_receipt=write_receipt)
    assert result["state"] == "written" and program.receipts["c-1"] == receipt
    again = relay.write_back(program, {"kind": "ready", "receipt": receipt}, sender=OPS, correlation="c-1",
                             write_receipt=write_receipt)
    assert again["state"] == "skipped"


@pytest.mark.parametrize(
    ("reply", "code"),
    [
        ({"kind": "released"}, "work_relay_experiment_reply_kind_invalid"),
        ({"kind": "ready", "receipt": {"instance": "i"}, "_sender": "claude-code-someone-else"},
         "work_relay_experiment_reply_sender_mismatch"),
        ({"kind": "ready", "receipt": {"instance": "i"}, "_sender": ""},
         "work_relay_experiment_reply_sender_mismatch"),
        ({"kind": "failed"}, "work_relay_experiment_reply_invalid"),
        ({"kind": "ready", "correlation": "c-9"}, "work_relay_experiment_reply_correlation_mismatch"),
        ({"kind": "ready", "receipt": {"instance": "i", "location": {"password": "x"}}},
         "work_relay_experiment_secret_in_receipt"),
    ],
)
def test_a_wrong_reply_is_refused_and_nothing_is_written(reply, code):
    program = FakeExperiment([_request("c-1")])
    reply = dict(reply)
    sender = reply.pop("_sender", OPS)
    with pytest.raises(DomainError) as refused:
        relay.write_back(program, reply, sender=sender, correlation="c-1", write_receipt=lambda value: "unused")
    assert refused.value.code == code
    assert program.replies == {}
    if code == relay.SECRET_CODE:
        assert refused.value.details["fields"] == ["receipt.location.password"]


def test_the_cli_writes_a_leased_reply_back_from_its_json_attachment(tmp_path):
    program = FakeExperiment([_request("c-1", kind="release")])
    attachment = tmp_path / "reply.json"
    attachment.write_text(json.dumps({"kind": "kept", "reason": "a second run uses it"}), encoding="utf-8")

    class Field:
        def read_worker_mail_lease(self, project_id, **kwargs):
            return {"correlation_id": "c-1", "sender": OPS,
                    "attachments": [{"filename": "reply.json", "file_ref": "f-1"}]}

        def read_worker_mail_attachment(self, project_id, **kwargs):
            assert kwargs["file_ref"] == "f-1"
            return {"attachment": {"local_path": str(attachment)}}

    result = _relay(Field(), program, tmp_path, message_ref="work:mail:x", lease_id="lease-1")
    assert (result["pass"], result["state"], result["kind"]) == ("write-back", "written", "kept")
    assert program.replies == {"c-1": ["kept", "a second run uses it"]}


def test_the_command_is_registered():
    parsed = cli.build_parser().parse_args(
        ["worker", "experiment-relay", "--project-ref", f"work:project:{PROJECT}", "--root", "/tmp/run"])
    assert parsed.worker_command == "experiment-relay" and parsed.message_ref == ""


def test_a_leased_reply_naming_a_secret_is_refused_and_its_sender_told_the_paths(tmp_path):
    program = FakeExperiment([_request("c-1")])
    attachment = tmp_path / "reply.json"
    attachment.write_text(json.dumps({"kind": "ready", "receipt": {
        "instance": "kdcube-7", "location": {"url": "https://admin:s3cret@build-1/"}}}), encoding="utf-8")
    sent = []

    class Field:
        def read_worker_mail_lease(self, project_id, **kwargs):
            return {"correlation_id": "c-1", "sender": OPS,
                    "attachments": [{"filename": "reply.json", "file_ref": "f-1"}]}

        def read_worker_mail_attachment(self, project_id, **kwargs):
            return {"attachment": {"local_path": str(attachment)}}

        def enqueue_remote_mail(self, project_id, **kwargs):
            sent.append(kwargs)
            return {"message_ref": "work:mail:told"}

    with pytest.raises(DomainError) as refused:
        _relay(Field(), program, tmp_path, message_ref="work:mail:20261202T1:mail_1:ready", lease_id="lease-1")
    assert refused.value.code == relay.SECRET_CODE
    assert refused.value.details == {"correlation": "c-1", "fields": ["receipt.location.url"], "told": "work:mail:told"}
    [told] = sent
    assert (told["recipient"], told["kind"], told["reply_to"]) == (OPS, "reply", "work:mail:20261202T1:mail_1:ready")
    assert "receipt.location.url" in told["body"] and "s3cret" not in json.dumps(told)
    assert program.replies == {}


def test_the_program_runs_the_installed_experiment_on_the_run_root(tmp_path, monkeypatch):
    from project_board.client import knowledge_install

    script = tmp_path / "experiment"
    script.write_text("#!/bin/sh\nprintf '{\"argv\": \"%s\"}' \"$*\"\n[ \"$7\" = boom ] && echo 'no open request c-x' >&2 && exit 1\nexit 0\n")
    script.chmod(0o755)
    monkeypatch.setattr(knowledge_install, "resolve", lambda: SimpleNamespace(
        experiment=str(script), package_root="/pkg"))
    run = cli._experiment_program("/runs/r1", WORKER)
    assert run(["provisions"]) == {"argv": f"--root /runs/r1 --package-root /pkg --by {WORKER} provisions"}
    with pytest.raises(DomainError) as failed:
        run(["boom"])
    assert failed.value.code == "work_relay_experiment_program_failed"
    assert "no open request c-x" in str(failed.value)
