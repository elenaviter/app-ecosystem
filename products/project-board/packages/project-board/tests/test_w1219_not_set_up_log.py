"""W1219 step 2b: a not-set-up project's source is logged at INFO once per board copy in use, then at DEBUG."""

from __future__ import annotations

import logging
from pathlib import Path

from project_board.client import relay_core_view


def test_the_not_set_up_outcome_is_logged_once_per_copy(tmp_path, monkeypatch, caplog):
    copies = []
    for digest in ("a" * 64, "b" * 64):
        data = tmp_path / "pm-center-builtins" / digest / "data"
        data.mkdir(parents=True)
        copies.append(str(data))
    current = {"folder": copies[0]}
    monkeypatch.setattr(relay_core_view, "not_set_up_supported", lambda: True)
    monkeypatch.setattr(relay_core_view, "builtins_fallback_folder", lambda: current["folder"])
    monkeypatch.setattr(relay_core_view, "_NOT_SET_UP_LOGGED", "")
    caplog.set_level(logging.DEBUG, logger="project_board.relay.core_view")

    def infos():
        return [r for r in caplog.records if r.levelno == logging.INFO and "outcome=not_set_up" in r.getMessage()]

    for _ in range(3):
        source = relay_core_view.builtin_source(Path(tmp_path), snapshot_root=tmp_path / "not-set-up")
        assert source.config_base["not_set_up"] is True
    assert len(infos()) == 1 and "copy=aaaaaaaaaaaa" in infos()[0].getMessage()
    assert sum("outcome=not_set_up" in r.getMessage() for r in caplog.records if r.levelno == logging.DEBUG) == 2
    current["folder"] = copies[1]   # the board pushed a newer copy: said once again
    relay_core_view.builtin_source(Path(tmp_path), snapshot_root=tmp_path / "not-set-up")
    assert len(infos()) == 2 and "copy=bbbbbbbbbbbb" in infos()[1].getMessage()
