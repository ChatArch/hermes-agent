"""Tests for ChatArch Feishu card replies, registered card callbacks, and SSH grant buttons."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from gateway.cards import Actions, Button, Card, CardHeader, Markdown, Note
from gateway.cards.actions import CardActionContext, CardActionResponse, register_card_action
from gateway.cards.renderers.feishu import render_feishu_card
from gateway.platforms.base import BasePlatformAdapter, CardReply, SendResult
from plugins.platforms.chatarch_feishu import extended_adapter


class _FakeBaseFeishuAdapter:
    name = "feishu"
    platform = SimpleNamespace(value="feishu")

    def __init__(self) -> None:
        self._client = object()
        self._loop = None
        self._admins = {"ou_admin"}
        self._allowed_group_users = set()
        self._chat_info_cache = {"oc_chat": {"type": "group"}}
        self.sent: list[dict] = []
        self.delegated: list[object] = []

    async def _send_raw_message(self, **kwargs):
        return SimpleNamespace(code=0, msg="ok", data=SimpleNamespace(message_id="om_1"), success=lambda: True)

    async def _send_uploaded_file_message(self, **kwargs):
        return SendResult(success=True, message_id="om_file")

    async def _feishu_send_with_retry(self, **kwargs):
        self.sent.append(kwargs)
        return SimpleNamespace(code=0, msg="ok", data=SimpleNamespace(message_id="om_card", thread_id="omt_1"), success=lambda: True)

    def _finalize_send_result(self, response, default_message):
        return SendResult(success=True, message_id=response.data.message_id)

    def _extract_response_field(self, response, field):
        return getattr(getattr(response, "data", None), field, None)

    async def _fetch_last_message_in_thread(self, thread_id):
        return "om_anchor"

    @staticmethod
    def _loop_accepts_callbacks(loop):
        return loop is not None

    def _submit_on_loop(self, loop, coro):
        loop.create_task(coro)
        return True

    @staticmethod
    def _card_response(card_data=None):
        return {"card": card_data}

    def _get_cached_sender_name(self, open_id):
        return f"User({open_id})"

    def _on_card_action_trigger(self, data):
        self.delegated.append(data)
        return {"delegated": True}


def test_render_feishu_card_and_send_card_reply_fallback():
    card = Card(
        header=CardHeader(title="授权请求", color="blue"),
        elements=[
            Markdown("请确认授权"),
            Actions(buttons=[Button(text="授权", style="primary", action="auth.authorize", payload={"flow_id": "f1"})], layout="equal"),
            Note("note"),
        ],
    )
    rendered = render_feishu_card(card, session_key="sess-1")
    assert rendered["header"]["template"] == "blue"
    assert rendered["elements"][1]["columns"][0]["elements"][0]["value"] == {
        "action": "auth.authorize", "session_key": "sess-1", "flow_id": "f1",
    }

    ExtAdapter = extended_adapter(_FakeBaseFeishuAdapter)
    adapter = ExtAdapter()

    async def _run():
        res = await BasePlatformAdapter.send_card_reply(
            adapter, "oc_chat", CardReply(card=card, fallback_text="fallback", session_key="sess-1"),
            metadata={"thread_id": "omt_1", "reply_to_message_id": "om_root"},
        )
        return res

    res = asyncio.run(_run())
    assert res.success is True
    assert res.message_id == "om_card"
    assert adapter.sent[0]["msg_type"] == "interactive"
    assert json.loads(adapter.sent[0]["payload"])["header"]["title"]["content"] == "授权请求"


def test_registered_card_action_callback_authorizes_and_replaces_card():
    ExtAdapter = extended_adapter(_FakeBaseFeishuAdapter)
    adapter = ExtAdapter()
    seen: list[CardActionContext] = []

    async def _handler(ctx: CardActionContext) -> CardActionResponse:
        seen.append(ctx)
        return CardActionResponse.replace_card(Card(header=CardHeader(title="Done", color="green"), elements=[Markdown("ok")]))

    register_card_action("chatarch.test_action", _handler)

    def _event(open_id: str, value: dict):
        return SimpleNamespace(
            event=SimpleNamespace(
                operator=SimpleNamespace(open_id=open_id, user_id="", union_id=""),
                context=SimpleNamespace(open_chat_id="oc_chat", open_message_id="om_1", chat_type="group"),
                action=SimpleNamespace(value=value),
            )
        )

    async def _run():
        adapter._loop = asyncio.get_running_loop()
        denied = adapter._on_card_action_trigger(_event("ou_stranger", {"action": "chatarch.test_action", "session_key": "s1"}))
        assert denied == {"card": None}
        assert seen == []

        allowed = adapter._on_card_action_trigger(_event("ou_admin", {"action": "chatarch.test_action", "session_key": "s1", "k": "v"}))
        assert allowed["card"]["header"]["title"]["content"] == "Done"
        assert len(seen) == 1
        assert seen[0].payload == {"session_key": "s1", "k": "v"}

        delegated = adapter._on_card_action_trigger(_event("ou_admin", {"hermes_action": "approve_once", "approval_id": 1}))
        assert delegated == {"delegated": True}
        assert len(adapter.delegated) == 1

    asyncio.run(_run())


def test_ssh_grant_card_send_and_callback_resolution(monkeypatch):
    ExtAdapter = extended_adapter(_FakeBaseFeishuAdapter)
    adapter = ExtAdapter()
    resolved_calls: list[tuple[str, str]] = []

    import sys
    from types import ModuleType

    fake_ssh_mod = ModuleType("tools.ssh_mode_tool")
    fake_ssh_mod.resolve_gateway_ssh_grant = lambda sk, ch: resolved_calls.append((sk, ch))
    monkeypatch.setitem(sys.modules, "tools.ssh_mode_tool", fake_ssh_mod)

    async def _run():
        adapter._loop = asyncio.get_running_loop()
        sent = await adapter.send_ssh_grant_approval(
            "oc_chat", "agent:main:feishu:group:oc_chat", "prod-box", reason="inspect logs", cwd="/srv/app",
        )
        assert sent.success is True
        grant_id = next(iter(adapter._ssh_grant_state))

        def _click(open_id: str, chat_id: str, choice: str):
            return SimpleNamespace(
                event=SimpleNamespace(
                    operator=SimpleNamespace(open_id=open_id, user_id="", union_id=""),
                    context=SimpleNamespace(open_chat_id=chat_id, open_message_id="om_card"),
                    action=SimpleNamespace(value={"hermes_ssh_grant_action": choice, "ssh_grant_id": grant_id}),
                )
            )

        # Wrong chat rejected
        bad_chat = adapter._on_card_action_trigger(_click("ou_admin", "oc_other", "allow_current"))
        assert bad_chat == {"card": None}
        # Unauthorized operator rejected
        bad_user = adapter._on_card_action_trigger(_click("ou_stranger", "oc_chat", "allow_current"))
        assert bad_user == {"card": None}
        # Authorized operator succeeds
        ok = adapter._on_card_action_trigger(_click("ou_admin", "oc_chat", "allow_current"))
        assert ok["card"]["header"]["template"] == "green"
        await asyncio.sleep(0)
        assert resolved_calls == [("agent:main:feishu:group:oc_chat", "allow_current")]

    asyncio.run(_run())
