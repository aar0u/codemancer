#!/usr/bin/env bash
set -euo pipefail

if [[ $(uname -s) != Linux ]]; then
  echo 'This uninstaller is for the Linux service only.' >&2
  exit 1
fi

SERVICE_FILE="$HOME/.config/systemd/user/dictate.service"
if [[ -f "$SERVICE_FILE" ]]; then
  echo "==> Disabling and removing dictate.service"
  systemctl --user disable --now dictate.service 2>/dev/null || true
  rm -f "$SERVICE_FILE"
  systemctl --user daemon-reload
fi

MODEL_ROOT="${SENSEVOICE_MODEL_DIR:-$HOME/.local/share/sensevoice}"
for name in sherpa-onnx-sense-voice-zh-en-ja-ko-yue-{int8-,}2024-07-17; do
  rm -rf -- "$MODEL_ROOT/$name"
  rm -f -- "$MODEL_ROOT/$name.tar.bz2"{,.part,.part.aria2}
done
SOCK_PATH="${XDG_RUNTIME_DIR:-/tmp}/dictate.sock"
if [[ -S "$SOCK_PATH" ]]; then
  rm -f -- "$SOCK_PATH"
fi

if [[ -f "/usr/lib/fcitx5/libcommit.so" ]]; then
  echo "==> Removing fcitx5-commit addon (/usr/lib/fcitx5/libcommit.so)"
  sudo rm -f /usr/lib/fcitx5/libcommit.so /usr/share/fcitx5/addon/commit.conf
  fcitx5 -r -d 2>/dev/null || true
fi

cat <<EOF

Done. Left alone (shared with other software — remove yourself if you're sure):

  sudo pacman -Rns wtype wl-clipboard portaudio     # pipewire/pipewire-pulse/pipewire-alsa
                                                     # not listed: core system audio, don't touch
EOF
