"""
Static guard: every command sent must have a registered reply handler.

``_RingConnection`` builds ``self._queues`` from the keys of ``self._handlers``,
so every command byte a caller sends through ``_command(...)`` (or reads back
through ``self._queues[...]``) must be a key in the ``_handlers`` dict literal,
or that call raises ``KeyError`` the moment it awaits a queue that does not
exist. This catches the bug class behind a production ``KeyError: 44``.

The check is static ``ast`` analysis of ``api.py`` because that module imports
Home Assistant and bleak and so cannot be imported into a pure unit test.
"""

from __future__ import annotations

import ast
from pathlib import Path

# api.py imports HA/bleak at load time, so it is parsed as text here rather than
# imported. The repo root is two levels up from this tests/ module.
_API_PATH = (
    Path(__file__).resolve().parents[1] / "custom_components" / "colmi_ring" / "api.py"
)


def _attr_name(node: ast.expr) -> str | None:
    """Dotted source text for ``module.CONST`` expressions; else ``None``.

    Only dotted attributes count as named command constants. The generic
    dispatch paths subscript with a local ``cmd`` variable, keyed by whatever is
    already registered, so they are not candidates for this check.
    """
    if isinstance(node, ast.Attribute):
        return ast.unparse(node)
    return None


def _find_handlers_keys(tree: ast.Module) -> set[str]:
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
    """``(command_constant, line)`` for every ``_command``/``_queues`` use."""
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


def _parse() -> ast.Module:
    source = _API_PATH.read_text(encoding="utf-8")
    return ast.parse(source, filename=str(_API_PATH))


def test_every_command_use_has_a_handler() -> None:
    tree = _parse()
    handlers = _find_handlers_keys(tree)
    assert handlers, f"no non-empty _handlers dict found in {_API_PATH}"

    used = _find_used_commands(tree)
    assert used, f"no _command/_queues uses found in {_API_PATH}"

    missing = sorted(
        {(name, line) for name, line in used if name not in handlers},
        key=lambda item: item[1],
    )
    details = "\n".join(
        f"  api.py:{line}: {name} used via _command/_queues but not in _handlers"
        for name, line in missing
    )
    assert not missing, (
        "command constants sent without a registered reply handler (would raise "
        f"KeyError awaiting a queue that does not exist):\n{details}"
    )


def test_no_stale_handlers() -> None:
    """Every registered command should actually be sent somewhere (no dead code)."""
    tree = _parse()
    handlers = _find_handlers_keys(tree)
    used = {name for name, _line in _find_used_commands(tree)}

    unused = sorted(handlers - used)
    details = "\n".join(
        f"  registered in _handlers but never sent via _command/_queues: {name}"
        for name in unused
    )
    assert not unused, f"stale command handlers in {_API_PATH.name}:\n{details}"
