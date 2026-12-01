# Timers that work from chat and calls

Home Assistant's own timers only work on voice devices that support them (Voice PE, ESPHome
satellites). From the bot, the conversation API or the Home Assistant app you get
*"Sorry, timers are not supported on this device"*. This extra gives the assistant its own timers:

- "Set a 10 minute timer for the pasta", "how long is left?", "cancel the pasta timer", "cancel all timers"
- Up to three at once, each with a name, kept across Home Assistant restarts
- When one finishes, the bot messages you in your chat ("Your pasta timer is done!"),
  so Element X notifies you. Needs the bot's [Home Assistant messages](../../README.md#messages-from-home-assistant).

## Setup

1. **Helpers** (Settings → Devices & services → Helpers → Create helper), three of each:
   - Timer: `Emma timer 1`, `Emma timer 2`, `Emma timer 3`, with *Restore* on
     (gives `timer.emma_timer_1` … `_3`)
   - Text: `Emma timer 1 label`, `Emma timer 2 label`, `Emma timer 3 label`
     (gives `input_text.emma_timer_1_label` … `_3_label`)
2. **Scripts**: add [`scripts.yaml`](scripts.yaml) to your `scripts.yaml`, reload scripts, and expose
   *Start timer*, *Check timers* and *Cancel timer* to Assist.
3. **Automations**: add [`automations.yaml`](automations.yaml) to `automations.yaml` (the timer-finished
   message, and a re-apply after start-up).
4. **Timer commands**: add [`configuration.yaml`](configuration.yaml) to `configuration.yaml` and restart
   Home Assistant. This points Home Assistant's own timer commands (built-in sentences *and* the AI's
   built-in "cancel all timers" tool) at these scripts, so plain commands run instantly. Home Assistant
   logs "Intent HassStartTimer is being overwritten" once; that's expected.
5. Add a line to your AI agent's instructions:

   ```
   - Timers: use the Start timer, Check timers and Cancel timer tools (never say timers are not supported). When one finishes, the user gets a message automatically.
   ```

Remove step 4 if you later add a voice device that should ring its own timers.

Limits: the built-in sentences don't pick up names ("set a 2 minute pizza timer" becomes a
"2 minute" timer); the AI does. No pause or add-time yet.
