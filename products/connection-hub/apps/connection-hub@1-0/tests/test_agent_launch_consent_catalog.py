"""W2478: a launch consent survives a catalog change that leaves the worker profile's operations and grants as they were."""

from __future__ import annotations

import copy
import sys
from pathlib import Path

from kdcube_ai_app.apps.chat.sdk.runtime.dynamic_module_loader import load_dynamic_module_for_path

BUNDLE_ROOT = Path(__file__).resolve().parents[1]
_name, _entrypoint = load_dynamic_module_for_path(BUNDLE_ROOT / "entrypoint.py")
launch_profile_change = _entrypoint.launch_profile_change
worker_profile_projection = sys.modules[launch_profile_change.__module__].worker_profile_projection

GRANT = "work:relay"
BOARD = "*/api/bundles/*/problem-board/public/mcp/problem_board*"


def _connections(*, description: str = "Control a member agent", operations=("worker.publish", "project.agent.control"),
                 control_grants=(GRANT,)) -> dict:
    return {
        "delegated_credentials": {
            "oauth": {
                "enabled": True,
                "capabilities": [{"grant": GRANT, "label": "Relay work"}, {"grant": "work:coordinate", "label": "Coordinate"}],
                "resources": [{
                    "resource": BOARD,
                    "label": "Problem Board",
                    "grants": [GRANT, "work:coordinate"],
                    "tools": {
                        "worker.publish": {"label": "Publish worker", "grants": [GRANT]},
                        "project.agent.control": {"label": "Control an agent", "description": description,
                                                  "grants": list(control_grants)},
                        "assignment.assign": {"label": "Assign work", "grants": ["work:coordinate"]},
                    },
                    "authorization_profiles": {
                        "worker": {"scope": "work:profile:worker", "label": "Problem Board worker",
                                   "operations": list(operations)},
                    },
                }],
            }
        }
    }


def test_the_projection_holds_operations_and_grants_and_no_prose():
    projection = worker_profile_projection(_connections(), BOARD)
    assert projection["operations"] == ["project.agent.control", "worker.publish"]
    assert projection["grants"] == [GRANT]
    assert worker_profile_projection(_connections(description="Start it fresh, too"), BOARD) == projection


def test_a_reworded_description_keeps_the_consent():
    saved, active = _connections(), _connections(description="Resume, stop or start it fresh")
    assert launch_profile_change(saved=saved, active=active, resource=BOARD, permissions=[GRANT]) == {}


def test_an_operation_added_to_the_profile_asks_her_and_names_it():
    saved = _connections()
    active = _connections(operations=("worker.publish", "project.agent.control", "assignment.assign"))
    change = launch_profile_change(saved=saved, active=active, resource=BOARD, permissions=[GRANT])
    assert change["reason"] == "worker_profile_changed"
    assert change["operations"] == {"added": ["assignment.assign"], "removed": []}
    assert change["grants"] == {"added": ["work:coordinate"], "removed": []}


def test_a_grant_moved_under_the_same_operation_asks_her():
    saved = _connections()
    active = _connections(control_grants=("work:coordinate",))
    change = launch_profile_change(saved=saved, active=active, resource=BOARD, permissions=[GRANT])
    assert change["grants"]["added"] == ["work:coordinate"]


def test_a_missing_saved_version_or_profile_asks_her():
    active = _connections()
    assert launch_profile_change(saved=None, active=active, resource=BOARD, permissions=[GRANT]) == {
        "reason": "baseline_missing"}
    bare = copy.deepcopy(active)
    bare["delegated_credentials"]["oauth"]["resources"][0].pop("authorization_profiles")
    assert launch_profile_change(saved=bare, active=active, resource=BOARD, permissions=[GRANT])["reason"] == (
        "worker_profile_missing")


def test_consented_grants_that_no_longer_match_the_profile_ask_her():
    change = launch_profile_change(saved=_connections(), active=_connections(), resource=BOARD,
                                   permissions=[GRANT, "work:coordinate"])
    assert change["grants"] == {"added": [], "removed": ["work:coordinate"]}


def _with_row(connections: dict, **fields) -> dict:
    changed = copy.deepcopy(connections)
    changed["delegated_credentials"]["oauth"]["resources"][0].update(fields)
    return changed


def test_an_authority_field_flipped_with_a_reworded_description_asks_her():
    """claude-ui's HOLD: entry_bound true to false, operations and grants equal, must not keep her consent."""
    saved = _with_row(_connections(), entry_bound=True)
    active = _with_row(_connections(description="Reworded"), entry_bound=False)
    change = launch_profile_change(saved=saved, active=active, resource=BOARD, permissions=[GRANT])
    assert change["reason"] == "worker_profile_changed"
    assert change["resource_fields"] == ["entry_bound"]


def test_every_admission_field_of_the_row_is_compared():
    for field, before, after in (("admin_only", False, True), ("identity_scope", "grantor", "family"),
                                 ("managed_grants", [], [GRANT])):
        change = launch_profile_change(saved=_with_row(_connections(), **{field: before}),
                                       active=_with_row(_connections(), **{field: after}),
                                       resource=BOARD, permissions=[GRANT])
        assert change.get("resource_fields") == [field], field


def test_a_capability_her_grants_name_that_changes_asks_her():
    saved = _connections()
    active = copy.deepcopy(saved)
    active["delegated_credentials"]["oauth"]["capabilities"][0]["delegable_roles"] = ["admin"]
    change = launch_profile_change(saved=saved, active=active, resource=BOARD, permissions=[GRANT])
    assert change["capabilities"] == [GRANT]


def test_a_new_operation_outside_her_profile_and_regrouping_keep_her_consent():
    saved = _connections()
    active = copy.deepcopy(saved)
    row = active["delegated_credentials"]["oauth"]["resources"][0]
    row["tools"]["project.new_thing"] = {"label": "New", "grants": ["work:coordinate"]}
    row["tools"]["worker.publish"]["group"] = "Publishing"
    row["label"] = "The board"
    assert launch_profile_change(saved=saved, active=active, resource=BOARD, permissions=[GRANT]) == {}
