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

import logging
import os
import subprocess
from pathlib import Path, PurePosixPath
from typing import Any, Mapping, Sequence

import yaml

from .knowledge_location import ALIAS, hosts_index_path, read_hosts
from .project_area import git_package_root

RESULTS_ROLE = "experiment-results"


def project_settings(workspace: str, knowledge: Mapping[str, Any]) -> tuple[str, dict[str, Any]]:
    """The PM Center package's settings in this worker's checkout: ``("present", settings)`` or a named state."""

    located = git_package_root(workspace, knowledge)
    if located is None:
        return "unset" if not str(knowledge.get("location") or "").strip() else "not_git", {}
    root, _local = located
    # The package's settings are data/project.yaml (W1082 track A, section 2); a root copy is read only when data/
    # holds none (a package laid out before the move).
    path = root / "data" / "project.yaml"
    if not path.is_file():
        path = root / "project.yaml"
    if not root.is_dir():
        return "package_not_here", {}
    try:
        value = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except FileNotFoundError:
        return "no_settings", {}
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        return "settings_unreadable", {}
    return ("present", dict(value)) if isinstance(value, Mapping) else ("settings_unreadable", {})


def _settings(workspace: str, knowledge: Mapping[str, Any]) -> tuple[str, dict[str, Any]]:
    state, value = project_settings(workspace, knowledge)
    if state != "present":
        return state, {}
    experiments = value.get("experiments")
    return ("present", dict(experiments)) if isinstance(experiments, Mapping) else ("no_experiments", {})


def _read_git(checkout: Path, *args: str) -> str:
    if not (checkout / ".git").exists():
        return ""
    try:
        return subprocess.check_output(
            ["git", "-C", str(checkout), "-c", "core.fsmonitor=false", "--no-pager", *args],
            stderr=subprocess.DEVNULL, encoding="utf-8", timeout=3,
            env={**os.environ, "GIT_NO_LAZY_FETCH": "1", "GIT_TERMINAL_PROMPT": "0"},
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


def core_view_sources(workspace: str, row: Mapping[str, Any], repositories: Sequence[Mapping[str, Any]],
                      *, worker_name: str) -> dict[str, Any]:
    """Local source discovery; no fetch, checkout, or read of uncommitted settings."""
    diagnostics: list[dict[str, str]] = []
    sources: dict[str, Any] = {"core_view_diagnostics": diagnostics}
    log = logging.getLogger(__name__)

    def outcome(code: str, reason: str) -> dict[str, Any]:
        diagnostics.append({"code": code, "reason": reason})
        log.info("code=%s step=core_view_discovery project_ref=%s worker=%s reason=%s",
                 code, row.get("project_ref", ""), worker_name, reason)
        return sources

    clone = Path(workspace) / row["knowledge_alias"]
    branch = _read_git(clone, "symbolic-ref", "--quiet", "--short", "HEAD")
    upstream = _read_git(clone, "rev-parse", "--symbolic-full-name", "@{upstream}") if branch else ""
    if not upstream.startswith("refs/remotes/"):
        return outcome("work_core_view_upstream_unavailable", "The Core checkout needs a local branch with a remote-tracking upstream.")
    sources["core_checkout"] = {"path": str(clone), "branch": branch, "upstream": upstream}
    outcome("work_core_view_checkout_ready", "The Core checkout has a remote-tracking upstream.")
    card = _results_card(repositories)
    if card is None:
        return outcome("work_core_view_results_role_missing", "The project Card lists no separate experiment-results repository.")
    package = PurePosixPath(row["knowledge_path"])
    settings = _read_git(clone, "show", f"{upstream}:{package / 'data/project.yaml'}")
    if not settings:
        outcome("work_core_view_settings_root_fallback", "Reading project.yaml at the upstream package root.")
        settings = _read_git(clone, "show", f"{upstream}:{package / 'project.yaml'}")
    if not settings:
        return outcome("work_core_view_settings_unavailable", "Could not read project.yaml at the Core upstream.")
    try:
        config = yaml.safe_load(settings)
    except yaml.YAMLError:
        return outcome("work_core_view_settings_invalid", "The Core upstream project.yaml is invalid YAML.")
    experiments = config.get("experiments") if isinstance(config, Mapping) else None
    results = experiments.get("results") if isinstance(experiments, Mapping) else None
    if not isinstance(results, Mapping) or _results_route(results) != _card_route(card):
        return outcome("work_core_view_results_route_mismatch", "The upstream results home must match the project Card repository and path.")
    repository, path = _card_route(card)
    if not ALIAS.fullmatch(repository) or ".." in PurePosixPath(path).parts:
        return outcome("work_core_view_results_route_invalid", "The results home needs a valid repository alias and relative path.")
    branch = str(results.get("branch") or "").strip()
    if not branch:
        outcome("work_core_view_results_branch_fallback", "Looking up the branch in the local results checkout.")
        branch = _read_git(Path(workspace) / repository, "symbolic-ref", "--quiet", "--short", "HEAD")
    if not branch or branch.startswith("-") or _read_git(clone, "check-ref-format", "--branch", branch) != branch:
        return outcome("work_core_view_results_branch_unavailable", "The results home needs a valid configured or local branch.")
    sources["results_home"] = {"repository": repository, "path": path, "branch": branch}
    return outcome("work_core_view_results_ready", "The upstream results home matches the project Card.")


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


__all__ = ["RESULTS_ROLE", "core_view_sources", "experiments_check", "project_settings"]
