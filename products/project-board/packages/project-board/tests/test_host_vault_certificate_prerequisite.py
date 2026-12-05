"""pb status names KDCube host-vault certificates that expire within 30 days.

Both host-vault certificates (the vault's server certificate and the deployment's client certificate) expired on one
day on a maintainer's host, and the platform went down at the next restart. The item reads only the certificate files
of runtimes that configure the host vault, and it never blocks (recommended).
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import yaml

from project_board.client.prerequisites import Probes, _host_vault_certificates, check_prerequisites

# A throwaway self-signed certificate (its key was discarded); notAfter is NOT_AFTER.
CERT = """-----BEGIN CERTIFICATE-----
MIIC9DCCAdygAwIBAgIUN1bL+PhG8ZYxWI2HtEwGF9kez24wDQYJKoZIhvcNAQEL
BQAwGjEYMBYGA1UEAwwPcGItdGVzdC1maXh0dXJlMB4XDTI2MTIwNTE1MTMwOFoX
DTMxMDExMzE1MTMwOFowGjEYMBYGA1UEAwwPcGItdGVzdC1maXh0dXJlMIIBIjAN
BgkqhkiG9w0BAQEFAAOCAQ8AMIIBCgKCAQEAsOQ50AGzZU8/PgORnoKvo7RvEx/Z
DdJLxPicEHH9uAKGwNkA+nUV9V3/Q33migSAu6beu94LB8Yqa4wcUgOosh/Jt+iG
8+rKbFObAGws/JdpIiv35tB3e6uxLllxPspov80MzSG7r7Y3uJUps2AVXYdA5CtZ
SJ/NrXb+B83/T2OSD7NF1VRrfD0CYmbQ9XVs1eixCYRk/4rKYlulah+hcRyRSV9N
haCCZ7xKJ62yil7CSlzeXC+806Socq45pf1CetpsO26P9c/P8U76uucLdhU8L2c9
r7WgX6toyEfnYNswuqRTiA7mBSTpSzhpyOsF4W3otSVyK07ArYw8nknLjwIDAQAB
ozIwMDAdBgNVHQ4EFgQU9lsxLQnSs/R6RzBQb0APZYA6kcAwDwYDVR0TAQH/BAUw
AwEB/zANBgkqhkiG9w0BAQsFAAOCAQEAmlCQMT/b9zQWw57b0TBgC+JJAG6GMQhu
lpD0GU3B+0GFhKEFbQeGlNEPJKV3bZx9UPaTDQJREs8cUIpgqIJlvxvELDIsQy7a
r98u3aUaNEByqb2J8TZJ2A4W6yYZ8upJ39yQhcXoaEBakA3DX0/t4coBtERPUaGb
pIUISRaenVetWgt0TIvmGNi5iV0tRVb6n+M+pUFhah7ezNFWpc3kDafmbVdLut/4
pRUh/6qxJEHaV81YAs/Whz3BgP/nfPM66yf13J1EkXhh/vS12MbUkAprzBsrgcvX
jZoe52ZADdY9vRsaPgHL+2qecX2wFJuTPixGg/UmaedrY4g3kS2I0Q==
-----END CERTIFICATE-----
"""
NOT_AFTER = 1926083588
DAY = 86400


def _runtime(home: Path, name: str, *, with_vault: bool = True, server: bool = True, client: bool = True) -> Path:
    runtime = home / ".kdcube" / "kdcube-runtime" / name
    (runtime / "config").mkdir(parents=True)
    identity = home / "identities" / name
    vault_home = home / "vault" / name
    host_vault = {"identity_dir": str(identity), "local_service": {"home": str(vault_home)}}
    assembly = {"secrets": {"service": {"host_vault": host_vault}}} if with_vault else {"secrets": {"provider": "secrets-file"}}
    (runtime / "config" / "assembly.yaml").write_text(yaml.safe_dump(assembly), encoding="utf-8")
    if client:
        identity.mkdir(parents=True)
        (identity / "host-vault-client.crt").write_text(CERT, encoding="utf-8")
    if server:
        (vault_home / "tls").mkdir(parents=True)
        (vault_home / "tls" / "server.crt").write_text(CERT, encoding="utf-8")
    return runtime


def _probes(home: Path, days_before_expiry: float) -> Probes:
    return replace(Probes(), home=lambda: home, now=lambda: NOT_AFTER - days_before_expiry * DAY)


def test_no_runtime_with_a_host_vault_shows_no_item(tmp_path: Path):
    _runtime(tmp_path, "plain", with_vault=False)
    assert _host_vault_certificates(_probes(tmp_path, 90)) is None


def test_certificates_far_from_expiry_are_found(tmp_path: Path):
    _runtime(tmp_path, "t__p")
    item = _host_vault_certificates(_probes(tmp_path, 89.5))
    assert item["found"] is True and item["recommended"] is True
    assert "t__p client: 90 days left" in item["detail"] or "t__p client: 89 days left" in item["detail"]
    assert "t__p server:" in item["detail"]


def test_a_certificate_within_30_days_names_the_renew_command_for_its_runtime(tmp_path: Path):
    runtime = _runtime(tmp_path, "t__p")
    item = _host_vault_certificates(_probes(tmp_path, 12))
    assert item["found"] is False
    assert "expires in 12 days" in item["detail"]
    assert item["fix"] == f"kdcube secrets backend host-vault renew --workdir {runtime}"


def test_an_expired_or_missing_certificate_is_named(tmp_path: Path):
    _runtime(tmp_path, "expired")
    _runtime(tmp_path, "nocert", client=False)
    item = _host_vault_certificates(_probes(tmp_path, -1))
    assert item["found"] is False
    assert "expired client: expired" in item["detail"]
    assert "nocert client: not readable at" in item["detail"]


def test_a_missing_certificate_alone_is_named_and_not_found(tmp_path: Path):
    """Only the unreadable branch: the server certificate is fine, the client one is missing."""
    runtime = _runtime(tmp_path, "t__p", client=False)
    item = _host_vault_certificates(_probes(tmp_path, 89.5))
    assert item["found"] is False
    assert "t__p client: not readable at" in item["detail"]
    assert "t__p server:" in item["detail"] and "days left" in item["detail"]
    assert item["fix"] == f"kdcube secrets backend host-vault renew --workdir {runtime}"


def test_the_item_never_blocks_pb(tmp_path: Path):
    _runtime(tmp_path, "t__p")
    probes = replace(_probes(tmp_path, -5), system=lambda: "Darwin")
    result = check_prerequisites(probes)
    assert "kdcube host-vault certificates" not in result["missing"]
    assert "kdcube host-vault certificates" in result["recommended"]
