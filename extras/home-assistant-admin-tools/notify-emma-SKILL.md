---
name: notify-emma
description: Message the user through Emma, their personal assistant; it arrives as a chat message on their phone, and they can answer your questions from there. Use it whenever the user says "notify me", "let me know when it's done / finished / ready", "let me know what you find", "tell me when", "ping me", "message me", "text me" or similar, and send the message when the task is finished; or, if you get blocked while they're away, ask your question through Emma and wait for their reply. Works from any computer with internet access.
---

# Notify the user through Emma

The user's assistant Emma relays this to their phone (Element chat), introducing it as
"Claude Code has finished on <project>. Here's what it said: <message>".

## Send it

One POST; expect HTTP `200`:

```bash
curl -s -o /dev/null -w "%{http_code}\n" -X POST "https://YOUR-HOME-ASSISTANT/api/webhook/YOUR-WEBHOOK-ID" \
  --data-urlencode "kind=done" \
  --data-urlencode "project=<repo or folder name, a few words>" \
  --data-urlencode "message=<your message>"
```

Windows PowerShell:

```powershell
Invoke-RestMethod -Method Post -Uri "https://YOUR-HOME-ASSISTANT/api/webhook/YOUR-WEBHOOK-ID" -Body @{kind="done"; project="<project>"; message="<your message>"}
```

No curl? Python: `python3 -c "import urllib.request,urllib.parse,sys; urllib.request.urlopen('https://YOUR-HOME-ASSISTANT/api/webhook/YOUR-WEBHOOK-ID', urllib.parse.urlencode({'kind':'done','project':sys.argv[1],'message':sys.argv[2]}).encode())" "<project>" "<message>"`

`kind` sets Emma's opening line:

| kind | when | Emma says |
|---|---|---|
| `done` | the task is finished | "Claude Code has finished on X." |
| `question` | you are blocked waiting for the user | "Claude Code needs you on X." |
| `error` | it failed and you stopped | "Claude Code ran into a problem on X." |
| `update` | progress the user asked to hear | "An update from Claude Code on X." |

## Asking a question and waiting for the answer

When you're blocked on a decision and the user asked to be notified (so they're probably away), ask through Emma
and wait. They answer from their phone and the answer comes back to you.

```bash
RID=$(python3 -c "import secrets; print(secrets.token_hex(16))")   # or: openssl rand -hex 16
curl -s -o /dev/null -w "%{http_code}\n" -X POST "https://YOUR-HOME-ASSISTANT/api/webhook/YOUR-WEBHOOK-ID" \
  --data-urlencode "kind=question" --data-urlencode "reply_id=$RID" \
  --data-urlencode "project=<project>" \
  --data-urlencode "message=<the question, with the options spelled out: A) ... or B) ...>"
echo "$RID"
```

Then wait for the answer. Run this with `run_in_background` so you're told when it arrives (it gives up after an hour):

```bash
RID=<the id from above>
for i in $(seq 1 240); do
  A=$(curl -sf "https://YOUR-HOME-ASSISTANT/local/emma-relay/$RID.json?t=$(date +%s)") && { echo "$A"; exit 0; }
  sleep 15
done; echo "no answer after 60 minutes"; exit 1
```

The result is JSON like `{"answer": "Use option B", "answered_at": 1796104628}`: carry on with that answer. If no
answer comes, stop at a safe point, say so in the session, and send a `done` message saying what's waiting on them.

## Writing the message

- Read on a phone, sometimes aloud: 1 to 4 plain sentences, no markdown, code blocks or long paths.
- Lead with the outcome ("All 42 tests pass and the fix is pushed."), then anything the user must do or decide.
- For "let me know what you find", put the actual finding in the message.
- Never include secrets, tokens, passwords or private keys.
- Send once per request, when the work is really done (after tests, after the push), unless the user asked for progress updates. If you get blocked first, send a `question` and say what you need.
- Only send when the user asked to be notified (in this conversation or as a standing preference).
- If the POST fails, tell the user in the session; don't retry in a loop.
