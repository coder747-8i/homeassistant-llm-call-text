"""The three things Emma needs on a call: ears (Whisper), brain (Home Assistant), voice (Kokoro)."""

from __future__ import annotations

import asyncio
import io
import logging
import re
import wave
from collections.abc import AsyncIterator


import aiohttp
import numpy as np
from wyoming.asr import Transcribe, Transcript
from wyoming.audio import AudioChunk, AudioStart, AudioStop
from wyoming.client import AsyncTcpClient

from .config import HomeAssistantConfig, KokoroConfig, WhisperConfig

log = logging.getLogger(__name__)

# What Whisper "hears" in near-silence; never worth sending to the assistant.
_HALLUCINATIONS = {
    "", "you", "thank you", "thanks", "thank you.", "bye", "okay", "uh", "um",
    "thanks for watching", "thank you for watching", "so", ".",
}


class WhisperSTT:
    """Speech to text through a Wyoming faster-whisper server (the one HA uses)."""

    def __init__(self, cfg: WhisperConfig) -> None:
        self.cfg = cfg

    async def transcribe(self, pcm16k: bytes) -> str:
        async with AsyncTcpClient(self.cfg.host, self.cfg.port) as client:
            await client.write_event(Transcribe(language=self.cfg.language).event())
            await client.write_event(AudioStart(rate=16000, width=2, channels=1).event())
            step = 16000 * 2  # 1 s per chunk
            for i in range(0, len(pcm16k), step):
                await client.write_event(
                    AudioChunk(rate=16000, width=2, channels=1, audio=pcm16k[i : i + step]).event()
                )
            await client.write_event(AudioStop().event())
            while True:
                event = await client.read_event()
                if event is None:
                    return ""
                if Transcript.is_type(event.type):
                    return Transcript.from_event(event).text.strip()

    @staticmethod
    def is_noise(text: str) -> bool:
        return re.sub(r"[^a-z .]", "", text.lower()).strip(" .") in _HALLUCINATIONS


async def remember_exchange(http: aiohttp.ClientSession, url: str, channel: str, heard: str, said: str) -> None:
    """Send one exchange to the memory service (best effort)."""
    try:
        async with http.post(f"{url.rstrip('/')}/log", json={"channel": channel, "heard": heard, "said": said},
                             timeout=aiohttp.ClientTimeout(total=5)) as r:
            if r.status != 200:
                log.debug("memory log: HTTP %s", r.status)
    except Exception as err:
        log.debug("memory log failed: %s", err)


async def remember_line(http: aiohttp.ClientSession, url: str, channel: str, who: str, text: str) -> None:
    """Send one line to the memory service (best effort)."""
    try:
        async with http.post(f"{url.rstrip('/')}/log", json={"channel": channel, "who": who, "text": text},
                             timeout=aiohttp.ClientTimeout(total=5)) as r:
            if r.status != 200:
                log.debug("memory log: HTTP %s", r.status)
    except Exception as err:
        log.debug("memory log failed: %s", err)


class HomeAssistantBrain:
    """Sends what you said to Home Assistant's conversation API and returns the answer.

    With local_first, the built-in agent handles plain commands instantly; anything
    it doesn't understand goes to the AI agent (agent_id), which keeps the context
    of the call.
    """

    _FALLBACK_CODES = {"no_intent_match", "no_valid_targets"}

    def __init__(self, cfg: HomeAssistantConfig, session: aiohttp.ClientSession,
                 memory_url: str = "", channel: str = "text") -> None:
        self.cfg = cfg
        self.http = session
        self.conversation_id: str | None = None
        self.memory_url = memory_url
        self.channel = channel

    def new_call(self) -> None:
        self.conversation_id = None

    async def _process(self, text: str, agent_id: str, conversation_id: str | None) -> dict:
        body = {"text": text, "language": self.cfg.language, "agent_id": agent_id}
        if conversation_id:
            body["conversation_id"] = conversation_id
        async with self.http.post(
            f"{self.cfg.url.rstrip('/')}/api/conversation/process",
            json=body,
            headers={"Authorization": f"Bearer {self.cfg.token}"},
            timeout=aiohttp.ClientTimeout(total=self.cfg.timeout_s),
        ) as resp:
            resp.raise_for_status()
            return await resp.json()

    @staticmethod
    def _speech(result: dict) -> str:
        speech = (result.get("response") or {}).get("speech") or {}
        return ((speech.get("plain") or {}).get("speech") or "").strip()

    async def ask(self, text: str) -> str:
        reply = await self._ask(text)
        if self.memory_url:
            asyncio.create_task(self._remember(remember_exchange(self.http, self.memory_url, self.channel, text, reply)))
        return reply

    def note_call_started(self) -> None:
        """Tell memory a call began, so she doesn't greet again when you start talking."""
        if self.memory_url:
            asyncio.create_task(self._remember(remember_line(self.http, self.memory_url, "call", "user", "(called)")))

    async def _remember(self, logging_done) -> None:
        await logging_done
        if not self.cfg.memory_sensor:
            return
        try:  # Home Assistant otherwise only rereads memory once a minute
            async with self.http.post(
                f"{self.cfg.url.rstrip('/')}/api/services/homeassistant/update_entity",
                json={"entity_id": self.cfg.memory_sensor},
                headers={"Authorization": f"Bearer {self.cfg.token}"}, timeout=aiohttp.ClientTimeout(total=10),
            ) as r:
                if r.status != 200:
                    log.debug("memory sensor refresh: HTTP %s", r.status)
        except Exception as err:
            log.debug("memory sensor refresh failed: %s", err)

    async def _ask(self, text: str) -> str:
        cfg = self.cfg
        if cfg.local_first and cfg.agent_id != "conversation.home_assistant":
            result = await self._process(text, "conversation.home_assistant", None)
            response = result.get("response") or {}
            code = (response.get("data") or {}).get("code")
            if not (response.get("response_type") == "error" and code in self._FALLBACK_CODES):
                log.info("handled by built-in agent")
                return self._speech(result)
        result = await self._process(text, cfg.agent_id, self.conversation_id)
        self.conversation_id = result.get("conversation_id") or self.conversation_id
        return self._speech(result)


def clean_for_speech(text: str) -> str:
    """Strip markdown and links so the voice doesn't read symbols aloud."""
    text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)  # [label](url)
    text = re.sub(r"https?://\S+", "a link", text)
    text = re.sub(r"[*_#`>|~]+", "", text)
    text = re.sub(r"^\s*[-•]\s+", "", text, flags=re.M)
    return re.sub(r"\s+", " ", text).strip()


def split_sentences(text: str, min_len: int = 25) -> list[str]:
    """Split into sentences, joining very short ones so the voice keeps a natural flow.

    A long first sentence is cut at its first comma, so Emma starts talking sooner.
    """
    raw = [p.strip() for p in re.split(r"(?<=[.!?;:])\s+", text) if p.strip()]
    parts: list[str] = []
    for piece in raw:
        if parts and len(parts[-1]) < min_len:
            parts[-1] = f"{parts[-1]} {piece}"
        else:
            parts.append(piece)
    if parts and len(parts[0]) > 50:
        comma = parts[0].find(", ", 5, 80)
        if comma != -1:
            parts[0:1] = [parts[0][: comma + 1], parts[0][comma + 2 :]]
    return parts


class KokoroTTS:
    """Text to speech through an OpenAI-style /audio/speech endpoint (Kokoro, Chatterbox...).

    Yields 16-bit mono PCM at SAMPLE_RATE. Kokoro streams raw PCM; engines that only send whole
    WAV files (response_format "wav") are decoded and resampled to SAMPLE_RATE if needed.
    """

    SAMPLE_RATE = 24000

    def __init__(self, cfg: KokoroConfig, session: aiohttp.ClientSession) -> None:
        self.cfg = cfg
        self.http = session

    async def stream(self, text: str) -> AsyncIterator[bytes]:
        wav = self.cfg.response_format == "wav"
        body = {
            "model": self.cfg.model,
            "input": text,
            "voice": self.cfg.voice,
            "response_format": "wav" if wav else "pcm",
            "speed": self.cfg.speed,
        }
        if not wav:
            body["stream"] = True
        async with self.http.post(
            f"{self.cfg.url.rstrip('/')}/audio/speech",
            json=body,
            timeout=aiohttp.ClientTimeout(total=120, sock_read=60),
        ) as resp:
            resp.raise_for_status()
            if wav:
                pcm = wav_to_pcm16(await resp.read(), self.SAMPLE_RATE)
                for i in range(0, len(pcm), 4800):
                    yield pcm[i:i + 4800]
                return
            leftover = b""
            async for chunk in resp.content.iter_chunked(4800):
                data = leftover + chunk
                cut = len(data) - (len(data) % 2)  # keep whole 16-bit samples
                leftover = data[cut:]
                if cut:
                    yield data[:cut]


def wav_to_pcm16(data: bytes, rate: int) -> bytes:
    """A WAV file -> 16-bit mono PCM at `rate` (mixes stereo down, resamples linearly)."""
    with wave.open(io.BytesIO(data), "rb") as w:
        channels, width, src_rate = w.getnchannels(), w.getsampwidth(), w.getframerate()
        frames = w.readframes(w.getnframes())
    if width == 2 and channels == 1 and src_rate == rate:
        return frames[: len(frames) - len(frames) % 2]
    if width == 2:
        audio = np.frombuffer(frames, dtype="<i2").astype(np.float32) / 32768.0
    elif width == 4:
        audio = np.frombuffer(frames, dtype="<i4").astype(np.float32) / 2147483648.0
    elif width == 1:
        audio = (np.frombuffer(frames, dtype=np.uint8).astype(np.float32) - 128.0) / 128.0
    else:
        raise ValueError(f"unsupported WAV sample width: {width}")
    if channels > 1:
        audio = audio[: len(audio) - len(audio) % channels].reshape(-1, channels).mean(axis=1)
    if src_rate != rate and len(audio):
        n = int(round(len(audio) * rate / src_rate))
        audio = np.interp(np.linspace(0, len(audio) - 1, n), np.arange(len(audio)), audio)
    return (np.clip(audio, -1.0, 1.0) * 32767.0).astype("<i2").tobytes()
