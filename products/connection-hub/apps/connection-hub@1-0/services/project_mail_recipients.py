# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""To whom an agent may write from a person's mailbox in one project: only the owner's list, or everyone.

The list belongs to one record: a mailbox in a project, for its person's own agents or for the project's. It begins with
nobody, also when the mailbox goes from one to the other. Only the mailbox's owner sets it. It holds whole addresses and whole domains (``@example.com``: no other, no part of it),
but no domain at which anybody gets a mailbox. While it holds one, nothing goes anywhere else and nobody is asked; while it is empty its
owner is asked about each message, whoever it is for.

Which argument holds addresses stands at the tool in the catalog (``recipients``). What an agent writes there is taken
apart here, strictly: only plain addresses, nothing skipped. The server gets the addresses made anew out of what was
checked, so it can't read another one in them than this app did. A list that can't be read lets nothing out.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from email import message_from_bytes, policy
from email.message import EmailMessage
from typing import Any
from urllib.parse import quote

from connection_hub.hub.authenticator_store import schema_for_scope

from .application_rights import PostgresApplicationRights
from .other_mailbox import MailboxRefused, email_address, hostname
from .project_account_use import ProjectAccountRefused

LOGGER = logging.getLogger("kdcube.connection_hub.project_mail_recipients")
MOST = 100   # entries in a list, and addresses in one message


class RecipientRefused(ProjectAccountRefused):
    """An address no message goes to. It names only what the agent wrote itself."""

    def __init__(self, reason: str, addresses: Iterable[str] = ()) -> None:
        super().__init__(reason)
        self.addresses = [one[:254] for one in addresses][:MOST]


# Domains at which anybody gets a mailbox: as an entry each of them would be "everyone". No list has them all.
FOR_ANYBODY = frozenset("""
    gmail.com googlemail.com outlook.com hotmail.com live.com msn.com yahoo.com yahoo.co.uk yahoo.de yahoo.fr ymail.com rocketmail.com aol.com
    icloud.com me.com mac.com proton.me protonmail.com pm.me gmx.de gmx.net gmx.com gmx.at gmx.ch web.de t-online.de freenet.de mail.com
    mail.ru yandex.ru yandex.com ukr.net i.ua zoho.com fastmail.com tutanota.com tuta.io hey.com qq.com 163.com 126.com hotmail.co.uk hotmail.fr
    orange.fr free.fr laposte.net libero.it wp.pl o2.pl seznam.cz
""".split())


@dataclass(frozen=True)
class MayWriteTo:
    everyone: bool = False
    recipients: tuple[str, ...] = ()

    def refused(self, addresses: Iterable[str]) -> list[str]:
        if self.everyone:
            return []
        listed = {one.lower() for one in self.recipients if one.lower()[1:] not in FOR_ANYBODY}   # also one saved before
        return [one for one in addresses if one.lower() not in listed and one.lower()[one.rindex("@"):] not in listed]

    def names_nobody(self) -> bool:
        """No address limits it: then nothing goes without a question."""
        return self.everyone or not self.recipients

    def same(self, other: MayWriteTo) -> bool:
        return self.everyone is other.everyone and {one.lower() for one in self._names()} == {one.lower() for one in other._names()}

    def shown(self) -> dict[str, Any]:
        return {"everyone": self.everyone, "recipients": self._names()}

    def _names(self) -> list[str]:
        """As a person reads them: a channel stands with its id before its name, and an address has no space in it."""
        return [one.rpartition(" ")[2] for one in self.recipients]


def _address(value: Any) -> str:
    address = email_address(value)
    local = address.rpartition("@")[0]
    # "=?" begins a coded word: a mail program would decode it, into other addresses than the one that stands here
    if "*" in local or "=?" in local or local.startswith(".") or local.endswith(".") or ".." in local:
        raise MailboxRefused("mailbox_address_invalid")
    return address


def checked_list(everyone: Any, recipients: Any) -> MayWriteTo:
    """As its owner wrote it, or ``ProjectAccountRefused``."""
    if not isinstance(everyone, bool) or not isinstance(recipients, list) or len(recipients) > MOST:
        raise ProjectAccountRefused("project_mail_recipients_invalid")
    found: dict[str, str] = {}
    for one in recipients:
        try:
            typed = one.strip() if isinstance(one, str) else ""
            entry = "@" + hostname(typed[1:]) if typed.startswith("@") else _address(typed)
            if entry.lower()[1:] in FOR_ANYBODY:
                raise MailboxRefused("mailbox_address_invalid")
        except MailboxRefused:
            raise ProjectAccountRefused("project_mail_recipients_invalid") from None
        found.setdefault(entry.lower(), entry)
    return MayWriteTo(everyone, tuple(found[name] for name in sorted(found)))


def shown_before(value: Any) -> MayWriteTo | None:
    """The list a window began with, as ``shown`` gave it: compared only, so an entry no longer allowed may stand in it."""
    if value is None:
        return None
    everyone, recipients = (value.get("everyone"), value.get("recipients")) if isinstance(value, Mapping) else (None, None)
    if not isinstance(everyone, bool) or not isinstance(recipients, list) or len(recipients) > MOST or not all(isinstance(one, str) for one in recipients):
        raise ProjectAccountRefused("project_mail_recipients_invalid")
    return MayWriteTo(everyone, tuple(recipients))


def addresses_in(value: Any) -> list[str]:
    """Every address of one argument. One that isn't plain refuses the call: the server might read it in another way."""
    if value is None or value == "":
        return []
    if not isinstance(value, str):
        raise RecipientRefused("project_mail_recipient_invalid")
    found = []
    for one in filter(None, (part.strip() for part in re.split(r"[,;\r\n]", value))):
        try:
            found.append(_address(one))
        except MailboxRefused:
            raise RecipientRefused("project_mail_recipient_invalid", [one]) from None
    return found


def _read_back(addresses: list[str]) -> list[str]:
    """The addresses a finished message names, as whoever delivers it reads them."""
    message = EmailMessage()
    message["To"] = ", ".join(addresses)
    return [one.addr_spec for one in message_from_bytes(message.as_bytes(), policy=policy.default)["To"].addresses]


def checked_arguments(arguments: Mapping[str, Any], named: Iterable[str], may: MayWriteTo | None) -> dict[str, Any]:
    """The arguments with their addresses made anew. ``may`` None: nothing goes out, the addresses only have to be plain."""
    addresses = {name: addresses_in(arguments[name]) for name in named if name in arguments}
    everyone = [one for some in addresses.values() for one in some]
    for some in filter(None, addresses.values()):   # a net for what nobody thought of
        try:
            same = _read_back(some) == some
        except Exception:  # noqa: BLE001 - what can't be written can't be checked
            same = False
        if not same:
            raise RecipientRefused("project_mail_recipient_invalid", some)
    if len(everyone) > MOST:
        raise RecipientRefused("project_mail_too_many_recipients")
    if may is not None and (refused := may.refused(everyone)):
        raise RecipientRefused("project_mail_recipient_not_allowed", refused)
    return {**arguments, **{name: ", ".join(some) for name, some in addresses.items()}}


class PostgresMailRecipients:
    """One row for a record, so another yes for other agents begins with nobody. The record's sign-in belongs to it: after
    one that may be somebody else's it begins anew too (``incarnation``)."""

    def __init__(self, *, pool: Any, tenant: str, project: str, application: str = "",
                 rights: PostgresApplicationRights | None = None) -> None:
        self._pool = pool
        self._application = application
        self._rights = rights
        self._schema = schema_for_scope(tenant=tenant, project=project)
        self._table = f"{self._schema}.connection_hub_project_mail_recipients"

    async def ensure_schema(self) -> None:
        async with self._pool.acquire() as connection, connection.transaction():
            await connection.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", self._table)
            await connection.execute(f"CREATE SCHEMA IF NOT EXISTS {self._schema}")
            await connection.execute(f"""
                CREATE TABLE IF NOT EXISTS {self._table} (
                    loan_id TEXT PRIMARY KEY, lender_subject TEXT NOT NULL, connector_id TEXT NOT NULL,
                    incarnation TEXT NOT NULL, everyone BOOLEAN NOT NULL DEFAULT FALSE,
                    recipients TEXT[] NOT NULL DEFAULT '{{}}', changed_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
            """)
            await connection.execute(f"""
                CREATE INDEX IF NOT EXISTS connection_hub_project_mail_recipients_lender ON {self._table} (lender_subject)""")

    async def read(self, loan: Mapping[str, Any], *, connection: Any = None) -> MayWriteTo:
        if connection is None:
            async with self._pool.acquire() as own:
                return await self.read(loan, connection=own)
        row = await connection.fetchrow(
            f"SELECT everyone, recipients FROM {self._table} WHERE loan_id=$1 AND incarnation=$2",
            loan["loan_id"], loan["incarnation"])
        return MayWriteTo() if row is None else MayWriteTo(row["everyone"] is True, tuple(row["recipients"]))

    async def save(self, loan: Mapping[str, Any], may: MayWriteTo, was: MayWriteTo | None = None) -> bool:
        """``was``: only while this list is still the kept one, in one step with the saving. False: another one is kept, and nothing
        was saved. A list that is kept already is as good as saved, so a lost answer can be asked for again."""
        async with self._pool.acquire() as connection, connection.transaction():
            if self._rights is not None:
                await self._rights.lock_changes(connection, application=self._application)
            # a list nobody saved has no row to lock, so the record's own name is locked
            await connection.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", f"{self._table}:{loan['loan_id']}")
            kept = await self.read(loan, connection=connection)
            if was is not None and not kept.same(was) and not kept.same(may):
                return False
            await connection.execute(
                f"""INSERT INTO {self._table} (loan_id, lender_subject, connector_id, incarnation, everyone, recipients)
                    VALUES ($1,$2,$3,$4,$5,$6)
                    ON CONFLICT (loan_id) DO UPDATE SET incarnation=EXCLUDED.incarnation, everyone=EXCLUDED.everyone,
                        recipients=EXCLUDED.recipients, changed_at=NOW()""",
                loan["loan_id"], loan["lender_subject"], loan["connector_id"], loan["incarnation"], may.everyone,
                list(may.recipients))
            if self._rights is not None and (kept.everyone != may.everyone
                    or {one.lower() for one in kept.recipients} != {one.lower() for one in may.recipients}):
                await self._rights.withdraw_accounts(connection, application=self._application,
                                                      account_refs=[loan["loan_id"]])
        return True

    async def forget(self, loan: Mapping[str, Any]) -> None:
        """The record has ended. A failure is only logged: no door reads the list of an ended one."""
        try:
            async with self._pool.acquire() as connection:
                await connection.execute(f"DELETE FROM {self._table} WHERE loan_id=$1", loan["loan_id"])
        except Exception as exc:  # noqa: BLE001 - its kind only
            LOGGER.warning("[connection-hub.project-mail-recipients] a list isn't deleted: %s", type(exc).__name__)

    async def forget_account(self, *, lender_subject: str, provider_id: str, account_id: str) -> None:
        """The account is removed: nothing of whom its owner writes to is kept, whatever became of its records."""
        ends = ":" + ":".join(quote(one, safe="") for one in (provider_id, account_id))
        async with self._pool.acquire() as connection:
            await connection.execute(
                f"DELETE FROM {self._table} WHERE lender_subject=$1 AND right(connector_id, length($2)) = $2",
                lender_subject, ends)


__all__ = ["MOST", "MayWriteTo", "PostgresMailRecipients", "RecipientRefused", "addresses_in", "checked_arguments",
           "checked_list", "shown_before"]
