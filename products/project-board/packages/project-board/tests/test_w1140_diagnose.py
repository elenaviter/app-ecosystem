"""W1140: `pb worker diagnose <teammate>` gives the board's one sentence and at most one action, never causes."""

from __future__ import annotations

from project_board.client import cli
from project_board.client.diagnose import diagnose_member

P = "work:project:quickstart-1a2b3c4d"
ROW = {"worker_name": "claude-code-abc", "worker_alias": "app@home",
       "diagnosis": {"state": "project_card_refused", "cause": "work_worker_card_not_bound",
                     "since": "2026-12-04T14:56:12Z", "action": "relink", "until": "",
                     "sentence": "app@home lost its access to KDCube. Re-link it to restore it."}}


def test_the_boards_diagnosis_is_returned_as_it_is_by_alias_or_name():
    for member in ("app@home", "APP@HOME", "claude-code-abc"):
        result = diagnose_member([ROW], member, project_ref=P)
        assert result["source"] == "board" and result["member"] == "app@home"
        assert result["sentence"] == ROW["diagnosis"]["sentence"] and result["action"] == "relink"


def test_an_unknown_teammate_and_an_older_board_each_say_one_plain_sentence():
    unknown = diagnose_member([ROW], "nobody", project_ref=P)
    assert unknown["state"] == "unknown_member" and unknown["action"] == "none"
    older = diagnose_member([{**ROW, "diagnosis": None}], "app@home", project_ref=P)
    assert older["state"] == "not_reported" and older["sentence"].count(".") == 1


def test_a_teammate_on_this_machine_with_a_locked_store_is_said_by_the_machine():
    locked = diagnose_member([ROW], "app@home", project_ref=P, local_workers=["claude-code-abc"],
                             keyring_state=lambda: (False, "locked"))
    assert (locked["source"], locked["cause"], locked["action"]) == ("machine", "keyring_locked", "unlock_keyring")
    # Another machine's teammate is never judged by this machine's store.
    remote = diagnose_member([ROW], "app@home", project_ref=P, local_workers=["other"],
                             keyring_state=lambda: (False, "locked"))
    assert remote["source"] == "board"


def test_the_command_parses():
    args = cli.build_parser().parse_args(["worker", "diagnose", "app@home", "--project-ref", P])
    assert (args.worker_command, args.member, args.project_ref) == ("diagnose", "app@home", P)
