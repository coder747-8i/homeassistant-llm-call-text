"""The conversation loop on a call: listen -> Whisper -> Home Assistant -> Kokoro -> speak.

Turn-taking:
  * Silero VAD marks speech in 32 ms chunks.
  * After `end_silence_ms` of quiet, what you said is sent off.
  * If you start talking again while Emma is still thinking, the request is
    cancelled and your new words are joined onto the old ones (so a pause
    mid-sentence doesn't split your request in two).
  * If you talk over Emma for `barge_in_ms`, she stops and listens.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import deque

import numpy as np
from livekit import rtc

from .config import CallConfig
from .services import HomeAssistantBrain, KokoroTTS, WhisperSTT, clean_for_speech, split_sentences
from .vad import CHUNK_SAMPLES, SAMPLE_RATE, SileroVAD

log = logging.getLogger(__name__)

_CHUNK_MS = CHUNK_SAMPLES * 1000 // SAMPLE_RATE  # 32
_START_MS = 96  # this much speech starts an utterance
_PREROLL_CHUNKS = 10  # keep ~320 ms before the detected start
_OUT_FRAME = KokoroTTS.SAMPLE_RATE // 100  # 10 ms frames


class VoicePipeline:
    def __init__(
        self,
        cfg: CallConfig,
        vad: SileroVAD,
        stt: WhisperSTT,
        brain: HomeAssistantBrain,
        tts: KokoroTTS,
        source: rtc.AudioSource,
    ) -> None:
        self.cfg = cfg
        self.vad = vad
        self.stt = stt
        self.brain = brain
        self.tts = tts
        self.source = source

        self._buf = np.zeros(0, dtype=np.int16)
        self._preroll: deque[np.ndarray] = deque(maxlen=_PREROLL_CHUNKS)
        self._in_speech = False
        self._speech: list[np.ndarray] = []
        self._run_ms = 0
        self._voiced_ms = 0
        self._silence_ms = 0
        self._started_while_speaking = False

        self._task: asyncio.Task | None = None  # current think-and-answer task
        self._pending_audio = b""  # audio of a request whose answer hasn't started yet
        self._speaking = False
        self._readers: dict[str, asyncio.Task] = {}
        self._closed = False

    # ---------- audio in ----------
    def listen_to(self, key: str, track: rtc.Track) -> None:
        if key in self._readers or self._closed:
            return
        if self._readers:
            log.info("already listening to someone; ignoring extra audio from %s", key)
            return
        self.vad.reset()
        self._readers[key] = asyncio.create_task(self._read(key, track))
        log.info("listening to %s", key)

    def stop_listening(self, key: str) -> None:
        task = self._readers.pop(key, None)
        if task:
            task.cancel()

    async def _read(self, key: str, track: rtc.Track) -> None:
        stream = rtc.AudioStream(track, sample_rate=SAMPLE_RATE, num_channels=1)
        try:
            async for event in stream:
                self.feed(np.frombuffer(event.frame.data, dtype=np.int16))
        except asyncio.CancelledError:
            pass
        finally:
            await stream.aclose()
            self._readers.pop(key, None)

    def feed(self, samples: np.ndarray) -> None:
        self._buf = np.concatenate([self._buf, samples])
        while len(self._buf) >= CHUNK_SAMPLES:
            chunk, self._buf = self._buf[:CHUNK_SAMPLES], self._buf[CHUNK_SAMPLES:]
            self._on_chunk(chunk)

    def _on_chunk(self, chunk: np.ndarray) -> None:
        cfg = self.cfg
        prob = self.vad(chunk)
        is_speech = prob >= cfg.vad_threshold
        is_quiet = prob < max(0.05, cfg.vad_threshold - 0.15)

        if not self._in_speech:
            self._preroll.append(chunk)
            self._run_ms = self._run_ms + _CHUNK_MS if is_speech else 0
            if self._run_ms >= _START_MS:
                self._begin_utterance()
            return

        self._speech.append(chunk)
        if is_speech:
            self._voiced_ms += _CHUNK_MS
            self._silence_ms = 0
        elif is_quiet:
            self._silence_ms += _CHUNK_MS

        if self._speaking and self._started_while_speaking:
            if cfg.barge_in and self._voiced_ms >= cfg.barge_in_ms:
                log.info("barge-in: you talked over Emma, she stops")
                self._interrupt()
                self._started_while_speaking = False

        duration_s = len(self._speech) * _CHUNK_MS / 1000
        if self._silence_ms >= cfg.end_silence_ms or duration_s >= cfg.max_utterance_s:
            self._end_utterance()

    def _begin_utterance(self) -> None:
        self._in_speech = True
        self._speech = list(self._preroll)
        self._preroll.clear()
        self._voiced_ms = self._run_ms
        self._silence_ms = 0
        self._started_while_speaking = self._speaking
        # Still thinking about your last request? Hold it and wait for the rest.
        if self._task and not self._task.done() and not self._speaking:
            log.info("you kept talking; waiting for the rest before answering")
            self._task.cancel()

    def _end_utterance(self) -> None:
        self._in_speech = False
        self._run_ms = 0
        audio = np.concatenate(self._speech).tobytes() if self._speech else b""
        self._speech = []
        if self._started_while_speaking and self._speaking:
            return  # Emma's own voice or a short "mm-hm" over her: ignore
        voiced_enough = self._voiced_ms >= self.cfg.min_speech_ms
        if not voiced_enough and not self._pending_audio:
            return
        full = self._pending_audio + (audio if voiced_enough else b"")
        self._start_task(self._respond(full))

    # ---------- answering ----------
    def _start_task(self, coro) -> None:
        if self._closed:
            coro.close()
            return
        if self._task and not self._task.done():
            self._task.cancel()
        self._task = asyncio.create_task(coro)

    def _interrupt(self) -> None:
        if self._task and not self._task.done():
            self._task.cancel()
        self.source.clear_queue()
        self._speaking = False

    async def _respond(self, pcm: bytes) -> None:
        self._pending_audio = pcm
        t0 = time.monotonic()
        try:
            text = await self.stt.transcribe(pcm)
        except asyncio.CancelledError:
            raise
        except Exception as err:
            log.error("Whisper failed: %s", err)
            self._pending_audio = b""
            await self._say("Sorry, I couldn't hear that properly.")
            return
        t1 = time.monotonic()
        if WhisperSTT.is_noise(text):
            log.info("heard only noise (%r), ignoring", text)
            self._pending_audio = b""
            return
        log.info("you said: %s  (whisper %.1fs)", text, t1 - t0)
        try:
            reply = await self.brain.ask(text)
        except asyncio.CancelledError:
            raise
        except Exception as err:
            log.error("Home Assistant failed: %s", err)
            reply = self.cfg.goodbye_on_error
        t2 = time.monotonic()
        self._pending_audio = b""  # committed: new speech is a new request now
        log.info("Emma: %s  (home assistant %.1fs)", reply, t2 - t1)
        await self._say(reply, t_start=t0)

    def say(self, text: str) -> None:
        """Speak without a request (greeting)."""
        self._start_task(self._say(text))

    async def _say(self, text: str, t_start: float | None = None) -> None:
        parts = split_sentences(clean_for_speech(text))
        if not parts:
            return
        self._speaking = True
        # Voice sentence by sentence: the first one plays while the rest are made.
        queue: asyncio.Queue[bytes | None] = asyncio.Queue()

        async def produce() -> None:
            try:
                for part in parts:
                    async for pcm in self.tts.stream(part):
                        await queue.put(pcm)
            except Exception as err:
                log.error("Kokoro failed: %s", err)
            finally:
                await queue.put(None)

        producer = asyncio.create_task(produce())
        first = True
        try:
            while (pcm := await queue.get()) is not None:
                samples = np.frombuffer(pcm, dtype=np.int16)
                if first and t_start is not None:
                    log.info("first words %.1fs after you stopped talking",
                             time.monotonic() - t_start + self.cfg.end_silence_ms / 1000)
                first = False
                for i in range(0, len(samples), _OUT_FRAME):
                    part = samples[i : i + _OUT_FRAME]
                    if len(part) < _OUT_FRAME:
                        part = np.pad(part, (0, _OUT_FRAME - len(part)))
                    await self.source.capture_frame(
                        rtc.AudioFrame(
                            data=part.tobytes(),
                            sample_rate=KokoroTTS.SAMPLE_RATE,
                            num_channels=1,
                            samples_per_channel=_OUT_FRAME,
                        )
                    )
            await self.source.wait_for_playout()
        except asyncio.CancelledError:
            self.source.clear_queue()
            raise
        finally:
            producer.cancel()
            self._speaking = False

    async def close(self) -> None:
        self._closed = True
        tasks = list(self._readers.values())
        if self._task:
            tasks.append(self._task)
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
