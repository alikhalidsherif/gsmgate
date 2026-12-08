#!/usr/bin/env bash
# Install server packages for the gateway + Asterisk + Bluetooth stack.
set -euo pipefail

echo "==> Installing Asterisk, BlueZ and audio tools"
sudo apt-get update
sudo apt-get install -y asterisk bluez bluetooth ffmpeg sox python3-venv

echo "==> Enabling services"
sudo systemctl enable --now bluetooth
sudo systemctl enable --now asterisk

echo "==> Plug in your USB Bluetooth dongle now."
lsusb | grep -i -E "blue|csr|cambridge|realtek" || echo "no obvious BT device found yet"

echo "==> Adapter state:"
bluetoothctl list || true

cat <<'NEXT'

Next steps:
  1. scripts/pair-phone.sh        (pair the ZTE Blade A31)
  2. copy asterisk/*.conf         into /etc/asterisk/ (fill in MACs first)
  3. sudo asterisk -rx "mobile search"   -> note the port number
  4. edit /etc/asterisk/mobile.conf with that port
  5. sudo asterisk -rx "core restart now"
  6. sudo asterisk -rx "mobile show devices" -> expect connected=yes free=yes
NEXT
