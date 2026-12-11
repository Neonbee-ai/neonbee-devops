#!/bin/bash
# Phase 6 step 2 (documents/ci-cd/phase6-runner-labels-design-2026-12-10.md): the ONE nb-deploy runner, on the
# controller VM (nbci-controller, ubuntu-2404, see bootstrap.sh), for Dev and Prod.
#   - own unix user `deployer`: no sudo, no sudoers entry, home 0700, no access to the metadata server (so job code
#     can never use the controller's service account; same guard as the nb-ctl runners' user ghr)
#   - runner nbci-deploy-1 in /opt/actions-runner-deploy (0700, owned by deployer), org Neonbee-ai, runner group
#     $RUNNER_GROUP (default `deploy`), labels: default (self-hosted, Linux, X64) + nb-deploy-v2 only
#   - systemd service running as deployer
# Run as root on the controller (owner only). Idempotent: a re-run with the runner already configured only
# re-applies the user/permission/service guards.
#   sudo REG_TOKEN=<org registration token> [RUNNER_GROUP=deploy] bash provision-deploy-runner.sh
#   sudo [REMOVE_TOKEN=<org remove token>] bash provision-deploy-runner.sh --uninstall     # rollback
# The token is read from the environment only: never echoed, never on a command line (config.sh reads
# ACTIONS_RUNNER_INPUT_TOKEN), never written anywhere except what config.sh itself stores.
set -euo pipefail
umask 077

U=deployer
D=/opt/actions-runner-deploy
NAME=nbci-deploy-1
LABELS=nb-deploy-v2
ORG_URL=https://github.com/Neonbee-ai
RUNNER_GROUP=${RUNNER_GROUP:-deploy}
# Same pinned runner as runner/contabo/provision.sh and runner/image/provision.sh; sha256 from the release notes
# (and the asset digest) of actions/runner v2.338.2.
V=2.338.2
SHA=baebf204307bac6193480852732f0aba2ae97b6c5597c244f4d5558390147c40
SVC="actions.runner.Neonbee-ai.$NAME.service"
MD=169.254.169.254

die() { echo "provision-deploy-runner: $*" >&2; exit 1; }
[ "$(id -u)" = 0 ] || die "run as root (sudo)"

md_block() {   # job code of $U never reaches the metadata server (controller SA); re-applied on every service start
  iptables -C OUTPUT -m owner --uid-owner "$U" -d "$MD" -j REJECT 2>/dev/null ||
    iptables -A OUTPUT -m owner --uid-owner "$U" -d "$MD" -j REJECT
}

uninstall() {
  if [ -f "$D/svc.sh" ]; then
    (cd "$D" && ./svc.sh stop || true; ./svc.sh uninstall || true)
  fi
  systemctl stop "$SVC" 2>/dev/null || true
  rm -rf "/etc/systemd/system/$SVC.d"; systemctl daemon-reload
  if [ -f "$D/.runner" ] && [ -n "${REMOVE_TOKEN:-}" ]; then
    (cd "$D" && ACTIONS_RUNNER_INPUT_TOKEN="$REMOVE_TOKEN" runuser -u "$U" -- ./config.sh remove --unattended) ||
      echo "provision-deploy-runner: config.sh remove failed - delete runner $NAME in the org settings / API"
  elif [ -f "$D/.runner" ]; then
    echo "provision-deploy-runner: no REMOVE_TOKEN - deregister $NAME via the API (see RUNBOOK.md, 'nb-deploy runner')"
  fi
  case "$D" in /opt/actions-runner-deploy) rm -rf "$D" ;; *) die "refusing to remove $D" ;; esac
  while iptables -C OUTPUT -m owner --uid-owner "$U" -d "$MD" -j REJECT 2>/dev/null; do
    iptables -D OUTPUT -m owner --uid-owner "$U" -d "$MD" -j REJECT
  done
  if id "$U" >/dev/null 2>&1; then pkill -u "$U" || true; userdel -r "$U" 2>/dev/null || userdel "$U"; fi
  echo "provision-deploy-runner: uninstalled $NAME"
}

if [ "${1:-}" = --uninstall ]; then uninstall; exit 0; fi
[ -z "${1:-}" ] || die "unknown argument: $1 (only --uninstall)"

export DEBIAN_FRONTEND=noninteractive
need=()
for p in rsync openssh-client python3 tar curl jq ca-certificates iptables; do dpkg -s "$p" >/dev/null 2>&1 || need+=("$p"); done
[ ${#need[@]} = 0 ] || { apt-get update -q && apt-get install -yq "${need[@]}"; }

# user: no sudo, no sudoers entry, private home
id "$U" >/dev/null 2>&1 || useradd -m -s /bin/bash "$U"
for g in sudo admin wheel adm lxd docker google-sudoers; do
  if id -nG "$U" | tr ' ' '\n' | grep -qx "$g"; then gpasswd -d "$U" "$g" >/dev/null; fi
done
rm -f "/etc/sudoers.d/$U"
if grep -rqsE "^[^#]*\b$U\b" /etc/sudoers /etc/sudoers.d/; then die "a sudoers rule names $U - remove it first"; fi
sudo -l -U "$U" 2>/dev/null | grep -q 'may run the following' && die "$U can still run sudo"
chmod 700 "/home/$U"
md_block

# runner: pinned version, sha256-checked, owned by deployer, 0700
if [ ! -x "$D/config.sh" ]; then
  t=$(mktemp -d); trap 'rm -rf "$t"' EXIT
  curl -fsSL -o "$t/r.tgz" "https://github.com/actions/runner/releases/download/v$V/actions-runner-linux-x64-$V.tar.gz"
  echo "$SHA  $t/r.tgz" | sha256sum -c - >/dev/null || die "sha256 mismatch for actions-runner $V"
  mkdir -p "$D" && tar xzf "$t/r.tgz" -C "$D"
  "$D/bin/installdependencies.sh" >/dev/null 2>&1 || echo "provision-deploy-runner: installdependencies.sh failed (ok if ghr's runner already installed them)"
fi
chown -R "$U:$U" "$D"; chmod 700 "$D"

if [ ! -f "$D/.runner" ]; then
  [ -n "${REG_TOKEN:-}" ] || die "REG_TOKEN is not set (org runner registration token)"
  (cd "$D" && ACTIONS_RUNNER_INPUT_TOKEN="$REG_TOKEN" runuser -u "$U" -- ./config.sh --unattended --replace \
    --url "$ORG_URL" --name "$NAME" --labels "$LABELS" --runnergroup "$RUNNER_GROUP" --work _work)
fi
unset REG_TOKEN

[ -f "/etc/systemd/system/$SVC" ] || (cd "$D" && ./svc.sh install "$U")
# The nbci loop owns the e2-micro (see bootstrap.sh nbci-yield.conf); a deploy job yields CPU and is squeezed, never
# killed, under memory pressure. ExecStartPre '+' runs as root: re-adds the metadata-server block after a reboot.
mkdir -p "/etc/systemd/system/$SVC.d"
umask 022
DROPIN="/etc/systemd/system/$SVC.d/nb-deploy.conf"
cat > "$DROPIN.new" <<EOF
[Service]
ExecStartPre=+/bin/sh -c 'iptables -C OUTPUT -m owner --uid-owner $U -d $MD -j REJECT 2>/dev/null || iptables -A OUTPUT -m owner --uid-owner $U -d $MD -j REJECT'
CPUWeight=50
IOWeight=50
Nice=5
MemoryHigh=400M
MemoryMax=600M
EOF
# MemoryMax: if memory still runs out, the OOM killer takes this runner's cgroup, not the controller loop.
CHANGED=0
cmp -s "$DROPIN.new" "$DROPIN" 2>/dev/null || CHANGED=1
mv "$DROPIN.new" "$DROPIN"
systemctl daemon-reload
systemctl enable "$SVC" >/dev/null 2>&1 || true
if [ "$CHANGED" = 1 ] && systemctl is-active --quiet "$SVC"; then
  systemctl restart "$SVC"          # a re-run with a changed drop-in must take effect (new limits / iptables pre-step)
else
  systemctl is-active --quiet "$SVC" || systemctl start "$SVC"
fi

# checks: the service user is deployer, it cannot sudo, and it cannot read the controller's secrets or ghr's runners
[ "$(systemctl show -p User --value "$SVC")" = "$U" ] || die "$SVC does not run as $U"
for f in /etc/nbci.env /var/lib/nbci/state.json /home/ghr /opt/nbci-bootstrap.sh; do
  [ -e "$f" ] || continue
  if runuser -u "$U" -- test -r "$f"; then echo "provision-deploy-runner: WARNING $U can read $f"; fi
done
systemctl is-active "$SVC"
echo "provision-deploy-runner: $NAME ($LABELS, group $RUNNER_GROUP) ready as $U"
