"""A multi-project agent's command takes its project from the folder it runs in (W1098).

The operator, 2 Dec 2026 22:19Z: "i just hope this will work in a sane way.. earlier that was not needed. now this
requires the agent not forget which project it meant". W1060 gives each further project ``<agent>/<project id>/``;
a command run there is for that project, one run elsewhere in the agent's folder is for its first project. An
explicit ``--project-ref`` overrides and a disagreement is refused. A single-project agent is not resolved by
folder. Every resolution and refusal is logged with its code. The GitHub key (push, gh, the git credential helper)
is asked for with the resolved project's Card.
"""

from __future__ import annotations

import logging
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from project_board.client import cli, host_config
from project_board.contract.errors import DomainError
from relay_helpers import make_host

FIRST = "work:project:alpha"
FURTHER = "work:project:beta"


class Field:
    def __init__(self, attended):
        self.attended = list(attended)

    def read_worker(self, name):
        return {"attended_project_refs": self.attended}


def _setup(tmp_path, monkeypatch, *, profiles=None, layout=""):
    _host, identity, channel = make_host(tmp_path)
    channel = replace(channel, project_profiles=dict(profiles if profiles is not None else {FURTHER: "p-beta"}),
                      **({"workspace_layout": layout} if layout else {}))
    root = tmp_path / "agents" / "ops"
    (root / "beta" / "clone").mkdir(parents=True, exist_ok=True)
    (root / "alpha" / "clone").mkdir(parents=True, exist_ok=True)
    (root / "first-clone").mkdir(parents=True, exist_ok=True)
    (tmp_path / "elsewhere").mkdir(exist_ok=True)
    monkeypatch.setattr(cli, "agent_workspace", lambda config, **_: (str(root), "recorded"))
    config = SimpleNamespace(worker=lambda ident: channel)
    return config, identity, channel, root


def _args(project_ref=""):
    return SimpleNamespace(project_ref=project_ref)


def test_the_folder_names_the_project_and_the_agents_own_folder_is_the_first(tmp_path, monkeypatch, caplog):
    config, identity, _channel, root = _setup(tmp_path, monkeypatch)
    field = Field([FIRST, FURTHER])
    with caplog.at_level(logging.INFO, logger=cli.__name__):
        assert cli._resolve_project_ref(_args(), config, field, identity, required=True,
                                        cwd=root / "beta" / "clone") == FURTHER
        assert cli._resolve_project_ref(_args(), config, field, identity, required=True,
                                        cwd=root / "first-clone") == FIRST
    assert any("source=folder project=work:project:beta" in r.getMessage() for r in caplog.records)
    assert any("source=folder project=work:project:alpha" in r.getMessage() for r in caplog.records)


def test_a_migrated_first_project_is_named_by_its_own_folder(tmp_path, monkeypatch):
    config, identity, _channel, root = _setup(tmp_path, monkeypatch, layout=host_config.WORKSPACE_LAYOUT_PER_PROJECT)
    field = Field([FIRST, FURTHER])
    assert cli._folder_project_ref(config, identity, field, root / "alpha" / "clone") == FIRST
    assert cli._folder_project_ref(config, identity, field, root / "beta") == FURTHER
    assert cli._folder_project_ref(config, identity, field, root) == "", "the common folder is no project once migrated"


def test_an_explicit_project_overrides_and_a_disagreement_is_refused(tmp_path, monkeypatch, caplog):
    config, identity, _channel, root = _setup(tmp_path, monkeypatch)
    field = Field([FIRST, FURTHER])
    assert cli._resolve_project_ref(_args(FURTHER), config, field, identity, required=True,
                                    cwd=root / "beta" / "clone") == FURTHER
    with caplog.at_level(logging.WARNING, logger=cli.__name__), pytest.raises(DomainError) as refused:
        cli._resolve_project_ref(_args(FIRST), config, field, identity, required=True, cwd=root / "beta" / "clone")
    assert refused.value.code == "field_project_ref_folder_mismatch"
    assert refused.value.details == {"project_ref": FIRST, "folder_project_ref": FURTHER}
    assert any("code=field_project_ref_folder_mismatch" in r.getMessage() for r in caplog.records)
    # Review of #1042: the agent's own folder is the first project's default, not a lock; a flag there wins.
    with caplog.at_level(logging.INFO, logger=cli.__name__):
        assert cli._resolve_project_ref(_args(FURTHER), config, field, identity, required=True,
                                        cwd=root / "first-clone") == FURTHER
        assert cli._resolve_project_ref(_args(FURTHER), config, field, identity, required=True, cwd=root) == FURTHER
    assert any("source=flag project=work:project:beta" in r.getMessage() for r in caplog.records)


def test_outside_the_agents_folder_a_multi_project_agent_must_name_one(tmp_path, monkeypatch, caplog):
    config, identity, _channel, _root = _setup(tmp_path, monkeypatch)
    field = Field([FIRST, FURTHER])
    assert cli._resolve_project_ref(_args(), config, field, identity, required=False, cwd=tmp_path / "elsewhere") == ""
    with caplog.at_level(logging.WARNING, logger=cli.__name__), pytest.raises(DomainError) as refused:
        cli._resolve_project_ref(_args(), config, field, identity, required=True, cwd=tmp_path / "elsewhere")
    assert refused.value.code == "field_project_ref_required"
    assert refused.value.details["attended_project_refs"] == [FIRST, FURTHER]
    assert any("code=field_project_ref_required step=attended" in r.getMessage() for r in caplog.records)


def test_a_single_project_agent_is_not_resolved_by_folder(tmp_path, monkeypatch):
    config, identity, _channel, root = _setup(tmp_path, monkeypatch, profiles={})
    field = Field([FIRST])
    assert cli._folder_project_ref(config, identity, field, root / "first-clone") == ""
    assert cli._resolve_project_ref(_args(), config, field, identity, required=False, cwd=root / "first-clone") == ""
    assert cli._resolve_project_ref(_args(), config, field, identity, required=True, cwd=root / "first-clone") == FIRST


def test_send_and_journal_search_take_their_project_from_the_folder():
    # Reads that span projects (receive, inbox, leases) never do: they would hide another project's mail. W1218: a
    # PM Center read (pb worker knowledge) is for one project, so it takes the folder's too, and so does W1250's list of
    # the project's own commands (pb worker commands).
    assert cli.FOLDER_PROJECT_COMMANDS == frozenset({"send", "journal-search", "knowledge", "commands", "waits"})


def test_the_github_key_is_asked_for_with_the_resolved_projects_card(tmp_path, monkeypatch):
    _config, identity, channel, root = _setup(tmp_path, monkeypatch)
    assert channel.profile_for(FURTHER) == "p-beta" and channel.profile_for(FIRST) == channel.profile
    source = Path(cli.__file__).read_text(encoding="utf-8")
    session = source[source.index("class _GitHubKeySession"):source.index("def _git_credential_command")]
    assert "_resolve_project_ref(args, self.config, field, self.identity, required=True)" in session
    assert "profile_name=self.channel.profile_for(self.project_ref)" in session
    assert "profile_name=self.channel.profile," not in session


def _coordinate(monkeypatch, tmp_path, cwd, *, object_ref="work:plan:node:x", payload=None, named="",
                action="project.plan.item", profiles=None):
    config, identity, _channel, root = _setup(tmp_path, monkeypatch, profiles=profiles)
    monkeypatch.setattr(cli, "SharedFieldStore", lambda _root: Field([FIRST, FURTHER]))
    config.field_root = tmp_path / "field"
    monkeypatch.chdir(cwd(root))
    return cli._coordinate_folder_project(config, identity, action, object_ref, payload or {}, named)


def test_a_coordinate_call_on_a_record_carries_the_folders_project(monkeypatch, tmp_path, caplog):
    """Audit gap 2: an item, control or report ref names no project, so the folder does."""

    with caplog.at_level(logging.INFO, logger=cli.__name__):
        assert _coordinate(monkeypatch, tmp_path, lambda root: root / "beta" / "clone") == FURTHER
    assert any("source=folder project=work:project:beta action=project.plan.item" in r.getMessage()
               for r in caplog.records)
    assert _coordinate(monkeypatch, tmp_path, lambda root: root / "first-clone") == FIRST


def test_a_coordinate_call_that_names_its_project_keeps_it(monkeypatch, tmp_path):
    here = lambda root: root / "beta" / "clone"
    assert _coordinate(monkeypatch, tmp_path, here, named=FIRST) == FIRST
    assert _coordinate(monkeypatch, tmp_path, here, object_ref=FIRST) == ""
    assert _coordinate(monkeypatch, tmp_path, here, payload={"project_ref": FIRST}) == ""
    assert _coordinate(monkeypatch, tmp_path, here, action="project.worker.card_confirm") == ""


def test_outside_the_agents_folder_a_record_call_is_refused_with_the_projects(monkeypatch, tmp_path, caplog):
    with caplog.at_level(logging.WARNING, logger=cli.__name__), pytest.raises(DomainError) as refused:
        _coordinate(monkeypatch, tmp_path, lambda root: root.parent.parent / "elsewhere")
    assert refused.value.code == "field_project_ref_required"
    assert refused.value.details["attended_project_refs"] == [FIRST, FURTHER]
    assert any("step=coordinate" in r.getMessage() for r in caplog.records)
    assert _coordinate(monkeypatch, tmp_path, lambda root: root.parent.parent / "elsewhere",
                       object_ref="work:worker:self") == "", "a call on the worker itself names no project"


def test_a_single_project_agents_coordinate_call_is_unchanged(monkeypatch, tmp_path):
    assert _coordinate(monkeypatch, tmp_path, lambda root: root.parent.parent / "elsewhere", profiles={}) == ""


def test_the_coordinate_command_applies_the_folder_project_before_either_route():
    """The resolved project is what the direct route's profile and the queued request's card_project_ref carry."""

    source = Path(cli.__file__).read_text(encoding="utf-8")
    start = source.index('    card_project_ref = str(getattr(args, "card_project_ref", "") or "").strip()\n')
    window = source[start:start + 600]
    resolved = window.index("card_project_ref = _coordinate_folder_project(")
    assert resolved < window.index('if str(getattr(args, "route", "relay") or "relay") == "direct":')



def test_a_push_from_a_project_folder_logs_that_project_without_the_flag(tmp_path, monkeypatch, caplog):
    """Review of #1055: the push log names the project the push goes with (the clone's folder), not only the flag."""

    config, identity, channel, root = _setup(tmp_path, monkeypatch)
    config = SimpleNamespace(worker=config.worker, field_root=tmp_path / "field")
    monkeypatch.setattr(cli.HostRelayConfig, "load", staticmethod(lambda path: config))
    monkeypatch.setattr(cli, "resolve_host_config_path", lambda value: tmp_path / "host.json")
    monkeypatch.setattr(cli, "SharedFieldStore", lambda root_path: Field([FIRST, FURTHER]))
    monkeypatch.setattr(cli, "_identity", lambda args: identity)
    monkeypatch.chdir(root / "beta" / "clone")
    with caplog.at_level(logging.WARNING, logger=cli.__name__):
        assert cli._push_command(SimpleNamespace(git_args=["--", "--repo=https://github.com/o/r.git", "main"])) == 2
    [line] = [r.getMessage() for r in caplog.records if "pb push refused" in r.getMessage()]
    assert f"worker={identity.worker_name} project={FURTHER} " in line


def test_a_push_log_whose_project_cannot_be_resolved_keeps_the_push_outcome(tmp_path, monkeypatch, caplog):
    def broken(path):
        raise OSError("no host config")

    monkeypatch.setattr(cli.HostRelayConfig, "load", staticmethod(broken))
    monkeypatch.chdir(tmp_path)
    with caplog.at_level(logging.WARNING, logger=cli.__name__):
        assert cli._push_command(SimpleNamespace(git_args=["--", "--repo=https://github.com/o/r.git", "main"],
                                                 project_ref=FURTHER)) == 2
    [line] = [r.getMessage() for r in caplog.records if "pb push refused" in r.getMessage()]
    assert f"project={FURTHER} " in line and "code=work_push_repo_option" in line



def test_a_single_project_push_with_no_folder_mapping_or_flag_logs_its_attended_project(tmp_path, monkeypatch,
                                                                                         caplog):
    """Review of #1056: the push itself falls back to the one attended project; so does its log."""

    config, identity, _channel, _root = _setup(tmp_path, monkeypatch, profiles={})
    config = SimpleNamespace(worker=config.worker, field_root=tmp_path / "field")
    monkeypatch.setattr(cli.HostRelayConfig, "load", staticmethod(lambda path: config))
    monkeypatch.setattr(cli, "resolve_host_config_path", lambda value: tmp_path / "host.json")
    monkeypatch.setattr(cli, "SharedFieldStore", lambda root_path: Field([FIRST]))
    monkeypatch.setattr(cli, "_identity", lambda args: identity)
    monkeypatch.chdir(tmp_path / "elsewhere")
    with caplog.at_level(logging.INFO, logger=cli.__name__):
        assert cli._push_command(SimpleNamespace(git_args=["--", "--repo=https://github.com/o/r.git", "main"])) == 2
    [line] = [r.getMessage() for r in caplog.records if "pb push refused" in r.getMessage()]
    assert f"worker={identity.worker_name} project={FIRST} " in line
    assert not any("pb project resolution refused" in r.getMessage() for r in caplog.records)
