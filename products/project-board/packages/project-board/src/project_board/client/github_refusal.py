"""What a person reads when the agent's GitHub key is refused: who owns the agent, what is missing, and the one
place to fix it, in one sentence (W1393).

The operator, 11 Dec 2026, on the board saying "needs this project's GitHub grant" when the agent's owner had
no GitHub connected: "yes and please fix this". Every refusal a person sees from connect-project, the workspace
report, push, gh and git's credential helper is worded here, and only here. The code stays in the details (the
row's ``github_key_code``, a ``details:`` line), never in the sentence (the operator's rule of 4 Dec).
"""

from __future__ import annotations

from typing import Any

# When the board record names no owner (a host that has not had a heartbeat yet).
UNKNOWN_OWNER = ""

# The codes worded below; any other keeps the key service's own message.
WORDED_CODES = frozenset({
    "github_not_linked", "card_denies", "commit_email_not_set", "github_reconnect_required", "not_attending",
    "repository_not_on_card", "worker_unknown", "grantor_mismatch",
})


def owner_name(field: Any, worker_name: str) -> str:
    """The agent owner's name as the board knows it, or "" when the record does not carry one."""

    try:
        record = field.worker_board_record(worker_name) if worker_name else {}
    except Exception:  # noqa: BLE001 - the sentence then says "this agent's owner"
        return UNKNOWN_OWNER
    owner = record.get("owner") if isinstance(record, dict) and isinstance(record.get("owner"), dict) else {}
    return str(owner.get("display_name") or "").strip()


def refusal_sentence(code: str, owner: str = UNKNOWN_OWNER, message: str = "") -> str:
    """One sentence for the refusal ``code``: who owns the agent, what is missing, the one place to fix it.

    ``message`` is the key service's own text, used only for a code this table does not word.
    """

    named = bool(owner)
    who = owner if named else "this agent's owner"
    Who = owner if named else "This agent's owner"
    if code == "github_not_linked":
        if named:
            return (f"This agent belongs to {owner}, who hasn't linked a GitHub account for this project. "
                    f"{owner} links or connects GitHub on My Card for this project.")
        return ("This agent's owner hasn't linked a GitHub account for this project. "
                "They link or connect GitHub on My Card for this project.")
    if code == "card_denies":
        return f"{Who} connected GitHub but hasn't allowed it for this project: tick Use GitHub on the agent's card."
    if code == "commit_email_not_set":
        return f"{Who} connected GitHub but hasn't set a commit email for this project: {who} sets it on My Card."
    if code == "github_reconnect_required":
        return f"GitHub no longer accepts {who}'s connection: {who} connects GitHub again on My Card."
    if code == "not_attending":
        return "This agent doesn't work on this project now: a project admin adds it to the project."
    if code == "repository_not_on_card":
        return "This repository isn't on the project card: a project admin adds it there."
    if code in {"worker_unknown", "grantor_mismatch"}:
        return f"This agent's card doesn't match an agent of {who}: {who} authorizes the agent again."
    text = str(message or "").strip()
    return text or "Connection Hub refused this agent's GitHub key."


def refusal_lines(code: str, owner: str = UNKNOWN_OWNER, message: str = "") -> str:
    """The sentence, then the code on its own details line, for a terminal."""

    sentence = refusal_sentence(code, owner, message)
    return f"{sentence}\n  details: {code}" if code else sentence


__all__ = ["UNKNOWN_OWNER", "WORDED_CODES", "owner_name", "refusal_lines", "refusal_sentence"]
