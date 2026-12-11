#!/bin/bash
# Second nb-deploy-v2 runner, on the Contabo CI host (77.216.242.116), next to the CI runners contabo-ci-1..N /
# contabo-ci-route-1 (unix user `runner`, no sudo since Phase 6 step 9). The controller's ctl-deploy-1
# (runner/controller/provision-deploy-runner.sh) stays as the backup: same label, same runner group.
#   - own unix user `deployer`: no sudo, no sudoers entry, home 0700
#   - runner contabo-deploy-1 in /opt/actions-runner-deployer-1 (0700, owned by deployer), org Neonbee-ai, runner group
#     $RUNNER_GROUP (default `deploy`), labels: default (self-hosted, Linux, X64) + nb-deploy-v2 only
#   - name: contabo-deploy-* (never nbci-*: nbci_logic.stale_runner() deregisters offline nbci-*/aqa-* runners;
#     contabo-deploy- is in ci/policy.json routing.external_runner_prefixes, so no controller sweep ever touches it)
#   - systemd service as deployer, MemoryMax, PrivateTmp, NoNewPrivileges; its tool cache is its own (never the
#     `runner`-writable /opt/hostedtoolcache: deploy jobs must never execute files PR code can write)
# Run as root on the Contabo host (owner only). Idempotent: a re-run with the runner configured only re-applies the
# user/permission/service guards and the isolation checks.
#   sudo -i; read -rs REG_TOKEN; export REG_TOKEN [RUNNER_GROUP=deploy]; bash provision-deployer.sh
#   sudo -i; read -rs REMOVE_TOKEN; export REMOVE_TOKEN; bash provision-deployer.sh --uninstall     # rollback
# The token is read from the environment only: never echoed, never on a command line (config.sh reads
# ACTIONS_RUNNER_INPUT_TOKEN), never written anywhere except what config.sh itself stores.
set -euo pipefail
umask 077

U=deployer
CI_USER=runner
D=/opt/actions-runner-deployer-1
NAME=contabo-deploy-1
LABELS=nb-deploy-v2
ORG_URL=https://github.com/Neonbee-ai
RUNNER_GROUP=${RUNNER_GROUP:-deploy}
# Same pinned runner as runner/contabo/provision.sh and runner/controller/provision-deploy-runner.sh.
V=2.338.2
SHA=baebf204307bac6193480852732f0aba2ae97b6c5597c244f4d5558390147c40
SVC="actions.runner.Neonbee-ai.$NAME.service"

die() { echo "provision-deployer: $*" >&2; exit 1; }
[ "$(id -u)" = 0 ] || die "run as root (sudo)"
case "$NAME" in nbci-*|aqa-*) die "runner name $NAME would be reaped by the controller (stale_runner)" ;; esac

uninstall() {
  if [ -f "$D/svc.sh" ]; then
    (cd "$D" && ./svc.sh stop || true; ./svc.sh uninstall || true)
  fi
  systemctl stop "$SVC" 2>/dev/null || true
  rm -rf "/etc/systemd/system/$SVC.d"; systemctl daemon-reload
  if [ -f "$D/.runner" ] && [ -n "${REMOVE_TOKEN:-}" ]; then
    (cd "$D" && ACTIONS_RUNNER_INPUT_TOKEN="$REMOVE_TOKEN" runuser -u "$U" -- ./config.sh remove --unattended) ||
      echo "provision-deployer: config.sh remove failed - delete runner $NAME in the org settings / API"
  elif [ -f "$D/.runner" ]; then
    echo "provision-deployer: no REMOVE_TOKEN - deregister $NAME via the API (runner/contabo/README.md)"
  fi
  case "$D" in /opt/actions-runner-deployer-1) rm -rf "$D" ;; *) die "refusing to remove $D" ;; esac
  if id "$U" >/dev/null 2>&1; then pkill -u "$U" || true; userdel -r "$U" 2>/dev/null || userdel "$U"; fi
  echo "provision-deployer: uninstalled $NAME (contabo-ci-* untouched)"
}

if [ "${1:-}" = --uninstall ]; then uninstall; exit 0; fi
[ -z "${1:-}" ] || die "unknown argument: $1 (only --uninstall)"

export DEBIAN_FRONTEND=noninteractive
need=()
for p in rsync openssh-client python3 tar curl jq ca-certificates; do dpkg -s "$p" >/dev/null 2>&1 || need+=("$p"); done
[ ${#need[@]} = 0 ] || { apt-get update -q && apt-get install -yq "${need[@]}"; }

# user: no sudo, no sudoers entry, private home
id "$U" >/dev/null 2>&1 || useradd -m -s /bin/bash "$U"
for g in sudo admin wheel adm lxd docker "$CI_USER"; do
  if id -nG "$U" | tr ' ' '\n' | grep -qx "$g"; then gpasswd -d "$U" "$g" >/dev/null; fi
done
if id -nG "$CI_USER" 2>/dev/null | tr ' ' '\n' | grep -qx "$U"; then gpasswd -d "$CI_USER" "$U" >/dev/null; fi
rm -f "/etc/sudoers.d/$U"
if grep -rqsE "^[^#]*\b$U\b" /etc/sudoers /etc/sudoers.d/; then die "a sudoers rule names $U - remove it first"; fi
sudo -l -U "$U" 2>/dev/null | grep -q 'may run the following' && die "$U can still run sudo"
chmod 700 "/home/$U"

# runner: pinned version, sha256-checked, owned by deployer, 0700. The host's /opt/runner-dist/r.tgz is reused only
# when its sha256 matches (it is root-owned, but checking costs nothing).
if [ ! -x "$D/config.sh" ]; then
  t=$(mktemp -d); trap 'rm -rf "$t"' EXIT
  if [ -f /opt/runner-dist/r.tgz ] && echo "$SHA  /opt/runner-dist/r.tgz" | sha256sum -c - >/dev/null 2>&1; then
    cp /opt/runner-dist/r.tgz "$t/r.tgz"
  else
    curl -fsSL -o "$t/r.tgz" "https://github.com/actions/runner/releases/download/v$V/actions-runner-linux-x64-$V.tar.gz"
  fi
  echo "$SHA  $t/r.tgz" | sha256sum -c - >/dev/null || die "sha256 mismatch for actions-runner $V"
  mkdir -p "$D" && tar xzf "$t/r.tgz" -C "$D"
  "$D/bin/installdependencies.sh" >/dev/null 2>&1 || echo "provision-deployer: installdependencies.sh failed (ok: provision.sh installed them for contabo-ci-*)"
fi
# own tool cache (never /opt/hostedtoolcache, which `runner` owns); the disk guard hook is root-owned 0755
mkdir -p "$D/_tool"
echo "RUNNER_TOOLSDIRECTORY=$D/_tool" > "$D/.env"
if [ -x /opt/nb-disk-guard.sh ]; then echo "ACTIONS_RUNNER_HOOK_JOB_STARTED=/opt/nb-disk-guard.sh" >> "$D/.env"; fi
chown -R "$U:$U" "$D"; chmod 700 "$D"

if [ ! -f "$D/.runner" ]; then
  [ -n "${REG_TOKEN:-}" ] || die "REG_TOKEN is not set (org runner registration token)"
  (cd "$D" && ACTIONS_RUNNER_INPUT_TOKEN="$REG_TOKEN" runuser -u "$U" -- ./config.sh --unattended --replace \
    --url "$ORG_URL" --name "$NAME" --labels "$LABELS" --runnergroup "$RUNNER_GROUP" --work _work)
fi
unset REG_TOKEN

[ -f "/etc/systemd/system/$SVC" ] || (cd "$D" && ./svc.sh install "$U")
# 12 vCPU / 47 GB host shared with 6+1 CI slots: a deploy (rsync, ssh, CF purge) gets CPU/IO priority over builds and
# a hard memory cap so a runaway ship step can never OOM the CI slots (or the other way round).
mkdir -p "/etc/systemd/system/$SVC.d"
umask 022
DROPIN="/etc/systemd/system/$SVC.d/nb-deploy.conf"
cat > "$DROPIN.new" <<EOF
[Service]
CPUWeight=200
IOWeight=200
MemoryHigh=3G
MemoryMax=4G
TasksMax=2048
PrivateTmp=yes
NoNewPrivileges=yes
EOF
CHANGED=0
cmp -s "$DROPIN.new" "$DROPIN" 2>/dev/null || CHANGED=1
mv "$DROPIN.new" "$DROPIN"
systemctl daemon-reload
systemctl enable "$SVC" >/dev/null 2>&1 || true
if [ "$CHANGED" = 1 ] && systemctl is-active --quiet "$SVC"; then
  systemctl restart "$SVC"          # a re-run with a changed drop-in must take effect
else
  systemctl is-active --quiet "$SVC" || systemctl start "$SVC"
fi

# checks: the service user is deployer, PR code (user runner) cannot read the deploy runner, deployer cannot sudo
[ "$(systemctl show -p User --value "$SVC")" = "$U" ] || die "$SVC does not run as $U"
if id "$CI_USER" >/dev/null 2>&1; then
  for f in "$D" "$D/.runner" "$D/.credentials" "$D/_work" "/home/$U"; do
    [ -e "$f" ] || continue
    if runuser -u "$CI_USER" -- test -r "$f"; then die "$CI_USER can read $f"; fi
  done
  for f in /opt/actions-runner-[0-9]*/.credentials /opt/actions-runner-[0-9]*/.credentials_rsaparams \
           /opt/actions-runner-route-*/.credentials /opt/actions-runner-route-*/.credentials_rsaparams; do
    [ -e "$f" ] || continue
    if runuser -u "$U" -- test -r "$f"; then echo "provision-deployer: WARNING $U can read $f (chmod 600 it)"; fi
  done
fi
systemctl is-active "$SVC"
echo "provision-deployer: $NAME ($LABELS, group $RUNNER_GROUP) ready as $U"
