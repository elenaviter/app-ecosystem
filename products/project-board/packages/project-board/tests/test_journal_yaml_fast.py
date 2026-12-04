"""The journal refresh parses front matter through libyaml when installed; what it accepts or refuses is unchanged.

Field, 4 Dec 2026: the relay's journal refresh (about 830 entries) ran past its 30 s budget in a busy relay, where
its thread shares the GIL with every channel; most of its time was the pure-Python YAML parser.
"""

from __future__ import annotations

import pytest
import yaml

from project_board.client import journal_history
from project_board.client.journal_history import load_frontmatter_yaml
from project_board.client.journals import _frontmatter


def test_the_same_front_matter_loads_the_same_through_either_parser():
    text = "entry_ref: work:journal:x\ntags: [a, b]\nrecorded_at: 2026-12-04T12:00:00Z\ntitle: 'Quoted: yes'\n"
    assert load_frontmatter_yaml(text) == yaml.safe_load(text)


def test_what_libyaml_refuses_is_parsed_again_by_the_pure_python_loader(monkeypatch):
    class Refusing(yaml.SafeLoader):
        def get_single_data(self):
            raise yaml.YAMLError("libyaml refused it")

    monkeypatch.setattr(journal_history, "_FAST_SAFE_LOADER", Refusing)
    assert load_frontmatter_yaml("a: 1\n") == {"a": 1}


def test_invalid_front_matter_is_still_refused():
    with pytest.raises(yaml.YAMLError):
        _frontmatter("---\ntitle: a: b: [\n---\nbody\n")


def test_the_fast_loader_is_used_when_installed():
    assert journal_history._FAST_SAFE_LOADER is getattr(yaml, "CSafeLoader", None)  # noqa: SLF001
