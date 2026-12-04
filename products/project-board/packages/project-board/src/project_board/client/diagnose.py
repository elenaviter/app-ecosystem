"""W1140: what happened to a teammate, and the one thing to do, read from the board's own diagnosis.

The operator, 4 Dec 2026: "i will go to any bpard agent in this project and ask what to do and what jappened", and
"you should understand that people do not think in the if/else". So this reads the one diagnosis the board decides
for the teammate (the ``diagnosis`` on its row of the heartbeat's team list, which ``team.json`` keeps) and returns
its sentence and at most one action, never a list of causes. The same record is on the teammate's card.

Only what the board cannot know is added here: when the teammate runs on THIS machine and its password store is
locked, its relay cannot present a Card, so the board never hears why; this machine says it.
"""

from __future__ import annotations

from typing import Any, Callable, Iterable, Mapping

DIAGNOSIS_FIELDS = ("state", "cause", "since", "action", "until", "sentence")


def _text(value: Any) -> str:
    return str(value or "").strip()


def _match(team: Iterable[Mapping[str, Any]], member: str) -> Mapping[str, Any] | None:
    wanted = _text(member).lower()
    for row in team:
        if not isinstance(row, Mapping):
            continue
        if wanted in {_text(row.get("worker_name")).lower(), _text(row.get("worker_alias")).lower()}:
            return row
    return None


ORDER = ("sentence", "action", "member", "project_ref", "state", "cause", "since", "until", "source")


def _ordered(result: Mapping[str, Any]) -> dict[str, Any]:
    """The sentence and the action first, so a person reading the brief view needs only the first two lines."""

    return {key: result[key] for key in ORDER if key in result}


def diagnose_member(
    team: Iterable[Mapping[str, Any]],
    member: str,
    *,
    project_ref: str,
    local_workers: Iterable[str] = (),
    keyring_state: Callable[[], tuple[bool, str]] | None = None,
) -> dict[str, Any]:
    return _ordered(_diagnose(team, member, project_ref=project_ref, local_workers=local_workers,
                              keyring_state=keyring_state))


def _diagnose(
    team: Iterable[Mapping[str, Any]],
    member: str,
    *,
    project_ref: str,
    local_workers: Iterable[str],
    keyring_state: Callable[[], tuple[bool, str]] | None,
) -> dict[str, Any]:
    """The teammate's one diagnosis in ``project_ref``: ``{member, project_ref, source, state, cause, since, action,
    until, sentence}``. ``source`` is ``board`` (the board's record), ``machine`` (this machine knows better) or
    ``none`` (no such teammate, or a board that does not diagnose yet)."""

    row = _match(team, member)
    base = {"member": _text(member), "project_ref": project_ref}
    if row is None:
        return {**base, "source": "none", "state": "unknown_member", "cause": "", "since": "", "action": "none",
                "until": "", "sentence": f"No agent named {_text(member)} is in this project."}
    agent = _text(row.get("worker_alias")) or _text(row.get("worker_name"))
    base["member"] = agent
    if _text(row.get("worker_name")) in set(local_workers) and keyring_state is not None:
        usable, _reason = keyring_state()
        if not usable:
            return {**base, "source": "machine", "state": "machine_offline", "cause": "keyring_locked", "since": "",
                    "action": "unlock_keyring", "until": "",
                    "sentence": f"{agent}'s machine is locked. Unlock it to bring the agent back."}
    diagnosis = row.get("diagnosis")
    if not isinstance(diagnosis, Mapping) or not _text(diagnosis.get("sentence")):
        return {**base, "source": "none", "state": "not_reported", "cause": "", "since": "", "action": "none",
                "until": "", "sentence": f"The board does not say yet how {agent} is doing."}
    return {**base, "source": "board", **{key: _text(diagnosis.get(key)) for key in DIAGNOSIS_FIELDS}}
