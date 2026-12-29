#!/usr/bin/env bash
# Create the container that becomes session-template: Debian 13 with Docker and the lab, user `lab`
# with the given keys, the lab repo checked out in /opt/lab and the shared volume at /srv/lab.
# It leases from the labd in lab-control and runs no lab services of its own.
# Usage: setup-session.sh <ctid> <ip> <authorized_keys file>
# The bench config, /etc/lab/bench.env, gives the lab network the container is on.
# LAB_REF picks the lab repo ref of the checkout (default main), LAB_HOSTNAME the hostname (default
# session), LAB_CONTROL the lab-control container that holds the session CA (default 100).
# make-template.sh turns the result into the session template.
set -euo pipefail

CTID="$1"; IP="$2"; KEYS="$3"
# shellcheck source=/dev/null
. /etc/lab/bench.env
LAB_REPO="${LAB_REPO:-https://github.com/music-assistant/end-to-end-test-lab.git}"
LAB_REF="${LAB_REF:-main}"
LAB_CONTROL="${LAB_CONTROL:-100}"
DEPLOY="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
tmpl=$(pveam list local | awk '/debian-13-standard_.*_amd64/ {print $1}' | sort -V | tail -1)

if ! pct status "$CTID" >/dev/null 2>&1; then
  net="name=eth0,bridge=$LAB_BRIDGE${LAB_VLAN:+,tag=$LAB_VLAN},ip=$IP/${LAB_SUBNET#*/}"
  pct create "$CTID" "$tmpl" --hostname "${LAB_HOSTNAME:-session}" --unprivileged 1 \
    --features nesting=1,keyctl=1 \
    --cores 4 --memory 6144 --swap 1024 --rootfs local-lvm:40 \
    --net0 "$net,gw=$LAB_GATEWAY" --nameserver "${LAB_NAMESERVERS:-1.1.1.1}" \
    --mp0 /srv/lab,mp=/srv/lab --onboot 0 --tags lab-v2 --ssh-public-keys "$KEYS"
  pct start "$CTID"
  sleep 5
fi

pct exec "$CTID" -- bash -c '
  set -e
  export DEBIAN_FRONTEND=noninteractive
  apt-get update -q >/dev/null
  apt-get dist-upgrade -y -q >/dev/null
  # ESPHome compiles through ccache when it is on PATH, which keeps its objects in the build cache
  apt-get install -y -q sudo rsync locales git alsa-utils v4l-utils ccache >/dev/null
  sed -i "s/^# *en_US.UTF-8/en_US.UTF-8/" /etc/locale.gen && locale-gen >/dev/null
  id lab >/dev/null 2>&1 || useradd -m -u 1000 -s /bin/bash lab
  # the sound cards, serial devices and video devices a session leases come with these groups
  usermod -aG audio,dialout,video lab
  install -d -m 700 -o lab -g lab /home/lab/.ssh
  install -m 600 -o lab -g lab /root/.ssh/authorized_keys /home/lab/.ssh/authorized_keys
  echo "lab ALL=(ALL) NOPASSWD:ALL" > /etc/sudoers.d/lab && chmod 440 /etc/sudoers.d/lab
  install -d -o lab -g lab /opt/lab
  # the config is the bench'\''s, on the shared volume next to labd'\''s socket
  grep -q "^LAB_CONFIG=" /etc/environment || echo "LAB_CONFIG=/srv/lab/lab.toml" >> /etc/environment
'
pct exec "$CTID" -- runuser -u lab -- bash -s "$LAB_REPO" "$LAB_REF" <<'EOF'
set -e
[ -d /opt/lab/.git ] || git clone -q "$1" /opt/lab
git -C /opt/lab fetch -q origin "$2"
git -C /opt/lab checkout -q --detach FETCH_HEAD
EOF

# the bootstrap next to this script, so it matches the setup whatever ref the checkout is at
pct exec "$CTID" -- mkdir -p /root/lab-deploy
pct push "$CTID" "$DEPLOY/bootstrap-vm.sh" /root/lab-deploy/bootstrap-vm.sh --perms 755
pct push "$CTID" "$DEPLOY/daemon.json" /root/lab-deploy/daemon.json
pct exec "$CTID" -- env LAB_SRC=/opt/lab LAB_SERVICES=0 /root/lab-deploy/bootstrap-vm.sh >/dev/null

# the players image every run starts, and on it the tests image of runs with the frontend area;
# the first run that needs the tone library generates it
pct exec "$CTID" -- runuser -u lab -- bash -s <<'EOF'
set -e
cd /opt/lab
docker build -q -t lab/players:latest -f images/players/Dockerfile . >/dev/null
docker build -q -t lab/browser:latest images/browser >/dev/null
docker build -q -t lab/surround-player:latest images/surround-player >/dev/null
docker build -q -t lab/cling-player:latest images/cling-player >/dev/null
# the media servers of runs with --providers jellyfin or plex, large downloads; see
# labctl/media_server.py
docker pull -q jellyfin/jellyfin:latest >/dev/null
docker pull -q plexinc/pms-docker:latest >/dev/null
EOF

# a session certificate from lab-control's CA opens a clone for that session's principal only,
# which lab-session writes into the clone
ca=$(pct exec "$LAB_CONTROL" -- cat /etc/lab/ssh_ca.pub)
[ -n "$ca" ] || { echo "no session CA in container $LAB_CONTROL" >&2; exit 1; }
pct exec "$CTID" -- bash -c 'cat > /etc/ssh/lab_ca.pub' <<<"$ca"
pct exec "$CTID" -- bash -c 'cat > /etc/ssh/sshd_config.d/lab-session.conf' <<'EOF'
TrustedUserCAKeys /etc/ssh/lab_ca.pub
AuthorizedPrincipalsFile /etc/ssh/lab_principals
EOF
pct exec "$CTID" -- bash -c 'install -d -m 0755 /run/sshd && sshd -t && systemctl try-restart ssh'
echo "session container $CTID ready at $IP"
