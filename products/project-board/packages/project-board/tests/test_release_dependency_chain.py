from __future__ import annotations

import ast
import tomllib
from pathlib import Path

import yaml
from packaging.requirements import Requirement


REPOSITORY_ROOT = Path(__file__).resolve().parents[5]
PROJECT_BOARD_ROOT = REPOSITORY_ROOT / "products/project-board/packages/project-board"
CONNECTION_HUB_PRODUCT = REPOSITORY_ROOT / "products/connection-hub"
CONNECTION_HUB_ROOT = CONNECTION_HUB_PRODUCT / "packages/connection-hub"
CONNECTION_HUB_CLI_ROOT = CONNECTION_HUB_PRODUCT / "packages/connection-hub-cli"
# Each set package's own released version. The set is usually released at one
# version; connection-hub and app-foundation 2026.12.11.1837 were released on
# their own. `release-pb prepare` moves every one of these to the new set version.
APP_FOUNDATION_VERSION = "2026.12.11.1837"
SERVICE_FOUNDATION_VERSION = "2026.12.10.0431"
CONNECTION_HUB_VERSION = "2026.12.11.1837"
RELEASE_VERSION = "2026.12.10.0431"  # project-board's
# connection-hub-cli is released on its own (W972 C, 25 Oct): a CLI release
# sets CLI_RELEASE_VERSION; `release-pb prepare` moves only the set's versions.
CLI_RELEASE_VERSION = "2026.10.25.0200"
KDCUBE_CLI_VERSION = "2026.10.25.0130"


def _metadata(root: Path) -> dict:
    return tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))["project"]


def _requirements(metadata: dict) -> dict[str, Requirement]:
    parsed = (Requirement(value) for value in metadata["dependencies"])
    return {requirement.name: requirement for requirement in parsed}


def _module_version(path: Path) -> str:
    module = ast.parse(path.read_text(encoding="utf-8"))
    for statement in module.body:
        if not isinstance(statement, (ast.Assign, ast.AnnAssign)):
            continue
        targets = statement.targets if isinstance(statement, ast.Assign) else [statement.target]
        if any(isinstance(target, ast.Name) and target.id == "__version__" for target in targets):
            value = statement.value
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                return value.value
    raise AssertionError(f"No literal __version__ in {path}")


def _key(version: str) -> tuple[int, ...]:
    return tuple(map(int, version.split(".")))


def _floor(requirement: Requirement) -> str:
    floors = [spec.version for spec in requirement.specifier if spec.operator == ">="]
    assert len(floors) == 1, requirement
    assert str(requirement.specifier) == f"<2027,>={floors[0]}", requirement
    return floors[0]


def _resolves(requirement: Requirement, version: str) -> None:
    """A first-party floor is met by this snapshot's own package: never above it."""

    assert _key(_floor(requirement)) <= _key(version), (requirement, version)


def test_published_route_has_one_resolvable_version_chain() -> None:
    versions = {
        "app-foundation": APP_FOUNDATION_VERSION,
        "service-foundation": SERVICE_FOUNDATION_VERSION,
        "connection-hub": CONNECTION_HUB_VERSION,
    }
    project_board = _metadata(PROJECT_BOARD_ROOT)
    connection_hub = _metadata(CONNECTION_HUB_ROOT)
    connection_hub_cli = _metadata(CONNECTION_HUB_CLI_ROOT)
    product_release = yaml.safe_load(
        (CONNECTION_HUB_PRODUCT / "release.yaml").read_text(encoding="utf-8")
    )
    project_board_release = yaml.safe_load(
        (PROJECT_BOARD_ROOT / "release.yaml").read_text(encoding="utf-8")
    )

    assert project_board["version"] == RELEASE_VERSION
    assert connection_hub["version"] == CONNECTION_HUB_VERSION
    assert connection_hub_cli["version"] == CLI_RELEASE_VERSION
    # The Hub product record names its newest release, the package's or the CLI's.
    newest = max(CONNECTION_HUB_VERSION, CLI_RELEASE_VERSION, key=_key)
    assert product_release["product"]["ref"] == newest
    assert product_release["config"]["version"] == newest
    assert product_release["components"]["python_package"]["version"] == CONNECTION_HUB_VERSION
    assert product_release["components"]["cli_package"]["version"] == CLI_RELEASE_VERSION
    assert project_board_release["package"]["ref"] == RELEASE_VERSION
    assert project_board_release["components"]["python_package"]["version"] == RELEASE_VERSION

    project_board_requirements = _requirements(project_board)
    connection_hub_cli_requirements = _requirements(connection_hub_cli)
    # W322 Step 1: pb depends on the caller layer in connection-hub, not on the
    # command line, and so on no KDCube package.
    assert "connection-hub-cli" not in project_board_requirements
    assert project_board_requirements["connection-hub"].extras == {"client"}
    # One resolvable chain: every first-party floor is met by this snapshot.
    for name in ("app-foundation", "service-foundation", "connection-hub"):
        _resolves(project_board_requirements[name], versions[name])
    # pb moves with Connection Hub (the operator, 11 Dec 2026: "we must alwyas
    # update with connection hub if we use it"): its floors name the versions it
    # was tested with, never an older one it would float above.
    for name in ("app-foundation", "connection-hub"):
        assert _floor(project_board_requirements[name]) == versions[name], name
    for name, requirement in _requirements(connection_hub).items():
        if name in versions:
            _resolves(requirement, versions[name])
    client_requirements = {
        Requirement(value).name: Requirement(value)
        for value in connection_hub["optional-dependencies"]["client"]
    }
    _resolves(client_requirements["app-foundation"], APP_FOUNDATION_VERSION)
    client_extra = list(client_requirements)
    assert not [name for name in client_extra if name.startswith("kdcube")]
    assert "connection-hub-cli" not in client_extra
    _resolves(connection_hub_cli_requirements["connection-hub"], CONNECTION_HUB_VERSION)
    assert connection_hub_cli_requirements["connection-hub"].extras == {"client"}
    assert str(connection_hub_cli_requirements["kdcube-cli"].specifier) == (
        f"<2027,>={KDCUBE_CLI_VERSION}"
    )

    for foundation in ("app-foundation", "service-foundation"):
        root = REPOSITORY_ROOT / "packages" / foundation
        assert _metadata(root)["version"] == versions[foundation]
        record = yaml.safe_load((root / "release.yaml").read_text(encoding="utf-8"))
        assert record["package"]["ref"] == versions[foundation]
        assert record["components"]["python_package"]["version"] == versions[foundation]
        assert _module_version(
            root / "src" / foundation.replace("-", "_") / "__init__.py"
        ) == versions[foundation]

    assert _module_version(
        PROJECT_BOARD_ROOT / "src/project_board/__init__.py"
    ) == RELEASE_VERSION
    assert _module_version(
        CONNECTION_HUB_ROOT / "src/connection_hub/__init__.py"
    ) == CONNECTION_HUB_VERSION
    assert _module_version(
        CONNECTION_HUB_CLI_ROOT / "src/connection_hub_cli/__init__.py"
    ) == CLI_RELEASE_VERSION
