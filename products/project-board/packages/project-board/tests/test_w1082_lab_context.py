"""Lab assignments survive the relay's role projection and are visible in bounded worker context."""
from __future__ import annotations

from test_knowledge_keeper_address import PROJECT, field
from project_board.client.render import _render_worker_context


def _role(revision=3):
    return {"state": "held_unavailable", "address": "", "revision": revision, "holder": None,
            "available": False, "unavailable_reason": "holders_unavailable", "holders": [
                {"worker_name": "codex-lab", "worker_alias": "Lab agent", "worker_id": "w-lab",
                 "host_id": "alpha", "host_label": "Alpha", "current_host_id": "beta", "eligible": False,
                 "online": False, "unavailable_reason": "host_changed", "raw_hostname": "private-host", "token": "secret"}]}


def test_cache_retains_host_bindings_and_reasons_but_not_undeclared_fields(field):
    field.sync_project_roles(PROJECT, {"lab": _role()})
    kept = field.read_project_roles(PROJECT)["lab"]
    assert kept["holders"] == [{"worker_name": "codex-lab", "worker_alias": "Lab agent", "host_id": "alpha",
        "host_label": "Alpha", "current_host_id": "beta", "eligible": False, "online": False,
        "unavailable_reason": "host_changed"}]
    assert kept["address"] == ""
    field.sync_project_roles(PROJECT, {"lab": {**_role(2), "state": "none", "holders": []}})
    assert field.read_project_roles(PROJECT)["lab"] == kept
    field.sync_project_roles(PROJECT, {"lab": {**_role(4), "state": "none", "holders": []}})
    assert field.read_project_roles(PROJECT)["lab"]["holders"] == []


def test_context_shows_the_bound_host_the_current_host_and_why_the_assignment_is_unavailable():
    text = "\n".join(_render_worker_context({"project_ref": "work:project:p", "roles": {"lab": _role()}}))
    assert "role lab: state held_unavailable · holders 1 · revision 3" in text
    assert "codex-lab · host alpha · current host beta · eligible False · host_changed" in text
    assert "private-host" not in text and "secret" not in text


def test_cache_keeps_all_assignments_and_brief_shows_count_and_a_complete_native_read(field):
    role = _role()
    role["holders"] = [{**role["holders"][0], "worker_name": f"codex-lab-{i}", "host_id": f"host-{i}"} for i in range(40)]
    field.sync_project_roles(PROJECT, {"lab": role})
    kept = field.read_project_roles(PROJECT)["lab"]
    assert len(kept["holders"]) == 40
    assert kept["holders"][-1]["worker_name"] == "codex-lab-39"
    text = "\n".join(_render_worker_context({"project_ref": "work:project:p", "roles": {"lab": kept}}))
    assert "holders 40" in text and "of 40 shown" in text
    assert "codex-lab-39" not in text
    assert 'pb coordinate project.role.get --object-ref work:project:p --payload-json \'{"role":"lab"}\' --format json' in text
