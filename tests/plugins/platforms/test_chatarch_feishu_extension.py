"""ChatArch transport behavior through the plugin registry and adapter boundary.

The dependency double implements the pinned Feishu 2.x adapter's called surface;
separate integration evidence exercises the same extension against the real pin.
"""
from __future__ import annotations

import asyncio
import importlib
import json
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from gateway import platform_registry as registry_module
from gateway.platform_registry import PlatformEntry, platform_registry
from hermes_constants import get_hermes_home
from gateway.platforms.base import SendResult
from hermes_cli.plugins import PluginContext, PluginManager
from hermes_cli.plugins_manifest import PluginManifest


class FeishuDependency:
    MAX_MESSAGE_LENGTH = 8000

    def __init__(self, config=None):
        self._client = object()
        self.sent = []
        self.latest = "anchor-live"
        self.response = SimpleNamespace(message_id="sent", thread_id="topic", root_id=None)

    async def _fetch_last_message_in_thread(self, thread_id):
        return self.latest

    def format_message(self, value):
        return value

    def truncate_message(self, value, limit):
        return [value]

    def _build_outbound_payload(self, value):
        return "text", json.dumps({"text": value})

    def _response_succeeded(self, response):
        return True

    def _extract_response_field(self, response, field):
        return getattr(response, field, None)

    def _finalize_send_result(self, response, default_message):
        return SendResult(success=True, message_id=response.message_id, raw_response=response)

    async def _send_raw_message(self, **kwargs):
        self.sent.append(kwargs)
        return self.response

    async def _feishu_send_with_retry(self, **kwargs):
        return await self._send_raw_message(**kwargs)

    async def send(self, chat_id, content, reply_to=None, metadata=None):
        response = await self._feishu_send_with_retry(
            chat_id=chat_id, msg_type="text", payload=content, reply_to=reply_to, metadata=metadata,
        )
        return self._finalize_send_result(response, "send failed")

    async def _send_uploaded_file_message(self, *, chat_id, reply_to, metadata=None, **kwargs):
        # Feishu 2.x's last audio retry loses the topic. The extension must stop it
        # before the underlying sender, not report success for a parent-chat send.
        try:
            response = await self._feishu_send_with_retry(
                chat_id=chat_id, msg_type="audio", payload="audio", reply_to=None, metadata=None,
            )
        except ValueError as exc:
            return SendResult(success=False, error=str(exc))
        return self._finalize_send_result(response, "audio failed")


def _extension():
    try:
        return importlib.import_module("plugins.platforms.chatarch_feishu")
    except ModuleNotFoundError as exc:
        if exc.name in {"plugins.platforms.chatarch_feishu", "plugins.platforms"}:
            pytest.fail("ChatArch's Feishu behavior must extend the loaded platform plugin")
        raise


def _adapter():
    return _extension().extended_adapter(FeishuDependency)()


def test_registration_preserves_the_official_entry_and_reuses_its_factory(monkeypatch):
    from gateway import platform_registry as registry_module
    registry = type(platform_registry)()
    monkeypatch.setattr(registry_module, "platform_registry", registry)
    manager = PluginManager()
    check = lambda: True
    entry = PlatformEntry(
        name="feishu", label="Feishu / Lark", adapter_factory=FeishuDependency, check_fn=check,
        required_env=["FEISHU_APP_ID", "FEISHU_APP_SECRET"], source="plugin",
        cron_deliver_env_var="FEISHU_HOME_CHANNEL", thread_reply_anchor=True,
    )
    registry.register(entry, scope=manager.scope_key)
    manifest = PluginManifest(name="chatarch-feishu", version="0.1.0", source="bundled", kind="platform")
    context = PluginContext(manifest, manager)
    _extension().register(context)
    registered = registry.get("feishu")
    adapter = registered.adapter_factory(None)
    assert isinstance(adapter, FeishuDependency)
    assert registered.check_fn is check
    assert registered.required_env == entry.required_env
    assert registered.cron_deliver_env_var == "FEISHU_HOME_CHANNEL"
    assert registered.thread_reply_anchor is True
    assert callable(getattr(adapter, "send_card", None))
    assert entry.adapter_factory is FeishuDependency


def test_missing_dependency_is_not_replaced_with_a_legacy_adapter(monkeypatch):
    from gateway import platform_registry as registry_module
    monkeypatch.setattr(registry_module, "platform_registry", type(platform_registry)())
    manager = PluginManager()
    context = PluginContext(PluginManifest(name="chatarch-feishu", source="bundled", kind="platform"), manager)
    with pytest.raises(RuntimeError, match="Feishu"):
        _extension().register(context)


@pytest.mark.parametrize("final_text", ["A complete answer", "A complete answer with the final conclusion"])
def test_stream_completion_is_a_fresh_bottom_reply_and_deletes_its_preview(final_text):
    from gateway.stream_consumer import GatewayStreamConsumer, StreamConsumerConfig

    async def exercise():
        adapter = _adapter()
        visible = asyncio.Event()
        operations = []
        original_send = adapter.send

        async def send(chat_id, content, reply_to=None, metadata=None):
            result = await original_send(chat_id, content, reply_to=reply_to, metadata=metadata)
            result.message_id = f"message-{len(adapter.sent)}"
            operations.append(("send", result.message_id, content))
            visible.set()
            return result

        async def delete(chat_id, message_id):
            operations.append(("delete", message_id))
            return True

        adapter.send = send
        adapter.delete_message = delete
        adapter.edit_message = AsyncMock(return_value=SendResult(success=True, message_id="message-1"))
        consumer = GatewayStreamConsumer(
            adapter, "chat", metadata={"thread_id": "topic", "reply_to_message_id": "anchor"},
            config=StreamConsumerConfig(edit_interval=0, buffer_threshold=1, cursor=""),
        )
        consumer.on_delta("A complete answer")
        task = asyncio.create_task(consumer.run())
        try:
            await asyncio.wait_for(visible.wait(), timeout=5)
        finally:
            consumer.finish(final_text)
            await asyncio.wait_for(task, timeout=5)
        assert operations == [
            ("send", "message-1", "A complete answer"),
            ("send", "message-2", final_text),
            ("delete", "message-1"),
        ]
        adapter.edit_message.assert_not_called()
        assert all(row["metadata"]["thread_id"] == "topic" for row in adapter.sent)
        assert all(row["reply_to"] == "anchor" for row in adapter.sent)
        assert consumer.delivered_final_matches(final_text)

    asyncio.run(exercise())


def test_failed_fresh_final_keeps_the_preview_and_uses_native_edit_fallback():
    from gateway.stream_consumer import GatewayStreamConsumer, StreamConsumerConfig

    async def exercise():
        adapter = _adapter()
        visible = asyncio.Event()
        operations = []
        original_send = adapter.send

        async def send(chat_id, content, reply_to=None, metadata=None):
            operations.append(("send", content))
            if len(operations) > 1:
                return SendResult(success=False, error="fixture send refused")
            result = await original_send(chat_id, content, reply_to=reply_to, metadata=metadata)
            visible.set()
            return result

        async def edit(**kwargs):
            operations.append(("edit", kwargs["content"]))
            return SendResult(success=True, message_id="sent")

        adapter.send = send
        adapter.edit_message = edit
        adapter.delete_message = AsyncMock(return_value=True)
        consumer = GatewayStreamConsumer(
            adapter, "chat", metadata={"thread_id": "topic", "reply_to_message_id": "anchor"},
            config=StreamConsumerConfig(edit_interval=0, buffer_threshold=1, cursor=""),
        )
        consumer.on_delta("Preview answer")
        task = asyncio.create_task(consumer.run())
        try:
            await asyncio.wait_for(visible.wait(), timeout=5)
        finally:
            consumer.finish("Complete answer")
            await asyncio.wait_for(task, timeout=5)
        assert operations == [("send", "Preview answer"), ("send", "Complete answer"), ("edit", "Complete answer")]
        adapter.delete_message.assert_not_called()
        assert consumer.delivered_final_matches("Complete answer")

    asyncio.run(exercise())


def test_native_card_send_keeps_the_topic_and_exposes_response_identity():
    adapter = _adapter()
    result = asyncio.run(adapter.send_card("chat", {"elements": []}, metadata={"thread_id": "topic"}))
    assert result.success and result.message_id == "sent"
    assert result.thread_id == "topic"
    assert adapter.sent[0]["reply_to"] == "anchor-live"
    assert adapter.sent[0]["msg_type"] == "interactive"
    assert json.loads(adapter.sent[0]["payload"]) == {"elements": []}


@pytest.mark.parametrize("wire_thread", ["topic", None])
def test_thread_creation_uses_the_source_reply_and_retains_a_stable_lane(wire_thread):
    adapter = _adapter()
    adapter.response.thread_id = wire_thread
    result = asyncio.run(adapter.create_thread("chat", "seed", reply_to="source"))
    assert result.success
    assert result.thread_id == (wire_thread or "sent")
    assert adapter.sent[0]["reply_to"] == "source"
    assert adapter.sent[0]["metadata"]["thread_id"] == "__create__"


def test_topic_send_without_any_live_anchor_is_refused_before_transport():
    adapter = _adapter()
    adapter.latest = None
    with pytest.raises(ValueError, match="reply anchor"):
        asyncio.run(adapter.send("chat", "notice", metadata={"thread_id": "topic"}))
    assert adapter.sent == []


def test_uploaded_audio_never_retries_in_the_parent_and_leaves_no_stale_scope():
    adapter = _adapter()
    async def exercise():
        result = await adapter._send_uploaded_file_message(
            chat_id="chat", file_path="not-opened-by-test-double", reply_to=None, metadata={"thread_id": "topic"},
        )
        assert not result.success
        assert adapter.sent == []
        assert (await adapter.send("chat", "parent chat is still usable")).success

    asyncio.run(exercise())
    assert len(adapter.sent) == 1 and adapter.sent[0]["metadata"] is None


def test_explicit_reply_anchor_wins_without_a_lookup():
    adapter = _adapter()
    adapter._fetch_last_message_in_thread = AsyncMock(side_effect=AssertionError("must not look up"))
    result = asyncio.run(adapter.send("chat", "reply", reply_to="explicit", metadata={"thread_id": "topic"}))
    assert result.success and adapter.sent[0]["reply_to"] == "explicit"


@pytest.mark.parametrize(("version", "disabled", "wrapped"), [
    # Plugin dependency versions are advisory in the native manifest contract.
    ("2.0.0", False, True), ("1.9.0", False, True), ("2.0.0", True, False),
])
def test_companion_is_applied_when_the_gateway_resolves_feishu(monkeypatch, version, disabled, wrapped):
    """Discovery respects prerequisites and an explicit disable, without replacing the SDK."""
    import sys
    import types
    from gateway import platform_registry as registry_module
    from hermes_constants import get_hermes_home

    registry = type(platform_registry)()
    monkeypatch.setattr(registry_module, "platform_registry", registry)
    home = get_hermes_home()
    dependency = home / "plugins" / "feishu"
    dependency.mkdir(parents=True)
    (dependency / "plugin.yaml").write_text(f"name: feishu\nversion: {version}\nkind: platform\n")
    (dependency / "__init__.py").write_text(
        "from chatarch_feishu_test_dependency import FeishuDependency\n"
        "def register(ctx):\n"
        "    ctx.register_platform(name='feishu', label='Feishu', "
        "adapter_factory=FeishuDependency, check_fn=lambda: True)\n"
    )
    configuration = "plugins:\n  enabled: [feishu]\n"
    if disabled:
        configuration += "  disabled: [platforms/chatarch_feishu]\n"
    (home / "config.yaml").write_text(configuration)
    fixture = types.ModuleType("chatarch_feishu_test_dependency")
    fixture.FeishuDependency = FeishuDependency
    with monkeypatch.context() as scoped:
        scoped.setitem(sys.modules, fixture.__name__, fixture)
        manager = PluginManager()
        manager.discover_and_load()
        entry = registry.get("feishu")
        assert entry is not None
        adapter = entry.adapter_factory(None)
        assert isinstance(adapter, FeishuDependency)
        assert callable(getattr(adapter, "send_card", None)) is wrapped
        if wrapped:
            assert asyncio.run(adapter.send_card("chat", {"elements": []})).success


def test_missing_adapter_capabilities_fail_before_platform_replacement():
    class IncompleteAdapter:
        pass

    with pytest.raises(RuntimeError, match="Feishu"):
        _extension().extended_adapter(IncompleteAdapter)


def test_concurrent_upload_routes_do_not_leak_between_tasks():
    class WaitingDependency(FeishuDependency):
        async def _send_uploaded_file_message(self, *, chat_id, reply_to, metadata=None, **kwargs):
            thread_id = metadata["thread_id"]
            self.ready[thread_id].set()
            await self.release.wait()
            response = await self._feishu_send_with_retry(
                chat_id=chat_id, msg_type="audio", payload="audio", reply_to=None, metadata=metadata,
            )
            return self._finalize_send_result(response, "send failed")

    async def exercise():
        adapter = _extension().extended_adapter(WaitingDependency)()
        adapter.ready = {name: asyncio.Event() for name in ("topic-a", "topic-b")}
        adapter.release = asyncio.Event()
        tasks = [asyncio.create_task(adapter._send_uploaded_file_message(
            chat_id="chat", reply_to=None, metadata={"thread_id": name},
        )) for name in adapter.ready]
        try:
            await asyncio.wait_for(asyncio.gather(*(event.wait() for event in adapter.ready.values())), timeout=2)
            assert (await adapter.send("chat", "unrelated parent message")).success
        finally:
            adapter.release.set()
            results = await asyncio.gather(*tasks)
        assert all(result.success for result in results)
        assert {(row["metadata"] or {}).get("thread_id") for row in adapter.sent} == {None, "topic-a", "topic-b"}

    asyncio.run(exercise())


def test_send_result_thread_metadata_is_an_additive_public_field():
    from dataclasses import asdict
    value = SendResult(True, "message")
    assert "thread_id" in asdict(value)
    assert value.message_id == "message" and value.thread_id is None


@pytest.mark.parametrize("dependency_state", ["absent", "unselected", "disabled"])
def test_cold_unrelated_home_does_not_import_the_feishu_companion(monkeypatch, caplog, dependency_state):
    registry = type(platform_registry)()
    monkeypatch.setattr(registry_module, "platform_registry", registry)
    home = get_hermes_home()
    if dependency_state != "absent":
        dependency = home / "plugins" / "feishu"
        dependency.mkdir(parents=True)
        (dependency / "plugin.yaml").write_text("name: feishu\nversion: 2.0.1\nkind: platform\n", encoding="utf-8")
        (dependency / "__init__.py").write_text("raise AssertionError('unselected Feishu imported')\n", encoding="utf-8")
    disabled = "  disabled: [feishu]\n" if dependency_state == "disabled" else ""
    (home / "config.yaml").write_text("plugins:\n  enabled: []\n" + disabled, encoding="utf-8")
    manager = PluginManager()
    with caplog.at_level(logging.WARNING, logger="hermes_cli.plugins"):
        manager.discover_and_load()
    companion = manager._plugins["platforms/chatarch_feishu"]
    assert not companion.enabled and companion.module is None
    assert companion.error is not None and "not auto-enabled" in companion.error
    assert registry.get("feishu") is None
    assert not [record for record in caplog.records if record.name == "hermes_cli.plugins"
                and record.levelno >= logging.WARNING and "feishu" in record.getMessage().lower()]
