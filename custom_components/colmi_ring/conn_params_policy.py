"""
Per-ring override of Home Assistant's proactive BLE connection parameters.

Home Assistant's bluetooth stack (habluetooth) stages *aggressive*
connection-parameter presets for every local-adapter connect: FAST
(7.5 ms interval) immediately before dialing, and MEDIUM (8.75-11.25 ms,
latency 0, 800 ms supervision timeout) immediately after the link comes
up. Most devices negotiate them happily. Some ring firmwares (reported
for R08/R10 units, issue #70) drop the GATT link outright when the
controller demands that update, and the drop lands exactly in the window
``bleak`` uses for service discovery: the user sees "failed to discover
services, device disconnected" from ``establish_connection()`` -
reproducibly, because the preset is re-staged on every attempt.

The presets have no configuration knob anywhere (neither HA, BlueZ, nor
the driver exposes one), and the only public API - the client's
``set_connection_params`` - needs a *live* link, which is precisely what
this failure never provides. The only lever left in integrations is the
habluetooth-internal staging hook, so this module guards one narrow
monkey-patch with four rules:

1. **Address-scoped, not time-scoped.** HA's event loop interleaves every
   integration's connects, so a "patch around our call" would also
   apply to other integrations' devices. Instead the patched function
   consults a registry keyed by the ring's MAC on *every call*: a
   registered address gets the relaxed parameters, every other address
   falls through to the untouched original. Other integrations and other
   rings are unaffected no matter how long the patch stays installed.
2. **Replace, never merely skip.** A staged entry lives in the kernel
   per-address until the adapter is reset, so "skip the staging call"
   leaves whatever the previous attempt staged (FAST, from before lenient
   mode existed) in force. For a registered address we stage relaxed
   values through the same bluez management command, which overwrites
   that entry; the ring then dials against parameters in the range the
   vendor apps and ESPHome proxies use by default.
3. **Fail open.** If a habluetooth upgrade moves or re-signs the
   internal hook, or the staging call is unavailable, we log once and
   keep the stock behavior - a user with lenient mode enabled sees the
   old failure again, never a crash and never an unrequested behavior
   change for anyone else.
4. **Visible.** Every override is logged at WARNING (once per ring and
   preset, per HA run), so a field log always shows when this module
   changed the stack's behavior.

Multiple rings coexist naturally: each entry registers (and
un-registers, via ``entry.async_on_unload``) its own MAC in one shared
registry, and the single installed patch reads it per call - there is
never a second patch to overwrite the first.
"""

from __future__ import annotations

import inspect
import logging
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable

_LOGGER = logging.getLogger(__name__)

# Upper-case MAC addresses whose owner turned lenient mode on. Mutated
# only from the event loop (entry setup/unload), read from the patched
# function on the same loop, so a plain set needs no lock.
_LENIENT: set[str] = set()

# (address, preset) pairs already complained about, so a ring that
# reconnects every few minutes logs its skip once per preset instead of
# once per connect.
_warned: set[tuple[str, str]] = set()

# The patch is process-global and idempotent: installed at most once,
# ever. ``_patch_active`` records whether that attempt succeeded.
_installed = False
_patch_active = False


# Relaxed connection parameters staged for lenient rings, in the units the
# bluez management API wants (interval in 1.25 ms steps, timeout in 10 ms
# steps): 30-50 ms interval, latency 4, 5 s supervision timeout. Chosen to
# match the link the working setups end up on - the raw BleakClient path
# and the ESPHome-proxy path both settle in the 30-50 ms range, and the
# vendor Android apps never request a priority update at all - while
# staying well inside what a passive central may accept per Bluetooth Core
# (timeout > (1 + latency) * interval * 2).
_RELAXED_MIN_INTERVAL = 0x0018  # 30 ms
_RELAXED_MAX_INTERVAL = 0x0028  # 50 ms
_RELAXED_LATENCY = 4
_RELAXED_TIMEOUT = 500  # 5 s


def _stage_relaxed(scanner: object, device: object) -> bool:
    """
    Stage the relaxed parameters for ``device`` in the kernel; True if sent.

    Goes through the same bluez management socket habluetooth uses, whose
    LOAD_CONN_PARAM command replaces the per-address staged entry, so
    this overwrites - rather than merely abstains to - whatever a previous
    attempt (e.g. habluetooth's FAST preset) staged. Returns False,
    without raising, when the pieces are missing: a remote (proxy) scanner
    has no ``adapter_idx`` and was never preset-staged anyway, and an
    older habluetooth without the explicit-parameters command cannot be
    driven from here. Both cases leave the caller to plain skip behavior.

    Module-level so tests can substitute a recorder for the I/O.
    """
    adapter_idx = getattr(scanner, "adapter_idx", None)
    if adapter_idx is None:
        return False
    from habluetooth.central_manager import (  # noqa: PLC0415 - guarded optional dep
        get_manager,
    )
    from habluetooth.wrappers import (  # noqa: PLC0415 - guarded optional dep
        _get_device_address_type,
    )

    mgmt_ctl = get_manager().get_bluez_mgmt_ctl()
    stage = getattr(mgmt_ctl, "load_conn_params_explicit", None)
    if stage is None:
        return False
    return bool(
        stage(
            adapter_idx,
            str(getattr(device, "address", "")),
            _get_device_address_type(device),
            _RELAXED_MIN_INTERVAL,
            _RELAXED_MAX_INTERVAL,
            _RELAXED_LATENCY,
            _RELAXED_TIMEOUT,
        ),
    )


def normalize_address(address: str) -> str:
    """Normalise an address for registry keys (habluetooth uses upper MACs)."""
    return address.upper()


def is_lenient(address: str) -> bool:
    """True when ``address`` registered for lenient mode right now."""
    return normalize_address(address) in _LENIENT


def make_gated(orig: Callable) -> Callable:
    """
    Build the patched ``_load_conn_params`` around the original.

    For a registered address the preset is replaced by staging the
    relaxed parameters (module-level ``_stage_relaxed``, overridable in
    tests); for every other address all arguments are forwarded to
    ``orig`` unchanged. Kept separate from :func:`install` so the gating
    logic is testable without habluetooth importable.
    """

    # Signature mirrors habluetooth's _load_conn_params exactly: it is
    # called positionally by the wrapper, so no keyword-only reshaping.
    def _gated(  # noqa: PLR0913, PLR0917 - mirrors the patched method
        self: object,
        scanner: object,
        device: object,
        params: object,
        debug_logging: bool,
        description: str,
    ) -> None:
        address = str(getattr(device, "address", ""))
        if is_lenient(address):
            try:
                staged = _stage_relaxed(scanner, device)
            except Exception:  # fail open: never break BLE for anyone
                staged = False
                key = (normalize_address(address), "stage-error")
                if key not in _warned:
                    _warned.add(key)
                    _LOGGER.warning(
                        "Colmi ring %s: could not stage relaxed connection"
                        " parameters (lenient mode degrades to skipping the"
                        " preset %s, which an earlier attempt may have left"
                        " staged in the kernel until the adapter resets)",
                        address,
                        params,
                        exc_info=True,
                    )
            key = (normalize_address(address), str(params))
            if key not in _warned:
                _warned.add(key)
                _LOGGER.warning(
                    "Colmi ring %s: %s habluetooth connection preset %s with"
                    " relaxed parameters 30-50 ms/latency 4/5 s (lenient"
                    " connection mode is on for this ring); if the ring"
                    " connects now, this radio needed that - see issue #70",
                    address,
                    "replaced" if staged else "skipped (staging unavailable)",
                    params,
                )
            return None
        return orig(self, scanner, device, params, debug_logging, description)

    return _gated


def install() -> bool:
    """
    Install the address-gated patch; return whether it is active.

    Idempotent and fail-open: a missing or re-signed habluetooth hook
    logs one warning and leaves the class untouched (``False``), so
    lenient mode degrades to "does nothing" rather than breaking BLE for
    the whole instance.
    """
    global _installed, _patch_active  # noqa: PLW0603 - module-level patch state
    if _installed:
        return _patch_active
    _installed = True
    try:
        from habluetooth.wrappers import (  # noqa: PLC0415 - guarded optional dep
            HaBleakClientWrapper,
        )
    except ImportError:
        _LOGGER.warning(
            "habluetooth's HaBleakClientWrapper is not importable; lenient"
            " connection mode will not take effect on this install"
        )
        return False
    orig = getattr(HaBleakClientWrapper, "_load_conn_params", None)
    if orig is None:  # pragma: no cover - defensive, new habluetooth layout
        _LOGGER.warning(
            "habluetooth no longer defines _load_conn_params; lenient"
            " connection mode is disabled for this habluetooth version"
        )
        return False
    try:
        params_seen = list(inspect.signature(orig).parameters)
    except (TypeError, ValueError):  # pragma: no cover - exotic callables
        params_seen = []
    expected = ["self", "scanner", "device", "params", "debug_logging", "description"]
    if params_seen != expected:
        _LOGGER.warning(
            "habluetooth's _load_conn_params signature changed (%s); lenient"
            " connection mode is disabled for this habluetooth version",
            params_seen,
        )
        return False
    HaBleakClientWrapper._load_conn_params = make_gated(orig)  # noqa: SLF001
    _patch_active = True
    _LOGGER.debug("habluetooth connection-parameter patch installed")
    return True


def register_lenient(address: str) -> Callable[[], None]:
    """
    Give ``address`` relaxed connection parameters; return un-register.

    Safe to call for several rings: the registry is per-address and the
    patch is installed once and shared. The returned callback removes
    exactly this address's state, so config-entry reload cycles cannot
    leak entries into the registry.
    """
    key = normalize_address(address)
    _LENIENT.add(key)
    if not install():
        _LOGGER.warning(
            "Lenient connection mode enabled for %s but the habluetooth patch"
            " is inactive; the setting has no effect until that is fixed",
            address,
        )

    def _unregister() -> None:
        _LENIENT.discard(key)
        for warned in {k for k in _warned if k[0] == key}:
            _warned.discard(warned)

    return _unregister
