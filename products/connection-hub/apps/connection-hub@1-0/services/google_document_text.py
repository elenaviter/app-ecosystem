# SPDX-License-Identifier: MIT
"""The plain text of a Google document, from what Google's Docs service answers.

The service answers a tree with every colour and margin. ``FIELDS`` asks only for what is read here, which makes it many
times smaller. Such a list has a fixed depth: a table inside a table inside a table, and a tab below the third level, are
named in the text as left out. Not read: the lines at the top and bottom of each page, comments, and the list of contents
that Google makes from the headings.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from typing import Any

_PARAGRAPH = ("paragraph(bullet(listId,nestingLevel),elements(textRun(content),richLink(richLinkProperties(title,uri)),"
              "person(personProperties(name)),dropdown(dropdownProperties(displayValue)),dateElement(dateElementProperties(displayText)),"
              "footnoteReference(footnoteId,footnoteNumber),inlineObjectElement(inlineObjectId),equation))")
_IN_A_TABLE = f"{_PARAGRAPH},table(rows,tableRows(tableCells(content({_PARAGRAPH},table(rows)))))"
_CONTENT = f"{_PARAGRAPH},table(rows,tableRows(tableCells(content({_IN_A_TABLE}))))"
_TAB = f"tabProperties(title),documentTab(body(content({_CONTENT})),footnotes)"
FIELDS = f"title,tabs({_TAB},childTabs({_TAB},childTabs({_TAB},childTabs(tabProperties(title)))))"


def text_of(document: Mapping[str, Any]) -> tuple[str, str]:
    """Title and text. With more than one tab each begins with its name."""
    tabs = list(_tabs(document["tabs"]))
    return str(document.get("title") or ""), "\n".join(_tab(tab, named=len(tabs) > 1) for tab in tabs)


def _tabs(tabs: Any) -> Iterator[Mapping[str, Any]]:
    for tab in tabs or ():
        yield tab
        yield from _tabs(tab.get("childTabs"))


def _tab(tab: Mapping[str, Any], *, named: bool) -> str:
    held = tab.get("documentTab")
    notes: dict[str, str] = {}   # by their id, in the order the text names them
    text = _content((held.get("body") or {}).get("content"), notes) if held is not None else "[this tab is left out]\n"
    footnotes = (held or {}).get("footnotes") or {}
    for note, number in notes.items():
        text += f"[{number}] {_content((footnotes.get(note) or {}).get('content'), {}).strip()}\n"
    return f"## {(tab.get('tabProperties') or {}).get('title') or ''}\n{text}" if named else text


def _content(parts: Any, notes: dict[str, str]) -> str:
    text = ""
    for part in parts or ():
        if "paragraph" in part:
            text += _paragraph(part["paragraph"], notes)
        elif "table" in part:
            text += _table(part["table"], notes)
    return text


def _paragraph(paragraph: Mapping[str, Any], notes: dict[str, str]) -> str:
    text = "".join(_element(element, notes) for element in paragraph.get("elements") or ())
    bullet = paragraph.get("bullet")
    return "  " * int(bullet.get("nestingLevel") or 0) + "- " + text if bullet and text.strip() else text


def _element(element: Mapping[str, Any], notes: dict[str, str]) -> str:
    if "textRun" in element:
        return str(element["textRun"].get("content") or "").replace("\v", "\n")
    if "richLink" in element:
        link = element["richLink"].get("richLinkProperties") or {}
        return f"{link.get('title') or ''} ({link.get('uri') or ''})"
    if "person" in element:
        return str((element["person"].get("personProperties") or {}).get("name") or "[a person]")
    if "dateElement" in element:
        return str((element["dateElement"].get("dateElementProperties") or {}).get("displayText") or "")
    if "dropdown" in element:
        return str((element["dropdown"].get("dropdownProperties") or {}).get("displayValue") or "")
    if "footnoteReference" in element:
        note = element["footnoteReference"]
        notes[str(note.get("footnoteId") or "")] = number = str(note.get("footnoteNumber") or "")
        return f"[{number}]"
    if "inlineObjectElement" in element:
        return "[a picture]"
    return "[a formula]" if "equation" in element else ""


def _table(table: Mapping[str, Any], notes: dict[str, str]) -> str:
    """One line for each row. A cell with several lines keeps them, beside each other."""
    if table.get("rows") and "tableRows" not in table:
        return "[a table is left out here]\n"
    return "".join(" | ".join(" / ".join(_content(cell.get("content"), notes).split("\n")).strip(" /") if cell else ""
                              for cell in row.get("tableCells") or ()) + "\n" for row in table.get("tableRows") or ())


__all__ = ["FIELDS", "text_of"]
