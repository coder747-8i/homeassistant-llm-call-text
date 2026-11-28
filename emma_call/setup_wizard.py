"""`emma-call setup`: answer a few questions in the terminal, get a working bot.

Checks every answer as it goes (Matrix login, Home Assistant token, voice services),
creates a private unencrypted room with you, writes the config and starts the service.
"""

from __future__ import annotations

import asyncio
import getpass
import grp
import json
import os
import pwd
import re
import shutil
import subprocess
import sys
from pathlib import Path

import aiohttp
import nio
import yaml

from .rtc_events import CALL_MEMBER_EVENT_TYPE

SERVICE_USER = "emma"
STATE_DIR = "/var/lib/emma/emma-call"

B, G, Y, R, X = "\033[1m", "\033[32m", "\033[33m", "\033[31m", "\033[0m"


def ok(msg: str) -> None:
    print(f"  {G}✓{X} {msg}")


def warn(msg: str) -> None:
    print(f"  {Y}!{X} {msg}")


def fail(msg: str) -> None:
    print(f"  {R}✗{X} {msg}")


def ask(question: str, default: str = "", secret: bool = False) -> str:
    hint = f" [{default}]" if default and not secret else ""
    while True:
        prompt = f"{B}{question}{X}{hint}: "
        sys.stdout.flush()
        answer = (getpass.getpass(prompt) if secret else input(prompt)).strip()
        if answer or default:
            return answer or default
        print("  (needed)")


def yes(question: str, default: bool = True) -> bool:
    d = "Y/n" if default else "y/N"
    answer = input(f"{B}{question}{X} [{d}]: ").strip().lower()
    return default if not answer else answer.startswith("y")


def load_existing(path: Path) -> dict:
    try:
        return yaml.safe_load(path.read_text()) or {}
    except (OSError, yaml.YAMLError):
        return {}


# ---------------------------------------------------------------- Matrix
async def find_homeserver(http: aiohttp.ClientSession, address: str) -> str | None:
    """Turn 'example.com' / 'matrix.example.com' / a URL into the client API base URL."""
    address = address.strip().rstrip("/")
    candidates = []
    if address.startswith(("http://", "https://")):
        candidates.append(address)
        host = re.sub(r"^https?://", "", address).split("/")[0]
    else:
        host = address
        candidates.append(f"https://{address}")
    # .well-known on the server name can point somewhere else
    try:
        async with http.get(f"https://{host}/.well-known/matrix/client", timeout=aiohttp.ClientTimeout(total=10)) as r:
            if r.status == 200:
                base = ((await r.json(content_type=None)).get("m.homeserver") or {}).get("base_url")
                if base:
                    candidates.insert(0, base.rstrip("/"))
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
        pass
    for base in candidates:
        try:
            async with http.get(f"{base}/_matrix/client/versions", timeout=aiohttp.ClientTimeout(total=10)) as r:
                if r.status == 200 and "versions" in await r.json(content_type=None):
                    return base
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
            continue
    return None


async def has_call_support(http: aiohttp.ClientSession, server_name: str, base: str) -> bool:
    for url in (f"https://{server_name}/.well-known/matrix/client", f"{base}/.well-known/matrix/client"):
        try:
            async with http.get(url, timeout=aiohttp.ClientTimeout(total=10)) as r:
                if r.status == 200 and (await r.json(content_type=None)).get("org.matrix.msc4143.rtc_foci"):
                    return True
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
            continue
    return False


async def matrix_login(base: str, user: str, password: str, device_name: str) -> nio.AsyncClient | str:
    client = nio.AsyncClient(base, user)
    resp = await client.login(password, device_name=device_name)
    if isinstance(resp, nio.LoginResponse):
        return client
    await client.close()
    return resp.message


async def matrix_token_login(base: str, token: str) -> nio.AsyncClient | str:
    client = nio.AsyncClient(base, "")
    client.access_token = token
    who = await client.whoami()
    if isinstance(who, nio.WhoamiError):
        await client.close()
        return who.message
    client.user_id, client.device_id = who.user_id, who.device_id
    return client


async def create_room(client: nio.AsyncClient, name: str, owner: str) -> str | None:
    resp = await client.room_create(
        name=name,
        topic=f"Text or call {name}, your Home Assistant assistant",
        invite=[owner],
        is_direct=True,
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
        fail(f"could not create the room: {resp.message}")
        return None
    return resp.room_id


# ---------------------------------------------------------------- Home Assistant
async def check_ha(http: aiohttp.ClientSession, url: str, token: str) -> list[tuple[str, str]] | str:
    headers = {"Authorization": f"Bearer {token}"}
    try:
        async with http.get(f"{url}/api/", headers=headers, timeout=aiohttp.ClientTimeout(total=10)) as r:
            if r.status == 401:
                return "the token was rejected"
            if r.status != 200:
                return f"HTTP {r.status}"
        async with http.get(f"{url}/api/states", headers=headers, timeout=aiohttp.ClientTimeout(total=20)) as r:
            states = await r.json()
    except (aiohttp.ClientError, asyncio.TimeoutError) as err:
        return f"can't connect ({err.__class__.__name__})"
    agents = [
        (s["entity_id"], (s.get("attributes") or {}).get("friendly_name", s["entity_id"]))
        for s in states
        if s["entity_id"].startswith("conversation.")
    ]
    return agents or [("conversation.home_assistant", "Home Assistant")]


async def check_tcp(host: str, port: int) -> bool:
    try:
        _, writer = await asyncio.wait_for(asyncio.open_connection(host, port), 5)
        writer.close()
        return True
    except (OSError, asyncio.TimeoutError):
        return False


async def check_kokoro(http: aiohttp.ClientSession, url: str, voice: str) -> str | None:
    try:
        async with http.get(f"{url.rstrip('/')}/audio/voices", timeout=aiohttp.ClientTimeout(total=10)) as r:
            raw = (await r.json(content_type=None)).get("voices", [])
            voices = [v.get("id") if isinstance(v, dict) else v for v in raw]
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
        return "not reachable"
    return None if voice in voices else f"voice '{voice}' not found (have: {', '.join(voices[:8])}...)"


# ---------------------------------------------------------------- files / service
def write_config(path: Path, cfg: dict) -> None:
    header = (
        "# emma-call config, written by 'emma-call setup'. Holds secrets: keep it private.\n"
        "# Edit and run 'systemctl restart emma-call', or run 'emma-call setup' again.\n"
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(header + yaml.safe_dump(cfg, sort_keys=False, allow_unicode=True))
    os.chmod(tmp, 0o640)
    try:
        os.chown(tmp, 0, grp.getgrnam(SERVICE_USER).gr_gid)
    except (KeyError, PermissionError):
        pass
    tmp.replace(path)


def save_session(state_dir: str, homeserver: str, client: nio.AsyncClient) -> None:
    """Hand the verified login to the service, so it doesn't create another device."""
    d = Path(state_dir)
    d.mkdir(parents=True, exist_ok=True)
    f = d / "session.json"
    f.write_text(json.dumps({
        "homeserver": homeserver, "user_id": client.user_id,
        "device_id": client.device_id, "access_token": client.access_token,
    }))
    os.chmod(f, 0o600)
    try:
        u = pwd.getpwnam(SERVICE_USER)
        for p in (d, f):
            os.chown(p, u.pw_uid, u.pw_gid)
    except (KeyError, PermissionError):
        pass


def restart_service() -> None:
    if not shutil.which("systemctl") or os.geteuid() != 0:
        warn("Start it with:  sudo systemctl enable --now emma-call")
        return
    subprocess.run(["systemctl", "enable", "emma-call"], check=False, capture_output=True)
    r = subprocess.run(["systemctl", "restart", "emma-call"], check=False, capture_output=True, text=True)
    if r.returncode == 0:
        ok("emma-call service started  (logs: journalctl -u emma-call -f)")
    else:
        fail(f"service didn't start: {r.stderr.strip()}  (journalctl -u emma-call)")


# ---------------------------------------------------------------- wizard
async def run_setup(config_path: str) -> int:
    path = Path(config_path)
    old = load_existing(path)
    om, oh = old.get("matrix", {}), old.get("home_assistant", {})
    target = path if path.exists() else path.parent
    while not target.exists():
        target = target.parent
    if not os.access(target, os.W_OK):
        fail(f"can't write {path}. Run with sudo:  sudo emma-call setup")
        return 1

    print(f"\n{B}emma-call setup{X}: text and call your Home Assistant assistant from Element X.")
    print("Press Enter to keep the value in [brackets].\n")

    async with aiohttp.ClientSession() as http:
        # --- assistant name
        name = ask("Assistant's name", old.get("name", "Emma"))

        # --- Matrix server
        print(f"\n{B}1. Matrix (Element) server{X}")
        while True:
            address = ask("Server address (like matrix.example.com)", om.get("homeserver", ""))
            base = await find_homeserver(http, address)
            if base:
                ok(f"found Matrix server at {base}")
                break
            fail("no Matrix server answers there; check the address")

        # --- bot account
        print(f"\n{B}2. The bot's Matrix account{X} (make it in Element first, e.g. @{name.lower()})")
        client: nio.AsyncClient | None = None
        password, token = om.get("password", ""), om.get("access_token", "")
        while client is None:
            user = ask("Bot username (like @emma:example.com)", om.get("user_id", ""))
            if password and yes("Use the saved password?", True):
                pw = password
            else:
                pw = ask("Bot password (hidden)", secret=True)
            result = await matrix_login(base, user, pw, f"{name} (emma-call)")
            if isinstance(result, nio.AsyncClient):
                client, password, token = result, pw, ""
                break
            fail(f"login failed: {result}")
            if yes("Use an access token instead? (needed on ESS/MAS servers without password login)", False):
                print("  Make one on the server:  mas-cli manage issue-compatibility-token <bot-username>")
                tok = ask("Access token (hidden)", secret=True)
                result = await matrix_token_login(base, tok)
                if isinstance(result, nio.AsyncClient):
                    client, token, password = result, tok, ""
                    break
                fail(f"token rejected: {result}")
        ok(f"logged in as {client.user_id}")
        await client.set_displayname(name)
        server_name = client.user_id.split(":", 1)[1]
        if await has_call_support(http, server_name, base):
            ok("server supports Element Call (voice calls will work)")
        else:
            warn("server doesn't advertise Element Call (MatrixRTC); texting works, calls may not")

        # --- who may use it
        print(f"\n{B}3. Who can talk to {name}?{X} ({name} can unlock doors: only list people you trust)")
        default_owner = (om.get("allowed_users") or [""])[0]
        while True:
            owner = ask("Your Matrix ID (like @you:example.com)", default_owner)
            if re.fullmatch(r"@[^:\s]+:\S+", owner):
                break
            fail("that doesn't look like a Matrix ID")
        others = [u.strip() for u in input(
            f"{B}Anyone else?{X} (Matrix IDs separated by commas, Enter = nobody): ").split(",") if u.strip()]
        allowed = [owner] + [u for u in others if u != owner]
        for extra in (om.get("allowed_users") or [])[1:]:
            if extra not in allowed and yes(f"Keep {extra} from the old config?", True):
                allowed.append(extra)

        # --- Home Assistant
        print(f"\n{B}4. Home Assistant{X}")
        while True:
            ha_url = ask("Home Assistant URL", oh.get("url", "http://homeassistant.local:8123")).rstrip("/")
            print("  Token: Home Assistant > your profile > Security > Long-lived access tokens > Create token")
            if oh.get("token") and yes("Use the saved token?", True):
                ha_token = oh["token"]
            else:
                ha_token = ask("Token (hidden)", secret=True)
            agents = await check_ha(http, ha_url, ha_token)
            if isinstance(agents, list):
                ok("Home Assistant answered")
                break
            fail(f"Home Assistant: {agents}")
            oh = {**oh, "token": ""}
        print("  Conversation agents:")
        for i, (eid, fname) in enumerate(agents, 1):
            print(f"    {i}. {fname}  ({eid})")
        default_agent = oh.get("agent_id") or next((e for e, _ in agents if e != "conversation.home_assistant"), agents[0][0])
        default_idx = next((str(i) for i, (e, _) in enumerate(agents, 1) if e == default_agent), "1")
        pick = ask("Which one answers? (number)", default_idx)
        agent_id = agents[int(pick) - 1][0] if pick.isdigit() and 0 < int(pick) <= len(agents) else default_agent
        ok(f"{name} uses {agent_id}")
        local_first = agent_id != "conversation.home_assistant" and yes(
            "Run plain commands (\"turn on the lights\") instantly without the AI?", oh.get("local_first", True))

        # --- voice
        print(f"\n{B}5. Voice calls{X} (needs Whisper and Kokoro; texting works without them)")
        oc, ow, ok_old = old.get("call", {}), old.get("whisper", {}), old.get("kokoro", {})
        calls = yes("Enable voice calls?", oc.get("enabled", True))
        whisper = {"host": ow.get("host", "127.0.0.1"), "port": ow.get("port", 10300), "language": ow.get("language", "en")}
        kokoro = {"url": ok_old.get("url", "http://127.0.0.1:8880/v1"), "model": "kokoro",
                  "voice": ok_old.get("voice", "bf_isabella"), "speed": ok_old.get("speed", 1.0)}
        if calls:
            hp = ask("Whisper (Wyoming) host:port", f"{whisper['host']}:{whisper['port']}")
            whisper["host"], _, port = hp.rpartition(":")
            whisper["port"] = int(port or 10300)
            if await check_tcp(whisper["host"], whisper["port"]):
                ok(f"Whisper at {hp}")
            else:
                warn(f"Whisper at {hp} isn't answering yet (fine if you'll start it later)")
            kokoro["url"] = ask("Kokoro URL", kokoro["url"])
            kokoro["voice"] = ask("Voice", kokoro["voice"])
            problem = await check_kokoro(http, kokoro["url"], kokoro["voice"])
            if problem:
                warn(f"Kokoro: {problem}")
            else:
                ok(f"Kokoro voice {kokoro['voice']}")
        greeting = oc.get("greeting") or f"Hi, it's {name}. What can I do for you?"

        # --- room
        print(f"\n{B}6. {name}'s room{X}")
        rooms = list(om.get("rooms") or [])
        if yes(f"Create a private room with you and {name} now? (unencrypted, calls allowed)", not rooms):
            room_id = await create_room(client, name, owner)
            if room_id:
                rooms = [room_id] + [r for r in rooms if r != room_id]
                ok(f"room created and you're invited: accept it in Element X ({room_id})")
        else:
            print(f"  You can also invite {client.user_id} to any unencrypted room; it joins automatically.")

        state_dir = old.get("state_dir", STATE_DIR)
        if client.access_token and not token:
            save_session(state_dir, base, client)
        await client.close()

    cfg = {
        "name": name,
        "matrix": {
            "homeserver": base,
            "user_id": client.user_id,
            "password": password,
            "access_token": token,
            "rooms": rooms,
            "allowed_users": allowed,
        },
        "home_assistant": {"url": ha_url, "token": ha_token, "agent_id": agent_id,
                           "local_first": local_first, "language": oh.get("language", "en")},
        "whisper": whisper,
        "kokoro": kokoro,
        "call": {**{k: v for k, v in oc.items() if k not in ("enabled", "greeting")},
                 "enabled": calls, "greeting": greeting},
        "text": old.get("text", {"enabled": True}),
        "state_dir": state_dir,
        "vad_model": old.get("vad_model", "/opt/emma/models/silero_vad.onnx"),
        "log_level": old.get("log_level", "INFO"),
    }
    write_config(path, cfg)
    print()
    ok(f"saved {path}")
    restart_service()
    print(f"\n{B}Done!{X} In Element X, open the room with {name}: send a message, or press call.\n")
    return 0
