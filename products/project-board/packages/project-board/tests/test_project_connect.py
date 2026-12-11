"""Part 2 of connecting a machine: ``pb worker connect-project`` (W304 finding 19).

Once the operator adds an agent to a project, the agent sets up every
repository on the project card in one command. What this machine reaches is
cloned or fast-forwarded. A GitHub repository it does not reach gets this
machine's deploy key, made as add-a-worker-host step 7 makes it, and a grant
the person adds on GitHub. A second agent of the same Linux user reuses that
key; a key or SSH block that differs is named, never overwritten. The workspace
report follows, with the commit identity set.

github.com is played by local bare repositories behind a fake runner; ssh-keygen
and ``ssh -G`` are the real ones, on a temporary SSH folder.
"""

from __future__ import annotations

import asyncio
import functools
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from project_board.client import cli, project_connect, relay
from project_board.client.project_connect import (
    NEEDS_GRANT_REASON,
    Connector,
    Machine,
    connect_repositories,
    github_repository,
    next_step,
)
from test_commit_identity import ALIAS, EMAIL, IdentityBoard, _config, _host
from test_workspace_report import _cli, _git, _heartbeats, _remote

pytestmark = pytest.mark.skipif(
    not all(shutil.which(tool) for tool in ("git", "ssh", "ssh-keygen")), reason="needs git, ssh and ssh-keygen"
)

HOST_ID = "host-two"
_REAL_RUN = project_connect._run  # noqa: SLF001
_GITHUB_URL = re.compile(r"^(git@github\.com:|https://github\.com/|github-[\w.@-]+:)([\w.-]+/[\w.-]+?)(?:\.git)?$")


class GitHub:
    """github.com for the runner: its repositories, which answer without a key, and which keys are added."""

    def __init__(self, repositories: dict[str, Path]) -> None:
        self.repositories = repositories
        self.open: set[str] = set()
        self.granted: set[str] = set()
        # gh: None is not installed, else whether it is signed in, and the account's permission per repository.
        self.gh_signed_in: bool | None = None
        self.permissions: dict[str, str] = {}

    def answers(self, url: str) -> bool:
        match = _GITHUB_URL.match(url)
        if not match or match.group(2) not in self.repositories:
            return False
        through_alias = match.group(1).startswith("github-")
        return match.group(2) in (self.granted if through_alias else self.open)

    def __call__(self, argv, cwd, timeout, env):
        argv = list(argv)
        if argv[0] == "gh":
            if self.gh_signed_in is None:
                raise FileNotFoundError("gh")
            if argv[1:3] == ["auth", "status"]:
                return subprocess.CompletedProcess(argv, 0 if self.gh_signed_in else 1, "", "")
            permission = self.permissions.get(argv[3], "")
            return subprocess.CompletedProcess(argv, 0 if permission else 1, f"{permission}\n", "")
        if argv[0] != "git":
            return _REAL_RUN(argv, cwd, timeout, env)
        args = argv[1:]
        url = next((arg for arg in args if _GITHUB_URL.match(arg)), "")
        if not url and args[0] in {"fetch", "ls-remote", "remote"} and args[:2] != ["remote", "get-url"] and args[:2] != ["remote", "set-url"]:
            origin = _REAL_RUN(["git", "remote", "get-url", "origin"], cwd, timeout, env).stdout.strip()
            url = origin if _GITHUB_URL.match(origin) else ""
        if not url or args[:2] in (["remote", "set-url"], ["remote", "remove"]):
            return _REAL_RUN(argv, cwd, timeout, env)
        code = 0 if self.answers(url) else 128
        if code == 0 and args[0] == "clone":
            repo = _GITHUB_URL.match(url).group(2)
            done = _REAL_RUN(["git", "clone", "--quiet", str(self.repositories[repo]), args[-1]], cwd, timeout, env)
            _REAL_RUN(["git", "remote", "set-url", "origin", url], Path(args[-1]), timeout, env)
            return done
        # ls-remote, fetch and set-head only ask whether GitHub answers.
        return subprocess.CompletedProcess(argv, code, "", "" if code == 0 else "Permission denied (publickey).")


def _machine(tmp_path: Path) -> Machine:
    return Machine(host_id=HOST_ID, ssh_dir=tmp_path / "ssh")


def test_a_github_url_names_its_repository_and_any_other_remote_names_none():
    assert github_repository("git@github.com:KDCube/applications.git") == "KDCube/applications"
    assert github_repository("https://github.com/kdcube/kdcube") == "kdcube/kdcube"
    assert github_repository("ssh://git@github.com/example-org/app-ecosystem.git") == "example-org/app-ecosystem"
    assert github_repository("git@gitlab.com:kdcube/applications.git") == ""
    assert github_repository("/srv/git/applications.git") == ""


def test_what_this_machine_reaches_is_cloned_or_fast_forwarded_and_never_forced(tmp_path):
    remote = _remote(tmp_path / "remotes", "applications")
    other = _remote(tmp_path / "remotes", "other")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    connector = Connector(_machine(tmp_path), workspace)
    listed = [
        {"alias": "applications", "url": str(remote)},
        {"alias": "mixed-up", "url": str(remote)},
        {"alias": "gone", "url": str(tmp_path / "remotes" / "gone.git")},
    ]
    _git("clone", "-q", str(other), str(workspace / "mixed-up"), cwd=tmp_path)

    rows = {row["alias"]: row for row in connect_repositories(connector, listed)}
    assert rows["applications"]["state"] == "reachable" and rows["applications"]["action"] == "cloned"
    assert rows["applications"]["branch"] == "main"
    assert rows["mixed-up"]["state"] == "left_unchanged" and "the project lists" in rows["mixed-up"]["reason"]
    # A local path that is not here: no key can help, and none is made.
    assert rows["gone"]["state"] == "unreachable" and rows["gone"]["reason"].startswith("local to another machine")
    assert not (tmp_path / "ssh").exists()
    # Nor for a remote that is not on GitHub.
    refused = lambda argv, cwd, timeout, env: subprocess.CompletedProcess(argv, 128, "", "denied")  # noqa: E731
    elsewhere = Connector(_machine(tmp_path), workspace, run=refused).connect(
        {"alias": "elsewhere", "url": "git@gitlab.com:kdcube/elsewhere.git"}
    )
    assert elsewhere["state"] == "unreachable" and "not on GitHub" in elsewhere["reason"]
    assert not (tmp_path / "ssh").exists()

    # A new commit upstream is fast-forwarded on the next run.
    seed = tmp_path / "remotes" / "applications-seed"
    (seed / "NEW.md").write_text("new", encoding="utf-8")
    _git("add", "NEW.md", cwd=seed)
    _git("-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", "new", cwd=seed)
    _git("push", "-q", str(remote), "main", cwd=seed)
    again = connector.connect(listed[0])
    assert again["state"] == "reachable" and again["action"] == "updated"
    assert (workspace / "applications" / "NEW.md").is_file()

    # Uncommitted work stops the update, on the branch it is on.
    (workspace / "applications" / "draft.txt").write_text("mine", encoding="utf-8")
    held = connector.connect(listed[0])
    assert held["state"] == "left_unchanged" and "uncommitted changes on main" in held["reason"]
    assert "needs_key" not in next_step([held]) and "left unchanged" in next_step([held])


@pytest.mark.parametrize("reach", ["open", "granted"])
def test_a_github_repository_without_the_projects_key_needs_the_grant_and_nothing_is_cloned(tmp_path, reach):
    """W1098 (the operator, 2 Dec 2026 ~23:07Z: "ohh yes remove that backdoor"): no deploy key, SSH route or
    machine credential stands in for the project's GitHub key, even when this machine's SSH would reach it."""

    github = GitHub({"kdcube/applications": _remote(tmp_path / "remotes", "applications")})
    getattr(github, reach).add("kdcube/applications")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    row = Connector(_machine(tmp_path), workspace, run=github).connect(
        {"alias": "applications", "url": "git@github.com:kdcube/applications.git"}
    )
    assert row["state"] == "needs_github_grant" and row["report_reason"] == NEEDS_GRANT_REASON
    assert "project.github.use" in row["reason"] and "connect-project" in row["reason"]
    assert "grant" not in row
    assert not (workspace / "applications").exists(), "nothing is cloned"
    assert not (tmp_path / "ssh").exists(), "no deploy key is made"
    assert "grant step" in next_step([row])


def _GIT_ORIGIN(folder: Path) -> str:  # noqa: N802 - reads like a constant lookup in the asserts
    return subprocess.run(
        ["git", "remote", "get-url", "origin"], cwd=str(folder), capture_output=True, text=True, check=True
    ).stdout.strip()


class GitHubBoard(IdentityBoard):
    """The project card lists a local journal remote and a GitHub work repository."""

    async def action(self, *, object_ref: str, action: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        answer = await super().action(object_ref=object_ref, action=action, payload=payload)
        if action == "worker.heartbeat" and (payload or {}).get("project_ref"):
            answer["object"]["assignment_project"]["repositories"] = [
                {"alias": "applications", "url": str(self.remote), "role": "journal", "path": "docs/journal"},
                {"alias": "kdcube", "url": "git@github.com:kdcube/kdcube.git", "role": "work"},
            ]
        return answer


def test_the_command_connects_sets_the_identity_and_reports_the_missing_grant_to_the_board(tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "no-global"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    identity, field, config, workspace = _host(tmp_path, monkeypatch)
    remote = _remote(tmp_path / "remotes", "applications")
    github = GitHub({"kdcube/kdcube": _remote(tmp_path / "remotes", "kdcube")})
    github.open.add("kdcube/kdcube")   # this machine's SSH would reach it: W1098 does not use that
    monkeypatch.setattr(project_connect, "_run", github)
    ssh_dir = tmp_path / "ssh"
    report = cli.build_workspace_report
    monkeypatch.setattr(
        cli,
        "build_workspace_report",
        functools.partial(report, git=lambda args, cwd, timeout: github(["git", *args], cwd, timeout, None)),
    )
    board = GitHubBoard(identity.worker_name, remote)
    adapter = relay.ProblemBoardHostRelayAdapter(config=config, field=field, client=board)
    asyncio.run(adapter.poll_attendances_once())

    result = _cli(identity, "connect-project", "--ssh-dir", str(ssh_dir))
    assert [(row["alias"], row["state"]) for row in result["connected"]] == [
        ("applications", "reachable"),
        ("kdcube", "needs_github_grant"),
    ]
    assert result["grants"] == [] and not ssh_dir.exists(), "no deploy key is made or offered"
    assert "project.github.use" in result["connected"][1]["reason"]
    assert result["commit_identity"] == {"name": ALIAS, "email": EMAIL}
    assert [(row["alias"], row["state"], row["reason"]) for row in result["workspace_report"]["repositories"]] == [
        ("applications", "verified", ""),
        ("kdcube", "unreachable", NEEDS_GRANT_REASON),
    ]
    assert _config(workspace / "applications", "user.email") == EMAIL
    assert not (workspace / "kdcube").exists()
    assert "grant step" in result["next"]

    asyncio.run(adapter.poll_attendances_once())
    carried = _heartbeats(board)[-1]["workspace_report"]
    assert [row["reason"] for row in carried["repositories"]] == ["", NEEDS_GRANT_REASON]


def test_a_local_repository_is_cloned_when_it_is_here_and_named_when_it_is_on_another_machine(tmp_path):
    """Coordinator, 2026-09-27: a local-only project's repository is a path on the operator's computer."""

    source = tmp_path / "operator" / "journal"
    source.mkdir(parents=True)
    _git("init", "-q", "-b", "main", cwd=source)
    _git("config", "receive.denyCurrentBranch", "updateInstead", cwd=source)
    (source / "README.md").write_text("journal", encoding="utf-8")
    _git("add", "README.md", cwd=source)
    _git("-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", "seed", cwd=source)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    connector = Connector(_machine(tmp_path), workspace)

    for url in (str(source), f"file://{source}"):
        alias = "journal" if url == str(source) else "journal-file"
        row = connector.connect({"alias": alias, "url": url, "role": "journal", "branch": "main"})
        assert row["state"] == "reachable" and row["action"] == "cloned" and "grant" not in row
    (source / "NEW.md").write_text("new", encoding="utf-8")
    _git("add", "NEW.md", cwd=source)
    _git("-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", "new", cwd=source)
    again = connector.connect({"alias": "journal", "url": str(source), "role": "journal", "branch": "main"})
    assert again["state"] == "reachable" and again["action"] == "updated"
    assert (workspace / "journal" / "NEW.md").is_file()

    for url in ("/Users/someone-else/journal", "file:///Users/someone-else/journal"):
        away = connector.connect({"alias": "away", "url": url, "role": "journal"})
        assert away["state"] == "unreachable" and away["reason"].startswith("local to another machine: ")
        assert away["report_reason"] == "local to another machine" and "grant" not in away
    assert not (tmp_path / "ssh").exists()


def test_every_git_call_is_batch_without_a_terminal(tmp_path):
    """W304 finding 21: a config that requests a terminal must not print "Pseudo-terminal will not be allocated"."""

    github = KeyedGitHub({"kdcube/applications": _remote(tmp_path / "remotes", "applications")})
    github.keyed.add("kdcube/applications")
    seen: list[tuple[list[str], str]] = []

    def recording(argv, cwd, timeout, env):
        if argv[0] == "git":
            seen.append((list(argv), str((env or {}).get("GIT_SSH_COMMAND") or "")))
        return github(argv, cwd, timeout, env)

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    connector = Connector(_machine(tmp_path), workspace, run=recording, github_key=_key(github, []), helper=HELPER,
                          alias_name=ALIAS)
    listed = {"alias": "applications", "url": "git@github.com:kdcube/applications.git"}
    assert connector.connect(listed)["action"] == "cloned"
    assert connector.connect(listed)["action"] == "updated"
    assert seen
    for argv, ssh in seen:
        assert "-T" in ssh.split() and "BatchMode=yes" in ssh
    assert not any(arg.startswith("github-") for argv, _ssh in seen for arg in argv), "no SSH alias route"


def test_each_github_repository_says_whether_this_agent_can_open_pull_requests(tmp_path):
    """W304 finding 23, after W1098: a GitHub repository is reachable only with the owner's key, and that key
    opens pull requests through ``pb worker gh``; a local repository has none to open."""

    github = KeyedGitHub({
        "kdcube/applications": _remote(tmp_path / "remotes", "applications"),
        "kdcube/kdcube": _remote(tmp_path / "remotes", "kdcube"),
    })
    github.keyed.update({"kdcube/applications", "kdcube/kdcube"})
    local = _remote(tmp_path / "remotes", "journal")
    listed = [
        {"alias": "applications", "url": "git@github.com:kdcube/applications.git"},
        {"alias": "kdcube", "url": "https://github.com/kdcube/kdcube"},
        {"alias": "journal", "url": str(local)},
    ]
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    rows = connect_repositories(
        Connector(_machine(tmp_path), workspace, run=github, github_key=_key(github, []), helper=HELPER,
                  alias_name=ALIAS),
        listed,
    )
    assert [row["state"] for row in rows] == ["reachable"] * 3
    assert [row["pull_requests"]["state"] for row in rows] == ["ready", "ready", "not_applicable"]
    assert "coordinator to open the pull request" in next_step([{"state": "reachable", "pull_requests": {"state": "missing"}}])
    assert "coordinator" not in next_step([{"state": "reachable", "pull_requests": {"state": "ready"}}])


# The board panel's words (kdcube/applications services/connect_machine.py), agreed word for word.
PART_ONE_DONE = (
    "When your agent says it is enrolled and attends no project, this machine is connected. "
    "Continue with Part 2 to connect it to a project."
)
# W1139 (the operator, 4 Dec 2026: "my only action is to start it and send it invite prompt and get the authorization
# link from it and run it in borwser. the rest must happen automatically (nad it does)."): no sentence for Part 2.
GONE_FROM_PART_TWO = ["Set up this project's repositories on this machine.", "Tell your agent it is granted"]
PART_TWO_TITLES = ["Pick the project", "Add the agent", "What you will see"]
PART_TWO_NOTES = [
    "The board tells your agent it was added, and the agent connects the project's repositories on this machine by "
    "itself. Each repository shows below as the agent reports it.",
]
WORKER_INTRO = (
    "At the machine, a terminal tab is enough: the agent runs while the tab stays open. "
    "Over ssh, use tmux, so the agent keeps running when the connection drops."
)
WORKER_TAB = (
    'mkdir -p "$HOME/.kdcube/pb/workspaces/$ALIAS" "$HOME/.claude-accounts/$ACCOUNT" && '
    'cd "$HOME/.kdcube/pb/workspaces/$ALIAS" && env CLAUDE_CONFIG_DIR="$HOME/.claude-accounts/$ACCOUNT" '
    'claude --add-dir "$HOME/.kdcube" --dangerously-skip-permissions --disallowedTools AskUserQuestion'
)


def test_readme_and_first_run_carry_the_panels_words_for_part_2_and_both_start_lines():
    from project_board.client.procedures import source_package_path

    package = source_package_path().parents[2].parent
    readme = " ".join((package / "README.md").read_text(encoding="utf-8").split())
    first_run = " ".join((source_package_path() / "references" / "first-run.md").read_text(encoding="utf-8").split())
    for text in (readme, first_run):
        for piece in (PART_ONE_DONE, *PART_TWO_TITLES, *PART_TWO_NOTES, WORKER_INTRO, WORKER_TAB,
                      "At the machine: a terminal tab", "Over ssh: in tmux"):
            assert piece in text, piece
        for gone in GONE_FROM_PART_TWO:
            assert gone not in text, gone
    assert "deploy key" not in PART_TWO_NOTES[0], "W1098: the panel offers no deploy key"
    assert "pb worker connect-project" in first_run and "local to another machine" in first_run
    # W304 finding 22: the second install comes before the bootstrap is deleted.
    assert "before the temporary bootstrap is deleted" in first_run and "claude_code_settings.changes" in first_run
    step7 = " ".join((source_package_path().parent / "add-a-worker-host.md").read_text(encoding="utf-8").split())
    assert "pb worker connect-project" in step7 and "needs_github_grant" in step7
    # W1098: step 7 makes no deploy key; old ones only have a cleanup section.
    assert "### Remove old deploy keys" in step7.replace("  ", " ") or "Remove old deploy keys" in step7
    assert "ssh-keygen -q -t ed25519" not in step7 and "Add deploy key" not in step7


# --- W371: the owner's GitHub key comes first; the deploy key when it is refused ---

from project_board.client.github_key import GitHubKeyRefused, GitHubToken, clone_config, helper_command  # noqa: E402

HELPER = helper_command("claude-code", "session-1")
OWNER_EMAIL = "owner@example.test"


class KeyedGitHub(GitHub):
    """github.com over HTTPS: a repository the owner's key serves answers when git carries the pb helper."""

    def __init__(self, repositories: dict[str, Path]) -> None:
        super().__init__(repositories)
        self.keyed: set[str] = set()
        self.clone_flags: list[list[str]] = []

    def answers(self, url: str) -> bool:
        match = _GITHUB_URL.match(url)
        if match and match.group(1) == "https://github.com/" and match.group(2) in self.keyed:
            return True
        return super().answers(url)

    def __call__(self, argv, cwd, timeout, env):
        argv = list(argv)
        if argv[0] == "git" and argv[1:3] == ["remote", "add"]:
            return _REAL_RUN(argv, cwd, timeout, env)
        if argv[0] == "git" and argv[1:2] == ["-c"]:
            rest, flags = argv[1:], []
            while rest[:1] == ["-c"]:
                flags.append(rest[1])
                rest = rest[2:]
            self.clone_flags.append(flags)
            carries_helper = f"credential.https://github.com.helper={HELPER}" in flags
            url = rest[-2]
            repo = _GITHUB_URL.match(url).group(2)
            if rest[0] != "clone" or not (carries_helper and repo in self.keyed):
                return subprocess.CompletedProcess(argv, 128, "", "Authentication failed")
            done = _REAL_RUN(["git", "clone", "--quiet", str(self.repositories[repo]), rest[-1]], cwd, timeout, env)
            _REAL_RUN(["git", "remote", "set-url", "origin", url], Path(rest[-1]), timeout, env)
            return done
        return super().__call__(argv, cwd, timeout, env)


def _key(github: KeyedGitHub, issued: list):
    def issue(repo: str) -> GitHubToken:
        issued.append(repo)
        if repo not in github.keyed:
            raise GitHubKeyRefused("github_not_linked", "Your owner has not connected GitHub on this project.")
        return GitHubToken(token="ghu_secret", expires_at=0, login="owner", commit_email=OWNER_EMAIL, repository=repo)

    return issue


def _config_values(folder: Path, key: str) -> list[str]:
    found = subprocess.run(
        ["git", "config", "--local", "--get-all", key], cwd=str(folder), capture_output=True, text=True, check=False
    )
    return found.stdout.splitlines()


def test_a_repository_the_owners_key_serves_is_cloned_over_https_with_no_deploy_key(tmp_path):
    github = KeyedGitHub({"example-org/app-ecosystem": _remote(tmp_path / "remotes", "app-ecosystem")})
    github.keyed.add("example-org/app-ecosystem")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    issued: list[str] = []
    connector = Connector(
        _machine(tmp_path), workspace, run=github, github_key=_key(github, issued), helper=HELPER, alias_name=ALIAS
    )
    listed = {"alias": "app-ecosystem", "url": "git@github.com:example-org/app-ecosystem.git"}

    row = connector.connect(listed)

    assert row["state"] == "reachable" and row["action"] == "cloned", row
    assert row["route"] == "github_key" and row["github_key"] == "ready"
    clone = workspace / "app-ecosystem"
    assert _GIT_ORIGIN(clone) == "https://github.com/example-org/app-ecosystem.git"
    # The clone names this session's helper after clearing any inherited one, and says which repository.
    assert _config_values(clone, "credential.https://github.com.helper") == ["", HELPER]
    assert _config_values(clone, "credential.https://github.com.useHttpPath") == ["true"]
    assert _config_values(clone, "user.email") == [OWNER_EMAIL]
    assert _config_values(clone, "user.name") == [ALIAS]
    assert connector.commit_email == OWNER_EMAIL
    assert not (tmp_path / "ssh").exists(), "no deploy key is made"
    assert "ghu_secret" not in (clone / ".git" / "config").read_text(encoding="utf-8"), "the token is never stored"
    assert connector.pull_requests(listed["url"]) == {"state": "ready", "reason": "", "via": "pb worker gh"}
    assert issued == ["example-org/app-ecosystem"], "asked once per repository per run"


def test_a_refused_key_names_the_owner_and_the_one_fix_and_nothing_is_cloned(tmp_path, caplog):
    """W1393 (the operator, 11 Dec 2026: "yes and please fix this"): an owner with no GitHub connected is said so,
    with the owner's name and where they fix it, never "needs this project's GitHub grant"; the code stays in the
    row's github_key_code."""

    github = KeyedGitHub({"example-org/applications": _remote(tmp_path / "remotes", "applications")})
    github.open.add("example-org/applications")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    connector = Connector(
        _machine(tmp_path), workspace, run=github, github_key=_key(github, []), helper=HELPER, alias_name=ALIAS,
        project_ref="work:project:beta", owner="Dana Example",
    )

    with caplog.at_level("WARNING", logger=project_connect.LOGGER.name):
        row = connector.connect({"alias": "applications", "url": "git@github.com:example-org/applications.git"})

    sentence = "This agent belongs to Dana Example, who hasn't linked a GitHub account for this project. Dana Example links or connects GitHub on My Card for this project."
    assert row["state"] == "needs_github_grant" and row["report_reason"] == sentence
    assert row["reason"] == f"{sentence} Then run `pb worker connect-project` again."
    assert row["github_key_code"] == "github_not_linked"
    assert "github_not_linked" not in row["reason"] and NEEDS_GRANT_REASON not in row["reason"]
    assert not (workspace / "applications").exists() and connector.commit_email == ""
    assert any("code=needs_github_grant" in r.getMessage() for r in caplog.records)


def _old_ssh_clone(github, workspace: Path, alias: str, repo: str) -> Path:
    """A clone an older pb made over SSH with this machine's deploy key."""

    clone = workspace / alias
    _REAL_RUN(["git", "clone", "--quiet", str(github.repositories[repo]), str(clone)], workspace, 60, None)
    _REAL_RUN(["git", "remote", "set-url", "origin", f"git@github.com:{repo}.git"], clone, 60, None)
    return clone


def test_an_old_ssh_clone_moves_to_https_with_the_key_and_is_reported_unused_without_it(tmp_path):
    """W1098: without the key an old SSH clone is reported with the grant step and left as it is (never fetched
    or pushed over SSH); with the key, origin moves to HTTPS."""

    github = KeyedGitHub({"example-org/app-ecosystem": _remote(tmp_path / "remotes", "app-ecosystem")})
    github.open.add("example-org/app-ecosystem")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    listed = {"alias": "app-ecosystem", "url": "git@github.com:example-org/app-ecosystem.git"}
    clone = _old_ssh_clone(github, workspace, "app-ecosystem", "example-org/app-ecosystem")
    subprocess.run(["git", "config", "remote.origin.pushurl", "git@github.com:example-org/app-ecosystem.git"],
                   cwd=str(clone), check=True)

    unkeyed = Connector(
        _machine(tmp_path), workspace, run=github, github_key=_key(github, []), helper=HELPER, alias_name=ALIAS
    ).connect(listed)
    assert unkeyed["state"] == "needs_github_grant" and unkeyed["origin"] == "ssh_not_used"
    assert _GIT_ORIGIN(clone) == "git@github.com:example-org/app-ecosystem.git", "left as it is"

    github.keyed.add("example-org/app-ecosystem")
    row = Connector(
        _machine(tmp_path), workspace, run=github, github_key=_key(github, []), helper=HELPER, alias_name=ALIAS
    ).connect(listed)

    assert row["state"] == "reachable" and row["action"] == "updated" and row["github_key"] == "ready"
    assert row["route"] == "github_key" and row["origin_switched"] == "ssh_to_https"
    assert _GIT_ORIGIN(clone) == "https://github.com/example-org/app-ecosystem.git"
    assert _config_values(clone, "remote.origin.pushurl") == [], "pushes follow origin"
    assert _config_values(clone, "credential.https://github.com.helper") == ["", HELPER]

    again = Connector(
        _machine(tmp_path), workspace, run=github, github_key=_key(github, []), helper=HELPER, alias_name=ALIAS
    ).connect(listed)
    assert again["state"] == "reachable" and "origin_switched" not in again, "the second run has nothing to move"


def test_no_ssh_route_is_kept_when_origin_moves_to_https(tmp_path):
    """W1098: the old ``deploykey`` remote is no longer added; pushes have only the HTTPS route."""

    github = KeyedGitHub({"example-org/app-ecosystem": _remote(tmp_path / "remotes", "app-ecosystem")})
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    listed = {"alias": "app-ecosystem", "url": "git@github.com:example-org/app-ecosystem.git"}
    clone = _old_ssh_clone(github, workspace, "app-ecosystem", "example-org/app-ecosystem")
    github.keyed.add("example-org/app-ecosystem")

    Connector(
        _machine(tmp_path), workspace, run=github, github_key=_key(github, []), helper=HELPER, alias_name=ALIAS
    ).connect(listed)

    assert _GIT_ORIGIN(clone) == "https://github.com/example-org/app-ecosystem.git"
    kept = subprocess.run(["git", "remote", "get-url", "deploykey"], cwd=str(clone), capture_output=True, text=True)
    assert kept.returncode != 0, "no deploykey remote"


def _slow(step: str, *, lock: bool = True):
    """The real runner, except that one git step stalls after doing its work, as a big clone does."""

    def run(argv, cwd, timeout, env):
        argv = list(argv)
        if step in argv:
            folder = argv[-1] if step == "clone" else str(cwd)
            leave = f" && touch '{folder}/.git/index.lock'" if lock else ""
            script = " ".join(f"'{part}'" for part in argv) + leave + " && sleep 30"
            return _REAL_RUN(["sh", "-c", script], cwd, timeout, env)
        return _REAL_RUN(argv, cwd, timeout, env)

    return run


def test_a_first_clone_cut_off_by_its_limit_leaves_nothing_and_the_next_run_clones(tmp_path):
    """2026-09-28 ~21:20Z: a first clone of applications hit the 15 s limit and was
    left half checked out, an empty index and a leftover index.lock."""

    remote = _remote(tmp_path / "remotes", "applications")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    listed = {"alias": "applications", "url": str(remote)}

    cut = Connector(_machine(tmp_path), workspace, timeout=1.0, transfer_timeout=2.0, run=_slow("clone")).connect(listed)
    assert cut["state"] == "unreachable"
    assert cut["reason"] == "git clone did not finish within 2s. The partial folder was removed; run again."
    assert not (workspace / "applications").exists()

    again = Connector(_machine(tmp_path), workspace).connect(listed)
    assert again["state"] == "reachable" and again["action"] == "cloned"
    assert not (workspace / "applications" / ".git" / "index.lock").exists()


def test_an_update_cut_off_leaves_no_lock_of_its_own_and_keeps_anothers(tmp_path):
    remote = _remote(tmp_path / "remotes", "applications")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    listed = {"alias": "applications", "url": str(remote)}
    assert Connector(_machine(tmp_path), workspace).connect(listed)["action"] == "cloned"
    lock = workspace / "applications" / ".git" / "index.lock"

    cut = Connector(_machine(tmp_path), workspace, timeout=2.0, run=_slow("merge")).connect(listed)
    assert cut["state"] == "unreachable" and "nothing was left locked" in cut["reason"]
    assert not lock.exists()
    assert (workspace / "applications" / ".git").is_dir(), "an existing clone is never removed"

    # A lock that was there before this run belongs to someone else: kept.
    lock.write_text("", encoding="utf-8")
    Connector(_machine(tmp_path), workspace, timeout=2.0, run=_slow("merge", lock=False)).connect(listed)
    assert lock.exists()


def test_clone_and_fetch_get_the_transfer_limit_and_status_checks_the_short_one(tmp_path):
    remote = _remote(tmp_path / "remotes", "applications")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    limits: dict[str, float] = {}

    def recording(argv, cwd, timeout, env):
        if argv[0] == "git":
            verb = next(part for part in argv[1:] if not part.startswith("-") and "=" not in part)
            limits.setdefault(verb, timeout)
        return _REAL_RUN(argv, cwd, timeout, env)

    listed = {"alias": "applications", "url": str(remote)}
    Connector(_machine(tmp_path), workspace, timeout=15.0, run=recording).connect(listed)
    Connector(_machine(tmp_path), workspace, timeout=15.0, run=recording).connect(listed)
    assert limits["clone"] == project_connect.TRANSFER_TIMEOUT_SECONDS == 1800.0
    assert limits["fetch"] == 1800.0
    assert limits["status"] == limits["checkout"] == 15.0


@pytest.mark.parametrize("url", ["git@github-applications:example-org/applications.git",
                                 "ssh://git@github-applications/example-org/applications.git"])
def test_a_card_row_on_the_old_ssh_alias_is_gated_on_the_key_too(tmp_path, url, caplog):
    """Review of #1047: a github-<alias> URL names a GitHub repository; without the key it is needs_github_grant,
    never cloned through the alias's deploy key, even when that alias would answer."""

    assert project_connect.github_repository(url) == "example-org/applications"
    github = KeyedGitHub({"example-org/applications": _remote(tmp_path / "remotes", "applications")})
    github.granted.add("example-org/applications")   # the alias's deploy key would answer
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    connector = Connector(_machine(tmp_path), workspace, run=github, github_key=_key(github, []), helper=HELPER,
                          alias_name=ALIAS, project_ref="work:project:beta")
    with caplog.at_level("WARNING", logger=project_connect.LOGGER.name):
        row = connector.connect({"alias": "applications", "url": url})
    assert row["state"] == "needs_github_grant" and row["github_key_code"] == "github_not_linked"
    assert not (workspace / "applications").exists()
    line = next(r.getMessage() for r in caplog.records if "connect-project refused" in r.getMessage())
    assert "step=connect_project code=needs_github_grant key_code=github_not_linked" in line
    assert "not connected GitHub" not in line, "codes and ids only, never the key's free text"


def test_an_old_deploykey_remote_is_removed_when_origin_moves_to_https(tmp_path):
    github = KeyedGitHub({"example-org/app-ecosystem": _remote(tmp_path / "remotes", "app-ecosystem")})
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    clone = _old_ssh_clone(github, workspace, "app-ecosystem", "example-org/app-ecosystem")
    subprocess.run(["git", "remote", "add", "deploykey", "git@github.com:example-org/app-ecosystem.git"],
                   cwd=str(clone), check=True)
    github.keyed.add("example-org/app-ecosystem")
    row = Connector(_machine(tmp_path), workspace, run=github, github_key=_key(github, []), helper=HELPER,
                    alias_name=ALIAS).connect({"alias": "app-ecosystem", "url": "git@github.com:example-org/app-ecosystem.git"})
    assert row["deploykey_removed"] is True
    assert subprocess.run(["git", "remote", "get-url", "deploykey"], cwd=str(clone), capture_output=True).returncode != 0



@pytest.mark.parametrize("url, expected", [
    ("git@github-applications:example-org/applications.git", "example-org/applications"),
    ("github-applications:example-org/applications.git", "example-org/applications"),
    ("ssh://git@github-applications/example-org/applications.git", "example-org/applications"),
    ("git+ssh://git@github-applications/example-org/applications.git", "example-org/applications"),
    ("git+ssh://git@github.com/example-org/applications.git", "example-org/applications"),
    ("https://github.com/example-org/applications.git", "example-org/applications"),
    ("https://github-applications/example-org/applications.git", ""),
    ("http://github-applications/example-org/applications.git", ""),
    ("https://gitlab.com/example-org/applications.git", ""),
])
def test_the_github_alias_host_names_a_repository_only_in_ssh_forms(url, expected):
    """Review of #1047: as github_key.repository_name, a `github-<alias>` host counts only over SSH."""

    from project_board.client.project_connect import github_repository
    from project_board.client.github_key import repository_name

    assert github_repository(url) == expected
    assert repository_name(url) == expected


def _commit(seed: Path, remote: Path, name: str) -> None:
    (seed / name).write_text(name, encoding="utf-8")
    _git("add", name, cwd=seed)
    _git("-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", name, cwd=seed)
    _git("push", "-q", str(remote), "main", cwd=seed)


def _head(clone: Path) -> str:
    return _REAL_RUN(["git", "branch", "--show-current"], clone, 60, None).stdout.strip()


def test_a_clone_on_a_work_branch_is_fetched_and_never_switched_to_its_stale_main(tmp_path, caplog):
    """W1274, the 8 Dec 2026 case: connect-project checked every clone out to its local main, 795 commits behind
    origin, so the project files went missing. Now an existing clone stays on its branch, with its files."""

    remote = _remote(tmp_path / "remotes", "applications")
    seed = tmp_path / "remotes" / "applications-seed"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    listed = {"alias": "applications", "url": str(remote)}
    connector = Connector(_machine(tmp_path), workspace)
    assert connector.connect(listed)["action"] == "cloned"
    clone = workspace / "applications"
    # The agent works on its own branch, committed, with a file local main doesn't have; origin moves far ahead.
    _git("checkout", "-q", "-b", "work/w1271-launch-page", cwd=clone)
    (clone / "PAGE.md").write_text("mine", encoding="utf-8")
    _git("add", "PAGE.md", cwd=clone)
    _git("-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", "page", cwd=clone)
    for index in range(12):
        _commit(seed, remote, f"upstream-{index}.md")
    before = _REAL_RUN(["git", "rev-parse", "HEAD", "main"], clone, 60, None).stdout.split()

    with caplog.at_level("INFO", logger=project_connect.LOGGER.name):
        row = connector.connect(listed)

    assert row["state"] == "reachable" and row["action"] == "fetched", row
    assert row["left_on"] == "work/w1271-launch-page" and row["branch"] == "work/w1271-launch-page"
    assert _head(clone) == "work/w1271-launch-page"
    # Nothing in the checkout moved: the branch, local main and the working tree are as the agent left them.
    assert _REAL_RUN(["git", "rev-parse", "HEAD", "main"], clone, 60, None).stdout.split() == before
    assert _REAL_RUN(["git", "status", "--porcelain"], clone, 60, None).stdout == ""
    assert (clone / "PAGE.md").is_file()
    # Fetched: origin/main is the remote's newest.
    newest = _REAL_RUN(["git", "rev-parse", "main"], seed, 60, None).stdout.strip()
    assert _REAL_RUN(["git", "rev-parse", "origin/main"], clone, 60, None).stdout.strip() == newest
    assert not any(r.args and "checkout" in str(r.args) for r in caplog.records)
    assert any("code=left_on_branch" in r.getMessage() for r in caplog.records)

    # Back on main by the agent's own choice, the next run fast-forwards it, as before.
    _git("checkout", "-q", "main", cwd=clone)
    again = connector.connect(listed)
    assert again["state"] == "reachable" and again["action"] == "updated" and again["branch"] == "main"
    assert _REAL_RUN(["git", "rev-parse", "HEAD"], clone, 60, None).stdout.strip() == newest


def test_a_detached_clone_is_fetched_and_left_detached(tmp_path):
    remote = _remote(tmp_path / "remotes", "applications")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    connector = Connector(_machine(tmp_path), workspace)
    listed = {"alias": "applications", "url": str(remote)}
    connector.connect(listed)
    clone = workspace / "applications"
    _git("checkout", "-q", "--detach", cwd=clone)

    row = connector.connect(listed)

    assert row["state"] == "reachable" and row["action"] == "fetched" and row["left_on"] == "detached"
    assert _head(clone) == ""


def test_a_helper_naming_an_ended_session_is_repointed_even_when_the_key_is_not_ready(tmp_path):
    """W1274: the clone's helper named an old session, and connect-project, run for exactly that, left it."""

    github = KeyedGitHub({"example-org/cloud": _remote(tmp_path / "remotes", "cloud")})
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    clone = workspace / "cloud-deployment"
    _REAL_RUN(["git", "clone", "--quiet", str(github.repositories["example-org/cloud"]), str(clone)], workspace, 60,
              None)
    _REAL_RUN(["git", "remote", "set-url", "origin", "https://github.com/example-org/cloud.git"], clone, 60, None)
    old = helper_command("claude-code", "an-ended-session")
    for step in clone_config(old):
        _REAL_RUN(["git", *step], clone, 60, None)
    listed = {"alias": "cloud-deployment", "url": "https://github.com/example-org/cloud.git"}

    # The key isn't ready for this repository: the clone is otherwise left as it is, but its helper is this session's.
    row = Connector(
        _machine(tmp_path), workspace, run=github, github_key=_key(github, []), helper=HELPER, alias_name=ALIAS
    ).connect(listed)

    assert row["state"] == "needs_github_grant" and row["helper_repointed"] is True
    assert _config_values(clone, "credential.https://github.com.helper") == ["", HELPER]

    # Already this session's: nothing is rewritten.
    again = Connector(
        _machine(tmp_path), workspace, run=github, github_key=_key(github, []), helper=HELPER, alias_name=ALIAS
    ).connect(listed)
    assert "helper_repointed" not in again


def test_a_helper_the_person_set_is_never_replaced(tmp_path):
    remote = _remote(tmp_path / "remotes", "applications")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    Connector(_machine(tmp_path), workspace).connect({"alias": "applications", "url": str(remote)})
    clone = workspace / "applications"
    _REAL_RUN(["git", "config", "credential.https://github.com.helper", "store"], clone, 60, None)

    row = Connector(_machine(tmp_path), workspace, helper=HELPER).connect({"alias": "applications", "url": str(remote)})

    assert "helper_repointed" not in row
    assert _config_values(clone, "credential.https://github.com.helper") == ["store"]


def test_a_helper_the_person_added_beside_a_stale_pb_helper_is_kept(tmp_path):
    """Review of #1377: the repoint replaced every github.com helper line; only pb's own line may change."""

    remote = _remote(tmp_path / "remotes", "applications")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    Connector(_machine(tmp_path), workspace).connect({"alias": "applications", "url": str(remote)})
    clone = workspace / "applications"
    for step in clone_config(helper_command("claude-code", "an-ended-session")):
        _REAL_RUN(["git", *step], clone, 60, None)
    _REAL_RUN(["git", "config", "--add", "credential.https://github.com.helper", "store --file=/tmp/mine"], clone, 60,
              None)

    row = Connector(_machine(tmp_path), workspace, helper=HELPER).connect({"alias": "applications", "url": str(remote)})

    assert row["helper_repointed"] is True
    assert _config_values(clone, "credential.https://github.com.helper") == ["", HELPER, "store --file=/tmp/mine"]
