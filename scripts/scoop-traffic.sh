#!/usr/bin/env bash
# Traffic between the phone-scoped channel and the SCO link for one call window.
# Usage: scoop-traffic.sh <start-pattern> <end-pattern>   (awk-style log prefixes)
set -uo pipefail
LOG=/var/log/asterisk/full
START="${1:?start pattern}" END="${2:?end pattern}"
# Fixed-string matching: log lines start with '[' which is not a regex literal.
awk -v s="$START" -v e="$END" 'index($0, s) {p=1} p {print} index($0, e) {p=0}' "$LOG" > /tmp/sco-window.log
reads=$(grep -c 'mbl_read()' /tmp/sco-window.log || true)
writes=$(grep -c 'sco_write()' /tmp/sco-window.log || true)
wblk=$(grep -cE 'would block' /tmp/sco-window.log || true)
werr=$(grep -cE 'sco write error' /tmp/sco-window.log || true)
echo "mbl_read=$reads sco_write=$writes would_block=$wblk write_error=$werr"
grep -E 'would block|sco write error' /tmp/sco-window.log | head -3
