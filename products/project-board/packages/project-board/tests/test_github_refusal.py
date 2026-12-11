"""W1393: every GitHub key refusal a person sees names the agent's owner, what is missing, and the one place to fix
it, in one sentence; the code stays in the details (the operator, 11 Dec 2026: "yes and please fix this")."""

from __future__ import annotations

import pytest

from project_board.client.github_refusal import WORDED_CODES, owner_name, refusal_lines, refusal_sentence


@pytest.mark.parametrize("code", sorted(WORDED_CODES))
@pytest.mark.parametrize("owner", ["Dana Example", ""])
def test_every_worded_code_is_one_plain_sentence_with_no_code(code, owner):
    sentence = refusal_sentence(code, owner, "the key service's own text")
    assert code not in sentence and "_" not in sentence, "no raw code in the sentence"
    assert "the key service's own text" not in sentence
    assert sentence[0].isupper() and sentence.endswith(".")
    assert "grant" not in sentence.lower(), "never the old grant wording"
    if owner and code not in {"not_attending", "repository_not_on_card"}:
        assert owner in sentence, "the owner is named"


def test_the_coordinators_wording_for_the_two_cases_the_operator_met():
    assert refusal_sentence("github_not_linked", "Dana Example") == (
        "This agent belongs to Dana Example, who hasn't connected GitHub. Dana Example connects it in their account."
    )
    assert refusal_sentence("card_denies", "Dana Example") == (
        "Dana Example connected GitHub but hasn't allowed it for this project: tick Use GitHub on the agent's card."
    )
    assert refusal_sentence("github_not_linked") == (
        "This agent's owner hasn't connected GitHub. They connect it in their account."
    )


def test_a_code_not_worded_keeps_the_services_message_and_the_terminal_puts_the_code_under_details():
    assert refusal_sentence("github_key_host_refused", "Dana", "The GitHub key answers only https://github.com.") == (
        "The GitHub key answers only https://github.com."
    )
    assert refusal_lines("card_denies", "Dana").splitlines() == [
        "Dana connected GitHub but hasn't allowed it for this project: tick Use GitHub on the agent's card.",
        "  details: card_denies",
    ]


class _Field:
    def __init__(self, record):
        self.record = record

    def worker_board_record(self, worker_name):
        if isinstance(self.record, Exception):
            raise self.record
        return self.record


def test_the_owner_comes_from_the_board_record_and_is_empty_when_unknown():
    assert owner_name(_Field({"owner": {"display_name": " Dana Example "}}), "w") == "Dana Example"
    assert owner_name(_Field({}), "w") == ""
    assert owner_name(_Field({"owner": "not a mapping"}), "w") == ""
    assert owner_name(_Field(KeyError("no worker")), "w") == ""
    assert owner_name(_Field({"owner": {"display_name": "x"}}), "") == ""


# The commands, on a real host: the owner is read from this host's own board record, as the relay wrote it.
import io  # noqa: E402
from types import SimpleNamespace  # noqa: E402

from project_board.client import cli  # noqa: E402
from project_board.client.github_key import GitHubKeyRefused  # noqa: E402
from test_commit_identity import _host  # noqa: E402

NOT_LINKED = "This agent belongs to Dana Example, who hasn't connected GitHub. Dana Example connects it in their account."


def _owned_host(tmp_path, monkeypatch):
    identity, field, config, _workspace = _host(tmp_path, monkeypatch)
    field.record_worker_board_record(identity.worker_name, {"owner": {"display_name": "Dana Example", "user_id": "u-1"}})
    args = {"runtime_kind": identity.runtime_kind, "runtime_session_id": identity.runtime_session_id, "config": None}
    return identity, args


class _Refusing:
    def __init__(self, args):
        self.on_card = {"example-org/app-ecosystem"}

    def token(self, repository):
        raise GitHubKeyRefused("github_not_linked", "Your owner has not connected GitHub on this project.")


def test_the_owner_is_read_from_the_hosts_own_board_record(tmp_path, monkeypatch):
    _identity, args = _owned_host(tmp_path, monkeypatch)
    assert cli._refusal_owner(SimpleNamespace(**args)) == "Dana Example"  # noqa: SLF001
    assert cli._refusal_owner(SimpleNamespace(runtime_kind="", runtime_session_id="", config=None)) == ""  # noqa: SLF001


def test_git_credential_says_whose_github_is_missing_with_the_code_under_details(tmp_path, monkeypatch, capsys):
    _identity, args = _owned_host(tmp_path, monkeypatch)
    monkeypatch.setattr(cli, "_GitHubKeySession", _Refusing)
    out = io.StringIO()
    cli._git_credential_command(  # noqa: SLF001
        SimpleNamespace(action="get", **args),
        stdin=io.StringIO("protocol=https\nhost=github.com\npath=example-org/app-ecosystem.git\n\n"),
        stdout=out,
    )
    assert out.getvalue() == ""
    assert capsys.readouterr().err.splitlines() == [f"pb GitHub key: {NOT_LINKED}", "  details: github_not_linked"]


def test_gh_says_whose_github_is_missing_and_does_not_run(tmp_path, monkeypatch, capsys):
    _identity, args = _owned_host(tmp_path, monkeypatch)
    monkeypatch.setattr(cli, "_GitHubKeySession", _Refusing)
    code = cli._gh_command(SimpleNamespace(gh_args=["--", "pr", "list", "-R", "example-org/app-ecosystem"], **args))  # noqa: SLF001
    assert code == 1
    assert capsys.readouterr().err.splitlines() == [f"pb GitHub key: {NOT_LINKED}", "  details: github_not_linked"]


def test_a_push_refusal_names_the_owner_and_keeps_the_code_in_details(tmp_path, monkeypatch):
    _identity, args = _owned_host(tmp_path, monkeypatch)
    text = cli._push_refusal_text(  # noqa: SLF001
        SimpleNamespace(**args), GitHubKeyRefused("card_denies", "The Card lacks project.github.use."), "card_denies"
    )
    assert text == ("Dana Example connected GitHub but hasn't allowed it for this project: tick Use GitHub on the "
                    "agent's card. (details: card_denies)")
