"""A two-project agent's outbox rows go out with the Card of each row's own project (W1083, 2 Dec 2026 22:04Z).

Live: after an agent joined a second project, a send to that project went out with the first project's
Card (``work_worker_card_not_bound``), and a send to the first project went out with the second's. The base adapter
claims every project's rows and the outbox sent each with the claiming adapter's client. Now the row's
``project_ref`` picks the Card: a further project's own client, else the agent's own; a further project whose Card
is not connected waits (retried), never sent with another Card. Attachments are staged with the same Card.
"""

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace

from project_board.client import relay

OWN_PROJECT = "work:project:quickstart"
FURTHER = "work:project:kdcube-maintenance"


class Board:
    def __init__(self, name: str) -> None:
        self.name = name
        self.calls: list[tuple[str, str]] = []

    async def action(self, *, object_ref: str, action: str, payload=None, **_kwargs):
        self.calls.append((action, object_ref))
        if action == "attachment.request_upload":
            return {"object": {"upload_url": f"https://upload.example/{self.name}", "staged_ref": f"staged:{self.name}"}}
        return {"ok": True, "result": {"delivered": True, "card": self.name}}


class Field:
    """The outbox calls the flush makes, with the real claim's project filter."""

    def __init__(self, rows):
        self.rows = {row["outbox_id"]: row for row in rows}
        self.settled: dict[str, str] = {}
        self.retried: dict[str, str] = {}

    def pull_outbox(self, *, relay_id, worker_name="", project_ref="", limit=20, kinds=None, wait=True, **_):
        picked = [dict(row, payload=dict(row["payload"])) for oid, row in self.rows.items()
                  if oid not in self.settled and oid not in self.retried
                  and (not project_ref or row["project_ref"] == project_ref)
                  and (kinds is None or row["kind"] in kinds)]
        return picked[:limit]

    def settle_outbox(self, outbox_id, *, relay_id, outcome, wait=False, **_):
        self.settled[outbox_id] = outcome
        return {"outbox_id": outbox_id}

    def retry_outbox(self, outbox_id, *, relay_id, error_code="", wait=False, **_):
        self.retried[outbox_id] = error_code
        return {"outbox_id": outbox_id}

    def report_mail_delivery_failure(self, *args, **kwargs):
        return None


def _row(outbox_id, project_ref, *, files=None):
    payload = {"recipient": "coordinator", "kind": "update", "subject": "s", "body": "b"}
    if files:
        payload["attachment_files"] = files
    return {"outbox_id": outbox_id, "kind": "mail.route", "project_ref": project_ref, "payload": payload,
            "worker_name": "worker-a"}


def _adapter(field, *, own, project_clients, project_profiles, project_id=""):
    config = SimpleNamespace(project_id=project_id, worker_name="worker-a", relay_id="relay-1")
    adapter = object.__new__(relay.ProblemBoardHostRelayAdapter)
    adapter.config = config
    adapter.field = field
    adapter.client = own if not project_id else project_clients.get(FURTHER, own)
    adapter.own_client = own
    adapter.project_clients = dict(project_clients)
    adapter.project_profiles = dict(project_profiles)
    adapter.own_profile = "own-profile"
    adapter._outbox_finishes = set()
    adapter._trace = None
    return adapter


def _flush(adapter):
    return asyncio.run(adapter._flush_outbox_unlocked())


def test_the_base_adapter_sends_each_projects_rows_with_that_projects_card(caplog):
    own, further = Board("own"), Board("further")
    field = Field([_row("o1", FURTHER), _row("o2", OWN_PROJECT), _row("o3", FURTHER)])
    adapter = _adapter(field, own=own, project_clients={FURTHER: further},
                       project_profiles={FURTHER: "further-profile"})
    with caplog.at_level(logging.INFO, logger=relay.logger.name):
        counts = _flush(adapter)
    assert further.calls == [("mail.route", FURTHER), ("mail.route", FURTHER)]
    assert own.calls == [("mail.route", OWN_PROJECT)]
    assert counts["outbox_sent"] == 3 and set(field.settled) == {"o1", "o2", "o3"}
    lines = [record.getMessage() for record in caplog.records if "outbox send" in record.getMessage()]
    assert any(f"outbox_id=o1 action=mail.route project={FURTHER} profile=further-profile card=project" in line
               for line in lines)
    assert any(f"outbox_id=o2 action=mail.route project={OWN_PROJECT} profile=own-profile card=own" in line
               for line in lines)


def test_a_child_adapter_sends_its_own_projects_row_with_the_agents_own_card():
    """The reverse live case: the Quickstart row claimed by the further project's child went out with its Card."""

    own, further = Board("own"), Board("further")
    field = Field([_row("o1", OWN_PROJECT)])
    child = _adapter(field, own=own, project_clients={FURTHER: further},
                     project_profiles={FURTHER: "further-profile"}, project_id="")
    child.client = further   # the claiming adapter's client is the further project's
    _flush(child)
    assert own.calls == [("mail.route", OWN_PROJECT)] and further.calls == []


def test_a_further_project_whose_card_is_not_connected_waits_never_sent_with_the_own_card(caplog):
    own = Board("own")
    field = Field([_row("o1", FURTHER), _row("o2", OWN_PROJECT)])
    adapter = _adapter(field, own=own, project_clients={}, project_profiles={FURTHER: "further-profile"})
    with caplog.at_level(logging.WARNING, logger=relay.logger.name):
        counts = _flush(adapter)
    assert own.calls == [("mail.route", OWN_PROJECT)]
    assert field.retried == {"o1": "work_relay_project_card_unavailable"} and counts["outbox_retried"] == 1
    assert any("outbox send refused" in r.getMessage() and "code=work_relay_project_card_unavailable" in r.getMessage()
               and "step=outbox.send" in r.getMessage() for r in caplog.records)


def test_an_attachment_is_staged_with_the_card_the_mail_goes_out_with(tmp_path):
    own, further = Board("own"), Board("further")
    data = tmp_path / "note.txt"
    data.write_bytes(b"hello")
    files = [{"path": str(data), "filename": "note.txt", "mime": "text/plain", "size": 5}]
    field = Field([_row("o1", FURTHER, files=files)])
    adapter = _adapter(field, own=own, project_clients={FURTHER: further},
                       project_profiles={FURTHER: "further-profile"})
    adapter._store_executor = None
    uploads = []

    async def uploader(url, payload, mime):
        uploads.append(url)

    adapter.uploader = uploader
    _flush(adapter)
    # W1128: the slot is asked in the mail's own project, so the board holds the further project's Card to it.
    assert further.calls == [("attachment.request_upload", FURTHER), ("mail.route", FURTHER)]
    assert own.calls == [] and uploads == ["https://upload.example/further"]


def _attach_flush(tmp_path, project_ref, **adapter_kwargs):
    data = tmp_path / "note.txt"
    data.write_bytes(b"hello")
    files = [{"path": str(data), "filename": "note.txt", "mime": "text/plain", "size": 5}]
    field = Field([_row("o1", project_ref, files=files)])
    adapter = _adapter(field, **adapter_kwargs)
    adapter._store_executor = None

    async def uploader(url, payload, mime):
        return None

    adapter.uploader = uploader
    _flush(adapter)
    return field


def test_a_first_project_attachment_is_asked_in_that_project_with_the_agents_own_card(tmp_path):
    own = Board("own")
    _attach_flush(tmp_path, OWN_PROJECT, own=own, project_clients={}, project_profiles={})
    assert own.calls[0] == ("attachment.request_upload", OWN_PROJECT)


def test_a_mail_that_names_no_project_asks_for_the_worker_itself(tmp_path):
    own = Board("own")
    _attach_flush(tmp_path, "", own=own, project_clients={}, project_profiles={})
    assert own.calls[0] == ("attachment.request_upload", "work:worker:self")


def test_each_project_of_a_two_project_agent_stages_with_its_own_card_in_its_own_project(tmp_path):
    own, further = Board("own"), Board("further")
    for project, board in ((OWN_PROJECT, own), (FURTHER, further)):
        _attach_flush(tmp_path, project, own=own, project_clients={FURTHER: further},
                      project_profiles={FURTHER: "further-profile"})
    assert ("attachment.request_upload", OWN_PROJECT) in own.calls
    assert ("attachment.request_upload", FURTHER) in further.calls
    assert ("attachment.request_upload", FURTHER) not in own.calls, "a further project's slot never uses the own Card"
