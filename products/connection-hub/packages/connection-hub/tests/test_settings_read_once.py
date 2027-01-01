# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""The settings are read once for each content: a change counts at the next question, both ways."""

from __future__ import annotations

import copy
import json
import pickle
from collections import OrderedDict
from collections.abc import Mapping
from dataclasses import FrozenInstanceError, fields, is_dataclass
from types import MappingProxyType, SimpleNamespace

import pytest

from connection_hub.delegated_credentials.oauth import config as module

MAIL, NOTES = "https://app.example.test/mail", "https://app.example.test/notes"


def _connections(*resources, **oauth):
    return {"delegated_credentials": {"oauth": {
        "enabled": True, **oauth,
        "resources": [{"resource": one, "grants": ["read"], "named_services": {"notes": {"actions": {"list": ["read"]}}},
                       "tools": [{"name": "search", "grants": ["read"]}]} for one in resources]}}}


@pytest.fixture(autouse=True)
def reads(monkeypatch):
    module._config_of.cache_clear()
    done, plain = [], module._read_config
    monkeypatch.setattr(module, "_read_config", lambda *given: done.append(1) or plain(*given))
    yield done
    module._config_of.cache_clear()


def _names(connections):
    return [one.resource for one in module.oauth_delegated_config_from_connections(connections).resources]


def test_the_same_settings_are_read_once_whoever_brings_them(reads):
    first = module.oauth_delegated_config_from_connections(_connections(MAIL))
    for again in (_connections(MAIL), copy.deepcopy(_connections(MAIL))):
        assert module.oauth_delegated_config_from_connections(again) == first
    assert len(reads) == 1


def test_a_service_switched_off_is_gone_at_the_next_question_and_back_when_switched_on():
    both, one = _connections(MAIL, NOTES), _connections(NOTES)
    for connections, expected in ((both, [MAIL, NOTES]), (one, [NOTES]), (both, [MAIL, NOTES]), (one, [NOTES])):
        assert _names(connections) == expected
    for enabled in (True, False, True, False):
        assert module.oauth_delegated_config_from_connections(_connections(MAIL, enabled=enabled)).enabled is enabled


def test_settings_changed_in_place_count_at_once_and_reach_into_no_earlier_answer():
    live = _connections(MAIL, NOTES)
    before = module.oauth_delegated_config_from_connections(live)
    rows = live["delegated_credentials"]["oauth"]["resources"]
    rows[1]["named_services"]["notes"]["actions"]["delete"] = ["write"]
    rows.pop(0)
    assert _names(live) == [NOTES]
    assert "delete" in str(module.oauth_delegated_config_from_connections(live).resources[0].named_services)
    assert _names(_connections(MAIL, NOTES)) == [MAIL, NOTES]
    kept = module.oauth_delegated_config_from_connections(_connections(MAIL, NOTES))
    assert kept == before and "delete" not in str(kept.resources[1].named_services)


def test_what_only_looks_equal_is_read_by_itself(reads):
    for mark in (False, 0, 1, True, "1"):  # equal to one another for a dict, not for the reader
        rows = [{"resource": MAIL, "admin_only": mark}]
        found = module.oauth_delegated_config_from_connections({"delegated_credentials": {"oauth": {"resources": rows}}})
        assert found.resources[0].admin_only is bool(mark)
    assert len(reads) == 5


def test_the_hosts_own_defaults_count_too():
    for tenant in ("one", "two", "one"):
        host = SimpleNamespace(TENANT=tenant, PROJECT="p", AUTH=SimpleNamespace(AUTH_TOKEN_COOKIE_NAME="c-" + tenant))
        found = module.oauth_delegated_config(settings=host)
        assert (found.tenant, found.project, found.auth_cookie_name) == (tenant, "p", "c-" + tenant)


def test_settings_of_another_form_are_read_every_time(reads):
    plain = _connections(MAIL)["delegated_credentials"]["oauth"]
    for form in (MappingProxyType(plain), {**plain, "resources": [OrderedDict(plain["resources"][0], other=object())]}):
        for _ in range(2):
            state = SimpleNamespace(oauth_delegated_config=form)
            assert [one.resource for one in module.oauth_delegated_config(
                SimpleNamespace(state=state)).resources] == [MAIL]
    assert len(reads) == 3  # the first form is the settings in a wrapper: its content can be told


def _asked_at(address, oauth):
    return module.oauth_delegated_config(SimpleNamespace(state=SimpleNamespace(
        oauth_delegated_config={**oauth, **({"issuer": address} if address else {})})))


def test_an_address_taken_from_a_request_is_answered_and_not_kept(reads):
    oauth = _connections(MAIL)["delegated_credentials"]["oauth"]
    for number in range(100):
        assert _asked_at(f"https://visitor-{number}.example.test", oauth).issuer == f"https://visitor-{number}.example.test"
    assert not _asked_at("", oauth).issuer  # nothing of the last request is left
    assert len(reads) == 1 and module._config_of.cache_info().currsize == 1


def test_an_address_in_the_settings_counts_and_a_changed_one_at_once():
    for address in ("https://hub.example.test", "https://new.example.test", "https://hub.example.test"):
        found = module.oauth_delegated_config_from_connections(_connections(MAIL, issuer=address))
        assert (found.issuer, [one.resource for one in found.resources]) == (address, [MAIL])


def _inner(value, path="config"):
    """Every mapping and list in an answer, with its place."""
    if is_dataclass(value):
        for one in fields(value):
            yield from _inner(getattr(value, one.name), f"{path}.{one.name}")
    elif isinstance(value, (Mapping, list, tuple)):
        if not isinstance(value, tuple):
            yield path, value
        for name, one in value.items() if isinstance(value, Mapping) else enumerate(value):
            yield from _inner(one, f"{path}[{name!r}]")


def test_nobody_can_write_into_the_shared_answer_at_any_depth():
    found = module.oauth_delegated_config_from_connections(_connections(MAIL, consent_ui={"host": {"alias": "x", "more": ["y"]}}))
    plain = copy.deepcopy(found)
    inner = list(_inner(found))
    assert any("named_services" in path for path, _ in inner)
    for path, value in inner:
        for write in ("clear", "pop", "update", "setdefault", "append", "extend", "sort"):
            if hasattr(value, write):
                with pytest.raises(TypeError, match="shared by every request"):
                    getattr(value, write)()
        with pytest.raises(TypeError, match="shared by every request"):
            value[0] = "written"
        assert json.loads(json.dumps(value)) == value, path
        for copied in (copy.copy(value), copy.deepcopy(value), pickle.loads(pickle.dumps(value)), value.copy()):
            assert copied == value and type(copied) in (dict, list), path
    assert found == plain
    copy.deepcopy(found.resources[0].named_services)["mine"] = 1  # a copy is the caller's own


def test_settings_with_a_value_of_another_kind_are_not_shared(reads):
    settings = _connections(MAIL, consent_ui={"host": {"alias": "x", "some": {"a", "b"}, "deeper": [{"c"}]}})
    first = module.oauth_delegated_config_from_connections(settings)
    held = [value for _, value in _inner(first) if "some" in value]
    assert held  # the set has reached the answer
    for value in held:
        value["some"].add("written")
    again = module.oauth_delegated_config_from_connections(settings)
    assert [value["some"] for _, value in _inner(again) if "some" in value] == [{"a", "b"}] * len(held)
    assert first is not again and [one.resource for one in again.resources] == [MAIL]
    assert module._config_of.cache_info().currsize == 0  # not even the content as a key


def test_the_shared_answer_has_no_field_to_set():
    with pytest.raises(FrozenInstanceError):
        module.oauth_delegated_config_from_connections(_connections(MAIL)).enabled = False
