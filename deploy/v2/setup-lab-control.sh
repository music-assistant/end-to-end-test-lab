#!/usr/bin/env bash
# Create the lab-control container with labd and the bench's Cloudflare Tunnel connector.
# Usage: setup-lab-control.sh <ctid> <ip/cidr> <gateway> < tunnel-token
# Without a token on stdin, a rerun updates labd and leaves the tunnel as it is.
# LAB_REF picks the lab repo ref labd runs from (default main).
set -euo pipefail

CTID="$1"; IP="$2"; GW="$3"
TOKEN=""
[ -t 0 ] || TOKEN="$(cat)"
LAB_REPO="${LAB_REPO:-https://github.com/music-assistant/end-to-end-test-lab.git}"
LAB_REF="${LAB_REF:-main}"
tmpl=$(pveam list local | awk '/debian-13-standard_.*_amd64/ {print $1}' | sort -V | tail -1)

if ! pct status "$CTID" >/dev/null 2>&1; then
  pct create "$CTID" "$tmpl" --hostname lab-control --unprivileged 1 --features nesting=1 \
    --cores 1 --memory 512 --swap 256 --rootfs local-lvm:8 \
    --net0 "name=eth0,bridge=vmbr1,ip=${IP},gw=${GW}" --nameserver 1.1.1.1 \
    --mp0 /srv/lab,mp=/srv/lab --onboot 1 --startup order=1 --tags lab-v2 \
    --ssh-public-keys /root/.ssh/authorized_keys
  pct start "$CTID"
  sleep 5
fi

pct exec "$CTID" -- bash -c '
  set -e
  export DEBIAN_FRONTEND=noninteractive
  apt-get update -q >/dev/null
  apt-get install -y -q curl ca-certificates gnupg git python3-venv locales >/dev/null
  sed -i "s/^# *en_US.UTF-8/en_US.UTF-8/" /etc/locale.gen && locale-gen >/dev/null
  mkdir -p --mode=0755 /usr/share/keyrings
  curl -fsSL https://pkg.cloudflare.com/cloudflare-main.gpg -o /usr/share/keyrings/cloudflare-main.gpg
  echo "deb [signed-by=/usr/share/keyrings/cloudflare-main.gpg] https://pkg.cloudflare.com/cloudflared any main" \
    > /etc/apt/sources.list.d/cloudflared.list
  apt-get update -q >/dev/null
  apt-get install -y -q cloudflared >/dev/null
'

# labd, the lease broker of every session, runs as `lab`: uid 1000 in every container, so the
# sessions reach its socket on the shared volume
pct exec "$CTID" -- bash -c 'id lab >/dev/null 2>&1 || useradd -m -u 1000 -s /bin/bash lab
  install -d -o lab -g lab /opt/lab'
pct exec "$CTID" -- runuser -u lab -- bash -s "$LAB_REPO" "$LAB_REF" <<'EOF'
set -e
[ -d /opt/lab/.git ] || git clone -q "$1" /opt/lab
git -C /opt/lab fetch -q origin "$2"
git -C /opt/lab checkout -q --detach FETCH_HEAD
[ -x /opt/lab/.venv/bin/python ] || python3 -m venv /opt/lab/.venv
/opt/lab/.venv/bin/pip install -q -e /opt/lab
EOF
pct exec "$CTID" -- bash -c 'cat > /etc/systemd/system/labd.service' <<'EOF'
[Unit]
Description=Music Assistant lab lease broker
After=network-online.target
# the bench owner writes the config to the shared volume
ConditionPathExists=/srv/lab/lab.toml

[Service]
User=lab
Group=lab
Environment=LAB_CONFIG=/srv/lab/lab.toml
ExecStart=/opt/lab/.venv/bin/labd
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF
pct exec "$CTID" -- bash -c 'systemctl daemon-reload && systemctl enable -q labd && systemctl restart labd
  echo "labd at $(runuser -u lab -- git -C /opt/lab rev-parse --short HEAD): $(systemctl is-active labd)"'

[ -n "$TOKEN" ] || exit 0
# token as an environment file, never on a command line
pct exec "$CTID" -- bash -c 'umask 077; mkdir -p /etc/cloudflared; cat > /etc/cloudflared/tunnel.env' <<<"TUNNEL_TOKEN=${TOKEN}"
pct exec "$CTID" -- bash -c 'cat > /etc/systemd/system/cloudflared.service <<EOF
[Unit]
Description=Cloudflare Tunnel connector for this bench
After=network-online.target
Wants=network-online.target

[Service]
EnvironmentFile=/etc/cloudflared/tunnel.env
ExecStart=/usr/bin/cloudflared --no-autoupdate tunnel run
Restart=on-failure
RestartSec=5s

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable --now cloudflared >/dev/null 2>&1
sleep 8
journalctl -u cloudflared --no-pager -n 50 | grep -E "Registered tunnel connection|ERR" | sed -E "s/[A-Za-z0-9_-]{60,}/<redacted>/g" | tail -4'
