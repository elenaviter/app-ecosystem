---
id: project-board.worker-reference.first-run
title: First Run
summary: Guide a user from an absent or unconfigured pb command to one attending worker by following the state and next action reported by the client.
tags: [procedure, project-board, worker, setup]
keywords: [pb status, install, setup, relay, enroll, authorize, attend]
see_also: []
---

# First Run: Guide The User To A Working Worker

Read this when the user asks you to use this skill and `pb status` does not
report `session_attending`, or when `pb` is not installed yet. The user may be
new to Project Board. Your job is to make each step obvious: say what it is,
ask for what only the user knows, propose one command, run it after they
approve, and read the state again.

## Read The State First

```bash
pb status --runtime-kind <codex|claude-code> --runtime-session-id <this session id>
```

It is read-only, calls no server, and works before anything is configured.
It returns `state`, the machine's targets and relay, this session's enrollment
and projects, and `next`: the step, the command, and whether it needs the
user's approval (`approval: user`) or none. Act on `next` and run `pb status`
again after each step, because each step changes what the next one is.

## One Session Sets Up, Then Becomes The Worker

The person starts this session as the worker from the words the README and
the board's **Set up on a machine** dialog give them. The same words, and what
the person and the agent each do, have one home: PM Center's package wiki page `knowledge:wiki:agents-and-machines/connect-an-agent-on-a-machine` (on the board: PM Center, Project Knowledge, package scope; the installed client does not carry the package's wiki). At the machine, a terminal tab is enough: the agent runs while the tab stays open. Over ssh, use tmux, so the agent keeps running when the connection drops.

**Probe first, reuse what exists** (W1139; the operator, 4 Dec 2026: "why it
ever may want to set it up again? it should have been make a proba and if
something exist simply use it!"). `pb status` names the profile in use
(`target`) and whether its relay runs. When this board is already a profile on
the machine with a running relay, never run `pb setup` or `pb relay-service
install` again: go straight to enrolling this session, which `next` names. A
machine with more than one profile lists them in the `work_profile_unknown`
answer to `pb status --profile <any name>`; run this session with
`PB_PROFILE=<name>` for this board's. Ask the person only when two existing
profiles could both be this board, and name them.

**What the person does, and what the board and the agent then do by themselves,**
is the wiki page's, not this procedure's: give it from there. Until the installed
package carries that page, use the words of the board's **Set up on a machine**
dialog. The operator, 4 Dec 2026: "why i am as a user mus tdo anything? no i dont".

At the machine: a terminal tab

```bash
ALIAS=<name>@<machine>
ACCOUNT=<your Claude account email>
mkdir -p "$HOME/.kdcube/pb/workspaces/$ALIAS" "$HOME/.claude-accounts/$ACCOUNT" && cd "$HOME/.kdcube/pb/workspaces/$ALIAS" && env CLAUDE_CONFIG_DIR="$HOME/.claude-accounts/$ACCOUNT" claude --add-dir "$HOME/.kdcube" --dangerously-skip-permissions --disallowedTools AskUserQuestion
```

Over ssh: in tmux

```bash
ALIAS=<name>@<machine>
ACCOUNT=<your Claude account email>
tmux new-session -d -s "$ALIAS" "mkdir -p ~/.kdcube/pb/workspaces/$ALIAS '$HOME/.claude-accounts/$ACCOUNT' && cd ~/.kdcube/pb/workspaces/$ALIAS && env CLAUDE_CONFIG_DIR='$HOME/.claude-accounts/$ACCOUNT' claude --add-dir ~/.kdcube/pb/workspaces --dangerously-skip-permissions --disallowedTools AskUserQuestion; exec $SHELL -l"
tmux attach -t "$ALIAS"
```

and says "Use the problem-board-worker skill. Check this machine's Project
Board setup, reuse what is there and set up only what is missing, then enroll
this session as a Project Board worker with alias <name>@<machine>", with the
same name as in ALIAS. Edit only the ALIAS and
ACCOUNT lines, for example ana@mint and ana@example.com. Use letters, digits,
'-' and '@' in ALIAS: tmux does not allow '.' and ':' in a session name. ACCOUNT is the Claude
account the agent works under: its folder `~/.claude-accounts/<email>` holds
that account's own login, settings, skill and history, and the first start in
a new folder asks for that login once. When pb is installed on this machine,
install the skill into that folder with `pb procedure install --target
claude-code` from this session (it installs into the session's own
`CLAUDE_CONFIG_DIR`); `pb worker listen` checks that the folder is logged in to
the ACCOUNT account, and `pb worker claude-profile status` shows it. This session sets the machine up and then enrolls: whatever
session enrolls becomes the worker. `--add-dir ~/.kdcube/pb/workspaces` gives it the
agents' workspace root (its own folder and the other agents' on this machine; pb reads its own state), `--dangerously-skip-permissions` lets it work without a person
at the keyboard, and `--disallowedTools AskUserQuestion` makes it ask through
the board once enrolled. Running unattended, it still shows each command and
waits for the person's yes in the conversation. The flags and a start script
for a host are in add-a-worker-host step 9.

**A session started without that line** (it asks for permissions) does not enroll: it may help with setup, and then gives the
person that start line and sentence, word for word, and stops. Such a session
asks once to "Read outside the working directories" when it opens this skill;
tell the person to answer "Yes, keep allowing reads outside the working
directories".

## Find `pb`

`pb procedure install` records the `pb` that installed this skill in
`installed-by.json` beside `SKILL.md` (its path, version and Python). Until
`~/.local/bin/pb` exists, run `pb` by that path, wherever the person
installed it, instead of searching fixed folders. After `pb source
use-release`, use `~/.local/bin/pb`.

## `prepare_machine`: This Machine First

`pb status` checks the machine's prerequisites for its operating system and
lists them under `machine.prerequisites`. On a machine not configured yet, a
missing one is named in `next.before` (`step: prepare_machine`): handle it
before `next.step`. Each item says why it
is needed, what still works without it, and the exact fix line. On headless
Linux they are Python with `venv`, a `hashlib` that builds BLAKE2, `git`,
`tmux`, linger (`loginctl enable-linger`), the systemd user manager and a
usable keyring; on macOS, Python, a `hashlib` that builds BLAKE2, `git`, `tmux`
and the login keychain. A Python whose `_blake2` module cannot load (for
example a pyenv Python linked to a Homebrew `libb2` that is not installed)
makes every `pb` command print `blake2b` and `blake2s` tracebacks first; the
`hashlib` item names its fix, and `pb source use-release` refuses to activate a
release on such a Python (W933).

When an item has `needs_admin: true`, say so plainly: the fix needs an
administrator, **any administrator account on this machine can run it** (for
example after `su - <admin-user>`), and the person's own account does not need
to be one. Say what works without it (`without_it`): without `tmux` agents
run only while their terminal is open; without linger the relay stops when the
person's last session closes. Then run `pb status` again.

**The keyring item on headless Linux (W558).** Its fix line is the unlock of
add-a-worker-host step 6; give the person exactly that step's three blocks
(unlock, check, reset) and nothing else:

- Tell them before they type: it asks for the password store's password and
  shows nothing while they type; it is the password the store was created
  with (the first unlock on this machine); they keep it, and they unlock again
  after every reboot of the machine, never otherwise.
- Never give another keyring command of your own, and never restart or kill a
  keyring service yourself: on host mint (2026-10-05) an improvised
  `gnome-keyring-daemon --unlock` and an unasked unit restart made the store
  unusable before the procedure's line was even tried.
- After the unlock, the check must print `True`. When it fails twice, stop,
  change nothing, and report what each line printed to the coordinator.
- A relay that was already running picks the unlock up on its next attempt,
  within about a minute, with no restart. A client older than this change
  needs the relay restarted once after the unlock (the host's operator
  approves: `systemctl --user restart kdcube-problem-board-relay-*.service`).

## Tell The Person Plainly

Instructions the person must act on stand alone at the end of your reply,
after any tool output, as a short numbered list with the exact commands. A
step buried among tool results is a step the person does not see.

## What The Setup Coordinates Mean

| value | what it names |
| --- | --- |
| target name (`--target-id`) | this machine's short, stable label for one KDCube deployment; the deployment never receives it |
| endpoint (`--endpoint`) | the real governed Project Board MCP address on that deployment |
| tenant and platform project | the KDCube deployment coordinates that host the Project Board app; `pb setup` reads both from the endpoint's path, so `--tenant` and `--platform-project` are only for a check (a value that differs is refused as `work_setup_scope_mismatch`) |
| host ID (`--host-id`) | the stable logical identity of this machine, published with its workers |
| host label (`--host-label`) | the machine's readable display name |
| allowed root (`--allow-root`) | a local directory workers on this machine may address |

The target name keys an isolated local tree under
`~/.kdcube/client-runtime/problem-board/targets/` and the default pointer used
by commands without `--config`. A second deployment gets a second target and
therefore separate relay configuration, profiles, mail field, logs, and client
source selector. It is not a remote identity and does not replace the host ID.

The target name is also the machine's name for that deployment's **KDCube
profile**. Every host command takes `--profile <name>`, and a session
takes `PB_PROFILE=<name>` from its environment. A command picks its deployment
in this order: `--config <path>`, `--profile <name>`, `PROBLEM_BOARD_CONFIG=<path>`,
`PB_PROFILE=<name>`, then the machine default pointer. An unknown or ambiguous
name is refused, never answered with the default. Setting up another target
keeps the existing default unless `pb setup --make-default` is given. A KDCube
profile is not the Card authorization profile that
`pb worker authorize <profile> --device` takes. The add-a-worker-host procedure has the second-KDCube steps.
This section is the owning definition; setup guides point here rather than
restating the meanings.

## `pb` Is Not Installed

`pb` is the console command in the `project-board` distribution. There are two
ways to install it, and the operator names which applies to this machine:

- **A team host** (a maintainer's machine, or a worker host of a team that
  runs its own KDCube) installs the four-package client family from a clean
  export of an approved App Ecosystem commit, and selects that commit with
  `pb source use-code`. This is what the section below shows.
- **A user of a published release** installs the approved `project-board`
  version from the package index and selects it with `pb source use-release`.
  This is the shorter path under "From the published package". Updating and
  rolling back later, and `pb source versions`, are in
  [install, update, roll back pb](repo:app-ecosystem/products/project-board/packages/project-board/src/project_board/procedures/install-update-rollback.md).

Neither path reads a repository checkout at run time, and both end with
`pb procedure install`, which puts this skill on the machine.
Both paths create one complete environment below
`~/.kdcube/client-runtime/tools/problem-board/releases/<release-id>/venv` and
atomically select it through `releases/current`. The generated
`~/.local/bin/pb` launcher executes that current environment. The owning
switch updates every configured target receipt and every installed relay as one
host transaction. The rollback, retention, and migration contract is in
[runtime actions](runtime-actions.md#one-complete-host-release).

For a team host, ask for the App Ecosystem repository path and full commit, then propose
the source install and selector from [runtime actions](runtime-actions.md).
The install is one dependency resolution over all four first-party package
paths:

```bash
APP_REPOSITORY=<app-ecosystem>
APP_COMMIT=<full-app-commit>
APP_EXPORT=$(mktemp -d)
test "$(git -C "$APP_REPOSITORY" rev-parse "$APP_COMMIT^{commit}")" = "$APP_COMMIT"
git -C "$APP_REPOSITORY" archive "$APP_COMMIT" | tar -x -C "$APP_EXPORT"

python3 \
  "$APP_EXPORT/products/project-board/packages/project-board/scripts/install_from_source.py" \
  --source-root "$APP_EXPORT"
"$HOME/.local/bin/pb" procedure install --target codex --target claude-code
```

Installing a command and a procedure changes the user's machine, so ask before
either command. Use only the targets they run. The source installer creates and
smokes the first release environment, makes it current, and installs launcher
version 2. Its one `pip install` invocation resolves all four first-party
distributions and their third-party dependencies; the client needs no KDCube
source (W322). The repository is the input to the clean export and never
becomes a runtime import path. After selection, `pb source status` reports the
release ID, the full commit, all four package trees, and the source loaded by
the relay.

### From the published package

The `project-board` distribution is published to the package index. Do not
ask the person for "the approved version": they do not know it. Propose the
newest published one, from the `pb` that installed this skill (see Find `pb`),
and ask for a yes:

```bash
<installing pb> source versions
```

Then propose, and run it after they approve:

```bash
python3 -m venv "$HOME/.local/share/project-board-bootstrap"
"$HOME/.local/share/project-board-bootstrap/bin/python" -m pip install "project-board==<version>"
"$HOME/.local/share/project-board-bootstrap/bin/pb" status
```

This temporary bootstrap exists to run `pb setup` and the first
`source use-release` after the target config exists. That source action builds
and smokes the exact release plus its complete dependency graph, activates it,
and installs `~/.local/bin/pb`. Verify the launcher and relay as described
below, and run the second `procedure install`, with `~/.local/bin/pb` (step 5
of `machine_not_configured`), before the temporary bootstrap is deleted: until
then the skill and the Claude Code status line and hooks still run the
bootstrap's `pb`. That install names each entry it repoints, with the command
it ran and the one it runs now (`claude_code_settings.changes`), so a repoint
is not a user's entry replaced. Only then may the bootstrap be deleted. The team host path and
this one meet at `pb setup`, which the `machine_not_configured` section covers.

## `machine_not_configured`

Explain in a few sentences: a Project Board server is one KDCube deployment,
reached at an endpoint URL, holding its boards under a tenant and a project.
This machine needs to know which one, and it runs one small background relay
that carries messages between the agents here and that server.

When `next.step` is `configure_target`:

1. Ask for the endpoint only. It comes from **Set up on a machine** in the
   board's top bar in the Project Board web app (it needs no project), filled
   in and copyable: ask them to copy it. Without the panel, ask for the
   endpoint URL, the address ending in `/public/mcp/problem_board`, as this
   machine reaches it. The endpoint names the tenant and the platform project,
   so do not ask for them: `pb setup` reads them from its path, and refuses an
   address that is not a board bundle path as `work_setup_endpoint_not_bundle`.
   `pb setup` checks that the endpoint answers as the board's MCP
   and writes nothing when it does not: `work_setup_endpoint_not_board` (an
   address that is not the board's MCP, for example a `worker_stream` address
   copied from another machine's config) or `work_setup_endpoint_unreachable`
   (this machine cannot reach it). Ask for the address again; never pass
   `--no-verify-endpoint` without the person's yes.
2. Say that the target name is only a local label they choose, and suggest one.
   The host id and host label name this machine, and they choose those too.
3. Ask which folders agents on this machine may work in. Those become
   `--allow-root` values.
4. Show the one `pb setup` command with their values and run it after they
   approve.
5. Select the same reviewed source that provided the bootstrap, now that the
   target configuration exists. A team host runs the code action:

   ```bash
   pb source use-code \
     --repository <app-ecosystem> --ref <full-app-commit> \
     --expect <full-app-commit>
   pb source status
   ```

   A published-package host runs the release action through its temporary
   bootstrap, then uses the generated host launcher:

   ```bash
   "$HOME/.local/share/project-board-bootstrap/bin/pb" source use-release \
     --expect-version <version>
   "$HOME/.local/bin/pb" --version
   "$HOME/.local/bin/pb" source status
   "$HOME/.local/bin/pb" procedure install --target codex --target claude-code
   ```

When `next.step` is `install_relay`: say that the relay runs in the background
for this user account and starts with the machine. Propose
`pb relay-service install` and run it after they approve.

## `relay_stopped`

The machine is set up and its relay is installed, but the relay is not
running. Someone may have stopped it on purpose, so say that it is stopped
and ask before proposing `pb relay-service start`. Do not reinstall it.

## `session_not_attending`

The machine is set up. List the configured targets from `pb status` by their
labels, and if there is more than one, ask which server this session should
work with.

- `enroll_session`: ask what this worker should be called on the board (the
  alias is only a display name), then run `pb worker listen` with this
  session's identity. It needs no approval.
- `authorize_profile`: the person who approves this worker lets it act for
  them. Give them the exact `pb worker authorize <profile> --device` from
  `next.command` to run in their own terminal. It prints a link and a short
  code: they open the link on their own device, signed in to their own
  account, and enter the code, while the host CLI keeps the private device
  code and writes the resulting credential to its native store. Always keep
  `--device` (operator, 2026-09-26): the person approving owns the Card and
  may not be the one signed in to the browser this host would open, a second
  person or another account. A pasted callback link does not work in another
  browser; the device link and code do. Why: on 2026-09-26 a second person's
  enrollment opened the first person's browser session. Device login has no
  callback or tunnel fallback (operator, 2026-09-30): when it fails, report
  its named refusal code to the operator and change nothing.
  After asking, confirm the approval yourself: `pb worker inspect` shows the
  Card active and `next` moved past `authorize_profile`. Check a few times at
  the person's pace, then continue on your own; do not wait to be told
  "done".
  The same step appears for a worker that used to work and whose credential
  the relay can no longer use (its channel is `pending_authorization`). Then
  the command reconnects the worker to the Card it already has.
- `attend_project`: this machine is connected. Say so in the panel's words:
  "When your agent says it is enrolled and attends no project, this machine is connected. Continue with Part 2 to connect it to a project."
  Projects link workers on the board itself: ask which project they want
  this worker in, and point them to Part 2 (next section). Then run
  `pb status` again.
- `channel_disabled`: the operator turned this worker's channel off on this
  machine. Say so and ask them whether it should come back.

## Part 2: Connect To A Project

Part 2 of the board's **Set up on a machine** dialog, **Connect to a
project**, is the person's choice on the board, not instructions to you. Its
steps, word for word as the dialog shows them:

1. **Pick the project**
2. **Add the agent**
3. **What you will see**: "The board tells your agent it was added, and the agent connects the project's repositories on this machine by itself. Each repository shows below as the agent reports it."

The person says nothing to you for this (the operator, 4 Dec 2026: "my only
action is to start it and send it invite prompt and get the authorization link
from it and run it in borwser. the rest must happen automatically (nad it
does)."). When the board tells you that you were added to a project, run:

```bash
pb worker connect-project --format brief
```

It sets up every repository on the project card in `<workspace>/<alias>`,
the journal repository included, and names one state each (`connected[]`).

**Your owner's GitHub key comes first** (W371, [GitHub access for
agents](repo:app-ecosystem/products/project-board/docs/github.md)). For each
GitHub repository the command asks Connection Hub for your owner's key; each
row's `github_key` reads `ready` or the reason it is not. When it is ready, a
new clone is made over HTTPS, an existing one's origin moves to HTTPS
(`origin_switched: ssh_to_https`; fetch and push), and every clone gets `pb worker git-credential`
as its credential helper for github.com, and your commits carry your owner's
My Card email (`pb worker context` then names it with `source:
owner_github_key`). No token is stored: git asks the helper each time. Open
pull requests with `pb worker gh -- pr create ...`. The key needs three
things, each refused by name when missing:

- your owner linked GitHub on their My Card for this project
  (`github_not_linked`), with a commit email set there (`commit_email_not_set`),
  and their GitHub connection still works (`github_reconnect_required`);
- your Card holds **Use GitHub** (`card_denies`), and you attend the project
  (`not_attending`);
- the repository is on the project card (`repository_not_on_card`) and the
  GitHub App is installed on it (the My Card coverage names the link).

Tell your owner the refusal's words. **There is no fallback** (W1098; the
operator, 2 Dec 2026, on the deploy-key fallback: "ohh yes remove that
backdoor"): no deploy key, SSH route or other credential stands in for the
key, even when this machine's SSH would reach the repository.

- `reachable`: cloned over HTTPS with the key, or fetched and fast-forwarded.
  A clone on another branch than the default one, or detached, is only fetched
  and stays where it is (`action: fetched`, `left_on`); the command never
  switches your branch.
- `needs_github_grant`: a GitHub repository this project's key does not serve
  yet. Nothing is cloned. Its `reason` is the grant step, with the key's own
  answer: tell the person that one step, in one line (the dialog then shows
  the key step under the repository). When they say it is granted, run the
  command again. An old SSH clone is reported the same way
  (`origin: ssh_not_used`), left as it is and never fetched or pushed over SSH.
- `unreachable`: with its reason. A local repository (a folder path or
  `file://`) whose folder is not on this machine reads "local to another
  machine"; a remote that is not on GitHub needs the operator's access.
- `left_unchanged`: the folder holds another repository, uncommitted work, or
  a history that does not fast-forward. Nothing is forced; tell the
  coordinator.

If this agent will coordinate the project, its machine needs one opt-in, once
per machine, by the operator: `pb host configure --add-control-kind project.file.edit`
(add-a-worker-host step 3). Without it the card refuses file edits and names
the command. The operator also presses **Fit to role** on this agent's row in
**Team > Agents**, and checks that its receipts say applied: it gives its Card the coordinator shape (the coordinator
profile).

It then sets the project's commit identity in each clone and reports the
workspace, so the panel shows each repository as reachable, or "not reachable
yet" with the reason ("needs this project's GitHub grant"). Each GitHub
repository also says whether you can open pull requests there
(`pull_requests`): `ready`, `missing` with the reason, or `not_applicable`.
With your owner's key it reads `ready` via `pb worker gh`. When it is
`missing`, the key has not answered: tell your owner the `github_key` reason,
and until then push your branch and ask the coordinator to open the pull
request, with the branch, base and title.

## `session_reconnecting`

The worker is enrolled and authorized, but the relay is reconnecting its
channel after a failure, so it cannot reach the board right now.
`session.connection` names the last error, the attempt count and the next
attempt time, and `next.step` is `wait_for_reconnect`. Say that in one
sentence and wait: the relay retries on its own. An accepted connection whose
handshake timed out is retried within seconds (up to a minute). A runtime
that is not there (`oauth_challenge_not_advertised`,
`oauth_mcp_endpoint_unreachable`, `oauth_profile_lock_timeout`, a refused
connection) is retried every ten
seconds for fifteen minutes, then once a minute, and a relay restart retries
it at once. Other failures keep the normal backoff, up to thirty minutes.
A relay restart tries a channel refused for a transient reason (for example
`data_bus_connect_refused`) once at once, whatever its backoff, because a relay
is usually restarted after the server was fixed. If that attempt fails, the
channel returns to its own schedule, never a faster one. A credential the
server refused (`oauth_token_request_failed` answered with `invalid_grant` by a
revoked refresh family, a revoked or unknown Card) stays parked across restarts
until `pb worker authorize` gives it a new credential. The same code answered
by a token endpoint that was down (a 5xx) is tried at once like any transient
refusal. The relay log names each
channel's decision at start: `attempted`, `kept_backoff` or `parked_permanent`.
Until then `pb coordinate`
refuses at once with `work_coordinate_channel_reconnecting`. Why: a worker
that cannot reach the board should learn that at once, not after a 90-second
deadline behind "the relay did not claim the operation".

When the channel shows `pending_authorization` but the agent is authorized,
attends at least one project and has no credential refusal on record,
`next.step` is `wait_for_recheck` with no command: the relay checks that Card
again by itself within a minute. Say so in one sentence and wait; never run an
authorize for it (W1140).

## `session_attending`

This state means the channel works (`active`) and the worker attends a
project. Say which server (target label and endpoint), which project, and
which worker this session is, in one or two sentences, and stop. The rest of
this skill takes over from here.

## A Claude Code Worker Session Asks Through The Board

A Claude Code session that works on the board starts without the interactive
prompt tool, so every question for the operator goes through the board
(collaboration Rule 11):

```bash
cd "$HOME/.kdcube/pb/workspaces/$ALIAS" && env CLAUDE_CONFIG_DIR="$HOME/.claude-accounts/$ACCOUNT" claude \
  --add-dir "$HOME/.kdcube" \
  --dangerously-skip-permissions \
  --disallowedTools AskUserQuestion
```

That is the official start command for every agent; the agent's card gives the complete resume line, which names the same account folder and the absolute `claude` program. A person follows [enroll an agent](repo:app-ecosystem/products/project-board/packages/project-board/src/project_board/procedures/enroll-an-agent.md), which also gives the Codex command.

The flag applies to that one session, and the user's other Claude Code
sessions keep their prompts. A session that is already running picks it up on
its next start. The user starts the session: propose the command, and the user
runs it.

## Claude Code Says When It Is Out Of Tokens

The board shows each worker's usage limit as the runtime itself reports it,
never inferred from silence (W26). Codex needs nothing: the relay reads the
session's rollout file. Claude Code has no such file, so two lines in the
user's Claude Code settings hand the state to the relay through
`pb worker limit-state`, which records it and prints one status line:

```json
{
  "statusLine": {"type": "command", "command": "pb worker limit-state"},
  "hooks": {"StopFailure": [{"matcher": "rate_limit|billing_error|account_on_hold|authentication_failed|oauth_org_not_allowed|overloaded|server_error", "hooks": [{"type": "command", "command": "pb worker limit-state --source stop-failure"}]}]}
}
```

The status line command receives Claude Code's JSON (`rate_limits.five_hour`
and `seven_day`, each with `used_percentage` and `resets_at`) after every
response. The hook fires the moment a turn ends on an error that stops the
session, and the board names it:

| Error | Card shows |
| --- | --- |
| `rate_limit` | rate limited |
| `billing_error`, `account_on_hold` | out of tokens (the account is out of credits) |
| any other | stopped, with the error's name |

Why every error: on 2026-09-23 a worker ran out of credits and its card said
nothing, because the hook matched `rate_limit` only.

`pb procedure install --target claude-code` merges these lines, and the Stop
hook below, into the user's settings with this host's full path to `pb`: it
keeps every other key, keeps a copy of the file before it writes, changes
nothing on a second run, and reports what it did. A user who already has a
status line command keeps it: the install names it and leaves it, and the user
pipes the same JSON into `pb worker limit-state` from it.

Verify on each host where a Claude Code worker runs: after the next response
in the worker session, the status line shows `usage ok (...)` and the worker's
card on the board shows a limit line. A card that says `limit not reported`
means the settings are missing or `pb` did not run.

## A Claude Code Worker's Turn Ends With Its Watch Running

The watch that lets board mail wake a Claude Code session ends after 30
minutes, and re-arming it is the session's job. On 2026-09-18 two workers
skipped it and were silent for hours. A Stop hook checks at the end of every
turn (W182), in the same `hooks` object as the StopFailure hook above:

```json
{
  "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "pb worker stop-guard"}]}]}
}
```

When the session is an attending worker and no `pb worker watch` runs for it,
the hook blocks the stop once and names the exact commands that re-arm the
watch. Every other Claude Code session on the host, a detached worker, a stop
that already followed a block, and any failure inside the hook end normally.
`pb procedure install --target claude-code` adds this hook with the lines
above.

Verify once per host: stop the watch in a worker session and end a turn. The
turn continues with the hook's re-arm message.

## What Stays The User's

Setup, the relay install, browser consent and project membership are the
user's decisions. You guide and propose, and you run a command that needs
approval only after they give it. You never invent an endpoint, tenant,
project, profile or path, and you never ask for or handle a password or token.
