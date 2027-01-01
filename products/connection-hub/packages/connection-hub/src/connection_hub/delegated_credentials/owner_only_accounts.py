# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""A person's connected accounts on their Card are added or widened only by that person.

The same rule as for their own connectors (``owner_only_connectors``): whoever else may edit the Card can take an
account or a right on it away, and nothing more. Both sides are compared as they are enforced, so an account without
named rights counts as every right (``"*"``), and ``"*"`` in place of an account counts as every account.
"""

from __future__ import annotations

from typing import Any, Mapping

from connection_hub.agent_account_scope import normalize_account_scope
from connection_hub.delegated_credentials.cards.identity import CARD_KIND_CONTROL
from connection_hub.delegated_credentials.cards.model import CONTROL_COMPOSITION_OR

ACCOUNT_OWNER_ONLY = "card_account_owner_only"
ANY = "*"


def _applies(accounts: Mapping[str, tuple[str, ...]], account_id: str) -> frozenset[str]:
    """The rights that count for one account at its use: its own entry, and the one for every account without it."""
    return frozenset(accounts.get(account_id, accounts.get(ANY, ())))


def widens_accounts(before: Mapping[str, Any] | None, after: Mapping[str, Any] | None) -> bool:
    """Whether ``after`` lets the caller use an account, or a right on one, that ``before`` doesn't.

    An account's own entry can also hold less than the one for every account, so taking it away can widen.
    """
    held = normalize_account_scope(before)
    for provider, accounts in normalize_account_scope(after).items():
        known = held.get(provider, {})
        for account_id in {ANY, *known, *accounts}:
            earlier, later = _applies(known, account_id), _applies(accounts, account_id)
            if ANY not in earlier and not later <= earlier:
                return True
    return False


def _given(record: Any, account_scope: Mapping[str, Any] | None, composition_mode: str) -> Mapping[str, Any]:
    """The accounts a Card gives: a Control that only limits gives none, one in "or" mode gives its own."""
    if str(getattr(record, "card_kind", "") or "") == CARD_KIND_CONTROL and composition_mode != CONTROL_COMPOSITION_OR:
        return {}
    return account_scope or {}


def account_owner_only_refusal(*, original: Any, account_scope: Mapping[str, Any] | None, actor_subject: str,
                               composition_mode: str | None = None) -> str | None:
    """``card_account_owner_only`` when somebody else's Save adds or widens an account; else None.

    The owner is read from the stored Card, never from the request. ``composition_mode`` is the one after the Save.
    """
    if str(actor_subject or "") == str(original.grantor_subject or ""):
        return None
    mode = str(getattr(original, "composition_mode", "") or "")
    before = _given(original, original.account_scope, mode)
    after = _given(original, account_scope, mode if composition_mode is None else str(composition_mode))
    return ACCOUNT_OWNER_ONLY if widens_accounts(before, after) else None


__all__ = ["ACCOUNT_OWNER_ONLY", "account_owner_only_refusal", "widens_accounts"]
