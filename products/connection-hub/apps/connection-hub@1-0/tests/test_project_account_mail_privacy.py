"""Privacy of the mixed Documents and Mail audit trace and of provider search logs."""

import asyncio
import logging
from datetime import datetime, timezone

import httpx
import pytest

from hub_services import hub_service
from test_project_account_mail import A, MAIL, MailWorld, mail, tools, use
from test_project_accounts import LIBRARY, READ, World

loan = hub_service("project_account_loan")


@pytest.mark.parametrize("how", ["agent_off", "ended"])
def test_a_refused_mail_call_is_not_told_to_another_admin(how):
    world = MailWorld()
    rows = []

    async def write(**row):
        rows.append(row)

    world.write = write
    if how == "agent_off":
        world.choice = False
    else:
        world.loans[A]["ended_at"] = "2026-12-26"
    with pytest.raises(use.ProjectAccountRefused):
        asyncio.run(world.door.use_right(
            access_id="test-card", client_id="test-agent", account_id=loan.call_name(A),
            providers=mail.PROVIDERS, right=MAIL, operation="search_mail"))
    assert len(rows) == 1 and rows[0]["right"] == MAIL


def test_another_admin_cannot_read_older_mail_trace_rows(monkeypatch):
    world = World(own_agents_rights=frozenset({MAIL}))
    loan_id = world.lent()
    now = datetime.now(timezone.utc)

    async def read(**_):
        return [{"right_name": right, "operation": operation, "at": now} for right, operation in
                [(READ, "read_google_document"), (MAIL, "search_mail"), ("gmail:read", "mail.search"),
                 ("email:read", "mail.read"), ("", "read_mail")]]

    monkeypatch.setattr(world, "read", read)
    where = {"project_ref": LIBRARY, "loan_id": loan_id}
    assert len(world.do("trace", **where)["uses"]) == 5
    assert [row["operation"] for row in world.do("trace", "ben", **where)["uses"]] == ["read_google_document"]


def test_taking_personal_mail_off_does_not_make_its_address_visible():
    world = World(own_agents_rights=frozenset({MAIL}))
    loan_id = world.lent()
    world.loans.rows[loan_id].update(rights=(MAIL,), rights_allowed=(MAIL,))
    where = {"project_ref": LIBRARY, "loan_id": loan_id}
    assert world.do("lower", rights=[], **where)["ok"] is True
    assert world.do("read", "ben", project_ref=LIBRARY)["loans"] == []
    assert asyncio.run(world.people.for_agents_owner(project_ref=LIBRARY, owner="ben")) == []
    for operation in ("trace", "end"):
        assert world.do(operation, "ben", **where)["error"] == "project_account_loan_not_found"
    assert world.do("lower", "ben", rights=[], **where)["error"] == "project_account_loan_not_found"
    assert world.do("read", "ana", project_ref=LIBRARY)["loans"][0]["rights"] == []


def test_mail_list_preserves_a_card_refusal_when_no_account_is_visible():
    world = MailWorld()

    async def limited(**_):
        raise use.ProjectAccountRefused("agent_card_is_limited")

    world.door.choices = limited
    with pytest.raises(use.ProjectAccountRefused, match="agent_card_is_limited"):
        world.invoke(tools.LIST)


def test_the_log_keeps_no_search_words(monkeypatch, caplog):
    from kdcube_ai_app.apps.chat.sdk.integrations.google import gmail_tools

    real = httpx.AsyncClient
    searches = []

    def messages(request):
        searches.append(request.url.params["q"])
        return httpx.Response(200, json={"messages": []})

    monkeypatch.setattr(gmail_tools.httpx, "AsyncClient",
                        lambda **options: real(transport=httpx.MockTransport(messages), **options))
    reader = mail._Gmail()
    reader.credential = mail.ConnectedAccountCredential(
        ok=True, access_token="fixture-token", account_id="mailbox", provider_id="google",
        claim="gmail:read", email="reading-room@example.test")
    with caplog.at_level(logging.INFO):
        assert asyncio.run(reader.search("fixture search"))["ok"] is True
        assert asyncio.run(reader.search("fixture search"))["ok"] is True
    lines = [row.getMessage() for row in caplog.records if row.name == "httpx"]
    assert searches == ["fixture search"] * 2
    assert len(lines) == 2 and all("gmail.googleapis.com/gmail" in line and "?" not in line for line in lines)
    assert sum(getattr(rule, "name", "") == "connection-hub.gmail-query"
               for rule in logging.getLogger("httpx").filters) == 1


def test_an_icloud_search_failure_logs_neither_the_address_nor_server_text(monkeypatch, caplog):
    from kdcube_ai_app.apps.chat.sdk.integrations.email import icloud

    def unavailable(**_):
        raise RuntimeError("fixture server diagnostic")

    monkeypatch.setattr(icloud, "_search_sync", unavailable)
    reader = mail._ICloud(provider_id=mail.ICLOUD)
    reader.credential = mail.ConnectedAccountCredential(
        ok=True, raw_credential={"password": "fixture-password"}, account_id="mailbox",
        provider_id=mail.ICLOUD, claim="email:read", email="reading-room@example.test")
    with caplog.at_level(logging.WARNING):
        assert asyncio.run(reader.search("fixture search"))["ok"] is False
    messages = [row.getMessage() for row in caplog.records if row.name == "kdcube.integrations.email.icloud"]
    # an older platform's line is replaced by our filter, a newer one names nothing private by itself
    assert len(messages) == 1 and "search failed" in messages[0]
    assert not any(one in messages[0] for one in ("reading-room", "example.test", "mailbox", "fixture"))


def test_icloud_query_with_non_ascii_text_refuses_before_opening_a_credential():
    world = MailWorld()
    with pytest.raises(tools.ToolRefused, match="project_icloud_query_unsupported") as refused:
        world.invoke("search_mail", account=loan.call_name("b" * 32), query="München")
    assert refused.value.message == "iCloud can be searched with English letters only for now."
    assert world.opened == []
