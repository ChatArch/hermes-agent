"""Pinned catalog plugins can still import the core names they use after module moves."""
from __future__ import annotations

import importlib
import sys

import pytest

from hermes_agent.compat.finder import Finder
from hermes_agent.compat.moves import MOVES

# (module, names) a catalog plugin imports at module top level, so without them it never registers:
# OpenViking 2.1.2 (plugin-catalog/openviking.yaml), hermes-council, Honcho 1.2.0 (plugin-catalog/honcho.yaml)
# and holographic 0.29.x (plugin-catalog/holographic.yaml).
# Every MOVES key is checked as well.
_PLUGIN_IMPORTS = {
    "agent.message_content": ("flatten_message_text", "_text_from_part"),
    "agent.skill_commands": ("extract_user_instruction_from_skill_message",),
    "hermes_state_common": ("TITLE_SOURCE_DERIVED", "TITLE_SOURCE_LLM"),
    "hermes_state_wal": ("apply_wal_with_fallback",),
}


def _plugin_import(old, monkeypatch):
    for name in [n for n in sys.modules if n == old or n.startswith(f"{old}.")]:
        monkeypatch.delitem(sys.modules, name)
    # The finder hermes_agent.compat.install() puts in a running Hermes, not the strict one tests use.
    monkeypatch.setattr(sys, "meta_path", [Finder(MOVES), *(f for f in sys.meta_path if not isinstance(f, Finder))])

    return importlib.import_module(old)


@pytest.mark.parametrize("old", sorted(MOVES.keys() | _PLUGIN_IMPORTS.keys()))
def test_old_import_paths_resolve_through_the_compat_finder(old, monkeypatch):
    module = _plugin_import(old, monkeypatch)

    if old in MOVES:
        assert module is importlib.import_module(MOVES[old])
    for name in _PLUGIN_IMPORTS.get(old, ()):
        assert hasattr(module, name), f"{old} has no {name!r}"


@pytest.mark.parametrize(("old", "current", "names"), [
    ("tools.patch_parser", "tools.builtin.files.v4a", ("parse_v4a_patch", "_OP_MARKERS", "apply_v4a_operations")),
    ("tools.fuzzy_match", "tools.builtin.files.fuzzy", ("fuzzy_find_and_replace",)),
])
def test_pinned_plugins_get_the_same_patch_helpers_as_core(old, current, names, monkeypatch):
    # Lazy imports in agent-station, clotho and corpus-open can fail without breaking plugin registration.
    module = _plugin_import(old, monkeypatch)
    core = importlib.import_module(current)
    for name in names:
        assert getattr(module, name) is getattr(core, name)


def test_the_plugin_title_constants_are_the_values_the_store_writes():
    """Honcho compares a session's stored ``title_source`` with them, so they must stay the store's values."""
    import hermes_state_common
    from persistence.sqlite._state import common as store

    assert (hermes_state_common.TITLE_SOURCE_DERIVED, hermes_state_common.TITLE_SOURCE_LLM) == (
        store.TITLE_SOURCE_DERIVED, store.TITLE_SOURCE_LLM)
