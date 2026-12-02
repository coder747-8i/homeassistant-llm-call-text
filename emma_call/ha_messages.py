"""Messages from Home Assistant: an automation fires an event, the bot posts it in your chat.

In a Home Assistant automation or script:

    - event: emma_call_message
      event_data:
        message: "Good morning! You have one task today: change the air filter."
        # to: "@you:example.org"   optional, must be in allowed_users (default: the first one)
        # call: true               optional: Emma CALLS you and says it; if you don't pick up
        #                          within call.ring_timeout_s, she texts it instead

The bot keeps a websocket open to Home Assistant (outbound only, so nothing needs to reach the
bot) and reconnects by itself if Home Assistant restarts.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Awaitable, Callable

import aiohttp

from .config import HomeAssistantConfig

log = logging.getLogger(__name__)

Deliver = Callable[[dict], Awaitable[None]]


def websocket_url(base_url: str) -> str:
    """'https://ha.example.org/' -> 'wss://ha.example.org/api/websocket'."""
    url = base_url.rstrip("/")
    if url.startswith("https://"):
        url = "wss://" + url[len("https://"):]
    elif url.startswith("http://"):
        url = "ws://" + url[len("http://"):]
    return url + "/api/websocket"


class HomeAssistantMessages:
    def __init__(self, cfg: HomeAssistantConfig, http: aiohttp.ClientSession, deliver: Deliver) -> None:
        self.cfg = cfg
        self.http = http
        self.deliver = deliver

    async def run(self) -> None:
        delay = 5.0
        while True:
            try:
                await self._listen()
                delay = 5.0  # connection was fine and closed; reconnect quickly
            except asyncio.CancelledError:
                raise
            except PermissionError as err:
                log.error("Home Assistant messages are off: %s", err)
                return
            except Exception as err:
                log.warning("lost the Home Assistant message connection (%s); retrying in %.0f s", err, delay)
            await asyncio.sleep(delay)
            delay = min(delay * 2, 300.0)

    async def _listen(self) -> None:
        async with self.http.ws_connect(websocket_url(self.cfg.url), heartbeat=30, max_msg_size=0) as ws:
            await ws.receive_json()  # auth_required
            await ws.send_json({"type": "auth", "access_token": self.cfg.token})
            auth = await ws.receive_json()
            if auth.get("type") != "auth_ok":
                raise PermissionError("Home Assistant refused the token")
            await ws.send_json({"id": 1, "type": "subscribe_events", "event_type": self.cfg.message_event})
            sub = await ws.receive_json()
            if not sub.get("success"):
                raise PermissionError(
                    f"can't listen for '{self.cfg.message_event}' events ({sub.get('error', {}).get('message')}); "
                    "the token must belong to a Home Assistant administrator"
                )
            log.info("listening for messages from Home Assistant (event '%s')", self.cfg.message_event)
            async for msg in ws:
                if msg.type != aiohttp.WSMsgType.TEXT:
                    if msg.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                        break
                    continue
                data = msg.json()
                if data.get("type") == "event":
                    event_data = data.get("event", {}).get("data") or {}
                    try:
                        await self.deliver(event_data)
                    except Exception as err:  # one bad message must not drop the connection
                        log.warning("could not deliver a Home Assistant message: %s", err)
