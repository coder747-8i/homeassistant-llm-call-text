#!/usr/bin/env python3
"""Store an answer for a program that asked the user a question through Emma (e.g. Claude Code).

  relay_write.py REPLY_ID ANSWER

Writes /config/www/emma-relay/REPLY_ID.json, which the asker fetches from
https://<home assistant>/local/emma-relay/REPLY_ID.json. REPLY_ID is a long random string the asker
made up, so nobody else can guess the address. Files older than 7 days are removed.
"""
import json
import re
import sys
import time
from pathlib import Path

DIR = Path("/config/www/emma-relay")


def main() -> int:
    if len(sys.argv) < 3:
        print("usage: relay_write.py REPLY_ID ANSWER")
        return 2
    reply_id, answer = sys.argv[1].strip(), " ".join(sys.argv[2:]).strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{16,80}", reply_id):
        print("bad reply id")
        return 2
    DIR.mkdir(parents=True, exist_ok=True)
    (DIR / f"{reply_id}.json").write_text(json.dumps({"answer": answer[:4000], "answered_at": int(time.time())}))
    for old in DIR.glob("*.json"):
        if time.time() - old.stat().st_mtime > 7 * 86400:
            old.unlink(missing_ok=True)
    print("ok")
    return 0


if __name__ == "__main__":
    sys.exit(main())
