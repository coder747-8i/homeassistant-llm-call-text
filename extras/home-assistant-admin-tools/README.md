# Admin tools: full control, scheduled actions, automations, and Claude Code messages

Gives the assistant the run of Home Assistant (for admin users only) and lets other tools message you.

| Tool (script) | What the assistant can do with it |
|---|---|
| **Home summary** | "What's going on at home?": who's home, locks, open doors, lights on, motion, thermostat, temperatures, weather, TVs and what's playing, problems, low batteries, timers, tasks due |
| **Find devices** | Look up *any* entity (not only exposed ones) by words or type |
| **Control anything** | Run any action on any entity (`switch.turn_off`, `media_player.volume_set`, `climate.set_temperature`, …). Restart/stop, backups and shell commands are blocked |
| **Schedule action** | "At 10 pm turn off the lamp", "in 20 minutes turn off the TV", "every weekday at 6:30 turn on the lamp". One-time ones message you when done and delete themselves. For repeating ones the tool refuses until the assistant has asked whether you want a message every time |
| **Cancel scheduled action** | "Cancel the lamp at 10 pm" |
| **Manage automations** | List, explain, turn on/off, run now, delete, and switch "message me each time" on or off |
| **Create automation** | "When there's motion in the living room after sunset, turn on the lamp" (the assistant reads the plan back first) |

Messages go through the bot's [Home Assistant messages](../../README.md#messages-from-home-assistant).

## Setup

1. Create a long-lived access token for an admin and put it in `secrets.yaml` as
   `emma_self_auth: "Bearer <token>"`.
2. Add [`configuration.yaml`](configuration.yaml) to yours and restart Home Assistant.
3. Add [`scripts.yaml`](scripts.yaml) to `scripts.yaml`, replace `YOUR_ADMIN_USER_ID` with the user IDs allowed to
   use these tools (calls from automations and from users not in the list are refused), reload scripts,
   and expose every script except *Emma scheduled run* to Assist.
4. Add lines like these to your agent's instructions:

   ```
   - Home summary: when asked for a summary or status, call Home summary and give a short natural report of what matters. Always mention unlocked locks and open doors.
   - You can do anything in Home Assistant: Find devices to look anything up (search before saying you don't know), Control anything to act on it.
   - "At 10 pm turn off the lamp" or "in 20 minutes turn off the TV" means Schedule action, not a timer. It's one-time unless the user says it repeats; before a repeating one, ask whether they want a message every time.
   - To cancel something you scheduled, use Cancel scheduled action. Use Manage automations for everything else about automations; ask before deleting one you didn't make.
   - For "when something happens, do something" use Create automation, after reading the plan back.
   ```

A model with more room helps: these tools make the prompt longer, so give the agent a context of 16k tokens.

## Claude Code (or anything else) can message you

[`claude-code-automation.yaml`](claude-code-automation.yaml) is a webhook automation: anything that POSTs to
`https://<your Home Assistant>/api/webhook/<webhook id>` with `message`, optional `project` and `kind`
(`done`, `question`, `error`, `update`) gets relayed by the bot:

> Claude Code has finished on homeserver.
>
> Here's what it said: All tests pass and the fix is pushed.

Use a long random webhook ID: anyone who has it can send you messages (and nothing else).

[`notify-emma-SKILL.md`](notify-emma-SKILL.md) is a Claude Code skill that uses it whenever you say "let me
know when it's done". Put your webhook URL in it, save it as `~/.claude/skills/notify-emma/SKILL.md`, or
zip the `notify-emma` folder and upload it under Settings → Capabilities → Skills on claude.ai so
Claude Code picks it up on every computer you sign in on.
