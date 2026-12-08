"""W1239: the read-only copy of a project's knowledge that each machine keeps, the serving machine's side (slice a).

The operator, 8 Dec 2026 (on W1239): agents search the project's knowledge like code, with their own Grep, Glob and
Read, in one read-only copy per project on each machine; the serving machine stays the authority and takes every write.
The coordinator's answers: test definitions and scenario text go in, fixtures stay out; the project's journal home goes
in as journals/.

This module builds the copy from the serving machine's synced knowledge at its pinned commit: a deterministic zip
(sorted entries, fixed times and modes, so the same tree always gives the same bytes; zip because the board's attachment
checks admit it, as they do a mail attachment) and its manifest (each file's
path, size and sha256). The manifest's digest is the copy's version, which every machine reports and the board compares.
Nothing here uploads, publishes or writes outside the archive it returns.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

# The derived index is left out: agents grep the sources, and it is most of the bytes (10.5 of 21.8 MB on Quickstart).
LEFT_OUT_FOLDERS = frozenset({"index", ".git"})
# A file larger than this is a fixture or a dump, not text an agent searches; it is named in the manifest as omitted.
MAX_FILE_BYTES = 1024 * 1024
MANIFEST_NAME = ".pm-center-copy.json"
SCHEMA = "pm-center.knowledge-copy.v1"


@dataclass(frozen=True)
class KnowledgeCopy:
    archive: bytes          # a .zip of the copy, with the manifest as its first entry
    manifest: dict
    digest: str             # sha256 of the manifest's file list: the copy's version


def _text(path: Path) -> bool:
    try:
        with path.open("rb") as handle:
            return b"\0" not in handle.read(8192)
    except OSError:
        return False


def _files(root: Path, prefix: str) -> tuple[list[tuple[str, Path]], list[str]]:
    kept: list[tuple[str, Path]] = []
    omitted: list[str] = []
    for current, folders, names in os.walk(root, followlinks=False):
        folders[:] = sorted(f for f in folders if f not in LEFT_OUT_FOLDERS and not f.startswith("."))
        for name in sorted(names):
            path = Path(current) / name
            relative = path.relative_to(root).as_posix()
            if name.startswith(".") or path.is_symlink() or not path.is_file():
                continue
            if "fixtures" in Path(relative).parts:
                omitted.append(f"{prefix}{relative}")
                continue
            if path.stat().st_size > MAX_FILE_BYTES or not _text(path):
                omitted.append(f"{prefix}{relative}")
                continue
            kept.append((f"{prefix}{relative}", path))
    return kept, omitted


def build(sources: Mapping[str, Path], *, commit: str = "") -> KnowledgeCopy:
    """The copy of ``sources`` ({archive prefix: folder}; "" is the knowledge root, "journals/" the journal home)."""

    entries: list[tuple[str, Path]] = []
    omitted: list[str] = []
    for prefix, root in sorted(sources.items()):
        if root is None or not Path(root).is_dir():
            continue
        kept, left = _files(Path(root), prefix)
        entries += kept
        omitted += left
    seen: set[str] = set()
    files = []
    for name, path in sorted(entries):
        if name in seen:
            continue   # the knowledge root wins over a mapped folder of the same name
        seen.add(name)
        data = path.read_bytes()
        files.append({"path": name, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()})
    digest = hashlib.sha256(json.dumps(files, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    manifest = {"schema": SCHEMA, "commit": commit, "digest": digest, "files": files, "omitted": sorted(omitted)}
    raw = io.BytesIO()
    with zipfile.ZipFile(raw, "w", compression=zipfile.ZIP_DEFLATED) as archive_file:
        def add(name: str, data: bytes) -> None:
            info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o100444 << 16   # a regular file, read-only
            archive_file.writestr(info, data)
        add(MANIFEST_NAME, json.dumps(manifest, sort_keys=True, indent=1).encode())
        by_name = dict(entries)
        for row in files:
            add(row["path"], by_name[row["path"]].read_bytes())
    archive = raw.getvalue()
    return KnowledgeCopy(archive=archive, manifest=manifest, digest=digest)


__all__ = ["KnowledgeCopy", "LEFT_OUT_FOLDERS", "MANIFEST_NAME", "MAX_FILE_BYTES", "SCHEMA", "build"]
