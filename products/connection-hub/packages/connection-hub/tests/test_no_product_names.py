"""Connection Hub serves every app, so its code names none.

An app's id, name, roles and reference forms belong into configuration, where the app that is meant is declared. This
test reads what the program says and does: its texts and the names it defines. Comments and docstrings don't count.

``KNOWN`` lists what stood in the code when the test was written, as occurrences per file. It can only become shorter:
a new occurrence fails, and so does a number that is higher than what is left.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

PRODUCT = Path(__file__).resolve().parents[3]
PACKAGE = "packages/connection-hub/src/connection_hub"
CARDS = f"{PACKAGE}/delegated_credentials"
APP = "apps/connection-hub@1-0"
UI = f"{APP}/ui/widgets/connections/src/features/delegatedAccess"

# An app's name in any spelling, and in texts also the role names of its agents and its reference and scope form
# (``work:...``) and the short name of its client. The coordinator of a transaction (``_card_coordinator``) is not a role.
APP_NAMES = re.compile(r"problem[ _.-]?board|project[ _.-]?board", re.I)
PRODUCT_WORDS = re.compile(APP_NAMES.pattern + r"|(?<![a-z_])coordinator(?![a-z])|\bwork:[a-z]|(?<![a-z])pb(?![a-z])", re.I)

KNOWN: dict[str, int] = {
    # Existing launch consents and the project host exchange this reference form.
    f"{APP}/services/agent_launch_consent.py": 2,
    # Existing machine Cards use these scope and grant values.
    f"{UI}/DelegatedAccessPanel.tsx": 2,
    # Saved Cards still carry the old display title.
    f"{UI}/cardLabels.ts": 1,
    # Saved project references use this form when the viewer resolves their names.
    f"{UI}/projectNames.ts": 1,
    # Existing person controls use the same project reference form.
    f"{UI}/projectPersonControl.ts": 1,
    # Existing Card preview consumers use this refusal code and these profile names.
    f"{CARDS}/cards/save_preview.py": 3,
    # In-flight Card edit intents carry this project participant name.
    f"{CARDS}/cards/candidate_custody.py": 1,
    # Older clients recognize this refusal when service discovery needs a newer client.
    f"{APP}/services/project_server_tools.py": 1,
    # Service calls expose the same refusal as discovery.
    f"{APP}/services/project_server_use.py": 1,
    # The shared Go fixture checks that a supplied software identifier survives registration.
    "packages/connection-hub-go/conformance/signin_fixtures.py": 1,
    # Existing CLI users need the command that prints the operating system's unlock message.
    "packages/connection-hub-go/caller/native.go": 2,
}


def python_occurrences(source: str) -> list[tuple[int, str]]:
    """Every text and every defined name that holds a product word, with its line. Docstrings are left out."""
    tree = ast.parse(source)
    docstrings = {
        id(node.body[0].value)
        for node in ast.walk(tree)
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
        and node.body and isinstance(node.body[0], ast.Expr) and isinstance(node.body[0].value, ast.Constant)
    }
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstrings:
            text, words = node.value, PRODUCT_WORDS
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            text, words = node.name, APP_NAMES
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            text, words = node.id, APP_NAMES
        else:
            continue
        if words.search(text):
            found.append((node.lineno, text))
    return sorted(found)


def typescript_occurrences(source: str) -> list[tuple[int, str]]:
    """Every line of code that holds a product word. Comments are left out; an address (``https://``) is not one."""
    source = re.sub(r"/\*.*?\*/", lambda comment: re.sub(r"[^\n]", " ", comment[0]), source, flags=re.S)
    lines = (re.sub(r"(^|\s)//.*", "", line) for line in source.split("\n"))
    return [(number, line.strip()) for number, line in enumerate(lines, 1) if PRODUCT_WORDS.search(line)]


GO_TEXT_OR_COMMENT = re.compile(r"""`[^`]*`|"(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*'|//[^\n]*|/\*.*?\*/""", re.S)


def go_occurrences(source: str) -> list[tuple[int, str]]:
    """The same for Go. What looks like a comment inside a text is part of the text, in backticks over several lines too."""
    kept = GO_TEXT_OR_COMMENT.sub(
        lambda found: re.sub(r"[^\n]", " ", found[0]) if found[0].startswith(("//", "/*")) else found[0], source)
    return [(number, line.strip()) for number, line in enumerate(kept.split("\n"), 1) if PRODUCT_WORDS.search(line)]


READERS = {".py": python_occurrences, ".ts": typescript_occurrences, ".tsx": typescript_occurrences, ".go": go_occurrences}


def occurrences() -> dict[str, list[tuple[int, str]]]:
    found = {}
    for path in sorted(PRODUCT.rglob("*")):
        relative = path.relative_to(PRODUCT)
        if path.suffix not in READERS or {"tests", "node_modules", "dist", "docs", "build"} & set(relative.parts):
            continue
        if path.name.startswith("test_") or ".test." in path.name or path.name.endswith("_test.go"):
            continue
        if places := READERS[path.suffix](path.read_text(encoding="utf-8")):
            found[relative.as_posix()] = places
    return found


def test_no_new_product_name_comes_into_the_code() -> None:
    too_many, too_few = [], []
    found = occurrences()
    for name in sorted(set(found) | set(KNOWN)):
        places, known = found.get(name, []), KNOWN.get(name, 0)
        if len(places) > known:
            too_many.append(f"{name}: {len(places)}, known {known}\n" + "\n".join(f"  {line}: {text[:120]}" for line, text in places))
        elif len(places) < known:
            too_few.append(f"{name}: {len(places)}, known {known}")
    assert not too_many, (
        "Connection Hub's code names an app. Take the name from the configuration, or keep the rule in the app:\n"
        + "\n".join(too_many)
    )
    assert not too_few, "Fewer names than KNOWN says, good. Lower these numbers in KNOWN:\n" + "\n".join(too_few)


def test_the_example_settings_name_no_app() -> None:
    settings = (PRODUCT / APP / "config" / "bundles.template.yaml").read_text(encoding="utf-8").split("\n")
    assert [(number, line.strip()) for number, line in enumerate(settings, 1) if APP_NAMES.search(line)] == []


@pytest.mark.parametrize("source, count", [
    ('CALLER = "problem-board@1-0"', 1),
    ('message = f"Open it in Project Board, {name}."', 1),
    ('participant(intent, "pb")', 1),
    ("def _board_drift(): ...\ndef approve_problem_board(): ...", 1),
    ('scope = "work:profile:worker"', 1),
    ('"""Project Board is the example."""\n# Problem Board\nx = "network:off"', 0),
    ('"coordinators of the transaction"\ncoordinator = getattr(host, "_card_coordinator")', 0),
    ('reason = "coordinator_authority_changed"', 1),
])
def test_python_is_read_without_its_comments(source: str, count: int) -> None:
    assert len(python_occurrences(source)) == count


@pytest.mark.parametrize("source, count", [
    ("const label = 'Project Board is restarting.';", 1),
    ("// Project Board\n/* Problem\n Board work:project: */\nconst a = 1; // Project Board", 0),
    ("const address = 'https://example.org/problem-board';", 1),
])
def test_typescript_is_read_without_its_comments(source: str, count: int) -> None:
    assert len(typescript_occurrences(source)) == count


@pytest.mark.parametrize(("source", "count"), [
    ("const a = `x // problem-board`", 1),
    ("const a = `one\n // problem-board\n/* problem-board */`", 2),
    ('const a = "x // problem-board"', 1),
    ('const a = "say \\" // problem-board"', 1),
    ("a := '\"' // problem-board", 0),
    ("a := 1 // problem-board `not a text`", 0),
    ("/* problem-board\nproblem-board */ a := 1", 0),
    ("// it's a comment\nconst a = `problem-board`", 1),
])
def test_go_is_read_without_its_comments(source: str, count: int) -> None:
    assert len(go_occurrences(source)) == count
