"""``pb worker transcribe-job``: drain a project's voice transcription jobs on this host (W1048).

A host whose operator configured a transcriber command
(``pb host configure --transcriber-command <path>``) offers the
"transcriber" capability. The board wakes such workers with a
``voice_job_available`` notice; the worker then runs this command, which
loops:

1. ``voice.job.claim`` takes the project's oldest pending job under a lease
   (the board answers ``{claimed: false}`` when none is left);
2. the job, a ``speech.job.v1`` document, goes on stdin to the configured
   command, which writes a ``speech.job-outcome.v1`` document on stdout;
3. ``voice.transcript.attach`` hands the outcome to the board, which returns
   the text to the client the recording came from. A recording never enters a
   conversation (operator, 2026-12-01, W1046).

The job carries a short-lived signed link to the audio. It is passed to the
command on stdin only: never printed, logged, returned or written to disk
by this module, and every URL in an error is reduced to scheme and host.
A failed command run is attached as a ``failed`` outcome, so the board
retries the job elsewhere (up to its attempt limit).
"""

from __future__ import annotations

import json
import re
import subprocess
from typing import Any, Callable, Mapping

from ..contract.errors import DomainError

JOB_SCHEMA = "speech.job.v1"
OUTCOME_SCHEMA = "speech.job-outcome.v1"
DEFAULT_MAX_JOBS = 20
DEFAULT_COMMAND_TIMEOUT_SECONDS = 900
MAX_OUTCOME_BYTES = 4 * 1024 * 1024
MAX_ERROR_CHARS = 400
MAX_LEASE_SECONDS = 3600  # the board's ceiling for voice.job.claim
LEASE_MARGIN_SECONDS = 120  # time to attach after the command's timeout
# Attach refusals that concern one job only: the run goes on with the next job.
JOB_LOCAL_ATTACH_REFUSALS = frozenset({"work_voice_lease_mismatch", "work_voice_transcript_conflict"})

_URL = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://[^\s\"'<>]+")


def redact(text: str) -> str:
    """Every URL reduced to scheme and host, then bounded."""

    def short(match: re.Match[str]) -> str:
        value = match.group(0)
        scheme, _, rest = value.partition("://")
        host = rest.split("/", 1)[0].split("?", 1)[0]
        return f"{scheme}://{host}/…"

    cleaned = _URL.sub(short, str(text or "")).strip()
    return cleaned[:MAX_ERROR_CHARS]


def claim_lease_seconds(command_timeout: float, lease_seconds: int | None = None) -> int:
    """The lease to ask for: it must outlive the command plus the attach margin.

    A lease shorter than the command lets the board hand the job to another
    transcriber mid-run, and this run's attach is then refused.
    """

    needed = int(-(-float(command_timeout) // 1)) + LEASE_MARGIN_SECONDS
    if needed > MAX_LEASE_SECONDS:
        raise DomainError(
            "transcribe_job_timeout_too_long",
            f"--command-timeout must be at most {MAX_LEASE_SECONDS - LEASE_MARGIN_SECONDS} s, so the job's "
            f"lease (at most {MAX_LEASE_SECONDS} s) outlives the command.",
            status=400,
        )
    if lease_seconds is None:
        return needed
    lease = int(lease_seconds)
    if lease < needed or lease > MAX_LEASE_SECONDS:
        raise DomainError(
            "transcribe_job_lease_invalid",
            f"--lease-seconds must be between {needed} (the command timeout plus {LEASE_MARGIN_SECONDS} s) "
            f"and {MAX_LEASE_SECONDS}.",
            status=400,
        )
    return lease


def _claim_answer(response: Mapping[str, Any]) -> Mapping[str, Any]:
    """The claim answer, whether the relay returned it bare or under ``result``."""

    if "claimed" in response:
        return response
    for key in ("result", "data"):
        inner = response.get(key)
        if isinstance(inner, Mapping) and "claimed" in inner:
            return inner
    return response


def _failed(job_id: str, error: str) -> dict[str, Any]:
    return {"schema": OUTCOME_SCHEMA, "job_id": job_id, "state": "failed", "error": redact(error)}


def run_command(command: str, job: Mapping[str, Any], *, timeout: float) -> dict[str, Any]:
    """Run the host's transcriber on one job and return its outcome (failed on any error)."""

    job_id = str(job.get("id") or "")
    try:
        completed = subprocess.run(
            [command, "transcribe-job", "-"],
            input=json.dumps(job).encode("utf-8"),
            capture_output=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return _failed(job_id, f"transcriber timed out after {int(timeout)} s")
    except OSError as exc:
        return _failed(job_id, f"transcriber could not start: {exc.strerror or exc}")
    raw = completed.stdout[:MAX_OUTCOME_BYTES]
    try:
        outcome = json.loads(raw.decode("utf-8")) if raw else None
    except (UnicodeDecodeError, ValueError):
        outcome = None
    if not isinstance(outcome, dict) or outcome.get("schema") != OUTCOME_SCHEMA:
        detail = completed.stderr.decode("utf-8", "replace") if completed.stderr else ""
        return _failed(job_id, f"transcriber exited {completed.returncode} without an outcome: {detail}")
    if str(outcome.get("job_id") or "") != job_id:
        return _failed(job_id, "transcriber returned an outcome for another job")
    if outcome.get("state") not in {"transcribed", "failed"}:
        return _failed(job_id, f"transcriber returned an unknown state {outcome.get('state')!r}")
    if outcome.get("state") == "failed":
        outcome = {**outcome, "error": redact(str(outcome.get("error") or "transcription failed"))}
    return outcome


def drain(
    *,
    command: str,
    claim: Callable[[], Mapping[str, Any]],
    attach: Callable[[str, str, Mapping[str, Any]], Mapping[str, Any]],
    max_jobs: int = DEFAULT_MAX_JOBS,
    command_timeout: float = DEFAULT_COMMAND_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Claim, transcribe and attach jobs until none is left or ``max_jobs`` ran.

    The returned summary names job ids and states only: never the job body.
    """

    done: list[dict[str, Any]] = []
    stopped = "max_jobs"
    for _ in range(max(1, int(max_jobs))):
        answer = _claim_answer(claim())
        if not answer.get("claimed"):
            stopped = "no_more_jobs"
            break
        job = answer.get("job") if isinstance(answer.get("job"), Mapping) else {}
        job_id = str(job.get("id") or "")
        lease_id = str(answer.get("lease_id") or "")
        if job.get("schema") != JOB_SCHEMA or not job_id or not lease_id:
            # A malformed claim cannot be attached to; its lease expires and the
            # board retries it. Stop rather than claim more of the same.
            done.append({"job_id": job_id, "state": "malformed_claim", "attached": False})
            stopped = "malformed_claim"
            break
        outcome = run_command(command, job, timeout=command_timeout)
        try:
            receipt = attach(job_id, lease_id, outcome)
        except DomainError as exc:
            done.append({"job_id": job_id, "state": outcome.get("state"), "attempt": answer.get("attempt"),
                         "attached": False, "error_code": exc.code})
            if exc.code in JOB_LOCAL_ATTACH_REFUSALS:
                continue  # this job only; the board has it elsewhere or already done
            stopped = "attach_failed"
            break
        except Exception as exc:  # a relay outage: stop, the lease returns the job to the pool
            done.append({"job_id": job_id, "state": outcome.get("state"), "attempt": answer.get("attempt"),
                         "attached": False, "error_code": type(exc).__name__})
            stopped = "attach_failed"
            break
        done.append({
            "job_id": job_id,
            "state": outcome.get("state"),
            "attempt": answer.get("attempt"),
            "attached": True,
            "attach_state": str((receipt or {}).get("state") or "applied"),
        })
    return {"operation": "worker.transcribe_job", "jobs": done, "count": len(done), "stopped": stopped}
