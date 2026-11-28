# "Read logs" tool for your assistant

Lets your Home Assistant AI agent answer questions like *"any errors today?"* or
*"why is the lock offline?"* by reading recent logs. Works by text, voice and calls.
Repeated lines are grouped (`19x ... first 09:13, last 12:25`) and labelled with the
integration they came from, so even small local models can follow them.

## Install

1. Copy `read_logs.py` to `/config/emma_tools/read_logs.py`.
2. Add the `shell_command` from `configuration.yaml` here to your `configuration.yaml`.
3. Add the `read_logs` script from `scripts.yaml` to your `scripts.yaml`.
4. Restart Home Assistant.
5. Settings > Voice assistants > Expose: expose **Read logs** to Assist.

Your AI agent needs "Control Home Assistant" (the Assist API) turned on, which is the default.

## Other logs (optional)

Z-Wave JS UI and Mosquitto logs are read too, if you mount them read-only into the
Home Assistant container:

```yaml
    volumes:
      - /path/to/zwave-js-ui/store/logs:/logs/zwave:ro
      - /path/to/mosquitto/log:/logs/mosquitto:ro
```

Paths are set in the `SOURCES` table at the top of `read_logs.py`.
