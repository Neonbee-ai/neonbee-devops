#!/bin/bash
# Contabo persistent CI runner host. Mirrors runner/image/provision.sh tooling, persistent services instead of JIT.
set -euxo pipefail
cd /tmp
# --drop-sudo: remove the passwordless sudo grant of the CI user `runner` (Phase 6 step 9). Idempotent, root only.
# Job code runs as `runner`, so a sudo grant = root for any PR. Provisioning itself runs as root and never needs it.
if [ "${1:-}" = "--drop-sudo" ]; then
  [ "$(id -u)" = 0 ] || { echo "run as root"; exit 1; }
  f=/etc/sudoers.d/runner
  if [ -f "$f" ]; then
    b="$f.bak.$(date -u +%Y%m%dT%H%M%SZ)"; cp -p "$f" "/root/$(basename "$b")"; rm -f "$f"
    echo "removed $f; backup /root/$(basename "$b")"
    echo "ROLLBACK: install -m 0440 -o root -g root /root/$(basename "$b") $f   # or: echo 'runner ALL=(ALL) NOPASSWD:ALL' > $f && chmod 0440 $f"
  else echo "already dropped ($f absent)"; fi
  for g in sudo admin wheel docker lxd; do getent group $g | grep -qw runner && gpasswd -d runner $g; done
  if sudo -l -U runner 2>/dev/null | grep -q 'may run the following'; then echo "FAIL: runner can still sudo"; exit 1; fi
  echo "OK: runner has no sudo (restart runner services not needed)"; exit 0
fi
export DEBIAN_FRONTEND=noninteractive
V=2.338.2; GL=8.30.1; SLOTS=${SLOTS:-6}
LABELS=nb-auto,nb-ci,nb-size-s,runner-vm,nb-route,nb-pool,contabo,browsers
# Route-only slot(s): label nb-route and nothing else, so no long nb-ci/runner-vm job can ever hold it and a route/notify
# job (seconds of curl/jq) never starves behind builds when every contabo-ci-N is busy. Name keeps the contabo-ci- prefix
# (ci/policy.json routing.external_runner_prefixes): the controller counts it as capacity and never sweeps it.
ROUTE_SLOTS=${ROUTE_SLOTS:-1}; ROUTE_LABELS=nb-route
apt-get update -q
apt-get install -yq git rsync jq curl unzip zip build-essential openssh-client python3 python3-pip python3-venv ca-certificates ufw
command -v gh >/dev/null || apt-get install -yq gh   # GitHub CLI: gate/preview/aqa-autofix steps on nb-route/runner-vm
command -v node >/dev/null || { curl -fsSL https://deb.nodesource.com/setup_22.x | bash - && apt-get install -yq nodejs; }
id runner >/dev/null 2>&1 || useradd -m -s /bin/bash runner
# no sudoers grant for runner (Phase 6 step 9); tools are preinstalled here as root. Existing hosts: run with --drop-sudo.
# tools
[ -x /usr/local/bin/gitleaks ] || curl -fsSL "https://github.com/gitleaks/gitleaks/releases/download/v${GL}/gitleaks_${GL}_linux_x64.tar.gz" | tar xz -C /usr/local/bin gitleaks
[ -x /opt/semgrep/bin/semgrep ] || { python3 -m venv /opt/semgrep && /opt/semgrep/bin/pip install -q semgrep; }
ln -sf /opt/semgrep/bin/semgrep /usr/local/bin/semgrep
npx -y playwright@1 install-deps chromium
runuser -u runner -- env HOME=/home/runner npx -y playwright@1 install chromium
# Node in the tool cache for setup-node
NODEV=$(node -v | tr -d v)
mkdir -p /opt/hostedtoolcache/node/$NODEV/x64
[ -f /opt/hostedtoolcache/node/$NODEV/x64.complete ] || { curl -fsSL "https://nodejs.org/dist/v$NODEV/node-v$NODEV-linux-x64.tar.xz" | tar xJ --strip-components=1 -C /opt/hostedtoolcache/node/$NODEV/x64; touch /opt/hostedtoolcache/node/$NODEV/x64.complete; }
chown -R runner: /opt/hostedtoolcache
# runner tarball once
mkdir -p /opt/runner-dist
[ -f /opt/runner-dist/r.tgz ] || curl -fsSL -o /opt/runner-dist/r.tgz "https://github.com/actions/runner/releases/download/v$V/actions-runner-linux-x64-$V.tar.gz"
cat > /opt/nb-disk-guard.sh <<'G'
#!/bin/bash
free=$(df -Pk / | awk 'NR==2{print int($4/1048576)}')
[ "$free" -ge 20 ] || { echo "::error::runner disk has ${free} GB free"; exit 1; }
G
chmod 755 /opt/nb-disk-guard.sh
first=1
for i in $(seq 1 $SLOTS); do
  d=/opt/actions-runner-$i
  [ -f $d/.runner ] && continue
  mkdir -p $d && tar xzf /opt/runner-dist/r.tgz -C $d
  [ "$first" = 1 ] && { $d/bin/installdependencies.sh; first=0; }
  # '>' not '>>': a re-run after a failed config.sh must not append the lines twice.
  printf 'RUNNER_TOOLSDIRECTORY=/opt/hostedtoolcache\nACTIONS_RUNNER_HOOK_JOB_STARTED=/opt/nb-disk-guard.sh\n' > $d/.env
  chown -R runner: $d
  set +x   # never trace the registration token into a log
  runuser -u runner -- env HOME=/home/runner $d/config.sh --unattended --url https://github.com/Neonbee-ai --token "$RT" \
    --name "contabo-ci-$i" --labels "$LABELS" --runnergroup Default --work _work --replace
  set -x
  (cd $d && ./svc.sh install runner && ./svc.sh start)
done
for i in $(seq 1 $ROUTE_SLOTS); do
  d=/opt/actions-runner-route-$i
  [ -f $d/.runner ] && continue
  mkdir -p $d && tar xzf /opt/runner-dist/r.tgz -C $d
  [ "$first" = 1 ] && { $d/bin/installdependencies.sh; first=0; }
  printf 'RUNNER_TOOLSDIRECTORY=/opt/hostedtoolcache\nACTIONS_RUNNER_HOOK_JOB_STARTED=/opt/nb-disk-guard.sh\n' > $d/.env
  chown -R runner: $d
  set +x   # never trace the registration token into a log
  sudo -u runner -H $d/config.sh --unattended --url https://github.com/Neonbee-ai --token "$RT" \
    --name "contabo-ci-route-$i" --labels "$ROUTE_LABELS" --runnergroup Default --work _work --replace
  set -x
  (cd $d && ./svc.sh install runner && ./svc.sh start)
done
# firewall: ssh only
ufw allow OpenSSH && ufw --force enable
echo PROVISION_DONE
