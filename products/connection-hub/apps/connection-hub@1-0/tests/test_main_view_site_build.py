"""The standalone site shell (ui/main) is copied file by file by SITE_BUILD_COMMAND.

A file the page needs but the command leaves out is served as the site's HTML
fallback, and the browser refuses it ("Expected a JavaScript-or-Wasm module
script"), so the main view never loads. These tests read the command from
entrypoint.py without importing it, and check it against what index.html and
the modules actually reference.
"""

from __future__ import annotations

import ast
import re
import shlex
from pathlib import Path

BUNDLE_ROOT = Path(__file__).resolve().parents[1]
SITE_DIR = BUNDLE_ROOT / "ui" / "main"

# Static `import ... from './x.js'`, `export ... from './x.js'`, side-effect
# `import './x.js'`, and dynamic `import('./x.js')`, relative specifiers only.
_MODULE_SPECIFIER = re.compile(
    r"""(?:\bimport\s*\(\s*|\bfrom\s+|\bimport\s+)(['"])(\.{1,2}/[^'"]+)\1"""
)
# Local src/href in the page; absolute paths, URLs and anchors are not files of the site.
_PAGE_REFERENCE = re.compile(r"""\b(?:src|href)\s*=\s*(['"])(\./[^'"]+|[^/'"#:?][^'":?#]*)\1""")


def _site_build_command() -> str:
    tree = ast.parse((BUNDLE_ROOT / "entrypoint.py").read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == "SITE_BUILD_COMMAND" for target in node.targets
        ):
            value = node.value
            assert isinstance(value, ast.Constant) and isinstance(value.value, str)
            return value.value
    raise AssertionError("SITE_BUILD_COMMAND is not assigned in entrypoint.py")


def _copied_files(command: str) -> set[str]:
    words = shlex.split(command)
    assert words[0] == "cp", f"expected a plain cp of named files, got: {command}"
    sources = [word for word in words[1:-1] if not word.startswith("-")]
    assert words[-1].startswith("<VI_BUILD_DEST_ABSOLUTE_PATH>"), words[-1]
    return {str(Path(source)) for source in sources}


def _local(reference: str, base: Path) -> str:
    return str((base / reference).resolve().relative_to(SITE_DIR.resolve()))


def _required_files() -> set[str]:
    """index.html, what it references, and every module reachable by relative import."""
    required = {"index.html"}
    page = (SITE_DIR / "index.html").read_text(encoding="utf-8")
    pending = []
    for _quote, reference in _PAGE_REFERENCE.findall(page):
        name = _local(reference, SITE_DIR)
        required.add(name)
        if name.endswith(".js"):
            pending.append(name)
    while pending:
        module = pending.pop()
        source = (SITE_DIR / module).read_text(encoding="utf-8")
        for _quote, specifier in _MODULE_SPECIFIER.findall(source):
            name = _local(specifier, (SITE_DIR / module).parent)
            if name not in required:
                required.add(name)
                pending.append(name)
    return required


def test_every_file_the_site_needs_is_copied():
    copied = _copied_files(_site_build_command())
    missing = sorted(_required_files() - copied)
    assert not missing, f"SITE_BUILD_COMMAND does not copy {missing}; the browser would get HTML for them"


def test_every_copied_file_exists():
    missing = sorted(name for name in _copied_files(_site_build_command()) if not (SITE_DIR / name).is_file())
    assert not missing, f"SITE_BUILD_COMMAND copies files that are not in ui/main: {missing}"


def test_site_js_imports_are_found_by_the_scan():
    # Guards the scan itself: site.js imports site-routing.js today, so a regex that
    # stopped matching would make the first test pass vacuously.
    assert "site-routing.js" in _required_files()
