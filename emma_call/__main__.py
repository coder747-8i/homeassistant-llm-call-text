"""emma-call: text and call your Home Assistant assistant from Element X.

  emma-call setup                 interactive setup (writes the config)
  emma-call run [--config FILE]   run the bot (what the systemd service does)
  emma-call new-chat              set the bot's display name and open a new direct chat with you
  emma-call memory                run the long-term memory service
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import signal
import subprocess
import time
import sys
from datetime import date

import aiohttp

from . import __version__
from .call import RoomWatcher
from .clock import set_home_timezone, with_greeting
from .config import Config, load_config
from .ha_messages import HomeAssistantMessages
from .matrix import Matrix
from .services import HomeAssistantBrain, remember_line

log = logging.getLogger("emma_call")

DEFAULT_CONFIG = "/etc/emma/emma-call.yaml"


class App:
    """Receives everything from Matrix sync and routes it to text chat or calls."""

    def __init__(self, cfg: Config, matrix: Matrix, http: aiohttp.ClientSession) -> None:
        self.cfg = cfg
        self.matrix = matrix
        self.http = http
        self.watchers: dict[str, RoomWatcher] = {}
        self.chats: dict[str, HomeAssistantBrain] = {}
        self.chat_locks: dict[str, asyncio.Lock] = {}
        self.warned_encrypted: set[str] = set()
        self.private_chats: dict[str, str] = {}  # user -> unencrypted chat made this run
        self.stranger_replied: dict[str, float] = {}  # sender -> when we last answered them
        self.tasks: set[asyncio.Task] = set()
        self.questions: dict[str, str] = {}  # event ID of a relayed question -> its reply_id
        self.greeted: dict[str, date] = {}  # sender -> the day they were last greeted

    def _memory_url(self) -> str:
        return self.cfg.memory.url if self.cfg.memory.enabled else ""

    async def _first_today(self, sender: str) -> bool:
        """Is this the first time today that sender has talked to her (text or call)?"""
        today = date.today()
        if self.greeted.get(sender) == today:
            return False
        self.greeted[sender] = today
        url = self._memory_url()
        if url and sender == self.cfg.matrix.allowed_users[0]:
            try:  # the memory service also knows about calls and earlier runs of the bot
                async with self.http.get(f"{url.rstrip('/')}/context", timeout=aiohttp.ClientTimeout(total=3)) as r:
                    if r.status == 200 and (await r.json()).get("talked_today"):
                        return False
            except (aiohttp.ClientError, TimeoutError, ValueError):
                pass
        return True

    def spawn(self, coro) -> None:
        task = asyncio.create_task(coro)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    def watcher(self, room_id: str) -> RoomWatcher:
        if room_id not in self.watchers:
            self.watchers[room_id] = RoomWatcher(self.cfg, self.matrix, self.http, room_id)
        return self.watchers[room_id]

    # ---- SyncHandler ----
    async def on_call_signal(self, room_id: str, rang: bool) -> None:
        if not self.cfg.call.enabled:
            return
        self.spawn(self.watcher(room_id).signal(rang))

    async def on_new_room(self, room_id: str, inviter: str) -> None:
        if await self.matrix.is_encrypted(room_id):
            await self._move_to_private_chat(room_id, inviter)
            return
        self.watcher(room_id)
        await self.matrix.send_notice(
            room_id, f"Hi, I'm {self.cfg.name}. Text me here, or press call to talk to me."
        )

    async def on_encrypted(self, room_id: str, sender: str) -> None:
        if room_id in self.warned_encrypted:
            return
        self.warned_encrypted.add(room_id)
        await self._move_to_private_chat(room_id, sender)

    async def _move_to_private_chat(self, room_id: str, user: str) -> None:
        """Encrypted rooms can't be read: open an unencrypted chat with the user instead."""
        if not self.matrix.is_allowed(user):
            return  # only ever invite people in allowed_users
        log.info("%s is encrypted: opening an unencrypted chat with %s", room_id, user)
        new_room = self.private_chats.get(user)
        if new_room not in self.matrix.room_ids:
            new_room = await self.matrix.create_private_chat(self.cfg.name, user)
        if new_room is None:
            await self.matrix.send_notice(
                room_id,
                f"This chat is encrypted, so {self.cfg.name} can't read it, and I couldn't open a new one. "
                "Run 'emma-call setup' to create a chat I can use.",
            )
            return
        self.private_chats[user] = new_room
        self.watcher(new_room)
        await self.matrix.send_notice(
            room_id,
            f"This chat is encrypted, so I can't read it. I've sent you an invite to a new chat "
            f"called \"{self.cfg.name}\": accept it to text or call me there. I'll leave this one.",
        )
        await self.matrix.send_notice(
            new_room, f"Hi, I'm {self.cfg.name}. Text me here, or press call to talk to me."
        )
        watcher = self.watchers.pop(room_id, None)
        if watcher is not None:
            await watcher.shutdown()
        await self.matrix.leave(room_id)

    async def on_stranger(self, room_id: str, inviter: str) -> None:
        """An invite from someone not in allowed_users: reply politely (once an hour each), then leave."""
        template = self.cfg.text.stranger_reply
        now = time.monotonic()
        if template and now - self.stranger_replied.get(inviter, -3600.0) >= 3600 and await self.matrix.join(room_id):
            self.stranger_replied[inviter] = now
            owner = self.cfg.text.owner_name or "my owner"
            await self.matrix.send_notice(
                room_id, template.replace("{name}", self.cfg.name).replace("{owner}", owner)
            )
            log.info("told %s (not allowed) that %s is private", inviter, self.cfg.name)
        await self.matrix.leave(room_id)  # leaves, or declines the invite

    async def on_ha_message(self, data: dict) -> None:
        """A Home Assistant automation fired the message event: post it in the user's chat."""
        text = str(data.get("message") or "").strip()
        if not text:
            return
        title = str(data.get("title") or "").strip()
        if title:
            text = f"{title}\n{text}"
        to = data.get("to") or self.cfg.matrix.allowed_users[0]
        for user in [to] if isinstance(to, str) else list(to):
            if not self.matrix.is_allowed(user):
                log.warning("Home Assistant message for %s ignored: not in allowed_users", user)
                continue
            room_id = await self.matrix.direct_chat_with(user)
            if room_id is None:
                room_id = await self.matrix.create_private_chat(self.cfg.name, user)
                if room_id is None:
                    continue
                self.watcher(room_id)
            if data.get("call") and self.cfg.call.enabled:
                self.spawn(self._call_or_text(room_id, user, text))
                continue
            log.info("message from Home Assistant to %s: %s", user, text)
            sent = await self.matrix.send_text(room_id, text)
            reply_id = str(data.get("reply_id") or "")
            if sent and reply_id:
                self.questions[sent] = reply_id
            if self._memory_url():
                try:
                    async with self.http.post(f"{self._memory_url()}/log", json={"channel": "notice", "who": "assistant", "text": text},
                                              timeout=aiohttp.ClientTimeout(total=5)):
                        pass
                except Exception:
                    pass

    async def _call_or_text(self, room_id: str, user: str, text: str) -> None:
        """Home Assistant asked Emma to call: ring them; if they don't pick up, text it instead."""
        log.info("calling %s for Home Assistant: %s", user, text)
        try:
            answered = await self.watcher(room_id).call_out(text)
        except Exception as err:
            log.warning("call to %s failed: %s", user, err)
            answered = False
        if not answered:
            log.info("%s didn't pick up; texting instead", user)
            await self.matrix.send_text(room_id, f"I tried to call you. {text}")
            if self._memory_url():
                await remember_line(self.http, self._memory_url(), "notice", "assistant", f"(called, no answer) {text}")

    async def on_text(self, room_id: str, sender: str, body: str, event_id: str | None,
                      reply_to: str | None = None) -> None:
        if not self.cfg.text.enabled:
            return
        if reply_to and reply_to in self.questions:
            self.spawn(self._relay_answer(room_id, self.questions[reply_to], body, event_id))
            return
        self.spawn(self._answer_text(room_id, sender, body, event_id))

    async def _relay_answer(self, room_id: str, reply_id: str, answer: str, event_id: str | None) -> None:
        """You replied to a question from another program (e.g. Claude Code): send the answer back."""
        if event_id:
            await self.matrix.mark_read(room_id, event_id)
        ha = self.cfg.home_assistant
        try:
            async with self.http.post(
                f"{ha.url.rstrip('/')}/api/services/script/{self.cfg.text.answer_script}",
                json={"answer": answer, "reply_id": reply_id},
                headers={"Authorization": f"Bearer {ha.token}"}, timeout=aiohttp.ClientTimeout(total=20),
            ) as r:
                ok = r.status == 200
        except aiohttp.ClientError:
            ok = False
        note = "Passed your answer on." if ok else "I couldn't pass that on: Home Assistant didn't take it."
        await self.matrix.send_text(room_id, note, notice=True, reply_to=event_id)
        log.info("answer to question %s: %s (%s)", reply_id[:8], answer, "sent" if ok else "failed")
        if self._memory_url():
            from .services import remember_exchange
            await remember_exchange(self.http, self._memory_url(), "text", f"(answering a question) {answer}", note)

    async def _answer_text(self, room_id: str, sender: str, body: str, event_id: str | None) -> None:
        lock = self.chat_locks.setdefault(room_id, asyncio.Lock())
        async with lock:  # answer messages in order
            brain = self.chats.get(room_id)
            if brain is None:
                brain = self.chats[room_id] = HomeAssistantBrain(
                    self.cfg.home_assistant, self.http, self._memory_url(), "text")
            if event_id:
                await self.matrix.mark_read(room_id, event_id)
            await self.matrix.typing(room_id, True)
            log.info("text from %s: %s", sender, body)
            greet = self.cfg.text.greet_first_message and await self._first_today(sender)
            try:
                reply = await brain.ask(body)
            except Exception as err:
                log.error("Home Assistant failed: %s", err)
                reply = self.cfg.text.error_reply
            finally:
                await self.matrix.typing(room_id, False)
            if greet and reply != self.cfg.text.error_reply:
                owner = self.cfg.text.owner_name if sender == self.cfg.matrix.allowed_users[0] else ""
                reply = with_greeting(reply, owner)
            log.info("%s: %s", self.cfg.name, reply)
            await self.matrix.send_text(room_id, reply or "(no answer)")


async def run(config_path: str) -> None:
    cfg = load_config(config_path)
    logging.getLogger().setLevel(cfg.log_level.upper())
    if cfg.log_level.upper() != "DEBUG":
        # libwebrtc logs harmless SDP/codec warnings on every call
        logging.getLogger("livekit").setLevel(logging.CRITICAL)
    log.info("emma-call %s starting as %s", __version__, cfg.name)

    async with aiohttp.ClientSession() as http:
        await set_home_timezone(cfg.timezone, cfg.home_assistant.url, cfg.home_assistant.token, http)
        matrix = Matrix(cfg.matrix, cfg.state_dir, http)
        await matrix.login()
        await matrix.join_rooms()
        app = App(cfg, matrix, http)
        await matrix.ensure_display_name(cfg.name)
        if not matrix.room_ids:
            owner = cfg.matrix.allowed_users[0]
            log.info("no chats yet: starting a direct chat with %s", owner)
            room_id = await matrix.create_private_chat(cfg.name, owner)
            if room_id:
                await matrix.send_notice(room_id, f"Hi, I'm {cfg.name}. Text me here, or press call to talk to me.")
        for room_id in matrix.room_ids:
            app.watcher(room_id)

        async def periodic() -> None:
            while True:  # catches expired memberships and anything sync missed
                await asyncio.sleep(15)
                if not cfg.call.enabled:
                    continue
                for w in list(app.watchers.values()):
                    await w.reconcile()

        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, stop.set)

        tasks = [asyncio.create_task(matrix.sync_forever(app)), asyncio.create_task(periodic())]
        if cfg.home_assistant.message_event:
            ha_messages = HomeAssistantMessages(cfg.home_assistant, http, app.on_ha_message)
            tasks.append(asyncio.create_task(ha_messages.run()))
        log.info("ready: text or call %s from Element X", cfg.name)
        stop_task = asyncio.create_task(stop.wait())
        done, _ = await asyncio.wait([stop_task, *tasks], return_when=asyncio.FIRST_COMPLETED)
        for t in done:
            if t is not stop_task and t.exception():
                log.error("stopped because of an error: %r", t.exception())
        log.info("shutting down")
        for t in [*tasks, *app.tasks]:
            t.cancel()
        await asyncio.gather(*tasks, *app.tasks, return_exceptions=True)
        for w in app.watchers.values():
            await w.shutdown()
        await matrix.close()


async def new_chat(config_path: str) -> int:
    """Set the display name and open a fresh unencrypted direct chat with the first allowed user."""
    cfg = load_config(config_path)
    owner = cfg.matrix.allowed_users[0]
    async with aiohttp.ClientSession() as http:
        matrix = Matrix(cfg.matrix, cfg.state_dir, http)
        await matrix.login()
        try:
            await matrix.ensure_display_name(cfg.name)
            print(f"Display name: {cfg.name}")
            room_id = await matrix.create_private_chat(cfg.name, owner)
            if room_id is None:
                print("Could not create the chat (see the error above)")
                return 1
            await matrix.send_notice(room_id, f"Hi, I'm {cfg.name}. Text me here, or press call to talk to me.")
            print(f"Invited {owner} to a new direct chat ({room_id}): accept it in Element X")
        finally:
            await matrix.close()
    # The running bot only picks up rooms it joined at start-up.
    if os.geteuid() == 0 and subprocess.run(["systemctl", "is-active", "-q", "emma-call"]).returncode == 0:
        subprocess.run(["systemctl", "restart", "emma-call"])
        print("Restarted emma-call so it answers in the new chat")
    else:
        print("Restart the bot so it answers there: sudo systemctl restart emma-call")
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(prog="emma-call", description="Text and call your Home Assistant assistant from Element X")
    parser.add_argument("--version", action="version", version=__version__)
    sub = parser.add_subparsers(dest="cmd")
    p_run = sub.add_parser("run", help="run the bot")
    p_run.add_argument("--config", default=DEFAULT_CONFIG)
    p_setup = sub.add_parser("setup", help="interactive setup")
    p_setup.add_argument("--config", default=DEFAULT_CONFIG)
    p_chat = sub.add_parser("new-chat", help="set the display name and open a new direct chat with you")
    p_chat.add_argument("--config", default=DEFAULT_CONFIG)
    p_mem = sub.add_parser("memory", help="run the long-term memory service (emma-memory)")
    p_mem.add_argument("--config", default=DEFAULT_CONFIG)
    # Old style: emma-call --config FILE
    parser.add_argument("--config", dest="legacy_config")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("nio").setLevel(logging.WARNING)

    if args.cmd == "setup":
        from .setup_wizard import run_setup

        sys.exit(asyncio.run(run_setup(args.config)))
    if args.cmd == "new-chat":
        sys.exit(asyncio.run(new_chat(args.config)))
    if args.cmd == "memory":
        from .memory import serve

        asyncio.run(serve(load_config(args.config)))
        return
    config = getattr(args, "config", None) or args.legacy_config or DEFAULT_CONFIG
    asyncio.run(run(config))


if __name__ == "__main__":
    main()
