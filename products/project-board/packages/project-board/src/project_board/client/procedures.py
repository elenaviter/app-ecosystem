from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import uuid
from contextlib import ExitStack
from pathlib import Path, PurePosixPath
from typing import Any, Mapping, Sequence

from ..contract.errors import DomainError
from .io import atomic_write_json, atomic_write_text, exclusive_lock


PROCEDURE_ID = "problem-board-worker"
PROCEDURE_MARKER = "Managed by Problem Board procedure package."
LEGACY_PROCEDURE_MARKER = "Generated from Problem Board procedures/agent-worker.md."
SOURCE_MANIFEST = "package.json"
INSTALLED_MANIFEST = "package-manifest.json"
# Beside SKILL.md, outside the verified release tree: which pb installed this
# skill, so an agent finds pb wherever the person installed it (W304 finding 7).
INSTALLED_BY = "installed-by.json"
INSTALLED_BY_SCHEMA = "problem-board.procedure-installed-by.v1"
SOURCE_SCHEMA = "problem-board.procedure-source.v1"
INSTALLED_SCHEMA = "problem-board.procedure-package.v2"
# The release keeps a verbatim copy of the source entrypoint. It is not named
# SKILL.md, because skill catalogs that scan for that name would list every
# retained release as another skill (W417). Releases installed before keep
# the legacy name, which verification still accepts from their manifest.
INSTALLED_SOURCE_ENTRYPOINT = "_source/SKILL.source.md"
LEGACY_SOURCE_ENTRYPOINTS = ("_source/SKILL.md",)
_REVISION_PATTERN = r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}"
_RELEASE_PATTERN = r"[0-9a-f]{64}-[0-9a-f]{12}"
_REVISION_RE = re.compile(rf"^{_REVISION_PATTERN}$")
_MARKER_RE = re.compile(
    rf"<!-- {re.escape(PROCEDURE_MARKER)} revision=(?P<revision>{_REVISION_PATTERN}) "
    rf"digest=(?P<digest>[0-9a-f]{{64}}) release=(?P<release>{_RELEASE_PATTERN}) -->"
)


def source_package_path() -> Path:
    return Path(__file__).resolve().parents[1] / "procedures" / PROCEDURE_ID


def source_revision_ledger_path() -> Path:
    return Path(__file__).resolve().parents[1] / "procedure-revisions.json"


def source_path() -> Path:
    return source_package_path() / "SKILL.md"


def _sha256(value: bytes | str) -> str:
    payload = value.encode("utf-8") if isinstance(value, str) else value
    return hashlib.sha256(payload).hexdigest()


def _relative_file(value: Any, *, field: str) -> str:
    raw = str(value or "").strip().replace("\\", "/")
    path = Path(raw)
    if not raw or path.is_absolute() or ".." in path.parts or "." in path.parts:
        raise DomainError(
            "work_agent_procedure_manifest_invalid",
            f"{field} must be a package-relative file path.",
            details={"field": field, "value": raw},
        )
    return path.as_posix()


def _read_source_package() -> dict[str, Any]:
    root = source_package_path()
    manifest_path = root / SOURCE_MANIFEST
    if manifest_path.is_symlink():
        raise DomainError(
            "work_agent_procedure_manifest_invalid",
            "The Project Board worker procedure package manifest must be a regular file.",
            details={"path": str(manifest_path)},
        )
    try:
        definition = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise DomainError(
            "work_agent_procedure_manifest_unreadable",
            "The Project Board worker procedure package manifest could not be read.",
            details={"path": str(manifest_path), "error": str(exc)},
        ) from exc
    if not isinstance(definition, Mapping) or definition.get("schema") != SOURCE_SCHEMA:
        raise DomainError(
            "work_agent_procedure_manifest_invalid",
            "The Project Board worker procedure package manifest has an unsupported schema.",
            details={"path": str(manifest_path)},
        )
    expected_definition_fields = {
        "schema",
        "package_id",
        "revision",
        "entrypoint",
        "references",
    }
    if set(definition) != expected_definition_fields:
        raise DomainError(
            "work_agent_procedure_manifest_invalid",
            "The worker procedure package manifest fields do not match its schema.",
            details={
                "path": str(manifest_path),
                "expected_fields": sorted(expected_definition_fields),
                "actual_fields": sorted(str(field) for field in definition),
            },
        )
    if str(definition.get("package_id") or "") != PROCEDURE_ID:
        raise DomainError(
            "work_agent_procedure_manifest_invalid",
            "The worker procedure package id does not match its installation id.",
            details={"path": str(manifest_path)},
        )
    revision = str(definition.get("revision") or "").strip()
    if not _REVISION_RE.fullmatch(revision):
        raise DomainError(
            "work_agent_procedure_manifest_invalid",
            "The worker procedure package revision must be a portable token.",
            details={"path": str(manifest_path)},
        )
    entrypoint = _relative_file(definition.get("entrypoint"), field="entrypoint")
    if entrypoint != "SKILL.md":
        raise DomainError(
            "work_agent_procedure_manifest_invalid",
            "The worker procedure package entrypoint must be SKILL.md.",
            details={"path": str(manifest_path), "entrypoint": entrypoint},
        )
    raw_references = definition.get("references")
    if not isinstance(raw_references, list):
        raise DomainError(
            "work_agent_procedure_manifest_invalid",
            "The worker procedure package references must be a list.",
            details={"path": str(manifest_path)},
        )
    references = [
        _relative_file(value, field=f"references[{index}]")
        for index, value in enumerate(raw_references)
    ]
    if any(not value.startswith("references/") for value in references):
        raise DomainError(
            "work_agent_procedure_manifest_invalid",
            "Every worker procedure reference must live under references/.",
            details={"references": references},
        )
    declared = [entrypoint, *references]
    if len(declared) != len(set(declared)):
        raise DomainError(
            "work_agent_procedure_manifest_invalid",
            "The worker procedure package declares a file more than once.",
            details={"files": declared},
        )

    package_paths = list(root.rglob("*"))
    symlinks = sorted(
        path.relative_to(root).as_posix()
        for path in package_paths
        if path.is_symlink()
    )
    if symlinks:
        raise DomainError(
            "work_agent_procedure_manifest_invalid",
            "The worker procedure source package must not contain symbolic links.",
            details={"paths": symlinks},
        )
    actual = sorted(
        path.relative_to(root).as_posix()
        for path in package_paths
        if path.is_file() and path != manifest_path
    )
    undeclared = sorted(set(actual) - set(declared))
    if undeclared:
        raise DomainError(
            "work_agent_procedure_manifest_incomplete",
            "The worker procedure package contains files that its manifest does not declare.",
            details={"files": undeclared},
        )

    contents: dict[str, str] = {}
    digests: dict[str, str] = {}
    for relative in declared:
        path = root / relative
        if path.is_symlink() or not path.is_file():
            raise DomainError(
                "work_agent_procedure_file_missing",
                "A declared worker procedure package file is missing or is not a regular file.",
                details={"path": str(path), "relative_path": relative},
            )
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError) as exc:
            raise DomainError(
                "work_agent_procedure_file_unreadable",
                "A declared worker procedure package file could not be read.",
                details={"path": str(path), "relative_path": relative},
            ) from exc
        contents[relative] = text
        digests[relative] = _sha256(text)

    digest_input = {
        "schema": SOURCE_SCHEMA,
        "package_id": PROCEDURE_ID,
        "revision": revision,
        "entrypoint": entrypoint,
        "references": references,
        "files": digests,
    }
    package_digest = _sha256(
        json.dumps(digest_input, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
    )
    return {
        **digest_input,
        "source_root": str(root),
        "source_manifest": str(manifest_path),
        "source_digest": package_digest,
        "contents": contents,
    }


def source_package() -> dict[str, Any]:
    package = _read_source_package()
    return {key: value for key, value in package.items() if key != "contents"}


def _target_path(
    target: str, root: Path, claude_root: Path | None = None, codex_root: Path | None = None
) -> Path:
    # W763: a Claude profile reads its skills from its own configuration
    # directory, never from ~/.claude, so the skill goes where the profile is.
    destinations = {
        "codex": (codex_root or root / ".codex") / "skills" / PROCEDURE_ID / "SKILL.md",
        "claude-code": (claude_root or root / ".claude") / "skills" / PROCEDURE_ID / "SKILL.md",
    }
    clean = str(target or "").strip().lower()
    path = destinations.get(clean)
    if path is None:
        raise DomainError(
            "work_agent_procedure_target_invalid",
            "Agent procedure target must be codex or claude-code.",
        )
    return path


def _target_destinations(
    targets: Sequence[str], root: Path, claude_root: Path | Sequence[Path] | None = None,
    codex_root: Path | None = None,
) -> list[tuple[str, Path]]:
    """One destination per target, and for claude-code one per Claude configuration directory (W969)."""

    claude_roots: list[Path | None] = (
        list(claude_root) if isinstance(claude_root, (list, tuple)) else [claude_root]
    )
    destinations: list[tuple[str, Path]] = []
    seen: set[tuple[str, str]] = set()
    for raw in targets:
        target = str(raw or "").strip().lower()
        for one_root in (claude_roots if target == "claude-code" else [None]):
            destination = _target_path(target, root, one_root, codex_root)
            key = (target, str(destination))
            if key in seen:
                continue
            seen.add(key)
            destinations.append((target, destination))
    return destinations


def _home_path(home: str | Path | None) -> Path:
    """Return an absolute lexical home path without following symlinks."""

    selected = Path(home).expanduser() if home is not None else Path.home()
    return Path(os.path.abspath(selected))


def _first_symlink_component(base: Path, path: Path) -> Path | None:
    """Find the first symlink from ``base`` through ``path``, inclusively."""

    try:
        relative = path.relative_to(base)
    except ValueError as exc:
        raise DomainError(
            "work_agent_procedure_path_invalid",
            "The worker procedure path must remain inside the selected home.",
            details={"home": str(base), "path": str(path)},
        ) from exc
    current = base
    for part in (None, *relative.parts):
        if part is not None:
            current /= part
        if current.is_symlink():
            return current
    return None


def _procedure_path_symlink(destination: Path, path: Path) -> Path | None:
    # target/.codex|.claude/skills/problem-board-worker/SKILL.md
    home = destination.parents[3]
    try:
        path.relative_to(home)
    except ValueError as exc:
        raise DomainError(
            "work_agent_procedure_path_invalid",
            "The worker procedure path must remain inside the selected home.",
            details={"home": str(home), "path": str(path)},
        ) from exc
    return _first_symlink_component(Path(path.anchor), path)


def _require_safe_install_paths(destination: Path) -> None:
    """Reject topology that could redirect an install outside its chosen home."""

    endpoints = (
        destination,
        destination.parent / ".procedure-install.lock",
        destination.parent / "references" / "releases",
    )
    for endpoint in endpoints:
        symlink = _procedure_path_symlink(destination, endpoint)
        if symlink is not None:
            raise DomainError(
                "work_agent_procedure_unsafe_path",
                "The worker procedure installation path contains a symbolic link.",
                status=409,
                details={
                    "path": str(endpoint),
                    "symbolic_link": str(symlink),
                },
            )


def _managed_identity(text: str) -> dict[str, str] | None:
    match = _MARKER_RE.search(text)
    if not match:
        return None
    return {key: str(value) for key, value in match.groupdict().items()}


def _linked_from_a_reference(package: Mapping[str, Any], relative: str) -> bool:
    """True when another declared reference links this one by its relative path."""

    target = PurePosixPath(relative)
    for other in package["references"]:
        if other == relative:
            continue
        link = PurePosixPath(os.path.relpath(target, PurePosixPath(other).parent)).as_posix()
        text = str(package["contents"].get(other) or "")
        if f"]({link})" in text or f"]({link}#" in text:
            return True
    return False


def _render_entrypoint(package: Mapping[str, Any], release: str) -> str:
    source = str(package["contents"][package["entrypoint"]])
    if PROCEDURE_MARKER in source:
        raise DomainError(
            "work_agent_procedure_entrypoint_invalid",
            "The source SKILL.md must not contain an installed-package marker.",
        )
    reference_root = f"references/releases/{release}/"
    rendered = source
    for relative in package["references"]:
        source_link = f"]({relative})"
        if source_link not in rendered:
            # W563: a module of a split reference is linked from its index
            # (references/coordinator.md links coordinator/<module>.md), so a
            # one-rule change reloads one module, not the whole reference.
            if _linked_from_a_reference(package, relative):
                continue
            raise DomainError(
                "work_agent_procedure_entrypoint_invalid",
                "Every declared worker procedure reference must be linked from SKILL.md "
                "or from another declared reference.",
                details={"reference": relative},
            )
        installed_relative = Path(relative).relative_to("references").as_posix()
        rendered = rendered.replace(
            source_link,
            f"]({reference_root}{installed_relative})",
        )
    marker = (
        f"<!-- {PROCEDURE_MARKER} revision={package['revision']} "
        f"digest={package['source_digest']} release={release} -->"
    )
    if rendered.startswith("---\n"):
        end = rendered.find("\n---\n", 4)
        if end < 0:
            raise DomainError(
                "work_agent_procedure_entrypoint_invalid",
                "The worker procedure SKILL.md front matter is not closed.",
            )
        insertion = end + len("\n---\n")
        return rendered[:insertion] + "\n" + marker + "\n" + rendered[insertion:].lstrip("\n")
    return marker + "\n\n" + rendered


def _validate_staged_release(
    stage: Path,
    manifest: Mapping[str, Any],
    package: Mapping[str, Any],
    rendered: str,
) -> None:
    expected_files = {
        INSTALLED_MANIFEST,
        INSTALLED_SOURCE_ENTRYPOINT,
        *(
            Path(relative).relative_to("references").as_posix()
            for relative in package["references"]
        ),
    }
    staged_paths = [
        path
        for path in stage.rglob("*")
        if path.is_file() or path.is_symlink()
    ]
    actual_files = {path.relative_to(stage).as_posix() for path in staged_paths}
    if actual_files != expected_files or any(path.is_symlink() for path in staged_paths):
        raise DomainError(
            "work_agent_procedure_stage_invalid",
            "The staged worker procedure generation does not match its file manifest.",
            details={
                "expected_files": sorted(expected_files),
                "actual_files": sorted(actual_files),
            },
        )

    manifest_path = stage / INSTALLED_MANIFEST
    try:
        staged_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise DomainError(
            "work_agent_procedure_stage_invalid",
            "The staged worker procedure manifest is unreadable.",
            details={"path": str(manifest_path), "error": str(exc)},
        ) from exc
    if staged_manifest != dict(manifest):
        raise DomainError(
            "work_agent_procedure_stage_invalid",
            "The staged worker procedure manifest does not match the intended package.",
            details={"path": str(manifest_path)},
        )
    if _sha256(rendered) != str(manifest["entrypoint_installed_sha256"]):
        raise DomainError(
            "work_agent_procedure_stage_invalid",
            "The staged worker procedure entrypoint digest is inconsistent.",
        )

    source_entrypoint = stage / INSTALLED_SOURCE_ENTRYPOINT
    try:
        source_text = source_entrypoint.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise DomainError(
            "work_agent_procedure_stage_invalid",
            "The staged worker procedure source entrypoint is unreadable.",
            details={"path": str(source_entrypoint), "error": str(exc)},
        ) from exc
    if _sha256(source_text) != package["files"][package["entrypoint"]]:
        raise DomainError(
            "work_agent_procedure_stage_invalid",
            "The staged worker procedure source entrypoint failed digest verification.",
            details={"path": str(source_entrypoint)},
        )
    if _render_entrypoint(package, str(manifest["release"])) != rendered:
        raise DomainError(
            "work_agent_procedure_stage_invalid",
            "The staged worker procedure entrypoint is not reproducible from its source.",
        )

    for relative in package["references"]:
        installed_relative = Path(relative).relative_to("references")
        actual = _sha256((stage / installed_relative).read_bytes())
        expected = package["files"][relative]
        if actual != expected:
            raise DomainError(
                "work_agent_procedure_stage_invalid",
                "A staged worker procedure reference failed digest verification.",
                details={"file": relative, "expected": expected, "actual": actual},
            )


def _install_release(
    destination: Path,
    package: Mapping[str, Any],
) -> tuple[str, str]:
    releases = destination.parent / "references" / "releases"
    _require_safe_install_paths(destination)
    releases.mkdir(parents=True, exist_ok=True, mode=0o700)
    _require_safe_install_paths(destination)
    release = f"{package['source_digest']}-{uuid.uuid4().hex[:12]}"
    stage = releases / f".{release}.tmp"
    final = releases / release
    rendered = _render_entrypoint(package, release)
    manifest = {
        "schema": INSTALLED_SCHEMA,
        "package_id": PROCEDURE_ID,
        "source_schema": SOURCE_SCHEMA,
        "source_revision": package["revision"],
        "source_digest": package["source_digest"],
        "source_entrypoint": package["entrypoint"],
        "source_entrypoint_snapshot": INSTALLED_SOURCE_ENTRYPOINT,
        "source_references": package["references"],
        "source_files": package["files"],
        "release": release,
        "entrypoint": "SKILL.md",
        "entrypoint_source_sha256": package["files"][package["entrypoint"]],
        "entrypoint_installed_sha256": _sha256(rendered),
    }
    try:
        stage.mkdir(mode=0o700)
        atomic_write_text(
            stage / INSTALLED_SOURCE_ENTRYPOINT,
            package["contents"][package["entrypoint"]],
        )
        for relative in package["references"]:
            installed_relative = Path(relative).relative_to("references")
            atomic_write_text(stage / installed_relative, package["contents"][relative])
        atomic_write_json(stage / INSTALLED_MANIFEST, manifest)
        _validate_staged_release(stage, manifest, package, rendered)
        _require_safe_install_paths(destination)
        os.replace(stage, final)
        # SKILL.md is the package pointer. It changes only after the complete,
        # immutable reference generation and its manifest are readable.
        _require_safe_install_paths(destination)
        atomic_write_text(destination, rendered)
    finally:
        if stage.exists():
            shutil.rmtree(stage)
    return release, rendered


def _prune_releases(
    destination: Path, current: str, previous: str | None = None
) -> list[str]:
    """Remove every release generation except the current one and the one it replaced.

    The caller holds the install lock. The current generation is the one
    SKILL.md points at. The previous one stays because a session that loaded
    the previous SKILL.md still follows that generation's links until it
    re-reads. When the caller does not know which generation was replaced (an
    install that found the host already current), the newest other generation
    by modification time is taken as the previous one: installs are serialized
    per target and each creates one generation, so the newest other one is the
    one the current SKILL.md replaced. Older generations are pointed at by no
    SKILL.md on disk; left in place, a reader that finds a reference by
    directory listing instead of through the SKILL.md pointer reads stale
    instructions with nothing marking them stale.
    """

    releases = destination.parent / "references" / "releases"
    if not releases.is_dir():
        return []
    generations = [
        path
        for path in releases.iterdir()
        if path.is_dir() and not path.is_symlink()
    ]
    if not previous:
        others = sorted(
            (path for path in generations if path.name != current),
            key=lambda path: path.stat().st_mtime,
        )
        previous = others[-1].name if others else ""
    kept = {current, previous}
    pruned: list[str] = []
    for path in sorted(generations, key=lambda path: path.name):
        if path.name in kept:
            continue
        shutil.rmtree(path)
        pruned.append(path.name)
    return pruned


def _verify_destination(
    target: str,
    destination: Path,
    package: Mapping[str, Any],
) -> dict[str, Any]:
    base = {
        "target": target,
        "path": str(destination),
        "source_revision": package["revision"],
        "source_digest": package["source_digest"],
    }
    destination_symlink = _procedure_path_symlink(destination, destination)
    if destination_symlink is not None:
        return {
            **base,
            "state": "conflict",
            "installed_format": "symbolic-link",
            "errors": [
                "The worker procedure path contains a symbolic link: "
                f"{destination_symlink}"
            ],
        }
    if not destination.exists():
        return {**base, "state": "missing", "errors": ["SKILL.md is not installed."]}
    try:
        text = destination.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        return {
            **base,
            "state": "conflict",
            "installed_format": "unreadable",
            "errors": [f"SKILL.md ownership could not be verified: {exc}"],
        }
    identity = _managed_identity(text)
    if identity is None:
        if PROCEDURE_MARKER in text:
            return {
                **base,
                "state": "corrupt",
                "installed_format": "versioned-package",
                "errors": ["The installed package marker is malformed."],
            }
        if LEGACY_PROCEDURE_MARKER in text:
            return {
                **base,
                "state": "stale",
                "installed_format": "legacy-single-file",
                "errors": ["The installed skill predates the versioned procedure package."],
            }
        return {
            **base,
            "state": "conflict",
            "installed_format": "foreign",
            "errors": ["SKILL.md is not owned by Project Board."],
        }

    errors: list[str] = []
    files_verified = 0
    release = identity["release"]
    release_root = destination.parent / "references" / "releases" / release
    release_symlink = _procedure_path_symlink(destination, release_root)
    if release_symlink is not None:
        return {
            **base,
            "state": "corrupt",
            "installed_format": "versioned-package",
            "installed_revision": identity["revision"],
            "installed_digest": identity["digest"],
            "release": release,
            "files_verified": 0,
            "errors": [
                "The installed package release path contains a symbolic link: "
                f"{release_symlink}"
            ],
        }
    manifest_path = release_root / INSTALLED_MANIFEST
    manifest: dict[str, Any] = {}
    if manifest_path.is_symlink():
        errors.append("The installed package manifest is a symbolic link.")
    else:
        try:
            loaded = json.loads(manifest_path.read_text(encoding="utf-8"))
            if isinstance(loaded, Mapping):
                manifest = dict(loaded)
            else:
                errors.append("The installed package manifest is not an object.")
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            errors.append(f"The installed package manifest is unreadable: {exc}")

    if manifest:
        expected_manifest_fields = {
            "schema",
            "package_id",
            "source_schema",
            "source_revision",
            "source_digest",
            "source_entrypoint",
            "source_entrypoint_snapshot",
            "source_references",
            "source_files",
            "release",
            "entrypoint",
            "entrypoint_source_sha256",
            "entrypoint_installed_sha256",
        }
        if set(manifest) != expected_manifest_fields:
            errors.append(
                "The installed package manifest fields do not match its schema."
            )
        expected_fields = {
            "schema": INSTALLED_SCHEMA,
            "package_id": PROCEDURE_ID,
            "source_schema": SOURCE_SCHEMA,
            "source_revision": identity["revision"],
            "source_digest": identity["digest"],
            "release": release,
            "entrypoint": "SKILL.md",
        }
        for field, expected in expected_fields.items():
            if str(manifest.get(field) or "") != expected:
                errors.append(f"Manifest {field} does not match the installed entrypoint.")
        root_matches_manifest = _sha256(text) == str(
            manifest.get("entrypoint_installed_sha256") or ""
        )
        if not root_matches_manifest:
            errors.append("The installed SKILL.md digest does not match its manifest.")
        source_entrypoint = str(manifest.get("source_entrypoint") or "")
        source_entrypoint_snapshot = str(
            manifest.get("source_entrypoint_snapshot") or ""
        )
        source_references = manifest.get("source_references")
        source_files = manifest.get("source_files")
        if source_entrypoint != "SKILL.md":
            errors.append("The installed source entrypoint path is invalid.")
        if not isinstance(source_references, list) or not isinstance(source_files, Mapping):
            errors.append("The installed package source-file manifest is missing.")
        else:
            digest_input = {
                "schema": SOURCE_SCHEMA,
                "package_id": PROCEDURE_ID,
                "revision": identity["revision"],
                "entrypoint": source_entrypoint,
                "references": source_references,
                "files": dict(source_files),
            }
            calculated_digest = _sha256(
                json.dumps(
                    digest_input,
                    ensure_ascii=True,
                    sort_keys=True,
                    separators=(",", ":"),
                )
            )
            if calculated_digest != identity["digest"]:
                errors.append(
                    "The installed package manifest does not reproduce its package digest."
                )
            if str(source_files.get(source_entrypoint) or "") != str(
                manifest.get("entrypoint_source_sha256") or ""
            ):
                errors.append("The source entrypoint digest does not match its file manifest.")

            source_text = ""
            source_snapshot_ok = False
            if source_entrypoint_snapshot not in (
                INSTALLED_SOURCE_ENTRYPOINT,
                *LEGACY_SOURCE_ENTRYPOINTS,
            ):
                errors.append("The installed source entrypoint snapshot path is invalid.")
            else:
                snapshot_path = release_root / source_entrypoint_snapshot
                snapshot_symlink = _first_symlink_component(
                    release_root, snapshot_path
                )
                if snapshot_symlink is not None:
                    errors.append(
                        "The installed source entrypoint snapshot path contains a "
                        f"symbolic link: {snapshot_symlink}"
                    )
                else:
                    try:
                        source_text = snapshot_path.read_text(encoding="utf-8")
                    except (OSError, UnicodeError) as exc:
                        errors.append(
                            "The installed source entrypoint snapshot is unreadable: "
                            f"{exc}"
                        )
                    else:
                        source_snapshot_ok = _sha256(source_text) == str(
                            source_files.get(source_entrypoint) or ""
                        )
                        if not source_snapshot_ok:
                            errors.append(
                                "The installed source entrypoint snapshot digest does "
                                "not match."
                            )

            clean_references: list[tuple[str, Path]] = []
            for relative in source_references:
                if not isinstance(relative, str):
                    errors.append(f"Installed reference path is invalid: {relative}")
                    continue
                try:
                    clean = _relative_file(relative, field="installed reference")
                    installed_relative = Path(clean).relative_to("references")
                except (DomainError, ValueError):
                    errors.append(f"Installed reference path is invalid: {relative}")
                    continue
                if clean != relative:
                    errors.append(f"Installed reference path is not canonical: {relative}")
                    continue
                clean_references.append((clean, installed_relative))
                path = release_root / installed_relative
                reference_symlink = _first_symlink_component(release_root, path)
                if reference_symlink is not None:
                    errors.append(
                        "Installed reference path contains a symbolic link: "
                        f"{relative}: {reference_symlink}"
                    )
                    continue
                try:
                    actual = _sha256(path.read_bytes())
                except OSError as exc:
                    errors.append(f"Installed reference is unreadable: {relative}: {exc}")
                    continue
                if actual != str(source_files.get(relative) or ""):
                    errors.append(f"Installed reference digest does not match: {relative}")
                else:
                    files_verified += 1

            clean_reference_names = [clean for clean, _ in clean_references]
            if len(clean_reference_names) != len(set(clean_reference_names)):
                errors.append("The installed package declares a reference more than once.")
            expected_source_files = {source_entrypoint, *clean_reference_names}
            if set(source_files) != expected_source_files:
                errors.append(
                    "The installed source-file digests do not match the declared files."
                )

            expected_release_files = {
                INSTALLED_MANIFEST,
                source_entrypoint_snapshot,
                *(path.as_posix() for _, path in clean_references),
            }
            release_paths = (
                list(release_root.rglob("*")) if release_root.is_dir() else []
            )
            actual_release_files = {
                path.relative_to(release_root).as_posix()
                for path in release_paths
                if path.is_file() or path.is_symlink()
            }
            if actual_release_files != expected_release_files:
                errors.append(
                    "The installed release files do not match its package manifest."
                )
            if any(path.is_symlink() for path in release_paths):
                errors.append("The installed release contains a symbolic link.")

            root_reproducible = False
            if (
                source_snapshot_ok
                and source_entrypoint == "SKILL.md"
                and len(clean_references) == len(source_references)
            ):
                contents = {source_entrypoint: source_text}
                # A module of a split reference is linked from its index, so the
                # reproduction reads the installed references as well (W563).
                for name, path in clean_references:
                    try:
                        contents[name] = (release_root / path).read_text(encoding="utf-8")
                    except (OSError, UnicodeError):
                        contents[name] = ""
                installed_package = {
                    "contents": contents,
                    "entrypoint": source_entrypoint,
                    "references": clean_reference_names,
                    "revision": identity["revision"],
                    "source_digest": identity["digest"],
                }
                try:
                    expected_entrypoint = _render_entrypoint(
                        installed_package, release
                    )
                except DomainError as exc:
                    errors.append(
                        "The installed SKILL.md cannot be reproduced from its source "
                        f"snapshot: {exc}"
                    )
                else:
                    root_reproducible = expected_entrypoint == text
                    if not root_reproducible:
                        errors.append(
                            "The installed SKILL.md is not the deterministic rendering "
                            "of its source snapshot."
                        )
            if root_matches_manifest and root_reproducible:
                files_verified += 1

    installed_digest = identity["digest"]
    state = (
        "corrupt"
        if errors
        else "current"
        if installed_digest == package["source_digest"]
        else "stale"
    )
    return {
        **base,
        "state": state,
        "installed_format": "versioned-package",
        "installed_revision": identity["revision"],
        "installed_digest": installed_digest,
        "release": release,
        "release_path": str(release_root),
        "files_verified": files_verified,
        "errors": errors,
        **_changed_since_previous(release_root),
    }


def _changed_since_previous(release_root: Path) -> dict[str, Any]:
    """Which package files differ from the generation this one replaced (W563).

    A session that loaded the replaced revision rereads only these files in
    full; one that loaded an older revision, or none, loads the package. The
    replaced generation is the one install keeps beside the current one (see
    `_prune_releases`): the newest other generation. With none, nothing is
    named and `changed_since_revision` is empty.
    """

    def files_of(root: Path) -> tuple[str, dict[str, str]]:
        try:
            manifest = json.loads((root / INSTALLED_MANIFEST).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return "", {}
        files = manifest.get("source_files") if isinstance(manifest, Mapping) else None
        if not isinstance(files, Mapping):
            return "", {}
        return str(manifest.get("source_revision") or ""), {str(k): str(v) for k, v in files.items()}

    releases = release_root.parent
    try:
        others = sorted(
            (path for path in releases.iterdir()
             if path.is_dir() and not path.is_symlink() and path.name != release_root.name
             and not path.name.startswith(".")),
            key=lambda path: path.stat().st_mtime,
        )
    except OSError:
        others = []
    if not others:
        return {"changed_since_revision": "", "changed_files": []}
    previous_revision, previous = files_of(others[-1])
    _current_revision, current = files_of(release_root)
    if not previous or not current:
        return {"changed_since_revision": "", "changed_files": []}
    changed = sorted(name for name in {*previous, *current} if previous.get(name) != current.get(name))
    return {"changed_since_revision": previous_revision, "changed_files": changed}


def codex_config_root(
    home: str | Path | None = None, codex_home: str | Path | None = None,
    *, environ: Mapping[str, str] | None = None,
) -> Path:
    """The selected account home, then this Codex session's home, then the default home."""

    if codex_home:
        selected = Path(codex_home).expanduser()
        if not selected.is_absolute():
            raise DomainError(
                "work_agent_procedure_path_invalid",
                "The Codex home must be an absolute path.",
                details={"codex_home": str(codex_home)},
            )
        return Path(os.path.abspath(selected))
    env = os.environ if environ is None else environ
    started = str(env.get("CODEX_HOME") or "").strip()
    if home is None and started and Path(started).expanduser().is_absolute():
        return Path(os.path.abspath(Path(started).expanduser()))
    return _home_path(home) / ".codex"


def claude_config_root(
    home: str | Path | None = None,
    claude_config_dir: str | Path | None = None,
    *,
    environ: Mapping[str, str] | None = None,
) -> Path:
    """The Claude configuration directory an install or check is for (W763).

    An explicit directory first; else the session's own `CLAUDE_CONFIG_DIR`
    when no other home was named; else `<home>/.claude`.
    """

    if claude_config_dir:
        selected = Path(claude_config_dir).expanduser()
        if not selected.is_absolute():
            raise DomainError(
                "work_agent_procedure_path_invalid",
                "The Claude configuration directory must be an absolute path.",
                details={"claude_config_dir": str(claude_config_dir)},
            )
        return Path(os.path.abspath(selected))
    env = os.environ if environ is None else environ
    started = str(env.get("CLAUDE_CONFIG_DIR") or "").strip()
    if home is None and started and Path(started).expanduser().is_absolute():
        return Path(os.path.abspath(Path(started).expanduser()))
    return _home_path(home) / ".claude"


def claude_config_roots(
    home: str | Path | None = None,
    claude_config_dir: str | Path | Sequence[str | Path] | None = None,
    *,
    environ: Mapping[str, str] | None = None,
) -> list[Path]:
    """The Claude configuration directories an install or check covers (W969, W975).

    The named directories alone (``--claude-config-dir``, repeatable).
    Otherwise ``<home>/.claude`` and the session's own ``CLAUDE_CONFIG_DIR``, so
    an install run from an account-profile session never leaves ``~/.claude``
    on an older revision. No other folder is covered unless named: neither the
    account registry nor a worker binding on this host says that this project
    may write a profile (W975: a profile Project Board must never touch is
    bound to another project's worker on dev-main). Each appears once, in that
    order.
    """

    named = [claude_config_dir] if isinstance(claude_config_dir, (str, Path)) else list(claude_config_dir or ())
    if named:
        roots = [claude_config_root(home, folder, environ=environ) for folder in named if str(folder).strip()]
    else:
        roots = [_home_path(home) / ".claude", claude_config_root(home, None, environ=environ)]
    unique: list[Path] = []
    for root in roots:
        if root not in unique:
            unique.append(root)
    return unique


def verify_agent_procedure(
    targets: Sequence[str], *, home: str | Path | None = None,
    claude_config_dir: str | Path | Sequence[str | Path] | None = None,
    codex_home: str | Path | None = None,
) -> list[dict[str, Any]]:
    root = _home_path(home)
    package = _read_source_package()
    return [
        _verify_destination(target, destination, package)
        for target, destination in _target_destinations(
            targets, root, claude_config_roots(home, claude_config_dir), codex_config_root(home, codex_home)
        )
    ]


def _revision_key(revision: str) -> tuple[int, ...] | None:
    """Order two package revisions when both are dotted integers, else None."""
    parts = str(revision or "").strip().split(".")
    if not parts or not all(part.isdigit() for part in parts):
        return None
    return tuple(int(part) for part in parts)


def _reject_downgrade(
    requested: Sequence[tuple[str, Path, Mapping[str, Any]]],
    package: Mapping[str, Any],
) -> None:
    """A package older than the installed revision is a named refusal.

    Why: a host cutover installs from whatever the package carries. If the
    package lags the installed revision, every session on the host loses the
    rules it already runs under, and the install reports success. The
    operator's cutover on 2026-09-23 would have put 2026.09.22.13 over
    2026.09.23.1 on both runtimes this way.
    """
    package_key = _revision_key(str(package.get("revision") or ""))
    if package_key is None:
        return
    for _, destination, before in requested:
        installed_revision = str(before.get("installed_revision") or "").strip()
        installed_key = _revision_key(installed_revision)
        if installed_key is None or installed_key <= package_key:
            continue
        raise DomainError(
            "work_agent_procedure_downgrade",
            "The installed worker procedure is newer than the package: "
            f"installed {installed_revision}, package {package['revision']}. "
            "Install the newer package, or pass --allow-downgrade on purpose.",
            status=409,
            details={
                "path": str(destination),
                "installed_revision": installed_revision,
                "package_revision": str(package["revision"]),
            },
        )


def install_agent_procedure(
    targets: Sequence[str],
    *,
    home: str | Path | None = None,
    force: bool = False,
    allow_downgrade: bool = False,
    installed_by: Mapping[str, Any] | None = None,
    claude_config_dir: str | Path | None = None,
    codex_home: str | Path | None = None,
) -> list[dict[str, Any]]:
    root = _home_path(home)
    package = _read_source_package()
    destinations = _target_destinations(
        targets, root, claude_config_roots(home, claude_config_dir), codex_config_root(home, codex_home)
    )

    def reject_unsafe_paths() -> None:
        for _, destination in destinations:
            _require_safe_install_paths(destination)

    def inspect_all() -> list[tuple[str, Path, dict[str, Any]]]:
        return [
            (
                target,
                destination,
                _verify_destination(target, destination, package),
            )
            for target, destination in destinations
        ]

    def reject_conflict(
        requested: Sequence[tuple[str, Path, Mapping[str, Any]]],
    ) -> None:
        if force:
            return
        conflict = next(
            (item for item in requested if item[2]["state"] == "conflict"),
            None,
        )
        if conflict is not None:
            raise DomainError(
                "work_agent_procedure_conflict",
                "The destination already contains a procedure not owned by Project Board.",
                status=409,
                details={"path": str(conflict[1])},
            )

    reject_unsafe_paths()
    first = inspect_all()
    reject_conflict(first)
    if not allow_downgrade:
        _reject_downgrade(first, package)
    installed: list[dict[str, Any]] = []
    with ExitStack() as locks:
        for _, destination in sorted(destinations, key=lambda item: str(item[1])):
            locks.enter_context(
                exclusive_lock(destination.parent / ".procedure-install.lock")
            )
        reject_unsafe_paths()
        requested = inspect_all()
        reject_conflict(requested)
        if not allow_downgrade:
            _reject_downgrade(requested, package)
        for target, destination, before in requested:
            if before["state"] == "current":
                # Already current: nothing to write, and the generations an
                # earlier installer left behind still go.
                pruned = _prune_releases(destination, before["release"])
                installed.append({**before, "pruned_releases": pruned})
                continue
            release, _ = _install_release(destination, package)
            after = _verify_destination(target, destination, package)
            if after["state"] != "current" or after["release"] != release:
                raise DomainError(
                    "work_agent_procedure_install_invalid",
                    "The installed worker procedure package did not pass verification.",
                    details={"path": str(destination), "verification": after},
                )
            pruned = _prune_releases(
                destination, release, str(before.get("release") or "")
            )
            installed.append(
                {
                    **after,
                    "state": "installed",
                    "previous_state": before["state"],
                    "previous_digest": before.get("installed_digest", ""),
                    "previous_release": str(before.get("release") or ""),
                    "pruned_releases": pruned,
                }
            )
        if installed_by:
            record = {"schema": INSTALLED_BY_SCHEMA, **dict(installed_by)}
            for _, destination in destinations:
                atomic_write_json(destination.parent / INSTALLED_BY, record)
            for item in installed:
                item["installed_by"] = str(Path(item["path"]).parent / INSTALLED_BY)
    return installed


__all__ = [
    "INSTALLED_BY",
    "LEGACY_PROCEDURE_MARKER",
    "PROCEDURE_ID",
    "PROCEDURE_MARKER",
    "claude_config_roots",
    "install_agent_procedure",
    "source_package",
    "source_package_path",
    "source_path",
    "verify_agent_procedure",
]
