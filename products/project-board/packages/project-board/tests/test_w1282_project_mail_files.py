"""W1282: any member reads a project mail's files by its message ref, whoever it was sent to.

The board's link is used once to download and is never printed; the bytes are checked against the hash the mail
recorded. These tests fake the board's answer and the download; no real link or token is used.
"""

from __future__ import annotations

import hashlib
import json
from types import SimpleNamespace

import pytest

from project_board.client import cli, relay
from project_board.contract.errors import DomainError

REF = "work:mail:20261018T180459847416Z:mail_b1af6c1d2e3f4a5b:w910-design-for-review"
DATA = b"# W910 design v2.1\n"
FILE = {"file_ref": "pbfile:abc:w910-design-v2.1.md", "filename": "w910-design-v2.1.md", "mime": "text/markdown",
        "size": len(DATA), "sha256": hashlib.sha256(DATA).hexdigest(), "state": "recorded"}
LINK = "https://board.example/download?ref=pbfile:abc&for=card:reader&signature=secret"


def _args(tmp_path, **values):
    return SimpleNamespace(project_ref="work:project:quickstart", message_ref=REF, file_ref=FILE["file_ref"],
                           output=str(tmp_path / "design.md"), **values)


def _board(monkeypatch, calls, *, sha256=FILE["sha256"], message_ref=REF):
    def request(args, *, action, object_ref, payload):
        calls.append((action, object_ref, dict(payload)))
        answer = {"message_ref": message_ref, "sender": "claude-ops", "recipient": "codex-app", "subject": "W910 design",
                  "archived": True, "files": [dict(FILE)]}
        if payload.get("file_ref"):
            answer["file"] = {**FILE, "sha256": sha256, "download_url": LINK}
        return {"object": answer}

    async def download(url):
        assert url == LINK
        return DATA

    monkeypatch.setattr(cli, "_reference_mapping_request", request)
    monkeypatch.setattr(relay, "_http_download", download)


def test_the_list_names_each_file_and_never_a_link(monkeypatch, tmp_path):
    calls = []
    _board(monkeypatch, calls)
    listed = cli._worker_mail_attachment_list(_args(tmp_path))
    assert calls == [("project.mail.files", "work:project:quickstart", {"message_ref": REF})]
    assert listed["recipient"] == "codex-app" and listed["archived"] is True
    assert listed["attachments"] == [{"filename": FILE["filename"], "file_ref": FILE["file_ref"], "size": FILE["size"],
                                      "state": "recorded"}]
    assert "download" not in json.dumps(listed)


def test_a_read_downloads_once_checks_the_hash_and_prints_no_link(monkeypatch, tmp_path):
    calls = []
    _board(monkeypatch, calls)
    read = cli._worker_mail_attachment_read(_args(tmp_path))
    assert calls == [("project.mail.files", "work:project:quickstart", {"message_ref": REF, "file_ref": FILE["file_ref"]})]
    assert (tmp_path / "design.md").read_bytes() == DATA
    assert read["content_hash"] == FILE["sha256"] and read["content_bytes"] == len(DATA)
    assert "signature" not in json.dumps(read) and "download_url" not in json.dumps(read)


def test_bytes_that_differ_from_the_recorded_hash_are_never_written(monkeypatch, tmp_path):
    _board(monkeypatch, [], sha256="0" * 64)
    with pytest.raises(DomainError) as refused:
        cli._worker_mail_attachment_read(_args(tmp_path))
    assert refused.value.code == "work_attachment_integrity_mismatch"
    assert not (tmp_path / "design.md").exists()


def test_an_existing_output_is_never_overwritten_and_nothing_is_asked(monkeypatch, tmp_path):
    calls = []
    _board(monkeypatch, calls)
    (tmp_path / "design.md").write_bytes(b"mine")
    with pytest.raises(DomainError) as refused:
        cli._worker_mail_attachment_read(_args(tmp_path))
    assert refused.value.code == "work_attachment_output_exists" and calls == []
    assert (tmp_path / "design.md").read_bytes() == b"mine"


def test_an_answer_for_another_mail_is_refused(monkeypatch, tmp_path):
    _board(monkeypatch, [], message_ref="work:mail:20261018T180459847416Z:mail_ffffffffffffffff:other")
    with pytest.raises(DomainError) as refused:
        cli._worker_mail_attachment_list(_args(tmp_path))
    assert refused.value.code == "work_mail_files_answer_invalid"
