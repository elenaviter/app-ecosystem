# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Files a call is about, although its tool takes none: the agent's program names them beside the call (``connection_hub/shown_files``).

They never go to the service with it. Only where a person is asked does this app want a copy of each, so that they can open what the
agent sends or has sent. Size and checksum are measured from the copy; what the program said of them is only compared. ``sent_to`` is
its own word, and the person's yes covers it like the files and the arguments.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from typing import Any

from .project_account_use import ProjectAccountRefused, _answer
from .shown_whole import FILES_REASON, named_files
from .staged_files import GONE, StagedFiles
from .upload_act_site import checked_host

NEEDED = "file_copy_needed"
TOO_MANY = "project_too_many_file_copies"
COPIES_A_DAY = 200
OTHERS, AWAY = "project_call_files_are_others", "project_waiting_unavailable"


class FilesNeeded(ProjectAccountRefused):
    """Nothing was decided. The program puts a copy of each file up and repeats the same call."""

    def __init__(self, urls: Sequence[str], max_bytes: int) -> None:
        super().__init__(NEEDED, retryable=True)
        self.said = {"upload_urls": list(urls), "max_bytes": max_bytes}


def checked(value: Any) -> list[dict[str, Any]]:
    """What the program says of the files, in one form. Nothing named: an empty list."""
    if value is None or value == []:
        return []
    if not isinstance(value, list) or not all(isinstance(one, Mapping) for one in value):
        raise ProjectAccountRefused(FILES_REASON)
    files = named_files([{**{name: one.get(name) for name in ("filename", "size", "sha256")}, "staged_ref": f"beside:{at}"}
                         for at, one in enumerate(value)])
    found = []
    for one, said in zip(files, value, strict=True):
        host = said.get("sent_to")
        if host is not None:
            try:
                host = checked_host(host)
            except ProjectAccountRefused:
                raise ProjectAccountRefused(FILES_REASON) from None
        found.append({"filename": one["filename"], "size": one["size"], "sha256": one["sha256"], **({"sent_to": host} if host else {})})
    return found


def place_id(at: int, one: Mapping[str, Any]) -> str:
    """Under which name a copy's place is found again when the same call comes back."""
    said = json.dumps([at, one["filename"], one["size"], one["sha256"]], separators=(",", ":"))
    return "beside:" + hashlib.sha256(said.encode()).hexdigest()


class FilesBeside:
    """``files``: ``UploadFiles``, which makes the places and their addresses. ``slots``: whose place it is, and whether it is filled."""

    def __init__(self, *, files: Any, slots: Any, a_day: int = COPIES_A_DAY) -> None:
        """``a_day``: how many new places one agent gets. A copy that is here already counts no more, so a question that waits is
        never held up by it."""
        self._files, self._slots, self._a_day = files, slots, a_day

    async def copies(self, staged: StagedFiles, loan: Mapping[str, Any], named: Sequence[Mapping[str, Any]], *,
                     access_id: str, client_id: str) -> tuple[list[dict[str, Any]], list[bytes]]:
        """The copy of each file and its bytes, or ``FilesNeeded`` with an address for each. A copy that isn't the file is refused and
        deleted, so that the right one can come."""
        actor, owner = {"loan": loan, "access_id": access_id, "client_id": client_id}, loan["lender_subject"]
        places = [await _answer(self._slots.place(id=place_id(at, one), **actor), AWAY) for at, one in enumerate(named)]
        found: list[dict[str, Any]] = []
        contents: list[bytes] = []
        for at, (one, place) in enumerate(zip(named, places, strict=True)):
            if place is None or not place["filled"]:
                break
            copy = {**one, "staged_ref": place["staged_ref"], "beside": at}
            try:
                contents += await staged.read(owner, [copy])
            except ProjectAccountRefused as refusal:
                if refusal.reason == OTHERS:
                    await staged.drop(owner, [copy])
                if refusal.reason != GONE:
                    raise
                break
            found.append(copy)
        if len(found) == len(named):
            for at, one in enumerate(found):   # they stay as long as the question does
                if not await _answer(self._slots.owns_places(refs=[one["staged_ref"]], id=place_id(at, one), keep=True, **actor), AWAY):
                    raise ProjectAccountRefused(GONE)
            return found, contents
        new = sum(place is None or place["filled"] for place in places)
        if new and await _answer(self._slots.copies(access_id=access_id), AWAY) + new > self._a_day:
            raise ProjectAccountRefused(TOO_MANY)
        urls, most = [], 0
        for at, (one, place) in enumerate(zip(named, places, strict=True)):
            if place is not None and not place["filled"]:   # asked for before, and nothing came: the same place again
                slot = await self._files.again(owner, place["staged_ref"])
            else:
                try:
                    slot = await self._files.slot(owner, one["filename"])
                except ValueError:
                    raise ProjectAccountRefused(FILES_REASON) from None
                await _answer(self._slots.slot(id=place_id(at, one), staged_ref=slot["staged_ref"], **actor), AWAY)
            urls.append(slot["upload_url"])
            most = slot["max_bytes"]
        raise FilesNeeded(urls, most)


__all__ = ["COPIES_A_DAY", "NEEDED", "TOO_MANY", "FilesBeside", "FilesNeeded", "checked", "place_id"]
