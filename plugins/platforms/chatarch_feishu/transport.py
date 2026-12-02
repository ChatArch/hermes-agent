"""Native cards and topic-preserving transport for the official Feishu adapter."""
from __future__ import annotations

import contextvars
import json
import logging
from typing import Any

from gateway.platforms.base import SendResult

logger = logging.getLogger(__name__)
# Task-local: concurrent sends on one adapter must not borrow each other's route.
_upload_route: contextvars.ContextVar[tuple[object, str, str] | None] = contextvars.ContextVar(
    "chatarch_feishu_upload_route", default=None,
)


class FeishuTransportMixin:
    """Keep the installed dependency's implementation except at owned behavior seams."""

    def prefers_fresh_final_streaming(self, content, metadata=None) -> bool:
        """Use the native consumer's send-then-delete path, not an edit above later progress."""
        return True

    def _finalize_send_result(self, response: Any, default_message: str) -> SendResult:
        result = super()._finalize_send_result(response, default_message)
        if result.success:
            result.thread_id = (self._extract_response_field(response, "thread_id")
                                or self._extract_response_field(response, "root_id"))
        return result

    async def _send_raw_message(self, *, chat_id, msg_type, payload, reply_to, metadata):
        thread_id = str((metadata or {}).get("thread_id") or "")
        route = _upload_route.get()
        if route is not None and route[0] is self and (chat_id, thread_id) != route[1:]:
            raise ValueError("Feishu topic media cannot fall back to another delivery route")
        anchor = reply_to or ((metadata or {}).get("reply_to_message_id") if thread_id else None)
        if thread_id and not anchor:
            anchor = await self._fetch_last_message_in_thread(thread_id)
            if not anchor:
                raise ValueError("Feishu thread delivery requires a reply anchor")
        return await super()._send_raw_message(
            chat_id=chat_id, msg_type=msg_type, payload=payload, reply_to=anchor, metadata=metadata,
        )

    async def _send_uploaded_file_message(self, *, chat_id, metadata=None, **kwargs):
        thread_id = str((metadata or {}).get("thread_id") or "")
        token = _upload_route.set((self, chat_id, thread_id) if thread_id else None)
        try:
            return await super()._send_uploaded_file_message(chat_id=chat_id, metadata=metadata, **kwargs)
        finally:
            _upload_route.reset(token)

    async def send_card(self, chat_id, card, *, reply_to=None, metadata=None) -> SendResult:
        """Send a native interactive payload through the dependency's retry path."""
        if not self._client:
            return SendResult(success=False, error="Not connected")
        try:
            response = await self._feishu_send_with_retry(
                chat_id=chat_id, msg_type="interactive", payload=json.dumps(card, ensure_ascii=False),
                reply_to=reply_to, metadata=metadata,
            )
            return self._finalize_send_result(response, "card send failed")
        except Exception:
            logger.warning("Feishu native card delivery failed", exc_info=True)
            return SendResult(success=False, error="Feishu native card delivery failed")

    async def create_thread(self, chat_id, content, *, reply_to, metadata=None) -> SendResult:
        """Create a topic via the source reply, retaining its returned stable identity."""
        if not self._client:
            return SendResult(success=False, error="Not connected")
        if not reply_to:
            return SendResult(success=False, error="Feishu thread creation requires a source message id")
        formatted = self.format_message(content)
        chunks = self.truncate_message(formatted, self.MAX_MESSAGE_LENGTH)
        seed = chunks[0] if isinstance(chunks, list) and chunks else formatted
        msg_type, payload = self._build_outbound_payload(seed)
        try:
            response = await self._feishu_send_with_retry(
                chat_id=chat_id, msg_type=msg_type, payload=payload, reply_to=reply_to,
                metadata={**(metadata or {}), "thread_id": "__create__"},
            )
            result = self._finalize_send_result(response, "thread creation failed")
            if result.success and not result.thread_id:
                result.thread_id = result.message_id
            return result
        except Exception:
            logger.warning("Feishu topic creation failed", exc_info=True)
            return SendResult(success=False, error="Feishu topic creation failed")
