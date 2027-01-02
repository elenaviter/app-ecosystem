"""Verify and read a person's password-based mailbox through a pinned TLS connection."""

from __future__ import annotations

import asyncio
import imaplib
import ipaddress
import logging
import re
import socket
import ssl
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from email import policy as email_policy
from email.parser import BytesParser
from typing import Any

from app_foundation.net.policy import OutboundEndpointDenied, OutboundEndpointPolicy
from connection_hub.delegated_to_kdcube.models import (
    REASON_TEMPORARILY_UNAVAILABLE,
    TEMPORARILY_UNAVAILABLE_MESSAGE,
    ConnectedAccount,
    IntegrationProvider,
)
from connection_hub.delegated_to_kdcube.store import CredentialUnreadable, account_id_for
from kdcube_ai_app.apps.chat.sdk.integrations.email.icloud import (
    ICLOUD_IMAP_HOST,
    _decode_header_value, _imap_search_criteria, _plain_text_from_message,
)
from kdcube_ai_app.apps.chat.sdk.integrations.email.imap_smtp_tools import translate_gmail_query

PROVIDER = "mailbox"
CONNECTOR = "app_password"
CLAIM = "email:read"
PORT = 993
CONNECT_LIMIT = 10
OPERATION_LIMIT = 30
MAX_MESSAGE = 10 * 1024 * 1024
MAX_RESPONSE = MAX_MESSAGE + 512 * 1024
MAX_LINE = 1024 * 1024
READ_LIMIT = 8000
FIND_LIMIT = 5
_HOST_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_EMAIL_LOCAL = re.compile(r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]{1,64}")
_UID = re.compile(rb"[1-9][0-9]{0,9}")
MESSAGE_ID_PATTERN = r"(0|[1-9][0-9]{0,9})\.([1-9][0-9]{0,9})"
_AUTH_RETRY = re.compile(r"\[(?:UNAVAILABLE|LIMIT|INUSE|SERVERBUG)\]", re.IGNORECASE)
_MAILBOX_FILTER = re.compile(
    r'(?P<quoted>"(?:\\.|[^"\\])*")|(?<!\S)in:(?:"(?P<quoted_folder>[^"]*)"|(?P<folder>[^\s"]*))',
    re.IGNORECASE,
)
_SIZE = re.compile(rb"\bRFC822\.SIZE\s+(\d{1,20})\b", re.IGNORECASE)
_HEADERS = "(BODY.PEEK[HEADER.FIELDS (SUBJECT FROM TO DATE)]<0.65536>)"
LOGGER = logging.getLogger("connection_hub.other_mailbox")
_IMAP_EXECUTOR = ThreadPoolExecutor(max_workers=8, thread_name_prefix="project-mailbox")

_ATTEMPT = """
local t = redis.call('TIME')
local now = t[1] * 1000 + math.floor(t[2] / 1000)
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now - 900000)
if redis.call('ZCARD', KEYS[1]) >= 5 then return 0 end
redis.call('ZADD', KEYS[1], now, ARGV[1])
redis.call('PEXPIRE', KEYS[1], 900000)
return 1
"""
_ACQUIRE = """
local t = redis.call('TIME')
local now = t[1] * 1000 + math.floor(t[2] / 1000)
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now)
if redis.call('ZCARD', KEYS[1]) >= 2 then return 0 end
redis.call('ZADD', KEYS[1], now + 45000, ARGV[1])
redis.call('PEXPIRE', KEYS[1], 45000)
return 1
"""


class MailboxRefused(ValueError):
    """Only our stable error code can leave this transport."""

    def __init__(self, code: str, message: str = "", *, retryable: bool = False) -> None:
        super().__init__(code)
        self.code, self.message, self.retryable = code, message, retryable


def hostname(value: Any) -> str:
    if not isinstance(value, str) or not 1 <= len(value) <= 253 or not value.isprintable():
        raise MailboxRefused("mailbox_server_not_allowed")
    try:
        typed = value.strip().rstrip(".").encode("idna").decode("ascii").lower()
    except UnicodeError:
        raise MailboxRefused("mailbox_server_not_allowed") from None
    labels = typed.split(".")
    if len(typed) > 253 or len(labels) < 2 or labels[-1].isdigit() or not all(map(_HOST_LABEL.fullmatch, labels)):
        raise MailboxRefused("mailbox_server_not_allowed")
    return typed


def email_address(value: Any) -> str:
    if not isinstance(value, str) or len(value) > 254:
        raise MailboxRefused("mailbox_address_invalid")
    local, separator, domain = value.strip().rpartition("@")
    if not separator or not _EMAIL_LOCAL.fullmatch(local):
        raise MailboxRefused("mailbox_address_invalid")
    try:
        return f"{local}@{hostname(domain)}"
    except MailboxRefused:
        raise MailboxRefused("mailbox_address_invalid") from None


def catalog_provider(*, enabled: bool) -> IntegrationProvider:
    return IntegrationProvider.from_config(PROVIDER, {
        "label": "Other mailbox", "enabled": enabled, "adapter": "email.imap_smtp_app_password",
        "connector_apps": {CONNECTOR: {"label": "Mailbox password", "enabled": True, "allowed_claims": [CLAIM]}},
        "claims": {CLAIM: {"label": "Search and read mail", "provider_scopes": [CLAIM], "first_sign_in": True}},
    })


def _sign_in_host(provider: IntegrationProvider) -> str:
    """The mail server whose sign-in can be checked before an app password is saved, or nothing."""
    if provider.adapter != "email.imap_smtp_app_password":
        return ""
    settings = provider.adapter_config or {}
    if str(settings.get("imap_port") or PORT) != str(PORT):
        return ""
    return str(settings.get("imap_host") or (ICLOUD_IMAP_HOST if provider.provider_id == "icloud_mail" else ""))


class OtherMailboxes:
    def __init__(self, *, accounts_of: Callable[[str], Any], policy: OutboundEndpointPolicy,
                 limits: MailboxLimits, connects_new: Callable[[str, str], Awaitable[bool]]) -> None:
        """``connects_new(owner, account_id)``: before a mailbox that isn't there is stored. Its id is made from its address, so a
        removed one comes back under it: what was allowed to the earlier one must have ended. False: that isn't certain."""
        self._accounts_of, self._policy, self._limits, self._connects_new = accounts_of, policy, limits, connects_new

    async def connect(self, owner: str, data: Mapping[str, Any]) -> ConnectedAccount:
        if data.get("port", PORT) not in (PORT, str(PORT)):
            raise MailboxRefused("mailbox_server_not_allowed")
        password = data.get("password")
        if not isinstance(password, str) or not 1 <= len(password) <= 1024 or not password.isprintable():
            raise MailboxRefused("mailbox_password_refused")
        store = self._accounts_of(owner)
        renewal = data.get("account_id")
        if renewal is not None:
            if not isinstance(renewal, str) or not re.fullmatch(r"mailbox_[a-f0-9]{16}", renewal):
                raise MailboxRefused("mailbox_account_not_found")
            former = await store.get_account(renewal)
            if former is None or former.provider_id != PROVIDER:
                raise MailboxRefused("mailbox_account_not_found")
            mail_address, host = email_address(former.email), hostname(former.workspace)
            if data.get("email", mail_address) != mail_address or data.get("host", host) != host:
                raise MailboxRefused("mailbox_account_not_found")
        else:
            mail_address, host = email_address(data.get("email")), hostname(data.get("host"))
        account_id = account_id_for(provider_id=PROVIDER, connector_app_id=CONNECTOR,
                                    external_subject=mail_address, workspace=host)
        if renewal is None:
            former = await store.get_account(account_id)
        elif renewal != account_id:
            raise MailboxRefused("mailbox_account_not_found")
        await self._limits.attempt(owner)
        await self._limits.run(owner, lambda: imap_call(self._policy, host, mail_address, password, inbox))
        account = ConnectedAccount(account_id=account_id, provider_id=PROVIDER, connector_app_id=CONNECTOR,
                                   external_subject=account_id, display_name=mail_address, email=mail_address, workspace=host,
                                   claims=(CLAIM,), credential_id=f"cred_{uuid.uuid4().hex}")
        # before the lock of ``_save``, which refuses when the mailbox isn't as it was read here
        if await store.get_account(account_id, for_write=True) is None and not await self._connects_new(owner, account_id):
            raise MailboxRefused("mailbox_unavailable")
        return await self._save(store, account, former, password)

    async def check(self, owner: str, provider: IntegrationProvider | None, payload: Mapping[str, Any]) -> None:
        """Sign in once with an app password before it is saved, the way the mail tools sign in with it later.

        Only for a mail provider whose server is known here and answers on the usual port. What the form lacks or
        what isn't enabled stays the answer of the operation that saves."""
        host = _sign_in_host(provider) if provider is not None and provider.enabled else ""
        credential = payload.get("credential")
        given = {**(credential if isinstance(credential, Mapping) else {}), **payload}
        password = next((str(given[key]).strip() for key in ("app_password", "password", "access_token")
                         if str(given.get(key) or "").strip()), "")
        if not host or not password or payload.get("connector_app_id") not in provider.connector_apps:
            return
        login = str(given.get("username") or given.get("email") or "").strip()
        if not login and payload.get("account_id"):
            former = await self._accounts_of(owner).get_account(str(payload["account_id"]))
            login = former.email if former is not None and former.provider_id == provider.provider_id else ""
        if not login:
            raise MailboxRefused("mailbox_address_invalid")
        if len(password) > 1024 or not password.isprintable() or not login.isprintable():
            raise MailboxRefused("mailbox_password_refused")
        await self._limits.attempt(owner)
        await self._limits.run(owner, lambda: imap_call(
            self._policy, hostname(host), login, password, lambda _: None, plain=False))

    @staticmethod
    async def _save(store: Any, account: ConnectedAccount, former: ConnectedAccount | None,
                    password: str) -> ConnectedAccount:
        # Publish the already-verified secret before its metadata, under the same lock as disconnect.
        account_id = account.account_id
        async with store._account_section(account_id):
            current = await store.get_account(account_id, for_write=True)
            held = await store._prop_for_write(store.account_delete_hold_key(account_id))
            if current != former or (isinstance(held, Mapping) and held.get("incarnation")):
                raise MailboxRefused("mailbox_account_changed")
            await store.set_credential(account.credential_id, {
                "provider_id": PROVIDER, "connector_app_id": CONNECTOR, "claims": [CLAIM],
                "host": account.workspace, "username": account.email, "password": password,
            })
            try:
                saved = await store._upsert_account(account)
            except (Exception, asyncio.CancelledError):
                try:
                    current = await store.get_account(account_id, for_write=True)
                    unused = current is None or current.credential_id != account.credential_id
                except Exception:
                    unused = False  # the record may already name this password
                if unused:
                    await store.delete_credential(account.credential_id)
                raise
            if former and former.credential_id:
                try:
                    await store.delete_credential(former.credential_id)
                except Exception:
                    LOGGER.warning("mailbox_previous_credential_cleanup_failed")
            return saved

    def reader(self, owner: str, account_id: str) -> OtherMailboxReader:
        return OtherMailboxReader(self, owner, account_id)

    async def call(self, owner: str, account_id: str, action: Callable[[_PinnedImap], Any]) -> Any:
        store = self._accounts_of(owner)

        async def use() -> Any:
            account = await store.get_account(account_id)
            if (account is None or account.provider_id != PROVIDER or not account.connected or not account.allows(CLAIM)
                    or (account.metadata or {}).get("credential_status") == "reconnect_required"):
                raise MailboxRefused("lender_must_sign_in_again")
            try:
                credential = await store.get_credential(account.credential_id)
            except CredentialUnreadable as exc:
                raise MailboxRefused(REASON_TEMPORARILY_UNAVAILABLE, TEMPORARILY_UNAVAILABLE_MESSAGE,
                                     retryable=exc.retryable) from None
            if (credential.get("provider_id") != PROVIDER or credential.get("host") != account.workspace
                    or credential.get("username") != account.email or not isinstance(credential.get("password"), str)):
                raise MailboxRefused("lender_must_sign_in_again")
            try:
                return await imap_call(
                    self._policy, hostname(account.workspace), account.email, credential["password"], action)
            except MailboxRefused as refusal:
                if refusal.code == "mailbox_password_refused":
                    async with store._account_section(account_id):
                        current = await store.get_account(account_id)
                        # A late refusal cannot invalidate a password that the person has already replaced.
                        if (current and current.connected and current.credential_id == account.credential_id
                                and current.incarnation == account.incarnation):
                            await store._set_account_status(
                                account_id, current.status, credential_status="reconnect_required")
                raise

        return await self._limits.run(owner, use)


class OtherMailboxReader:
    def __init__(self, boxes: OtherMailboxes, owner: str, account_id: str) -> None:
        self._boxes, self._owner, self._account_id = boxes, owner, account_id

    async def search(self, query: str) -> dict[str, Any]:
        return await self._boxes.call(self._owner, self._account_id, lambda connection: search(connection, query))

    async def which(self, message_id: str) -> dict[str, Any]:
        return await self._boxes.call(self._owner, self._account_id, lambda connection: which(connection, message_id))

    async def read(self, message_id: str) -> dict[str, Any]:
        return await self._boxes.call(self._owner, self._account_id, lambda connection: read(connection, message_id))


OUR_READER = frozenset({"search", "read"})
OUR_WHICH = "which"   # who wrote one message, its subject and its date: for this app's own question, never for a tool


async def read_other_mailbox(boxes: OtherMailboxes | None, owner: str, account_id: str, what: str,
                             arguments: Mapping[str, Any]) -> dict[str, Any]:
    """One call of a mail tool at a mailbox that only this app can read, with the arguments the tool has for every mailbox."""
    if boxes is None:
        raise MailboxRefused("mailbox_unavailable")
    reader = boxes.reader(owner, account_id)
    if what == "search":
        query, most = arguments.get("query", ""), arguments.get("max_results", FIND_LIMIT)
        if not isinstance(query, str) or len(query) > 1000 or (query and not query.isprintable()):
            raise MailboxRefused("project_mail_query_invalid", "Use a one-line search of at most 1,000 characters.")
        if type(most) is not int or most < 1:
            raise MailboxRefused("project_mail_query_invalid", "Ask for at least one message.")
        return {"messages": (await reader.search(query))["messages"][:most]}
    message_id = arguments.get("message_id")
    if what not in ("read", OUR_WHICH) or not isinstance(message_id, str) or not re.fullmatch(MESSAGE_ID_PATTERN, message_id):
        raise MailboxRefused("project_mail_message_account_mismatch", "Use a message id from this mailbox's search.")
    return await reader.which(message_id) if what == OUR_WHICH else {"message": {"id": message_id, **await reader.read(message_id)}}


class MailboxLimits:
    """Deployment-wide sign-in and connection limits, keyed to the signed-in person."""

    def __init__(self, redis: Any, namespace: str) -> None:
        self._redis, self._namespace = redis, namespace

    async def attempt(self, owner: str) -> None:
        if not await self._redis.eval(_ATTEMPT, 1, f"{self._namespace}:attempt:{owner}", uuid.uuid4().hex):
            raise MailboxRefused("mailbox_too_many_tries")

    async def run(self, owner: str, action: Callable[[], Awaitable[Any]]) -> Any:
        key, member = f"{self._namespace}:active:{owner}", uuid.uuid4().hex
        if not await self._redis.eval(_ACQUIRE, 1, key, member):
            raise MailboxRefused("mailbox_busy", "This person's mailboxes already have two requests in progress.")

        async def run_and_release() -> Any:
            try:
                return await action()
            finally:
                await self._redis.zrem(key, member)

        task = asyncio.create_task(run_and_release())
        try:
            # A canceled caller must not release its slot while its socket is still open.
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            task.add_done_callback(_observe)
            raise


def _observe(task: asyncio.Future[Any]) -> None:
    if not task.cancelled():
        task.exception()


class _PinnedImap(imaplib.IMAP4_SSL):
    def __init__(self, host: str, addresses: tuple[str, ...], deadline: float) -> None:
        self._deadline, self._addresses = deadline, addresses
        self._buffer = bytearray()
        self._received = 0
        try:
            super().__init__(host, PORT, ssl_context=ssl.create_default_context(), timeout=self._remaining())
        except BaseException:
            if getattr(self, "sock", None) is not None:
                self.sock.close()
            raise

    def _remaining(self) -> float:
        seconds = self._deadline - time.monotonic()
        if seconds <= 0:
            raise TimeoutError
        return seconds

    def _create_socket(self, timeout: float | None) -> ssl.SSLSocket:
        connect_until = min(self._deadline, time.monotonic() + CONNECT_LIMIT)
        for checked in self._addresses:
            address = ipaddress.ip_address(checked)
            raw = socket.socket(socket.AF_INET6 if address.version == 6 else socket.AF_INET, socket.SOCK_STREAM)
            try:
                left = connect_until - time.monotonic()
                if left <= 0:
                    raise TimeoutError
                raw.settimeout(left)
                raw.connect((str(address), PORT))
                raw.settimeout(self._remaining())
                return self.ssl_context.wrap_socket(raw, server_hostname=self.host)
            except ssl.SSLError:
                raw.close()
                raise
            except OSError:
                raw.close()
        raise TimeoutError

    def _receive(self) -> bool:
        self.sock.settimeout(self._remaining())
        part = self.sock.recv(16384)
        self._received += len(part)
        if self._received > MAX_RESPONSE:
            raise MailboxRefused("mailbox_response_too_large", "The mail server returned too much data.")
        self._buffer.extend(part)
        return bool(part)

    def read(self, size: int) -> bytes:
        if size > MAX_MESSAGE:
            raise MailboxRefused("mailbox_response_too_large", "The message is too large to read.")
        while len(self._buffer) < size and self._receive():
            pass
        return self._take(size)

    def readline(self) -> bytes:
        while True:
            end = self._buffer.find(b"\n")
            if end >= 0:
                if end >= MAX_LINE:
                    break
                return self._take(end + 1)
            if len(self._buffer) >= MAX_LINE:
                break
            if not self._receive():
                return self._take(len(self._buffer))
        raise MailboxRefused("mailbox_response_too_large", "The mail server returned too much data.")

    def _take(self, size: int) -> bytes:
        result = bytes(self._buffer[:size])
        del self._buffer[:size]
        return result

    def send(self, data: bytes) -> None:
        self.sock.settimeout(self._remaining())
        self.sock.sendall(data)

    def _mesg(self, *args: Any, **kwargs: Any) -> None:
        """The inherited debug logger can contain credentials and protocol data."""

    def shutdown(self) -> None:
        self.file.close()
        self.sock.close()


def _do_imap(host: str, addresses: tuple[str, ...], deadline: float, email: str, password: str,
             action: Callable[[_PinnedImap], Any], plain: bool = True) -> Any:
    if time.monotonic() >= deadline:
        raise TimeoutError
    try:
        connection = _PinnedImap(host, addresses, deadline)
    except ssl.SSLError:
        raise MailboxRefused("mailbox_not_encrypted") from None
    try:
        try:
            if plain and "AUTH=PLAIN" in connection.capabilities:
                reply = f"\0{email}\0{password}".encode()

                def once(_: bytes) -> bytes | None:
                    nonlocal reply
                    value, reply = reply, b""
                    return value or None

                connection.authenticate("PLAIN", once)
            else:
                connection.login(connection._quote(email), password)
        except UnicodeEncodeError:
            raise MailboxRefused("mailbox_password_refused") from None
        except OSError:
            raise MailboxRefused("mailbox_server_not_found") from None
        except imaplib.IMAP4.error as error:
            if _AUTH_RETRY.search(str(error)):
                raise MailboxRefused("mailbox_unavailable", "This mail server cannot sign in right now. Try again later.") from None
            if isinstance(error, imaplib.IMAP4.abort):
                raise MailboxRefused("mailbox_server_not_found") from None
            raise MailboxRefused("mailbox_password_refused") from None
        return action(connection)
    finally:
        connection.shutdown()


async def imap_call(policy: OutboundEndpointPolicy, host: str, email: str, password: str,
                    action: Callable[[_PinnedImap], Any], *, plain: bool = True) -> Any:
    deadline = time.monotonic() + OPERATION_LIMIT
    try:
        async with asyncio.timeout(CONNECT_LIMIT):
            addresses = await policy.connect_addresses(host, PORT)
        job = _IMAP_EXECUTOR.submit(_do_imap, host, addresses, deadline, email, password, action, plain)
        result = asyncio.wrap_future(job)
        try:
            done, _ = await asyncio.wait({result}, timeout=max(0, deadline - time.monotonic()))
        except asyncio.CancelledError:
            if not job.cancel():
                result.add_done_callback(_observe)
            raise
        if not done and job.cancel():
            # The deadline expired in the queue, before the job opened a connection.
            raise TimeoutError
        # A running job has the same deadline. Wait for its socket to close before
        # releasing the per-person connection slot.
        return await result
    except OutboundEndpointDenied as exc:
        code = "mailbox_server_not_found" if exc.reason == "endpoint_dns_unresolved" else "mailbox_server_not_allowed"
        raise MailboxRefused(code) from None
    except (TimeoutError, OSError, imaplib.IMAP4.abort):
        raise MailboxRefused("mailbox_server_not_found") from None
    except MailboxRefused:
        raise
    except Exception:
        raise MailboxRefused("mailbox_operation_refused") from None


def inbox(connection: _PinnedImap) -> str:
    if connection.select("INBOX", readonly=True)[0] != "OK":
        raise MailboxRefused("mailbox_operation_refused")
    _, values = connection.response("UIDVALIDITY")
    value = (values or [None])[0]
    if value is None:
        return "0"
    if not isinstance(value, bytes) or not _UID.fullmatch(value) or int(value) > 0xFFFFFFFF:
        raise MailboxRefused("mailbox_operation_refused")
    return value.decode("ascii")


def _message_bytes(response: Any) -> bytes:
    status, data = response
    if status != "OK":
        raise MailboxRefused("mailbox_operation_refused")
    return next((row[1] for row in data or () if isinstance(row, tuple) and isinstance(row[1], bytes)), b"")


def _headers(raw: bytes) -> dict[str, str]:
    parsed = BytesParser(policy=email_policy.default).parsebytes(raw, headersonly=True)
    return {name: _decode_header_value(parsed.get(name) or "") for name in ("subject", "from", "to", "date")}


def _search_criteria(query: str) -> list[str]:
    def inbox_filter(match: re.Match[str]) -> str:
        if match["quoted"] is not None:
            return match[0]
        folder = match["quoted_folder"] if match["quoted_folder"] is not None else match["folder"]
        if folder.casefold() != "inbox":
            raise MailboxRefused("mailbox_query_inbox_only", "Only the inbox can be searched in this mailbox.")
        return " "

    query = _MAILBOX_FILTER.sub(inbox_filter, query)
    try:
        text, since, before = translate_gmail_query(query)
        criteria = _imap_search_criteria(unread_only=False, query=text, since=since, before=before)
        # Older platform editions return an unparsed date where newer ones raise.
        for key, value in zip(criteria[1::2], criteria[2::2]):
            if key in ("SINCE", "BEFORE"):
                datetime.strptime(value, "%d-%b-%Y")
    except (ValueError, OverflowError):
        raise MailboxRefused("mailbox_query_date_invalid", "A date in a mail search must look like 2026-12-31.") from None
    return criteria


def _uid_search(connection: _PinnedImap, criteria: list[str]) -> tuple[str, list[Any]]:
    wide = [index for index in range(2, len(criteria), 2) if not criteria[index].isascii()]
    if not wide:
        return connection.uid("SEARCH", None, *criteria)
    if len(wide) > 1:
        raise MailboxRefused("mailbox_query_unsupported", "Letters outside English can stand in one part of a mail search only.")
    at = wide[0]
    # imaplib appends one counted literal to the command. Move its criterion to the end of the conjunction.
    literal = re.sub(r"\\(.)", r"\1", criteria[at][1:-1])
    connection.literal = literal.encode("utf-8")
    try:
        status, data = connection.uid("SEARCH", "CHARSET", "UTF-8",
                                      *criteria[:at - 1], *criteria[at + 1:], criteria[at - 1])
    except imaplib.IMAP4.abort:
        raise
    except imaplib.IMAP4.error:
        status, data = "BAD", []
    if status != "OK":
        raise MailboxRefused("mailbox_query_unsupported", "This mailbox can be searched with English letters only.")
    return status, data


def search(connection: _PinnedImap, query: str) -> dict[str, Any]:
    criteria = _search_criteria(query)
    validity = inbox(connection)
    status, data = _uid_search(connection, criteria)
    if status != "OK":
        raise MailboxRefused("mailbox_operation_refused")
    uids = (data[0] or b"").split() if data else []
    messages = []
    for uid in reversed([uid for uid in uids if _UID.fullmatch(uid)][-FIND_LIMIT:]):
        number = uid.decode("ascii")
        raw = _message_bytes(connection.uid("FETCH", number, _HEADERS))
        if raw:
            messages.append({"id": f"{validity}.{number}", **_headers(raw)})
    return {"messages": messages}


def _uid_of(connection: _PinnedImap, message_id: str) -> str:
    match = re.fullmatch(MESSAGE_ID_PATTERN, message_id)
    if match is None or match[1] != inbox(connection):
        raise MailboxRefused("project_mail_message_account_mismatch", "Search this mailbox again for the message.")
    return match[2]


def which(connection: _PinnedImap, message_id: str) -> dict[str, Any]:
    from kdcube_ai_app.apps.chat.sdk.integrations.email.head import message_head   # an earlier platform has none: then nothing is said

    raw = _message_bytes(connection.uid("FETCH", _uid_of(connection, message_id), _HEADERS))
    if not raw.strip():
        raise MailboxRefused("mailbox_operation_refused")
    return message_head(BytesParser(policy=email_policy.default).parsebytes(raw, headersonly=True))


def read(connection: _PinnedImap, message_id: str) -> dict[str, Any]:
    uid = _uid_of(connection, message_id)
    status, data = connection.uid("FETCH", uid, "(RFC822.SIZE)")
    size = next((found for row in data or () if isinstance(row, bytes) and (found := _SIZE.search(row))), None)
    if status != "OK" or size is None:
        raise MailboxRefused("mailbox_operation_refused")
    length = int(size.group(1))
    if length <= 0 or length > MAX_MESSAGE:
        raise MailboxRefused("mailbox_response_too_large", "The message is too large to read.")
    raw = _message_bytes(connection.uid("FETCH", uid, f"(BODY.PEEK[]<0.{length}>)"))
    if not raw or len(raw) > length:
        raise MailboxRefused("mailbox_operation_refused")
    parsed = BytesParser(policy=email_policy.default).parsebytes(raw)
    body = _plain_text_from_message(parsed)
    return {"headers": _headers(raw), "body_text": body[:READ_LIMIT],
            "body_text_truncated": len(body) > READ_LIMIT or len(raw) < length}
