"""W1165 4d: the resident warns, at warm, about places its project's settings keep on another machine.

A folder on a machine is read only there, so a journal, the results home or the built-in origin kept on another
machine is not shown while this machine serves PM Center. The board refuses new such places; the warm names the ones
saved before, once per settings commit, with the kind and the machine id only.
"""

from __future__ import annotations

import logging

from project_board.client import relay_resident as rr
from test_relay_resident import HOST, Board, _server

SETTINGS = {
    "journals": [{"host": HOST, "path": "~/j/here"}, {"host": "spark1", "path": "~/j/there"},
                 {"repository": "applications", "path": "docs/journal"}],
    "experiments": {"results": {"host": "mint", "path": "~/results"}},
    "builtins": {"host": HOST, "path": "~/builtins"},
}


def test_only_places_on_another_machine_are_named():
    assert rr.places_on_other_machines(SETTINGS, HOST) == [("journals", "spark1"), ("results", "mint")]
    assert rr.places_on_other_machines({}, HOST) == []
    assert rr.places_on_other_machines({"journals": "not a list", "builtins": "x"}, HOST) == []


def test_the_warning_is_logged_once_per_settings_commit_without_paths(tmp_path, caplog):
    server = _server(tmp_path, Board())
    with caplog.at_level(logging.WARNING, logger=rr.LOGGER.name):
        server._log_places_elsewhere(SETTINGS, "c1")
        server._log_places_elsewhere(SETTINGS, "c1")
        first = [r.getMessage() for r in caplog.records]
        server._log_places_elsewhere(SETTINGS, "c2")
        server._log_places_elsewhere({"journals": []}, "c3")
    lines = [r.getMessage() for r in caplog.records]
    assert len(first) == 2 and len(lines) == 4
    assert all("code=core_view_place_on_another_machine" in line for line in lines)
    assert any("place=journals host=spark1" in line for line in first)
    assert any("place=results host=mint" in line for line in first)
    assert not any("~/" in line for line in lines)
