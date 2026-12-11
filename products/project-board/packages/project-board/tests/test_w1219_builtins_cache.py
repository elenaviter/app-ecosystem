"""W1219: a machine keeps PM Center's built-ins as the board hands them out.

The relay reports the digest it holds on its machine read. The board pushes a newer copy to the machine's Card. The
relay takes it only when the archive's sha256 is the digest it names, unpacks it safely, makes it current and keeps the
last good copy otherwise.
"""

from __future__ import annotations

import asyncio
import base64
import gzip
import hashlib
import io
import tarfile
from types import SimpleNamespace

import pytest

from project_board.client import builtins_cache as bc, machine as machine_card
from project_board.client.relay import ProblemBoardRelaySupervisor


def _archive(files):
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w") as tar:
        for name, body in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(body)
            tar.addfile(info, io.BytesIO(body))
    return gzip.compress(raw.getvalue(), mtime=0)


def _parts(archive, *, digest=None, size=None, kind=bc.BUILTINS_KIND):
    digest = digest or hashlib.sha256(archive).hexdigest()
    text = base64.b64encode(archive).decode()
    size = size or len(text) or 1
    chunks = [text[i:i + size] for i in range(0, len(text), size)] or [""]
    return [{"data": {"kind": kind, "refs": {"digest": digest, "index": str(n)},
                      "payload": {"digest": digest, "release": "2026.12.08.0300", "size": len(archive),
                                  "index": n, "count": len(chunks), "chunk": chunk}}}
            for n, chunk in enumerate(chunks)]


def _push(archive, *, digest=None, kind=bc.BUILTINS_KIND):
    return _parts(archive, digest=digest, kind=kind)[0]


FILES = {"project.yaml": b"name: PM Center\n", "wiki/board/page.md": b"# Page\n",
         "skills/verified.yaml": b"skills: []\n"}


def test_a_pushed_copy_is_kept_and_reported_once_its_digest_checks(tmp_path):
    archive = _archive(FILES)
    assert bc.held_digest(tmp_path) == ""
    assert bc.accept(tmp_path, _push(archive)) == "accepted"
    digest = hashlib.sha256(archive).hexdigest()
    assert bc.held_digest(tmp_path) == digest
    folder = bc.current_folder(tmp_path)
    assert (folder / "wiki" / "board" / "page.md").read_bytes() == b"# Page\n"
    assert bc.accept(tmp_path, _push(archive)) == "current"


@pytest.mark.parametrize("make,code", [
    (lambda a: _push(a, digest="0" * 64), "builtins_digest_mismatch"),
    (lambda a: _push(a, digest="not-a-digest"), "builtins_push_invalid"),
    (lambda a: {"data": {"kind": bc.BUILTINS_KIND, "payload": {"digest": hashlib.sha256(a).hexdigest(),
                                                                 "index": 0, "count": 1, "chunk": "%%%"}}},
     "builtins_push_invalid"),
    (lambda a: {"data": {"kind": bc.BUILTINS_KIND, "payload": {"digest": hashlib.sha256(a).hexdigest(),
                                                                 "index": 3, "count": 2, "chunk": "x"}}},
     "builtins_push_invalid"),
])
def test_a_bad_push_is_refused_and_the_last_good_copy_stays(tmp_path, make, code, caplog):
    good = _archive(FILES)
    bc.accept(tmp_path, _push(good))
    assert bc.accept(tmp_path, make(_archive({"project.yaml": b"other\n"}))) == code
    assert bc.held_digest(tmp_path) == hashlib.sha256(good).hexdigest()
    assert f"code={code}" in caplog.text


def test_an_archive_with_a_path_outside_its_folder_is_refused(tmp_path):
    bad = _archive({"../escape.md": b"x"})
    assert bc.accept(tmp_path, _push(bad)) == "builtins_unpack_failed"
    assert not (tmp_path.parent / "escape.md").exists() and bc.held_digest(tmp_path) == ""


def test_the_current_copy_and_one_before_it_are_kept(tmp_path):
    digests = []
    for n in range(3):
        archive = _archive({"project.yaml": f"v{n}\n".encode()})
        bc.accept(tmp_path, _push(archive))
        digests.append(hashlib.sha256(archive).hexdigest())
    kept = sorted(p.name for p in tmp_path.iterdir() if p.is_dir() and not p.name.startswith("."))
    assert kept == sorted(digests[1:]) and bc.held_digest(tmp_path) == digests[2]


def test_the_machine_read_reports_the_held_digest_and_an_unreadable_copy_as_none():
    presence = machine_card.Presence()
    assert "builtins_digest" not in presence._access_payload("p")       # nothing set: a caller that predates it
    presence.builtins_digest = lambda: "ab" * 32
    assert presence._access_payload("p")["builtins_digest"] == "ab" * 32

    def broken():
        raise OSError("gone")

    presence.builtins_digest = broken
    assert presence._access_payload("p")["builtins_digest"] == ""


def test_the_relay_takes_the_push_on_the_machine_stream_and_leaves_other_pushes(tmp_path):
    supervisor = ProblemBoardRelaySupervisor.__new__(ProblemBoardRelaySupervisor)
    supervisor._builtins_root = tmp_path / "pm-center-builtins"
    archive = _archive(FILES)
    assert supervisor._on_builtins({"data": {"kind": "project.machine.wake.v1"}}) is False

    async def run():
        assert supervisor._on_builtins(_push(archive)) is True
        for _ in range(100):
            if bc.held_digest(supervisor._builtins_root):
                return
            await asyncio.sleep(0.01)

    asyncio.run(run())
    assert bc.held_digest(supervisor._builtins_root) == hashlib.sha256(archive).hexdigest()


def test_a_copy_in_numbered_parts_is_kept_only_once_all_have_come_in_any_order(tmp_path):
    import random

    archive = _archive({**FILES, "wiki/big.md": random.Random(1219).randbytes(300_000)})
    parts = _parts(archive, size=64 * 1024)
    assert len(parts) > 3
    order = list(range(len(parts)))
    random.Random(1).shuffle(order)
    outcomes = [bc.accept(tmp_path, parts[n]) for n in order]
    assert outcomes[:-1] == ["partial"] * (len(parts) - 1) and outcomes[-1] == "accepted"
    assert bc.held_digest(tmp_path) == hashlib.sha256(archive).hexdigest()
    assert not (tmp_path / ".parts" / hashlib.sha256(archive).hexdigest()).exists()


def test_parts_that_dont_make_the_named_digest_are_refused_whole(tmp_path):
    archive = _archive(FILES)
    parts = _parts(archive, size=100)
    forged = [dict(p) for p in parts]
    forged[1] = {"data": {**parts[1]["data"], "payload": {**parts[1]["data"]["payload"], "chunk": "AAAA"}}}
    outcomes = [bc.accept(tmp_path, p) for p in forged]
    assert outcomes[-1] in {"builtins_digest_mismatch", "builtins_push_invalid", "builtins_unpack_failed"}
    assert bc.held_digest(tmp_path) == ""



def test_an_archive_that_expands_beyond_the_cap_is_refused_without_expanding_it_whole(tmp_path, monkeypatch):
    monkeypatch.setattr(bc, "MAX_EXTRACTED_BYTES", 1024)
    bomb = _archive({"wiki/zeros.md": bytes(64 * 1024)})
    assert bc.accept(tmp_path, _push(bomb)) == "builtins_unpack_failed"
    assert bc.held_digest(tmp_path) == ""


def test_an_unexpected_error_is_a_coded_outcome_never_a_lost_exception(tmp_path, monkeypatch, caplog):
    def broken(root, event):
        raise PermissionError("read-only")

    monkeypatch.setattr(bc, "_accept", broken)
    assert bc.accept(tmp_path, _push(_archive(FILES))) == "builtins_accept_failed"
    assert "code=builtins_accept_failed" in caplog.text


def test_the_viewer_is_given_the_boards_copy_only_when_it_takes_the_key_and_a_copy_is_held(tmp_path, monkeypatch):
    """W1219 step 2: builtins_fallback goes to a viewer whose capabilities name it, for a project's own source only."""
    import types

    from project_board.client import relay_core_view as rcv

    archive = _archive({**FILES, "builtins-index/manifest.json": b"{}"})
    bc.accept(tmp_path, _push(archive))
    monkeypatch.setattr(rcv, "BUILTINS_ROOT", tmp_path)
    module = types.ModuleType("pm_center")
    module.capabilities = lambda: ("source_pins", "builtins_fallback")
    monkeypatch.setitem(__import__("sys").modules, "pm_center", module)
    own = rcv.CoreSource(project_root=tmp_path / "p", source_commit="c", builtin=False, config_base={})
    assert rcv.viewer_config(own, tmp_path / "pkg")["builtins_fallback"] == str(bc.current_folder(tmp_path))
    builtin = rcv.CoreSource(project_root=tmp_path / "p", source_commit="", builtin=True, config_base={})
    assert "builtins_fallback" not in rcv.viewer_config(builtin, tmp_path / "pkg")
    module.capabilities = lambda: ("source_pins",)                  # an older viewer would refuse the key
    assert "builtins_fallback" not in rcv.viewer_config(own, tmp_path / "pkg")
    monkeypatch.setattr(rcv, "BUILTINS_ROOT", tmp_path / "none")   # no copy held yet
    module.capabilities = lambda: ("builtins_fallback",)
    assert "builtins_fallback" not in rcv.viewer_config(own, tmp_path / "pkg")


def test_a_project_with_no_location_is_served_not_set_up_with_the_boards_copy(tmp_path, monkeypatch):
    """W1219 step 2b (the keeper's design): never the console fixture's invented project when the viewer takes the
    mode and the machine holds the board's copy; otherwise as before."""
    import json
    import types

    from project_board.client import relay_core_view as rcv

    archive = _archive({**FILES, "builtins-index/manifest.json": b"{}"})
    bc.accept(tmp_path / "cache", _push(archive))
    monkeypatch.setattr(rcv, "BUILTINS_ROOT", tmp_path / "cache")
    module = types.ModuleType("pm_center")
    module.capabilities = lambda: ("builtins_fallback", "not_set_up_mode")
    monkeypatch.setitem(__import__("sys").modules, "pm_center", module)
    package = tmp_path / "pkg"
    (package / "fixtures" / "console").mkdir(parents=True)
    (package / "fixtures" / "console" / "viewer.json").write_text(json.dumps({"tests_visible": True}))
    source = rcv.builtin_source(package, snapshot_root=tmp_path / "state" / "not-set-up")
    config = rcv.viewer_config(source, package)
    copy = str(bc.current_folder(tmp_path / "cache"))
    assert config["not_set_up"] is True and config["builtins_fallback"] == copy
    held = bc.current_folder(tmp_path / "cache").parent.name[:16]
    assert config["snapshot_root"] == str(tmp_path / "state" / "not-set-up" / held) and "demo" not in config
    assert (tmp_path / "state" / "not-set-up" / held).is_dir()          # made first, one per copy
    # a person's read on a resident is reuse-only, but nothing warms this view: it is never reuse-only
    assert "snapshot_reuse_only" not in rcv.viewer_config(source, package, reuse_only=True)
    module.capabilities = lambda: ("builtins_fallback",)                 # an older viewer: the fixture, as before
    old = rcv.viewer_config(rcv.builtin_source(package, snapshot_root=tmp_path / "s"), package)
    assert old["demo"] is True and "not_set_up" not in old
    module.capabilities = lambda: ("not_set_up_mode",)
    monkeypatch.setattr(rcv, "BUILTINS_ROOT", tmp_path / "none")        # no copy held yet: the fixture
    assert rcv.viewer_config(rcv.builtin_source(package, snapshot_root=tmp_path / "s"), package)["demo"] is True


def test_worker_context_names_the_copy_this_machine_holds(tmp_path):
    """W1264: pb worker context gives the built-ins folder, so an agent searches it and names it without guessing."""

    assert bc.context_fields(None) == {"builtins_state": "unknown", "builtins_folder": "", "builtins_digest": ""}
    assert bc.context_fields(tmp_path) == {"builtins_state": "missing", "builtins_folder": "", "builtins_digest": ""}
    archive = _archive(FILES)
    assert bc.accept(tmp_path, _push(archive)) == "accepted"
    digest = hashlib.sha256(archive).hexdigest()
    fields = bc.context_fields(tmp_path)
    assert fields == {"builtins_state": "current", "builtins_folder": str(bc.current_folder(tmp_path)),
                      "builtins_digest": digest}
    assert fields["builtins_folder"].endswith(f"{digest}/data")
