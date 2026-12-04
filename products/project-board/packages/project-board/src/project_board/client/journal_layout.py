"""Where a journal home keeps its entries and its plan export.

A journal home has one of two layouts, decided by where it sits:

- a classic journal home keeps its entries under ``<home>/journal`` and its plan
  export under ``<home>/plan``;
- a PM Center journals node, ``<project>/data/journals/<tree path>``, is a node of
  the project's product tree, and PM Center refuses a file whose folder is not a
  node. Its entries sit flat in the home itself, and its plan export sits in the
  data folder ``<project>/data/plan/<tree path>``.

Every reader and writer of a journal home asks this module, so a home keeps one
layout for the running entries, the journal index, the authoring hint and the
plan export.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path, PurePosixPath

DATA_DIRECTORY = "data"
JOURNALS_DIRECTORY = "journals"
PLAN_DIRECTORY = "plan"
CLASSIC_ENTRIES_DIRECTORY = "journal"


@dataclass(frozen=True)
class JournalLayout:
    """The folders of one journal home."""

    home: Path
    entries: Path
    plan: Path
    tree_node: bool

    @property
    def entries_relative(self) -> PurePosixPath:
        """The entries folder relative to the home (``.`` for a tree node)."""

        return PurePosixPath(self.entries.relative_to(self.home).as_posix())


def _tree_path(home_path: str | PurePosixPath) -> tuple[str, ...] | None:
    """The tree path when the home is a journals node, ``<project>/data/journals/<tree path>``.

    Read from the home's path inside its repository, never from the absolute path:
    a clone or workspace that sits under some ``data/journals`` folder of its own
    does not make a classic home a node.
    """

    parts = PurePosixPath(home_path).parts
    for index in range(1, len(parts) - 1):
        if parts[index] == DATA_DIRECTORY and parts[index + 1] == JOURNALS_DIRECTORY:
            return parts[index + 2:]
    return None


def journal_layout(home: Path, home_path: str | PurePosixPath) -> JournalLayout:
    """The layout of the journal home at ``home``, whose path in its repository is ``home_path``."""

    home = Path(home)
    tree_path = _tree_path(home_path)
    if tree_path is None:
        return JournalLayout(
            home=home,
            entries=home / CLASSIC_ENTRIES_DIRECTORY,
            plan=home / PLAN_DIRECTORY,
            tree_node=False,
        )
    data = home.parents[len(tree_path)]
    return JournalLayout(
        home=home,
        entries=home,
        plan=data.joinpath(PLAN_DIRECTORY, *tree_path),
        tree_node=True,
    )


__all__ = ["JournalLayout", "journal_layout"]
