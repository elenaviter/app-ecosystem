"""The Control cards tab's list: native descriptor Controls for platform administrators only, and the
Control Cards managed by apps that the viewer may already read (their own; an application's, for an
administrator)."""

from __future__ import annotations

import pytest

from connection_hub.delegated_credentials.control_cards_overview import list_control_cards
from test_agent_capability_control_sync import OWNER, RESOURCE
from test_descriptor_control_migration import _with_legacy_copy


@pytest.mark.asyncio
async def test_an_administrator_sees_the_shared_control_and_each_copy_with_its_bound_cards(tmp_path):
    service, store, card, copy, shared = await _with_legacy_copy(tmp_path)

    view = await list_control_cards(store, viewer_subject="admin-1", platform_admin=True)

    assert view["ok"] is True and view["platform_admin"] is True
    [shared_row] = view["native"]["shared"]
    assert shared_row["control_id"] == shared.access_id and shared_row["holder"] == "application"
    assert shared_row["issuer_ref"] == RESOURCE
    # The owner's Agent Card still names the copy, so the shared Control is not used yet.
    assert shared_row["bound_agent_cards"] == 0 and shared_row["unused"] is True
    [copy_row] = view["native"]["copies"]
    assert copy_row["control_id"] == copy.access_id and copy_row["owner"] == OWNER
    assert copy_row["bound_agent_cards"] == 1 and copy_row["holder"] == "user"
    assert all(row["issuer_kind"] != shared.issuer_kind for row in view["managed"])


@pytest.mark.asyncio
async def test_an_ordinary_viewer_gets_no_native_section_and_only_their_own_app_controls(tmp_path):
    service, store, card, copy, shared = await _with_legacy_copy(tmp_path)

    owner_view = await list_control_cards(store, viewer_subject=OWNER, platform_admin=False)
    stranger_view = await list_control_cards(store, viewer_subject="someone-else", platform_admin=False)

    assert owner_view["native"] is None and stranger_view["native"] is None
    # A descriptor Control is never listed as managed by an app, even to the copy's owner.
    assert all(row["control_id"] not in (copy.access_id, shared.access_id) for row in owner_view["managed"])
    assert all(row["holder"] == "you" for row in owner_view["managed"])
    assert stranger_view["managed"] == []


@pytest.mark.asyncio
async def test_the_list_carries_no_credential_fields(tmp_path):
    service, store, card, copy, shared = await _with_legacy_copy(tmp_path)

    view = await list_control_cards(store, viewer_subject="admin-1", platform_admin=True)

    allowed = {"control_id", "label", "issuer_kind", "issuer_ref", "holder", "revision", "bound_agent_cards",
               "unused", "owner"}
    for row in view["native"]["shared"] + view["native"]["copies"] + view["managed"]:
        assert set(row) <= allowed
