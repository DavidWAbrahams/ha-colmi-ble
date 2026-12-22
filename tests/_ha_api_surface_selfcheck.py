#!/usr/bin/env python3
"""
Verify every ``homeassistant``/``bleak_retry_connector`` symbol our integration
touches actually exists in the installed distribution.

Why a standalone script run in its own interpreter: inside the pytest session
``conftest.py`` installs a meta-path finder that answers *any* ``homeassistant.*``
attribute with an auto-magic dummy. That is what makes the offline codec tests
possible, and it is also exactly what makes this bug class invisible: the
``area_registry.async_listen_area_registry_updates`` and
``device_registry.async_listen`` calls of 2026-12 each raised AttributeError on
every live instance while no test could fail on them, because under the stubs
both attributes "exist". Running the symbol check against the real package, in
a child interpreter with no conftest, turns each hallucinated API into a red
build instead of five dead config entries.

Usage: python tests/_ha_api_surface_selfcheck.py <package_dir>
Exit status: 0 = all references resolve, 1 = broken references (printed).
The caller (tests/test_ha_api_surface.py) skips when homeassistant is not
installed, so the offline workflow is unaffected.
"""

from __future__ import annotations

import ast
import importlib
import importlib.util
import sys
import types
from pathlib import Path

_WATCH_ROOTS = ("homeassistant", "bleak_retry_connector")

# Bound-name -> module path, for module aliases (``import x.y as z`` and
# ``from x import y as z`` where y is a submodule).
_MOD_CACHE: dict[str, object | None] = {}


def _load(module: str, errors: list[str]):
    if module not in _MOD_CACHE:
        try:
            _MOD_CACHE[module] = importlib.import_module(module)
        except Exception as exc:  # noqa: BLE001 - any import failure is the finding
            _MOD_CACHE[module] = None
            errors.append(f"cannot import {module}: {exc!r}")
    return _MOD_CACHE[module]


def _guarded_import_lines(tree: ast.Module) -> set[int]:
    """Lines of imports wrapped in ``try: ... except ImportError`` shims.

    Version-compatibility imports (a name that exists only on some HA releases,
    with a fallback) are intentional; the audit must not flag either branch.
    """
    guarded: set[int] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Try):
            continue
        if not any(
            _handler_catches_import_error(h) for h in node.handlers
        ):
            continue
        for stmt in ast.walk(node):
            if isinstance(stmt, (ast.Import, ast.ImportFrom)):
                guarded.add(stmt.lineno)
    return guarded


def _handler_catches_import_error(handler: ast.ExceptHandler) -> bool:
    exc = handler.type
    if exc is None:
        return True
    names = {exc.id} if isinstance(exc, ast.Name) else set()
    if isinstance(exc, ast.Tuple):
        names = {e.id for e in exc.elts if isinstance(e, ast.Name)}
    return any(n in ("ImportError", "ModuleNotFoundError") for n in names)


def _handle_from_import(
    path: Path, node: ast.ImportFrom, aliases: dict[str, str], errors: list[str]
) -> None:
    mod = _load(node.module, errors)
    if mod is None:
        return
    for a in node.names:
        if a.name == "*":
            continue
        # ``from pkg import member`` where member is a not-yet-imported
        # submodule: import it before flagging, and record the module
        # alias (with or without ``as``) so attribute chains off it get
        # checked too (``area_registry.EVENT_...``).
        if not hasattr(mod, a.name):
            try:
                importlib.import_module(f"{node.module}.{a.name}")
            except Exception:  # noqa: BLE001, S110
                pass
        if not hasattr(mod, a.name):
            errors.append(
                f"{path}:{node.lineno}: from {node.module} import "
                f"{a.name!r} -- {node.module}.{a.name} does not exist"
            )
        elif isinstance(getattr(mod, a.name, None), types.ModuleType) or (
            importlib.util.find_spec(f"{node.module}.{a.name}") is not None
        ):
            bound = a.asname or a.name
            aliases[bound] = f"{node.module}.{a.name}"


def _check_file(path: Path, errors: list[str]) -> None:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    guarded = _guarded_import_lines(tree)

    # name -> importable module path, for names bound to whole modules.
    aliases: dict[str, str] = {}

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                if a.name.split(".", 1)[0] not in _WATCH_ROOTS:
                    continue
                if a.asname:
                    aliases[a.asname] = a.name
                # Plain ``import homeassistant.helpers.area_registry`` binds only
                # the root; the chain walk below resolves the deeper prefix.
                aliases.setdefault(a.name.split(".")[0], a.name.split(".")[0])
        elif (
            isinstance(node, ast.ImportFrom)
            and not node.level
            and node.module
            and node.module.split(".", 1)[0] in _WATCH_ROOTS
            and node.lineno not in guarded
        ):
            _handle_from_import(path, node, aliases, errors)

    for node in ast.walk(tree):
        if not isinstance(node, ast.Attribute):
            continue
        parts: list[str] = []
        cur: ast.expr = node
        while isinstance(cur, ast.Attribute):
            parts.append(cur.attr)
            cur = cur.value
        if not isinstance(cur, ast.Name) or cur.id not in aliases:
            continue
        parts.reverse()
        if not parts or parts[0].startswith("_"):
            continue
        # Walk the chain, greedily extending the module path while the next
        # part names a submodule; the first non-module part is the attribute
        # that must exist on the module we have.
        mod_name = aliases[cur.id]
        i = 0
        while i < len(parts):
            deeper = f"{mod_name}.{parts[i]}"
            spec_ok = False
            try:
                spec_ok = importlib.util.find_spec(deeper) is not None
            except (ImportError, AttributeError, ValueError):
                spec_ok = False
            if spec_ok:
                mod_name = deeper
                i += 1
                continue
            mod = _load(mod_name, errors)
            if mod is not None and not hasattr(mod, parts[i]):
                errors.append(
                    f"{path}:{node.lineno}: {mod_name}.{parts[i]} does not exist "
                    f"(imported as {cur.id!r})"
                )
            break


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print(f"usage: {argv[0]} <package_dir>", file=sys.stderr)
        return 2
    pkg_dir = Path(argv[1])
    errors: list[str] = []
    for path in sorted(pkg_dir.rglob("*.py")):
        try:
            _check_file(path, errors)
        except SyntaxError as exc:
            errors.append(f"{path}: syntax error: {exc}")
    if errors:
        print(f"\n{len(errors)} broken HA import-surface reference(s):", file=sys.stderr)
        for e in errors:
            print(f"  {e}", file=sys.stderr)
        return 1
    print("HA import-surface self-check: all references resolve.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
