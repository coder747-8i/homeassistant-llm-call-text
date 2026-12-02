"""MatrixRTC (Element Call) wire formats.

Adapted from MindRoom (https://github.com/mindroom-ai/mindroom,
src/mindroom/matrix_rtc/events.py, Apache-2.0). Element Call and Element X
announce who is in a room call with ``org.matrix.msc3401.call.member`` state
events, one per device.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

CALL_MEMBER_EVENT_TYPE = "org.matrix.msc3401.call.member"
# Timeline events that also mean "someone is starting / is in a call".
CALL_SIGNAL_EVENT_TYPES = frozenset(
    {
        "org.matrix.msc4075.rtc.notification",
        "m.rtc.notification",
        "org.matrix.msc4075.call.notify",
        "m.call.notify",
        "org.matrix.msc4143.rtc.member",
        "m.rtc.member",
    }
)

_CALL_APPLICATION = "m.call"
_ROOM_CALL_ID = ""
_ROOM_CALL_SCOPE = "m.room"

#: matrix-js-sdk's default membership lifetime (4 hours).
DEFAULT_MEMBERSHIP_EXPIRES_MS = 4 * 60 * 60 * 1000


@dataclass(frozen=True)
class CallMember:
    """One device in a room call."""

    user_id: str
    device_id: str
    created_ts: int
    expires_ms: int
    livekit_service_url: str | None = None

    def is_expired(self, now_ms: int) -> bool:
        return now_ms >= self.created_ts + self.expires_ms

    @property
    def key(self) -> tuple[str, str, int]:
        return (self.user_id, self.device_id, self.created_ts)


def membership_state_key(user_id: str, device_id: str) -> str:
    # Leading underscore: state keys starting with "@" are reserved for that user.
    return f"_{user_id}_{device_id}_{_CALL_APPLICATION}"


def build_membership_content(
    *,
    user_id: str,
    device_id: str,
    livekit_service_url: str,
    expires_ms: int = DEFAULT_MEMBERSHIP_EXPIRES_MS,
    created_ts: int | None = None,
) -> dict[str, Any]:
    content: dict[str, Any] = {
        "application": _CALL_APPLICATION,
        "call_id": _ROOM_CALL_ID,
        "scope": _ROOM_CALL_SCOPE,
        "device_id": device_id,
        "membershipID": f"{user_id}:{device_id}",
        "expires": expires_ms,
        "m.call.intent": "audio",
        "focus_active": {"type": "livekit", "focus_selection": "oldest_membership"},
        "foci_preferred": [{"type": "livekit", "livekit_service_url": livekit_service_url}],
    }
    if created_ts is not None:
        content["created_ts"] = created_ts
    return content


def build_ring_events(membership_event_id: str | None, now_ms: int, lifetime_ms: int = 30000) -> list[tuple[str, dict[str, Any]]]:
    """The events that make the other person's phone ring (Emma calling them).

    Newer Element X / Element Call read the MSC4075 ``rtc.notification`` (which points at the
    caller's membership event); older ones read ``call.notify``. Sending both rings either.
    """
    mentions = {"user_ids": [], "room": True}
    notification: dict[str, Any] = {
        "m.mentions": mentions,
        "notification_type": "ring",
        "sender_ts": now_ms,
        "lifetime": lifetime_ms,
        "m.call.intent": "audio",
    }
    if membership_event_id:
        notification["m.relates_to"] = {"rel_type": "m.reference", "event_id": membership_event_id}
    notify = {
        "application": _CALL_APPLICATION,
        "call_id": _ROOM_CALL_ID,
        "m.mentions": mentions,
        "notify_type": "ring",
    }
    return [("org.matrix.msc4075.rtc.notification", notification), ("org.matrix.msc4075.call.notify", notify)]


def _preferred_livekit_service_url(content: dict[str, Any]) -> str | None:
    for key in ("foci_preferred",):
        foci = content.get(key)
        if isinstance(foci, list):
            for focus in foci:
                if isinstance(focus, dict) and focus.get("type") == "livekit":
                    url = focus.get("livekit_service_url")
                    if isinstance(url, str) and url:
                        return url
    return None


def _is_room_call(content: dict[str, Any]) -> bool:
    focus_active = content.get("focus_active")
    return (
        content.get("application") == _CALL_APPLICATION
        and content.get("call_id") in (_ROOM_CALL_ID, "ROOM")
        and content.get("scope") in (None, _ROOM_CALL_SCOPE)
        and isinstance(focus_active, dict)
        and focus_active.get("type") == "livekit"
    )


def parse_membership_event(event: dict[str, Any]) -> CallMember | None:
    """Return the call member for an active membership event, else None."""
    if event.get("type") != CALL_MEMBER_EVENT_TYPE or "state_key" not in event:
        return None
    sender = event.get("sender")
    content = event.get("content")
    if not isinstance(sender, str) or not isinstance(content, dict) or not content:
        return None  # empty content = that device left
    if not _is_room_call(content):
        return None
    device_id = content.get("device_id")
    if not isinstance(device_id, str) or not device_id:
        return None
    origin_ts = event.get("origin_server_ts", 0)
    created_ts = content.get("created_ts")
    if not isinstance(created_ts, int) or isinstance(created_ts, bool):
        created_ts = origin_ts if isinstance(origin_ts, int) else 0
    expires = content.get("expires")
    if not isinstance(expires, int) or isinstance(expires, bool):
        expires = DEFAULT_MEMBERSHIP_EXPIRES_MS
    return CallMember(
        user_id=sender,
        device_id=device_id,
        created_ts=created_ts,
        expires_ms=expires,
        livekit_service_url=_preferred_livekit_service_url(content),
    )


def active_members(
    state_events: list[dict[str, Any]], *, now_ms: int, exclude_user: str | None = None
) -> list[CallMember]:
    """Unexpired call members of users still joined to the room, oldest first."""
    joined = {
        ev["state_key"]
        for ev in state_events
        if ev.get("type") == "m.room.member"
        and isinstance(ev.get("content"), dict)
        and ev["content"].get("membership") == "join"
    }
    members = []
    for ev in state_events:
        member = parse_membership_event(ev)
        if member is None or member.is_expired(now_ms):
            continue
        if member.user_id not in joined or member.user_id == exclude_user:
            continue
        members.append(member)
    members.sort(key=lambda m: m.created_ts)
    return members
