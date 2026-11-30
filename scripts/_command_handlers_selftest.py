#!/usr/bin/env python3
"""
Self-test for the command-handler registry in api.py (no BLE, no Home Assistant).

``_RingConnection`` builds ``self._queues`` from the keys of ``self._handlers``,
so every command byte a caller sends through ``_command(...)`` (or reads back
through ``self._queues[...]``) must be registered as a key in the ``_handlers``
dict literal, or that call raises ``KeyError`` the moment it awaits its reply.

A feature that forgot to register its command slipped through review and crashed
the poll loop in production. This test catches that class of bug statically, so
it runs even though api.py imports Home Assistant and bleak and therefore cannot
be imported into a plain script. Run: ``python
scripts/_command_handlers_selftest.py``.
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
_API_PATH = _ROOT / "custom_components" / "colmi_ring" / "api.py"


def _attr_name(node: ast.expr) -> str | None:
    """Return the dotted source text for ``module.CONST`` style expressions.

    Only dotted attribute expressions count as named command constants here.
    The generic dispatch paths subscript with a local ``cmd`` variable, which is
    keyed by whatever was already registered and so is intentionally not a
    candidate for this check.
    """
    if isinstance(node, ast.Attribute):
        return ast.unparse(node)
    return None


def _find_handlers_keys(tree: ast.Module) -> set[str]:
    """Collect the command-constant keys of the ``self._handlers = {...}`` dict.

    The empty ``self._handlers = {}`` teardown is ignored; we want the one
    literal that actually registers parsers.
    """
    keys: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign):
            continue
        target = next(
            (
                t
                for t in node.targets
                if isinstance(t, ast.Attribute) and t.attr == "_handlers"
            ),
            None,
        )
        if target is None or not isinstance(node.value, ast.Dict):
            continue
        for key in node.value.keys:
            if key is None:
                continue
            name = _attr_name(key)
            if name is not None:
                keys.add(name)
    return keys


def _find_used_commands(tree: ast.Module) -> list[tuple[str, int]]:
    """Collect ``(command_constant, line)`` for every concrete command site.

    Two shapes are treated as concrete command uses:

    * ``self._command(packet, <module.CMD>)`` -- the second positional argument.
    * ``self._queues[<module.CMD>]`` -- the subscript slice.
    """
    used: list[tuple[str, int]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if node.func.attr == "_command" and len(node.args) >= 2:
                name = _attr_name(node.args[1])
                if name is not None:
                    used.append((name, node.lineno))
            continue
        if isinstance(node, ast.Subscript) and isinstance(node.value, ast.Attribute):
            if node.value.attr == "_queues":
                name = _attr_name(node.slice)
                if name is not None:
                    used.append((name, node.lineno))
    return used


def check_uses_covered_by_handlers() -> None:
    """Every concrete command constant must be registered in ``_handlers``."""
    source = _API_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(_API_PATH))

    handlers = _find_handlers_keys(tree)
    assert handlers, f"no non-empty _handlers dict found in {_API_PATH}"

    used = _find_used_commands(tree)
    assert used, f"no _command/_queues uses found in {_API_PATH}"

    missing = sorted(
        {(name, line) for name, line in used if name not in handlers},
        key=lambda item: item[1],
    )
    if missing:
        details = "\n".join(
            f"  api.py:{line}: {name} used via _command/_queues but not in _handlers"
            for name, line in missing
        )
        msg = (
            "command constants sent without a registered reply handler "
            "(would raise KeyError awaiting a queue that does not exist):\n"
            f"{details}"
        )
        raise AssertionError(msg)


def check_handlers_keys_are_used() -> None:
    """Every registered command should actually be sent somewhere.

    Guards the mirror-image drift: a leftover handler whose command no caller
    uses. A registered-but-unused key is harmless at runtime (it just allocates
    an idle queue) but signals dead code, so this is reported as an assertion so
    we notice and remove it.
    """
    source = _API_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(_API_PATH))

    handlers = _find_handlers_keys(tree)
    used = {name for name, _line in _find_used_commands(tree)}

    unused = sorted(handlers - used)
    if unused:
        details = "\n".join(
            f"  registered in _handlers but never sent via _command/_queues: {name}"
            for name in unused
        )
        msg = f"stale command handlers in {_API_PATH.name}:\n{details}"
        raise AssertionError(msg)


def main() -> int:
    checks = (
        check_uses_covered_by_handlers,
        check_handlers_keys_are_used,
    )
    for check in checks:
        check()
        print(f"PASS {check.__name__}")
    print(f"OK: {len(checks)} checks passed against {_API_PATH.name}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
