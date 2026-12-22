"""A person's own code: the provider account claims it, and only that person, signed in, connects it."""
from __future__ import annotations

import re

import pytest

from connection_hub.hub import edges as edges_module
from connection_hub.hub.edges import ConnectionEdgeStore


@pytest.fixture
def store(tmp_path):
    return ConnectionEdgeStore(tmp_path)


def _code(store, user="user-a", **values):
    return store.create_edge_challenge(provider="telegram", target_user_id=user, created_by=user,
                                       confirm_last=True, **values)["challenge_id"]


def _answer(store, code, action, subject="100", **values):
    return store.answer_edge_challenge(challenge_id=code, action=action, provider="telegram",
                                       provider_subject=subject, authority_id="telegram.bot", **values)


def _subjects(store, user="user-a"):
    return [edge["from"]["subject"] for edge in store.list_edges(target_user_id=user)]


def test_offer_and_claim_connect_nothing_and_confirming_connects(store):
    code = _code(store)
    assert _answer(store, code, "offer")["target_user_id"] == "user-a"
    assert store.get_edge_challenge(challenge_id=code)["status"] == "pending"
    assert _answer(store, code, "claim", label="Ana (@ana)")["status"] == "claimed"
    assert _subjects(store) == []
    done = store.confirm_claimed_challenge(challenge_id=code, target_user_id="user-a", accept=True)
    assert done["ok"] and done["edge"]["label"] == "Ana (@ana)" and done["edge"]["from"]["authority_id"] == "telegram.bot"
    assert _subjects(store) == ["100"]
    # a repeated press answers the same connection
    assert store.confirm_claimed_challenge(challenge_id=code, target_user_id="user-a", accept=True)["edge"] == done["edge"]


def test_not_mine_and_not_me_end_the_code(store):
    code = _code(store)
    assert _answer(store, code, "refuse")["status"] == "refused"
    assert _answer(store, code, "claim")["error"] == "connection_edge_challenge_not_pending"
    code = _code(store)
    _answer(store, code, "claim")
    assert store.confirm_claimed_challenge(challenge_id=code, target_user_id="user-a", accept=False)["ok"]
    again = store.confirm_claimed_challenge(challenge_id=code, target_user_id="user-a", accept=True)
    assert again["error"] == "connection_edge_challenge_not_claimed"
    assert _subjects(store) == []


def test_one_claim_per_code_and_only_its_person_confirms(store):
    code = _code(store)
    _answer(store, code, "claim", subject="100")
    assert _answer(store, code, "claim", subject="100")["ok"]
    assert _answer(store, code, "claim", subject="200")["error"] == "connection_edge_challenge_not_pending"
    assert _answer(store, code, "refuse", subject="200")["error"] == "connection_edge_challenge_not_pending"
    other = store.confirm_claimed_challenge(challenge_id=code, target_user_id="user-b", accept=True)
    assert other == {"ok": False, "error": "connection_edge_challenge_not_found"}
    assert _subjects(store) == [] and _subjects(store, "user-b") == []


def test_nothing_is_confirmed_before_a_claim_or_after_the_end(store, monkeypatch):
    code = _code(store)
    early = store.confirm_claimed_challenge(challenge_id=code, target_user_id="user-a", accept=True)
    assert early["error"] == "connection_edge_challenge_not_claimed"
    _answer(store, code, "claim")
    late = edges_module._now() + 601
    monkeypatch.setattr(edges_module, "_now", lambda: late)
    assert store.get_edge_challenge(challenge_id=code)["status"] == "expired"
    ended = store.confirm_claimed_challenge(challenge_id=code, target_user_id="user-a", accept=True)
    assert ended["error"] == "connection_edge_challenge_expired" and _subjects(store) == []


def test_the_account_itself_undoes_only_the_connection_its_code_made(store):
    code = _code(store)
    _answer(store, code, "claim")
    assert _answer(store, code, "disconnect")["error"] == "connection_edge_challenge_not_completed"
    store.confirm_claimed_challenge(challenge_id=code, target_user_id="user-a", accept=True)
    assert _answer(store, code, "disconnect", subject="200")["error"] == "connection_edge_challenge_not_completed"
    assert _subjects(store) == ["100"]
    assert _answer(store, code, "disconnect")["ok"] and _subjects(store) == []
    # the same account, connected to somebody else later: the old message's button doesn't reach that
    store.upsert_edge(from_provider="telegram", from_subject="100", to_user_id="user-b")
    assert _answer(store, code, "disconnect")["error"] == "connection_edge_belongs_to_another_principal"
    assert _subjects(store, "user-b") == ["100"]


def test_a_finished_code_never_answers_whose_the_account_is_now(store):
    code = _code(store)
    _answer(store, code, "claim")
    store.confirm_claimed_challenge(challenge_id=code, target_user_id="user-a", accept=True)
    _answer(store, code, "disconnect")
    for owner in ("", "user-b"):   # connected to nobody, then to somebody else
        if owner:
            store.upsert_edge(from_provider="telegram", from_subject="100", from_authority_id="telegram.bot",
                              to_user_id=owner)
        again = store.confirm_claimed_challenge(challenge_id=code, target_user_id="user-a", accept=True)
        assert again == {"ok": False, "error": "connection_edge_challenge_not_connected"}


def test_no_person_has_no_accounts_to_replace(store):
    store.upsert_edge(from_provider="telegram", from_subject="1", to_user_id="user-b")
    assert store.replaced_edges(target_user_id="", provider="telegram", provider_subject="2") == []


def test_a_code_finished_in_telegram_also_keeps_one_account_and_takes_nobodys(store):
    store.upsert_edge(from_provider="telegram", from_subject="1", from_authority_id="telegram.old", to_user_id="user-a")
    store.upsert_edge(from_provider="telegram", from_subject="3", from_authority_id="telegram.old", to_user_id="user-b")

    def finish(subject):
        code = store.create_edge_challenge(provider="telegram", target_user_id="user-a",
                                           created_by="user-a")["challenge_id"]
        return store.complete_edge_challenge(challenge_id=code, provider="telegram", provider_subject=subject,
                                             metadata={"authority_id": "telegram.bot"})

    assert finish("3")["error"] == "connection_edge_conflict"
    assert (_subjects(store), _subjects(store, "user-b")) == (["1"], ["3"])
    assert finish("2")["ok"] and _subjects(store) == ["2"]


def test_the_code_fits_a_telegram_link(store):
    # Telegram allows 64 characters after ``start=``, of these kinds only
    for _ in range(50):
        assert re.fullmatch(r"[A-Za-z0-9_-]{16,50}", _code(store))


def test_a_proof_from_the_provider_alone_never_completes_such_a_code(store):
    code = _code(store)
    done = store.complete_edge_challenge(challenge_id=code, provider="telegram", provider_subject="666")
    assert done == {"ok": False, "error": "connection_edge_challenge_requires_confirmation"}
    assert _subjects(store) == []


def test_a_code_without_confirm_last_is_not_answered_here(store):
    code = store.create_edge_challenge(provider="telegram", target_user_id="user-a", created_by="user-a")["challenge_id"]
    assert _answer(store, code, "offer")["error"] == "connection_edge_challenge_not_found"


def test_an_account_of_another_person_is_refused_whichever_bot_proved_it(store):
    store.upsert_edge(from_provider="telegram", from_subject="100", from_authority_id="telegram.other",
                      to_user_id="user-b")
    code = _code(store)
    for action in ("offer", "claim"):
        assert _answer(store, code, action)["error"] == "connection_edge_belongs_to_another_principal"
    assert _answer(store, code, "refuse")["status"] == "refused"
    assert _subjects(store, "user-b") == ["100"]


def test_an_account_connected_elsewhere_after_the_claim_is_not_taken(store):
    code = _code(store)
    _answer(store, code, "claim")
    store.upsert_edge(from_provider="telegram", from_subject="100", to_user_id="user-b")
    done = store.confirm_claimed_challenge(challenge_id=code, target_user_id="user-a", accept=True)
    assert done["error"] == "connection_edge_conflict" and _subjects(store) == []


@pytest.mark.parametrize("way", ["board", "telegram"])
def test_connecting_another_telegram_replaces_the_earlier_one(store, way):
    store.upsert_edge(from_provider="telegram", from_subject="1", from_authority_id="telegram.old", to_user_id="user-a")
    store.upsert_edge(from_provider="oidc", from_subject="1", to_user_id="user-a")
    if way == "board":
        code = _code(store)
        _answer(store, code, "claim", subject="2")
        assert store.confirm_claimed_challenge(challenge_id=code, target_user_id="user-a", accept=True)["ok"]
    else:
        code = store.create_provider_claim_challenge(provider="telegram", provider_subject="2")["challenge_id"]
        assert store.claim_provider_challenge(challenge_id=code, target_user_id="user-a")["ok"]
    assert sorted((edge["from"]["provider"], edge["from"]["subject"]) for edge in store.list_edges(target_user_id="user-a")) \
        == [("oidc", "1"), ("telegram", "2")]


def test_the_same_oidc_subject_of_two_issuers_stays_two_people(store):
    for issuer, user in (("issuer-a", "user-a"), ("issuer-b", "user-b")):
        code = store.create_provider_claim_challenge(provider="oidc", provider_subject="7",
                                                     metadata={"authority_id": issuer})["challenge_id"]
        assert store.claim_provider_challenge(challenge_id=code, target_user_id=user)["ok"]
    assert _subjects(store) == ["7"] and _subjects(store, "user-b") == ["7"]
