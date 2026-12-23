"""
Shared bootstrap for the pytest suite.

The integration package imports ``homeassistant`` (and ``bleak_retry_connector``)
at load time, but the dev environment used to run these tests deliberately does
not install Home Assistant -- the offline checks exercise pure codecs, the
gesture/angle detectors, and the YCBT link layer, none of which need the real
HA runtime. ``conftest`` centralizes the three bootstrap tricks that used to be
copy-pasted into each ``scripts/_*_check.py``:

1. Put ``custom_components/colmi_ring`` on ``sys.path`` so the pure codecs import
   as ``colmi_codec.*``.
2. Register ``custom_components`` / ``custom_components.colmi_ring`` as namespace
   packages (without executing the HA-importing ``__init__``) so the detector
   modules import as ``custom_components.colmi_ring.*``.
3. Install a meta-path finder that answers any ``homeassistant.*`` /
   ``bleak_retry_connector.*`` import with auto-magic dummies, plus the handful
   of real stand-ins (a ``Store`` and a zoneinfo-backed ``homeassistant.util.dt``)
   the modules actually depend on.

This runs before test collection, so test modules can import the integration
directly at module level.
"""

from __future__ import annotations

import importlib.abc
import importlib.machinery
import sys
import types
from pathlib import Path
from zoneinfo import ZoneInfo

REPO_ROOT = Path(__file__).resolve().parents[1]
PKG_DIR = REPO_ROOT / "custom_components" / "colmi_ring"

# 1. Pure codecs import as ``colmi_codec.*``.
if str(PKG_DIR) not in sys.path:
    sys.path.insert(0, str(PKG_DIR))


# 2. ``custom_components.colmi_ring.*`` without running the HA __init__.
def _bootstrap_namespace(name: str, path: Path) -> None:
    if name in sys.modules:
        return
    module = types.ModuleType(name)
    module.__path__ = [str(path)]  # type: ignore[attr-defined]
    sys.modules[name] = module


_bootstrap_namespace("custom_components", REPO_ROOT / "custom_components")
_bootstrap_namespace("custom_components.colmi_ring", PKG_DIR)


# 3. Auto-dummy finder for the HA import surface.
class _AutoMeta(type):
    """Metaclass so dummy classes tolerate any attribute access / subclassing."""

    def __getattr__(cls, name):
        if name.startswith("_"):
            raise AttributeError(name)
        return _make(name)


def _make(name):
    return _AutoMeta(
        name,
        (),
        {
            "__init__": lambda self, *a, **k: None,
            "__getattr__": lambda self, n: None,
        },
    )


class _StubLoader(importlib.abc.Loader):
    def create_module(self, spec):
        mod = types.ModuleType(spec.name)
        mod.__path__ = []  # a package, so submodules resolve through the finder
        mod.__getattr__ = lambda name: _make(name)
        return mod

    def exec_module(self, module):
        return None


# ``probatio`` replaced ``voluptuous`` in HA 2026.12's schema APIs; stub it
# only when the real package is absent (offline dev env), never over a real
# install in CI.
try:
    import probatio as _probatio_real  # noqa: F401
except ImportError:
    _STUBBED_TOP_LEVELS = ("homeassistant", "bleak_retry_connector", "probatio")
else:
    _STUBBED_TOP_LEVELS = ("homeassistant", "bleak_retry_connector")


class _StubFinder(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname.split(".", 1)[0] not in _STUBBED_TOP_LEVELS:
            return None
        return importlib.machinery.ModuleSpec(fullname, _StubLoader())


if not any(isinstance(f, _StubFinder) for f in sys.meta_path):
    sys.meta_path.insert(0, _StubFinder())


class Store:
    """Minimal stand-in for ``homeassistant.helpers.storage.Store``."""

    def __init__(self, hass, version, key, **kwargs):
        self.hass = hass
        self.version = version
        self.key = key

    async def async_load(self):
        return None

    async def async_save(self, data):
        return None


_storage_mod = types.ModuleType("homeassistant.helpers.storage")
_storage_mod.Store = Store
sys.modules["homeassistant.helpers.storage"] = _storage_mod

# Real string constants for the button event standard, so tests can assert on
# the exact event types and attribute names Home Assistant 2026.12 defines
# (the auto-dummy stubs would hand back dummy objects instead of the strings
# the standard names).
_event_mod = types.ModuleType("homeassistant.components.event")


class _ButtonEventTypeStub:
    """Stand-in for HA's ``ButtonEventType`` StrEnum."""

    PRESS_START = "press_start"
    PRESS_END = "press_end"
    LONG_PRESS_START = "long_press_start"
    LONG_PRESS_END = "long_press_end"
    SINGLE_PRESS = "single_press"
    MULTI_PRESS = "multi_press"
    MULTI_PRESS_ONGOING = "multi_press_ongoing"
    MULTI_PRESS_END = "multi_press_end"


class _EventDeviceClassStub:
    """Stand-in for HA's ``EventDeviceClass`` StrEnum."""

    BUTTON = "button"


_event_mod.ButtonEventType = _ButtonEventTypeStub
_event_mod.EventDeviceClass = _EventDeviceClassStub
_event_mod.ATTR_PRESS_COUNT = "press_count"
_event_mod.ATTR_MULTI_PRESS_COUNT = "multi_press_count"
sys.modules["homeassistant.components.event"] = _event_mod


# A real ``homeassistant.helpers.issue_registry`` stand-in that records the
# issues raised and deleted, so the legacy-trigger scan can be unit-tested
# without the HA runtime. The auto-dummy would swallow the calls and leave
# nothing to assert on.
class _IssueSeverityStub:
    WARNING = "warning"
    ERROR = "error"


class IssueRegistryRecorder:
    """Records async_create_issue / async_delete_issue calls for assertions."""

    def __init__(self) -> None:
        self.created: list[dict] = []
        self.deleted: list[tuple] = []

    def reset(self) -> None:
        self.created.clear()
        self.deleted.clear()

    def async_create_issue(self, hass, domain, issue_id, **kwargs):
        self.created.append({"domain": domain, "issue_id": issue_id, **kwargs})

    def async_delete_issue(self, hass, domain, issue_id):
        self.deleted.append((domain, issue_id))


_issue_recorder = IssueRegistryRecorder()
_issue_mod = types.ModuleType("homeassistant.helpers.issue_registry")
_issue_mod.async_create_issue = _issue_recorder.async_create_issue
_issue_mod.async_delete_issue = _issue_recorder.async_delete_issue
_issue_mod.IssueSeverity = _IssueSeverityStub
_issue_mod.async_get = lambda hass: None
# Expose the recorder so tests can reset and assert on the recorded calls.
_issue_mod._recorder = _issue_recorder
sys.modules["homeassistant.helpers.issue_registry"] = _issue_mod

# Register ``homeassistant.helpers`` as a real package carrying the recorder so
# ``from homeassistant.helpers import issue_registry as ir`` binds the stub.
_ha_helpers = types.ModuleType("homeassistant.helpers")
_ha_helpers.__path__ = []
_ha_helpers.issue_registry = _issue_mod
sys.modules.setdefault("homeassistant.helpers", _ha_helpers)

# Zoneinfo-backed ``homeassistant.util.dt`` so DST math under test is genuine.
# DEFAULT_TIME_ZONE is a ZoneInfo, as in real HA, making fold resolution real.
_dt_mod = types.ModuleType("homeassistant.util.dt")
_dt_mod.DEFAULT_TIME_ZONE = ZoneInfo("America/Los_Angeles")
_dt_mod.get_time_zone = lambda name: ZoneInfo(name)


def _set_default_time_zone(zone):
    _dt_mod.DEFAULT_TIME_ZONE = zone


_dt_mod.set_default_time_zone = _set_default_time_zone

# Register the parents as real (empty) packages carrying the real dt child, so
# ``from homeassistant.util import dt`` binds the shim rather than an auto-dummy.
_ha_root = types.ModuleType("homeassistant")
_ha_root.__path__ = []
sys.modules.setdefault("homeassistant", _ha_root)
_ha_util = types.ModuleType("homeassistant.util")
_ha_util.__path__ = []
_ha_util.dt = _dt_mod
sys.modules["homeassistant.util"] = _ha_util
sys.modules["homeassistant.util.dt"] = _dt_mod


# A real ``homeassistant.core`` carrying a pass-through ``callback`` decorator.
# The auto-dummy would turn ``@callback`` into a non-callable instance (the
# decorator is a class, so ``callback(func)`` builds one); the real decorator
# is a marker that returns the function unchanged, so a pass-through is
# behaviourally correct and lets @callback-decorated methods be unit-tested.
def _callback(func):
    return func


_ha_core = types.ModuleType("homeassistant.core")
_ha_core.callback = _callback
_ha_core.HomeAssistant = _make("HomeAssistant")
sys.modules["homeassistant.core"] = _ha_core
_ha_root.core = _ha_core
