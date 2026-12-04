"""Transcription in the relay: one machine runs the jobs the board sends it.

The relay of a machine turns its person's recordings into text with no agent
session woken and no model usage. W1086: this is the machine's capability, on
by default, with no role: ``pb host configure --transcribe off`` switches it
off on a machine (``transcription.enabled`` in its host config). The board's
contract (its slice 2, W1051):

1. The relay publishes ``transcriber`` among its capabilities once the
   programs resolve and the model is verified, and ``transcriber-preparing``
   while the model downloads. Only ``transcriber`` machines get jobs. A change
   of state is published again at once.
2. For a job, the board sends a quiet ``transcription_job_available`` notice
   in a project the person's agent attends. The relay drains that project:
   ``transcriber.job.claim`` answers, as the ``object`` of the board's operation
   envelope, ``{"state", "dispatch": {...}}`` with a
   ``pb.transcriber.dispatch.v1`` dispatch, or ``{"dispatch": null}``. Any
   other shape is an error, never "no dispatch", so contract drift is loud.
3. A dispatch carries ``recording_url``, a short-lived download guarded by a
   one-time token. It goes to ``speech`` only, as the job's ``audio.url`` on
   stdin: speech fetches it, follows no redirect and reduces every URL in its
   messages. This module never logs, returns or stores it.
4. ``speech`` runs off the event loop, one job at a time per machine, with a
   timeout from the dispatch's ``lease_seconds_remaining``, counted from when
   the answer arrived on this machine's monotonic clock. The machine's wall
   clock is never compared with the board's (``lease_expires_at`` is for logs).
5. ``transcriber.job.result`` hands the outcome back. A
   ``work_transcriber_dispatch_mismatch`` refusal means the job ended elsewhere
   (its lease expired, or the service gave up): the result is dropped, with no
   retry.

On connect and every reconnect, the relay drains each project the agent attends
(when transcription is on), so a notice missed while offline is covered. Nothing here
polls: a drain runs only on a notice or a connect.

Logs name dispatch and job ids and states only, never a URL or a transcript.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
import subprocess
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Awaitable, Callable, Mapping, Protocol

from ..contract.errors import DomainError
from . import speech_install
from .url_redaction import redact

LOGGER = logging.getLogger("project_board.relay.transcriber")

NOTICE_KEY = "transcription_job_available"
CLAIM_ACTION = "transcriber.job.claim"
RESULT_ACTION = "transcriber.job.result"
CAPABILITY_READY = "transcriber"
CAPABILITY_PREPARING = "transcriber-preparing"
# W1091: published while the machine's transcribe switch is off, so the board can tell "off" from "unavailable".
CAPABILITY_OFF = "transcriber-off"
DISPATCH_SCHEMA = "pb.transcriber.dispatch.v1"
JOB_SCHEMA = "speech.job.v1"
OUTCOME_SCHEMA = "speech.job-outcome.v1"
# The result call needs time after speech stops, before the lease ends.
RESULT_MARGIN_SECONDS = 30.0
# Below this, speech cannot load the model and transcribe: fail at once.
MIN_RUN_SECONDS = 10.0
MAX_JOBS_PER_DRAIN = 20
MAX_OUTCOME_BYTES = 4 * 1024 * 1024
DISPATCH_GONE = frozenset({"work_transcriber_dispatch_mismatch"})
# The recording's read token is one-time: a download that failed (404 for a
# missing, used or expired token, or a break half way) is never retried. The
# job fails with this code; Try again re-admits it with a fresh token.
RECORDING_UNAVAILABLE = "recording_unavailable"
# W1086: the machine never produced a transcript for a reason of its own (no time left, speech did not start, crashed,
# timed out, or could not fetch the recording). The service falls back to its next provider at once instead of failing
# the job, since another provider may well succeed. A speech result ("failed" from the model) is not this.
NOT_RUN = "machine_not_run"
_SPEECH_FETCH_FAILURE = "fetch audio from "

STATE_UNAVAILABLE = "unavailable"
STATE_PREPARING = "preparing"
STATE_READY = "ready"


class ActionClient(Protocol):
    async def action(
        self, *, object_ref: str, action: str, payload: Mapping[str, Any] | None = None
    ) -> dict[str, Any]: ...


def claim_dispatch(answer: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """The claimed dispatch, or None for ``{"dispatch": null}``; any other shape is refused.

    W1086 (live, 2 Dec 18:33Z): ``client.action`` returns the board's operation envelope
    ``{"ok", "operation", "object": {"state", "dispatch"}}``, so the claim's answer is its ``object``.
    """

    if isinstance(answer, Mapping) and isinstance(answer.get("object"), Mapping):
        answer = answer["object"]
    if not isinstance(answer, Mapping) or "dispatch" not in answer:
        raise DomainError(
            "transcriber_claim_answer_invalid", "transcriber.job.claim answered without a dispatch field.", status=502
        )
    dispatch = answer["dispatch"]
    if dispatch is None:
        return None
    if (
        not isinstance(dispatch, Mapping)
        or dispatch.get("schema") != DISPATCH_SCHEMA
        or not dispatch.get("dispatch_id")
        or not dispatch.get("lease_id")
        or not dispatch.get("job_id")
        or not isinstance(dispatch.get("lease_seconds_remaining"), int)
    ):
        raise DomainError(
            "transcriber_claim_answer_invalid",
            f"transcriber.job.claim answered a dispatch that is not a {DISPATCH_SCHEMA}.",
            status=502,
        )
    return dict(dispatch)


def notice_project(control: Mapping[str, Any], default_project_ref: str = "") -> str:
    """The project a ``transcription_job_available`` notice is for, or "" when the control is not one.

    The board sends it as routed mail (``mail.kind`` update, from the board)
    whose mail payload is ``{"transcription_job_available": {"project_ref"}}``,
    with no job data and no ``expected_reaction``: the key alone identifies it.
    The project comes from the notice, else the control.
    """

    if str(control.get("kind") or "") != "mail":
        return ""
    payload = control.get("payload")
    mail = payload.get("mail") if isinstance(payload, Mapping) else None
    mail_payload = mail.get("payload") if isinstance(mail, Mapping) else None
    if not isinstance(mail_payload, Mapping) or NOTICE_KEY not in mail_payload:
        return ""
    notice = mail_payload.get(NOTICE_KEY)
    project_ref = str(notice.get("project_ref") or "") if isinstance(notice, Mapping) else ""
    return project_ref or str(control.get("project_ref") or "") or default_project_ref


def speech_job(dispatch: Mapping[str, Any]) -> dict[str, Any]:
    """The ``speech.job.v1`` document for one dispatch. It holds the recording URL: stdin only."""

    job: dict[str, Any] = {
        "schema": JOB_SCHEMA,
        "id": str(dispatch.get("job_id") or ""),
        "audio": {"url": str(dispatch.get("recording_url") or "")},
    }
    language = str(dispatch.get("language") or "").strip()
    if language:
        job["language"] = language
    context = str(dispatch.get("context") or "").strip()
    if context:
        job["prompt"] = context
    return job


def run_seconds(lease_seconds_remaining: int, elapsed: float) -> float:
    """How long speech may run: the lease left when the answer arrived, less the time since and the result margin."""

    return float(lease_seconds_remaining) - float(elapsed) - RESULT_MARGIN_SECONDS


def _failed(job_id: str, error: str) -> dict[str, Any]:
    return {"schema": OUTCOME_SCHEMA, "job_id": job_id, "state": "failed", "error": redact(error)}


def _not_run(job_id: str, error: str) -> dict[str, Any]:
    """A failure of this machine, not of the recording: the service hands the job to its next provider."""
    return _failed(job_id, f"{NOT_RUN}: {error}")


def _end_group(process: subprocess.Popen) -> None:
    """End speech and everything it started (its whisper server, ffmpeg): they share its own process group."""

    if hasattr(os, "killpg"):
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
    else:  # pragma: no cover - speech runs on macOS and Linux only (speech_install.SUPPORTED)
        process.kill()


def run_in_group(argv: list[str], *, input: bytes, capture_output: bool, timeout: float,
                 check: bool) -> subprocess.CompletedProcess:
    """``subprocess.run`` for speech, in its own process group, which is ended when speech returns or times out.

    W1086 live (2 Dec): ``subprocess.run(timeout=…)`` kills only speech itself. A whisper server or ffmpeg it started
    lived on, could keep the GPU or its port, and make the next job hang too. Same signature and answers as
    ``subprocess.run`` for the arguments speech uses.
    """

    pipe = subprocess.PIPE if capture_output else None
    process = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=pipe, stderr=pipe, start_new_session=True)
    chunks: dict[str, bytes] = {"stdout": b"", "stderr": b""}

    def drain(name: str, stream: Any) -> None:
        try:
            chunks[name] = stream.read()
        finally:
            stream.close()

    readers = [threading.Thread(target=drain, args=(name, stream), daemon=True)
               for name, stream in (("stdout", process.stdout), ("stderr", process.stderr)) if stream is not None]
    for reader in readers:
        reader.start()
    try:
        try:
            if process.stdin is not None:
                process.stdin.write(input or b"")
                process.stdin.close()
        except BrokenPipeError:
            pass
        # Wait for speech itself, not for its pipes: a child it left running (its whisper server) may still hold
        # them, and waiting on that would turn a finished job into a timeout.
        process.wait(timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        _end_group(process)
        process.wait()
        for reader in readers:
            reader.join(timeout=5)
        raise subprocess.TimeoutExpired(argv, timeout, chunks["stdout"], chunks["stderr"]) from exc
    except BaseException:
        _end_group(process)
        process.wait()
        raise
    _end_group(process)  # speech is done: nothing it started outlives the job, and its pipes close
    for reader in readers:
        reader.join(timeout=5)
    completed = subprocess.CompletedProcess(argv, process.returncode, chunks["stdout"], chunks["stderr"])
    if check:
        completed.check_returncode()
    return completed


def run_speech(
    argv: list[str], job: Mapping[str, Any], *, timeout: float, run: Callable[..., Any] = run_in_group
) -> dict[str, Any]:
    """Run ``speech transcribe-job -`` on one job; any failure becomes a failed outcome."""

    job_id = str(job.get("id") or "")
    try:
        completed = run(argv, input=json.dumps(job).encode("utf-8"), capture_output=True, timeout=timeout, check=False)
    except subprocess.TimeoutExpired:
        return _not_run(job_id, f"speech timed out after {int(timeout)} s")
    except OSError as exc:
        return _not_run(job_id, f"speech could not start: {exc.strerror or exc}")
    raw = (completed.stdout or b"")[:MAX_OUTCOME_BYTES]
    try:
        outcome = json.loads(raw.decode("utf-8")) if raw else None
    except (UnicodeDecodeError, ValueError):
        outcome = None
    if not isinstance(outcome, dict) or outcome.get("schema") != OUTCOME_SCHEMA:
        detail = completed.stderr.decode("utf-8", "replace") if completed.stderr else ""
        return _not_run(job_id, f"speech exited {completed.returncode} without an outcome: {detail}")
    if str(outcome.get("job_id") or "") != job_id:
        return _not_run(job_id, "speech returned an outcome for another job")
    if outcome.get("state") not in {"transcribed", "failed"}:
        return _not_run(job_id, f"speech returned an unknown state {outcome.get('state')!r}")
    if outcome.get("state") == "failed":
        error = redact(str(outcome.get("error") or "transcription failed"))
        if _SPEECH_FETCH_FAILURE in error and not error.startswith(RECORDING_UNAVAILABLE):
            error = f"{RECORDING_UNAVAILABLE}: {error}"
        if error.startswith(RECORDING_UNAVAILABLE):
            # The service keeps the recording itself, so its next provider can still read it.
            error = f"{NOT_RUN}: {error}"
        outcome = {**outcome, "error": error}
    return outcome


class TranscriberRunner:
    """The machine's transcriber: its readiness, and one queue of project drains.

    One instance per relay process (one relay serves every channel on a
    machine). ``prepare`` decides the capability; ``request_drain`` queues a
    (worker, project) drain, collapsing repeats; ``start`` runs the queue on the
    relay's event loop with ``client_for`` giving each worker's current
    channel client (None while it is reconnecting: that drain is skipped and
    the reconnect drains again).
    """

    def __init__(
        self,
        *,
        resolve: Callable[[], speech_install.SpeechInstall] = speech_install.resolve,
        model_ready: Callable[[speech_install.SpeechInstall], bool] = speech_install.model_ready,
        ensure_model: Callable[[speech_install.SpeechInstall], None] = speech_install.ensure_model,
        run: Callable[..., Any] = run_in_group,
        clock: Callable[[], float] = time.monotonic,
        on_capabilities_changed: Callable[[], Awaitable[None]] | None = None,
        enabled: Callable[[], bool] = lambda: True,
        logger: logging.Logger = LOGGER,
    ) -> None:
        self._resolve = resolve
        self._model_ready = model_ready
        self._ensure_model = ensure_model
        self._run = run
        self._clock = clock
        self._on_change = on_capabilities_changed
        self._enabled = enabled  # W1086: the host's transcription switch (on by default), read when it matters
        self._log = logger
        self.state = STATE_UNAVAILABLE
        self.reason = "not_prepared"
        self._install: speech_install.SpeechInstall | None = None
        self._prepare_task: asyncio.Task[None] | None = None
        self._jobs = ThreadPoolExecutor(max_workers=1, thread_name_prefix="pb-transcriber")
        self._setup = ThreadPoolExecutor(max_workers=1, thread_name_prefix="pb-transcriber-setup")
        self._pending: OrderedDict[tuple[str, str], None] = OrderedDict()
        self._wake: asyncio.Event | None = None
        self._loop_task: asyncio.Task[None] | None = None
        self._connect_tasks: set[asyncio.Task[None]] = set()
        self._closed = False

    # --- readiness -------------------------------------------------------

    def capabilities(self) -> tuple[str, ...]:
        if not self._enabled():
            # Switched off on this machine: it offers nothing, so the board offers it nothing; the board's Machines
            # view shows the switch from this (W1091).
            return (CAPABILITY_OFF,)
        if self.state == STATE_READY:
            return (CAPABILITY_READY,)
        if self.state == STATE_PREPARING:
            return (CAPABILITY_PREPARING,)
        return ()

    async def _set_state(self, state: str, reason: str) -> None:
        changed = (state, reason) != (self.state, self.reason)
        self.state, self.reason = state, reason
        if changed:
            self._log.info("Problem Board transcriber state=%s reason=%s", state, reason)
            if self._on_change is not None:
                await self._on_change()

    async def prepare(self) -> None:
        """Resolve the programs and make the model ready; single-flight. Called when a channel connects while
        transcription is on, so the model is prepared in the background before the first job."""

        if self._closed or self.state == STATE_READY:
            return
        if self._prepare_task is None or self._prepare_task.done():
            self._prepare_task = asyncio.ensure_future(self._prepare())
        await asyncio.shield(self._prepare_task)

    async def _prepare(self) -> None:
        loop = asyncio.get_running_loop()
        try:
            install = await loop.run_in_executor(self._setup, self._resolve)
        except DomainError as exc:
            await self._set_state(STATE_UNAVAILABLE, exc.code)
            return
        if not await loop.run_in_executor(self._setup, self._model_ready, install):
            await self._set_state(STATE_PREPARING, "model_downloading")
            try:
                await loop.run_in_executor(self._setup, self._ensure_model, install)
            except DomainError as exc:
                await self._set_state(STATE_UNAVAILABLE, exc.code)
                return
        self._install = install
        await self._set_state(STATE_READY, "ok")

    # --- the queue -------------------------------------------------------

    def request_drain(self, worker_name: str, project_ref: str) -> None:
        """Queue one drain of a project for a worker; repeats collapse into one."""

        if self._closed or not worker_name or not project_ref:
            return
        self._pending[(worker_name, project_ref)] = None
        if self._wake is not None:
            self._wake.set()

    def start(self, client_for: Callable[[str, str], ActionClient | None]) -> None:
        """Run the queue on the current event loop until :meth:`close`."""

        if self._loop_task is not None or self._closed:
            return
        self._wake = asyncio.Event()
        if self._pending:
            self._wake.set()
        self._loop_task = asyncio.ensure_future(self._serve(client_for))

    async def _serve(self, client_for: Callable[[str, str], ActionClient | None]) -> None:
        assert self._wake is not None
        while not self._closed:
            await self._wake.wait()
            self._wake.clear()
            while self._pending and not self._closed:
                (worker_name, project_ref), _ = self._pending.popitem(last=False)
                # W1140: the client of this project's own Card (a further project's Card for a further project);
                # the agent's own Card is refused there (work_worker_card_not_bound).
                client = client_for(worker_name, project_ref)
                if client is None:
                    self._log.info(
                        "Problem Board transcriber drain skipped worker=%s project=%s reason=channel_offline",
                        worker_name, project_ref,
                    )
                    continue
                try:
                    await self.drain(project_ref, client, worker_name=worker_name)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # one project's failure never stops the queue
                    self._log.warning(
                        "Problem Board transcriber drain failed worker=%s project=%s error=%s",
                        worker_name, project_ref, redact(getattr(exc, "code", "") or type(exc).__name__),
                    )

    # --- the relay's two triggers ------------------------------------------

    def notice(self, worker_name: str, project_ref: str) -> tuple[bool, str, str]:
        """A ``transcription_job_available`` notice arrived; the relay settles it, never the agent.

        It carries no job data and the board marks no reaction on it, so it is
        never written to an inbox (that would wake an agent for nothing it can
        do). Returns (handled, summary, reason):

        - ready: the drain is queued; the relay acknowledges the notice and a
          claim follows;
        - not ready: nothing runs; the relay refuses the notice, which ends the
          board's dispatch at once (``machine_declined``), and the service
          re-admits the recording over its other providers.
        """

        switched_off = not self._enabled()
        if self._closed or switched_off or self.state != STATE_READY or not project_ref:
            reason = ("closed" if self._closed else "switched_off" if switched_off
                      else (self.reason if project_ref else "no_project"))
            self._log.info(
                "Problem Board transcriber notice declined worker=%s project=%s reason=%s",
                worker_name, project_ref, reason,
            )
            return False, f"this machine cannot transcribe now: {reason}", reason
        self.request_drain(worker_name, project_ref)
        return True, "handled by the relay", ""

    def connected(self, worker_name: str, project_refs: list[str], client: ActionClient) -> None:
        """A worker's channel (re)connected: when transcription is on, prepare and drain each project it attends.

        Runs in its own task, so the channel's turn never waits on a model
        download or a drain. W1086: no role is checked; the board offers a
        recording only to its own person's machines.
        """

        if self._closed or not project_refs:
            return
        task = asyncio.ensure_future(self._on_connect(worker_name, list(project_refs), client))
        self._connect_tasks.add(task)
        task.add_done_callback(self._connect_tasks.discard)

    async def _on_connect(self, worker_name: str, project_refs: list[str], client: ActionClient) -> None:
        if not self._enabled():
            self._log.info("Problem Board transcriber off on this machine worker=%s", worker_name)
            return
        await self.prepare()
        for project_ref in project_refs:
            self.request_drain(worker_name, project_ref)

    async def close(self) -> None:
        self._closed = True
        for task in (self._loop_task, self._prepare_task, *self._connect_tasks):
            if task is not None and not task.done():
                task.cancel()
                try:
                    await task
                except (asyncio.CancelledError, Exception):
                    pass
        self._jobs.shutdown(wait=False, cancel_futures=True)
        self._setup.shutdown(wait=False, cancel_futures=True)

    # --- one project -----------------------------------------------------

    async def drain(self, project_ref: str, client: ActionClient, *, worker_name: str = "") -> dict[str, Any]:
        """Claim, transcribe and return results until the project has no dispatch for this machine."""

        summary: dict[str, Any] = {"project_ref": project_ref, "jobs": []}
        if self.state != STATE_READY or self._install is None:
            self._log.info(
                "Problem Board transcriber drain skipped worker=%s project=%s reason=%s",
                worker_name, project_ref, self.reason,
            )
            summary["skipped"] = self.reason
            return summary
        loop = asyncio.get_running_loop()
        for _ in range(MAX_JOBS_PER_DRAIN):
            answer = await client.action(object_ref=project_ref, action=CLAIM_ACTION, payload={})
            received = self._clock()
            dispatch = claim_dispatch(answer)
            if dispatch is None:
                break
            dispatch_id = str(dispatch.get("dispatch_id") or "")
            job = speech_job(dispatch)
            limit = run_seconds(dispatch["lease_seconds_remaining"], self._clock() - received)
            if limit < MIN_RUN_SECONDS:
                outcome = _not_run(job["id"], "the lease left too little time to transcribe")
            else:
                try:
                    outcome = await loop.run_in_executor(
                        self._jobs, lambda: run_speech(self._install.job_command(), job, timeout=limit, run=self._run)
                    )
                except Exception as exc:  # noqa: BLE001 - the claimed job is handed back, never left to its lease
                    outcome = _not_run(job["id"], f"the machine could not run speech: {type(exc).__name__}")
            job.clear()  # the recording URL leaves memory with the job
            state = await self._result(project_ref, client, dispatch, outcome)
            self._log.info(
                "Problem Board transcriber job worker=%s project=%s dispatch=%s job=%s outcome=%s result=%s",
                worker_name, project_ref, dispatch_id, outcome.get("job_id"), outcome.get("state"), state,
            )
            summary["jobs"].append(
                {"dispatch_id": dispatch_id, "job_id": outcome.get("job_id"), "state": outcome.get("state"), "result": state}
            )
        return summary

    async def _result(
        self, project_ref: str, client: ActionClient, dispatch: Mapping[str, Any], outcome: Mapping[str, Any]
    ) -> str:
        payload = {
            "dispatch_id": str(dispatch.get("dispatch_id") or ""),
            "lease_id": str(dispatch.get("lease_id") or ""),
            "outcome": dict(outcome),
        }
        try:
            await client.action(object_ref=project_ref, action=RESULT_ACTION, payload=payload)
        except DomainError as exc:
            if exc.code in DISPATCH_GONE:
                return "dropped_" + exc.code
            raise
        return "accepted"
