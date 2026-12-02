#!/bin/bash
# emma-call installer: native (no Docker) on Debian 12/13, Ubuntu 24.04+, or a Proxmox LXC.
#
#   sudo ./install.sh          # the bot + its voice: emma-call, Whisper, Kokoro
#   sudo ./install.sh all      # also: Ollama (AI), SearXNG (web search), the Home Assistant
#                              #       voice bridge and a Tailscale-only firewall
#   sudo ./install.sh kokoro   # just one part (base whisper kokoro bridge searxng call ollama firewall)
#   sudo ./install.sh chatterbox  # optional: a more natural GPU voice (then: sudo emma-voice chatterbox)
#
# Safe to run again: it updates what's there and never overwrites your config files.
# Services (all systemd, user "emma"):
#   emma-whisper        speech-to-text for Home Assistant + calls   tcp 10300
#   emma-kokoro         Emma's voice engine (local only)            127.0.0.1:8880
#   emma-chatterbox     optional GPU voice engine (local only)      127.0.0.1:8881
#   emma-voice-bridge   Emma's voice for Home Assistant (Wyoming)   tcp 10310
#   emma-searxng        web search for the AI                       tcp 8888
#   emma-call           answers Element X calls                     (outbound only)
#   emma-memory         long-term memory (Markdown in /var/lib/emma/memory)  tcp 8890
#   ollama              the AI model (GPU)                          tcp 11434
set -euo pipefail

KOKORO_REF="${KOKORO_REF:-v0.10.0}"
SEARXNG_REF="${SEARXNG_REF:-master}"
# Chatterbox-TTS-Server and its chatterbox fork, pinned to commits that were checked.
CHATTERBOX_SERVER_REF="${CHATTERBOX_SERVER_REF:-915ae289340e10c6047f27f47e22eae9bf350c32}"
CHATTERBOX_REF="${CHATTERBOX_REF:-df73ac81662c9354e0d408832a876ddd72a42480}"
WHISPER_MODEL="${WHISPER_MODEL:-small-int8}"
PY=3.12

SRC="$(cd "$(dirname "$0")" && pwd)"
OPT=/opt/emma
ETC=/etc/emma
VAR=/var/lib/emma
UV=/usr/local/bin/uv

say()  { printf '\n\033[1;36m== %s\033[0m\n' "$*"; }
warn() { printf '\033[1;33m!! %s\033[0m\n' "$*"; }

[ "$(id -u)" = 0 ] || { echo "Run as root: sudo ./install.sh"; exit 1; }

PARTS=("$@")
[ ${#PARTS[@]} -eq 0 ] && PARTS=(base whisper kokoro call)
[ "${PARTS[0]:-}" = all ] && PARTS=(base whisper kokoro bridge searxng call ollama firewall)
want() { local p; for p in "${PARTS[@]}"; do [ "$p" = "$1" ] && return 0; done; return 1; }
# Every part needs the base.
[[ " ${PARTS[*]} " == *" base "* ]] || PARTS=(base "${PARTS[@]}")

# Runs as the emma user. If emma can't read the current folder (e.g. the repo is in /root),
# run from $OPT instead, so uv and git don't fail looking for config files there.
as_emma() {
  ( runuser -u emma -- test -r "$PWD" -a -x "$PWD" 2>/dev/null || cd $OPT
    runuser -u emma -- env HOME=$OPT UV_CACHE_DIR=$VAR/.uv-cache UV_PYTHON_INSTALL_DIR=$OPT/python "$@" )
}
new_venv() { [ -x "$1/bin/python" ] || as_emma $UV venv -q --python $PY "$1"; }
pip_in()   { local venv=$1; shift; as_emma env VIRTUAL_ENV="$venv" $UV pip install -q "$@"; }
unit()     { install -m 644 "$SRC/systemd/$1" /etc/systemd/system/; }
config_once() {  # copy an example config only if the real one doesn't exist yet
  if [ ! -e "$2" ]; then install -m "${3:-640}" -o root -g emma "$1" "$2"; echo "created $2"; else echo "kept existing $2"; fi
}

# ---------------------------------------------------------------- base
if want base; then
  say "System packages"
  export DEBIAN_FRONTEND=noninteractive
  apt-get update -q
  apt-get install -y -q --no-install-recommends \
    ca-certificates curl git espeak-ng espeak-ng-data libsndfile1 libjemalloc2 nftables openssl \
    build-essential cmake zstd
  if [ ! -x $UV ]; then
    say "uv (Python manager)"
    curl -LsSf https://astral.sh/uv/install.sh | env UV_INSTALL_DIR=/usr/local/bin INSTALLER_NO_MODIFY_PATH=1 sh
  else
    $UV self update -q || true
  fi
  id emma >/dev/null 2>&1 || useradd --system --home-dir $OPT --shell /usr/sbin/nologin emma
  install -d -o emma -g emma $OPT $VAR $OPT/models
  install -d -o root -g emma -m 750 $ETC
  # Kokoro's phonemizer looks here.
  if [ ! -e /usr/share/espeak-ng-data/phontab ]; then
    mkdir -p /usr/share/espeak-ng-data
    ln -sf /usr/lib/*/espeak-ng-data/* /usr/share/espeak-ng-data/ 2>/dev/null || true
  fi
  config_once "$SRC/config/emma.env.example" $ETC/emma.env
  install -m 755 "$SRC/tools/emma-voice" /usr/local/bin/emma-voice
fi

# ---------------------------------------------------------------- whisper
if want whisper; then
  say "Whisper (speech to text)"
  new_venv $OPT/whisper
  pip_in $OPT/whisper --upgrade wyoming-faster-whisper
  install -d -o emma -g emma $VAR/whisper
  unit emma-whisper.service
fi

# ---------------------------------------------------------------- kokoro
if want kokoro; then
  say "Kokoro (Emma's voice), $KOKORO_REF"
  if [ ! -d $OPT/kokoro/.git ]; then
    as_emma git clone -q --depth 1 --branch "$KOKORO_REF" https://github.com/remsky/Kokoro-FastAPI.git $OPT/kokoro
  else
    as_emma git -C $OPT/kokoro fetch -q --depth 1 origin tag "$KOKORO_REF"
    as_emma git -C $OPT/kokoro checkout -q -f "$KOKORO_REF"
  fi
  (cd $OPT/kokoro && as_emma env UV_PYTHON=$PY $UV sync -q --frozen --extra cpu --no-install-project \
     && as_emma .venv/bin/python docker/scripts/download_model.py --output api/src/models/v1_0)
  unit emma-kokoro.service
fi

# ---------------------------------------------------------------- chatterbox (optional)
if want chatterbox; then
  say "Chatterbox Turbo (natural GPU voice)"
  command -v nvidia-smi >/dev/null && nvidia-smi -L >/dev/null 2>&1 \
    || warn "No working GPU: Chatterbox would run on the CPU, far too slowly for calls."
  if [ ! -d $OPT/chatterbox/.git ]; then
    as_emma git clone -q https://github.com/devnen/Chatterbox-TTS-Server.git $OPT/chatterbox
  else
    as_emma git -C $OPT/chatterbox fetch -q origin
  fi
  as_emma git -C $OPT/chatterbox checkout -q -f "$CHATTERBOX_SERVER_REF"
  # Python 3.10 is the version Chatterbox has wheels for. CUDA 12.1 PyTorch still supports
  # older cards (GTX 10xx / Pascal), unlike the CUDA 12.8 builds.
  [ -x $OPT/chatterbox-venv/bin/python ] || as_emma $UV venv -q --python 3.10 $OPT/chatterbox-venv
  (cd $OPT/chatterbox \
    && pip_in $OPT/chatterbox-venv --index-strategy unsafe-best-match -r requirements-nvidia.txt "setuptools<81" "numpy<2" \
    && pip_in $OPT/chatterbox-venv --no-deps \
         "chatterbox-tts @ git+https://github.com/devnen/chatterbox-v2.git@$CHATTERBOX_REF" \
         s3tokenizer==0.3.0 onnx==1.16.0)
  install -d -o emma -g emma $VAR/chatterbox
  if [ ! -e $OPT/chatterbox/config.yaml ]; then
    install -m 644 -o emma -g emma "$SRC/config/chatterbox.yaml" $OPT/chatterbox/config.yaml
    echo "created $OPT/chatterbox/config.yaml"
  fi
  unit emma-chatterbox.service
fi

# ---------------------------------------------------------------- bridge
if want bridge; then
  say "Voice bridge (Kokoro -> Home Assistant)"
  new_venv $OPT/voice-bridge
  pip_in $OPT/voice-bridge --upgrade wyoming-openai
  unit emma-voice-bridge.service
fi

# ---------------------------------------------------------------- searxng
if want searxng; then
  say "SearXNG (web search)"
  if [ ! -d $OPT/searxng/.git ]; then
    as_emma git clone -q --depth 1 --branch "$SEARXNG_REF" https://github.com/searxng/searxng.git $OPT/searxng
  else
    as_emma git -C $OPT/searxng pull -q --ff-only || warn "SearXNG update skipped"
  fi
  new_venv $OPT/searxng-venv
  (cd $OPT/searxng && pip_in $OPT/searxng-venv --upgrade setuptools wheel \
     && pip_in $OPT/searxng-venv --upgrade -r requirements.txt -r requirements-server.txt \
     && pip_in $OPT/searxng-venv --no-build-isolation -e .)
  if [ ! -e $ETC/searxng.yml ]; then
    sed "s/__SECRET__/$(openssl rand -hex 32)/" "$SRC/config/searxng.yml" > $ETC/searxng.yml
    chown root:emma $ETC/searxng.yml; chmod 640 $ETC/searxng.yml
    echo "created $ETC/searxng.yml"
  fi
  unit emma-searxng.service
fi

# ---------------------------------------------------------------- call bot
if want call; then
  say "emma-call (Element X voice calls)"
  install -d -o emma -g emma $OPT/emma-call-src $VAR/emma-call
  rsync_src() { tar -C "$SRC" --exclude=.git --exclude=local --exclude='__pycache__' -cf - . | tar -C $OPT/emma-call-src -xf -; }
  rsync_src; chown -R emma:emma $OPT/emma-call-src
  new_venv $OPT/emma-call
  chown -R emma:emma $OPT/emma-call  # 'emma-call setup' runs as root and can leave root-owned caches
  pip_in $OPT/emma-call --upgrade --reinstall-package emma-call $OPT/emma-call-src
  if [ ! -s $OPT/models/silero_vad.onnx ]; then
    as_emma curl -fsSL -o $OPT/models/silero_vad.onnx \
      https://github.com/snakers4/silero-vad/raw/v6.3/src/silero_vad/data/silero_vad.onnx \
      || as_emma curl -fsSL -o $OPT/models/silero_vad.onnx \
           https://github.com/snakers4/silero-vad/raw/master/src/silero_vad/data/silero_vad.onnx
  fi
  ln -sf $OPT/emma-call/bin/emma-call /usr/local/bin/emma-call
  unit emma-call.service
  unit emma-memory.service
  install -d -o emma -g emma -m 750 $VAR/memory
fi

# ---------------------------------------------------------------- ollama
if want ollama; then
  say "Ollama (the AI)"
  if command -v nvidia-smi >/dev/null && nvidia-smi -L >/dev/null 2>&1; then
    nvidia-smi -L
  else
    warn "nvidia-smi doesn't work in this LXC: Ollama would run on the CPU (slow)."
    warn "Fix the GPU passthrough / driver first (see README), then re-run: sudo ./install.sh ollama"
  fi
  if ! command -v ollama >/dev/null; then
    curl -fsSL https://ollama.com/install.sh | sh
  fi
  install -d /etc/systemd/system/ollama.service.d
  install -m 644 "$SRC/systemd/ollama-override.conf" /etc/systemd/system/ollama.service.d/emma.conf
fi

# ---------------------------------------------------------------- firewall
if want firewall; then
  say "Firewall: Emma's ports only from Tailscale + this box"
  install -m 644 "$SRC/config/emma-firewall.nft" $ETC/emma-firewall.nft
  unit emma-firewall.service
fi

# ---------------------------------------------------------------- start
say "Starting services"
systemctl daemon-reload
start() { systemctl enable -q "$1" && systemctl restart "$1" && echo "running: $1" || warn "$1 failed: journalctl -u $1"; }
want firewall && start emma-firewall.service
want whisper  && start emma-whisper.service
want kokoro   && start emma-kokoro.service
want chatterbox && start emma-chatterbox.service
want bridge   && start emma-voice-bridge.service
want searxng  && start emma-searxng.service
want ollama   && start ollama.service
if want call; then
  if [ -s $ETC/emma-call.yaml ]; then
    start emma-memory.service
    start emma-call.service
  elif [ -t 0 ]; then
    say "Setup: a few questions and you're done"
    $OPT/emma-call/bin/emma-call setup || warn "Setup didn't finish; run it again with: sudo emma-call setup"
  else
    warn "Now run:  sudo emma-call setup"
  fi
fi

echo
echo "Done."
echo "  Change settings:   sudo emma-call setup"
echo "  Change the voice:  sudo emma-voice"
echo "  Health check:      $SRC/check.sh"
echo "  Logs:              journalctl -u emma-call -f"
if want ollama; then echo "  Pull an AI model:  ollama pull hf.co/unsloth/Qwen3-4B-Instruct-2507-GGUF:Q6_K"; fi
