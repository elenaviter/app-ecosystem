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
launch_profile_within = _entrypoint.launch_profile_within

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


def _with_kind(connections: dict, kind: str) -> dict:
    changed = copy.deepcopy(connections)
    changed["delegated_credentials"]["oauth"]["resources"][0]["authorization_profiles"]["worker"]["kind"] = kind
    return changed


def test_a_profile_that_now_says_its_kind_keeps_the_consent():
    """``kind`` is a word for the page after an approval; declared, changed or taken out, no right moves with it."""
    plain, agent, machine = _connections(), _with_kind(_connections(), "agent"), _with_kind(_connections(), "machine")
    whole = launch_profile_within(saved=plain, active=plain, resource=BOARD, permissions=[GRANT])
    assert whole
    for saved, active in ((plain, agent), (agent, plain), (agent, machine)):
        assert launch_profile_change(saved=saved, active=active, resource=BOARD, permissions=[GRANT]) == {}
        assert launch_profile_within(saved=saved, active=active, resource=BOARD, permissions=[GRANT]) == whole


def test_a_kind_elsewhere_in_the_row_still_asks_her():
    def service(kind):
        return _with_row(_connections(), named_services={"namespaces": {"orders": {"kind": kind}}})

    change = launch_profile_change(saved=service("one"), active=service("two"), resource=BOARD, permissions=[GRANT])
    assert change["resource_fields"] == ["named_services"]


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


def _within(saved, active, permissions=(GRANT,)):
    return launch_profile_within(saved=saved, active=active, resource=BOARD, permissions=list(permissions))


def _changed(connections: dict, change) -> dict:
    changed = copy.deepcopy(connections)
    oauth = changed["delegated_credentials"]["oauth"]
    change(oauth["resources"][0], {item["grant"]: item for item in oauth["capabilities"]})
    return changed


def _operations(within) -> list:
    return within["resource_operations"][BOARD]


def test_an_unchanged_catalog_leaves_everything_that_was_approved():
    within = _within(_connections(), _connections(description="Reworded"))
    assert within == {"resource_operations": {BOARD: ["project.agent.control", "worker.publish"]},
                      "resource_grants": {BOARD: [GRANT]}, "named_service_operations": {}}


def test_a_new_operation_is_left_out_also_when_it_needs_only_an_approved_grant():
    def add(row, _):
        row["tools"]["artifact.delete"] = {"label": "Delete", "grants": [GRANT]}
        row["authorization_profiles"]["worker"]["operations"].append("artifact.delete")

    assert _within(_connections(), _changed(_connections(), add)) == _within(_connections(), _connections())


def test_a_profile_that_names_every_operation_is_read_as_it_was_when_approved():
    def add(row, _):
        row["tools"]["artifact.delete"] = {"label": "Delete", "grants": [GRANT]}

    saved = _connections(operations=("*",))
    within = _within(saved, _changed(saved, add), permissions=(GRANT, "work:coordinate"))
    assert _operations(within) == ["assignment.assign", "project.agent.control", "worker.publish"]


def test_a_removed_operation_is_left_out_and_the_rest_stays():
    active = _connections(operations=("worker.publish",))
    assert _operations(_within(_connections(), active)) == ["worker.publish"]


def test_an_operation_that_needs_a_grant_nobody_approved_is_left_out():
    within = _within(_connections(), _connections(control_grants=(GRANT, "work:coordinate")))
    assert _operations(within) == ["worker.publish"]
    assert within["resource_grants"] == {BOARD: [GRANT]}


def test_a_grant_that_means_something_else_now_takes_its_operations_with_it():
    saved = _connections(operations=("worker.publish", "assignment.assign"))
    active = _changed(saved, lambda _, capabilities: capabilities["work:coordinate"].update(delegable_roles=["admin"]))
    within = _within(saved, active, permissions=(GRANT, "work:coordinate"))
    assert _operations(within) == ["worker.publish"] and within["resource_grants"] == {BOARD: [GRANT]}


def test_a_grant_that_only_its_application_sets_now_is_left_out():
    saved = _connections(operations=("worker.publish", "assignment.assign"))
    active = _changed(saved, lambda row, _: row.update(managed_grants=["work:coordinate"]))
    assert _operations(_within(saved, active, permissions=(GRANT, "work:coordinate"))) == ["worker.publish"]


def test_only_what_the_person_approved_counts_not_what_the_saved_catalog_offered():
    saved = _connections(operations=("worker.publish", "assignment.assign"))
    assert _operations(_within(saved, saved, permissions=(GRANT,))) == ["worker.publish"]


def test_nothing_stands_when_it_cannot_be_told_or_nothing_remains():
    good = _connections()
    assert _within(None, good) is None
    assert _within(_changed(good, lambda row, _: row.pop("authorization_profiles")), good) is None
    assert _within(good, _changed(good, lambda row, _: row.pop("authorization_profiles"))) is None
    assert _within(good, _connections(operations=("assignment.assign",))) is None
    assert _within(good, good, permissions=()) is None
    for field, value in (("entry_bound", True), ("admin_only", True), ("identity_scope", "family")):
        assert _within(good, _with_row(good, **{field: value})) is None, field


def test_a_grant_added_to_the_row_reaches_no_operation_that_names_none_of_its_own():
    """An operation without grants of its own takes the row's; a wider row makes it need more than was approved."""
    saved = _changed(_connections(operations=("worker.publish", "project.agent.control")),
                     lambda row, _: (row["tools"]["worker.publish"].pop("grants"), row.update(grants=[GRANT]),
                                     row["tools"].pop("assignment.assign")))
    active = _changed(saved, lambda row, _: row.update(grants=[GRANT, "work:coordinate"]))
    assert _operations(_within(saved, active)) == ["project.agent.control"]
