"""Connections for user-supplied IMAP endpoints, using only local fixtures."""

import asyncio
import imaplib
import socket
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from dataclasses import replace
from types import SimpleNamespace

import pytest

from connection_hub.delegated_to_kdcube.config import delegated_to_kdcube_config
from connection_hub.delegated_to_kdcube.operations import operations_for_user
from hub_services import hub_service
from test_project_account_mail import A, MAIL, WHO, MailWorld, accounts, tools
from test_project_accounts import _entrypoint

mail = hub_service("other_mailbox")
OWNER = "person"
EMAIL = "reader@mail.example.test"
HOST = "imap.example.test"
OTHER_HOST = "imap.other.example.test"
PASSWORD = "fixture-password"


class FixtureStore:
    user_id = OWNER

    def __init__(self):
        self.accounts, self.secrets = {}, {}

    async def get_account(self, account_id, *, for_write=False):
        return self.accounts.get(account_id)

    async def list_accounts(self, *, provider_id=""):
        return [account for account in self.accounts.values() if not provider_id or account.provider_id == provider_id]

    def _account_section(self, _account):
        return nullcontext()

    def account_delete_hold_key(self, account_id):
        return account_id

    async def _prop(self, key):
        return None

    async def _prop_for_write(self, key):
        return None

    async def set_credential(self, credential_id, credential):
        self.secrets[credential_id] = credential

    async def get_credential(self, credential_id):
        return self.secrets.get(credential_id, {})

    async def delete_credential(self, credential_id):
        self.secrets.pop(credential_id, None)

    async def _upsert_account(self, account):
        stored = replace(account, incarnation=f"version-{len(self.secrets)}")
        self.accounts[stored.account_id] = stored
        return stored

    async def _set_account_status(self, account_id, status, *, credential_status):
        stored = replace(self.accounts[account_id], status=status, metadata={"credential_status": credential_status})
        self.accounts[account_id] = stored
        return stored


class FixtureLimits:
    def __init__(self):
        self.attempts = 0

    async def attempt(self, owner):
        assert owner == OWNER
        self.attempts += 1
        if self.attempts > 5:
            raise mail.MailboxRefused("mailbox_too_many_tries")

    async def run(self, owner, action):
        assert owner == OWNER
        return await action()


@pytest.fixture
def world():
    store, limits = FixtureStore(), FixtureLimits()
    new, sure = [], [True]

    async def connects_new(owner, account_id):
        assert await store.get_account(account_id) is None, "before anything is stored"
        new.append((owner, account_id))
        return sure[-1]
    boxes = mail.OtherMailboxes(accounts_of=lambda _: store, policy=mail.OutboundEndpointPolicy(), limits=limits, connects_new=connects_new)
    return SimpleNamespace(boxes=boxes, store=store, limits=limits, new=new, sure=sure)


def test_credentials_are_persisted_only_after_a_verified_connection(monkeypatch, world):
    seen = []

    async def verify(*args):
        seen.append((args[1], args[2], args[4]))
        if args[3] != PASSWORD:
            raise mail.MailboxRefused("mailbox_password_refused")

    monkeypatch.setattr(mail, "imap_call", verify)
    fields = {"email": EMAIL, "host": HOST, "password": PASSWORD}
    with pytest.raises(mail.MailboxRefused, match="mailbox_password_refused"):
        asyncio.run(world.boxes.connect(OWNER, {**fields, "password": "wrong-fixture-password"}))
    assert not world.store.accounts and not world.store.secrets

    first = asyncio.run(world.boxes.connect(OWNER, fields))
    assert (first.provider_id, first.workspace, first.claims) == ("mailbox", HOST, ("email:read",))
    assert first.account_id.startswith("mailbox_")
    assert world.store.secrets[first.credential_id]["host"] == HOST
    with pytest.raises(mail.MailboxRefused, match="mailbox_account_not_found"):
        asyncio.run(world.boxes.connect(OWNER, {**fields, "account_id": first.account_id, "host": OTHER_HOST}))
    assert len(seen) == 2
    other = asyncio.run(world.boxes.connect(OWNER, {**fields, "host": OTHER_HOST}))
    assert other.account_id != first.account_id
    renewed = asyncio.run(world.boxes.connect(OWNER, {"account_id": first.account_id, "password": PASSWORD}))
    assert renewed.account_id == first.account_id and renewed.credential_id != first.credential_id
    assert first.credential_id not in world.store.secrets
    assert all(action is mail.inbox for _, _, action in seen)


def test_sixth_connection_try_stops_before_verification(monkeypatch, world):
    connections = []

    async def verify(*args):
        connections.append(args[1])
        raise mail.MailboxRefused("mailbox_password_refused")

    monkeypatch.setattr(mail, "imap_call", verify)
    fields = {"email": EMAIL, "host": HOST, "password": PASSWORD}
    for _ in range(5):
        with pytest.raises(mail.MailboxRefused, match="mailbox_password_refused"):
            asyncio.run(world.boxes.connect(OWNER, fields))
    with pytest.raises(mail.MailboxRefused, match="mailbox_too_many_tries"):
        asyncio.run(world.boxes.connect(OWNER, fields))
    assert connections == [HOST] * 5 and not world.store.secrets


def test_private_endpoint_is_refused_before_any_socket_is_opened(monkeypatch):
    async def resolve(host, port):
        assert (host, port) == (HOST, 993)
        return ("10.0.0.4",)

    def dial(*_):
        pytest.fail("the refused address reached the transport")

    monkeypatch.setattr(mail, "_do_imap", dial)
    with pytest.raises(mail.MailboxRefused, match="mailbox_server_not_allowed"):
        asyncio.run(mail.imap_call(mail.OutboundEndpointPolicy(resolver=resolve), HOST, EMAIL, PASSWORD, mail.inbox))


def test_tls_socket_uses_the_checked_address_and_the_servers_name(monkeypatch):
    calls = []

    class Socket:
        def settimeout(self, seconds):
            assert 0 < seconds <= mail.OPERATION_LIMIT

        def connect(self, target):
            calls.append(target)

    def encrypt(sock, *, server_hostname):
        calls.append(server_hostname)
        return sock

    monkeypatch.setattr(mail.socket, "socket", lambda *_: Socket())
    connection = mail._PinnedImap.__new__(mail._PinnedImap)
    connection.host = HOST
    connection._addresses = ("93.184.216.34",)
    connection._deadline = time.monotonic() + mail.OPERATION_LIMIT
    connection.ssl_context = SimpleNamespace(wrap_socket=encrypt)
    assert isinstance(connection._create_socket(None), Socket)
    assert calls == [("93.184.216.34", 993), HOST]


def test_failed_tls_verification_does_not_send_a_password(monkeypatch):
    def verify_certificate(*_):
        raise mail.ssl.SSLCertVerificationError("fixture certificate mismatch")

    monkeypatch.setattr(mail, "_PinnedImap", verify_certificate)
    with pytest.raises(mail.MailboxRefused, match="mailbox_not_encrypted"):
        mail._do_imap(HOST, ("93.184.216.34",), time.monotonic() + 1, EMAIL, PASSWORD, mail.inbox)


def test_silent_server_ends_at_the_operation_deadline_and_releases_worker(monkeypatch):
    client, server = socket.socketpair()
    monkeypatch.setattr(mail._PinnedImap, "_create_socket", lambda *_: client)

    async def resolve(_host, _port):
        return ("93.184.216.34",)

    async def run():
        asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(max_workers=1))
        started = time.monotonic()
        try:
            with pytest.raises(mail.MailboxRefused, match="mailbox_server_not_found"):
                await asyncio.wait_for(mail.imap_call(
                    mail.OutboundEndpointPolicy(resolver=resolve), HOST, EMAIL, PASSWORD, mail.inbox),
                    timeout=mail.OPERATION_LIMIT + 2)
            assert mail.OPERATION_LIMIT - 1 <= time.monotonic() - started <= mail.OPERATION_LIMIT + 2
            assert client.fileno() == -1
            assert await asyncio.wait_for(asyncio.to_thread(lambda: True), timeout=1)
        finally:
            server.close()
            client.close()

    asyncio.run(run())


def test_eight_silent_mailboxes_leave_default_worker_free_and_queued_call_expires(monkeypatch):
    async def resolve(_host, _port):
        return ("93.184.216.34",)

    async def run():
        loop = asyncio.get_running_loop()
        loop.set_default_executor(ThreadPoolExecutor(max_workers=1))
        pairs = [socket.socketpair() for _ in range(8)]
        sockets = iter(pairs)
        opened = asyncio.Queue()
        policy = mail.OutboundEndpointPolicy(resolver=resolve)

        def dial(*_):
            loop.call_soon_threadsafe(opened.put_nowait, True)
            return next(sockets)[0]

        monkeypatch.setattr(mail._PinnedImap, "_create_socket", dial)
        tasks = [asyncio.create_task(mail.imap_call(policy, HOST, EMAIL, PASSWORD, mail.inbox))
                 for _ in pairs]
        try:
            for _ in pairs:
                await asyncio.wait_for(opened.get(), timeout=3)
            assert await asyncio.wait_for(asyncio.to_thread(lambda: True), timeout=1)
            monkeypatch.setattr(mail, "OPERATION_LIMIT", 0.1)
            with pytest.raises(mail.MailboxRefused, match="mailbox_server_not_found"):
                await asyncio.wait_for(mail.imap_call(policy, HOST, EMAIL, PASSWORD, mail.inbox), timeout=1)
            assert all(not task.done() for task in tasks)
        finally:
            for _, server in pairs:
                server.close()
            results = await asyncio.gather(*tasks, return_exceptions=True)
            for client, _ in pairs:
                client.close()
        assert all(isinstance(exc, mail.MailboxRefused) and exc.code == "mailbox_server_not_found" for exc in results)
        assert opened.empty()

    asyncio.run(run())


@pytest.mark.parametrize(("server_reply", "expected"), [
    ("[UNAVAILABLE] this service is busy", "mailbox_unavailable"),
    ("[LIMIT] try later", "mailbox_unavailable"),
    ("[INUSE] mailbox is in use", "mailbox_unavailable"),
    ("[SERVERBUG] try again", "mailbox_unavailable"),
    ("[AUTHENTICATIONFAILED] wrong password", "mailbox_password_refused"),
])
def test_login_response_distinguishes_retry_from_bad_password(monkeypatch, server_reply, expected):
    class Connection:
        capabilities = ()

        def _quote(self, username):
            return username

        def login(self, _user, _password):
            raise imaplib.IMAP4.error(server_reply)

        def shutdown(self):
            pass

    monkeypatch.setattr(mail, "_PinnedImap", lambda *_: Connection())
    with pytest.raises(mail.MailboxRefused, match=expected) as refused:
        mail._do_imap(HOST, ("93.184.216.34",), time.monotonic() + 1, EMAIL, PASSWORD, mail.inbox)
    assert str(refused.value) == expected


def test_non_ascii_password_on_legacy_login_is_a_password_refusal(monkeypatch):
    class LegacyConnection:
        capabilities = ()

        def _quote(self, username):
            return username

        def login(self, _user, password):
            password.encode("ascii")

        def shutdown(self):
            pass

    monkeypatch.setattr(mail, "_PinnedImap", lambda *_: LegacyConnection())
    with pytest.raises(mail.MailboxRefused, match="mailbox_password_refused"):
        mail._do_imap(HOST, ("93.184.216.34",), time.monotonic() + 1, EMAIL, "clé", mail.inbox)


def test_wrong_password_is_not_retried_until_it_is_replaced(monkeypatch, world):
    attempts = []

    async def transport(_policy, _host, _email, password, action):
        if action is mail.inbox:
            return
        attempts.append(password)
        if password == PASSWORD:
            raise mail.MailboxRefused("mailbox_password_refused")
        return action(ImapFixture())

    async def exercise():
        first = await world.boxes.connect(OWNER, {"email": EMAIL, "host": HOST, "password": PASSWORD})
        reader = world.boxes.reader(OWNER, first.account_id)
        with pytest.raises(mail.MailboxRefused, match="mailbox_password_refused"):
            await reader.search("welcome")
        with pytest.raises(mail.MailboxRefused, match="lender_must_sign_in_again"):
            await reader.search("welcome")
        renewed = await world.boxes.connect(OWNER, {"account_id": first.account_id, "password": "new-fixture-password"})
        assert renewed.credential_id != first.credential_id
        assert (await reader.search("welcome"))["messages"]

    monkeypatch.setattr(mail, "imap_call", transport)
    asyncio.run(exercise())
    assert attempts == [PASSWORD, "new-fixture-password"]


def test_what_was_allowed_to_a_removed_mailbox_ends_before_it_is_connected_anew(monkeypatch, world):
    """Its id is the same again, so an old link of a project would count for it. A new password keeps the links."""
    async def transport(_policy, _host, _email, _password, _action):
        return None

    async def exercise():
        fields = {"email": EMAIL, "host": HOST, "password": PASSWORD}
        world.sure.append(False)
        with pytest.raises(mail.MailboxRefused, match="mailbox_unavailable"):
            await world.boxes.connect(OWNER, fields)
        assert await world.store.list_accounts() == [] and not world.store.secrets, "not certain: nothing is stored"
        world.sure.append(True)
        first = await world.boxes.connect(OWNER, fields)
        assert world.new == [(OWNER, first.account_id)] * 2
        await world.boxes.connect(OWNER, fields)
        await world.boxes.connect(OWNER, {"account_id": first.account_id, "password": "new-fixture-password"})
        assert len(world.new) == 2, "it is still there"

    monkeypatch.setattr(mail, "imap_call", transport)
    asyncio.run(exercise())


def test_late_password_refusal_does_not_suspend_a_new_password(monkeypatch, world):
    async def transport(_policy, _host, _email, password, action):
        if action is mail.inbox:
            return
        if password == PASSWORD:
            [current] = await world.store.list_accounts()
            await world.boxes.connect(OWNER, {"account_id": current.account_id, "password": "new-fixture-password"})
            raise mail.MailboxRefused("mailbox_password_refused")
        return action(ImapFixture())

    async def exercise():
        first = await world.boxes.connect(OWNER, {"email": EMAIL, "host": HOST, "password": PASSWORD})
        reader = world.boxes.reader(OWNER, first.account_id)
        with pytest.raises(mail.MailboxRefused, match="mailbox_password_refused"):
            await reader.search("welcome")
        assert (await reader.search("welcome"))["messages"]

    monkeypatch.setattr(mail, "imap_call", transport)
    asyncio.run(exercise())


class ImapFixture:
    def __init__(self, *, size=1000, utf8=True, validity=b"948"):
        self.calls = []
        self.size, self.utf8 = size, utf8
        self.validity = validity

    def select(self, mailbox, *, readonly):
        self.calls.append(("select", mailbox, readonly))
        return "OK", []

    def response(self, code):
        assert code == "UIDVALIDITY"
        return code, [self.validity]

    def uid(self, operation, *params):
        self.calls.append((operation, *params))
        if operation == "SEARCH":
            if params[0] == "CHARSET":
                assert self.literal == "München".encode()
            return ("OK", [b"31 32"]) if self.utf8 else ("NO", [])
        if params[-1] == "(RFC822.SIZE)":
            return "OK", [f"1 (RFC822.SIZE {self.size})".encode()]
        return "OK", [(b"message", b"From: reader@example.test\r\nSubject: Welcome\r\n\r\nHello")]


def test_unicode_search_and_message_reads_keep_the_mailbox_read_only():
    connection = ImapFixture()
    found = mail.search(connection, "München")["messages"]
    assert [row["id"] for row in found] == ["948.32", "948.31"]
    assert found[0]["subject"] == "Welcome"
    message = mail.read(connection, found[0]["id"])
    assert message["body_text"] == "Hello"
    assert all(call == ("select", "INBOX", True) for call in connection.calls if call[0] == "select")
    assert all(call[2] == "(RFC822.SIZE)" or "BODY.PEEK" in call[2] for call in connection.calls if call[0] == "FETCH")
    with pytest.raises(mail.MailboxRefused, match="mailbox_query_unsupported"):
        mail.search(ImapFixture(utf8=False), "München")


def test_which_mail_an_id_means_takes_its_header_alone_and_only_of_this_numbering():
    connection = ImapFixture()
    assert mail.which(connection, "948.32") == {"from_address": "reader@example.test", "from_name": "", "subject": "Welcome", "date": ""}
    assert connection.calls == [("select", "INBOX", True), ("FETCH", "32", mail._HEADERS)]
    with pytest.raises(mail.MailboxRefused, match="message_account_mismatch"):   # the mailbox numbers its mails anew
        mail.which(ImapFixture(validity=b"949"), "948.32")


def test_wire_search_keeps_the_ascii_filters_before_the_utf8_literal(monkeypatch):
    client, server = socket.socketpair()
    monkeypatch.setattr(mail._PinnedImap, "_create_socket", lambda *_: client)

    def serve():
        with server, server.makefile("rb") as incoming:
            server.sendall(b"* OK fixture mailbox\r\n")
            for operation, reply in (
                (b"CAPABILITY", b"* CAPABILITY IMAP4rev1\r\n"),
                (b"LOGIN", b""),
                (b"EXAMINE", b"* 0 EXISTS\r\n* OK [UIDVALIDITY 948]\r\n"),
            ):
                tag, actual, *_ = incoming.readline().split()
                assert actual == operation
                server.sendall(reply + tag + b" OK fixture\r\n")
            tag, command = incoming.readline().split(b" ", 1)
            assert command == b'UID SEARCH CHARSET UTF-8 ALL FROM "reader@example.test" SINCE 01-Dec-2026 TEXT {8}\r\n'
            server.sendall(b"+ literal accepted\r\n")
            assert incoming.read(10) == "München\r\n".encode()
            server.sendall(b"* SEARCH\r\n" + tag + b" OK fixture\r\n")

    with ThreadPoolExecutor(max_workers=1) as executor:
        server.settimeout(4)
        response = executor.submit(serve)
        result = mail._do_imap(HOST, ("93.184.216.34",), time.monotonic() + 4, EMAIL, PASSWORD,
                               lambda connection: mail.search(
                                   connection, "München from:reader@example.test after:2026/12/01 in:inbox"))
        response.result()
    assert result == {"messages": []}


def test_search_reads_thirty_thousand_numbers_and_fetches_only_the_newest_five(monkeypatch):
    client, server = socket.socketpair()
    monkeypatch.setattr(mail._PinnedImap, "_create_socket", lambda *_: client)
    numbers = range(100000, 130000)

    def serve():
        with server, server.makefile("rb") as incoming:
            server.sendall(b"* OK fixture mailbox\r\n")
            for expected, reply in (
                (b"CAPABILITY", b"* CAPABILITY IMAP4rev1\r\n"),
                (b"LOGIN", b""),
                (b"EXAMINE", b"* 30000 EXISTS\r\n* OK [UIDVALIDITY 948]\r\n"),
            ):
                tag, actual, *_ = incoming.readline().split()
                assert actual == expected
                server.sendall(reply + tag + b" OK fixture\r\n")
            tag, uid, search, *_ = incoming.readline().split()
            assert (uid, search) == (b"UID", b"SEARCH")
            matches = " ".join(map(str, numbers)).encode()
            server.sendall(b"* SEARCH " + matches + b"\r\n" + tag + b" OK fixture\r\n")
            header = b"Subject: Welcome\r\n\r\n"
            for expected in reversed(numbers[-5:]):
                tag, uid, fetch, number, *_ = incoming.readline().split()
                assert (uid, fetch, int(number)) == (b"UID", b"FETCH", expected)
                marker = b"{" + str(len(header)).encode() + b"}"
                server.sendall(b"* 1 FETCH (BODY[HEADER] " + marker + b"\r\n" +
                               header + b")\r\n" + tag + b" OK fixture\r\n")

    with ThreadPoolExecutor(max_workers=1) as executor:
        server.settimeout(4)
        response = executor.submit(serve)
        result = mail._do_imap(HOST, ("93.184.216.34",), time.monotonic() + 4, EMAIL, PASSWORD,
                               lambda connection: mail.search(connection, "welcome"))
        response.result()
    assert [row["id"] for row in result["messages"]] == [f"948.{number}" for number in reversed(numbers[-5:])]


@pytest.mark.parametrize(("query", "code", "wording"), [
    ("in:sent welcome", "mailbox_query_inbox_only", "Only the inbox"),
    ("München from:jörg@example.test", "mailbox_query_unsupported", "one part"),
])
def test_unavailable_search_forms_give_a_plain_refusal(query, code, wording):
    connection = ImapFixture()
    with pytest.raises(mail.MailboxRefused, match=code) as refused:
        mail.search(connection, query)
    assert wording in refused.value.message
    assert all(call[0] != "SEARCH" for call in connection.calls)


def test_an_oversize_message_is_not_downloaded():
    connection = ImapFixture(size=mail.MAX_MESSAGE + 1)
    with pytest.raises(mail.MailboxRefused, match="mailbox_response_too_large"):
        mail.read(connection, "948.32")
    assert connection.calls == [("select", "INBOX", True), ("FETCH", "32", "(RFC822.SIZE)")]


def test_message_references_cannot_read_after_inbox_recreation():
    former = ImapFixture()
    message = mail.search(former, "welcome")["messages"][0]["id"]
    recreated = ImapFixture(validity=b"949")
    with pytest.raises(mail.MailboxRefused, match="project_mail_message_account_mismatch") as refused:
        mail.read(recreated, message)
    assert refused.value.message == "Search this mailbox again for the message."
    assert recreated.calls == [("select", "INBOX", True)]

    unavailable = ImapFixture(validity=None)
    message = mail.search(unavailable, "welcome")["messages"][0]["id"]
    assert message == "0.32"
    assert mail.read(unavailable, message)["body_text"] == "Hello"


@pytest.mark.parametrize("query", ['before:"soon"', 'München after:soon'])
def test_invalid_date_has_a_typed_error_before_searching(query):
    connection = ImapFixture()
    with pytest.raises(mail.MailboxRefused, match="mailbox_query_date_invalid") as refused:
        mail.search(connection, query)
    assert refused.value.message == "A date in a mail search must look like 2026-12-31."
    assert not connection.calls


def test_unexpected_transport_error_exposes_only_the_stable_reason(monkeypatch):
    async def resolve(_host, _port):
        return ("93.184.216.34",)

    def unexpected(*_):
        raise RuntimeError("fixture private message")

    monkeypatch.setattr(mail, "_do_imap", unexpected)
    with pytest.raises(mail.MailboxRefused, match="mailbox_operation_refused") as refused:
        asyncio.run(mail.imap_call(mail.OutboundEndpointPolicy(resolver=resolve), HOST, EMAIL, PASSWORD, mail.inbox))
    assert str(refused.value) == "mailbox_operation_refused"
    assert refused.value.message == "" and refused.value.__suppress_context__


def test_previous_catalog_can_read_metadata_of_an_unknown_mailbox(monkeypatch, world):
    async def verify(*_):
        pass

    monkeypatch.setattr(mail, "imap_call", verify)
    connected = asyncio.run(world.boxes.connect(OWNER, {"email": EMAIL, "host": HOST, "password": PASSWORD}))
    legacy = operations_for_user(
        user_id=OWNER, store=world.store, bundle_id="hub",
        config=delegated_to_kdcube_config({"enabled": True, "providers": {"icloud_mail": {"enabled": True}}}))
    old_catalog = asyncio.run(legacy.catalog())
    assert old_catalog["ok"] is True and "mailbox" not in old_catalog["providers"]
    assert old_catalog["accounts"][0]["account_id"] == connected.account_id
    assert PASSWORD not in repr(old_catalog)


def test_hub_catalog_marks_mailbox_as_having_its_own_connection_operation(monkeypatch, world):
    app = _entrypoint.ConnectionHubEntrypoint.__new__(_entrypoint.ConnectionHubEntrypoint)
    monkeypatch.setattr(_entrypoint, "_platform_user_id", lambda *_, **__: OWNER)
    monkeypatch.setattr(_entrypoint, "_delegated_to_kdcube_store", lambda *_: world.store)
    monkeypatch.setattr(_entrypoint, "delegated_to_kdcube_config", lambda _: delegated_to_kdcube_config(
        {"enabled": True, "providers": {"icloud_mail": {"enabled": True}}}))
    monkeypatch.setattr(_entrypoint, "_project_accounts_config", lambda _: SimpleNamespace(enabled=True, mail_enabled=True))

    catalog = asyncio.run(app.delegated_to_kdcube_catalog())
    assert catalog["providers"]["mailbox"]["dedicated_connection"] is True
    assert "dedicated_connection" not in catalog["providers"]["icloud_mail"]
    assert not catalog["accounts"]


@pytest.mark.parametrize(("enabled", "mail_enabled"), [(True, False), (False, True)])
def test_disabling_project_mail_closes_connect_and_keeps_mailbox_discoverable(monkeypatch, world, enabled, mail_enabled):
    app = _entrypoint.ConnectionHubEntrypoint.__new__(_entrypoint.ConnectionHubEntrypoint)
    monkeypatch.setattr(_entrypoint, "_platform_user_id", lambda *_, **__: OWNER)
    monkeypatch.setattr(_entrypoint, "_protected_lifecycle_actor", lambda _: OWNER)
    monkeypatch.setattr(_entrypoint, "_delegated_to_kdcube_store", lambda *_: world.store)
    monkeypatch.setattr(_entrypoint, "_project_accounts_config", lambda _: SimpleNamespace(
        enabled=enabled, mail_enabled=mail_enabled))
    monkeypatch.setattr(_entrypoint, "delegated_to_kdcube_config", lambda _: delegated_to_kdcube_config(
        {"enabled": True, "providers": {"icloud_mail": {"enabled": True}}}))
    monkeypatch.setattr(_entrypoint, "_other_mailboxes", lambda _: pytest.fail("disabled mailbox tried to connect"))

    catalog = asyncio.run(app.delegated_to_kdcube_catalog())
    assert catalog["providers"]["mailbox"]["enabled"] is False
    assert catalog["providers"]["mailbox"]["dedicated_connection"] is True
    assert "icloud_mail" in catalog["providers"]
    assert asyncio.run(app.mailbox_connect(data={"email": EMAIL, "host": HOST, "password": PASSWORD})) == {
        "ok": False, "error": "mailbox_unavailable", "status": 503,
    }


def test_connected_mailbox_is_read_through_only_the_lenders_personal_loan(monkeypatch, world):
    async def transport(_policy, host, email, password, action):
        assert (host, email, password) == (HOST, EMAIL, PASSWORD)
        return action(ImapFixture())

    monkeypatch.setattr(mail, "imap_call", transport)
    connected = asyncio.run(world.boxes.connect(OWNER, {"email": EMAIL, "host": HOST, "password": PASSWORD}))
    project = MailWorld()
    project.loans[A].update(provider_id="mailbox", account_id=connected.account_id, incarnation=connected.incarnation,
                            rights=(MAIL,), rights_allowed=(MAIL,))
    project.accounts[connected.account_id] = connected
    project.owner = OWNER
    project.loans[A]["lender_subject"] = OWNER
    project.loans.pop("b" * 32)
    project.door._claim_of = accounts.claims_by_right({})

    async def meta(subject, _provider, account_id):
        assert subject == OWNER
        return await world.store.get_account(account_id)

    project.door._account = meta

    def owner_store(subject):
        assert subject == OWNER
        return world.store

    mail_tool = hub_service("project_account_mail")
    parameters = {"door": project.door, "client_of": None, "icloud_settings": {}, "other": world.boxes,
                  "references": mail_tool.MailMessageReferences(project.reference_secret)}
    gateway = tools.ProjectAccountTools(
        door=project.door, chosen=project.chosen, accounts_of=owner_store,
        tools=(mail_tool.SearchMailTool(**parameters), mail_tool.ReadMailTool(**parameters)), counts_for=bool)
    listing = asyncio.run(gateway._call(WHO, tools.LIST, {}))
    [visible] = listing["accounts"]
    assert visible["address"] == EMAIL and visible["service"] == "mailbox" and visible["mail_access"] == "Personal"
    name = visible["account"]
    matches = asyncio.run(gateway._call(WHO, "search_mail", {"account": name, "query": "welcome"}))
    result = asyncio.run(gateway._call(WHO, "read_mail", {"account": name, "message": matches["messages"][0]["message"]}))
    assert result["body"] == "Hello"
    project.owner = "other-person"
    assert asyncio.run(gateway._call(WHO, tools.LIST, {})) == {"accounts": []}


def test_mailbox_connect_is_a_human_csrf_operation_and_returns_only_public_metadata(monkeypatch, world):
    async def verify(*_):
        pass

    monkeypatch.setattr(mail, "imap_call", verify)
    monkeypatch.setattr(_entrypoint, "_other_mailboxes", lambda _: world.boxes)
    monkeypatch.setattr(_entrypoint, "_protected_lifecycle_actor", lambda _: "")
    app = _entrypoint.ConnectionHubEntrypoint.__new__(_entrypoint.ConnectionHubEntrypoint)
    fields = {"email": EMAIL, "host": HOST, "password": PASSWORD}
    assert "mailbox_connect" in _entrypoint.CSRF_PROTECTED_OPERATION_ALIASES
    no = asyncio.run(app.mailbox_connect(data=fields))
    assert no["status"] == 403 and not world.store.accounts

    monkeypatch.setattr(_entrypoint, "_protected_lifecycle_actor", lambda _: OWNER)
    monkeypatch.setattr(_entrypoint, "delegated_to_kdcube_config", lambda _: SimpleNamespace(enabled=True))
    monkeypatch.setattr(_entrypoint, "_project_accounts_config", lambda _: SimpleNamespace(enabled=True, mail_enabled=True))
    answer = asyncio.run(app.mailbox_connect(data=fields))
    assert answer["ok"] and answer["account"]["workspace"] == HOST
    assert PASSWORD not in repr(answer)


def _icloud(**settings):
    return mail.IntegrationProvider.from_config("icloud_mail", {
        "label": "iCloud Mail", "enabled": True, "adapter": "email.imap_smtp_app_password", "settings": settings,
        "connector_apps": {"app_password": {"label": "App password", "enabled": True, "allowed_claims": ["email:read"]}},
        "claims": {"email:read": {"label": "Read", "provider_scopes": ["email:read"]}},
    })


def test_an_app_password_is_tried_at_its_mail_server_and_nothing_is_saved_here(monkeypatch, world):
    seen = []

    async def verify(_policy, host, login, password, _action, *, plain):
        seen.append((host, login, password, plain))
        if password != PASSWORD:
            raise mail.MailboxRefused("mailbox_password_refused")

    monkeypatch.setattr(mail, "imap_call", verify)
    form = {"provider_id": "icloud_mail", "connector_app_id": "app_password", "email": EMAIL}
    asyncio.run(world.boxes.check(OWNER, _icloud(), {**form, "app_password": f" {PASSWORD} "}))
    asyncio.run(world.boxes.check(OWNER, _icloud(imap_host=HOST), {**form, "credential": {"password": PASSWORD}}))
    with pytest.raises(mail.MailboxRefused, match="mailbox_password_refused"):
        asyncio.run(world.boxes.check(OWNER, _icloud(), {**form, "app_password": "wrong"}))
    assert seen == [("imap.mail.me.com", EMAIL, PASSWORD, False), (HOST, EMAIL, PASSWORD, False),
                    ("imap.mail.me.com", EMAIL, "wrong", False)]
    assert world.limits.attempts == 3 and not world.store.accounts and not world.store.secrets


def test_a_new_app_password_for_a_connected_account_is_tried_with_its_address(monkeypatch, world):
    seen = []

    async def verify(_policy, _host, login, *_args, **_more):
        seen.append(login)

    monkeypatch.setattr(mail, "imap_call", verify)
    account = mail.ConnectedAccount(account_id="acct-1", provider_id="icloud_mail", connector_app_id="app_password",
                                    external_subject=EMAIL, email=EMAIL)
    world.store.accounts["acct-1"] = account
    form = {"connector_app_id": "app_password", "app_password": PASSWORD}
    asyncio.run(world.boxes.check(OWNER, _icloud(), {**form, "account_id": "acct-1"}))
    with pytest.raises(mail.MailboxRefused, match="mailbox_address_invalid"):
        asyncio.run(world.boxes.check(OWNER, _icloud(), form))
    assert seen == [EMAIL]


@pytest.mark.parametrize("provider, form", [
    (None, {"app_password": PASSWORD}),
    (_icloud(imap_port=143), {"app_password": PASSWORD}),
    (_icloud(), {}),
    (replace(_icloud(), enabled=False), {"app_password": PASSWORD}),
    (replace(_icloud(), adapter="another"), {"app_password": PASSWORD}),
])
def test_what_cannot_be_checked_is_left_to_the_operation_that_saves(monkeypatch, world, provider, form):
    async def verify(*_args, **_more):
        raise AssertionError("no server is asked")

    monkeypatch.setattr(mail, "imap_call", verify)
    asyncio.run(world.boxes.check(OWNER, provider, {"connector_app_id": "app_password", "email": EMAIL, **form}))
    assert world.limits.attempts == 0


def test_the_check_signs_in_the_way_the_mail_tools_do(monkeypatch):
    used = []

    class Connection:
        capabilities = ("AUTH=PLAIN",)

        def _quote(self, username):
            return username

        def authenticate(self, *_args):
            used.append("plain")

        def login(self, *_args):
            used.append("login")

        def shutdown(self):
            pass

    monkeypatch.setattr(mail, "_PinnedImap", lambda *_: Connection())
    for plain in (True, False):
        mail._do_imap(HOST, ("93.184.216.34",), time.monotonic() + 1, EMAIL, PASSWORD, lambda _: None, plain)
    assert used == ["plain", "login"]
