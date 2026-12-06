"""Where a project's knowledge package is, for this agent (W1063, on W1062's card section).

The card's "Knowledge package" section holds one location and one release:

- ``git:<repo-alias>/<path>``: a folder in a repository the card lists. This
  agent reads it in its own clone of that repository.
- ``host:<host-id>:<path>``: a folder on one of the project's hosts, with no
  git remote. It is never cloned: its data stays on that host, and only an
  agent on that host reads it directly; elsewhere that host serves it.

The board checks the syntax only. It cannot read the project's hosts index,
``hosts/hosts.yaml`` in the project's files, so pb checks a host id against it
here: at set time (:func:`require_known_host`) and at every context read
(:func:`knowledge_context`).

``knowledge_state`` is one of:

- ``present``: the folder is here;
- ``missing``: the clone or the host is here, the folder is not;
- ``not_cloned``: a ``git:`` location without this agent's clone;
- ``elsewhere``: a ``host:`` location on another host this agent is matched
  to; that host serves it;
- ``host_unmatched``: this agent is in no host's ``agents`` list, so pb
  cannot tell where it runs; add it to its host's entry;
- ``host_unknown``: the location's host id is not in the hosts index;
- ``hosts_index_missing``: the project lists no hosts index, or it is not in
  this agent's clone;
- ``invalid``: the stored location does not parse (the board refuses such a
  value, so this means a board older or newer than this client);
- ``unset``: no location.

It reads files and writes nothing.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Mapping

import yaml

from ..contract.errors import DomainError

KNOWLEDGE_STATES = (
    "present",
    "missing",
    "not_cloned",
    "elsewhere",
    "host_unmatched",
    "host_unknown",
    "hosts_index_missing",
    "invalid",
    "unset",
)
HOST_ID = re.compile(r"^[a-z0-9][a-z0-9-]*$")
ALIAS = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
HOSTS_INDEX = PurePosixPath("hosts/hosts.yaml")
MAX_PATH = 256


@dataclass(frozen=True)
class Location:
    kind: str  # "git" or "host"
    alias: str  # the repository alias, for git
    host_id: str  # the host id, for host
    path: str


def _path_ok(path: str, *, kind: str) -> bool:
    if not path or len(path) > MAX_PATH or any(ord(c) < 32 or ord(c) == 127 for c in path):
        return False
    parts = path.split("/")
    if ".." in parts:
        return False
    if kind == "git":  # inside the repository
        return not path.startswith("/") and path.strip("/") != ""
    return (path.startswith("/") and path != "/") or (path.startswith("~/") and path != "~/")


def parse_location(uri: str) -> Location:
    """The location's parts, or ``knowledge_location_invalid`` with the expected forms."""

    uri = str(uri or "").strip()
    location: Location | None = None
    if uri.startswith("git:"):
        alias, _, path = uri[4:].partition("/")
        if ALIAS.match(alias) and _path_ok(path, kind="git"):
            location = Location("git", alias, "", path.rstrip("/"))
    elif uri.startswith("host:"):
        host_id, sep, path = uri[5:].partition(":")
        if sep and HOST_ID.match(host_id) and _path_ok(path, kind="host"):
            location = Location("host", "", host_id, path)
    if location is None:
        raise DomainError(
            "knowledge_location_invalid",
            f"{uri!r} is not a knowledge location: write git:<repo-alias>/<path> or host:<host-id>:<path> "
            "(the path absolute or under ~/).",
            status=400,
        )
    return location


# W1066 (amendment 1, F2): once the card's files move into a git: package, its hosts index is here, under the
# package's project area.
# W1082 finding 1: the data location is the package's project root, holding project.yaml and data/; the knowledge
# (ontology/, wiki/, skills/) is under data/ (the package's knowledge/model.md, "data/ by convention"; the project
# root is "the folder that holds data/"). Every path into the knowledge goes through PACKAGE_DATA.
PACKAGE_DATA = PurePosixPath("data")
PACKAGE_HOSTS_INDEX = PurePosixPath("wiki/project/environment/hosts/hosts.yaml")


def hosts_index_path(workspace: str, record: Mapping[str, Any]) -> Path | None:
    """The project's hosts index in this agent's clone.

    The card-listed file at ``hosts/hosts.yaml`` of a repository comes first. When the card lists none (its files
    moved into the knowledge package, W1066) and the location is ``git:``, the package's own
    ``wiki/project/environment/hosts/hosts.yaml`` in this agent's clone is the index.
    """

    if not workspace:
        return None
    listed = False
    for row in record.get("files") or []:
        if not isinstance(row, Mapping):
            continue
        path = PurePosixPath(str(row.get("path") or ""))
        if path.parts[-2:] == HOSTS_INDEX.parts:
            listed = True
            local = Path(workspace) / str(row.get("alias") or "") / path
            if local.is_file():
                return local
    knowledge = record.get("knowledge") if isinstance(record.get("knowledge"), Mapping) else {}
    location = str(knowledge.get("location") or "").strip()
    if listed or not location.startswith("git:"):
        return None
    try:
        parsed = parse_location(location)
    except DomainError:
        return None
    local = Path(workspace) / parsed.alias / parsed.path / PACKAGE_DATA / PACKAGE_HOSTS_INDEX
    return local if local.is_file() else None


def read_hosts(index: Path) -> dict[str, dict[str, Any]]:
    """The index's hosts by id; an unreadable or malformed index reads as no index."""

    try:
        data = yaml.safe_load(index.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        return {}
    rows = data.get("hosts") if isinstance(data, Mapping) else None
    hosts: dict[str, dict[str, Any]] = {}
    for row in rows if isinstance(rows, list) else []:
        if isinstance(row, Mapping) and HOST_ID.match(str(row.get("host_id") or "")):
            hosts[str(row["host_id"])] = dict(row)
    return hosts


def this_agents_host(hosts: Mapping[str, Mapping[str, Any]], alias: str) -> str:
    """The id of the host whose ``agents`` list names this agent's alias, or ``""``."""

    for host_id, row in hosts.items():
        if alias and alias in [str(a) for a in row.get("agents") or []]:
            return host_id
    return ""


def require_known_host(workspace: str, record: Mapping[str, Any], host_id: str) -> None:
    """Refuse a host id the project's hosts index does not list (set time, before calling the board)."""

    index = hosts_index_path(workspace, record)
    hosts = read_hosts(index) if index else {}
    if not hosts:
        raise DomainError(
            "knowledge_hosts_index_missing",
            "The project lists no hosts index (hosts/hosts.yaml in its files), or it is not in this agent's clone.",
            status=409,
        )
    if host_id not in hosts:
        raise DomainError(
            "knowledge_host_unknown",
            f"{host_id!r} is not one of the project's hosts: {', '.join(sorted(hosts))}.",
            status=409,
            details={"known_hosts": sorted(hosts)},
        )


def knowledge_context(
    workspace: str, record: Mapping[str, Any], alias: str, *, home: str | None = None, this_host: str = ""
) -> dict[str, Any]:
    """The ``knowledge_*`` fields of ``pb worker context`` for this agent.

    ``this_host`` is this relay's own host id. A ``host:`` location naming it is on this machine whatever the
    hosts index says (W1179: a project with no repository has no hosts index, yet its folder is here)."""

    section = record.get("knowledge") if isinstance(record.get("knowledge"), Mapping) else {}
    uri = str(section.get("location") or "").strip()
    fields: dict[str, Any] = {
        "knowledge_location": uri,
        "knowledge_kind": "",
        "knowledge_alias": "",
        "knowledge_host_id": "",
        "knowledge_path": "",
        "knowledge_release": str(section.get("release") or "").strip(),
        "knowledge_local_path": "",
        "knowledge_state": "unset",
        # W1064: where the project's knowledge keeper operates the package, and whether that is this agent's host.
        "knowledge_keeper_host": str(section.get("keeper_host") or "").strip(),
        "knowledge_keeper_here": False,
    }
    index = hosts_index_path(workspace, record)
    hosts = read_hosts(index) if index else {}
    here = this_agents_host(hosts, alias) if hosts else ""
    if fields["knowledge_keeper_host"]:
        fields["knowledge_keeper_here"] = bool(here) and here == fields["knowledge_keeper_host"]
    if not uri:
        return fields
    try:
        location = parse_location(uri)
    except DomainError:
        fields["knowledge_state"] = "invalid"
        return fields
    fields.update(knowledge_kind=location.kind, knowledge_path=location.path)
    if location.kind == "git":
        fields["knowledge_alias"] = location.alias
        clone = Path(workspace) / location.alias if workspace else None
        if clone is None or not (clone / ".git").exists():
            fields["knowledge_state"] = "not_cloned"
            return fields
        local = clone / location.path
        fields["knowledge_local_path"] = str(local)
        fields["knowledge_state"] = "present" if local.is_dir() else "missing"
        return fields
    fields["knowledge_host_id"] = location.host_id
    # A folder on a host is operated by a keeper on that host (W1064).
    fields["knowledge_keeper_host"] = location.host_id
    fields["knowledge_keeper_here"] = bool(here) and here == location.host_id
    if this_host and location.host_id == this_host:
        here = this_host
        fields["knowledge_keeper_here"] = True
    if not hosts and here != location.host_id:
        fields["knowledge_state"] = "hosts_index_missing"
    elif location.host_id not in hosts and here != location.host_id:
        fields["knowledge_state"] = "host_unknown"
    else:
        if not here:
            fields["knowledge_state"] = "host_unmatched"
        elif here != location.host_id:
            fields["knowledge_state"] = "elsewhere"
        else:
            path = location.path
            if path.startswith("~/"):
                path = os.path.join(home or os.path.expanduser("~"), path[2:])
            fields["knowledge_local_path"] = path
            fields["knowledge_state"] = "present" if Path(path).is_dir() else "missing"
    return fields
