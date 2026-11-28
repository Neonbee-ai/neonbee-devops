#!/bin/bash
# nbci-warm.sh on|off|auto - writes the warm-floor flag the controller reads (/var/lib/nbci/warm). Run by
# /etc/cron.d/nbci-warm (bootstrap.sh); 'auto' (each bootstrap) seeds it from the configured window so a controller
# (re)started mid-window is warm at once. Instance metadata nbci-warm=off forces off.
set -u
F=${WARM_FILE:-/var/lib/nbci/warm}
SRC=${NBCI_SRC:-/opt/nbci/src}
want=${1:-auto}
md=$(curl -fsS -m 5 -H 'Metadata-Flavor: Google' http://metadata.google.internal/computeMetadata/v1/instance/attributes/nbci-warm 2>/dev/null || true)
if [ "$want" = auto ]; then
  want=$(python3 -c "import sys,time; sys.path.insert(0,'$SRC/runner/controller'); import nbci_logic as L
w=L.load('$SRC/ci/runner-labels.json').get('warm') or {}; print('on' if L.warm_window(time.time(), w) else 'off')" 2>/dev/null || echo off)
fi
[ "$md" = off ] && want=off
mkdir -p "$(dirname "$F")"
printf '%s\n' "$want" > "$F.tmp" && chmod 644 "$F.tmp" && mv -f "$F.tmp" "$F"
logger -t nbci-warm "warm floor $want" 2>/dev/null || true
echo "nbci-warm: $want"
