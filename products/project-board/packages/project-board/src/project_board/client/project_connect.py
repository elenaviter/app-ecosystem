"""Connect this machine to a project's repositories (W304 finding 19).

``pb worker connect-project`` is what an agent runs for Part 2 of connecting a
machine: once the operator has added it to a project, it sets up every
repository on the project card in ``<workspace>/<alias>``, one state each:

- ``reachable``: this machine reaches it, and it is cloned, or fetched and
  fast-forwarded, as project-workspace.md step 2 says. An existing clone is
  never switched to another branch (W1274): one on a work branch, or detached,
  is only fetched (``action: fetched``, ``left_on`` naming where it stays);
  only a clone already on the default branch is fast-forwarded;
- ``needs_github_grant``: a GitHub repository this project's GitHub key does
  not serve yet (W1098: no deploy key, SSH route or machine credential stands
  in for it). Nothing is cloned; the reason names the grant to give and the
  key's own answer. An existing SSH clone is reported the same way and never
  used for push;
- ``unreachable``: not reachable and not on GitHub (a local path that is not
  on this machine reads "local to another machine"), with the reason;
- ``left_unchanged``: reachable, but the folder holds another repository,
  uncommitted work or a history that does not fast-forward. Nothing is forced.

An existing clone whose GitHub helper is one pb wrote for another session is
pointed at this session first, whatever the rest of the run does with it
(``helper_repointed`` on its row); a helper the person set is never touched.

A reachable repository that keeps a PM Center knowledge index also gets PM
Center's git hooks (``knowledge_hooks`` on its row): the index merge driver, the
commit hook that carries the index, and the hooks that refresh it after a pull
or a rebase. Only the installed pm-center package's installer runs, never a
script from the repository being connected.

Each row also says whether this agent can open pull requests there
(``pull_requests``, W304 finding 23): ``ready`` when gh is signed in with
write access, ``missing`` with the reason, ``not_applicable`` for a local or
non-GitHub repository. It never blocks the clone: without gh the
coordinator opens the pull requests.

GitHub repositories are cloned and fetched over HTTPS with the owner's GitHub
key only (W371, W416, W1098). Old deploy keys and ``github-<alias>`` SSH blocks
on the machine are left as they are and never used; revoking them stays in
add-a-worker-host step 7.

Every call takes list arguments, no shell, a timeout, and never waits on a
prompt. Clone and fetch move a whole repository, so they get their own limit
(``TRANSFER_TIMEOUT_SECONDS``), far above the short one for status checks: on
2026-09-28 a first clone of a large repository was cut off at 15 s and left
half checked out, with an empty index and a leftover index.lock. A git that
runs out of time is killed with every process it started; a clone cut off or
failed removes its partial folder, and an update leaves no lock of its own,
so the next run starts clean.
"""

from __future__ import annotations

import logging

import os
import re
import shutil
import signal
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from .github_key import GITHUB_HOST, SSH_SCHEMES, _github_host, clone_config
from .github_refusal import WORDED_CODES, refusal_sentence
from .workspace_report import comparable_url

# The start of the helper line pb writes in a clone (github_key.helper_command); any other helper is the person's.
PB_HELPER_PREFIX = "!pb worker git-credential "  # plain characters only: also a git value pattern

CONNECT_STATES = ("reachable", "needs_github_grant", "unreachable", "left_unchanged")
# W1098 (the operator, 2 Dec 2026 ~23:07Z, on the deploy-key fallback: "ohh yes remove that backdoor"): a GitHub
# repository is reached only with the owner's GitHub key for this project, over HTTPS. Without it nothing is
# cloned or fetched over SSH; the row names the grant to give.
NEEDS_GRANT_REASON = "needs this project's GitHub grant"
LOGGER = logging.getLogger(__name__)


def grant_step(project_ref: str, key_reason: str) -> str:
    """The person's next action when this project's GitHub key does not answer (W1098), with the key's own reason."""

    project = project_ref or "this project"
    why = f" (the key answered: {key_reason})" if key_reason else ""
    return (
        f"This project's GitHub key is not available{why}. In Connection Hub, tick Use GitHub "
        f"(project.github.use) on this agent's Card for {project} and on the project's Control Card; the owner "
        "connects GitHub on My Card and sets a commit email there. Then run `pb worker connect-project` again. "
        "Nothing is cloned or pushed over SSH or with this machine's deploy key."
    )


# A repository whose URL is a path that is not on this machine (a local-only
# project, whose repository lives on the operator's computer).
LOCAL_ELSEWHERE_REASON = "local to another machine"
PULL_REQUEST_FALLBACK = (
    "Ask the operator to sign in gh as add-a-worker-host step 7 says; until then, push your branch "
    "and ask the coordinator to open the pull request, with the branch, base and title."
)
WRITE_PERMISSIONS = frozenset({"WRITE", "MAINTAIN", "ADMIN"})

Runner = Callable[[Sequence[str], "Path | None", float, "Mapping[str, str] | None"], "subprocess.CompletedProcess[str]"]


# A first clone of a large repository takes minutes; status checks stay short.
TRANSFER_TIMEOUT_SECONDS = 1800.0


def _run(
    argv: Sequence[str], cwd: Path | None, timeout: float, env: Mapping[str, str] | None = None
) -> "subprocess.CompletedProcess[str]":
    """One command with a limit; past it, the command and everything it started are killed.

    git clone runs helpers (remote-https, index-pack) that outlive a killed
    parent and keep writing, so the whole process group goes.
    """

    process = subprocess.Popen(
        list(argv),
        cwd=str(cwd) if cwd else None,
        env=dict(env) if env is not None else None,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        stdout, stderr = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            process.kill()
        process.communicate()
        raise
    return subprocess.CompletedProcess(list(argv), process.returncode, stdout, stderr)


_SCP_FORM = re.compile(r"^(?:[\w.-]+@)?([^:/\s@]+):(?!//)(.+)$")
_URL_FORM = re.compile(r"^([a-z+]+)://(?:[^/]*@)?([^/:@]+)(?::\d+)?/(.+)$", re.IGNORECASE)


def local_path(url: str) -> str:
    """The path of a local repository URL (a path or file://), or empty for a remote one."""

    text = str(url or "").strip()
    match = _URL_FORM.match(text)
    if match:
        return "/" + match.group(3).lstrip("/") if match.group(1).lower() == "file" else ""
    if text.startswith("file://"):
        return text[len("file://"):]
    return "" if _SCP_FORM.match(text) else text


def github_repository(url: str) -> str:
    """``owner/name`` of a github.com URL, as the card spells it; empty for any other remote.

    W1098 review: the old ``github-<alias>`` SSH alias names a GitHub repository too (as in
    ``github_key.repository_name``), so such a card row is gated on the key and cloned over HTTPS, never
    through the alias's deploy key.
    """

    text = str(url or "").strip()
    match = _URL_FORM.match(text) or _SCP_FORM.match(text)
    if not match:
        return ""
    host, path = (match.group(2), match.group(3)) if match.re is _URL_FORM else (match.group(1), match.group(2))
    # Review of #1047: the `github-<alias>` host is an SSH alias only (scp form or ssh://), as in
    # ``github_key.repository_name``; any other scheme must name github.com itself.
    ssh = match.re is _SCP_FORM or match.group(1).lower() in SSH_SCHEMES
    if not (_github_host(host) if ssh else host.lower() == GITHUB_HOST):
        return ""
    path = path.strip("/")
    if path.endswith(".git"):
        path = path[: -len(".git")]
    return path if path.count("/") == 1 else ""


@dataclass(frozen=True)
class Machine:
    """What the keys are named by and where they live: the host id, and this Linux user's SSH folder."""

    host_id: str
    ssh_dir: Path

    @property
    def ssh_config(self) -> Path:
        return self.ssh_dir / "config"



class Connector:
    """One connect run: the machine, the workspace, and the runner every command goes through."""

    def __init__(
        self,
        machine: Machine,
        workspace: Path,
        *,
        timeout: float = 15.0,
        transfer_timeout: float = TRANSFER_TIMEOUT_SECONDS,
        run: Runner | None = None,
        github_key: Callable[[str], Any] | None = None,
        helper: str = "",
        alias_name: str = "",
        project_ref: str = "",
        owner: str = "",
    ) -> None:
        self.machine = machine
        self.workspace = workspace
        self.timeout = timeout
        self.transfer_timeout = max(float(transfer_timeout), float(timeout))
        self.run = run or _run
        # gh auth status, asked once per run: "" when signed in, else why not.
        self._gh_signed_in: str | None = None
        # W371: the owner's GitHub key. github_key(repo) returns a token or
        # raises GitHubKeyRefused; helper is this session's credential-helper
        # line. Asked once per repository per run; the token is never kept.
        self.github_key = github_key
        self.helper = helper
        self.alias_name = alias_name
        self._key_state: dict[str, str] = {}
        self._key_codes: dict[str, str] = {}
        self.commit_email = ""
        # W762: the Card's GitHub account, stamped with the project in each clone.
        self.account = ""
        self.project_ref = project_ref
        # W1393: the agent owner's name as the board knows it, so a refusal says whose GitHub is missing.
        self.owner = owner

    # -- the GitHub key (W371) -------------------------------------------

    def key_state(self, repo: str) -> str:
        """"ready" when the owner's GitHub key serves this repository, else why not."""

        if not repo:
            return ""
        if repo not in self._key_state:
            if self.github_key is None or not self.helper:
                self._key_state[repo] = "no GitHub key on this pb"
            else:
                try:
                    token = self.github_key(repo)
                except Exception as exc:  # noqa: BLE001 - GitHubKeyRefused and transport failures alike
                    self._key_state[repo] = str(getattr(exc, "message", "") or exc)
                    self._key_codes[repo] = str(getattr(exc, "code", "") or type(exc).__name__)
                else:
                    self._key_state[repo] = "ready"
                    self.commit_email = self.commit_email or str(getattr(token, "commit_email", "") or "")
                    self.account = self.account or str(getattr(token, "login", "") or "")
        return self._key_state[repo]

    def _key_config(self, folder: Path) -> None:
        for step in clone_config(
            self.helper,
            name=self.alias_name,
            email=self.commit_email,
            account=self.account,
            project_ref=self.project_ref,
        ):
            self._git(step, folder)

    def _repoint_helper(self, folder: Path) -> bool:
        """W1274: a clone whose GitHub helper names another session of pb names this one; True when it changed.

        Only a helper pb wrote (``!pb worker git-credential ...``) is replaced, and only the helper lines: a clone set
        up by hand keeps its own. It runs before any other step, so a clone the rest of the run leaves alone (a key
        not ready yet, an origin that differs) still stops asking an ended session.
        """

        if not self.helper:
            return False
        key = "credential.https://github.com.helper"
        found = self._git(["config", "--local", "--get-all", key], folder)
        if found.returncode != 0:
            return False
        values = found.stdout.splitlines()
        ours = [value for value in values if value.startswith(PB_HELPER_PREFIX)]
        if not ours or ours == [self.helper]:
            return False
        # Only pb's own lines are replaced (a value pattern): the empty reset line and any helper the person added
        # beside pb's stay as they are.
        self._git(["config", "--local", "--replace-all", key, self.helper, "^" + PB_HELPER_PREFIX], folder)
        LOGGER.info("connect-project step=connect_project code=helper_repointed alias=%s project=%s",
                    folder.name, self.project_ref or "-")
        return True

    def _key_flags(self) -> list[str]:
        return [
            "-c", "credential.https://github.com.helper=",
            "-c", f"credential.https://github.com.helper={self.helper}",
            "-c", "credential.https://github.com.useHttpPath=true",
        ]

    # -- ssh -------------------------------------------------------------

    def _ssh_env(self, through_alias: bool) -> dict[str, str]:
        env = dict(os.environ)
        env["GIT_TERMINAL_PROMPT"] = "0"
        ssh = str(env.get("GIT_SSH_COMMAND") or "ssh").strip()
        # A github-<alias> URL is resolved by this SSH folder's config.
        if through_alias and "-F" not in ssh.split():
            ssh = f"{ssh} -F {self.machine.ssh_config}"
        if "BatchMode" not in ssh:
            ssh = f"{ssh} -o BatchMode=yes"
        # Never a terminal: a config that requests one prints "Pseudo-terminal
        # will not be allocated" for every repository (W304 finding 21).
        if "-T" not in ssh.split():
            ssh = f"{ssh} -T"
        env["GIT_SSH_COMMAND"] = ssh
        return env

    def _resolve(self, alias: str) -> tuple[str, list[str]]:
        """What ``github-<alias>`` resolves to in this SSH config: (hostname, identity files)."""

        name = f"github-{alias}"
        if not self.machine.ssh_config.is_file():
            return name, []
        try:
            result = self.run(["ssh", "-F", str(self.machine.ssh_config), "-G", "--", name], None, 5.0, None)
        except (OSError, subprocess.TimeoutExpired):
            return name, []
        host, files = name, []
        for line in result.stdout.splitlines() if result.returncode == 0 else []:
            key, _, value = line.strip().partition(" ")
            if key.lower() == "hostname" and host == name:
                host = value.strip()
            elif key.lower() == "identityfile":
                files.append(value.strip())
        return host, files

    def _canon(self, path: str) -> str:
        """One spelling of a path: ~/, $HOME/ and ${HOME}/ expanded, its folder resolved (ssh -G prints them unexpanded)."""

        home = str(Path.home())
        for prefix in ("~/", "$HOME/", "${HOME}/"):
            if path.startswith(prefix):
                path = f"{home}/{path[len(prefix):]}"
                break
        candidate = Path(path)
        try:
            return str(candidate.parent.resolve() / candidate.name)
        except OSError:
            return path

    # -- git -------------------------------------------------------------

    def _git(
        self, args: Sequence[str], cwd: Path, *, through_alias: bool = False, transfer: bool = False
    ) -> "subprocess.CompletedProcess[str]":
        limit = self.transfer_timeout if transfer else self.timeout
        return self.run(["git", *args], cwd, limit, self._ssh_env(through_alias))

    def _answers(self, url: str, *, through_alias: bool) -> bool:
        try:
            return self._git(["ls-remote", "--exit-code", url, "HEAD"], self.workspace, through_alias=through_alias).returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            return False

    def pull_requests(self, url: str) -> dict[str, str]:
        """Whether gh can open a pull request on this repository for this Linux user."""

        repo = github_repository(url)
        if not repo:
            return {"state": "not_applicable", "reason": ""}
        if self.key_state(repo) == "ready":
            # The owner's key opens pull requests through `pb worker gh` (W371).
            return {"state": "ready", "reason": "", "via": "pb worker gh"}
        if self._gh_signed_in is None:
            try:
                status = self.run(["gh", "auth", "status"], None, self.timeout, None)
                self._gh_signed_in = "" if status.returncode == 0 else "gh is not signed in on this machine"
            except FileNotFoundError:
                self._gh_signed_in = "gh is not installed on this machine"
            except (OSError, subprocess.TimeoutExpired):
                self._gh_signed_in = "gh did not answer"
        if self._gh_signed_in:
            return {"state": "missing", "reason": self._gh_signed_in}
        try:
            viewed = self.run(
                ["gh", "repo", "view", repo, "--json", "viewerPermission", "-q", ".viewerPermission"],
                None,
                self.timeout,
                None,
            )
        except (OSError, subprocess.TimeoutExpired):
            return {"state": "missing", "reason": "gh did not answer"}
        permission = viewed.stdout.strip().upper() if viewed.returncode == 0 else ""
        if permission in WRITE_PERMISSIONS:
            return {"state": "ready", "reason": ""}
        return {
            "state": "missing",
            "reason": f"the GitHub account gh is signed in with has {permission or 'no'} access to {repo}, not write",
        }

    # -- one repository ----------------------------------------------------

    def connect(self, repository: Mapping[str, Any]) -> dict[str, Any]:
        alias = str(repository.get("alias") or "").strip()
        url = str(repository.get("url") or "").strip()
        branch = str(repository.get("branch") or "").strip()
        folder = self.workspace / alias
        repo = github_repository(url)

        def row(state: str, reason: str = "", **extra: Any) -> dict[str, Any]:
            return {"alias": alias, "url": url, "state": state, "reason": reason, **extra}

        path = local_path(url)
        if path and not Path(path).expanduser().exists():
            return row(
                "unreachable",
                f"{LOCAL_ELSEWHERE_REASON}: {path} is not on this machine.",
                report_reason=LOCAL_ELSEWHERE_REASON,
            )

        def resolve(host: str) -> str:
            return self._resolve(host[len("github-"):])[0] if host == f"github-{alias}" else host

        exists = (folder / ".git").exists()
        if folder.exists() and not exists:
            return row("left_unchanged", f"{folder} exists and is not a git checkout.")
        if exists:
            repointed = self._repoint_helper(folder)
            if repointed:
                row = _with(row, helper_repointed=True)
        key = self.key_state(repo)
        if key:
            row = _with(row, github_key=key)
        if repo and key != "ready":
            # W1098: no deploy key, SSH route or machine credential stands in for the project's GitHub grant.
            extra: dict[str, Any] = {}
            if exists:
                found = self._git(["remote", "get-url", "origin"], folder)
                origin_url = found.stdout.strip() if found.returncode == 0 else ""
                if origin_url and not origin_url.startswith("https://"):
                    extra["origin"] = "ssh_not_used"
            key_code = self._key_codes.get(repo, "") or ("no_github_key" if key else "")
            # The operator's 20:46Z rule: codes and ids only, never the key's free text.
            LOGGER.warning("connect-project refused step=connect_project code=needs_github_grant key_code=%s alias=%s "
                           "repository=%s project=%s", key_code or "-", alias, repo, self.project_ref or "-")
            if key_code in WORDED_CODES:
                # W1393 (the operator, 11 Dec: "yes and please fix this"): who owns the agent, what is missing and
                # the one place to fix it; the board shows the same sentence, and the code stays in github_key_code.
                sentence = refusal_sentence(key_code, self.owner, key)
                return row("needs_github_grant", f"{sentence} Then run `pb worker connect-project` again.",
                           report_reason=sentence, github_key_code=key_code, **extra)
            return row("needs_github_grant", grant_step(self.project_ref, key), report_reason=NEEDS_GRANT_REASON,
                       github_key_code=key_code, **extra)
        if key == "ready" and not exists:
            # W371: a new clone goes over HTTPS with the owner's GitHub key.
            https_url = f"https://github.com/{repo}.git"
            result = self._clone_or_update(
                folder,
                https_url,
                branch,
                exists=False,
                through_alias=False,
                row=row,
                flags=self._key_flags(),
                after_clone=self._key_config,
            )
            return {**result, "route": "github_key"} if result.get("state") == "reachable" else result
        origin = ""
        if exists:
            found = self._git(["remote", "get-url", "origin"], folder)
            origin = found.stdout.strip() if found.returncode == 0 else ""
            if comparable_url(origin, resolve_host=resolve) != comparable_url(url, resolve_host=resolve):
                return row("left_unchanged", f"{folder} has origin {origin or 'none'}, the project lists {url}.")
            source = origin
            if key == "ready":
                # W371 review: the helper answers https://github.com only, so an
                # SSH origin kept pushing with the deploy key. With the owner's key
                # ready, origin (fetch and push) goes over HTTPS (W1098: never SSH).
                return self._update_over_key(folder, origin, repo, branch, row)
        else:
            # W1098: only a repository that is not on GitHub reaches here (a GitHub one needs the key, above).
            source = url
        through_alias = False
        if not self._answers(source, through_alias=through_alias):
            return row("unreachable", "The remote did not answer and is not on GitHub: ask the operator for access.")
        return self._clone_or_update(folder, source, branch, exists=exists, through_alias=through_alias, row=row)

    def _update_over_key(
        self, folder: Path, origin: str, repo: str, branch: str, row: Callable[..., dict[str, Any]]
    ) -> dict[str, Any]:
        """An existing clone, moved to the owner's key: helper, HTTPS origin, then fetched as usual."""

        https_url = f"https://github.com/{repo}.git"
        self._key_config(folder)
        switched = origin != https_url
        if switched:
            # W1098: no SSH route is kept aside; pushes go over HTTPS with the key only.
            self._git(["remote", "set-url", "origin", https_url], folder)
        # An old deploy-key remote left by an earlier pb is removed, so no plain `git push` can use it.
        removed_deploykey = self._git(["remote", "remove", "deploykey"], folder).returncode == 0
        # A push URL of its own would keep pushes on the old route.
        self._git(["config", "--unset-all", "remote.origin.pushurl"], folder)
        result = self._clone_or_update(folder, https_url, branch, exists=True, through_alias=False, row=row)
        if result.get("state") == "reachable":
            result = {**result, "route": "github_key"}
        if removed_deploykey:
            result = {**result, "deploykey_removed": True}
        return {**result, "origin_switched": "ssh_to_https"} if switched else result

    def _clone_or_update(
        self,
        folder: Path,
        source: str,
        branch: str,
        *,
        exists: bool,
        through_alias: bool,
        row: Callable[..., dict[str, Any]],
        flags: Sequence[str] = (),
        after_clone: Callable[[Path], None] | None = None,
    ) -> dict[str, Any]:
        lock = folder / ".git" / "index.lock"
        # A lock that was there before this run belongs to someone else; one
        # this run's killed git leaves behind is removed.
        lock_was_there = lock.exists()
        cloning = False
        try:
            if exists:
                dirty = self._git(["status", "--porcelain"], folder)
                if dirty.returncode != 0 or dirty.stdout.strip():
                    current = self._git(["branch", "--show-current"], folder).stdout.strip()
                    return row("left_unchanged", f"uncommitted changes on {current or 'a detached head'}; not updated.")
                fetched = self._git(["fetch", "--prune", "origin"], folder, through_alias=through_alias, transfer=True)
                if fetched.returncode != 0:
                    return row("unreachable", f"git fetch failed (exit {fetched.returncode}).")
                action = "updated"
            else:
                cloning = True
                cloned = self._git(
                    [*flags, "clone", "--quiet", source, str(folder)],
                    self.workspace,
                    through_alias=through_alias,
                    transfer=True,
                )
                if cloned.returncode != 0:
                    removed = self._remove_partial_clone(folder)
                    return row("unreachable", f"git clone failed (exit {cloned.returncode}).{removed}")
                cloning = False
                if after_clone is not None:
                    after_clone(folder)
                action = "cloned"
            if not branch:
                self._git(["remote", "set-head", "origin", "--auto"], folder, through_alias=through_alias)
                head = self._git(["symbolic-ref", "--short", "refs/remotes/origin/HEAD"], folder).stdout.strip()
                branch = head[len("origin/"):] if head.startswith("origin/") else head
            if not branch:
                return row("left_unchanged", "the remote names no default branch.", action=action)
            if exists:
                # W1274: an existing clone is the agent's own working copy. It is never switched to another branch
                # (8 Dec 2026: every clone was checked out to a local main 795 commits behind, and the project files
                # went missing). Fetched above; fast-forwarded only when it is already on the branch.
                current = self._git(["branch", "--show-current"], folder).stdout.strip()
                if current != branch:
                    _log_left_on_branch(folder, current, branch)
                    return row(
                        "reachable",
                        "",
                        action="fetched",
                        branch=current,
                        left_on=current or "detached",
                    )
                steps = [["merge", "--ff-only", "--quiet", f"origin/{branch}"]]
            else:
                steps = [["checkout", "--quiet", branch], ["merge", "--ff-only", "--quiet", f"origin/{branch}"]]
            for step in steps:
                if self._git(step, folder).returncode != 0:
                    return row(
                        "left_unchanged",
                        f"git {step[0]} of {branch} failed; never forced. Tell the coordinator.",
                        action=action,
                        branch=branch,
                    )
        except (OSError, subprocess.TimeoutExpired) as exc:
            limit = getattr(exc, "timeout", None) or (self.transfer_timeout if cloning else self.timeout)
            if cloning:
                removed = self._remove_partial_clone(folder)
                return row("unreachable", f"git clone did not finish within {int(limit)}s.{removed}")
            if not lock_was_there and lock.exists():
                lock.unlink(missing_ok=True)
            return row("unreachable", f"git did not answer within {int(limit)}s; nothing was left locked. Run again.")
        hooks = self._knowledge_hooks(folder)
        return row("reachable", "", action=action, branch=branch, **({"knowledge_hooks": hooks} if hooks else {}))

    def _knowledge_hooks(self, folder: Path) -> str:
        """Install PM Center's git hooks in a clone that keeps a knowledge index; "" for any other repository.

        The index merge driver's gaps (8 Dec 2026, the coordinator's go for (c)): the driver and the hooks were in a
        clone only where someone ran the installer, so an agent's fresh clone stopped on the index at every merge and
        kept a stale index after every pull.

        Only the installed pm-center package's installer runs, never a script from the repository being connected:
        whoever can push to a listed repository must not get code run on every agent machine (claude-test's review of
        #1352). It runs with a stripped environment and the connector's short limit. The states, each logged with its
        code: ``installed``; ``present`` (PM Center's hooks from another copy of the package are already there and are
        kept); ``left_alone`` (a hook of the repository's own is kept); ``hooks_path_elsewhere`` (git runs hooks from
        ``core.hooksPath``, so these would never run); ``unavailable`` (no installed package); ``failed``. The connect
        row never fails for it."""

        try:
            tracked = self._git(["ls-files", "--", "*/data/index/manifest.json", "data/index/manifest.json"], folder)
            if tracked.returncode != 0 or not tracked.stdout.strip():
                return ""
            installer = self._installed_hooks()
            if installer is None or installer.is_symlink() or not installer.is_file():
                _log_hooks("unavailable", "knowledge_hooks_installer_missing", folder)
                return "unavailable"
            hooks_dir = self._git(["rev-parse", "--path-format=absolute", "--git-common-dir"], folder).stdout.strip()
            pre_commit = Path(hooks_dir) / "hooks" / "pre-commit" if hooks_dir else None
            if pre_commit is not None and pre_commit.is_file():
                body = pre_commit.read_text(encoding="utf-8", errors="replace")
                package = str(installer.parent.parent.parent)
                if HOOK_MARK in body and package not in body and not any(
                    missing_pm_center_hook_target(pre_commit.parent / name) is not None
                    for name in PM_CENTER_HOOK_NAMES
                ):
                    return "present"
            done = self.run(["sh", str(installer)], folder, self.timeout, _hook_env())
            if done.returncode != 0:
                if "left alone" in (done.stderr or ""):
                    _log_hooks("left_alone", "knowledge_hooks_left_alone", folder)
                    return "left_alone"
                _log_hooks("failed", "knowledge_hooks_install_failed", folder, exit=done.returncode)
                return "failed"
            shared = self._git(["config", "--get", "core.hooksPath"], folder).stdout.strip()
            if shared:
                _log_hooks("hooks_path_elsewhere", "knowledge_hooks_path_elsewhere", folder)
                return "hooks_path_elsewhere"
            return "installed"
        except (OSError, subprocess.TimeoutExpired) as exc:
            _log_hooks("failed", "knowledge_hooks_install_failed", folder, error=type(exc).__name__)
            return "failed"

    @staticmethod
    def _installed_hooks() -> Path | None:
        """The installed pm-center package's hook installer, or None. Never a file of a connected repository."""

        try:
            import pm_center

            return Path(pm_center.paths()["package_root"]) / "knowledge" / "hooks" / "install"
        except Exception:  # noqa: BLE001 - no pm-center here: the row says unavailable
            return None

    def _remove_partial_clone(self, folder: Path) -> str:
        """A clone that did not finish leaves nothing behind, so the next run clones afresh."""

        try:
            inside = folder.resolve().is_relative_to(self.workspace.resolve()) and folder.resolve() != self.workspace.resolve()
        except OSError:
            inside = False
        if not inside or not folder.exists():
            return ""
        shutil.rmtree(folder, ignore_errors=True)
        return " The partial folder was removed; run again." if not folder.exists() else f" Remove {folder} by hand before running again."


# The line PM Center's installer writes into each hook it installs (knowledge/hooks/install, MARK).
HOOK_MARK = "# PM Center knowledge pre-commit hook"


PM_CENTER_HOOK_NAMES = ("pre-commit", "post-merge", "post-rewrite")


def missing_pm_center_hook_target(hook: Path) -> Path | None:
    """Return a missing absolute target for a recognized PM Center wrapper."""
    import re

    try:
        if not hook.is_file():
            return None
        body = hook.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return None
    if not any(line.startswith(HOOK_MARK) for line in body.splitlines()):
        return None
    match = re.search(r'^exec (?:sh )?"([^"\n]+/knowledge/hooks/(?:pre-commit|post-pull))"(?: "\$@")?$', body, re.M)
    if match is None:
        return None
    target = Path(match.group(1))
    return target if target.is_absolute() and not target.is_file() else None


def _hook_env() -> dict[str, str]:
    """The installer's environment: no credential route, no SSH command, no git overrides; never a prompt."""

    keep = {key: os.environ[key] for key in ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR") if key in os.environ}
    return {**keep, "GIT_TERMINAL_PROMPT": "0"}


def _log_left_on_branch(folder: Path, current: str, branch: str) -> None:
    LOGGER.info(
        "connect-project step=connect_project code=left_on_branch alias=%s on=%s default=%s",
        folder.name, current or "detached", branch,
    )


def _log_hooks(outcome: str, code: str, folder: Path, **fields: Any) -> None:
    extra = "".join(f" {key}={value}" for key, value in fields.items())
    LOGGER.warning("Problem Board connect outcome=%s code=%s step=knowledge_hooks repository=%s%s",
                   outcome, code, folder.name, extra)


def _with(row: Callable[..., dict[str, Any]], **fixed: Any) -> Callable[..., dict[str, Any]]:
    def build(state: str, reason: str = "", **extra: Any) -> dict[str, Any]:
        return row(state, reason, **fixed, **extra)

    return build


def connect_repositories(connector: Connector, repositories: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    rows = []
    for repository in repositories:
        if not (str(repository.get("alias") or "").strip() and str(repository.get("url") or "").strip()):
            continue
        row = connector.connect(repository)
        row["pull_requests"] = connector.pull_requests(str(repository.get("url") or ""))
        rows.append(row)
    return rows


def next_step(rows: Sequence[Mapping[str, Any]], *, project_folder: str = "") -> str:
    """What the agent says and does next, from the states.

    W1179: a project with no repository has nothing to clone; its folder on this machine, when its knowledge is kept
    here, is where its files are."""

    if not rows:
        return "This project has no repository to clone." + (
            f" Its folder on this machine is {project_folder}." if project_folder else "")
    states = {str(row.get("state") or "") for row in rows}
    parts = []
    if "needs_github_grant" in states:
        parts.append(
            "Show the person each repository's grant step (its reason): this project's GitHub key is not "
            "granted, so nothing was cloned. When they say it is granted, run `pb worker connect-project` again."
        )
    if states & {"unreachable", "left_unchanged"}:
        parts.append("Tell the operator each repository that is unreachable or left unchanged, with its reason.")
    if not parts:
        parts.append("Every repository is reachable; the board shows it after the relay's next heartbeat.")
    if any((row.get("pull_requests") or {}).get("state") == "missing" for row in rows):
        parts.append(PULL_REQUEST_FALLBACK)
    return " ".join(parts)


__all__ = [
    "CONNECT_STATES",
    "Connector",
    "Machine",
    "LOCAL_ELSEWHERE_REASON",
    "NEEDS_GRANT_REASON",
    "PULL_REQUEST_FALLBACK",
    "connect_repositories",
    "github_repository",
    "local_path",
    "next_step",
]
