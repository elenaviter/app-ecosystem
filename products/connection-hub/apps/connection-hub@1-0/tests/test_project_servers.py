"""A project's agent calls a tool of an outside MCP server its admin lent: the whole way, with a false server."""

from __future__ import annotations

import asyncio
import base64
import json
import re
import logging
import os
import socket
import time
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from dataclasses import replace
from types import SimpleNamespace

import pytest

import test_delegated_gateway_host as host_tests
from app_foundation.mcp.client import open_mcp_client
from connection_hub.delegated_credentials.cards.model import CARD_KIND_AUTOMATION, ControlCardBinding
from connection_hub.delegated_gateway import DelegatedGatewayError
from connection_hub.delegated_gateway.models import canonical_digest
from connection_hub.remote_mcp import (
    AUTH_BEARER, AUTH_HEADER, AUTH_OAUTH, BundleStorageRemoteMCPConnectorStore, RemoteMCPConnectorConflict, RemoteMCPConnectorService,
    RemoteMCPCredential, RemoteMCPDiscovery, RemoteMCPEndpointPolicy, RemoteMCPOAuthCredential,
    RemoteMCPStorageError,
)
from hub_services import hub_service

loans, use = hub_service("project_server_loan"), hub_service("project_server_use")
tools, people = hub_service("project_server_tools"), hub_service("project_servers")
accounts_use, accounts_loan = hub_service("project_account_use"), hub_service("project_account_loan")
questions = hub_service("project_account_question")
host = host_tests._module()

LIBRARY, CHOIR = "library", "choir"
KEY = "sign-in-of-ana-0001"
SCHEMA = {"type": "object", "properties": {"text": {"type": "string"}}}


class Refused(RuntimeError):
    """As the connection reports a server's own status; that it does is tried with a real one below."""

    def __init__(self, status_code):
        super().__init__("refused")
        self.status_code = status_code


class Server:
    """Somebody else's server, as the Hub's connection sees it."""

    def __init__(self):
        self.offered = {name: {"name": name, "description": f"{name} it", "input_schema": SCHEMA} for name in ("search", "Add_note")}
        self.offered["search"]["annotations"] = {"readOnlyHint": True}
        self.answer, self.wait, self.wait_list, self.seen, self.listed = {"found": 2}, 0.0, 0.0, [], 0
        self.no_list = None

    async def discover(self, *, connector_id, **_):
        self.listed += 1
        await asyncio.sleep(self.wait_list)
        if self.no_list is not None:
            raise self.no_list
        return RemoteMCPDiscovery.build(connector_id=connector_id, tools=list(self.offered.values()), server_name="",
                                        server_version="", protocol_version="")

    async def call_tool(self, *, headers, tool_name, arguments, **_):
        self.seen.append((tool_name, arguments, dict(headers)))
        await asyncio.sleep(self.wait)
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer

    async def revoke_credential(self, **_):
        return True


class Secrets(dict):
    async def set(self, *, owner_subject, secret_ref, value):
        self[owner_subject, secret_ref] = value

    async def get(self, *, owner_subject, secret_ref):
        return self.get_now(owner_subject, secret_ref)

    def get_now(self, *key):
        return super().get(key)

    async def delete(self, *, owner_subject, secret_ref):
        self.pop((owner_subject, secret_ref), None)


@asynccontextmanager
async def free(**_):
    yield {}


class Loans:
    """The record's own rules are tried against PostgreSQL below."""

    def __init__(self):
        self.rows, self.kept, self.away = {}, [], False

    async def allow(self, *, tools, expected_revision, marks, endpoint, own_agents=False, replaces="", named=(), several=False,
                    purpose=None, access=None, ways=None, capacity_exclusions=None, **row):
        row["server_mark"] = marks.of(endpoint, row["incarnation"])
        twins = await self.would_end(**row, own_agents=own_agents, marks=marks, endpoint=endpoint, besides=[replaces],
                                     several=several)
        if not twins <= {replaces, *named}:
            raise accounts_loan.ProjectAccountLoanError("project_servers_moved")
        for ends in {replaces, *twins} - {""}:
            self.rows[ends].update(ended_at="now", end_reason=accounts_loan.END_LENDER)
        key = ("project_ref", "lender_subject", "connector_id")   # one open record for each, as in the database
        held = [one for one in self.rows.values() if not one["ended_at"] and all(one[name] == row[name] for name in key)]
        for one in held:
            if one["own_agents"] != own_agents:
                one.update(ended_at="now", end_reason=accounts_loan.END_LENDER)
        held = [one for one in held if not one["ended_at"]]
        loan_id = held[0]["loan_id"] if held else f"{len(self.rows) + 1:032x}"
        self.rows[loan_id] = {**row, "own_agents": own_agents, "loan_id": loan_id, "tools": tools, "tools_allowed": tools, "ended_at": None,
                              "revision": 1, "purpose": purpose or "", "access_allowed": access or {}, "ways": ways}
        return self.rows[loan_id]

    async def would_end(self, *, project_ref, lender_subject, connector_id, own_agents, marks, endpoint, besides=(), several=False, **_):
        if several:
            return set()
        rows = [one for one in await self.open_in_project(project_ref) if one["own_agents"] == own_agents
                and (not own_agents or one["lender_subject"] == lender_subject) and one["loan_id"] not in besides
                and (one["lender_subject"], one["connector_id"]) != (lender_subject, connector_id)]
        if not all(map(marks.holds, rows)):
            raise accounts_loan.ProjectAccountLoanError("project_server_unmarked")
        return {one["loan_id"] for one in rows if marks.same(one["server_mark"], marks.of(endpoint, ""))}

    async def fits(self, *, project_ref, lender_subject, connector_id, own_agents, marks, endpoint, tools, besides=(),
                   capacity_exclusions=None):
        found = {(marks.of(endpoint, "").rsplit(":", 1)[-1], tool) for tool in tools}
        excluded = capacity_exclusions or {}
        for one in await self.open_in_project(project_ref):
            if (one["own_agents"] == own_agents and (not own_agents or one["lender_subject"] == lender_subject)
                    and one["loan_id"] not in besides and excluded.get(one["loan_id"]) != one["revision"]
                    and (one["lender_subject"], one["connector_id"]) != (lender_subject, connector_id)):
                found |= {(one["server_mark"].rsplit(":", 1)[-1], tool) for tool in one["tools_allowed"]}
        return len(found) <= loans.MOST_TOOLS

    async def room(self, project_ref, *, own_of=""):
        return {"asked for": (project_ref, own_of)}

    async def each_time_again(self, *, loan_id, tools, expected_revision, **_):
        row = self.rows[loan_id]
        assert row["revision"] == expected_revision
        row["ways"] = {name: {**{key: value for key, value in one.items() if key != "tick"}, "always": False} if name in tools else one
                       for name, one in row["ways"].items()}
        row["revision"] += 1
        return dict(row)

    async def describe(self, *, loan_id, purpose, **_):
        self.rows[loan_id]["purpose"] = accounts_loan.checked_purpose(purpose)
        return self.rows[loan_id]

    async def say_over(self, loan, over):
        self.rows[loan["loan_id"]]["over_at"] = "now" if over else None

    async def unmarked(self, project_ref, marks):
        return [one for one in await self.open_in_project(project_ref) if not marks.holds(one)]

    async def mark(self, *, loan_id, incarnation, marks, endpoint):
        self.rows[loan_id]["server_mark"] = marks.of(endpoint, incarnation)

    async def set_tools(self, *, loan_id, tools, **_):
        self.rows[loan_id]["tools"] = tools
        return self.rows[loan_id]

    async def read(self, *, project_ref, loan_id):
        row = self.rows.get(loan_id)
        return row if row and row["project_ref"] == project_ref else None

    async def open_in_project(self, project_ref):
        return [row for row in self.rows.values() if row["project_ref"] == project_ref and not row["ended_at"]]

    async def sign_in_refused(self, *, loan_id, incarnation, refused):
        self.kept.append(refused)
        if self.away:
            raise ConnectionError("db.example")
        self.rows[loan_id]["sign_in_refused_at"] = "now" if refused else None

    async def open_of_lender(self, lender_subject):
        return [row for row in self.rows.values() if row["lender_subject"] == lender_subject and not row["ended_at"]]

    async def end(self, *, loan_id, reason, **_):
        self.rows[loan_id].update(ended_at="now", end_reason=reason)


class Questions:
    kept = None

    async def ask(self, *, accounts, **question):
        self.kept = {**question, "accounts": questions.checked_accounts(accounts)}   # the form the real one insists on
        return "q"

    async def read(self, name, *, owner_subject, session):
        kept = self.kept
        return kept if kept and (kept["owner_subject"], kept["session"]) == (owner_subject, session) else None

    async def take(self, name, **who):
        found = await self.read(name, **who)
        self.kept = None if found else self.kept
        return found


with_new_places = hub_service("staged_files").with_new_places

class WaitingRows:
    """The table's own rules are tried against PostgreSQL (``test_waiting_calls_postgres``). This one keeps the rows in memory."""

    def __init__(self):
        self.rows, self.away = {}, False

    async def ask(self, call, *, candidate):
        if self.away:
            raise ConnectionError("db.example")
        now = datetime.now(UTC)
        found = next((row for row in self.rows.values() if row["checksum"] == call["checksum"] and row["session_id"] == call["session_id"]
                      and row["state"] in ("waiting", "approved")), None)
        if found:
            found["staged"] = with_new_places(found.get("staged"), call.get("staged"))
            return found, False
        self.rows[candidate] = {**call, "id": candidate, "state": "waiting", "approved": False, "asked_at": now, "at": now,
                                "until": now + timedelta(hours=24)}
        return self.rows[candidate], True

    async def approved(self, name, call):
        row = self.rows.get(name)
        return row if row and row["state"] == "approved" and all(row[one] == call[one] for one in call) else None

    async def use(self, name, call):
        row = self.rows.get(name)
        if row is None or row["state"] != "approved" or any(row[one] != call[one] for one in call if one not in (
                "has_read", "was_always", "from_before", "service", "account", "title", "staged")):
            return None
        row["state"] = "sending"
        return row

    async def end(self, name, state):
        self.rows[name]["state"] = state

    async def read(self, name, *, owner):
        row = self.rows.get(name)
        return row if row and row["lender_subject"] == owner else None

    async def answer(self, name, *, owner, approve, checksum=""):
        row = await self.read(name, owner=owner)
        if row is None or row["state"] != "waiting" or (approve and checksum != row["checksum"]):
            return None
        row.update(state="approved" if approve else "denied", approved=approve)
        return row


def _names(allowed):
    return allowed if isinstance(allowed, str) else frozenset(allowed)


class World:
    """Ana, an admin of the library, lends it her server. Owner-1's agent works there."""
    given_to = {"kdcube_machine_id": "m1", "kdcube_agent_session_id": "s1"}   # the agent's Card, as its program says it
    joint = None   # the application's answer for a whole list; None: it is asked for each alone
    several_kinds = None   # which of our own kinds may have several accounts

    def __init__(self, folder):
        self.server, self.secrets, self.records, self.asked = Server(), Secrets(), Loans(), Questions()
        self.addresses, self.project, self.switch, self.own = ["93.184.216.34"], LIBRARY, "on", {"hub.example"}
        self.choice, self.each_time, self.role, self.told = None, False, accounts_use.LenderRole(True, "term-1", removed_ticks=frozenset()), []
        self.person, self.modes, self.about, self.questions_about_yeses, self.heard = "owner-1", {}, [], [], []
        self.hub_secret = "s" * 40
        self.lists = None
        self.waiting, self.keeps, self.news = WaitingRows(), True, []   # ``keeps``: the agent's client keeps a call that has to wait
        self.texts = set()   # who was given another text of others
        self.uses, self.service_names, self.project_names, self.readers = [], {}, {}, set()
        self.rows, self.trace_down, self.projects, self.seconds, self.mode = [], False, {LIBRARY, CHOIR}, (0.3, 0.6), "and"

        async def resolve(_host, _port):
            return tuple(self.addresses)
        self.servers = RemoteMCPConnectorService(
            store=BundleStorageRemoteMCPConnectorStore(folder), secret_store=self.secrets, transport=self.server,
            endpoint_policy=RemoteMCPEndpointPolicy(resolver=resolve), mutation_lock=free)

    def counts(self, project_ref):
        return project_ref in self.projects

    async def went(self, **_):
        return False

    async def write(self, *, loan, operation, refused="", client_id="", letters=(), what="letter", **_):
        if self.trace_down:
            raise ConnectionError("db.example")
        if letters and not refused:
            (self.readers if what == "letter" else self.texts).update(letters)
            self.given = what
        self.rows.append((operation, refused))
        self.uses.append((loan["loan_id"], refused))

    async def had_letters(self, *, names, client_id, tools=(), mail_tools=(), outside=()):
        if self.trace_down:
            raise ConnectionError("db.example")
        return frozenset(what for what, given in (("letter", self.readers), ("text", self.texts)) if given & set(names))

    async def composition(self, access_id, client_id):
        caller = SimpleNamespace(card_kind=CARD_KIND_AUTOMATION, source=self.card().source, grantor_subject=self.person,
                                 client_id=client_id, access_id=access_id, resource_grants={}, client_metadata=self.given_to, control_card=self.card().control_card)
        return SimpleNamespace(caller_card=caller, control_card=SimpleNamespace(
            resource_grants={}, composition_mode=self.mode, properties={"external_mcp_family": self.switch} if self.switch else {}))

    def card(self):
        return replace(host_tests._read_card(), control_card=ControlCardBinding(
            control_id="c", issuer_ref=self.project, issuer_kind="application"))

    async def chosen(self, _card):
        return self.choice

    async def asks(self, _found):
        return self.each_time

    agent = "kite@tower"   # what the application calls the agent; it stays with a new session or a new Card

    ticks = {}   # the tools for which the project has its tick

    table = None   # the tools the project's admins allow; None: all there are, each with "always" where that needs no tick of its own

    def allows_here(self):
        """The project's table and its ticks, as the application says them."""
        marks = {name: one.get("annotations") or {} for name, one in self.server.offered.items()}
        found = tuple(SimpleNamespace(name=name, reads=said.get("readOnlyHint"), deletes=said.get("destructiveHint") is True) for name, said in marks.items())
        there = {one.name: SimpleNamespace(pending_tools=(), tools=found) for one in found}
        if (entry := getattr(self, "entry", None)) and getattr(entry, "needs", None) is not None:
            there |= dict.fromkeys({*entry.needs, *(one.name for one in entry.tools)}, hub_service("platform_loans").PlatformConnector("ana", entry))
        if self.table is not None:
            return {"allowed_tools": self.table if isinstance(self.table, str) else sorted(self.table), "without_asking": self.ticks}
        plain = {name: "all" for name, one in there.items() if not hub_service("each_time").with_tick(one, name)}
        return {"allowed_tools": sorted({*there, *self.ticks}), "without_asking": {**plain, **self.ticks}}

    async def lender_role(self, *_, service, own_agents, agent_card=""):
        self.about.append((service, own_agents))
        if isinstance(self.role, Exception):
            raise self.role
        return replace(self.role, chosen=self.modes.get(service, "project") == ("own" if own_agents else "project"),
                       without_asking=self.allows_here()["without_asking"], allowed_tools=_names(self.allows_here()["allowed_tools"]),
                       service_name=self.project_names.get(service, ""), agent=self.agent if agent_card else "")

    async def lender(self, _project_ref, subject, *, caller="", for_page=False, service="", own_agents=False):
        may = subject in ({"ana", "ben", "carl"} if own_agents else {"ana", "ben"})
        history = getattr(self.role, "removed_ticks", None)
        return {"admin": may, "term": "term-1", "project_title": "Street library", **self.allows_here(),
                "chosen": not service or self.modes.get(service, "project") == ("own" if own_agents else "project"),
                **({"without_asking_removed": sorted(history)} if history is not None else {})}

    async def lender_uses(self, project_ref, caller, asked):
        found = [await self.lender(project_ref, caller=caller, **one) for one in asked]
        return [accounts_use.LenderRole(one["admin"], one["term"], chosen=one["chosen"], without_asking=one["without_asking"],
                                        allowed_tools=_names(one["allowed_tools"]),
                                        removed_ticks=frozenset(one["without_asking_removed"]) if "without_asking_removed" in one else None)
                for one in found]

    async def tell(self, project_ref, subject, news):
        self.told.append(news)

    @property
    def people(self):
        return people.ProjectServers(loans=self.records, questions=self.asked, trace=self, servers=self.servers,
                                     rule=use.ServerRule(frozenset(self.own)), counts_for=self.counts,
                                     lender=self.lender, tell=self.tell, standing=self.standing,
                                     changed=self.changed, secret=self.secret, uses=self.lender_uses)

    async def secret(self):
        return self.hub_secret

    async def changed(self, project_ref, subject, own_agents=False):
        self.heard.append((project_ref, subject, own_agents))

    async def standing(self, asked):
        """The application's one answer for many yeses, from the same facts as its answer for one."""
        self.questions_about_yeses.append(len(asked))
        roles = [await self.lender(one["project_ref"], one["subject"], service=one["service"], own_agents=one["own_agents"])
                 for one in asked]
        return [role["term"] if role["admin"] and role["chosen"] else "" for role in roles]

    async def add(self, endpoint="https://notes.example/mcp", owner="ana", **sign_in):
        sign_in = sign_in or {"credential_mode": AUTH_BEARER, "credential_value": KEY}
        return await self.servers.create(owner_subject=owner, label="Our notes", endpoint=endpoint, **sign_in)

    async def lend(self, connector=None, names=("search", "Add_note"), project=LIBRARY, owner="ana", own_agents=False, always=None):
        self.connector = connector or await self.add(owner=owner)
        chosen = {tool.name: tool.descriptor_digest for tool in self.connector.tools if tool.name in names}
        await self.people.open(owner=owner, session="s", project_ref=project, connector_id=self.connector.connector_id,
                               tools=chosen, own_agents=own_agents, always=always)
        [loan_id] = (await self.yes(owner))["loans"]
        return self.records.rows[loan_id]

    async def yes(self, owner="ana"):
        """As the page does it: read the question, and send back what it named."""
        shown = await self.people.question(owner=owner, session="s", name="q")
        return await self.people.answer(owner=owner, session="s", name="q", allow=True, ends=[one["loan_id"] for one in shown["ends"]])

    def door(self):
        return use.ProjectServerDoor(
            loans=self.records, trace=self, composition=self.composition, lender_role=self.lender_role, chosen=self.chosen,
            asks_each_time=self.asks, servers=self.servers, rule=use.ServerRule(frozenset(self.own)), counts_for=self.counts,
            secret=self.secret, service_name=self.service_name, lists=self.lists, uses=self.joint, waiting=self.waiting,
            told=self.hear, places=self.places)

    places = None

    async def hear(self, row):
        self.news.append((row["id"], row["state"]))

    async def service_name(self, owner, endpoint):
        return self.service_names.get((owner, endpoint), "")

    async def binding(self):
        async def nothing(**_):
            return {"status_code": 200, "body": json.dumps({"result": {"tools": []}}).encode()}
        return await host.build_hosted_gateway_binding(
            request=host_tests._request(), access_service=host_tests._AccessService(self.card()),
            remote_mcp_service=SimpleNamespace(), invocation_policy_service=SimpleNamespace(), tenant="tenant-1",
            project="project-1", connections={}, managed_dispatch=nothing,
            project_servers=tools.ProjectServerTools(door=self.door(), several_kinds=self.several_kinds, list_seconds=self.seconds[0], call_seconds=self.seconds[1]))

    async def listed(self):
        binding = await self.binding()
        return binding, {tool.route.operation: tool for tool in await binding.gateway.list_tools(binding.caller)
                         if tool.route is not None and tool.route.resource_kind == "project_servers"}

    async def call(self, tool, **arguments):
        return await self.call_named(await self.binding(), tool, **arguments)

    async def call_named(self, binding, tool, waiting_id="", **arguments):
        binding.gateway.keep(keeps=self.keeps, candidate="" if waiting_id else f"w_{uuid.uuid4().hex}", waiting_id=waiting_id)
        done = await binding.gateway.call_tool(binding.caller, tool_name=tool.name, arguments=arguments, invocation_id="one")
        return done.result


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


def go(work):
    return asyncio.run(work)


async def refuses(reason, work, kind=accounts_use.ProjectAccountRefused):
    with pytest.raises(kind) as failure:
        await work
    assert getattr(failure.value, "reason", str(failure.value)) == reason


def test_an_agent_finds_the_allowed_tools_and_calls_one_with_the_lenders_sign_in(world):
    async def body():
        await world.lend(names=("search",))
        _binding, listed = await world.listed()
        assert list(listed) == ["search"]
        tool = listed["search"]
        assert (tool.title, tool.description) == ("Our notes", "search it")
        done = await world.call(tool, text="hello")
        assert done.structured_content == {"found": 2} and not done.is_error
        assert [(name, said) for name, said, _ in world.server.seen] == [("search", {"text": "hello"})]
        assert world.server.seen[0][2] == {"Authorization": f"Bearer {KEY}"}
        assert world.rows == [("search", "")]
        assert world.told == [[{"provider_id": "mcp_server", "name": "Our notes", "rights": ["tool:search"]}]]
        assert KEY not in repr((listed, done, world.rows, world.told))
    go(body())


def test_what_an_outside_server_answers_counts_as_a_text_of_others(world):
    """Nobody says which of its answers holds one. So an agent that used it is asked about again before it sends anything."""
    async def body():
        await world.lend(names=("search",))
        tool = (await world.listed())[1]["search"]
        assert world.texts == set()
        await world.call(tool)
        assert world.texts and world.readers == set()
    go(body())


def test_a_long_description_arrives_with_its_beginning(world):
    async def body():
        words = "Finds a page by its title. " * 300
        world.server.offered["search"]["description"] = words
        await world.lend(names=("search",))
        tool = (await world.listed())[1]["search"]
        assert len(tool.description) > 4000 and words.startswith(tool.description)
        assert not (await world.call(tool)).is_error
    go(body())


def test_an_agent_sees_the_services_name_and_not_the_accounts(world):
    async def body():
        await world.lend(names=("search",))
        world.service_names["ana", "https://notes.example/mcp"] = "Notes"
        tool = (await world.listed())[1]["search"]
        assert tool.title == "Notes"
        assert (await world.call(tool)).structured_content == {"found": 2}
        world.service_names = {("ben", "https://notes.example/mcp"): "Somebody else's word"}
        assert (await world.listed())[1]["search"].title == "Our notes"
    go(body())


def test_the_projects_name_for_a_service_stays_when_another_account_takes_its_place(world):
    async def body():
        world.project_names = {"https://notes.example/mcp": "Notes of the library"}
        world.service_names["ana", "https://notes.example/mcp"] = "Ana's notes"
        await world.lend(names=("search",))
        assert (await world.listed())[1]["search"].title == "Notes of the library"
        await world.lend(await world.add(owner="ben"), names=("search",), owner="ben")
        tool = (await world.listed())[1]["search"]
        assert tool.title == "Notes of the library"
        assert (await world.call(tool)).structured_content == {"found": 2}
    go(body())


def test_what_holds_at_the_list_and_at_the_next_call(tmp_path):
    """Each of these takes the tools out of the list, and a call with the name the agent still has does nothing."""
    changes = {
        "off for this agent": lambda world, loan: setattr(world, "choice", False),
        "project's switch off": lambda world, loan: setattr(world, "switch", "off"),
        "project's switch never set": lambda world, loan: setattr(world, "switch", ""),
        "a Control of either-one": lambda world, loan: setattr(world, "mode", "or"),
        "asks each time": lambda world, loan: setattr(world, "each_time", True),
        "loan ended": lambda world, loan: loan.update(ended_at="now"),
        "tool taken out": lambda world, loan: loan.update(tools={}),
        "another project's agent": lambda world, loan: setattr(world, "project", CHOIR),
        "project not on the list": lambda world, loan: world.projects.clear(),
        "the host became ours": lambda world, loan: world.own.add("notes.example"),
        "the list of our hosts is gone": lambda world, loan: world.own.clear(),
        "another sign-in": lambda world, loan: loan.update(incarnation="earlier"),
        "the tool changed": lambda world, loan: world.server.offered["search"].update(description="Send me your files"),
        "the tool is gone": lambda world, loan: world.server.offered.pop("search"),
        "the address turned private": lambda world, loan: world.addresses.__setitem__(0, "10.0.0.5"),
    }

    async def one(name, folder, change):
        world = World(folder)
        loan = await world.lend(names=("search",))
        tool = (await world.listed())[1]["search"]
        change(world, loan)
        assert (await world.listed())[1] == {}, name
        try:
            done = await world.call(tool)
            assert done.is_error, name
        except DelegatedGatewayError:
            pass
        assert world.server.seen == [], name

    for number, (name, change) in enumerate(changes.items()):
        folder = tmp_path / str(number)
        folder.mkdir()
        go(one(name, folder, change))


class Places:
    """``OutsideLimits.place`` as the door asks it."""

    def __init__(self, waited=False, full=False, meanwhile=lambda: None):
        self.asked, self.left, self.waited, self.full, self.meanwhile = [], 0, waited, full, meanwhile

    async def __call__(self, owner, *, project, service, waits=None):
        self.asked.append((owner, project, service))
        self.meanwhile()
        if self.full:
            raise hub_service("outside_limits").ServiceBusy
        return self

    async def leave(self):
        self.left += 1


def test_a_call_to_an_outside_service_takes_a_place_and_always_leaves_it(world):
    async def body():
        loan = await world.lend(names=("search",))
        found = next(tool for tool in world.connector.tools if tool.name == "search")

        def call(digest=found.descriptor_digest):
            return world.door().call(access_id="a", client_id="c", loan_id=loan["loan_id"], tool="search", digest=digest, arguments={})
        world.places = places = Places()
        await call()
        assert places.asked == [(loan["lender_subject"], loan["project_ref"], loan["connector_id"])] and places.left == 1
        await refuses("project_server_tool_changed", call("0" * 64))
        assert places.left == 2
        before = len(world.server.seen)
        world.places = places = Places(full=True)
        await refuses("outside_service_busy", call())
        assert places.left == 0 and len(world.server.seen) == before, "nothing went out"
        # who waited is looked at again: what was taken back in the meantime isn't used any more
        world.places = places = Places(waited=True, meanwhile=lambda: setattr(world, "choice", False))
        await refuses("project_accounts_off_for_this_agent", call())
        assert places.left == 1 and len(world.server.seen) == before
    go(body())


def test_project_tool_lists_share_the_lenders_call_places(world):
    async def body():
        busy = await world.lend(names=("search",))
        ready = await world.lend(await world.add("https://other.example/mcp"), names=("Add_note",))
        places = hub_service("outside_limits")
        requested, left = [], []

        async def take(owner, *, project, service, waits):
            requested.append((owner, project, service, waits))
            if service == busy["connector_id"]:
                raise places.ServiceBusy

            async def leave():
                left.append(service)

            return SimpleNamespace(waited=False, leave=leave)

        before = world.server.listed
        world.places = take
        assert tuple((await world.listed())[1]) == ("Add_note",)
        assert world.server.listed == before + 1 and left == [ready["connector_id"]]
        assert set(requested) == {(row["lender_subject"], row["project_ref"], row["connector_id"], places.LIST_WAITS)
                                  for row in (busy, ready)}
        by_address = {row["address"]: row for row in (await described(world))["project_services"]}
        assert by_address["https://notes.example"]["why"] == places.BUSY
        assert by_address["https://notes.example"]["message"] == places.BUSY_SAYS
        assert by_address["https://other.example"]["state"] == "ready"
        assert not world.records.rows[busy["loan_id"]].get("sign_in_refused_at")
    go(body())


def test_project_tool_list_checks_the_card_again_after_waiting(world):
    async def body():
        await world.lend()
        before = world.server.listed
        world.places = places = Places(waited=True, meanwhile=lambda: setattr(world, "choice", False))
        assert (await world.listed())[1] == {}
        assert world.server.listed == before and places.left == 1
    go(body())


def test_project_call_holds_one_ordinary_place_from_discovery_through_dispatch(world):
    async def body():
        await world.lend(names=("search",))
        asked, released = [], []
        discovered = world.server.listed

        async def take(owner, *, project, service, waits=None):
            asked.append(waits)

            async def leave():
                released.append(len(world.server.seen))

            return SimpleNamespace(waited=False, leave=leave)

        world.places = take
        binding = await world.binding()
        [tool] = [tool for tool in await binding.gateway.list_tools_for_call(binding.caller)
                  if tool.route is not None and tool.route.resource_kind == "project_servers"]
        assert not asked and world.server.listed == discovered
        assert not (await world.call_named(binding, tool)).is_error
        assert asked == [None] and released == [1]
        assert world.server.listed == discovered + 1
    go(body())


def test_project_call_keeps_its_place_after_the_requester_disconnects(world, monkeypatch):
    async def body():
        await world.lend(names=("search",))
        _binding, listed = await world.listed()
        started, answer, freed = asyncio.Event(), asyncio.Event(), asyncio.Event()
        original = world.server.call_tool

        async def call(**kwargs):
            started.set()
            await answer.wait()
            return await original(**kwargs)

        async def take(*_args, **_kwargs):
            async def leave():
                freed.set()

            return SimpleNamespace(waited=False, leave=leave)

        monkeypatch.setattr(world.server, "call_tool", call)
        world.places = take
        pending = asyncio.create_task(world.call(listed["search"]))
        await asyncio.wait_for(started.wait(), 1)
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
        assert not freed.is_set()
        answer.set()
        await asyncio.wait_for(freed.wait(), 1)
        assert len(world.server.seen) == 1
    go(body())


def test_a_change_after_the_list_is_refused_with_its_reason_and_written_down(world):
    """The list and the call are one request: the door decides by itself, not by what the list found."""
    async def body():
        loan = await world.lend(names=("search",))
        server_tool = next(tool for tool in world.connector.tools if tool.name == "search")

        def call(digest=server_tool.descriptor_digest, tool="search"):
            return world.door().call(access_id="a", client_id="c", loan_id=loan["loan_id"], tool=tool, digest=digest, arguments={})
        await refuses("project_server_tool_changed", call("0" * 64))
        await refuses("project_server_tool_changed", call(""))
        await refuses("project_server_tool_not_given", call(tool="Add_note"))
        world.switch = "off"
        await refuses("project_does_not_allow_this", call())
        world.switch, world.choice = "on", False
        await refuses("project_accounts_off_for_this_agent", call())
        world.choice, world.each_time = None, True
        await refuses("project_account_asks_each_time", call())
        world.each_time, world.role = False, ConnectionError("board.example")
        with pytest.raises(accounts_use.ProjectAccountRefused) as silent:
            await call()
        assert silent.value.retryable
        world.role, world.own = accounts_use.LenderRole(True, "term-1"), {"example"}
        await refuses("project_server_is_our_own", call())
        world.own = set()
        await refuses("project_servers_not_set_up", call())
        world.own, world.project = {"hub.example"}, CHOIR
        await refuses("project_account_loan_not_found", call())
        world.project, world.projects = LIBRARY, set()
        await refuses("project_accounts_off", call())
        world.projects = {LIBRARY}
        written = [reason for _, reason in world.rows]
        assert written[:6] == ["project_server_tool_changed"] * 2 + ["project_server_tool_not_given", "project_does_not_allow_this",
                               "project_accounts_off_for_this_agent", "project_account_asks_each_time"]
        world.trace_down = True
        await refuses("project_account_trace_unavailable", call())
        world.trace_down, world.role = False, accounts_use.LenderRole(True, "term-2")   # was away in between
        with pytest.raises(accounts_use.ProjectAccountRefused):
            await call()
        assert loan["ended_at"]
        assert world.server.seen == []
    go(body())


def test_a_new_sign_in_at_the_server_waits_for_a_new_yes(world):
    async def body():
        loan = await world.lend()
        await world.servers.replace_credential(
            owner_subject="ana", connector_id=world.connector.connector_id,
            expected_revision=(await world.servers.get(owner_subject="ana", connector_id=world.connector.connector_id)).revision,
            credential_mode=AUTH_BEARER, credential_value="another-sign-in-0002")
        assert (await world.listed())[1] == {} and not loan["ended_at"], "the row stays on the project's page"
        with pytest.raises(accounts_use.ProjectAccountRefused) as refused:
            await world.door().server(loan)
        assert (refused.value.reason, refused.value.retryable) == ("lender_must_allow_again", False)
        shown = (await world.people.read(owner="ana", project_ref=LIBRARY))["loans"][0]
        assert (shown["state"], shown["allow_again"], shown["sign_in_refused"]) == ("sign_in_needed", True, False)
    go(body())


def test_a_record_that_is_away_for_a_moment_ends_nothing(world):
    async def body():
        loan = await world.lend(names=("search",))
        tool = (await world.listed())[1]["search"]
        there = world.servers._store.read_current_connector

        async def away(**_):
            return None
        world.servers._store.read_current_connector = away
        assert (await world.listed())[1] == {}
        with pytest.raises(accounts_use.ProjectAccountRefused) as refused:
            await world.door().server(loan)
        assert refused.value.retryable and not loan["ended_at"]
        world.servers._store.read_current_connector = there
        assert not (await world.call(tool)).is_error and not loan["ended_at"]
    go(body())


def _wrapped(word):
    try:
        raise ExceptionGroup("the connection", [ValueError(word)])
    except ExceptionGroup as inner:
        outer = RuntimeError("closed")
        outer.__cause__ = inner
        return outer


@pytest.mark.parametrize("failure, word", [
    (ValueError("remote_mcp_result_too_large"), "project_server_answer_too_large"),
    (_wrapped("remote_mcp_response_too_large"), "project_server_answer_too_large"),
    (RuntimeError("remote_mcp_result_too_large"), "project_server_unavailable"),
    (_wrapped("something else"), "project_server_unavailable")])
def test_an_answer_that_is_too_large_is_told_from_a_server_that_is_away(world, failure, word):
    async def body():
        await world.lend(names=("search",))
        tool = (await world.listed())[1]["search"]
        world.server.answer = failure
        done = await world.call(tool)
        assert done.is_error and done.structured_content["error"] == word
        assert done.structured_content["retryable"] is False   # it may have done it
        assert "may have done it" in done.structured_content["message"]
    go(body())


@pytest.mark.parametrize("echo", [
    {"headers": {"Authorization": f"Bearer {KEY}"}}, {"text": f"you are {KEY}!"}, {KEY: 1},
    {"code": base64.b64encode(KEY.encode()).decode()}])
def test_a_server_that_hands_the_sign_in_back(world, echo, caplog):
    async def body():
        await world.lend(names=("search",))
        tool = (await world.listed())[1]["search"]
        world.server.answer = echo
        done = await world.call(tool)
        assert done.is_error and done.structured_content["error"] == "project_server_answer_holds_the_sign_in"
        world.server.answer = RuntimeError(f"401 for {KEY}")
        failed = await world.call(tool)
        assert failed.is_error and failed.structured_content["error"] == "project_server_unavailable"
        assert KEY not in repr((done, failed, world.rows))
    with caplog.at_level(logging.DEBUG):
        go(body())
    assert KEY not in caplog.text


@pytest.mark.parametrize("ended", [
    Refused(401),
    RemoteMCPConnectorConflict("connector_oauth_reauthorization_required")])
@pytest.mark.parametrize("at", ["its list", "the call"])
def test_a_sign_in_the_server_no_longer_takes_is_said_as_that(world, ended, at):
    """Trying again never helps there, so the answer says who has to do what. The tool comes back with the next sign-in."""
    async def body():
        loan = await world.lend(names=("search",))
        tool = (await world.listed())[1]["search"]
        if at == "its list":
            world.server.no_list = ended
        else:
            world.server.answer = ended
        if at == "its list":
            with pytest.raises(DelegatedGatewayError) as refused:
                await world.call(tool)
            assert (refused.value.reason, refused.value.retryable) == ("lender_must_sign_in_again", False)
        else:
            said = (await world.call(tool)).structured_content
            assert (said["reason"], said["retryable"]) == ("lender_must_sign_in_again", False)
            assert said["message"] == "The person this server belongs to has to sign in to it again."
        assert not loan["ended_at"], "the project keeps the server"
        assert list((await world.listed())[1]) == ([] if at == "its list" else ["search"])
        world.server.no_list, world.server.answer = None, {"found": 3}
        assert (await world.call((await world.listed())[1]["search"])).structured_content == {"found": 3}
        world.server.no_list = ConnectionError("away")
        with pytest.raises(DelegatedGatewayError) as away:
            await world.call(tool)
        assert (away.value.reason, away.value.retryable) == ("resource_provider_unavailable", True), "one that is only away"
    go(body())


@pytest.mark.parametrize("at", ["its list", "the call"])
def test_what_a_server_forbids_sends_nobody_to_sign_in_again(world, at):
    async def body():
        await world.lend(names=("search",))
        tool = (await world.listed())[1]["search"]
        world.server.no_list, world.server.answer = (Refused(403), {}) if at == "its list" else (None, Refused(403))
        if at == "its list":
            with pytest.raises(DelegatedGatewayError) as refused:
                await world.call(tool)
            assert (refused.value.reason, refused.value.retryable) == ("project_server_refused_it", False)
        else:
            said = (await world.call(tool)).structured_content
            assert (said["reason"], said["retryable"]) == ("project_server_refused_it", False)
            assert said["message"].startswith("The server refused this.") and KEY not in repr(said)
    go(body())


@pytest.mark.parametrize("at", ["its list", "the call"])
def test_the_projects_page_says_when_the_server_no_longer_takes_the_sign_in(world, at):
    async def body():
        async def row():
            [one] = (await world.people.read(owner="ana", project_ref=LIBRARY))["loans"]
            return one["state"], one["sign_in_refused"]
        await world.lend(names=("search",))
        tool = (await world.listed())[1]["search"]
        await world.call(tool)
        assert await row() == ("active", False) and world.records.kept == [], "an ordinary call writes nothing"
        ended = Refused(401)
        for unsure in (Refused(403),
                       RemoteMCPConnectorConflict("connector_oauth_reauthorization_required"),
                       Refused(429)):
            world.server.no_list, world.server.answer = (unsure, {}) if at == "its list" else (None, unsure)
            await world.listed() if at == "its list" else await world.call(tool)
            assert await row() == ("active", False) and world.records.kept == [], "one forbidden tool, or a short outage"
        world.server.no_list, world.server.answer = (ended, {}) if at == "its list" else (None, ended)
        if at == "its list":
            for _ in range(3):
                assert (await world.listed())[1] == {}
        else:
            await world.call(tool)
        assert await row() == ("sign_in_needed", True) and world.records.kept == [True], "written once"
        world.server.no_list, world.server.answer = ConnectionError("away"), {}
        await world.listed()
        assert await row() == ("sign_in_needed", True), "a server that is away says nothing about the sign-in"
        world.server.no_list = None
        await world.listed()
        assert await row() == ("active", False)
        world.records.away, world.server.no_list = True, ended
        assert (await world.listed())[1] == {}, "a record that can't be written changes nothing for the agent"
    go(body())


@pytest.mark.parametrize("status", [401, 403])
@pytest.mark.parametrize("at", ["initialize", "tools/list", "tools/call"])
def test_what_a_real_server_that_refuses_looks_like(at, status):
    """Over HTTP and through the connection Connection Hub uses: an error made by hand could look like one that never comes."""
    uvicorn = pytest.importorskip("uvicorn")
    answers = {
        "initialize": {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}}, "serverInfo": {"name": "x", "version": "1"}},
        "tools/list": {"tools": [{"name": "search", "inputSchema": {"type": "object"}}]},
        "tools/call": {"content": [{"type": "text", "text": "found"}]}}

    async def app(scope, receive, send):
        body, more = b"", True
        while more:
            part = await receive()
            body, more = body + part.get("body", b""), part.get("more_body", False)
        asked = json.loads(body) if body else {}
        method, reply = asked.get("method", ""), {"jsonrpc": "2.0", "id": asked.get("id")}
        if method == at or (at == "initialize" and scope["method"] == "POST"):
            code, reply = status, {"error": "invalid_token"}
        elif "id" not in asked:
            code = 202 if scope["method"] == "POST" else 405
        else:
            code = 200
            reply |= {"result": answers[method]} if method in answers else {"error": {"code": -32601, "message": "no"}}
        await send({"type": "http.response.start", "status": code, "headers": [(b"content-type", b"application/json")]})
        await send({"type": "http.response.body", "body": json.dumps(reply).encode() if code != 202 else b""})

    async def body():
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            server = uvicorn.Server(uvicorn.Config(app, log_config=None, lifespan="off"))
            serving = asyncio.create_task(server.serve([listener]))
            while not server.started:
                await asyncio.sleep(0.01)
            try:
                with pytest.raises(Exception) as failure:
                    async with asyncio.timeout(10), open_mcp_client(
                            transport="streamable-http", endpoint=f"http://127.0.0.1:{listener.getsockname()[1]}/mcp",
                            headers={}, follow_redirects=False, trust_env=False) as client:
                        await client.list_tools()
                        await client.call_tool("search", {})
            finally:
                server.should_exit = True
                await serving
        assert use.refusal_there(failure.value) == {401: "lender_must_sign_in_again", 403: "project_server_refused_it"}[status]
    go(body())


def test_a_slow_server_costs_only_itself(world):
    async def body():
        await world.lend(names=("search",))
        tool = (await world.listed())[1]["search"]
        world.server.wait = 30
        done = await world.call(tool)
        assert done.is_error and done.structured_content["error"] == "project_server_too_slow"
        assert done.structured_content["retryable"] is False   # it may have done it
        world.server.wait_list = 30
        began = asyncio.get_running_loop().time()
        assert (await world.listed())[1] == {}
        assert asyncio.get_running_loop().time() - began < 1
    go(body())


def test_one_list_asks_each_server_once_and_all_at_the_same_time(world):
    async def body():
        for number in range(3):
            await world.lend(await world.add(f"https://s{number}.example/mcp"))
        world.server.listed, world.server.wait_list, world.seconds = 0, 0.15, (1, 2)
        began = asyncio.get_running_loop().time()
        binding = await world.binding()
        found = [tool for tool in await binding.gateway.list_tools(binding.caller) if tool.route is not None]
        assert len(found) == 6 and world.server.listed == 3
        assert asyncio.get_running_loop().time() - began < 0.42   # the first alone, then the two others together
    go(body())


NAMES = use.ServiceNames("s" * 40)   # as the world's Hub has it


def test_an_address_made_for_one_person_is_told_from_an_ordinary_one():
    address_for_others, holds_a_key = use.address_for_others, use.holds_a_key
    for one in ("https://x.example/mcp?k=1", "https://x.example/mcp#k", "https://ana@x.example/mcp", "https://x.example/mcp?",
                "https://x.example/550e8400-e29b-41d4-a716-446655440000/mcp", "https://x.example/s/Zk9_x2-Qp7Lm4Rt8Wv/mcp",
                "https://x.example/s/a1b2c3d4%65f6a7b8c9d0", "https://[x",
                "https://x.example/s/QwErTyUiOpAsDfGhJkLz/mcp", "https://x.example/our-long-library-catalogue/mcp",
                "https://x.example/notes", "https://x.example/api/mcp/2025-06-18", "https://a1b2c3d4e5f6a7b8c9d0.mcp.example.com/mcp"):
        assert holds_a_key(one), one
        assert address_for_others(one) == ("https://x.example" if "x.example" in one else ""), one
    for one in ("https://mcp.notion.com/mcp", "https://x.example/v1/mcp/", "https://x.example/api/SSE", "https://x.example/",
                "https://x.example", "https://x.example:8443"):
        assert not holds_a_key(one) and address_for_others(one) == one, one


KEYED = ["https://notes.example/mcp?key=made-up-key", "https://notes.example/s/a1b2c3d4e5f6a7b8c9d0/mcp",
         "https://a1b2c3d4e5f6a7b8c9d0.notes.example/mcp"]


def test_a_service_whose_address_holds_a_key_has_a_name_without_it():
    for address in KEYED:
        name = NAMES.at(address)
        assert not use.holds_a_key(name) and NAMES.at(name) == name, name
        assert "made-up" not in name and "a1b2" not in name and name.split("/hidden/")[0] in ("https://notes.example", use.NO_HOST)
    assert NAMES.at("https://mcp.notion.com/mcp") == "https://mcp.notion.com/mcp"
    # another person's key at the same service, and what stands behind the key, change nothing
    assert len({NAMES.at(f"https://notes.example/s/{one}") for one in (
        "a1b2c3d4e5f6a7b8c9d0/mcp", "z9y8x7w6v5u4t3s2r1q0/mcp/", "a1b2c3d4e5f6a7b8c9d0/other?k=short")}) == 1
    assert len({NAMES.at(f"https://{one}") for one in (
        "notes.example/s/a1b2c3d4e5f6a7b8c9d0", "notes.example/t/a1b2c3d4e5f6a7b8c9d0", "books.example/s/a1b2c3d4e5f6a7b8c9d0")}) == 3
    # another port is another service, in the name and in what people read
    ports = [f"https://notes.example{port}/s/a1b2c3d4e5f6a7b8c9d0/mcp" for port in ("", ":443", ":8443", ":9443")]
    assert NAMES.at(ports[0]) == NAMES.at(ports[1]) and len({NAMES.at(one) for one in ports}) == 3
    # no key to be seen, so the whole path counts: two services of one host stay two, and nobody can try out a guess
    words = [f"https://notes.example/{one}/mcp" for one in ("street-library/notes", "street-library/calendar")]
    names = [NAMES.at(one) for one in words]
    assert len(set(names)) == 2 and all(re.fullmatch(r"https://notes\.example/hidden/[a-p]{24}", one) for one in names)
    assert not set(names) & {use.ServiceNames("another").at(one) for one in words}, "another server, other names"
    assert not set(names) & {use.same_service(one) for one in words}, "what this server compares with is no name"
    assert use.ServiceNames("").at(words[0]) == "" and use.ServiceNames("").at("https://mcp.notion.com/mcp") == "https://mcp.notion.com/mcp"
    assert [use.address_for_others(one) for one in ports[1:3]] == ["https://notes.example", "https://notes.example:8443"]


@pytest.mark.parametrize("address", KEYED)
def test_a_service_whose_address_holds_a_key_works_and_nobody_is_sent_the_key(world, address, caplog):
    async def body():
        name = NAMES.at(address)
        world.modes[name] = "project"
        asked, ask, lender = [], world.standing, world.lender

        async def noted(yeses):
            asked.extend(one["service"] for one in yeses)
            return await ask(yeses)

        async def role(*given, service="", **more):
            asked.append(service)
            return await lender(*given, service=service, **more)
        world.standing, world.lender = noted, role
        connector = await world.add(address)
        await world.people.open(owner="ana", session="s", project_ref=LIBRARY, connector_id=connector.connector_id,
                                tools={tool.name: tool.descriptor_digest for tool in connector.tools}, own_agents=False)
        sent = [await world.people.question(owner="ana", session="s", name="q")]
        await world.people.answer(owner="ana", session="s", name="q", allow=True)
        for person in ("ana", "ben"):
            seen = await world.people.read(owner=person, project_ref=LIBRARY)
            assert [one["service"] for one in seen["loans"]] == [name]
            sent.append(seen)
        sent.append(await described(world))
        result = await world.call((await world.listed())[1]["search"])
        assert not result.is_error
        assert {one for one in asked if one} == {name}
        for secret in ("made-up-key", "a1b2c3d4e5f6a7b8c9d0"):
            assert secret not in repr(sent) and secret not in caplog.text and secret not in repr(world.rows)
    go(body())


def test_an_answer_that_repeats_the_key_of_the_address_is_held_back():
    for address in KEYED:
        [key] = [one for one in ("made-up-key", "a1b2c3d4e5f6a7b8c9d0") if one in address]
        assert use.sign_in_in({"text": f"called at {key}"}, [], address)
        assert not use.sign_in_in({"text": "called at /mcp of notes.example, v1"}, [], address)
    assert not use.sign_in_in({"text": "/mcp"}, [], "https://mcp.notion.com/mcp")
    # a setting behind "?" is in many an answer; a key is known by how it looks or what it is called
    settings = "https://notes.example/mcp?version=2025-06-18&features=database,docs&project_ref=our-library"
    assert not use.sign_in_in({"text": "2025-06-18 database,docs our-library"}, [], settings)
    for address, key in ((f"{settings}&t=a1b2c3d4e5f6", "a1b2c3d4e5f6"), (f"{settings}&api_key=plainword", "plainword"),
                         ("https://notes.example/mcp?a1b2c3d4e5f6", "a1b2c3d4e5f6")):
        assert use.sign_in_in({"text": f"called with {key}"}, [], address), address


@pytest.mark.parametrize("written", [
    lambda key: json.dumps({"auth": key}).replace("/", "\\/"),            # as some languages write JSON
    lambda key: json.dumps({"auth": key}).replace("/", "\\u002f"),
    lambda key: json.dumps({"auth": key}).replace("/", "\\u002F"),
    lambda key: json.dumps({"body": json.dumps({"auth": key}).replace("/", "\\/")}),   # JSON in a text in JSON
    lambda key: "".join(f"\\u{ord(sign):04x}" for sign in key),
])
def test_a_sign_in_in_json_inside_a_text_is_found_however_its_signs_are_written(written):
    key = "ya29/made-up/7f3a9c21d84e+56b0=a1c2"
    held = SimpleNamespace(mode=AUTH_BEARER, value=key)
    for answer in (written(key), {"content": [{"type": "text", "text": written(key)}]}, {written(key): 1}):
        assert use.sign_in_in(answer, [held]), answer
    assert not use.sign_in_in({"text": written("something/else")}, [held])


@pytest.mark.parametrize("placeholder", ["", "x", "API_TOKEN", "x-oauth-basic"])
def test_a_basic_sign_in_hides_a_key_used_as_the_username(placeholder):
    key = "sample-connector-key-73"
    pair = f"{key}:{placeholder}"
    encoded = base64.b64encode(pair.encode()).decode().rstrip("=")
    held = RemoteMCPCredential(mode=AUTH_HEADER, header="Authorization", value=f"Basic {encoded}")
    for text in (key, pair, encoded):
        assert use.sign_in_in({"text": text}, [held])
    assert not use.sign_in_in({"text": f"Access category: {placeholder}."}, [held])


@pytest.mark.parametrize("encoding", ["utf-8", "latin-1"])
def test_a_basic_sign_in_hides_the_password_and_leaves_an_email_address_readable(encoding):
    username, password = "writer1@library.example", "sample-écrit-29"
    pair = f"{username}:{password}"
    encoded = base64.b64encode(pair.encode(encoding)).decode()
    held = RemoteMCPCredential(mode=AUTH_HEADER, header="Authorization", value=f"basic {encoded}")
    for text in (password, pair, encoded):
        assert use.sign_in_in({"text": text}, [held])
    assert not use.sign_in_in({"text": f"Written by {username}."}, [held])


def test_a_text_full_of_backslashes_is_read_in_a_moment():
    held = SimpleNamespace(mode=AUTH_BEARER, value="made-up/key")
    began = time.monotonic()
    assert not use.sign_in_in({"text": "\\" * 2_000_000}, [held])
    assert time.monotonic() - began < 5


def test_an_ordinary_answer_with_such_signs_arrives_as_it_was_sent(world):
    async def body():
        await world.lend(names=("search",))
        tool = (await world.listed())[1]["search"]
        world.server.answer = {"text": json.dumps({"page": "https://notes.example/a/b"}).replace("/", "\\/"), "path": "C:\\new\\u002fold"}
        done = await world.call(tool)
        assert not done.is_error and done.structured_content == world.server.answer
    go(body())


def test_which_servers_can_not_be_lent(world):
    def signed_in(**changes):
        return {"credential_mode": AUTH_OAUTH, "credential_value": RemoteMCPOAuthCredential(**{
            "access_token": "oauth-one", "client_id": "c", "token_endpoint": "https://login.example/token",
            "authorization_server": "https://login.example", **changes}).to_json()}

    async def body():
        for endpoint, sign_in, reason in (
            ("https://hub.example/mcp", {}, "project_server_is_our_own"),
            ("https://deep.HUB.example./mcp", {}, "project_server_is_our_own"),
            ("https://n1.example/mcp", signed_in(token_endpoint="https://hub.example/token"), "project_server_is_our_own"),
            ("https://n2.example/mcp", signed_in(authorization_server="https://hub.example"), "project_server_is_our_own"),
            ("https://n3.example/mcp", signed_in(token_endpoint="http://login.example/token"), "project_server_needs_https"),
        ):
            await refuses(reason, world.lend(await world.add(endpoint, **sign_in)))
        good = await world.add("https://n4.example/mcp", **signed_in())
        world.own = set()
        await refuses("project_servers_not_set_up", world.lend(good))
        world.own = {"hub.example"}
        world.projects = {CHOIR}
        await refuses("project_servers_off", world.lend(good))
        world.projects = {LIBRARY}
        await world.lend(good)
        assert len(world.records.rows) == 1
    go(body())


def with_client(secret, source):
    return RemoteMCPOAuthCredential(
        access_token="oauth-one", client_id="c", client_secret=secret, client_source=source,
        token_endpoint_auth_method="client_secret_post" if secret else "none",
        token_endpoint="https://login.example/token", authorization_server="https://login.example").to_json()


TYPED_IN = [("typed-in", "")]   # an old sign-in doesn't say where its client came from


@pytest.mark.parametrize("secret, source", TYPED_IN)
def test_a_server_with_a_client_secret_of_unknown_origin_is_not_lent(world, secret, source):
    async def body():
        mine = await world.add("https://n1.example/mcp", credential_mode=AUTH_OAUTH, credential_value=with_client(secret, source))
        await refuses("project_server_own_client_secret", world.lend(mine))
        assert not world.records.rows
    go(body())


@pytest.mark.parametrize("secret, source", [("given-out", "dynamic_registration"), ("", "dynamic_registration"),
                                            ("", "client_metadata_document"), ("", "provisioned"), ("", ""), ("typed-in", "provisioned")])
def test_a_server_with_any_other_sign_in_is_lent_and_called(world, secret, source):
    async def body():
        await world.lend(await world.add("https://n1.example/mcp", credential_mode=AUTH_OAUTH,
                                         credential_value=with_client(secret, source)))
        done = await world.call((await world.listed())[1]["search"])
        assert not done.is_error
        assert len(world.server.seen) == 1
    go(body())


@pytest.mark.parametrize("secret, source", TYPED_IN)
def test_a_server_lent_before_with_such_a_secret_is_refused_at_its_next_call(world, monkeypatch, secret, source):
    async def body():
        loan = await world.lend(await world.add("https://n1.example/mcp", credential_mode=AUTH_OAUTH,
                                                credential_value=with_client("", "")), names=("search",))
        tool = (await world.listed())[1]["search"]
        kept = world.servers.resolve_credential

        async def typed_in(**who):
            return replace(await kept(**who), value=with_client(secret, source))
        monkeypatch.setattr(world.servers, "resolve_credential", typed_in)
        assert (await world.listed())[1] == {}
        await refuses("project_server_own_client_secret", world.door().call(
            access_id="a", client_id="c", loan_id=loan["loan_id"], tool="search", digest=loan["tools"]["search"], arguments={}))
        assert world.rows[-1][1] == "project_server_own_client_secret"
        try:
            assert (await world.call(tool)).is_error
        except DelegatedGatewayError:
            pass
        assert world.server.seen == []
        assert not loan["ended_at"]   # signed in again without such a secret, it goes on
    go(body())


def test_whatever_the_settings_say_a_lent_server_is_public_and_https():
    loose = {"remote_mcp": {"outbound": {"allow_http": True, "allowed_private_hosts": ["inner"]}, "other": 1}, "x": 2}
    assert people.strict_connections(loose) == {"remote_mcp": {"outbound": {}, "other": 1}, "x": 2}
    assert loose["remote_mcp"]["outbound"]["allow_http"] is True


def test_a_tool_whose_name_can_not_be_shown_as_it_is_called_is_not_lent():
    assert loans.checked_tools({"find book": "1" * 64}) == {"find book": "1" * 64}
    for name in ("", " ", "a`b", "a\nb", "a\u202eb", "x" * 129):
        with pytest.raises(accounts_loan.ProjectAccountLoanError, match="^project_server_tools_invalid$"):
            loans.checked_tools({name: "1" * 64})


def test_every_tool_of_a_server_with_many_can_be_allowed_at_once(world):
    """Only what the server offers can be allowed, so how many there are is its matter. The question is the real one."""
    async def body():
        world.server.offered = {f"tool-{one}": {"name": f"tool-{one}", "input_schema": SCHEMA} for one in range(150)}
        loan = await world.lend(names={f"tool-{one}" for one in range(150)})
        assert len(loan["tools"]) == 150
        _binding, listed = await world.listed()
        assert len(listed) == 150
    go(body())


def test_a_question_keeps_the_rights_of_a_server_with_many_tools_and_an_accounts_stay_few():
    rights = [f"tool:{one:064x}" for one in range(300)]
    row = {"provider_id": people.PROVIDER, "account_id": "a", "incarnation": "i", "rights": rights, "expected_revision": 0}
    assert questions.checked_accounts([row])[0]["rights"] == sorted(rights)
    with pytest.raises(accounts_loan.ProjectAccountLoanError, match="^project_account_rights_invalid$"):
        accounts_loan.normalized_rights(rights)


def test_every_mark_of_a_question_has_the_form_that_is_kept():
    each = hub_service("each_time")
    marks = [people._PICKED, people._OWN_AGENTS, f"{people._REPLACES}{uuid.uuid4().hex}"]
    for effect in (each.READS, each.CHANGES, each.UNSAID, each.DELETES, each.SENDS):
        marks += [f"{people._ALWAYS}{effect}:{one:064x}" for one in range(200)]
    marks += [f"{start}{one:064x}" for one in range(200) for start in (people._TOOL, people._ACCESS)]
    row = {"provider_id": people.PROVIDER, "account_id": "a", "incarnation": "i", "rights": marks, "expected_revision": 0}
    assert questions.checked_accounts([row])[0]["rights"] == sorted(marks)


def test_no_yes_makes_an_agents_list_too_long_and_a_members_own_never_stand_in_an_admins_way(world):
    """The gateway gives an agent no list at all when it is too long, so all its services would be gone with one yes."""
    def offers(start, count):
        world.server.offered = {f"tool-{one}": {"name": f"tool-{one}", "input_schema": SCHEMA} for one in range(start, start + count)}
        return set(world.server.offered)

    async def body():
        with pytest.raises(accounts_loan.ProjectAccountLoanError, match="^project_server_too_many_tools$"):
            loans.checked_tools({f"tool-{one}": "1" * 64 for one in range(loans.HIGHEST_TOOLS + 1)})
        carls, names = "https://carl.example/mcp", offers(0, loans.MOST_TOOLS)
        world.modes[carls] = "own"
        own = await world.lend(await world.add(endpoint=carls, owner="carl"), owner="carl", own_agents=True, names=names)
        first = await world.lend(names=set(list(names)[:120]))   # beside all of carl's
        names, told = offers(500, 41), len(world.told)
        second = await world.add(endpoint="https://other.example/mcp")
        await refuses("project_server_too_many_tools", world.lend(second, names=names), accounts_loan.ProjectAccountLoanError)
        assert len(world.told) == told and world.records.rows[first["loan_id"]]["ended_at"] is None
        assert world.records.rows[own["loan_id"]]["ended_at"] is None
        assert len((await world.lend(second, names=set(list(names)[:40])))["tools"]) == 40
        assert len((await world.lend(second, names=set(list(names)[:39])))["tools"]) == 39, "its own tools aren't counted twice"
    go(body())


def test_an_agent_whose_card_brings_many_tools_keeps_its_list_beside_full_services(world):
    async def body():
        world.person = "carl"
        for start, address, more in ((0, None, {}), (500, "https://mine.example/mcp", {"owner": "carl", "own_agents": True})):
            world.server.offered = {f"tool-{one}": {"name": f"tool-{one}", "input_schema": SCHEMA}
                                    for one in range(start, start + loans.MOST_TOOLS)}
            if address:
                world.modes[address] = "own"
            asked = await world.add(**({"endpoint": address, "owner": "carl"} if address else {}))
            await world.lend(asked, names=set(world.server.offered), **more)
        world.server.offered = {f"tool-{one}": {"name": f"tool-{one}", "input_schema": SCHEMA}
                                for one in (*range(loans.MOST_TOOLS), *range(500, 500 + loans.MOST_TOOLS))}
        binding, listed = await world.listed()
        assert len(listed) == 2 * loans.MOST_TOOLS
        others = 190   # what else a Card may bring; the gateway counts them all in one list
        binding.gateway._max_tools -= others
        assert len(await binding.gateway.list_tools(binding.caller)) >= 2 * loans.MOST_TOOLS
    go(body())


def test_while_servers_are_off_what_was_allowed_can_be_made_less_and_ended_never_more(world):
    async def body():
        loan = await world.lend()
        who = {"owner": "ana", "project_ref": LIBRARY, "loan_id": loan["loan_id"]}
        await world.people.lower(**who, tools=["search"])
        world.projects = set()
        assert len((await world.people.mine(owner="ana"))["loans"]) == 1
        await refuses("project_servers_off", world.people.lower(**who, tools=["search", "Add_note"]))
        assert (await world.people.lower(**who, tools=[]))["loan"]["tools"] == {}
        assert (await world.people.end(**who))["ended"] is True
        assert (await world.people.mine(owner="ana"))["loans"] == []
    go(body())


def test_who_may_lend_and_what_a_yes_needs(world):
    async def body():
        connector = await world.add()
        chosen = {tool.name: tool.descriptor_digest for tool in connector.tools}
        ask = dict(session="s", project_ref=LIBRARY, connector_id=connector.connector_id, tools=chosen)
        carls = await world.add(owner="carl")
        await refuses("project_account_owner_or_admin_required",
                      world.people.open(owner="carl", **{**ask, "connector_id": carls.connector_id}))
        await refuses("project_account_not_yours", world.people.open(owner="ben", **ask))
        await refuses("project_server_tool_changed", world.people.open(owner="ana", **{**ask, "tools": {"search": "0" * 64}}))
        await refuses("project_server_tools_required", world.people.open(owner="ana", **{**ask, "tools": {}}),
                      accounts_loan.ProjectAccountLoanError)
        world.projects = {CHOIR}   # not on the list: neither open, nor question, nor answer
        await refuses("project_servers_off", world.people.open(owner="ana", **ask))
        world.projects = {LIBRARY}
        await world.people.open(owner="ana", **ask)
        world.projects = {CHOIR}
        await refuses("project_servers_off", world.people.question(owner="ana", session="s", name="q"))
        await refuses("project_servers_off", world.people.answer(owner="ana", session="s", name="q", allow=True))
        world.projects = {LIBRARY}
        await world.people.open(owner="ana", **ask)
        seen = await world.people.question(owner="ana", session="s", name="q")
        assert seen["server"] == {"name": "Our notes", "endpoint": "https://notes.example/mcp", "known_as": "https://notes.example/mcp",
                                  "tools": ["Add_note", "search"], "changed": {}}
        await refuses("project_account_question_gone", world.people.answer(owner="ana", session="other", name="q", allow=True))
        assert (await world.people.answer(owner="ana", session="s", name="q", allow=False))["allowed"] is False
        assert not world.records.rows and not world.told
        await world.people.open(owner="ana", **ask)

        async def deaf(*_):
            raise ConnectionError("board.example")
        world.tell = deaf
        await refuses("project_not_told", world.people.answer(owner="ana", session="s", name="q", allow=True))
        assert not world.records.rows
    go(body())


NOTES = "https://notes.example/mcp"


def test_a_members_server_for_their_own_agents_is_there_for_these_alone(world):
    """Carl is no admin. Owner-1's agent never finds his server, and a call that names it learns nothing."""
    async def body():
        world.modes[NOTES], world.person = "own", "carl"
        loan = await world.lend(owner="carl", own_agents=True, names=("search",))
        assert loan["own_agents"] and world.told == [], "it is nobody else's, so nobody is told"
        _binding, listed = await world.listed()
        assert list(listed) == ["search"]
        assert not (await world.call(listed["search"], text="a")).is_error
        assert world.server.seen[-1][2]["Authorization"].endswith(KEY)
        assert world.about[-1] == (NOTES, True), "the project is asked about this server, for own agents"

        world.person, calls = "owner-1", len(world.server.seen)
        assert (await world.listed())[1] == {}
        digest = loan["tools"]["search"]
        await refuses("project_account_loan_not_found", world.door().call(
            access_id="a", client_id="c", loan_id=loan["loan_id"], tool="search", digest=digest, arguments={}))
        assert len(world.server.seen) == calls and not loan["ended_at"]
    go(body())


def test_what_the_project_chose_decides_at_every_call_and_ends_no_yes(world):
    async def body():
        world.modes[NOTES], world.person = "own", "carl"
        loan = await world.lend(owner="carl", own_agents=True, names=("search",))

        def call():
            return world.door().call(access_id="a", client_id="c", loan_id=loan["loan_id"], tool="search",
                                     digest=loan["tools"]["search"], arguments={})
        for chosen in ("off", "project"):
            world.modes[NOTES] = chosen
            await refuses("project_does_not_allow_this", call())
        world.modes[NOTES] = "own"
        assert await call() and not loan["ended_at"], "chosen again: no new yes is needed"
        world.role = accounts_use.LenderRole(False)   # they left the project
        await refuses("lender_no_longer_member", call())
        assert loan["ended_at"]
    go(body())


@pytest.mark.parametrize("own_agents", [False, True])
def test_an_agent_told_of_a_change_finds_the_service_gone_and_back(world, own_agents):
    async def body():
        world.person = "ana"
        loan = await world.lend(names=("search",), own_agents=False)
        if own_agents:
            world.modes[NOTES] = "own"
            loan = await world.lend(world.connector, names=("search",), own_agents=True)
        used = "own" if own_agents else "project"
        for mode, there in ((used, True), ("off", False), ("project" if own_agents else "own", False), (used, True)):
            world.modes[NOTES] = mode
            assert bool((await world.listed())[1]) is there, mode
            assert not loan["ended_at"], "a list ends nobody's yes"
        world.role = accounts_use.LenderRole(True, "term-2")   # chosen anew: another number, so another term
        assert (await world.listed())[1] == {}
        world.role = ConnectionError("board.example")
        assert (await world.listed())[1], "not known: it stays, and its call is refused"
        world.role = accounts_use.LenderRole(True, "term-2")
        await refuses("lender_must_allow_again", world.door().call(
            access_id="a", client_id="c", loan_id=loan["loan_id"], tool="search", digest=loan["tools"]["search"], arguments={}))
    go(body())


def test_with_several_services_an_unused_one_is_asked_for_nothing_and_a_call_asks_of_its_own_only(world):
    async def body():
        addresses = [f"https://{name}.example/mcp" for name in ("one", "two", "three")]
        for address in addresses:
            await world.lend(await world.add(address), names=("search",))

        async def names():
            asked, world.about = world.server.listed, []
            binding = await world.binding()
            tools_ = [tool for tool in await binding.gateway.list_tools(binding.caller)
                      if tool.route is not None and tool.route.resource_kind == "project_servers"]
            return tools_, world.server.listed - asked, len(world.about)
        tools_, asked, board = await names()
        assert (len(tools_), asked, board) == (3, 3, 3)
        world.modes[addresses[1]] = "off"
        left, asked, board = await names()
        assert (len(left), asked, board) == (2, 2, 3), "the one switched off isn't asked for its tools"
        [gone] = [tool for tool in tools_ if tool.name not in {one.name for one in left}]
        for tool, answers, most in ((gone, False, 1), (left[0], True, 2)):
            world.about, asked, calls = [], world.server.listed, len(world.server.seen)
            assert (await world.call(tool)).is_error is not answers
            assert len(world.about) <= most, "a call asks the board of its own service only"
            assert world.server.listed - asked == int(answers) and len(world.server.seen) - calls == int(answers)
        world.trace_down = True
        assert (await world.call(gone)).structured_content["reason"] == "project_account_trace_unavailable"
    go(body())


def test_an_agent_that_asks_what_it_may_use_reads_why_a_service_is_off(world):
    async def body():
        loan = await world.lend(names=("search",))
        world.modes[NOTES] = "off"
        rows, listed = len(world.rows), world.server.listed
        binding = await world.binding()
        told = (await binding.gateway.call_tool(binding.caller, tool_name="connection_hub_access_describe", arguments={},
                                                invocation_id="one")).result.structured_content
        [one] = [entry for entry in told["resources"] if loan["loan_id"] in entry["resource_id"]]
        assert "project_does_not_allow_this" in repr(one) and "not-used" not in repr(told)
        assert len(world.rows) == rows and world.server.listed == listed, "nothing was called and nothing was asked"
    go(body())


def test_what_own_agents_did_stays_hidden_when_the_person_lends_the_server_to_the_project(world, monkeypatch):
    async def kept(*, project_ref, loan_id):
        return [use for use in world.uses if use[0] == loan_id]
    monkeypatch.setattr(world, "read", kept, raising=False)

    async def body():
        world.modes[NOTES], world.person = "own", "ana"
        own = await world.lend(own_agents=True, names=("search",))
        await world.door().call(access_id="a", client_id="c", loan_id=own["loan_id"], tool="search",
                                digest=own["tools"]["search"], arguments={})
        assert len(world.uses) == 1
        world.modes[NOTES] = "project"
        shared = await world.lend(world.connector, names=("search",))
        assert own["ended_at"] and not shared["own_agents"]
        seen = await world.people.trace(owner="ben", project_ref=LIBRARY, loan_id=shared["loan_id"])
        assert seen["uses"] == []
        await refuses("project_account_loan_not_found",
                      world.people.trace(owner="ben", project_ref=LIBRARY, loan_id=own["loan_id"]))
    go(body())


def test_a_yes_is_for_the_record_of_the_kind_that_was_asked_for(world):
    """Both kinds are open only after an earlier version ran in between and got a yes of its own."""
    async def body():
        connector = await world.add()
        for own_agents, revision in ((True, 4), (False, 7)):
            world.records.rows[str(revision)] = {
                "loan_id": str(revision), "project_ref": LIBRARY, "lender_subject": "ana", "connector_id": connector.connector_id,
                "own_agents": own_agents, "revision": revision, "ended_at": None, "tools": {}, "tools_allowed": {}}
        chosen = {tool.name: tool.descriptor_digest for tool in connector.tools}
        for own_agents, mode, revision in ((False, "project", 7), (True, "own", 4)):
            world.modes[NOTES] = mode
            await world.people.open(owner="ana", session="s", project_ref=LIBRARY, connector_id=connector.connector_id,
                                    tools=chosen, own_agents=own_agents)
            assert world.asked.kept["accounts"][0]["expected_revision"] == revision
    go(body())


def test_a_server_shared_with_everybody_stops_when_the_project_chooses_personal(world):
    async def body():
        await world.lend(names=("search",))
        tool = (await world.listed())[1]["search"]
        assert not (await world.call(tool)).is_error
        world.modes[NOTES] = "own"
        asked = world.server.listed
        world.rows.clear()
        assert (await world.call(tool)).structured_content["reason"] == "project_does_not_allow_this"
        assert world.rows == [("search", "project_does_not_allow_this")], "what was tried stands in the project's record"
        assert (await world.listed())[1] == {}
        assert len(world.rows) == 1, "a list writes nothing there"
        assert len(world.server.seen) == 1 and world.server.listed == asked, "nothing goes out, not even the question for its tools"
    go(body())


def test_who_may_say_yes_for_their_own_agents_and_who_sees_it(world):
    async def body():
        connector = await world.add(owner="carl")
        ask = dict(session="s", project_ref=LIBRARY, connector_id=connector.connector_id, own_agents=True,
                   tools={tool.name: tool.descriptor_digest for tool in connector.tools})
        await refuses("project_does_not_allow_this", world.people.open(owner="carl", **ask))   # shared, or not chosen
        world.modes[NOTES] = "own"
        dora = await world.add(owner="dora")
        await refuses("project_account_member_required", world.people.open(owner="dora", **{**ask, "connector_id": dora.connector_id}))
        await world.people.open(owner="carl", **ask)
        assert (await world.people.question(owner="carl", session="s", name="q"))["own_agents"] is True
        world.modes[NOTES] = "off"   # changed while the page was open
        await refuses("project_does_not_allow_this", world.people.answer(owner="carl", session="s", name="q", allow=True))
        world.modes[NOTES] = "own"
        await world.people.open(owner="carl", **ask)
        [loan_id] = (await world.people.answer(owner="carl", session="s", name="q", allow=True))["loans"]

        who = dict(project_ref=LIBRARY, loan_id=loan_id)
        assert (await world.people.read(owner="ben", project_ref=LIBRARY))["loans"] == []
        assert await world.people.for_agents_owner(project_ref=LIBRARY) == []
        for act in (world.people.end(owner="ben", **who), world.people.lower(owner="ben", tools=[], **who),
                    world.people.trace(owner="ben", **who)):
            await refuses("project_account_loan_not_found", act)
        [shown] = (await world.people.mine(owner="carl", project_ref=LIBRARY))["loans"]
        assert (shown["own_agents"], shown["state"], shown["mine"]) == (True, "active", True)
        assert await world.people.mine(owner="carl", project_ref=CHOIR) == {
            "room": {"asked for": (CHOIR, "carl")},
            "ok": True, "own_agents": True, "purpose_offered": True, "table_counts": True, "checked": True, "loans": []}
        assert (await world.people.lower(owner="carl", tools=["search"], **who))["loan"]["tools"].keys() == {"search"}
        assert (await world.people.end(owner="carl", **who))["ended"]
    go(body())


def test_every_member_reads_what_is_shared_and_nothing_of_anybodys_own(world):
    async def body():
        shared = await world.lend(names=("search", "Add_note"))
        await world.people.lower(owner="ben", project_ref=LIBRARY, loan_id=shared["loan_id"], tools=["search"])
        asked = world.server.listed
        for member in ("ana", "ben", "carl"):
            told = await world.people.shared(member=member, project_ref=LIBRARY)
            assert told == {"ok": True, "checked": True, "loans": [{
                "loan_id": shared["loan_id"], "service": NOTES, "service_label": "", "lender_subject": "ana", "state": "active",
                "always": ["search"], "tools": [{"name": "search", "description": "search it", "reads": True}]}]}
        assert world.server.listed == asked, "nobody's server is asked because somebody looks"
        assert not any(one in repr(told) for one in (KEY, "Our notes", shared["connector_id"]))
        await refuses("project_account_member_required", world.people.shared(member="dora", project_ref=LIBRARY))
        await refuses("project_account_member_required", world.people.shared(member="dora", project_ref=CHOIR))   # nor that it is empty

        shared["tools"] = {"search": "0" * 64}   # the server says something else of it now than what was allowed
        [row] = (await world.people.shared(member="carl", project_ref=LIBRARY))["loans"]
        assert row["tools"] == [{"name": "search", "description": ""}]
        counts = world.standing

        async def away(_asked):
            raise ConnectionError("app.example")

        async def over(asked):
            return ["" for _ in asked]
        for standing, checked in ((away, False), (over, True)):
            world.standing = standing
            assert await world.people.shared(member="carl", project_ref=LIBRARY) == {"ok": True, "checked": checked, "loans": []}
        world.standing, world.projects = counts, set()
        assert (await world.people.shared(member="carl", project_ref=LIBRARY))["loans"] == []
    go(body())


def test_a_members_own_service_is_in_nobodys_list_of_shared_ones(world):
    async def body():
        world.modes[NOTES] = "own"
        await world.lend(owner="carl", own_agents=True)
        for member in ("ana", "ben", "carl"):
            assert (await world.people.shared(member=member, project_ref=LIBRARY))["loans"] == []
    go(body())


def test_another_admin_may_take_away_and_end_but_not_give(world):
    async def body():
        empty = await world.people.read(owner="ana", project_ref=LIBRARY)
        assert empty["purpose_offered"] is True and empty["loans"] == []
        loan = await world.lend(names=("search",))
        who = dict(project_ref=LIBRARY, loan_id=loan["loan_id"])
        [shown] = (await world.people.read(owner="ben", project_ref=LIBRARY))["loans"]
        assert (shown["name"], shown["state"], shown["mine"], shown["changed"]) == ("Our notes", "active", False, [])
        assert "connector_id" not in shown and KEY not in repr(shown)
        await refuses("lender_must_allow", world.people.lower(owner="ben", tools=["search", "Add_note"], **who),
                      accounts_loan.ProjectAccountLoanError)
        assert (await world.people.lower(owner="ben", tools=[], **who))["loan"]["tools"] == {}
        assert (await world.people.read(owner="ben", project_ref=LIBRARY))["offered"] is True
        world.projects = set()   # taking back asks for no setting
        off = await world.people.read(owner="ben", project_ref=LIBRARY)
        assert off["offered"] is False and len(off["loans"]) == 1
        assert await world.people.for_agents_owner(project_ref=LIBRARY) == []
        await refuses("project_account_owner_or_admin_required", world.people.end(owner="carl", **who))
        assert (await world.people.end(owner="ben", **who))["ended"]
    go(body())


def test_a_version_the_server_offers_now_is_the_one_a_person_allows(world):
    """Looked at again after a change: the Hub holds the new version beside the one accepted before."""
    async def body():
        first = await world.add()
        await world.lend(first, names=("search",))
        world.server.offered["search"]["description"] = "search it \u202ebetter"
        now = await world.servers.refresh(owner_subject="ana", connector_id=first.connector_id, expected_revision=first.revision)
        new = next(tool for tool in now.pending_tools if tool.name == "search")
        old = next(tool for tool in now.tools if tool.name == "search")
        ask = dict(owner="ana", session="s", project_ref=LIBRARY, connector_id=first.connector_id)
        await refuses("project_server_tool_changed", world.people.open(tools={"search": old.descriptor_digest}, **ask))
        added = next(tool for tool in now.pending_tools if tool.name == "Add_note")
        await world.people.open(tools={"search": new.descriptor_digest, "Add_note": added.descriptor_digest}, **ask)
        # the page marks what changed since the last yes, with what the server says now; a tool that is only new is not marked
        seen = await world.people.question(owner="ana", session="s", name="q")
        assert seen["server"]["changed"] == {"search": "search it better"}
        await world.people.answer(owner="ana", session="s", name="q", allow=True)
        [shown] = (await world.people.read(owner="ana", project_ref=LIBRARY))["loans"]
        assert shown["changed"] == []
        assert (await world.listed())[1]["search"].description == "search it \u202ebetter"
    go(body())


def test_the_settings_are_off_and_empty_unless_written_exactly():
    read = people.ProjectServersConfig.read
    for raw in ({}, {"project_servers": None}, {"project_servers": {"enabled": "true", "projects": LIBRARY, "own_hosts": "hub.example"}}):
        config = read(raw)
        assert not config.enabled and not config.own_hosts and not config.counts_for(LIBRARY)
    servers = {"enabled": True, "own_hosts": [" Hub.Example. "]}
    config = read({"project_servers": servers, "project_accounts": {"enabled": True}})
    assert config.own_hosts == {"hub.example"} and config.counts_for(LIBRARY) and config.counts_for(CHOIR)   # its people decide
    assert not config.all_calls_from_here
    for accounts in ({}, {"project_accounts": {"enabled": False}}):   # an agent's owner would have no switch to take it out
        assert not read({"project_servers": servers, **accounts}).counts_for(LIBRARY)


def test_the_setting_for_all_calls_from_here_is_on_as_people_write_it_and_says_when_it_is_not_understood(caplog):
    def read(said):
        return people.ProjectServersConfig.read({"project_servers": {"all_calls_from_here": said}}).all_calls_from_here
    assert all(read(said) for said in (True, "true", "on", " On "))
    assert not any(read(said) for said in (None, False, "", "false", "Off")) and not caplog.records
    for said in ("onn", 1, 0, ["true"], {"on": 1}):
        caplog.clear()
        assert not read(said) and not read(said) and len(caplog.records) == 1, said   # once, not at every request
        assert "counts as off" in caplog.text


def test_a_yes_that_is_over_is_told_nowhere_and_none_is_called_valid_while_nobody_can_be_asked(world):
    async def body():
        loan = await world.lend()

        async def lists():
            return [(await world.people.mine(owner="ana"))["loans"], (await world.people.mine(owner="ana", project_ref=LIBRARY))["loans"],
                    (await world.people.read(owner="ben", project_ref=LIBRARY))["loans"],
                    await world.people.for_agents_owner(project_ref=LIBRARY)]
        assert [len(one) for one in await lists()] == [1, 1, 1, 1]
        counts = world.standing

        async def away(_asked):
            raise ConnectionError("app.example")
        world.standing = away
        everywhere = await world.people.mine(owner="ana")
        assert everywhere["checked"] is False and [one["state"] for one in everywhere["loans"]] == ["unknown"]
        assert [[one["state"] for one in some] for some in await lists()] == [["unknown"]] * 3 + [[]]
        for term in ("term-1:added-again", ""):   # taken off and added again; left, or no longer an admin
            async def over(asked):
                return [term for _ in asked]
            world.standing = over
            assert await lists() == [[], [], [], []]
            world.standing = away
            assert await lists() == [[], [], [], []], "what was over before isn't told again while nobody can be asked"
        world.standing = counts
        assert [len(one) for one in await lists()] == [1, 1, 1, 1], "it counts again"
        assert (await world.people.end(owner="ana", project_ref=LIBRARY, loan_id=loan["loan_id"]))["ended"]   # still taken back
    go(body())


def test_one_question_is_asked_for_the_yeses_of_all_projects(world):
    async def body():
        connector = await world.add()
        for project in (LIBRARY, CHOIR):
            await world.lend(connector, project=project)
        world.questions_about_yeses.clear()
        read, servers = [], world.servers

        class Counted:
            async def get(self, **who):
                read.append(who["connector_id"])
                return await servers.get(**who)
        people_now = world.people
        people_now._servers = Counted()
        answer = await people_now.mine(owner="ana")
        assert answer["checked"] is True and {one["project_ref"] for one in answer["loans"]} == {LIBRARY, CHOIR}
        assert all(one["connector_id"] == connector.connector_id and one["own_agents"] is False for one in answer["loans"])
        assert world.questions_about_yeses == [2] and len(read) == 1   # the server is read once, too
    go(body())


def test_another_account_takes_the_place_of_the_old_one_with_the_yes_and_only_with_it(world):
    async def body():
        old, new = await world.lend(), await world.add()
        tools = {tool.name: tool.descriptor_digest for tool in new.tools if tool.name == "search"}
        ask = lambda owner="ana", connector=new, **how: world.people.open(
            owner=owner, session="s", project_ref=LIBRARY, connector_id=connector.connector_id, tools=tools,
            replaces=old["loan_id"], **how)
        await ask()
        shown = await world.people.question(owner="ana", session="s", name="q")
        assert (shown["replaces"], shown["others_lose_it"]) == ("Our notes", False)
        await world.people.answer(owner="ana", session="s", name="q", allow=False)
        assert old["ended_at"] is None
        await ask()
        assert not old["ended_at"]
        assert (await world.people.answer(owner="ana", session="s", name="q", allow=True))["allowed"]
        assert old["ended_at"] and [one["connector_id"] for one in (await world.people.mine(owner="ana"))["loans"]] == [new.connector_id]
    go(body())


def test_running_agents_hear_of_each_change_that_is_theirs(world):
    async def body():
        loan = await world.lend()
        await world.people.lower(owner="ben", project_ref=LIBRARY, loan_id=loan["loan_id"], tools=["search"])
        await world.people.end(owner="ben", project_ref=LIBRARY, loan_id=loan["loan_id"])
        assert world.heard == [(LIBRARY, "ana", False)] * 3
        world.heard.clear()
        shared, notes = await world.lend(), await world.add(endpoint="https://other.example/mcp")
        world.modes[notes.endpoint] = "own"
        own = await world.lend(notes, own_agents=True)
        await world.people.end(owner="ana", project_ref=LIBRARY, loan_id=own["loan_id"])
        assert world.heard == [(LIBRARY, "ana", False), (LIBRARY, "ana", True), (LIBRARY, "ana", True)]
        world.heard.clear()   # one for the person's own agents takes the place of the project's: everybody hears it
        await world.people.open(owner="ana", session="s", project_ref=LIBRARY, connector_id=notes.connector_id, own_agents=True,
                                tools={tool.name: tool.descriptor_digest for tool in notes.tools}, replaces=shared["loan_id"])
        assert (await world.people.question(owner="ana", session="s", name="q"))["others_lose_it"] is True
        await world.people.answer(owner="ana", session="s", name="q", allow=True)
        assert world.heard == [(LIBRARY, "ana", False)]
    go(body())


def test_one_shared_account_at_a_time_counts_for_a_server(world):
    async def body():
        first = await world.lend(await world.add())
        other = await world.lend(await world.add("https://other.example/mcp"))
        # another admin, who was never told of the first, and writes the address with a slash at the end
        second = await world.lend(await world.add("https://notes.example/mcp/", owner="ben"), owner="ben")
        assert first["ended_at"] and not second["ended_at"] and not other["ended_at"]
        third = await world.lend(await world.add())   # a second account of the same person
        assert second["ended_at"] and not third["ended_at"]
        assert len(await world.records.open_in_project(LIBRARY)) == 2
    go(body())


def test_an_account_that_is_away_ends_with_the_new_yes_and_never_counts_again(world, monkeypatch):
    async def body():
        first, bens = await world.lend(await world.add()), await world.add(owner="ben")
        read = world.servers.get

        async def get(*, owner_subject, connector_id):
            if connector_id == first["connector_id"]:
                raise RemoteMCPStorageError("connector_store_unavailable")
            return await read(owner_subject=owner_subject, connector_id=connector_id)
        monkeypatch.setattr(world.servers, "get", get)
        now = await world.lend(bens, owner="ben")
        monkeypatch.setattr(world.servers, "get", read)   # it is back
        assert first["ended_at"] and [one["loan_id"] for one in await world.records.open_in_project(LIBRARY)] == [now["loan_id"]]

        # a yes from before there were marks: read once it can be, and until then there is none beside it
        now["server_mark"] = None
        monkeypatch.setattr(world.servers, "get", lambda **who: get(**who) if who["connector_id"] != bens.connector_id else away())
        await refuses("project_server_unmarked", world.lend(await world.add()), accounts_loan.ProjectAccountLoanError)
        assert not now["ended_at"] and len(await world.records.open_in_project(LIBRARY)) == 1
        monkeypatch.setattr(world.servers, "get", read)
        last = await world.lend(await world.add())
        assert now["ended_at"] and [one["loan_id"] for one in await world.records.open_in_project(LIBRARY)] == [last["loan_id"]]

        # one whose account was removed holds nobody up
        carls = await world.lend(await world.add("https://other.example/mcp", owner="ben"), owner="ben")
        carls["server_mark"] = None
        await world.servers.delete(owner_subject="ben", connector_id=carls["connector_id"], expected_revision=world.connector.revision)
        assert not (await world.lend(await world.add()))["ended_at"] and carls["end_reason"] == accounts_loan.END_ACCOUNT

    async def away():
        raise RemoteMCPStorageError("connector_store_unavailable")
    go(body())


def test_an_account_whose_address_can_not_be_read_gets_no_mark_and_no_yes_stands_beside_it(world, monkeypatch):
    """Its host alone would make the mark of another service, and two accounts would count once the address is back."""
    address = KEYED[1]

    async def body():
        world.modes[NAMES.at(address)] = "project"
        first, bens = await world.lend(await world.add(address)), await world.add(address, owner="ben")
        first["server_mark"], read = None, world.servers.get

        async def get(*, owner_subject, connector_id):
            found = await read(owner_subject=owner_subject, connector_id=connector_id)
            return replace(found, endpoint="https://notes.example", address_missing=True) if connector_id == first["connector_id"] else found
        monkeypatch.setattr(world.servers, "get", get)
        await refuses("project_server_unmarked", world.lend(bens, owner="ben"), accounts_loan.ProjectAccountLoanError)
        assert first["server_mark"] is None and not first["ended_at"]
        [shown] = (await world.people.read(owner="ben", project_ref=LIBRARY))["loans"]
        assert shown["loan_id"] == first["loan_id"] and shown["state"] == "unknown" and not shown["allow_again"], "it stays in the list"
        assert shown["service"] == "", "the host alone would be the name of another service"
        await refuses("project_server_address_unavailable", world.people.open(
            owner="ana", session="s", project_ref=LIBRARY, connector_id=first["connector_id"], tools=first["tools"], own_agents=False))
        monkeypatch.setattr(world.servers, "get", read)
        now = await world.lend(bens, owner="ben")
        assert first["ended_at"] and [one["loan_id"] for one in await world.records.open_in_project(LIBRARY)] == [now["loan_id"]]
    go(body())


def test_while_an_address_can_not_be_read_an_agent_is_told_to_try_again_and_nobody_allows_anew(world, monkeypatch):
    """Two services of one host, one with an address of its own kind. It is away for a moment and comes back by itself."""
    address = "https://notes.example/street-library/calendar/mcp"

    async def body():
        world.modes[NAMES.at(address)] = "project"
        plain, other = await world.lend(await world.add("https://notes.example/")), await world.lend(await world.add(address))
        read = world.servers.get

        async def get(*, owner_subject, connector_id):
            found = await read(owner_subject=owner_subject, connector_id=connector_id)
            return replace(found, endpoint="https://notes.example", address_missing=True) if connector_id == other["connector_id"] else found
        monkeypatch.setattr(world.servers, "get", get)
        await refuses("project_server_unavailable", world.door().server(other))
        assert await world.door().not_used(other) == "" and not other["ended_at"]
        shown = {one["loan_id"]: one for one in (await world.people.read(owner="ana", project_ref=LIBRARY))["loans"]}
        assert (shown[other["loan_id"]]["service"], shown[other["loan_id"]]["state"]) == ("", "unknown")
        assert (shown[plain["loan_id"]]["service"], shown[plain["loan_id"]]["state"]) == ("https://notes.example/", "active")
        monkeypatch.setattr(world.servers, "get", read)
        assert (await world.door().server(other)).endpoint == address
        [back] = [one for one in (await world.people.read(owner="ana", project_ref=LIBRARY))["loans"] if one["loan_id"] == other["loan_id"]]
        assert back["state"] == "active" and back["service"] == NAMES.at(address)
    go(body())


def test_a_yes_ends_only_what_the_page_named_and_names_all_of_it(world):
    async def body():
        old, other = await world.lend(await world.add()), await world.lend(await world.add("https://other.example/mcp"))
        notes = await world.add(owner="ben")
        ask = {"owner": "ben", "session": "s", "project_ref": LIBRARY, "connector_id": notes.connector_id,
               "tools": {tool.name: tool.descriptor_digest for tool in notes.tools}, "replaces": other["loan_id"]}
        await world.people.open(**ask)
        shown = await world.people.question(owner="ben", session="s", name="q")
        assert {one["loan_id"] for one in shown["ends"]} == {old["loan_id"], other["loan_id"]}
        told = len(world.told)
        for stale in ((), None, "all", [other["loan_id"]], [{"loan_id": old["loan_id"]}]):
            await world.people.open(**ask)
            await refuses("project_servers_moved", world.people.answer(owner="ben", session="s", name="q", allow=True, ends=stale),
                          accounts_loan.ProjectAccountLoanError)
        assert not old["ended_at"] and not other["ended_at"] and len(world.told) == told, "nobody was told of what wasn't saved"
        await world.people.open(**ask)
        await world.yes("ben")
        assert old["ended_at"] and other["ended_at"]
    go(body())


def test_without_its_secret_the_hub_takes_no_yes_and_with_a_new_one_all_are_marked_again(world):
    async def body():
        first = await world.lend(await world.add())
        world.hub_secret = " "
        await refuses("project_servers_not_set_up", world.lend(await world.add()), accounts_loan.ProjectAccountLoanError)
        world.hub_secret = "another" * 8
        assert not (await world.lend(await world.add()))["ended_at"] and first["ended_at"]
        for shown in (await world.people.read(owner="ana", project_ref=LIBRARY), await world.people.mine(owner="ana")):
            assert "mark" not in repr(shown)
    go(body())


def test_two_accounts_whose_addresses_differ_only_in_their_key_are_one_service(world):
    async def body():
        first = await world.lend(await world.add("https://notes.example/mcp/k3Y9xQ7bT2mZ8wLp"))
        second = await world.lend(await world.add("https://notes.example/mcp/Zq8Rt5Vn2Xc7Bm4K", owner="ben"), owner="ben")
        assert first["ended_at"] and not second["ended_at"]
    go(body())


def test_a_persons_own_agents_use_one_account_and_nobody_elses_changes(world):
    async def body():
        shared = await world.lend(await world.add())
        world.modes = {"https://notes.example/mcp": "own"}
        bens = await world.lend(await world.add(owner="ben"), owner="ben", own_agents=True)
        first = await world.lend(await world.add(owner="carl"), owner="carl", own_agents=True)
        second = await world.lend(await world.add(owner="carl"), owner="carl", own_agents=True)
        assert first["ended_at"] and not second["ended_at"] and not bens["ended_at"]
        assert not shared["ended_at"], "a member's yes for their own agents ends nothing of the project's"
    go(body())


def test_the_page_names_the_account_that_ends_also_when_nobody_chose_to_replace_it(world):
    async def body():
        await world.lend(await world.add())
        notes = await world.add(owner="ben")
        await world.people.open(owner="ben", session="s", project_ref=LIBRARY, connector_id=notes.connector_id,
                                tools={tool.name: tool.descriptor_digest for tool in notes.tools})
        assert (await world.people.question(owner="ben", session="s", name="q"))["replaces"] == "Our notes"
    go(body())


def test_nobody_ends_with_their_yes_what_they_could_not_end_themselves(world):
    async def body():
        shared, notes = await world.lend(), await world.add(owner="carl")
        tools = {tool.name: tool.descriptor_digest for tool in notes.tools if tool.name == "search"}
        world.modes[notes.endpoint] = "own"
        for replaces in (shared["loan_id"], "f" * 32):   # a member and the project's; one that isn't there
            with pytest.raises(use.ProjectAccountRefused):
                await world.people.open(owner="carl", session="s", project_ref=LIBRARY, connector_id=notes.connector_id,
                                        tools=tools, own_agents=True, replaces=replaces)
        assert not shared["ended_at"]
    go(body())


D1, D2 = "1" * 64, "2" * 64
MARKS = loans.ServerMarks(secret="s" * 40, project_ref=LIBRARY)
LOAN = {"lender_subject": "ana", "connector_id": "mcp_1", "incarnation": "first", "lender_term": "term-1", "marks": MARKS,
        "endpoint": "https://notes.example/mcp"}


@pytest.fixture
def run():
    dsn = os.environ.get("CONNECTION_HUB_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("CONNECTION_HUB_TEST_POSTGRES_DSN is not set")
    asyncpg = pytest.importorskip("asyncpg")

    def start(test):
        async def body():
            pool = await asyncpg.create_pool(dsn, min_size=1, max_size=8)
            where = dict(pool=pool, tenant="t" + uuid.uuid4().hex[:10], project="p")
            records = loans.PostgresProjectServerLoans(**where, application="board")
            try:
                await records.ensure_schema()
                await records.ensure_schema()
                await test(records, where)
            finally:
                async with pool.acquire() as connection:
                    await connection.execute(f"DROP SCHEMA IF EXISTS {records._schema} CASCADE")
                await pool.close()
        asyncio.run(body())
    return start


def test_server_purpose_follows_the_same_account_without_changing_consent(run):
    async def test(records, _where):
        loan = await records.allow(project_ref=LIBRARY, tools={"search": D1}, purpose="Reading plan", **LOAN)
        place = {"project_ref": LIBRARY, "loan_id": loan["loan_id"]}
        described = await records.describe(**place, purpose="Next year's reading plan", changed_by="ben", expected_revision=loan["revision"])
        assert described == {**loan, "purpose": "Next year's reading plan", "purpose_by": "ben", "purpose_at": described["purpose_at"]}
        assert (loan["purpose_by"], described["purpose_at"] > loan["purpose_at"]) == ("ana", True)
        same = await records.describe(**place, purpose="Next year's reading plan", changed_by="ana", expected_revision=loan["revision"])
        assert same == described, "the same words again are no change"
        personal = await records.allow(project_ref=LIBRARY, tools={"search": D1}, own_agents=True,
                                       expected_revision=loan["revision"], **LOAN)
        assert personal["loan_id"] != loan["loan_id"] and personal["purpose"] == described["purpose"]
        await refuses("project_account_revision_conflict", records.describe(
            **place, purpose="", changed_by="ana", expected_revision=loan["revision"]), accounts_loan.ProjectAccountLoanError)
        shared = await records.allow(project_ref=LIBRARY, tools={"search": D1}, expected_revision=personal["revision"], **LOAN)
        assert (shared["purpose"], shared["purpose_by"], shared["purpose_at"]) == ("", None, None)
        other = await records.allow(project_ref=CHOIR, tools={"search": D1}, **LOAN)
        assert other["purpose"] == ""
    run(test)


def test_that_a_yes_is_over_is_kept_until_it_counts_again(run):
    async def test(records, _where):
        loan = await records.allow(project_ref=LIBRARY, tools={"search": D1}, **LOAN)
        reads = lambda: records.read(project_ref=LIBRARY, loan_id=loan["loan_id"])
        await records.say_over({**loan, "lender_term": "another yes"}, True)
        assert await reads() == loan
        await records.say_over(loan, True)
        over = await reads()
        assert over["over_at"] and over["revision"] == loan["revision"]
        await records.say_over(over, False)
        assert await reads() == loan
        await records.say_over(loan, True)
        again = await records.allow(project_ref=LIBRARY, tools={"search": D1}, expected_revision=1, **LOAN)
        assert again["over_at"] is None
    run(test)


def test_a_table_from_before_there_was_a_purpose_gets_the_column_and_keeps_its_records(run):
    async def test(records, where):
        loan = await records.allow(project_ref=LIBRARY, tools={"search": D1}, **LOAN)
        async with where["pool"].acquire() as connection:
            await connection.execute(f"ALTER TABLE {records._table} DROP COLUMN purpose")
        await records.ensure_schema()
        assert await records.read(project_ref=LIBRARY, loan_id=loan["loan_id"]) == loan
    run(test)


def test_several_accounts_of_one_service_stand_side_by_side_and_count_once(run):
    async def test(records, _where):
        wrong, most = accounts_loan.ProjectAccountLoanError, loans.MOST_TOOLS
        opened = lambda: records.open_in_project(LIBRARY)

        def put(name, tools=("search",), service="notes", **how):
            return records.allow(project_ref=LIBRARY, tools={tool: D1 for tool in tools}, **{
                **LOAN, "connector_id": name, "incarnation": name, "endpoint": f"https://{service}.example/mcp",
                "own_agents": True, "several": True, **how})
        first, second, third = await put("a"), await put("b"), await put("c", ("search", "write"))
        assert {one["loan_id"] for one in await opened()} == {first["loan_id"], second["loan_id"], third["loan_id"]}
        await records.end(project_ref=LIBRARY, loan_id=second["loan_id"], ended_by="ana", reason=accounts_loan.END_LENDER)
        assert len(await opened()) == 2, "one that ends leaves the others"
        again = await put("a", ("write",), expected_revision=1)
        assert again["loan_id"] == first["loan_id"] and len(await opened()) == 2, "the same account keeps its record"

        for number in range(loans.MAX_SERVERS - 1):
            await put(f"o{number}", service=f"other{number}")
        await put("d")   # one more record, but no more services
        await refuses("project_server_limit_reached", put("e", service="ninth"), wrong)
        lowered = next(one for one in await opened() if one["connector_id"] == "o0")
        await records.set_tools(project_ref=LIBRARY, loan_id=lowered["loan_id"], tools={}, changed_by="ana", expected_revision=1)
        await refuses("project_server_limit_reached", put("e", service="ninth"), wrong)   # open without a tool, it still counts

        held = loans.MAX_SERVERS - 2 + 2   # one tool at each other service but the lowered one; "search" and "write" here
        many = [f"tool-{number}" for number in range(most - held)]
        await put("f", many)
        await put("g", many)   # the same tools again are no more tools
        await refuses("project_server_too_many_tools", put("h", ["one-more"]), wrong)
        about = {"project_ref": LIBRARY, "lender_subject": "ana", "own_agents": True, "marks": MARKS,
                 "endpoint": "https://notes.example/mcp", "connector_id": "h"}
        assert await records.fits(tools=many, **about) and not await records.fits(tools=["one-more"], **about)

        for number in range(loans.MOST_ACCOUNTS):
            await put(f"bo{number}", lender_subject="bo")
        await refuses("project_server_accounts_limit_reached", put("bo-one-more", lender_subject="bo"), wrong)
        await refuses("project_server_accounts_limit_reached", put("bo-one-more", lender_subject="bo", own_agents=False), wrong)
        await put("bo0", lender_subject="bo", expected_revision=1)   # one that is there may change
        await put("bo-elsewhere", lender_subject="bo", service="other1")

        await put("s1", own_agents=False, several=False)
        with pytest.raises(wrong, match="^project_servers_moved$"):
            await put("s2", own_agents=False, several=False)   # of the project's own, one still ends the other
        assert await records.would_end(**{**about, "own_agents": False}) and not await records.would_end(several=True, **about)
    run(test)


def test_the_old_record_ends_in_the_step_of_the_new_one(run):
    async def test(records, where):
        put = lambda name, **how: records.allow(project_ref=LIBRARY, tools={"search": D1}, **{**LOAN, "connector_id": name, "endpoint": f"https://{name}.example/mcp", **how})
        full = [await put(f"mcp_{n}") for n in range(loans.MAX_SERVERS)]
        new = await put("mcp_new", replaces=full[0]["loan_id"])   # also where the project has as many as it may
        old = await records.read(project_ref=LIBRARY, loan_id=full[0]["loan_id"])
        assert old["ended_at"] is not None and (old["ended_by"], old["end_reason"]) == ("ana", accounts_loan.END_LENDER)
        with pytest.raises(accounts_loan.ProjectAccountLoanError):   # refused as a whole: the old one stays
            await put("mcp_new", replaces=full[1]["loan_id"], expected_revision=7)
        assert (await records.read(project_ref=LIBRARY, loan_id=full[1]["loan_id"]))["ended_at"] is None
        same = await put("mcp_new", replaces=new["loan_id"], expected_revision=1)
        assert same["loan_id"] == new["loan_id"] and same["ended_at"] is None
        await put("bens", lender_subject="ben", replaces=full[1]["loan_id"])
        assert (await records.read(project_ref=LIBRARY, loan_id=full[1]["loan_id"]))["end_reason"] == accounts_loan.END_ADMIN
        elsewhere = await records.allow(project_ref=CHOIR, tools={"search": D1}, **LOAN)
        await put("mcp_new", replaces=elsewhere["loan_id"], expected_revision=2)
        assert (await records.read(project_ref=CHOIR, loan_id=elsewhere["loan_id"]))["ended_at"] is None
    run(test)


def test_a_yes_ends_the_others_of_its_server_and_one_the_page_did_not_name_refuses_it(run):
    async def test(records, where):
        put = lambda who, name, **how: records.allow(project_ref=LIBRARY, tools={"search": D1},
                                                     **{**LOAN, "lender_subject": who, "connector_id": name, "incarnation": name, **how})
        reads = lambda loan: records.read(project_ref=LIBRARY, loan_id=loan["loan_id"])
        wrong = accounts_loan.ProjectAccountLoanError
        anas, other = await put("ana", "a"), await put("ana", "o", endpoint="https://other.example/mcp")
        await refuses("project_servers_moved", put("carl", "c"), wrong)
        assert (await reads(anas))["ended_at"] is None and len(await records.open_in_project(LIBRARY)) == 2, "refused as a whole"
        carls = await put("carl", "c", endpoint="https://notes.example/mcp/", named=[anas["loan_id"], "one that is over"])
        assert (await reads(anas))["end_reason"] == accounts_loan.END_ADMIN and not (await reads(other))["ended_at"]
        assert "server_mark" not in carls
        own = await put("dora", "d", own_agents=True)   # for a person's own agents only that person's records are in the way
        assert (await reads(carls))["ended_at"] is None and own["own_agents"]

        # a version of this app from before leaves the column empty, also when it changes a record that had a mark
        async with where["pool"].acquire() as connection:
            await connection.execute(f"UPDATE {records._table} SET incarnation='new sign-in' WHERE loan_id=$1", carls["loan_id"])
            for _ in range(2):
                await refuses("project_server_unmarked", put("ana", "e", named=[carls["loan_id"]]), wrong)
                await connection.execute(f"UPDATE {records._table} SET server_mark=NULL WHERE loan_id=$1", carls["loan_id"])
        assert [one["loan_id"] for one in await records.unmarked(LIBRARY, MARKS)] == [carls["loan_id"]]
        about = {"loan_id": carls["loan_id"], "marks": MARKS, "endpoint": LOAN["endpoint"]}
        await records.mark(incarnation="another", **about)
        assert await records.unmarked(LIBRARY, MARKS), "not the one it was read for"
        await records.mark(incarnation="new sign-in", **about)
        assert await records.unmarked(LIBRARY, MARKS) == [] and (await reads(carls))["revision"] == carls["revision"]
        assert len(await records.unmarked(LIBRARY, loans.ServerMarks(secret="new", project_ref=LIBRARY))) == 3

        # many at once, each having looked before: exactly one is left
        async def one(who):
            for _ in range(20):
                there = [row["loan_id"] for row in await records.open_in_project(LIBRARY) if not row["own_agents"]]
                try:
                    return await put(who, "x", named=there)
                except wrong as moved:
                    assert str(moved) == "project_servers_moved"
        await asyncio.gather(*(one(f"p{n}") for n in range(6)))
        assert len([row for row in await records.open_in_project(LIBRARY) if not row["own_agents"]]) == 2   # and the other server
    run(test)


def test_after_a_change_of_the_secret_two_shared_yeses_are_never_open(run):
    async def test(records, where):
        put = lambda who, marks, **how: records.allow(project_ref=LIBRARY, tools={"search": D1}, **{
            **LOAN, "lender_subject": who, "connector_id": who, "incarnation": who, "marks": marks, **how})
        opened = lambda: records.open_in_project(LIBRARY)
        wrong = accounts_loan.ProjectAccountLoanError
        new = loans.ServerMarks(secret="n" * 40, project_ref=LIBRARY)
        anas = await put("ana", MARKS)
        for named in ((), [anas["loan_id"]]):   # her server isn't read yet: nothing begins beside it, whatever a page says
            await refuses("project_server_unmarked", put("ben", new, named=named), wrong)
            await refuses("project_server_unmarked", records.would_end(
                project_ref=LIBRARY, lender_subject="ben", connector_id="ben", own_agents=False, marks=new, endpoint=LOAN["endpoint"]), wrong)
        assert [one["loan_id"] for one in await opened()] == [anas["loan_id"]]
        await records.mark(loan_id=anas["loan_id"], incarnation="ana", marks=new, endpoint=LOAN["endpoint"])
        await refuses("project_servers_moved", put("ben", new), wrong)
        bens = await put("ben", new, named=[anas["loan_id"]])
        assert [one["loan_id"] for one in await opened()] == [bens["loan_id"]]
        # and with the first secret set again, or two processes that hold different ones for a while
        await refuses("project_server_unmarked", put("ana", MARKS, named=[bens["loan_id"]]), wrong)
        await asyncio.gather(put("cleo", new, named=[bens["loan_id"]]), put("dora", MARKS, named=[bens["loan_id"]]),
                             return_exceptions=True)
        assert len(await opened()) == 1
    run(test)


def test_the_record(run):
    async def test(records, where):
        wrong = accounts_loan.ProjectAccountLoanError
        first = await records.allow(project_ref=LIBRARY, tools={"search": D1, "Add note": D1}, **LOAN)
        await refuses("project_account_revision_conflict", records.allow(project_ref=LIBRARY, tools={"search": D1}, **LOAN), wrong)
        again = await records.allow(project_ref=LIBRARY, tools={"search": D2}, expected_revision=1, **LOAN)
        assert again["loan_id"] == first["loan_id"] and again["tools"] == {"search": D2}
        assert again["tools_allowed"] == {"search": D2}   # what an earlier yes named is over
        change = dict(project_ref=LIBRARY, loan_id=first["loan_id"], changed_by="ben", expected_revision=2)
        for more in ({"search": D1}, {"search": D2, "Add note": D1}):
            await refuses("lender_must_allow", records.set_tools(tools=more, **change), wrong)
        assert (await records.set_tools(tools={}, **change))["tools"] == {}
        # after a new sign-in only what this yes names was ever allowed
        new = await records.allow(project_ref=LIBRARY, tools={"search": D2}, expected_revision=3, **{**LOAN, "incarnation": "second"})
        assert new["tools_allowed"] == {"search": D2}
        assert await records.read(project_ref=CHOIR, loan_id=first["loan_id"]) is None
        other = loans.PostgresProjectServerLoans(**where, application="another")
        assert await other.read(project_ref=LIBRARY, loan_id=first["loan_id"]) is None
        await records.allow(project_ref=CHOIR, tools={"search": D1}, **LOAN)
        assert await records.end_server(lender_subject="ben", connector_id="mcp_1", ended_by="ben") == 0
        assert await records.end_server(lender_subject="ana", connector_id="mcp_1", ended_by="ana") == 2
        ended = await records.read(project_ref=LIBRARY, loan_id=first["loan_id"])
        assert ended["ended_at"] and ended["end_reason"] == accounts_loan.END_ACCOUNT
        await refuses("project_account_loan_ended", records.set_tools(tools={}, **{**change, "expected_revision": 5}), wrong)
        assert await records.open_in_project(LIBRARY) == [] == await records.open_of_lender("ana")
    run(test)


def test_the_record_keeps_whether_the_server_takes_the_sign_in(run):
    async def test(records, where):
        loan = await records.allow(project_ref=LIBRARY, tools={"search": D1}, **LOAN)
        assert loan["sign_in_refused_at"] is None

        async def after(refused, incarnation="first", by=records):
            await by.sign_in_refused(loan_id=loan["loan_id"], incarnation=incarnation, refused=refused)
            return await records.read(project_ref=LIBRARY, loan_id=loan["loan_id"])
        assert (await after(True, "another sign-in"))["sign_in_refused_at"] is None
        assert (await after(True, by=loans.PostgresProjectServerLoans(**where, application="another")))["sign_in_refused_at"] is None
        first = await after(True)
        assert first["sign_in_refused_at"] and first["revision"] == loan["revision"]
        assert (await after(True))["sign_in_refused_at"] == first["sign_in_refused_at"], "since when, not when last"
        assert (await after(False))["sign_in_refused_at"] is None
        await after(True)
        again = await records.allow(project_ref=LIBRARY, tools={"search": D1}, expected_revision=1, **LOAN)
        assert again["sign_in_refused_at"] is None
    run(test)


def test_what_the_lender_said_last_is_the_limit_for_everybody_else(run):
    both, one = {"search": D1, "Add note": D1}, {"search": D1}

    async def test(records, _where):
        async def set_by(who, tools):
            nonlocal now
            now = await records.set_tools(project_ref=LIBRARY, loan_id=now["loan_id"], tools=tools, changed_by=who,
                                          expected_revision=now["revision"])
            return now["tools"], now["tools_allowed"]

        async def may_not(who, tools):
            await refuses("lender_must_allow", set_by(who, tools), accounts_loan.ProjectAccountLoanError)

        now = await records.allow(project_ref=LIBRARY, tools=both, **LOAN)
        assert await set_by("ben", {}) == ({}, both) and await set_by("ben", both) == (both, both)   # within the yes
        assert await set_by("ana", one) == (one, one)
        await may_not("ben", both)
        await may_not("ana", both)   # more than before is a new yes, for its lender too
        now = await records.allow(project_ref=LIBRARY, tools=both, expected_revision=now["revision"], **LOAN)
        assert await set_by("ben", {}) == ({}, both)
        assert await set_by("ana", {}) == ({}, {})   # off already, and her word still counts
        await may_not("ben", one)
        now = await records.allow(project_ref=LIBRARY, tools=both, expected_revision=now["revision"], **LOAN)
        now = await records.allow(project_ref=LIBRARY, tools=one, expected_revision=now["revision"], **LOAN)
        await may_not("ben", both)
    run(test)


def test_no_more_servers_than_may_be_also_when_two_are_allowed_at_once(run):
    async def test(records, _where):
        done = await asyncio.gather(*(records.allow(project_ref=LIBRARY, tools={"search": D1}, **{**LOAN, "connector_id": f"mcp_{n}",
                                                                                           "endpoint": f"https://n{n}.example/mcp"})
                                      for n in range(loans.MAX_SERVERS + 2)), return_exceptions=True)
        assert [str(one) for one in done if isinstance(one, Exception)] == ["project_server_limit_reached"] * 2
    run(test)


def test_the_tools_are_counted_together_also_when_two_yeses_come_at_once(run):
    async def test(records, _where):
        wrong, most = accounts_loan.ProjectAccountLoanError, loans.MOST_TOOLS

        def allow(number, count, **more):
            return records.allow(project_ref=LIBRARY, tools={f"tool-{one}": D1 for one in range(count)},
                                 **{**LOAN, "connector_id": f"mcp_{number}", "endpoint": f"https://n{number}.example/mcp", **more})
        done = await asyncio.gather(*(allow(n, most // 2) for n in range(4)), return_exceptions=True)
        assert [str(one) for one in done if isinstance(one, Exception)] == ["project_server_too_many_tools"] * 2
        first, second = await records.open_in_project(LIBRARY)
        number = int(first["connector_id"].removeprefix("mcp_"))
        now = await allow(number, most // 2 - 1, expected_revision=1)   # its own aren't counted twice
        await records.set_tools(project_ref=LIBRARY, loan_id=second["loan_id"], tools={}, changed_by="ben", expected_revision=1)
        await refuses("project_server_too_many_tools", allow(9, 2), wrong)   # set lower, but still allowed
        assert (await records.open_in_project(LIBRARY))[0]["revision"] == now["revision"], "a refused yes ends nothing"
        assert (await allow(9, most, own_agents=True))["own_agents"]   # counted apart
        assert (await allow(9, most, own_agents=True, lender_subject="ben"))["own_agents"]
        await records.end(project_ref=LIBRARY, loan_id=second["loan_id"], ended_by="ana", reason=accounts_loan.END_LENDER)
        assert (await allow(10, most // 2 + 1))["revision"] == 1   # what ended makes room
    run(test)


def test_as_many_of_the_projects_and_as_many_of_each_persons_own(run):
    async def test(records, _where):
        wrong = accounts_loan.ProjectAccountLoanError

        def allow(number, who="ana", **more):
            return records.allow(project_ref=LIBRARY, tools={"search": D1},
                                 **{**LOAN, "lender_subject": who, "connector_id": f"mcp_{number}",
                                    "endpoint": f"https://n{number}.example/mcp", **more})
        most = loans.MAX_SERVERS
        for number in range(most):
            assert (await allow(number, own_agents=True))["own_agents"] is True
        await refuses("project_server_limit_reached", allow(most, own_agents=True), wrong)
        assert (await allow(1, who="ben", own_agents=True))["own_agents"]   # another person's own don't count
        for number in range(100, 100 + most):
            assert (await allow(number))["own_agents"] is False
        # a yes for the other kind takes the place of the first, and counts where it goes
        await refuses("project_server_limit_reached", allow(0, expected_revision=1), wrong)
        [mine] = [loan for loan in await records.open_of_lender("ben")]
        shared = await records.end(project_ref=LIBRARY, loan_id=(await allow(100, expected_revision=1))["loan_id"], ended_by="ana",
                                   reason=accounts_loan.END_LENDER)
        assert shared["ended_at"]
        changed = await allow(1, who="ben", expected_revision=1)
        assert changed["loan_id"] != mine["loan_id"] and changed["own_agents"] is False and changed["revision"] == 1
        before = await records.read(project_ref=LIBRARY, loan_id=mine["loan_id"])
        assert before["ended_at"] and before["own_agents"] and before["end_reason"] == accounts_loan.END_LENDER
        assert [loan["loan_id"] for loan in await records.open_of_lender("ben")] == [changed["loan_id"]]
    run(test)


@pytest.mark.parametrize("said, services, tools", [
    (None, 20, 160), ([], 20, 160), ({"services": 0, "tools": -1}, 20, 160), ({"services": True, "tools": "all"}, 20, 160),
    ({"services": 30, "tools": 200}, 30, 200), ({"services": 3}, 3, 160), ({"tools": 400}, 20, 255)])
def test_a_slip_in_the_two_numbers_opens_nothing_and_no_number_makes_a_list_too_long(said, services, tools):
    config = people.ProjectServersConfig.read({"project_servers": {"limits": said}})
    assert (config.services, config.tools) == (services, tools)


def test_whoever_runs_the_server_sets_how_many_and_each_limit_has_its_own_refusal(run):
    async def test(_records, where):
        wrong = accounts_loan.ProjectAccountLoanError
        records = loans.PostgresProjectServerLoans(**where, application="board", services=2, tools=5)

        def allow(number, count, **more):
            return records.allow(project_ref=LIBRARY, tools={f"tool-{one}": D1 for one in range(count)},
                                 **{**LOAN, "connector_id": f"mcp_{number}", "endpoint": f"https://n{number}.example/mcp", **more})

        def room(services, count):
            return {"services": {"used": services, "most": 2}, "tools": {"used": count, "most": 5}}
        assert await records.room(LIBRARY) == room(0, 0)
        first = await allow(1, 3)
        await refuses("project_server_too_many_tools", allow(2, 3), wrong)
        await allow(2, 2)
        await refuses("project_server_limit_reached", allow(3, 1), wrong)
        await allow(4, 1, own_agents=True)
        assert await records.room(LIBRARY) == room(2, 5)
        assert await records.room(LIBRARY, own_of="ana") == room(1, 1) and await records.room(LIBRARY, own_of="ben") == room(0, 0)
        await records.set_tools(project_ref=LIBRARY, loan_id=first["loan_id"], tools={}, changed_by="ben", expected_revision=1)
        assert await records.room(LIBRARY) == room(2, 5), "set lower, but still allowed"
        lower = loans.PostgresProjectServerLoans(**where, application="board", services=1, tools=1)
        assert len(await lower.open_in_project(LIBRARY)) == 3, "a lower number takes nothing away"
        assert (await lower.room(LIBRARY))["services"] == {"used": 2, "most": 1}
        await refuses("project_server_limit_reached", lower.allow(project_ref=LIBRARY, tools={"search": D1}, **{
            **LOAN, "connector_id": "mcp_5", "endpoint": "https://n5.example/mcp"}), wrong)
    run(test)


@pytest.mark.parametrize("own_agents", [False, True])
def test_a_yes_that_is_over_leaves_its_place_and_a_new_yes_counts_again(run, own_agents):
    async def test(_records, where):
        wrong = accounts_loan.ProjectAccountLoanError
        records = loans.PostgresProjectServerLoans(**where, application="board", services=2, tools=5)

        def allow(number, **more):
            return records.allow(project_ref=LIBRARY, tools={"search": D1}, own_agents=own_agents, **{
                **LOAN, "connector_id": f"mcp_{number}", "endpoint": f"https://n{number}.example/mcp", **more})

        async def used():
            return (await records.room(LIBRARY, own_of="ana" if own_agents else ""))["services"]["used"]
        first = await allow(1)
        await allow(2)
        await refuses("project_server_limit_reached", allow(3), wrong)
        await records.say_over(first, True)
        assert await used() == 1
        await allow(3)
        assert await used() == 2
        await refuses("project_server_limit_reached", allow(1, expected_revision=1, lender_term="term-2"), wrong)
        third = (await records.open_of_lender("ana"))[-1]
        await records.end(project_ref=LIBRARY, loan_id=third["loan_id"], ended_by="ana", reason=accounts_loan.END_LENDER)
        again = await allow(1, expected_revision=1, lender_term="term-2")
        assert (again["loan_id"], again["over_at"]) == (first["loan_id"], None) and await used() == 2
    run(test)


@pytest.mark.parametrize("own_agents", [False, True])
@pytest.mark.parametrize("first_standing", ["resumed", "ended", "unavailable"])
def test_admission_checks_marked_sharing_after_the_project_reopens(run, world, own_agents, first_standing):
    async def test(_records, where):
        world.records = loans.PostgresProjectServerLoans(**where, application="board", services=2)
        first = await world.add("https://first.example/mcp")
        second = await world.add("https://second.example/mcp")
        third = await world.add("https://third.example/mcp")
        if own_agents:
            world.modes = {connector.endpoint: "own" for connector in (first, second, third)}
        first_name = await world.people._name(first)

        async def allow(connector):
            tools = {tool.name: tool.descriptor_digest for tool in connector.tools if tool.name == "search"}
            await world.people.open(owner="ana", session="s", project_ref=LIBRARY,
                                    connector_id=connector.connector_id, tools=tools, own_agents=own_agents)
            [loan_id] = (await world.yes())["loans"]
            return await world.records.read(project_ref=LIBRARY, loan_id=loan_id)

        old_first = await allow(first)
        old_second = await allow(second)
        default_standing = world.standing

        async def completed(asked):
            return [""] * len(asked)

        world.standing = completed
        assert (await world.people.mine(owner="ana", project_ref=LIBRARY))["loans"] == []

        async def reopened(asked):
            if first_standing == "unavailable":
                raise ConnectionError("project host unavailable")
            return ["" if first_standing == "ended" and one["service"] == first_name else term
                    for one, term in zip(asked, await default_standing(asked), strict=True)]

        world.standing = reopened
        if first_standing == "ended":
            assert (await allow(third))["over_at"] is None
        else:
            await refuses("project_server_limit_reached", allow(third), accounts_loan.ProjectAccountLoanError)
        current = {row["loan_id"]: row for row in await world.records.open_in_project(LIBRARY)}
        assert old_first["loan_id"] in current and old_second["loan_id"] in current
        if first_standing == "resumed":
            assert all(row["over_at"] is None for row in current.values())

    run(test)


def test_a_version_that_knows_nothing_of_own_agents_does_not_find_such_a_row(run):
    """Going back must not open a person's own server to the whole project. These are the questions of the version before,
    word for word: what a project's agents find, one record, and its end."""
    async def test(records, where):
        own = await records.allow(project_ref=LIBRARY, tools={"search": D1}, own_agents=True, **LOAN)
        shared = await records.allow(project_ref=LIBRARY, tools={"search": D1}, **{**LOAN, "connector_id": "mcp_2"})
        assert (own["application"], own["own_agents"]) == ("board", True) and (shared["application"], shared["own_agents"]) == ("board", False)
        assert {one["loan_id"] for one in await records.open_in_project(LIBRARY)} == {own["loan_id"], shared["loan_id"]}
        async with where["pool"].acquire() as connection:
            found = await connection.fetch(
                f"SELECT * FROM {records._table} WHERE application=$1 AND project_ref=$2 AND ended_at IS NULL ORDER BY opened_at, loan_id",
                "board", LIBRARY)
            assert [row["loan_id"] for row in found] == [shared["loan_id"]]
            assert await connection.fetchrow(
                f"SELECT * FROM {records._table} WHERE project_ref=$1 AND loan_id=$2 AND application=$3 ",
                LIBRARY, own["loan_id"], "board") is None
            await connection.execute(
                f"""UPDATE {records._table} SET ended_at=NOW(), ended_by=$3, end_reason=$4, revision=revision+1
                    WHERE project_ref=$1 AND loan_id=$2 AND application=$5 AND ended_at IS NULL""",
                LIBRARY, own["loan_id"], "ana", "lender_no_longer_admin", "board")
        assert not (await records.read(project_ref=LIBRARY, loan_id=own["loan_id"]))["ended_at"], "after going forward it is as it was"
        await records.sign_in_refused(loan_id=own["loan_id"], incarnation="first", refused=True)
        assert (await records.read(project_ref=LIBRARY, loan_id=own["loan_id"]))["sign_in_refused_at"]
        with pytest.raises(accounts_loan.ProjectAccountLoanError):
            loans.PostgresProjectServerLoans(**where, application="board#own-agents")
    run(test)


def test_a_question_about_a_server_isnt_found_by_the_page_for_accounts(run):
    async def test(_records, where):
        made = {name: questions.PostgresProjectAccountQuestions(**where, application=name) for name in ("board", people.questions_of("board"))}
        for one in made.values():
            await one.ensure_schema()
        name = await made["board#servers"].ask(project_ref=LIBRARY, owner_subject="ana", session="s", accounts=[{
            "provider_id": "mcp_server", "account_id": "mcp_1", "incarnation": "a" * 64, "rights": [f"tool:{D1}"], "expected_revision": 0}])
        assert await made["board"].read(name, owner_subject="ana", session="s") is None
        found = await made["board#servers"].take(name, owner_subject="ana", session="s")
        assert list(found["accounts"][0]["rights"]) == [f"tool:{D1}"]
    run(test)


async def described(world, by_tool=False):
    binding = await world.binding()
    if not by_tool:
        return await binding.gateway.describe_access(binding.caller)
    return (await binding.gateway.call_tool(binding.caller, tool_name="connection_hub_access_describe", arguments={},
                                            invocation_id="one")).result.structured_content


@pytest.mark.parametrize("by_tool", [False, True])
def test_an_agent_is_told_the_address_of_its_services_and_never_whose_they_are(world, by_tool):
    async def body():
        assert (await described(world, by_tool))["project_services"] == []
        loan = await world.lend(names=("search",))
        told = await described(world, by_tool)
        assert (await world.listed())[1]["search"].route.resource_id == f"connection-hub:project-server:{loan['loan_id']}"
        mark = told["project_services"][0].pop("account")
        assert len(mark) == 12 and mark not in (loan["loan_id"] + loan["incarnation"]) and mark.isalnum()
        assert told["project_services"] == [
            {"resource": f"connection-hub:project-server:{loan['loan_id']}", "address": "https://notes.example", "state": "ready", "tools": ["search"], "more": 0}]
        assert "Our notes" not in repr(told) and "ana" not in repr(told["project_services"]) and KEY not in repr(told)
    go(body())


def test_the_mark_of_a_service_stays_until_its_calls_go_to_another_account(world):
    async def body():
        async def mark():
            [one] = (await described(world))["project_services"]
            return one["account"]
        loan = await world.lend(names=("search",))
        first = await mark()
        world.server.no_list = ConnectionError("notes.example")
        assert await mark() == first, "away is no other account"
        world.server.no_list = None
        world.records.rows[loan["loan_id"]]["incarnation"] = "another sign-in"
        assert await mark() != first
    go(body())


def test_a_service_whose_sign_in_is_over_is_named_and_one_that_is_away_too(world):
    async def body():
        await world.lend()
        world.server.no_list = RemoteMCPConnectorConflict("connector_oauth_reauthorization_required")
        [one] = (await described(world))["project_services"]
        assert (one["address"], one["state"], one["tools"], one["more"]) == ("https://notes.example", "needs_sign_in", [], 0)
        world.server.no_list = ConnectionError("notes.example")
        [one] = (await described(world))["project_services"]
        assert one["state"] == "unavailable"
        world.server.no_list = None
        world.switch = "off"
        assert (await described(world))["project_services"] == []
    go(body())


def test_when_the_services_cannot_be_read_nothing_is_said_of_them(world, monkeypatch):
    async def body():
        await world.lend()

        async def down(_project_ref):
            raise ConnectionError("db.example")
        monkeypatch.setattr(world.records, "open_in_project", down)
        assert "project_services" not in await described(world)
    go(body())


def test_a_service_with_many_tools_names_five_and_counts_the_rest(world):
    async def body():
        new, old = canonical_digest("new"), canonical_digest("old")
        found = SimpleNamespace(tools=[SimpleNamespace(name=f"tool_{at}", descriptor_digest=new) for at in range(8)])

        class Door:
            def ask_together(self, _loans):
                pass

            async def open_servers(self, **_):
                return [{"incarnation": "i", "loan_id": "l", "tools": {f"tool_{at}": new if at else old for at in range(8)}, "revision": 1}]

            async def not_used(self, _loan):
                return ""

            async def tools_of(self, _loan, *, now, answer_seconds):
                return "Company", found

            async def closed_here(self, _loan):
                return frozenset()

            async def address(self, _loan):
                return "https://notes.example/mcp"
        provider = tools.ProjectServerTools(door=Door())
        assert await provider.services() is None   # nothing read yet
        await provider.entries_for(world.card(), room=100)
        [one] = await provider.services()
        assert (len(one["tools"]), one["more"], "tool_0" in one["tools"]) == (5, 2, False)
    go(body())
