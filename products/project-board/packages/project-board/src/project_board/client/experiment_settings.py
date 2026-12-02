"""The knowledge package's experiment settings, checked against the board (W1067, PR a).

The package keeps its experiment settings in its own ``project.yaml`` (W1067 design note, asks 1 and 2):

- ``experiments.results: {repository, path, push}``, where finished runs, plans and ledger entries are committed.
  On the board that repository is the card's ``experiment-results`` repository, with the same path.
- ``experiments.hosts: [{host, ops_agent, provides, capacity}]``, the experiment hosts. Each ``host`` must be an entry
  of the project's hosts index (W1058) and each ``ops_agent`` the stable name of a worker attending the project.

The board copies none of this; pb checks it where the package is readable (a ``git:`` location in this agent's
clone) and names every mismatch. A project whose package has no ``experiments`` section (or only workspace-run
experiments with no hosts) needs no hosts index. It reads files and writes nothing.
"""

from __future__ import annotations

from pathlib import PurePosixPath
from typing import Any, Mapping, Sequence

import yaml

from .knowledge_location import hosts_index_path, read_hosts
from .project_area import git_package_root

RESULTS_ROLE = "experiment-results"


def _settings(workspace: str, knowledge: Mapping[str, Any]) -> tuple[str, dict[str, Any]]:
    located = git_package_root(workspace, knowledge)
    if located is None:
        return "unset" if not str(knowledge.get("location") or "").strip() else "not_git", {}
    root, _local = located
    path = root / "project.yaml"
    if not root.is_dir():
        return "package_not_here", {}
    try:
        value = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except FileNotFoundError:
        return "no_settings", {}
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        return "settings_unreadable", {}
    experiments = value.get("experiments") if isinstance(value, Mapping) else None
    return ("present", dict(experiments)) if isinstance(experiments, Mapping) else ("no_experiments", {})


def experiments_check(workspace: str, *, knowledge: Mapping[str, Any], files: Sequence[Mapping[str, Any]],
                      repositories: Sequence[Mapping[str, Any]], team: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """``experiments_state`` and every refusal, each ``{code, ...}`` with the values it compared."""

    state, experiments = _settings(workspace, knowledge)
    refusals: list[dict[str, Any]] = []
    if state != "present":
        return {"experiments_state": state, "experiments_refusals": refusals}
    results = experiments.get("results")
    if isinstance(results, Mapping) and results:
        card = next((r for r in repositories if str(r.get("role") or "") == RESULTS_ROLE), None)
        alias = str(results.get("repository") or "").strip()
        path = PurePosixPath(str(results.get("path") or "").strip().strip("/")).as_posix()
        if card is None:
            refusals.append({"code": "work_relay_experiments_results_role_missing",
                             "message": "The card lists no experiment-results repository.", "repository": alias})
        else:
            card_alias = str(card.get("alias") or "")
            card_path = PurePosixPath(str(card.get("path") or "").strip("/")).as_posix()
            if (alias, path) != (card_alias, card_path):
                refusals.append({"code": "work_relay_experiments_results_mismatch",
                                 "message": "project.yaml's results repository and path differ from the card's.",
                                 "project_yaml": {"repository": alias, "path": path},
                                 "card": {"repository": card_alias, "path": card_path}})
    hosts = [row for row in (experiments.get("hosts") or []) if isinstance(row, Mapping)]
    if hosts:
        index = hosts_index_path(workspace, {"files": list(files), "knowledge": dict(knowledge)})
        known = read_hosts(index) if index else {}
        if not known:
            refusals.append({"code": "work_relay_experiments_hosts_index_missing",
                             "message": "Experiment hosts need the project's hosts index (hosts/hosts.yaml)."})
        attending = {str(member.get("worker_name") or "").strip().lower() for member in team}
        for position, row in enumerate(hosts):
            host = str(row.get("host") or "").strip()
            agent = str(row.get("ops_agent") or "").strip()
            if known and host not in known:
                refusals.append({"code": "work_relay_experiments_host_unknown", "index": position, "host": host,
                                 "message": f"{host!r} is not in the project's hosts index.",
                                 "known_hosts": sorted(known)})
            if agent.lower() not in attending:
                refusals.append({"code": "work_relay_experiments_ops_agent_not_attending", "index": position,
                                 "host": host, "ops_agent": agent,
                                 "message": "The ops agent must be the stable name of a worker attending the project."})
    return {"experiments_state": "refused" if refusals else "ok", "experiments_refusals": refusals}


__all__ = ["RESULTS_ROLE", "experiments_check"]
