"""The app's ``services`` as a package, for tests that need no entrypoint: ``hub_service("project_account_use")``."""

from __future__ import annotations

import importlib
import importlib.util
import sys
from pathlib import Path

_NAME = "connection_hub_app_services"


def hub_service(name: str):
    if _NAME not in sys.modules:
        folder = Path(__file__).resolve().parents[1] / "services"
        spec = importlib.util.spec_from_file_location(_NAME, folder / "__init__.py",
                                                      submodule_search_locations=[str(folder)])
        package = sys.modules[_NAME] = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(package)
    return importlib.import_module(f"{_NAME}.{name}")
