"""A person's voice message arrives quietly; its transcript wakes (W1048).

Operator, 2026-11-30 22:09Z: "No problem to do client release. We do not
sacrifice the quality" and "If we need to add this now, add". The board marks
a person's control that carries audio with `expected_reaction:
await_transcript` (W1047). The client counts it as quiet even though it is
operator mail, so it starts no turn. The board's `voice_transcript` notice that
follows (transcribed, failed, or no_transcriber after a bound) carries no
marker and wakes as usual. Operator mail without the marker still always wakes.
"""

from __future__ import annotations

import asyncio

from project_board.client.store import AWAIT_TRANSCRIPT
from project_board.client.io import content_hash
from relay_helpers import make_supervisor
from test_quiet_notices import PROJECT, _attend
from test_w456_notify_off_loop import _codex_channels, _with_session_stubs


def _operator_control(field, worker: str, ref: str, payload: dict) -> dict:
    return field.materialize_control({
        "ref": f"work:control:{ref}",
        "project_ref": f"work:project:{PROJECT}",
        "recipient": worker, "kind": "request", "subject": "Operator input",
        "payload": payload, "payload_hash": content_hash(payload),
        "sender_identity": {"kind": "user", "label": "Operator"},
    })


def _voice(field, worker: str, ref: str = "voice-1") -> dict:
    return _operator_control(field, worker, ref, {
        "body": "(voice message)", "correlation_id": f"thread-{ref}",
        "expected_reaction": AWAIT_TRANSCRIPT,
    })


def test_a_voice_message_is_quiet_even_though_it_is_operator_mail(tmp_path):
    host, field, (channel,) = _codex_channels(tmp_path, 1, first_mail=0)
    _attend(field, channel.worker_name)
    voice = _voice(field, channel.worker_name)
    typed = _operator_control(field, channel.worker_name, "typed-1", {"body": "Please deploy.", "correlation_id": "t"})

    record = field._mail_record_unlocked(PROJECT, channel.worker_name, voice["message_ref"])
    assert record["admitted_operator_control"] is True, "the voice message is real operator mail"
    # Both classification paths agree: the full scan and the refs-only read.
    assert field.quiet_mail_refs(channel.worker_name) == {voice["message_ref"]}
    assert field.quiet_mail_refs(
        channel.worker_name, [voice["message_ref"], typed["message_ref"]]
    ) == {voice["message_ref"]}


def test_the_relay_waits_for_the_transcript_before_waking(tmp_path):
    host, field, (channel,) = _codex_channels(tmp_path, 1, first_mail=0)
    pushed: list[str] = []
    supervisor = _with_session_stubs(make_supervisor(host), pushed)
    _attend(field, channel.worker_name)
    voice = _voice(field, channel.worker_name)

    asyncio.run(supervisor._notify_available_input(host, channel))
    assert pushed == [], "the voice message alone starts no turn"
    assert field.pending_worker_mail_refs(channel.worker_name) == [voice["message_ref"]], "it stays pending"

    field.send_mail(
        PROJECT, sender="control-plane", recipient=channel.worker_name, kind="update",
        subject="Transcript of your voice message", body="please reload the board",
        payload={"voice_transcript": {"state": "transcribed", "message_ref": voice["message_ref"]}},
        idempotency_key="transcript-1",
    )
    asyncio.run(supervisor._notify_available_input(host, channel))
    assert pushed == [channel.worker_name], "the transcript notice wakes"


def test_operator_mail_without_the_marker_still_wakes(tmp_path):
    host, field, (channel,) = _codex_channels(tmp_path, 1, first_mail=0)
    pushed: list[str] = []
    supervisor = _with_session_stubs(make_supervisor(host), pushed)
    _attend(field, channel.worker_name)
    _operator_control(field, channel.worker_name, "typed-2", {
        "body": "Done?", "correlation_id": "t2", "expected_reaction": "acknowledge_only",
    })

    asyncio.run(supervisor._notify_available_input(host, channel))
    assert pushed == [channel.worker_name], "only await_transcript quiets operator mail; acknowledge_only does not"
