# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""One checked connector-upload copy in the platform's existing staged store."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterable, Awaitable, Callable
from typing import Any

from kdcube_ai_app.apps.chat.sdk.infra.bundle_urls import bundle_operation_url
from kdcube_ai_app.apps.chat.sdk.integrations import file_staging
from kdcube_ai_app.apps.chat.sdk.solutions.conversation.download_links import mint_file_download_token, verify_file_download_token

from .project_account_use import ProjectAccountRefused
from .shown_whole import named_files
from .upload_act import INVALID

STAGE = "upload_act_stage_file"
FETCH = "upload_act_checked_file"
STAGE_TTL_SECONDS = 24 * 60 * 60
STAGE_TRANSFER_SECONDS = 300
MAX_FILE_BYTES = file_staging.MAX_STAGED_FILE_BYTES


class UploadFiles:
    def __init__(self, *, root: Callable[[], Any], secret: Callable[[], Awaitable[str]], tenant: str, project: str, bundle: str) -> None:
        self._root, self._secret = root, secret
        self._tenant, self._project, self._bundle = tenant, project, bundle

    def owner(self, owner: str) -> dict[str, str]:
        return {"user_id": owner, "tenant": self._tenant, "project": self._project}

    async def slot(self, owner: str, filename: str) -> dict[str, Any]:
        named_files([{"filename": filename, "staged_ref": "staged", "sha256": "0" * 64, "size": 1}])
        ref = file_staging.new_staged_ref(filename)
        slot = await self._link(owner, ref, STAGE, STAGE_TRANSFER_SECONDS, writes=True)
        await file_staging.create_slot_a(self._root(), ref, self.owner(owner), ttl_seconds=STAGE_TTL_SECONDS)
        return {"staged_ref": ref, "filename": file_staging.parse_staged_ref(ref)[1], "upload_url": slot,
                "max_bytes": MAX_FILE_BYTES}

    async def again(self, owner: str, ref: str) -> dict[str, Any]:
        """A new address for a place nothing came to yet."""
        return {"staged_ref": ref, "upload_url": await self._link(owner, ref, STAGE, STAGE_TRANSFER_SECONDS, writes=True),
                "max_bytes": MAX_FILE_BYTES}

    async def fetch_link(self, owner: str, ref: str, copy_key: str, seconds: int) -> str:
        return await self._link(owner, ref, FETCH, seconds, writes=False, copy_key=copy_key)

    async def _link(self, owner: str, ref: str, operation: str, seconds: int, *, writes: bool, copy_key: str = "") -> str:
        try:
            token, _ = mint_file_download_token(await self._secret(), fi_ref=ref, user_id=owner, tenant=self._tenant,
                                                project=self._project, ttl_seconds=seconds, writes=writes, conversation_id=copy_key)
        except ValueError:
            raise ProjectAccountRefused("project_waiting_unavailable", retryable=True) from None
        key = "upload_token" if writes else "download_token"
        return bundle_operation_url(tenant=self._tenant, project=self._project, bundle_id=self._bundle, operation=operation,
                                    route="public", query={"object_ref": ref, key: token}, strict=True)

    async def token_claims(self, ref: str, token: str, *, writes: bool) -> dict[str, Any]:
        if not isinstance(ref, str) or not 0 < len(ref) <= 512 or not isinstance(token, str) or not 0 < len(token) <= 2048:
            raise ProjectAccountRefused(INVALID)
        try:
            file_staging.parse_staged_ref(ref)
            claims = verify_file_download_token(await self._secret(), token, fi_ref=ref, writes=writes)
        except ValueError:
            raise ProjectAccountRefused(INVALID) from None
        if (claims.get("tenant"), claims.get("project")) != (self._tenant, self._project):
            raise ProjectAccountRefused(INVALID)
        return claims

    async def stage(self, ref: str, token: str, stream: AsyncIterable[bytes],
                    claim: Callable[..., Awaitable[bool]]) -> dict[str, Any]:
        proof = await self.token_claims(ref, token, writes=True)
        data = bytearray()
        try:
            async with asyncio.timeout(STAGE_TRANSFER_SECONDS):
                async for part in stream:
                    if len(data) + len(part) > MAX_FILE_BYTES:
                        raise ProjectAccountRefused("project_call_files_can_not_be_shown")
                    data.extend(part)
        except TimeoutError:
            raise ProjectAccountRefused("project_file_call_dispatch_too_late") from None
        if not data:
            raise ProjectAccountRefused("project_call_files_can_not_be_shown")
        if not await claim(lender_subject=proof["user_id"], staged_ref=ref):
            raise ProjectAccountRefused("waiting_call_file_gone")
        try:
            await file_staging.save_staged_a(self._root(), ref, bytes(data), owner=None)
        except (FileNotFoundError, ValueError):
            raise ProjectAccountRefused("waiting_call_file_gone") from None
        return {"ok": True, "staged_ref": ref, "size_bytes": len(data)}
