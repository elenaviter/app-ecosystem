"""W1177: a Codex account home chosen by email, only from what the machine already has, and its sign-in read without
any credential leaving the file."""

from __future__ import annotations

import base64
import json
import os
from pathlib import Path

import pytest

from project_board.client import codex_profile
from project_board.contract.errors import DomainError

SECRET = "never-print-7c3a"


def _jwt(claims: dict) -> str:
    def part(value: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip("=")
    return f"{part({'alg': 'none'})}.{part(claims)}.{SECRET}"


def _login(folder: Path, email: str, account_id: str = "acct-1") -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    claims = {"email": email, "https://api.openai.com/auth": {"chatgpt_account_id": account_id}}
    (folder / "auth.json").write_text(json.dumps({
        "tokens": {"id_token": _jwt(claims), "access_token": SECRET, "refresh_token": SECRET,
                   "account_id": account_id}}), encoding="utf-8")
    return folder


def test_a_folder_named_by_the_email_is_found_and_its_login_read(tmp_path):
    folder = _login(tmp_path / ".codex-accounts" / "ana@example.com", "ana@example.com")
    assert codex_profile.known_home(" Ana@Example.com ", home=tmp_path) == folder.resolve()
    assert codex_profile.signed_in(folder) is True
    assert codex_profile.signed_in(folder, email="ana@example.com") is True
    assert codex_profile.HOME_ENV == "CODEX_HOME"


def test_the_registry_comes_first_and_keeps_a_renamed_accounts_folder(tmp_path):
    root = tmp_path / ".codex-accounts"
    kept = _login(root / "old-name@example.com", "ana@example.com")
    _login(root / "ana@example.com", "ana@example.com", account_id="acct-2")
    (root / "registry.json").write_text(json.dumps({"version": 1, "profiles": {
        "acct-1": {"email": "ana@example.com", "config_dir": str(kept)}}}), encoding="utf-8")
    assert codex_profile.known_home("ana@example.com", home=tmp_path) == kept.resolve()


def test_the_default_home_counts_only_when_its_own_login_is_that_email(tmp_path):
    default = _login(tmp_path / ".codex", "ana@example.com")
    assert codex_profile.known_home("ana@example.com", home=tmp_path) == default
    assert codex_profile.known_home("bo@example.com", home=tmp_path) is None


def test_nothing_on_the_machine_for_that_email_is_none_and_a_malformed_email_is_refused(tmp_path):
    _login(tmp_path / ".codex-accounts" / "ana@example.com", "ana@example.com")
    assert codex_profile.known_home("bo@example.com", home=tmp_path) is None
    for bad in ("", "ana", "../ana@example.com", "ana@@example.com", ".ana@example.com"):
        with pytest.raises(DomainError) as refused:
            codex_profile.known_home(bad, home=tmp_path)
        assert refused.value.code == "work_codex_profile_email_invalid"


def test_a_link_or_a_registry_row_pointing_out_of_the_account_root_is_never_chosen(tmp_path):
    outside = _login(tmp_path / "elsewhere", "ana@example.com")
    root = tmp_path / ".codex-accounts"
    root.mkdir()
    os.symlink(outside, root / "ana@example.com")
    assert codex_profile.known_home("ana@example.com", home=tmp_path) is None
    os.unlink(root / "ana@example.com")
    (root / "registry.json").write_text(json.dumps({"version": 1, "profiles": {
        "acct-1": {"email": "ana@example.com", "config_dir": str(outside)}}}), encoding="utf-8")
    assert codex_profile.known_home("ana@example.com", home=tmp_path) is None
    # nor a default home that is itself a link
    os.symlink(outside, tmp_path / ".codex")
    assert codex_profile.known_home("ana@example.com", home=tmp_path) is None


def test_signed_in_is_false_without_a_subscription_login_or_for_another_account(tmp_path):
    empty = tmp_path / "empty"
    empty.mkdir()
    assert codex_profile.signed_in(empty) is False
    api_key = tmp_path / "api-key"
    api_key.mkdir()
    (api_key / "auth.json").write_text(json.dumps({"OPENAI_API_KEY": SECRET}), encoding="utf-8")
    assert codex_profile.signed_in(api_key) is False
    broken = tmp_path / "broken"
    broken.mkdir()
    (broken / "auth.json").write_text("{not json", encoding="utf-8")
    assert codex_profile.signed_in(broken) is False
    other = _login(tmp_path / ".codex-accounts" / "ana@example.com", "bo@example.com")
    assert codex_profile.signed_in(other) is True
    assert codex_profile.signed_in(other, email="ana@example.com") is False


def test_no_credential_ever_leaves_the_file(tmp_path, capsys):
    folder = _login(tmp_path / ".codex-accounts" / "ana@example.com", "ana@example.com")
    found = codex_profile.account(folder)
    assert found and found["email"] == "ana@example.com"
    assert SECRET not in json.dumps(found)
    codex_profile.known_home("ana@example.com", home=tmp_path)
    codex_profile.signed_in(folder, email="ana@example.com")
    out = capsys.readouterr()
    assert SECRET not in out.out + out.err


def test_condition_3_a_link_inside_the_root_a_linked_auth_file_and_a_missing_email_claim_are_all_refused(tmp_path):
    root = tmp_path / ".codex-accounts"
    real = _login(root / "real-folder", "ana@example.com")
    os.symlink(real, root / "ana@example.com")  # a link that stays inside the root is still a link
    assert codex_profile.known_home("ana@example.com", home=tmp_path) is None
    linked = tmp_path / "linked-auth"
    linked.mkdir()
    os.symlink(real / "auth.json", linked / "auth.json")  # the file is read from inside its own folder only
    assert codex_profile.account(linked) is None and codex_profile.signed_in(linked) is False
    no_email = tmp_path / "no-email"
    no_email.mkdir()
    (no_email / "auth.json").write_text(json.dumps({"tokens": {
        "id_token": _jwt({"https://api.openai.com/auth": {"chatgpt_account_id": "acct-9"}}),
        "access_token": SECRET, "account_id": "acct-9"}}), encoding="utf-8")
    assert codex_profile.signed_in(no_email) is True  # an account, but no email claim to match
    assert codex_profile.signed_in(no_email, email="ana@example.com") is False


def test_no_token_string_in_any_refusal(tmp_path):
    with pytest.raises(DomainError) as refused:
        codex_profile.known_home(SECRET, home=tmp_path)
    assert refused.value.code == "work_codex_profile_email_invalid"
    assert SECRET not in repr(refused.value) + repr(getattr(refused.value, "details", {}))
    folder = _login(tmp_path / ".codex-accounts" / "ana@example.com", "ana@example.com")
    assert SECRET not in repr(codex_profile.account(folder))


def test_a_linked_account_root_is_never_followed(tmp_path):
    """``_inside`` compares resolved paths, so through a linked root both sides land in its target: the root itself is
    refused, as the relay's wake refuses it, so a Run never starts an agent in a home its wake can't reach."""

    elsewhere = tmp_path / "elsewhere"
    _login(elsewhere / "ana@example.com", "ana@example.com")
    home = tmp_path / "home"
    home.mkdir()
    (home / codex_profile.PROFILE_ROOT_NAME).symlink_to(elsewhere)
    assert codex_profile.known_home("ana@example.com", home=home) is None
