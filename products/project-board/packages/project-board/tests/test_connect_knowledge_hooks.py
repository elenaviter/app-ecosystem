"""The index merge driver's gaps (8 Dec 2026, the coordinator's go for (c)): each agent clone gets PM Center's hooks.

The driver and the hooks lived only in clones where someone had run ``knowledge/hooks/install``, so an agent's fresh
clone stopped on the index at every merge and kept a stale index after every pull. ``pb worker connect-project`` now
runs the installed pm-center package's installer in each reachable repository that keeps a knowledge index. It never
runs a script from the repository being connected (claude-test's review of #1352: anyone who can push there would get
code run on every agent machine, near the owner's credential route), runs with a stripped environment, keeps hooks
another copy of the package installed, and never fails the connect row.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from project_board.client import project_connect
from project_board.client.project_connect import HOOK_MARK, Connector, Machine, connect_repositories

pytestmark = pytest.mark.skipif(not shutil.which("git"), reason="needs git")

# A stand-in for PM Center's installer: what the real one registers, a foreign hook left alone, and what it was given.
INSTALLER = f"""#!/bin/sh
hooks="$(git rev-parse --path-format=absolute --git-common-dir)/hooks"
env > "$hooks/../installer-env"
if [ -e "$hooks/pre-commit" ] && ! grep -q "{HOOK_MARK}" "$hooks/pre-commit"; then
  echo "PM Center: pre-commit already exists and is not PM Center's; left alone." >&2
  exit 1
fi
git config merge.pmc-index.driver true
mkdir -p "$hooks"
printf '#!/bin/sh\\n{HOOK_MARK}\\nexec "%s/knowledge/hooks/pre-commit"\\n' "$(cd "$(dirname "$0")/../.." && pwd)" > "$hooks/pre-commit"
"""
PLANTED = """#!/bin/sh
touch "$HOME/planted-ran"
"""


def _git(*args: str, cwd: Path) -> str:
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args], cwd=cwd,
                          check=True, capture_output=True, text=True).stdout


def _remote(tmp_path: Path, name: str, files: dict[str, str]) -> Path:
    seed = tmp_path / f"{name}-seed"
    seed.mkdir(parents=True)
    _git("init", "-q", "-b", "main", cwd=seed)
    for rel, body in files.items():
        path = seed / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")
    _git("add", "-A", cwd=seed)
    _git("commit", "-q", "-m", "seed", cwd=seed)
    bare = tmp_path / f"{name}.git"
    _git("clone", "-q", "--bare", str(seed), str(bare), cwd=tmp_path)
    return bare


@pytest.fixture
def installed(tmp_path, monkeypatch):
    """The installed pm-center package's installer."""

    path = tmp_path / "pm-center" / "package" / "knowledge" / "hooks" / "install"
    path.parent.mkdir(parents=True)
    path.write_text(INSTALLER, encoding="utf-8")
    monkeypatch.setattr(Connector, "_installed_hooks", staticmethod(lambda: path))
    return path


def _connector(tmp_path: Path, **kwargs) -> Connector:
    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)
    return Connector(Machine(host_id="host-two", ssh_dir=tmp_path / "ssh"), workspace, **kwargs)


def _index_repo(tmp_path: Path, name: str = "knowledge", extra: dict[str, str] | None = None) -> Path:
    return _remote(tmp_path, name, {"projects/demo/data/index/manifest.json": "{}\n", **(extra or {})})


def test_a_clone_that_keeps_an_index_gets_the_installed_packages_hooks(tmp_path, installed):
    connector = _connector(tmp_path)
    row = connector.connect({"alias": "knowledge", "url": str(_index_repo(tmp_path))})
    assert row["state"] == "reachable" and row["knowledge_hooks"] == "installed"
    clone = tmp_path / "workspace" / "knowledge"
    assert _git("config", "--get", "merge.pmc-index.driver", cwd=clone).strip() == "true"
    again = connector.connect({"alias": "knowledge", "url": str(tmp_path / "knowledge.git")})
    assert again["action"] == "updated" and again["knowledge_hooks"] == "installed", "every run, idempotent"


def test_a_script_of_the_connected_repository_never_runs(tmp_path, installed, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    outside = tmp_path / "outside-install"
    outside.write_text(PLANTED, encoding="utf-8")
    seed_files = {"x/knowledge/hooks/install": PLANTED, "src/pkg/knowledge/hooks/install": PLANTED}
    remote = _index_repo(tmp_path, extra=seed_files)
    row = _connector(tmp_path).connect({"alias": "knowledge", "url": str(remote)})
    assert row["knowledge_hooks"] == "installed" and not (home / "planted-ran").exists()
    # A symlinked installer of the repository's own, pointing outside the clone, is not followed either.
    seed = tmp_path / "knowledge-seed"
    (seed / "y" / "knowledge" / "hooks").mkdir(parents=True)
    os.symlink(outside, seed / "y" / "knowledge" / "hooks" / "install")
    _git("add", "-A", cwd=seed)
    _git("commit", "-q", "-m", "symlink", cwd=seed)
    _git("push", "-q", str(remote), "main", cwd=seed)
    again = _connector(tmp_path).connect({"alias": "knowledge", "url": str(remote)})
    assert again["knowledge_hooks"] == "installed" and not (home / "planted-ran").exists()


def test_the_installer_gets_no_credential_route(tmp_path, installed, monkeypatch):
    monkeypatch.setenv("GIT_SSH_COMMAND", "ssh -i /secret/key")
    monkeypatch.setenv("GIT_ASKPASS", "/secret/askpass")
    monkeypatch.setenv("GH_TOKEN", "not-a-real-token")
    _connector(tmp_path).connect({"alias": "knowledge", "url": str(_index_repo(tmp_path))})
    env = (tmp_path / "workspace" / "knowledge" / ".git" / "installer-env").read_text(encoding="utf-8")
    assert "GIT_SSH_COMMAND" not in env and "GIT_ASKPASS" not in env and "GH_TOKEN" not in env
    assert "GIT_TERMINAL_PROMPT=0" in env


def test_hooks_of_another_copy_of_the_package_are_kept(tmp_path, installed):
    remote = _index_repo(tmp_path)
    connector = _connector(tmp_path)
    connector.connect({"alias": "knowledge", "url": str(remote)})
    hook = tmp_path / "workspace" / "knowledge" / ".git" / "hooks" / "pre-commit"
    target = tmp_path / "other-package" / "knowledge" / "hooks" / "pre-commit"
    target.parent.mkdir(parents=True)
    target.touch()
    own = f'#!/bin/sh\n{HOOK_MARK}\nexec "{target}"\n'
    hook.write_text(own, encoding="utf-8")
    row = connector.connect({"alias": "knowledge", "url": str(remote)})
    assert row["knowledge_hooks"] == "present" and hook.read_text(encoding="utf-8") == own

    target.unlink()
    repaired = connector.connect({"alias": "knowledge", "url": str(remote)})
    assert repaired["knowledge_hooks"] == "installed"
    assert hook.read_text(encoding="utf-8") != own


def test_a_foreign_hook_is_kept_and_the_row_still_connects(tmp_path, installed, caplog):
    remote = _index_repo(tmp_path)
    connector = _connector(tmp_path)
    connector.connect({"alias": "knowledge", "url": str(remote)})
    hook = tmp_path / "workspace" / "knowledge" / ".git" / "hooks" / "pre-commit"
    hook.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    row = connector.connect({"alias": "knowledge", "url": str(remote)})
    assert row["state"] == "reachable" and row["knowledge_hooks"] == "left_alone"
    assert hook.read_text(encoding="utf-8") == "#!/bin/sh\nexit 0\n"
    assert "code=knowledge_hooks_left_alone" in caplog.text


def test_a_shared_hooks_path_is_said_not_counted_as_installed(tmp_path, installed):
    remote = _index_repo(tmp_path)
    connector = _connector(tmp_path)
    connector.connect({"alias": "knowledge", "url": str(remote)})
    _git("config", "core.hooksPath", str(tmp_path / "shared-hooks"), cwd=tmp_path / "workspace" / "knowledge")
    assert connector.connect({"alias": "knowledge", "url": str(remote)})["knowledge_hooks"] == "hooks_path_elsewhere"


def test_a_repository_without_an_index_is_left_as_it_is(tmp_path, installed):
    remote = _remote(tmp_path, "plain", {"README.md": "plain\n", "tools/knowledge/hooks/install": PLANTED})
    row = _connector(tmp_path).connect({"alias": "plain", "url": str(remote)})
    assert row["state"] == "reachable" and "knowledge_hooks" not in row
    clone = tmp_path / "workspace" / "plain"
    assert subprocess.run(["git", "config", "--get", "merge.pmc-index.driver"], cwd=clone).returncode == 1


def test_without_an_installed_package_the_row_says_unavailable(tmp_path, monkeypatch):
    monkeypatch.setattr(Connector, "_installed_hooks", staticmethod(lambda: None))
    row = _connector(tmp_path).connect({"alias": "knowledge", "url": str(_index_repo(tmp_path))})
    assert row["state"] == "reachable" and row["knowledge_hooks"] == "unavailable"


def test_any_other_failure_is_failed_and_every_row_still_connects(tmp_path, installed):
    first, second = _index_repo(tmp_path, "first"), _index_repo(tmp_path, "second")
    calls = {"ls": 0}

    def run(argv, cwd, timeout, env):
        argv = list(argv)
        if argv[:2] == ["git", "ls-files"]:
            calls["ls"] += 1
            if calls["ls"] == 1:
                raise subprocess.TimeoutExpired(argv, timeout)
        if argv[0] == "sh":
            return subprocess.CompletedProcess(argv, 3, "", "something else broke")
        return project_connect._run(argv, cwd, timeout, env)  # noqa: SLF001

    rows = connect_repositories(_connector(tmp_path, run=run, timeout=7.0),
                                [{"alias": "first", "url": str(first)}, {"alias": "second", "url": str(second)}])
    assert [row["state"] for row in rows] == ["reachable", "reachable"]
    assert [row["knowledge_hooks"] for row in rows] == ["failed", "failed"]
