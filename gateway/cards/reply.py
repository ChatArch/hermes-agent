"""Shared CardReply contract and delivery helper for gateway platform adapters."""

from __future__ import annotations

import inspect
import logging
from dataclasses import dataclass
from typing import Any, Optional

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class CardReply:
    """Structured slash-command reply rendered as a gateway card when possible.

    CHATARCH_LOCAL_SEAM: shared card response contract for Feishu command cards.
    Structured delivery runs before text fallback; ``fallback_text`` preserves
    plain-text behavior for platforms without card support or on card send failure.
    """

    card: Any
    fallback_text: str = ""
    session_key: Optional[str] = None


def _platform_name(platform: Any) -> str:
    value = getattr(platform, "value", platform)
    return str(value or "").strip().lower()


async def deliver_card_reply(
    adapter: Any,
    chat_id: str,
    reply: CardReply,
    *,
    reply_to: Optional[str] = None,
    metadata: Optional[dict[str, Any]] = None,
) -> Any:
    """Deliver a structured gateway card with text fallback."""
    from gateway.platforms.base import SendResult

    send_card = getattr(adapter, "send_card", None)
    if callable(send_card):
        card_payload = reply.card
        if not isinstance(card_payload, dict):
            if _platform_name(getattr(adapter, "platform", None)) == "feishu":
                from gateway.cards.renderers.feishu import render_feishu_card

                card_payload = render_feishu_card(card_payload, session_key=reply.session_key)
            else:
                card_payload = None
        if card_payload is not None:
            maybe_result = send_card(chat_id, card_payload, reply_to=reply_to, metadata=metadata)
            result = await maybe_result if inspect.isawaitable(maybe_result) else maybe_result
            if not isinstance(result, SendResult):
                return SendResult(success=False, error="Card sender returned invalid result")
            if result.success or not reply.fallback_text:
                return result
            logger.warning("[%s] Card send failed; falling back to text: %s", adapter.name, result.error)

    if reply.fallback_text:
        return await adapter._send_with_retry(
            chat_id, reply.fallback_text, reply_to=reply_to, metadata=metadata,
        )
    return SendResult(success=False, error="Platform does not support gateway cards")
