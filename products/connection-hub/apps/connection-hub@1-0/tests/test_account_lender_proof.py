from __future__ import annotations

import copy

import pytest

from hub_services import hub_service

_proof = hub_service("account_lender_proof")
AccountLenderAnswerInvalid, read_account_lender_answer = _proof.AccountLenderAnswerInvalid, _proof.read_account_lender_answer
sign_account_lender_question = _proof.sign_account_lender_question
verify_account_lender_question = _proof.verify_account_lender_question

SECRET, NOW = "s" * 40, 1_800_000_000


def question(**changes):
    return sign_account_lender_question(**{
        "secret": SECRET, "application": "board", "tenant": "t", "project": "p", "project_ref": "project:library",
        "subject": "ana", "now": NOW, **changes})


def verified(body, **changes):
    return verify_account_lender_question(**{"secret": SECRET, "application": "board", "body": body, "now": NOW, **changes})


def test_only_the_question_that_was_signed_is_answered():
    body = question()
    assert verified(body).allowed
    assert not verified(body, secret="x" * 40).allowed
    assert not verified(body, application="shop").allowed
    assert not verified(body, now=NOW + 3600).allowed
    for name, other in (("subject", "ben"), ("project_ref", "project:choir"), ("for_page", True), ("tenant", "u"), ("caller", "ben")):
        changed = copy.deepcopy(body)
        changed["request"][name] = other
        assert not verified(changed).allowed
    for broken in (None, {}, {"request": body["request"]}, {**body, "request": {**body["request"], "more": "1"}}):
        assert not verified(broken).allowed


def test_only_an_answer_to_this_question_counts():
    body = question()
    answer = {"ok": True, "admin": True, "term": "m1.4", "request": body["request"]}
    assert read_account_lender_answer(body, answer) == {"admin": True, "term": "m1.4", "project_title": "",
                                                        "paused_until": ""}
    assert read_account_lender_answer(body, {**answer, "paused_until": "2027-01-03"})["paused_until"] == "2027-01-03"
    no = read_account_lender_answer(body, {**answer, "admin": False, "term": None})
    assert (no["admin"], no["term"]) == (False, "")
    for bad in (None, {}, {**answer, "ok": False}, {**answer, "admin": "yes"}, {**answer, "term": ""}, {**answer, "paused_until": True},
                {**answer, "request": question()["request"]}, {**answer, "request": None}):
        with pytest.raises(AccountLenderAnswerInvalid):
            read_account_lender_answer(body, bad)
