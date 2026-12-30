# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Authority for a single upload carried out on the account owner's machine."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import re
import secrets
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any

from connection_hub.delegated_credentials.card_succession import asserted_session

from . import call_fields, call_permit, upload_act, upload_act_site, upload_act_store
from .each_time import with_tick
from .project_account_use import ProjectAccountRefused
from .staged_files import kept
from .upload_act_files import UploadFiles
from .waiting_calls import FAILED, SENDING, SENT, UNKNOWN, Kept, checksum, is_id, upload_of

if TYPE_CHECKING:
    from .project_server_use import ProjectServerDoor

UPLOAD_PHASE_TOOL = "connection_hub_upload_phase"
GRANT_SECONDS = 600
_OVER = "project_upload_act_over"
_CHANGED = "project_upload_permission_changed"
_HOST_OVER = "project_upload_host_permission_ended"
_ID = re.compile(r"[A-Za-z0-9_-]{16,128}")
_SHA256 = re.compile(r"[0-9a-f]{64}")


@dataclass(frozen=True, repr=False)
class Request:
    access_id: str
    client_id: str
    loan_id: str
    id: str
    call: str
    raw: Mapping[str, Any]
    act: upload_act.UploadAct
    digests: tuple[str, str]
    kept: Kept
    long_access: bool
    endless: bool = False   # both words: the owner's access that names no end may be the machine's, for this act only

    @property
    def scope(self) -> dict[str, str]:
        return {"access_id": self.access_id, "client_id": self.client_id}


class OwnerUpload:
    def __init__(self, *, door: ProjectServerDoor, files: UploadFiles, records: upload_act_store.PostgresUploadActs) -> None:
        self._door, self._files, self._records = door, files, records

    async def slot(self, request: Request) -> dict[str, Any]:
        _connector, loan, _asks = await self._allowed(request)
        slot = await self._files.slot(loan["lender_subject"], request.act.file["filename"])
        await self._records.slot(id=request.id, staged_ref=slot["staged_ref"], loan=loan, **request.scope)
        return {"ok": True, "ret": slot}

    async def start(self, request: Request) -> dict[str, Any]:
        connector, loan, asks = await self._allowed(request)
        if await self._records.read(id=request.id, **request.scope) is not None:
            raise ProjectAccountRefused(_OVER)
        site, subdomains = upload_act_site.own_site(connector.endpoint)
        place = {"id": request.id, "staged_ref": request.act.file["staged_ref"], **request.scope}
        if not await self._records.owns_copy(loan=loan, **place):
            raise ProjectAccountRefused("waiting_call_file_gone")
        checked = await upload_act.CheckedFile.scan(self._door._staged, self._door._scan, loan["lender_subject"], request.act.file)
        # Ownership and the two tool decisions may have changed while the scanner read the bytes.
        connector, loan, asks = await self._allowed(request)
        if not await self._records.owns_copy(loan=loan, **place):
            raise ProjectAccountRefused("waiting_call_file_gone")
        if upload_act_site.own_site(connector.endpoint) != (site, subdomains):
            raise ProjectAccountRefused("project_server_tool_changed")
        access = await self._access(request, loan, connector)
        binding = await self._binding(request, loan, site, subdomains)
        used, consent = "", None
        if asks or request.kept.waiting_id:
            used, consent = await self._approval(request, loan, connector, site, subdomains)
        now = datetime.now(timezone.utc)
        until = now + timedelta(seconds=GRANT_SECONDS)
        if not access.endless:   # an access that names no end has no end to keep the grant within
            until = min(until, datetime.fromtimestamp(access.ends_at, timezone.utc))
        receipt = secrets.token_urlsafe(32)
        mode = "once" if asks or used else "always"
        inside = {"kind": "upload_first", "call": request.call,
                  "id": request.id, "receipt": receipt, "first": request.act.first.tool, "last": request.act.last.tool,
                  "method": request.act.method, "site": site, "subdomains": subdomains, "end": until.isoformat(),
                  "checked": self._checked(request, checked), "permit": self._tool_permit(request, loan, connector, access, last=False)}
        if not await self._records.begin(id=request.id, loan=loan, binding=binding, staged_ref=request.act.file["staged_ref"],
                                         receipt=call_permit.report_hash(receipt), until=until, mode=mode,
                                         waiting_id=used, copy_key="",
                                         reference_name=request.act.id_label, last_tool=request.act.last.tool,
                                         sha256=checked.sha256, size=checked.size, consume_approval=consent, **request.scope):
            raise ProjectAccountRefused(_OVER)
        try:
            await self._count(loan, connector, request.act)
        except ProjectAccountRefused:
            await self.report(id=request.id, receipt=receipt, outcome=FAILED, host="", address_sha256="", **request.scope)
            raise
        return self._envelope(request, loan, inside)

    async def transfer(self, request: Request, receipt: str, host: str, address_sha256: str) -> dict[str, Any]:
        row, connector, loan, asks = await self._follow(request, receipt, upload_act_store.FIRST)
        site, subdomains = upload_act_site.own_site(connector.endpoint)
        host = upload_act_site.checked_host(host)
        if not isinstance(address_sha256, str) or not _SHA256.fullmatch(address_sha256):
            raise ProjectAccountRefused(upload_act.INVALID)
        used, consent = "", None
        if not upload_act_site.within(site, subdomains, host) and (
            request.kept.waiting_id or asks or not await self._door._waiting.upload_site_allowed(loan=loan, host=host)
        ):
            if row["waiting_id"] and not request.kept.waiting_id:
                await self._door._waiting.end(row["waiting_id"], FAILED)
            used, consent = await self._approval(request, loan, connector, host, False, new_host=True, remember=not asks, expires=row["until"])
        checked = await upload_act.CheckedFile.scan(self._door._staged, self._door._scan, loan["lender_subject"], request.act.file)
        row, _connector, loan, _asks = await self._follow(request, receipt, upload_act_store.FIRST)
        proof = json.dumps([secrets.token_urlsafe(24), loan["incarnation"], loan["revision"], request.act.first.tool,
                            *request.digests, request.long_access, request.endless], separators=(",", ":"), ensure_ascii=True)
        seconds = min(upload_act.TRANSFER_SECONDS, int((row["until"] - datetime.now(timezone.utc)).total_seconds()))
        if seconds < 1:
            raise ProjectAccountRefused(_OVER)
        checked_url = await self._files.fetch_link(loan["lender_subject"], row["staged_ref"], proof, seconds)
        until = min(row["until"], datetime.now(timezone.utc) + timedelta(seconds=seconds))
        inside = {"kind": "upload_bytes", "id": request.id, "call": request.call, "end": until.isoformat(),
                  "checked": {**self._checked(request, checked), "checked_url": checked_url, "host": host, "until": until.isoformat()}}
        if not await self._advance(row, upload_act_store.BYTES, host=host, address_sha256=address_sha256,
                                   copy_key=call_permit.report_hash(proof), waiting_id=used, consume_approval=consent, loan=loan):
            raise ProjectAccountRefused(_OVER)
        return self._envelope(request, loan, inside)

    async def claim_copy(self, owner: str, ref: str, proof: str, content: bytes) -> None:
        # The public link arrived with a signed, copy-specific proof. Recover the exact actor and verify their current authority.
        copy_key = call_permit.report_hash(proof)
        row = await self._records.pending_copy(lender_subject=owner, staged_ref=ref, copy_key=copy_key)
        if row is None:
            raise ProjectAccountRefused(_OVER)
        try:
            observed = await asyncio.to_thread(lambda: hashlib.sha256(content).hexdigest())
            if len(content) != row["size"] or not hmac.compare_digest(observed, row["sha256"]):
                raise ProjectAccountRefused("project_call_files_are_others")
            parts = json.loads(proof)
            _nonce, incarnation, revision, first, first_digest, last_digest, long_access = parts[:7]
            endless = parts[7] if len(parts) > 7 else False   # a proof given before this word has no such part
            if type(endless) is not bool:
                raise ProjectAccountRefused(_CHANGED)
            connector, loan, asks = await self._door.upload_rights(
                access_id=row["access_id"], client_id=row["client_id"], loan_id=row["loan_id"], first=first, last=row["last_tool"],
                digests=(first_digest, last_digest), disconnect_discard=long_access, endless=endless)
            if (loan["incarnation"], loan["revision"]) != (incarnation, revision):
                raise ProjectAccountRefused(_CHANGED)
            await self._host_right(row, connector, loan, asks)
            claimed = await self._records.claim_copy(lender_subject=owner, staged_ref=ref, copy_key=copy_key, loan=loan)
        except ProjectAccountRefused:
            await self._ended(row, FAILED)
            raise
        if not claimed:
            raise ProjectAccountRefused(_OVER)
        await self._drop_copy(row)

    async def last(self, request: Request, receipt: str, host: str, file_id: str) -> dict[str, Any]:
        row, connector, loan, asks = await self._follow(request, receipt, upload_act_store.COPY)
        if row["host"] != upload_act_site.checked_host(host):
            raise ProjectAccountRefused(upload_act_site.INVALID_SITE)
        try:
            await self._host_right(row, connector, loan, asks)
            final = request.act.final_arguments(file_id)
            schema = next((one.input_schema for one in connector.tools if one.name == request.act.last.tool), None)
            call_fields.check(schema, final, strict=True)
            access = await self._access(request, loan, connector)
        except ProjectAccountRefused:
            await self._ended(row, FAILED)
            raise
        inside = {"kind": "upload_last", "id": request.id, "call": request.call, "end": row["until"].isoformat(),
                  "permit": self._tool_permit(request, loan, connector, access, last=True, arguments=final)}
        if not await self._advance(row, upload_act_store.LAST, loan=loan):
            raise ProjectAccountRefused(_OVER)
        return self._envelope(request, loan, inside)

    async def close_withdrawn(self, *, id: str, access_id: str, client_id: str, receipt: str) -> None:
        """End this receipted act if the Hub can no longer resolve its Card and Control."""
        row = await self._receipted(id=id, access_id=access_id, client_id=client_id, receipt=receipt)
        if row is None or row["phase"] in (FAILED, SENT, UNKNOWN):
            return
        try:
            await self._door._card(access_id=access_id, client_id=client_id)
        except ProjectAccountRefused as refusal:
            if refusal.reason in ("agent_card_not_valid", "agent_card_has_no_project") and not refusal.retryable:
                # The last tool may already be on the wire if its permit left the Hub.
                await self._ended(row, UNKNOWN if row["phase"] == upload_act_store.LAST else FAILED)

    async def _receipted(self, *, id: str, access_id: str, client_id: str, receipt: str) -> dict[str, Any] | None:
        row = await self._records.read(id=id, access_id=access_id, client_id=client_id)
        if row is not None and hmac.compare_digest(row["receipt"], call_permit.report_hash(receipt)):
            return row
        return None

    async def report(self, *, id: str, access_id: str, client_id: str, receipt: str,
                     outcome: str, host: str, address_sha256: str) -> dict[str, Any]:
        # A report grants no access. The active Card and original receipt can close it after the tools change.
        await self._door._agent(access_id=access_id, client_id=client_id)
        row = await self._receipted(id=id, access_id=access_id, client_id=client_id, receipt=receipt)
        if row is None:
            raise ProjectAccountRefused(_OVER)
        if outcome not in (SENT, FAILED, UNKNOWN):
            raise ProjectAccountRefused(upload_act.INVALID)
        host = upload_act_site.checked_host(host) if host else ""
        if not isinstance(address_sha256, str) or (host and not _SHA256.fullmatch(address_sha256)) or (not host and address_sha256):
            raise ProjectAccountRefused(upload_act.INVALID)
        if outcome == SENT and row["phase"] != upload_act_store.LAST:
            raise ProjectAccountRefused(_OVER)
        if not await self._ended(row, outcome, host=host, address_sha256=address_sha256):
            raise ProjectAccountRefused(_OVER)
        return {"ok": True}

    async def _ended(self, row: Mapping[str, Any], outcome: str, **fields: Any) -> bool:
        if row["phase"] in (FAILED, SENT, UNKNOWN):
            return row["phase"] == outcome
        if not await self._advance(row, outcome, outcome=outcome, **fields):
            return False
        if row["waiting_id"]:
            asked = await self._door._waiting.read(row["waiting_id"], owner=row["lender_subject"])
            if asked is not None:
                await self._door._ended(row["waiting_id"], outcome, asked, drop_files=False)
        await self._drop_copy(row)
        return True

    async def _drop_copy(self, row: Mapping[str, Any]) -> None:
        if not row.get("dropped") and await self._door._staged.drop(row["lender_subject"], [{"staged_ref": row["staged_ref"]}]):
            await self._records.dropped(id=row["id"], access_id=row["access_id"])

    async def _host_right(self, row: Mapping[str, Any], connector: Any, loan: Mapping[str, Any], asks: bool) -> None:
        if row["mode"] == "always" and asks:
            raise ProjectAccountRefused(_CHANGED)
        if upload_act_site.within(*upload_act_site.own_site(connector.endpoint), row["host"]):
            return
        if row["waiting_id"]:
            waiting = await self._door._waiting.read(row["waiting_id"], owner=row["lender_subject"])
            upload = upload_of(waiting or {})
            if (waiting and waiting["state"] == SENDING and upload and upload.get("new_host")
                    and upload.get("site") == row["host"] and upload.get("revision") == loan["revision"]):
                return
        if asks or not await self._door._waiting.upload_site_allowed(loan=loan, host=row["host"]):
            raise ProjectAccountRefused(_HOST_OVER)

    async def _allowed(self, request: Request) -> tuple[Any, Mapping[str, Any], bool]:
        if not _ID.fullmatch(request.id) or not _ID.fullmatch(request.call):
            raise ProjectAccountRefused(upload_act.INVALID)
        return await self._door.upload_machine(**request.scope, loan_id=request.loan_id, act=request.act,
                                               digests=request.digests, disconnect_discard=request.long_access,
                                               endless=request.endless)

    async def _access(self, request: Request, loan: Mapping[str, Any], connector: Any) -> call_permit.Access:
        found, _ = await self._door._agent(**request.scope)
        access = await self._door._access(loan, connector, disconnect_discard=request.long_access,
                                          owner_endless=request.endless and self._door._owns(found, loan))
        if access is None:
            raise ProjectAccountRefused(upload_act.NEEDS_ACCESS)
        return access

    async def _binding(self, request: Request, loan: Mapping[str, Any], site: str, subdomains: bool) -> str:
        found, _ = await self._door._agent(**request.scope)
        machine, session = asserted_session(found.caller_card)
        if not machine or not session:
            raise ProjectAccountRefused("project_account_needs_an_agent")
        return checksum(await self._door._secret(), loan_id=loan["loan_id"], incarnation=loan["incarnation"], tool=request.act.first.tool,
                        digest=request.digests[0], arguments=request.raw,
                        upload={"site": site, "subdomains": subdomains, "route": "owner_machine", "last_digest": request.digests[1],
                                "machine": machine, "session": session, "revision": loan["revision"]})

    async def _with_receipt(self, request: Request, receipt: str) -> dict[str, Any]:
        row = await self._receipted(id=request.id, receipt=receipt, **request.scope)
        if row is None or row["loan_id"] != request.loan_id or row["staged_ref"] != request.act.file["staged_ref"]:
            raise ProjectAccountRefused(_OVER)
        return row

    async def _follow(self, request: Request, receipt: str, phase: str) -> tuple[dict[str, Any], Any, Mapping[str, Any], bool]:
        row = await self._with_receipt(request, receipt)
        if row["phase"] != phase:
            raise ProjectAccountRefused(_OVER)
        try:
            connector, loan, asks = await self._allowed(request)
            bound = await self._binding(request, loan, *upload_act_site.own_site(connector.endpoint))
            if not hmac.compare_digest(row["binding"], bound) or row["mode"] == "always" and asks:
                raise ProjectAccountRefused(_CHANGED)
        except ProjectAccountRefused:
            await self._ended(row, FAILED)
            raise
        return row, connector, loan, asks

    async def _advance(self, row: Mapping[str, Any], phase: str, *, loan: Mapping[str, Any] | None = None,
                       **fields: Any) -> dict[str, Any] | None:
        try:
            return await self._records.advance(id=row["id"], access_id=row["access_id"], client_id=row["client_id"],
                                               binding=row["binding"], phase=row["phase"], receipt=row["receipt"],
                                               next_phase=phase, next_receipt=row["receipt"], loan=loan, **fields)
        except ProjectAccountRefused as refusal:
            if loan is not None and refusal.reason == _CHANGED:
                await self._ended(row, FAILED)
            raise

    async def _approval(self, request: Request, loan: Mapping[str, Any], connector: Any, site: str, subdomains: bool,
                        *, new_host: bool = False, remember: bool = False, expires: datetime | None = None
                        ) -> tuple[str, Callable[[Any], Awaitable[Any]]]:
        if self._door._waiting is None or not request.kept.keeps:
            raise ProjectAccountRefused(self._door.needs_newer_program)
        found, _ = await self._door._agent(**request.scope)
        machine, session = asserted_session(found.caller_card)
        if not machine or not session:
            raise ProjectAccountRefused("project_account_needs_an_agent")
        shown = {"site": site, "subdomains": subdomains, "new_host": new_host, "route": "owner_machine",
                 "last_tool": request.act.last.tool, "last_digest": request.digests[1], "remember_host": remember,
                 "revision": loan["revision"]}
        bound = checksum(await self._door._secret(), loan_id=loan["loan_id"], incarnation=loan["incarnation"],
                         tool=request.act.first.tool, digest=request.digests[0], arguments=request.raw, upload=shown)
        question = {**request.scope, "project_ref": loan["project_ref"], "loan_id": loan["loan_id"], "incarnation": loan["incarnation"],
                    "lender_subject": loan["lender_subject"], "machine_id": machine, "session_id": session, "service": connector.label,
                    "account": "", "tool": request.act.first.tool, "digest": request.digests[0], "title": "Send a file",
                    "has_read": False, "was_always": remember, "from_before": False, "staged": kept([request.act.file]),
                    "checksum": bound, "upload": shown, "upload_expires": expires}
        waiting_id = request.kept.waiting_id
        if not waiting_id:
            if not is_id(request.kept.candidate):
                raise ProjectAccountRefused(upload_act.INVALID)
            await self._door._ask_owner(question, request.kept, has_files=True)
        async def consume(connection: Any) -> Any:
            return await self._door._waiting.use_on(connection, waiting_id, question)

        return waiting_id, consume

    async def _count(self, loan: Mapping[str, Any], connector: Any, act: upload_act.UploadAct) -> None:
        if self._door._platform is not None:
            for call in (act.first, act.last):
                if with_tick(connector, call.tool):
                    await self._door._platform.takes_a_place_at_an_added_service(loan, connector)

    @staticmethod
    def _checked(request: Request, copy: upload_act.CheckedFile) -> dict[str, Any]:
        return {"filename": copy.filename, "size": copy.size, "sha256": copy.sha256, "staged_ref": request.act.file["staged_ref"],
                "upload_as": "bytes_post" if request.act.method == "POST" else "bytes"}

    @staticmethod
    def _tool_permit(request: Request, loan: Mapping[str, Any], connector: Any, access: call_permit.Access, *, last: bool,
                     arguments: Mapping[str, Any] | None = None) -> Mapping[str, Any]:
        step = request.act.last if last else request.act.first
        permit = call_permit.permit(key=loan["machine_key"], access=access, call=request.call, connector=connector,
                                    tool=step.tool, arguments=step.arguments if arguments is None else arguments, waiting_id="", invocation="")
        return permit.answer["permit"]

    @staticmethod
    def _envelope(request: Request, loan: Mapping[str, Any], inside: Mapping[str, Any]) -> dict[str, Any]:
        return {"ok": True, "permit": {"id": request.id, **call_permit.locked(loan["machine_key"], request.id, inside)}}
