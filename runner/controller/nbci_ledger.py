#!/usr/bin/env python3
"""The one daily spend ledger shared by every controller process (main + org-scaler): ci/policy.json budget.daily_usd /
daily_vm_min are ONE budget, so each process adds what its VMs cost this pass and gates on the TOTAL of all of them.
A flock serialises the read-add-write across processes. If the file cannot be used the caller keeps its own running
total (never fails open to 'no spend')."""
import fcntl, json, os

PATH = '/var/lib/nbci-ledger/ledger.json'   # systemd StateDirectory=nbci-ledger on both services (bootstrap.sh)
KEEP_DAYS = 3


def add(today, usd, vm_min, path=None):
    """Add this process's usd / vm_min to today's shared totals; return (total_usd, total_vm_min)."""
    path = path or PATH
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path + '.lock', 'a') as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        try:
            d = json.load(open(path))
        except (OSError, ValueError):
            d = {}
        day = d.setdefault(today, {'usd': 0.0, 'vm_min': 0.0})
        day['usd'] += usd
        day['vm_min'] += vm_min
        for k in sorted(d)[:-KEEP_DAYS]:
            del d[k]
        json.dump(d, open(path + '.tmp', 'w'))
        os.replace(path + '.tmp', path)
        return day['usd'], day['vm_min']
