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
import sys
import re
import shlex
import shutil
import stat
import subprocess
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from ..contract.errors import DomainError
from .person_path import merge, person_path, subprocess_env
from .runtime_launch import is_codex_server

logger = logging.getLogger(__name__)

REPORT_ACTION = "machine.agent.report"
# "cancel" ends a Run whose sign-in is still open, named by that Run's request id (``run_request_id``).
ACTIONS = ("run", "resume", "stop", "cancel")
PROGRAMS = {"claude-code": "claude", "codex": "codex"}
# What each runtime is told to end its session with; the session is ended by id only after STOP_SECONDS.
EXIT_INPUT = {"claude-code": "/exit", "codex": "/quit"}
# Run: the new agent's first prompt, fixed here; the join line it reads is in JOIN_FILE in its folder (mode 600).
JOIN_FILE = ".pb-join"
RUN_PROMPT = ("Join the Project Board project you were started for: run `pb connect - < .pb-join`, then delete "
              ".pb-join, then follow the problem-board-worker skill.")
# Resume: a resumed Claude Code session has lost its board mail watch (its Monitor ended with the old process), so the
# board's Resume gives it this one line to start it again. Codex needs none: the relay's queue wake reaches it.
# The coordinator, rerun 5 (7 Dec 2026): "Please make Resume type one short resume line ... Claude Code only".
RESUME_PROMPT = "You were resumed from the board: restart your Problem Board watch and receive."
STOP_SECONDS = 20.0
# W1356: a start is watched this long after tmux reports it; a session gone by then is reported as failed, never left on
# Starting. Codex exits within a second when it can't find the conversation; three starts pressed together still answer
# inside ten seconds, because the watch runs outside the one-at-a-time lock.
START_WATCH_SECONDS = 3.0
# W1177 sign-in. The operator, 7 Dec 2026 about 01:54Z: "we must have the smooth and intuitive story for any kind of
# user in UI. including the case when on machine no yet p;rofile for claude code and for codex and one should be
# creted for user account". claude-e-main's security GO (7 Dec 02:01Z) sets the conditions below. Run with
# ``sign_in`` makes the account's folder when it is missing and starts the runtime's own login in the agent's session,
# then this machine's account check, then clears the session's history, then the agent as Run starts it.
SIGN_IN_SECONDS = 900.0           # the login lapses after 15 minutes: the session is killed by its exact id
SIGNING_OPTION = "@pb_signing_in"  # 1 while the login runs, 0 once the account check passed, OTHER_ACCOUNT if it failed
OTHER_ACCOUNT = "other_account"
ACCOUNT_ROOT = {"claude-code": ".claude-accounts", "codex": ".codex-accounts"}
NOT_SIGNED_IN = ("work_agent_account_not_on_machine", "work_agent_account_not_signed_in")
MISMATCH = "You signed in as a different account. Sign in again with {email}."
NOT_YOUR_MACHINE = "Sign in on your own machine, or ask its owner to."
# Run names its tmux session after the alias, which has an @ (name@machine): Resume names it the same (rerun 4).
_SESSION_NAME = re.compile(r"[A-Za-z0-9_@-]{1,64}\Z")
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


# W1238 (8 Dec 2026): a session the relay started searched from "/" and macOS asked the operator for her network volumes
# and Google Drive. Whatever an agent searches, the relay never starts one whose folder, or any folder it adds, is the
# whole disk, the home folder (or anything holding it), a mounted volume, or a cloud-synced folder.
# The one folder a Run adds to its new agent (its start script, below); the fence checks it too.
RUN_ADDED_FOLDER = "~/.kdcube/pb/workspaces"
_MOUNT_ROOTS = ("/Volumes", "/mnt", "/media", "/run/media")


def _real_home() -> str:
    """The account's home from the password database, not $HOME, which a process can override."""

    try:
        import pwd

        return os.path.realpath(pwd.getpwuid(os.getuid()).pw_dir)
    except (ImportError, KeyError, OSError):
        return os.path.realpath(str(Path.home()))


def _wide_folder(folder: str, home: str, *, base: str = "", fold: bool | None = None) -> bool:
    path = os.path.expanduser(folder)
    if not os.path.isabs(path):
        path = os.path.join(base or os.sep, path)   # relative to the session's own folder, never the relay's
    real = os.path.realpath(path)
    fold = (sys.platform == "darwin") if fold is None else fold   # APFS ignores letter case
    norm = (lambda value: value.casefold()) if fold else (lambda value: value)
    real_n, home_n = norm(real), norm(home)
    if real == os.sep or real_n == home_n or home_n.startswith(real_n.rstrip(os.sep) + os.sep):
        return True
    roots = [*_MOUNT_ROOTS, os.path.join(home, "Library", "CloudStorage"), os.path.join(home, "Library", "Mobile Documents")]
    return any(real_n == norm(root) or real_n.startswith(norm(root) + os.sep) for root in roots)


def _launch_folders(cwd: str, argv: Sequence[str]) -> tuple[str, list[str]]:
    """(the session's folder, every folder its line adds): cwd or -C/--cd, and each --add-dir value, all of them."""

    words = [str(word) for word in argv]
    folder = cwd
    added: list[str] = []
    for i, word in enumerate(words):
        if word in ("-C", "--cd") and i + 1 < len(words):
            folder = words[i + 1]
        elif word.startswith("--cd="):
            folder = word.split("=", 1)[1]
        elif word == "--add-dir":
            for value in words[i + 1:]:
                if value.startswith("-"):
                    break
                added.append(value)   # Claude's --add-dir takes several folders
        elif word.startswith("--add-dir="):
            added.append(word.split("=", 1)[1])
    return folder, added


def refuse_wide_launch_folders(cwd: str, argv: Sequence[str], *, home: str | None = None,
                               fold: bool | None = None) -> None:
    """Refuses a launch whose folder (cwd, or -C/--cd) or any --add-dir is too wide; says which and how to fix it."""

    home = os.path.realpath(home) if home else _real_home()
    folder, added = _launch_folders(cwd, argv)
    base = os.path.join(cwd or os.sep, folder) if folder and not os.path.isabs(os.path.expanduser(folder)) else folder
    for value, relative_to in ([(folder, cwd)] if folder else []) + [(item, base or cwd) for item in added]:
        if value and _wide_folder(value, home, base=os.path.expanduser(relative_to or ""), fold=fold):
            _log("refused", "work_agent_launch_folder_too_wide")
            raise _refuse("work_agent_launch_folder_too_wide",
                          f"Its start line gives it {value}, which is the whole disk, the home folder, a mounted "
                          "volume or a cloud folder. Start it from its own workspace without that folder.")


@dataclass(frozen=True)
class AgentRequest:
    request_id: str
    action: str
    worker_name: str = ""
    kind: str = ""
    project_ref: str = ""
    join_id: str = ""
    account: str = ""
    sign_in: bool = False
    alias: str = ""
    run_request_id: str = ""


def request_from(raw: Mapping[str, Any]) -> AgentRequest:
    """One ``agent_requests`` entry of the board's answer, or a refusal by code (nothing runs)."""

    request_id = str(raw.get("request_id") or "")
    action = str(raw.get("action") or "")
    if not _REQUEST_ID.match(request_id):
        raise _refuse("work_agent_request_invalid", "The request names no valid id.")
    if action not in ACTIONS:
        raise _refuse("work_agent_request_invalid", "The request's action is run, resume, stop or cancel.")
    run_request_id = str(raw.get("run_request_id") or "")
    if action == "cancel" and not _REQUEST_ID.match(run_request_id):
        raise _refuse("work_agent_request_invalid", "A cancel names the Run it ends.")
    return AgentRequest(request_id=request_id, action=action, worker_name=str(raw.get("worker_name") or ""),
                        kind=str(raw.get("kind") or ""), project_ref=str(raw.get("project_ref") or ""),
                        join_id=str(raw.get("join_id") or ""), account=str(raw.get("account") or ""),
                        sign_in=raw.get("sign_in") is True,
                        alias=str(raw.get("alias") or ""),
                        run_request_id=run_request_id if action == "cancel" else "")


# W1177, the operator (7 Dec 2026 about 00:00Z, relayed by the coordinator): "this wont work. the command to start the
# agent makes the workdir for it named aftre its alas". Run starts a new agent with the very lines the board's
# Set up on a machine prints for a machine reached over SSH (kdcube/applications, the board's
# services/connect_machine.py: CLAUDE_TMUX and _with_profile for Claude Code, the tmux worker start for Codex), with
# ALIAS and ACCOUNT filled. They are copied here word for word; kdcube/applications'
# tests/test_w1177_run_line_equals_setup.py fails when the two differ. Run adds the first prompt that tells the
# agent to join (the join line itself stays in a file). Both paths select the
# Codex account's own home; Run resolves it before launch, while the dialog expands its ACCOUNT line.
WORKSPACE = '"$HOME/.kdcube/pb/workspaces/$ALIAS"'
CODEX_ACCOUNT_HOME = '"$HOME/.codex-accounts/$ACCOUNT"'
CODEX_SCROLLBACK_FLAG = "--no-alt-screen"
CLAUDE_SCROLLBACK_ENV = "CLAUDE_CODE_DISABLE_ALTERNATE_SCREEN=1"
CLAUDE_TMUX = (
    'tmux new-session -d -s "$ALIAS" "mkdir -p ~/.kdcube/pb/workspaces/$ALIAS '
    "'$HOME/.claude-accounts/$ACCOUNT' && cd ~/.kdcube/pb/workspaces/$ALIAS "
    "&& env CLAUDE_CONFIG_DIR='$HOME/.claude-accounts/$ACCOUNT' "
    'claude --add-dir ~/.kdcube/pb/workspaces --dangerously-skip-permissions --disallowedTools AskUserQuestion; exec $SHELL -l"'
)
KEEP_SHELL = '; exec "$SHELL" -l'
# The name, as in Set up on a machine's ALIAS line and the board's own check: letters, digits, '-' and '@'
# (tmux does not allow '.' and ':' in a session name).
RUN_ALIAS = re.compile(r"[A-Za-z0-9][A-Za-z0-9@-]{0,63}\Z")
# The values the shell lines carry besides ALIAS (claude-e-main's review of #1245): the account folder's name is a
# plain address and the profile name a plain word, so neither can leave the lines' quotes.
_PLAIN_ACCOUNT = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\Z")


def codex_command(workspace: str = WORKSPACE, profile: str = "", codex_home: str = CODEX_ACCOUNT_HOME) -> str:
    """The board's connect_machine._runtime_command for Codex, word for word."""

    board = f"PB_PROFILE={profile} " if profile else ""
    return f"env {board}CODEX_HOME={codex_home} codex -C {workspace} --sandbox danger-full-access --ask-for-approval never --search"


def codex_keep_shell(profile: str = "", codex_home: str = CODEX_ACCOUNT_HOME) -> str:
    board = f"PB_PROFILE={profile} " if profile else ""
    return f'; exec env {board}CODEX_HOME={codex_home} "$SHELL" -l'


def with_profile(command: str, profile: str) -> str:
    """The board's connect_machine._with_profile, word for word: a Claude line whose env also sets PB_PROFILE."""

    if not profile:
        return command
    command = command.replace("env CLAUDE_CONFIG_DIR=", f"env PB_PROFILE={profile} CLAUDE_CONFIG_DIR=")
    return command.replace("; exec $SHELL -l", f"; exec env PB_PROFILE={profile} $SHELL -l")


def codex_tmux(profile: str = "") -> str:
    """The board's tmux worker start for Codex (connect_machine._guided_steps, worker_start), word for word."""

    keep = codex_keep_shell(profile)
    # -e hands ACCOUNT to the new session: a session started on an already running tmux server gets that server's
    # environment, not this shell's, so the single-quoted child would read an empty ACCOUNT.
    return (f'tmux new-session -d -s "$ALIAS" -e "ACCOUNT=$ACCOUNT" -c {WORKSPACE} '
            f"{shlex.quote(codex_command(workspace='.', profile=profile) + keep)}")


def _in_double_quotes(text: str) -> str:
    """``text`` as a single-quoted word placed inside CLAUDE_TMUX's double quotes: the outer shell keeps it as is."""

    if "'" in text:
        raise ValueError("a word with a single quote")
    return "'" + re.sub(r'([\\"$`])', r"\\\1", text) + "'"


def _sign_in_steps(kind: str, login: str, email: str, word: Callable[[str], str]) -> str:
    """Before the agent starts: the runtime's own login, this machine's account check, then the session's history
    cleared, so the agent never reads the sign-in link or the pasted code (claude-e-main's conditions 1 and 2)."""

    return (f"tmux set-option {SIGNING_OPTION} 1 && {login} && pb machine account-check {kind} {word(email)} "
            f"&& tmux set-option {SIGNING_OPTION} 0 && tmux clear-history && clear && ")


def run_script(kind: str, *, profile: str = "", codex_home: str = "", sign_in_email: str = "") -> str:
    """The shell lines Run starts the agent with: the board's, plus the first prompt (and Codex's account home).
    With ``sign_in_email``, the sign-in steps come first in the same session (W1177 sign-in)."""

    if sign_in_email and not _PLAIN_ACCOUNT.match(sign_in_email):
        raise ValueError("not a plain address")
    if kind == "claude-code":
        line = with_profile(CLAUDE_TMUX, profile)
        line = line.replace(" claude --add-dir", f" {CLAUDE_SCROLLBACK_ENV} claude --add-dir", 1)
        flags = "--disallowedTools AskUserQuestion"
        # End-to-end rerun 2 (7 Dec 2026): --disallowedTools takes several values, so a prompt right after it became
        # deny rules and the agent started with no task. "--" ends the options; the dialog's line is unchanged.
        line = line.replace(f"{flags};", f"{flags} -- {_in_double_quotes(RUN_PROMPT)};", 1)
        if sign_in_email:
            login = (f"env CLAUDE_CONFIG_DIR='$HOME/.claude-accounts/$ACCOUNT' claude auth login --claudeai "
                     f"--email {_in_double_quotes(sign_in_email)}")
            steps = _sign_in_steps(kind, login, sign_in_email, _in_double_quotes)
            line = line.replace("&& env ", f"&& {steps}env ", 1)
        return line
    if kind == "codex":
        account_home = shlex.quote(codex_home) if codex_home else '"$HOME/.codex"'
        keep = codex_keep_shell(profile, account_home)
        inner = codex_command(workspace=".", profile=profile, codex_home=account_home)
        inner = f"{inner} {CODEX_SCROLLBACK_FLAG} {shlex.quote(RUN_PROMPT)}{keep}"
        if sign_in_email:
            if not codex_home:
                raise ValueError("a Codex sign-in needs the account home")
            login = f"env CODEX_HOME={shlex.quote(codex_home)} codex login --device-auth"
            inner = _sign_in_steps(kind, login, sign_in_email, shlex.quote) + inner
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



def is_program(args: str, program: str) -> bool:
    """Whether a process's command line runs ``program``: the program itself, or a script runtime running it
    (node /…/claude)."""

    names = [os.path.basename(w) for w in (args or "").split()[:2]]
    return bool(program) and (names[:1] == [program] or (names[:1] in (["node"], ["bun"]) and names[1:2] == [program]))

# W1217 (8 Dec 2026): on Linux the relay runs as a systemd user service, and a tmux server it starts lives in the
# service's control group; KillMode=control-group then killed that server, and every board-started agent with it, at
# each relay stop or restart (a pb update included). A tmux call that may start the server therefore runs in a
# transient scope of its own, so the server outlives the relay; macOS (launchd) is unaffected.
_SERVICE_CGROUP = re.compile(r"^0::(/.*\.service)$", re.M)
_scope_probe: bool | None = None   # whether "systemd-run --user --scope" works here; probed once per process


def _own_service_cgroup(read: Callable[[str], str] | None = None) -> str:
    """This process's systemd service cgroup (cgroup v2), or "" when it runs in none (a terminal, macOS, a test)."""

    try:
        text = (read or (lambda path: Path(path).read_text(encoding="utf-8")))("/proc/self/cgroup")
    except OSError:
        return ""
    match = _SERVICE_CGROUP.search(text)
    return match.group(1) if match else ""


def _scope_unit(kind: str) -> str:
    return f"pb-tmux-{kind}-{os.getpid()}-{time.monotonic_ns() % 10**9}"


class Tmux:
    """The tmux calls the runner makes; each argv is fixed here, never taken from the board."""

    def __init__(self, run: Runner | None = None) -> None:
        # W1177: tmux, and the server it may start, run with the person's PATH (person_path), never the bare one a
        # launchd or systemd relay has.
        self._run = run or (lambda argv: subprocess.run(list(argv), capture_output=True, text=True, timeout=15,
                                                         check=False, env=subprocess_env()))
        self._cgroup = _own_service_cgroup
        self._which = shutil.which

    def _scope_works(self) -> bool:
        """Whether a transient user scope can be made here, probed once per process (claude-e-main's review of
        #1314: systemd-run's own errors never name it, so its output can't tell a scope failure from tmux's)."""

        global _scope_probe
        if _scope_probe is None:
            try:
                probe = self._run(["systemd-run", "--user", "--scope", "--quiet", "--collect", "--", "true"])
                _scope_probe = probe.returncode == 0
            except (OSError, subprocess.SubprocessError):
                _scope_probe = False
            if not _scope_probe:
                logger.warning("Problem Board machine agent outcome=scope_unavailable code=work_agent_tmux_scope_failed "
                               "step=probe")
        return _scope_probe

    def _scoped(self, argv: Sequence[str], kind: str) -> list[str]:
        """W1217: ``argv`` run in a transient systemd scope when this relay is a systemd service and a scope can be
        made, so a tmux server it starts lives outside the relay's control group; unchanged otherwise."""

        if not self._cgroup() or not self._which("systemd-run") or not self._scope_works():
            return list(argv)
        return ["systemd-run", "--user", "--scope", "--quiet", "--collect", f"--unit={_scope_unit(kind)}", "--",
                *argv]

    def _run_scoped(self, argv: Sequence[str], kind: str) -> "subprocess.CompletedProcess[str]":
        """Run ``argv`` in its own scope when one can be made (``_scope_works``), else as before."""

        return self._run(self._scoped(argv, kind))

    def rescue_server(self, busctl: Callable[[Sequence[str]], "subprocess.CompletedProcess[str]"] | None = None,
                      read: Callable[[str], str] | None = None) -> str:
        """W1217: move a tmux server already running inside this relay's service cgroup into a scope of its own.

        A server started before this fix (or through the fallback) dies with the relay at its next stop; moving it
        keeps every session in it. Returns the outcome: "", "moved", "not_ours" (elsewhere already), or a code.
        """

        own = self._cgroup()
        if not own:
            return ""
        shown = self._run(["tmux", "display-message", "-p", "#{pid}"])
        pid = (shown.stdout or "").strip()
        if shown.returncode != 0 or not pid.isdigit():
            return ""                                  # no server running
        try:
            text = (read or (lambda path: Path(path).read_text(encoding="utf-8")))(f"/proc/{int(pid)}/cgroup")
        except OSError:
            return "work_agent_tmux_server_unreadable"
        match = _SERVICE_CGROUP.search(text)
        if not match or match.group(1) != own:
            return "not_ours"
        call = busctl or self._run
        moved = call(["busctl", "--user", "call", "org.freedesktop.systemd1", "/org/freedesktop/systemd1",
                      "org.freedesktop.systemd1.Manager", "StartTransientUnit", "ssa(sv)a(sa(sv))",
                      f"{_scope_unit('server')}.scope", "fail", "1", "PIDs", "au", "1", pid, "0"])
        outcome = "moved" if moved.returncode == 0 else "work_agent_tmux_server_not_moved"
        (logger.info if outcome == "moved" else logger.warning)(
            "Problem Board machine agent outcome=tmux_server code=%s pid=%s", outcome, pid)
        return outcome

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
        refuse_wide_launch_folders(cwd, argv)   # W1238: never a session over the whole disk, home or a cloud folder
        # -e sets a variable in the new session only (tmux 3.0+): the account folder, nothing from the request.
        extra = [word for key, value in (env or {}).items() for word in ("-e", f"{key}={value}")]
        # W1356: the pane is kept after its program ends, set in the same tmux call so a program that ends at once is
        # still kept; the start's watch reads how it ended, then turns this off (keep_dead) or removes the session.
        result = self._run_scoped(["tmux", "new-session", "-d", "-P", "-F", "#{session_id}", "-s", name, "-c", cwd,
                                   *extra, "--", *argv, ";", "set-option", "remain-on-exit", "on"], "session")
        session_id = (result.stdout or "").strip()
        if result.returncode != 0 or not _SESSION_ID.match(session_id):
            raise _refuse("work_agent_run_tmux_failed", "tmux could not start the session.")
        return session_id

    def start_shell(self, name: str, script: str, words: Mapping[str, str]) -> str:
        """Runs the board's start lines in /bin/sh with these variables (checked values only), then reads the new
        session's id by its exact name."""

        assigned = [f"{key}={value}" for key, value in words.items()]
        result = self._run_scoped(["env", *assigned, "/bin/sh", "-c", script], "session")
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

    def name_and_created(self, session_id: str) -> tuple[str, int] | None:
        """W1177: the session's name and when tmux created it (epoch seconds), in one call; None when it is gone."""

        result = self._run(["tmux", "display-message", "-p", "-t", session_id, "#{session_name}\t#{session_created}"])
        if result.returncode != 0:
            return None
        name, _, created = (result.stdout or "").strip().partition("\t")
        try:
            return name, int(created)
        except ValueError:
            return (name, 0) if name else None

    def commands(self, session_id: str) -> list[str]:
        result = self._run(["tmux", "list-panes", "-s", "-t", session_id, "-F", "#{pane_current_command}"])
        return (result.stdout or "").split() if result.returncode == 0 else []

    def runs(self, session_id: str, program: str) -> bool:
        """Whether ``program`` runs in the session: in front of a pane, or anywhere in a pane's process tree.

        End-to-end rerun 2 (7 Dec 2026): the board's start lines run the agent under a shell (``sh -c '...; exec
        $SHELL -l'``), which keeps the pane's foreground group, so tmux names the shell, not the agent."""

        if not program:
            return False
        if program in self.commands(session_id):
            return True
        panes = self._run(["tmux", "list-panes", "-s", "-t", session_id, "-F", "#{pane_pid}"])
        roots = {int(p) for p in (panes.stdout or "").split() if p.isdigit()} if panes.returncode == 0 else set()
        if not roots:
            return False
        # -ww: without a terminal ps may cut the arguments at 80 columns, and with them a long program path
        table = self._run(["ps", "-A", "-ww", "-o", "pid=,ppid=,args="])
        if table.returncode != 0:
            return False
        children: dict[int, list[int]] = {}
        args: dict[int, str] = {}
        for line in (table.stdout or "").splitlines():
            parts = line.split(None, 2)
            if len(parts) < 2 or not (parts[0].isdigit() and parts[1].isdigit()):
                continue
            pid, ppid = int(parts[0]), int(parts[1])
            children.setdefault(ppid, []).append(pid)
            args[pid] = parts[2] if len(parts) > 2 else ""
        seen: set[int] = set()
        todo = list(roots)
        while todo:
            pid = todo.pop()
            if pid in seen:
                continue
            seen.add(pid)
            if is_program(args.get(pid, ""), program):
                return True
            todo.extend(children.get(pid, []))
        return False

    def send_exit(self, session_id: str, text: str) -> None:
        self._run(["tmux", "send-keys", "-t", session_id, "-l", text])
        self._run(["tmux", "send-keys", "-t", session_id, "Enter"])

    def kill(self, session_id: str) -> None:
        self._run(["tmux", "kill-session", "-t", session_id])

    def keep_dead(self, session_id: str, keep: bool) -> None:
        """W1356: whether a session's pane stays after its program ends: on from its start (start), off once the
        start's watch is over, so a later exit ends the session as before."""

        self._run(["tmux", "set-option", "-t", session_id, "remain-on-exit", "on" if keep else "off"])

    def ended(self, session_id: str) -> tuple[bool, str]:
        """(the pane's program has ended, its exit status as tmux shows it), for a pane kept by keep_dead."""

        result = self._run(["tmux", "display-message", "-p", "-t", session_id, "#{pane_dead}\t#{pane_dead_status}"])
        dead, _, status = (result.stdout or "").strip().partition("\t")
        return (result.returncode == 0 and dead == "1"), status

    def dead_session(self, target: str) -> str:
        """W1356: the id of a session (by exact name or id) whose pane stayed after its program ended, or "": such a
        session holds no agent, so it never counts as running and is removed by that id before a new start."""

        exact = target if target.startswith("$") else f"={target}:"
        result = self._run(["tmux", "display-message", "-p", "-t", exact, "#{pane_dead}\t#{session_id}"])
        dead, _, session_id = (result.stdout or "").strip().partition("\t")
        return session_id if result.returncode == 0 and dead == "1" and _SESSION_ID.match(session_id) else ""

    def last_line(self, session_id: str) -> str:
        """The last line the pane shows, without control characters, at most 200 characters; for the relay's own log."""

        result = self._run(["tmux", "capture-pane", "-p", "-t", session_id, "-S", "-40"])
        lines = [line for line in (result.stdout or "").splitlines()
                 if line.strip() and not line.startswith("Pane is dead")] if result.returncode == 0 else []
        text = lines[-1] if lines else ""
        return "".join(c for c in text if c.isprintable()).strip()[:200]

    def option(self, session_id: str, name: str) -> str:
        """A session's user option (``@name``), or empty when it is unset or the session is gone."""

        result = self._run(["tmux", "show-options", "-q", "-v", "-t", session_id, name])
        return (result.stdout or "").strip() if result.returncode == 0 else ""


_RECORD_LOCK = threading.RLock()


class Record:
    """The sessions this relay started, by agent: {worker_name: {session_id, name, program, started_at}}; an agent the
    board stopped keeps only {stopped_at, folder}."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)

    def read(self) -> dict[str, dict[str, Any]]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return {str(k): dict(v) for k, v in data.items() if isinstance(v, Mapping)} if isinstance(data, Mapping) else {}

    def put(self, worker_name: str, row: Mapping[str, Any] | None) -> None:
        # W1356 review: a start's watch marks an exited session stopped outside the Dispatcher's lock while the next
        # request starts another agent, and sign-ins lapse from the event loop: every read-modify-write of the record
        # holds one lock, and each write goes through its own temporary file, so no writer loses another's row.
        import tempfile

        with _RECORD_LOCK:
            rows = self.read()
            if row is None:
                rows.pop(worker_name, None)
            else:
                rows[worker_name] = dict(row)
            self.path.parent.mkdir(parents=True, exist_ok=True)
            handle = tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=self.path.parent,
                                                 prefix=f".{self.path.name}.", suffix=".tmp", delete=False)
            try:
                with handle:
                    handle.write(json.dumps(rows, sort_keys=True))
                os.replace(handle.name, self.path)
            except BaseException:
                Path(handle.name).unlink(missing_ok=True)
                raise


def board_start(path: str | Path, worker_name: str, working_directory: str = "", *,
                tmux: "Tmux | None" = None) -> dict[str, str]:
    """W1177, the missing Stop: this relay's durable record of the running session it started for an agent, as every
    heartbeat sends it (``board_start``): ``{session_name, started_at}``, or ``{}`` when it started none or that session
    no longer runs. The board shows Stop from it, so a Resume whose report the machine's Card could not send still
    leaves Stop on the board.

    Found as Stop finds it (AgentRunner._known): by the agent's name, or, for an agent Run started before it had one,
    by its folder. Reported only while that session runs, with Stop's own identity checks (claude-e-main's fix after
    claude-app-eg's review of #1303): the recorded id is a tmux id, the session exists, and it still has the recorded
    name; a session that ended outside the board (exit, crash, reboot) sends ``{}``, so the board offers Resume. A
    record from before ``started_at`` was kept takes tmux's own creation time of that session, which never moves."""

    rows = Record(path).read()
    row = rows.get(worker_name)
    if row is None:
        folder = str(working_directory or "")
        row = next((value for key, value in rows.items()
                    if key.startswith("run:") and folder and value.get("folder") == folder), None)
    name = str((row or {}).get("name") or "").strip()
    session_id = str((row or {}).get("session_id") or "")
    if not name or len(name) > 128 or not name.isprintable() or not _SESSION_ID.match(session_id):
        return {}
    tmux = tmux or Tmux()
    shown = tmux.name_and_created(session_id)
    if shown is None or shown[0] != name:
        return {}   # gone, or tmux reused the id for another session after a restart: not this relay's session
    if tmux.dead_session(session_id):
        return {}   # W1356: its program ended and only its kept pane is left: not running, the board offers Resume
    started = str(row.get("started_at") or "")
    if not started:
        if shown[1] <= 0:
            return {}
        started = datetime.fromtimestamp(shown[1], timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {"session_name": name, "started_at": started}


def _launch_is_own(launch: Mapping[str, Any], working_directory: Any) -> bool:
    """W1356: a captured line is this agent's own only when it ran in the agent's own folder (or names no folder)."""

    cwd, own = str(launch.get("cwd") or ""), str(working_directory or "")
    if not cwd or not own:
        return True
    return os.path.realpath(cwd) == os.path.realpath(own)


def _session_name(recorded: str, alias: str, worker_name: str, *, folder: str = "") -> str:
    # End-to-end rerun 4: the session is named after the agent's alias, as Run names it. W1356: with no alias, after
    # its own folder (an agent's folder is its alias), and a recorded name only when neither can be one.
    for candidate in (alias, os.path.basename(folder.rstrip(os.sep)) if folder else "", recorded):
        if candidate and _SESSION_NAME.match(candidate):
            return candidate
    slug = re.sub(r"[^A-Za-z0-9_@-]+", "-", alias or worker_name).strip("-")[:64]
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


def make_account_folder(kind: str, email: Any, *, home: str | Path | None = None) -> Path:
    """The sign-in folder for ``email``, made when missing (W1177 sign-in, claude-e-main's answer 1): the address is
    checked before any path is built, the folder is a direct child of the account root made with plain mkdir, and
    whatever is there afterwards passes the link checks. An existing root is never chmod'ed or chown'ed."""

    address = account_shape(email)
    if not _PLAIN_ACCOUNT.match(address) or address.startswith(".") or "\x00" in address:
        raise _refuse("work_agent_account_not_on_machine", "That account isn't set up on this machine.")
    root = Path(os.path.abspath(Path(home).expanduser() if home is not None else Path.home())) / ACCOUNT_ROOT[kind]
    refused = _refuse("work_agent_sign_in_folder_refused", "This machine's account folder can't be used.")
    try:
        root.mkdir(mode=0o700)
    except FileExistsError:
        pass
    except OSError as exc:
        raise refused from exc
    if root.is_symlink() or not root.is_dir():
        raise refused
    mode = stat.S_IMODE(os.lstat(root).st_mode)
    if mode & 0o077:
        _log("noted", "work_agent_sign_in_root_open", mode=oct(mode))   # left as it is
    try:
        (root / address).mkdir(mode=0o700)
    except FileExistsError:
        pass
    except OSError as exc:
        raise refused from exc
    found = _direct_child(root, address)
    if found is None:
        raise refused
    return found


def account_check(kind: str, email: Any, *, runner: "AgentRunner | None" = None) -> tuple[bool, str]:
    """``pb machine account-check``: after a login in a Run's session, whether this machine's folder for ``email`` is
    signed in to that very account (the same check Run makes). Answers (ok, the sentence to show)."""

    if kind not in PROGRAMS:
        return False, "Only Claude Code or Codex accounts can be checked."
    try:
        address = account_shape(email)
    except DomainError:
        return False, "That account isn't set up on this machine."
    program = shutil.which(PROGRAMS[kind]) or PROGRAMS[kind]
    folder = known_account_folder(kind, address)
    checker = runner.signed_in if runner is not None else AgentRunner._signed_in
    if folder is None or not checker(kind, program, folder, address):
        # The pane shows only the sentence; the relay logs the outcome from this mark when the login lapses.
        if os.environ.get("TMUX"):
            subprocess.run(["tmux", "set-option", SIGNING_OPTION, OTHER_ACCOUNT], capture_output=True, check=False,
                           timeout=10)
        return False, MISMATCH.format(email=address)
    return True, ""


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
                 signed_in: Callable[[str, str, Path, str], bool] | None = None,
                 extra_person: bool = False, account_folders: Callable[..., Path] | None = None,
                 wall: Callable[[], float] | None = None,
                 binding: Callable[[str], Mapping[str, Any]] | None = None) -> None:
        self.host = host
        # W1356: the session binding pb listen recorded for an agent (W1348), read from this machine's field store
        self.binding = binding or self._field_binding
        self.started: dict[str, Any] = {}   # W1356: the session the last request started, for confirm_start
        # W1177: this request came through another person's Card on this machine, whose relay runs as the owner's
        # OS user: a sign-in here would put that person's login in the owner's home (claude-e-main's point 3).
        self.extra_person = extra_person
        self.account_folders = account_folders or make_account_folder
        self.wall = wall or time.time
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

        # The person's PATH, as resolving the program used (and as the run line gets): a runtime that is a script
        # (Codex's `#!/usr/bin/env node`) finds its interpreter there, never under the relay's bare service PATH, where
        # the status command exits 127 and a signed-in person reads as not signed in.
        env = {**os.environ, "PATH": merge(os.path.dirname(program), person_path()), ACCOUNT_ENV[kind]: str(folder)}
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

    def _field_binding(self, worker_name: str) -> Mapping[str, Any]:
        from .store import SharedFieldStore

        try:
            row = SharedFieldStore(self.host.field_root).read_worker(worker_name)
        except DomainError:
            return {}   # no worker row here yet: no binding, the start goes on without it
        except Exception as exc:  # noqa: BLE001 - no binding is read as none; the start goes on without it
            _log("noted", "work_agent_binding_unreadable", agent=worker_name, error=type(exc).__name__)
            return {}
        binding = row.get("model_session_binding")
        return binding if isinstance(binding, Mapping) else {}

    def _bound_codex_home(self, channel: Any) -> dict[str, str]:
        """W1356: the account home a Codex agent's own session runs in, as pb listen bound it (W1348), when the binding
        names this agent's current conversation and the home is still a folder. Without it Codex looks for the
        conversation in ~/.codex, says "No saved session found" and exits."""

        binding = self.binding(channel.worker_name)
        if not channel.runtime_session_id or str(binding.get("session_id") or "") != channel.runtime_session_id:
            return {}
        home = binding.get("codex_home")
        if not isinstance(home, str) or not home:
            return {}
        folder = os.path.expanduser(home)
        if not os.path.isabs(folder) or not os.path.isdir(folder) or os.path.islink(folder):
            return {}
        return {"CODEX_HOME": folder}

    @staticmethod
    def _conversation_found(env: Mapping[str, str], session_id: str) -> bool:
        """Whether Codex's conversation file for this id is under the home the start used (Codex's sessions folder)."""

        home = Path(env.get("CODEX_HOME") or Path.home() / ".codex")
        try:
            return bool(session_id) and any((home / "sessions").rglob(f"*{session_id}*.jsonl"))
        except OSError:
            return False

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
        if channel.runtime_kind == "codex" and is_codex_server(launch.get("argv") or []):
            # W1356: the line pb listen captured was Codex's shared app-server daemon, not the agent's own session;
            # resuming it appended the daemon's arguments and Codex exited at once. Rebuilt from the agent's own folder.
            _log("noted", "work_agent_launch_codex_server", action=request.action, request=request.request_id,
                 agent=channel.worker_name)
            launch = {}
        if not _launch_is_own(launch, channel.working_directory):
            # W1356: a captured line can name another agent's folder and tmux session. Codex finds its conversation by
            # id under its home, so its line is rebuilt from its own folder. Claude Code keeps a conversation under the
            # folder it ran in, so a Claude agent keeps that folder, but never another agent's tmux name.
            _log("noted", "work_agent_launch_not_own", action=request.action, request=request.request_id,
                 agent=channel.worker_name)
            launch = {} if channel.runtime_kind == "codex" else {
                key: value for key, value in launch.items() if key != "tmux_session"}
        if not [a for a in launch.get("argv") or [] if isinstance(a, str) and a]:
            # Decided 10 Dec 2026 after people could not start agents from the board: a Codex agent whose conversation and folder this machine knows starts with the line the board's
            # Run uses for a new Codex agent (the same flags), rebuilt, never "start it by hand once". A Claude agent
            # still needs its captured line (its own profile and folders are in it).
            if not (channel.runtime_kind == "codex" and channel.runtime_session_id and channel.working_directory):
                raise _refuse("work_agent_run_line_not_recorded",
                              "This agent's start line wasn't recorded on this machine. Start it here by hand once.")
            launch = {}
            _log("rebuilt", "", action=request.action, request=request.request_id, agent=channel.worker_name)
        built = build_session_resume_command(
            runtime_kind=channel.runtime_kind, runtime_session_id=channel.runtime_session_id,
            working_directory=channel.working_directory, launch=launch,
            profile=resume_profile(channel.claude_profile), kdcube_profile=self._board_profile())
        cwd = str(launch.get("cwd") or channel.working_directory or "")
        if not self._inside_root(cwd):
            raise _refuse("work_agent_run_root_refused", "The agent's folder isn't inside a folder this machine allows.")
        argv = self._resolve_program([str(a) for a in built["argv"]], channel.runtime_kind)
        if channel.runtime_kind == "codex":
            # Apply to old recorded launch lines too, before any positional arguments after "--".
            separator = argv.index("--") if "--" in argv else len(argv)
            if CODEX_SCROLLBACK_FLAG not in argv[:separator]:
                argv.insert(separator, CODEX_SCROLLBACK_FLAG)
        if channel.runtime_kind == "claude-code":
            self._trust_resume_folders(argv, cwd, self._recorded_account(channel))
            program_index, _ = program_of(argv)
            argv.insert(program_index, CLAUDE_SCROLLBACK_ENV)
            argv += ["--", RESUME_PROMPT]          # after "--", so no variadic option (--disallowedTools) takes it
        name = _session_name(str(built.get("tmux_session") or ""), channel.worker_alias, channel.worker_name,
                             folder=str(channel.working_directory or ""))
        # A Claude agent's own profile is already in its resume line; an agent Run started also gets the account
        # folder recorded then (never a fresh email from the board).
        env = self._recorded_account(channel)
        # W1356: the person's PATH, as Run's lines get it: Codex is a script (`#!/usr/bin/env node`), and a tmux server
        # another process started hands its own PATH to every new session, where node isn't found and Codex exits at once.
        env = {**env, "PATH": merge(os.path.dirname(argv[program_of(argv)[0]]), person_path())}
        if channel.runtime_kind == "codex" and "CODEX_HOME" not in env:
            env = {**env, **self._bound_codex_home(channel)}   # W1356: the home its conversation is in
        outcome = self._start(request, channel.worker_name, channel.runtime_kind, name, cwd, argv, env=env)
        if channel.runtime_kind == "codex":
            self.started["conversation"] = channel.runtime_session_id
        return outcome

    def _start(self, request: AgentRequest, worker_name: str, runtime_kind: str, name: str, cwd: str,
               argv: list[str], *, folder: str = "", env: Mapping[str, str] | None = None,
               account: str = "", script: str = "", words: Mapping[str, str] | None = None,
               sign_in: bool = False) -> dict[str, Any]:
        if not self.tmux.available():
            raise _refuse("work_agent_run_tmux_missing", "tmux isn't installed on this machine.")
        known = self.record.read().get(worker_name) or {}
        if not worker_name.startswith("run:"):
            channel = next((c for c in self.host.workers if c.worker_name == worker_name), None)
            if channel is not None:
                known = self._known(channel)[1]
        # W1356: judged by this agent's own session only. tmux reuses $N ids after its server restarts, so a recorded
        # id counts only while it still names the recorded session; another agent's new session never refuses this one.
        recorded = str(known.get("session_id") or "")
        # W1356: a session whose pane stayed after its program ended (a start whose watch never finished, as when the
        # relay restarted within it) holds no agent: removed by its exact id, so it never blocks this start.
        own = [name] + ([recorded] if recorded and self.tmux.name_of(recorded) == str(known.get("name") or "") else [])
        for target in own:
            dead = self.tmux.dead_session(target)
            if dead:
                self.tmux.kill(dead)
                _log("noted", "work_agent_dead_pane_removed", agent=worker_name, session=dead)
        if self.tmux.has_session(name) or (recorded and self.tmux.has_session(recorded)
                                           and self.tmux.name_of(recorded) == str(known.get("name") or "")):
            raise _refuse("work_agent_already_running", "That agent is already running on this machine.")
        # Run: the board's start lines in a shell (they name the account folder themselves); Resume: one argv.
        if script:
            refuse_wide_launch_folders(folder or cwd, ["--add-dir", RUN_ADDED_FOLDER])   # W1238: Run is fenced too
        session_id = (self.tmux.start_shell(name, script, words or {}) if script
                      else self.tmux.start(name, cwd, argv, env or {}))
        row = {"session_id": session_id, "name": name, "program": PROGRAMS[runtime_kind],
               "runtime_kind": runtime_kind, "request_id": request.request_id, "folder": folder or cwd,
               "project_ref": request.project_ref,
               # W1177, the missing Stop: when this relay started the session; every heartbeat carries it (board_start)
               "started_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
        for key, value in (env or {}).items():
            row.update({"account_env": key, "account_dir": value})
        if account:
            row["account"] = account
        if sign_in:
            row["sign_in_until"] = self.wall() + SIGN_IN_SECONDS
        self.record.put(worker_name, row)
        self.started = {"worker_name": worker_name, "session_id": session_id, "name": name, "env": dict(env or {}),
                        "action": request.action, "request_id": request.request_id}
        _log("running", "", action=request.action, request=request.request_id, agent=worker_name, session=session_id,
             account=account or "-", sign_in=int(sign_in))
        # A new agent has no name until it listens; the board shows it Starting until then.
        return {"state": "running", **({} if worker_name.startswith("run:") else {"worker_name": worker_name})}

    def held_sign_ins(self) -> dict[str, dict[str, Any]]:
        """The Run sessions whose login is still open, by request id: started with Sign in, inside their 15 minutes,
        whose recorded id still names the session and whose sign-in mark still reads 1. Only these take terminal input
        through the machine's own Card, and the machine's live connection stays open only while there is one
        (claude-e-main's limits for the sign-in terminal)."""

        held: dict[str, dict[str, Any]] = {}
        now = self.wall()
        for key, row in self.record.read().items():
            until = row.get("sign_in_until")
            rid = str(row.get("request_id") or "")
            if not key.startswith("run:") or not rid or not isinstance(until, (int, float)) or now >= until:
                continue
            session_id = str(row.get("session_id") or "")
            if not (_SESSION_ID.match(session_id) and self.tmux.has_session(session_id)
                    and self.tmux.name_of(session_id) == str(row.get("name") or "")):
                continue
            if self.tmux.option(session_id, SIGNING_OPTION) != "1":
                continue
            held[rid] = {"key": key, "session_id": session_id, "name": str(row.get("name") or ""),
                         "program": str(row.get("program") or ""), "project_ref": str(row.get("project_ref") or "")}
        return held

    def lapse_sign_ins(self) -> int:
        """Kill each Run session whose login is still open after its 15 minutes, by its recorded id, only when that
        id still names the recorded session and its sign-in option still reads 1 (claude-e-main's answer 4)."""

        killed = 0
        now = self.wall()
        for key, row in self.record.read().items():
            until = row.get("sign_in_until")
            if not isinstance(until, (int, float)) or now < until:
                continue
            session_id = str(row.get("session_id") or "")
            still = (_SESSION_ID.match(session_id) and self.tmux.has_session(session_id)
                     and self.tmux.name_of(session_id) == str(row.get("name") or ""))
            mark = self.tmux.option(session_id, SIGNING_OPTION) if still else ""
            if mark in ("1", OTHER_ACCOUNT):
                self.tmux.kill(session_id)
                killed += 1
                code = "work_agent_sign_in_other_account" if mark == OTHER_ACCOUNT else "work_agent_sign_in_lapsed"
                _log("lapsed", code, request=row.get("request_id") or "-", session=session_id)
                self._drop_unused_folder(row)
                self.record.put(key, None)
                continue
            self.record.put(key, {k: v for k, v in row.items() if k != "sign_in_until"})
        return killed

    def cancel(self, request: AgentRequest) -> dict[str, Any]:
        """End a Run whose sign-in is still open, when its person presses Cancel on the board. The Run is found by its
        own request id, and its session is killed by its recorded id only under the lapse's checks: the id still
        names the recorded session and its sign-in mark still reads 1 or another account. A Run past its sign-in runs
        the agent, which Stop ends; anything else is refused and nothing is touched."""

        for key, row in self.record.read().items():
            if not key.startswith("run:") or str(row.get("request_id") or "") != request.run_request_id:
                continue
            session_id = str(row.get("session_id") or "")
            still = (_SESSION_ID.match(session_id) and self.tmux.has_session(session_id)
                     and self.tmux.name_of(session_id) == str(row.get("name") or ""))
            if not still or self.tmux.option(session_id, SIGNING_OPTION) not in ("1", OTHER_ACCOUNT):
                break
            self.tmux.kill(session_id)
            if self.tmux.has_session(session_id):
                raise _refuse("work_agent_stop_timed_out", "The sign-in didn't stop.")
            self._drop_unused_folder(row)
            self.record.put(key, None)
            _log("cancelled", "", request=request.request_id, run=request.run_request_id, session=session_id)
            return {"state": "stopped"}
        raise _refuse("work_agent_cancel_not_signing", "That Run isn't signing in on this machine any more.")

    @staticmethod
    def _drop_unused_folder(row: Mapping[str, Any]) -> None:
        """A Run that ended in its sign-in never started its agent: the folder Run made for it, holding nothing but its own
        join file, is removed, so the same name can run again (the operator's Run at 08:14Z on 10 Dec 2026 was refused
        with work_agent_run_folder_taken). Only a direct child of the agent folder, never a link, never a folder with
        anything else in it; a folder that is not removable is left as it is."""

        from .host_config import is_inside

        folder = Path(str(row.get("folder") or ""))
        workspaces = Path.home() / ".kdcube" / "pb" / "workspaces"
        try:
            if (not folder.name or folder.parent != workspaces or folder.is_symlink() or not folder.is_dir()
                    or not is_inside(folder, str(workspaces))):
                return
            join = folder / JOIN_FILE
            if os.listdir(folder) != [JOIN_FILE] or join.is_symlink() or not join.is_file():
                return
            join.unlink()
            folder.rmdir()
        except OSError as exc:
            _log("noted", "work_agent_run_folder_kept", error=type(exc).__name__)
            return
        _log("removed", "", folder=folder.name)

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
        if self.tmux.name_of(session_id) != str(known.get("name") or "") or not self.tmux.runs(session_id, program):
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
        # A stopped agent keeps a mark with no session: its terminal then says it isn't running, not that the board never
        # started it. Every reader needs a recorded session id to act, so the mark starts, stops and reports nothing.
        self.record.put(key, {"stopped_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                              **({"folder": known["folder"]} if known.get("folder") else {})})
        _log("stopped", "", request=request.request_id, agent=channel.worker_name, session=session_id)
        return {"state": "stopped", "worker_name": channel.worker_name}

    # --- a start that ends at once -----------------------------------------------------------------------------------
    def confirm_start(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """W1356: after a start tmux accepted, watch the session for its first seconds. One that is gone by then is
        reported as failed with its reason, and its record is marked stopped, never left on Starting. Runs outside the
        one-at-a-time lock, so starts pressed together are each judged by their own session. Never raises."""

        started, out = dict(self.started), dict(payload)
        session_id = str(started.get("session_id") or "")
        if out.get("state") != "running" or not session_id:
            return out
        deadline = self.clock() + START_WATCH_SECONDS
        status, line = "", ""
        try:
            while True:
                if not self.tmux.has_session(session_id) or self.tmux.name_of(session_id) != started.get("name"):
                    break
                dead, status = self.tmux.ended(session_id)
                if not dead and self.clock() >= deadline:
                    self.tmux.keep_dead(session_id, False)
                    dead, status = self.tmux.ended(session_id)   # it may have ended just now: then it's an early exit
                    if not dead:
                        return out
                if dead:
                    # the pane kept after its program ended: how it ended, for the relay's own log; then the session
                    # goes, by its exact id
                    line = self.tmux.last_line(session_id)
                    self.tmux.kill(session_id)
                    break
                self.sleep(0.25)
        except Exception as exc:  # noqa: BLE001 - a watch that can't read tmux leaves the start as reported
            _log("noted", "work_agent_start_watch_failed", request=str(started.get("request_id") or "")[:200],
                 error=type(exc).__name__)
            try:   # never leave the pane kept: a later exit then ends the session as before
                self.tmux.keep_dead(session_id, False)
                dead = self.tmux.dead_session(session_id)
                if dead:
                    self.tmux.kill(dead)
            except Exception:  # noqa: BLE001 - best effort; a dead pane left anyway never counts as running
                pass
            return out
        conversation = str(started.get("conversation") or "")
        code = ("work_agent_resume_conversation_missing"
                if conversation and not self._conversation_found(started.get("env") or {}, conversation)
                else "work_agent_start_exited")
        worker_name = str(started.get("worker_name") or "")
        with _RECORD_LOCK:   # read, check and mark in one step: a newer start's row is never overwritten
            known = self.record.read().get(worker_name) or {}
            if str(known.get("session_id") or "") == session_id:
                self.record.put(worker_name, {"stopped_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                                              **({"folder": known["folder"]} if known.get("folder") else {})})
        _log("exited", code, action=str(started.get("action") or ""), request=str(started.get("request_id") or "")[:200],
             agent=worker_name, session=session_id, home=int(bool((started.get("env") or {}).get("CODEX_HOME"))),
             status=status or "-", last=json.dumps(line))
        return {"request_id": out.get("request_id", ""), "state": "refused", "code": code}

    # --- one request ------------------------------------------------------------------------------------------------
    def handle(self, raw: Mapping[str, Any]) -> dict[str, Any]:
        """The report payload for one request: running, stopped, or refused with its code. Never raises."""

        request_id = str(raw.get("request_id") or "")
        self.started = {}
        try:
            request = request_from(raw)
            if request.action == "resume":
                outcome = self.resume(request)
            elif request.action == "stop":
                outcome = self.stop(request)
            elif request.action == "cancel":
                outcome = self.cancel(request)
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
    @staticmethod
    def _accept_trust(account_folder: Path, workspace_root: str) -> None:
        """End-to-end rerun 2 (7 Dec 2026): Run records the agents' workspace root as trusted in that account's own
        Claude configuration, exactly W1167's scope (pb procedure install's accept_workspace_trust), so the new
        agent's folder below it never stops at the trust question; a folder its person marked not trusted stays so.
        Never anything wider (claude-e-main, review of #1259): ~/.kdcube also holds backups and Connection Hub state."""

        from .claude_settings import accept_workspace_trust

        if not workspace_root:
            return
        try:
            outcome = accept_workspace_trust(account_folder, home=Path.home(), folder=workspace_root)
            _log("trust", "" if outcome.get("state") == "trusted" else str(outcome.get("state") or ""),
                 changed=bool(outcome.get("changed")))
        except Exception as exc:  # noqa: BLE001 - the start goes on; the trust question is then the person's
            _log("trust", str(getattr(exc, "code", "") or type(exc).__name__))

    def _trust_resume_folders(self, argv: Sequence[str], cwd: str, env: Mapping[str, str]) -> None:
        """The operator's live Resume (7 Dec 2026 10:55Z): a hand-started agent resumed from the board stopped at
        Claude Code's trust question for a folder of its own --add-dir. Resume records as trusted, in the account
        that runs it, exactly the folders its recorded line already names (its folder and each --add-dir): the
        person chose them when starting it, and Resume adds none. A folder its person marked not trusted stays so."""

        account = str(env.get("CLAUDE_CONFIG_DIR") or "")
        for word in argv:
            if not account and str(word).startswith("CLAUDE_CONFIG_DIR="):
                account = str(word).split("=", 1)[1]
        if not account:
            return
        folders = [cwd] if cwd else []
        words = [str(word) for word in argv]
        folders += [words[i + 1] for i, word in enumerate(words[:-1]) if word == "--add-dir"]
        home = os.path.realpath(str(Path.home()))
        for folder in dict.fromkeys(f for f in folders if f and os.path.isabs(f)):
            # Review of #1279: an --add-dir isn't bounded like the agent's folder. One that contains the home folder
            # ("/", "/Users", home itself) would trust the whole disk or every user's home in that account, for every
            # later session there; it is skipped, and the trust question stays the person's.
            real = os.path.realpath(folder)
            if home == real or home.startswith(real.rstrip(os.sep) + os.sep):
                _log("trust", "work_agent_trust_folder_too_wide")
                continue
            self._accept_trust(Path(account), folder)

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
        signing = False
        try:
            env, account = self._account(kind, request.account, program)
        except DomainError as exc:
            if not request.sign_in or exc.code not in NOT_SIGNED_IN:
                raise
            if self.extra_person:
                raise _refuse("work_agent_sign_in_not_your_machine", NOT_YOUR_MACHINE) from exc
            made = self.account_folders(kind, request.account)
            env, account, signing = {ACCOUNT_ENV[kind]: str(made)}, account_hash(account_shape(request.account)), True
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
        if kind == "claude-code":
            self._accept_trust(folder_of_account, str(getattr(self.host, "effective_agent_workspace_root", "") or ""))
        script = run_script(kind, profile=self._board_profile(),
                            codex_home=str(folder_of_account) if kind == "codex" else "",
                            sign_in_email=account_shape(request.account) if signing else "")
        return self._start(request, f"run:{alias}", kind, alias, str(folder), [], folder=str(folder), env=env,
                           account=account, script=script, words=words, sign_in=signing)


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

    def _remember(self, request_id: str, payload: Mapping[str, Any], *, profile: str = "") -> None:
        rows = self._done()
        rows[request_id] = {**payload, "at": time.time(), "_profile": profile}
        self._write(rows)

    def _write(self, rows: dict[str, dict[str, Any]]) -> None:
        for old in sorted(rows, key=lambda key: float(rows[key].get("at") or 0))[:-self.KEEP]:
            rows.pop(old, None)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(rows, sort_keys=True), encoding="utf-8")
        os.replace(tmp, self.path)

    def _reported(self, request_id: str) -> None:
        rows = self._done()
        if request_id in rows and not rows[request_id].get("_reported"):
            rows[request_id]["_reported"] = True
            self._write(rows)

    def kept(self, profile: str, *, limit: int = 50) -> list[str]:
        """W1177 decision B: the requests whose outcome this relay holds for that Card and the board hasn't accepted
        yet, newest first (the board keeps such a request open while the Card lacks the report; claude-e-main's
        point 2). Kept in the file, so a restart keeps them; a request this relay never ran is never listed."""

        rows = self._done()
        ids = [key for key, row in rows.items() if str(row.get("_profile") or "") == profile
               and not row.get("_reported")]
        return sorted(ids, key=lambda key: float(rows[key].get("at") or 0), reverse=True)[:limit]

    def take(self, host: Any, requests: Sequence[Mapping[str, Any]], report: Callable[[Mapping[str, Any]], Any],
             *, runner: Callable[[Any], AgentRunner] = AgentRunner, extra_person: bool = False,
             profile: str = "") -> list[Any]:
        import asyncio
        import functools

        if extra_person:   # W1177: the requests another person's Card read on this machine
            runner = functools.partial(runner, extra_person=True)

        started = []
        done = self._done()
        for raw in requests:
            request_id = str(raw.get("request_id") or "")
            if not request_id or request_id in self._running:
                continue
            self._running.add(request_id)
            stored = done.get(request_id)
            payload = {k: v for k, v in stored.items() if k != "at" and not k.startswith("_")} if stored else None
            task = asyncio.get_running_loop().create_task(self._one(host, raw, payload, report, runner, profile))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
            started.append(task)
        return started

    async def _one(self, host: Any, raw: Mapping[str, Any], payload: Mapping[str, Any] | None,
                   report: Callable[[Mapping[str, Any]], Any], runner: Callable[[Any], AgentRunner],
                   profile: str = "") -> None:
        import asyncio

        request_id = str(raw.get("request_id") or "")
        try:
            if payload is None:
                agent = runner(host)
                async with self._lock:   # one request at a time on this machine
                    payload = await asyncio.get_running_loop().run_in_executor(None, agent.handle, raw)
                    # remembered before the watch, so a relay restart inside it never runs the start a second time
                    self._remember(request_id, payload, profile=profile)
                # W1356: a start that ends at once is reported as failed; watched outside the lock, so other starts
                # pressed with it don't wait behind it
                confirm = getattr(agent, "confirm_start", None)
                if callable(confirm):
                    payload = await asyncio.get_running_loop().run_in_executor(None, confirm, payload)
                self._remember(request_id, payload, profile=profile)
            else:
                _log("resent", "", request=request_id[:200], state=str(payload.get("state") or ""))
            try:
                await report(payload)
            except Exception as exc:  # noqa: BLE001 - the board lists it again; the stored report is sent then
                _log("report_failed", str(getattr(exc, "code", "") or type(exc).__name__), request=request_id[:200])
            else:
                self._reported(request_id)
        finally:
            self._running.discard(request_id)

    async def run_here(self, host: Any, raw: Mapping[str, Any], *,
                       runner: Callable[[Any], AgentRunner] = AgentRunner,
                       take: Callable[[], bool] | None = None) -> dict[str, Any] | None:
        """W1355: one request asked on this machine (pb agents resume|stop), under the same one-at-a-time lock as the
        board's, and watched as a board start is. Its answer goes back to the pb that asked; the board hears nothing
        (no request of its own) and shows the session from the record, as for any start of this relay. ``take`` claims
        the request inside the lock, right before it runs; when it fails (its pb withdrew it while it waited behind
        another request) nothing runs and None is returned."""

        import asyncio

        agent = runner(host)
        async with self._lock:
            if take is not None and not await asyncio.to_thread(take):
                return None
            payload = await asyncio.get_running_loop().run_in_executor(None, agent.handle, raw)
        confirm = getattr(agent, "confirm_start", None)
        if callable(confirm):
            payload = await asyncio.get_running_loop().run_in_executor(None, confirm, payload)
        return dict(payload)

    async def aclose(self) -> None:
        for task in list(self._tasks):
            task.cancel()


__all__ = ["Dispatcher", "ACTIONS", "AgentRequest", "AgentRunner", "Record", "REPORT_ACTION", "Tmux", "is_program",
           "program_of", "request_from"]
