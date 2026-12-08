#!/usr/bin/env bash
# Pair and trust an Android phone with this server over Bluetooth.
# Usage: ./pair-phone.sh [PHONE_MAC]
set -euo pipefail

MAC="${1:-}"

command -v bluetoothctl >/dev/null || { echo "bluetoothctl not found; run bootstrap-server.sh"; exit 1; }

if [ -z "$MAC" ]; then
    echo "Put the phone in Bluetooth pairing mode (Settings > Bluetooth)."
    echo "Scanning for 15 seconds..."
    (
      echo -e "power on\nagent on\ndefault-agent\nscan on\n" | bluetoothctl >/dev/null 2>&1
      sleep 15
    )
    echo "Discovered devices:"
    bluetoothctl devices
    read -r -p "Enter phone MAC: " MAC
fi

echo "==> Pairing $MAC (confirm the code on the phone)"
printf 'pair %s\ntrust %s\nconnect %s\nquit\n' "$MAC" "$MAC" "$MAC" | bluetoothctl

echo "==> Paired devices:"
bluetoothctl devices Paired

cat <<'NOTE'

If pairing failed: make sure the phone is discoverable, remove any old
pairing on BOTH sides, and retry. After success, run:
    asterisk -rx "mobile search"
and note the hands-free port number for mobile.conf.
NOTE
