"""An agent that was given what others wrote (letters, messages, documents) sends nothing by itself any more, in no project: what it writes becomes a draft.
Nor does it post anything: a post has no draft, so its person posts it."""

from __future__ import annotations

import asyncio
import os
import sys
import uuid
from dataclasses import replace
from types import SimpleNamespace

import pytest

import test_platform_loans as one_account
from hub_services import hub_service
from test_platform_loans import go, tool
from test_project_mail_recipients import Post
from test_project_servers_entrypoint import module
from test_platform_servers import account, by_itself, listed, need, says

use = hub_service("project_account_use")
servers = hub_service("platform_servers")
LIBRARY = one_account.outside.LIBRARY


class Letters(Post):
    """``open`` reads a letter, ``fly`` sends, ``look`` drafts."""

    def __init__(self, folder):
        super().__init__(folder)
        needs = self.entry.needs
        self.ceiling = {"look", "fly", "open"}
        self.entry = replace(self.entry, tools=(*self.entry.tools, tool("open")), letters=("open",), readers=("open",), mail=("open",), drafts="look", needs={
            **needs, "look": replace(needs["look"], not_given=("filed",)), "open": replace(needs["look"], recipients=())})

    async def lend(self, names=("look", "fly", "open")):
        loan = await self.lend_kite(names)
        await self.allow(loan, recipients=["ana@example.com"])
        return loan


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.setattr(hub_service("each_time"), "A_SHARED_ACCOUNT_SENDS", True)
    return Letters(tmp_path)


def test_a_letter_and_another_text_are_written_down_apart(world):
    async def body():
        await world.lend()
        assert not (await world.try_it("open", text="1")).is_error and world.given == use.LETTER
        world.entry = replace(world.entry, mail=())   # the same tool of a kind that isn't a mailbox
        assert not (await world.try_it("open", text="1")).is_error and world.given == use.TEXT
    asyncio.run(body())


def names(world):
    return [name for _url, _access, name, _arguments in world.sent]


def test_who_read_a_letter_asks_too_and_its_owner_is_told_so(world):
    async def body():
        await world.lend()
        assert not (await world.approved(text="ana@example.com")).is_error
        assert not (await world.try_it("open", text="1")).is_error
        assert not (await world.approved(text="ana@example.com", note="after the letter")).is_error
        assert names(world) == ["fly", "open", "fly"] and [row["has_read"] for row in world.waiting.rows.values()] == [False, True]
    go(body())


def test_a_yes_after_a_letter_sends_and_drafts_nothing_when_the_program_brings_only_the_yes(world):
    async def body():
        await world.lend()
        await world.try_it("open", text="1")
        words = {"text": "ana@example.com"}
        name = (await world.try_it(**words)).structured_content["waiting"]["id"]
        seen = await world.for_owner().look(owner="ana", name=name, arguments=words)
        assert seen["has_read"] is True
        await world.for_owner().answer(owner="ana", name=name, answer="approve", mark=seen["mark"], arguments=words)
        surface = sys.modules[module.build_delegated_mcp_gateway_app.__module__]
        tool, binding = (await world.listed())[1]["fly"].name, await world.binding()
        binding.gateway.keep(**surface._kept_call({"params": {"_meta": {"connection_hub/waiting_id": name}}}))
        done = await binding.gateway.call_tool(binding.caller, tool_name=tool, arguments=words, invocation_id="two")
        assert not done.result.is_error and names(world) == ["open", "fly"] and world.waiting.rows[name]["state"] == "sent"
    go(body())


@pytest.fixture(params=["an older pb", "the stricter form"])
def drafts_only(request, world, monkeypatch):
    """After a letter only a draft is made: for a client that keeps no calls, and for every one once ``a_yes_is_enough`` is False."""
    if request.param == "the stricter form":
        monkeypatch.setattr(one_account.use.ProjectServerDoor, "a_yes_is_enough", False)
    else:
        world.keeps = False
    return world


def test_who_read_none_sends_and_who_read_one_only_drafts(world, monkeypatch):
    monkeypatch.setattr(one_account.use.ProjectServerDoor, "a_yes_is_enough", False)

    async def body():
        await world.lend()
        done = await world.approved(text="ana@example.com")
        assert not done.is_error and names(world) == ["fly"] and "sent" not in done.structured_content
        assert not (await world.try_it("open", text="1")).is_error
        done = await world.try_it("fly", text="ana@example.com")
        assert names(world) == ["fly", "open", "look"], "nothing leaves: the tool for drafts was called"
        said = done.structured_content
        assert not done.is_error and said["sent"] is False and said["message"].startswith("Not sent.") and said["draft"]["ok"] is True
        assert world.sent[-1][3]["text"] == "ana@example.com"
        assert world.rows[-1] == ("look", ""), "the record says what was done"
        assert not (await world.try_it("fly", text="ana@example.com")).is_error and names(world)[-1] == "look", "and it stays so"
    go(body())


@pytest.mark.parametrize("change", [
    lambda w, loan: w.ceiling.discard("look"),                                 # the project allows no drafts
    lambda w, loan: setattr(w, "entry", replace(w.entry, drafts=""))])          # the mailbox takes none
def test_without_a_way_to_draft_it_hears_why_and_nothing_is_written(drafts_only, change):
    world = drafts_only

    async def body():
        loan = await world.lend()
        await world.try_it("open", text="1")
        change(world, loan)
        said = await world.try_it("fly", text="ana@example.com")
        assert said.is_error and said.structured_content["reason"] == "project_mail_only_drafts" and names(world) == ["open"]
        assert "can't send mail yourself" in said.structured_content["message"]
    go(body())


def test_a_draft_the_person_never_allowed_is_not_made(drafts_only):
    world = drafts_only

    async def body():
        await world.lend(("fly", "open"))
        await world.try_it("open", text="1")
        said = await world.try_it("fly", text="ana@example.com")
        assert said.structured_content["reason"] == "project_mail_only_drafts" and names(world) == ["open"]
    go(body())


def test_a_draft_in_its_place_keeps_both_tools_limits(drafts_only):
    world = drafts_only

    async def body():
        await world.lend()
        await world.try_it("open", text="1")
        for asked, reason in (({"text": "x@evil.example"}, "project_mail_recipient_not_allowed"),
                              ({"text": "ana@example.com", "filed": True}, "project_server_argument_not_given"),
                              ({"text": "ana@example.com", "already": True}, "project_server_argument_not_given")):
            assert (await world.try_it("fly", **asked)).structured_content["reason"] == reason
        assert names(world) == ["open"]
    go(body())


def test_a_letter_is_given_only_when_that_is_kept_and_nothing_is_sent_when_it_can_not_be_read(world):
    async def body():
        await world.lend()
        world.trace_down = True
        assert (await world.try_it("open", text="1")).is_error and world.sent == [] and world.readers == set()
        world.trace_down = False

        async def away(**_):
            raise ConnectionError("db.example")
        world.had_letters = away
        said = await world.try_it("fly", text="ana@example.com")
        assert said.is_error and said.structured_content["retryable"] is True and world.sent == []
    go(body())


def test_a_refused_letter_and_another_agents_letter_change_nothing(world):
    async def body():
        loan = await world.lend()
        world.ceiling.discard("open")
        assert await world.try_it("open", text="1") is None, "it isn't in the agent's list"
        with pytest.raises(one_account.Refused, match="project_does_not_allow_this"):
            await world.door().call(access_id="a", client_id="c", loan_id=loan["loan_id"], tool="open", digest=loan["tools"]["open"], arguments={})
        assert world.readers == set()
        world.readers.update({"client:another", "session:m1:another", "session:another:s1"})
        assert not (await world.approved(text="ana@example.com")).is_error and names(world)[-1] == "fly"
        assert [row["has_read"] for row in world.waiting.rows.values()] == [False]
    go(body())


def test_what_it_read_in_one_project_counts_in_the_next_and_after_a_new_approval(drafts_only):
    """Its Card, and with it the client, is another one there. The session is the conversation that read."""
    world = drafts_only

    async def body():
        await world.lend()
        world.readers.update(use.names_of(SimpleNamespace(client_metadata={"client_metadata": world.given_to}), "client-of-the-choir"))
        done = await world.try_it("fly", text="ana@example.com")
        assert names(world) == ["look"] and done.structured_content["sent"] is False
    go(body())


def test_who_read_only_another_text_posts_with_a_yes_and_its_owner_hears_it_before(world):
    """A document can tell an agent what to write as well as a letter can."""
    async def only_text(**_):
        return frozenset({use.TEXT})

    async def body():
        needs = world.entry.needs
        world.entry = replace(world.entry, needs={**needs, "open": replace(needs["open"], publishes=True)})
        await world.lend()
        world.had_letters = only_text
        said = await world.try_it("open", text="Open on Sunday")
        assert said.structured_content["reason"] == "project_waits_for_owner" and world.sent == []
        assert [row["has_read"] for row in world.waiting.rows.values()] == [True], "its owner is told"
        assert not (await world.approved(text="ana@example.com")).is_error and names(world) == ["fly"]
        assert [row["has_read"] for row in world.waiting.rows.values()] == [True, True]
    go(body())


def test_who_read_a_letter_posts_nothing_unasked_in_whichever_project_and_is_told_why(world, monkeypatch):
    """The post is of another service than the mailbox: its entry has no tool that reads letters."""
    async def body():
        world.entry = replace(world.entry, letters=(), drafts="", needs={
            **world.entry.needs, "look": replace(world.entry.needs["open"], publishes=True), "open": world.entry.needs["open"]})
        await world.lend(("look", "open"))
        assert not (await world.approved("look", text="Open on Sunday")).is_error and names(world) == ["look"], "who read none posts"
        assert not (await world.try_it("open", text="1")).is_error and world.readers == set(), "what isn't a letter changes nothing"
        world.readers.update(use.names_of(SimpleNamespace(client_metadata={"client_metadata": world.given_to}), "client-of-the-choir"))
        said = await world.try_it("look", text="Open on Sunday")
        assert said.structured_content["reason"] == "project_waits_for_owner" and names(world) == ["look", "open"]
        monkeypatch.setattr(one_account.use.ProjectServerDoor, "a_yes_is_enough", False)   # where no yes is enough, nothing goes
        said = await world.try_it("look", text="Open on Sunday")
        assert said.is_error and said.structured_content["reason"] == "project_only_a_person_publishes" and names(world) == ["look", "open"]
        assert "Nothing was posted" in said.structured_content["message"] and world.rows[-1] == ("look", "project_only_a_person_publishes")
        assert not (await world.try_it("open", text="1")).is_error, "it goes on reading"
    go(body())


def test_nothing_is_posted_while_it_can_not_be_known_who_read_letters(world):
    async def body():
        world.entry = replace(world.entry, letters=(), needs={**world.entry.needs, "look": replace(world.entry.needs["open"], publishes=True)})
        await world.lend(("look",))

        async def away(**_):
            raise ConnectionError("db.example")
        world.had_letters = away
        said = await world.try_it("look", text="Open on Sunday")
        assert said.is_error and said.structured_content["retryable"] is True and world.sent == []
    go(body())


@pytest.mark.asyncio
async def test_a_project_with_mail_and_posts_knows_of_both_from_the_servers_marks():
    """A letter read before that was kept is found by the tools' names: so the entry that posts knows the mailbox's tools too."""
    answer = [says("find", "letters", ["letters:read"], [need("shop", "mail:look")], mailbox="search"),
              says("post", "wall", ["wall:post"], [need("wall", "wall:write")], publishes=True),
              says("comment", "wall", ["wall:post"], [need("wall", "wall:write")], publishes=True),
              says("profile", "wall", ["wall:read"], [need("wall", "wall:read")])]
    people = [account("one", claims=("mail:look",)), account("two", provider="wall", claims=("wall:write", "wall:read"))]
    found, _ = listed(people, by_itself(), tuple(answer))
    entries = {one["service_label"]: await found.one("ana", one["connector_id"]) for one in await found.offered("ana")}
    wall = entries["Wall"]
    assert {name: one.publishes for name, one in wall.needs.items()} == {"post": True, "comment": True, "profile": False}
    assert (wall.letters, wall.readers, entries["Letters"].readers) == ((), ("find",), ("find",))


@pytest.mark.asyncio
async def test_a_tool_that_could_publish_and_does_not_say_so_is_not_offered():
    """A forgotten word closes the tool; it doesn't open it without the lock. What only reads stays."""
    def reads(tool):
        return {**tool, "annotations": {"readOnlyHint": True}}

    async def offered(*answer):
        person = account("two", provider="wall", claims=("wall:write", "wall:read", "wall:all"))
        found, _ = listed([person], by_itself(), answer)
        return {tool["name"] for one in await found.offered("ana") for tool in one["tools"]}

    post = says("post", "wall", ["wall:post"], [need("wall", "wall:read", "wall:write")], publishes=True)
    forgot = says("comment", "wall", ["wall:post"], [need("wall", "wall:write")])
    look = reads(says("look", "wall", ["wall:read"], [need("wall", "wall:read")]))
    sort_ = says("sort", "wall", ["wall:sort"], [need("wall", "wall:read")])
    assert await offered(post, forgot, look, sort_) == {"post", "look", "sort"}, "the right to read makes nothing public"
    assert await offered(forgot, look) == {"comment", "look"}, "where nothing says it publishes, nobody knows of it"
    # one right for everything: only what says that it reads goes without the word
    post, forgot = (says(name, "wall", ["wall:post"], [need("wall", "wall:all")], **more) for name, more in (("post", {"publishes": True}), ("comment", {})))
    assert await offered(post, forgot, reads(says("look", "wall", ["wall:read"], [need("wall", "wall:all")]))) == {"post", "look"}


@pytest.mark.parametrize("said", [None, {}, {"kdcube_machine_id": "m1"}, {"kdcube_agent_session_id": "s1"}, "x"])
def test_a_card_that_does_not_name_its_session_is_known_by_its_client(said):
    assert use.names_of(SimpleNamespace(client_metadata=said), "c") == ("client:c",)


@pytest.mark.asyncio
async def test_a_tool_that_needs_the_right_to_send_and_does_not_say_it_sends_is_not_offered():
    """Two steps would do what one may not: draft, then send the draft. This one names no address and has no mark."""
    person = account("one", claims=("mail:look", "mail:draft", "mail:send"))
    send = says("send", "letters", ["letters:send"], [need("shop", "mail:send")], recipients=["to"], sends=True)
    later = says("send_draft", "letters", ["letters:send"], [need("shop", "mail:send")])
    found, _ = listed([person], by_itself(), (send, later, says("find", "letters", ["letters:read"], [need("shop", "mail:look")], mailbox="search")))
    [one] = await found.offered("ana")
    assert {tool.name for tool in (await found.one("ana", one["connector_id"])).tools} == {"send", "find"}


@pytest.mark.asyncio
async def test_what_reads_and_what_drafts_comes_from_the_servers_marks():
    shop = [need("shop", "mail:look")]
    answer = [says("find", "letters", ["letters:read"], shop, mailbox="search"), says("enclosed", "letters", ["letters:read"], shop),
              says("write", "letters", ["letters:write"], [need("shop", "mail:draft")], recipients=["to", "cc"]),
              says("send", "letters", ["letters:send"], [need("shop", "mail:send")], recipients=["to", "cc"], sends=True),
              says("read", "paper", ["paper:read"], shop)]
    whole = account("one", claims=("mail:look", "mail:draft", "mail:send"))

    async def of(tools, person=whole):
        found, _ = listed([person], by_itself(), tuple(tools))
        return {one["service_label"]: await found.one("ana", one["connector_id"]) for one in await found.offered("ana")}
    entries = await of(answer)
    assert (entries["Letters"].letters, entries["Letters"].drafts) == (("enclosed", "find"), "write")
    assert (entries["Paper"].letters, entries["Paper"].drafts) == ((), "")
    two = says("write_too", "letters", ["letters:write"], [need("shop", "mail:draft")], recipients=["cc", "to"])
    other = says("write", "letters", ["letters:write"], [need("shop", "mail:draft")], recipients=["to"])
    for tools in ([*answer, two], [*answer[:2], other, *answer[3:]]):
        assert (await of(tools))["Letters"].drafts == "", "it isn't clear which one"
    assert (await of(answer, account("one", claims=("mail:look", "mail:send"))))["Letters"].drafts == ""


@pytest.mark.asyncio
async def test_messages_and_documents_count_like_letters_where_the_server_says_so():
    """Each tool says it for itself, in whichever kind: also one that writes and gives back a whole thread."""
    answer = [says("chat", "talk", ["talk:read"], [need("shop", "talk:read")], others_text=True),
              says("open", "paper", ["paper:read"], [need("shop", "paper:read")], others_text=True),
              says("answer", "paper", ["paper:write"], [need("shop", "paper:write")], others_text=True),
              says("new", "paper", ["paper:write"], [need("shop", "paper:write")]),
              says("post", "wall", ["wall:post"], [need("shop", "wall:write")], publishes=True),
              says("find", "letters", ["letters:read"], [need("shop", "mail:look")], mailbox="search")]
    person = account("one", claims=("talk:read", "paper:read", "paper:write", "wall:write", "mail:look"))
    found, _ = listed([person], by_itself(), tuple(answer))
    entries = {one["service_label"]: await found.one("ana", one["connector_id"]) for one in await found.offered("ana")}
    assert {name: one.letters for name, one in entries.items()} == {
        "Talk": ("chat",), "Paper": ("answer", "open"), "Wall": (), "Letters": ("find",)}
    assert {one.readers for one in entries.values()} == {("answer", "chat", "find", "open")}
    assert {one.mail for one in entries.values()} == {("find",)}, "a message in a chat counts like a document"


def test_it_is_kept_for_good_and_calls_from_before_count():
    dsn = os.environ.get("CONNECTION_HUB_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("CONNECTION_HUB_TEST_POSTGRES_DSN is not set")

    async def body():
        import asyncpg

        pool = await asyncpg.create_pool(dsn, min_size=1, max_size=3)
        trace = use.PostgresProjectAccountTrace(pool=pool, tenant="t", project=f"p{uuid.uuid4().hex[:12]}")
        loan = {"loan_id": "one", "project_ref": LIBRARY, "lender_subject": "ana"}

        async def had(client, tools=()):
            return await trace.had_letters(names=[f"client:{client}"], client_id=client, tools=tools)
        try:
            await asyncio.gather(trace.ensure_schema(), trace.ensure_schema())
            write = lambda client, **more: trace.write(**{"loan": loan, "access_id": "a", "client_id": client, "right": "server:use", "operation": "open", **more})
            await write("refused", letters=["client:refused"], refused="no")
            assert not await had("refused", ["open"])
            await asyncio.gather(*(write("reader", letters=["client:reader", "session:m1:s1"]) for _ in range(5)))
            await write("before")
            await write("old", right=use.MAIL_READ, operation="read_mail")
            await write("old paper", right="docs:read", operation="read_google_document")
            letter, text = {use.LETTER}, {use.TEXT}
            assert await had("old paper") == text and not await had("old wall")
            assert await had("reader") and await had("before", ["open"]) == text and not await had("before", ["fly"]) and await had("old") == letter
            assert await trace.had_letters(names=[], client_id="before", tools=["open"], mail_tools=["open"]) == letter
            await write("paper", letters=["client:paper"], what=use.TEXT)
            assert await had("paper") == text and await had("reader") == letter
            await asyncio.gather(*(write("paper", letters=["client:paper"], what=one) for one in (use.LETTER, use.TEXT) * 3))
            assert await had("paper") == letter | text, "one agent can have had both"
            assert await trace.had_letters(names=["client:elsewhere", "session:m1:s1"], client_id="elsewhere"), "another Card of the same agent"
            assert not await had("somebody", ["open"])
            async with pool.acquire() as connection:
                await connection.execute(f"UPDATE {trace._table} SET at = NOW() - INTERVAL '40 days'")
            assert await trace.prune() == 16 and await had("reader") and not await had("before", ["open"])
        finally:
            async with pool.acquire() as connection:
                await connection.execute(f"DROP SCHEMA IF EXISTS {trace._schema} CASCADE")
            await pool.close()
    asyncio.run(body())


def test_what_a_hub_from_before_kept_are_letters_and_it_can_write_on_beside_this_one():
    dsn = os.environ.get("CONNECTION_HUB_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("CONNECTION_HUB_TEST_POSTGRES_DSN is not set")

    async def body():
        import asyncpg

        pool = await asyncpg.create_pool(dsn, min_size=1, max_size=3)
        trace = use.PostgresProjectAccountTrace(pool=pool, tenant="t", project=f"p{uuid.uuid4().hex[:12]}")
        before = f"INSERT INTO {trace._readers} (agent) SELECT DISTINCT one FROM unnest($1::text[]) one ORDER BY one ON CONFLICT DO NOTHING"
        had = lambda client: trace.had_letters(names=[f"client:{client}"], client_id=client)
        try:
            async with pool.acquire() as connection:
                await connection.execute(f"CREATE SCHEMA {trace._schema}")
                await connection.execute(f"CREATE TABLE {trace._readers} (agent TEXT PRIMARY KEY, at TIMESTAMPTZ NOT NULL DEFAULT NOW())")
                await connection.execute(before, ["client:early"])
            for _ in range(2):
                await trace.ensure_schema()
            assert await had("early") == {use.LETTER}
            await trace.write(loan={"loan_id": "one", "project_ref": LIBRARY, "lender_subject": "ana"}, access_id="a", client_id="both",
                              right="server:use", operation="open", letters=["client:both"], what=use.TEXT)
            async with pool.acquire() as connection:   # the load was taken back, and the agent reads a letter there
                await connection.execute(before, ["client:both", "client:early"])
            assert await had("both") == {use.LETTER, use.TEXT} and await had("early") == {use.LETTER}
        finally:
            async with pool.acquire() as connection:
                await connection.execute(f"DROP SCHEMA IF EXISTS {trace._schema} CASCADE")
            await pool.close()
    asyncio.run(body())


@pytest.mark.parametrize("own", [True, False])
def test_the_server_hears_from_this_app_alone_that_only_the_owners_agents_see_the_answer(world, own):
    needs = world.entry.needs
    world.entry = replace(world.entry, needs={**needs, "open": replace(needs["open"], not_given=("for_own_agents",))})

    async def body():
        loan = await world.lend(("open",))
        said = await world.try_it("open", text="1", for_own_agents=True)
        assert said.structured_content["reason"] == "project_server_argument_not_given" and world.sent == []
        given = await world.platform().checked({**loan, "own_agents": own}, SimpleNamespace(entry=world.entry), "open", {"text": "1"})
        assert given == {"text": "1", **({"for_own_agents": True} if own else {})}
    go(body())
