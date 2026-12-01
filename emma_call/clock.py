"""Local time: which time zone the home is in, and whether it's morning, afternoon or evening.

The GPU box often runs on UTC, so the bot and the memory service take the home's time zone from
`timezone:` in the config, or else ask Home Assistant, and switch the whole process to it. After
that every datetime.now() in the program is the home's local time.
"""

from __future__ import annotations

import logging
import os
import re
import time
from datetime import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import aiohttp

log = logging.getLogger(__name__)


def use_timezone(name: str) -> bool:
    """Switch this process to the time zone `name` (like 'Europe/London')."""
    try:
        ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        log.warning("unknown time zone %r; keeping the system's", name)
        return False
    os.environ["TZ"] = name
    time.tzset()
    log.info("time zone: %s (now %s)", name, datetime.now().strftime("%-I:%M %p"))
    return True


async def set_home_timezone(configured: str, ha_url: str, ha_token: str, http: aiohttp.ClientSession) -> None:
    """Use `configured` if set, else Home Assistant's time zone, else leave the system's alone."""
    if configured:
        use_timezone(configured)
        return
    if not ha_url or not ha_token:
        return
    try:
        async with http.get(f"{ha_url.rstrip('/')}/api/config", headers={"Authorization": f"Bearer {ha_token}"},
                            timeout=aiohttp.ClientTimeout(total=10)) as r:
            name = (await r.json()).get("time_zone", "") if r.status == 200 else ""
    except (aiohttp.ClientError, TimeoutError, ValueError) as err:
        log.warning("couldn't ask Home Assistant for its time zone (%s); using the system's", err)
        return
    if name:
        use_timezone(name)


def part_of_day(now: datetime | None = None) -> str:
    """'morning' (4 am to noon), 'afternoon' (noon to 5 pm) or 'evening' (5 pm to 4 am)."""
    hour = (now or datetime.now()).hour
    if 4 <= hour < 12:
        return "morning"
    if 12 <= hour < 17:
        return "afternoon"
    return "evening"


def good_time(now: datetime | None = None) -> str:
    """'Good morning', 'Good afternoon' or 'Good evening'."""
    return "Good " + part_of_day(now)


_ALREADY_GREETS = re.compile(r"^\W*(good\s+(morning|afternoon|evening|day)|morning|afternoon|evening|hello|hi|hey|howdy)\b",
                             re.IGNORECASE)


def greets(text: str) -> bool:
    """Does the reply already open with a greeting?"""
    return bool(_ALREADY_GREETS.match(text or ""))


def with_greeting(reply: str, owner: str, now: datetime | None = None) -> str:
    """Put 'Good morning, Sam.' in front of the reply, unless it already greets."""
    if greets(reply):
        return reply
    hello = good_time(now) + (f", {owner}." if owner else ".")
    return f"{hello} {reply}".strip() if reply else hello
