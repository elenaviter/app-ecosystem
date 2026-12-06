"""Whether PM Center shows the journal this project's agents write to (W1165 4c, point 6 of the agreed design).

Two settings name journals and stay separate: the card's journal home, where agents write and search
(``repo:<alias>/<path>`` or ``host:<machine id>:<path>``), and the journals PM Center's own settings declare
(``data/project.yaml`` ``journals``: each ``{repository, host, path, layout}``). When the folder agents write their
entries to is none of PM Center's journal folders, nor inside one, PM Center doesn't show those entries. pb says so in
one sentence in ``pb worker context``; it changes neither setting (linking them is a later decision).
"""

from __future__ import annotations

import logging
from pathlib import PurePosixPath
from typing import Any, Mapping, Sequence

from ..contract.errors import DomainError
from ..contract.portable_refs import MachinePlaceRef, parse_journal_home_ref
from .experiment_settings import project_settings
from .journal_layout import journal_layout
from .knowledge_location import parse_location

LOGGER = logging.getLogger("problem_board.client.journal_settings")

NOT_SHOWN_CODE = "work_journal_home_not_in_pm_center"


def _clean(path: str) -> str:
    """A folder as written, without trailing slashes; a repository path also without leading ones.

    Machine paths are compared as written: ``~/x`` and ``/home/<user>/x`` are not resolved to one another.
    """

    text = str(path or "").strip()
    return (text.rstrip("/") or "/") if text.startswith(("/", "~")) else text.strip("/")


def _inside(folder: str, root: str) -> bool:
    return folder == root or folder.startswith(root.rstrip("/") + "/")


def _writes_to(journal_home_ref: str) -> tuple[str, str, str] | None:
    """``(kind, repository or machine, entries folder)`` for the card's journal home; None when it does not parse."""

    try:
        place = parse_journal_home_ref(journal_home_ref)
    except DomainError:  # a home that does not parse is journal_state's to report, not this check's
        return None
    home = PurePosixPath(place.path)
    entries = journal_layout(home, home).entries.as_posix()
    if isinstance(place, MachinePlaceRef):
        return "host", place.host, _clean(entries)
    return "repo", place.repository, _clean(entries)


def _core_repository(knowledge: Mapping[str, Any]) -> tuple[str, str]:
    """Where a journal root that names neither a repository nor a machine sits: the PM Center package's own place."""

    try:
        location = parse_location(str(knowledge.get("location") or ""))
    except DomainError:
        return "", ""
    return ("host", location.host_id) if location.kind == "host" else ("repo", location.alias)


def _roots(journals: Sequence[Any], knowledge: Mapping[str, Any]) -> list[tuple[str, str, str]]:
    core = _core_repository(knowledge)
    roots: list[tuple[str, str, str]] = []
    for row in journals:
        if not isinstance(row, Mapping) or not str(row.get("path") or "").strip():
            continue
        host, repository = str(row.get("host") or "").strip(), str(row.get("repository") or "").strip()
        kind, name = ("host", host) if host else ("repo", repository) if repository else core
        if kind:
            roots.append((kind, name, _clean(str(row["path"]))))
    return roots


def journals_check(workspace: str, *, knowledge: Mapping[str, Any], journal_home_ref: str,
                   project_ref: str = "") -> dict[str, Any]:
    """``{"journal_home_warning": {...}}`` when PM Center doesn't show the journal agents write to; else ``{}``.

    Nothing is said when PM Center isn't set up here, its settings can't be read, or the journal home is unknown:
    those have their own states (``experiments_state``, ``journal_state``).
    """

    writes = _writes_to(journal_home_ref) if journal_home_ref else None
    state, settings = project_settings(workspace, knowledge)
    if writes is None or state != "present":
        return {}
    journals = settings.get("journals") if isinstance(settings.get("journals"), list) else []
    roots = _roots(journals, knowledge)
    kind, name, entries = writes
    if any(kind == root_kind and name == root_name and _inside(entries, root_path)
           for root_kind, root_name, root_path in roots):
        return {}
    LOGGER.info("Problem Board journal home outcome=warned code=%s project=%s pm_center_journals=%d",
                NOT_SHOWN_CODE, project_ref, len(roots))
    return {"journal_home_warning": {
        "code": NOT_SHOWN_CODE,
        # Configuring PM Center is the project's people's (project direction, 4 Dec): the sentence says who sets it,
        # so no agent edits the settings on their behalf.
        "message": ("PM Center doesn't show the journal this project's agents write to, because its folder isn't "
                    "among the journals in PM Center's settings, which the project's people set in the Project "
                    "dialog."),
        "journal_home_ref": journal_home_ref,
        "pm_center_journals": [f"host:{n}:{p}" if k == "host" else f"repo:{n}/{p}" for k, n, p in roots],
    }}


__all__ = ["NOT_SHOWN_CODE", "journals_check"]
