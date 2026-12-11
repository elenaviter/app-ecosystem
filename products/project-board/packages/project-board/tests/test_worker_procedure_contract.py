"""The worker procedure package: one assertion per rule that stays.

The skill is condensed knowledge the model reads every time (operator ruling,
2026-09-18). Every rule is here as a short phrase so a rewrite that drops or
softens it fails, and nothing here pins story text, which the skill no longer
carries. Situational procedures live in references opened by one
if-this-read-that line each, and the package manifest ships them.
"""

from __future__ import annotations

import os
import re
import shlex

import json
from pathlib import Path

import pytest

from project_board.client.procedures import (
    source_package,
    source_package_path,
    source_revision_ledger_path,
)
from procedure_reference import reference_text


PACKAGE_ROOT = Path(__file__).resolve().parents[1]
PROCEDURE_ROOT = source_package_path()
OPERATIONAL_PROCEDURE_ROOT = PACKAGE_ROOT / "src" / "project_board" / "procedures"
OPERATIONAL_PROCEDURES = {
    "add-a-worker-host.md",
    "agent-worker.md",
    "claude-account-profiles.md",
    "create-a-project.md",
    "first-time-setup.md",
    "install-update-rollback.md",
    "live-acceptance.md",
    "local-worker-session.md",
    "enroll-an-agent.md",
    "operator.md",
    "testing.md",
}


def _read(relative: str) -> str:
    return reference_text(PROCEDURE_ROOT / relative)


def _words(text: str) -> str:
    return " ".join(text.split())


REVISION_LEDGER = source_revision_ledger_path()


def _repository_root() -> Path:
    current = PACKAGE_ROOT
    while current != current.parent:
        if (current / "products").is_dir() and (current / "packages").is_dir():
            return current
        current = current.parent
    raise AssertionError("the app-ecosystem repository root was not found above the package")


KDCUBE_MAINTAINER_PROFILE = "products/kdcube/procedures/runtime-profile-maintainer.md"


def _profile() -> str:
    """The KDCube maintainer runtime profile, where the KDCube commands live (W262 PR 2)."""
    return (_repository_root() / KDCUBE_MAINTAINER_PROFILE).read_text(encoding="utf-8")


def test_project_board_owns_its_operational_procedures() -> None:
    present = {
        path.name
        for path in OPERATIONAL_PROCEDURE_ROOT.glob("*.md")
        if path.is_file()
    }
    assert present == OPERATIONAL_PROCEDURES
    for name in OPERATIONAL_PROCEDURES:
        text = (OPERATIONAL_PROCEDURE_ROOT / name).read_text(encoding="utf-8")
        assert "id: app-ecosystem.project-board.procedure." in text
        assert "id: applications.playground.problem-board.procedure." not in text


REQUIRE_REVISION_RECORDED = "PB_REQUIRE_REVISION_RECORDED"
UNRECORDED_REASON = "procedure changed; the merger sets the revision"


def _revision_recorded(package: dict, ledger: dict) -> None:
    """Fail, or skip on an author's head, when the content is not recorded.

    Authors never bump the revision; the merger sets it at merge time
    (coordinator.md, Merge). A head whose content differs from its revision's
    ledger entry therefore skips, and the merger's run after the bump commit
    sets PB_REQUIRE_REVISION_RECORDED=1, which turns the skip into a failure.
    """

    revision = package["revision"]
    recorded = ledger.get(revision)
    assert recorded is not None, (
        f"revision {revision} is not in {REVISION_LEDGER.name}; add "
        f'"{revision}": "{package["source_digest"]}"'
    )
    if recorded == package["source_digest"]:
        return
    if os.environ.get(REQUIRE_REVISION_RECORDED, "").strip() == "1":
        pytest.fail(
            f"the package content changed under revision {revision}; set the next "
            f"revision in package.json and record "
            f'"<revision>": "{package["source_digest"]}" in {REVISION_LEDGER.name}'
        )
    pytest.skip(UNRECORDED_REASON)


def test_package_content_is_recorded_for_its_revision() -> None:
    """A content change under an unchanged revision fails here.

    Why: installed copies compare revisions, so an edit that keeps the
    revision is invisible to every session that already installed it. On
    2026-09-22 the W257 edits to SKILL.md and first-run.md were committed under
    2026.09.22.4, which claude-main had installed minutes earlier, so no worker
    received them. The ledger records the source digest of each revision; a
    changed package needs a new revision and a new ledger line.
    """

    _revision_recorded(
        source_package(), json.loads(REVISION_LEDGER.read_text(encoding="utf-8"))
    )


def test_an_unrecorded_revision_skips_on_an_author_head_and_fails_for_the_merger(monkeypatch) -> None:
    package = {"revision": "2026.01.01.1", "source_digest": "new"}
    monkeypatch.delenv(REQUIRE_REVISION_RECORDED, raising=False)
    with pytest.raises(pytest.skip.Exception, match=UNRECORDED_REASON):
        _revision_recorded(package, {"2026.01.01.1": "old"})
    monkeypatch.setenv(REQUIRE_REVISION_RECORDED, "1")
    with pytest.raises(pytest.fail.Exception, match="changed under revision 2026.01.01.1"):
        _revision_recorded(package, {"2026.01.01.1": "old"})
    _revision_recorded(package, {"2026.01.01.1": "new"})
    with pytest.raises(AssertionError, match="is not in"):
        _revision_recorded(package, {})


def test_package_manifest_ships_every_reference_the_skill_opens() -> None:
    package = json.loads(_read("package.json"))
    skill = _read("SKILL.md")
    # The content-ledger test owns revision checks; this checks shipped refs.
    assert package["entrypoint"] == "SKILL.md"
    references = set(package["references"])
    # W563: coordinator.md and collaboration.md are indexes over one module
    # per section; each module is declared and linked from its index.
    modules = {reference for reference in references if reference.count("/") == 2}
    for module in modules:
        index = module.rsplit("/", 1)[0] + ".md"
        assert index in references, module
        assert f"]({module.split('/', 1)[1]})" in _read(index), f"{index} links {module}"
    references -= modules
    assert {module.split("/")[1] for module in modules} == {"coordinator", "collaboration"}
    assert references == {
        "references/identity-and-authorization.md",
        "references/delivery-and-recovery.md",
        "references/claude-code-wake.md",
        "references/project-report.md",
        "references/runtime-actions.md",
        "references/coordinator.md",
        "references/product-lifecycle.md",
        "references/test-window.md",
        "references/first-run.md",
        "references/essentials.md",
        "references/shared-runtime-state.md",
            "references/collaboration.md",
            "references/brief-output.md",
            "references/pb-command-interface.md",
            "references/project-workspace.md",
            "references/pm-center.md",
        "references/journaling.md",
        "references/start-or-resume.md",
        "references/source-and-review.md",
        "references/foundations-and-procedure-gaps.md",
        "references/knowledge-keeper.md",
        "references/lab-role.md",
        "references/signals.md",
        "references/neighbour-projects.md",
    }
    for reference in references:
        assert (PROCEDURE_ROOT / reference).is_file(), reference
        assert f"({reference})" in skill, f"the skill opens {reference}"


def test_first_run_guides_the_user_from_the_state_command() -> None:
    # A new user is guided through setup, not told the machine is unconfigured (W249).
    skill = _words(_read("SKILL.md"))
    assert "guide the user through setup with [first run](references/first-run.md)" in skill
    assert "report that state instead" not in skill
    first_run = _words(_read("references/first-run.md"))
    assert "Read this when the user asks you to use this skill and `pb status` does not report `session_attending`" in first_run
    for state in ("`machine_not_configured`", "`session_not_attending`", "`session_attending`"):
        assert state in first_run, state
    for step in ("`configure_target`", "`install_relay`", "`enroll_session`", "`authorize_profile`", "`attend_project`"):
        assert step in first_run, step
    # W367: the command always carries --device (operator, 2026-09-26).
    assert "Give them the exact `pb worker authorize <profile> --device`" in first_run
    assert "Device login has no callback or tunnel fallback (operator, 2026-09-30)" in skill
    assert "missing identification does not block Card authorization" in skill
    # W305, 2026-09-24: the skill and the host procedure must agree on what a
    # failed device login does. W414 (operator, 2026-09-30): neither offers a
    # callback or tunnel; both name the refusal for the operator.
    host = _words((OPERATIONAL_PROCEDURE_ROOT / "add-a-worker-host.md").read_text(encoding="utf-8"))
    assert "pb worker authorize <profile> --device" in host
    assert "there is no callback, port, tunnel or manual step to fall back to" in host
    assert "--no-open --callback-port" not in host
    assert "prints `Provider account not reported` and continues authorization" in host
    assert "the credential goes to the native store" in skill
    # The package owns the setup coordinate meanings and source install path.
    assert "What The Setup Coordinates Mean" in first_run
    assert "This section is the owning definition" in first_run
    assert "setup guides point here rather than restating the meanings" in first_run
    assert "`pb` is the console command in the `project-board` distribution" in first_run
    assert "one dependency resolution over all four first-party package paths" in first_run
    # Two install paths, both intended (operator, 2026-09-22): a team host from
    # pinned source exports, a user of a published release from the package
    # index. Neither reads a checkout at run time (W262).
    assert "There are two ways to install it, and the operator names which applies" in first_run
    assert "From the published package" in first_run
    assert "pip install \"project-board==<version>\"" in first_run
    assert "source use-release" in first_run
    assert "--expect-version <version>" in first_run
    assert "Neither path reads a repository checkout at run time" in first_run
    assert "scripts/install_from_source.py" in first_run
    assert "the release ID, the full commit, all four package trees" in first_run
    assert "never becomes a runtime import path" in first_run
    assert "run it after they approve" in first_run
    # A worker whose credential was refused is not attending (coordinator, 2026-09-21 10:41Z).
    assert "its channel is `pending_authorization`" in first_run
    assert "ask before proposing `pb relay-service start`. Do not reinstall it" in first_run
    assert "This state means the channel works (`active`) and the worker attends a project" in first_run
    # W26: Claude Code reports its own usage limit through two settings lines,
    # which the install merges into the user's settings (W304 finding 45).
    assert "Claude Code Says When It Is Out Of Tokens" in first_run
    assert "never inferred from silence" in first_run
    assert '"statusLine": {"type": "command", "command": "pb worker limit-state"}' in first_run
    assert "pb worker limit-state --source stop-failure" in first_run
    assert "`pb procedure install --target claude-code` merges these lines" in first_run
    assert "keeps a copy of the file before it writes, changes nothing on a second run" in first_run


def test_package_preserves_the_application_revision_chain() -> None:
    ledger = json.loads(REVISION_LEDGER.read_text(encoding="utf-8"))
    assert {key: ledger[key] for key in (
        "2026.09.22.5",
        "2026.09.22.6",
        "2026.09.22.7",
        "2026.09.22.8",
        "2026.09.22.9",
        "2026.09.22.10",
        "2026.09.22.11",
        "2026.09.22.12",
    )} == {
        "2026.09.22.5": "7780045d697a87850c8f0726960dd9b4d09b17afec431cee7b78200ef6a684be",
        "2026.09.22.6": "2127819a70989cc25a073b5fbf3a516ea2b4344ccf231727dba74eb73f1c9c66",
        "2026.09.22.7": "f94c9cefb90d44068aa4c609522c07c5d112531a063423d5eb267d8edaed9512",
        "2026.09.22.8": "7e15e9c62d4c8f3b4b11ef0bf18e3da79d39d687b09e9ea169e831edee88057b",
        "2026.09.22.9": "41bbcb76a230d7073cbca4dd09a1a8320afc1640bb1a9ab984c61b138e92484e",
        "2026.09.22.10": "3eaf24b787db4b0b4295352bfd1e2234d44ef3e235baba9b9aa6250a0f1128c3",
        "2026.09.22.11": "cfada6d4d51411e45330b4300d812295b54292d67a9eaa3744abe1c40b775e2e",
        "2026.09.22.12": "3e9c8e1fb4ecd6c3a35ac0eaa08afd417a2f89d5672f67d03f49bf8aef69092f",
    }


def test_source_selection_guidance_is_added_without_rewriting_collaboration() -> None:
    skill = _words(_read("SKILL.md"))
    first_run = _words(_read("references/first-run.md"))
    runtime = _words(_read("references/runtime-actions.md"))
    coordinator = _words(_read("references/coordinator.md"))
    collaboration = _words(_read("references/collaboration.md"))

    assert "Selecting a released client version or an App Ecosystem source commit with `pb source`" in skill
    assert "a clean export of an approved App Ecosystem commit" in first_run
    assert "`pb source use-release --expect-version <version>`" in runtime
    assert "`pb source use-code` with the App Ecosystem repository path, ref, and full approved commit" in runtime
    assert "`client.pinned: false` with `source.mode: checkout`" in runtime
    assert "Move An Existing Host To Release Environments" in runtime
    assert "One Complete Host Release" in runtime
    assert (
        "The bootstrap installer detects those installed current-path relay "
        "units and exits before building or activating a candidate"
        in runtime
    )
    assert "one failed restart does not prevent the remaining relays from being attempted" in runtime
    assert "At that point the former venv has no launcher or service consumer and may be deleted" in runtime
    assert "same released version or code source, including the App Ecosystem commit and all four package trees" in runtime
    assert "the full App Ecosystem commit" in coordinator
    # W278: the coordinator binds every repository at assignment time.
    assert "one entry per repository the work touches" in coordinator
    assert "Fill it when you assign, not later" in coordinator
    assert "Work that touches no repository says so with an empty list" in coordinator
    assert "repositories not declared" in coordinator
    assert "before fast-forwarding that checkout" in coordinator
    # W33 (#69), 2026-09-24: a widget-only PR broke contract tests that read widget source.
    assert "the app's Python suite runs on `main` with the change merged, widget-only changes included" in coordinator
    assert "one recorded source selection, not from any working tree" in collaboration
    assert "The integration ref is source history, not a runtime selection" in collaboration


    assert skill.count("\n") < 530, "the skill is condensed knowledge; grow a reference, not the skill"


def test_skill_carries_rules_not_stories() -> None:
    skill = _read("SKILL.md")
    words = _words(skill)
    # The ruling bounds the file every session loads, the entrypoint itself;
    # its act modules are read when their trigger fires (W563).
    entrypoint = (PROCEDURE_ROOT / "SKILL.md").read_text(encoding="utf-8")
    assert entrypoint.count("\n") < 520, (
        "SKILL.md is loaded into every worker session's context, so it holds fewer "
        "than 520 newlines of rules with one clause of reason each (operator ruling, "
        "2026-09-18). Content that does not fit moves to a reference behind one "
        "trigger line. Do not tighten existing prose to make room: that traded facts "
        "for lines three times in round 2 (collaboration.md, Rule 5 gate 8, finding "
        "eleven)."
    )
    # Incident narratives belong in journals, found by search, not in text the
    # model reads every turn.
    for story_marker in (
        "in one night",
        "in one evening",
        "in one day",
        "2552",
        "ten hours later",
        "has happened here",
        "This happened",
        "its not readable",
        "Operator ruling, 2026",
    ):
        assert story_marker not in skill, story_marker
    assert "Incidents go to the journal, where search finds them" in words
    assert "not into this skill, which every session carries in its context" in words
    assert "carries the rule with one clause of reason" in words
    # 2026.09.23.2 merged the foundation-claims paragraph into Review Foundations,
    # where the same duty already lived, instead of stating it twice.
    assert "trace the real boundaries and failure states" in words
    assert "an existing assumption is not authority for a costly foundation" in words


def test_team_decision_rule_is_in_rounds() -> None:
    # W262, operator 2026-09-23: a question about how the team collaborates is
    # decided in rounds, ideas alone first, and the result with the votes table
    # reaches every member. The skill points at the rule, the reference carries it.
    skill = _words(_read("SKILL.md"))
    assert "decided in rounds, ideas alone first" in skill
    collaboration = _words(_read("references/collaboration.md"))
    assert "Rule 7. A question about how the team collaborates is decided in rounds" in collaboration
    assert "only the questions: no candidate practices, no coordinator input" in collaboration
    assert "The proposer writes its own answer before any other arrives" in collaboration
    assert "sends every member every idea, attributed, in the words it came in" in collaboration
    assert "amend or change their position" in collaboration
    assert "one row per candidate practice, one column per member" in collaboration
    assert "`pending` for a member who has not answered and never a guess" in collaboration
    assert "Split votes stay `open` for the operator" in collaboration
    assert "The result goes to the operator and to every member" in collaboration
    assert "as a note on the item the question belongs to" in collaboration
    assert "The note is the record" in collaboration


def test_the_first_poll_s_adopted_practices_are_rule_text() -> None:
    # 2026-09-23 team consultation, thirteen adopted rows. The rule text lives
    # where each concept already lived: pushes in rule 2, visible state in
    # rule 6, the estimate in its subsection, and three new rules for handoff,
    # safe publication and runtime windows. The skill points at the new rules.
    skill = _words(_read("SKILL.md"))
    assert "Handoff is an ownership decision the coordinator takes (rule 8)" in skill
    assert "what you publish is safe to publish (rule 9)" in skill
    assert "a runtime window speaks one channel that survives it (rule 10)" in skill
    collaboration = _words(_read("references/collaboration.md"))
    # P1
    assert "Push at every coherent checkpoint" in collaboration
    assert "Local-only work is never a handoff" in collaboration
    # P11, P5, P2 in rule 6
    assert "the actor or event that clears it" in collaboration
    assert "Publish at transitions, not on a clock" in collaboration
    assert "names what was preflighted before the point of no return" in collaboration
    assert "A resume record on the item" in collaboration
    assert "It does not repeat the branch, base, latest commit or change request" in collaboration
    # P8 and the operator's P8+ decision
    assert "The estimate is coarse and it is enough" in collaboration
    assert "there is no confidence value beside it" in collaboration
    assert "marks an overdue estimate apart from a blocked state" in collaboration
    # P12, P13, P14
    assert "Rule 8. Handoff is an ownership decision, not a note" in collaboration
    assert "coordinator decides: wait only when the owner's return fits the next decision time of the work that depends on it, otherwise reassign from the last checkpoint" in collaboration
    assert "the predecessor cannot report or mutate under the old version" in collaboration
    assert "Rule 9. What is published is safe to publish" in collaboration
    assert "observed files in flight are tracked paths only" in collaboration
    assert "Rule 10. A runtime window speaks one channel that survives it" in collaboration
    assert "The all-clear on the board is the only resume signal" in collaboration


def test_files_in_flight_and_the_scope_line_are_rule_text() -> None:
    # W278 part B (P4a, P4b): the working report carries one scope line, the
    # worker declares its worktree once, the board shows tracked paths only.
    collaboration = _words(_read("references/collaboration.md"))
    assert "Say your scope in the `working` report, and declare your worktree once" in collaboration
    assert "pb worker report --state working --scope" in collaboration
    assert "pb worker workspace --assignment-ref <assignment-ref> --repository" in collaboration
    assert "`no worktree declared` until you declare" in collaboration
    assert "They are not the handoff and not the contract, the pushed branch is (Rule 2)" in collaboration


def test_authority_and_next_action_rules() -> None:
    words = _words(_read("SKILL.md"))
    # W262, worker estimate: the rule's three moments are in the skill and the
    # command is named, so a worker learns to say until when it expects to finish.
    assert "Your estimate is visible state" in words
    assert "says until when you expect to finish and what you are on" in words
    assert "Set it again with the reason when it slips" in words
    assert "when the work is done" in words
    assert "marks it overdue once the time has passed" in words
    assert "pb worker busy-until" in words
    assert "Connection Hub owns worker credentials" in words
    # A project secret reaches a tool only through run-utility (the keeper's design review of 8 Dec 2026).
    assert "A project secret reaches a tool only through `pb worker run-utility`" in words
    assert "you never read, echo or write a value yourself" in words
    assert "A worker alias is display text" in words
    assert "Direct conversation, project attendance, and assignment are independent states" in words
    assert "Reassess after a wake or a returned command" in words
    assert "use a bounded attempt count" in words
    # Each idle-wait rule names its runtime first (W177).
    codex = words.index("Codex: ending the model turn is the idle wait")
    assert codex < words.index("does not poll inbox availability")
    assert codex < words.index("background watch, timer, repeated `receive`, or status query")
    assert codex < words.index("Claude Code: the session-owned `pb worker watch` attachment is the idle wait")
    assert "A quiet inbox is not evidence that the watch is running" in words
    assert "`not_listening` label alone is not evidence of a delivery fault" in words


def test_start_or_resume_and_the_claude_code_wake_path() -> None:
    skill = _read("SKILL.md")
    words = _words(skill)
    wake = _words(_read("references/claude-code-wake.md"))
    assert "pb worker whoami" in skill
    assert "pb worker listen --alias <display-name>" in skill
    assert "Do not reconstruct a profile name" in words
    assert "Do not start `pb worker watch` as a wake mechanism" in words
    assert "Output in a background terminal cannot create a Codex model turn" in words
    assert "start exactly one session-scoped notification attachment" in words
    assert "replaces it on a schedule whose every interval, including the wrap of the hour, is shorter than its 30-minute cap" in words
    assert "On the attachment's end notice, start it again and then run `pb worker receive`" in words
    assert "A watch belongs to the session id in its command line, and a session stops only its own" in words
    assert "leave it running" not in words
    assert "`session.inbox_check_state` reads `current`" in words
    assert "Receive once immediately" in words
    # The wake reference holds the mechanics (W177, W182).
    assert "caps an attachment at 30 minutes" in wake
    assert "posts one task notification when the attachment ends, on expiry and on a kill alike" in wake
    assert "usually starts a model turn and sometimes does not" in wake
    assert "The guard does not check liveness" in wake
    # A scheduled prompt waits for an idle REPL (2026-09-19, two fires 11 min late).
    assert "The scheduler adds a fixed per-job delay of up to fifteen minutes, the same on every fire, so the spacing holds" in wake
    assert "A fire during a turn waits for the turn to end" in wake
    assert "every interval between consecutive fires, including the wrap from the last minute of the hour to the first, must be shorter than the 30-minute cap" in wake
    assert "`7,27,47 * * * *`" in wake
    # Start before kill: a turn can end on any tool result (2026-09-19, 19 min deaf).
    assert "start a fresh watch, then end every older watch process carrying this session id keeping the newest" in wake
    assert "Start before kill, because a turn can end on any tool result" in wake
    assert "1. start a fresh watch with the Monitor tool" in wake
    assert "2. end every OLDER watch process for this session, keeping the one with the smallest elapsed time" in wake
    assert "Never end the turn between step 1 and step 3" in wake
    assert 'pkill -f "worker watch.*<id>"' not in wake
    # The kill step cannot end with zero watches (2026-09-19, a hand-written
    # `pkill -o` guard ended a coordinator's only watch).
    assert "The kill step must be unable to end with zero watches and must keep the newest" in wake
    assert "`pkill -o` on the same pattern ends the only watch when one is running" in wake
    # Pids wrap (2026-09-19, two hosts): select by elapsed time, not pid order.
    assert "Keeping the highest pid (`sort -n | sed '$d'`) assumes pids rise with start time" in wake
    assert "keeping the one with the smallest elapsed time" in wake
    assert "ps -o pid=,etime=,comm= -p $(pgrep -d, -f \"worker watch.*<id>\")" in wake
    # The pattern also matches the shell running the command (2026-09-24,
    # claude-ops): shells are dropped before the newest is chosen.
    assert "awk '$0 !~ /(^|[\\/ ])(-?[a-z]*sh|ps)$/ {" in wake
    assert "that wrapper is always the youngest match" in wake
    assert "sort -n | awk 'NR>1{print $2}'" in wake
    assert "pgrep -f \"worker watch.*<id>\" | sort -n | sed '$d'" not in wake.replace("(`sort -n | sed '$d'`)", "")
    assert "`ps -o etimes` is Linux only" in wake
    assert "A brief overlap of two watches costs nothing. A gap of one guard interval cost nineteen minutes" in wake
    assert "`stale` once it has stopped" in wake
    assert "`listener.state` does not move when the watch stops" in wake
    assert "`worker.notification_path` event on the worker's project" in wake
    assert "It is an event, never mail" in wake
    assert "starts no turn, even after the network returns, until a person types in the session" in wake
    assert "runtime_has_no_supported_local_queue" in wake
    assert "`oauth_metadata_request_failed` with `status=404` for every worker" in wake


def test_pb_output_is_read_with_brief_never_with_a_parser() -> None:
    skill = _read("SKILL.md")
    words = _words(skill)
    assert "## Read pb Output With `--format brief`, Never With Your Own Parser" in skill
    assert "`PB_FORMAT=brief` makes it the session default" in words
    assert "pb render --file <path>" in skill
    assert "Do not write a JSON reader for `pb` output" in words
    assert "never composed from a key and a title" in words
    assert "renders as `UNREADABLE` followed by the text itself, exit code 2" in words
    assert "copied as a whole line or obtained from a rendered command, never assembled" in words
    assert "The `--format brief` rendering is the handling ledger" in words


def test_read_heavy_evidence_is_fresh_targeted_and_explicitly_expandable() -> None:
    skill = _words(_read("SKILL.md"))
    brief = _words(_read("references/brief-output.md"))
    coordinator = _words(_read("references/coordinator.md"))
    public = _words(
        (
            _repository_root()
            / "products"
            / "project-board"
            / "docs"
            / "coordinator.md"
        ).read_text(encoding="utf-8")
    )

    assert "At each new decision or work boundary, rerun the smallest targeted read" in skill
    for operation in (
        "worker context",
        "worker journal-search",
        "source status",
        "project.plan.search",
        "project.plan.item",
        "assignment.list",
    ):
        assert f"`{operation}`" in skill
    assert "rerun that same narrow command with `--format json`" in skill
    assert "Every displayed ref, id, key, cursor, commit and path stays whole" in skill
    assert "A result retained from an earlier decision boundary is not current evidence" in brief
    assert "## Refresh the evidence you decide from" in _read("references/coordinator.md")
    # One authoritative copy: a repeated section passed the presence check (W403 review).
    assert coordinator.count("## Refresh the evidence you decide from") == 1
    assert coordinator.count("A result from an earlier boundary, a compacted conversation, or private memory is not current evidence") == 1
    assert "A result from an earlier boundary, a compacted conversation, or private memory is not current evidence" in coordinator
    assert "Do not page or assemble the plan to make a decision about one subject" in coordinator
    assert "Do not replace a fresh targeted read with local `jq`" in coordinator
    assert "## Fresh evidence at the decision boundary" in public
    assert "An earlier result or remembered snapshot is not fresh evidence" in public


def test_receive_handle_and_settle_rules() -> None:
    skill = _read("SKILL.md")
    words = _words(skill)
    delivery = _read("references/delivery-and-recovery.md")
    assert "pb worker receive --wake-id <wake-id>" in skill
    assert "Truncated output never means the omitted messages do not exist" in words
    assert "pb worker leases --cursor <next-cursor>" in skill
    assert "pb worker lease-read" in skill
    assert "delivery-integrity blocker" in words
    assert "Do not inspect or rewrite private mailbox files" in words
    assert "one current revision marker per attended project" in words
    assert "Work-item refs carry their item version" in words
    for operation in ("project.plan.index", "project.plan.item", "project.plan.search", "plan.notes.list"):
        assert operation in skill and operation in delivery
    assert "Never assemble the plan" in skill and "Never assemble the plan" in delivery
    assert "project.plan.resolve" not in skill and "project.plan.resolve" not in delivery
    assert "A bounded first page is not evidence that no more records exist" in words
    assert "Never use `--route direct` from a managed session" in words
    assert "The wake text is never the task" in words
    assert "message.attachment_count" in skill
    assert "payload.attachments[].local_path" not in skill
    assert "send a visible correlated reply before settlement" in words
    assert "pb worker settle" in skill
    assert "Do not settle an item that did not arrive with a complete body and lease" in words
    assert "Do not repeat a side effect because a wake repeats" in words


def test_assignment_rules() -> None:
    skill = _read("SKILL.md")
    words = _words(skill)
    assert "A review request, and an `assign` notice whose reaction is `begin_work`, is work to begin now once any return-reconciliation gate is cleared, not a notification to acknowledge" in words
    assert "A delayed `begin_work` notice does not bypass the return-reconciliation gate" in words
    for field in ("payload.work_ref", "payload.assignment_ref", "payload.ownership_version", "payload.item_status", "payload.expected_reaction"):
        assert f"`{field}`" in skill
    assert "work_assignment_version_conflict" in skill
    assert "Take the version from the notice, never assume 1" in words
    assert "Commit what you wrote, by explicit path, as you finish it" in words
    assert "A report without them tells the reviewer nothing about what was checked" in words
    assert "`review.look_at` and `review.could_not_verify`" in words
    assert "State plus `source_event_ref` identifies one immutable report" in words
    assert "An accepted terminal report is final for that ownership version" in words
    assert "Do not acknowledge an assignment and stop" in words
    assert "An item nobody reports stays open however complete the work is" in words
    assert "Report `working` (it sets Working)" in words
    assert "assignment and release never move status" in words


def test_work_report_and_journal_rules() -> None:
    skill = _read("SKILL.md")
    words = _words(skill)
    journaling = _words(_read("references/journaling.md"))
    assert "pb worker send --help" in skill and "pb worker settle --help" in skill
    assert "after one coherent patch" in words and "before the next patch begins" in words
    assert "A clock tick or an unchanged idle state is not a work boundary" in words
    assert "not necessary after each read-only command" in words
    assert "never interrupts an in-flight model response, edit, or command" in words
    assert "Lease renewal (`pb worker renew --message-ref ... --lease-id ...`) only extends a lease already received" in words
    assert "pb worker context --project-ref <project-ref>" in skill
    assert "the command refuses more" in words
    assert "a file written through a heredoc whose delimiter is not quoted" in words
    assert "Everything you write is Markdown" in words
    assert "pb coordinate plan.item.update" in skill
    assert "Keep the runtime-selected notification path live until detach" in words
    assert "only `pb worker receive` and settlement prove model handling" in words
    assert "An empty inbox is not evidence that there is no work" in words
    assert "correction that must survive an unread inbox" in words
    assert "belongs in the assigned plan item" in words
    assert "Mail wakes the worker" in words
    assert "A queued control is intent; only the service's receipt proves a transition" in words
    # One report per prompting event, and the receipt is read, not the exit code (2026-09-20, three refusals in thirty minutes).
    assert "citing as `--source-event-ref` the event that prompted this report" in words
    assert "A source event is spent by the first report that cites it" in words
    assert "refused as `work_event_idempotency_conflict`" in words
    assert "the later mail, item revision or result event, never that notice again" in words
    assert "exits 0 only when the service accepted the report" in words
    assert "A refusal exits nonzero with the service's code and message" in words
    assert "field_assignment_report_outcome_unknown" in skill
    assert "pb worker outbox-status --outbox-id <id>" in skill
    assert "the request may already have applied" in words
    assert "retry the same report unchanged" in words
    assert "A `project.report` request reaches only the coordinator" in words
    # W563: authoring and indexing moved to journaling.md, *Write and index an entry*.
    assert "work:journal:<created-at>:<entry-id>:<semantic-name>" in journaling
    assert "pb worker journal-index" in skill and "pb worker knowledge journal <subject>" in skill
    assert "no role means no journal work" in words
    assert "the common procedure never assumes a fixed home" in journaling
    assert "With no journal role, there is no journal work" in journaling
    assert "Never carry a long-lived per-agent journal worktree or branch across unrelated items, and never write an entry in a host-wide checkout" in journaling
    assert "An entry is indexed for the board's journal search once it is on the default branch: fetch and fast-forward the clean journal clone" in journaling
    assert "write the feature's running entry with git, like code, in your own clone of that repository" in journaling
    assert "Work on a branch, push it and open a pull request with only those files, as for code" in journaling
    assert "Where the project's knowledge lives on one machine with no upstream," in journaling
    assert "an unmerged entry correctly returns `journal_entry_not_found`" in journaling
    # The semantic segment cap that refused a real entry on 2026-09-21 00:26Z.
    assert "semantic name at most 64 characters of `a-z0-9-`, else `journal_entry_ref_invalid`" in journaling
    assert "pb worker journal-index-status" in journaling
    assert "pb worker journal-index-resume" in journaling
    assert "Status is observation only" in journaling
    assert "Do not rerun the original command to guess what happened" in journaling
    assert "pb worker journal`" not in skill
    assert "pb worker idle" in skill and "pb worker detach" in skill
    assert "pb mail-renew --project-ref" not in skill
    assert "pb work-update" not in skill
    assert "pb worker await" not in skill
    assert "complete local `project_packet`" not in skill


def test_project_report_reference_holds_the_contract() -> None:
    report = _read("references/project-report.md")
    words = _words(report)
    assert "pb worker project-report preview" in report
    assert "pb worker project-report publish" in report
    assert "Do not settle. The lease is the only way to publish again" in words
    assert "field_project_report_refused" in report
    for reason in ("moved", "blocked", "cancelled_dependency", "mentioned", "dependency_of_moved"):
        assert f"`{reason}`" in report
    assert "An outbox id is not a receipt" in report


def test_repository_sharing_rules() -> None:
    # The change-request model (operator ruling 2026-09-22, W262): the skill
    # carries what every worker does, the collaboration reference carries the
    # rules, their reasons and the rehearsal log.
    skill = _read("SKILL.md")
    words = _words(skill)
    assert "(references/collaboration.md)" in skill
    assert "One working tree per agent" in words
    assert "Never edit a shared checkout except to land an approved change" in words
    assert "Work on a branch, exchange through a change request" in words
    assert "work/<wN>-<short-slug>" in skill
    assert "push it yourself" in words
    assert "Commit each coherent piece as you finish it" in words
    assert "The merger the item's route names (a permitted non-author), or the coordinator when none is named, merges after approval and pushes the integration ref, with no further acknowledgement" in words
    assert "Deploying stays the operator's" in words
    assert "A branch is closed by its merge, a later push is a new change request" in words
    assert "Publish your intent before the first edit" in words
    assert "workspace.shared_write.list" in skill
    assert "workspace.shared_write.publish" in skill
    assert "workspace.shared_write.clear" in skill
    assert "kind=source_in_flight" in skill
    assert "send an overlap to the coordinator" in words
    assert "The dashboard grants nothing and blocks nothing" in words
    assert "Clear your dashboard entry when the change request is open" in words
    assert "TTL is recovery" in words
    assert "git merge-base --is-ancestor origin/main" in words
    assert "regression written for a finding fails without the fix" in words
    assert "list every place the rule you changed is enforced" in words
    assert "Approval is a board mail naming the head, quoted on the change request" in words
    assert "A `completed` report submits the source for review" in words
    assert "Reporting an item complete means its change request is merged" not in words
    # Documentation is part of the item that changes the behaviour it describes (operator, 2026-09-21 09:39Z).
    assert "when behaviour a doc describes changes, the doc changes in the same item" in words
    assert "because undocumented behaviour is how a diagnosis goes wrong" in words
    assert "One home per concept, one-line pointers elsewhere, no links to gitignored paths" in words
    # Landing into a shared checkout stays the interim on a machine that still
    # shares one. Its steps moved to the collaboration reference's Interim
    # section in 2026.09.23.1 (gate 8: content moves, prose is not compressed);
    # the skill keeps the trigger line and the two never-commands.
    collaboration = _read("references/collaboration.md")
    collaboration_words = _words(collaboration)
    assert "follows the Interim steps in [collaboration](references/collaboration.md)" in words
    assert "take a bounded turn for a shared Git operation" in collaboration_words
    assert "Prepare and verify in a private index" in collaboration_words
    assert "GIT_INDEX_FILE" in collaboration
    # The refresh must run outside the private index (two stale shared indexes, 2026-09-21 00:31Z).
    assert "env -u GIT_INDEX_FILE git read-tree HEAD" in collaboration
    assert "Never `git add -A`, never `git stash`" in words
    assert "Never `git add -A`, never `git stash`" in collaboration_words
    # 2026.09.23.1: containment both ways, count comparison, fresh-environment claims.
    assert "compare your count with the author's" in words
    assert "a suite that skips what the change touches is green about everything except the change" in words
    assert "the files the change request lists and the files you read" in words
    assert "git merge-base --is-ancestor <commit> origin/main" in words
    assert "The acceptor runs it on their own clone" in words
    assert "Any claim that a change landed (a report, an item note, a journal lesson) names that merge commit after you fetched it" in words
    assert "settled by installing it into a fresh environment at the named commit" in words
    # Retired with the ruling: pushing a work branch is the author's act.
    assert "Pushing is the operator's decision" not in words
    assert "Being able to push is not being allowed to" not in words


def test_collaboration_reference_carries_the_round_two_gate_clauses() -> None:
    # Revision 2026.09.23.1, from round 2 findings thirteen to eighteen: what a
    # reviewer, merger, acceptor and reporter each do, with the case behind it.
    collaboration = _words(_read("references/collaboration.md"))
    assert "A gate names what a reader does to satisfy it, with a pointer to the means, or it is not a gate yet" in collaboration
    assert "The approval states two counts and reconciles them" in collaboration
    assert "compare your count with the author's and ask about the difference" in collaboration
    assert "settled by installing it into a fresh environment at the named commit" in collaboration
    assert "checked line by line against the item's acceptance text" in collaboration
    assert "the report is a claim and the clone is the evidence" in collaboration
    assert "dependency preflight in `procedures/testing.md`" in collaboration
    # The round-by-round log moved to the project's journal (W340 P4a): it named
    # the project's hosts, agents and change requests. The rules keep what each
    # finding changed; the page says where the log lives.
    assert "The entries go in the project's journal, one per finding, not in this page" in collaboration
    assert "which a public procedure never does (Rule 9)" in collaboration
    assert "finding sixteen" in collaboration and "finding eighteen" in collaboration


# The dependency preflight and the application's testing procedure live with the
# application's own suite. The package's testing procedure and its test arrive
# with revision 2026.09.23.3 (W255 acceptance, the package's procedures folder).
def test_operator_runtime_and_conduct_rules() -> None:
    skill = _read("SKILL.md")
    words = _words(skill)
    assert "Mail to a coordinator makes nothing visible to the operator" in words
    assert "before one hour passes during active work without a visible update" in words
    assert "question blocked decision delivery_failed progress reply update result" in words
    assert "work_mail_kind_invalid" in skill
    assert "decided and proven by the coordinator and executed by the delegates it names" in words
    assert "A relay restart is host-local: the agents on that host agree, then the installer the route names for that host restarts it, else the coordinator on that host or its elected integrator (collaboration Rule 2)" in skill
    assert "A container-local patch is not an action this team has" in words
    assert "(references/runtime-actions.md)" in skill and "(references/test-window.md)" in skill
    assert "(references/coordinator.md)" in skill
    assert "an agent types `pb relay-service install` only after the operator approves it" in words
    coordinator = _words(_read("references/coordinator.md"))
    assert "Deliver a cross-layer item as independently verifiable activations" in coordinator
    assert "mark that layer live while the unfinished layers remain Working" in coordinator
    assert "source head, review state, activation receipt and live verification" in coordinator
    assert "the item wins, and whoever sent the message fixes the item" in words
    assert "Stop and say which two things conflict, quoting both" in words
    assert "that worker hears it before anyone else" in words
    assert "Report the mechanism" in words
    assert "State the mechanism, not a category" in words
    assert "say what you do not know and what would settle it" in words
    # A status is held to the grounding discipline (operator, 2026-09-19).
    # It moved to the project report reference to make room in the skill (W455, 2026-10-03).
    assert "A status is held to the same discipline" in words
    assert '[project report](references/project-report.md), "A Status Is Held To The Same Discipline"' in words
    report = _words(_read("references/project-report.md"))
    assert "## A Status Is Held To The Same Discipline" in report
    assert "Keep apart what happened, what is happening now, and what comes next" in report
    assert "Keep a measured problem apart from a thought" in report
    assert "done, in progress, planned, or blocked, and blocked names what on" in report
    # W1112: criticality follows the items' priority (the person's, else the team's), not a fixed rule.
    assert "from the items' priority: the person's where set, else the team's, with its reason" in report
    assert "by key with its title" in report
    assert "every number in it came from a command run in that pass" in report
    assert "Coordination does not waive this duty" in words
    assert "re-read the complete package" in words
    # The capture does not wait for the operator to ask (2026-09-20).
    assert "files it against this package before it settles the work it learned it in" in words
    assert "The capture does not wait for the operator to ask" in words
    assert "A claim that a case cannot occur is grounded the same way" in words
    # Two self-inflicted pipeline cuts read as system defects in one day (2026-09-20).
    assert "is a number about the filter until the command has run once without it" in words
    assert "never an append-only note" in words
    assert "The coordinator names one researcher for a question" in words


def test_situational_references_open_on_their_trigger() -> None:
    runtime = _read("references/runtime-actions.md")
    window = _read("references/test-window.md")
    wake = _read("references/claude-code-wake.md")
    assert "Read this before asking the coordinator for a reload, refresh or restart" in runtime
    profile = _profile()
    assert "kdcube refresh --path \"$REPO\" --build" in profile
    assert "--maintainer-local-python-package DIST=SOURCE" in profile
    assert "Verify in the running artifact, not in the checkout" in runtime
    assert "pb source status" in runtime
    assert "the reload returns before that build finishes" in _words(profile)
    assert "Ask what it released" in runtime
    coordinator = _words(_read("references/coordinator.md"))
    assert "Read the section for an act when you are about to do it: accept, return or cancel a submission" in coordinator
    assert "work_review_self_forbidden" in coordinator
    assert "an `idempotency_key` you generate for this decision" in coordinator
    assert "Read the dashboard first" in coordinator
    # The row is intent, git is history, and the concrete worktree relationship
    # decides whether either can affect the candidate (operator, 2026-09-29).
    assert "The row says what a worker is about to change and `git status` says what has changed" in coordinator
    assert "map every row to its concrete worktree or runtime boundary" in coordinator
    assert "neither makes a hold by itself" in coordinator
    assert "an isolated worker worktree is therefore informational" in coordinator
    assert "that worktree cannot change the candidate" in coordinator
    assert "the same filesystem tree the action will stage" in coordinator
    assert "the approved candidate is meant to include the worker's in-flight commit" in coordinator
    assert "the runtime action would interrupt or conflict with the worker's current" in coordinator
    assert "Collect one explicit `ready` or `hold` from every attending worker the action affects and that is available now; silence is not `ready`" in coordinator
    assert "neither is the guarantee" in coordinator
    assert "A bundle reload returns before the widget build finishes" in _words(profile)
    assert "Verify the deployed artifact, never the commit" in coordinator
    assert "Say what loaded" in coordinator
    # The four things the first list did not carry (coordinator review, 2026-09-20).
    assert "A `hold` names what releases it" in coordinator
    assert "Running without its answer is allowed when" in coordinator
    assert "the mapped worktree or runtime boundary" in coordinator
    assert "The announcement records the missing answer" in coordinator
    assert "and that reason" in coordinator
    assert "diff the touched entry against the live `config/bundles.yaml` first" in _words(profile)
    assert "never by the first match of a block" in _words(profile)
    assert "a widget has three states after a reload" in _words(profile)
    assert "that case cannot occur" in coordinator
    # A reload row asks for activation; the same concrete-boundary predicate
    # decides whether any independent work actually holds it.
    assert "A `reload` row requests activation of its named commit" in coordinator
    assert "Apply the same three conditions to it and proceed when none applies" in coordinator
    assert "A worker answers the announcement with the same three conditions" in coordinator
    assert "targets `bundle:<id>` and `procedure:<package>@<revision>`" in coordinator
    assert "Read this when the coordinator announces a runtime action or relays a test window" in _words(window)
    assert "Only the installer the route names deploys" in window
    assert "Read this when starting or resuming a Claude Code worker" in wake


def test_runtime_only_release_holds_are_distinct_from_host_quiescence() -> None:
    # W368 (coordinator review of PR358, 2026-09-29): every worker develops in
    # its own worktree, so an exact-commit release holds only on the same
    # three conditions for runtime-only releases. Host client windows additionally
    # hold future calls before execution; a queued wake cannot create that hold.
    window = _words(_read("references/test-window.md"))
    signals = _words(_read("references/signals.md"))
    runtime = _words(_read("references/runtime-actions.md"))

    assert "## A runtime-only exact-commit release" in _read("references/test-window.md")
    assert "## A host client switch or relay restart" in _read("references/test-window.md")
    assert "## A global test freeze" in _read("references/test-window.md")
    assert "Your own worktree is not that tree, so what you have in it, committed or not, cannot change what loads" in window
    assert "Answer `ready`, and keep working" in window
    assert "you can write the same filesystem tree the action will stage" in window
    assert "a commit of yours that is not yet integrated onto the released ref" in window
    assert "the action would interrupt or conflict with a local or runtime operation you are running" in window
    assert "asks for a global test freeze by that name, and then every attending worker stops" in window
    assert "In a freeze it starts once every affected worker that is available has reported paused" in window
    assert "Answering mail is fine" in window
    assert "the deploy lands in the middle of the next change" not in window
    assert "only once every worker has reported clean" not in window

    assert "the coordinator checks each worker's real holds before it loads the approved commit" in signals
    assert "A global test freeze the requester names: finish, commit, report paused, stop, wait" in signals
    assert "an uncommitted patch a reload would run" not in signals

    assert "READY means calls drained and held" in runtime
    assert "Every required START send must return OK" in runtime
    assert "The restart reloads the recorded source, so nothing in an isolated worktree changes the candidate" in runtime
    assert "uncommitted relay patch" not in runtime


def test_quota_availability_weighs_capacity_size_and_reset() -> None:
    # W368 (coordinator, 2026-09-29): a pool at 97% with its reset minutes away
    # takes new work from that reset on.
    coordinator = _words(_read("references/coordinator.md"))

    assert "Availability is three figures read together: the capacity left in the window, the task's expected size, and the time until the window's `resets_at`" in coordinator
    assert "a task whose next bounded phase fits in the capacity left before the reset proceeds" in coordinator
    assert "A pool at 97% of its weekly window with the reset ten minutes away can still take a bounded action, or start work that safely crosses the reset" in coordinator
    # W368 return (2026-09-29): 80% and 90% are planning triggers, and a pause
    # comes from the limit, the info line, or a step that cannot fit.
    assert "The percentages are planning triggers for that decision" in coordinator
    assert "No new large task starts unless its next bounded phase fits in the capacity left or safely crosses the reset" in coordinator
    assert "Every agent in the pool reaches a safe checkpoint" in coordinator
    assert "Work continues while the next bounded step fits" in coordinator
    # W368 re-review: a step that safely crosses a near reset is allowed, and
    # deferring one step never pauses the whole agent.
    assert "Deferring a step and pausing an agent are different" in coordinator
    assert "A step that neither fits before the reset nor safely crosses it is deferred" in coordinator
    assert "An agent pauses only when its runtime reports the limit reached, or its info line says paused or do not use" in coordinator
    assert "when its next step cannot fit before the reset" not in coordinator
    assert "pauses at its next safe boundary" not in coordinator
    assert "waits for the reset or goes to a pool with capacity" in coordinator
    assert "An agent gets an assignment when the task's next bounded phase fits the capacity it has before its reset, safely crosses the reset, or starts after it" in coordinator
    assert "An agent gets an assignment only for a task that fits" not in coordinator
    assert "An agent out of quota gets no assignment" not in coordinator


def test_the_coordinator_routes_implementation_to_a_worker() -> None:
    # Operator, 2026-09-29: the coordinator designs and routes; it implements
    # only for a recorded reason, and personal ability is not one.
    coordinator = _words(_read("references/coordinator.md"))

    assert "The coordinator routes implementation" in coordinator
    assert "Once an implementable deliverable exists, it routes the implementation to a capable, usable worker with a durable assignment" in coordinator
    # W439: a reported issue goes to a worker whole, investigation included,
    # and one rule owns who investigates it.
    assert "A reported issue goes to a capable, usable worker whole, its investigation included" in coordinator
    assert "its first reply to the report names, per issue, the item key and the assigned worker, or why no worker can take it" in coordinator
    assert "investigates, diagnoses and designs" not in coordinator
    assert "It investigates or implements itself only when no suitable worker exists" in coordinator
    assert "when a machine-local resource or an authority only the coordinator holds requires it" in coordinator
    assert "when briefing and reviewing a delegate would cost more than the bounded task" in coordinator
    assert "it records that reason on the item" in coordinator
    assert "Being able to do the work is not one of these reasons" in coordinator


def test_a_returning_worker_starts_from_the_current_procedure() -> None:
    # Operator, 2026-09-29 17:02Z: on a project authorized to develop Problem
    # Board, a returning worker is brought to the current revision first.
    coordinator = _words(_read("references/coordinator.md"))

    assert "A returning worker starts from the current procedure" in coordinator
    assert "A project authorized to develop Project Board (a maintainer project, as its facts page states)" in coordinator
    assert "an installed skill copy stays at the revision it was installed with" in coordinator
    assert "Compares the host's selected source (`pb source status`) and installed procedure revision (`pb procedure verify`)" in coordinator
    assert "Starts the update or reinstall the host's policy allows" in coordinator
    assert "Asks the worker to load the complete current skill when its loaded revision differs from the installed one, and the worker confirms the revision before it begins" in coordinator
    assert "A worker whose info line says paused, restricted or do not use is left asleep until it is legitimately resumed" in coordinator
    assert "A project that consumes Project Board follows its published-release policy" in coordinator


def test_delivery_reference_keeps_its_runtime_facts() -> None:
    delivery = _read("references/delivery-and-recovery.md")
    words = _words(delivery)
    assert "Codex and Claude Code use different native notification paths" in delivery
    assert "not a second delivery mechanism" in words
    assert "an idle Codex session ends its model turn" in words
    assert "selected session owns exactly one background attachment" in delivery
    assert "leaves the watch running until detach" not in words
    assert "a scheduled guard prompt replaces the watch before its cap" in words
    assert "the same missing checks mean its watch has stopped" in words
    assert "projects[]         {project_ref, revision, leased_messages}" in delivery
    assert "acquired_leases[]" in delivery
    assert "`items[]` has no `project_packet` key" in delivery
    assert "persistent login relay owns the `codex-queue` subscription" in _read("SKILL.md")


def test_shared_runtime_state_rulings_are_read_where_state_is_designed() -> None:
    # Operator rulings 2026-09-21: nothing durable in Redis, and shared state is
    # written only when its source changed, at that moment.
    skill = _words(_read("SKILL.md"))
    assert "For Redis or other shared state, read [shared runtime state](references/shared-runtime-state.md)" in skill
    state = _words(_read("references/shared-runtime-state.md"))
    assert "Redis holds only projections that can be rebuilt from a durable source" in state
    assert "A write happens only when its source changed, at the moment it changed" in state
    assert "a check that decides whether to write, and a background republish loop" in state
    assert "the reader reads through to that source and answers from it" in state
    assert "treats a record from another run as a miss" in state
    assert "it is a blocker" in state


def test_failure_diagnosis_is_layered_and_reached_from_the_skill() -> None:
    skill = _words(_read("SKILL.md"))
    delivery = _read("references/delivery-and-recovery.md")
    assert "or a call fails at an unclear layer, read [delivery and recovery]" in skill
    assert "## Diagnosing A Failure Layer By Layer" in delivery
    assert "Compare with a working peer at the same time." in delivery


def test_route_points_only_at_what_the_worker_can_read() -> None:
    coordinator = _read("references/coordinator.md")
    assert "## Put what a worker must read where that worker can read it" in coordinator
    assert "belongs in the item" in coordinator
    assert "Never send a local filesystem path as the carrier" in coordinator
    assert "field_attachments_operator_only" not in coordinator
    assert "worker forward" in coordinator
    assert "Files use the Board lane, not a shared filesystem" in coordinator


def test_skill_keeps_the_small_facts_that_compression_removed() -> None:
    # Round 2, finding eleven: three repacks to hold the line budget removed
    # these facts one clause at a time. Each is pinned so the budget is met by
    # moving content to a reference, never by tightening prose.
    words = _words(_read("SKILL.md"))
    for fact in (
        "accepts `--format brief` anywhere on the line",
        "and for a question or request the correlated `send`",
        "renders saved output the same way",
        "the collaboration procedure, [collaboration](references/collaboration.md), revised one rehearsal round at a time",
        "on a machine where the shared checkout is also the live `pb` runtime an edit there is live for every worker at once",
        "GitHub sees one account for all agents and refuses its own author",
        "`ERROR <code>` is not a receipt, and its code decides the retry",
        "unclaimed or refused before any write is known, outcome unknown repeats under the same `idempotency_key`",
    ):
        assert fact in words, fact
    # The reference carries what the skill only names, and the three error
    # classes by code (codex-ui, review of #21: not every ERROR is outcome unknown).
    brief = _words(_read("references/brief-output.md"))
    assert "The recovery is the same request under the same `idempotency_key`" in brief
    assert "A fresh key is a second write" in brief
    assert "`work_coordinate_relay_unavailable`, after the client has checked that no claim happened" in brief
    assert "The outcome is known, nothing applied" in brief
    assert "`work_coordinate_outcome_unknown` names this class on the `pb coordinate` path" in brief
    assert "refused before any write, on its shape or its admission" in brief
    assert "a code it does not know is treated as outcome unknown" in brief
    assert "`observed_revision` is in every receipt, applied or refused" in brief
    assert "never taken from a wrapped fragment, and never composed from a key and a title" in brief


def test_revision_2026_09_23_3_carries_the_brief_rule_and_the_w265_lines() -> None:
    # Finding twenty: codex-main compacted every few turns because settlement
    # commands printed full JSON envelopes into its context. The skill states
    # the brief rule with its reason and the session-wide export; the reference
    # carries the words. The research paragraph moved to the coordinator
    # reference to make room (gate 8: content moves, prose is not compressed).
    words = _words(_read("SKILL.md"))
    assert "`export PB_FORMAT=brief` once before the first command" in words
    assert "settle and send included" in words
    assert "compacts every few turns" in words
    assert "The coordinator names one researcher for a question" in words
    brief = _words(_read("references/brief-output.md"))
    assert "Bounded output is the session default" in brief
    assert "export PB_FORMAT=brief" in brief
    assert "settlement commands print full JSON bodies instead of --format brief" in brief
    coordinator = _words(_read("references/coordinator.md"))
    assert "Research Is Coordinated Progressively" in coordinator
    assert "A second investigation starts only when the coordinator or operator names a specific reason" in coordinator
    # W265: the reconnecting channel's new messages and the receipt rule for a send.
    delivery = _words(_read("references/delivery-and-recovery.md"))
    assert "`work_send_channel_reconnecting`" in delivery
    assert "A send counts as delivered only when it returns a receipt" in delivery
    assert "the relay's cycle waits ten seconds for it" in delivery
    assert "`event=awaiting_reconnect`" in delivery


def test_testing_procedure_runs_the_packaged_dependency_preflight_before_the_suite() -> None:
    # The preflight moved into the package with the procedures that name it,
    # so a published-package reader has the script the procedure runs.
    testing = (PACKAGE_ROOT / "src" / "project_board" / "procedures" / "testing.md").read_text(encoding="utf-8")
    script = PACKAGE_ROOT / "src" / "project_board" / "procedures" / "dependency_preflight.py"
    assert script.is_file()
    assert "project_board/procedures/dependency_preflight.py" in testing
    assert "$PB/procedures/dependency_preflight.py" not in testing


def test_testing_procedure_separates_the_fast_pr_gate_from_the_merge_gate() -> None:
    testing = _words(
        (PACKAGE_ROOT / "src" / "project_board" / "procedures" / "testing.md").read_text(
            encoding="utf-8"
        )
    )

    assert "Before a pull request" in testing
    assert "touched test files" in testing
    assert '`-n auto -m "not slow"`' in testing
    assert "Before merge" in testing
    assert "disposable PostgreSQL database" in testing
    assert "PROBLEM_BOARD_HOST_PYTHON" in testing
    assert "`-n 8`" in testing
    assert "default 100-connection budget" in testing
    assert "injected clock, event, or retry schedule" in testing
    assert "@pytest.mark.slow" in testing
    assert "--durations=20" in testing


def test_operator_input_goes_through_the_board_not_a_terminal_prompt() -> None:
    # Operator, 2026-09-23: "in PB the agents cannot be sure the operator is
    # looking into their terminals. and if there are inputs needed, the agent
    # must send this in project chat to operator, or if urgent then also in
    # telegram." The skill points at the rule, the collaboration reference
    # carries it, and first-run names the launch flag.
    skill = _words(_read("SKILL.md"))
    assert "Ask for their input this way, never in a terminal prompt: anything that waits on the operator is first a work item assigned to them" in skill
    collaboration = _words(_read("references/collaboration.md"))
    assert "Rule 11. The operator is asked on the board, and on Telegram when it is urgent" in collaboration
    assert "send a board message to `operator` naming the item and the action, as `decision` or `question` so it also reaches their Telegram" in collaboration
    assert "saying \"urgent\" when it is" in collaboration
    first_run = _words(_read("references/first-run.md"))
    # The official start command carries the flag (operator, 2026-09-26).
    assert "--disallowedTools AskUserQuestion" in first_run
    # W763: the card's resume line names the account folder and the absolute program.
    assert "the agent's card gives the complete resume line, which names the same account folder" in first_run


def test_coordinator_checks_a_silent_worker_instead_of_waiting() -> None:
    # Operator, 2026-09-23: "you every time are calm while the workers might
    # be idle for a long time and you even do not check their status."
    coordinator = _words(_read("references/coordinator.md"))
    assert "Check a silent worker, do not wait for it" in coordinator
    assert "`~/.codex/queue_1.sqlite` `queued_items`" in coordinator
    assert "Codex takes a queued wake only when its current turn ends" in coordinator
    assert "silence is not progress" in coordinator


def test_coordinator_rebalances_work_when_a_worker_runs_short_on_tokens() -> None:
    # Operator, 2026-09-24 and 2026-09-25: token pressure changes routing
    # immediately, while scarce workers on hosts with unique resources are
    # preserved as the hands for work that only those hosts can perform.
    coordinator = _words(_read("references/coordinator.md"))
    operator = _words(
        (OPERATIONAL_PROCEDURE_ROOT / "operator.md").read_text(encoding="utf-8")
    )

    assert "Worker budgets" in coordinator
    assert "usage and limit line on its worker card" in coordinator
    assert "what the worker reports and what the operator says" in coordinator
    assert "keep a small routing inventory in the project's facts or environment page" in coordinator
    assert "the machine-local resources and capabilities" in coordinator
    assert "workers that can act as hands on that host" in coordinator
    assert "workers that share a provider account or quota, grouped as one quota pool" in coordinator
    assert "Their limits are coupled, not independent capacity" in coordinator
    assert "Record `Not known yet` instead of assuming" in coordinator
    assert "Reserve scarce host-local workers" in coordinator
    assert "do not spend the last capable local worker on portable work" in coordinator
    assert "Route portable work, including review, research and planning" in coordinator
    assert "to another host or an independent quota pool first" in coordinator
    assert "the reset is not soon enough for the work, replan before exhaustion" in coordinator
    assert "Wait for a reset instead of moving ownership only when it comes before the next decision time of the work that depends on it" in coordinator
    assert "Do not build a scheduler or assign token scores" in coordinator
    assert "these three questions are the whole rule" in coordinator
    assert "acts without waiting to be asked" in coordinator
    assert "Move its unstarted work to a worker with budget left" in coordinator
    assert "hand over the exact branch and head" in coordinator
    assert "only work it can finish cheaply" in coordinator
    assert "Apply the same rule to the coordinator" in coordinator
    assert "project.coordinator.hand_over" in coordinator
    assert "project.coordinator.return" in coordinator
    assert "project reports route to that holder" in coordinator
    assert "where those operations are not live" in coordinator
    assert "W313 is the planned durable coordinator handover mechanism" not in coordinator
    assert "The runtime reported the worker's current token capacity" in operator
    assert (
        "[the coordinator reference]"
        "(./problem-board-worker/references/coordinator.md)"
    ) in operator


def test_coordinator_sets_a_teammate_up_to_work() -> None:
    # Operator, 2026-09-24: the team prepares missing setup instead of making
    # each worker spend its budget rediscovering it.
    coordinator = _words(_read("references/coordinator.md"))

    assert "Set a teammate up to work" in coordinator
    assert "development environment, access grant, repository, or piece of project context" in coordinator
    assert "update the owning procedure for setup shared by projects" in coordinator
    assert "update the project's facts or environment page" in coordinator
    assert "ask the teammate who already knows the answer" in coordinator
    assert "turns every reported gap into a procedure or project-page fix" in coordinator
    assert "welcomes it, names the project's prepared context" in coordinator


def test_the_project_journal_accumulates_everything_from_day_one() -> None:
    # Operator, 2026-09-24: all project knowledge is journal-readable by every
    # attending agent, including a project that starts with no prior record.
    coordinator = _words(_read("references/coordinator.md"))
    setup = _words(
        (OPERATIONAL_PROCEDURE_ROOT / "first-time-setup.md").read_text(
            encoding="utf-8"
        )
    )

    # W453 (operator, 2026-10-01): the journal accumulates reasoning and lessons,
    # not a ledger of where the work stands.
    assert "Keep what the project learned in the journal" in coordinator
    assert "project journal home is where the team's reasoning accumulates" in coordinator
    assert "The project files are the team's current truth, and every project has them" in coordinator
    assert "operator rulings with their reasons" in coordinator
    assert "lives on the work item, not in the journal" in coordinator
    assert "complete shared history" not in coordinator
    assert "Whoever learns a project-wide lesson writes a journal entry" in coordinator
    assert "a successor coordinator begins by searching the journal" in coordinator
    assert "Starting a project" in coordinator
    # W370: the project files replace the journal pages; the coordinator creates what the card lists.
    assert "The coordinator creates each file the card lists that does not exist yet" in coordinator
    assert "either the current fact or `Not known yet`" in coordinator
    assert "[Starting a project](./problem-board-worker/references/coordinator.md#starting-a-project)" in setup


def test_coordinator_stays_reachable_through_every_window() -> None:
    # Operator, 2026-09-24: "if i did not write to you now that would stand
    # still forever?" The coordinator's watch had expired during a window.
    coordinator = _words(_read("references/coordinator.md"))
    assert "Stay reachable through every window" in coordinator
    assert "including during a runtime window" in coordinator
    assert "runs as a background check with a bounded end" in coordinator
    assert "receive immediately, before the all-clear" in coordinator


def test_first_run_states_what_a_relay_restart_does_with_each_refusal():
    """W292: a restart retries transient refusals once and parks dead credentials."""

    text = (PROCEDURE_ROOT / "references" / "first-run.md").read_text(encoding="utf-8")
    section = text[text.index("## `session_reconnecting`"):text.index("## `session_attending`")]
    assert "`data_bus_connect_refused`) once at once" in section
    assert "never a faster one" in section
    assert "`oauth_token_request_failed` answered with `invalid_grant`" in section
    assert "stays parked across restarts" in section
    assert "token endpoint that was down (a 5xx) is tried at once" in section
    assert "`attempted`, `kept_backoff` or `parked_permanent`" in section


def test_every_activation_is_addressed_to_the_approved_commit_and_its_receipt_is_checked():
    """W202: the shared checkout can change between the preflight and the
    staging, so the activation names a commit and the coordinator compares the
    receipt with the approved candidate before it verifies anything else."""

    coordinator = reference_text(PROCEDURE_ROOT / "references" / "coordinator.md")
    actions = (PROCEDURE_ROOT / "references" / "runtime-actions.md").read_text(encoding="utf-8")

    assert "Every activation is addressed to a commit" in coordinator
    assert "whatever it holds at that instant. The\nlist is what makes that survivable" not in coordinator
    assert "the approved commit per tree" in coordinator
    profile = _profile()
    assert "`git -C <deploy-worktree> checkout --detach <sha>` and `kdcube bundle reload <bundle-id>`" in " ".join(profile.split())
    assert "**Execute** the action as the runtime's profile gives it, at the commit the ref names" in " ".join(coordinator.split())
    assert "**check the receipt against the approved candidate**" in " ".join(coordinator.split())
    assert "A receipt that names another commit is a failed\n   activation: report it as failed, with both commits" in coordinator
    assert coordinator.index("the receipt against the approved candidate") < coordinator.index("6. **Verify the deployed artifact, never the commit.**")
    # The preflight stays, as evidence and explicitly not the guarantee.
    assert "neither is the\n   guarantee" in coordinator
    assert "`git -C <deploy-worktree> checkout --detach <approved-sha>`, then `kdcube bundle reload <bundle-id>`" in profile
    assert "a reload of an app whose path is a working checkout, which stages whatever that checkout holds at that instant" in profile


def test_an_app_deploys_from_its_deploy_worktree_never_from_a_working_checkout():
    """W202, procedure 2026.09.25.11: since the 2026-09-25 23:23Z window every
    app loads from a deploy worktree that nobody edits, checked out at the
    approved commit; web requests, the Data Bus workers and a restart all read
    it. activation.commit is not the guarantee: a restart and the Data Bus
    workers ignore it (W333)."""

    actions = _profile()

    step = actions[actions.index("## Execute (coordinator step 5)"):actions.index("## Verify in the running artifact")]
    assert "The working checkouts are never an app's path" in _words(step)
    assert "a restart and the Data Bus workers ignore it (W333)" in _words(step)
    assert "set `activation.commit" not in step and "--commit <sha>" not in step
    assert step.index("checkout --detach") < step.index("**check")
    assert "`git -C <deploy-worktree> rev-parse HEAD` is the commit on disk" in " ".join(step.split())
    app_row = next(line for line in actions.splitlines() if line.startswith("| An app under `apps/`"))
    assert "**deploy worktree**" in app_row and "is the app's only path" in app_row
    assert "`kdcube bundle <bundle-id> --tenant <t> --project <p> --local-path <container-path>`" in app_row
    assert "which a restart and the Data Bus workers ignore, so it is not the guarantee until W333 lands" in app_row
    assert "--commit" not in app_row
    # Review on #153: a leftover activation block still wins a commitless
    # reload in the web proc, so the entry carries none and the receipt says so.
    assert "carries **no `activation` block** (neither `commit` nor `require_commit`)" in app_row
    assert "`Loaded: mounted tree at head <approved-sha>, clean`" in app_row
    assert "`--local-path`, which keeps an existing `activation` block" in app_row
    flat = " ".join(step.split())
    assert "remove any `activation` block, `commit` or `require_commit`" in flat
    assert flat.index("remove any `activation` block") < flat.index("checkout --detach")
    assert "a `Loaded: snapshot of` line is a failed activation" in flat
    widget_row = next(line for line in actions.splitlines() if line.startswith("| Widget `src/`"))
    assert "--commit" not in widget_row and "the app deploy below" in widget_row


def test_the_worker_host_path_holds_on_a_host_that_has_none_of_it():
    """W147: add-a-worker-host.md is the path a fresh headless host follows,
    so every command must work there without anything a person remembers."""

    from project_board.contract.worker_operation_contract import (
        PROBLEM_BOARD_OPERATIONS,
        required_grants_for_operation,
    )

    text = (OPERATIONAL_PROCEDURE_ROOT / "add-a-worker-host.md").read_text(encoding="utf-8")

    # The install source exists before the install reads it.
    clone = text.index("git clone -q https://github.com/elenaviter/app-ecosystem.git ~/src/app-ecosystem")
    assert clone < text.index("APP_REPOSITORY=/home/<user>/src/app-ecosystem")
    assert "/home/<user>/workspaces/app-ecosystem" not in text
    # Step 6 probes the current environment step 2 installed, never a pipx one.
    assert "pipx" not in text
    assert 'PB_PYTHON="$HOME/.kdcube/client-runtime/tools/problem-board/releases/current/venv/bin/python"' in text
    # The procedure is verified after the source it belongs to is selected.
    step3 = text[text.index("## 3. Configure"):text.index("## 4. Keep")]
    assert step3.index("pb source use-code") < step3.index("pb procedure install") < step3.index("pb procedure verify")
    assert "A stale or unverifiable package is a defect in this\npath" in step3
    # What the install brings and what it does not.
    assert "They do not install Project Board itself" in text
    # Which step creates the Card.
    assert "only the last creates\na Card" in text
    # Every numbered step names the machine it runs on.
    for number in range(15):
        heading = text.index(f"\n## {number}. ")
        assert text[heading:heading + 300].count("Runs on:") == 1, number
    # The minimum grant names what the contract requires.
    relay = {op for op in PROBLEM_BOARD_OPERATIONS if list(required_grants_for_operation(op)) == ["work:relay"]}
    assert {"worker.heartbeat", "control.pull", "control.worker_settle", "mail.route", "assignment.report"} <= relay
    for op in ("project.plan.item", "plan.notes.list"):
        assert list(required_grants_for_operation(op)) == ["work:observe"], op
    assert "the grant `work:relay`" in text and "`work:observe` to read the plan" in text
    # A worker session never stops on a question nobody watches, started or resumed.
    assert text.count("--disallowedTools AskUserQuestion") >= 2


def test_the_stop_hook_rearms_a_missed_watch() -> None:
    # W182 line 0, 2026-09-24: a missed re-arm costs one turn, independent of the model noticing.
    first_run = _words(_read("references/first-run.md"))
    wake = _words(_read("references/claude-code-wake.md"))

    assert '"command": "pb worker stop-guard"' in first_run
    assert "the hook blocks the stop once and names the exact commands that re-arm the watch" in first_run
    assert "`pb procedure install --target claude-code` adds this hook with the lines above" in first_run
    assert "A missed re-arm then costs one turn" in wake
    assert "A detached or retired worker, any other session on the host, and a failure inside the hook end normally" in wake


def test_the_start_step_reads_the_project_facts_page() -> None:
    # W262, 2026-09-24: the coordinator lost where spark1 runs and how to reach it
    # to a compaction. The standing facts live on one page the context names.
    # Its hosts, agents and client release stay true across sessions and are
    # lost with a compacted context, so the start step reads it first.
    skill = _words(_read("SKILL.md"))
    assert "Facts (`project_facts_ref`: the decisions and rulings in force now)" in skill


def test_an_agent_searches_the_plan_and_the_journal_before_acting_on_a_subject() -> None:
    # W305, 2026-09-24: asked to connect the agents on spark1, the coordinator
    # followed a stale runbook and missed the host's own record, although both
    # were in the journal. The search existed, and no step told an agent to run it.
    skill = _words(_read("SKILL.md"))
    assert "When you start work on a named subject (a host, a feature, an item), search once for what the project already knows about it, not again at every step of the same task" in skill
    assert "`project.plan.search` for the plan and, for the journal of the project you attend, a search in your own clone like code" in skill
    assert "Only where the project's knowledge lives on one machine with no upstream, use `pb worker knowledge journal <subject>`" in skill
    assert "For the subject of the task, search the plan and the journal (Choose A Relevant Next Action)." in skill


def test_connecting_agents_on_another_machine_starts_at_the_operator_decisions() -> None:
    # W305, 2026-09-24: the same request skipped step 0, so nobody asked the
    # operator for agent names, repositories or GitHub access.
    skill = _words(_read("SKILL.md"))
    assert "Connecting agents on another machine follows the add-a-worker-host procedure" in skill
    assert "from its step 0, where the operator decides names, repositories and access before anything changes" in skill


def test_an_agent_acts_on_the_projects_hosts_before_asking_the_person() -> None:
    # W1058, 2026-12-01: an agent recovered a worker over ssh and the operator
    # only approved the Card link. She asked that agents do what they may on
    # the project's hosts and leave her only what needs her. The host owner's
    # allowed list is what makes it allowed; everything else keeps the
    # Authority Boundary's approval.
    skill = _words(_read("SKILL.md"))
    assert "## Act On The Project's Hosts Before Asking" in _read("SKILL.md")
    assert "A host's owner may pre-approve any of these host actions for their host by naming it on the host's allowed list (Act On The Project's Hosts Before Asking, below)." in skill
    assert "The list replaces the person's approval for exactly the steps it names." in skill
    # Review of #995 (2026-12-02): the list waives the person's approval, never
    # the coordination with the other agents on a shared host.
    assert "It never replaces the coordination: a relay restart or a `pb source` switch on a shared host still needs the notice to, and the readiness of, the other agents on that host" in skill
    assert "It is not the other agents' agreement: a relay restart or a `pb source` switch on a shared host is still announced to them and waits for their readiness." in skill
    assert "you never capture or read the screen (`tmux capture-pane`) of a session where a person types one" in skill
    assert "its owner's **allowed without asking** list, set and dated by that owner and naming whose agents may use its route" in skill
    assert "**Read the host's page before you hand the person a command for that host.**" in skill
    assert "that list is the owner's approval for exactly those steps" in skill
    assert "Leave the person only what truly needs them: an approval on their own device, a password they type, a decision." in skill
    # Codex parity (W368): a detached terminal session, not a runtime-only tool.
    assert "`ssh <route> tmux new -d -s <name> '<command>'`" in skill
    assert "This works the same from Claude Code and from Codex." in skill
    assert "Never borrow another owner's access." in skill
    assert "You never type, read, print or store a password or credential, and" in skill
    # Operator, 2026-12-03 (Always-On Rule 7): a person's own typing starts in their own terminal or device.
    assert "the person types it into the prompt you started" not in skill
    assert "send a board `decision` for them to do it in their own session or device, or as that host's page says, never an attach to a session you started" in skill
    assert "End a process only by its exact PID." in skill
    assert "A step on no page keeps the approval the Authority Boundary above requires." in skill
    assert "add one dated line to the host's page when the step taught something" in skill
    # The ruling, verbatim.
    assert "so most of the things you could try doing yourself. and only leave for me those that are not possible." in skill
    assert "this is bn overall about the level of the board project team awareness about the scope and helofulness" in skill


def test_an_agent_sets_up_its_workspace_from_the_project_record():
    """W304 finding 39: attending a project brings its record, and the agent clones from it."""

    skill = " ".join(reference_text(source_package_path() / "SKILL.md").split())
    reference = " ".join((source_package_path() / "references" / "project-workspace.md").read_text(encoding="utf-8").split())
    assert "whenever you are added to a project, set up its workspace from its record: [project workspace](references/project-workspace.md)" in skill
    assert "pb worker context --project-ref <project>" in reference
    assert "the repository lives at `<workspace>/<alias>`" in reference
    assert "The journal repository (role `journal`) is optional and cloned like any other" in reference
    assert "The project may assign that role to any repository and path" in reference
    assert "No per-agent journal worktree or branch spans unrelated items" in reference
    assert "an unmerged entry correctly returns `journal_entry_not_found`" in reference
    assert "<workspace>/wt/journal-<alias>" not in reference
    assert "work/journal-<agent-alias>" not in reference
    assert "tell the operator by name, with its alias and URL" in reference


def test_an_assignment_notice_is_settled_after_working_not_after_completion() -> None:
    # W304 finding 51, 2026-09-25: the reaction settled the notice last, after
    # `completed`, but `pb worker renew` refuses a lease held past
    # MAX_MAIL_HOLD_SECONDS (an hour) and redelivers it. claude-ops's W313
    # notice was refused that way mid-work.
    from project_board.client import store

    assert store.MAX_MAIL_HOLD_SECONDS == 3600
    skill = _words(_read("SKILL.md"))
    reaction = skill[skill.index("The `begin_work` reaction, in order:"):skill.index("`working` and `blocked` are progress reports;")]
    assert "2. Report `working` (it sets Working), settle the notice's lease at once (no lease outlives an hour; the row carries the work)" in reaction
    assert "Settle the notice's lease once." not in reaction
    delivery = _words(_read("references/delivery-and-recovery.md"))
    assert "**A lease is held for at most an hour, renewals included** (`MAX_MAIL_HOLD_SECONDS`, 3600)." in delivery
    assert "`field_mail_held_too_long`" in delivery
    assert "An assignment notice is settled right after `working` is accepted" in delivery


def test_project_environment_is_the_final_workspace_setup_step() -> None:
    reference = _words(_read("references/project-workspace.md"))
    assert "read the environment page that the same `pb worker context` result names as `project_environment_ref`" in reference
    assert "build and prove the environment from that page on demand, before the first test or build you run, and before interpreting a test failure" in reference
    assert "The team adds the setup or correction to the project page" in reference


def test_the_coordinator_role_is_handed_over_with_its_note_and_addressed_as_a_role() -> None:
    # W313 step 6: when to hand over, what the note contains, what the
    # successor does first, and the role address.
    coordinator = _words(_read("references/coordinator.md"))
    assert "## Hand the coordinator role over" in _read("references/coordinator.md")
    assert "`--recipient coordinator` with `--project-ref`" in coordinator
    assert "pb coordinate project.coordinator.note.write" in coordinator
    for section in (
        "runtime_windows", "merge_queue", "operator_waits", "promised_notifications",
        "blocked_on", "research_owners", "onboarding_checks", "integrators",
    ):
        assert f"`{section}`" in coordinator
    assert "Every section is required, `none` when there is nothing" in coordinator
    assert "press **Make coordinator** on the successor" in coordinator
    assert "The note then says `not_supplied`" in coordinator
    assert "pb coordinate project.coordinator.get --object-ref <project-ref>" in coordinator
    # W1039 (operator, 2026-11-30): the new coordinator is the coordinator; the role moves any time; a
    # handover question is only recommended; a former coordinator forwards mail that needs the role.
    assert "marked `redirected_from`" not in coordinator
    assert "nothing requires the previous coordinator to hand over first" in coordinator
    assert "This is a recommendation, never a condition" in coordinator
    assert "forward it to `--recipient coordinator` and tell the sender who holds the role" in coordinator

    assert "A successor that must run a runtime window has to be able to deploy: an agent on the host that runs the runtime" in coordinator
    collaboration = _words(_read("references/collaboration.md"))
    assert "Rule 8 covers work items. The fence is on the implementation assignment" in collaboration
    assert "Only the coordinator reissues that assignment. The coordinator role itself moves by" in collaboration
    skill = _words(_read("SKILL.md"))
    assert "Mail for whoever coordinates goes to `--recipient coordinator`" in skill


def test_workers_mail_each_other_by_name_and_the_coordinator_by_its_role() -> None:
    # W1039 (operator, 2026-11-30): "i.e. to each other by name, but to coord using its role."
    skill = _words(_read("SKILL.md"))
    assert "## Address Mail: Teammates By Name, The Coordinator By Role" in _read("SKILL.md")
    assert "goes to `--recipient coordinator` with `--project-ref`, never to the coordinator's name" in skill
    assert "mail still waiting when the role moves follows it to the new coordinator" in skill
    assert "--recipient <current-coordinator>" not in _read("references/delivery-and-recovery.md")


def test_a_routed_item_carries_its_dependencies_from_the_filing_call() -> None:
    # Operator ruling, 2026-09-25: six items went out without dependencies and
    # their order lived only in one coordinator's head.
    coordinator = _words(_read("references/coordinator.md"))
    assert "5. Set the new item's dependencies in the same call. `depends_on` lists the `identity_ref` of every item that must land first" in coordinator
    assert 'goes in the description as "Related:"' in coordinator
    assert "Recheck both directions when you rescope an item or split out a step." in coordinator


def test_the_coordinator_reference_opens_with_what_the_coordinator_is_for() -> None:
    # W313 handover finding 5, 2026-09-25: codex-coord became acting
    # coordinator after reading coordinator.md, did every act correctly and
    # never spoke to the operator. The job lived only in the outgoing
    # coordinator's private memory, so it is written here, first.
    # W563: the index lists it first, and its module opens with it.
    index = _read("references/coordinator.md")
    modules = re.findall(r"\]\((coordinator/[^)]+\.md)\)", index[index.index("## Modules"):])
    assert modules[0] == "coordinator/what-the-coordinator-is-for.md"
    first = _read("references/coordinator/what-the-coordinator-is-for.md")
    assert [line for line in first.splitlines() if line.startswith("## ")][0] == "## What the coordinator is for"
    raw = reference_text(PROCEDURE_ROOT / "references/coordinator.md")
    coordinator = _words(raw)
    for phrase in (
        "The coordinator works for the operator.",
        "You speak to the operator; the operator should not have to ask.",
        "The operator is your principal.",
        "A previous coordinator stops directing the operator and answers only mail addressed to it by name.",
        "Keep the operator informed unasked",
        "ask with a notifying kind (`decision`, `question`, `blocked`)",
        "Answer every message the operator sends through the board with a correlated reply before continuing.",
        "situation, then verdict",
        "Name items by key and title, never a bare number.",
        "You drive the team; you do not wait for it.",
        "Ask the worker; do not infer from files.",
        "Before editing durable implementation work, route it to an available suitable worker and record the durable assignment so the Card visibly names who is responsible.",
        "The coordinator implements it directly only when no suitable working hand is available or when completing a narrow integration correction already in flight.",
        "tell that worker first, then the operator",
        "The runtime is the operator's; the mechanics are yours.",
        "No runtime window (reload, refresh, client switch) without the operator's go.",
        "Do not ask the operator about the mechanics.",
        "[Worker budgets](worker-budgets.md)",
    ):
        assert phrase in coordinator, phrase
    # The successor reads it before anything else it inherits.
    assert (
        "0. Read [What the coordinator is for](what-the-coordinator-is-for.md), the "
        "first module of the coordinator reference. From now on you speak to the operator."
    ) in coordinator
    # And the skill sends a role holder there first.
    skill = _words(_read("SKILL.md"))
    assert (
        "When you hold the coordinator role, read its first "
        "section, What the coordinator is for, before anything else"
    ) in skill


GENDERED_PRONOUNS = re.compile(r"\b(she|her|hers|herself|he|him|his|himself)\b", re.IGNORECASE)
QUOTED = re.compile(r'"[^"\n]*"|\u201c[^\u201d\n]*\u201d|`[^`\n]*`')


def test_the_procedure_names_no_gender_for_the_operator_or_anyone() -> None:
    # Operator, 2026-09-25: "i hope she is not part of procedure. because
    # operator can be also he." The procedure says "the operator" or
    # "they"; a quoted ruling stays verbatim, so text inside quotation marks
    # and inline code is exempt. The check covers the class, every file of the
    # package, not the lines fixed when it was found.
    package = source_package()
    found = []
    for relative in [package["entrypoint"], *package["references"]]:
        for number, line in enumerate(_read(relative).splitlines(), 1):
            for match in GENDERED_PRONOUNS.finditer(QUOTED.sub("", line)):
                found.append(f"{relative}:{number}: {match.group(0)!r} in {line.strip()[:100]}")
    assert found == [], "\n".join(found)


def test_a_window_that_refreshes_and_moves_an_app_checks_the_app_out_first():
    """W304 U3: the refresh loads the app at startup; a later reload keeps cached submodules."""

    profile = _words(_profile())
    step = profile.split("## Execute (coordinator step 5)", 1)[1].split("## Verify", 1)[0]
    assert "**When one window refreshes the platform and moves an app**" in step
    assert "check the app's deploy worktree out at its approved commit **before** `kdcube refresh --build`, then refresh" in step
    assert "`ImportError: card_delegable_grants`" in step
    assert step.index("**before** `kdcube refresh") < step.index("**check the receipt")


def test_runtime_actions_orders_a_platform_rebuild_before_a_board_that_moves_operations():
    """2026-09-26 03:32-03:36Z: the board would not load after W326.

    A board reload alone met a platform image whose operation contract lacked
    `review.assign`, and the board refuses to load while its handlers and that
    contract differ. The procedure says the order, and its diff check must find
    every operation id in the contract, or a change of format would hide one.
    """

    runtime = _profile()
    assert "Project Board operation policy and handler table differ" in runtime
    assert "check the approved board commit out in its deploy worktree **without reloading**" in runtime
    assert "a platform rebuild before the board commit is checked out" in runtime
    assert "services/operation_dispatch.py" in runtime
    command = re.search(r"grep -E '(?P<pattern>[^']+)'", runtime.split("## Does This Change Move Board Operations?", 1)[1])
    assert command, "the check command is in the section"
    pattern = command.group("pattern").replace("\\{", "{").replace("[[:space:]]", r"\s")
    pattern = pattern.replace("{", r"\{")

    from project_board.contract import worker_operation_contract as contract

    source = Path(contract.__file__).read_text(encoding="utf-8")
    added = {line.split('"')[1] for line in ("+" + row for row in source.splitlines()) if re.match(pattern, line)}
    assert added == set(contract.PROBLEM_BOARD_OPERATION_POLICIES), sorted(
        added ^ set(contract.PROBLEM_BOARD_OPERATION_POLICIES)
    )


def test_a_project_declares_its_instructions_and_runtimes_and_actions_release_a_ref():
    """W262 lines 1-3, 6: project data, not skill text; every action releases a named ref."""

    skill = " ".join(_read("SKILL.md").split())
    actions = " ".join(_read("references/runtime-actions.md").split())
    coordinator = " ".join(_read("references/coordinator.md").split())
    assert "Instructions (`project_instructions_ref`: what the project is" in skill
    assert "who triggers it and the ref it releases in each repository it loads (`releases`)" in skill
    assert "the commands live in the runtime's profile (`local_profile`), never here, and a project with none has no runtime actions" in skill
    assert "Every action loads, per repository, the commit its ref names, never a working tree, and its result names each repository, ref and commit." in skill
    assert "## Project Runtimes" in _read("references/runtime-actions.md")
    assert "**A runtime action releases its refs.**" in actions
    assert "**Its result names what loaded:** each repository, its ref, and the commit the ref named when it loaded." in actions
    assert "1. **Integrate onto the named ref first.**" in coordinator
    assert coordinator.index("1. **Integrate onto the named ref first.**") < coordinator.index("2. **Read the dashboard first**")
    assert "On one machine this is the same step" in coordinator and "On several machines" in coordinator


KDCUBE_RUNTIME_COMMANDS = (
    "kdcube refresh",
    "bundle reload",
    "bundle config apply",
    "--maintainer-local-python-package",
    "bundles.yaml",
    "bundles.template.yaml",
    "deploy worktree",
    "--local-path",
    "refresh --build",
)


def test_the_generic_worker_procedure_carries_no_kdcube_runtime_command():
    """W262 line 8: a worker on an independent project receives no refresh or
    bundle instruction; the KDCube commands live in the KDCube runtime profile."""

    documents = [PROCEDURE_ROOT / "SKILL.md", *sorted((PROCEDURE_ROOT / "references").glob("*.md"))]
    assert len(documents) > 2
    found = [
        f"{document.relative_to(PROCEDURE_ROOT)}: {command!r}"
        for document in documents
        for command in KDCUBE_RUNTIME_COMMANDS
        if command in " ".join(document.read_text(encoding="utf-8").split())
    ]
    assert found == [], "\n".join(found)


def test_the_kdcube_maintainer_profile_holds_the_runtime_actions():
    """W262 line 4: the profile reproduces refresh with package selectors and bundle reload."""

    profile = _profile()
    words = _words(profile)
    assert "id: kdcube.procedures.runtime-profile-maintainer" in profile
    assert "kdcube refresh" in profile
    assert "--maintainer-local-python-package" in profile
    assert "kdcube bundle reload" in profile
    assert "`bundle config apply`" in profile
    assert "`profile_ref`" in profile and "`local_profile`" in profile
    assert "**Every action releases, in each repository it loads, the commit its ref names**" in words
    assert "**Its receipt names each of those commits**" in words
    assert "A reload is always addressed to a commit" in words
    # The generic package points there and says the commands are the profile's.
    actions = _words(_read("references/runtime-actions.md"))
    assert "(repo:app-ecosystem/products/kdcube/procedures/runtime-profile-maintainer.md)" in actions
    assert "are in that runtime's profile, never on this page" in actions
    assert "A reload without a commit stages the working tree" not in actions

def test_the_board_descriptor_is_synced_by_the_committed_tool_before_the_reload():
    """W353: the board's live descriptor entry was hand-synced twice by scratch
    scripts; the profile names the committed tool, where it runs in a window,
    and the catalog check after it."""

    words = _words(_profile())
    step = words[words.index("**The board's descriptor entry**"):words.index("**The platform:**")]
    assert "after the deploy worktree checkout and any `kdcube refresh`, and before `kdcube bundle reload problem-board@1-0`" in step
    assert "playground/domain-solution/tools/sync_board_descriptor.py" in step
    assert "--apply" in step
    assert "After the reload run `kdcube bundle catalog check --workdir <workdir>`." in step
    assert "never by hand-editing the entry" in step


def test_the_profile_client_selection_command_parses_without_a_host_action():
    """The profile teaches the executable AE-only selection contract, without switching it."""
    from project_board.client.cli import build_parser

    step = _profile().split("**The Project Board client**", 1)[1].split(
        "Why the deploy worktree:", 1
    )[0]
    commands = re.findall(r"```bash\n(.*?)```", step, re.DOTALL)
    assert len(commands) == 1
    tokens = shlex.split(commands[0].replace("\\\n", " "))
    assert tokens[:3] == ["pb", "source", "use-code"]
    parsed = build_parser().parse_args(tokens[1:])
    assert parsed.repository == "<app-ecosystem-repository>"
    assert parsed.ref == "<released-ref>"
    assert parsed.expect == "<approved-app-ecosystem-sha>"
    assert parsed.retired_expect_kdcube is None
    assert "--expect-kdcube" not in step
    assert "separately" in step


def test_the_descriptor_sync_uses_an_already_prepared_interpreter():
    step = _profile().split("**The board's descriptor entry**", 1)[1].split(
        "**The platform:**", 1
    )[0]
    assert "prepared Python interpreter" in _words(step)
    assert step.index('"$SYNC_PY" -c \'import yaml\'') < step.index(
        "sync_board_descriptor.py"
    )
    assert step.count('"$SYNC_PY" "$DA/playground/domain-solution/tools/sync_board_descriptor.py"') == 2
    assert "python \"$DA/" not in step
    assert "python3 \"$DA/" not in step
    assert "stop before the window" in _words(step)


def test_the_profile_and_owning_consent_doc_follow_resource_authority():
    step = _words(_profile().split("**The board's descriptor entry**", 1)[1].split(
        "**The platform:**", 1
    )[0])
    assert "`catalog`" in step and "`in_effect_review`" in step
    assert "`remote_mcp`" in step and "`suspended_until_accepted`" in step
    assert "Wording changes affect digests" in step
    assert "capability or grant changes" in step
    assert "new operations are not granted by descriptor sync" in step
    assert "docs/connection-hub/package/delegated-cards.md#per-resource-accepted-state" in step
    assert "the operation stays suspended until" not in step
    owning = _words((_repository_root() / "docs/connection-hub/package/delegated-cards.md").read_text())
    assert "`catalog`" in owning and "`in_effect_review`" in owning
    assert "`remote_mcp`" in owning and "`suspended_until_accepted`" in owning
    assert "Every other changed selected operation keeps the digest the card accepted before and stays suspended" not in owning


def test_delegation_is_not_free_and_its_reason_is_stated():
    """Operator 2026-09-25: delegate only when net positive; no polling; independent pools first."""

    coordinator = " ".join(_read("references/coordinator.md").split())
    assert "**Delegation is not free** (operator, 2026-09-25)." in coordinator
    assert "only when the parallel work is net positive after the overhead of briefing it, reviewing what comes back and settling it" in coordinator
    assert "It does not wait on a delegate with repeated short empty checks or status polls" in coordinator
    assert "Portable work goes first to an independent, less used quota pool" in coordinator
    assert "Why: a delegation that costs more to brief and check than it saves spends the same shared budget twice" in coordinator


def test_worker_and_coordinator_use_the_complete_pb_cli_path():
    """Operator 2026-09-29: teach the ordinary PB path positively and completely."""

    skill_raw = _read("SKILL.md")
    skill = " ".join(skill_raw.split())
    interface_raw = _read("references/pb-command-interface.md")
    interface = " ".join(interface_raw.split())
    raw = _read("references/coordinator.md")
    coordinator = " ".join(raw.split())
    assert "[PB command interface](references/pb-command-interface.md)" in skill_raw
    assert "`pb worker ...` owns this native session's enrollment" in interface
    assert "`pb coordinate <operation-id> --object-ref <project-ref> ...` invokes one canonical governed project operation" in interface
    assert "Search for the subject with `project.plan.search`" in interface
    assert "Read one current item with `project.plan.item`" in interface
    assert "Read its notes with `plan.notes.list`" in interface
    assert "Update it with `plan.item.update`" in interface
    assert "Read the returned code, message and fields as the result" in interface
    assert "### Route through Project Board's worker CLI, with the complete assignment payload" in raw
    assert "pb worker context --project-ref <project-ref>" in coordinator
    assert "pb coordinate project.plan.item" in coordinator
    assert "pb coordinate assignment.assign" in coordinator
    for field in (
        '"work_ref"',
        '"worker_name"',
        '"expected_ownership_version"',
        '"source_repositories"',
        '"source_repository_ref"',
        '"source_base_commit"',
        '"source_branch"',
        '"idempotency_key"',
    ):
        assert field in raw
    assert '"source_repository_ref": "<copy source_repositories[0].repository_ref>"' in raw
    assert '"source_base_commit": "<copy source_repositories[0].base_commit>"' in raw
    assert '"source_branch": "<copy source_repositories[0].branch>"' in raw
    assert "never guess it from a clone name" in coordinator
    assert "preserve the returned code and fields" in coordinator


def test_review_uses_a_detached_exact_head_tree_under_rv():
    """Operator 2026-09-29: review checkouts are visible, exact and separate from implementation."""

    skill = " ".join(_read("SKILL.md").split())
    workspace = " ".join(_read("references/project-workspace.md").split())
    assert "use the detached exact-head review tree under `<workspace>/rv/`" in skill
    assert "`<workspace>/wt/<item>-<alias>`" in workspace
    assert "`<workspace>/rv/<item>-<alias>-<short sha>`" in workspace
    assert "A review tree goes as soon as the verdict is recorded" in workspace


def test_the_kdcube_profile_gives_deploy_worktrees_a_gitdir_the_container_can_read():
    """W262 line 4 proof (dev-main 2026-09-26): an absolute gitdir left the receipt without git evidence."""

    words = " ".join(_profile().split())
    assert "### A deploy worktree the container can read" in _profile()
    assert "`git -C <checkout> worktree add --relative-paths <deploy-worktree> <sha>`" in words
    assert "Before 2.48 (dev-main runs 2.43): after `git worktree add`, rewrite the worktree's `.git` file" in words
    assert "`head -1 <deploy-worktree>/.git` starts with `gitdir: ../`, never `gitdir: /`" in words
    assert "a `Loaded: mounted tree` line with `(no git evidence: ...)` is a failed proof because it names no commit" in words


def test_the_kdcube_profile_verifies_with_the_platform_attestations():
    """W31: verify by version and symbol comparisons, and stop on MISMATCH or UNKNOWN."""

    profile = _profile()
    section = profile[profile.index("## Verify in the running artifact"):profile.index("## Who clears a refresh")]
    words = " ".join(section.split())
    assert "`kdcube info --workdir <workdir>`" in words
    assert "**A descriptor-only apply** (a config change with the commit unchanged) is not proven by `MATCH`" in words
    assert "`kdcube bundle catalog check --workdir <workdir>`" in words
    assert "`kdcube bundle status <bundle-id> --live --json --workdir <workdir>`" in words
    assert "`pb source status`" in words
    assert "**`MATCH`** is the proof; **`MISMATCH`** (the command exits nonzero) or **`UNKNOWN`**" in words
    assert "is a stop" in words
    assert "never timestamps" in words
    before = " ".join(profile[profile.index("### The host `kdcube` CLI is current"):profile.index("## Execute (coordinator step 5)")].split())
    assert "A CLI older than the platform's attestation commits prints no \"Source Attestation\" section" in before
    assert "`git -C <kdcube checkout> rev-parse HEAD` equals it" in before
    assert "`git -C <kdcube checkout> status --porcelain --untracked-files=no` is empty (tracked changes only" in before
    # The hand checks it replaces are gone.
    assert "`dist/` inside the container carries the new source" not in words


def test_a_review_verdict_reaches_the_author_by_board_mail():
    # 2026-09-26: a verdict posted only as a review comment on applications#165
    # reached nobody, and a one-test request sat unseen for 1 h 45 min.
    collaboration = _words(_read("references/collaboration.md"))
    assert "the verdict also goes to the author by board mail (the head, the verdict, the link)" in collaboration
    assert "Mail may point at it and carries the verdict" not in collaboration


def test_the_descriptor_sync_step_ticks_new_operations_on_the_project_control_card():
    # W331 (operator, 2026-09-26): a refresh after new operations reached the
    # catalog did not help until they were ticked on the project Control Card.
    profile = " ".join(_profile().split())
    assert "a project admin ticks the new operations on the project Control Card" in profile
    assert "work_worker_operation_withheld_by_control_card" in profile


def test_a_review_is_routed_in_the_turn_it_arrives():
    # 2026-09-26: W15 waited in Review for hours with the coordinator as default
    # reviewer while its last check needed the operator's browser.
    coordinator = " ".join(_read("references/coordinator.md").split())
    assert "**Route the reviews an author could not place (W326), in the turn they arrive.**" in coordinator
    assert "board mail of kind `decision`, so it reaches their Telegram" in coordinator
    assert "**an independent verifier**, an agent that did not do the work, whenever the check needs a deploy, a browser or a test account" in coordinator
    assert "tell the operator at once with a notifying kind (`blocked`)" in coordinator
    assert "never mention it only inside a longer list" in coordinator


def test_the_skill_says_which_mail_kinds_reach_the_operators_telegram():
    # 2026-09-26: a Telegram test sent as `reply` never reached Telegram.
    skill = " ".join(_read("SKILL.md").split())
    assert "`progress`, `update`, `reply` and `result` stay on the board" in skill
    assert "only `question`, `decision`, `blocked`, `delivery_failed` reach their Telegram" in skill


def test_cards_are_edited_only_in_connection_hub():
    # Operator ruling 2026-09-26: the board had built a second Card editor that
    # kept its own copy of the decision and overwrote Connection Hub edits.
    collaboration = " ".join(_read("references/collaboration.md").split())
    assert "## Rule 12. Cards are edited only in Connection Hub" in collaboration
    assert "It never builds its own Card editor, and it never keeps a stored copy of the decision" in collaboration
    assert "declared with the operations in the service catalog" in collaboration


def test_new_operations_are_ticked_on_the_project_control_card_before_refresh():
    coordinator = " ".join(_read("references/coordinator.md").split())
    assert "a project admin ticks them on the project Control Card in Connection Hub first, and only then refreshes Cards" in coordinator
    assert "`work_worker_operation_withheld_by_control_card`" in coordinator


def test_knowledge_goes_to_the_journal_or_the_procedure_not_private_memory():
    coordinator = " ".join(_read("references/coordinator.md").split())
    # W370 (operator, 2026-09-27): rulings live in project files, history in the journal.
    assert "rulings live in project files, not in any agent's private memory" in coordinator
    assert "Practice that helps any coordinator or worker goes in this procedure" in coordinator
    assert "Private agent memory holds only that agent's personal preferences" in coordinator



def test_an_agent_attends_up_to_three_projects_of_its_owner():
    # W1060 (operator, 2 Dec 2026): "when it join another project it should be again consent. i agree. new card";
    # this replaces the 2026-09-26 one-project rule.
    skill = " ".join(_read("SKILL.md").split())
    identity = " ".join(_read("references/identity-and-authorization.md").split())
    workspace = " ".join(_read("references/project-workspace.md").split())
    assert "An agent attends one project at a time" not in skill
    assert "An agent attends up to three projects of its owner" in skill
    assert "A coordinator attends only the project it coordinates" in skill
    assert "field_project_ref_required" in skill
    assert "## A Card per further project" in _read("references/identity-and-authorization.md")
    assert "pb worker authorize <profile> --project-ref <B> --device" in identity
    assert "project.worker.card_ready" in identity and "project.worker.card_confirm" in identity
    assert "work_worker_project_card_required" in identity
    assert "work_relay_project_card_unavailable" in identity
    assert "two successive successful reads" in identity
    assert "--forget" in identity and "never the person" in identity
    assert "<agent folder>/<project id>/" in workspace
    assert "pb worker workspace-migrate --project-ref <first project>" in workspace



def test_the_reviewer_operator_is_any_person_and_operator_name_is_one():
    coordinator = " ".join(_read("references/coordinator.md").split())
    assert "`operator` is any person in the project" in coordinator
    assert "Use `operator:<user id>` only when a particular person must look" in coordinator



def test_a_board_release_bumps_the_apps_release_record():
    coordinator = " ".join(_read("references/coordinator.md").split())
    assert "**Bump the app's release record.**" in coordinator



def test_a_behaviour_change_carries_its_public_documentation():
    collaboration = " ".join(_read("references/collaboration.md").split())
    assert "## Rule 13. A behaviour change carries its documentation in the same change" in collaboration
    assert "The reviewer checks it and refuses a behaviour change without it" in collaboration



def test_journaling_and_signals_are_opened_from_the_skill():
    skill = " ".join(_read("SKILL.md").split())
    assert "[journaling](references/journaling.md)" in skill
    assert "[signals](references/signals.md)" in skill
    assert "(repo:app-ecosystem/products/project-board/docs/README.md)" in skill


def test_a_second_person_approves_with_the_device_flow_and_the_agent_detects_it():
    # 2026-09-26: a second person's enrollment opened the first person's browser,
    # and the agent waited to be told "done".
    skill = " ".join(_read("SKILL.md").split())
    # W367: always --device, not only for a second person (operator, 2026-09-26).
    assert "present its exact `pb worker authorize <profile> --device`" in skill
    assert "never drop `--device`" in skill
    assert "confirm the approval yourself with `pb worker inspect`" in skill
    first_run = " ".join(_read("references/first-run.md").split())
    assert "Always keep `--device`" in first_run
    assert "the person approving owns the Card and may not be the one signed in" in first_run
    assert "do not wait to be told \"done\"" in first_run


def test_the_workspace_comes_from_the_host_root_never_the_session_folder():
    # 2026-09-26: an agent started in a shared checkout was handed that checkout.
    skill = " ".join(_read("SKILL.md").split())
    assert "never the folder this session started in and never a path you choose" in skill
    assert "`pb worker connect-project` clones the project's repositories into it" in skill and "reports it" in skill
    workspace = " ".join(_read("references/project-workspace.md").split())
    assert "else `<agent workspace root>/<your alias>` (`workspace_source: host_root`)" in workspace
    assert "`pb host configure --agent-workspace-root`" in workspace


def test_rehearsing_an_official_flow_gives_no_hints():
    # Operator, 2026-09-26: prototyping is guided, a rehearsal is not.
    coordinator = " ".join(_read("references/coordinator.md").split())
    assert "**Rehearsing an official flow gives no hints.**" in coordinator
    assert "the agent uses only the installed client and skill" in coordinator
    assert "then the agent re-reads the skill and continues from it" in coordinator


def test_the_official_command_starts_an_agent_session():
    # Operator, 2026-09-26: the person-facing enroll page, exactly this simple.
    enroll = " ".join((PROCEDURE_ROOT.parent / "enroll-an-agent.md").read_text(encoding="utf-8").split())
    assert "## 1. Create the agent's workspace, then start it" in enroll
    assert 'cd "$HOME/.kdcube/pb/workspaces/$ALIAS" && env CLAUDE_CONFIG_DIR="$HOME/.claude-accounts/$ACCOUNT" claude --add-dir "$HOME/.kdcube" --dangerously-skip-permissions --disallowedTools AskUserQuestion' in enroll
    assert 'codex -C "$HOME/.kdcube/pb/workspaces/$ALIAS" --sandbox danger-full-access --ask-for-approval never --search' in enroll
    assert "## 2. Enroll it to the pool" in enroll and "`pb worker authorize <profile> --device`" in enroll
    assert "## 3. Connect it to your project" in enroll
    skill = " ".join(_read("SKILL.md").split())
    assert "enroll-an-agent.md" in skill
    first_run = " ".join(_read("references/first-run.md").split())
    assert "enroll-an-agent.md" in first_run
    host = " ".join((PROCEDURE_ROOT.parent / "add-a-worker-host.md").read_text(encoding="utf-8").split())
    assert "[enroll an agent](./enroll-an-agent.md)" in host


def test_rehearsal_gaps_are_closed():
    # Onboarding rehearsal on .11, 2026-09-26: six places the skill left an agent guessing.
    skill = " ".join(_read("SKILL.md").split())
    assert "What `pb worker context` names is read after you attend a project (step 7)" in skill
    assert "An empty instructions ref means the project has none yet: ask the coordinator." in skill
    assert "chronicle" not in skill.split("## Receive Addressed Input")[0]
    workspace = " ".join(_read("references/project-workspace.md").split())
    assert "Onboarding does not build it" in workspace


def test_step_5_starts_the_watch_the_guard_can_find():
    # W345, 2026-09-26 16:10Z: a coordinator followed step 5 literally, a
    # background shell running a bare `pb worker watch`. The guard finds
    # watches by the session id in their command line, so it could neither
    # replace nor end that one, and a plain background shell has no cap and
    # posts no end notice.
    skill = _read("SKILL.md")
    step_5 = skill.split("   - **Claude Code:**", 1)[1].split("\n6. ", 1)[0]
    [step_command] = re.findall(r"```bash\n\s*(.+?)\n\s*```", step_5)
    wake = _words(_read("references/claude-code-wake.md"))
    guard = re.search(
        r"start a fresh watch with the Monitor tool \(`(?P<command>[^`]+)`, timeout (?P<timeout>\d+) ms\)",
        wake,
    )
    assert guard, "the guard prompt names its Monitor command and timeout"
    assert step_command == guard["command"]
    words = _words(step_5)
    assert "with the Monitor tool, `timeout_ms` 1800000" in words
    assert guard["timeout"] == "1800000"
    assert "for why a background shell is not the facility" in words
    assert "A plain background shell (`run_in_background`, `&`, `nohup`) is not the facility" in wake
    assert "A bare `pb worker watch` carries no session id in its command line" in wake
    # The guard's pattern, with <id> bound, finds the step-5 watch and not a bare one.
    [pattern] = re.findall(r'pgrep -d, -f "([^"]+)"', wake)
    session = "398cdfe7-d80d-41fe-bc3b-22fb8823335f"
    finds = re.compile(pattern.replace("<id>", re.escape(session)))
    assert finds.search(step_command.replace("<id>", session))
    assert not finds.search("pb worker watch")


def test_a_shared_contract_change_runs_the_other_repositorys_suite():
    # W352: a client change the board app's tests encode was approved on the
    # package suite alone, and eight board tests failed on main.
    collaboration = " ".join(_read("references/collaboration.md").split())
    gate = collaboration[collaboration.index("## Rule 5. The merge gate"):collaboration.index("4. **Runtime import path")]
    assert "A change to a contract another repository's code or tests exercise" in gate
    assert "runs that repository's suite against the change's head too, author and reviewer both, before approval" in gate
    assert "the counts name both repositories" in gate


def test_a_new_agent_is_reachable_before_it_attends_a_project():
    # W304 finding 24 and decision 3: the watch runs before approval, so the
    # approval arrives as its event; and no-project mail reaches an agent that
    # attends none, by its exact stable name.
    skill = " ".join(_read("SKILL.md").split())
    step_4 = skill[skill.index("4. Follow `next`"):skill.index("5. Establish the notification path")]
    assert "Claude Code: start the step-5 watch before this step, so the approval arrives as its `control_plane.connected` event" in step_4
    assert "Without a project, only an agent that attends none can be mailed, by that name (`request`, `reply` or `ping`)" in skill
    wake = " ".join(_read("references/claude-code-wake.md").split())
    assert "Start the watch right after `pb worker listen`, before `pb worker authorize`." in wake
    host = " ".join((PROCEDURE_ROOT.parent / "add-a-worker-host.md").read_text(encoding="utf-8").split())
    assert "while one of them attends no project, anyone who knows its exact stable name (never its alias) may send it a request, reply or ping" in host


def test_the_merger_retargets_a_stacked_change_request_and_proves_the_merged_tree():
    # W354: a stacked change request merged into its base branch after that
    # base landed, so its content never reached main; and a merge on a tested
    # merged tree replaced a rebase round, proven by comparing trees.
    coordinator = " ".join(_read("references/coordinator.md").split())
    merge = coordinator[coordinator.index("### Merge"):coordinator.index("## Release a stalled assignment")]
    assert "Before merging a change request whose base is not the integration branch, retarget it to `main` (`gh pr edit <number> --base main`), or merge it only after its base has merged and it has been retargeted." in merge
    assert "Never merge a stacked change request into its base branch after that base landed" in merge
    assert "When approved heads are behind `main`, the merger may test the exact merged tree instead of asking for a rebase" in merge
    assert "run each affected repository's suites on that tree (gate 3)" in merge
    assert "After merging, prove `main`'s tree equals the tested tree." in merge
    assert "git rev-parse origin/main^{tree}" in merge
    collaboration = " ".join(_read("references/collaboration.md").split())
    gate_2 = collaboration[collaboration.index("2. **Base current:**"):collaboration.index("3. **Suites green")]
    assert "The merger may instead test the exact merged tree" in gate_2
    assert "(`coordinator.md`, Merge)" in gate_2
    # The operator's rule of 2026-09-26 20:45Z: two change requests claimed the
    # same revision twice in one day, so the merger sets it, never the author.
    assert "**The merger sets the procedure revision; authors never bump it.**" in merge
    assert "The merger sets the next revision at merge time, in merge order, with one commit on the merged branch" in merge
    gate_3 = collaboration[collaboration.index("3. **Suites green"):collaboration.index("4. **Runtime import path")]
    assert "`test_package_content_is_recorded_for_its_revision` skips on an author's head with the reason \"procedure changed; the merger sets the revision\"" in gate_3
    assert "`PB_REQUIRE_REVISION_RECORDED=1`" in merge
    skill = " ".join(_read("SKILL.md").split())
    assert "leave the revision to the merger" in skill
    assert "advance the package revision" not in skill
    agent_worker = " ".join((PROCEDURE_ROOT.parent / "agent-worker.md").read_text(encoding="utf-8").split())
    assert "The merger sets that revision at merge time, in merge order; an author never bumps it" in agent_worker
    assert "PB_REQUIRE_REVISION_RECORDED=1" in agent_worker


def test_the_knowledge_keeper_role_is_generic_and_owns_its_hand_over() -> None:
    # W302 (operator, 2026-10-04): an optional knowledge keeper, a role like the
    # coordinator's; the journal is a different thing; PB holds only the general
    # contract, and each project's files hold its implementation.
    keeper = _words(_read("references/knowledge-keeper.md"))
    journaling = _words(_read("references/journaling.md"))
    skill = _words(_read("SKILL.md"))

    assert "a role like the coordinator's, optional per project" in keeper
    assert "The journal and the knowledge base are different things" in keeper
    assert "never in this procedure" in keeper
    assert "**At the milestone, before or after the merge.**" in keeper
    assert "the insights themselves (failures and their conditions, corrected moves, lessons) go into the journal, which you write" in keeper
    assert "**When unsure, send it,** marked \"keeper decides\"" in keeper
    assert "separate agent, with no maintenance context, ask one retrieval question per changed concept" in keeper
    assert "confirms the wrong answer is gone" in keeper
    assert "When the project has a keeper, search its knowledge once for the subject before designing" in keeper
    assert "[knowledge keeper](knowledge-keeper.md)" in journaling
    assert "## The knowledge role" not in _read("references/journaling.md")
    assert "search its knowledge for the subject too ([knowledge keeper](references/knowledge-keeper.md))" in skill
    # The general procedure names no implementation of ours.
    raw = _read("references/knowledge-keeper.md")
    for private in ("knowledge@1-0", "applications", "local_mcp_sqlite", "six-part", "W302"):
        assert private not in raw, private

def test_worker_budgets_name_the_usage_field_and_where_the_caps_live() -> None:
    # W351: the coordinator could not find usage figures from the CLI across
    # hosts; the reference now names the field and where the operator's caps are.
    coordinator = _words(_read("references/coordinator.md"))

    assert "`team[].limit_state.windows[]` carries each window's `name`, `used_percent` and `resets_at`" in coordinator
    assert "one `team usage:` line per member" in coordinator
    assert "caps per quota pool" in coordinator
    assert "live on the project's facts page" in coordinator


def test_a_worker_searches_before_filing():
    # W359: workers may file plan items on the operator's two conditions, and
    # small things go onto an open item (operator, 2026-09-26).
    collaboration = " ".join(_read("references/collaboration.md").split())
    rule = collaboration[collaboration.index("## Rule 14."):]
    assert "search the plan (`project.plan.search`" in rule
    assert "update it or add a note or an acceptance line to it instead of filing a duplicate" in rule
    assert "A small change or lesson is never its own item" in rule
    # 2026-10-04: routing reads new items from the plan; no filing mail.
    assert "mail the coordinator the new item's key and title" not in rule
    assert "Routing finds new items in the plan; mail the coordinator about one only when it needs a routing decision now" in rule
    skill = " ".join(_read("SKILL.md").split())
    assert "Before filing a plan item, follow [collaboration Rule 14](references/collaboration/rule-14-search-before-you-file-an-item.md)" in skill


def test_a_shared_name_is_settled_in_one_exchange() -> None:
    # 2026-09-27: two agents crossed four times over one field, each "final"
    # crossing the other's. The owner decides a crossing in one message that
    # ends with "do not reply". The skill points at the rule, the reference
    # carries it.
    skill = _words(_read("SKILL.md"))
    assert "a shared name or field is settled in one exchange" in skill
    assert "(rule 15)" in skill
    collaboration = _words(_read("references/collaboration.md"))
    assert "Rule 15. A shared name or field is settled in one exchange" in collaboration
    assert "proposes it once, complete, and the other adopts it word for word" in collaboration
    assert "do not answer the crossing with another final" in collaboration
    assert 'ends with "do not reply"' in collaboration
    assert "when it is not clear who owns it, the coordinator decides" in collaboration
    assert "is settled without a reply" in collaboration


def test_assigned_work_includes_reviews_and_one_read_before_idle() -> None:
    # W403 C1, C2, C3 (Rule 7 result, 2026-09-29): a review request is work to
    # begin like an assignment, an inability to start is said at the first safe
    # boundary, and idle is decided by one responsibility read, not by silence.
    skill = _read("SKILL.md")
    words = _words(skill)
    assert "## Receive Assigned Work" in skill
    assert "## Receive An Assignment" not in skill
    assert "Receive An Assignment" not in _read("references/signals.md")
    assert "kind `assign` when an item is assigned to you, or a `request` titled `Review W…` to review one" in words
    assert "settling it is not progress" in words
    assert "A review is begun the same way" in words
    assert "When you cannot start either kind, say so at the first safe boundary" in words
    assert "the actor or event that clears it and the next decision time" in words
    assert "Silence is never a state" in words
    assert "An empty inbox is not evidence that there is no work" in words
    assert "read your responsibilities once" in words
    assert "`pb coordinate assignment.list`" in skill
    assert 'with `{"assignee": "<your stable name>"}`' in skill
    assert 'for every item assigned to you, reviews routed to you included (add `"status": "review"` to see only those)' in skill
    assert "whose `reviewer` names you" not in skill
    assert "`pb worker outbox-status` for each outbox id whose outcome you do not know" in words
    assert "A read that fails leaves you unknown, not idle" in words


def test_a_completed_report_submits_source_for_review() -> None:
    # W403 C6: report-only-when-merged deadlocked with review, which reads the
    # source before it merges. Completed is source-ready, the later milestones
    # carry their own evidence.
    skill = _words(_read("SKILL.md"))
    collaboration = _words(_read("references/collaboration.md"))
    signals = _words(_read("references/signals.md"))
    assert "its could-not-verify names what is still to come (merge, activation)" in skill
    assert "Approval, merge, activation and whole-item acceptance are separate milestones" in skill
    assert "labels the submitted phase as source-ready" in collaboration
    assert "That is the ordinary path for every item, with no per-item exception" in collaboration
    assert "Report `completed` only when the change request is merged" not in collaboration
    assert "the report is a claim and the clone is the evidence" in collaboration
    assert "`completed` submits the source for review" in signals
    assert "complete means merged" not in signals


def test_the_implementer_and_the_reviewer_are_two_responsibilities() -> None:
    # W403 C4, C5, C7: the implementer persists through Review, a return is a
    # new start, and only the reviewer the board names decides.
    collaboration = _words(_read("references/collaboration.md"))
    # W403 acceptance 5 with the operator's direct-assignee rule (codex-main, 2026-09-29 21:28Z).
    assert "**The assignee is the current owner, in every status.**" in collaboration
    assert "every current-work list and filter reads that one field" in collaboration
    assert "A status change never selects, substitutes or clears anyone" in collaboration
    # Routing a review is an ownership act (codex-main, 2026-09-29 21:47Z).
    assert "sets the assignee to the reviewer, an agent or the operator, in the same act, and notifies them: no second edit is needed" in collaboration
    assert "The reviewer field records who decides the result and is not a second task list" in collaboration
    assert "does not rewrite the assignee" not in collaboration
    assert "acting assignee" not in collaboration
    assert "(W391)" not in collaboration
    assert "In review, the reviewer is who must act" not in collaboration
    assert "the return is work to begin now, like an assignment notice" in collaboration
    assert "Your terminal report under the old version stays final" in collaboration
    assert "A reviewer who returns an item names who acts next and on what" in collaboration
    assert "**Only a durably authorized reviewer decides.**" in collaboration
    assert "is evidence for that reviewer to weigh, posted as a note on the item, and it moves nothing by itself" in collaboration


def test_the_coordinator_reconciles_an_overdue_worker_before_rerouting() -> None:
    # W403 C9: ten minutes triggers the check, not a reroute; moving work is a
    # reassignment that fences the former owner and names the checkpoint.
    coordinator = _words(_read("references/coordinator.md"))
    assert "**Ten minutes means reconcile, not reroute.**" in coordinator
    assert "not a reason to reroute its work, and not a polling loop" in coordinator
    assert "advances the ownership version so the former owner's reports are fenced" in coordinator
    assert "name in it the checkpoint the successor starts from" in coordinator
    # W403 acceptance 4: the check covers unstarted work, quota and blockers.
    assert "or an assignment or a review has no reported start" in coordinator
    assert "its info line and its current usage with the reset time" in coordinator
    assert "A worker out of quota, paused or restricted is not woken again: work others wait on is reassigned from its checkpoint" in coordinator
    # Assignee and status are independent edits (operator, via codex-main 2026-09-29 22:00Z).
    assert "To hand returned work to someone else, change its assignee: that one edit notifies the new assignee and makes the item theirs" in coordinator
    assert "Assignee and status are independent edits in either order, and neither needs a review command first" in coordinator
    assert "release it with `assignment.return` and its reason, then assign" not in coordinator
    # Plans and pools (operator, relayed by codex-main 2026-09-29 23:19Z).
    assert "each pool's plan, as the operator states it" in coordinator
    assert "compare a pool's remaining room, never its percent against another pool's" in coordinator
    assert "read the pool's current five-hour use and its reset, with the observation time, and weigh them against the size of the task" in coordinator
    assert "a shared pool's consumption is not charged to the worker you happen to read it from" in coordinator
    assert "a plan's price says nothing about its window size" in coordinator


def test_no_procedure_file_repeats_a_heading() -> None:
    """A section pasted twice passes every presence check (W403 review).

    Each procedure file states each section once, so a reader and a later
    edit meet one authoritative rule. Code blocks are skipped: a shell
    comment there is not a heading.
    """

    repeated: dict[str, list[str]] = {}
    for path in sorted(OPERATIONAL_PROCEDURE_ROOT.rglob("*.md")):
        seen: set[str] = set()
        in_code = False
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.lstrip().startswith("```"):
                in_code = not in_code
                continue
            if in_code or not line.startswith("#"):
                continue
            heading = line.strip()
            if heading in seen:
                repeated.setdefault(str(path.relative_to(OPERATIONAL_PROCEDURE_ROOT)), []).append(heading)
            seen.add(heading)
    assert repeated == {}, f"procedure files repeat these headings: {repeated}"


# W403 review, 2026-09-30: the coordinator page said review.return lands in
# Todo while the service returns to Working, and one signals row gave a review
# request the implementation reports. Both passed presence checks.
_RETURN_TO_TODO = re.compile(
    r"review\.return[^.\n|]{0,60}\btodo\b"
    r"|return[^.\n|]{0,20}(?:\bto\b|-->)\s*`?todo\b"
    r"|`todo` with the same assignee for (?:`review\.return`|return)",
    re.I,
)


def test_review_return_lands_in_working_in_every_owning_text() -> None:
    docs_root = PACKAGE_ROOT.parents[1] / "docs"
    sources = [
        *sorted(OPERATIONAL_PROCEDURE_ROOT.rglob("*.md")),
        *(sorted(docs_root.glob("*.md")) if docs_root.is_dir() else []),
        PACKAGE_ROOT / "src" / "project_board" / "contract" / "worker_operation_contract.py",
        PACKAGE_ROOT / "src" / "project_board" / "contract" / "operation_shapes.py",
    ]
    stale = [
        f"{path.name}: {match.group(0)}"
        for path in sources
        for match in _RETURN_TO_TODO.finditer(path.read_text(encoding="utf-8"))
    ]
    assert stale == [], f"these texts still send review.return to Todo: {stale}"
    coordinator = _words(_read("references/coordinator.md"))
    assert "`working` with the same assignee for `review.return`" in coordinator


def test_review_and_implementation_signals_stay_distinct() -> None:
    rows = [
        line for line in _read("references/signals.md").splitlines()
        if line.startswith("| Receive Assigned Work |")
    ]
    [implementation] = [row for row in rows if "`assign` notice" in row]
    [review] = [row for row in rows if "`Review W…` request" in row]
    assert "Review W" not in implementation
    assert "report `working`" in implementation and "`blocked` report" in implementation
    # A reviewer holds no implementation assignment or version to report against.
    assert "report `working`" not in review and "`blocked`" not in review
    assert "`busy-until`" in review and "info line" in review
    # The owning SKILL sequence says the same.
    skill = _words(_read("SKILL.md"))
    assert "A review is begun the same way: read the item and the exact head the notice names, publish that you started (`pb worker busy-until`" in skill
    assert "`blocked` (or your info line, for a review)" in skill


def test_a_done_assignment_notice_is_information_not_work() -> None:
    # W406, operator ruling 2026-09-30: the assignee is who the item is with
    # in every status. A Done item's new assignee reported working on it and
    # undid the completed state, because every assign notice said "begin".
    skill = _words(_read("SKILL.md"))
    assert "`acknowledge_only` (Done, Cancelled) and `await_review` (Review) are information to read and settle, never a reason to report `working`, reopen or change status." in skill
    # The opening itself is status-aware (W406 review): it must not order work
    # on every assign notice before the exception, and the report-working
    # steps belong to begin_work only.
    raw = _read("SKILL.md")
    opening = _words(raw[raw.index("## Receive Assigned Work"):raw.index("**Ownership version**")])
    assert "The reaction to an `assign` notice follows its `payload.expected_reaction` (W406)." in opening
    assert "Either is work to begin" not in opening
    assert "every assign notice" not in opening.lower()
    assert "comes from the durable assignment row" not in opening
    assert "the committed item gives `payload.item_status`" in opening
    assert "Ordinary assignment reactions are derived from that status" in opening
    assert "The `begin_work` reaction, in order:" in skill
    assert "The reaction, in order:" not in skill
    identity = _words(_read("references/identity-and-authorization.md"))
    assert "every one from the durable assignment row" not in identity
    assert "`payload.item_status` from the committed item" in identity
    assert "Ordinary assignment reactions are derived from that status" in identity
    assert "`acknowledge_only` (Done or Cancelled) is information." in identity
    assert "Starting implementation, reporting `working`, or reopening or changing its status because of this notice undoes the operator's decision." in identity
    assert "`await_review` (Review): the implementation waits for the reviewer." in identity
    assert "when its status is no longer the one the notice names, the current item decides, and a later edit always wins over an earlier notice." in identity
    assert "`payload.item_status`" in identity
    signals = _read("references/signals.md")
    assert "`test_a_done_assignment_notice_is_information_not_work`" in signals


def test_validated_explicit_reopen_is_begin_work_despite_terminal_status() -> None:
    # Pin the exception to the actual trusted-reopen contract, not any mail's
    # claim that a status/assignee edit means "resume". Behavioral validation
    # lives in test_w451_reopen_notice.py and remains unchanged.
    for relative in ("SKILL.md", "references/identity-and-authorization.md"):
        words = _words(_read(relative))
        assert "validated `payload.reopen_evidence`" in words
        assert "`begin_work` while the item still shows Review, Done or Cancelled" in words
        assert "until the first `working` report" in words
        assert "Field edits and mail prose do not manufacture reopen evidence" in words
    identity = _words(_read("references/identity-and-authorization.md"))
    assert "assignment, project, worker and ownership version" in identity
    signals = _read("references/signals.md")
    [row] = [line for line in signals.splitlines() if line.startswith("| Receive Assigned Work |")
             and "`test_validated_explicit_reopen_is_begin_work_despite_terminal_status`" in line]
    assert "validated `payload.reopen_evidence`" in row and "`begin_work`" in row
    assert "Field edits and mail prose do not manufacture reopen evidence" in row


def test_terminal_assignee_information_is_update_not_assignment_work() -> None:
    # The editor queues an informational mail, not an execution assignment.
    skill = _words(_read("SKILL.md"))
    assert "`terminal_assignee_information` arrives as kind `update` mail" in skill
    assert "`expected_reaction=acknowledge_only`, never active execution" in skill
    assert "read and settle, never start, report `working` or reopen" in skill
    assert "Its metadata and the proof binding are in [ownership](references/identity-and-authorization.md)" in skill
    identity = _words(_read("references/identity-and-authorization.md"))
    assert "kind `update`" in identity
    assert "`payload.notice_kind=terminal_assignee_information`" in identity
    assert "`expected_reaction=acknowledge_only`" in identity
    assert "not an `assign` control and grants no active execution" in identity
    assert "Read it and settle; do not report `working`, start, resume or reopen" in identity
    signals = _read("references/signals.md")
    [row] = [line for line in signals.splitlines() if line.startswith("| Receive Assigned Work |")
             and "`test_terminal_assignee_information_is_update_not_assignment_work`" in line]
    assert "`update`" in row and "`acknowledge_only`" in row
    assert "no active execution" in row


def test_the_coordinator_keeps_the_project_announcement_current() -> None:
    # W412, operator 2026-09-30: the board says where the project stands, and
    # publishing comes with the coordinator role on every project.
    coordinator = _words(_read("references/coordinator.md"))
    assert "## Keep the project announcement current" in _read("references/coordinator.md")
    assert "pb coordinate project.announcement.publish --object-ref <project-ref>" in coordinator
    assert "every 2 hours while work is active, and at once when something material changes" in coordinator
    assert "publish `delayed` with the new `planned_end` before the old one passes" in coordinator
    assert "Close it with `all_clear` after the verification" in coordinator
    assert "the agent holding the project's coordinator role publishes, with no grant step. Appointment, acting and hand-over give it, and the role moving takes it away." in coordinator


def test_the_coordinator_puts_the_team_to_work_before_a_long_operation() -> None:
    # Operator, 2026-09-30 (and the W428 return): read real availability and
    # hand out bounded work before any planned multi-minute coordinator
    # operation, confirm each start, stay responsive, and keep context bounds
    # that never abandon a window or a held lease.
    coordinator = _words(_read("references/coordinator.md"))
    assert "Put the team to work before any long operation of your own." in coordinator
    assert "any work you plan that will take more than a few minutes" in coordinator
    assert "each candidate's last heartbeat and last delivered and acknowledged mail" in coordinator
    assert "An idle mark on its card alone is not availability." in coordinator
    assert "Hand each available worker one bounded task or review with a checkpoint" in coordinator
    assert "the worker's `working` report or an explicit `blocked` report, not the queued mail alone" in coordinator
    assert "do not implement features, write their tests, or recreate test environments yourself" in coordinator
    assert "with a notifying kind, so it also reaches their Telegram" in coordinator
    assert "That is a measured association, not a claim about how the harness decides to compact." in coordinator
    assert "A compaction alone is not a reason, with one exception: before routing anything to the person" in coordinator
    assert "A body the brief cuts is read in full with its `lease-read`" in coordinator
    assert "A turn limit never abandons a window in progress or a held lease." in coordinator
    assert "A wake, a mail or a compaction is not a reason to reread them." in coordinator
    assert "never the host's own gh login" in coordinator


def test_an_unchanged_wake_reuses_loaded_instructions() -> None:
    """W417: an agent reread the whole skill on every wake in one continuous
    session, reading "which is read every time" as an instruction. Operator
    ruling: an existing session fully reloads only when its installed revision
    actually changed through a regular upgrade."""

    skill = _read("SKILL.md")
    words = _words(skill)
    receive = words[words.index("## Receive Addressed Input"):words.index("## Handle And Settle Each Lease")]
    assert "**A wake asks for receive and handling, not for reloading instructions.**" in receive
    # What causes a full load: a new session, and an actual installed-revision change.
    assert "A new session loads this skill completely once" in receive
    assert "only when its installed revision actually changed through a regular upgrade" in receive
    assert "`pb procedure verify` names a revision other than the one you loaded" in receive
    # What does not: a notice alone, mail, a turn, or a compaction.
    assert "A coordinator notice alone, new mail, a new turn and a compaction are not that" in receive
    assert "Keep the revision you loaded (the `revision=` of the managed-package marker under this file's front matter, which `pb procedure verify` reports as `installed_revision`) in your notes and in any compaction summary or handoff" in receive
    assert "first line" not in receive  # the installed file opens with YAML front matter; the marker follows it
    assert "the baseline `pb procedure verify` is compared with" in receive
    assert "before an act whose rule you no longer hold, read that act's section of this skill or its reference, not the whole package" in receive
    assert "Editing this package reads its source files, which is authoring, not loading" in receive
    assert "A reference is read when its trigger fires or the task needs it" in receive
    assert "Instructions still in your context stay valid across wakes" in receive
    assert "task evidence does not and is read fresh as Choose A Relevant Next Action says" in receive
    # No statement of the skill's cost reads as a reread instruction.
    for relative in ("SKILL.md", "references/signals.md", "references/coordinator.md", "references/collaboration.md"):
        assert "read every time" not in _read(relative), relative
    signals = _words(_read("references/signals.md"))
    assert "again only when `pb procedure verify` shows the installed revision changed by a regular upgrade" in signals
    assert "compaction lost its text" not in signals


def test_the_coordinator_procedure_carries_the_w449_poll_result() -> None:
    # W449 (operator mandate and team poll, 2026-10-01): durable coordinator
    # habits in their owning sections, not a separate checklist.
    coordinator = _words(_read("references/coordinator.md"))
    collaboration = _words(_read("references/collaboration.md"))
    skill = _words(_read("SKILL.md"))

    # A1: a section still in context is not reread; reload only on a new revision.
    assert "A section still in your context is not read again, and the file is reloaded only with the skill, when `pb procedure verify` names a new installed revision" in coordinator
    assert "tell active workers the new revision: each loads it once, when `pb procedure verify` names it." in skill
    assert "tell active workers to re-read it" not in skill
    # A2: communication comes first, without crutches.
    assert "**Communication comes first.**" in coordinator
    assert "Pause uncertain product writes. Keep supported status and evidence replies going" in coordinator
    assert "A longer timeout, a retry loop, a restart, a reauthorization or a host action is not a fix." in coordinator
    # A3: STARTED is a working report, timed from the dispatch receipt.
    assert "## Confirm that work started" in _read("references/coordinator.md")
    assert "STARTED is the worker's `working` report at the current ownership version." in coordinator
    assert "Count from the dispatch receipt" in coordinator
    assert "Never infer that work started, and never create a second owner." in coordinator
    # A4: one dispatch note on the item.
    assert "### Record each dispatch on the item" in _read("references/coordinator.md")
    assert "the evidence state, one of requested, queued, applied or STARTED, never merged into one" in coordinator
    # A5, A6: file findings; a send counts by its receipt; replies go back where they came from.
    assert "File what you find." in coordinator
    assert "A send of yours counts only once it returns a receipt." in coordinator
    assert "a `reply` that keeps the correlation of a message the operator sent from Telegram goes back there" in skill
    # A7, A8: focus and next deployment; one delivery-state vocabulary.
    assert "the current focus, and the next deployment" in coordinator
    assert "| source-approved | a review verdict at the exact head |" in coordinator
    assert "No state implies the next" in coordinator
    # A9: close what landed.
    assert "5. **Close what landed.**" in coordinator
    assert "A head on `main` is not a deployment." in coordinator
    # A10: host-action preflight.
    assert "Before you suggest a host action" in coordinator
    # A11: bounded rounds; adopted rules land in their owning section.
    assert "Each round has a time box the proposer states with the questions." in collaboration
    assert "An operator ruling on the question is adopted as given and is not put to a vote" in collaboration
    # A13 (routing part; the product transition is W451): the coordinator routes in the turn.
    assert "with `review.assign` naming yourself, so that you are the item's assignee" in coordinator
    assert "An item in Review whose assignee is still its author is an unrouted review" in coordinator
    assert "you never schedule your own acceptance" in collaboration
    # Review return at 0e28848f (claude-app@e-home): without a specific reviewer the
    # completion names the acting coordinator, so it never stays on its author.
    assert "Only when no qualified teammate is available, or the review stays blocked, name the current coordinator's stable worker name in `--reviewer`" in collaboration
    assert "only when none is available, name the current coordinator's stable worker name, so the review lands on it and not on you" in skill
    assert "else the coordinator does (collaboration Rule 6)" not in skill
    # A14: reconcile assignments and ask when one is unclear.
    assert "**Reconcile your assignments, act on each, and ask when one is unclear.**" in collaboration
    assert "never an idle wait, an invented role or a kept stale tree" in collaboration
    assert "**An unclear assignment is a question, not an idle state.**" in coordinator
    assert "after a resume or a compaction, once per native wake batch, and periodically while it works" in coordinator
    assert "state it in the item's description too, and repeat it in the mail that routes it" in coordinator
    assert "and at its safe checkpoints" not in coordinator
    # Operator, 13:07Z: a fresh scheduling table before dispatch and on exhaustion.
    assert "## Plan every batch with a roles table, and dispatch from it" in _read("references/coordinator.md")
    assert "Dispatch from that table, not from memory." in coordinator
    # W455 correction 4: no whole-team read at every boundary; update on material change and every 2 hours.
    assert "Update both when a fact in a row changes materially" in coordinator
    assert "at least every 2 hours while the batch is active" in coordinator
    assert "do not poll the whole team at each step" in coordinator
    assert "A worker at its limit, or whose wakes are held, does not keep an actionable review or other work someone waits on" in coordinator


def test_the_journal_keeps_what_the_project_learned_not_a_release_ledger() -> None:
    # W453 (operator, 2026-10-01): the journal accumulates reasoning, failures,
    # rejected alternatives and limits; where the work stands lives on the item.
    raw = _read("references/journaling.md")
    journaling = _words(raw)
    skill = _words(_read("SKILL.md"))
    assert "# Journal What The Project Learned" in raw
    assert "Journal Every Completed Move" not in raw
    assert "one entry per move" not in journaling.lower()
    assert "Write one entry for each completed move" not in journaling
    assert "why it chose this and not that, what failed and through which mechanism" in journaling
    assert "something which improves later the understandgin why we did this and not that way not to repeat the mistakes we made" in journaling
    assert "A status, a head, a merge, an install or an approval is not a reason for an entry" in journaling
    assert "progress and the release ledger live on the work item" in journaling
    assert "**the lesson**, first" in journaling
    assert "**the alternatives**: what was tried or considered, the result, and why each was rejected" in journaling
    # The research protocol stays milestone-based as a running entry grows.
    assert "**does not work at all** or **did not work then, because of stated conditions**" in journaling
    assert "You write the journal **at milestones only**" in journaling
    assert "It is neither append-only nor always rewritten" in journaling
    assert "A summary keeps each rejected alternative as one line, its reason and its conditions" in journaling
    assert "Every line costs the next reader's tokens" in journaling
    assert "A recorded failure under the same conditions is not repeated" in journaling
    assert "**does not work at all** or **did not work then, because of stated conditions**" in skill
    assert "| Progress, heads, approvals, gates, merges, installs: where the work stands | The work item's notes and reports |" in journaling
    assert "it becomes a procedure or documentation change so that every agent follows it" in journaling
    assert "Journal every completed move" not in skill
    assert "where the work stands goes on the item, not in the journal" in skill
    # Review return at 4cb5b5b1: no text keeps the merged-checkpoint entry as a pattern.
    assert "journal entry that says landed" not in skill
    assert "journal entry that says landed" not in _words(_read("references/collaboration.md"))
    assert "as they stand now, updated in the same change; why, and the history of what was tried, go to the journal" in journaling


def test_the_consolidated_procedure_carries_the_w455_rules() -> None:
    # W455 (operator, 2026-10-01): one owning rule each, in its owning file.
    collaboration = _words(_read("references/collaboration.md"))
    coordinator = _words(_read("references/coordinator.md"))
    identity = _words(_read("references/identity-and-authorization.md"))
    journaling = _words(_read("references/journaling.md"))
    skill = _words(_read("SKILL.md"))

    # Reconcile: listing is not the act; one rule, a pointer from the skill.
    assert "Listing them is not the act." in collaboration
    assert "A remembered approval is not proof until you have checked the head again." in collaboration
    assert "name the next gate, the actor who clears it and the next decision time" in collaboration
    assert '[collaboration Rule 6](references/collaboration/rule-6-your-visible-state-says-where-you-are-and-what-you-ar.md), "Reconcile your assignments"' in skill
    assert "Read the same list again periodically while you work" not in skill
    # The operator-evidence sentences sit on the reviewer bullet, not on the reconcile rule.
    assert "state (W446, W449). The operator is named only once the work is integrated" in collaboration
    # Status and assignee: two fields, two permissions, combined save, no special handoff permission.
    assert "**Status and assignee are two fields, set by two permissions.**" in collaboration
    assert "a status change never selects, substitutes or clears the assignee, and an assignee change never moves the status" in collaboration
    assert "an ordinary handoff needs no special one such as `review.assign`" in collaboration
    assert "never work around a refused permission" in collaboration
    # A finished review hands the item on to the coordinator.
    assert "**A finished review hands the item on.**" in collaboration
    assert "A source approval is never `review.accept` when the acceptance names merge, deployment, live behaviour or the operator." in collaboration
    # Quota: expired samples, redeemable resets.
    assert "**A usage sample expires with its window.**" in coordinator
    assert "never infer that a worker recovered from an expired sample or an idle label" in coordinator
    assert "**A redeemable reset is the operator's.**" in coordinator
    # Telegram: a board send is in the inbox unless its kind or correlation sends it on.
    assert "A board send is in the operator's board inbox; say it reached Telegram only when its kind or correlation sends it there and its receipt says delivered." in skill
    # Knowledge routing: a project's own practice goes to its files.
    assert "| A practice or fact of one project: its machines, conventions, how it tests and deploys | That project's files (instructions, facts, environment), which every agent there reads |" in journaling
    # Default Card operations.
    assert "## The Review And Work Operations On Every Agent's Card" in _read("references/identity-and-authorization.md")
    for operation in ("review.accept", "review.assign", "review.cancel", "review.return", "assignment.assign",
                      "assignment.list", "assignment.report", "assignment.return", "work.accept", "work.status.set"):
        assert f"`{operation}`" in identity
    assert "Holding an operation is not authority over every item" in identity
    # Review return at 1c5e2979 (claude-app): a wait on the coordinator is assigned to it;
    # a missing permission never hides ownership in mail; today vs target for review.assign.
    assert "When the next action is the coordinator's (a decision, a routing, an integration with no named merger), assign the item to the acting coordinator" in collaboration
    assert "if you wait for coordinator you assign it to it" in collaboration
    assert "A missing permission is never a reason to hide ownership in mail" in collaboration
    assert "otherwise mail the coordinator (kind `decision`) naming the item and the gates, and it routes the item in its turn" not in collaboration
    # W451 delivered the ordinary assignee set: the paragraph names today's commands (Ops on PR 443).
    assert "`work.assignee.set` sets or clears the assignee, in any status" in collaboration
    assert "once W451 delivers it" not in collaboration
    assert "for people and agents alike: each supplied field needs only its own operation" in collaboration
    # Root, 14:44Z: old queued input is answered with the current state, not replayed.
    delivery = _words(_read("references/delivery-and-recovery.md"))
    assert "## Old input" in _read("references/delivery-and-recovery.md")
    assert "neither restart superseded or completed work, rerun unchanged checks, nor repeat a reply or side effect already given" in delivery
    assert 'Old input is answered with the current state ([delivery and recovery](references/delivery-and-recovery.md), "Old input")' in skill
    # Operator, 14:41Z: trees are not a buffer.
    workspace = _words(_read("references/project-workspace.md"))
    assert "**Trees are not a buffer.**" in workspace
    assert "the pushed commits are the copy: end a clean, fully pushed tree, paused change request included" in workspace
    # The product gaps are named, not claimed (codex-app mapping, 14:39Z). The
    # worker profile gap closed: the deployed profile lists all four (W455 audit,
    # 2026-10-02), so only W420 remains open.
    assert "The worker profile lists each of them" in identity
    assert "until W420's resource-scoped apply is live" in identity
    # Scheduling table: ownership age and reason, next action, utilization from receipts.
    assert "| Next action or handoff | what this row does next, and to whom it hands over |" in coordinator
    assert "Count utilization from these receipts, never from mail you queued" in coordinator


def test_the_w455_amendment_carries_the_batch_table_and_the_seven_corrections() -> None:
    """W455 (operator, 2026-10-02): one amendment for the roles table and the seven audit corrections."""

    coordinator = _words(_read("references/coordinator.md"))
    collaboration = _words(_read("references/collaboration.md"))
    skill = _words(_read("SKILL.md"))
    # Batch roles table: columns, evidence states, where it lives, cadence.
    assert "## Plan every batch with a roles table, and dispatch from it" in _read("references/coordinator.md")
    for column in ("| Agent and machine |", "| Item and phase |", "| Capacity |", "| State |", "| Next action or handoff |", "| Blocker |", "| Checkpoint |"):
        assert column in coordinator
    assert "one of requested, queued, READY, START, done, verified" in coordinator
    assert "Keep the full table on the batch's work item, where the project's files point for its current status, and a compact one" in coordinator
    # 1. The coordinator decides and proves; named delegates execute.
    assert "you own the decisions and the proof, and named delegates do the mechanics" in coordinator
    assert "Reuse an independent reviewer's or gate's evidence on the exact source instead of rerunning unchanged suites" in coordinator
    assert "decided and proven by the coordinator and executed by the delegates it names" in skill
    # 2 and 6. The communication chain and the incident roles.
    for step in ("A reproducible failure", "The missing instrumentation", "A reviewed fix", "The deployment", "A controlled experiment", "The remaining failures"):
        assert step in coordinator
    for role in ("One incident lead", "Complementary diagnostic owners", "One independent verifier", "One author per source change"):
        assert role in coordinator
    assert "without waiting for your acknowledgement" in coordinator
    # 3. One release manifest.
    assert "One release manifest per batch." in coordinator
    assert "the batch deploys once, not once per item" in coordinator
    # 4. Targeted reads, no whole-team read at every step.
    assert "It does not re-read every pool at every small step." in coordinator
    assert "search once for what the project already knows about it, not again at every step of the same task" in skill
    # 5. Current instructions in the description or task; notes are history.
    assert "The current instruction lives in the item's description or task; notes are the history." in coordinator
    assert "Worker Cards do not grant `plan.notes.list`" not in coordinator
    # Steady state after a relay activation.
    assert "compare the relay log with the same length of log before it" in coordinator
    assert "A periodic job that runs more often than designed" in coordinator
    # A newly added await is reviewed around it.
    assert "is reviewed around that await, not only in the helper" in collaboration
    assert "`CancelledError` is not an `Exception`" in collaboration
    assert "a failure under cancellation still reaches its cleanup" in collaboration
    assert "Enumerate the awaits the change adds" in collaboration
    assert "a review that does not list them has not applied the rule" in collaboration
    assert "An agent you name in the table as the window's reserve" in coordinator
    runtime_actions = _words(_read("references/runtime-actions.md"))
    assert "## A Machine Restart Freezes Every Agent On It" in _read("references/runtime-actions.md")
    assert "READY in this window means quiescent" in runtime_actions
    assert "Two passive things continue: the inbox watch" in runtime_actions
    assert "the resume is recorded on the window's item in the operator's own words" in runtime_actions
    assert "(runtime-actions.md#a-machine-restart-freezes-every-agent-on-it)" in _read("references/coordinator.md")
    assert "A reviewer who passes a source does the same: the verdict names the next actor" in collaboration
    assert "check the project's Control Card before anything else" in collaboration
    assert "no Card is ever widened automatically" in collaboration
    identity = _words(_read("references/identity-and-authorization.md"))
    assert "the two independent setters `work.status.set` and `work.assignee.set`" in identity
    assert "worker default lacks" not in identity, "the stale W451 caveat is gone"
    assert "`work_worker_operation_withheld_by_control_card`, the project withholds it" in identity
    assert "Do not reauthorize, re-consent or route the change another way" in identity
    test_window = _words(_read("references/test-window.md"))
    assert "A restart of the machine itself is neither" in test_window
    assert "its READY means stop, not keep working" in test_window
    assert "It takes precedence over the answers below." in test_window
    # The restart freeze names each case the audit listed: work after READY,
    # mail that arrives, an operation that cannot stop, and the resume.
    assert "no tests, builds, merges, item edits or periodic checks after READY" in runtime_actions
    assert 'answered with "frozen until the restart" when it asks for work' in runtime_actions
    assert "An operation already running that cannot stop safely is reported at once, in place of READY" in runtime_actions
    assert "starts nothing new: it records each follow-up on its item" in coordinator


def test_an_operator_restriction_reaches_the_card_before_the_coordinator_routes_from_it() -> None:
    """W413 (approved intent, adapted to info write/show and the restriction-first line)."""

    coordinator = _words(_read("references/coordinator.md"))
    route = coordinator[coordinator.index("## Route 0."):coordinator.index("1. Need, then discussion")]
    assert "**Carry an operator restriction to the card before routing from it.**" in route
    assert "Record the ruling in the project Facts" in route
    assert "publish the exact restriction with `pb worker info write`" in route
    assert "A paused worker is not woken for this" in route
    assert "`pb worker info show` with `on_board = True`" in route
    assert "fresh `pb worker context` team shows the same `info_text`" in route
    assert "The restriction stays first on the line and every status rewrite keeps it" in route
    assert "this was an execution failure" in route
    collaboration = _words(_read("references/collaboration.md"))
    assert "### The info line" in _read("references/collaboration.md")
    assert "says `on_board = True` once the board has it" in collaboration


def test_the_coordinator_reconciles_the_work_and_integrates_promptly() -> None:
    """W466 (operator, 2026-10-02): progress from the assignments, owned next actions, prompt integration."""

    index = _read("references/coordinator.md")
    raw = reference_text(PROCEDURE_ROOT / "references/coordinator.md")
    coordinator = _words(raw)
    # One reconciliation, read from the assignments, on events and a cadence.
    assert "## Reconcile the work, not the inbox" in raw
    assert "[Reconcile the work, not the inbox](coordinator/reconcile-the-work-not-the-inbox.md)" in index
    reconcile = coordinator[coordinator.index("## Reconcile the work, not the inbox"):coordinator.index("## Confirm that work started")]
    assert "never infer it from whichever mail reached you" in reconcile
    assert "about every 30 minutes while a batch is active" in reconcile
    assert "Not at every tool step, and not as a loop of status polls." in reconcile
    assert "A companion repository the task names but the binding lacks is a blocker you own" in reconcile
    assert "The plan first: `project.plan.index` with `status` `todo`, `working` and `review`" in reconcile
    assert "one `assignment.list` with that `worker_name` and `status` `assigned`, `working`, `blocked` and `accepted`" in reconcile
    assert "without `worker_name` it returns only your own assignments, so never read the team from it" in reconcile
    assert "What do you owe it?" in reconcile
    assert "Turn every finding into one owned next action in the same turn" in reconcile
    assert "never kept only in your context" in reconcile
    # A short turn still takes the decisions it makes due and delegates execution.
    assert "Builds, suites and installs go to named delegates" in coordinator
    assert "at most one follow-up action" not in coordinator
    # Handoff records say why, and the blocker column names the decision owed.
    assert "why this owner and this phase now, in one line" in coordinator
    assert "when you clear it, the decision you owe" in coordinator
    # Every host in the release manifest; a host not running is named.
    assert "`not running, update on return`" in coordinator
    assert '"we have multiple machines"' in coordinator
    # Prompt integration after an independent PASS, a permitted merger, one cut per payload.
    assert "**Integrate promptly after an independent PASS.**" in coordinator
    assert "a tree equal to the gated tree reuses the gate's evidence" in coordinator
    assert "The item's route and the batch's roles table name the merger, a permitted agent whose Git access allows it and who did not author the change" in coordinator
    assert "after the author confirms the head is frozen" in coordinator
    assert "Cut a revision only for a changed procedure payload" in coordinator
    # One home for merge authority: collaboration and the skill agree with Merge step 7.
    collaboration = _words(_read("references/collaboration.md"))
    assert "**The merger the item's route names, or the coordinator when none is named, merges after approval**" in collaboration
    assert "The merger the item's route names (Rule 16), or the coordinator when none is named, merges a change request when all of these hold" in collaboration
    assert "The coordinator merges after approval." not in collaboration
    assert "or the coordinator when none is named, merges after approval and pushes the integration ref" in _words(_read("SKILL.md"))
    # Reader prose added here uses no semicolon inside a sentence.
    assert "named delegates. A turn limit" in coordinator
    assert "or none; when you clear it" not in coordinator
    assert "one sender said; only the assignments" not in coordinator
    # The procedure installed is the one in the running release.
    assert "`pb procedure install` installs the procedure package of the release `pb` runs" in coordinator


def test_every_wait_names_its_actor_and_the_inbox_is_received_before_repeating_it() -> None:
    """W413: an approval sat unread for half an hour while the coordinator kept
    reporting the policy as awaiting an unnamed approver."""

    coordinator = _words(_read("references/coordinator.md"))
    assert "## Name who a wait is on, and receive before you repeat it" in _read("references/coordinator.md")
    for field in ("**Who acts.**", "**What exactly.**", "**The request.**", "**Since when.**"):
        assert field in coordinator
    assert "The role `project operator`, unless the decision needs one named person" in coordinator
    assert "and the item it waits on ([collaboration Rule 11](../collaboration/rule-11-the-operator-is-asked-on-the-board-and-on-telegram-w.md))" in coordinator
    assert "record who actually made it and when" in coordinator
    assert "**Receive before you declare or repeat an awaiting-operator blocker.**" in coordinator
    assert "run `pb worker receive`, look for the reply correlated to the request" in coordinator
    assert "A queued wake is not evidence of unanswered mail, and neither is your memory of having asked" in coordinator
    assert "does not reach Telegram" in coordinator
    assert "a delivered `decision` or `blocked` answer alone is refused with `field_operator_response_required`" in coordinator
    assert "keep it to a pointer at that answer rather than a second report" in coordinator


def test_the_full_json_fallback_never_prints_an_attachment_capability() -> None:
    """W413 / W472: a full item read carried each file's signed download link,
    and the procedure's own --format json fallback put it in agent context."""

    brief = _words(_read("references/brief-output.md"))
    assert "read the full envelope directly, but only when it carries no attachments" in brief
    assert "can hold each file's signed download link, which works as a credential" in brief
    # W563 (from W459): a clipped item field is read whole through the safe
    # item read, not by waiting for someone to quote it.
    assert "the brief view names the safe full read, `pb worker item-read --project-ref <project-ref> --item-key <Wn> --field <name>`" in brief
    assert "so you go on without waiting for anyone to quote it" in brief
    assert "Never print an attachment block from JSON." in brief
    assert "do not write a JSON parser" in brief
    # Every other place that names the fallback points at that rule.
    assert "but never for an item or message with attachments, whose full envelope can hold a working download link" in _words(_read("SKILL.md"))
    assert "read the full envelope directly, unless it carries attachments ([brief-output](../brief-output.md))" in _words(_read("references/coordinator.md"))
    assert "never for an item with attachments: [brief-output](../brief-output.md))" in _words(_read("references/collaboration.md"))


def test_asking_the_next_actor_is_handing_the_item_on() -> None:
    """W491: the item's assignee and status show the actual actor and step, and
    the hand-off happens in the same act as asking; a mail moves nothing."""

    collaboration = _words(_read("references/collaboration.md"))
    rule16 = collaboration[collaboration.index("## Rule 16."):]
    assert "a route from planning to acceptance that every participant can read, kept whole through every reprioritization" in rule16
    assert "The item's assignee always shows the actual actor, and its route the actual step." in rule16
    assert "and the status when it changes), in the same act as asking them and without waiting for the coordinator: a mail moves nothing." in rule16
    assert "route it as you ask (Rule 16)" in collaboration
    # The holder keeps the route; the coordinator only sees that one exists.
    assert "seeing that every route names its current actor and next action, which each holder keeps" in rule16
    assert "see that every item's route names a current next actor and action, which its holder keeps and completes" in _words(_read("references/coordinator.md"))
    assert "whoever holds an item whose route is missing, or no longer fits after a reprioritization or a reassignment, completes the route on the item at once" in rule16
    assert "Report it as you ask for the review: a mail moves nothing (collaboration Rule 16)." in _words(_read("SKILL.md"))


def test_the_named_merger_checks_publication_and_attribution_by_the_projects_policy() -> None:
    # W537: the trailer check belonged to the coordinator alone while named
    # non-author mergers were landing changes. Gate 7 makes it the merger's,
    # and the repository-specific policy stays in the project's Facts.
    collaboration = _words(_read("references/collaboration.md"))
    assert "7. **Publication and attribution as the project rules them.**" in collaboration
    assert "follow the policy the project's Facts state for that repository" in collaboration
    assert "The named merger checks this on the exact head before it merges" in collaboration
    assert "merged history is never rewritten" in collaboration
    for text in (_read("references/collaboration.md"), _read("references/coordinator.md"), _read("SKILL.md")):
        assert "Co-Authored-By" not in text, "repository trailer policy belongs in project Facts"


def test_operator_steps_use_only_notes_status_and_assignee() -> None:
    # Operator, 2026-10-04: no "Accept" button exists, and none is wanted; the
    # person changes Status and Assignee and writes Notes.
    collaboration = _words(_read("references/collaboration.md"))
    assert "**The person decides with Notes, Status and Assignee, and nothing else.**" in collaboration
    # W853 (operator, 2026-10-14): "simply put it to done and assign to one who made it last".
    assert "if it is fine, set **Status** to **Done**, set **Assignee** to whoever worked it last, and save" in collaboration
    assert "set **Status** to **Working**, choose the agent in **Assignee**, and say in Notes what differs" in collaboration
    assert "Never name a control the dialog does not have." in collaboration
    assert "a review verdict on the item, or a reply to the message" not in collaboration


def test_the_entrypoint_itself_keeps_the_must_rules_its_modules_detail() -> None:
    # Ops' review of #575: rules that have bitten the team stay in SKILL.md,
    # not only in the act module its trigger opens.
    entrypoint = _words((PROCEDURE_ROOT / "SKILL.md").read_text(encoding="utf-8"))
    for rule in (
        "a claim that a change landed names the merge commit after you fetched it, never the intention to merge",
        "a claim about what a host installs is settled by a fresh install at the commit",
        "documentation changes in the same item as the behaviour it describes",
        "on a schedule whose every interval, including the wrap of the hour, is shorter than its 30-minute cap",
        "exec pb worker watch --runtime-kind claude-code --runtime-session-id <id> 2>&1",
    ):
        assert rule in entrypoint, rule


def test_neighbour_project_work_keeps_each_teams_authority_and_coordinator() -> None:
    """The bridge can relay work, but cannot create consent or assign itself."""
    relative = "references/neighbour-projects.md"
    rule = _words(_read(relative))
    package = source_package()
    assert relative in package["references"]
    assert relative in _read("SKILL.md")
    for field in ("`integrations`", "`data/project.yaml`", "`our_agents`", "`their_agents`",
                  "`allowed`", "`prohibited`", "`work_decided_by`", "`review_policy`"):
        assert field in rule
    for boundary in (
        "entry grants no access or additional authority",
        "whether or not an integrations record exists",
        "when present, it narrows or confirms",
        "never make one from its display name",
        "does not change the other side's record",
        "recorded rules conflict",
        "prohibited by a record",
        "both coordinators before the dependent action",
        "verbatim with their source refs",
        "receiving coordinator",
        "accepts or declines it",
        "assigns the work through that project's normal route",
        "does not self-assign",
        "The same rule applies in the reverse direction",
        "review a shared-package PR when asked",
        "not as a standing duty",
        "nobody reviews their own work",
        "does not authorise merge, deployment",
    ):
        assert boundary in rule, boundary
    assert "requested action has no agreed rule" not in rule
    assert "neighbour-projects.md" in _read("references/identity-and-authorization.md")
    assert "../neighbour-projects.md" in _read("references/coordinator/what-the-coordinator-is-for.md")


def test_an_integration_suggestion_is_once_and_needs_the_persons_explicit_yes() -> None:
    rule = _words(_read("references/neighbour-projects.md"))
    for boundary in (
        "owner or admin adds, changes or removes the record",
        "through a reviewed project-file change",
        "Each team reviews its own entry",
        "once briefly suggest an integration",
        "Establish it only after the person's **explicit yes**",
        "Silence is no consent",
        "not permission to join, link Cards or change files",
    ):
        assert boundary in rule, boundary
def test_lab_role_is_a_shipped_conditional_procedure_with_host_and_authority_boundaries() -> None:
    skill = _words(_read("SKILL.md"))
    lab = _words(_read("references/lab-role.md"))
    manifest = json.loads(_read("package.json"))
    assert "references/lab-role.md" in manifest["references"]
    assert "When asked to act as Lab, or to declare or assign that role, read [the Lab role](references/lab-role.md) before acting" in skill
    assert "one Lab agent per logical host" in lab
    assert "there is no unqualified `lab` mail address" in lab
    assert "Undeclaring Lab ends its assignments; declaring it again revives none" in lab
    assert "The role grants no host access" in lab
    assert "Lab currently owns no Board operation" in lab
    assert "current active, attending holder, its stored host binding and its live own Card" in lab


def test_the_team_keeps_the_work_moving_and_asks_a_person_only_when_needed() -> None:
    """W1112: the team carries work to done without new board gates, sets priority when no person did,
    follows the person's focus and grants, and every part names what it replaces."""

    index = _read("references/coordinator.md")
    module = _words(_read("references/coordinator/keep-the-work-moving.md"))
    assert "[Keep the work moving](coordinator/keep-the-work-moving.md)" in index
    # Five parts, each saying what it replaces, so the procedure gets simpler, not longer.
    for part in ("1. A triage, twice a day and after each runtime window.", "2. Priority: the person's, else the team's.",
                 "3. The current focus, in the person's words.", "4. What the team may do alone.",
                 "5. An item waits on a person only for what needs them:"):
        assert part in module
    # W1112 later parts: the coordinator stays free and the team works in parallel (6 to 14); time pressure (15 to
    # 20). Each part still names what it replaces.
    assert module.count("Replaces:") == 7
    # The board shows the true picture (operator, 6 Dec 2026): status updated in the turn the last proof lands, and
    # triage settles items that merged change requests name.
    assert "the coordinator updates it in the same turn its last proof lands" in module
    assert "look for open items that merged change requests name" in module
    for rule in ("**6. Every request becomes an item, in the same turn, and its status stays true.**", "**7. Triage is a capacity match, in the default order.**",
                 "**14. Before an overnight stretch,**",
                 "**15. Name where the time goes before changing a plan to save it.**",
                 "**16. Never take an irreversible step to save time.**", "**17. Every estimate carries its breakdown.**",
                 "**18. Each triage checks for shortcuts.**", "**19. A found root cause is fixed and folded in the same day.**",
                 "**20. Agents never run destructive Card options unless the person asks.**",
                 "**23. After every merge, the coordinator organizes every deploy it needs.**",
                 "**24. The coordinator owns the whole product map.**"):
        assert rule in module, rule
    # The default order and the cockpit (operator, 8 and 9 Dec 2026): close what can be closed, then the most recently
    # opened item unless the person or the steering reprioritized; the cockpit is one evergreen item, the vector that
    # drives the project and the hand-off always already written, with every routed task a row at once.
    assert "First close what can be closed" in module
    assert "otherwise the most recently opened item" in module
    assert "**The coordinator's cockpit: one evergreen item.**" in module
    assert "the next coordinator starts from its latest table, with no other hand-off" in module
    assert "The coordinator adds a row the moment it routes a task, with its work item" in module
    assert "knowledge:wiki:project-board/people-and-roles/coordinator/the-coordinators-cockpit" in module
    assert "**Route by headroom, across all agents.**" in module
    assert "knowledge:wiki:agents-and-machines/connect-an-agent-on-a-machine" in module
    assert "**Plan each move by what it carries.**" in module
    assert "include it in the same move rather than paying for another integration cycle" in module
    assert "The board enforces none of this; the team does it, and the coordinator keeps it up." in module
    assert "When a person has set an item's priority, it stands." in module
    assert "a one-line reason on the item" in module
    # Triage reuses the reconcile read and the regular status; it never hides an ALL CLEAR.
    assert "It is the [reconcile](reconcile-the-work-not-the-inbox.md) read you already do" in module
    assert "wait until its ALL CLEAR has had its 30 minutes on the board" in module
    assert "It adds no schedule" in module
    # Focus orders dispatch; it does not retag items or override a person's priority.
    assert "The focus changes the **order of dispatch**, not the items' tags" in module
    assert "A priority the person set on an item still stands" in module
    assert "record it verbatim, with its date and source, in the project files' **Current focus** line" in module
    assert "**Allowed without asking** list" in module
    assert "A grant never covers a credential, a payment or a change to how the product works" in module
    assert "an approval on their own device, a password or secret only they hold, or a real decision" in module
    # The report's criticality now follows the items' priority, not a fixed rule.
    report = _words(_read("references/project-report.md"))
    assert "until a priority field exists" not in report
    assert "from the items' priority: the person's where set, else the team's, with its reason" in report
    # Every agent reads the grants and the focus before asking a person.
    skill = _words(_read("SKILL.md"))
    assert "Before you ask a person for something, read the project's **Allowed without asking** list and **Current focus**" in skill


def test_scripts_land_with_their_utility_record_and_tasks_start_in_pm_center() -> None:
    root = Path(__file__).resolve().parents[1] / "src/project_board/procedures/problem-board-worker"
    gate = (root / "references/collaboration/rule-5-the-merge-gate.md").read_text(encoding="utf-8")
    assert "10. **A reusable script lands with its utility record.** No task is\n   expected to build a utility." in gate
    assert "One-off commands, test\n   helpers and a package's own build scripts need none." in gate
    skill = (root / "SKILL.md").read_text(encoding="utf-8")
    assert "It is one targeted lookup, never a read-through: first PM Center's index for its product-tree node" in skill
    assert "not at all for a small change inside an area you already know" in skill
    assert "only when that did not answer, `project.plan.search`" in skill
    routing = (root / "references/coordinator/keep-the-work-moving.md").read_text(encoding="utf-8")
    assert "a routing\n  request names the task's product-tree node" in routing
    essentials = (root / "references/essentials.md").read_text(encoding="utf-8")
    assert "The index exists so an agent reads less, not more." in essentials


def test_a_project_without_pm_center_data_is_started_and_given_a_keeper() -> None:
    procedures = Path(__file__).resolve().parents[1] / "src/project_board/procedures"
    skill = (procedures / "problem-board-worker/SKILL.md").read_text(encoding="utf-8")
    assert "A project whose PM Center isn't set up yet" in skill
    assert "PM Center's skill `use-pm-center`, \"Start a project\"" in skill
    create = (procedures / "create-a-project.md").read_text(encoding="utf-8")
    assert "Project Core" not in create
    assert "`knowledge init` creates the project's `project.yaml`" in create
    assert "names the project's **keeper**" in create and "Until one is named, hand-overs go to the" in create


def test_the_coordinator_reports_one_table_and_the_rulings_not_yet_in_the_direction_file() -> None:
    procedures = Path(__file__).resolve().parents[1] / "src/project_board/procedures"
    moving = (
        procedures / "problem-board-worker/references/coordinator/keep-the-work-moving.md"
    ).read_text(encoding="utf-8")
    assert "| Who | What | Item | State |" in moving
    assert "Work that has no item gets one before the report" in moving
    assert "not yet in the project's direction file" in moving
    assert "Report it as the report table (part 1)." in moving
    assert "Report only what moved" not in moving


def test_pm_center_reference_says_what_it_is_how_to_look_up_and_write() -> None:
    root = Path(__file__).resolve().parents[1] / "src/project_board/procedures/problem-board-worker"
    reference = (root / "references/pm-center.md").read_text(encoding="utf-8")
    for command in ("pb worker knowledge search", "pb worker knowledge read", "pb worker knowledge browse",
                    "pb worker knowledge journal", "pb worker knowledge journal-read"):
        assert command in reference, command
    assert "**Journal entries are yours.**" in reference
    assert "**Everything else is a hand-off to the keeper:**" in reference
    assert "\"Start a project\" (`use-pm-center`)" in reference
    assert "--query" not in reference  # #1317's commands take the words themselves
    assert "pb worker knowledge journal-write --node <node id> --feature <short slug>" in reference
    assert "pb worker knowledge journal-write --path <path> --version <version>" in reference
    assert "work_worker_operation_not_granted" in reference  # the fallback for a Card that predates the operations
    assert "through a pull request" not in reference
    for gone in ("Only the keeper writes", "immutable context view", "whose old list is empty", "use-project-mgmt"):
        assert gone not in reference, gone
    skill = (root / "SKILL.md").read_text(encoding="utf-8")
    assert "Every read goes through the project's serving machine" not in skill
    assert "Search and read the project's knowledge like code, in your own clone" in skill


def test_journal_entries_go_by_branch_and_pull_request() -> None:
    """The operator, 8 Dec 2026, replacing an earlier wording: a worker writes a journal entry in its own clone, on a
    branch, with a pull request; only the knowledge keeper writes knowledge content straight to the default branch.
    No place may still send a worker's journal entry straight to the default branch."""
    root = source_package_path()
    skill = _words((root / "SKILL.md").read_text(encoding="utf-8"))
    assert "Write your journal entries yourself, in your own clone, on a branch, with a pull request." in skill
    assert "Only the knowledge keeper writes knowledge content (wiki, skills, ontology, changelog) straight to the default branch, where the project's rule allows it: one line in the project's direction or facts says so" in skill
    assert "running entry at its product-tree node, in your own clone, on a branch, with a pull request" in skill
    references = root / "references"
    signals = (references / "signals.md").read_text(encoding="utf-8")
    row = next(line for line in signals.splitlines() if "optional journal" in line)
    assert "pull request" in row and "push to the default branch" not in row
    workspace = _words((references / "project-workspace.md").read_text(encoding="utf-8"))
    assert "you write an entry in your own clone on a branch, in an item worktree (step 6), never in this clean clone, and send it as a pull request" in workspace
    assert "written in your own clone on the default branch" not in workspace
    assert "with no branch or change request" not in workspace
    journaling = _words((references / "journaling.md").read_text(encoding="utf-8"))
    assert "a journal entry is not knowledge content and goes by pull request" in journaling
    assert "Push straight to the default branch" not in journaling
    assert "No branch or change request is needed for a journal entry" not in journaling
    # The procedure owns the naming convention. The skill routes readers to it.
    assert "Name a new entry `journals/<node>/<YYYY>/<MM>/<YYYY.MM.DD.hhmmss>-<wN>-<subject>.md`" in journaling
    assert "The timestamp is the UTC time the entry started" in journaling
    assert "Use its year and month for the subfolders below the product-tree node." in journaling
    assert "The catalog covers the date subfolders and lists the node, date, work items, and file." in journaling
    assert "Use the originating work item's key in lowercase" in journaling
    assert "list the originating item first in `work_items`, followed by each additional item the entry spans." in journaling
    assert "Keep the original file name and link as the entry grows across months and work items." in journaling
    assert "<YYYY-MM>" not in journaling and "<YYYY-MM>" not in skill
    assert "add your records to it and update its `updated_at`" in journaling
    assert "every field, and the form of `entry_ref`, is in the knowledge model (`knowledge:wiki:knowledge/model`), \"Journals\"" in journaling
    pm_center = _words((references / "pm-center.md").read_text(encoding="utf-8"))
    assert "push the branch and open a pull request with only those files" in pm_center
    assert "with no pull request" not in pm_center


def test_knowledge_is_searched_in_your_own_clone_like_code() -> None:
    """The operator, 8 Dec 2026: an agent searches and reads the project's knowledge like code, in its own clone (the
    index catalogs first, then only the files that match); `pb worker knowledge` is only for knowledge that lives on
    one machine with no upstream. Always-On Rule 9 had said the opposite."""
    root = source_package_path()
    skill = _words((root / "SKILL.md").read_text(encoding="utf-8"))
    rule = skill.split("9. PM Center is the index of where everything is")[1].split(" 10. References in prose")[0]
    assert "Search and read the project's knowledge like code, in your own clone: grep the index catalogs (`data/index/**/catalog-*.txt`, and `builtins-index` in the built-ins folder `pb worker context` names), then open only the files that match." in rule
    assert "`pb worker knowledge` is only for a project whose knowledge lives on one machine with no upstream" in rule
    assert "never an agent's own copy" not in rule
    references = root / "references"
    pm_center = _words((references / "pm-center.md").read_text(encoding="utf-8"))
    assert "grep -ri <word> <your data folder>/index --include='catalog-*.txt'" in pm_center
    assert "in the PM Center package" not in pm_center
    assert "Only where the knowledge lives on one machine with no upstream do you search, read and write through the serving machine" in pm_center
    journaling = _words((references / "journaling.md").read_text(encoding="utf-8"))
    finding = journaling.split("## Finding what the project already knows")[1]
    assert finding.index("--include='catalog-journals.txt'") < finding.index("pb worker knowledge journal <subject>")
    assert "Only where the project's knowledge lives on one machine with no upstream, search through its serving machine" in finding
    # Every other place that names the pb command names it only for knowledge with no upstream.
    for relative in ("signals.md", "coordinator/keep-what-the-project-learned-in-the-journal.md",
                     "coordinator/write-the-recovery-handoff.md", "coordinator/refresh-the-evidence-you-decide-from.md"):
        text = _words((references / relative).read_text(encoding="utf-8"))
        if "pb worker knowledge journal" in text:
            assert "no upstream" in text, relative
        assert "own clone" in text, relative


def test_a_subject_to_a_person_is_plain_words() -> None:
    """A question, decision or blocked mail's subject shows in the person's bell, so it is written in plain words."""
    essentials = (source_package_path() / "references" / "essentials.md").read_text(encoding="utf-8")
    assert "The subject of a `question`, `decision` or `blocked` mail to a person counts too" in essentials
    assert "never a ref, an item key or a code" in essentials


def test_coordination_with_other_teams_goes_through_their_coordinators() -> None:
    """Projects have no channel to each other; another team is reached through its coordinator, by a shared agent."""
    root = source_package_path() / "references"
    coordinator = " ".join((root / "coordinator" / "what-the-coordinator-is-for.md").read_text(encoding="utf-8").split())
    assert "Coordination with other teams goes through their coordinators" in coordinator
    assert "Projects have no channel to each other" in coordinator
    rule = next((root / "collaboration").glob("rule-11-*.md")).read_text(encoding="utf-8")
    assert "never its subject" in " ".join(rule.split())


def test_the_pages_follow_what_lands_and_what_breaks() -> None:
    """A landed feature or a found defect has its pages read against what was observed and corrected the same hour."""
    root = source_package_path() / "references" / "coordinator"
    text = " ".join((root / "keep-the-work-moving.md").read_text(encoding="utf-8").split())
    assert "The pages follow what lands and what breaks" in text
    assert "before telling the person it is documented" in text
    assert "match the behaviour of what landed" in text
    assert "tells the person it is not documented yet" in text


def test_the_projects_own_commands_are_listed_and_run_through_the_approved_route() -> None:
    """W1250: a worker finds the team's commands with pb worker commands and runs one with pb do, under the same
    approval as run-utility."""
    text = " ".join((source_package_path() / "references" / "pm-center.md").read_text(encoding="utf-8").split())
    assert "pb worker commands" in text and "pb do <name>" in text
    assert "through `pb worker run-utility`, so the same approval holds" in text
    assert "`PB_OUTPUT_DIR`" in text and "result.json" in text


def test_the_coordinator_sweep_is_one_ready_habit() -> None:
    """The operator, 8 Dec 2026, asked that the coordinator's recurring sweep be in the board skills, so other teams
    use the habit: its seven steps, how to schedule it, and that a team adapts it."""
    module = _words(_read("references/coordinator/keep-the-work-moving.md"))
    assert "### The coordinator's sweep" in module
    for step in ("Receive and settle.", "Read the cockpit.", "Walk each row.", "Close what can close.",
                 "Give free agents the next item.", "Write a new cockpit note when anything moved,",
                 "Tell the person only what landed or needs them,"):
        assert step in module, step
    assert "chase the owner after 40 minutes of silence, and reassign the row" in module
    assert "a recurring prompt whose interval is shorter than the inbox watch's 30-minute cap" in module
    assert "It is a starting habit." in module
    assert "Build the team's habits, at least once a day." in module
    assert "propose it to the board team when every project would gain" in module


def test_a_new_team_starts_with_what_the_first_team_learned() -> None:
    """The kit audit's procedure rows (9 Dec 2026): the coordinator does not review while another qualified reviewer
    is on the team; the cockpit and its sweep start with the project and pass at a takeover; the 95% contribute step;
    the team checks it can do a thing before asking the person; replies to a person name things by what they do; the
    morning report's cost line; the triage checks the architecture file after merges; the cockpit's reference note."""
    accept = _words(_read("references/coordinator/accept-return-cancel.md"))
    assert "only when no other qualified reviewer is on the team" in accept
    assert "the coordinator does not review by default" in accept
    assert "the project's facts let the coordinator review" not in accept
    rule6 = _words(_read("references/collaboration/rule-6-your-visible-state-says-where-you-are-and-what-you-ar.md"))
    assert "reviews it only when no other qualified reviewer is on the team" in rule6
    assert "never route a review to the coordinator" in rule6
    create = _words(reference_text(PROCEDURE_ROOT.parent / "create-a-project.md"))
    assert "the coordinator does not review while another qualified reviewer is on the team" in create
    assert '"Hot plan: who works on what now"' in create
    assert "schedules its sweep" in create
    start = _words(_read("references/start-or-resume.md"))
    assert "The coordinator, at a start or resume, also reads the cockpit" in start
    assert "A sweep scheduled in an earlier session does not run in this one." in start
    takeover = _words(_read("references/coordinator/hand-the-coordinator-role-over-and-take-it-back.md"))
    assert "Read the cockpit, the project's evergreen \"Hot plan\" item" in takeover
    assert "the previous coordinator's schedule ends with its session" in takeover
    budgets = _words(_read("references/coordinator/worker-budgets.md"))
    assert "| about 95%, for an agent allowed to use its pool to the limit |" in budgets
    assert "contributes what it has before the pool drains" in budgets
    moving = _words(_read("references/coordinator/keep-the-work-moving.md"))
    assert "Then check whether the team can do it, from the project's files and not from memory:" in moving
    assert "can the project's test admin do it in the board as a project admin" in moving
    assert "After a compaction or a resume, reread the list and the project facts before routing anything to the person." in moving
    assert "the AI cost and a person's attention minutes per merged change" in moving
    assert "check that part 23 ran" in moving
    assert "**Last delivered and closed**" in moving
    assert "only merged is not delivered" in moving
    assert "the reference note to follow and adapt" in moving
    purpose = _words(_read("references/coordinator/what-the-coordinator-is-for.md"))
    assert "A compaction alone is not a reason, with one exception: before routing anything to the person after a compaction" in purpose
    route = _words(_read("references/coordinator/route.md"))
    assert "A reply to a person is the opposite: name each thing by what it does" in route
    assert "The report table is the exception" in route
