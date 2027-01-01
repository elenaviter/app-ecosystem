"""The plain text of a Google document from the tree Google answers."""

from __future__ import annotations

import re

from hub_services import hub_service

google = hub_service("google_document_text")


def run(text):
    return {"textRun": {"content": text}}


def line(*elements, **more):
    return {"paragraph": {"elements": list(elements), **more}}


def table(*rows):
    return {"table": {"rows": len(rows), "tableRows": [{"tableCells": [{"content": cell} for cell in row]} for row in rows]}}


def tab(title, *content, children=(), **more):
    return {"tabProperties": {"title": title}, "documentTab": {"body": {"content": list(content)}, **more},
            "childTabs": list(children)}


def test_what_a_person_reads_is_there_in_its_order():
    document = {"title": "Opening hours", "tabs": [tab(
        "Tab 1", {}, line(run("The library\n")), line(run("Open on "), run("Sundays"), {"footnoteReference": {
            "footnoteId": "f1", "footnoteNumber": "1"}}, run("\n")),
        line(run("Books\n"), bullet={"listId": "l"}), line(run("Maps\n"), bullet={"listId": "l", "nestingLevel": 1}),
        table([[line(run("Day\n"))], [line(run("From\n")), line(run("To\n"))]], [[line(run("Sunday\n"))], []]),
        line({"richLink": {"richLinkProperties": {"title": "Plan", "uri": "https://library.example/plan"}}},
             {"person": {"personProperties": {"name": "Ana"}}}, {"dateElement": {"dateElementProperties": {
                 "displayText": "4 Mar"}}}, {"inlineObjectElement": {"inlineObjectId": "p"}}, {"equation": {}},
             {"dropdown": {"dropdownProperties": {"displayValue": "Open"}}},
             {"pageBreak": {}}, run("\n")),
        footnotes={"f1": {"content": [line(run("Not in August\n"))]}, "never-named": {"content": []}})]}
    assert google.text_of(document) == ("Opening hours", """The library
Open on Sundays[1]
- Books
  - Maps
Day | From / To
Sunday | 
Plan (https://library.example/plan)Ana4 Mar[a picture][a formula]Open
[1] Not in August
""")


def test_several_tabs_begin_with_their_names_and_nothing_is_left_out_in_silence():
    deepest = {"tabProperties": {"title": "Fourth"}}
    document = {"tabs": [tab("First", line(run("a\n")), children=[tab("Second", {"table": {"rows": 2}}, children=[deepest])])]}
    assert google.text_of(document) == (
        "", "## First\na\n\n## Second\n[a table is left out here]\n\n## Fourth\n[this tab is left out]\n")
    assert google.text_of({"tabs": [{"documentTab": {}}]}) == ("", "")   # an empty document


def test_the_list_of_parts_is_well_formed_and_names_what_is_read():
    depth = 0
    for sign in google.FIELDS:
        depth += {"(": 1, ")": -1}.get(sign, 0)
        assert depth >= 0
    assert depth == 0 and not re.search(r"\(\)|,,|,\)|\(,|\s", google.FIELDS)
    assert google.FIELDS.count("childTabs(") == 3 and len(google.FIELDS) < 8_000
