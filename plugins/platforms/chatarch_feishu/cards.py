"""Registered card actions and SSH grant interactive cards for the official Feishu adapter."""
from __future__ import annotations

import asyncio
import itertools
import json
import logging
from agent.memory_provider import spawn_context_thread
from types import SimpleNamespace
from typing import Any, Optional

from gateway.cards.actions import CardActionContext, CardActionResponse, get_card_action_registry
from gateway.cards.renderers.feishu import render_feishu_card
from gateway.platforms.base import SendResult

logger = logging.getLogger(__name__)


def _card_button(label: str, btn_type: str, value: dict[str, Any]) -> dict[str, Any]:
    return {"tag": "button", "text": {"tag": "plain_text", "content": label}, "type": btn_type, "value": value}


class FeishuCardActionsMixin:
    """Layer ChatArch generic card callbacks and SSH grant cards over the official Feishu adapter."""

    def _ssh_grant_store(self) -> dict[int, dict[str, str]]:
        store = getattr(self, "_ssh_grant_state", None)
        if store is None:
            store = {}
            self._ssh_grant_state = store
        return store

    def _next_ssh_grant_id(self) -> int:
        counter = getattr(self, "_ssh_grant_counter", None)
        if counter is None:
            counter = itertools.count(1)
            self._ssh_grant_counter = counter
        return next(counter)

    async def send_ssh_grant_approval(
        self,
        chat_id: str,
        session_key: str,
        alias: str,
        reason: str = "",
        cwd: str | None = None,
        metadata: Optional[dict[str, Any]] = None,
    ) -> SendResult:
        """Send an interactive card asking for model-initiated backend authorization."""
        if not getattr(self, "_client", None):
            return SendResult(success=False, error="Not connected")
        try:
            grant_id = self._next_ssh_grant_id()
            body_lines = [f"**Backend:** `{alias}`"]
            if cwd:
                body_lines.append(f"**Remote cwd:** `{cwd}`")
            if reason:
                body_lines.append(f"**Reason:** {reason}")
            body_lines.append("\nChoose how much backend switching access to grant for this Thread.")
            actions = [
                _card_button("✅ Allow Current", "primary", {"hermes_ssh_grant_action": "allow_current", "ssh_grant_id": grant_id}),
                _card_button("✅ Allow All", "default", {"hermes_ssh_grant_action": "allow_all", "ssh_grant_id": grant_id}),
                _card_button("❌ Deny", "danger", {"hermes_ssh_grant_action": "deny", "ssh_grant_id": grant_id}),
            ]
            card = {
                "config": {"wide_screen_mode": True},
                "header": {"title": {"content": "🔐 Backend Authorization Required", "tag": "plain_text"}, "template": "orange"},
                "elements": [{"tag": "markdown", "content": "\n".join(body_lines)}, {"tag": "action", "actions": actions}],
            }
            response = await self._feishu_send_with_retry(
                chat_id=chat_id, msg_type="interactive", payload=json.dumps(card, ensure_ascii=False),
                reply_to=None, metadata=metadata,
            )
            result = self._finalize_send_result(response, "send_ssh_grant_approval failed")
            if result.success:
                self._ssh_grant_store()[grant_id] = {
                    "session_key": session_key, "message_id": result.message_id or "",
                    "chat_id": chat_id, "alias": alias,
                }
            return result
        except Exception:
            logger.warning("[Feishu] send_ssh_grant_approval failed", exc_info=True)
            return SendResult(success=False, error="send_ssh_grant_approval failed")

    @staticmethod
    def _build_resolved_ssh_grant_card(*, choice: str, user_name: str, alias: str = "") -> dict[str, Any]:
        denied = choice == "deny"
        if choice == "allow_all":
            label, detail = "SSH access allowed for all targets", "all targets"
        elif choice == "allow_current":
            label = "SSH access allowed"
            detail = f"target `{alias}`" if alias else "the requested target"
        else:
            label = "SSH access denied"
            detail = f"target `{alias}`" if alias else "the requested target"
        icon = "❌" if denied else "✅"
        return {
            "config": {"wide_screen_mode": True},
            "header": {"title": {"content": f"{icon} {label}", "tag": "plain_text"}, "template": "red" if denied else "green"},
            "elements": [{"tag": "markdown", "content": f"{icon} **{label}** for {detail} by {user_name}"}],
        }

    def _is_card_operator_allowed(self, *, open_id: str, user_id: str, union_id: str, chat_id: str, chat_type: str = "") -> bool:
        """Authorize a card click using the official adapter authz rules (fail-closed)."""
        if not (open_id or user_id or union_id):
            return False
        legacy_check = getattr(self, "_is_interactive_operator_authorized", None)
        if callable(legacy_check):
            return bool(legacy_check(SimpleNamespace(open_id=open_id, user_id=user_id, union_id=union_id), chat_id, chat_type=chat_type))
        admins = set(getattr(self, "_admins", ()) or ())
        allowed_users = set(getattr(self, "_allowed_group_users", ()) or ())
        allowed_ids = admins | allowed_users
        operator_ids = {open_id.strip(), user_id.strip(), union_id.strip()} - {""}
        if allowed_ids:
            return "*" in allowed_ids or bool(operator_ids & allowed_ids)
        principal = user_id.strip() or open_id.strip()
        is_sender_auth = getattr(self, "_is_sender_authorized", None)
        if not callable(is_sender_auth):
            return False
        effective_type = chat_type or "group"
        chat_ref = chat_id or None
        for candidate in dict.fromkeys(x for x in (principal, union_id.strip(), open_id.strip()) if x):
            if is_sender_auth(candidate, effective_type, chat_ref):
                return True
        return False

    def _on_card_action_trigger(self, data: Any) -> Any:
        """Intercept SSH grant and registered generic card actions; delegate all others to upstream."""
        loop = getattr(self, "_loop", None)
        loop_ok = getattr(self, "_loop_accepts_callbacks", None)
        if callable(loop_ok) and not loop_ok(loop):
            return self._card_response()
        event = getattr(data, "event", None)
        action_value = getattr(getattr(event, "action", None), "value", {}) or {}
        if isinstance(action_value, dict):
            if action_value.get("hermes_ssh_grant_action"):
                return self._handle_ssh_grant_card_action(event=event, action_value=action_value, loop=loop)
            generic_action = action_value.get("action")
            if generic_action and (
                str(generic_action) == "open_link"
                or str(action_value.get("terminal") or "").strip().lower() in {"false", "0", "no"}
            ):
                return self._card_response()
            if generic_action and get_card_action_registry().get(str(generic_action)):
                return self._handle_registered_card_action(
                    event=event, action_value=action_value, action=str(generic_action), loop=loop,
                )
        return super()._on_card_action_trigger(data)

    def _handle_ssh_grant_card_action(self, *, event: Any, action_value: dict[str, Any], loop: Any) -> Any:
        grant_id = action_value.get("ssh_grant_id")
        if grant_id is None:
            return self._card_response()
        state = self._ssh_grant_store().get(grant_id)
        if not state:
            return self._card_response()
        choice = str(action_value.get("hermes_ssh_grant_action") or "deny").strip().lower()
        if choice not in {"allow_current", "allow_all", "deny"}:
            choice = "deny"
        operator = getattr(event, "operator", None)
        open_id = str(getattr(operator, "open_id", "") or "")
        user_id = str(getattr(operator, "user_id", "") or "")
        union_id = str(getattr(operator, "union_id", "") or "")
        callback_chat_id = str(getattr(getattr(event, "context", None), "open_chat_id", "") or "")
        expected_chat_id = str(state.get("chat_id", "") or "")
        parts = str(state.get("session_key", "")).split(":", 4)
        chat_type = parts[3] if len(parts) >= 4 and parts[2] == "feishu" else "group"
        if not self._is_card_operator_allowed(
            open_id=open_id, user_id=user_id, union_id=union_id,
            chat_id=expected_chat_id or callback_chat_id, chat_type=chat_type,
        ):
            logger.warning("[Feishu] Unauthorized SSH grant click rejected")
            return self._card_response()
        if callback_chat_id and expected_chat_id and callback_chat_id != expected_chat_id:
            logger.warning("[Feishu] SSH grant callback chat mismatch rejected")
            return self._card_response()
        get_name = getattr(self, "_get_cached_sender_name", None)
        user_name = (get_name(open_id) if callable(get_name) else None) or open_id
        if not self._submit_on_loop(
            loop,
            self._resolve_ssh_grant(
                grant_id=grant_id, choice=choice, user_name=user_name,
                open_id=open_id, user_id=user_id, union_id=union_id, chat_id=callback_chat_id,
            ),
        ):
            return self._card_response()
        return self._card_response(self._build_resolved_ssh_grant_card(
            choice=choice, user_name=user_name, alias=state.get("alias", ""),
        ))

    async def _resolve_ssh_grant(
        self, *, grant_id: Any, choice: str, user_name: str,
        open_id: str = "", user_id: str = "", union_id: str = "", chat_id: str = "",
    ) -> None:
        store = self._ssh_grant_store()
        state = store.get(grant_id)
        if not state:
            return
        expected_chat_id = str(state.get("chat_id", "") or "")
        parts = str(state.get("session_key", "")).split(":", 4)
        chat_type = parts[3] if len(parts) >= 4 and parts[2] == "feishu" else "group"
        if not self._is_card_operator_allowed(
            open_id=open_id, user_id=user_id, union_id=union_id,
            chat_id=expected_chat_id or chat_id, chat_type=chat_type,
        ):
            return
        if chat_id and expected_chat_id and chat_id != expected_chat_id:
            return
        state = store.pop(grant_id, None)
        if not state:
            return
        try:
            from tools.ssh_mode_tool import resolve_gateway_ssh_grant
            resolve_gateway_ssh_grant(state["session_key"], choice)
        except Exception:
            logger.warning("[Feishu] Failed to resolve SSH grant", exc_info=True)

    def _handle_registered_card_action(
        self, *, event: Any, action_value: dict[str, Any], action: str, loop: Any,
    ) -> Any:
        registry = get_card_action_registry()
        if registry.get(action) is None:
            return self._card_response()
        operator = getattr(event, "operator", None)
        open_id = str(getattr(operator, "open_id", "") or "")
        user_id = str(getattr(operator, "user_id", "") or "")
        union_id = str(getattr(operator, "union_id", "") or "")
        context = getattr(event, "context", None)
        chat_id = str(getattr(context, "open_chat_id", "") or "")
        message_id = str(getattr(context, "open_message_id", "") or "")
        cached = (getattr(self, "_chat_info_cache", None) or {}).get(chat_id) or {}
        chat_type = str(getattr(context, "chat_type", "") or getattr(event, "chat_type", "") or cached.get("type", "") or "").strip().lower()
        if not self._is_card_operator_allowed(
            open_id=open_id, user_id=user_id, union_id=union_id, chat_id=chat_id, chat_type=chat_type or "group",
        ):
            logger.warning("[Feishu] Unauthorized generic card action click rejected")
            return self._card_response()
        session_key = action_value.get("session_key")
        payload = {str(k): v for k, v in action_value.items() if k != "action"}
        action_context = CardActionContext(
            action=action, payload=payload, user_id=open_id or user_id,
            chat_id=chat_id, message_id=message_id,
            session_key=str(session_key) if session_key is not None else None,
        )
        try:
            result = self._dispatch_card_action_sync(registry, action_context, loop)
        except Exception:
            logger.warning("[Feishu] Generic card action failed", exc_info=True)
            return self._card_response()
        if isinstance(result, CardActionResponse) and result.kind == "replace_card" and result.card is not None:
            return self._card_response(render_feishu_card(result.card, session_key=action_context.session_key))
        return self._card_response()

    @staticmethod
    def _dispatch_card_action_sync(registry: Any, action_context: CardActionContext, loop: Any) -> Any:
        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None
        if running_loop is loop or loop is None:
            result_box: dict[str, Any] = {}

            def _run() -> None:
                try:
                    result_box["result"] = asyncio.run(registry.dispatch(action_context))
                except Exception as exc:  # health: allow BLE001 -- re-raised on caller thread
                    result_box["error"] = exc

            worker = spawn_context_thread(_run, name="chatarch-feishu-card-action", daemon=True)
            worker.start()
            worker.join(timeout=5)
            if worker.is_alive():
                raise TimeoutError(f"Generic card action {action_context.action} timed out")
            if "error" in result_box:
                raise result_box["error"]
            return result_box.get("result")
        return asyncio.run_coroutine_threadsafe(registry.dispatch(action_context), loop).result(timeout=5)
