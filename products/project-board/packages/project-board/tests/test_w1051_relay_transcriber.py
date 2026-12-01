"""W1051 slice 4: the relay's transcriber (readiness, the queue, one project's drain)."""

from __future__ import annotations

import asyncio
import json
import logging
import subprocess
from datetime import datetime, timezone

import pytest

from project_board.client import relay_transcriber as rt
from project_board.client.speech_install import SpeechInstall
from project_board.contract.errors import DomainError

PROJECT = "work:project:demo"
SECRET_URL = "https://service.example/recording?token=one-time-secret"
NOW = datetime(2026, 12, 1, 18, 0, tzinfo=timezone.utc).timestamp()


def _iso(offset: float) -> str:
    return datetime.fromtimestamp(NOW + offset, tz=timezone.utc).isoformat().replace("+00:00", "Z")


def _dispatch(n: int, *, lease: float = 300.0, **extra):
    return {
        "dispatch_id": f"d{n}",
        "lease_id": f"l{n}",
        "lease_expires_at": _iso(lease),
        "job_id": f"j{n}",
        "filename": "voice.webm",
        "content_type": "audio/webm",
        "language": "en",
        "context": "Names: Elm, Oak",
        "recording_url": SECRET_URL,
        **extra,
    }


INSTALL = SpeechInstall(
    speech="/pkg/bin/speech", whisper_server="/pkg/bin/ws", ffmpeg="/usr/bin/ffmpeg", data_dir=__import__("pathlib").Path("/d")
)


class FakeClient:
    def __init__(self, dispatches, refuse=None):
        self.dispatches = list(dispatches)
        self.refuse = dict(refuse or {})
        self.calls = []

    async def action(self, *, object_ref, action, payload=None):
        self.calls.append((object_ref, action, payload))
        if action == rt.CLAIM_ACTION:
            return {"result": self.dispatches.pop(0)} if self.dispatches else {"result": {"dispatch": None}}
        if action == rt.RESULT_ACTION:
            code = self.refuse.get(payload["dispatch_id"])
            if code:
                raise DomainError(code, "refused")
            return {"ok": True}
        raise AssertionError(action)


class FakeSpeech:
    def __init__(self, state="transcribed"):
        self.state = state
        self.runs = []

    def __call__(self, argv, *, input, capture_output, timeout, check):
        job = json.loads(input)
        self.runs.append({"argv": argv, "job": job, "timeout": timeout})
        outcome = {"schema": rt.OUTCOME_SCHEMA, "job_id": job["id"], "state": self.state}
        if self.state == "transcribed":
            outcome["transcript"] = {"text": "hello"}
        else:
            outcome["error"] = f"fetch {SECRET_URL}: 404"
        return subprocess.CompletedProcess(argv, 0, json.dumps(outcome).encode(), b"")


def _runner(*, ready=True, run=None, changes=None, resolve=None, ensure=None):
    async def changed():
        if changes is not None:
            changes.append(runner.capabilities())

    runner = rt.TranscriberRunner(
        resolve=resolve or (lambda: INSTALL),
        model_ready=lambda install: ready,
        ensure_model=ensure or (lambda install: None),
        run=run or FakeSpeech(),
        clock=lambda: NOW,
        on_capabilities_changed=changed,
    )
    return runner


def test_claim_answers_in_every_shape():
    assert rt.claim_dispatch({"dispatch_id": "d1"}) == {"dispatch_id": "d1"}
    assert rt.claim_dispatch({"result": {"dispatch_id": "d2"}}) == {"dispatch_id": "d2"}
    assert rt.claim_dispatch({"result": {"dispatch": {"dispatch_id": "d3"}}}) == {"dispatch_id": "d3"}
    assert rt.claim_dispatch({"dispatch": {"dispatch_id": "d4"}}) == {"dispatch_id": "d4"}
    for none in ({}, {"result": {"dispatch": None}}, {"claimed": False}, None):
        assert rt.claim_dispatch(none) is None


def test_the_job_carries_the_recording_only_as_its_audio_url():
    job = rt.speech_job(_dispatch(1))
    assert job == {
        "schema": "speech.job.v1",
        "id": "j1",
        "audio": {"url": SECRET_URL},
        "language": "en",
        "prompt": "Names: Elm, Oak",
    }
    assert "prompt" not in rt.speech_job(_dispatch(1, context=" "))


def test_the_run_time_follows_the_lease():
    assert rt.run_seconds(_iso(200), NOW) == pytest.approx(170)
    assert rt.run_seconds("not a time", NOW) is None
    assert rt.run_seconds("", NOW) is None


@pytest.mark.parametrize(
    ("ready", "expected"),
    [(True, [("transcriber",)]), (False, [("transcriber-preparing",), ("transcriber",)])],
)
def test_prepare_publishes_each_state_change(ready, expected):
    changes = []

    async def go():
        runner = _runner(ready=ready, changes=changes)
        await runner.prepare()
        await runner.prepare()  # already ready: nothing new
        await runner.close()
        return runner

    runner = asyncio.run(go())
    assert changes == expected
    assert runner.capabilities() == ("transcriber",)


@pytest.mark.parametrize(
    ("resolve", "ensure", "code"),
    [
        (lambda: (_ for _ in ()).throw(DomainError("speech_package_missing", "x")), None, "speech_package_missing"),
        (None, lambda install: (_ for _ in ()).throw(DomainError("speech_model_download_failed", "x")),
         "speech_model_download_failed"),
    ],
)
def test_a_machine_that_cannot_transcribe_offers_nothing(resolve, ensure, code):
    async def go():
        runner = _runner(ready=False, resolve=resolve, ensure=ensure)
        await runner.prepare()
        await runner.close()
        return runner

    runner = asyncio.run(go())
    assert (runner.state, runner.reason, runner.capabilities()) == ("unavailable", code, ())


def _prepared(**kwargs):
    runner = _runner(**kwargs)
    asyncio.run(runner.prepare())
    return runner


def test_a_drain_transcribes_every_dispatch_and_returns_each_result(caplog):
    speech = FakeSpeech()
    client = FakeClient([_dispatch(1), _dispatch(2, lease=600)])
    runner = _prepared(run=speech)
    with caplog.at_level(logging.INFO, logger="project_board.relay.transcriber"):
        summary = asyncio.run(runner.drain(PROJECT, client, worker_name="w"))
    assert [run["job"]["id"] for run in speech.runs] == ["j1", "j2"]
    assert speech.runs[0]["argv"] == INSTALL.job_command()
    assert speech.runs[0]["job"]["audio"] == {"url": SECRET_URL}
    assert speech.runs[0]["timeout"] == pytest.approx(270)
    assert speech.runs[1]["timeout"] == pytest.approx(570)
    results = [payload for _, action, payload in client.calls if action == rt.RESULT_ACTION]
    assert [(r["dispatch_id"], r["lease_id"], r["outcome"]["state"]) for r in results] == [
        ("d1", "l1", "transcribed"), ("d2", "l2", "transcribed"),
    ]
    assert [action for _, action, _ in client.calls] == [
        rt.CLAIM_ACTION, rt.RESULT_ACTION, rt.CLAIM_ACTION, rt.RESULT_ACTION, rt.CLAIM_ACTION,
    ]
    assert [job["result"] for job in summary["jobs"]] == ["accepted", "accepted"]
    assert "token" not in json.dumps(summary) and "token" not in caplog.text
    assert "hello" not in caplog.text  # never the transcript


def test_a_failed_transcription_is_returned_with_its_url_reduced():
    client = FakeClient([_dispatch(1)])
    runner = _prepared(run=FakeSpeech(state="failed"))
    asyncio.run(runner.drain(PROJECT, client))
    outcome = [p for _, a, p in client.calls if a == rt.RESULT_ACTION][0]["outcome"]
    assert outcome["state"] == "failed"
    assert "one-time-secret" not in outcome["error"] and "https://service.example/" in outcome["error"]


def test_a_lease_too_short_fails_the_job_without_running_speech():
    speech = FakeSpeech()
    client = FakeClient([_dispatch(1, lease=35)])
    runner = _prepared(run=speech)
    asyncio.run(runner.drain(PROJECT, client))
    assert speech.runs == []
    outcome = [p for _, a, p in client.calls if a == rt.RESULT_ACTION][0]["outcome"]
    assert (outcome["job_id"], outcome["state"]) == ("j1", "failed")


def test_a_dispatch_ended_elsewhere_is_dropped_and_the_drain_goes_on():
    client = FakeClient([_dispatch(1), _dispatch(2)], refuse={"d1": "work_transcriber_dispatch_mismatch"})
    runner = _prepared()
    summary = asyncio.run(runner.drain(PROJECT, client))
    assert [job["result"] for job in summary["jobs"]] == ["dropped_work_transcriber_dispatch_mismatch", "accepted"]
    assert sum(1 for _, a, _ in client.calls if a == rt.RESULT_ACTION) == 2  # no retry


def test_another_result_refusal_stops_the_drain():
    client = FakeClient([_dispatch(1), _dispatch(2)], refuse={"d1": "work_card_denied"})
    runner = _prepared()
    with pytest.raises(DomainError):
        asyncio.run(runner.drain(PROJECT, client))
    assert sum(1 for _, a, _ in client.calls if a == rt.CLAIM_ACTION) == 1


def test_a_machine_not_ready_claims_nothing():
    client = FakeClient([_dispatch(1)])
    runner = _runner()
    summary = asyncio.run(runner.drain(PROJECT, client))
    assert summary["skipped"] == "not_prepared" and client.calls == []


def test_the_queue_collapses_repeats_and_runs_drains_one_at_a_time():
    clients = {"a": FakeClient([_dispatch(1)]), "b": FakeClient([_dispatch(2)])}
    speech = FakeSpeech()

    async def go():
        runner = _runner(run=speech)
        await runner.prepare()
        runner.request_drain("a", PROJECT)
        runner.request_drain("a", PROJECT)  # collapses into the first
        runner.request_drain("b", PROJECT)
        runner.request_drain("offline", PROJECT)
        runner.start(lambda name: clients.get(name))
        for _ in range(200):
            await asyncio.sleep(0.01)
            if not runner._pending and len(speech.runs) == 2:
                break
        await runner.close()

    asyncio.run(go())
    assert [run["job"]["id"] for run in speech.runs] == ["j1", "j2"]
    assert sum(1 for _, a, _ in clients["a"].calls if a == rt.CLAIM_ACTION) == 2  # one drain: claim, then none
