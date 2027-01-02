"""Personal Mail through the real account door, with no external mailboxes."""

import asyncio
from dataclasses import replace
from types import SimpleNamespace

import pytest

from hub_services import hub_service
from test_project_account_tools import A, B, READ, World, tools, use


mail = hub_service("project_account_mail")
accounts = hub_service("project_accounts")
MAIL = "mail:read"
GOOGLE = "gmail:read"
ICLOUD = "email:read"
WHO = {"access_id": "test-card", "client_id": "test-agent"}


class MailWorld(World):
    def __init__(self):
        super().__init__()
        self.owner = "ana"
        self.claim_of = lambda provider, right: ({mail.GOOGLE: GOOGLE, mail.ICLOUD: ICLOUD}[provider]
                                                  if right == MAIL else right)
        self.offered = frozenset({READ, MAIL})
        self.allows = (READ, MAIL)
        self.loans[A].update(rights=(READ, MAIL), rights_allowed=(READ, MAIL))
        self.loans[B] = {**self.loan(B, "acc-2"), "provider_id": mail.ICLOUD, "rights": (MAIL,), "rights_allowed": (MAIL,)}
        self.accounts["acc-1"] = replace(self.accounts["acc-1"], claims=(READ, GOOGLE))
        self.accounts["acc-2"] = replace(self.accounts["acc-2"], claims=(ICLOUD,), provider_id=mail.ICLOUD)
        self.opened = []
        self.door = use.ProjectAccountDoor(
            loans=self, trace=self, composition=self.composition, lender_role=self.role, account=self.account_of,
            claim_of=self.claim_of, chosen=self.chosen, asks_each_time=self.no, offered=self.offered,
            counts_for=self.listed.__contains__, own_agents_rights=frozenset({MAIL}))
        options = {"door": self.door, "client_of": self.client_of,
                   "icloud_settings": {"imap_host": "mail.example.test"},
                   "references": mail.MailMessageReferences(self.reference_secret)}
        self.gateway = tools.ProjectAccountTools(
            door=self.door, chosen=self.chosen, accounts_of=self.accounts_of,
            tools=(mail.SearchMailTool(**options), mail.ReadMailTool(**options)), counts_for=self.listed.__contains__)

    async def composition(self, access_id, client_id):
        found = await super().composition(access_id, client_id)
        found.caller_card.grantor_subject = self.owner
        return found

    async def reference_secret(self):
        return "fixture signing secret for Personal mail tests"

    def client_of(self, subject):
        assert subject == "ana"

        async def open_account(*, provider_id, claim, account_id, force_refresh):
            self.opened.append((provider_id, claim, account_id, force_refresh))
            handle = SimpleNamespace(provider_id=provider_id, account_id=account_id, claims=(claim,),
                                     credential={"access_token": "fixture-key"})
            return SimpleNamespace(ok=True, error="", credential=handle, account_email=self.accounts[account_id].email)
        return SimpleNamespace(ensure_claim=open_account)

    def invoke(self, operation, **arguments):
        return asyncio.run(self.gateway._call(WHO, operation, arguments))


@pytest.mark.parametrize(("provider", "claim", "loan", "account_id", "provider_message"), [
    (mail.GOOGLE, GOOGLE, A, "acc-1", "123ab"),
    (mail.ICLOUD, ICLOUD, B, "acc-2", "imap:SU5CT1g:7"),
])
def test_search_and_read_use_only_the_named_mailbox(monkeypatch, provider, claim, loan, account_id, provider_message):
    world = MailWorld()
    calls = []

    async def search(self, **asked):
        opened = await self._credential(claim=claim, account_id=asked["account_id"], tool_name="search")
        assert opened.provider_id == provider
        assert opened.email == world.accounts[account_id].email
        assert asked["max_results"] == mail.MAX_RESULTS
        if provider == mail.ICLOUD:
            assert self.settings["imap_host"] == "mail.example.test"
        calls.append("search")
        return {"ok": True, "ret": {"messages": [{"id": provider_message, "subject": "Opening day"}] * 8}}

    async def read(self, **asked):
        opened = await self._credential(claim=claim, account_id=asked["account_id"], tool_name="read")
        assert opened.provider_id == provider
        assert asked["message_id"] == provider_message
        assert asked.get("include_html", False) is False
        calls.append("read")
        return {"ok": True, "ret": {"message": {"headers": {"subject": "Opening day"}, "body_text": "m" * 9000,
                                                "body_html": "<b>mail</b>", "attachments": ["private.pdf"]}}}

    if provider == mail.GOOGLE:
        monkeypatch.setattr(mail.GmailTools, "_search_gmail", search)
        monkeypatch.setattr(mail.GmailTools, "_read_gmail_message", read)
    else:
        monkeypatch.setattr(mail.ImapSmtpMailTools, "search", search)
        monkeypatch.setattr(mail.ImapSmtpMailTools, "read_message", read)

    name = f"pa_{loan}"
    listed = world.invoke("list_project_accounts")["accounts"]
    assert {row["account"] for row in listed} == {f"pa_{A}", f"pa_{B}"}
    assert all(row["mail_access"] == "Personal" and row["mail_permissions"] == ["search", "read"] for row in listed)
    assert set(world.gateway._tools) == {"search_mail", "read_mail"}
    searched = world.invoke("search_mail", account=name, query="opening")["messages"]
    assert len(searched) == mail.MAX_RESULTS
    reference = searched[0]["message"]
    assert searched[0]["subject"] == "Opening day"
    other = f"pa_{B if loan == A else A}"
    with pytest.raises(tools.ToolRefused, match="project_mail_message_account_mismatch"):
        world.invoke("read_mail", account=other, message=reference)
    with pytest.raises(tools.ToolRefused, match="project_mail_message_account_mismatch"):
        world.invoke("read_mail", account=other, message=reference.replace(name, other, 1))
    result = world.invoke("read_mail", account=name, message=reference)
    assert result["subject"] == "Opening day" and result["body"] == "m" * mail.MAX_BODY
    assert result["body_cut"] is True
    assert "body_html" not in result and "attachments" not in result and "fixture-key" not in str(result)
    assert calls == ["search", "read"]
    assert world.opened == [(provider, claim, account_id, False)] * 2


def test_personal_loan_keeps_its_identity_out_of_refusals_and_traces():
    world = MailWorld()
    private = f"pa_{B}"
    world.owner = "another-admin"
    assert world.invoke("list_project_accounts") == {"accounts": []}
    for name in (private, f"pa_{A}", f"pa_{'f' * 32}"):
        with pytest.raises(use.ProjectAccountRefused, match="project_account_loan_not_found"):
            world.invoke("search_mail", account=name, query="opening")
    legacy = {**WHO, "account_id": private, "provider_id": mail.ICLOUD, "claim": ICLOUD, "operation": "mail"}
    with pytest.raises(use.ProjectAccountRefused, match="project_account_loan_not_found"):
        asyncio.run(world.door.use(**legacy))
    shared = asyncio.run(world.door.choices(**WHO, right=READ))
    assert [row["rights"] for row in shared] == [(READ,)]
    assert not world.rows and not world.opened

    world.owner = "ana"
    assert asyncio.run(world.door.use(**legacy)).account_id == "acc-2"
    world.owner = ""
    with pytest.raises(use.ProjectAccountRefused, match="project_account_loan_not_found"):
        asyncio.run(world.door.use(**legacy))
    world.owner = "ana"
    world.listed.add("other-project")
    world.card = replace(world.card, control_card=replace(world.card.control_card, issuer_ref="other-project"))
    with pytest.raises(use.ProjectAccountRefused, match="project_account_loan_not_found"):
        asyncio.run(world.door.use(**legacy))


def test_revoking_the_loan_or_withholding_the_right_stops_the_next_call():
    world = MailWorld()
    legacy = {**WHO, "account_id": f"pa_{B}", "provider_id": mail.ICLOUD, "claim": ICLOUD, "operation": "mail"}
    assert asyncio.run(world.door.use(**legacy)).account_id == "acc-2"
    world.loans[B]["rights"] = ()
    with pytest.raises(use.ProjectAccountRefused, match="project_account_right_not_given"):
        asyncio.run(world.door.use(**legacy))
    world.loans[B].update(rights=(MAIL,), ended_at="now")
    with pytest.raises(use.ProjectAccountRefused, match="project_account_loan_ended"):
        asyncio.run(world.door.use(**legacy))


def test_gmail_disabled_error_says_what_happened_without_retrying_or_leaking(monkeypatch):
    world = MailWorld()

    async def disabled(self, **_):
        return {"ok": False, "error": {"code": "gmail_provider_configuration_error", "message": "provider details"},
                "ret": {"provider_reason": "SERVICE_DISABLED"}}

    monkeypatch.setattr(mail.GmailTools, "_search_gmail", disabled)
    with pytest.raises(tools.ToolRefused, match="project_gmail_service_disabled") as refused:
        world.invoke("search_mail", account=f"pa_{A}", query="opening")
    assert refused.value.message == "Gmail isn't switched on for this server."
    assert world.opened == [(mail.GOOGLE, GOOGLE, "acc-1", False)]


@pytest.mark.parametrize(("rights", "personal", "enabled", "incomplete"), [
    ([READ, MAIL], [MAIL], True, False),
    ([READ, MAIL], [], False, True),
    ([READ], [MAIL], False, True),
    ([READ], [], False, False),
])
def test_mail_only_offered_when_both_settings_name_it(rights, personal, enabled, incomplete):
    config = accounts.ProjectAccountsConfig.read({"project_accounts": {
        "enabled": True, "read_documents": True, "rights": rights, "own_agents_rights": personal}})
    assert config.mail_enabled is enabled
    assert (MAIL in config.rights) is enabled
    assert config.mail_settings_incomplete is incomplete
    assert config.enabled and config.read_documents and READ in config.rights
