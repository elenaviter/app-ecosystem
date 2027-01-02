"""Every table the Hub makes says what a deletion of one person's data does with it."""

from __future__ import annotations

import pathlib
import re

from hub_services import hub_service

HUB = hub_service("person_places").CONNECTION_HUB
APP = pathlib.Path(__file__).resolve().parents[1]
PACKAGE = APP.parents[1] / "packages/connection-hub/src/connection_hub"
# How the code names its tables: a TABLE_ constant, or the name right behind the schema.
_NAMED = re.compile(r"""(?:^TABLE_[A-Z_]+\s*=\s*["']|schema\}\.)(connection_hub_[a-z_]+)""", re.MULTILINE)
# Sequences: they count, and hold no row.
_NO_TABLE = {"connection_hub_application_right_number", "connection_hub_card_row_fence"}


def _named_in_the_code() -> set[str]:
    sources = [*(APP / "services").glob("*.py"), *PACKAGE.rglob("*.py")]
    return {name for source in sources if "tests" not in source.parts
            for name in _NAMED.findall(source.read_text(encoding="utf-8")) if not name.endswith("idx")} - _NO_TABLE


def test_every_table_the_hub_makes_is_declared():
    named = _named_in_the_code()
    assert len(named) >= 40, sorted(named)
    assert sorted(named - {table.name for table in HUB.tables}) == []


def test_rows_that_hang_on_others_hang_on_declared_tables():
    names = {table.name for table in HUB.tables}
    parents = {place.parent for table in HUB.tables for rule in table.rules for place in rule.where
               if hasattr(place, "parent")}
    assert parents and parents <= names


def test_what_several_people_may_share_is_reported_and_never_deleted():
    shared = {table.name: table for table in HUB.tables
              if table.name in {"connection_hub_oauth_clients", "service_foundation_decisions"}}
    assert len(shared) == 2
    assert all(not table.rules and table.may_name for table in shared.values())
