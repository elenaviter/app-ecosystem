# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

import hashlib
from dataclasses import replace

import pytest
from connection_hub.delegated_gateway import DelegatedGatewayError
from connection_hub.remote_mcp import AUTH_BEARER, AUTH_OAUTH

from hub_services import hub_service
from test_always_at_an_added_service import TOOL
from test_call_permit import Machine, opened, signed_in
from test_project_servers import go

upload = hub_service("upload_act")

DATA = b"the bytes visible to the account owner"
FILE = {"staged_ref": "staged:fixture", "filename": "notes.txt", "size": len(DATA), "sha256": hashlib.sha256(DATA).hexdigest()}


def act(**given):
    return {"first": {"tool": "search", "arguments": {"text": "begin"}},
            "last": {"tool": TOOL, "arguments": {"text": "{{file}}"}}, "files": [FILE],
            "method": "POST", "id_label": "File ID", **given}


def test_upload_id_fills_only_one_whole_placeholder():
    last = {"tool": TOOL, "arguments": {"files": [{"id": "{{file}}", "title": "Notes"}], "text": "Document for the team"}}
    saved = upload.UploadAct.read(act(last=last))
    assert saved.final_arguments("item-A") == {"files": [{"id": "item-A", "title": "Notes"}], "text": "Document for the team"}
    assert saved.last.arguments == last["arguments"]
    with pytest.raises(upload.ProjectAccountRefused):
        saved.final_arguments("id and additional words")
    with pytest.raises(upload.ProjectAccountRefused):
        upload.UploadAct.read(act(last={"tool": TOOL, "arguments": {"text": "No slot"}}))
    with pytest.raises(upload.ProjectAccountRefused):
        upload.UploadAct.read(act(last={"tool": TOOL, "arguments": {"text": "{{file}}{{file}}"}}))
    saved = upload.UploadAct.read(act(last={"tool": TOOL, "arguments": {"body": ["README: {{file}}"]}}))
    assert saved.final_arguments("item-A") == {"body": ["README: item-A"]}


@pytest.mark.parametrize("always, asks", [((), True), ((TOOL,), True), ((TOOL, "search"), False)])
def test_both_tools_are_checked_before_the_first_call(tmp_path, always, asks):
    async def body():
        world = Machine(tmp_path)
        world.modes["https://notes.example/mcp"] = "project"
        await world.ready(always=always, own_agents=False)
        [loan] = world.records.rows.values()
        door = world.door()
        binding = await world.binding()
        args = {"access_id": world.card().access_id, "client_id": binding.caller.client_id, "loan_id": loan["loan_id"],
                "act": upload.UploadAct.read(act()), "digests": (loan["tools"]["search"], loan["tools"][TOOL])}
        _connector, _loan, needs_approval = await door.upload_machine(**args)
        assert needs_approval is asks
        loan["tools"].pop(TOOL)
        with pytest.raises(upload.ProjectAccountRefused, match="project_server_tool_not_given"):
            await door.upload_machine(**args)
        assert world.server.seen == []
    go(body())


@pytest.mark.parametrize("change, reason", [("other person", upload.NEEDS_MACHINE), ("other machine", upload.NEEDS_MACHINE),
                                              ("typed key", upload.NEEDS_ACCESS), ("no expiry", upload.NEEDS_ACCESS)])
def test_upload_preserves_owner_machine_route(tmp_path, change, reason):
    async def body():
        world = Machine(tmp_path)
        world.modes["https://notes.example/mcp"] = "project"
        mode = {"credential_mode": AUTH_OAUTH, "credential_value": signed_in(ends_in=0 if change == "no expiry" else 3000)}
        if change == "typed key":
            mode = {"credential_mode": AUTH_BEARER, "credential_value": "a-typed-in-key"}
        await world.ready(own_agents=False, **mode)
        [loan] = world.records.rows.values()
        if change == "other person":
            world.person = "ben"
        if change == "other machine":
            world.said_key = ""
        binding = await world.binding()
        with pytest.raises(upload.ProjectAccountRefused, match=reason):
            await world.door().upload_machine(access_id=world.card().access_id, client_id=binding.caller.client_id,
                                              loan_id=loan["loan_id"], act=upload.UploadAct.read(act()),
                                              digests=(loan["tools"]["search"], loan["tools"][TOOL]))
        assert world.server.seen == []
    go(body())


def test_waiting_upload_cannot_use_a_teammates_machine(tmp_path):
    async def body():
        world = Machine(tmp_path)
        world.modes["https://notes.example/mcp"] = "project"
        world.shared_connectors_on_machines = True
        await world.ready(own_agents=False)
        [loan] = world.records.rows.values()
        world.person = "ben"
        binding = await world.binding()
        door = world.door()
        row = {"access_id": world.card().access_id, "client_id": binding.caller.client_id,
               "project_ref": loan["project_ref"], "loan_id": loan["loan_id"], "incarnation": loan["incarnation"],
               "tool": "search", "digest": loan["tools"]["search"]}
        assert not await door.is_off(row)
        row["upload"] = {"revision": loan["revision"], "last_tool": TOOL, "last_digest": loan["tools"][TOOL]}
        assert await door.is_off(row)
        assert world.server.seen == []
    go(body())


def test_upload_uses_the_owned_platform_slot(tmp_path):
    from urllib.parse import parse_qs, urlsplit

    from kdcube_ai_app.apps.chat.sdk.integrations import file_staging

    files = hub_service("upload_act_files")

    async def secret():
        return "a-synthetic-purpose-specific-key"

    async def chunks():
        yield DATA[:10]
        yield DATA[10:]

    claimed = set()

    async def claim(*, lender_subject, staged_ref):
        value = (lender_subject, staged_ref)
        if value in claimed:
            return False
        claimed.add(value)
        return True

    async def body():
        staged = files.UploadFiles(root=lambda: tmp_path, secret=secret, tenant="tenant", project="board", bundle="hub")
        slot = await staged.slot("ana", FILE["filename"])
        ref = slot["staged_ref"]
        token, = parse_qs(urlsplit(slot["upload_url"]).query)["upload_token"]
        assert await staged.stage(ref, token, chunks(), claim) == {"ok": True, "staged_ref": ref, "size_bytes": len(DATA)}
        assert await file_staging.load_staged_a(tmp_path, ref, owner=staged.owner("ana")) == (FILE["filename"], DATA)
        with pytest.raises(FileNotFoundError):
            await file_staging.load_staged_a(tmp_path, ref, owner=staged.owner("ben"))
        with pytest.raises(upload.ProjectAccountRefused, match=upload.INVALID):
            await staged.token_claims(ref, token, writes=False)
        with pytest.raises(upload.ProjectAccountRefused, match="waiting_call_file_gone"):
            await staged.stage(ref, token, chunks(), claim)
    go(body())


@pytest.mark.parametrize("endpoint, destination, allowed", [
    ("https://mcp.slack.com/mcp", "files.slack.com", True),
    ("https://mcp.slack.com/mcp", "evilslack.com", False),
    ("https://mcp.slack.com/mcp", "slack.com.example.org", False),
    ("https://first.github.io/mcp", "second.github.io", False),
    ("https://first.github.io/mcp", "files.first.github.io", True),
    ("https://aws.amazon.com/mcp", "files.aws.amazon.com", True),
    ("https://amazonaws.com/mcp", "another.s3.amazonaws.com", False),
    ("https://example.invalid/mcp", "files.example.invalid", False),
    ("https://example.invalid/mcp", "EXAMPLE.INVALID.", True),
])
def test_site_requires_whole_labels_and_private_suffixes(endpoint, destination, allowed):
    sites = hub_service("upload_act_site")
    assert sites.within(*sites.own_site(endpoint), destination) is allowed


@pytest.mark.parametrize("host", ["１２７.0.0.1", "169。254。169。254", "127.1", "0x7f.1", "2130706433"])
def test_site_refuses_nonpublic_numeric_hosts(host):
    sites = hub_service("upload_act_site")
    with pytest.raises(upload.ProjectAccountRefused, match=sites.INVALID_SITE):
        sites.checked_host(host)


@pytest.mark.parametrize("host, site", [
    # Domain and wildcard cases from https://github.com/publicsuffix/list/blob/master/tests/test_psl.txt (CC0).
    ("WwW.example.COM", ("example.com", True)), ("c.mm", ("c.mm", False)),
    ("a.b.c.mm", ("b.c.mm", True)), ("www.city.kobe.jp", ("city.kobe.jp", True)),
    ("www.www.ck", ("www.ck", True)), ("www.食狮.公司.cn", ("xn--85x722f.xn--55qx5d.cn", True)),
    ("co.uk", ("co.uk", False)), ("files.slack.com.", ("slack.com", True)),
    ("93.184.216.34", ("93.184.216.34", False)),
])
def test_site_public_suffix_rule_cases(host, site):
    assert hub_service("upload_act_site").own_site("https://" + host + "/mcp") == site


class UploadRows:
    def __init__(self):
        self.row = None
        self.files = set()

    @staticmethod
    def place(id, staged_ref, loan, access_id, client_id):
        return (id, staged_ref, loan["loan_id"], loan["incarnation"], access_id, client_id)

    async def slot(self, *, id, staged_ref, loan, access_id, client_id):
        self.files.add(self.place(id, staged_ref, loan, access_id, client_id))

    async def owns_copy(self, *, id, staged_ref, loan, access_id, client_id):
        return self.place(id, staged_ref, loan, access_id, client_id) in self.files

    async def begin(self, *, loan, consume_approval=None, **row):
        if self.row is not None:
            return False
        if consume_approval is not None and not await consume_approval(None):
            raise upload.ProjectAccountRefused("project_waiting_call_over")
        self.row = {**row, "loan_id": loan["loan_id"], "lender_subject": loan["lender_subject"], "phase": "first_allowed", "host": ""}
        return True

    async def read(self, **where):
        return dict(self.row) if self.row and all(self.row[k] == v for k, v in where.items()) else None

    async def advance(self, *, next_phase, next_receipt, host="", outcome="", copy_key="", waiting_id="", address_sha256="",
                      consume_approval=None, loan=None, **where):
        if not await self.read(**where):
            return None
        if consume_approval is not None and not await consume_approval(None):
            raise upload.ProjectAccountRefused("project_waiting_call_over")
        self.row.update(phase=next_phase, receipt=next_receipt, outcome=outcome, host=host or self.row["host"],
                        copy_key=copy_key or self.row["copy_key"], waiting_id=waiting_id or self.row["waiting_id"], address_sha256=address_sha256)
        return dict(self.row)

    async def pending_copy(self, **where):
        return await self.read(phase="bytes_allowed", **where)

    async def claim_copy(self, *, loan, **where):
        if not await self.pending_copy(**where):
            return False
        self.row["phase"] = "copy_claimed"
        return True

    async def dropped(self, **where):
        assert await self.read(**where) is not None
        self.row["dropped"] = True


def test_an_old_client_gets_an_update_explanation_for_a_waiting_upload(tmp_path):
    execution = hub_service("upload_act_execution")

    async def load(owner, ref):
        assert (owner, ref) == ("ana", FILE["staged_ref"])
        return FILE["filename"], DATA

    async def scan(contents):
        assert contents == [DATA]

    async def body():
        world = Machine(tmp_path)
        await world.ready(always=())
        binding, tools = await world.listed()
        providers = binding.gateway._project_servers
        door = providers._door
        rows = UploadRows()
        door._staged, door._scan = upload.StagedFiles(load=load), scan
        providers._uploads = execution.OwnerUpload(door=door, files=None, records=rows)
        [loan] = world.records.rows.values()
        upload_id = "upload_for_old_client"
        await rows.slot(id=upload_id, staged_ref=FILE["staged_ref"], loan=loan,
                        access_id=world.card().access_id, client_id=binding.caller.client_id)
        first = {"tool": tools["search"].name, "arguments": {"text": "begin"}}
        last = {"tool": tools[TOOL].name, "arguments": {"text": "{{file}}"}}
        answer = await binding.gateway.call_tool(
            binding.caller, tool_name=execution.UPLOAD_PHASE_TOOL, invocation_id=upload_id,
            arguments={"phase": "start", "id": upload_id, "call": "upload_call_mark_01",
                       "act": act(first=first, last=last)},
        )
        assert answer.result.is_error
        refusal = answer.result.structured_content
        assert refusal["reason"] == "project_needs_newer_pb"
        assert refusal["message"] == (
            "This account's owner is asked before this tool runs, and the program on this machine is too old "
            "for that. Nothing was done. Ask your person to update it."
        )
        assert not world.waiting.rows and rows.row is None and not world.server.seen

    go(body())


@pytest.mark.parametrize(("once", "withdraw", "stops_at"), [
    (False, "", ""), (True, "", ""),
    (False, "loan", "copy"), (True, "loan", "finish"),
    (False, "policy", "copy"), (False, "policy", "finish"),
    (False, "card", "bytes"), (False, "card", "copy"), (True, "card", "finish"), (True, "gateway-card", "finish"),
    (False, "host", "copy"), (False, "host", "finish"),
    (False, "revision", "bytes"), (False, "revision", "copy"), (False, "revision", "finish"),
    (False, "routes", "finish"),
])
def test_owner_machine_gets_scanned_bytes_and_no_provider_call_from_hub(tmp_path, monkeypatch, once, withdraw, stops_at):
    execution = hub_service("upload_act_execution")
    scanned, deleted, proofs = [], [], []

    async def body():
        world = Machine(tmp_path)
        await world.ready(always=() if once else ("search", TOOL))
        binding, tools = await world.listed()
        providers = binding.gateway._project_servers
        door = providers._door
        rows = UploadRows()

        async def load(owner, ref):
            assert owner == "ana" and ref == FILE["staged_ref"]
            return FILE["filename"], DATA

        async def scan(contents):
            scanned.extend(contents)

        async def drop(owner, ref):
            deleted.append((owner, ref))

        class Files:
            async def fetch_link(self, owner, ref, copy_key, seconds):
                assert owner == "ana" and ref == FILE["staged_ref"] and copy_key and seconds <= 300
                proofs.append(copy_key)
                return "/checked-copy"

        door._staged, door._scan = upload.StagedFiles(load=load, delete=drop), scan
        providers._uploads = execution.OwnerUpload(door=door, files=Files(), records=rows)
        [loan] = world.records.rows.values()
        id, mark = "upload_act_number_01", "upload_call_mark_01"
        await rows.slot(id=id, staged_ref=FILE["staged_ref"], loan=loan,
                        access_id=world.card().access_id, client_id=binding.caller.client_id)
        first = {"tool": tools["search"].name, "arguments": {"text": "begin"}}
        last = {"tool": tools[TOOL].name, "arguments": {"text": "{{file}}"}}
        body = {"phase": "start", "id": id, "call": mark, "act": act(first=first, last=last)}

        async def consume(_connection, name, question):
            return await world.waiting.use(name, question)

        world.waiting.use_on = consume
        host_permission = True

        async def host_allowed(**_):
            return host_permission

        world.waiting.upload_site_allowed = host_allowed

        async def missing_card(*_):
            return None

        def remove_permission():
            nonlocal host_permission
            if withdraw == "loan":
                loan["ended_at"] = "now"
            elif withdraw == "policy":
                loan["ways"][TOOL]["always"] = False
            elif withdraw in ("card", "gateway-card"):
                door._composition = missing_card
                if withdraw == "gateway-card":
                    binding.gateway._cards.read_current = missing_card
            elif withdraw == "host":
                host_permission = False
            elif withdraw == "revision" and stops_at != "copy":
                find = door._found

                async def reapproved_after_routing(*scope):
                    door._found = find
                    loan["revision"] += 1
                    return await find(*scope)

                door._found = reapproved_after_routing
            elif withdraw in ("revision", "routes"):
                loan["revision"] += 1

        async def phase(*, waiting="", **extra):
            binding.gateway.keep(keeps=True, candidate="w_" + "a" * 32, waiting_id=waiting)
            answer = await binding.gateway.call_tool(binding.caller, tool_name=execution.UPLOAD_PHASE_TOOL,
                                                     arguments={**body, **extra}, invocation_id=id)
            return answer.result.structured_content

        waiting = ""
        if once:
            question = await phase()
            waiting = question["waiting"]["id"]
            assert scanned == [DATA] and rows.row is None

            async def outside(_row, _arguments):
                return []

            people = hub_service("waiting_calls").WaitingCallsForPeople(
                calls=world.waiting, secret=world.secret, tell=world.hear, outside=outside,
                off=door.is_off, staged=door._staged)
            arguments = body["act"]
            shown = await people.look(owner="ana", name=waiting, arguments=arguments)
            assert shown["same"] is True, shown
            assert shown["mark"] and shown["shown_files"] == ["files"]

            lender_role = door._lender_role
            machine_withdrawn = iter((False, True))

            async def withdraw_at_finishing_tool(*given, **about):
                role = await lender_role(*given, **about)
                if about.get("agent_card") and next(machine_withdrawn):
                    return replace(role, machine_key="")
                return role

            with monkeypatch.context() as permissions:
                permissions.setattr(door, "_lender_role", withdraw_at_finishing_tool)
                withdrawn = await people.look(owner="ana", name=waiting, arguments=arguments)
                assert withdrawn["off"] is True and withdrawn["mark"] == ""

            assert await people.answer(owner="ana", name=waiting, answer="approve", mark=shown["mark"],
                                       arguments=arguments) == {"ok": True, "state": "approved"}
        result = await phase(waiting=waiting)
        assert result["ok"] and result["permit"]["id"] == id, result
        grant = opened(world.key, result["permit"])
        assert grant["kind"] == "upload_first" and grant["site"] == "notes.example"
        assert grant["checked"]["sha256"] == FILE["sha256"] and grant["checked"]["size"] == len(DATA)
        assert "checked_url" not in grant["checked"] and "last_call" not in grant
        assert opened(world.key, grant["permit"])["tool"] == "search"
        assert not (await phase(waiting=waiting))["ok"]
        host = "files.other.example" if withdraw == "host" else "notes.example"
        destination = {"receipt": grant["receipt"], "host": host}
        address = {**destination, "address_sha256": "b" * 64}
        if stops_at == "bytes":
            remove_permission()
        transfer = await phase(phase="bytes", **address)
        if stops_at == "bytes":
            assert not transfer["ok"] and "permit" not in transfer, transfer
            expected = "project_upload_permission_changed" if withdraw == "revision" else "project_server_tool_not_given"
            assert transfer["reason"] == expected, transfer
            assert rows.row["phase"] == "failed" and rows.row["dropped"]
            assert proofs == [] and world.server.seen == [] and deleted == [("ana", FILE["staged_ref"])]
            return
        approved_bytes = opened(world.key, transfer["permit"])
        assert approved_bytes["kind"] == "upload_bytes"
        assert approved_bytes["checked"]["checked_url"] == "/checked-copy"
        assert approved_bytes["checked"]["host"] == host and "permit" not in approved_bytes
        assert not (await phase(phase="bytes", **address))["ok"]

        if stops_at == "copy":
            remove_permission()
            with pytest.raises(upload.ProjectAccountRefused) as refused:
                await providers.claim_checked_upload("ana", FILE["staged_ref"], proofs[0], DATA)
            assert refused.value.reason and refused.value.reason != "project_upload_act_over"
            assert rows.row["phase"] == "failed" and rows.row["dropped"]
            assert world.server.seen == [] and deleted == [("ana", FILE["staged_ref"])]
            return

        await providers.claim_checked_upload("ana", FILE["staged_ref"], proofs[0], DATA)
        with pytest.raises(upload.ProjectAccountRefused):
            await providers.claim_checked_upload("ana", FILE["staged_ref"], proofs[0], DATA)
        if stops_at == "finish":
            remove_permission()
        if withdraw == "gateway-card":
            with pytest.raises(DelegatedGatewayError, match="card_not_found"):
                await phase(phase="last", file_id="fixture-id", **{**destination, "receipt": "another-receipt"})
            assert rows.row["phase"] == "copy_claimed"
            with pytest.raises(DelegatedGatewayError, match="card_not_found"):
                await phase(phase="last", file_id="fixture-id", **destination)
            assert rows.row["phase"] == "failed" and rows.row["dropped"]
            assert world.server.seen == [] and deleted == [("ana", FILE["staged_ref"])]
            return
        finish = await phase(phase="last", file_id="fixture-id", **destination)
        if stops_at == "finish":
            assert not finish["ok"] and "permit" not in finish, finish
            if withdraw == "revision":
                assert finish["reason"] == "project_upload_permission_changed", finish
            if withdraw == "routes":
                assert finish["reason"] == "project_server_tool_not_given", finish
                denied = await phase(phase="report", outcome="failed", **{**address, "receipt": "another-receipt"})
                assert not denied["ok"] and rows.row["phase"] == "copy_claimed"
            if withdraw == "card":
                assert rows.row["phase"] == "failed", finish
            if finish["reason"] == "project_server_tool_not_given":
                # Once the routes disappear the native client attempts its report using the original receipt.
                report = await phase(phase="report", outcome="failed", act={}, **address)
                if withdraw == "card":
                    assert not report["ok"], report
                else:
                    assert report["ok"], report
            assert rows.row["phase"] == "failed", finish
            assert rows.row["dropped"] and world.server.seen == [] and deleted == [("ana", FILE["staged_ref"])]
            return
        answer = opened(world.key, finish["permit"])
        assert answer["kind"] == "upload_last"
        assert opened(world.key, answer["permit"])["arguments"] == {"text": "fixture-id"}
        assert not (await phase(phase="last", file_id="fixture-id", **destination))["ok"]
        assert (await phase(phase="report", outcome="sent", **address))["ok"]
        assert rows.row["host"] == "notes.example" and rows.row["dropped"]
        assert rows.row["sha256"] == FILE["sha256"] and rows.row["size"] == FILE["size"]
        assert rows.row["address_sha256"] == "b" * 64
        assert world.server.seen == [] and deleted == [("ana", FILE["staged_ref"])]
    go(body())
