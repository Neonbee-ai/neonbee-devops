#!/bin/bash
# Contabo persistent CI runner host. Mirrors runner/image/provision.sh tooling, persistent services instead of JIT.
set -euxo pipefail
cd /tmp
export DEBIAN_FRONTEND=noninteractive
V=2.338.2; GL=8.30.1; SLOTS=${SLOTS:-6}
LABELS=nb-auto,nb-ci,nb-deploy,nb-size-s,runner-vm,nb-route,lane-dev,lane-prod,lane-burst,nb-pool,contabo,browsers
apt-get update -q
apt-get install -yq git rsync jq curl unzip zip build-essential openssh-client python3 python3-pip python3-venv ca-certificates ufw
command -v node >/dev/null || { curl -fsSL https://deb.nodesource.com/setup_22.x | bash - && apt-get install -yq nodejs; }
id runner >/dev/null 2>&1 || useradd -m -s /bin/bash runner
echo 'runner ALL=(ALL) NOPASSWD:ALL' > /etc/sudoers.d/runner
# tools
[ -x /usr/local/bin/gitleaks ] || curl -fsSL "https://github.com/gitleaks/gitleaks/releases/download/v${GL}/gitleaks_${GL}_linux_x64.tar.gz" | tar xz -C /usr/local/bin gitleaks
[ -x /opt/semgrep/bin/semgrep ] || { python3 -m venv /opt/semgrep && /opt/semgrep/bin/pip install -q semgrep; }
ln -sf /opt/semgrep/bin/semgrep /usr/local/bin/semgrep
npx -y playwright@1 install-deps chromium
sudo -u runner -H npx -y playwright@1 install chromium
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
  sudo -u runner -H $d/config.sh --unattended --url https://github.com/Neonbee-ai --token "$RT" \
    --name "contabo-ci-$i" --labels "$LABELS" --runnergroup Default --work _work --replace
  set -x
  (cd $d && ./svc.sh install runner && ./svc.sh start)
done
# firewall: ssh only
ufw allow OpenSSH && ufw --force enable
echo PROVISION_DONE
