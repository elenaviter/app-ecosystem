"""Locate the descriptor used by the services contract tests."""

import os
from pathlib import Path

import kdcube_ai_app
import pytest
import yaml


@pytest.fixture(scope="session")
def deployment_settings():
    configured = os.environ.get("KDCUBE_SERVICES_TEST_BUNDLES")
    if configured:
        settings_path = Path(configured)
    else:
        package = Path(kdcube_ai_app.__file__).resolve()
        settings_path = next(
            (parent / "deployment" / "bundles.yaml" for parent in package.parents
             if (parent / "deployment" / "bundles.yaml").is_file()),
            None,
        )
    if settings_path is None or not settings_path.is_file():
        pytest.fail("Point PYTHONPATH at the platform checkout or set KDCUBE_SERVICES_TEST_BUNDLES to its descriptor.")
    return yaml.safe_load(settings_path.read_text(encoding="utf-8"))
