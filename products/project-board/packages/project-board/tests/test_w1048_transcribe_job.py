"""``pb worker transcribe-job`` and the host transcriber setting (W1048).

A host whose operator set ``--transcriber-command`` offers the "transcriber"
capability. Its worker drains the project's voice jobs: claim, run the
command on the speech.job.v1 job (stdin), attach the speech.job-outcome.v1
outcome. The job's signed audio link never appears in output or errors.
"""

from __future__ import annotations

import json
import os
import stat
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from project_board.client import cli, transcribe_job
from project_board.contract.errors import DomainError

SIGNED = "https://files.example/audio/abc.ogg?X-Signature=s3cr3t-token"


def _job(job_id: str = "job-1") -> dict:
    return {"schema": "speech.job.v1", "id": job_id, "audio": {"url": SIGNED, "sha256": "a" * 64}}


def _transcriber(tmp_path: Path, body: str) -> str:
    """A fake transcriber program: Python reading the job on stdin."""

    script = tmp_path / "fake-transcriber"
    script.write_text(f"#!{sys.executable}\nimport json, sys\nassert sys.argv[1:] == ['transcribe-job', '-']\njob = json.load(sys.stdin)\n{body}\n")
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return str(script)


class Board:
    """Stub claim/attach: hands out the queued jobs, records what was attached."""

    def __init__(self, jobs: list[dict]):
        self.jobs = list(jobs)
        self.attached: list[tuple[str, str, dict]] = []

    def claim(self) -> dict:
        if not self.jobs:
            return {"claimed": False}
        job = self.jobs.pop(0)
        return {"result": {"claimed": True, "job": job, "lease_id": f"lease-{job['id']}", "attempt": 1}}

    def attach(self, job_id: str, lease_id: str, outcome: dict) -> dict:
        self.attached.append((job_id, lease_id, outcome))
        return {"state": "applied"}


def test_drains_every_job_and_attaches_each_outcome(tmp_path):
    command = _transcriber(tmp_path, (
        "print(json.dumps({'schema': 'speech.job-outcome.v1', 'job_id': job['id'], 'state': 'transcribed',"
        " 'transcript': {'text': 'please reload the board'}}))"
    ))
    board = Board([_job("job-1"), _job("job-2")])
    summary = transcribe_job.drain(command=command, claim=board.claim, attach=board.attach)

    assert summary["stopped"] == "no_more_jobs" and summary["count"] == 2
    assert [a[0] for a in board.attached] == ["job-1", "job-2"]
    assert board.attached[0][1] == "lease-job-1"
    assert board.attached[0][2]["transcript"]["text"] == "please reload the board"
    assert SIGNED not in json.dumps(summary) and "s3cr3t" not in json.dumps(summary)


def test_a_crashed_command_is_attached_as_failed_without_the_signed_link(tmp_path):
    command = _transcriber(tmp_path, f"sys.stderr.write('fetch failed: {SIGNED}'); sys.exit(3)")
    board = Board([_job()])
    summary = transcribe_job.drain(command=command, claim=board.claim, attach=board.attach)

    (_job_id, _lease, outcome), = board.attached
    assert outcome["state"] == "failed" and outcome["schema"] == "speech.job-outcome.v1"
    assert "exited 3" in outcome["error"]
    assert "s3cr3t" not in outcome["error"] and "/audio/" not in outcome["error"]
    assert "https://files.example/" in outcome["error"]
    assert summary["jobs"][0]["state"] == "failed"


def test_an_outcome_for_another_job_or_garbage_is_failed(tmp_path):
    other = _transcriber(tmp_path, (
        "print(json.dumps({'schema': 'speech.job-outcome.v1', 'job_id': 'not-mine', 'state': 'transcribed'}))"
    ))
    board = Board([_job()])
    transcribe_job.drain(command=other, claim=board.claim, attach=board.attach)
    assert board.attached[0][2]["state"] == "failed" and "another job" in board.attached[0][2]["error"]

    garbage_dir = tmp_path / "g"
    garbage_dir.mkdir()
    garbage = _transcriber(garbage_dir, "print('not json')")
    board = Board([_job()])
    transcribe_job.drain(command=garbage, claim=board.claim, attach=board.attach)
    assert board.attached[0][2]["state"] == "failed"


def test_a_missing_command_and_a_timeout_are_failed_not_raised(tmp_path):
    board = Board([_job()])
    transcribe_job.drain(command=str(tmp_path / "absent"), claim=board.claim, attach=board.attach)
    assert board.attached[0][2]["state"] == "failed"

    slow = _transcriber(tmp_path, "import time; time.sleep(5)")
    board = Board([_job()])
    transcribe_job.drain(command=slow, claim=board.claim, attach=board.attach, command_timeout=0.5)
    assert "timed out" in board.attached[0][2]["error"]


def test_bounds_and_a_malformed_claim(tmp_path):
    command = _transcriber(tmp_path, (
        "print(json.dumps({'schema': 'speech.job-outcome.v1', 'job_id': job['id'], 'state': 'failed', 'error': 'x'}))"
    ))
    board = Board([_job(f"j{i}") for i in range(5)])
    summary = transcribe_job.drain(command=command, claim=board.claim, attach=board.attach, max_jobs=2)
    assert summary["stopped"] == "max_jobs" and summary["count"] == 2

    board = Board([{"schema": "something.else", "id": "x"}])
    summary = transcribe_job.drain(command=command, claim=board.claim, attach=board.attach)
    assert summary["stopped"] == "malformed_claim" and board.attached == []

    empty = Board([])
    assert transcribe_job.drain(command=command, claim=empty.claim, attach=empty.attach)["stopped"] == "no_more_jobs"


def test_the_host_setting_validates_and_publishes_the_capability(tmp_path):
    from relay_helpers import make_host

    from project_board.client.host_config import HostRelayConfig, update_host_config
    from project_board.client.relay import RelayConfig

    host, _identity, channel = make_host(tmp_path)
    assert host.transcriber_command == ""
    assert "transcriber" not in RelayConfig.from_host_channel(host, channel, project_id="p").capabilities

    program = _transcriber(tmp_path, "pass")
    updated = update_host_config(host.path, transcriber_command=program)
    assert updated.transcriber_command == str(Path(program).resolve())
    assert HostRelayConfig.load(host.path).transcriber_command == updated.transcriber_command
    assert cli._host_view(updated)["transcriber"] == {"command": updated.transcriber_command}
    assert "transcriber" in RelayConfig.from_host_channel(updated, channel, project_id="p").capabilities

    plain = tmp_path / "not-executable"
    plain.write_text("x")
    os.chmod(plain, 0o644)
    with pytest.raises(DomainError) as refused:
        update_host_config(host.path, transcriber_command=str(plain))
    assert refused.value.code == "transcriber_command_invalid"
    assert update_host_config(host.path, transcriber_command="").transcriber_command == ""

    args = cli.build_parser().parse_args(["host", "configure", "--transcriber-command", program])
    assert args.transcriber_command == program


def test_transcribe_job_refuses_on_a_host_without_a_transcriber(monkeypatch):
    monkeypatch.setattr(cli, "resolve_host_config_path", lambda _config=None: Path("/nonexistent/relay.json"))
    monkeypatch.setattr(cli.HostRelayConfig, "load", classmethod(lambda cls, _path: SimpleNamespace(transcriber_command="")))
    args = cli.build_parser().parse_args(
        ["worker", "transcribe-job", "--project-ref", "work:project:p", "--runtime-kind", "claude-code", "--runtime-session-id", "s"]
    )
    with pytest.raises(DomainError) as refused:
        cli._worker_transcribe_job(args)
    assert refused.value.code == "transcriber_command_unset"


def test_the_claim_lease_outlives_the_command(monkeypatch, tmp_path):
    assert transcribe_job.claim_lease_seconds(900) == 1020
    assert transcribe_job.claim_lease_seconds(0.5) == 121
    assert transcribe_job.claim_lease_seconds(900, 1500) == 1500
    for timeout, lease, code in ((3481, None, "transcribe_job_timeout_too_long"),
                                 (900, 600, "transcribe_job_lease_invalid"),
                                 (900, 4000, "transcribe_job_lease_invalid")):
        with pytest.raises(DomainError) as refused:
            transcribe_job.claim_lease_seconds(timeout, lease)
        assert refused.value.code == code

    # The CLI sends the derived lease with every claim, even without --lease-seconds.
    program = _transcriber(tmp_path, "pass")
    monkeypatch.setattr(cli, "resolve_host_config_path", lambda _config=None: Path("/nonexistent/relay.json"))
    monkeypatch.setattr(cli.HostRelayConfig, "load", classmethod(lambda cls, _path: SimpleNamespace(transcriber_command=program)))
    sent: list[dict] = []
    monkeypatch.setattr(cli, "_coordinate_invoke", lambda _args, *, action, object_ref, payload: sent.append(payload) or {"claimed": False})
    args = cli.build_parser().parse_args(
        ["worker", "transcribe-job", "--project-ref", "work:project:p", "--command-timeout", "900",
         "--runtime-kind", "claude-code", "--runtime-session-id", "s"]
    )
    assert cli._worker_transcribe_job(args)["stopped"] == "no_more_jobs"
    assert sent == [{"lease_seconds": 1020}]


def test_an_attach_refusal_is_recorded_and_the_run_goes_on_or_stops(tmp_path):
    command = _transcriber(tmp_path, (
        "print(json.dumps({'schema': 'speech.job-outcome.v1', 'job_id': job['id'], 'state': 'transcribed'}))"
    ))

    class Refusing(Board):
        def __init__(self, jobs, refusals):
            super().__init__(jobs)
            self.refusals = list(refusals)

        def attach(self, job_id, lease_id, outcome):
            refusal = self.refusals.pop(0)
            if refusal is not None:
                raise refusal
            return super().attach(job_id, lease_id, outcome)

    board = Refusing([_job("a"), _job("b")], [DomainError("work_voice_lease_mismatch", "x", status=409), None])
    summary = transcribe_job.drain(command=command, claim=board.claim, attach=board.attach)
    assert summary["stopped"] == "no_more_jobs"
    assert summary["jobs"][0] == {"job_id": "a", "state": "transcribed", "attempt": 1, "attached": False,
                                  "error_code": "work_voice_lease_mismatch"}
    assert summary["jobs"][1]["attached"] is True

    board = Refusing([_job("a"), _job("b")], [ConnectionError("relay down")])
    summary = transcribe_job.drain(command=command, claim=board.claim, attach=board.attach)
    assert summary["stopped"] == "attach_failed" and summary["count"] == 1
    assert summary["jobs"][0]["error_code"] == "ConnectionError" and board.jobs == [_job("b")]
