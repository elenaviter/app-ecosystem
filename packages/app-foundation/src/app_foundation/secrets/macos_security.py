"""The macOS Keychain through Apple's ``security`` command line tool.

A selectable alternative to keyring's macOS backend, for a caller state that chose it. The Go caller stores
values through ``/usr/bin/security``; a Keychain item trusts the app that created it, so Python and Go reach the
same items without an access prompt only when both use that tool. This backend issues the same commands as the
Go caller, byte for byte:

- read: ``find-generic-password -s <service> -a <account> -w`` (exit 44 is "not found");
- write: one ``add-generic-password -U`` line on the standard input of ``security -i``, so the value never
  appears in a process list;
- delete: ``delete-generic-password -s <service> -a <account>``.

It never changes an item's access list. It is deliberately not a ``keyring`` backend subclass: a subclass would
register itself with keyring's automatic backend choice.
"""

from __future__ import annotations

import subprocess
from collections.abc import Callable, Sequence

from keyring.errors import KeyringError, PasswordDeleteError

SECURITY_TOOL = "/usr/bin/security"
SECURITY_NOT_FOUND = 44
MAX_SECURITY_COMMAND_BYTES = 4096
DEFAULT_TIMEOUT_SECONDS = 20.0

Runner = Callable[..., "subprocess.CompletedProcess[str]"]


def quote_for_security(value: str) -> str:
    """Quote one argument for the ``security -i`` line reader.

    It is not a shell: inside single quotes a backslash escapes the next character, so a backslash and a single
    quote are each escaped with one (measured with ``security`` on macOS 14; the Go caller quotes the same way).
    """

    return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"


def _is_control(character: str) -> bool:
    return character < " " or character == "\x7f"


class MacOSSecurityToolBackend:
    """Keychain items through ``/usr/bin/security``, in the default keychain or one named keychain file."""

    priority = 1.0

    def __init__(
        self,
        *,
        keychain: str = "",
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        runner: Runner = subprocess.run,
    ) -> None:
        if any(_is_control(ch) for ch in keychain):
            raise ValueError("The keychain path must not contain a control character.")
        self._keychain = keychain
        self._timeout = timeout_seconds
        self._run = runner

    def _target(self) -> list[str]:
        return [self._keychain] if self._keychain else []

    def _call(self, args: Sequence[str], *, stdin: str | None = None) -> subprocess.CompletedProcess[str]:
        try:
            return self._run(
                [SECURITY_TOOL, *args],
                input=stdin,
                capture_output=True,
                text=True,
                timeout=self._timeout,
                check=False,
            )
        except subprocess.TimeoutExpired:
            # A call that does not return in time is most likely waiting on a Keychain dialog: stop, never retry.
            raise KeyringError("The Keychain did not answer in time; it may be showing a dialog.") from None
        except OSError:
            raise KeyringError("The Keychain command line tool could not be run.") from None

    def get_password(self, service: str, username: str) -> str | None:
        result = self._call(["find-generic-password", "-s", service, "-a", username, "-w", *self._target()])
        if result.returncode == SECURITY_NOT_FOUND:
            return None
        if result.returncode != 0:
            raise KeyringError("The Keychain did not return the item.")
        value = result.stdout
        return value[:-1] if value.endswith("\n") else value

    def add_line(self, service: str, username: str, password: str) -> str:
        """The one ``security -i`` line that stores the value.

        Quoting does not protect a line break: what follows it would run as a further command, so a control
        character in any field is refused. The tool prints a value that is not printable ASCII back as hex, so
        such a value is refused too rather than read back changed.
        """

        for field in (service, username, password, self._keychain):
            if any(_is_control(ch) for ch in field):
                raise KeyringError("The Keychain did not store the item: a control character is not allowed.")
        if not password.isascii():
            raise KeyringError("The Keychain command line tool stores only printable ASCII values.")
        line = self._render_line(service, username, password)
        if len(line.encode("utf-8")) > MAX_SECURITY_COMMAND_BYTES:
            raise KeyringError("The value is too long for the Keychain command line tool.")
        return line

    def command_bytes(self, service: str, username: str, password: str) -> int:
        """How many bytes the one line storing this value takes; nothing is stored or checked.

        A caller compares it with ``MAX_SECURITY_COMMAND_BYTES`` to say in advance that a value will not fit,
        and reports only the number, never the value.
        """

        return len(self._render_line(service, username, password).encode("utf-8"))

    def _render_line(self, service: str, username: str, password: str) -> str:
        line = (
            f"add-generic-password -U -s {quote_for_security(service)} -a {quote_for_security(username)}"
            f" -w {quote_for_security(password)}"
        )
        if self._keychain:
            line += f" {quote_for_security(self._keychain)}"
        return line + "\n"

    def set_password(self, service: str, username: str, password: str) -> None:
        result = self._call(["-i"], stdin=self.add_line(service, username, password))
        if result.returncode != 0 or "error" in (result.stdout or "") + (result.stderr or ""):
            raise KeyringError("The Keychain did not store the item.")

    def delete_password(self, service: str, username: str) -> None:
        result = self._call(["delete-generic-password", "-s", service, "-a", username, *self._target()])
        if result.returncode == SECURITY_NOT_FOUND:
            raise PasswordDeleteError("The Keychain has no such item.")
        if result.returncode != 0:
            raise KeyringError("The Keychain did not remove the item.")


__all__ = [
    "MAX_SECURITY_COMMAND_BYTES",
    "MacOSSecurityToolBackend",
    "SECURITY_TOOL",
    "quote_for_security",
]
