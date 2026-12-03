"""The team view says which teammates are shared with other projects (W1070).

The operator, 3 Dec 2026: "does team see, for the agent, of it is shared or no?
(should)". The board's heartbeat team now carries each member's other projects
the viewer is also on (``other_projects``) and a count of the rest
(``other_project_count``); the relay keeps them, bounded, and the brief team row
says so. Projects the viewer is not on are counted, never named.
"""

from __future__ import annotations

from pathlib import Path

from project_board.client.render import render_envelope
from project_board.client.store import SharedFieldStore

PROJECT = "work:project:shared-team-" + "s" * 12


def _member(alias: str, **extra) -> dict:
    row = {"worker_alias": alias, "worker_name": f"codex-{alias}-" + "w" * 30, "role": "worker", "runtime_kind": "codex",
           "host_label": "host-1", "pool_status": "active", "presence": "online", "info_text": ""}
    row.update(extra)
    return row


def _row(team: list[dict], alias: str) -> str:
    text = render_envelope({"ok": True, "result": {"project_ref": PROJECT, "workspace": "/w", "repositories": [], "team": team}})
    [line] = [line for line in text.splitlines() if line.startswith(f"--- {alias} (")]
    return line


def test_a_shared_agent_names_the_viewers_projects_and_counts_the_rest():
    team = [_member("shared", other_projects=[{"project_ref": "work:project:km", "title": "KDCube Maintenance"}],
                    other_project_count=1)]
    assert " · shared: KDCube Maintenance (+1 other)" in _row(team, "shared")


def test_hidden_projects_only_are_counted():
    assert " · shared: 2 other projects" in _row([_member("hidden", other_projects=[], other_project_count=2)], "hidden")
    assert " · shared: 1 other project" in _row([_member("one", other_project_count=1)], "one")


def test_a_single_project_agent_and_an_older_board_show_nothing():
    for member in (_member("single", other_projects=[], other_project_count=0), _member("older")):
        assert "shared:" not in _row([member], member["worker_alias"])


def test_the_relay_keeps_the_fields_bounded_and_drops_malformed_values(tmp_path: Path):
    field = SharedFieldStore(tmp_path / "field")
    field.initialize(field_id="shared-team-field")
    field.create_project(project_id="shared-team", title="Shared team", goal="See shared agents.", owner="operator")
    many = [{"project_ref": f"work:project:p{i}", "title": "T" * 500} for i in range(40)]
    team = [
        _member("many", other_projects=many, other_project_count=3),
        _member("bad", other_projects="not-a-list", other_project_count="x"),
        _member("neg", other_projects=[{"title": "no ref"}, 7], other_project_count=-4),
    ]
    field.sync_project_team("shared-team", team)
    rows = {row["worker_alias"]: row for row in field.read_project_team("shared-team")}
    assert len(rows["many"]["other_projects"]) == 20 and len(rows["many"]["other_projects"][0]["title"]) == 120
    assert rows["many"]["other_project_count"] == 3
    assert rows["bad"]["other_projects"] == [] and rows["bad"]["other_project_count"] == 0
    assert rows["neg"]["other_projects"] == [] and rows["neg"]["other_project_count"] == 0


def test_the_routing_reference_says_to_check_a_shared_agent_before_borrowing():
    ref = Path(__file__).resolve().parents[1] / "src/project_board/procedures/problem-board-worker/references/coordinator/refresh-the-evidence-you-decide-from.md"
    text = ref.read_text()
    assert "says `shared:`" in text and "ask its owner to lend it (W1070)" in text
