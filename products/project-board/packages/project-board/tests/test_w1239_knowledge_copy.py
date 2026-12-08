"""W1239 slice (a): the serving machine builds the read-only knowledge copy deterministically, sources only."""

from __future__ import annotations

import gzip
import io
import json
import tarfile

from project_board.client import knowledge_copy


def _tree(root):
    (root / "wiki").mkdir(parents=True)
    (root / "wiki" / "start.md").write_text("Start here\n")
    (root / "index").mkdir()
    (root / "index" / "manifest.json").write_text("{}")
    (root / "tests" / "w1" / "fixtures").mkdir(parents=True)
    (root / "tests" / "w1" / "test.yaml").write_text("id: w1\n")
    (root / "tests" / "w1" / "fixtures" / "data.csv").write_text("a,b\n")
    (root / "materials").mkdir()
    (root / "materials" / "big.txt").write_text("x" * (knowledge_copy.MAX_FILE_BYTES + 1))
    (root / "materials" / "picture.png").write_bytes(b"\x89PNG\0\0")
    (root / ".git").mkdir()
    (root / ".git" / "HEAD").write_text("ref")


def test_the_copy_holds_the_sources_and_leaves_out_the_index_fixtures_and_large_files(tmp_path):
    root, journals = tmp_path / "data", tmp_path / "journal-home"
    _tree(root)
    journals.mkdir()
    (journals / "2026" / "12").mkdir(parents=True)
    (journals / "2026" / "12" / "w1239.md").write_text("entry\n")
    copy = knowledge_copy.build({"": root, "journals/": journals}, commit="abc123")
    names = [row["path"] for row in copy.manifest["files"]]
    assert names == ["journals/2026/12/w1239.md", "tests/w1/test.yaml", "wiki/start.md"]
    assert copy.manifest["omitted"] == ["materials/big.txt", "materials/picture.png", "tests/w1/fixtures/data.csv"]
    assert copy.manifest["commit"] == "abc123" and copy.digest == copy.manifest["digest"]
    with tarfile.open(fileobj=io.BytesIO(gzip.decompress(copy.archive))) as tar:
        members = tar.getmembers()
        assert members[0].name == knowledge_copy.MANIFEST_NAME
        assert all(m.mode == 0o444 and m.mtime == 0 for m in members)
        assert tar.extractfile("wiki/start.md").read() == b"Start here\n"
        assert json.loads(tar.extractfile(knowledge_copy.MANIFEST_NAME).read())["digest"] == copy.digest


def test_the_same_tree_gives_the_same_bytes_and_a_change_a_new_digest(tmp_path):
    root = tmp_path / "data"
    _tree(root)
    first, again = knowledge_copy.build({"": root}), knowledge_copy.build({"": root})
    assert first.archive == again.archive and first.digest == again.digest
    (root / "wiki" / "start.md").write_text("Start here, changed\n")
    assert knowledge_copy.build({"": root}).digest != first.digest


def test_a_symlink_is_never_followed(tmp_path):
    root = tmp_path / "data"
    _tree(root)
    (root / "wiki" / "elsewhere").symlink_to(tmp_path)
    (root / "wiki" / "link.md").symlink_to(root / "wiki" / "start.md")
    names = [row["path"] for row in knowledge_copy.build({"": root}).manifest["files"]]
    assert not any("elsewhere" in name or name == "wiki/link.md" for name in names)
