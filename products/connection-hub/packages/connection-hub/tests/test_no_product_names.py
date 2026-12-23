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
# (``work:...``). The coordinator of a transaction (``_card_coordinator``) is not a role.
APP_NAMES = re.compile(r"problem[ _.-]?board|project[ _.-]?board", re.I)
PRODUCT_WORDS = re.compile(APP_NAMES.pattern + r"|(?<![a-z_])coordinator(?![a-z])|\bwork:[a-z]", re.I)

KNOWN: dict[str, int] = {
    f"{APP}/entrypoint.py": 4,
    f"{APP}/services/agent_launch_consent.py": 3,
    f"{UI}/AgentLaunchConsentPage.tsx": 15,
    f"{UI}/DelegatedAccessPanel.tsx": 3,
    f"{UI}/accessCardFocus.ts": 2,
    f"{UI}/cardEditability.ts": 1,
    f"{UI}/cardLabels.ts": 3,
    f"{UI}/delegatedAccessSlice.ts": 1,
    f"{UI}/projectNames.ts": 1,
    f"{UI}/projectPersonControl.ts": 1,
    f"{PACKAGE}/card_save_codes.py": 1,
    f"{CARDS}/agent_lifecycle_plan.py": 1,
    f"{CARDS}/automation_access.py": 1,
    f"{CARDS}/card_lifecycle_plan.py": 1,
    f"{CARDS}/cards/participant_card_version.py": 1,
    f"{CARDS}/cards/save_preview.py": 11,
    f"{CARDS}/controls/project_mcp_family.py": 1,
    f"{CARDS}/legacy_binding_repair.py": 1,
    f"{CARDS}/managed_card_edit_forward.py": 4,
    f"{CARDS}/project_authorization.py": 3,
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


def occurrences() -> dict[str, list[tuple[int, str]]]:
    found = {}
    for path in sorted(PRODUCT.rglob("*")):
        relative = path.relative_to(PRODUCT)
        if path.suffix not in {".py", ".ts", ".tsx"} or {"tests", "node_modules", "dist", "docs", "build"} & set(relative.parts):
            continue
        if path.name.startswith("test_") or ".test." in path.name:
            continue
        read = python_occurrences if path.suffix == ".py" else typescript_occurrences
        if places := read(path.read_text(encoding="utf-8")):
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


@pytest.mark.parametrize("source, count", [
    ('CALLER = "problem-board@1-0"', 1),
    ('message = f"Open it in Project Board, {name}."', 1),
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
