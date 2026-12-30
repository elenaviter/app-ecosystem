# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""An app that one person registered at an outside service, lent to the members of a project.

Some services want every program registered beforehand: its owner enters the app's ID and secret once, with their own
account. Here they lend that app, never the account. A member then signs in with it and gets an account of their own.

**The secret stands in one place,** with its owner's account. A member's account keeps the number of the loan
(``client_loan``) and no secret. ``LentSecrets`` stands in front of the store of all sign-ins: whoever reads such an
account gets the secret filled in, and whoever writes one leaves it out. So one check covers everything that needs the
account: a sign-in under way, its return, each call and each renewal. A loan that has ended gives nothing. Only a sign-in
this server made is read for a loan, and which one that is says its name in the store: a key that a person typed is
handed on as it was typed, whatever stands in it.

**Who may:** only a person who is owner or admin of the project lends, and only an app they entered themselves. The
application is asked about both, the lender and the member: at a sign-in, at each renewal, and at a call when its last
answer is older than a day, since some services never renew.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import uuid
from collections.abc import Awaitable, Callable, Mapping
from typing import Any
from urllib.parse import urlsplit

from connection_hub.hub.authenticator_store import schema_for_scope
from connection_hub.remote_mcp import AUTH_OAUTH, RemoteMCPConnectorConflict, RemoteMCPConnectorNotFound
from connection_hub.remote_mcp.address import holds_a_key

LOGGER = logging.getLogger(__name__)

PROVISIONED = "provisioned"
KEPT_AS = "callback_url"   # the return address of an own app, in the sign-in made with it
ENDED = "oauth_app_ended"
UNKNOWN = "oauth_app_unavailable"
ASK_AGAIN = 24 * 3600   # seconds an answer of the application counts at a service that never renews
LEEWAY = 60
WITHDRAW_SECONDS = 10
END_LENDER, END_ADMIN, END_ROLE, END_OTHER_APP = "lender", "admin", "lender_role_ended", "another_app"

_ACCOUNT = re.compile(r"remote_mcp\.(.+)\.sign_in\.[0-9a-f]{32}")
_BEGUN = re.compile(r"remote_mcp\.oauth_state\.[0-9a-f]{32}")
_COLUMNS = "app_id, project_ref, lender_subject, connector_id, endpoint, client_id, opened_at, ended_at, end_reason"


class LentAppRefused(RemoteMCPConnectorConflict):
    """A reason a page can show. None of them names the app, its ID or its owner.

    ``lender``: it can't be used for now because the sign-in of its owner can't be read, and only they can change that."""

    def __init__(self, reason: str, *, lender: bool = False) -> None:
        super().__init__(reason)
        self.lender = lender


class PostgresLentApps:
    """The loans of apps of one application's projects, and the accounts made with them. No secret stands here."""

    def __init__(self, *, pool: Any, tenant: str, project: str, application: str) -> None:
        self._pool, self._application = pool, application
        self._schema = schema_for_scope(tenant=tenant, project=project)
        self._apps, self._accounts = f"{self._schema}.connection_hub_lent_app", f"{self._schema}.connection_hub_lent_app_account"

    async def ensure_schema(self) -> None:
        async with self._pool.acquire() as connection, connection.transaction():
            await connection.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", self._apps)
            await connection.execute(f"CREATE SCHEMA IF NOT EXISTS {self._schema}")
            await connection.execute(f"""
                CREATE TABLE IF NOT EXISTS {self._apps} (
                    app_id TEXT PRIMARY KEY, application TEXT NOT NULL, project_ref TEXT NOT NULL, lender_subject TEXT NOT NULL,
                    connector_id TEXT NOT NULL, endpoint TEXT NOT NULL, client_id TEXT NOT NULL,
                    opened_at TIMESTAMPTZ NOT NULL DEFAULT NOW(), ended_at TIMESTAMPTZ, ended_by TEXT, end_reason TEXT)""")
            await connection.execute(f"""
                CREATE UNIQUE INDEX IF NOT EXISTS connection_hub_lent_app_open ON {self._apps}
                    (application, project_ref, endpoint) WHERE ended_at IS NULL""")
            await connection.execute(f"""
                CREATE TABLE IF NOT EXISTS {self._accounts} (
                    app_id TEXT NOT NULL, member_subject TEXT NOT NULL, connector_id TEXT NOT NULL, secret_ref TEXT NOT NULL,
                    asked_at TIMESTAMPTZ, withdrawn BOOLEAN,
                    PRIMARY KEY (app_id, member_subject, secret_ref))""")

    async def open(self, *, project_ref: str, lender: str, connector_id: str, endpoint: str, client_id: str) -> dict[str, Any]:
        """One app for one address in a project. The same one again stays as it is."""
        async with self._pool.acquire() as connection, connection.transaction():
            await connection.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 0))",
                                     json.dumps([self._apps, self._application, project_ref]))
            row = await connection.fetchrow(
                f"SELECT {_COLUMNS} FROM {self._apps} WHERE application=$1 AND project_ref=$2 AND endpoint=$3 AND ended_at IS NULL",
                self._application, project_ref, endpoint)
            if row is not None:
                if (row["lender_subject"], row["connector_id"], row["client_id"]) == (lender, connector_id, client_id):
                    return dict(row)
                raise LentAppRefused("oauth_app_already_lent")
            return dict(await connection.fetchrow(
                f"""INSERT INTO {self._apps} (app_id, application, project_ref, lender_subject, connector_id, endpoint, client_id)
                    VALUES ($1,$2,$3,$4,$5,$6,$7) RETURNING {_COLUMNS}""",
                uuid.uuid4().hex, self._application, project_ref, lender, connector_id, endpoint, client_id))

    async def at(self, project_ref: str, endpoint: str) -> dict[str, Any] | None:
        """The app lent there for exactly this address: another path of the same host is another service."""
        return await self._one("application=$1 AND project_ref=$2 AND endpoint=$3 AND ended_at IS NULL",
                               self._application, project_ref, endpoint)

    async def read(self, app_id: str) -> dict[str, Any] | None:
        return await self._one("application=$1 AND app_id=$2", self._application, app_id)

    async def _one(self, where: str, *about: Any) -> dict[str, Any] | None:
        async with self._pool.acquire() as connection:
            row = await connection.fetchrow(f"SELECT {_COLUMNS} FROM {self._apps} WHERE {where}", *about)
        return dict(row) if row else None

    async def in_projects(self, project_refs: list[str]) -> list[dict[str, Any]]:
        return await self._many("application=$1 AND project_ref=ANY($2::text[]) AND ended_at IS NULL ORDER BY project_ref, endpoint",
                                self._application, project_refs)

    async def of_account(self, lender: str, connector_id: str) -> list[dict[str, Any]]:
        return await self._many("application=$1 AND lender_subject=$2 AND connector_id=$3 AND ended_at IS NULL",
                                self._application, lender, connector_id)

    async def _many(self, where: str, *about: Any) -> list[dict[str, Any]]:
        async with self._pool.acquire() as connection:
            return [dict(row) for row in await connection.fetch(f"SELECT {_COLUMNS} FROM {self._apps} WHERE {where}", *about)]

    async def end(self, app_id: str, *, by: str, reason: str) -> bool:
        async with self._pool.acquire() as connection:
            return await connection.fetchval(
                f"""UPDATE {self._apps} SET ended_at=NOW(), ended_by=$3, end_reason=$4
                    WHERE application=$1 AND app_id=$2 AND ended_at IS NULL RETURNING TRUE""",
                self._application, app_id, by, reason) is True

    async def accounts(self, app_id: str) -> list[dict[str, Any]]:
        async with self._pool.acquire() as connection:
            return [dict(row) for row in await connection.fetch(
                f"SELECT member_subject, connector_id, secret_ref, withdrawn FROM {self._accounts} WHERE app_id=$1", app_id)]

    async def kept(self, app_id: str, member: str, connector_id: str, secret_ref: str) -> None:
        async with self._pool.acquire() as connection:
            await connection.execute(
                f"""INSERT INTO {self._accounts} (app_id, member_subject, connector_id, secret_ref) VALUES ($1,$2,$3,$4)
                    ON CONFLICT (app_id, member_subject, secret_ref) DO NOTHING""", app_id, member, connector_id, secret_ref)

    async def gone(self, member: str, secret_ref: str) -> None:
        async with self._pool.acquire() as connection:
            await connection.execute(f"DELETE FROM {self._accounts} WHERE member_subject=$1 AND secret_ref=$2", member, secret_ref)

    async def asked_long_ago(self, app_id: str, member: str, secret_ref: str) -> bool:
        async with self._pool.acquire() as connection:
            fresh = await connection.fetchval(
                f"""SELECT asked_at > NOW() - make_interval(secs => $4) FROM {self._accounts}
                    WHERE app_id=$1 AND member_subject=$2 AND secret_ref=$3""", app_id, member, secret_ref, float(ASK_AGAIN))
        return fresh is not True

    async def asked(self, app_id: str, member: str, connector_id: str, secret_ref: str) -> None:
        async with self._pool.acquire() as connection:
            await connection.execute(
                f"""INSERT INTO {self._accounts} (app_id, member_subject, connector_id, secret_ref, asked_at) VALUES ($1,$2,$3,$4,NOW())
                    ON CONFLICT (app_id, member_subject, secret_ref) DO UPDATE SET asked_at=NOW()""", app_id, member, connector_id, secret_ref)

    async def was_withdrawn(self, app_id: str, member: str, secret_ref: str, done: bool) -> None:
        async with self._pool.acquire() as connection:
            await connection.execute(f"UPDATE {self._accounts} SET withdrawn=$4 WHERE app_id=$1 AND member_subject=$2 AND secret_ref=$3",
                                     app_id, member, secret_ref, done)


class LentApps:
    """What people do with apps, and what an account made with one gets.

    ``accounts`` are people's accounts read past ``LentSecrets``: an app's owner has theirs with its secret in it.
    ``role(project_ref, person, service, member=…)`` asks the application and raises when it doesn't answer.
    ``withdraw(member, connector, credential)`` ends an access at the service, and says whether it did.
    """

    def __init__(self, *, store: PostgresLentApps, accounts: Any, role: Callable[..., Awaitable[bool]],
                 withdraw: Callable[..., Awaitable[bool]], address: Callable[[str], str]) -> None:
        self._store, self._accounts, self._role, self._withdraw, self._address = store, accounts, role, withdraw, address

    async def _app_of(self, lender: str, connector_id: str) -> tuple[Any, dict[str, Any]] | None:
        """The owner's account with their own app in it as it is now, or None when there is no such app any more.

        A sign-in that can't be read isn't one that is gone: the store answers both with nothing, and while its owner connects
        again the old one is away for a moment. Then it is a no for now, and ends nothing."""
        try:
            connector = await self._accounts.get(owner_subject=lender, connector_id=connector_id)
            credential = await self._accounts.resolve_credential(owner_subject=lender, connector_id=connector_id)
        except RemoteMCPConnectorNotFound:
            return None
        except RemoteMCPConnectorConflict as exc:
            if exc.reason in {"connector_credential_unavailable", "connector_address_unavailable"}:
                raise LentAppRefused(UNKNOWN, lender=True) from None
            raise
        kept = _read(credential.value) if credential.mode == AUTH_OAUTH else None
        if kept is None or not own_app(kept):
            return None
        return connector, kept

    async def _asked(self, app: Mapping[str, Any], person: str, *, member: bool) -> bool:
        try:
            return await self._role(app["project_ref"], person, app["endpoint"], member=member) is True
        except Exception as exc:  # noqa: BLE001 - no answer is a no for now, and ends nothing
            LOGGER.warning("[connection-hub.lent-apps] no answer about a role: %s", type(exc).__name__)
            raise LentAppRefused(UNKNOWN) from None

    async def lend(self, *, owner: str, project_ref: str, connector_id: str) -> dict[str, Any]:
        found = await self._app_of(owner, connector_id)
        if found is None:
            raise LentAppRefused("oauth_app_not_yours")
        connector, kept = found
        if holds_a_key(connector.endpoint):   # every member is told the address
            raise LentAppRefused("oauth_app_address_is_private")
        about = {"project_ref": project_ref, "endpoint": connector.endpoint}
        if not await self._asked(about, owner, member=False):
            raise LentAppRefused("project_account_owner_or_admin_required")
        await self._store.open(**about, lender=owner, connector_id=connector.connector_id, client_id=kept["client_id"])
        return {"ok": True, "lent": True}

    async def take_back(self, *, person: str, project_ref: str, endpoint: str) -> dict[str, Any]:
        """Its lender at any time, also when the application is away. Anybody else must be owner or admin."""
        app = next((one for one in await self._store.in_projects([project_ref])
                    if endpoint in (one["endpoint"], self._address(one["endpoint"]))), None)
        if app is None:
            raise LentAppRefused("oauth_app_not_lent")
        own = app["lender_subject"] == person
        if not own and not await self._asked(app, person, member=False):
            raise LentAppRefused("project_account_owner_or_admin_required")
        await self._end(app, by=person, reason=END_LENDER if own else END_ADMIN)
        return {"ok": True, "ended": True}

    async def end_of_account(self, owner: str, connector_id: str) -> None:
        """Before an app's owner removes the account it stands with."""
        for app in await self._store.of_account(owner, connector_id):
            await self._end(app, by=owner, reason=END_LENDER)

    async def _end(self, app: Mapping[str, Any], *, by: str, reason: str) -> None:
        """No call goes from the moment it ends. What members were given at the service is withdrawn with the secret read before."""
        held = []
        for account in await self._store.accounts(app["app_id"]):
            try:
                connector = await self._accounts.get(owner_subject=account["member_subject"], connector_id=account["connector_id"])
                if connector.credential_ref != account["secret_ref"]:
                    continue   # connected in another way since
                kept = _read((await self._accounts.resolve_credential(
                    owner_subject=account["member_subject"], connector_id=account["connector_id"])).value)
                held.append((account, connector, await self._filled(app, kept or {})))
            except Exception as exc:  # noqa: BLE001 - one that can't be read stops nothing
                LOGGER.warning("[connection-hub.lent-apps] an access can't be withdrawn: %s", type(exc).__name__)
        if not await self._store.end(app["app_id"], by=by, reason=reason):
            return

        async def one(account: Mapping[str, Any], connector: Any, kept: Mapping[str, Any]) -> None:
            try:
                async with asyncio.timeout(WITHDRAW_SECONDS):
                    done = await self._withdraw(account["member_subject"], connector, json.dumps(kept)) is True
            except Exception as exc:  # noqa: BLE001 - the service's own matter; its member is told
                LOGGER.warning("[connection-hub.lent-apps] an access wasn't withdrawn: %s", type(exc).__name__)
                done = False
            await self._store.was_withdrawn(app["app_id"], account["member_subject"], account["secret_ref"], done)
        await asyncio.gather(*(one(*about) for about in held))

    async def for_sign_in(self, *, member: str, project_ref: str, endpoint: str) -> dict[str, Any]:
        """What a member's sign-in starts with. It stays in this process: no answer to a page carries it."""
        app = await self._store.at(project_ref, endpoint)
        if app is None or not await self._asked(app, member, member=True):   # the same words: a stranger learns nothing
            raise LentAppRefused("oauth_app_not_lent")
        _connector, kept = await self._now(app)
        hosts = [_host(kept[one]) for one in ("token_endpoint", "revocation_endpoint") if kept.get(one)]
        return {"client_id": kept["client_id"], "client_secret": kept["client_secret"], "client_loan": app["app_id"],
                "token_endpoint_auth_method": kept["token_endpoint_auth_method"],
                # its owner agreed to these for the secret; a member is never asked where it goes
                "confirmed_secret_hosts": hosts, "agreed_sign_in_origins": list(kept.get("agreed_sign_in_origins") or ()),
                "return_address": kept_return(kept) or ""}   # the one its owner gave the service, or "" for the full one

    async def _now(self, app: Mapping[str, Any]) -> tuple[Any, dict[str, Any]]:
        """The app as its owner has it now. Without them as owner or admin, or with another app in its place, the loan ends."""
        if app["ended_at"] is not None:
            raise LentAppRefused(ENDED)
        if not await self._asked(app, app["lender_subject"], member=False):
            await self._end(app, by=app["lender_subject"], reason=END_ROLE)
            raise LentAppRefused(ENDED)
        found = await self._app_of(app["lender_subject"], app["connector_id"])
        if found is None or not _same_app(app, *found):
            await self._store.end(app["app_id"], by=app["lender_subject"], reason=END_OTHER_APP)
            raise LentAppRefused(ENDED)
        return found

    async def _filled(self, app: Mapping[str, Any], kept: Mapping[str, Any]) -> dict[str, Any]:
        """A member's sign-in with the secret in it: only for the app it was made with, and only where its owner sends it."""
        found = await self._app_of(app["lender_subject"], app["connector_id"])
        if found is None or not _same_app(app, *found) or kept.get("client_id") != found[1]["client_id"] \
                or kept.get("endpoint", app["endpoint"]) != app["endpoint"] \
                or any((kept.get(one) or "") != (found[1].get(one) or "") for one in ("token_endpoint", "revocation_endpoint")):
            raise LentAppRefused(ENDED)
        return {**kept, "client_secret": found[1]["client_secret"],
                "token_endpoint_auth_method": found[1]["token_endpoint_auth_method"]}

    async def fill(self, *, member: str, secret_ref: str, kept: Mapping[str, Any], now: float) -> dict[str, Any]:
        app = await self._store.read(str(kept["client_loan"]))
        if app is None or app["ended_at"] is not None:
            raise LentAppRefused(ENDED)
        account = _ACCOUNT.fullmatch(secret_ref)
        renews = 0 < int(kept.get("expires_at") or 0) <= now + LEEWAY
        if not account or renews or await self._store.asked_long_ago(app["app_id"], member, secret_ref):
            await self._now(app)
            if not await self._asked(app, member, member=True):
                raise LentAppRefused(ENDED)
            if account:
                await self._store.asked(app["app_id"], member, account[1], secret_ref)
        return await self._filled(app, kept)

    async def note(self, *, member: str, secret_ref: str, kept: Mapping[str, Any]) -> None:
        """Before anything with a lent app is written down. A sign-in that has only begun ends here when the service named
        another address, whole and not only its host, than the one its owner sends the secret to: no browser went anywhere yet.

        An account's sign-in is always written: the service may have ended the one before already. Its line starts as one
        nobody was asked about yet, so whoever reads it first is asked about; without a line it is the same."""
        if account := _ACCOUNT.fullmatch(secret_ref):
            try:
                await self._store.kept(str(kept["client_loan"]), member, account[1], secret_ref)
            except Exception as exc:  # noqa: BLE001 - its first use writes the line
                LOGGER.warning("[connection-hub.lent-apps] an account's line isn't there yet: %s", type(exc).__name__)
            return
        app = await self._store.read(str(kept["client_loan"]))
        if app is None or app["ended_at"] is not None:
            raise LentAppRefused(ENDED)
        await self._filled(app, kept)

    async def forget(self, *, member: str, secret_ref: str) -> None:
        if _ACCOUNT.fullmatch(secret_ref):
            await self._store.gone(member, secret_ref)

    async def shown(self, person: str, project_refs: list[str]) -> list[dict[str, Any]]:
        """For a page: which services have an app in the projects it names, and whether it is one's own. Never whose it is, and
        no ID. Only where the person is a member now; while nobody can say, nothing."""
        try:
            found = await self._store.in_projects(sorted(set(project_refs)))
        except Exception as exc:  # noqa: BLE001 - the list of accounts doesn't wait for this
            LOGGER.warning("[connection-hub.lent-apps] what is lent can't be read: %s", type(exc).__name__)
            return []

        async def there(app: Mapping[str, Any]) -> bool:
            try:
                return await self._asked(app, person, member=True)
            except LentAppRefused:
                return False
        member = await asyncio.gather(*map(there, found))
        return [{"project_ref": app["project_ref"], "endpoint": self._address(app["endpoint"]), "mine": app["lender_subject"] == person,
                 **({"signs_in_at": hosts} if app["lender_subject"] != person and (hosts := await self._elsewhere(app)) else {})}
                for app, yes in zip(found, member) if yes]

    async def _elsewhere(self, app: Mapping[str, Any]) -> str:
        """The hosts of its sign-in that aren't the service's own, as its owner agreed to them. A member isn't asked, so they read it."""
        try:
            found = await self._app_of(app["lender_subject"], app["connector_id"])
        except Exception as exc:  # noqa: BLE001 - only a line on a page is missing then
            LOGGER.warning("[connection-hub.lent-apps] where a sign-in goes can't be read: %s", type(exc).__name__)
            return ""
        agreed = [str(one).partition("://")[2] for one in (found[1].get("agreed_sign_in_origins") if found else None) or ()]
        return ", ".join(one for one in agreed if one and one != urlsplit(app["endpoint"]).netloc.lower())

    async def about(self, person: str, connector: Any) -> dict[str, Any]:
        """What the person's page needs to know of one of their accounts: that it has an app of their own, which they may
        lend, or that it was made with one that is no longer lent. Then also whether the service took its access back."""
        if connector.credential_mode != AUTH_OAUTH:
            return {}
        try:
            kept = _read((await self._accounts.resolve_credential(
                owner_subject=person, connector_id=connector.connector_id)).value) or {}
            if own_app(kept):
                return {"own_app": True, "return_address": kept_return(kept) or ""}
            if not kept.get("client_loan"):
                return {}
            app = await self._store.read(str(kept["client_loan"]))
            if app is not None and app["ended_at"] is None:
                try:
                    await self._filled(app, kept)
                except LentAppRefused as exc:   # lent still, but the service's sign-in has moved: connecting again helps
                    return {"app_ended": True} if exc.reason == ENDED else {"app_unavailable": True} if exc.lender else {}
                return {}
            withdrawn = any(one["withdrawn"] is True for one in await self._store.accounts(str(kept["client_loan"]))
                            if (one["member_subject"], one["secret_ref"]) == (person, connector.credential_ref))
            return {"app_ended": True, "access_withdrawn": withdrawn}
        except Exception as exc:  # noqa: BLE001 - the list of accounts doesn't wait for this
            LOGGER.warning("[connection-hub.lent-apps] nothing known of an account's app: %s", type(exc).__name__)
            return {}


class NothingKept:
    """In place of the store where a sign-in is given along: withdrawing one of an app that is no longer lent."""

    async def get(self, **_which: Any) -> None:
        return None


class LentSecrets:
    """The store of all sign-ins, with an app's secret filled in for whom it is lent, and never written down with them."""

    def __init__(self, inner: Any, apps: Callable[[], LentApps | None], clock: Callable[[], float]) -> None:
        self._inner, self._apps, self._clock = inner, apps, clock

    async def set(self, *, owner_subject: str, secret_ref: str, value: str) -> None:
        whole, kept = _lent(secret_ref, value)
        if kept is not None:
            apps = self._apps()
            if apps is None:
                raise LentAppRefused(UNKNOWN)
            await apps.note(member=owner_subject, secret_ref=secret_ref, kept=dict(kept))   # first: none goes unnoticed
            kept["client_secret"] = ""
            value = json.dumps(whole, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
        await self._inner.set(owner_subject=owner_subject, secret_ref=secret_ref, value=value)

    async def get(self, *, owner_subject: str, secret_ref: str) -> str | None:
        value = await self._inner.get(owner_subject=owner_subject, secret_ref=secret_ref)
        whole, kept = _lent(secret_ref, value)
        if kept is None:
            return value
        apps = self._apps()
        if apps is None:
            raise LentAppRefused(UNKNOWN)
        kept.update(await apps.fill(member=owner_subject, secret_ref=secret_ref, kept=dict(kept), now=self._clock()))
        return json.dumps(whole, ensure_ascii=True, sort_keys=True, separators=(",", ":"))

    async def delete(self, *, owner_subject: str, secret_ref: str) -> None:
        await self._inner.delete(owner_subject=owner_subject, secret_ref=secret_ref)
        apps = self._apps()
        if apps is not None:
            try:
                await apps.forget(member=owner_subject, secret_ref=secret_ref)
            except Exception as exc:  # noqa: BLE001 - the sign-in itself is gone; a line about none does no harm
                LOGGER.warning("[connection-hub.lent-apps] an account's line stays: %s", type(exc).__name__)


def own_app(kept: Mapping[str, Any]) -> bool:
    """An app that this person entered themselves, with a secret: not one we were given by registering, and none that is lent."""
    return kept.get("client_source") == PROVISIONED and bool(kept.get("client_secret")) and not kept.get("client_loan")


def kept_return(kept: Any, client: Any = None) -> str | None:
    """The address kept with the app in this sign-in, "" for one from before, None when there is no such app in it, or
    when the person enters another app now."""
    if not isinstance(kept, Mapping) or kept.get("client_source") != PROVISIONED:
        return None
    if isinstance(client, Mapping) and client and str(client.get("client_id") or "").strip() != kept.get("client_id"):
        return None
    return str(kept.get(KEPT_AS) or "")


def is_account(secret_ref: str) -> bool:
    """Whether this is an account's sign-in, by the name this server gave it."""
    return _ACCOUNT.fullmatch(secret_ref) is not None


def _host(address: str) -> str:
    """As the sign-in names it: with its port when that isn't the usual one."""
    parts = urlsplit(address)
    host = (parts.hostname or "").lower()
    host = f"[{host}]" if ":" in host else host
    return f"{host}:{parts.port}" if parts.port and parts.port != {"https": 443, "http": 80}.get(parts.scheme.lower()) else host


def _same_app(app: Mapping[str, Any], connector: Any, kept: Mapping[str, Any]) -> bool:
    return (kept["client_id"], connector.endpoint) == (app["client_id"], app["endpoint"])


def _read(value: Any) -> dict[str, Any] | None:
    try:
        found = json.loads(value or "")
    except (TypeError, ValueError):
        return None
    return found if isinstance(found, dict) else None


def _lent(secret_ref: str, value: Any) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """What is kept, and in it the part with a lent app: an account's sign-in itself, or one under way. Which of the two it is,
    or neither, says the name this server gave it, never the text."""
    account, begun = _ACCOUNT.fullmatch(secret_ref), _BEGUN.fullmatch(secret_ref)
    whole = _read(value) if (account or begun) and isinstance(value, str) and '"client_loan"' in value else None
    part = (whole or {}).get("transaction") if begun else whole
    return whole, part if isinstance(part, dict) and part.get("client_loan") else None


__all__ = ["ENDED", "LentAppRefused", "LentApps", "LentSecrets", "NothingKept", "PostgresLentApps", "UNKNOWN", "KEPT_AS", "is_account", "kept_return", "own_app"]
