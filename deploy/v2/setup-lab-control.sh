#!/usr/bin/env bash
# Create the lab-control container and run the bench's Cloudflare Tunnel connector in it.
# Usage: setup-lab-control.sh <ctid> <ip/cidr> <gateway>   (the tunnel token arrives on stdin)
set -euo pipefail

CTID="$1"; IP="$2"; GW="$3"
TOKEN="$(cat)"
tmpl=$(pveam list local | awk '/debian-13-standard_.*_amd64/ {print $1}' | sort -V | tail -1)

if ! pct status "$CTID" >/dev/null 2>&1; then
  pct create "$CTID" "$tmpl" --hostname lab-control --unprivileged 1 --features nesting=1 \
    --cores 1 --memory 512 --swap 256 --rootfs local-lvm:8 \
    --net0 "name=eth0,bridge=vmbr1,ip=${IP},gw=${GW}" --nameserver 1.1.1.1 \
    --onboot 1 --startup order=1 --tags lab-v2 \
    --ssh-public-keys /root/.ssh/authorized_keys
  pct start "$CTID"
  sleep 5
fi

pct exec "$CTID" -- bash -c '
  set -e
  export DEBIAN_FRONTEND=noninteractive
  apt-get update -q >/dev/null
  apt-get install -y -q curl ca-certificates gnupg >/dev/null
  mkdir -p --mode=0755 /usr/share/keyrings
  curl -fsSL https://pkg.cloudflare.com/cloudflare-main.gpg -o /usr/share/keyrings/cloudflare-main.gpg
  echo "deb [signed-by=/usr/share/keyrings/cloudflare-main.gpg] https://pkg.cloudflare.com/cloudflared any main" \
    > /etc/apt/sources.list.d/cloudflared.list
  apt-get update -q >/dev/null
  apt-get install -y -q cloudflared >/dev/null
'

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
