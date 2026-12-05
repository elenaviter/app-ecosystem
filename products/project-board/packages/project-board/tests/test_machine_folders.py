"""W1154: a machine's folders, listed and created only inside its approved roots."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from project_board.client import machine_folders
from project_board.contract.errors import DomainError


def _code(call) -> str:
    with pytest.raises(DomainError) as caught:
        call()
    return caught.value.code


@pytest.fixture
def root(tmp_path: Path) -> Path:
    base = (tmp_path / "projects").resolve()
    (base / "steuer").mkdir(parents=True)
    (base / "Alpha").mkdir()
    (base / ".cache").mkdir()
    (base / "notes.md").write_text("x", encoding="utf-8")
    return base


def test_with_no_folder_the_approved_roots_are_listed(root: Path, tmp_path: Path) -> None:
    answer = machine_folders.list_folders([str(root), str(tmp_path / "gone")])

    assert answer == {"folder": "", "folders": [{"name": "projects", "path": str(root)}], "truncated": False}


def test_a_folder_lists_its_subfolders_by_name_without_hidden_ones_or_files(root: Path) -> None:
    answer = machine_folders.list_folders([str(root)], str(root))

    assert [row["name"] for row in answer["folders"]] == ["Alpha", "steuer"]
    assert answer["folder"] == str(root) and answer["truncated"] is False


def test_a_link_leading_outside_the_roots_is_not_offered(root: Path, tmp_path: Path) -> None:
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    os.symlink(outside, root / "away")
    os.symlink(root / "steuer", root / "steuer-link")

    names = [row["name"] for row in machine_folders.list_folders([str(root)], str(root))["folders"]]

    assert "away" not in names and "steuer-link" in names
    assert _code(lambda: machine_folders.list_folders([str(root)], str(root / "away"))) == \
        "work_machine_folder_outside_roots"


def test_a_folder_outside_the_roots_or_missing_is_refused_with_its_code(root: Path, tmp_path: Path) -> None:
    assert _code(lambda: machine_folders.list_folders([str(root)], str(tmp_path))) == \
        "work_machine_folder_outside_roots"
    assert _code(lambda: machine_folders.list_folders([str(root)], str(root / "nope"))) == \
        "work_machine_folder_missing"
    assert _code(lambda: machine_folders.list_folders([str(root)], str(root / "steuer" / ".." / ".." ))) == \
        "work_machine_folder_outside_roots"
    assert _code(lambda: machine_folders.list_folders([], "")) == "work_machine_folder_no_roots"


def test_a_long_folder_is_listed_up_to_the_limit(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(machine_folders, "LIST_LIMIT", 1)

    answer = machine_folders.list_folders([str(root)], str(root))

    assert [row["name"] for row in answer["folders"]] == ["Alpha"] and answer["truncated"] is True


def test_the_projects_folder_is_created_once_and_a_repeat_changes_nothing(root: Path) -> None:
    first = machine_folders.create_folder([str(root)], str(root), "  new   project ")
    again = machine_folders.create_folder([str(root)], str(root), "new project")

    assert first == {"path": str(root / "new project"), "created": True}
    assert again == {"path": str(root / "new project"), "created": False}
    assert (root / "new project").is_dir()


@pytest.mark.parametrize("name", ["", ".", "..", ".hidden", "a/b", "../x", "x" * 65, "a:b"])
def test_a_name_that_is_not_a_plain_folder_name_is_refused(root: Path, name: str) -> None:
    assert _code(lambda: machine_folders.create_folder([str(root)], str(root), name)) == \
        "work_machine_folder_name_invalid"


def test_a_folder_is_never_created_outside_the_roots_or_over_a_file(root: Path, tmp_path: Path) -> None:
    os.symlink(tmp_path, root / "out")

    assert _code(lambda: machine_folders.create_folder([str(root)], str(tmp_path), "x")) == \
        "work_machine_folder_outside_roots"
    assert _code(lambda: machine_folders.create_folder([str(root)], str(root), "out")) == \
        "work_machine_folder_outside_roots"
    assert _code(lambda: machine_folders.create_folder([str(root)], str(root), "notes.md")) == \
        "work_machine_folder_name_taken"
    assert not (tmp_path / "x").exists()
