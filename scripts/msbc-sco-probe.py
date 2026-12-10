#!/usr/bin/env python3
"""Probe what the ZTE actually sends on an eSCO link in mSBC mode.

Diagnosis tool for the mSBC work (see docs/asterisk-build.md). It does NOT
touch Asterisk's call path; it only opens a SCO socket to the phone, switches
the kernel voice setting to transparent 16-bit (what chan_mobile does), reads
raw packets for a few seconds and reports their sizes and first bytes.

The phone must be in a call for the eSCO link to exist, so run it while a
call through the gateway is up (the link is already established then).

Usage:
    sudo .venv/bin/python scripts/msbc-sco-probe.py <phone-bdaddr> [seconds]

Example:
    sudo .venv/bin/python scripts/msbc-sco-probe.py 50:AF:4D:67:D3:31 5
"""
import socket
import struct
import sys
import time

BT_VOICE = 35          # SOL_BLUETOOTH level for the voice setting
BT_VOICE_TRANSPARENT_16BIT = 0x0011
AF_BLUETOOTH = 31
BTPROTO_SCO = 2

# bdaddr of the phone: 50:AF:4D:67:D3:31 (same one chan_mobile.conf dials)


def hci_to_str(addr):
    # Bluetooth addresses are stored little-endian.
    parts = [int(p, 16) for p in addr.split(":")]
    return bytes(reversed(parts))


def main():
    if len(sys.argv) < 2:
        print(__doc__)
        return 2
    phone = sys.argv[1]
    seconds = float(sys.argv[2]) if len(sys.argv) > 2 else 5.0

    s = socket.socket(socket.AF_BLUETOOTH, socket.SOCK_SEQPACKET, socket.BTPROTO_SCO)
    # struct sockaddr_sco { sa_family_t; bdaddr_t sco_bdaddr; }
    addr = struct.pack("<H6s", socket.AF_BLUETOOTH, hci_to_str(phone))
    # The kernel voice setting: 16-bit transparent, as chan_mobile sets it.
    voice = struct.pack("<H", BT_VOICE_TRANSPARENT_16BIT)
    s.setsockopt(socket.SOL_SOCKET, BT_VOICE, voice)
    try:
        s.connect(addr)
    except OSError as e:
        print(f"connect() to {phone} failed: {e} (is a call up with an eSCO link?)")
        return 1
    s.settimeout(0.5)

    seen = {}
    total = 0
    print(f"reading SCO packets for {seconds:.0f}s ...")
    end = time.time() + seconds
    while time.time() < end:
        try:
            data = s.recv(1024)
        except TimeoutError:
            continue
        except OSError as e:
            print(f"recv error: {e}")
            break
        total += len(data)
        key = len(data)
        entry = seen.setdefault(key, {"n": 0, "heads": []})
        entry["n"] += 1
        if len(entry["heads"]) < 8:
            entry["heads"].append(data[:4].hex())
    s.close()

    print(f"\ntotal packets={sum(e['n'] for e in seen.values())} bytes={total}")
    for length, entry in sorted(seen.items()):
        h2 = sum(
            1
            for h in entry["heads"]
            if len(h) >= 4 and int.from_bytes(bytes.fromhex(h)[:2], "big") & 0x0FFF == 0x0801
        )
        print(f"  len={length:3d} n={entry['n']:5d} heads={entry['heads']} h2_seen={h2}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
