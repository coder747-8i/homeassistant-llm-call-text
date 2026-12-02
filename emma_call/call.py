"""One room: notice when you call, join the LiveKit call, run the voice loop, leave when you hang up."""

from __future__ import annotations

import asyncio
import logging
import time

import aiohttp
from livekit import rtc

from .config import Config, fill_greeting
from .matrix import Matrix, MatrixError
from .pipeline import VoicePipeline
from .rtc_events import (
    CALL_MEMBER_EVENT_TYPE,
    DEFAULT_MEMBERSHIP_EXPIRES_MS,
    CallMember,
    active_members,
    build_membership_content,
    build_ring_events,
    membership_state_key,
)
from .services import HomeAssistantBrain, KokoroTTS, WhisperSTT, remember_line
from .vad import SileroVAD

log = logging.getLogger(__name__)


def _now_ms() -> int:
    return int(time.time() * 1000)


class CallSession:
    """Emma's presence in one call."""

    def __init__(self, cfg: Config, matrix: Matrix, http: aiohttp.ClientSession, room_id: str) -> None:
        self.cfg = cfg
        self.matrix = matrix
        self.http = http
        self.room_id = room_id
        self.room: rtc.Room | None = None
        self.pipeline: VoicePipeline | None = None
        self.service_url = ""
        self._tasks: list[asyncio.Task] = []
        self._created_ts: int | None = None
        self._membership_published = False
        self.ended = asyncio.Event()
        self.end_reason = ""
        self.state_based = True
        # Emma calling out: what to say once they pick up (None = they called her).
        self.outgoing: str | None = None
        self.answered = asyncio.Event()
        self._membership_event_id: str | None = None

    @property
    def identity(self) -> str:
        return f"{self.matrix.user_id}:{self.matrix.device_id}"

    def _allowed_participant(self, participant: rtc.RemoteParticipant) -> bool:
        ident = participant.identity
        for user in self.cfg.matrix.allowed_users:
            if ident.startswith(user + ":"):
                return True
        # Newer clients use hashed identities; those are let in because Emma only
        # joins calls whose Matrix members are all on the allowed list.
        return not ident.startswith("@")

    async def start(self, members: list[CallMember]) -> None:
        cfg = self.cfg
        self.service_url = (
            cfg.matrix.livekit_service_url
            or next((m.livekit_service_url for m in members if m.livekit_service_url), None)
            or await self.matrix.discover_livekit_service()
            or ""
        )
        if not self.service_url:
            raise MatrixError(
                "no LiveKit service found (not in the call membership, the server's "
                ".well-known, or matrix.livekit_service_url)"
            )
        grant = await self.matrix.request_sfu_grant(self.service_url, self.room_id)
        log.info("got LiveKit grant for %s", grant.url)

        room = self.room = rtc.Room()
        room.on("track_subscribed", self._on_track_subscribed)
        room.on("track_unsubscribed", self._on_track_unsubscribed)
        room.on("participant_disconnected", self._on_participant_disconnected)
        room.on("disconnected", lambda *_: self._end("disconnected from LiveKit"))
        room.on("local_track_subscribed", lambda pub: log.info(
            "the caller is now receiving %s's voice (%s)", self.cfg.name, pub.sid))
        await room.connect(grant.url, grant.jwt, rtc.RoomOptions(auto_subscribe=True))
        log.info("connected to LiveKit as %s", room.local_participant.identity)

        source = rtc.AudioSource(KokoroTTS.SAMPLE_RATE, 1, queue_size_ms=1000)
        track = rtc.LocalAudioTrack.create_audio_track("emma-voice", source)
        await room.local_participant.publish_track(
            track, rtc.TrackPublishOptions(source=rtc.TrackSource.SOURCE_MICROPHONE)
        )

        brain = HomeAssistantBrain(cfg.home_assistant, self.http, cfg.memory.url if cfg.memory.enabled else "", "call")
        brain.new_call()
        self.pipeline = VoicePipeline(
            cfg.call,
            SileroVAD(cfg.vad_model),
            WhisperSTT(cfg.whisper),
            brain,
            KokoroTTS(cfg.kokoro, self.http),
            source,
        )
        await self._publish_membership(initial=True)
        for participant in room.remote_participants.values():
            for pub in participant.track_publications.values():
                if pub.track is not None:
                    self._on_track_subscribed(pub.track, pub, participant)
        self._tasks.append(asyncio.create_task(self._refresh_membership()))
        if self.outgoing is not None:
            self._tasks.append(asyncio.create_task(self._ring_and_wait()))
            log.info("Emma is calling in %s", self.room_id)
            return
        self.answered.set()
        self._tasks.append(asyncio.create_task(self._alone_watchdog()))
        if cfg.call.greeting:
            self._tasks.append(asyncio.create_task(self._greet()))
        log.info("Emma joined the call in %s", self.room_id)

    async def _ring_and_wait(self) -> None:
        """Ring the other person; when they pick up, say the message and carry on as a normal call."""
        timeout = self.cfg.call.ring_timeout_s
        for event_type, content in build_ring_events(self._membership_event_id, _now_ms(), int(timeout * 1000)):
            await self.matrix.send_event(self.room_id, event_type, content)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.room and any(p.identity != self.identity for p in self.room.remote_participants.values()):
                break
            await asyncio.sleep(0.5)
        else:
            self._end("no answer")
            return
        self.answered.set()
        log.info("they picked up")
        self._tasks.append(asyncio.create_task(self._alone_watchdog()))
        await asyncio.sleep(1.0)  # let their side subscribe to her voice
        if self.pipeline:
            intro = fill_greeting(self.cfg.call.call_intro, self.cfg.name, self.cfg.text.owner_name)
            text = f"{intro} {self.outgoing}".strip()
            log.info("calling out: %s", text)
            if self.cfg.memory.enabled:
                await remember_line(self.http, self.cfg.memory.url, "call", "assistant", text)
            self.pipeline.say(text)
            self.pipeline.brain.note_call_started()

    async def _greet(self) -> None:
        await asyncio.sleep(0.6)  # let the caller's side subscribe to her voice
        if self.pipeline:
            text = fill_greeting(self.cfg.call.greeting, self.cfg.name, self.cfg.text.owner_name)
            log.info("greeting: %s", text)
            self.pipeline.say(text)
            self.pipeline.brain.note_call_started()

    # ---------- LiveKit events ----------
    def _on_track_subscribed(self, track, publication, participant) -> None:
        if track.kind != rtc.TrackKind.KIND_AUDIO or self.pipeline is None:
            return
        if not self._allowed_participant(participant):
            log.warning("ignoring audio from %s (not on allowed_users)", participant.identity)
            return
        self.pipeline.listen_to(f"{participant.identity}/{publication.sid}", track)

    def _on_track_unsubscribed(self, track, publication, participant) -> None:
        if self.pipeline:
            self.pipeline.stop_listening(f"{participant.identity}/{publication.sid}")

    def _on_participant_disconnected(self, participant) -> None:
        log.info("%s left the LiveKit room", participant.identity)

    async def _alone_watchdog(self) -> None:
        alone_since: float | None = None
        while True:
            await asyncio.sleep(1)
            if self.room is None:
                return
            others = [p for p in self.room.remote_participants.values() if p.identity != self.identity]
            if others:
                alone_since = None
            else:
                alone_since = alone_since or time.monotonic()
                if time.monotonic() - alone_since >= self.cfg.call.alone_timeout_s:
                    self._end("nobody else is connected")
                    return

    def _end(self, reason: str) -> None:
        if not self.ended.is_set():
            self.end_reason = reason
            self.ended.set()

    # ---------- Matrix membership ----------
    async def _publish_membership(self, *, initial: bool, iteration: int = 1) -> None:
        if self._created_ts is None:
            self._created_ts = _now_ms()
        content = build_membership_content(
            user_id=self.matrix.user_id,
            device_id=self.matrix.device_id,
            livekit_service_url=self.service_url,
            expires_ms=DEFAULT_MEMBERSHIP_EXPIRES_MS * iteration,
            created_ts=None if initial else self._created_ts,
        )
        event_id = await self.matrix.put_state(
            self.room_id,
            CALL_MEMBER_EVENT_TYPE,
            content,
            membership_state_key(self.matrix.user_id, self.matrix.device_id),
        )
        if initial:
            self._membership_event_id = event_id
        self._membership_published = True

    async def _refresh_membership(self) -> None:
        iteration = 1
        while True:
            await asyncio.sleep(DEFAULT_MEMBERSHIP_EXPIRES_MS / 1000 - 300)
            iteration += 1
            try:
                await self._publish_membership(initial=False, iteration=iteration)
            except Exception as err:
                log.warning("membership refresh failed: %s", err)

    async def stop(self) -> None:
        for t in self._tasks:
            t.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        if self.pipeline:
            await self.pipeline.close()
        if self._membership_published:
            try:
                await self.matrix.put_state(
                    self.room_id,
                    CALL_MEMBER_EVENT_TYPE,
                    {},
                    membership_state_key(self.matrix.user_id, self.matrix.device_id),
                )
            except Exception as err:
                log.warning("could not clear call membership: %s", err)
        if self.room:
            try:
                await self.room.disconnect()
            except Exception:
                pass
        log.info("Emma left the call in %s (%s)", self.room_id, self.end_reason or "stopped")


class RoomWatcher:
    """Decides when Emma should be in a room's call."""

    RING_GRACE_S = 30.0

    def __init__(self, cfg: Config, matrix: Matrix, http: aiohttp.ClientSession, room_id: str) -> None:
        self.cfg = cfg
        self.matrix = matrix
        self.http = http
        self.room_id = room_id
        self.session: CallSession | None = None
        self._lock = asyncio.Lock()
        self._rang_at = 0.0
        # Calls Emma gave up on (caller never connected); don't rejoin until they change.
        self._abandoned: set[tuple] = set()
        self._session_watch: asyncio.Task | None = None
        self._failures = 0

    async def signal(self, rang: bool) -> None:
        if rang:
            self._rang_at = time.monotonic()
        await self.reconcile()

    async def reconcile(self) -> None:
        async with self._lock:
            try:
                state = await self.matrix.room_state(self.room_id)
            except Exception as err:
                log.warning("could not read %s state: %s", self.room_id, err)
                return
            await self._clear_stale_own_membership(state)
            members = active_members(state, now_ms=_now_ms(), exclude_user=self.matrix.user_id)
            allowed = set(self.cfg.matrix.allowed_users)
            outsiders = [m for m in members if m.user_id not in allowed]
            callers = [m for m in members if m.user_id in allowed]
            roster = frozenset(m.key for m in members)
            if not members:
                self._abandoned.clear()

            if self.session:
                if outsiders:
                    log.info("someone not on allowed_users joined the call; Emma leaves")
                    self.session._end("a non-allowed user joined")
                elif self.session.state_based and not callers:
                    # Caller's membership is gone = they hung up. (Ring-only calls
                    # from newer clients end via the "nobody connected" watchdog.)
                    self.session._end("caller hung up")
                return

            if outsiders or roster in self._abandoned:
                return
            ringing = time.monotonic() - self._rang_at < self.RING_GRACE_S
            if not callers and not ringing:
                return
            log.info("call from %s in %s; joining",
                     ", ".join(sorted({m.user_id for m in callers})) or "an allowed user", self.room_id)
            session = CallSession(self.cfg, self.matrix, self.http, self.room_id)
            session.state_based = bool(callers)
            try:
                await session.start(callers)
            except Exception as err:
                log.error("could not join the call: %s", err)
                session._end(f"join failed: {err}")
                await session.stop()
                self._failures += 1
                if self._failures >= 3:
                    self._abandoned.add(roster)
                    await self.matrix.send_notice(self.room_id, f"Emma couldn't join the call: {err}")
                return
            self._failures = 0
            self.session = session
            self._session_watch = asyncio.create_task(self._watch(session, roster))

    async def call_out(self, message: str) -> bool:
        """Emma calls: ring, and say `message` when they pick up. False if nobody answered."""
        async with self._lock:
            if self.session:  # already on a call together: just say it
                if self.session.pipeline:
                    self.session.pipeline.say(message)
                return True
            session = CallSession(self.cfg, self.matrix, self.http, self.room_id)
            session.state_based = False
            session.outgoing = message
            try:
                await session.start([])
            except Exception as err:
                log.error("could not start a call: %s", err)
                session._end(f"call failed: {err}")
                await session.stop()
                return False
            self.session = session
            self._session_watch = asyncio.create_task(self._watch(session, frozenset()))
        answered = asyncio.create_task(session.answered.wait())
        ended = asyncio.create_task(session.ended.wait())
        await asyncio.wait({answered, ended}, return_when=asyncio.FIRST_COMPLETED)
        for t in (answered, ended):
            t.cancel()
        return session.answered.is_set()

    async def _watch(self, session: CallSession, roster: frozenset) -> None:
        await session.ended.wait()
        async with self._lock:
            if session.end_reason == "nobody else is connected" and roster:
                self._abandoned.add(roster)
            await session.stop()
            if self.session is session:
                self.session = None

    async def _clear_stale_own_membership(self, state: list[dict]) -> None:
        """After a crash Emma's old membership may linger; remove it if she's not in a call."""
        if self.session:
            return
        own_key = membership_state_key(self.matrix.user_id, self.matrix.device_id)
        for ev in state:
            if ev.get("type") == CALL_MEMBER_EVENT_TYPE and ev.get("state_key") == own_key and ev.get("content"):
                log.info("removing Emma's stale call membership")
                try:
                    await self.matrix.put_state(self.room_id, CALL_MEMBER_EVENT_TYPE, {}, own_key)
                except Exception as err:
                    log.warning("could not remove stale membership: %s", err)

    async def shutdown(self) -> None:
        if self.session:
            self.session._end("service stopping")
            await self.session.stop()
            self.session = None
