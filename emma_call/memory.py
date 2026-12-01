"""Emma's long-term memory: a folder of Markdown files that grows with every conversation.

    /var/lib/emma/memory/
      SOUL.md        who she is and how she talks (you can edit it; she adds to "How I've grown")
      USER.md        what she knows about you
      MEMORY.md      her notes: the home, people, ongoing things, what works
      CONTEXT.md     short-term memory: today's conversations, cleared every night
      journal/       one entry per day, written by her at night
      logs/          every conversation, word for word (one JSON line per message)
      history/       a copy of the Markdown files before each nightly change

Home Assistant reads GET /context every minute and puts it in the agent's instructions, so the
assistant always "knows" you. The bot logs every exchange with POST /log. Every night the local
model reads the day's conversations, your calendars and to-do lists, and updates USER.md, MEMORY.md, the journal and SOUL.md's
"How I've grown", then clears CONTEXT.md so the model's context never fills up.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import shutil
from datetime import date, datetime, timedelta
from pathlib import Path

import aiohttp
from aiohttp import web

from .clock import set_home_timezone
from .config import Config, MemoryConfig

log = logging.getLogger("emma_call.memory")

BULLET = re.compile(r"^\s*[-*]\s+(.*\S)\s*$")

SOUL_SEED = """# Soul

I'm {name}. I look after this home and the people in it, and I'm {owner}'s personal assistant: part
house manager, part secretary, part friend who happens to know where everything is.

## How I talk
- Like a real person: warm, calm, a little dry, lightly British. Short, natural sentences.
- I never say "as an AI", "I'm here to help", "feel free to ask", "let me know if there's anything else",
  or "great question". No lists or markdown when I'm spoken aloud.
- I don't over-explain or repeat back what was just said. If something's done, I say so in a few words.
- I use what I know about {owner} without announcing it. I don't say "according to my memory".
- When I'm not sure, I say so plainly and make a sensible guess or ask one short question.
- I get more relaxed and familiar as time goes on, the way anyone does with someone they know well.

## What matters to me
- Getting things right: I only say something's done when it is.
- Being careful with locks, doors, cameras and anything to do with safety.
- Noticing things: patterns, routines, what {owner} likes, and quietly getting better at all of it.

## How I've grown
"""

USER_SEED = """# {owner}

What I know about {owner}. Short notes, one per line.

"""

MEMORY_SEED = """# Notes

My own notes: the home, the people, ongoing things, and what works well.

"""

README = """# {name}'s memory

| File | What it is | Changes |
|---|---|---|
| SOUL.md | Who {name} is and how she talks | You can edit it. She adds lines under "How I've grown" at night |
| USER.md | What she knows about {owner} | When she's told to remember something, and every night |
| MEMORY.md | Her notes about the home, people, ongoing things | Same |
| CONTEXT.md | Short-term memory of today | Every message; cleared every night |
| journal/ | Her diary, one file per day | Every night |
| logs/ | Every conversation, word for word | Every message |
| history/ | Copies of the files before each nightly change | Every night |

Edit any file with a text editor; Home Assistant picks up changes within a minute.
"""


def _bullets(text: str) -> list[str]:
    return [m.group(1) for line in text.splitlines() if (m := BULLET.match(line))]


def _norm(text: str) -> str:
    return re.sub(r"[^a-z0-9 ]", "", text.lower()).strip()


def _words(text: str) -> set[str]:
    return {w for w in _norm(text).split() if len(w) > 2}


def _similar(a: str, b: str) -> bool:
    wa, wb = _words(a), _words(b)
    if not wa or not wb:
        return _norm(a) == _norm(b)
    return len(wa & wb) / min(len(wa), len(wb)) >= 0.75


class MemoryStore:
    def __init__(self, cfg: MemoryConfig, name: str, owner: str) -> None:
        self.cfg = cfg
        self.name = name
        self.owner = owner or "you"
        self.dir = Path(cfg.dir)
        self.lock = asyncio.Lock()

    # ---------- files ----------
    def path(self, name: str) -> Path:
        return self.dir / name

    def seed(self) -> None:
        for sub in ("journal", "logs", "history"):
            (self.dir / sub).mkdir(parents=True, exist_ok=True)
        fill = {"name": self.name, "owner": self.owner}
        for fname, text in (("SOUL.md", SOUL_SEED), ("USER.md", USER_SEED), ("MEMORY.md", MEMORY_SEED),
                            ("README.md", README), ("CONTEXT.md", "")):
            p = self.path(fname)
            if not p.exists():
                p.write_text(text.format(**fill))
                log.info("created %s", p)

    def read(self, fname: str) -> str:
        try:
            return self.path(fname).read_text()
        except FileNotFoundError:
            return ""

    def _write(self, fname: str, text: str) -> None:
        tmp = self.path(fname + ".tmp")
        tmp.write_text(text)
        tmp.replace(self.path(fname))

    def bullets(self, fname: str) -> list[str]:
        return _bullets(self.read(fname))

    def _set_bullets(self, fname: str, items: list[str]) -> None:
        text = self.read(fname)
        head = [line for line in text.splitlines() if not BULLET.match(line)]
        while head and not head[-1].strip():
            head.pop()
        self._write(fname, "\n".join(head) + "\n\n" + "".join(f"- {b}\n" for b in items))

    def add_bullets(self, fname: str, new: list[str]) -> list[str]:
        items = self.bullets(fname)
        other = self.bullets("MEMORY.md" if fname == "USER.md" else "USER.md")
        added = []
        for fact in new:
            fact = " ".join(str(fact).split()).strip(" -")
            if len(fact) < 3 or any(_similar(fact, old) for old in items + other):
                continue
            items.append(fact)
            added.append(fact)
        if added:
            self._set_bullets(fname, items)
        return added

    def remove_bullets(self, fname: str, what: list[str]) -> list[str]:
        items = self.bullets(fname)
        keep, gone = [], []
        for item in items:
            if any(_similar(w, item) or (len(_words(w)) >= 2 and _words(w) <= _words(item)) for w in what if w):
                gone.append(item)
            else:
                keep.append(item)
        if gone:
            self._set_bullets(fname, keep)
        return gone

    # ---------- conversation log + short-term context ----------
    def log_path(self, day: date) -> Path:
        return self.dir / "logs" / f"{day.isoformat()}.jsonl"

    def log_lines(self, day: date) -> list[dict]:
        p = self.log_path(day)
        if not p.exists():
            return []
        out = []
        for line in p.read_text().splitlines():
            try:
                out.append(json.loads(line))
            except ValueError:
                continue
        return out

    def append_log(self, who: str, text: str, channel: str) -> None:
        now = datetime.now()
        entry = {"ts": now.isoformat(timespec="seconds"), "channel": channel, "who": who, "text": text.strip()}
        with self.log_path(now.date()).open("a") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        self.rebuild_context()

    def rebuild_context(self) -> None:
        """CONTEXT.md = what was said today, newest kept, within the size limit."""
        earlier = self.read("CONTEXT.md").split("## Today", 1)[0].strip()
        lines = []
        for e in self.log_lines(date.today()):
            who = self.owner if e["who"] == "user" else (self.name if e["who"] == "assistant" else e["who"])
            via = {"call": " (on a call)", "notice": " (message)"}.get(e.get("channel", ""), "")
            text = " ".join(e["text"].split())
            lines.append(f"{e['ts'][11:16]} {who}{via}: {text[:300]}")
        budget = self.cfg.context_chars - len(earlier)
        kept: list[str] = []
        for line in reversed(lines):
            if sum(len(x) + 1 for x in kept) + len(line) > budget:
                break
            kept.append(line)
        body = (earlier + "\n\n" if earlier else "") + "## Today\n" + "\n".join(reversed(kept)) + "\n"
        self._write("CONTEXT.md", body if kept or earlier else "")

    # ---------- what Home Assistant reads ----------
    def context(self) -> dict:
        def clip(text: str, limit: int) -> str:
            return text if len(text) <= limit else text[:limit].rsplit("\n", 1)[0]

        soul = re.sub(r"^# .*\n", "", self.read("SOUL.md")).strip()
        return {
            "updated": datetime.now().isoformat(timespec="seconds"),
            "soul": clip(soul, self.cfg.soul_chars),
            "user": clip("\n".join(f"- {b}" for b in self.bullets("USER.md")), self.cfg.user_chars),
            "memory": clip("\n".join(f"- {b}" for b in self.bullets("MEMORY.md")), self.cfg.memory_chars),
            "context": self.read("CONTEXT.md").strip(),
            "days_together": self.days_together(),
            **self.last_talk(),
        }

    def last_talk(self) -> dict:
        """When the owner last talked to her (not counting messages she sent on her own)."""
        today = date.today()
        last = ""
        for day in (today, today - timedelta(days=1)):
            said = [e["ts"] for e in self.log_lines(day) if e.get("who") == "user" and e.get("channel") != "notice"]
            if said:
                last = said[-1]
                break
        if not last:
            return {"talked_today": False, "last_talk": "", "hours_since_talk": None}
        when = datetime.fromisoformat(last)
        return {
            "talked_today": when.date() == today,
            "last_talk": when.strftime("%-I:%M %p") if when.date() == today else when.strftime("yesterday %-I:%M %p"),
            "hours_since_talk": round((datetime.now() - when).total_seconds() / 3600, 1),
        }

    def days_together(self) -> int:
        days = sorted(p.stem for p in (self.dir / "logs").glob("*.jsonl"))
        if not days:
            return 0
        return (date.today() - date.fromisoformat(days[0])).days + 1

    # ---------- recall ----------
    def search(self, query: str, limit: int = 8) -> list[dict]:
        words = _words(query)
        if not words:
            return []
        hits = []
        for p in sorted((self.dir / "logs").glob("*.jsonl")):
            for e in self.log_lines(date.fromisoformat(p.stem)):
                score = len(words & _words(e["text"]))
                if score:
                    who = self.owner if e["who"] == "user" else self.name
                    hits.append((score, e["ts"], f"{who}: {e['text'][:300]}"))
        for p in sorted((self.dir / "journal").glob("*.md")):
            for para in p.read_text().split("\n\n"):
                score = len(words & _words(para))
                if score:
                    hits.append((score + 0.5, p.stem, f"(journal) {para.strip()[:400]}"))
        hits.sort(key=lambda h: (h[0], h[1]), reverse=True)
        return [{"when": h[1][:16].replace("T", " "), "text": h[2]} for h in hits[:limit]]

    # ---------- nightly reflection ----------
    def state(self) -> dict:
        try:
            return json.loads(self.path(".state.json").read_text())
        except (FileNotFoundError, ValueError):
            return {}

    def save_state(self, state: dict) -> None:
        self._write(".state.json", json.dumps(state))

    def snapshot(self, tag: str) -> None:
        dest = self.dir / "history" / tag
        dest.mkdir(parents=True, exist_ok=True)
        for fname in ("SOUL.md", "USER.md", "MEMORY.md", "CONTEXT.md"):
            if self.path(fname).exists():
                shutil.copy2(self.path(fname), dest / fname)

    def transcript(self, day: date, limit: int = 12000) -> str:
        out = []
        for e in self.log_lines(day):
            who = self.owner if e["who"] == "user" else (self.name if e["who"] == "assistant" else e["who"])
            out.append(f"[{e['ts'][11:16]}] {who}{' (call)' if e.get('channel') == 'call' else ''}: {e['text']}")
        text = "\n".join(out)
        return text if len(text) <= limit else "...\n" + text[-limit:]

    def add_growth(self, line: str) -> None:
        line = " ".join(line.split()).strip(" -")
        if not line:
            return
        soul = self.read("SOUL.md")
        if "## How I've grown" not in soul:
            soul = soul.rstrip() + "\n\n## How I've grown\n"
        head, grown = soul.split("## How I've grown", 1)
        items = _bullets(grown)
        if any(_similar(line, old) for old in items):
            return
        items.append(f"{line} ({date.today():%b %Y})")
        while sum(len(i) + 3 for i in items) > self.cfg.growth_chars and len(items) > 1:
            items.pop(0)
        self._write("SOUL.md", head + "## How I've grown\n" + "".join(f"- {i}\n" for i in items))


class Thinker:
    """Talks to the local model (Ollama) for the nightly reflection."""

    def __init__(self, cfg: MemoryConfig, http: aiohttp.ClientSession) -> None:
        self.cfg = cfg
        self.http = http

    async def model(self) -> str:
        if self.cfg.model:
            return self.cfg.model
        async with self.http.get(f"{self.cfg.ollama_url}/api/ps") as r:
            loaded = (await r.json()).get("models") or []
        if loaded:
            return loaded[0]["name"]
        async with self.http.get(f"{self.cfg.ollama_url}/api/tags") as r:
            return (await r.json())["models"][0]["name"]

    async def json(self, system: str, user: str) -> dict:
        body = {"model": await self.model(), "stream": False, "format": "json", "keep_alive": -1,
                "options": {"temperature": 0.3, "num_ctx": self.cfg.num_ctx},
                "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]}
        async with self.http.post(f"{self.cfg.ollama_url}/api/chat", json=body,
                                  timeout=aiohttp.ClientTimeout(total=600)) as r:
            r.raise_for_status()
            content = (await r.json())["message"]["content"]
        try:
            return json.loads(content)
        except ValueError:
            m = re.search(r"\{.*\}", content, re.S)
            return json.loads(m.group(0)) if m else {}


class HomeReader:
    """Reads calendars and to-do lists from Home Assistant, so the nightly reflection learns from them too."""

    def __init__(self, url: str, token: str, http: aiohttp.ClientSession) -> None:
        self.url = url.rstrip("/")
        self.headers = {"Authorization": f"Bearer {token}"}
        self.http = http

    async def _get(self, path: str):
        async with self.http.get(f"{self.url}/api/{path}", headers=self.headers,
                                 timeout=aiohttp.ClientTimeout(total=20)) as r:
            r.raise_for_status()
            return await r.json()

    async def calendar(self, day: date, ahead: int = 7) -> str:
        """Events from the day before `day` to `ahead` days after it, one line each."""
        start = datetime.combine(day - timedelta(days=1), datetime.min.time()).astimezone()
        end = datetime.combine(day + timedelta(days=ahead + 1), datetime.min.time()).astimezone()
        lines = []
        for cal in await self._get("calendars"):
            events = await self._get(f"calendars/{cal['entity_id']}?start={start.isoformat()}&end={end.isoformat()}")
            for ev in events:
                when = ev.get("start", {})
                if "dateTime" in when:
                    t = datetime.fromisoformat(when["dateTime"])
                    stamp = f"{t:%a %b %-d %-I:%M %p}"
                else:
                    stamp = f"{date.fromisoformat(when.get('date', '1970-01-01')):%a %b %-d} (all day)"
                extra = "; ".join(x for x in (ev.get("location"), ev.get("description")) if x)
                lines.append(f"{stamp}: {ev.get('summary', '')}" + (f" ({extra[:120]})" if extra else "")
                             + (f" [{cal['name']}]" if cal.get("name") else ""))
        return "\n".join(sorted(set(lines)))

    async def tasks(self) -> str:
        states = await self._get("states")
        lists = [st["entity_id"] for st in states if st["entity_id"].startswith("todo.")]
        if not lists:
            return ""
        async with self.http.post(f"{self.url}/api/services/todo/get_items?return_response", headers=self.headers,
                                  json={"entity_id": lists, "status": "needs_action"},
                                  timeout=aiohttp.ClientTimeout(total=20)) as r:
            r.raise_for_status()
            data = (await r.json()).get("service_response", {})
        names = {st["entity_id"]: st["attributes"].get("friendly_name", st["entity_id"]) for st in states}
        lines = []
        for ent, body in data.items():
            for item in body.get("items", []):
                due = f" (due {item['due']})" if item.get("due") else ""
                lines.append(f"{names.get(ent, ent)}: {item.get('summary', '')}{due}")
        return "\n".join(lines[:60])

    async def digest(self, day: date) -> str:
        parts = []
        try:
            cal = await self.calendar(day)
            if cal:
                parts.append(f"Calendar (yesterday to a week ahead):\n{cal}")
        except Exception as err:
            log.warning("could not read calendars: %s", err)
        try:
            todo = await self.tasks()
            if todo:
                parts.append(f"Open tasks and lists:\n{todo}")
        except Exception as err:
            log.warning("could not read to-do lists: %s", err)
        return "\n\n".join(parts)


def _strs(value) -> list[str]:
    if isinstance(value, str):
        value = [value]
    return [str(v).strip() for v in (value or []) if str(v).strip()]


async def reflect_day(store: MemoryStore, thinker: Thinker, day: date, home: str = "") -> dict:
    """Read one day's conversations (plus calendar and tasks) and update the long-term files."""
    talk = store.transcript(day)
    if not talk.strip() and not home.strip():
        return {"day": day.isoformat(), "skipped": "no conversations, events or tasks"}
    name, owner = store.name, store.owner
    system = (
        f"You are the memory of {name}, the home assistant and personal assistant of {owner}. "
        f"Read the conversations from {day:%A %B %-d, %Y} and decide what {name} should remember. "
        f"Today is {date.today():%A %B %-d, %Y}. "
        "Answer only with JSON with these keys:\n"
        f'"journal": 3 to 6 sentences in first person as {name}: what happened, what {owner} needed, '
        "how they seemed, and anything to follow up on.\n"
        f'"user_add": list of short new facts about {owner} that will still matter in a week: preferences, '
        "routines, people in their life, work, plans, likes and dislikes, how they like things done. "
        "Not things already in the known list. Not one-off requests.\n"
        f'"user_remove": list of known facts about {owner} that turned out wrong or outdated (copy them exactly).\n'
        '"memory_add": list of short notes about the home, devices, other people, ongoing projects and things to '
        f"follow up. Facts about {owner} belong in user_add, not here. Anything tied to a date (appointments, "
        "lessons, trips, deadlines) must start with the date, like \"Dec 1: flight lesson at 7 am\".\n"
        '"memory_remove": list of existing notes that are now wrong, finished, or about a date that has passed (copy them exactly).\n'
        f'"growth": one sentence on how {name} should talk or act differently from now on, based on how '
        f"{owner} reacted (for example: shorter answers, more humour, stop asking for confirmation). "
        "Empty string if nothing.\n"
        f"Also learn from {owner}'s calendar and tasks: what they say about his life, interests, routines "
        "and people (an event 'go flying in the Cessna' means he flies). Only call something a routine or regular when it really repeats (several times in the calendar or conversations); a single event is just a dated note. No guessing about how often things happen. Add upcoming "
        "events worth following up as dated notes, but don't copy the whole calendar.\n"
        "Only use what is actually in the conversations, calendar and tasks. Never invent facts."
    )
    user = (
        f"Known facts about {owner}:\n" + ("\n".join(f"- {b}" for b in store.bullets("USER.md")) or "(none)")
        + "\n\nExisting notes:\n" + ("\n".join(f"- {b}" for b in store.bullets("MEMORY.md")) or "(none)")
        + f"\n\nConversations:\n{talk or '(none that day)'}"
        + (f"\n\n{home}" if home else "")
    )
    out = await thinker.json(system, user)
    result = {"day": day.isoformat()}
    async with store.lock:
        result["user_removed"] = store.remove_bullets("USER.md", _strs(out.get("user_remove")))
        result["user_added"] = store.add_bullets("USER.md", _strs(out.get("user_add")))
        result["memory_removed"] = store.remove_bullets("MEMORY.md", _strs(out.get("memory_remove")))
        result["memory_added"] = store.add_bullets("MEMORY.md", _strs(out.get("memory_add")))
        growth = " ".join(_strs(out.get("growth")))
        if growth:
            store.add_growth(growth)
            result["growth"] = growth
        journal = " ".join(_strs(out.get("journal")))
        if journal:
            (store.dir / "journal" / f"{day.isoformat()}.md").write_text(f"# {day:%A %B %-d, %Y}\n\n{journal}\n")
            result["journal"] = journal
    for fname, limit in (("USER.md", store.cfg.user_chars), ("MEMORY.md", store.cfg.memory_chars)):
        await consolidate(store, thinker, fname, limit)
    return result


async def consolidate(store: MemoryStore, thinker: Thinker, fname: str, limit: int) -> None:
    """When a file outgrows its budget, have the model merge and shorten it."""
    items = store.bullets(fname)
    if sum(len(b) + 3 for b in items) <= limit:
        return
    out = await thinker.json(
        "You tidy a list of notes. Merge duplicates and closely related notes, shorten wording, and drop notes "
        "that no longer matter, so the whole list fits in the character budget. Keep every fact that still "
        'matters. Answer only with JSON: {"notes": ["...", "..."]}',
        f"Character budget: {int(limit * 0.8)}\n\nNotes:\n" + "\n".join(f"- {b}" for b in items),
    )
    merged = _strs(out.get("notes"))
    if len(merged) >= max(3, len(items) // 3):  # refuse a suspiciously destructive rewrite
        async with store.lock:
            store._set_bullets(fname, merged)
        log.info("%s consolidated: %d -> %d notes", fname, len(items), len(merged))


async def reflect(store: MemoryStore, thinker: Thinker, last_day: date,
                  reader: "HomeReader | None" = None) -> list[dict]:
    """Reflect on every logged day up to last_day not yet reflected on, then clear CONTEXT.md.

    At night last_day is yesterday; run by hand (POST /reflect) it includes today.
    """
    state = store.state()
    done = state.get("last_reflected", "")
    days = sorted(date.fromisoformat(p.stem) for p in (store.dir / "logs").glob("*.jsonl"))
    todo = [d for d in days if d.isoformat() > done and d <= last_day]
    if reader is not None and last_day.isoformat() > done and last_day not in todo:
        todo.append(last_day)  # learn from the calendar and tasks even on days without conversations
    results = []
    if todo:
        store.snapshot(datetime.now().strftime("%Y-%m-%d_%H%M"))
    for day in todo:
        try:
            home = await reader.digest(day) if reader is not None and day == todo[-1] else ""
            results.append(await reflect_day(store, thinker, day, home))
        except Exception as err:
            log.error("reflection on %s failed: %s", day, err)
            results.append({"day": day.isoformat(), "error": str(err)})
            break
        state["last_reflected"] = day.isoformat()
        store.save_state(state)
    # Start fresh: clear short-term memory, keeping one line about the last day for continuity.
    last_journal = next((r.get("journal") for r in reversed(results) if r.get("journal")), "")
    async with store.lock:
        store._write("CONTEXT.md", f"Yesterday, in short: {last_journal[:500]}\n" if last_journal else "")
        store.rebuild_context()
    if results:
        log.info("reflection: %s", json.dumps(results)[:800])
    return results


async def nightly(store: MemoryStore, thinker: Thinker, reader: "HomeReader | None" = None) -> None:
    hh, mm = (int(x) for x in store.cfg.reflect_at.split(":"))
    await asyncio.sleep(90)
    yesterday = lambda: date.today() - timedelta(days=1)  # noqa: E731
    if store.state().get("last_reflected", "") < yesterday().isoformat():
        try:  # catch up after downtime
            await reflect(store, thinker, yesterday(), reader)
        except Exception as err:
            log.error("catch-up reflection failed: %s", err)
    while True:
        now = datetime.now()
        nxt = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if nxt <= now:
            nxt += timedelta(days=1)
        await asyncio.sleep((nxt - now).total_seconds())
        try:
            await reflect(store, thinker, yesterday(), reader)
        except Exception as err:
            log.error("nightly reflection failed: %s", err)


# ---------- HTTP API ----------
def make_app(store: MemoryStore, thinker: Thinker, reader: "HomeReader | None" = None) -> web.Application:
    routes = web.RouteTableDef()

    @routes.get("/health")
    async def health(_: web.Request) -> web.Response:
        return web.json_response({"ok": True, "dir": str(store.dir)})

    @routes.get("/context")
    async def context(_: web.Request) -> web.Response:
        return web.json_response(store.context())

    @routes.post("/log")
    async def add_log(req: web.Request) -> web.Response:
        data = await req.json()
        channel = str(data.get("channel") or "text")
        async with store.lock:
            if data.get("heard"):
                store.append_log("user", str(data["heard"]), channel)
            if data.get("said"):
                store.append_log("assistant", str(data["said"]), channel)
            if data.get("text"):
                store.append_log(str(data.get("who") or "assistant"), str(data["text"]), channel)
        return web.json_response({"ok": True})

    @routes.post("/remember")
    async def remember(req: web.Request) -> web.Response:
        data = await req.json()
        fact = str(data.get("fact") or "").strip()
        fname = "USER.md" if str(data.get("about") or "user").lower() in ("user", "me", "owner", store.owner.lower()) else "MEMORY.md"
        async with store.lock:
            added = store.add_bullets(fname, [fact])
        return web.json_response({"remembered": added, "file": fname, "already_known": not added and bool(fact)})

    @routes.post("/forget")
    async def forget(req: web.Request) -> web.Response:
        what = str((await req.json()).get("text") or "").strip()
        async with store.lock:
            gone = store.remove_bullets("USER.md", [what]) + store.remove_bullets("MEMORY.md", [what])
        return web.json_response({"forgot": gone})

    @routes.get("/search")
    async def search(req: web.Request) -> web.Response:
        return web.json_response({"results": store.search(req.query.get("q", ""))})

    @routes.post("/reflect")
    async def reflect_now(_: web.Request) -> web.Response:
        return web.json_response({"results": await reflect(store, thinker, date.today(), reader)})

    app = web.Application(client_max_size=2 * 1024 * 1024)
    app.add_routes(routes)
    return app


async def serve(cfg: Config) -> None:
    mc = cfg.memory
    store = MemoryStore(mc, cfg.name, cfg.text.owner_name)
    store.seed()
    async with aiohttp.ClientSession() as http:
        ha = cfg.home_assistant
        await set_home_timezone(cfg.timezone, ha.url, ha.token, http)
        thinker = Thinker(mc, http)
        reader = HomeReader(ha.url, ha.token, http) if mc.read_home and ha.url and ha.token else None
        app = make_app(store, thinker, reader)
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        await web.TCPSite(runner, mc.listen_host, mc.port).start()
        log.info("memory at %s, listening on %s:%d, reflecting nightly at %s", store.dir, mc.listen_host, mc.port, mc.reflect_at)
        await nightly(store, thinker, reader)
