"""An automatic bundled companion follows selected prerequisites, not unrelated homes.

Explicit selection retains native advisory dependencies; a real dependency/register failure stays visible.
"""
import logging
from pathlib import Path

import pytest
import hermes_yaml as yaml

from hermes_cli.plugins import PluginManager


@pytest.fixture
def plugin_dirs(tmp_path, monkeypatch):
    home = tmp_path / "home"
    bundled = tmp_path / "bundled"
    user = home / "plugins"
    user.mkdir(parents=True)
    bundled.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_BUNDLED_PLUGINS", str(bundled))
    monkeypatch.setenv("HERMES_ENABLE_PROJECT_PLUGINS", "0")
    return home, bundled, user


def _write_plugin(base: Path, key: str, *, dependencies=(), kind="standalone", body="pass"):
    target = base / key
    target.mkdir(parents=True)
    (target / "plugin.yaml").write_text(yaml.safe_dump({
        "name": key.rsplit("/", 1)[-1], "version": "1.0.0", "kind": kind,
        "requires_plugins": [{"id": name} for name in dependencies],
    }), encoding="utf-8")
    (target / "__init__.py").write_text(f"def register(ctx):\n    {body}\n", encoding="utf-8")


def _select(home: Path, enabled=(), disabled=()):
    (home / "config.yaml").write_text(yaml.safe_dump({
        "plugins": {"enabled": list(enabled), "disabled": list(disabled)},
    }), encoding="utf-8")


@pytest.mark.parametrize("state", ["absent", "unselected", "disabled", "enabled"])
def test_automatic_companion_follows_dependency_selection(plugin_dirs, caplog, state):
    home, bundled, user = plugin_dirs
    _write_plugin(bundled, "companions/follower", kind="backend", dependencies=("base",),
                  body="registered = True")
    if state != "absent":
        _write_plugin(user, "base")
    _select(home, enabled=("base",) if state == "enabled" else (),
            disabled=("base",) if state == "disabled" else ())
    manager = PluginManager()
    with caplog.at_level(logging.WARNING, logger="hermes_cli.plugins"):
        manager.discover_and_load()
    assert manager._plugins["companions/follower"].enabled is (state == "enabled")
    assert not [record for record in caplog.records if record.name == "hermes_cli.plugins"
                and record.levelno >= logging.WARNING]


def test_late_install_and_enable_activate_the_companion_and_disable_retires_it(plugin_dirs):
    home, bundled, user = plugin_dirs
    _write_plugin(bundled, "companions/follower", kind="backend", dependencies=("base",))
    _select(home)
    manager = PluginManager()
    manager.discover_and_load()
    assert not manager._plugins["companions/follower"].enabled
    _write_plugin(user, "base")
    _select(home, enabled=("base",))
    manager.discover_and_load(force=True)
    assert manager._plugins["base"].enabled
    assert manager._plugins["companions/follower"].enabled
    _select(home, disabled=("base",))
    manager.discover_and_load(force=True)
    assert not manager._plugins["base"].enabled
    assert not manager._plugins["companions/follower"].enabled


def test_every_prerequisite_is_needed_even_when_another_one_is_enabled(plugin_dirs):
    home, bundled, user = plugin_dirs
    _write_plugin(bundled, "companions/follower", kind="backend", dependencies=("first", "second"))
    _write_plugin(user, "first")
    _write_plugin(user, "second")
    _select(home, enabled=("first",), disabled=("second",))
    manager = PluginManager()
    manager.discover_and_load()
    assert manager._plugins["first"].enabled
    assert not manager._plugins["companions/follower"].enabled


def test_transitive_automatic_companions_follow_the_root_dependency(plugin_dirs):
    home, bundled, user = plugin_dirs
    _write_plugin(bundled, "companions/follower", kind="backend", dependencies=("middle",))
    _write_plugin(bundled, "companions/middle", kind="backend", dependencies=("base",))
    _select(home)
    manager = PluginManager()
    manager.discover_and_load()
    assert not manager._plugins["companions/middle"].enabled
    assert not manager._plugins["companions/follower"].enabled
    _write_plugin(user, "base")
    _select(home, enabled=("base",))
    manager.discover_and_load(force=True)
    assert manager._plugins["companions/middle"].enabled
    assert manager._plugins["companions/follower"].enabled


def test_explicit_companion_keeps_advisory_missing_dependency_diagnostics(plugin_dirs, caplog):
    home, bundled, _user = plugin_dirs
    _write_plugin(bundled, "companions/follower", kind="backend", dependencies=("missing",))
    _select(home, enabled=("companions/follower",))
    manager = PluginManager()
    with caplog.at_level(logging.WARNING, logger="hermes_cli.plugins"):
        manager.discover_and_load()
    assert manager._plugins["companions/follower"].enabled
    assert "requires plugin 'missing'" in caplog.text
    assert "loading anyway" in caplog.text


def test_selected_dependency_register_failures_are_not_hidden(plugin_dirs, caplog):
    home, bundled, user = plugin_dirs
    _write_plugin(user, "base", body="raise RuntimeError('base register failed')")
    _write_plugin(bundled, "companions/follower", kind="backend", dependencies=("base",),
                  body="assert ctx.has_plugin('base'), 'required dependency unavailable'")
    _select(home, enabled=("base",))
    manager = PluginManager()
    with caplog.at_level(logging.WARNING, logger="hermes_cli.plugins"):
        manager.discover_and_load()
    assert not manager._plugins["base"].enabled
    assert not manager._plugins["companions/follower"].enabled
    base_error = manager._plugins["base"].error
    companion_error = manager._plugins["companions/follower"].error
    assert base_error is not None and "base register failed" in base_error
    assert companion_error is not None and "required dependency unavailable" in companion_error
    assert "Failed to load plugin" in caplog.text
