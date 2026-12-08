"""The index merge driver's gaps (8 Dec 2026, the coordinator's go for (c)): each agent clone gets PM Center's hooks.

The driver and the hooks lived only in clones where someone had run ``knowledge/hooks/install``, so an agent's fresh
clone stopped on the index at every merge and kept a stale index after every pull. ``pb worker connect-project`` now
runs the installer in each reachable repository that keeps a knowledge index: the repository's own copy of the
package when it holds one, else the installed pm-center package's. Any other repository is left as it is, and the
connect row never fails for the hooks.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from project_board.client import project_connect
from project_board.client.project_connect import Connector, Machine

pytestmark = pytest.mark.skipif(not shutil.which("git"), reason="needs git")

INSTALLER = """#!/bin/sh
# a stand-in for PM Center's installer: what the real one registers, and a foreign hook left alone
if [ -e "$(git rev-parse --git-common-dir)/hooks/pre-commit" ] && ! grep -q PMC "$(git rev-parse --git-common-dir)/hooks/pre-commit"; then
  echo "PM Center: pre-commit already exists and is not PM Center's; left alone." >&2
  exit 1
fi
git config merge.pmc-index.driver true
printf '#!/bin/sh\\n# PMC\\n' > "$(git rev-parse --git-common-dir)/hooks/pre-commit"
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


def _connector(tmp_path: Path) -> Connector:
    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)
    return Connector(Machine(host_id="host-two", ssh_dir=tmp_path / "ssh"), workspace)


def test_a_clone_that_keeps_an_index_gets_its_own_packages_hooks(tmp_path):
    remote = _remote(tmp_path, "knowledge", {
        "projects/demo/data/index/manifest.json": "{}\n",
        "src/pkg/knowledge/hooks/install": INSTALLER,
    })
    connector = _connector(tmp_path)
    row = connector.connect({"alias": "knowledge", "url": str(remote)})
    assert row["state"] == "reachable" and row["knowledge_hooks"] == "installed"
    clone = tmp_path / "workspace" / "knowledge"
    assert _git("config", "--get", "merge.pmc-index.driver", cwd=clone).strip() == "true"
    again = connector.connect({"alias": "knowledge", "url": str(remote)})
    assert again["action"] == "updated" and again["knowledge_hooks"] == "installed", "every run, idempotent"


def test_a_foreign_hook_is_kept_and_the_row_still_connects(tmp_path, caplog):
    remote = _remote(tmp_path, "knowledge", {
        "projects/demo/data/index/manifest.json": "{}\n",
        "src/pkg/knowledge/hooks/install": INSTALLER,
    })
    connector = _connector(tmp_path)
    connector.connect({"alias": "knowledge", "url": str(remote)})
    hook = tmp_path / "workspace" / "knowledge" / ".git" / "hooks" / "pre-commit"
    hook.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    row = connector.connect({"alias": "knowledge", "url": str(remote)})
    assert row["state"] == "reachable" and row["knowledge_hooks"] == "left_alone"
    assert hook.read_text(encoding="utf-8") == "#!/bin/sh\nexit 0\n"
    assert "code=knowledge_hooks_left_alone" in caplog.text


def test_a_repository_without_an_index_is_left_as_it_is(tmp_path):
    remote = _remote(tmp_path, "plain", {"README.md": "plain\n", "tools/knowledge/hooks/install": INSTALLER})
    row = _connector(tmp_path).connect({"alias": "plain", "url": str(remote)})
    assert row["state"] == "reachable" and "knowledge_hooks" not in row
    clone = tmp_path / "workspace" / "plain"
    assert subprocess.run(["git", "config", "--get", "merge.pmc-index.driver"], cwd=clone).returncode == 1


def test_without_its_own_package_the_installed_one_is_used_or_the_row_says_unavailable(tmp_path, monkeypatch):
    remote = _remote(tmp_path, "project", {"data/index/manifest.json": "{}\n"})
    installed = tmp_path / "pm-center" / "knowledge" / "hooks" / "install"
    installed.parent.mkdir(parents=True)
    installed.write_text(INSTALLER, encoding="utf-8")
    monkeypatch.setattr(Connector, "_installed_hooks", staticmethod(lambda: installed))
    connector = _connector(tmp_path)
    assert connector.connect({"alias": "project", "url": str(remote)})["knowledge_hooks"] == "installed"
    monkeypatch.setattr(Connector, "_installed_hooks", staticmethod(lambda: None))
    assert connector.connect({"alias": "project", "url": str(remote)})["knowledge_hooks"] == "unavailable"


def test_the_hooks_run_through_the_connectors_runner_with_its_limit(tmp_path):
    remote = _remote(tmp_path, "knowledge", {
        "projects/demo/data/index/manifest.json": "{}\n",
        "src/pkg/knowledge/hooks/install": INSTALLER,
    })
    seen = []

    def run(argv, cwd, timeout, env):
        seen.append((list(argv)[:1], timeout))
        if list(argv)[0] == "sh":
            raise subprocess.TimeoutExpired(argv, timeout)
        return project_connect._run(argv, cwd, timeout, env)  # noqa: SLF001

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    connector = Connector(Machine(host_id="host-two", ssh_dir=tmp_path / "ssh"), workspace, run=run, timeout=7.0)
    row = connector.connect({"alias": "knowledge", "url": str(remote)})
    assert row["state"] == "reachable" and row["knowledge_hooks"] == "failed"
    assert (["sh"], 7.0) in seen
