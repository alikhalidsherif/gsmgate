#!/usr/bin/env bash
# Set the Bluetooth adapter's SCO voice settings for chan_mobile.
# 0x0060 = mSBC/transparent voice path used by the phone's HFP link.
# Run once per boot (or after reconnecting the adapter): sudo ./set-hci-voice.sh [hci0]
set -euo pipefail

ADAPTER="${1:-hci0}"

if ! command -v hciconfig >/dev/null 2>&1; then
    echo "hciconfig not found (apt install bluez)" >&2
    exit 1
fi

sudo hciconfig "$ADAPTER" voice 0x0060
echo "set $ADAPTER voice 0x0060"
