# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Outside MCP servers a project may use: what the application's page and the person's own page ask for.

An owner or admin of a project lets it use a server they added for themselves, tool by tool; every agent of the project
can then call these tools. It goes the way of the accounts a project may use (``project_accounts``): a question kept for
the person's browser, their yes on a page of this app, the project told before it counts.

Off unless ``connections.project_servers.enabled`` is true, and it lends nothing while ``own_hosts`` is empty or the
project isn't among ``projects``. What a person takes back never asks for these settings.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any

from connection_hub.remote_mcp import DESCRIPTOR_DRIFTED, RemoteMCPConnectorNotFound
from connection_hub.remote_mcp.models import CONNECTOR_ACTIVE

from .project_account_loan import END_ADMIN, END_LENDER, ProjectAccountLoanError
from .project_account_use import ProjectAccountRefused
from .project_accounts import ProjectAccountsConfig
from .project_server_loan import PostgresProjectServerLoans, checked_tools, incarnation_of
from .project_server_use import ServerRule, sign_in_in

LOGGER = logging.getLogger("kdcube.connection_hub.project_servers")
PAGE_PARAMETER = "project_servers_question"
PROVIDER = "mcp_server"   # how a server is named where an account's provider stands
_TOOL = "tool:"


@dataclass(frozen=True)
class ProjectServersConfig:
    enabled: bool
    own_hosts: frozenset[str]
    projects: frozenset[str]   # the projects this counts for at all, by their exact names

    def counts_for(self, project_ref: str) -> bool:
        """``projects`` are those named for servers and for accounts: an agent's owner takes it out of both with one switch,
        and that switch is shown only where a project may use accounts."""
        return self.enabled and project_ref in self.projects

    @classmethod
    def read(cls, connections: Mapping[str, Any]) -> ProjectServersConfig:
        raw = connections.get("project_servers")
        raw = raw if isinstance(raw, Mapping) else {}
        listed = raw.get("own_hosts")
        hosts = [host.strip().lower().strip(".") for host in (listed if isinstance(listed, (list, tuple)) else ())
                 if isinstance(host, str)]
        named = raw.get("projects")
        projects = [one for one in (named if isinstance(named, (list, tuple)) else ()) if isinstance(one, str) and one]
        accounts = ProjectAccountsConfig.read(connections)
        return cls(raw.get("enabled") is True, frozenset(filter(None, hosts)), frozenset(filter(accounts.counts_for, projects)))


def questions_of(application: str) -> str:
    """The name the questions about servers are kept under: the page for accounts never finds one, nor this the other's."""
    return f"{application}#servers"


def strict_connections(connections: Mapping[str, Any]) -> dict[str, Any]:
    """The same settings with the outbound rule at its default: public addresses over ``https`` only, whatever they say."""
    remote = connections.get("remote_mcp")
    return {**connections, "remote_mcp": {**(remote if isinstance(remote, Mapping) else {}), "outbound": {}}}


class ProjectServers:
    """What people may do. ``owner`` is the signed-in person, from the session and never from the request."""

    def __init__(self, *, loans: PostgresProjectServerLoans, questions: Any, trace: Any, servers: Any, rule: ServerRule,
                 counts_for: Callable[[str], bool],
                 lender: Callable[..., Awaitable[dict[str, Any]]],
                 tell: Callable[[str, str, list[dict[str, Any]]], Awaitable[None]]) -> None:
        self._loans, self._questions, self._trace, self._servers = loans, questions, trace, servers
        self._rule, self._lender, self._tell, self._counts_for = rule, lender, tell, counts_for

    async def _role(self, project_ref: str, owner: str, *, for_page: bool = False) -> dict[str, Any]:
        """The person's role now; a refusal when they are no owner or admin."""
        try:
            role = await self._lender(project_ref, owner, for_page=for_page)
        except Exception as exc:  # noqa: BLE001 - no answer is a no
            LOGGER.warning("[connection-hub.project-servers] no answer about a role: %s", type(exc).__name__)
            raise ProjectAccountRefused("lender_role_unavailable", retryable=True) from None
        if not role["admin"]:
            raise ProjectAccountRefused("project_account_owner_or_admin_required")
        return role

    async def _may_allow(self, project_ref: str, owner: str, *, for_page: bool = False) -> dict[str, Any]:
        """Their role, in a project that may use servers here: nobody says yes for one that can't."""
        role = await self._role(project_ref, owner, for_page=for_page)
        if not self._counts_for(project_ref):
            raise ProjectAccountRefused("project_servers_off")
        return role

    async def read(self, *, owner: str, project_ref: str) -> dict[str, Any]:
        """The project's servers with their tools, for its owners and admins; ``offered`` says whether one can be added."""
        await self._role(project_ref, owner)
        return {"ok": True, "offered": self._counts_for(project_ref) and bool(self._rule.own_hosts), "loans": [
            await self._shown(loan, owner) for loan in await self._loans.open_in_project(project_ref)]}

    async def mine(self, *, owner: str) -> dict[str, Any]:
        """In which projects the person's own servers are used."""
        return {"ok": True, "loans": [
            {"loan_id": loan["loan_id"], "project_ref": loan["project_ref"], "connector_id": loan["connector_id"],
             "tools": sorted(loan["tools"])} for loan in await self._loans.open_of_lender(owner)]}

    async def for_agents_owner(self, *, project_ref: str) -> list[dict[str, Any]]:
        """What the project's agents may use, for a person who has one there: who allowed which server, which tools."""
        if not self._counts_for(project_ref):
            return []
        return [{"loan_id": shown["loan_id"], "name": shown["name"], "lender_subject": shown["lender_subject"],
                 "tools": sorted(shown["tools"]), "state": shown["state"]}
                for shown in [await self._shown(loan, "") for loan in await self._loans.open_in_project(project_ref)]
                if shown["tools"]]

    async def trace(self, *, owner: str, project_ref: str, loan_id: str) -> dict[str, Any]:
        loan = await self._loans.read(project_ref=project_ref, loan_id=loan_id)
        if loan is None or loan["lender_subject"] != owner:
            await self._role(project_ref, owner)
        rows = await self._trace.read(project_ref=project_ref, loan_id=loan_id)
        return {"ok": True, "uses": [{**row, "at": row["at"].isoformat()} for row in rows]}

    async def open(self, *, owner: str, session: str, project_ref: str, connector_id: Any, tools: Any) -> dict[str, Any]:
        """Keep the question for this person's browser. Nothing is allowed yet."""
        wanted = checked_tools(tools)
        if not wanted:
            raise ProjectAccountLoanError("project_server_tools_required")
        await self._may_allow(project_ref, owner)
        connector = await self._own(owner, connector_id, set(wanted.values()))
        if any(_tools_of(connector).get(name) != digest for name, digest in wanted.items()):
            raise ProjectAccountRefused("project_server_tool_changed")
        before = await self._lent_now(project_ref, owner, connector.connector_id)
        name = await self._questions.ask(project_ref=project_ref, owner_subject=owner, session=session, accounts=[{
            "provider_id": PROVIDER, "account_id": connector.connector_id, "incarnation": incarnation_of(connector),
            "rights": [f"{_TOOL}{digest}" for digest in wanted.values()],
            "expected_revision": before["revision"] if before else 0}])
        return {"ok": True, "question": name}

    async def _lent_now(self, project_ref: str, owner: str, connector_id: str) -> Mapping[str, Any] | None:
        return next((loan for loan in await self._loans.open_in_project(project_ref)
                     if (loan["lender_subject"], loan["connector_id"]) == (owner, connector_id)), None)

    async def _asked(self, owner: str, asked: Mapping[str, Any]) -> tuple[Any, dict[str, str], Mapping[str, Any]]:
        """The question's server as it is now, with the tools by name. A tool changed since then is a refusal."""
        if len(asked["accounts"]) != 1 or asked["accounts"][0]["provider_id"] != PROVIDER:
            raise ProjectAccountRefused("project_account_question_gone")
        row = asked["accounts"][0]
        digests = {right.removeprefix(_TOOL) for right in row["rights"]}
        connector = await self._own(owner, row["account_id"], digests)
        if incarnation_of(connector) != row["incarnation"]:
            raise ProjectAccountRefused("project_account_not_yours")
        return connector, {name: digest for name, digest in _tools_of(connector).items() if digest in digests}, row

    async def question(self, *, owner: str, session: str, name: str) -> dict[str, Any]:
        """What the page shows: the project's name from the application, the server and its tools from the person's own."""
        asked = await self._questions.read(name, owner_subject=owner, session=session)
        if asked is None:
            raise ProjectAccountRefused("project_account_question_gone")
        role = await self._may_allow(asked["project_ref"], owner, for_page=True)
        connector, tools, _row = await self._asked(owner, asked)
        before = await self._lent_now(asked["project_ref"], owner, connector.connector_id)
        allowed = before["tools_allowed"] if before else {}
        changed = {tool.name: _shown(tool.description) for tool in _offered(connector)
                   if tool.name in tools and allowed.get(tool.name, tools[tool.name]) != tools[tool.name]}
        return {"ok": True, "project_title": role["project_title"],
                "server": {"name": connector.label, "endpoint": connector.endpoint, "tools": sorted(tools), "changed": changed}}

    async def answer(self, *, owner: str, session: str, name: str, allow: bool) -> dict[str, Any]:
        """The one answer. A yes checks everything again."""
        asked = await self._questions.take(name, owner_subject=owner, session=session)
        if asked is None:
            raise ProjectAccountRefused("project_account_question_gone")
        project_ref = asked["project_ref"]
        if allow is not True:
            return {"ok": True, "allowed": False, "project_ref": project_ref}
        role = await self._may_allow(project_ref, owner)
        connector, tools, row = await self._asked(owner, asked)
        try:   # before it is saved: no server is used that the agents' owners were not told of
            await self._tell(project_ref, owner, [
                {"provider_id": PROVIDER, "name": connector.label, "rights": [f"{_TOOL}{tool}" for tool in sorted(tools)]}])
        except Exception as exc:  # noqa: BLE001 - not told is not allowed
            LOGGER.warning("[connection-hub.project-servers] the project was not told: %s", type(exc).__name__)
            raise ProjectAccountRefused("project_not_told", retryable=True) from None
        saved = await self._loans.allow(
            project_ref=project_ref, lender_subject=owner, connector_id=connector.connector_id,
            incarnation=row["incarnation"], lender_term=role["term"], tools=tools,
            expected_revision=row["expected_revision"])
        return {"ok": True, "allowed": True, "project_ref": project_ref, "loans": [saved["loan_id"]]}

    async def lower(self, *, owner: str, project_ref: str, loan_id: str, tools: Any) -> dict[str, Any]:
        """Set the tools within what the lender allowed, by name. For any owner or admin."""
        await self._role(project_ref, owner)
        loan = await self._loans.read(project_ref=project_ref, loan_id=loan_id)
        if loan is None:
            raise ProjectAccountRefused("project_account_loan_not_found")
        if not isinstance(tools, list) or any(not isinstance(name, str) for name in tools):
            raise ProjectAccountLoanError("project_server_tools_invalid")
        if not set(tools) <= set(loan["tools_allowed"]):
            raise ProjectAccountLoanError("lender_must_allow")
        saved = await self._loans.set_tools(
            project_ref=project_ref, loan_id=loan_id, tools={name: loan["tools_allowed"][name] for name in tools},
            changed_by=owner, expected_revision=loan["revision"])
        return {"ok": True, "loan": await self._shown(saved, owner)}

    async def end(self, *, owner: str, project_ref: str, loan_id: str) -> dict[str, Any]:
        """The lender ends it at any time, also when the application is away. Anybody else must be owner or admin."""
        loan = await self._loans.read(project_ref=project_ref, loan_id=loan_id)
        own = loan is not None and loan["lender_subject"] == owner
        if not own:
            await self._role(project_ref, owner)
        await self._loans.end(project_ref=project_ref, loan_id=loan_id, ended_by=owner,
                              reason=END_LENDER if own else END_ADMIN)
        return {"ok": True, "ended": True}

    async def _own(self, owner: str, connector_id: Any, digests: set[str]) -> Any:
        """The person's own server, one that may be lent, with every one of these tools as they looked at them."""
        try:
            connector = await self._servers.get(owner_subject=owner, connector_id=connector_id)
        except (RemoteMCPConnectorNotFound, ValueError):   # also an id that can't be one
            raise ProjectAccountRefused("project_account_not_yours") from None
        if connector.state != CONNECTOR_ACTIVE:
            raise ProjectAccountRefused("project_server_switched_off")
        try:
            credential = await self._servers.resolve_credential(owner_subject=owner, connector_id=connector.connector_id)
        except Exception as exc:  # noqa: BLE001 - its kind only
            LOGGER.warning("[connection-hub.project-servers] a sign-in can't be read: %s", type(exc).__name__)
            raise ProjectAccountRefused("lender_must_sign_in_again") from None
        self._rule.check(connector, credential)
        chosen = [tool for tool in _offered(connector) if tool.descriptor_digest in digests]
        if len(chosen) != len(digests):
            raise ProjectAccountRefused("project_server_tool_changed")
        if sign_in_in([[tool.name, tool.description, tool.input_schema, tool.output_schema] for tool in chosen], [credential]):
            raise ProjectAccountRefused("project_server_answer_holds_the_sign_in")
        return connector

    async def _shown(self, loan: Mapping[str, Any], viewer: str) -> dict[str, Any]:
        mine, connector = loan["lender_subject"] == viewer, None
        try:
            connector = await self._servers.get(owner_subject=loan["lender_subject"], connector_id=loan["connector_id"])
        except Exception as exc:  # noqa: BLE001 - the row stays, so that it can still be ended
            LOGGER.warning("[connection-hub.project-servers] a server can't be read: %s", type(exc).__name__)
        same = connector is not None and incarnation_of(connector) == loan["incarnation"]
        offered = _tools_of(connector) if same else {}
        refused = same and loan.get("sign_in_refused_at") is not None   # by the server itself, when an agent last asked it
        return {"loan_id": loan["loan_id"], "name": connector.label if connector is not None else "",
                "endpoint": connector.endpoint if connector is not None else "",
                "lender_subject": loan["lender_subject"], "mine": mine, "tools": loan["tools"],
                "tools_allowed": loan["tools_allowed"],
                "changed": sorted(name for name, digest in loan["tools"].items() if same and offered.get(name) != digest),
                "state": "active" if same and connector.state == CONNECTOR_ACTIVE and not refused else "sign_in_needed",
                "sign_in_refused": refused,
                "allow_again": connector is not None and not same and connector.state == CONNECTOR_ACTIVE,   # signed in anew
                **({"connector_id": loan["connector_id"]} if mine else {})}


def _tools_of(connector: Any) -> dict[str, str]:
    return {tool.name: tool.descriptor_digest for tool in _offered(connector)}


def _shown(words: str) -> str:
    """A server's own words on this app's page: what can't be seen is left out, so nothing in them reads as something else."""
    return "".join(one for one in words if one.isprintable() or one == "\n").strip()[:2000]


def _offered(connector: Any) -> tuple[Any, ...]:
    """What the server offered when it was last asked, also when its owner hasn't accepted that for their own agents yet."""
    return connector.pending_tools if connector.descriptor_state == DESCRIPTOR_DRIFTED else connector.tools


__all__ = ["PAGE_PARAMETER", "PROVIDER", "ProjectServers", "ProjectServersConfig", "questions_of", "strict_connections"]
