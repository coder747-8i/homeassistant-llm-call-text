"""Configuration: one YAML file (keep it chmod 600, it holds secrets)."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

import yaml


@dataclass
class MatrixConfig:
    homeserver: str
    user_id: str
    password: str = ""
    access_token: str = ""
    rooms: list[str] = field(default_factory=list)
    allowed_users: list[str] = field(default_factory=list)
    # Optional: LiveKit JWT service URL. Normally taken from the caller's call
    # membership or the server's .well-known, so leave empty.
    livekit_service_url: str = ""
    device_name: str = "Emma voice calls"
    verify_ssl: bool = True


@dataclass
class HomeAssistantConfig:
    url: str
    token: str
    # The AI conversation agent (Ollama). Used for anything the built-in
    # agent does not understand.
    agent_id: str = "conversation.home_assistant"
    # Try Home Assistant's built-in, instant agent first (like "prefer local
    # intents" in a voice pipeline). Falls back to agent_id when it doesn't match.
    local_first: bool = True
    language: str = "en"
    timeout_s: float = 60.0
    # Home Assistant automations can message you through the bot by firing this event
    # (event_data: message, optional to). Empty = don't listen. Needs an admin token.
    message_event: str = "emma_call_message"
    # The sensor that carries Emma's memory into her instructions. The bot refreshes it after each
    # exchange so she knows right away that you've already talked today. Empty = don't refresh.
    memory_sensor: str = "sensor.emma_memory"


@dataclass
class WhisperConfig:
    host: str = "127.0.0.1"
    port: int = 10300
    language: str = "en"


@dataclass
class KokoroConfig:
    url: str = "http://127.0.0.1:8880/v1"
    model: str = "kokoro"
    voice: str = "bf_isabella"
    speed: float = 1.0
    # "pcm" streams raw audio (Kokoro). "wav" for engines that only send whole WAV files (Chatterbox).
    response_format: str = "pcm"


@dataclass
class CallConfig:
    # Answer Element Call voice calls.
    enabled: bool = True
    # Said when the bot answers a call. {greeting} = "Good morning" / "Good afternoon" /
    # "Good evening" for the time of the call, {owner} = text.owner_name, {name} = the assistant's name.
    greeting: str = "{greeting}, {owner}."
    goodbye_on_error: str = "Sorry, I can't reach Home Assistant right now."
    # Silero VAD: speech probability needed to count a 32 ms chunk as speech.
    vad_threshold: float = 0.5
    # How long you must be quiet before Emma treats your sentence as finished.
    end_silence_ms: int = 700
    # Ignore blips shorter than this.
    min_speech_ms: int = 250
    # Longest single request.
    max_utterance_s: float = 20.0
    # Talking over Emma stops her (needs echo cancellation on the phone, which
    # Element X has).
    barge_in: bool = True
    barge_in_ms: int = 350
    # Leave the call when no other participant is connected for this long.
    alone_timeout_s: float = 20.0
    # Emma calling you (a Home Assistant message with call: true): how long she rings before
    # giving up and texting the message instead, and what she says first when you pick up.
    ring_timeout_s: float = 45.0
    call_intro: str = "Hi {owner}, it's {name}."


@dataclass
class TextConfig:
    # Answer text messages in the bot's rooms.
    enabled: bool = True
    # Shown when Home Assistant can't be reached.
    error_reply: str = "Sorry, I can't reach Home Assistant right now."
    # Whose assistant this is, for the reply to strangers ("an AI assistant for Sam").
    owner_name: str = ""
    # Home Assistant script that gets your reply when you answer a relayed question (swipe-reply in Element).
    answer_script: str = "answer_claude"
    # The first time you write each day, the reply opens with "Good morning, {owner_name}."
    # (or afternoon / evening), unless Emma already greeted you herself.
    greet_first_message: bool = True
    # Sent to anyone not in allowed_users who invites the bot to a chat (at most once an hour
    # each), before it leaves. {name} = assistant's name, {owner} = owner_name. Empty = don't reply.
    stranger_reply: str = (
        "Hi, I'm {name}, an AI assistant for {owner}. I'm private, so I can't talk to you. Sorry!"
    )


@dataclass
class MemoryConfig:
    # Long-term memory (see emma_call/memory.py). Runs as the emma-memory service.
    enabled: bool = True
    # Where the bot sends conversations to remember.
    url: str = "http://127.0.0.1:8890"
    listen_host: str = "0.0.0.0"
    port: int = 8890
    dir: str = "/var/lib/emma/memory"
    # The local model that reflects every night (empty = whichever model Ollama has loaded).
    ollama_url: str = "http://127.0.0.1:11434"
    model: str = ""
    num_ctx: int = 16384
    reflect_at: str = "03:30"
    # Also learn from Home Assistant's calendars and to-do lists at night.
    read_home: bool = True
    # Size limits (characters) of what goes into the assistant's instructions.
    soul_chars: int = 2500
    user_chars: int = 2500
    memory_chars: int = 2500
    context_chars: int = 2500
    growth_chars: int = 700


def fill_greeting(template: str, name: str, owner: str, now: datetime | None = None) -> str:
    """'{greeting}, {owner}.' -> 'Good morning, Sam.' (or just 'Good morning.' with no owner name)."""
    from .clock import good_time

    text = template.replace("{greeting}", good_time(now)).replace("{name}", name).replace("{owner}", owner or "")
    for gap in (", .", ",.", " .", ", !", " !", ", ?"):
        text = text.replace(gap, gap[-1])
    return " ".join(text.split())


@dataclass
class Config:
    matrix: MatrixConfig
    home_assistant: HomeAssistantConfig
    whisper: WhisperConfig = field(default_factory=WhisperConfig)
    kokoro: KokoroConfig = field(default_factory=KokoroConfig)
    call: CallConfig = field(default_factory=CallConfig)
    text: TextConfig = field(default_factory=TextConfig)
    memory: MemoryConfig = field(default_factory=MemoryConfig)
    name: str = "Emma"
    # The home's time zone, like "Europe/London". Empty = ask Home Assistant.
    timezone: str = ""
    state_dir: str = "/var/lib/emma-call"
    vad_model: str = "/opt/emma/models/silero_vad.onnx"
    log_level: str = "INFO"


def _section(cls: type, data: dict[str, Any] | None, name: str) -> Any:
    data = dict(data or {})
    known = set(cls.__dataclass_fields__)
    unknown = set(data) - known
    if unknown:
        raise ValueError(f"Unknown setting(s) in '{name}': {', '.join(sorted(unknown))}")
    return cls(**data)


def load_config(path: str | Path) -> Config:
    raw = yaml.safe_load(Path(path).read_text()) or {}
    for required in ("matrix", "home_assistant"):
        if required not in raw:
            raise ValueError(f"Config is missing the '{required}' section")
    cfg = Config(
        matrix=_section(MatrixConfig, raw.get("matrix"), "matrix"),
        home_assistant=_section(HomeAssistantConfig, raw.get("home_assistant"), "home_assistant"),
        whisper=_section(WhisperConfig, raw.get("whisper"), "whisper"),
        kokoro=_section(KokoroConfig, raw.get("kokoro"), "kokoro"),
        call=_section(CallConfig, raw.get("call"), "call"),
        text=_section(TextConfig, raw.get("text"), "text"),
        memory=_section(MemoryConfig, raw.get("memory"), "memory"),
        name=raw.get("name", "Emma"),
        timezone=raw.get("timezone", ""),
        state_dir=raw.get("state_dir", "/var/lib/emma-call"),
        vad_model=raw.get("vad_model", "/opt/emma/models/silero_vad.onnx"),
        log_level=raw.get("log_level", "INFO"),
    )
    m = cfg.matrix
    if not (m.password or m.access_token):
        raise ValueError("matrix: set either password or access_token")
    if not m.allowed_users:
        raise ValueError("matrix.allowed_users: list the Matrix IDs allowed to talk to the bot")
    return cfg
