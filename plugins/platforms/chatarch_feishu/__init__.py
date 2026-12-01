"""First-party behavior layered over the separately installed Feishu plugin."""
from __future__ import annotations

from dataclasses import fields

from .cards import FeishuCardActionsMixin
from .transport import FeishuTransportMixin


def extended_adapter(base: type) -> type:
    """Extend the dependency without replacing its SDK, settings or auth machinery."""
    if not isinstance(base, type):
        raise RuntimeError("Feishu dependency must expose an adapter class")
    if issubclass(base, FeishuTransportMixin):
        return base
    required = ("_send_raw_message", "_send_uploaded_file_message", "_finalize_send_result",
                "_feishu_send_with_retry", "_extract_response_field", "_fetch_last_message_in_thread")
    if any(not callable(getattr(base, name, None)) for name in required):
        raise RuntimeError("Feishu adapter lacks a required transport capability")

    class ChatArchFeishuAdapter(FeishuCardActionsMixin, FeishuTransportMixin, base):
        pass

    return ChatArchFeishuAdapter


def register(ctx) -> None:
    """Use normal scoped platform registration so unload restores the prior entry."""
    from gateway.platform_registry import platform_registry

    entry = platform_registry.get("feishu")
    if entry is None:
        raise RuntimeError("Feishu plugin must be loaded before its ChatArch extension")
    values = {field.name: getattr(entry, field.name) for field in fields(entry)
              if field.init and field.name not in {"source", "plugin_name"}}
    values["adapter_factory"] = extended_adapter(entry.adapter_factory)
    ctx.register_platform(**values)
