"""Preview exact stale Docker test fixture volumes on the local host."""

from __future__ import annotations

import json
import os
import re
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from ..contract.errors import DomainError
from .io import content_hash


FIXTURE_LABEL = "kdcube.test-fixture"
FIXTURE_VALUE = "problem-board-suite"
ANONYMOUS_LABEL = "com.docker.volume.anonymous"
INVENTORY_HEADER = "created\tname\tsize\tlabel_group"
VOLUME_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]+")
MINIMUM_AGE = timedelta(hours=24)
SCHEMA = "problem-board.fixture-volume-cleanup.v1"


class LocalDockerVolumes:
    """Use the host's local Unix socket, independently of Docker context settings."""

    def run(self, *args: str) -> subprocess.CompletedProcess[str]:
        env = {
            key: value for key, value in os.environ.items()
            if key not in {"DOCKER_CONTEXT", "DOCKER_HOST", "DOCKER_TLS", "DOCKER_TLS_VERIFY", "DOCKER_CERT_PATH"}
        }
        try:
            result = subprocess.run(
                ["docker", "--host", "unix:///var/run/docker.sock", *args],
                capture_output=True,
                text=True,
                timeout=60,
                env=env,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise DomainError(
                "fixture_volume_docker_unavailable", "The local Docker daemon is unavailable."
            ) from exc
        if result.returncode:
            raise DomainError(
                "fixture_volume_docker_failed", f"Local Docker {' '.join(args[:2])} failed."
            )
        return result

    def daemon_id(self) -> str:
        identity = self.run("info", "--format", "{{.ID}}").stdout.strip()
        if not identity or identity == "<no value>":
            raise DomainError("fixture_volume_daemon_unknown", "Docker returned no daemon identity.")
        return identity

    def dangling(self, *, labeled: bool = False) -> set[str]:
        filters = ["--filter", "dangling=true"]
        if labeled:
            filters.extend(("--filter", f"label={FIXTURE_LABEL}={FIXTURE_VALUE}"))
        names = self.run("volume", "ls", "--quiet", *filters).stdout.splitlines()
        if any(VOLUME_NAME.fullmatch(name) is None for name in names):
            raise DomainError("fixture_volume_name_invalid", "Docker returned an invalid volume name.")
        return set(names)

    def inspect(self, name: str) -> dict[str, Any]:
        try:
            rows = json.loads(self.run("volume", "inspect", "--", name).stdout)
            row, = rows
            if not isinstance(row, dict) or row.get("Name") != name:
                raise ValueError
            return row
        except (ValueError, TypeError) as exc:
            raise DomainError(
                "fixture_volume_inspection_invalid", "Docker returned an invalid volume inspection."
            ) from exc


def read_inventory(path: Path) -> dict[str, str]:
    """Read the reviewed anonymous-volume TSV, retaining the observed creation time."""
    header, *lines = path.read_text(encoding="utf-8").splitlines() or [""]
    names: dict[str, str] = {}
    if header != INVENTORY_HEADER:
        raise DomainError("fixture_volume_inventory_invalid", "The inventory header is invalid.")
    for line in lines:
        fields = line.split("\t")
        if len(fields) != 4:
            raise DomainError("fixture_volume_inventory_invalid", "An inventory row has invalid columns.")
        created, name, _, group = fields
        if (
            re.fullmatch(r"[a-f0-9]{64}", name) is None
            or re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d", created) is None
            or group != "anonymous"
            or name in names
        ):
            raise DomainError(
                "fixture_volume_inventory_invalid", "An inventory row is invalid or repeated."
            )
        names[name] = created
    if not names:
        raise DomainError("fixture_volume_inventory_empty", "The reviewed inventory is empty.")
    return names


def _candidate(
    row: dict[str, Any], *, cutoff: datetime, require_label: bool
) -> dict[str, str] | None:
    labels = row.get("Labels") or {}
    created = row.get("CreatedAt")
    if row.get("Driver") != "local" or row.get("Scope") != "local" or not isinstance(created, str):
        return None
    if not isinstance(labels, dict):
        return None
    if require_label and labels.get(FIXTURE_LABEL) != FIXTURE_VALUE:
        return None
    if not require_label and (ANONYMOUS_LABEL not in labels or "com.docker.compose.project" in labels):
        return None
    # A configured local-driver mount can still back external or live data.
    if row.get("Options"):
        return None
    try:
        microsecond_precision = re.sub(
            r"(T\d\d:\d\d:\d\d\.)(\d+)",
            lambda match: match[1] + match[2][:6].ljust(6, "0"),
            created,
        )
        created_at = datetime.fromisoformat(microsecond_precision.replace("Z", "+00:00"))
    except ValueError:
        return None
    if created_at.tzinfo is None or created_at >= cutoff:
        return None
    return {"name": row["Name"], "created_at": created, "metadata_sha256": content_hash(row)}


def plan(
    docker: LocalDockerVolumes, *, host: str, inventory: dict[str, str] | None, now: datetime, scope: str,
) -> dict[str, Any]:
    daemon = docker.daemon_id()
    dangling = docker.dangling(labeled=inventory is None)
    selected = dangling if inventory is None else dangling.intersection(inventory)
    candidates = []
    for name in sorted(selected):
        candidate = _candidate(docker.inspect(name), cutoff=now - MINIMUM_AGE, require_label=inventory is None)
        if candidate is not None and inventory is not None and candidate["created_at"][:19] != inventory[name]:
            raise DomainError(
                "fixture_volume_inventory_changed", "A dangling inventory volume changed since the review."
            )
        if candidate is not None:
            candidates.append(candidate)
    if docker.daemon_id() != daemon:
        raise DomainError("fixture_volume_daemon_changed", "The Docker daemon changed during the preview.")
    selection = {
        "schema": SCHEMA,
        "host": host,
        "scope": scope,
        "daemon_id": daemon,
        "mode": "fixture_label" if inventory is None else "reviewed_inventory",
        "inventory_sha256": content_hash(inventory) if inventory is not None else "",
        "candidates": candidates,
    }
    return {**selection, "digest": content_hash(selection)}
