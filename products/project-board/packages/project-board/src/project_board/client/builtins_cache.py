"""W1219: this machine's copy of PM Center's built-in content, as the board hands it out.

The board pushes the built-ins (a tar.gz of the PM Center package's built-in subtree, deployed with the board) to a
machine's Card as ``project.builtins.v1`` whenever the digest the machine reports differs from the board's. This
module holds the machine's copy:

- **Report.** :func:`held_digest` is what the relay reports on its ``machine.attachments.list`` read, as
  ``builtins_digest``. It is "" while the machine holds none.
- **Accept.** The board sends the archive in numbered parts, each under 192 KiB of base64, so every push fits the
  Data Bus's smallest package. :func:`accept` keeps each part under ``<root>/.parts/<digest>/``. Once all of them are
  there, it joins and decodes them, and takes the copy only when the archive's sha256 is the digest the parts name.
  It writes the archive and an extracted copy under ``<root>/<digest>/`` (regular files only, nothing outside it),
  then makes it current. A bad copy is refused by code, and the last good copy stays. Parts of a copy that never
  completes are removed after :data:`PARTS_KEEP_SECONDS`.
- **Keep.** The current copy, plus one before it, so a reader of the old one is not cut off. Older ones are removed.
- **Logs** carry codes, the digest and sizes, never content.
"""

from __future__ import annotations

import base64
import binascii
import contextlib
import hashlib
import io
import logging
import os
import re
import shutil
import tarfile
import tempfile
import threading
from pathlib import Path, PurePosixPath
from typing import Any, Mapping

LOGGER = logging.getLogger("project_board.relay.builtins")

BUILTINS_KIND = "project.builtins.v1"
MAX_ARCHIVE_BYTES = 2 * 1024 * 1024
MAX_EXTRACTED_BYTES = 32 * 1024 * 1024
KEEP = 2
CURRENT = "current"
MAX_PARTS = 64
PARTS_KEEP_SECONDS = 1800.0
_DIGEST = re.compile(r"^[0-9a-f]{64}$")


def _log(outcome: str, code: str, **fields: Any) -> None:
    extra = "".join(f" {key}={value}" for key, value in fields.items() if value not in (None, ""))
    (LOGGER.warning if code else LOGGER.info)("Problem Board builtins outcome=%s code=%s%s", outcome, code or "-", extra)


def held_digest(root: str | Path) -> str:
    """The digest of the copy this machine holds and can read, else ""."""

    root = Path(root)
    try:
        digest = (root / CURRENT).read_text(encoding="utf-8").strip()
    except OSError:
        return ""
    return digest if _DIGEST.fullmatch(digest) and (root / digest / ".complete").is_file() else ""


def current_folder(root: str | Path) -> Path | None:
    """The extracted current copy (the folder holding project.yaml, wiki, ontology, skills, builtins-index), else None."""

    digest = held_digest(root)
    return Path(root) / digest / "data" if digest else None


def context_fields(root: str | Path | None) -> dict[str, str]:
    """The ``builtins_*`` fields of ``pb worker context``: the folder of the built-ins copy this machine holds (the data
    folder with project.yaml, wiki, skills and builtins-index), to search beside the project's own knowledge and to
    give PM Center's program as PM_CENTER_BUILTINS when it asks. ``builtins_state`` is ``current`` with a copy,
    ``missing`` while the board has sent none here, ``unknown`` when this relay keeps no copy folder."""

    if root is None:
        return {"builtins_state": "unknown", "builtins_folder": "", "builtins_digest": ""}
    digest = held_digest(root)
    if not digest:
        return {"builtins_state": "missing", "builtins_folder": "", "builtins_digest": ""}
    return {"builtins_state": "current", "builtins_folder": str(Path(root) / digest / "data"), "builtins_digest": digest}


def is_builtins_event(event: Any) -> bool:
    try:
        data = event.get("data") if isinstance(event.get("data"), Mapping) else event
        return str(data.get("kind") or "") == BUILTINS_KIND
    except Exception:  # noqa: BLE001 - not a mapping: not ours
        return False


def _extract(archive: bytes, target: Path) -> int:
    """Regular files and folders of a tar.gz into ``target``, nothing outside it; returns the bytes written."""

    written = 0
    # Streamed, so the per-member cap bounds memory too (claude-test's review: a whole decompress first could
    # expand a small archive of zeros far beyond the cap).
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as tar:
        for member in tar.getmembers():
            name = PurePosixPath(member.name)
            if name.is_absolute() or ".." in name.parts or not name.parts:
                raise ValueError("unsafe path")
            if member.isdir():
                (target / Path(*name.parts)).mkdir(parents=True, exist_ok=True)
                continue
            if not member.isfile():
                raise ValueError("not a regular file")
            written += int(member.size)
            if written > MAX_EXTRACTED_BYTES:
                raise ValueError("too large")
            source = tar.extractfile(member)
            if source is None:
                raise ValueError("unreadable member")
            path = target / Path(*name.parts)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(source.read())
    return written


def _gather(root: Path, digest: str, payload: Mapping[str, Any]) -> str | None:
    """Keep one part; the whole base64 text once every part of ``digest`` is here, else None. Raises ValueError for a
    part that doesn't fit its copy."""

    try:
        index, count = int(payload.get("index")), int(payload.get("count"))
    except (TypeError, ValueError):
        raise ValueError("part numbers") from None
    chunk = payload.get("chunk")
    if not isinstance(chunk, str) or not 1 <= count <= MAX_PARTS or not 0 <= index < count:
        raise ValueError("part numbers")
    if count == 1:
        return chunk
    folder = root / ".parts" / digest
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    part = folder / f"{index:03d}-of-{count:03d}"
    partial = part.with_name(f".{part.name}.{os.getpid()}")
    partial.write_text(chunk, encoding="ascii")
    os.replace(partial, part)
    names = sorted(p.name for p in folder.iterdir() if p.name.endswith(f"-of-{count:03d}") and not p.name.startswith("."))
    if len(names) < count:
        return None
    whole = "".join((folder / f"{i:03d}-of-{count:03d}").read_text(encoding="ascii") for i in range(count))
    shutil.rmtree(folder, ignore_errors=True)
    return whole


def _sweep_parts(root: Path) -> None:
    import time

    parts = root / ".parts"
    if not parts.is_dir():
        return
    cutoff = time.time() - PARTS_KEEP_SECONDS
    for folder in parts.iterdir():
        with contextlib.suppress(OSError):
            if folder.stat().st_mtime < cutoff:
                shutil.rmtree(folder, ignore_errors=True)


_LOCK = threading.Lock()   # parts arrive on the relay's executor threads: one is taken at a time


def accept(root: str | Path, event: Mapping[str, Any]) -> str:
    """Take one pushed part; returns "accepted" (a complete copy kept), "partial" (more parts to come), "current"
    (already held) or the refusal's code."""

    with _LOCK:
        try:
            return _accept(Path(root), event)
        except Exception as exc:  # noqa: BLE001 - run on an executor: every outcome is coded and logged, never lost
            _log("failed", "builtins_accept_failed", error=type(exc).__name__)
            return "builtins_accept_failed"


def _accept(root: Path, event: Mapping[str, Any]) -> str:
    data = event.get("data") if isinstance(event.get("data"), Mapping) else event
    payload = data.get("payload") if isinstance(data.get("payload"), Mapping) else {}
    digest = str(payload.get("digest") or "")
    if not _DIGEST.fullmatch(digest):
        _log("refused", "builtins_push_invalid")
        return "builtins_push_invalid"
    if held_digest(root) == digest:
        return "current"
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    _sweep_parts(root)
    try:
        whole = _gather(root, digest, payload)
    except (OSError, ValueError):
        _log("refused", "builtins_push_invalid", digest=digest[:12])
        return "builtins_push_invalid"
    if whole is None:
        return "partial"
    try:
        archive = base64.b64decode(whole, validate=True)
    except (binascii.Error, ValueError):
        _log("refused", "builtins_push_invalid", digest=digest[:12])
        return "builtins_push_invalid"
    if len(archive) > MAX_ARCHIVE_BYTES:
        _log("refused", "builtins_too_large", digest=digest[:12], bytes=len(archive))
        return "builtins_too_large"
    if hashlib.sha256(archive).hexdigest() != digest:
        _log("refused", "builtins_digest_mismatch", digest=digest[:12])
        return "builtins_digest_mismatch"
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    building = Path(tempfile.mkdtemp(prefix=f".{digest[:12]}.", dir=root))
    try:
        size = _extract(archive, building / "data")
        (building / "builtins.tar.gz").write_bytes(archive)
        (building / ".complete").write_text(digest + "\n", encoding="utf-8")
        target = root / digest
        if target.exists():
            shutil.rmtree(target, ignore_errors=True)
        os.rename(building, target)
    except (OSError, ValueError, tarfile.TarError, EOFError) as exc:
        shutil.rmtree(building, ignore_errors=True)
        _log("refused", "builtins_unpack_failed", digest=digest[:12], error=type(exc).__name__)
        return "builtins_unpack_failed"
    marker = root / f".{CURRENT}.{os.getpid()}"
    marker.write_text(digest + "\n", encoding="utf-8")
    os.replace(marker, root / CURRENT)
    _prune(root, digest)
    _log("accepted", "", digest=digest[:12], release=str(payload.get("release") or "")[:32], bytes=size)
    return "accepted"


def _prune(root: Path, keep: str) -> None:
    copies = sorted((p for p in root.iterdir() if p.is_dir() and _DIGEST.fullmatch(p.name)),
                    key=lambda p: p.stat().st_mtime, reverse=True)
    kept = [keep] + [p.name for p in copies if p.name != keep][: KEEP - 1]
    for path in copies:
        if path.name not in kept:
            shutil.rmtree(path, ignore_errors=True)


__all__ = ["BUILTINS_KIND", "accept", "current_folder", "held_digest", "is_builtins_event"]
