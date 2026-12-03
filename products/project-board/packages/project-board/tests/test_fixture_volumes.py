from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from project_board.client import cli, fixture_volumes
from project_board.contract.errors import DomainError


OLD = "2020-01-03T02:03:04+00:00"
NOW = datetime(2020, 1, 5, tzinfo=timezone.utc)
ANONYMOUS = "a" * 64
PROJECT = "work:project:fixture-project"
ITEM = "work:plan:node:20200103T000000Z:w12:fixture-cleanup"


def volume(name, *, created=OLD, labels=None, **extra):
    return {
        "Name": name,
        "CreatedAt": created,
        "Driver": "local",
        "Scope": "local",
        "Labels": {fixture_volumes.FIXTURE_LABEL: fixture_volumes.FIXTURE_VALUE} if labels is None else labels,
        **extra,
    }


class Docker:
    def __init__(self, rows):
        self.rows = {row["Name"]: row for row in rows}
        self.available = set(self.rows)
        self.identity = "daemon-test"

    def daemon_id(self):
        return self.identity

    def dangling(self, *, labeled=False):
        return self.available

    def inspect(self, name):
        return self.rows[name]


def test_plan_only_selects_stale_local_fixtures():
    docker = Docker([
        volume("stale"),
        volume("recent", created="2020-01-04T06:00:00+00:00"),
        volume("boundary", created="2020-01-04T00:00:00+00:00"),
        volume("unknown-time", created="unknown"),
        volume("unlabeled", labels={}),
        volume("other-label", labels={fixture_volumes.FIXTURE_LABEL: "other"}),
        volume("mounted", Options={"device": "/existing-mount"}),
        volume("attached"),
    ])
    docker.available.remove("attached")
    result = fixture_volumes.plan(docker, host="test", inventory=None, now=NOW, scope=ITEM)
    assert [row["name"] for row in result["candidates"]] == ["stale"]


def test_reviewed_tsv_checks_anonymous_label_and_creation_time(tmp_path):
    path = tmp_path / "fixture-volumes.tsv"
    path.write_text(f"{fixture_volumes.INVENTORY_HEADER}\n{OLD[:19]}\t{ANONYMOUS}\t0B\tanonymous\n")
    inventory = fixture_volumes.read_inventory(path)
    docker = Docker([volume(ANONYMOUS, labels={fixture_volumes.ANONYMOUS_LABEL: ""}), volume("stale")])
    result = fixture_volumes.plan(docker, host="test", inventory=inventory, now=NOW, scope=ITEM)
    assert [row["name"] for row in result["candidates"]] == [ANONYMOUS]

    docker.rows[ANONYMOUS]["CreatedAt"] = "2020-01-02T02:03:04+00:00"
    with pytest.raises(DomainError, match="changed since the review"):
        fixture_volumes.plan(docker, host="test", inventory=inventory, now=NOW, scope=ITEM)


def test_preview_rejects_a_daemon_change(monkeypatch):
    docker = Docker([volume("stale")])
    identities = iter(("before", "after"))
    monkeypatch.setattr(docker, "daemon_id", lambda: next(identities))
    with pytest.raises(DomainError, match="daemon changed"):
        fixture_volumes.plan(docker, host="test", inventory=None, now=NOW, scope=ITEM)


def test_cli_saves_only_a_preview(monkeypatch, tmp_path):
    docker = Docker([volume("ready")])
    monkeypatch.setattr(fixture_volumes, "LocalDockerVolumes", lambda: docker)
    args = SimpleNamespace(project_ref=PROJECT, work_ref=ITEM, inventory=None)
    config = SimpleNamespace(host_id="test")
    field = SimpleNamespace(control=tmp_path)
    result = cli._worker_fixture_volumes(args, config, field)
    assert result["mode"] == "dry_run"
    assert result["eligible"] == 1
    assert (tmp_path / "fixture-volumes" / f"{result['digest']}.plan.json").is_file()
