"""
Guard against hallucinated Home Assistant APIs.

Runs ``tests/_ha_api_surface_selfcheck.py`` in a clean child interpreter (no
conftest stub-finder) against the *installed* ``homeassistant`` /
``bleak_retry_connector`` distributions, and asserts every symbol our
integration references really exists. This is what the 2026-12
``area_registry.async_listen_area_registry_updates`` and
``device_registry.async_listen`` crashes needed: under the pytest stubs those
phantom attributes "exist", so only a check against the real package fails.

Skipped when homeassistant is not installed (the offline codec workflow).
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
PKG_DIR = REPO_ROOT / "custom_components" / "colmi_ring"
SELFCHECK = Path(__file__).resolve().parent / "_ha_api_surface_selfcheck.py"

try:
    _HA_SPEC = importlib.util.find_spec("homeassistant")
except (ImportError, ValueError):
    # conftest's stub finder pre-registers a spec-less dummy module.
    _HA_SPEC = None
if _HA_SPEC is None:
    pytest.skip("homeassistant not installed", allow_module_level=True)


def test_ha_api_surface_resolves_against_installed_homeassistant() -> None:
    result = subprocess.run(  # noqa: S603
        [sys.executable, str(SELFCHECK), str(PKG_DIR)],
        capture_output=True,
        text=True,
        timeout=600,
    )
    assert result.returncode == 0, (
        "Integration references Home Assistant symbols that do not exist:\n"
        f"{result.stdout}\n{result.stderr}"
    )
