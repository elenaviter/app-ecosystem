"""Where this machine's PB Knowledge programs are, and whether they are the project's release.

The ``pb-knowledge-base`` package ships the built ``project-viewer``,
``knowledge`` and ``experiment`` programs, the package folder they read at run
time and the built console. This module finds them, names any missing piece,
and checks the installed package release against the release a project pins
(the card's "Knowledge package" setting). It runs nothing and writes nothing.

Refusal codes: ``knowledge_platform_unsupported``, ``knowledge_not_installed``
(the wheel is not importable), the package's own codes passed through
(``knowledge_package_missing``: its package folder is incomplete;
``knowledge_ui_missing``; ``knowledge_binary_missing`` and
``knowledge_binary_not_executable``, with the program in
``details["program"]``), ``knowledge_release_unknown``, and from
:func:`check_release` ``knowledge_release_unpinned``,
``knowledge_release_invalid`` and ``knowledge_release_mismatch``.
"""

from __future__ import annotations

import importlib
import platform as _platform
import re
import sys
from dataclasses import dataclass
from typing import Any, Callable

from ..contract.errors import DomainError
from .url_redaction import redact

PACKAGE = "pb_knowledge_base"
# The platforms pb-knowledge-base has wheels for: (sys.platform prefix, machine).
SUPPORTED = (("darwin", "arm64"), ("linux", "x86_64"), ("linux", "aarch64"))
_RELEASE = re.compile(r"^(\d+(?:\.\d+)*)(?:\.post\d+)?$")  # installed: <release>[.postN]
_PIN = re.compile(r"^\d+(?:\.\d+)*$")  # pinned: the bare release (bundle.ref), as the board accepts it


@dataclass(frozen=True)
class KnowledgeInstall:
    """The resolved programs, package folder, console and release."""

    project_viewer: str
    knowledge: str
    experiment: str
    package_root: str
    ui_root: str
    release: str  # the package's own release, bundle.ref in its release.yaml


def platform_supported(system: str | None = None, machine: str | None = None) -> bool:
    system = system or sys.platform
    machine = (machine or _platform.machine()).lower()
    machine = {"amd64": "x86_64"}.get(machine, machine)
    if system.startswith("linux") and machine == "arm64":
        machine = "aarch64"
    return any(system.startswith(prefix) and machine == arch for prefix, arch in SUPPORTED)


def resolve(
    *,
    system: str | None = None,
    machine: str | None = None,
    importer: Callable[[str], Any] = importlib.import_module,
) -> KnowledgeInstall:
    """The installed PB Knowledge pieces, or a :class:`DomainError` naming the missing one."""

    if not platform_supported(system, machine):
        raise DomainError(
            "knowledge_platform_unsupported",
            f"The PB Knowledge programs run on macOS arm64 and Linux x86_64 or aarch64, not "
            f"{system or sys.platform} {machine or _platform.machine()}.",
            status=409,
        )
    try:
        package = importer(PACKAGE)
    except ImportError:
        raise DomainError(
            "knowledge_not_installed",
            "The pb-knowledge-base package is not installed with this pb; reinstall pb on a supported platform.",
            status=409,
        ) from None
    try:
        found = dict(package.paths())
    except Exception as exc:  # the package's KnowledgeUnavailable carries the code
        # The package names a program as "<code>:<program>"; pb codes are plain names.
        code, _, program = str(getattr(exc, "code", "") or "knowledge_package_broken").partition(":")
        raise DomainError(
            code, redact(str(exc)) or code, status=409, details={"program": program} if program else None
        ) from None
    release = str(package.package_version() or "")
    if not release:
        raise DomainError("knowledge_release_unknown", "The installed package names no release.", status=409)
    return KnowledgeInstall(
        project_viewer=str(found["project_viewer"]),
        knowledge=str(found["knowledge"]),
        experiment=str(found["experiment"]),
        package_root=str(found["package_root"]),
        ui_root=str(found["ui_root"]),
        release=release,
    )


def check_release(install: KnowledgeInstall, pinned: str) -> None:
    """Refuse unless the installed package is the release the project pins.

    The pin is a bare release (``0.2.0``), as the card stores it. An installed
    post-release of it (``0.2.0.post1``) is the same package content rebuilt,
    so it matches. An empty pin means the project has not chosen a release
    yet, which is refused too: the card must name one.
    """

    pinned = str(pinned or "").strip()
    if not pinned:
        raise DomainError(
            "knowledge_release_unpinned",
            "The project's card names no knowledge package release.",
            status=409,
        )
    want, have = _PIN.match(pinned), _RELEASE.match(install.release)
    if want is None:
        raise DomainError(
            "knowledge_release_invalid", f"The project's knowledge package release {pinned!r} is not a release.", status=400
        )
    if have is None or have.group(1) != pinned:
        raise DomainError(
            "knowledge_release_mismatch",
            f"This machine has PB Knowledge {install.release}; the project pins {pinned}. Update pb on this machine.",
            status=409,
            details={"installed": install.release, "pinned": pinned},
        )
