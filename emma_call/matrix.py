"""Matrix side: log in as Emma, watch her rooms for calls, publish her call membership."""

from __future__ import annotations

import asyncio
import json
import logging
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol
from urllib.parse import quote, urlparse

import aiohttp
import nio

from .config import MatrixConfig
from .rtc_events import CALL_MEMBER_EVENT_TYPE, CALL_SIGNAL_EVENT_TYPES

log = logging.getLogger(__name__)

_LEGACY_SLOT = "m.call#ROOM"


class SyncHandler(Protocol):
    async def on_call_signal(self, room_id: str, rang: bool) -> None: ...
    async def on_text(self, room_id: str, sender: str, body: str, event_id: str | None,
                      reply_to: str | None = None) -> None: ...
    async def on_encrypted(self, room_id: str, sender: str) -> None: ...
    async def on_new_room(self, room_id: str, inviter: str) -> None: ...
    async def on_stranger(self, room_id: str, inviter: str) -> None: ...


@dataclass(frozen=True)
class SfuGrant:
    url: str
    jwt: str


class MatrixError(RuntimeError):
    pass


async def create_private_room(client: nio.AsyncClient, name: str, owner: str) -> str | None:
    """Start an unencrypted direct chat with owner (calls allowed) and invite them."""
    resp = await client.room_create(
        name=name,
        topic=f"Text or call {name}, your Home Assistant assistant",
        invite=[owner],
        is_direct=True,
        # Room v11: one Element X report shows the audio-call button missing in new v12 DMs.
        room_version="11",
        preset=nio.RoomPreset.trusted_private_chat,
        # No m.room.encryption: the bot can't read encrypted rooms.
        # trusted_private_chat gives the invited owner the same power as the bot.
        power_level_override={
            "events": {
                CALL_MEMBER_EVENT_TYPE: 0,
                "org.matrix.msc3401.call": 0,
                "m.call.member": 0,
            },
        },
    )
    if isinstance(resp, nio.RoomCreateError):
        log.error("could not create a room: %s", resp.message)
        return None
    return resp.room_id


async def mark_direct(http: aiohttp.ClientSession, client: nio.AsyncClient, user_id: str,
                      room_id: str, verify_ssl: bool = True) -> None:
    """Record room_id as the bot's direct chat with user_id (m.direct account data)."""
    url = f"{client.homeserver}/_matrix/client/v3/user/{quote(client.user_id)}/account_data/m.direct"
    headers = {"Authorization": f"Bearer {client.access_token}"}
    try:
        async with http.get(url, headers=headers, ssl=verify_ssl) as r:
            direct = await r.json() if r.status == 200 else {}
        rooms = direct.setdefault(user_id, [])
        if room_id not in rooms:
            rooms.append(room_id)
        async with http.put(url, headers=headers, json=direct, ssl=verify_ssl) as r:
            if r.status != 200:
                log.warning("could not mark %s as a direct chat: HTTP %s", room_id, r.status)
    except aiohttp.ClientError as err:
        log.warning("could not mark %s as a direct chat: %s", room_id, err)


class Matrix:
    def __init__(self, cfg: MatrixConfig, state_dir: str, http: aiohttp.ClientSession) -> None:
        self.cfg = cfg
        self.http = http
        self.state_file = Path(state_dir) / "session.json"
        nio_cfg = nio.AsyncClientConfig(store_sync_tokens=False, encryption_enabled=False)
        self.client = nio.AsyncClient(
            cfg.homeserver, cfg.user_id, config=nio_cfg, ssl=cfg.verify_ssl
        )
        self._well_known_rtc: str | None = None
        # Configured rooms, resolved to room IDs (config may use #aliases).
        # Rooms the bot is actually in (filled by join_rooms and invites).
        self.room_ids: set[str] = set()

    # ---------- login ----------
    @property
    def user_id(self) -> str:
        return self.client.user_id

    @property
    def device_id(self) -> str:
        return self.client.device_id

    async def login(self) -> None:
        c = self.client
        if self.cfg.access_token:
            c.access_token = self.cfg.access_token
            who = await c.whoami()
            if isinstance(who, nio.WhoamiError):
                raise MatrixError(f"access_token rejected: {who.message}")
            c.user_id, c.device_id = who.user_id, who.device_id
            if not c.device_id:
                raise MatrixError("access_token has no device ID; create it with a device")
            log.info("Matrix: using access token for %s (device %s)", c.user_id, c.device_id)
            return
        saved = self._load_session()
        if saved:
            c.restore_login(saved["user_id"], saved["device_id"], saved["access_token"])
            who = await c.whoami()
            if not isinstance(who, nio.WhoamiError):
                log.info("Matrix: resumed session for %s (device %s)", c.user_id, c.device_id)
                return
            log.warning("Matrix: saved session no longer valid, logging in again")
        resp = await c.login(self.cfg.password, device_name=self.cfg.device_name)
        if isinstance(resp, nio.LoginError):
            raise MatrixError(
                f"login failed: {resp.message}. On ESS/MAS, password login may be off; "
                "use access_token from 'mas-cli manage issue-compatibility-token' instead."
            )
        self._save_session()
        log.info("Matrix: logged in as %s (device %s)", c.user_id, c.device_id)

    def _load_session(self) -> dict | None:
        try:
            data = json.loads(self.state_file.read_text())
        except (OSError, ValueError):
            return None
        if data.get("user_id") == self.cfg.user_id and data.get("homeserver") == self.cfg.homeserver:
            return data
        return None

    def _save_session(self) -> None:
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_file.with_suffix(".tmp")
        tmp.write_text(
            json.dumps(
                {
                    "homeserver": self.cfg.homeserver,
                    "user_id": self.client.user_id,
                    "device_id": self.client.device_id,
                    "access_token": self.client.access_token,
                }
            )
        )
        os.chmod(tmp, 0o600)
        tmp.replace(self.state_file)

    async def close(self) -> None:
        await self.client.close()

    # ---------- rooms ----------
    async def join_rooms(self) -> None:
        """Join configured rooms, and adopt every room the bot is already in."""
        for room in self.cfg.rooms:
            resp = await self.client.join(room)
            if isinstance(resp, nio.JoinError):
                log.warning("skipping %s from the config: %s", room, resp.message)
            else:
                self.room_ids.add(resp.room_id)
        joined = await self.client.joined_rooms()
        if not isinstance(joined, nio.JoinedRoomsError):
            self.room_ids.update(joined.rooms)
        for room_id in sorted(self.room_ids):
            log.info("In room %s", room_id)

    async def create_private_chat(self, name: str, owner: str) -> str | None:
        """Make an unencrypted 1:1 chat with owner that allows calls, and invite them."""
        room_id = await create_private_room(self.client, name, owner)
        if room_id:
            self.room_ids.add(room_id)
            await self.mark_direct(owner, room_id)
        return room_id

    async def direct_chat_with(self, user_id: str) -> str | None:
        """The bot's newest direct chat with user_id that it is still in, if any."""
        url = (f"{self.client.homeserver}/_matrix/client/v3/user/"
               f"{quote(self.client.user_id)}/account_data/m.direct")
        try:
            async with self.http.get(url, headers={"Authorization": f"Bearer {self.client.access_token}"},
                                     ssl=self.cfg.verify_ssl) as r:
                direct = await r.json() if r.status == 200 else {}
        except aiohttp.ClientError:
            direct = {}
        for room_id in reversed(direct.get(user_id, [])):
            if room_id in self.room_ids:
                return room_id
        for room_id in sorted(self.room_ids):  # older chats that aren't marked direct
            try:
                members = await self.client.joined_members(room_id)
            except Exception:
                continue
            if user_id in {mem.user_id for mem in getattr(members, "members", [])}:
                return room_id
        return None

    async def mark_direct(self, user_id: str, room_id: str) -> None:
        await mark_direct(self.http, self.client, user_id, room_id, self.cfg.verify_ssl)

    async def ensure_display_name(self, name: str) -> None:
        """Keep the bot's Matrix display name equal to the assistant's name."""
        try:
            resp = await self.client.get_displayname()
            if getattr(resp, "displayname", None) != name:
                await self.client.set_displayname(name)
                log.info("display name set to %s", name)
        except Exception as err:
            log.warning("could not set the display name: %s", err)

    async def is_encrypted(self, room_id: str) -> bool:
        try:
            state = await self.room_state(room_id)
        except MatrixError:
            return False
        return any(ev.get("type") == "m.room.encryption" for ev in state)

    async def join(self, room_id: str) -> bool:
        try:
            return not isinstance(await self.client.join(room_id), nio.JoinError)
        except Exception as err:
            log.warning("could not join %s: %s", room_id, err)
            return False

    async def leave(self, room_id: str) -> None:
        self.room_ids.discard(room_id)
        try:
            await self.client.room_leave(room_id)
        except Exception as err:
            log.warning("could not leave %s: %s", room_id, err)

    def is_allowed(self, user_id: str | None) -> bool:
        return user_id in self.cfg.allowed_users

    async def room_state(self, room_id: str) -> list[dict]:
        resp = await self.client.room_get_state(room_id)
        if isinstance(resp, nio.RoomGetStateError):
            raise MatrixError(f"could not read room state: {resp.message}")
        return resp.events

    async def put_state(self, room_id: str, event_type: str, content: dict, state_key: str) -> str | None:
        """Set a state event; returns its event ID."""
        resp = await self.client.room_put_state(room_id, event_type, content, state_key=state_key)
        if isinstance(resp, nio.RoomPutStateError):
            hint = ""
            if resp.status_code == "M_FORBIDDEN":
                hint = (
                    " (room permissions don't allow members to join calls; create the room "
                    "in Element X, or let members send org.matrix.msc3401.call.member events)"
                )
            raise MatrixError(f"could not set {event_type}: {resp.message}{hint}")
        return getattr(resp, "event_id", None)

    async def send_event(self, room_id: str, event_type: str, content: dict) -> str | None:
        """Send any room event (e.g. a call ring); returns its event ID, None if it failed."""
        try:
            resp = await self.client.room_send(room_id, event_type, content)
            if isinstance(resp, nio.RoomSendError):
                log.warning("could not send %s: %s", event_type, resp.message)
                return None
            return getattr(resp, "event_id", None)
        except Exception as err:
            log.warning("could not send %s: %s", event_type, err)
            return None

    async def send_notice(self, room_id: str, text: str) -> None:
        await self.send_text(room_id, text, notice=True)

    async def send_text(self, room_id: str, text: str, *, notice: bool = False,
                        reply_to: str | None = None) -> str | None:
        """Send a message; returns its event ID (None if it failed)."""
        content: dict = {"msgtype": "m.notice" if notice else "m.text", "body": text}
        if reply_to:
            content["m.relates_to"] = {"m.in_reply_to": {"event_id": reply_to}}
        try:
            resp = await self.client.room_send(room_id, "m.room.message", content)
            if isinstance(resp, nio.RoomSendError):
                log.warning("could not send message: %s", resp.message)
                return None
            return getattr(resp, "event_id", None)
        except Exception as err:  # never let a message break anything else
            log.warning("could not send message: %s", err)
            return None

    async def typing(self, room_id: str, on: bool) -> None:
        try:
            await self.client.room_typing(room_id, on, timeout=60000)
        except Exception:
            pass

    async def mark_read(self, room_id: str, event_id: str) -> None:
        try:
            await self.client.room_read_markers(room_id, event_id, event_id)
        except Exception:
            pass

    # ---------- sync ----------
    async def sync_forever(self, handler: "SyncHandler") -> None:
        """Long-poll the homeserver and hand call activity, texts and invites to handler."""
        first = True
        while True:
            resp = await self.client.sync(timeout=30000, full_state=first)
            if isinstance(resp, nio.SyncError):
                log.warning("sync failed: %s", resp.message)
                await asyncio.sleep(5)
                continue
            for room_id, info in resp.rooms.invite.items():
                inviter = next(
                    (
                        getattr(ev, "sender", None)
                        for ev in info.invite_state
                        if getattr(ev, "state_key", None) == self.user_id
                    ),
                    None,
                )
                if self.is_allowed(inviter) or room_id in self.room_ids:
                    log.info("Accepting invite from %s to %s", inviter, room_id)
                    joined = await self.client.join(room_id)
                    if not isinstance(joined, nio.JoinError):
                        self.room_ids.add(room_id)
                        await handler.on_new_room(room_id, inviter)
                elif inviter:
                    log.info("Invite from %s (not in allowed_users)", inviter)
                    await handler.on_stranger(room_id, inviter)
            for room_id, info in resp.rooms.join.items():
                if room_id not in self.room_ids:
                    continue
                rang, touched = False, first
                for ev in list(info.state) + list(info.timeline.events):
                    src = getattr(ev, "source", {}) or {}
                    etype = src.get("type")
                    sender = src.get("sender")
                    if etype == CALL_MEMBER_EVENT_TYPE:
                        touched = True
                    elif first or sender == self.user_id:
                        continue  # don't answer old history or ourselves
                    elif etype in CALL_SIGNAL_EVENT_TYPES:
                        touched = True
                        rang = rang or self.is_allowed(sender)
                    elif etype == "m.room.message" and self.is_allowed(sender):
                        content = src.get("content") or {}
                        if content.get("msgtype") == "m.text" and content.get("body", "").strip():
                            if "m.new_content" in content:
                                continue  # an edit of an earlier message
                            reply_to = ((content.get("m.relates_to") or {}).get("m.in_reply_to") or {}).get("event_id")
                            body = "\n".join(l for l in content["body"].splitlines() if not l.startswith("> ")).strip()
                            await handler.on_text(room_id, sender, body or content["body"].strip(),
                                                  src.get("event_id"), reply_to)
                    elif etype == "m.room.encrypted" and self.is_allowed(sender):
                        await handler.on_encrypted(room_id, sender)
                if touched:
                    await handler.on_call_signal(room_id, rang)
            first = False

    # ---------- LiveKit credentials ----------
    async def discover_livekit_service(self) -> str | None:
        if self._well_known_rtc:
            return self._well_known_rtc
        server = self.client.user_id.split(":", 1)[1]
        for base in (f"https://{server}", self.cfg.homeserver.rstrip("/")):
            try:
                async with self.http.get(
                    f"{base}/.well-known/matrix/client", timeout=aiohttp.ClientTimeout(total=10)
                ) as resp:
                    if resp.status != 200:
                        continue
                    data = await resp.json(content_type=None)
            except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
                continue
            for focus in data.get("org.matrix.msc4143.rtc_foci", []) or []:
                if isinstance(focus, dict) and focus.get("type") == "livekit" and focus.get("livekit_service_url"):
                    self._well_known_rtc = focus["livekit_service_url"]
                    return self._well_known_rtc
        return None

    async def openid_token(self) -> dict:
        url = (
            f"{self.cfg.homeserver.rstrip('/')}/_matrix/client/v3/user/"
            f"{quote(self.client.user_id, safe='')}/openid/request_token"
        )
        async with self.http.post(
            url, json={}, headers={"Authorization": f"Bearer {self.client.access_token}"}
        ) as resp:
            if resp.status != 200:
                raise MatrixError(f"OpenID token request failed: HTTP {resp.status} {await resp.text()}")
            return await resp.json()

    async def request_sfu_grant(self, service_url: str, room_id: str) -> SfuGrant:
        """Trade a Matrix OpenID token for a LiveKit URL + JWT (lk-jwt-service)."""
        token = await self.openid_token()
        openid = {
            "access_token": token["access_token"],
            "token_type": token.get("token_type", "Bearer"),
            "matrix_server_name": token["matrix_server_name"],
            "expires_in": token.get("expires_in", 3600),
        }
        base = service_url.rstrip("/")
        attempts = [
            (f"{base}/sfu/get", {"room": room_id, "openid_token": openid, "device_id": self.device_id}),
            (
                f"{base}/get_token",
                {
                    "room_id": room_id,
                    "slot_id": _LEGACY_SLOT,
                    "openid_token": openid,
                    "member": {
                        "id": f"{self.user_id}:{self.device_id}",
                        "claimed_user_id": self.user_id,
                        "claimed_device_id": self.device_id,
                    },
                },
            ),
        ]
        last_err = ""
        for url, body in attempts:
            async with self.http.post(url, json=body, timeout=aiohttp.ClientTimeout(total=30)) as resp:
                if resp.status == 200:
                    data = await resp.json(content_type=None)
                    if data.get("url") and data.get("jwt"):
                        scheme = urlparse(data["url"]).scheme
                        if scheme not in ("ws", "wss"):
                            raise MatrixError(f"odd LiveKit URL from {url}: {data['url']}")
                        return SfuGrant(url=data["url"], jwt=data["jwt"])
                last_err = f"{url}: HTTP {resp.status} {(await resp.text())[:200]}"
                if resp.status not in (404, 405):
                    break
        raise MatrixError(f"LiveKit grant failed ({last_err})")
