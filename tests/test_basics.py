"""Offline tests: pytest tests/   (needs the Silero model at tests/silero_vad.onnx or EMMA_VAD_MODEL)."""

import asyncio
import os
import wave
from pathlib import Path

import numpy as np
import pytest

from emma_call.rtc_events import (
    CALL_MEMBER_EVENT_TYPE,
    active_members,
    build_membership_content,
    build_ring_events,
    membership_state_key,
)
from emma_call.services import WhisperSTT, clean_for_speech, split_sentences, wav_to_pcm16

HERE = Path(__file__).parent


def _member_event(user, device, ts=1000, content=None):
    return {
        "type": CALL_MEMBER_EVENT_TYPE,
        "state_key": membership_state_key(user, device),
        "sender": user,
        "origin_server_ts": ts,
        "content": content
        if content is not None
        else build_membership_content(user_id=user, device_id=device, livekit_service_url="https://rtc"),
    }


def _join(user):
    return {"type": "m.room.member", "state_key": user, "content": {"membership": "join"}}


def test_active_members_filters_left_expired_and_self():
    state = [
        _join("@me:x"), _join("@emma:x"),
        _member_event("@me:x", "PHONE", ts=2000),
        _member_event("@emma:x", "BOT"),
        _member_event("@gone:x", "OLD"),                 # not joined to the room
        _member_event("@me:x", "LAPTOP", content={}),    # left the call
    ]
    members = active_members(state, now_ms=3000, exclude_user="@emma:x")
    assert [(m.user_id, m.device_id) for m in members] == [("@me:x", "PHONE")]
    assert members[0].livekit_service_url == "https://rtc"
    assert active_members(state, now_ms=2000 + 5 * 3600 * 1000, exclude_user="@emma:x") == []


def test_speech_text_cleanup():
    assert clean_for_speech("**Lights** are on. See https://x.y/z") == "Lights are on. See a link"
    parts = split_sentences("I'm Emma, your assistant who can control the house and look things up online. Sure. Done!")
    assert parts[0] == "I'm Emma,"
    assert split_sentences("11:48 AM") == ["11:48 AM"]
    assert WhisperSTT.is_noise(" Thank you. ") and not WhisperSTT.is_noise("turn on the lights")


VAD_MODEL = os.environ.get("EMMA_VAD_MODEL", str(HERE / "silero_vad.onnx"))


@pytest.mark.skipif(not Path(VAD_MODEL).exists(), reason="no Silero model")
def test_pipeline_turn_taking_with_fakes():
    """Speech then silence -> one request; Emma 'answers' through the fake voice."""
    from emma_call.config import CallConfig
    from emma_call.pipeline import VoicePipeline
    from emma_call.vad import SileroVAD

    wav = os.environ.get("EMMA_TEST_WAV")
    if not wav:
        pytest.skip("set EMMA_TEST_WAV to a 16 kHz mono speech WAV")
    with wave.open(wav) as w:
        assert w.getframerate() == 16000
        speech = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16)

    heard, asked, spoken = [], [], []

    class FakeSTT:
        async def transcribe(self, pcm):
            heard.append(len(pcm))
            return "what time is it"

    class FakeBrain:
        async def ask(self, text):
            asked.append(text)
            return "It is noon."

    class FakeTTS:
        SAMPLE_RATE = 24000

        async def stream(self, text):
            spoken.append(text)
            yield np.zeros(2400, dtype=np.int16).tobytes()

    class FakeSource:
        async def capture_frame(self, frame):
            pass

        async def wait_for_playout(self):
            pass

        def clear_queue(self):
            pass

    async def run():
        p = VoicePipeline(CallConfig(), SileroVAD(VAD_MODEL), FakeSTT(), FakeBrain(), FakeTTS(), FakeSource())
        silence = np.zeros(16000, dtype=np.int16)
        for block in (silence, speech, silence, silence):
            for i in range(0, len(block), 160):
                p.feed(block[i:i + 160])
        await asyncio.sleep(0.2)
        await p.close()

    asyncio.run(run())
    assert len(heard) == 1 and heard[0] > len(speech)  # one request incl. pre-roll
    assert asked == ["what time is it"] and spoken == ["It is noon."]


def test_websocket_url():
    from emma_call.ha_messages import websocket_url

    assert websocket_url("https://ha.example.org/") == "wss://ha.example.org/api/websocket"
    assert websocket_url("http://10.0.0.2:8123") == "ws://10.0.0.2:8123/api/websocket"


def test_fill_greeting():
    from emma_call.config import fill_greeting

    assert fill_greeting("Hello, {owner}.", "Emma", "Sam") == "Hello, Sam."
    assert fill_greeting("Hello, {owner}.", "Emma", "") == "Hello."
    assert fill_greeting("Hi, it's {name}.", "Emma", "Sam") == "Hi, it's Emma."
    from datetime import datetime

    morning, afternoon, evening, late = (datetime(2026, 1, 1, h) for h in (7, 13, 19, 1))
    assert fill_greeting("{greeting}, {owner}.", "Emma", "Sam", morning) == "Good morning, Sam."
    assert fill_greeting("{greeting}, {owner}.", "Emma", "Sam", afternoon) == "Good afternoon, Sam."
    assert fill_greeting("{greeting}, {owner}.", "Emma", "", evening) == "Good evening."
    assert fill_greeting("{greeting}, {owner}.", "Emma", "Sam", late) == "Good evening, Sam."


def test_with_greeting():
    from datetime import datetime

    from emma_call.clock import with_greeting

    at7 = datetime(2026, 1, 1, 7)
    assert with_greeting("The lamp is on.", "Sam", at7) == "Good morning, Sam. The lamp is on."
    assert with_greeting("Good morning! The lamp is on.", "Sam", at7) == "Good morning! The lamp is on."
    assert with_greeting("Hey Sam, done.", "Sam", at7) == "Hey Sam, done."
    assert with_greeting("Highs of 70 today.", "", at7) == "Good morning. Highs of 70 today."


def test_memory_store(tmp_path):
    from emma_call.config import MemoryConfig
    from emma_call.memory import MemoryStore

    store = MemoryStore(MemoryConfig(dir=str(tmp_path)), "Emma", "Sam")
    store.seed()
    assert store.add_bullets("USER.md", ["Flies a 1946 Cessna 120"]) == ["Flies a 1946 Cessna 120"]
    assert store.add_bullets("USER.md", ["flies a 1946 cessna 120"]) == []  # duplicate
    assert store.add_bullets("MEMORY.md", ["Sam flies a 1946 Cessna 120"]) == []  # already in USER.md
    store.append_log("user", "Turn off the lamp", "text")
    store.append_log("assistant", "Done.", "text")
    ctx = store.context()
    assert ctx["talked_today"] is True and ctx["hours_since_talk"] == 0.0
    assert "Cessna" in ctx["user"] and "Turn off the lamp" in ctx["context"]
    assert store.search("lamp")[0]["text"].startswith("Sam:")
    assert store.remove_bullets("USER.md", ["cessna 120"]) == ["Flies a 1946 Cessna 120"]
    store.add_growth("Shorter answers in the morning")
    assert "Shorter answers" in store.read("SOUL.md")


def _wav_bytes(samples: np.ndarray, rate: int, channels: int = 1) -> bytes:
    import io

    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(channels)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(samples.astype("<i2").tobytes())
    return buf.getvalue()


def test_wav_to_pcm16():
    tone = (np.sin(np.linspace(0, 200 * np.pi, 24000)) * 10000).astype(np.int16)
    # Same rate: samples come through unchanged
    assert wav_to_pcm16(_wav_bytes(tone, 24000), 24000) == tone.astype("<i2").tobytes()
    # 48 kHz -> 24 kHz: half the samples
    out = np.frombuffer(wav_to_pcm16(_wav_bytes(np.repeat(tone, 2), 48000), 24000), dtype="<i2")
    assert len(out) == 24000 and np.abs(out.astype(int) - tone).max() < 50
    # Stereo is mixed down to mono
    stereo = np.stack([tone, tone], axis=1).reshape(-1)
    out = np.frombuffer(wav_to_pcm16(_wav_bytes(stereo, 24000, channels=2), 24000), dtype="<i2")
    assert len(out) == 24000 and np.abs(out.astype(int) - tone).max() <= 1


def test_build_ring_events():
    events = dict(build_ring_events("$member", 1000, 45000))
    note = events["org.matrix.msc4075.rtc.notification"]
    assert note["notification_type"] == "ring" and note["lifetime"] == 45000
    assert note["m.relates_to"] == {"rel_type": "m.reference", "event_id": "$member"}
    assert events["org.matrix.msc4075.call.notify"]["notify_type"] == "ring"
    assert "m.relates_to" not in dict(build_ring_events(None, 1000))["org.matrix.msc4075.rtc.notification"]
