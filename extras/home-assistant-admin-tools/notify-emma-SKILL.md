---
name: notify-emma
description: Message the user through Emma, their personal assistant; it arrives as a chat message on their phone. Use it whenever the user says "notify me", "let me know when it's done / finished / ready", "let me know what you find", "tell me when", "ping me", "message me", "text me" or similar, and send the message when the task is finished (or as soon as you are blocked and need their answer). Works from any computer with internet access.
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

## Writing the message

- Read on a phone, sometimes aloud: 1 to 4 plain sentences, no markdown, code blocks or long paths.
- Lead with the outcome ("All 42 tests pass and the fix is pushed."), then anything the user must do or decide.
- For "let me know what you find", put the actual finding in the message.
- Never include secrets, tokens, passwords or private keys.
- Send once per request, when the work is really done (after tests, after the push), unless the user asked for progress updates. If you get blocked first, send a `question` and say what you need.
- Only send when the user asked to be notified (in this conversation or as a standing preference).
- If the POST fails, tell the user in the session; don't retry in a loop.
