"""An owner or admin lets a project use their own account: who may do what, and what a call gets."""

from __future__ import annotations

import asyncio
import logging
import sys
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from connection_hub.delegated_to_kdcube.models import ConnectedAccount
from kdcube_ai_app.apps.chat.sdk.runtime.dynamic_module_loader import load_dynamic_module_for_path

_name, _entrypoint = load_dynamic_module_for_path(Path(__file__).resolve().parents[1] / "entrypoint.py")
service = _entrypoint.project_accounts
ProjectAccountLoanError = service.ProjectAccountLoanError
LIBRARY, SERVICE = "work:project:library", "services@1-0"
READ, EDIT = "docs:read", "docs:write"
ANAS = ConnectedAccount(account_id="acc-1", provider_id="google", external_subject="10042", email="team@library.example",
                        claims=(READ,), credential_id="key-1", incarnation="first")


class Loans:
    def __init__(self):
        self.rows, self.count = {}, 0

    async def open_in_project(self, project_ref):
        return [row for row in self.rows.values() if row["project_ref"] == project_ref and not row["ended_at"]]

    async def open_of_lender(self, subject):
        return [row for row in self.rows.values() if row["lender_subject"] == subject and not row["ended_at"]]

    async def read(self, *, project_ref, loan_id):
        row = self.rows.get(loan_id)
        return row if row and row["project_ref"] == project_ref else None

    async def allow_all(self, answers):
        saved = []
        for yes in answers:
            self.count += 1
            loan_id = f"{self.count:032x}"
            self.rows[loan_id] = {**yes, "loan_id": loan_id, "rights": tuple(yes["rights"]),
                                  "rights_allowed": tuple(yes["rights"]), "revision": 1, "ended_at": None}
            saved.append(self.rows[loan_id])
        return saved

    async def set_rights(self, *, loan_id, rights, changed_by, revoke_except=None, **_):
        if not set(rights) <= set(self.rows[loan_id]["rights_allowed"]):
            raise ProjectAccountLoanError("lender_must_allow")
        self.rows[loan_id]["rights"] = tuple(rights)
        if changed_by == self.rows[loan_id]["lender_subject"]:
            self.rows[loan_id]["rights_allowed"] = tuple(rights)
        if revoke_except is not None:
            self.rows[loan_id]["rights_allowed"] = tuple(
                right for right in self.rows[loan_id]["rights_allowed"] if right in revoke_except)
        return self.rows[loan_id]

    async def end(self, *, loan_id, reason, **_):
        self.rows[loan_id].update(ended_at="now", end_reason=reason)


class Questions:
    def __init__(self):
        self.kept = {}

    async def ask(self, *, project_ref, owner_subject, session, accounts):
        self.kept["q"] = (owner_subject, session, {"project_ref": project_ref, "accounts": accounts})
        return "q"

    async def read(self, name, *, owner_subject, session):
        kept = self.kept.get(name)
        return kept[2] if kept and kept[:2] == (owner_subject, session) else None

    async def take(self, name, **who):
        found = await self.read(name, **who)
        return self.kept.pop(name)[2] if found else None


class World:
    def __init__(self, *, own_agents_rights: frozenset[str] = frozenset()):
        self.loans, self.questions = Loans(), Questions()
        self.accounts = {"ana": {"acc-1": ANAS}}
        self.admins, self.silent = {"ana", "ben"}, False
        self.asked, self.news, self.deaf = [], [], False
        self.listed = {LIBRARY}
        self.people = service.ProjectAccounts(
            loans=self.loans, questions=self.questions, trace=self, lender=self.lender, tell=self.tell,
            accounts_of=self.accounts_of,
            claim_of=lambda provider, right: "gmail:read" if right == "mail:read" else right if right in (READ, EDIT) else "",
            offered=frozenset({READ, EDIT, "docs:other"}) | own_agents_rights,
            own_agents_rights=own_agents_rights, counts_for=self.listed.__contains__, standing=self.standing,
            changed=self.changed)
        self.heard = []
        self.questions_about_yeses = 0

    async def changed(self, project_ref, subject, own_agents=False):
        self.heard.append((project_ref, subject, own_agents))

    async def standing(self, asked):
        self.questions_about_yeses += 1
        assert all(one["service"] == "" and one["own_agents"] is False for one in asked)
        return [(await self.lender(one["project_ref"], one["subject"]))["term"] for one in asked]

    async def lender(self, project_ref, subject, *, for_page=False):
        self.asked.append((project_ref, subject))
        if self.silent:
            raise RuntimeError("team@library.example")
        admin = subject in self.admins
        return {"admin": admin, "term": "term-1" if admin else "", "project_title": "Street library" if for_page else ""}

    async def tell(self, project_ref, subject, accounts):
        assert not self.loans.rows   # before anything is saved
        if self.deaf:
            raise RuntimeError("team@library.example")
        self.news.append((project_ref, subject, accounts))

    def accounts_of(self, subject):
        async def get_account(account_id):
            return self.accounts.get(subject, {}).get(account_id)
        return SimpleNamespace(get_account=get_account)

    async def read(self, **_):
        return [{"client_id": "agent", "at": datetime(2026, 1, 1, tzinfo=timezone.utc)}]

    def do(self, act, owner="ana", /, **asked):
        return asyncio.run(service.answered(getattr(self.people, act)(owner=owner, **asked)))

    def ask(self, owner="ana", rights=(READ,), account_id="acc-1", session="browser"):
        return self.do("open", owner, session=session, project_ref=LIBRARY,
                       wanted=[{"account_id": account_id, "rights": list(rights)}])

    def lent(self):
        assert self.ask()["ok"]
        return self.do("answer", session="browser", name="q", allow=True)["loans"][0]


@pytest.fixture
def world():
    return World()


def test_the_page_asks_once_and_the_yes_is_saved_with_the_role_of_that_moment(world):
    assert world.ask() == {"ok": True, "question": "q"}
    assert world.do("question", session="browser", name="q") == {
        "ok": True, "project_title": "Street library",
        "accounts": [{"provider_id": "google", "name": "team@library.example", "rights": [READ]}]}
    saved = world.do("answer", session="browser", name="q", allow=True)
    [loan] = world.loans.rows.values()
    assert saved["loans"] == [loan["loan_id"]]
    assert (loan["lender_subject"], loan["lender_term"], loan["incarnation"]) == ("ana", "term-1", "first")
    assert world.do("answer", session="browser", name="q", allow=True)["error"] == "project_account_question_gone"


def test_a_no_saves_nothing(world):
    world.ask()
    assert world.do("answer", session="browser", name="q", allow=False)["allowed"] is False
    assert world.loans.rows == {} and world.questions.kept == {} and world.news == []


def test_the_project_is_told_before_the_account_counts(world, caplog):
    world.lent()
    assert world.news == [(LIBRARY, "ana", [{"provider_id": "google", "name": "team@library.example", "rights": [READ]}])]
    world.loans.rows.clear()
    world.deaf = True
    world.ask()
    answer = world.do("answer", session="browser", name="q", allow=True)
    assert (answer["error"], answer["retryable"]) == ("project_not_told", True)
    assert world.loans.rows == {} and "library.example" not in caplog.text


def _as_delivered(data):
    """What the other application gets to read: the platform puts its own ``request`` over a field of that name."""
    return {**data, "request": None}["data"]


def test_only_a_clear_yes_means_that_the_project_was_told():
    replies = []

    async def secret():
        return "s" * 40

    async def caller(*, data, operation, **_):
        assert operation == "project_account_allowed"
        return replies[-1](_as_delivered(data)["request"])

    ask = service.LenderQuestion(application="board@1-0", secret=secret, tenant="t", project="p", caller=caller)
    tell = lambda: asyncio.run(ask.tell(LIBRARY, "ana", [{"provider_id": "google", "name": "team", "rights": [READ]}]))
    replies.append(lambda request: {"ok": True, "request": request})
    tell()
    for bad in (lambda _r: None, lambda _r: {"ok": True}, lambda r: {"ok": False, "request": r},
                lambda r: {"ok": True, "request": {**r, "subject": "ben"}}):
        replies.append(bad)
        with pytest.raises((RuntimeError, ValueError)):
            tell()


def test_only_an_owner_or_admin_and_only_an_account_of_their_own(world):
    assert world.ask(owner="eva")["status"] == 403
    assert world.ask(owner="ben")["error"] == "project_account_not_yours"
    assert world.ask(rights=(EDIT,))["error"] == "lender_must_allow_at_the_provider"
    assert world.ask(rights=("docs:other",))["error"] == "project_account_right_unknown"
    assert world.ask(rights=("mail:send",))["error"] == "project_account_right_not_offered"
    assert world.ask(rights=())["error"] == "project_account_rights_required"
    assert world.questions.kept == {}
    world.accounts["ana"]["acc-1"] = replace(ANAS, status="reconnect_required")
    assert world.ask()["error"] == "lender_must_sign_in_again"


def test_what_changed_between_question_and_yes_refuses_it(world):
    for change in (lambda: world.admins.clear(), lambda: world.accounts["ana"].clear(),
                   lambda: setattr(world, "silent", True)):
        world.admins, world.accounts, world.silent = {"ana"}, {"ana": {"acc-1": ANAS}}, False
        world.ask()
        change()
        assert world.do("answer", session="browser", name="q", allow=True)["ok"] is False
        assert world.loans.rows == {}


def test_another_person_or_browser_sees_no_question(world):
    world.ask()
    for who in ({"owner": "ben", "session": "browser"}, {"session": "other"}):
        assert world.do("question", who.get("owner", "ana"), session=who["session"], name="q")["status"] == 404
        assert world.do("answer", who.get("owner", "ana"), session=who["session"], name="q", allow=True)["status"] == 404


def test_the_list_names_accounts_for_admins_and_keeps_the_account_id_for_its_person(world):
    loan_id = world.lent()
    [mine] = world.do("read", project_ref=LIBRARY)["loans"]
    [theirs] = world.do("read", "ben", project_ref=LIBRARY)["loans"]
    assert world.do("read", project_ref=LIBRARY)["rights_offered"] == ["docs:other", READ, EDIT]
    assert (mine["mine"], mine["account_id"], mine["state"]) == (True, "acc-1", "active")
    assert theirs["mine"] is False and "account_id" not in theirs
    assert theirs["call_name"] == f"pa_{loan_id}"
    assert "key-1" not in str((mine, theirs))
    assert world.do("read", "eva", project_ref=LIBRARY)["status"] == 403
    held = world.accounts["ana"]["acc-1"]
    for now, again in ((held, False), (replace(held, external_subject=held.email, incarnation="anew"), True),
                       (replace(held, status="reconnect_required"), False)):
        world.accounts["ana"]["acc-1"] = now
        row = world.do("read", project_ref=LIBRARY)["loans"][0]
        assert (row["state"], row["allow_again"]) == ("active" if now is held else "sign_in_needed", again)
    world.accounts["ana"].clear()
    assert world.do("read", "ben", project_ref=LIBRARY)["loans"][0]["state"] == "sign_in_needed"
    assert [row["project_ref"] for row in world.do("mine")["loans"]] == [LIBRARY]
    assert world.do("mine", "ben")["loans"] == []


def test_another_admin_lowers_and_ends_but_does_not_raise(world):
    loan_id = world.lent()
    where = {"project_ref": LIBRARY, "loan_id": loan_id}
    assert world.do("lower", "ben", rights=[READ, EDIT], **where)["error"] == "lender_must_allow"
    assert world.do("lower", "ben", rights=[], **where)["loan"]["rights"] == []
    assert world.do("lower", "eva", rights=[], **where)["status"] == 403
    assert world.do("end", "eva", **where)["status"] == 403
    assert world.do("end", "ben", **where)["ended"] is True
    assert world.loans.rows[loan_id]["end_reason"] == "ended_by_admin"


def test_another_admin_lowering_documents_keeps_the_lenders_personal_mail():
    """Lowering Documents preserves the lender's Personal mail and hides it from the admin."""
    mail_read = "mail:read"
    world = World(own_agents_rights=frozenset({mail_read}))
    world.accounts["ana"][ANAS.account_id] = replace(ANAS, claims=(READ, "gmail:read"))
    loan_id = world.lent()
    loan = world.loans.rows[loan_id]
    loan.update(rights=(READ, mail_read), rights_allowed=(READ, mail_read))

    lowered = world.do("lower", "ben", project_ref=LIBRARY, loan_id=loan_id, rights=[])

    assert lowered["ok"] is True
    assert world.loans.rows[loan_id]["rights"] == (mail_read,)
    assert lowered["loan"]["rights"] == []
    assert mail_read not in lowered["loan"]["rights_allowed"]
    [admin_loan] = world.do("read", "ben", project_ref=LIBRARY)["loans"]
    assert admin_loan["rights"] == []
    assert mail_read not in admin_loan["rights_allowed"]
    [lender_loan] = world.do("read", "ana", project_ref=LIBRARY)["loans"]
    assert lender_loan["rights"] == [mail_read]


def test_personal_consent_only_notifies_the_lender_and_is_hidden_from_other_admins():
    mail_read = "mail:read"
    world = World(own_agents_rights=frozenset({mail_read}))
    world.accounts["ana"][ANAS.account_id] = replace(ANAS, claims=(READ, "gmail:read"))
    assert world.ask(rights=(mail_read,))["ok"] is True
    asked = world.do("question", session="browser", name="q")
    assert asked["accounts"][0]["own_agents_rights"] == [mail_read]
    loan_id = world.do("answer", session="browser", name="q", allow=True)["loans"][0]
    where = {"project_ref": LIBRARY, "loan_id": loan_id}
    assert world.news == []
    assert world.heard == [(LIBRARY, "ana", True)]
    assert world.do("read", "ben", project_ref=LIBRARY)["loans"] == []
    assert asyncio.run(world.people.for_agents_owner(project_ref=LIBRARY, owner="ben")) == []
    assert asyncio.run(world.people.for_agents_owner(project_ref=LIBRARY, owner="ana"))[0]["rights"] == [mail_read]
    for operation in ("trace", "end"):
        assert world.do(operation, "ben", **where)["error"] == "project_account_loan_not_found"


def test_ending_documents_as_another_admin_leaves_personal_mail():
    mail_read = "mail:read"
    world = World(own_agents_rights=frozenset({mail_read}))
    world.accounts["ana"][ANAS.account_id] = replace(ANAS, claims=(READ, "gmail:read"))
    assert world.ask(rights=(READ, mail_read))["ok"] is True
    loan_id = world.do("answer", session="browser", name="q", allow=True)["loans"][0]
    assert world.news[0][2][0]["rights"] == [READ]
    where = {"project_ref": LIBRARY, "loan_id": loan_id}
    assert world.do("end", "ben", **where) == {"ok": True, "ended": True}
    assert world.do("read", "ben", project_ref=LIBRARY)["loans"] == []
    assert world.loans.rows[loan_id]["rights"] == (mail_read,)
    assert world.loans.rows[loan_id]["rights_allowed"] == (mail_read,)
    assert world.do("end", **where) == {"ok": True, "ended": True}


def test_the_lenders_own_off_stays_off(world):
    where = {"project_ref": LIBRARY, "loan_id": world.lent()}
    assert world.do("lower", "ben", rights=[], **where)["ok"] and world.do("lower", "ben", rights=[READ], **where)["ok"]
    assert world.do("lower", "ana", rights=[], **where)["ok"]
    assert world.do("lower", "ben", rights=[READ], **where)["error"] == "project_account_loan_not_found"
    assert world.do("lower", "ana", rights=[READ], **where)["error"] == "lender_must_allow"


def test_the_lender_ends_it_while_the_application_is_away(world, caplog):
    loan_id = world.lent()
    world.silent = True
    where = {"project_ref": LIBRARY, "loan_id": loan_id}
    assert world.do("read", project_ref=LIBRARY)["retryable"] is True
    assert world.do("end", "ben", **where)["status"] == 503
    assert world.do("end", **where)["ended"] is True
    assert world.loans.rows[loan_id]["end_reason"] == "ended_by_lender"
    assert "library.example" not in caplog.text


def test_the_trace_is_for_the_lender_and_the_admins(world):
    where = {"project_ref": LIBRARY, "loan_id": world.lent()}
    world.admins = {"ben"}
    assert world.do("trace", **where)["uses"] and world.do("trace", "ben", **where)["uses"]
    assert world.do("trace", "eva", **where)["status"] == 403


def test_a_project_that_is_not_listed_is_asked_for_nothing_and_everything_can_be_taken_back(world):
    where = {"project_ref": LIBRARY, "loan_id": world.lent()}
    assert world.ask()["ok"]
    world.listed.clear()
    wanted = [{"account_id": "acc-1", "rights": [READ]}]
    refusals = [world.do("open", session="browser", project_ref=LIBRARY, wanted=wanted),
                world.do("question", session="browser", name="q"), world.do("answer", session="browser", name="q", allow=True)]
    assert [(one["error"], one["status"]) for one in refusals] == [("project_accounts_off", 403)] * 3
    shown = world.do("read", project_ref=LIBRARY)
    assert shown["rights_offered"] == [] and len(shown["loans"]) == 1   # still seen, so that it can be ended
    assert asyncio.run(world.people.for_agents_owner(project_ref=LIBRARY)) == []
    assert len(world.do("mine")["loans"]) == 1
    assert world.do("lower", **where, rights=[])["ok"]
    assert world.do("lower", **where, rights=[READ])["error"] == "project_accounts_off"   # less while it is off, never more
    assert world.do("end", **where)["ended"] is True


@pytest.mark.parametrize("caller", ["", None, "another@1-0"])
def test_only_a_configured_service_asks_whose_account_a_call_opens(monkeypatch, caller):
    calls = {name: "x" for name in ("access_id", "client_id", "account_id", "provider_id", "claim", "operation")}

    async def use(**_):
        return SimpleNamespace(lender_subject="ana", provider_id="google", account_id="acc-1", claim=READ)

    config = service.ProjectAccountsConfig.read({"project_accounts": {"enabled": True, "services": [SERVICE]}})
    ask = lambda data: asyncio.run(service.use_account(SimpleNamespace(use=use), config, data))
    monkeypatch.setattr(service, "current_peer_caller_bundle_id", lambda: caller)
    assert ask(calls)["status"] == 403
    monkeypatch.setattr(service, "current_peer_caller_bundle_id", lambda: SERVICE)
    assert ask(calls)["lender_subject"] == "ana"
    assert ask({**calls, "client_id": ""})["error"] == "project_account_call_invalid"

    async def rests(**_):
        raise service.ProjectAccountRefused("project_account_paused", paused_until="2027-01-03")

    paused = asyncio.run(service.use_account(SimpleNamespace(use=rests), config, calls))
    assert (paused["ok"], paused["error"], paused["paused_until"]) == (False, "project_account_paused", "2027-01-03")


def test_it_is_off_until_it_is_switched_on():
    read = lambda **raw: service.ProjectAccountsConfig.read({"project_accounts": raw})
    assert read(enabled=True).counts_for(LIBRARY) and read(enabled=True, projects=[]).counts_for(LIBRARY + "2")   # no list any more
    assert not read(enabled=True).counts_for("") and not read(enabled=False, projects=[LIBRARY]).counts_for(LIBRARY)
    for connections in ({}, {"project_accounts": {}}, {"project_accounts": {"enabled": "true"}}, {"project_accounts": 1}):
        assert service.ProjectAccountsConfig.read(connections).enabled is False
    hub = next(value for value in vars(_entrypoint).values()
               if isinstance(value, type) and hasattr(value, "project_account_use"))
    off = SimpleNamespace(bundle_props={}, pg_pool=object())
    off._project_accounts = lambda act, **how: hub._project_accounts(off, act, **how)
    for name in ("loan_uses", "loan_open", "question_read", "question_answer", "switch_read", "use"):
        assert asyncio.run(getattr(hub, f"project_account_{name}")(off, data={}))["error"] == "project_accounts_off"


def test_while_it_is_off_a_person_still_sees_and_takes_back_what_they_allowed(world, monkeypatch):
    """Else what they wanted to end is there again as soon as somebody switches accounts on."""
    hub = next(value for value in vars(_entrypoint).values()
               if isinstance(value, type) and hasattr(value, "project_account_use"))
    where, said = {"project_ref": LIBRARY, "loan_id": world.lent()}, []
    world.listed.clear()

    async def choose(**word):
        said.append(word)
    switch = SimpleNamespace(choose=choose, choose_for_project=choose)
    for name, value in (("_protected_lifecycle_actor", "ana"), ("_project_accounts_for_people", world.people),
                        ("_project_account_switch", switch)):
        monkeypatch.setattr(_entrypoint, name, lambda *_, value=value: value)
    off = SimpleNamespace(bundle_props={"connections": {"project_accounts": {"enabled": False}}}, pg_pool=object())
    off._project_accounts = lambda act, **how: hub._project_accounts(off, act, **how)
    do = lambda name, **data: asyncio.run(getattr(hub, f"project_account_{name}")(off, data=data))
    mine = do("loans_mine")   # an approval page asks here whether accounts are on: it still hears "off", and the list with it
    assert (mine["ok"], mine["error"], len(mine["loans"])) == (False, "project_accounts_off", 1)
    assert len(do("loans_read", project_ref=LIBRARY)["loans"]) == 1
    assert do("loan_lower", **where, rights=[])["loan"]["rights"] == []
    assert do("loan_lower", **where, rights=[READ])["error"] == "project_accounts_off"
    assert do("loan_end", **where)["ended"] is True and do("loans_mine")["loans"] == []
    for one in ({"client_id": "agent"}, {"project_ref": LIBRARY}):
        assert do("switch_choose", **one, on=False) == {"ok": True, "on": False}
        for on in (True, None, 0):
            assert do("switch_choose", **one, on=on)["error"] == "project_accounts_off"
    assert said == [{"owner": "ana", "on": False, "client_id": "agent"}, {"owner": "ana", "on": False, "project_ref": LIBRARY}]


def test_our_right_is_translated_by_the_catalog_and_never_guessed():
    claim_of = service.claims_by_right({
        "delegated_to_kdcube": {"providers": {"google": {"claims": {READ: {}, "gmail:read": {}}}}},
        "delegated_credentials": {"rows": [
            {"grant": "mail:read", "connected_accounts": [{"provider_id": "google", "claims": ["gmail:read"]}]},
            {"grant": "mail:all", "connected_accounts": [{"provider_id": "google", "claims": ["a:b", "c:d"]}]}]}})
    assert claim_of("google", READ) == READ and claim_of("google", "mail:read") == "gmail:read"
    narrow = {"delegated_to_kdcube": {"providers": {"google": {"claims": {READ: {}, "docs:open": {}}}, "other": {"claims": [READ]}}},
              "delegated_credentials": {"grant": READ, "connected_accounts": [{"provider_id": "google", "claims": [READ]}]}}
    assert service.claims_by_right(narrow)("google", READ) == "docs:open"   # where the catalog has it
    assert service.claims_by_right(narrow)("other", READ) == READ
    assert claim_of("google", "mail:all") == claim_of("slack", "mail:read") == claim_of("google", "x:y") == ""


def test_the_signed_question_reaches_the_application_and_silence_raises():
    sent = []

    async def secret():
        return "s" * 40

    async def caller(*, data, **where):
        sent.append(where)
        return {"ok": True, "admin": True, "term": "t1", "request": _as_delivered(data)["request"]}

    ask = service.LenderQuestion(application="board@1-0", secret=secret, tenant="t", project="p", caller=caller)
    assert asyncio.run(ask(LIBRARY, "ana"))["term"] == "t1"
    assert sent == [{"bundle_id": "board@1-0", "operation": "project_account_lender_read", "route": "public",
                     "http_method": "POST"}]

    async def none():
        return ""

    for changes in ({"secret": none}, {"application": ""}):
        broken = service.LenderQuestion(**{"application": "board@1-0", "secret": secret, "tenant": "t", "project": "p",
                                           "caller": caller, **changes})
        with pytest.raises(RuntimeError):
            asyncio.run(broken(LIBRARY, "ana"))


def test_a_yes_that_is_over_is_told_nowhere_and_none_is_called_valid_while_nobody_can_be_asked(world):
    loan_id = world.lent()
    lists = lambda: [world.do("mine")["loans"], world.do("read", "ben", project_ref=LIBRARY)["loans"],
                     asyncio.run(world.people.for_agents_owner(project_ref=LIBRARY))]
    world.questions_about_yeses = 0
    assert [len(one) for one in lists()] == [1, 1, 1] and world.questions_about_yeses == 3
    world.admins.remove("ana")
    assert lists() == [[], [], []]

    async def away(_asked):
        raise ConnectionError("app.example")
    world.people._standing = away
    assert world.do("mine")["checked"] is False and len(world.do("mine")["loans"]) == 1
    assert [one["state"] for one in world.do("read", "ben", project_ref=LIBRARY)["loans"]] == ["unknown"]
    assert asyncio.run(world.people.for_agents_owner(project_ref=LIBRARY)) == []
    assert world.do("end", project_ref=LIBRARY, loan_id=loan_id)["ended"]


def test_running_agents_hear_of_each_change_and_of_nothing_else(world):
    world.ask()
    world.do("answer", session="browser", name="q", allow=False)
    assert world.heard == []
    loan_id = world.lent()
    world.do("lower", project_ref=LIBRARY, loan_id=loan_id, rights=[])
    world.do("end", project_ref=LIBRARY, loan_id=loan_id)
    assert world.heard == [(LIBRARY, "ana", False)] * 3


def test_a_change_stands_also_when_nobody_hears_of_it(monkeypatch):
    sent, silent, slow = [], [], []

    async def caller(*, data, operation, **_):
        sent.append((operation, {name: value for name, value in data["data"]["request"].items() if name != "request_id"}))
        if silent:
            raise ConnectionError("app.example")
        if slow:
            await asyncio.sleep(60)
        return {"ok": True, "request": data["data"]["request"]}

    async def secret():
        return "s" * 40
    ask = service.LenderQuestion(application="board@1-0", secret=secret, tenant="t", project="p", caller=caller)
    asyncio.run(ask.changed(LIBRARY, "ana", True))
    silent.append(True)
    asyncio.run(ask.changed(LIBRARY, "ana"))
    said = {"tenant": "t", "project": "p", "project_ref": LIBRARY, "subject": "ana"}
    assert sent == [("project_services_changed", {**said, "own_agents": True}), ("project_services_changed", {**said, "own_agents": False})]
    silent.clear(), slow.append(True)
    monkeypatch.setattr(service, "HINT_SECONDS", 0.01)
    asyncio.run(asyncio.wait_for(ask.changed(LIBRARY, "ana"), 5))   # nor does the person's page wait for long


def test_many_yeses_are_asked_about_in_few_questions():
    sent = []

    async def caller(*, data, operation, **_):
        request = data["data"]["request"]
        sent.append((operation, len(request["asked"])))
        return {"ok": True, "request": request, "terms": [one["subject"] for one in request["asked"]]}

    async def secret():
        return "s" * 40
    ask = service.LenderQuestion(application="board@1-0", secret=secret, tenant="t", project="p", caller=caller)
    asked = [{"project_ref": LIBRARY, "subject": f"p{n}", "service": "", "own_agents": False} for n in range(501)]
    assert asyncio.run(ask.standing(asked)) == [f"p{n}" for n in range(501)]
    assert sent == [("project_account_lenders_standing", 500), ("project_account_lenders_standing", 1)]


def test_the_list_of_cards_says_what_each_call_will_say(monkeypatch):
    """The Card of an agent that signed in through its machine's client is of the kind "automation"."""
    def card(access_id, **changes):
        return {"access_id": access_id, "client_id": f"agent-{access_id}", "grantor_subject": "ben", "source": "oauth",
                "card_kind": "automation", "control_card": {"binding": {"issuer_kind": "application", "issuer_ref": LIBRARY}},
                **changes}
    on = True
    cards = [card("present"), card("taken-out"), card("by-hand", source="manual"), card("no-project", control_card=None),
             card("the-limit", source="control"), card("of-ana", grantor_subject="ana")]

    async def chosen_of(*, owner, cards):
        assert owner == "ben" and (not cards or cards[0][:2] == ("agent-present", "present"))
        return {"taken-out": False}

    async def took_agents_out(*, owner):
        return False
    switch = SimpleNamespace(chosen_of=chosen_of, took_agents_out=took_agents_out)
    monkeypatch.setattr(_entrypoint, "_project_account_switch", lambda _entrypoint: switch)
    monkeypatch.setattr(_entrypoint, "_connections_config", lambda _entrypoint: {
        "project_accounts": {"enabled": on}})
    listing = {"ok": True, "platform_user_id": "ben", "items": cards}
    asyncio.run(_entrypoint._with_project_account_switches(SimpleNamespace(pg_pool=object()), listing))
    assert listing["project_accounts"] is True
    assert {item["access_id"]: item["project_accounts_on"] for item in cards if "project_accounts_on" in item} == {
        "present": True, "taken-out": False, "by-hand": False}
    # Who works in no project has no switch, and an earlier no is told.
    look = lambda: asyncio.run(_entrypoint._with_project_account_switches(SimpleNamespace(pg_pool=object()), listing))
    listing = {"ok": True, "platform_user_id": "ben", "items": [card("present"), card("taken-out", control_card=None)]}
    look()
    assert [item.get("project_accounts_no") for item in listing["items"]] == [None, True]
    listing = {"ok": True, "platform_user_id": "ben", "items": []}   # somebody's first agent
    look()
    assert listing["project_accounts"] is True and listing["project_accounts_taken_out"] is False
    on = False   # switched off for the whole server: nothing is offered
    listing = {"ok": True, "platform_user_id": "ben", "items": [card("present")]}
    look()
    assert "project_accounts" not in listing
