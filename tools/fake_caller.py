"""Developer test: phone Emma like Element X would, play a WAV as your voice, record her answers.

  python tools/fake_caller.py --homeserver http://127.0.0.1:8008 --user @you:example \
      --password ... --room '!id:example' --say question.wav --seconds 30 --record emma.wav

Joins with an org.matrix.msc3401.call.member membership (same as Element Call),
gets a LiveKit grant from lk-jwt-service, publishes the WAV as a microphone and
saves everything Emma says to --record.
"""

from __future__ import annotations

import argparse
import asyncio
import time
import wave

import aiohttp
import nio
import numpy as np
from livekit import rtc

from emma_call.rtc_events import CALL_MEMBER_EVENT_TYPE, build_membership_content, membership_state_key


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--homeserver", required=True)
    ap.add_argument("--user", required=True)
    ap.add_argument("--password", required=True)
    ap.add_argument("--room", required=True)
    ap.add_argument("--livekit-service", required=True)
    ap.add_argument("--say", nargs="+", required=True, help="WAV files, played in order")
    ap.add_argument("--gap", type=float, default=8.0, help="seconds between WAVs")
    ap.add_argument("--lead", type=float, default=4.0, help="seconds before the first WAV")
    ap.add_argument("--seconds", type=float, default=30)
    ap.add_argument("--record", default="emma.wav")
    a = ap.parse_args()

    client = nio.AsyncClient(a.homeserver, a.user)
    login = await client.login(a.password, device_name="fake caller")
    assert isinstance(login, nio.LoginResponse), login
    state_key = membership_state_key(client.user_id, client.device_id)

    async with aiohttp.ClientSession() as http:
        async with http.post(
            f"{a.homeserver}/_matrix/client/v3/user/{client.user_id}/openid/request_token",
            json={}, headers={"Authorization": f"Bearer {client.access_token}"},
        ) as r:
            tok = await r.json()
        async with http.post(
            f"{a.livekit_service}/sfu/get",
            json={"room": a.room, "openid_token": tok, "device_id": client.device_id},
        ) as r:
            grant = await r.json()
            assert "jwt" in grant, grant

    room = rtc.Room()
    recorded: list[np.ndarray] = []
    first_audio = {}

    async def record(track: rtc.Track) -> None:
        async for ev in rtc.AudioStream(track, sample_rate=24000, num_channels=1):
            data = np.frombuffer(ev.frame.data, dtype=np.int16)
            if "t" not in first_audio and np.abs(data).max() > 300:
                first_audio["t"] = time.monotonic()
            recorded.append(data.copy())

    @room.on("track_subscribed")
    def _sub(track, pub, participant):
        if track.kind == rtc.TrackKind.KIND_AUDIO:
            print(f"subscribed to {participant.identity}")
            asyncio.ensure_future(record(track))

    await room.connect(grant["url"], grant["jwt"])
    src = rtc.AudioSource(24000, 1)
    track = rtc.LocalAudioTrack.create_audio_track("mic", src)
    await room.local_participant.publish_track(
        track, rtc.TrackPublishOptions(source=rtc.TrackSource.SOURCE_MICROPHONE)
    )
    # Join the call the Matrix way: Emma notices this membership.
    await client.room_put_state(
        a.room, CALL_MEMBER_EVENT_TYPE,
        build_membership_content(user_id=client.user_id, device_id=client.device_id,
                                 livekit_service_url=a.livekit_service),
        state_key=state_key,
    )
    t_join = time.monotonic()
    print("in call; waiting for Emma")

    async def push_silence(seconds: float) -> None:
        frame = np.zeros(240, dtype=np.int16).tobytes()
        for _ in range(int(seconds * 100)):
            await src.capture_frame(rtc.AudioFrame(frame, 24000, 1, 240))

    async def push_wav(path: str) -> None:
        with wave.open(path) as w:
            assert w.getframerate() == 24000 and w.getnchannels() == 1, "need 24 kHz mono WAV"
            pcm = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16)
        for i in range(0, len(pcm), 240):
            part = pcm[i:i + 240]
            if len(part) < 240:
                part = np.pad(part, (0, 240 - len(part)))
            await src.capture_frame(rtc.AudioFrame(part.tobytes(), 24000, 1, 240))

    await push_silence(a.lead)
    ends = []
    for path in a.say:
        print(f"saying {path}")
        await push_wav(path)
        ends.append(time.monotonic())
        await push_silence(a.gap)
    remaining = a.seconds - (time.monotonic() - t_join)
    if remaining > 0:
        await push_silence(remaining)

    await client.room_put_state(a.room, CALL_MEMBER_EVENT_TYPE, {}, state_key=state_key)
    await room.disconnect()
    await client.close()
    if recorded:
        audio = np.concatenate(recorded)
        with wave.open(a.record, "wb") as w:
            w.setnchannels(1); w.setsampwidth(2); w.setframerate(24000)
            w.writeframes(audio.tobytes())
        print(f"recorded {len(audio)/24000:.1f}s of Emma to {a.record}")
        if "t" in first_audio:
            print(f"first sound from Emma {first_audio['t'] - t_join:.1f}s after joining")
    else:
        print("Emma never spoke (no audio received)")


if __name__ == "__main__":
    asyncio.run(main())
