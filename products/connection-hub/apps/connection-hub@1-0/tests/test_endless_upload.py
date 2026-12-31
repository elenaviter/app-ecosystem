# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""A file upload through the owner's machine, with an access that names no end or one far away: both words, one owner, to the end."""

import json
import time
from datetime import datetime, timezone

import pytest
from connection_hub.remote_mcp import AUTH_OAUTH

from hub_services import hub_service
from test_always_at_an_added_service import TOOL
from test_call_permit import Machine, opened, signed_in
from test_project_servers import go
from test_upload_act import DATA, FILE, UploadRows, act

upload = hub_service("upload_act")
execution = hub_service("upload_act_execution")
call_permit = hub_service("call_permit")
BOTH = [call_permit.DISCONNECT_DISCARD_V1, "endless_access_v1"]
ONE = [call_permit.DISCONNECT_DISCARD_V1]
NO_END = {"credential_mode": AUTH_OAUTH, "credential_value": signed_in(0, access_token="a-no-end-access-token-x")}
MARK = "a-no-end-access-token-x"
DAYS_30 = {"credential_mode": AUTH_OAUTH, "credential_value": signed_in(30 * 86400, issued_at=int(time.time()), access_token=MARK)}


class Staged:
    """The bytes of the owner's upload, as the Hub's own store hands them back."""

    def __init__(self, scanned, deleted):
        self.scanned, self.deleted, self.proofs = scanned, deleted, []

    async def load(self, owner, ref):
        assert owner == "ana" and ref == FILE["staged_ref"]
        return FILE["filename"], DATA

    async def scan(self, contents):
        self.scanned.extend(contents)

    async def drop(self, owner, ref):
        self.deleted.append((owner, ref))


async def setup(tmp_path, *, words, configure=None, **sign_in):
    scanned, deleted = [], []
    world = Machine(tmp_path)
    if configure is not None:
        configure(world)
    await world.ready(always=("search", TOOL), **sign_in)
    binding, tools = await world.listed()
    providers = binding.gateway._project_servers
    door = providers._door
    rows, staged = UploadRows(), Staged(scanned, deleted)

    class Files:
        async def fetch_link(self, owner, ref, copy_key, seconds):
            assert owner == "ana" and ref == FILE["staged_ref"] and copy_key and seconds <= 600
            staged.proofs.append(copy_key)
            return "/checked-copy"

    door._staged, door._scan = upload.StagedFiles(load=staged.load, delete=staged.drop), staged.scan
    providers._uploads = execution.OwnerUpload(door=door, files=Files(), records=rows)
    [loan] = world.records.rows.values()
    id, mark = "upload_act_number_02", "upload_call_mark_02"
    await rows.slot(id=id, staged_ref=FILE["staged_ref"], loan=loan, access_id=world.card().access_id, client_id=binding.caller.client_id)
    first = {"tool": tools["search"].name, "arguments": {"text": "begin"}}
    last = {"tool": tools[TOOL].name, "arguments": {"text": "{{file}}"}}
    body = {"phase": "start", "id": id, "call": mark, "act": act(first=first, last=last), **({"client_capabilities": words} if words else {})}
    world.waiting.upload_site_allowed = _allowed

    async def phase(**extra):
        binding.gateway.keep(keeps=True, candidate="w_" + "a" * 32, waiting_id="")
        answer = await binding.gateway.call_tool(binding.caller, tool_name=execution.UPLOAD_PHASE_TOOL,
                                                 arguments={**body, **extra}, invocation_id=id)
        return answer.result.structured_content

    return world, rows, staged, loan, phase, providers


async def _allowed(**_):
    return True


@pytest.mark.parametrize("sign_in", [NO_END, DAYS_30], ids=["no end", "30 days"])
def test_owner_with_both_words_sends_a_file_to_the_end(tmp_path, sign_in):
    async def body():
        world, rows, staged, loan, phase, providers = await setup(tmp_path, words=BOTH, **sign_in)
        grant_answer = await phase()
        assert grant_answer["ok"], grant_answer
        grant = opened(world.key, grant_answer["permit"])
        assert grant["kind"] == "upload_first" and grant["checked"]["sha256"] == FILE["sha256"]
        assert opened(world.key, grant["permit"])["version"] == 4
        ends = datetime.fromisoformat(grant["end"])
        assert 0 < (ends - datetime.now(timezone.utc)).total_seconds() <= 600, "ten minutes, not a date from 1970"
        destination = {"receipt": grant["receipt"], "host": "notes.example"}
        address = {**destination, "address_sha256": "b" * 64}
        transfer = await phase(phase="bytes", **address)
        assert transfer["ok"], transfer
        assert opened(world.key, transfer["permit"])["kind"] == "upload_bytes"
        await providers.claim_checked_upload("ana", FILE["staged_ref"], staged.proofs[0], DATA)
        proof = json.loads(staged.proofs[0])
        assert len(proof) == 8 and proof[-1] is True, "the word is in the proof of the copy"
        finish = await phase(phase="last", file_id="fixture-id", **destination)
        assert finish["ok"], finish
        answer = opened(world.key, finish["permit"])
        assert answer["kind"] == "upload_last"
        last_permit = opened(world.key, answer["permit"])
        assert last_permit["version"] == 4 and last_permit["arguments"] == {"text": "fixture-id"}
        assert (await phase(phase="report", outcome="sent", **address))["ok"]
        assert world.server.seen == [] and staged.deleted == [("ana", FILE["staged_ref"])]
    go(body())


@pytest.mark.parametrize("sign_in", [NO_END, DAYS_30], ids=["no end", "30 days"])
def test_the_file_way_needs_the_word_and_says_so(tmp_path, sign_in):
    async def body():
        world, rows, staged, loan, phase, _providers = await setup(tmp_path, words=ONE, **sign_in)
        refused = await phase()
        assert not refused["ok"] and refused["reason"] == upload.NEEDS_ACCESS, refused
        assert world.server.seen == [] and rows.row is None
    go(body())


def test_a_teammate_is_refused_the_file_way_even_with_the_shared_switch(tmp_path):
    async def body():
        def teammate(world):
            world.modes["https://notes.example/mcp"] = "project"
            world.shared_connectors_on_machines = True
            world.person = "ben"

        world, rows, staged, loan, phase, _providers = await setup(tmp_path, words=BOTH, configure=teammate, own_agents=False, **NO_END)
        refused = await phase()
        # the owner's machine is the first gate: the teammate has none for this account, so nothing is started
        assert not refused["ok"] and refused["reason"] == upload.NEEDS_MACHINE, refused
        assert rows.row is None and staged.proofs == [] and world.server.seen == []
    go(body())


@pytest.mark.parametrize("change", ["access withdrawn", "card changed"])
def test_after_the_first_call_a_withdrawn_access_or_changed_card_sends_nothing_more(tmp_path, change):
    async def body():
        world, rows, staged, loan, phase, _providers = await setup(tmp_path, words=BOTH, **NO_END)
        grant = opened(world.key, (await phase())["permit"])
        if change == "access withdrawn":
            loan["ended_at"] = "now"
        else:
            loan["revision"] += 1
        destination = {"receipt": grant["receipt"], "host": "notes.example"}
        transfer = await phase(phase="bytes", **destination, address_sha256="b" * 64)
        assert not transfer["ok"] and "permit" not in transfer, transfer
        assert staged.proofs == [] and world.server.seen == []
    go(body())


def test_the_access_is_in_no_log_no_error_and_no_stored_row(tmp_path, caplog):
    import logging

    async def body():
        caplog.set_level(logging.DEBUG)
        world, rows, staged, loan, phase, _providers = await setup(tmp_path, words=BOTH, **NO_END)
        grant_answer = await phase()
        seen = [json.dumps(grant_answer, default=str), json.dumps(world.kept_rows, default=str),
                json.dumps({k: v for k, v in (rows.row or {}).items()}, default=str), json.dumps(loan, default=str)]
        seen += [record.getMessage() for record in caplog.records]
        for text in seen:
            assert MARK not in text
        refused = await phase(phase="bytes", receipt="not-the-receipt", host="notes.example", address_sha256="c" * 64)
        assert MARK not in json.dumps(refused, default=str)
        assert MARK not in "\n".join(record.getMessage() for record in caplog.records)
    go(body())


def test_a_copy_proof_from_before_the_word_does_not_open_the_no_end_access(tmp_path):
    import secrets

    async def body():
        world, rows, staged, loan, phase, providers = await setup(tmp_path, words=BOTH, **NO_END)
        assert (await phase())["ok"]
        # the proof a client had before the word: seven parts, and the same copy, the same tools and the same revision
        legacy = json.dumps([secrets.token_urlsafe(24), loan["incarnation"], loan["revision"], "search",
                             loan["tools"]["search"], loan["tools"][TOOL], False], separators=(",", ":"))
        rows.row.update(phase="bytes_allowed", copy_key=call_permit.report_hash(legacy))
        with pytest.raises(upload.ProjectAccountRefused) as refused:
            await providers.claim_checked_upload("ana", FILE["staged_ref"], legacy, DATA)
        assert refused.value.reason == upload.NEEDS_ACCESS, refused.value.reason
        assert world.server.seen == [] and rows.row["phase"] == "failed"
    go(body())
