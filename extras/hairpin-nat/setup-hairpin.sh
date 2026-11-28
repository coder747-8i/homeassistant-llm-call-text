#!/usr/bin/env bash
# Send traffic for the call server's PUBLIC address to its LOCAL address instead,
# for when the bot runs on the same network as Element Call / LiveKit and the
# router can't loop back to its own public IP (no NAT loopback / hairpin NAT).
#
#   sudo ./setup-hairpin.sh PUBLIC_IP LOCAL_IP [TCP_PORT] [UDP_PORT]
#   sudo ./setup-hairpin.sh remove
#
# Defaults are the ESS (Element Server Suite) LiveKit ports: 30881/tcp and 30882/udp.
set -euo pipefail
NFT=/etc/emma/hairpin.nft
UNIT=/etc/systemd/system/emma-hairpin.service
[ "$(id -u)" = 0 ] || { echo "run as root (sudo)"; exit 1; }

if [ "${1:-}" = remove ]; then
  systemctl disable --now emma-hairpin.service 2>/dev/null || true
  nft delete table ip emma_hairpin 2>/dev/null || true
  rm -f "$NFT" "$UNIT"; systemctl daemon-reload
  echo "removed"; exit 0
fi

PUB=${1:?usage: $0 PUBLIC_IP LOCAL_IP [TCP_PORT] [UDP_PORT]}
LOCAL=${2:?usage: $0 PUBLIC_IP LOCAL_IP [TCP_PORT] [UDP_PORT]}
TCP=${3:-30881}
UDP=${4:-30882}
ip4='^([0-9]{1,3}\.){3}[0-9]{1,3}$'
[[ $PUB =~ $ip4 && $LOCAL =~ $ip4 ]] || { echo "PUBLIC_IP and LOCAL_IP must be IPv4 addresses"; exit 1; }
[[ $TCP =~ ^[0-9]+$ && $UDP =~ ^[0-9]+$ ]] || { echo "ports must be numbers"; exit 1; }

mkdir -p /etc/emma
cat > "$NFT" <<NFT
table ip emma_hairpin
delete table ip emma_hairpin
table ip emma_hairpin {
  chain output {
    type nat hook output priority -100;
    ip daddr $PUB tcp dport $TCP dnat to $LOCAL
    ip daddr $PUB udp dport $UDP dnat to $LOCAL
  }
}
NFT
cat > "$UNIT" <<UNITEOF
[Unit]
Description=Emma: reach the call server by its local address (hairpin NAT)
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/usr/sbin/nft -f $NFT
ExecStop=/usr/sbin/nft delete table ip emma_hairpin

[Install]
WantedBy=multi-user.target
UNITEOF
systemctl daemon-reload
systemctl enable -q emma-hairpin.service
systemctl restart emma-hairpin.service
echo "on: $PUB tcp/$TCP udp/$UDP -> $LOCAL"
if timeout 3 bash -c "echo > /dev/tcp/$LOCAL/$TCP" 2>/dev/null; then
  echo "ok: $LOCAL:$TCP answers"
else
  echo "warning: $LOCAL:$TCP doesn't answer: check the VLAN firewall lets this box reach it"
fi
