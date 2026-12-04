"""W1068: a Project Core console read's input rides the worker's live push (pub/sub), never a stored row."""
from __future__ import annotations

import asyncio

import pytest

from project_board.contract.worker_stream import (
    WORKER_STREAM_EVENT,
    WORKER_STREAM_PAYLOAD_MAX_BYTES,
    ProblemBoardWorkerStream,
)


class Publisher:
    def __init__(self):
        self.sent = []

    async def publish(self, *, principal, event_type, data):
        self.sent.append({"principal": principal, "event_type": event_type, "data": data})
        return 1


def _stream():
    publisher = Publisher()
    stream = object.__new__(ProblemBoardWorkerStream)
    stream.publisher = publisher
    return stream, publisher


WORKER = {"principal_key": "card:relay", "worker_ref": "worker:relay", "worker_name": "relay"}


def test_a_payload_rides_the_push_beside_the_refs():
    stream, publisher = _stream()
    asyncio.run(stream.notify(WORKER, kind="core.view.input", refs={"request_id": "cv_1", "project_ref": "work:project:p"},
                              payload={"tool": "knowledge_search", "input": {"query": "q"}}))
    sent = publisher.sent[-1]
    assert sent["event_type"] == WORKER_STREAM_EVENT and sent["principal"] == "card:relay"
    assert sent["data"]["kind"] == "core.view.input"
    assert sent["data"]["refs"] == {"request_id": "cv_1", "project_ref": "work:project:p"}
    assert sent["data"]["payload"] == {"tool": "knowledge_search", "input": {"query": "q"}}


def test_without_a_payload_the_event_is_unchanged():
    stream, publisher = _stream()
    asyncio.run(stream.notify(WORKER, kind="control.available", refs={"command_ref": "c"}))
    assert "payload" not in publisher.sent[-1]["data"]


def test_an_oversized_or_non_object_payload_is_refused_and_nothing_is_sent():
    stream, publisher = _stream()
    with pytest.raises(ValueError):
        asyncio.run(stream.notify(WORKER, kind="core.view.input", payload={"input": "x" * (WORKER_STREAM_PAYLOAD_MAX_BYTES + 1)}))
    with pytest.raises(ValueError):
        asyncio.run(stream.notify(WORKER, kind="core.view.input", payload=["not", "an", "object"]))
    assert publisher.sent == []
