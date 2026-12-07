"""Run, resume and stop a person's agent on this machine from the board (W1177).

The board queues a request on the machine (``machine.agent.request``); the relay reads it in its
``machine.attachments.list`` answer (``agent_requests``), runs it here and reports with ``machine.agent.report``.
The board sends only an action and refs, never argv, a path or a flag. Everything that runs is built on this machine
from its own record (claude-e-main's security conditions, 6 Dec 16:48Z):

1. Resume runs the start line ``pb worker listen`` captured here (``runtime_launch``), the same line the board shows
   on the agent's row; with no captured line it is refused (``work_agent_run_line_not_recorded``).
2. Only the person's own agents: the board checks the clicker owns the machine and granted the agent.
3. Stop ends only a tmux session this relay started for that agent, by its recorded session id (``$N``), after
   checking it still runs the recorded program; never a session found by name. Resume and Run refuse when a session
   of that name exists and never attach to it.
4. A request is checked against this machine's own state: an agent recorded here, its runtime ``claude-code`` or
   ``codex``, its folder inside an approved root, the program ``claude`` or ``codex``.

The agent runs in a detached tmux session with the person's own sign-in on this machine. Run names the account by
its email (W1177 [5]-[7], the operator 6 Dec ~20:44Z: "by giving the actuall account names so to respect the claude
config dir and and ability to run for any of the available on the machine subscription (user enter email)"), and
claude-e-main's conditions for it (6 Dec 20:46Z) hold here:

1. The email never becomes a path: it is shape-checked, then compared with the names of the account folders this
   machine already has (Claude Code: the direct children of ~/.claude-accounts; Codex: the homes its
   ``codex_profile`` records). The chosen folder must still be a direct child of its root and not a link out of it.
2. ``CLAUDE_CONFIG_DIR`` or ``CODEX_HOME`` is set to the found folder's resolved path, never the request's string.
3. Signed in is ``claude auth status`` / ``codex login status`` in that folder (bounded, exit status only), then
   the folder's login must name that email, read only through the client's existing readers (claude_profile's
   ``.claude.json`` account, codex_profile's ID-token claims); only the email claim is kept, and a mismatch never
   names the account the folder is signed in to (claude-e-main, 6 Dec 20:49Z).
4. A malformed and an unknown email read the same (``work_agent_account_not_on_machine``); nothing names the
   machine's other accounts.
5. Logs carry a short hash of the email, never the email.
6. Resume uses the account recorded when the agent started (the run record, or the agent's own Claude profile).

The board sends no credential and the relay passes none.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shlex
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from ..contract.errors import DomainError
from .person_path import merge, person_path, subprocess_env

logger = logging.getLogger(__name__)

REPORT_ACTION = "machine.agent.report"
ACTIONS = ("run", "resume", "stop")
PROGRAMS = {"claude-code": "claude", "codex": "codex"}
# What each runtime is told to end its session with; the session is ended by id only after STOP_SECONDS.
EXIT_INPUT = {"claude-code": "/exit", "codex": "/quit"}
# Run: the new agent's first prompt, fixed here; the join line it reads is in JOIN_FILE in its folder (mode 600).
JOIN_FILE = ".pb-join"
RUN_PROMPT = ("Join the Project Board project you were started for: run `pb connect - < .pb-join`, then delete "
              ".pb-join, then follow the problem-board-worker skill.")
STOP_SECONDS = 20.0
_SESSION_NAME = re.compile(r"[A-Za-z0-9_-]{1,64}\Z")
_SESSION_ID = re.compile(r"\$[0-9]{1,9}\Z")
_REQUEST_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,199}\Z")
_ENV_WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")
# W1177 accounts: the environment variable that selects an account's sign-in folder, and how each runtime says
# whether that folder is signed in (read by exit status only; the output is never kept).
ACCOUNT_ENV = {"claude-code": "CLAUDE_CONFIG_DIR", "codex": "CODEX_HOME"}
SIGNED_IN_ARGS = {"claude-code": ("auth", "status"), "codex": ("login", "status")}
SIGNED_IN_SECONDS = 20
_ACCOUNT_BAD = re.compile(r"[/\\\s\x00-\x1f\x7f]")

Runner = Callable[[Sequence[str]], "subprocess.CompletedProcess[str]"]


def _log(outcome: str, code: str, **fields: Any) -> None:
    extra = "".join(f" {key}={value}" for key, value in fields.items())
    (logger.info if not code else logger.warning)("Problem Board machine agent outcome=%s code=%s%s", outcome,
                                                  code or "-", extra)


def _refuse(code: str, message: str) -> DomainError:
    return DomainError(code, message, status=409)


@dataclass(frozen=True)
class AgentRequest:
    request_id: str
    action: str
    worker_name: str = ""
    kind: str = ""
    project_ref: str = ""
    join_id: str = ""
    account: str = ""
    alias: str = ""


def request_from(raw: Mapping[str, Any]) -> AgentRequest:
    """One ``agent_requests`` entry of the board's answer, or a refusal by code (nothing runs)."""

    request_id = str(raw.get("request_id") or "")
    action = str(raw.get("action") or "")
    if not _REQUEST_ID.match(request_id):
        raise _refuse("work_agent_request_invalid", "The request names no valid id.")
    if action not in ACTIONS:
        raise _refuse("work_agent_request_invalid", "The request's action is run, resume or stop.")
    return AgentRequest(request_id=request_id, action=action, worker_name=str(raw.get("worker_name") or ""),
                        kind=str(raw.get("kind") or ""), project_ref=str(raw.get("project_ref") or ""),
                        join_id=str(raw.get("join_id") or ""), account=str(raw.get("account") or ""),
                        alias=str(raw.get("alias") or ""))


# W1177, the operator (7 Dec 2026 about 00:00Z, relayed by the coordinator): "this wont work. the command to start the
# agent makes the workdir for it named aftre its alas". Run starts a new agent with the very lines the board's
# Set up on a machine prints for a machine reached over SSH (kdcube/applications, the board's
# services/connect_machine.py: CLAUDE_TMUX and _with_profile for Claude Code, the tmux worker start for Codex), with
# ALIAS and ACCOUNT filled. They are copied here word for word; kdcube/applications'
# tests/test_w1177_run_line_equals_setup.py fails when the two differ. Two words are added for Run, and only these:
# the first prompt that tells the agent to join (the join line itself stays in a file), and for Codex the account's
# home (CODEX_HOME), since the dialog has no Codex account to choose.
WORKSPACE = '"$HOME/.kdcube/pb/workspaces/$ALIAS"'
CLAUDE_TMUX = (
    'tmux new-session -d -s "$ALIAS" "mkdir -p ~/.kdcube/pb/workspaces/$ALIAS '
    "'$HOME/.claude-accounts/$ACCOUNT' && cd ~/.kdcube/pb/workspaces/$ALIAS "
    "&& env CLAUDE_CONFIG_DIR='$HOME/.claude-accounts/$ACCOUNT' "
    'claude --add-dir ~/.kdcube --dangerously-skip-permissions --disallowedTools AskUserQuestion; exec $SHELL -l"'
)
KEEP_SHELL = '; exec "$SHELL" -l'
# The name, as in Set up on a machine's ALIAS line and the board's own check: letters, digits, '-' and '@'
# (tmux does not allow '.' and ':' in a session name).
RUN_ALIAS = re.compile(r"[A-Za-z0-9][A-Za-z0-9@-]{0,63}\Z")
# The values the shell lines carry besides ALIAS (claude-e-main's review of #1245): the account folder's name is a
# plain address and the profile name a plain word, so neither can leave the lines' quotes.
_PLAIN_ACCOUNT = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\Z")


def codex_command(workspace: str = WORKSPACE, profile: str = "") -> str:
    """The board's connect_machine._runtime_command for Codex, word for word."""

    board = f"env PB_PROFILE={profile} " if profile else ""
    return f"{board}codex -C {workspace} --sandbox danger-full-access --ask-for-approval never --search"


def with_profile(command: str, profile: str) -> str:
    """The board's connect_machine._with_profile, word for word: a Claude line whose env also sets PB_PROFILE."""

    if not profile:
        return command
    command = command.replace("env CLAUDE_CONFIG_DIR=", f"env PB_PROFILE={profile} CLAUDE_CONFIG_DIR=")
    return command.replace("; exec $SHELL -l", f"; exec env PB_PROFILE={profile} $SHELL -l")


def codex_tmux(profile: str = "") -> str:
    """The board's tmux worker start for Codex (connect_machine._guided_steps, worker_start), word for word."""

    keep = KEEP_SHELL.replace("exec ", f"exec env PB_PROFILE={profile} ") if profile else KEEP_SHELL
    return (f'tmux new-session -d -s "$ALIAS" -c {WORKSPACE} '
            f"{shlex.quote(codex_command(workspace='.', profile=profile) + keep)}")


def _in_double_quotes(text: str) -> str:
    """``text`` as a single-quoted word placed inside CLAUDE_TMUX's double quotes: the outer shell keeps it as is."""

    if "'" in text:
        raise ValueError("a word with a single quote")
    return "'" + re.sub(r'([\\"$`])', r"\\\1", text) + "'"


def run_script(kind: str, *, profile: str = "", codex_home: str = "") -> str:
    """The shell lines Run starts the agent with: the board's, plus the first prompt (and Codex's account home)."""

    if kind == "claude-code":
        line = with_profile(CLAUDE_TMUX, profile)
        flags = "--disallowedTools AskUserQuestion"
        return line.replace(f"{flags};", f"{flags} {_in_double_quotes(RUN_PROMPT)};", 1)
    if kind == "codex":
        keep = KEEP_SHELL.replace("exec ", f"exec env PB_PROFILE={profile} ") if profile else KEEP_SHELL
        inner = codex_command(workspace=".", profile=profile)
        if codex_home:
            home = f"CODEX_HOME={shlex.quote(codex_home)}"
            inner = (inner.replace("env ", f"env {home} ", 1) if inner.startswith("env ") else f"env {home} {inner}")
        inner = f"{inner} {shlex.quote(RUN_PROMPT)}{keep}"
        return f"mkdir -p {WORKSPACE} && tmux new-session -d -s \"$ALIAS\" -c {WORKSPACE} {shlex.quote(inner)}"
    raise ValueError(kind)


def program_of(argv: Sequence[str]) -> tuple[int, str]:
    """(index, name) of the program a line runs: after a leading ``env`` and its NAME=VALUE words."""

    index = 0
    if list(argv[:1]) == ["env"]:   # a tuple line (the host config) as well as a list
        index = 1
        while index < len(argv) and _ENV_WORD.match(argv[index]):
            index += 1
    return (index, os.path.basename(argv[index])) if index < len(argv) else (index, "")


class Tmux:
    """The tmux calls the runner makes; each argv is fixed here, never taken from the board."""

    def __init__(self, run: Runner | None = None) -> None:
        # W1177: tmux, and the server it may start, run with the person's PATH (person_path), never the bare one a
        # launchd or systemd relay has.
        self._run = run or (lambda argv: subprocess.run(list(argv), capture_output=True, text=True, timeout=15,
                                                         check=False, env=subprocess_env()))

    def available(self) -> bool:
        try:
            return self._run(["tmux", "-V"]).returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False

    def has_session(self, target: str) -> bool:
        # "=name" matches the name exactly (no prefix match); a "$N" id is exact already.
        exact = target if target.startswith("$") else f"={target}"
        return self._run(["tmux", "has-session", "-t", exact]).returncode == 0

    def start(self, name: str, cwd: str, argv: Sequence[str], env: Mapping[str, str] | None = None) -> str:
        # -e sets a variable in the new session only (tmux 3.0+): the account folder, nothing from the request.
        extra = [word for key, value in (env or {}).items() for word in ("-e", f"{key}={value}")]
        result = self._run(["tmux", "new-session", "-d", "-P", "-F", "#{session_id}", "-s", name, "-c", cwd,
                            *extra, "--", *argv])
        session_id = (result.stdout or "").strip()
        if result.returncode != 0 or not _SESSION_ID.match(session_id):
            raise _refuse("work_agent_run_tmux_failed", "tmux could not start the session.")
        return session_id

    def start_shell(self, name: str, script: str, words: Mapping[str, str]) -> str:
        """Runs the board's start lines in /bin/sh with these variables (checked values only), then reads the new
        session's id by its exact name."""

        assigned = [f"{key}={value}" for key, value in words.items()]
        result = self._run(["env", *assigned, "/bin/sh", "-c", script])
        if result.returncode != 0:
            raise _refuse("work_agent_run_tmux_failed", "tmux could not start the session.")
        shown = self._run(["tmux", "display-message", "-p", "-t", f"={name}:", "#{session_id}"])
        session_id = (shown.stdout or "").strip()
        if shown.returncode != 0 or not _SESSION_ID.match(session_id):
            raise _refuse("work_agent_run_tmux_failed", "tmux could not start the session.")
        return session_id

    def name_of(self, session_id: str) -> str:
        result = self._run(["tmux", "display-message", "-p", "-t", session_id, "#{session_name}"])
        return (result.stdout or "").strip() if result.returncode == 0 else ""

    def commands(self, session_id: str) -> list[str]:
        result = self._run(["tmux", "list-panes", "-s", "-t", session_id, "-F", "#{pane_current_command}"])
        return (result.stdout or "").split() if result.returncode == 0 else []

    def send_exit(self, session_id: str, text: str) -> None:
        self._run(["tmux", "send-keys", "-t", session_id, "-l", text])
        self._run(["tmux", "send-keys", "-t", session_id, "Enter"])

    def kill(self, session_id: str) -> None:
        self._run(["tmux", "kill-session", "-t", session_id])


class Record:
    """The sessions this relay started, by agent: {worker_name: {session_id, name, program, started_at}}."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)

    def read(self) -> dict[str, dict[str, Any]]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return {str(k): dict(v) for k, v in data.items() if isinstance(v, Mapping)} if isinstance(data, Mapping) else {}

    def put(self, worker_name: str, row: Mapping[str, Any] | None) -> None:
        rows = self.read()
        if row is None:
            rows.pop(worker_name, None)
        else:
            rows[worker_name] = dict(row)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(rows, sort_keys=True), encoding="utf-8")
        os.replace(tmp, self.path)


def _session_name(recorded: str, alias: str, worker_name: str) -> str:
    for candidate in (recorded, alias):
        if candidate and _SESSION_NAME.match(candidate):
            return candidate
    slug = re.sub(r"[^A-Za-z0-9_-]+", "-", alias or worker_name).strip("-")[:64]
    return slug or "agent"


def _login_shell() -> str:
    """The person's login shell, for the shell the board's lines keep after the agent exits."""

    import pwd

    shell = os.environ.get("SHELL") or ""
    if not (os.path.isabs(shell) and os.path.isfile(shell)):
        shell = pwd.getpwuid(os.getuid()).pw_shell or "/bin/sh"
    return shell


def account_hash(email: str) -> str:
    """What logs carry instead of an account's email (condition 5)."""

    return hashlib.sha256(email.encode("utf-8")).hexdigest()[:12] if email else "-"


def account_shape(value: Any) -> str:
    """The email lower-cased when it is one plain address; otherwise the same refusal as an unknown one (4)."""

    email = str(value or "").strip().lower()
    if (not email or len(email) > 254 or email.count("@") != 1 or ".." in email or _ACCOUNT_BAD.search(email)
            or email.startswith((".", "@")) or email.endswith("@")):
        raise _refuse("work_agent_account_not_on_machine", "That account isn't set up on this machine.")
    return email


def _direct_child(root: Path, name: str) -> Path | None:
    """The folder named ``name`` that ``root`` lists, when it is a real folder directly inside ``root`` (1)."""

    try:
        entries = list(os.scandir(root))
    except OSError:
        return None
    for entry in entries:
        if entry.name.lower() != name:
            continue
        if entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
            return None
        resolved = Path(os.path.realpath(entry.path))
        return resolved if resolved.parent == Path(os.path.realpath(root)) else None
    return None


def known_account_folder(kind: str, email: str, *, home: str | Path | None = None) -> Path | None:
    """The sign-in folder this machine already has for ``email``, or None. The email is compared, never joined."""

    if kind == "claude-code":
        from .claude_profile import profile_root

        return _direct_child(profile_root(home), email)
    try:
        from . import codex_profile   # W1177: the per-account Codex homes (app-ecosystem #1239)
    except ImportError:
        return None
    try:
        found = codex_profile.known_home(email, home=home)
    except DomainError:   # its own email check: the same answer as an unknown account (condition 4)
        return None
    if found is None:
        return None
    path = Path(found)
    if path.is_symlink() or not path.is_dir():
        return None
    return Path(os.path.realpath(path))


def login_names(kind: str, folder: Path, email: str) -> bool:
    """Whether the login inside ``folder`` is ``email`` (lower-cased both sides), through the existing readers only:
    claude_profile's ``.claude.json`` account for Claude Code, codex_profile's ID-token claims for Codex. A missing
    claim, an unreadable file or another account is False; nothing else leaves this function."""

    try:
        if kind == "claude-code":
            from .claude_profile import read_profile_account

            return str(read_profile_account(folder).get("email") or "").strip().lower() == email
        from . import codex_profile

        return bool(codex_profile.signed_in(folder, email=email))
    except (DomainError, ImportError, OSError, ValueError):
        return False


class AgentRunner:
    """Runs one validated request at a time. ``host`` is the loaded HostRelayConfig."""

    def __init__(self, host: Any, *, tmux: Tmux | None = None, which: Callable[[str], str | None] | None = None,
                 sleep: Callable[[float], None] | None = None, clock: Callable[[], float] | None = None,
                 accounts: Callable[[str, str], Path | None] | None = None,
                 signed_in: Callable[[str, str, Path, str], bool] | None = None) -> None:
        self.host = host
        self.accounts = accounts or known_account_folder
        self.signed_in = signed_in or self._signed_in
        self.tmux = tmux or Tmux()
        # W1177: the person's programs are found as their login shell finds them (person_path).
        self.which = which or (lambda name: shutil.which(name, path=person_path()))
        self._refresh_path = (lambda: bool(person_path(refresh=True))) if which is None else (lambda: False)
        self.sleep = sleep or time.sleep
        self.clock = clock or time.monotonic
        self.record = Record(Path(host.field_root) / "machine-agents.json")

    # --- the machine's own record ---------------------------------------------------------------------------------
    def _channel(self, worker_name: str) -> Any:
        channel = next((c for c in self.host.workers if c.worker_name == worker_name and c.state != "disabled"),
                       None)
        if channel is None:
            raise _refuse("work_agent_not_recorded_here", "That agent isn't recorded on this machine.")
        if channel.runtime_kind not in PROGRAMS:
            raise _refuse("work_agent_run_program_refused", "Only Claude Code or Codex agents can be run from the board.")
        return channel

    def _inside_root(self, path: str) -> bool:
        from .host_config import is_inside

        return bool(path) and any(is_inside(path, root) for root in self.host.allowed_roots)

    def _resolve_program(self, argv: list[str], runtime_kind: str) -> list[str]:
        index, name = program_of(argv)
        if name != PROGRAMS[runtime_kind]:
            raise _refuse("work_agent_run_program_refused", "The recorded line doesn't start Claude Code or Codex.")
        resolved = argv[index] if os.path.isabs(argv[index]) else self.which(argv[index])
        if not resolved and not os.path.isabs(argv[index]) and self._refresh_path():
            # The person's PATH is read once for the relay's life: a program installed since is found after one fresh
            # read, before the refusal (claude-e-main, review of #1254).
            resolved = self.which(argv[index])
        if not resolved or not os.path.isfile(resolved) or os.path.basename(resolved) != name:
            raise _refuse("work_agent_run_runtime_missing", f"{name} isn't installed on this machine.")
        return [*argv[:index], resolved, *argv[index + 1:]]

    # --- accounts ---------------------------------------------------------------------------------------------------
    @staticmethod
    def _signed_in(kind: str, program: str, folder: Path, email: str) -> bool:
        """Condition 3: the runtime's own status command in that folder, bounded, exit status only; then the folder's
        login names ``email``, through the client's existing readers (only the email claim is compared)."""

        env = {**os.environ, ACCOUNT_ENV[kind]: str(folder)}
        try:
            result = subprocess.run([program, *SIGNED_IN_ARGS[kind]], env=env, capture_output=True, text=True,
                                    timeout=SIGNED_IN_SECONDS, check=False)
        except (OSError, subprocess.SubprocessError):
            return False
        if result.returncode != 0:
            return False
        return login_names(kind, folder, email)

    def _account(self, kind: str, email: Any, program: str) -> tuple[dict[str, str], str]:
        """({ENV: folder}, hash) for Run's account, or a refusal by code."""

        address = account_shape(email)
        folder = self.accounts(kind, address)
        if folder is None:
            raise _refuse("work_agent_account_not_on_machine", "That account isn't set up on this machine.")
        if not self.signed_in(kind, program, folder, address):
            raise _refuse("work_agent_account_not_signed_in",
                          "That account isn't signed in on this machine. Sign in to it there, then try again.")
        return {ACCOUNT_ENV[kind]: str(folder)}, account_hash(address)

    def _recorded_account(self, channel: Any) -> dict[str, str]:
        """Condition 6: the account folder recorded when Run started this agent, if it is still a folder."""

        row = self._known(channel)[1]
        name, folder = str(row.get("account_env") or ""), str(row.get("account_dir") or "")
        if name in ACCOUNT_ENV.values() and folder and os.path.isdir(folder) and not os.path.islink(folder):
            return {name: folder}
        return {}

    def _board_profile(self) -> str:
        """The KDCube profile name that selects this machine's config, or empty (W913), as the dialogs read it."""

        from .host_config import profile_name_of

        from .resume_command import KDCUBE_PROFILE_RE

        path, target = getattr(self.host, "path", None), str(getattr(self.host, "target_id", "") or "")
        name = profile_name_of(path, target_id=target) if path and target else ""
        return name if KDCUBE_PROFILE_RE.fullmatch(name) else ""   # a plain word, or no profile at all

    # --- resume -----------------------------------------------------------------------------------------------------
    def resume(self, request: AgentRequest) -> dict[str, Any]:
        from .claude_profile import resume_profile
        from .resume_command import build_session_resume_command

        channel = self._channel(request.worker_name)
        launch = dict(channel.runtime_launch or {})
        if not [a for a in launch.get("argv") or [] if isinstance(a, str) and a]:
            raise _refuse("work_agent_run_line_not_recorded",
                          "This agent's start line wasn't recorded on this machine. Start it here by hand once.")
        built = build_session_resume_command(
            runtime_kind=channel.runtime_kind, runtime_session_id=channel.runtime_session_id,
            working_directory=channel.working_directory, launch=launch,
            profile=resume_profile(channel.claude_profile), kdcube_profile=self._board_profile())
        cwd = str(launch.get("cwd") or channel.working_directory or "")
        if not self._inside_root(cwd):
            raise _refuse("work_agent_run_root_refused", "The agent's folder isn't inside a folder this machine allows.")
        argv = self._resolve_program([str(a) for a in built["argv"]], channel.runtime_kind)
        name = _session_name(str(built.get("tmux_session") or ""), channel.worker_alias, channel.worker_name)
        # A Claude agent's own profile is already in its resume line; an agent Run started also gets the account
        # folder recorded then (never a fresh email from the board).
        return self._start(request, channel.worker_name, channel.runtime_kind, name, cwd, argv,
                           env=self._recorded_account(channel))

    def _start(self, request: AgentRequest, worker_name: str, runtime_kind: str, name: str, cwd: str,
               argv: list[str], *, folder: str = "", env: Mapping[str, str] | None = None,
               account: str = "", script: str = "", words: Mapping[str, str] | None = None) -> dict[str, Any]:
        if not self.tmux.available():
            raise _refuse("work_agent_run_tmux_missing", "tmux isn't installed on this machine.")
        known = self.record.read().get(worker_name) or {}
        if not worker_name.startswith("run:"):
            channel = next((c for c in self.host.workers if c.worker_name == worker_name), None)
            if channel is not None:
                known = self._known(channel)[1]
        if self.tmux.has_session(name) or (known.get("session_id") and self.tmux.has_session(known["session_id"])):
            raise _refuse("work_agent_already_running", "That agent is already running on this machine.")
        # Run: the board's start lines in a shell (they name the account folder themselves); Resume: one argv.
        session_id = (self.tmux.start_shell(name, script, words or {}) if script
                      else self.tmux.start(name, cwd, argv, env or {}))
        row = {"session_id": session_id, "name": name, "program": PROGRAMS[runtime_kind],
               "runtime_kind": runtime_kind, "request_id": request.request_id, "folder": folder or cwd}
        for key, value in (env or {}).items():
            row.update({"account_env": key, "account_dir": value})
        if account:
            row["account"] = account
        self.record.put(worker_name, row)
        _log("running", "", action=request.action, request=request.request_id, agent=worker_name, session=session_id,
             account=account or "-")
        # A new agent has no name until it listens; the board shows it Starting until then.
        return {"state": "running", **({} if worker_name.startswith("run:") else {"worker_name": worker_name})}

    def _known(self, channel: Any) -> tuple[str, dict[str, Any]]:
        """The session this relay recorded for an agent: by its name, or, for an agent Run started, by its folder."""

        rows = self.record.read()
        if channel.worker_name in rows:
            return channel.worker_name, rows[channel.worker_name]
        folder = str(channel.working_directory or "")
        for key, row in rows.items():
            if key.startswith("run:") and folder and row.get("folder") == folder:
                return key, row
        return channel.worker_name, {}

    # --- stop -------------------------------------------------------------------------------------------------------
    def stop(self, request: AgentRequest) -> dict[str, Any]:
        channel = self._channel(request.worker_name)
        key, known = self._known(channel)
        session_id = str(known.get("session_id") or "")
        if not _SESSION_ID.match(session_id) or not self.tmux.has_session(session_id):
            # Only a session this relay started and recorded is ever ended: never one found by name (condition 3).
            raise _refuse("work_agent_not_running", "That agent isn't running from the board on this machine.")
        program = str(known.get("program") or "")
        # tmux reuses $N ids after its server restarts (a reboot): the id must still name the recorded session and
        # run the recorded program, or it is someone else's session and is left alone.
        if self.tmux.name_of(session_id) != str(known.get("name") or "") or program not in self.tmux.commands(session_id):
            raise _refuse("work_agent_not_running", "That session no longer runs the agent.")
        self.tmux.send_exit(session_id, EXIT_INPUT[channel.runtime_kind])
        deadline = self.clock() + STOP_SECONDS
        while self.clock() < deadline:
            if not self.tmux.has_session(session_id):
                break
            self.sleep(1.0)
        else:
            self.tmux.kill(session_id)
            if self.tmux.has_session(session_id):
                raise _refuse("work_agent_stop_timed_out", "The agent didn't stop.")
        self.record.put(key, None)
        _log("stopped", "", request=request.request_id, agent=channel.worker_name, session=session_id)
        return {"state": "stopped", "worker_name": channel.worker_name}

    # --- one request ------------------------------------------------------------------------------------------------
    def handle(self, raw: Mapping[str, Any]) -> dict[str, Any]:
        """The report payload for one request: running, stopped, or refused with its code. Never raises."""

        request_id = str(raw.get("request_id") or "")
        try:
            request = request_from(raw)
            if request.action == "resume":
                outcome = self.resume(request)
            elif request.action == "stop":
                outcome = self.stop(request)
            else:
                outcome = self.run(request)
        except DomainError as exc:
            _log("refused", exc.code, action=str(raw.get("action") or "")[:16], request=request_id[:200])
            return {"request_id": request_id, "state": "refused", "code": exc.code}
        except Exception as exc:  # noqa: BLE001 - the board hears the end, never the text
            code = "work_agent_run_failed"
            _log("refused", code, request=request_id[:200], error=type(exc).__name__)
            return {"request_id": request_id, "state": "refused", "code": code}
        return {"request_id": request.request_id, **outcome}

    # --- run --------------------------------------------------------------------------------------------------------
    def run(self, request: AgentRequest) -> dict[str, Any]:
        """A new agent, started with the lines Set up on a machine prints (``run_script``), in its own folder
        ~/.kdcube/pb/workspaces/<its name>, told by a fixed first prompt to join the project with the board's join
        (W1147). The join line is in a file only the person can read, never in argv (the process list) or a log.
        The new agent's Card is approved by the person on the board, as for any agent."""

        from .host_config import is_inside
        from .join import checked_join_id

        kind = request.kind
        if kind not in PROGRAMS:
            raise _refuse("work_agent_run_program_refused", "Only Claude Code or Codex agents can be run from the board.")
        alias = request.alias
        if not RUN_ALIAS.match(alias):
            raise _refuse("work_agent_run_alias_invalid",
                          "Name the new agent with letters, digits, dashes or @, up to 64.")
        program = self._resolve_program([PROGRAMS[kind]], kind)[0]   # condition 5: installed here
        env, account = self._account(kind, request.account, program)
        folder_of_account = Path(next(iter(env.values())))
        words = {"ALIAS": alias, "HOME": str(Path.home()), "SHELL": _login_shell(),
                 "PATH": merge(os.path.dirname(program), person_path())}
        if kind == "claude-code":
            # ACCOUNT is the name of the account folder this machine has, never the request's string (condition 2).
            if folder_of_account.parent != (Path.home() / ".claude-accounts").resolve():
                raise _refuse("work_agent_account_not_on_machine", "That account isn't set up on this machine.")
            if not _PLAIN_ACCOUNT.match(folder_of_account.name):
                raise _refuse("work_agent_account_not_on_machine", "That account isn't set up on this machine.")
            words["ACCOUNT"] = folder_of_account.name
        try:
            join_id = checked_join_id(request.join_id)
        except DomainError as exc:
            raise _refuse("work_agent_request_invalid", "The request carries no valid join.") from exc
        workspaces = Path.home() / ".kdcube" / "pb" / "workspaces"
        folder = workspaces / alias
        if not self._inside_root(str(folder)):
            raise _refuse("work_agent_run_root_refused", "This machine doesn't allow new agents in its agent folder.")
        if self.tmux.has_session(alias):
            raise _refuse("work_agent_already_running", "That agent is already running on this machine.")
        workspaces.mkdir(parents=True, exist_ok=True)
        try:
            folder.mkdir(mode=0o700)
        except FileExistsError as exc:
            raise _refuse("work_agent_run_folder_taken",
                          "An agent with that name already has a folder on this machine.") from exc
        if folder.is_symlink() or not is_inside(folder, str(workspaces)):
            raise _refuse("work_agent_run_root_refused", "The new agent's folder isn't inside the agent folder.")
        descriptor = os.open(folder / JOIN_FILE, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(f"{self.host.endpoint} {join_id}\n")
        script = run_script(kind, profile=self._board_profile(),
                            codex_home=str(folder_of_account) if kind == "codex" else "")
        return self._start(request, f"run:{alias}", kind, alias, str(folder), [], folder=str(folder), env=env,
                           account=account, script=script, words=words)


class Dispatcher:
    """Runs each request the board lists once, one at a time off the event loop, and reports it with the machine
    Card. The board lists a request until it hears the report, so a request already run is answered from the stored
    report (a lost report is sent again), never run twice, also after a restart."""

    KEEP = 200

    def __init__(self, path: str | Path) -> None:
        import asyncio

        self.path = Path(path)
        self._running: set[str] = set()
        self._tasks: set[Any] = set()
        self._lock = asyncio.Lock()

    def _done(self) -> dict[str, dict[str, Any]]:
        return Record(self.path).read()

    def _remember(self, request_id: str, payload: Mapping[str, Any]) -> None:
        rows = self._done()
        rows[request_id] = {**payload, "at": time.time()}
        for old in sorted(rows, key=lambda key: float(rows[key].get("at") or 0))[:-self.KEEP]:
            rows.pop(old, None)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(rows, sort_keys=True), encoding="utf-8")
        os.replace(tmp, self.path)

    def take(self, host: Any, requests: Sequence[Mapping[str, Any]], report: Callable[[Mapping[str, Any]], Any],
             *, runner: Callable[[Any], AgentRunner] = AgentRunner) -> list[Any]:
        import asyncio

        started = []
        done = self._done()
        for raw in requests:
            request_id = str(raw.get("request_id") or "")
            if not request_id or request_id in self._running:
                continue
            self._running.add(request_id)
            stored = done.get(request_id)
            payload = {k: v for k, v in stored.items() if k != "at"} if stored else None
            task = asyncio.get_running_loop().create_task(self._one(host, raw, payload, report, runner))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
            started.append(task)
        return started

    async def _one(self, host: Any, raw: Mapping[str, Any], payload: Mapping[str, Any] | None,
                   report: Callable[[Mapping[str, Any]], Any], runner: Callable[[Any], AgentRunner]) -> None:
        import asyncio

        request_id = str(raw.get("request_id") or "")
        try:
            if payload is None:
                async with self._lock:   # one request at a time on this machine
                    payload = await asyncio.get_running_loop().run_in_executor(None, runner(host).handle, raw)
                    self._remember(request_id, payload)
            else:
                _log("resent", "", request=request_id[:200], state=str(payload.get("state") or ""))
            try:
                await report(payload)
            except Exception as exc:  # noqa: BLE001 - the board lists it again; the stored report is sent then
                _log("report_failed", str(getattr(exc, "code", "") or type(exc).__name__), request=request_id[:200])
        finally:
            self._running.discard(request_id)

    async def aclose(self) -> None:
        for task in list(self._tasks):
            task.cancel()


__all__ = ["Dispatcher", "ACTIONS", "AgentRequest", "AgentRunner", "Record", "REPORT_ACTION", "Tmux", "program_of",
           "request_from"]
