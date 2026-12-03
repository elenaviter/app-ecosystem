"""W1061: finding the pb-mind programs and checking the project's pinned release."""

from __future__ import annotations

import types

import pytest

from project_board.client import knowledge_install as ki
from project_board.contract.errors import DomainError

PATHS = {
    "project_viewer": "/pkg/bin/project-viewer",
    "knowledge": "/pkg/bin/knowledge",
    "experiment": "/pkg/bin/experiment",
    "package_root": "/pkg/package",
    "ui_root": "/pkg/ui",
}


class _Unavailable(RuntimeError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def _package(paths=None, release="0.2.0", error=None):
    def get_paths():
        if error is not None:
            raise error
        return dict(paths or PATHS)

    return types.SimpleNamespace(paths=get_paths, package_version=lambda: release)


def _importer(package):
    def load(name):
        assert name == "pb_mind"
        if package is None:
            raise ImportError(name)
        return package

    return load


def _resolve(package, system="darwin", machine="arm64"):
    return ki.resolve(system=system, machine=machine, importer=_importer(package))


@pytest.mark.parametrize(
    ("system", "machine", "ok"),
    [("darwin", "arm64", True), ("linux", "x86_64", True), ("linux", "aarch64", True), ("linux", "arm64", True),
     ("linux", "amd64", True), ("darwin", "x86_64", False), ("win32", "AMD64", False)],
)
def test_supported_platforms_match_the_wheels(system, machine, ok):
    assert ki.platform_supported(system, machine) is ok


def test_everything_resolves_with_its_release():
    install = _resolve(_package())
    assert install == ki.KnowledgeInstall(release="0.2.0", **PATHS)


@pytest.mark.parametrize(
    ("package", "system", "code"),
    [
        (None, "darwin", "knowledge_not_installed"),
        (_package(error=_Unavailable("knowledge_package_missing", "no package folder")), "darwin", "knowledge_package_missing"),
        (_package(), "win32", "knowledge_platform_unsupported"),
        (_package(error=_Unavailable("knowledge_ui_missing", "no console at /home/x/ui")), "darwin", "knowledge_ui_missing"),
        (_package(error=_Unavailable("unexpected:/home/x", "cannot read /home/x")), "darwin", "knowledge_package_broken"),
        (_package(release=""), "darwin", "knowledge_release_unknown"),
        (_package(release="0.2.1rc1"), "darwin", "knowledge_release_unknown"),
    ],
)
def test_each_missing_piece_is_named(package, system, code):
    with pytest.raises(DomainError) as caught:
        _resolve(package, system=system)
    assert caught.value.code == code
    assert "/home/" not in str(caught.value.to_dict())


@pytest.mark.parametrize("error_type", [OSError, UnicodeError])
def test_unreadable_package_version_has_a_safe_refusal(error_type):
    package = _package()

    def unreadable_version():
        raise error_type("cannot read /home/x/release.yaml")

    package.package_version = unreadable_version
    with pytest.raises(DomainError) as caught:
        _resolve(package)
    assert caught.value.code == "knowledge_release_unknown"
    assert "/home/" not in str(caught.value.to_dict())


@pytest.mark.parametrize(("installed", "pinned"), [("0.2.0", "0.2.0"), ("0.2.0.post1", "0.2.0")])
def test_a_post_release_is_the_same_release(installed, pinned):
    ki.check_release(ki.KnowledgeInstall(release=installed, **PATHS), pinned)


@pytest.mark.parametrize(
    ("installed", "pinned", "code"),
    [
        ("0.2.0", "0.3.0", "knowledge_release_mismatch"),
        ("0.2.1", "0.2.0", "knowledge_release_mismatch"),
        ("0.2.0", "", "knowledge_release_unpinned"),
        ("0.2.0", "latest", "knowledge_release_invalid"),
        # The card pins the bare release; a post-release pin is refused, as the board refuses it (W1062).
        ("0.2.0", "0.2.0.post3", "knowledge_release_invalid"),
    ],
)
def test_a_release_other_than_the_pinned_one_is_refused_by_name(installed, pinned, code):
    with pytest.raises(DomainError) as caught:
        ki.check_release(ki.KnowledgeInstall(release=installed, **PATHS), pinned)
    assert caught.value.code == code
    if code == "knowledge_release_mismatch":
        assert caught.value.details == {"installed": installed, "pinned": pinned}


@pytest.mark.parametrize("code", ["knowledge_binary_missing", "knowledge_binary_not_executable"])
def test_a_program_code_is_split_into_a_plain_code_and_the_program(code):
    package = _package(error=_Unavailable(f"{code}:project-viewer", "project-viewer is not usable"))
    with pytest.raises(DomainError) as caught:
        _resolve(package)
    assert caught.value.code == code
    assert caught.value.details == {"program": "project-viewer"}


def test_the_package_codes_this_module_passes_through_are_the_wheels_own():
    # The Project Mind wheel's paths() raises
    # these; a rename there must be made here too.
    doc = ki.__doc__
    for code in ("knowledge_package_missing", "knowledge_ui_missing", "knowledge_binary_missing",
                 "knowledge_binary_not_executable", "knowledge_not_installed", "knowledge_package_broken"):
        assert f"``{code}``" in doc


def test_an_old_candidate_module_cannot_silently_replace_the_selected_mind():
    requested = []

    def importer(name):
        requested.append(name)
        if name == "pb_mind":
            raise ImportError(name)
        # A stale candidate is importable, but it belongs to another tuple.
        return _package(release="0.2.3")

    with pytest.raises(DomainError) as caught:
        ki.resolve(system="linux", machine="aarch64", importer=importer)
    assert caught.value.code == "knowledge_not_installed"
    assert requested == ["pb_mind"]
