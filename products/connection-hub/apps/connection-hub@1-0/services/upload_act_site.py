# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""The upload approval’s public site and the actual host reported by the client."""

from __future__ import annotations

from functools import cache
from pathlib import Path
from ipaddress import ip_address
from urllib.parse import urlsplit

import idna
from app_foundation.net.policy import is_public_address

from .project_account_use import ProjectAccountRefused

INVALID_SITE = "project_upload_site_invalid"


def checked_host(value: str) -> str:
    if not isinstance(value, str) or not 0 < len(value) <= 254 or "%" in value:
        raise ProjectAccountRefused(INVALID_SITE)
    try:
        host = ip_address(value).compressed
    except ValueError:
        try:
            host = idna.encode(value.removesuffix("."), uts46=True, std3_rules=True).decode("ascii")
        except idna.IDNAError:
            raise ProjectAccountRefused(INVALID_SITE) from None
        if host.endswith("."):
            raise ProjectAccountRefused(INVALID_SITE)
        # IDNA can turn Unicode labels into the ASCII spelling of an address.
        try:
            host = ip_address(host).compressed
        except ValueError:
            last = host.rpartition(".")[2]
            if last.isdigit() or last.startswith("0x"):
                raise ProjectAccountRefused(INVALID_SITE) from None
            return host
    if not is_public_address(host):
        raise ProjectAccountRefused(INVALID_SITE)
    return host


def own_site(endpoint: str) -> tuple[str, bool]:
    """The site shown to the owner, and whether it covers its subdomains."""
    try:
        address = urlsplit(endpoint)
        host = checked_host(address.hostname or "")
    except ValueError:
        raise ProjectAccountRefused(INVALID_SITE) from None
    domain = _registered(host)
    return (domain, True) if domain else (host, False)


def within(site: str, subdomains: bool, reported: str) -> bool:
    host = checked_host(reported)
    return host == site or subdomains and _registered(host) == site


@cache
def _rules() -> tuple[frozenset[str], frozenset[str], frozenset[str]]:
    # Renew the bundled snapshot from publicsuffix.org by hand at each Hub release.
    data = Path(__file__).with_name("public_suffix_list.dat").read_text(encoding="utf-8")
    exact, wildcard, exception = set(), set(), set()
    for line in data.splitlines():
        rule = line.split("//", 1)[0].strip()
        if not rule:
            continue
        mark = exception if rule.startswith("!") else wildcard if rule.startswith("*.") else exact
        name = rule.removeprefix("!").removeprefix("*.")
        mark.add(idna.encode(name, uts46=True, std3_rules=True).decode("ascii"))
    return frozenset(exact), frozenset(wildcard), frozenset(exception)


def _registered(host: str) -> str:
    """Longest listed suffix, with exceptions overriding wildcard rules. Unknown suffixes cover no subdomains."""
    exact, wildcard, exception = _rules()
    labels = host.split(".")
    size = 0
    for index in range(len(labels)):
        suffix = ".".join(labels[index:])
        if suffix in exception:
            size = len(labels) - index - 1
            break
        if suffix in exact:
            size = max(size, len(labels) - index)
        if index and suffix in wildcard:
            size = max(size, len(labels) - index + 1)
    return ".".join(labels[-(size + 1):]) if 0 < size < len(labels) else ""
