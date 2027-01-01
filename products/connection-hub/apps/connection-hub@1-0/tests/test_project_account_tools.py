"""An agent finds its project's accounts in the gateway's list and reads a document: the whole way, with a false Google."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import replace
from types import SimpleNamespace

import httpx
import pytest

import test_delegated_gateway_host as host_tests
from connection_hub.delegated_credentials.cards.model import CARD_KIND_AUTOMATION, ControlCardBinding
from connection_hub.delegated_gateway import DelegatedGatewayError
from connection_hub.delegated_to_kdcube.models import ConnectedAccount
from hub_services import hub_service

tools, documents = hub_service("project_account_tools"), hub_service("project_account_documents")
use, loan_rules = hub_service("project_account_use"), hub_service("project_account_loan")
host = host_tests._module()

A, B = "a" * 32, "b" * 32
DOCUMENT = "1" * 40
READ, KEY, SECOND_KEY = "docs:read", "secret-key-one", "secret-key-two"


def google_says(text, title="Opening hours"):
    """A document of one paragraph, as Google's Docs service answers it."""
    return httpx.Response(200, json={"title": title, "tabs": [{"documentTab": {"body": {"content": [
        {"paragraph": {"elements": [{"textRun": {"content": text}}]}}]}}}]})


class World:
    """Ana lets the library use her account. Owner-1's agent reads."""

    def __init__(self):
        self.card = replace(host_tests._read_card(), control_card=ControlCardBinding(
            control_id="c", issuer_ref="library", issuer_kind="application"))
        self.choice, self.offered, self.away = None, frozenset({READ}), False
        self.loans = {A: self.loan(A, "acc-1")}
        self.accounts = {"acc-1": self.account("acc-1", "team@library.example"),
                         "acc-2": self.account("acc-2", "events@library.example"),
                         "acc-9": self.account("acc-9", "ana.private@home.example")}
        self.rows, self.keys, self.marked, self.asked = [], [KEY, SECOND_KEY], [], []
        self.google = lambda request: google_says("Open on Sundays")
        self.seconds, self.listed = 25.0, {"library"}
        self.allows = (READ,)   # the rights the project itself has
        self.claims, self.claim_of = [], lambda _provider, right: right

    @staticmethod
    def loan(loan_id, account_id):
        return {"loan_id": loan_id, "project_ref": "library", "lender_subject": "ana", "provider_id": "google",
                "account_id": account_id, "incarnation": "first", "rights": (READ,), "rights_allowed": (READ,),
                "lender_term": "term-1", "ended_at": None}

    @staticmethod
    def account(account_id, email):
        return ConnectedAccount(account_id=account_id, provider_id="google", external_subject="10042", email=email,
                                claims=(READ,), credential_id="key-1", incarnation="first")

    async def read(self, *, project_ref, loan_id):
        found = self.loans.get(loan_id)
        return found if found and found["project_ref"] == project_ref else None

    async def open_in_project(self, project_ref):
        return [loan for loan in self.loans.values() if loan["project_ref"] == project_ref and not loan["ended_at"]]

    async def write(self, *, loan, refused="", letters=False, **row):
        self.rows.append((loan["loan_id"], row["operation"], refused))

    async def composition(self, access_id, client_id):
        caller = SimpleNamespace(card_kind=CARD_KIND_AUTOMATION, source=self.card.source, grantor_subject="owner-1", client_id=client_id, resource_grants={},
                                 access_id=access_id, control_card=self.card.control_card)
        control = SimpleNamespace(resource_grants={"door": self.allows}, composition_mode="and", properties={})
        return SimpleNamespace(caller_card=caller, control_card=control)

    async def chosen(self, card):
        if self.away:
            raise ConnectionError("db.library.example")
        return self.choice

    async def no(self, *_):
        return False

    async def role(self, *_, agent_card):
        return use.LenderRole(True, "term-1")

    async def account_of(self, subject, _provider, account_id):
        assert subject == "ana"
        return self.accounts.get(account_id)

    def client_of(self, subject):
        assert subject == "ana"   # never the agent's own person

        async def ensure_claim(*, provider_id, claim, account_id, force_refresh):
            self.claims.append(claim)
            key = self.keys[1 if force_refresh else 0]
            handle = SimpleNamespace(credential={"access_token": key} if key else {})
            return SimpleNamespace(ok=bool(key), credential=handle)

        async def mark(account_id):
            self.marked.append(account_id)
        return SimpleNamespace(ensure_claim=ensure_claim, mark_account_auth_failure=mark)

    def accounts_of(self, subject):
        async def get_account(account_id):
            return await self.account_of(subject, "", account_id)
        return SimpleNamespace(get_account=get_account)

    async def answer(self, request):
        self.asked.append(request)
        reply = self.google(request)
        return await reply if asyncio.iscoroutine(reply) else reply

    async def binding(self):
        door = use.ProjectAccountDoor(
            loans=self, trace=self, composition=self.composition, lender_role=self.role, account=self.account_of,
            claim_of=self.claim_of, chosen=self.chosen, asks_each_time=self.no, offered=self.offered,
            counts_for=self.listed.__contains__)
        entry = tools.ProjectAccountTools(
            door=door, chosen=self.chosen, accounts_of=self.accounts_of, seconds=self.seconds,
            counts_for=self.listed.__contains__,
            tools=(documents.GoogleDocumentTool(door=door, client_of=self.client_of, claim_of=self.claim_of,
                                                transport=httpx.MockTransport(self.answer)),))

        async def nothing(**_):
            return {"status_code": 200, "body": json.dumps({"result": {"tools": []}}).encode()}
        return await host.build_hosted_gateway_binding(
            request=host_tests._request(), access_service=host_tests._AccessService(self.card),
            remote_mcp_service=SimpleNamespace(), invocation_policy_service=SimpleNamespace(), tenant="tenant-1",
            project="project-1", connections={}, managed_dispatch=nothing, project_accounts=entry)

    async def named(self):
        binding = await self.binding()
        listed = await binding.gateway.list_tools(binding.caller)
        return binding, {tool.route.operation: tool.name for tool in listed if tool.route is not None}

    async def call(self, operation="read_google_document", /, **arguments):
        binding, names = await self.named()
        done = await binding.gateway.call_tool(binding.caller, tool_name=names[operation], arguments=arguments,
                                               invocation_id="one")
        return done.result.structured_content

    def reads(self, **arguments):
        return asyncio.run(self.call(**{"document": DOCUMENT, **arguments}))


@pytest.fixture
def world():
    return World()


def test_the_agent_reads_one_document_through_the_lenders_account(world):
    answer = world.reads()
    assert (answer["ok"], answer["text"], answer["text_cut"], answer["account"]) == (
        True, "Open on Sundays", False, f"pa_{A}")
    [asked] = world.asked
    assert (asked.method, asked.url.path) == ("GET", f"/v1/documents/{DOCUMENT}")
    assert asked.headers["Authorization"] == f"Bearer {KEY}"
    assert world.rows == [(A, "read_google_document", "")]


def test_the_list_names_only_the_projects_accounts(world):
    world.loans[B] = {**world.loan(B, "acc-9"), "project_ref": "choir"}
    answer = asyncio.run(world.call("list_project_accounts"))
    assert answer["accounts"] == [{"account": f"pa_{A}", "service": "google", "address": "team@library.example",
                                   "may": [READ], "state": "active"}]


def test_with_several_accounts_none_is_guessed(world):
    world.loans[B] = world.loan(B, "acc-2")
    answer = world.reads()
    assert answer["reason"] == "project_account_choose" and f"pa_{B} (events@library.example)" in answer["message"]
    assert not world.asked and not world.rows
    assert world.reads(account=f"pa_{B}")["ok"] is True
    world.loans.clear()
    assert world.reads()["reason"] == "project_account_none"


def test_a_mailbox_is_required_even_when_only_one_account_is_available():
    calls = []

    class MailSearch:
        name, title, description = "search_mail", "Search mail", "Search one mailbox."
        schema = {"type": "object", "required": ["account", "query"],
                  "properties": {"account": {"type": "string"}, "query": {"type": "string"}}}
        provider_ids, right = frozenset({"google", "icloud_mail"}), "mail:read"

        async def run(self, **call):
            calls.append(call)
            return {"messages": []}

    async def choices(**_):
        return [{**World.loan(A, "acc-1"), "provider_id": "icloud_mail"}]

    async def get_account(_):
        return SimpleNamespace(email="events@example.test", connected=True)

    entry = tools.ProjectAccountTools(
        door=SimpleNamespace(choices=choices), chosen=None,
        accounts_of=lambda _: SimpleNamespace(get_account=get_account), tools=(MailSearch(),), counts_for=bool)
    who = {"access_id": "test-card", "client_id": "test-client"}

    with pytest.raises(tools.ToolRefused) as refused:
        asyncio.run(entry._call(who, "search_mail", {"query": "event"}))
    assert refused.value.reason == "project_account_choose"
    assert f"pa_{A} (events@example.test)" in refused.value.message
    assert calls == []

    answer = asyncio.run(entry._call(who, "search_mail", {"account": f"pa_{A}", "query": "event"}))
    assert answer == {"account": f"pa_{A}", "messages": []}
    assert calls == [{**who, "account": f"pa_{A}", "arguments": {"query": "event"}}]


def test_a_project_that_never_allowed_an_account_has_an_empty_list_and_reads_nothing(world):
    world.allows = ()
    world.loans.clear()
    assert asyncio.run(world.call("list_project_accounts")) == {"ok": True, "accounts": []}
    assert world.reads()["reason"] == "project_account_none"
    world.loans[A] = world.loan(A, "acc-1")   # the project took the right back: neither listed nor read
    assert asyncio.run(world.call("list_project_accounts"))["accounts"] == []
    assert world.reads(account=f"pa_{A}")["reason"] == "project_does_not_allow_this" and not world.asked


def test_listed_then_switched_off_the_call_is_refused(world):
    async def test():
        binding, names = await world.named()
        assert "read_google_document" in names
        world.choice = False
        with pytest.raises(DelegatedGatewayError) as caught:   # the entry is gone from the Card's own view
            await binding.gateway.call_tool(binding.caller, tool_name=names["read_google_document"],
                                            arguments={"document": DOCUMENT}, invocation_id="one")
        assert caught.value.reason == "tool_not_in_current_card"
        assert "read_google_document" not in (await world.named())[1]
    asyncio.run(test())
    assert not world.asked


def test_an_agent_of_another_project_sees_no_tools_and_calls_none(world):
    async def test():
        binding, names = await world.named()
        world.listed.clear()   # taken off between the list and the call
        with pytest.raises(DelegatedGatewayError) as caught:
            await binding.gateway.call_tool(binding.caller, tool_name=names["read_google_document"],
                                            arguments={"document": DOCUMENT}, invocation_id="one")
        assert caught.value.reason == "tool_not_in_current_card"
        world.listed.add("choir")
        assert not {"read_google_document", "list_project_accounts"} & set((await world.named())[1])
    asyncio.run(test())
    assert not world.asked


def test_a_switch_that_cannot_be_read_costs_the_agent_only_these_tools(world, caplog):
    async def test():
        binding, names = await world.named()
        world.away = True
        view = await binding.gateway._cards.read_current(binding.caller)
        assert view is not None and tools.KIND not in {entry.kind for entry in view.resources}
        assert view.resources   # its own services stay
        with pytest.raises(DelegatedGatewayError) as caught:
            await binding.gateway.call_tool(binding.caller, tool_name=names["read_google_document"],
                                            arguments={"document": DOCUMENT}, invocation_id="one")
        assert caught.value.reason == "tool_not_in_current_card"
    asyncio.run(test())
    assert not world.asked and "library.example" not in caplog.text


def test_the_door_refuses_also_when_the_list_was_wrong(world):
    async def test():
        binding, names = await world.named()
        world.offered = frozenset()
        world.loans[A]["rights"] = ()
        done = await binding.gateway.call_tool(
            binding.caller, tool_name=names["read_google_document"],
            arguments={"document": DOCUMENT, "account": f"pa_{A}"}, invocation_id="one")
        assert done.result.is_error
        assert done.result.structured_content["reason"] == "project_account_right_not_given"
    asyncio.run(test())
    assert not world.asked and world.rows == [(A, "read_google_document", "project_account_right_not_given")]


def test_a_card_without_a_project_or_made_by_hand_gets_no_entry(world):
    world.card = replace(world.card, source="manual")
    assert asyncio.run(world.named())[1] == {}
    world.card = host_tests._read_card()
    assert asyncio.run(world.named())[1] == {}


def test_a_refused_key_is_renewed_once_and_decided_again(world):
    world.google = lambda request: (httpx.Response(401) if KEY in request.headers["Authorization"]
                                    else google_says("Hello"))
    assert world.reads()["text"] == "Hello"
    assert len(world.rows) == 2 and world.marked == []
    world.google = lambda request: httpx.Response(401, text="no")
    assert world.reads()["reason"] == "lender_must_sign_in_again"
    assert world.marked == ["acc-1"]


@pytest.mark.parametrize("status,reason,said", [
    (404, "notFound", "document_not_found"), (403, "forbidden", "document_not_allowed"),
    (403, "insufficientPermissions", "lender_must_allow_at_the_provider"),
    (403, "ACCESS_TOKEN_SCOPE_INSUFFICIENT", "lender_must_allow_at_the_provider"),
    (403, "SERVICE_DISABLED", "document_service_off"), (403, "accessNotConfigured", "document_service_off"),
    (403, "userRateLimitExceeded", "document_not_readable_now"),
    (500, "x", "document_not_readable_now"), (302, "x", "document_not_readable_now")])
def test_googles_no_gets_our_own_word(world, status, reason, said):
    world.google = lambda request: httpx.Response(status, headers={"Location": "https://elsewhere.example"}, json={
        "error": {"details" if reason.isupper() else "errors": [{"reason": reason}], "message": f"team@library.example {KEY}"}})
    answer = world.reads()
    assert answer["reason"] == said and "library.example" not in json.dumps(answer)
    assert len(world.asked) == 1   # a redirect is not followed: the key goes to one address


def test_a_very_large_document_is_refused_before_it_is_all_here(world):
    sent = []

    class Endless(httpx.AsyncByteStream):
        async def __aiter__(self):
            for _ in range(1_000):
                sent.append(1)
                yield b"x" * 100_000
    world.google = lambda request: httpx.Response(200, stream=Endless())
    assert world.reads()["reason"] == "document_too_large"
    assert len(sent) < 45


def test_a_request_google_does_not_take_is_our_fault_and_said_so(world, caplog):
    def refusing(request, status="INVALID_ARGUMENT"):
        return httpx.Response(400, json={"error": {"code": 400, "status": status, "message": f"team@library.example {KEY}"}})
    world.google = lambda request: refusing(request) if "fields" in request.url.params else google_says("Hello")
    assert world.reads()["text"] == "Hello" and len(world.asked) == 2   # only the list of parts: once more without it
    assert len(world.rows) == 1   # one call of the agent, decided once
    world.google = refusing
    answer = world.reads()
    assert answer["reason"] == "document_request_not_taken" and "not of the document or the account" in answer["message"]
    assert not answer["retryable"] and len(world.asked) == 4
    assert "400 INVALID_ARGUMENT" in caplog.text
    assert not any(secret in caplog.text + json.dumps(answer) for secret in ("library.example", KEY))
    world.google = lambda request: refusing(request, "FAILED_PRECONDITION")   # a file that is no Google document
    assert world.reads()["reason"] == "document_not_allowed" and len(world.asked) == 5


def test_an_answer_that_is_no_document_is_not_passed_on(world):
    for strange in (httpx.Response(200, text="<html>"), httpx.Response(200, json=[]), httpx.Response(200, json={"tabs": 1})):
        world.google = lambda request: strange
        assert world.reads()["reason"] == "document_not_readable_now"


def test_an_account_with_only_the_narrow_right_is_enough_and_one_with_the_wide_right_still_reads(world):
    world.claim_of = lambda _provider, right: "docs:open" if right == READ else right
    for held, asked_for in (("docs:open", "docs:open"), (READ, READ)):
        world.accounts["acc-1"] = replace(world.accounts["acc-1"], claims=(held,))
        assert world.reads()["ok"] is True
        assert world.claims.pop() == asked_for   # the key is fetched for what this account has, never for more
    world.accounts["acc-1"] = replace(world.accounts["acc-1"], claims=("gmail:read",))
    assert world.reads()["reason"] == "lender_must_allow_at_the_provider"
    assert not world.claims


def test_a_text_that_fills_the_answer_is_cut_and_says_so(world):
    world.google = lambda request: google_says("ж" * 450_000)
    answer = world.reads()
    assert answer["ok"] and answer["text_cut"] and len(json.dumps(answer)) < 1_000_000


def test_a_slow_google_ends_in_time_and_holds_nobody_up(world):
    world.seconds = 0.3

    async def slow(request):
        await asyncio.sleep(30)
    world.google = slow

    async def test():
        waits, going = [], True

        async def access_checks():
            while going:
                before = time.perf_counter()
                await asyncio.sleep(0.005)
                waits.append(time.perf_counter() - before)
        beside = asyncio.create_task(access_checks())
        answer = await world.call(document=DOCUMENT)
        going = False
        await beside
        return answer, waits
    answer, waits = asyncio.run(test())
    assert (answer["reason"], answer["retryable"]) == ("project_account_too_slow", True)
    assert len(waits) > 20 and max(waits) < 0.1


@pytest.mark.parametrize("arguments", [
    {"document": "https://evil.example/document/d/" + DOCUMENT}, {"document": "../" + DOCUMENT}, {"document": ""},
    {"document": DOCUMENT + "?alt=media"}, {"document": DOCUMENT, "operation": "create"}, {"document": 7}, {}])
def test_only_a_document_can_be_named(world, arguments):
    assert asyncio.run(world.call(**arguments))["ok"] is False
    assert not world.asked


@pytest.mark.parametrize("operation, arguments, name, wrong", [
    ("list_project_accounts", {"colour": "green"}, "colour", "unknown"),
    ("read_google_document", {"document": DOCUMENT, "colour": "green"}, "colour", "unknown"),
    ("read_google_document", {}, "document", "missing"), ("read_google_document", {"document": 7}, "document", "kind"),
    ("read_google_document", {"document": DOCUMENT, "account": 7}, "account", "kind")])
def test_a_call_whose_fields_dont_fit_hears_which_field(world, operation, arguments, name, wrong):
    async def test():
        binding, names = await world.named()
        return (await binding.gateway.call_tool(binding.caller, tool_name=names[operation], arguments=arguments, invocation_id="one")).result
    answer = asyncio.run(test())
    assert answer.is_error and answer.structured_content["reason"] == "project_server_fields_wrong"
    assert f'"{name}" ' in answer.structured_content["message"] and "green" not in answer.structured_content["message"]
    assert answer.own_refusal.to_public_dict() == {
        "reason": "project_server_fields_wrong", "fields": [{"name": name, "wrong": wrong}], "more": 0}
    assert world.asked == [] and world.rows == []


def test_an_address_as_people_copy_it(world):
    for path in (f"document/d/{DOCUMENT}/edit?tab=t.0#heading=h.1", f"document/u/0/d/{DOCUMENT}", f"document/d/{DOCUMENT}"):
        assert world.reads(document=f"https://docs.google.com/{path}")["document_id"] == DOCUMENT


def test_no_answer_and_no_log_holds_a_key(world, caplog):
    caplog.set_level(logging.DEBUG)

    def broken(request):
        raise httpx.ConnectError(f"{KEY} team@library.example")
    said = []
    for google in (broken, lambda _r: httpx.Response(401, text=KEY), lambda _r: google_says("fine")):
        world.google = google
        said.append(json.dumps(world.reads()))
    assert "project_accounts_unavailable" in said[0]
    for text in (*said, caplog.text):
        assert KEY not in text and SECOND_KEY not in text
    assert "library.example" not in caplog.text
