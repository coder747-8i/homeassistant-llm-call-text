#!/bin/bash
# Quick health check for Emma's box.
ok()  { printf '  \033[32mOK\033[0m   %s\n' "$*"; }
bad() { printf '  \033[31mFAIL\033[0m %s\n' "$*"; }
echo "Services:"
for s in emma-firewall emma-whisper emma-kokoro emma-chatterbox emma-voice-bridge emma-searxng emma-call emma-memory ollama; do
  systemctl cat $s >/dev/null 2>&1 || continue   # not installed
  st=$(systemctl is-active $s 2>/dev/null); [ "$st" = active ] && ok "$s" || bad "$s ($st)  ->  journalctl -u $s -n 50"
done
echo "Ports:"
port() { systemctl cat $3 >/dev/null 2>&1 || return 0; (exec 3<>/dev/tcp/127.0.0.1/$1) 2>/dev/null && ok "$2 on $1" || bad "$2 on $1 not answering"; }
port 10300 "Whisper" emma-whisper; port 10310 "Voice bridge" emma-voice-bridge; port 8880 "Kokoro" emma-kokoro; port 8881 "Chatterbox" emma-chatterbox
port 8888 "SearXNG" emma-searxng; port 11434 "Ollama" ollama; port 8890 "Memory" emma-memory
echo "Checks:"
if systemctl cat emma-searxng >/dev/null 2>&1; then
  curl -sf "http://127.0.0.1:8888/search?q=weather&format=json" | grep -q '"results"' && ok "SearXNG returns JSON" || bad "SearXNG JSON search (is 'json' in /etc/emma/searxng.yml formats?)"
fi
curl -sf http://127.0.0.1:8880/v1/audio/voices | grep -q '"bf_' && ok "Kokoro voices loaded" || bad "Kokoro voices"
if systemctl cat emma-chatterbox >/dev/null 2>&1; then
  curl -sf http://127.0.0.1:8881/v1/audio/voices | grep -q '\.wav' && ok "Chatterbox voices loaded" || bad "Chatterbox voices (still loading? journalctl -u emma-chatterbox)"
fi
command -v emma-voice >/dev/null && emma-voice 2>/dev/null | head -1 | sed 's/^/  Voice: /'
[ -s /etc/emma/emma-call.yaml ] && ok "emma-call is set up" || bad "emma-call not set up: sudo emma-call setup"
if command -v nvidia-smi >/dev/null; then
  nvidia-smi -L >/dev/null 2>&1 && ok "GPU: $(nvidia-smi --query-gpu=name,memory.used,memory.total --format=csv,noheader)" || bad "nvidia-smi (GPU not visible)"
fi
command -v ollama >/dev/null && { echo "Ollama models loaded:"; ollama ps 2>/dev/null | sed 's/^/    /'; }
if command -v tailscale >/dev/null; then ip=$(tailscale ip -4 2>/dev/null); [ -n "$ip" ] && ok "Tailscale IP: $ip" || bad "Tailscale not logged in (tailscale up)"; fi
