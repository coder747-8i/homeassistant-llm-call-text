# Hairpin NAT fix for calls

**Symptom:** the bot sees the call and gets a LiveKit grant, then the log says
`could not join the call: engine: connection error: wait_pc_connection timed out`.

**Cause:** the bot runs on the same network as your call server (LiveKit). LiveKit tells
everyone to send audio to your **public IP**, and your router won't loop traffic from
inside back to its own public IP. Phones on that Wi-Fi often fail the same way.

**Best fix:** turn on *NAT loopback* for the call ports on your router (NAT reflection on
pfSense/OPNsense, NAT hairpin on UniFi, a hairpin rule on MikroTik). That fixes every device.

**Bot-only fix:** on the bot's machine, send the call ports for the public IP to the call
server's local IP instead:

```bash
sudo ./setup-hairpin.sh <public-ip> <call-server-local-ip>            # ESS ports 30881/tcp, 30882/udp
sudo ./setup-hairpin.sh <public-ip> <call-server-local-ip> 7881 7882  # plain LiveKit ports
sudo systemctl restart emma-call
```

It survives reboots (`emma-hairpin.service`). Undo with `sudo ./setup-hairpin.sh remove`.
The bot's machine must be allowed to reach the call server's local IP on those ports
(check your VLAN firewall rules).

Find the public IP LiveKit uses with `curl -4 ifconfig.me` on the call server, and its
ports in your LiveKit / ESS config (`rtc.tcp_port`, `rtc.udp_port`, or the ESS SFU NodePorts).
