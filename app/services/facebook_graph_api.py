from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import httpx


META_GRAPH_API_VERSION = "v21.0"


@dataclass(frozen=True)
class MessengerIncomingEvent:
    sender_id: str
    recipient_id: str
    text: str
    mid: str = ""


def extract_messenger_events(payload: dict[str, Any]) -> list[MessengerIncomingEvent]:
    """Parse Meta Messenger webhook payload into normalized text message events."""
    events: list[MessengerIncomingEvent] = []
    if payload.get("object") != "page":
        return events

    for entry in payload.get("entry", []):
        for messaging in entry.get("messaging", []):
            sender_id = str(messaging.get("sender", {}).get("id", "")).strip()
            recipient_id = str(messaging.get("recipient", {}).get("id", "")).strip()
            message = messaging.get("message", {})
            # Ignore echo messages sent by the page itself
            if message.get("is_echo"):
                continue
            text = str(message.get("text", "")).strip()
            mid = str(message.get("mid", "")).strip()
            if sender_id and text:
                events.append(
                    MessengerIncomingEvent(
                        sender_id=sender_id,
                        recipient_id=recipient_id,
                        text=text,
                        mid=mid,
                    )
                )
    return events


async def send_page_message(page_access_token: str, recipient_id: str, text: str) -> bool:
    """Send a reply via the official Meta Messenger Send API (zero checkpoint risk)."""
    if not page_access_token or not recipient_id or not text:
        return False

    url = f"https://graph.facebook.com/{META_GRAPH_API_VERSION}/me/messages"
    params = {"access_token": page_access_token}
    payload = {
        "recipient": {"id": recipient_id},
        "messaging_type": "RESPONSE",
        "message": {"text": text},
    }
    async with httpx.AsyncClient(timeout=20.0) as client:
        resp = await client.post(url, params=params, json=payload)
        resp.raise_for_status()
        return True
