"""The agent grant route passes the conversation the consent was raised in to the Hub service."""

from __future__ import annotations

from pathlib import Path

import pytest

from kdcube_ai_app.apps.chat.sdk.runtime.dynamic_module_loader import load_dynamic_module_for_path

BUNDLE_ROOT = Path(__file__).resolve().parents[1]


def _module():
    _name, module = load_dynamic_module_for_path(BUNDLE_ROOT / "entrypoint.py")
    return module


def test_the_conversation_and_its_epoch_are_read_from_the_request() -> None:
    module = _module()
    assert module._consent_conversation({}) == {}
    assert module._consent_conversation({"conversation_id": " c1 "}) == {"conversation_id": "c1",
                                                                         "conversation_epoch": None}
    assert module._consent_conversation({"conversation_id": "c1", "conversation_epoch": "4"}) == {
        "conversation_id": "c1", "conversation_epoch": 4}
    with pytest.raises(ValueError):
        module._consent_conversation({"conversation_id": "c1", "conversation_epoch": "x"})


def test_the_agent_grant_route_hands_it_to_create_access() -> None:
    source = (BUNDLE_ROOT / "entrypoint.py").read_text()
    route = source[source.index("async def delegated_agent_grant_create"):]
    call = route[route.index("result = await access_service.create_access(", route.index('elif not client_id.startswith("kdcube-agent:")')):]
    assert "**_consent_conversation(payload)" in call[:call.index(")\n")]


def test_the_link_the_widget_and_the_route_agree_on_the_conversation_fields() -> None:
    """The names a link carries, the widget reads and sends, and the route takes are one contract."""
    import re
    from urllib.parse import parse_qs, urlsplit

    from connection_hub.delegated_credentials.consent_denial import connection_hub_grant_url

    module = _module()
    url = connection_hub_grant_url(tenant="t", project="p", client_id="kdcube-agent:app@1-0:main", resource="r",
                                   claims=["slack:post"], agent_card_consent=True, conversation_id="c1",
                                   conversation_epoch=3)
    link = {key: values[0] for key, values in parse_qs(urlsplit(url).query).items()}
    widget = BUNDLE_ROOT / "ui" / "widgets" / "connections" / "src" / "features" / "delegatedAccess"
    reads = set(re.findall(r"get\('(conversation_[a-z]+)'\)", (widget / "agentCardConsent.ts").read_text()))
    sends = set(re.findall(r"\{ (conversation_[a-z]+): conversation", (widget / "agentGrantPayload.ts").read_text()))
    assert reads == sends == {"conversation_id", "conversation_epoch"}
    assert reads <= set(link)
    # The widget sends the link's values under the same names; the route reads exactly those.
    payload = {name: link[name] for name in sends}
    assert module._consent_conversation(payload) == {"conversation_id": "c1", "conversation_epoch": 3}
