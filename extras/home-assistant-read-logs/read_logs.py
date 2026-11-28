#!/usr/bin/env python3
"""Summarise recent log lines for the AI assistant (called by shell_command.emma_read_logs).

  read_logs.py SOURCE LEVEL HOURS [SEARCH...]
    SOURCE  homeassistant | zwave | mqtt | all
    LEVEL   error | warning | all
    HOURS   how far back (1-168)
    SEARCH  optional words; only lines containing all of them

Repeated messages are grouped ("18x ... first 09:13, last 12:11") so a small model
can read a day of logs in a few hundred words.
"""

from __future__ import annotations

import gzip
import re
import sys
import time
from collections import OrderedDict
from datetime import datetime, timedelta
from pathlib import Path

SOURCES = {
    "homeassistant": ("Home Assistant", ["/config/home-assistant.log.1", "/config/home-assistant.log"]),
    "zwave": ("Z-Wave JS", ["/logs/zwave/zwavejs_current.log"]),
    "mqtt": ("Mosquitto MQTT", ["/logs/mosquitto/mosquitto.log"]),
}
MAX_GROUPS = 12
MAX_MSG = 220

HA_LINE = re.compile(
    r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)\.\d+(?:[+-]\d\d:\d\d)? (\w+) \([^)]*\) \[([^\]]+)\] (.*)$"
)
ISO_TS = re.compile(r"^(\d{4}-\d\d-\d\d)[T ](\d\d:\d\d:\d\d)(?:\.\d+)?(Z|[+-]\d\d:?\d\d)?\s+(.*)$")
EPOCH_TS = re.compile(r"^(\d{10}): (.*)$")
LEVEL_WORDS = [
    ("error", re.compile(r"\b(error|err|fatal|critical|exception|failed|failure)\b", re.I)),
    ("warning", re.compile(r"\b(warn|warning|timeout|timed out|disconnect\w*|unreachable|retry\w*)\b", re.I)),
]
RANK = {"error": 2, "warning": 1, "info": 0}

# Python libraries -> the integration a person would recognise
LIBRARIES = {
    "pynetgear": "Netgear", "zwave_js_server": "Z-Wave", "paho": "MQTT", "aiohttp": "network",
    "pychromecast": "Chromecast", "pyatv": "Apple TV", "aiohue": "Philips Hue", "zeroconf": "network discovery",
    "serialx": "serial ports", "hass_nabucasa": "Home Assistant Cloud", "aioesphomeapi": "ESPHome",
}


def friendly(where: str) -> str:
    """'homeassistant.components.zwave_js.lock' -> 'Z-Wave JS integration'."""
    if not where:
        return ""
    m = re.match(r"(?:homeassistant\.components|custom_components)\.([a-z0-9_]+)", where)
    if m:
        return m[1].replace("_", " ").replace("zwave js", "Z-Wave JS").title().replace("Z-Wave Js", "Z-Wave JS") + " integration"
    if where.startswith("homeassistant."):
        return "Home Assistant core"
    lib = where.split(".")[0]
    return f"{LIBRARIES[lib]} integration" if lib in LIBRARIES else where


def guess_level(text: str) -> str:
    for level, rx in LEVEL_WORDS:
        if rx.search(text):
            return level
    return "info"


def normalise(msg: str) -> str:
    """Make repeats of the same problem look identical (numbers, ids, addresses)."""
    msg = re.sub(r"0x[0-9a-f]+", "#", msg, flags=re.I)
    msg = re.sub(r"\b\d+(\.\d+)?\b", "#", msg)
    return msg[:160]


def read_lines(paths: list[str]) -> list[str]:
    lines: list[str] = []
    for p in paths:
        path = Path(p)
        if not path.exists():
            continue
        opener = gzip.open if path.suffix == ".gz" else open
        try:
            with opener(path, "rt", errors="replace") as f:
                lines.extend(f.read().splitlines()[-20000:])
        except OSError:
            continue
    return lines


def parse(source: str, lines: list[str]):
    """Yield (datetime, level, where, message) per log entry."""
    local_offset = timedelta(seconds=-time.timezone if not time.daylight else -time.altzone)
    for line in lines:
        if source == "homeassistant":
            m = HA_LINE.match(line)
            if not m:
                continue  # traceback / continuation line
            ts = datetime.strptime(m[1], "%Y-%m-%d %H:%M:%S")
            level = m[2].lower()
            level = {"critical": "error", "fatal": "error"}.get(level, level)
            yield ts, level, m[3], m[4]
            continue
        m = EPOCH_TS.match(line)
        if m:
            yield datetime.fromtimestamp(int(m[1])), guess_level(m[2]), "", m[2]
            continue
        m = ISO_TS.match(line)
        if m:
            ts = datetime.strptime(f"{m[1]} {m[2]}", "%Y-%m-%d %H:%M:%S")
            if m[3] == "Z":
                ts += local_offset  # UTC -> local time
            rest = m[4]
            lv = re.match(r"(?:\w+\s+)?(ERROR|WARN\w*|INFO|DEBUG|SILLY|VERBOSE)\b", rest)
            level = guess_level(rest) if not lv else ("error" if lv[1] == "ERROR" else "warning" if lv[1].startswith("WARN") else guess_level(rest))
            yield ts, level, "", rest


def summarise(source: str, level: str, hours: int, words: list[str]) -> str:
    name, paths = SOURCES[source]
    lines = read_lines(paths)
    if not lines:
        return f"{name}: no log file found."
    since = datetime.now() - timedelta(hours=hours)
    min_rank = {"error": 2, "warning": 1, "all": 0}[level]
    groups: OrderedDict[tuple, dict] = OrderedDict()
    counts = {"error": 0, "warning": 0, "info": 0}
    for ts, lv, where, msg in parse(source, lines):
        if ts < since:
            continue
        counts[lv if lv in counts else "info"] += 1
        if RANK.get(lv, 0) < min_rank:
            continue
        text = f"{where} {msg}".lower()
        if words and not all(w in text for w in words):
            continue
        key = (lv, where, normalise(msg))
        g = groups.get(key)
        if g is None:
            groups[key] = {"n": 1, "first": ts, "last": ts, "msg": msg, "lv": lv, "where": where}
        else:
            g["n"] += 1
            g["last"] = ts
            g["msg"] = msg
    head = f"{name} log, last {hours}h: {counts['error']} errors, {counts['warning']} warnings"
    if words:
        head += f" (showing only lines with: {' '.join(words)})"
    if not groups:
        return head + ". Nothing matching."
    ordered = sorted(groups.values(), key=lambda g: (RANK.get(g["lv"], 0), g["last"]), reverse=True)
    out = [head + ":"]
    for g in ordered[:MAX_GROUPS]:
        when = g["last"].strftime("%a %H:%M")
        span = f"{g['n']}x, first {g['first'].strftime('%a %H:%M')}, last {when}" if g["n"] > 1 else when
        where = f" [{friendly(g['where'])}]" if g["where"] else ""
        out.append(f"- {g['lv'].upper()}{where} {g['msg'][:MAX_MSG]} ({span})")
    if len(ordered) > MAX_GROUPS:
        out.append(f"- ...and {len(ordered) - MAX_GROUPS} other kinds of messages")
    return "\n".join(out)


def main() -> None:
    args = sys.argv[1:]
    source = (args[0] if args else "all").lower()
    level = (args[1] if len(args) > 1 else "warning").lower()
    try:
        hours = max(1, min(168, int(args[2]))) if len(args) > 2 else 24
    except ValueError:
        hours = 24
    words = [w.lower() for w in args[3:] if w.strip()]
    if level not in ("error", "warning", "all"):
        level = "warning"
    sources = list(SOURCES) if source not in SOURCES else [source]
    print("\n\n".join(summarise(s, level, hours, words) for s in sources))


if __name__ == "__main__":
    main()
