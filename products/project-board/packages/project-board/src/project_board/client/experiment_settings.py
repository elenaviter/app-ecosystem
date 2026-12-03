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

import subprocess
from pathlib import Path, PurePosixPath
from typing import Any, Mapping, Sequence

import yaml

from .knowledge_location import ALIAS, hosts_index_path, read_hosts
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


def _read_git(checkout: Path, *args: str) -> str:
    if not (checkout / ".git").exists():
        return ""
    try:
        return subprocess.check_output(
            ["git", "-C", str(checkout), "-c", "core.fsmonitor=false", "--no-pager", *args],
            stderr=subprocess.DEVNULL, encoding="utf-8", timeout=3,
        ).strip()
    except (OSError, UnicodeError, subprocess.SubprocessError):
        return ""


def _results_route(results: Mapping[str, Any]) -> tuple[str, str]:
    return (
        str(results.get("repository") or "").strip(),
        PurePosixPath(str(results.get("path") or "").strip().strip("/")).as_posix(),
    )


def _results_card(repositories: Sequence[Mapping[str, Any]]) -> Mapping[str, Any] | None:
    return next((r for r in repositories if r.get("role") == RESULTS_ROLE), None)


def _card_route(card: Mapping[str, Any]) -> tuple[str, str]:
    return str(card.get("alias") or ""), PurePosixPath(str(card.get("path") or "").strip("/")).as_posix()


def core_view_sources(workspace: str, row: Mapping[str, Any],
                      repositories: Sequence[Mapping[str, Any]]) -> dict[str, dict[str, str]]:
    """Local source discovery; no fetch, checkout, or read of uncommitted settings."""
    if row.get("knowledge_kind") != "git" or row.get("knowledge_state") != "present":
        return {}
    clone = Path(workspace) / row["knowledge_alias"]
    branch = _read_git(clone, "symbolic-ref", "--quiet", "--short", "HEAD")
    upstream = _read_git(clone, "rev-parse", "--symbolic-full-name", "@{upstream}") if branch else ""
    if not upstream.startswith("refs/remotes/"):
        return {}
    sources = {"core_checkout": {"path": str(clone), "branch": branch, "upstream": upstream}}
    card = _results_card(repositories)
    if card is None:
        return sources
    package = PurePosixPath(row["knowledge_path"])
    settings = _read_git(clone, "show", f"{upstream}:{package / 'data/project.yaml'}")
    if not settings:
        settings = _read_git(clone, "show", f"{upstream}:{package / 'project.yaml'}")
    try:
        config = yaml.safe_load(settings)
    except yaml.YAMLError:
        return sources
    experiments = config.get("experiments") if isinstance(config, Mapping) else None
    results = experiments.get("results") if isinstance(experiments, Mapping) else None
    if not isinstance(results, Mapping) or _results_route(results) != _card_route(card):
        return sources
    repository, path = _card_route(card)
    if not ALIAS.fullmatch(repository) or ".." in PurePosixPath(path).parts:
        return sources
    branch = str(results.get("branch") or "").strip()
    if not branch:
        branch = _read_git(Path(workspace) / repository, "symbolic-ref", "--quiet", "--short", "HEAD")
    if branch and not branch.startswith("-") and _read_git(clone, "check-ref-format", "--branch", branch) == branch:
        sources["results_home"] = {"repository": repository, "path": path, "branch": branch}
    return sources


def experiments_check(workspace: str, *, knowledge: Mapping[str, Any], files: Sequence[Mapping[str, Any]],
                      repositories: Sequence[Mapping[str, Any]], team: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """``experiments_state`` and every refusal, each ``{code, ...}`` with the values it compared."""

    state, experiments = _settings(workspace, knowledge)
    refusals: list[dict[str, Any]] = []
    if state != "present":
        return {"experiments_state": state, "experiments_refusals": refusals}
    results = experiments.get("results")
    if isinstance(results, Mapping) and results:
        card = _results_card(repositories)
        alias, path = _results_route(results)
        if card is None:
            refusals.append({"code": "work_relay_experiments_results_role_missing",
                             "message": "The card lists no experiment-results repository.", "repository": alias})
        else:
            card_alias, card_path = _card_route(card)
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


__all__ = ["RESULTS_ROLE", "core_view_sources", "experiments_check"]
