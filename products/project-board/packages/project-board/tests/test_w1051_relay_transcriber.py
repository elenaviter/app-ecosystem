"""W1051 slice 4: the relay's transcriber (readiness, the queue, one project's drain)."""

from __future__ import annotations

import asyncio
import json
import logging
import subprocess
import sys

import pytest

from project_board.client import relay_transcriber as rt
from project_board.client.speech_install import SpeechInstall
from project_board.contract.errors import DomainError

PROJECT = "work:project:demo"
SECRET_URL = "https://service.example/recording?token=one-time-secret"
NOW = 1000.0  # a monotonic reading

# The board's two answers, as claude-e-app gave them for slice 2 (1 Dec 2026).
WITH_DISPATCH = {
    "state": "applied",
    "dispatch": {
        "schema": "pb.transcriber.dispatch.v1",
        "dispatch_id": "dsp_1", "lease_id": "lse_1",
        "lease_expires_at": "2026-12-01T18:20:00Z", "lease_seconds_remaining": 1170,
        "job_id": "tr_1", "filename": "recording.webm", "content_type": "audio/webm",
        "language": "", "context": "…", "recording_url": "https://service.example/r?token=t",
    },
}
WITHOUT_DISPATCH = {"state": "unchanged", "dispatch": None}


def _dispatch(n: int, *, lease: int = 300, **extra):
    return {
        "schema": "pb.transcriber.dispatch.v1",
        "dispatch_id": f"d{n}",
        "lease_id": f"l{n}",
        "lease_expires_at": "2026-12-01T18:20:00Z",
        "lease_seconds_remaining": lease,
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


def _envelope(answer):
    """What the board's worker dispatch returns for an applied operation (``dispatch_worker_operation``)."""

    return {"ok": True, "operation": rt.CLAIM_ACTION, "object": answer}


class FakeClient:
    def __init__(self, dispatches, refuse=None):
        self.dispatches = list(dispatches)
        self.refuse = dict(refuse or {})
        self.calls = []

    async def action(self, *, object_ref, action, payload=None):
        self.calls.append((object_ref, action, payload))
        if action == rt.CLAIM_ACTION:
            # W1086 (live 2 Dec 18:33Z): the board's operation envelope, exactly as client.action returns it.
            if self.dispatches:
                return _envelope({"state": "applied", "dispatch": self.dispatches.pop(0)})
            return _envelope(dict(WITHOUT_DISPATCH))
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


def test_the_board_answers_parse_exactly():
    assert rt.claim_dispatch(WITH_DISPATCH) == WITH_DISPATCH["dispatch"]
    assert rt.claim_dispatch(WITHOUT_DISPATCH) is None
    # W1086, live 2 Dec 18:33Z: client.action hands back the board's envelope; the claim is its object. The relay
    # refused it (transcriber_claim_answer_invalid) while the board counted the job as claimed.
    assert rt.claim_dispatch(_envelope(WITH_DISPATCH)) == WITH_DISPATCH["dispatch"]
    assert rt.claim_dispatch(_envelope(WITHOUT_DISPATCH)) is None


@pytest.mark.parametrize(
    "answer",
    [
        None,
        {},
        {"state": "unchanged"},  # no dispatch field
        {"result": {"dispatch": None}},  # a wrapper the board does not send
        {"ok": True, "operation": "transcriber.job.claim", "object": {"state": "unchanged"}},  # envelope, no field
        {"dispatch": {"dispatch_id": "d1"}},  # no schema
        {"dispatch": {**WITH_DISPATCH["dispatch"], "schema": "pb.transcriber.dispatch.v2"}},
        {"dispatch": {k: v for k, v in WITH_DISPATCH["dispatch"].items() if k != "lease_seconds_remaining"}},
        {"dispatch": {**WITH_DISPATCH["dispatch"], "lease_seconds_remaining": "1170"}},
        {"dispatch": {**WITH_DISPATCH["dispatch"], "lease_id": ""}},
    ],
)
def test_any_other_claim_answer_is_an_error_not_no_dispatch(answer):
    with pytest.raises(DomainError) as caught:
        rt.claim_dispatch(answer)
    assert caught.value.code == "transcriber_claim_answer_invalid"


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


def test_the_run_time_counts_from_the_answer_not_the_wall_clock():
    assert rt.run_seconds(200, 0.0) == pytest.approx(170)
    assert rt.run_seconds(200, 5.0) == pytest.approx(165)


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


def test_a_recording_that_cannot_be_downloaded_fails_as_recording_unavailable_without_a_retry():
    class Gone(FakeSpeech):
        def __call__(self, argv, *, input, capture_output, timeout, check):
            job = json.loads(input)
            self.runs.append(job["id"])
            outcome = {"schema": rt.OUTCOME_SCHEMA, "job_id": job["id"], "state": "failed",
                       "error": f"fetch audio from {SECRET_URL}: HTTP 404"}
            return subprocess.CompletedProcess(argv, 0, json.dumps(outcome).encode(), b"")

    speech = Gone()
    client = FakeClient([_dispatch(1)])
    runner = _prepared(run=speech)
    asyncio.run(runner.drain(PROJECT, client))
    assert speech.runs == ["j1"]  # run once, never retried
    outcome = [p for _, a, p in client.calls if a == rt.RESULT_ACTION][0]["outcome"]
    assert outcome["state"] == "failed"
    # W1086: the service keeps the recording itself, so the job is handed back to it (not run), not failed.
    assert outcome["error"].startswith("machine_not_run: recording_unavailable: fetch audio from https://service.example/")
    assert "one-time-secret" not in outcome["error"]


def test_a_lease_too_short_fails_the_job_without_running_speech():
    speech = FakeSpeech()
    client = FakeClient([_dispatch(1, lease=35)])
    runner = _prepared(run=speech)
    asyncio.run(runner.drain(PROJECT, client))
    assert speech.runs == []
    outcome = [p for _, a, p in client.calls if a == rt.RESULT_ACTION][0]["outcome"]
    assert (outcome["job_id"], outcome["state"]) == ("j1", "failed")
    assert outcome["error"].startswith("machine_not_run: ")  # W1086: handed back at once, not left to its lease


def test_a_machine_side_failure_hands_the_job_back_and_a_speech_result_does_not():
    # W1086, live 2 Dec: a claimed job the machine could not run sat as "transcribing" until its lease ended. Every
    # failure of the machine itself now reports machine_not_run, so the service gives the job to its next provider.
    class Crashes(FakeSpeech):
        def __call__(self, argv, *, input, capture_output, timeout, check):
            raise RuntimeError("the executor broke")

    class Missing(FakeSpeech):
        def __call__(self, argv, *, input, capture_output, timeout, check):
            raise FileNotFoundError(2, "No such file or directory")

    class Silent(FakeSpeech):
        def __call__(self, argv, *, input, capture_output, timeout, check):
            job = json.loads(input)
            outcome = {"schema": rt.OUTCOME_SCHEMA, "job_id": job["id"], "state": "failed", "error": "no_speech: silence"}
            return subprocess.CompletedProcess(argv, 0, json.dumps(outcome).encode(), b"")

    def error_for(speech):
        client = FakeClient([_dispatch(1)])
        asyncio.run(_prepared(run=speech).drain(PROJECT, client))
        return [p for _, a, p in client.calls if a == rt.RESULT_ACTION][0]["outcome"]["error"]

    assert error_for(Crashes()) == "machine_not_run: the machine could not run speech: RuntimeError"
    assert error_for(Missing()).startswith("machine_not_run: speech could not start")
    assert error_for(Silent()) == "no_speech: silence"  # the model's own result still fails the job


@pytest.mark.parametrize(
    "answer",
    [
        "timeout",  # speech ran past the lease's run limit
        b"",  # speech exited without an outcome
        {"job_id": "another-job", "state": "transcribed", "transcript": {"text": "x"}},  # an outcome for another job
        {"state": "queued"},  # an unknown state
    ],
)
def test_every_run_speech_machine_failure_is_handed_back(answer):
    # claude-ops' mutants on #1029: these four mappings were not pinned by any test.
    class Answers(FakeSpeech):
        def __call__(self, argv, *, input, capture_output, timeout, check):
            job = json.loads(input)
            if answer == "timeout":
                raise subprocess.TimeoutExpired(argv, timeout)
            if isinstance(answer, bytes):
                return subprocess.CompletedProcess(argv, 1, answer, b"")
            outcome = {"schema": rt.OUTCOME_SCHEMA, "job_id": job["id"], **answer}
            return subprocess.CompletedProcess(argv, 0, json.dumps(outcome).encode(), b"")

    client = FakeClient([_dispatch(1)])
    asyncio.run(_prepared(run=Answers()).drain(PROJECT, client))
    outcome = [p for _, a, p in client.calls if a == rt.RESULT_ACTION][0]["outcome"]
    assert outcome["state"] == "failed" and outcome["error"].startswith("machine_not_run: ")


def test_a_malformed_claim_answer_stops_the_drain():
    class Drifted(FakeClient):
        async def action(self, *, object_ref, action, payload=None):
            self.calls.append((object_ref, action, payload))
            return {"state": "applied", "dispatch": {"dispatch_id": "d1"}}

    client = Drifted([])
    speech = FakeSpeech()
    runner = _prepared(run=speech)
    with pytest.raises(DomainError):
        asyncio.run(runner.drain(PROJECT, client))
    assert speech.runs == [] and [a for _, a, _ in client.calls] == [rt.CLAIM_ACTION]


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
        runner.start(lambda name, _project="": clients.get(name))
        for _ in range(200):
            await asyncio.sleep(0.01)
            if not runner._pending and len(speech.runs) == 2:
                break
        await runner.close()

    asyncio.run(go())
    assert [run["job"]["id"] for run in speech.runs] == ["j1", "j2"]
    assert sum(1 for _, a, _ in clients["a"].calls if a == rt.CLAIM_ACTION) == 2  # one drain: claim, then none


def _group_script(tmp_path, *, child_sleeps, parent_sleeps):
    """A stand-in for speech: starts a long-lived child (its whisper server), records its pid, then sleeps."""

    pid_file = tmp_path / "child.pid"
    script = tmp_path / "speech.py"
    script.write_text(
        "import subprocess, sys, time\n"
        f"child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep({child_sleeps})'])\n"
        f"open({str(pid_file)!r}, 'w').write(str(child.pid))\n"
        "sys.stdin.read()\n"
        f"time.sleep({parent_sleeps})\n"
        "print('{}')\n"
    )
    return [sys.executable, str(script)], pid_file


def _gone(pid, *, within=5.0):
    import os
    import time

    deadline = time.monotonic() + within
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        try:  # reaped by init already, or a zombie of ours: either way not running
            with open(f"/proc/{pid}/stat") as handle:
                if handle.read().split()[2] == "Z":
                    return True
        except OSError:
            pass
        time.sleep(0.05)
    return False


def test_a_speech_timeout_ends_what_speech_started(tmp_path):
    """W1086 live (2 Dec, 108 s on a 6.5 s clip): a timeout ends speech's whole process group, its whisper server
    included, so nothing it started holds the machine for the next job."""

    argv, pid_file = _group_script(tmp_path, child_sleeps=60, parent_sleeps=60)
    outcome = rt.run_speech(argv, {"id": "j1"}, timeout=1.0)
    assert outcome["state"] == "failed" and outcome["error"].startswith("machine_not_run: speech timed out")
    assert _gone(int(pid_file.read_text()))


def test_after_speech_returns_nothing_it_started_lives_on_and_the_job_is_not_held(tmp_path):
    """A child speech left running still holds its output pipes: the job ends when speech does, not at the timeout."""

    import time

    argv, pid_file = _group_script(tmp_path, child_sleeps=60, parent_sleeps=0)
    started = time.monotonic()
    completed = rt.run_in_group(argv, input=b"{}", capture_output=True, timeout=20.0, check=False)
    assert time.monotonic() - started < 10.0
    assert completed.returncode == 0 and completed.stdout.strip() == b"{}"
    assert _gone(int(pid_file.read_text()))


def test_the_runner_uses_the_group_runner_by_default():
    assert rt.TranscriberRunner.__init__.__kwdefaults__["run"] is rt.run_in_group
    assert rt.run_speech.__kwdefaults__["run"] is rt.run_in_group
