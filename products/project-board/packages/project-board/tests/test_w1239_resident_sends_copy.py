"""W1239: the serving machine builds the knowledge copy at its pinned commit and sends the parts the board asks for.

The coordinator, 8 Dec 2026 (mail 20261208T110706Z): "(B), ride serving.register in parts (works for every existing
Card, no re-grant)". The board's answer says which copy it holds, the part size and the part it wants next; the
resident sends exactly that part on its next registration, and registers again at once while parts are due. An older
board (no field) is sent nothing; a copy the board refused is not sent again until the next commit's copy.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import logging
from pathlib import Path

from project_board.client import knowledge_copy as kc
from project_board.client import relay_core_view as cv
from project_board.client import relay_resident as rr
from test_relay_resident import Board, _answer, _server

PART = 2048


def _knowledge(tmp_path: Path) -> cv.CoreSource:
    root = tmp_path / "core" / "pm"
    for index in range(6):
        page = root / "data" / "wiki" / f"page-{index}.md"
        page.parent.mkdir(parents=True, exist_ok=True)
        noise = b"".join(hashlib.sha256(f"{index}-{n}".encode()).digest() for n in range(96))
        page.write_bytes(base64.b64encode(noise))   # text that does not compress away, so the copy has several parts
    return cv.CoreSource(project_root=root, source_commit="c" * 40, builtin=False, config_base={})


def _with_copy(board_copy, token="t1"):
    answer = _answer(token=token)
    if board_copy is not None:
        answer["object"]["knowledge_copy"] = board_copy
    return answer


class CopyBoard(Board):
    """A board that keeps the parts it is sent, as the board's knowledge_copy.on_register does."""

    def __init__(self, keeps=True) -> None:
        super().__init__()
        self.keeps, self.digest, self.parts = keeps, "", {}

    async def __call__(self, action, payload):
        self.calls.append((action, dict(payload)))
        if not self.keeps:
            return _with_copy(None)
        part = payload.get("knowledge_copy")
        receiving, wanted = "", 0
        if part:
            if part["part"] == 0:
                self.parts = {}
            if part["part"] == len(self.parts):
                self.parts[part["part"]] = base64.b64decode(part["data_b64"])
            receiving, wanted = part["digest"], len(self.parts)
            if wanted == part["part_count"]:
                archive = b"".join(self.parts[i] for i in range(wanted))
                assert hashlib.sha256(archive).hexdigest() == part["archive_sha256"]
                self.digest, receiving, wanted = part["digest"], "", 0
        return _with_copy({"digest": self.digest, "part_bytes": PART, "receiving": receiving, "next_part": wanted})


def _parts_sent(board):
    return [call[1]["knowledge_copy"]["part"] for call in board.calls if call[1].get("knowledge_copy")]


async def _serve_until_quiet(server, rounds=50):
    for _ in range(rounds):
        await server.register()
        if not server._woken.is_set():
            return
        server._woken.clear()


def test_the_copy_goes_part_by_part_and_stops_when_the_board_holds_it(tmp_path, caplog):
    board = CopyBoard()
    server = _server(tmp_path, board)
    source = _knowledge(tmp_path)
    caplog.set_level(logging.INFO, logger=rr.LOGGER.name)

    async def run():
        await server.register()                      # the board holds no copy; none built yet: nothing sent
        assert _parts_sent(board) == []
        await server._build_copy(source)              # the warm at a new commit builds it and asks to register now
        assert server._woken.is_set()
        server._woken.clear()
        await _serve_until_quiet(server)

    asyncio.run(run())
    copy = server._copy
    count = -(-len(copy.archive) // PART)
    assert count >= 3 and _parts_sent(board) == list(range(count))
    assert board.digest == copy.digest and copy.manifest["commit"] == "c" * 40
    logged = " ".join(r.getMessage() for r in caplog.records)
    assert "step=copy" in logged and "outcome=built" in logged and "outcome=published" in logged
    assert "page-" not in logged, "logs carry codes and digests, never content"
    asyncio.run(server.register())
    assert _parts_sent(board) == list(range(count)), "a held copy is not sent again"


def test_the_same_commit_builds_once_and_a_restart_resumes_where_the_board_says(tmp_path):
    board = CopyBoard()
    server = _server(tmp_path, board)
    source = _knowledge(tmp_path)

    async def run():
        await server.register()
        await server._build_copy(source)
        first = server._copy
        await server._build_copy(source)
        assert server._copy is first, "one build per commit"
        await server.register()                       # part 0
        await server.register()                       # part 1
        server._copy_next = 0                         # as after a restart: the board says part 0 starts again
        await _serve_until_quiet(server)

    asyncio.run(run())
    assert board.digest == server._copy.digest


def test_an_older_board_is_sent_nothing(tmp_path):
    board = CopyBoard(keeps=False)
    server = _server(tmp_path, board)

    async def run():
        await server.register()
        await server._build_copy(_knowledge(tmp_path))
        await server.register()

    asyncio.run(run())
    assert _parts_sent(board) == [] and not server._woken.is_set()


def test_a_refused_copy_is_not_sent_again_until_the_next_commit(tmp_path, caplog):
    answers = [_with_copy({"digest": "", "part_bytes": PART, "receiving": "", "next_part": 0})]
    board = Board(answers)
    server = _server(tmp_path, board)
    caplog.set_level(logging.WARNING, logger=rr.LOGGER.name)

    async def run():
        await server.register()
        await server._build_copy(_knowledge(tmp_path))
        board.answers = [_with_copy({"digest": "", "part_bytes": PART, "receiving": "", "next_part": 0,
                                     "refused": "work_knowledge_copy_integrity_mismatch"})]
        await server.register()                       # sends part 0, the board refuses the copy
        await server.register()
        await server.register()

    asyncio.run(run())
    assert _parts_sent(board) == [0]
    refusals = [r.getMessage() for r in caplog.records if "outcome=refused" in r.getMessage()]
    assert len(refusals) == 1 and "code=work_knowledge_copy_integrity_mismatch" in refusals[0]


def test_built_in_content_and_a_folder_without_data_make_no_copy(tmp_path):
    server = _server(tmp_path, CopyBoard())
    builtin = cv.CoreSource(project_root=tmp_path, source_commit="c" * 40, builtin=True, config_base={})
    empty = cv.CoreSource(project_root=tmp_path / "nothing", source_commit="c" * 40, builtin=False, config_base={})
    no_commit = cv.CoreSource(project_root=_knowledge(tmp_path).project_root, source_commit="", builtin=False,
                              config_base={})
    for source in (builtin, empty, no_commit):
        asyncio.run(server._build_copy(source))
        assert server._copy is None


def test_a_part_matches_the_board_s_part_size(tmp_path):
    server = _server(tmp_path, CopyBoard())
    server._copy = kc.build({"": _knowledge(tmp_path).project_root / "data"}, commit="c" * 40)
    server._copy_board = {"part_bytes": PART}
    server._copy_next = 1
    part = server._copy_part()
    archive = server._copy.archive
    assert base64.b64decode(part["data_b64"]) == archive[PART:2 * PART]
    assert part["size"] == len(archive) and part["part_count"] == -(-len(archive) // PART)
    server._copy_board = {"part_bytes": True}
    assert server._copy_part() is None, "a part size the board did not give sends nothing"
