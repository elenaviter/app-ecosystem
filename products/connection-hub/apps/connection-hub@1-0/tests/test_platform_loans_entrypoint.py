"""How the app puts a loan at one of this platform's own servers together: the call on this machine, the lender's roles, the ends."""

from __future__ import annotations

import asyncio
import json
import socket
from contextlib import asynccontextmanager
from inspect import signature
from types import SimpleNamespace

import pytest

from connection_hub.delegated_credentials.cards.identity import stable_resident_access_id
from connection_hub.delegated_credentials.resource_operations import resource_matches
from connection_hub.invocation_policy.models import POLICY_ONCE
from kdcube_ai_app.apps.chat.sdk import identity_authority
from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub import delegated_mcp
from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.remote_mcp import host
from test_project_servers_entrypoint import LIBRARY, app, module  # noqa: F401 - app is a fixture

ACCESS = "access-of-the-loan-0001"
PUBLIC = "https://hub.example/api/kites/mcp/kites"


@asynccontextmanager
async def here(monkeypatch, *, away=""):
    """A server on this machine in the place of the platform's own; with ``away`` it sends everybody elsewhere."""
    uvicorn = pytest.importorskip("uvicorn")
    seen = []
    answers = {
        "initialize": {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}}, "serverInfo": {"name": "x", "version": "1"}},
        "tools/list": {"tools": [{"name": "fly", "description": "Fly it", "inputSchema": {"type": "object"}}]},
        "tools/call": {"resultType": "complete", "content": [{"type": "text", "text": json.dumps({"ok": True, "ret": 7})}]}}

    async def server_app(scope, receive, send):
        body, more = b"", True
        while more:
            part = await receive()
            body, more = body + part.get("body", b""), part.get("more_body", False)
        asked = json.loads(body) if body else {}
        method = asked.get("method", "")
        headers = {name.decode(): value.decode() for name, value in scope["headers"]}
        seen.append((method, scope["path"], headers, asked.get("params")))
        reply, code = {"jsonrpc": "2.0", "id": asked.get("id"), "result": answers.get(method, {})}, 200
        more_headers = []
        if away:
            code, more_headers = 307, [(b"location", away.encode())]
        elif "id" not in asked:
            code = 202 if scope["method"] == "POST" else 405
        await send({"type": "http.response.start", "status": code,
                    "headers": [(b"content-type", b"application/json"), *more_headers]})
        await send({"type": "http.response.body", "body": json.dumps(reply).encode() if code == 200 else b""})

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        monkeypatch.setattr(delegated_mcp, "kdcube_runtime_local_base", lambda: f"http://127.0.0.1:{port}")
        server = uvicorn.Server(uvicorn.Config(server_app, log_config=None, lifespan="off"))
        serving = asyncio.create_task(server.serve([listener]))
        while not server.started:
            await asyncio.sleep(0.01)
        try:
            yield seen
        finally:
            server.should_exit = True
            await serving


def test_the_server_is_called_on_this_machine_with_the_access_and_nothing_else(app, monkeypatch):  # noqa: F811
    async def body():
        async with here(monkeypatch) as seen:
            answer = await module._platform_loans(app)._send(PUBLIC, ACCESS, "fly", {"account_id": "acc-1"})
            assert answer["ret"] == 7
            assert {path for _, path, _, _ in seen} == {"/api/kites/mcp/kites"}
            assert {headers.get("authorization") for _, _, headers, _ in seen} == {f"Bearer {ACCESS}"}
            assert not {name for _, _, headers, _ in seen for name in headers} & {"cookie", "x-forwarded-for", "x-id-token"}
            [asked] = [params for method, _, _, params in seen if method == "tools/call"]
            # where the platform can leave the question out, nothing is asked before it: one call counts once on the loan's Card
            assert (len(seen) == 1) is ("server_of_this_release" in signature(host.KDCubeRemoteMCPTransport).parameters)
            assert (asked["name"], asked["arguments"]) == ("fly", {"account_id": "acc-1"})
    asyncio.run(asyncio.wait_for(body(), 30))


def test_a_platform_that_cannot_leave_the_question_out_still_calls(app, monkeypatch):  # noqa: F811
    class Earlier(host.KDCubeRemoteMCPTransport):
        def __init__(self, *, endpoint_policy):
            super().__init__(endpoint_policy=endpoint_policy)
    monkeypatch.setattr(host, "KDCubeRemoteMCPTransport", Earlier)

    async def body():
        async with here(monkeypatch) as seen:
            assert (await module._platform_loans(app)._send(PUBLIC, ACCESS, "fly", {}))["ret"] == 7
            methods = [method for method, *_ in seen]
            assert len(methods) > 1 and methods.count("tools/call") == 1
    asyncio.run(asyncio.wait_for(body(), 30))


def test_a_server_that_sends_the_call_elsewhere_is_not_followed(app, monkeypatch):  # noqa: F811
    async def body():
        async with here(monkeypatch) as other:
            port = delegated_mcp.kdcube_runtime_local_base().rsplit(":", 1)[1]
            async with here(monkeypatch, away=f"http://127.0.0.1:{port}/mcp") as seen:
                with pytest.raises(Exception):
                    await module._platform_loans(app)._send(PUBLIC, ACCESS, "fly", {})
                assert seen and other == []
    asyncio.run(asyncio.wait_for(body(), 30))


def test_the_access_goes_to_no_other_address(monkeypatch):
    monkeypatch.setattr(delegated_mcp, "self_hosted_url", lambda _conn, url: url)
    with pytest.raises(ValueError, match="not_on_this_machine"):
        module._own_address(PUBLIC)


@pytest.mark.parametrize("reason,status,said,ends,again", [
    ("target_authority_unavailable", 503, "project_server_unavailable", False, True),
    ("target_authority_identity_unresolved", 403, "lender_may_not_lend_this", False, False),
    ("target_authority_identity_disabled", 403, "lender_may_not_lend_this", True, False)])
def test_only_a_person_who_was_switched_off_ends_a_loan(app, monkeypatch, reason, status, said, ends, again):  # noqa: F811
    async def resolve(**_):
        raise identity_authority.PlatformAuthorityResolutionError(reason, status)
    monkeypatch.setattr(identity_authority, "resolve_native_platform_identity", resolve)
    with pytest.raises(module.ProjectAccountRefused) as refusal:
        asyncio.run(module._present_person(app, "ana"))
    assert (refusal.value.reason, refusal.value.retryable) == (said, again)
    assert isinstance(refusal.value, module.LenderMayNot) is ends


def test_the_card_gets_the_roles_the_platform_has_now(app, monkeypatch):  # noqa: F811
    async def resolve(*, tenant, project, platform_user_id):
        assert (tenant, project) == ("tenant", "project")
        return SimpleNamespace(user_id=platform_user_id, roles=("registered",), permissions=("read",))
    monkeypatch.setattr(identity_authority, "resolve_native_platform_identity", resolve)
    assert asyncio.run(module._present_person(app, "ana")) == {
        "user_id": "ana", "sub": "ana", "roles": ["registered"], "permissions": ["read"]}


@pytest.mark.parametrize("policy,asks", [
    ((POLICY_ONCE, "kites*"), True), ((POLICY_ONCE, "other"), False), (("always", "kites*"), False)])
def test_a_person_wanted_for_each_call_is_heard_from_both_cards(app, monkeypatch, policy, asks):  # noqa: F811
    assert resource_matches("kites*", "kites*")

    class Policies:
        async def list_for_card(self, *, owner_subject, access_id):
            return [SimpleNamespace(mode=policy[0], authority=SimpleNamespace(resource=policy[1]))] if access_id == "control" else []
    monkeypatch.setattr(module, "_invocation_policy_service", lambda _: Policies())
    found = SimpleNamespace(caller_card=SimpleNamespace(grantor_subject="ben", access_id="agent"),
                            control_card=SimpleNamespace(grantor_subject="hub", access_id="control"))
    assert asyncio.run(module._platform_loans(app)._asks(found, "kites*")) is asks


def test_an_account_is_removed_only_after_its_loans_and_their_cards_ended(app, monkeypatch):  # noqa: F811
    order, heard, broken = [], [], []
    rows = [{"loan_id": number * 32, "project_ref": where, "own_agents": own, "connector_id": name, "lender_subject": "ana"}
            for number, where, own, name in (
                ("1", LIBRARY, False, "platform:kind:kites:acc-1"), ("2", "work:project:choir", True, "platform:other:kites:acc-1"),
                ("3", LIBRARY, False, "platform:kind:kites:acc-2"), ("4", LIBRARY, False, "platform:kind:balls:acc-1"),
                ("5", LIBRARY, False, "mcp_1"))]

    class Loans:
        async def open_of_lender(self, owner):
            assert owner == "ana"
            return rows

        async def end(self, *, loan_id, reason, ended_by, **_):
            if broken:
                raise ConnectionError("db.example")
            order.append(("loan", loan_id[0], reason, ended_by))

    class Access:
        async def revoke_access(self, user, *, access_id):
            order.append(("card", next(row["loan_id"][0] for row in rows if access_id == stable_resident_access_id(
                "ana", f"connection-hub-loan:{row['loan_id']}"))))
            return {"ok": True}

    async def access_service(*_):
        return Access()

    async def changed(*what):
        heard.append(what)
    monkeypatch.setattr(module, "_project_server_loans", lambda _: Loans())
    monkeypatch.setattr(module, "_automation_access_service", access_service)
    monkeypatch.setattr(module, "_project_account_lender", lambda _: SimpleNamespace(changed=changed))
    forgotten = []

    class Recipients:
        async def forget_account(self, **whose):
            forgotten.append(whose)
    monkeypatch.setattr(module, "_mail_recipients", lambda _: Recipients())
    asyncio.run(module._end_platform_loans(app, "ana", "kites", "acc-1"))
    assert forgotten == [{"lender_subject": "ana", "provider_id": "kites", "account_id": "acc-1"}]
    assert order == [("loan", "1", module.END_ACCOUNT, "ana"), ("card", "1"), ("loan", "2", module.END_ACCOUNT, "ana"), ("card", "2")]
    assert sorted(heard) == [("work:project:choir", "ana", True), (LIBRARY, "ana", False)]
    broken.append(True)
    with pytest.raises(ConnectionError):   # the account stays then
        asyncio.run(module._end_platform_loans(app, "ana", "kites", "acc-1"))


def test_a_server_is_asked_inside_this_process_and_once_in_a_request(app, monkeypatch):  # noqa: F811
    """By the platform's own call: no address, no Card and no person goes with it."""
    from kdcube_ai_app.apps.chat.sdk.infra import bundle_operations

    asked = []

    async def says(**what):
        asked.append(what)
        return [{"name": "fly", "description": "Fly it", "inputSchema": {"type": "object"}}]
    resource = "*/api/integrations/bundles/*/*/kites@1-0/public/mcp/kites*"
    settings = {"delegated_credentials": {"oauth": {"resources": [
        {"resource": resource, "project_decides": True, "tools_from_server": True}]}}}
    monkeypatch.setattr(bundle_operations, "call_bundle_tool_list", says)
    monkeypatch.setattr(module, "_connections_config", lambda _: settings)
    monkeypatch.setattr(module, "_own_server_address", lambda *_: PUBLIC)

    async def secret(_):
        return "s"
    monkeypatch.setattr(module, "_delegated_to_kdcube_oauth_state_secret", secret)

    async def body():
        say = module.ServersSay(module._own_server_says)
        loans, once_more = module._platform_loans(app, say), await module._platform_servers(app, say)
        for _ in range(2):
            assert [tool.name for tool in await loans._list_tools(PUBLIC, ACCESS)] == ["fly"]
        await once_more.doors()
    asyncio.run(body())
    assert asked == [{"bundle_id": "kites@1-0", "endpoint_alias": "kites", "route": "public"}]
    with pytest.raises(ValueError):
        asyncio.run(module._own_server_says("urn:elsewhere"))


def test_a_persons_page_leaves_out_the_cards_of_loans(app, monkeypatch):  # noqa: F811
    class Access:
        async def list_access(self, _user):
            return {"ok": True, "platform_user_id": "ana", "items": [
                {"client_id": "connection-hub-loan:look"}, {"client_id": "mine", "access_id": "a"}]}

    async def service(*_):
        return Access()

    async def switches(*_):
        return None
    monkeypatch.setattr(module, "_automation_access_service", service)
    monkeypatch.setattr(module, "_with_project_account_switches", switches)
    listing = asyncio.run(module._delegated_access_listing(
        app, None, {}, SimpleNamespace(lap=lambda _: None), policies_omitted=True))
    assert [one["client_id"] for one in listing["items"]] == ["mine"]
