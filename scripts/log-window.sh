#!/usr/bin/env bash
# Slice /var/log/asterisk/full between two timestamps (inclusive start).
# Usage: log-window.sh 'Dec 10 15:02:35' 'Dec 10 15:03:06' [out]
set -uo pipefail
LOG=/var/log/asterisk/full
START="${1:?start like 'Dec 10 15:02:35'}"
END="${2:?end like 'Dec 10 15:03:06'}"
OUT="${3:-/tmp/log-window.log}"
# Compare the timestamp text that follows the first '[' exactly.
awk -v s="$START" -v e="$END" '
    {
        t = $0
        sub(/^\[/, "", t)
        sub(/\].*$/, "", t)
    }
    t >= s && t <= e { print }
' "$LOG" > "$OUT"
echo "wrote $OUT ($(wc -l < "$OUT") lines)"
