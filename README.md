# emma-call

**Text and call your Home Assistant assistant from Element X.**

emma-call is a Matrix bot that turns your Home Assistant Assist agent (built-in, Ollama, OpenAI, anything)
into a contact you can **message** and **phone** from Element X or any Element Call client. It
runs natively on Debian, with no Docker.

- **Text it:** "turn off the kitchen lights", "what's the weather tomorrow?". It shows a typing indicator, replies in your chat and remembers the conversation.
- **Call it:** press call in the chat, talk, and it answers out loud. It listens with Whisper, thinks with Home Assistant, speaks with Kokoro, and you can interrupt it.
- **Fast commands:** plain commands go to Home Assistant's built-in agent first and run instantly; everything else goes to your AI agent.
- **Messages from Home Assistant:** automations can send you a chat message from the bot ("You have 2 tasks today…").
- **Locked down:** only Matrix IDs you list can talk to it. Anyone else who invites it gets one polite reply ("I'm an AI assistant for Sam, I can't talk to you") and it leaves.
- **Easy setup:** `sudo emma-call setup` asks for your server, the bot's login and your Home Assistant token, checks each one, and the bot reaches out to you with a direct chat.

```
Element X ──text──▶ Matrix ──▶ emma-call ──▶ Home Assistant (conversation API) ──▶ reply
Element X ──call──▶ LiveKit ──▶ emma-call: Silero VAD ▶ Whisper ▶ Home Assistant ▶ Kokoro ──▶ voice
```

## Requirements

| | |
|---|---|
| OS | Debian 12/13 or Ubuntu 24.04+ (a Proxmox LXC works; nesting not needed) |
| Matrix | Any homeserver for texting. **Calls** need Element Call support (MatrixRTC: LiveKit + lk-jwt-service), as in Element Server Suite (ESS), matrix-docker-ansible-deploy, etc. |
| Home Assistant | URL + long-lived access token |
| Hardware | 2 GB RAM for text only; ~6 GB and 4+ CPU cores for calls (Whisper + Kokoro run on the CPU) |

## Install

```bash
git clone https://github.com/coder747-8i/homeassistant-llm-call-text.git
cd homeassistant-llm-call-text
sudo ./install.sh
```

The installer sets up emma-call, Whisper (speech to text) and Kokoro (voice), then starts the setup
questions:

1. Assistant's name (default *Emma*)
2. Matrix server address
3. Bot username + password: create the account in Element first (an access token works too, for servers without password login)
4. Your Matrix ID (and anyone else allowed)
5. Home Assistant URL + token, and which conversation agent answers
6. Voice calls on or off
7. The bot sends you a direct chat (under the name you chose): accept the invite in Element X.

Then message the bot, or press **call**.

Run `sudo emma-call setup` again any time to change something.
`sudo emma-call new-chat` sets the bot's display name and opens a fresh direct chat with you.

### Extras: a full local voice box

```bash
sudo ./install.sh all
```

This also installs Ollama (local AI on your GPU), SearXNG (private web search for the AI), a
Wyoming voice bridge so Home Assistant's own voice assistant can use the Kokoro voice, and a
firewall that only allows those ports over Tailscale.

| Service | What | Port |
|---|---|---|
| `emma-call` | The bot | outbound only |
| `emma-whisper` | Speech to text (Wyoming) | 10300 |
| `emma-kokoro` | Voice engine | 127.0.0.1:8880 |
| `emma-chatterbox` | Optional GPU voice engine (see below) | 127.0.0.1:8881 |
| `emma-voice-bridge` | Emma's voice for Home Assistant (Wyoming) | 10310 |
| `emma-searxng` | Web search (JSON) | 8888 |
| `ollama` | AI | 11434 |

`./check.sh` shows what's running.

### A more natural voice (GPU)

Kokoro is small and fast on the CPU. If the box has an NVIDIA GPU with about 3 GB to spare,
[Chatterbox Turbo](https://github.com/resemble-ai/chatterbox) sounds a lot more like a real person
(breaths, natural rhythm, even `[laugh]` and `[chuckle]`):

```bash
sudo ./install.sh chatterbox        # first start downloads the model, give it a few minutes
emma-voice                          # lists the voices (Abigail, Alice, Emily, Olivia, ...)
sudo emma-voice chatterbox Emily    # calls + Home Assistant now use it
```

Then pick the same voice in Home Assistant under *Settings → Voice assistants → Emma →
Text-to-speech*. To go back: `sudo emma-voice kokoro bf_isabella`. Any 10-20 s WAV clip you have
the rights to can be a voice too: drop it in `/opt/emma/chatterbox/voices/`.

It uses the CUDA 12.1 build of PyTorch, which still supports older cards like the GTX 10 series.
Chatterbox makes a whole sentence before sending it, so each sentence starts a moment later than
with Kokoro; Emma speaks sentence by sentence, so only the first one waits.

## Messages from Home Assistant

Any automation or script can send you a chat message from the bot by firing an event:

```yaml
- event: emma_call_message
  event_data:
    message: "The garage door has been open for 30 minutes."
    # title: "Garage"           optional first line
    # to: "@you:example.org"    optional; must be in allowed_users (default: the first one)
    # call: true                optional; she phones you instead (see below)
```

With `call: true` the bot **calls you**: your phone rings in Element X, and when you pick up she
says the message and then carries on like any call, so you can answer or ask her things. If you
don't pick up within `call.ring_timeout_s` (45 s) she texts the message instead. Use it for "call
me at 7", or in any automation ("call me if the alarm goes off").

The bot listens over its own websocket to Home Assistant (outbound, nothing to open), reconnects by
itself, and posts in your direct chat, so Element X notifies you. The token must belong to a
Home Assistant administrator. Change the event name with `home_assistant.message_event`, or set it to `""` to turn this off.

[`extras/home-assistant-tasks`](extras/home-assistant-tasks) has a ready-made example: a calendar
tool, a task tool with due dates, and a morning message when tasks are due.
[`extras/home-assistant-timers`](extras/home-assistant-timers) adds timers that work from chat and calls
and message you when they finish (Home Assistant's own timers only work on voice devices).
[`extras/home-assistant-admin-tools`](extras/home-assistant-admin-tools) gives it the run of Home Assistant
(home summary, control anything, one-time and repeating scheduled actions, managing automations) and a
webhook so Claude Code can message you through the bot when it finishes something.

## Memory

The `emma-memory` service (installed with the bot) gives the assistant a long-term memory, kept as Markdown next to the
model in `/var/lib/emma/memory/`:

| File | What it is |
|---|---|
| `SOUL.md` | Who the assistant is and how it talks. Edit it freely; it adds lines under "How I've grown" |
| `USER.md` | What it knows about you |
| `MEMORY.md` | Its notes: the home, people, ongoing things, follow-ups |
| `CONTEXT.md` | Short-term memory: today's conversations, cleared every night |
| `journal/` | A diary entry per day, written by the assistant |
| `logs/` | Every conversation word for word (searchable with *Recall*) |
| `history/` | A copy of the files before each nightly change |

Every conversation (text, calls, and the messages it sends you) is logged. Every night at 03:30 the local model
reads the day, adds new facts about you and the home, removes outdated ones, writes the journal, notes how it should
talk differently, merges notes that outgrow their budget, and clears `CONTEXT.md`, so a small model's context never
fills up. Home Assistant reads `GET /context` every minute and puts it in the agent's instructions (see
[`extras/home-assistant-admin-tools`](extras/home-assistant-admin-tools)). `curl -X POST localhost:8890/reflect`
runs the reflection by hand. Settings: `memory:` in the config (see the example).

## Good morning, good afternoon, good evening

The assistant keeps track of the time of day in the home's time zone (`timezone:` in the config, or Home
Assistant's). A call always opens with the right one ("Good afternoon, Sam."), and the first text message of
the day gets it in front of the reply. The memory service tells Home Assistant whether you've talked yet today
(`talked_today`, `last_talk`), so voice through the Home Assistant app greets you the same way, once.

## Optional: let it read your logs

[`extras/home-assistant-read-logs`](extras/home-assistant-read-logs) adds a **Read logs** tool to Home Assistant,
so you can ask *"any errors today?"* or *"why is the lock offline?"* by text, voice or call.

## Optional: calls on the same network as the call server

If calls fail with `wait_pc_connection timed out` and the bot sits on the same network as LiveKit,
see [`extras/hairpin-nat`](extras/hairpin-nat).

## Notes

- **Chats must be unencrypted.** The bot can't read encrypted chats, so it starts its own unencrypted direct chat with you (at setup, and on start-up if it has none). Element X encrypts every chat *you* create, so if you invite the bot to one, it sends you its own direct chat instead and leaves. Only people in `allowed_users` get these invites. Calls in unencrypted chats are unencrypted too, so your server sees the audio.
- **Name:** the bot's display name always follows the assistant name from setup.
- **Calls** work with clients that use Element Call: Element X, Element Web/Desktop with Element Call, Cinny. Legacy 1:1 VoIP calls aren't supported.
- **Security:** anyone in `allowed_users` can do whatever your Home Assistant agent can, including unlocking doors if those are exposed to Assist. Keep the list short.
- Settings live in `/etc/emma/emma-call.yaml` (see `config/emma-call.yaml.example`), and logs in `journalctl -u emma-call -f`.

## Troubleshooting

| Symptom | Fix |
|---|---|
| Bot doesn't reply to texts | `journalctl -u emma-call`; check that you're in `allowed_users` and the chat isn't encrypted |
| Login fails on ESS / MAS | Use an access token: `mas-cli manage issue-compatibility-token <bot>` |
| Call button missing | Chat created outside the bot: let members send `org.matrix.msc3401.call.member` (the bot's own chats already do) |
| Only a video-call button | Element X shows the audio button only in chats it treats as a direct chat (try `sudo emma-call new-chat`). The video button starts the same call: turn your camera off. |
| Bot joins the call but is silent | `systemctl status emma-kokoro` |
| Call times out (`wait_pc_connection`) | Router can't loop back to its public IP: [`extras/hairpin-nat`](extras/hairpin-nat) |
| Bot can't hear you | `systemctl status emma-whisper` |
| "can't reach Home Assistant" | URL/token in setup; network path to Home Assistant |

## Development

```bash
uv venv && uv pip install -e . pytest
pytest tests/
python tools/fake_caller.py --help     # end-to-end call test against a dev Matrix + LiveKit stack
uv build                               # wheel in dist/
```

## Credits

The Element Call join flow follows [MindRoom](https://github.com/mindroom-ai/mindroom) (Apache-2.0).
Built on [matrix-nio](https://github.com/matrix-nio/matrix-nio), [LiveKit](https://github.com/livekit/python-sdks),
[Kokoro-FastAPI](https://github.com/remsky/Kokoro-FastAPI), [wyoming-faster-whisper](https://github.com/rhasspy/wyoming-faster-whisper),
[wyoming_openai](https://github.com/roryeckel/wyoming_openai), [Silero VAD](https://github.com/snakers4/silero-vad) and [SearXNG](https://github.com/searxng/searxng).

This project was built with AI assistance.

License: Apache-2.0
