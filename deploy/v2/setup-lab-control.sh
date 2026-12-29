#!/usr/bin/env bash
# Create the lab-control container: labd, the session scheduler with its ssh CA and jump host, the
# keepalive of the bench's ESPHome devices, and the bench's Cloudflare Tunnel connector. On the
# host: the lab-session helper the scheduler may run, the lab-usb helper labd may run (with the
# esptool that setup-pve.sh installs), and the nightly session template rebuild (run
# rebuild-template.sh once for the first one).
# The bench config, /etc/lab/bench.env, gives the lab network, lab-control's address on it and the
# tunnel's public hostname, LAB_PUBLIC_HOSTNAME.
# Usage: setup-lab-control.sh <ctid> < tunnel-token
# Without a token on stdin, a rerun updates lab-control and the tunnel's routes, and keeps the
# tunnel's token. A rerun restarts the scheduler, which ends the sessions that run.
# LAB_REF picks the lab repo ref labd and the scheduler run from (default main).
# The single-quoted scripts run in the container, which expands them.
# shellcheck disable=SC2016
set -euo pipefail

CTID="$1"
# shellcheck source=/dev/null
. /etc/lab/bench.env
TOKEN=""
[ -t 0 ] || TOKEN="$(cat)"
LAB_REPO="${LAB_REPO:-https://github.com/music-assistant/end-to-end-test-lab.git}"
LAB_REF="${LAB_REF:-main}"
tmpl=$(pveam list local | awk '/debian-13-standard_.*_amd64/ {print $1}' | sort -V | tail -1)
# the owner's keys only: the host's own list also holds the scheduler's forced-command key
keys=$(mktemp)
trap 'rm -f "$keys"' EXIT
grep -v '^command=' /root/.ssh/authorized_keys > "$keys"

if ! pct status "$CTID" >/dev/null 2>&1; then
  net="name=eth0,bridge=$LAB_BRIDGE${LAB_VLAN:+,tag=$LAB_VLAN},ip=$LAB_CONTROL_IP/${LAB_SUBNET#*/}"
  pct create "$CTID" "$tmpl" --hostname lab-control --unprivileged 1 --features nesting=1 \
    --cores 1 --memory 512 --swap 256 --rootfs local-lvm:8 \
    --net0 "$net,gw=$LAB_GATEWAY" --nameserver "${LAB_NAMESERVERS:-1.1.1.1}" \
    --mp0 /srv/lab,mp=/srv/lab --onboot 1 --startup order=1 --tags lab-v2 \
    --ssh-public-keys "$keys"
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
/opt/lab/.venv/bin/pip install -q -e "/opt/lab[scenarios,esphome,apple]"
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

# an API connection to each ESPHome device with a key on the shared volume, which otherwise reboots
# after 15 minutes without one
pct exec "$CTID" -- bash -c 'cat > /etc/systemd/system/lab-esphome.service' <<'EOF'
[Unit]
Description=Music Assistant lab: keep the bench's ESPHome devices connected
After=network-online.target
ConditionPathExists=/srv/lab/lab.toml

[Service]
User=lab
Group=lab
Environment=LAB_CONFIG=/srv/lab/lab.toml
ExecStart=/opt/lab/.venv/bin/lab-esphome keep
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF
pct exec "$CTID" -- bash -c 'systemctl daemon-reload && systemctl enable -q lab-esphome
  systemctl restart lab-esphome && echo "lab-esphome: $(systemctl is-active lab-esphome)"'

# the scheduler: its ssh CA for session certificates, and its key for the host's lab-session
# helper; labd: its key for the host's lab-usb helper; each key may run nothing else
pct exec "$CTID" -- bash -c 'install -d -m 700 -o lab -g lab /etc/lab
  [ -f /etc/lab/ssh_ca ] || runuser -u lab -- ssh-keygen -q -t ed25519 -N "" -C "lab session CA" -f /etc/lab/ssh_ca
  [ -f /etc/lab/host_key ] || runuser -u lab -- ssh-keygen -q -t ed25519 -N "" -C "lab-scheduler" -f /etc/lab/host_key
  [ -f /etc/lab/usb_key ] || runuser -u lab -- ssh-keygen -q -t ed25519 -N "" -C "labd-usb" -f /etc/lab/usb_key'
install -m 755 "$(dirname "${BASH_SOURCE[0]}")/lab-session" /usr/local/sbin/lab-session
install -m 755 "$(dirname "${BASH_SOURCE[0]}")/lab-usb" /usr/local/sbin/lab-usb
# the bench owner's map of the hardware lab-session passes into session containers, on the host
# where sessions cannot change it
install -d -m 755 /etc/lab
[ -f /etc/lab/devices ] || cat > /etc/lab/devices <<'EOF'
# Bench hardware a session's container gets for a resource name it holds: <name> <path>, with the
# stable path on this host, a line per device. A name without a line, such as a network speaker,
# gets nothing. labd flashes and resets a device over the /dev/serial/by-id link of its line.
# audio /dev/snd/by-id/usb-BEHRINGER_UMC1820-00
# device:voicepe-1 /dev/serial/by-id/usb-Espressif_USB_JTAG_serial_debug_unit-if00
# device:appletv-1 /dev/snd/by-id/usb-MACROSILICON_UGREEN_25854-02
# device:appletv-1 /dev/v4l/by-id/usb-MACROSILICON_UGREEN_25854-video-index0
EOF
host_key=$(pct exec "$CTID" -- cat /etc/lab/host_key.pub)
grep -qF "$host_key" /root/.ssh/authorized_keys \
  || echo "command=\"/usr/local/sbin/lab-session\",from=\"$LAB_CONTROL_IP\",restrict $host_key" >> /root/.ssh/authorized_keys
usb_key=$(pct exec "$CTID" -- cat /etc/lab/usb_key.pub)
grep -qF "$usb_key" /root/.ssh/authorized_keys \
  || echo "command=\"/usr/local/sbin/lab-usb\",from=\"$LAB_CONTROL_IP\",restrict $usb_key" >> /root/.ssh/authorized_keys
# labd's USB command, as /etc/lab/power is its power command
pct exec "$CTID" -- bash -c 'cat > /etc/lab/usb && chmod 755 /etc/lab/usb' <<EOF
#!/bin/sh
# /etc/lab/usb: run the host's lab-usb helper with these arguments, stdin and stdout
exec ssh -i /etc/lab/usb_key -o BatchMode=yes -o StrictHostKeyChecking=accept-new \\
  -o ConnectTimeout=10 -o ServerAliveInterval=15 root@$LAB_HOST_IP "\$@"
EOF

# lab-control is the jump host into the sessions: user `jump` with a session certificate may only
# forward to the ssh port of one of the 16 sessions
permit=$(for n in $(seq 0 15); do
  printf '%s.%d:22 ' "${LAB_SESSION_START%.*}" $((10#${LAB_SESSION_START##*.} + n))
done)
pct exec "$CTID" -- bash -c 'id jump >/dev/null 2>&1 || useradd -m -s /usr/sbin/nologin jump
  echo jump > /etc/ssh/jump_principals'
pct exec "$CTID" -- bash -c 'cat > /etc/ssh/sshd_config.d/lab-jump.conf' <<EOF
TrustedUserCAKeys /etc/lab/ssh_ca.pub
Match User jump
    AuthorizedPrincipalsFile /etc/ssh/jump_principals
    AuthorizedKeysFile none
    PasswordAuthentication no
    AllowTcpForwarding local
    AllowStreamLocalForwarding no
    PermitOpen ${permit% }
    PermitTTY no
    X11Forwarding no
    AllowAgentForwarding no
    ForceCommand /usr/sbin/nologin
EOF
pct exec "$CTID" -- bash -c 'cat > /etc/systemd/system/lab-scheduler.service' <<EOF
[Unit]
Description=Music Assistant lab session scheduler
After=network-online.target labd.service
ConditionPathExists=/opt/lab/.venv/bin/lab-scheduler
ConditionPathExists=/srv/lab/lab.toml

[Service]
User=lab
Group=lab
Environment=LAB_CONFIG=/srv/lab/lab.toml
ExecStart=/opt/lab/.venv/bin/lab-scheduler --helper root@$LAB_HOST_IP
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF
# a new session template every night, from this deploy directory
cat > /etc/systemd/system/lab-template.service <<EOF
[Unit]
Description=Music Assistant lab: build a new session template

[Service]
Type=oneshot
Environment=LAB_CONTROL=$CTID
ExecStart=$(realpath "$(dirname "${BASH_SOURCE[0]}")")/rebuild-template.sh
EOF
cat > /etc/systemd/system/lab-template.timer <<'EOF'
[Unit]
Description=Music Assistant lab: build a new session template every night

[Timer]
OnCalendar=*-*-* 04:30
RandomizedDelaySec=15m
Persistent=true

[Install]
WantedBy=timers.target
EOF
# the HAOS template brought up to date every night, after the MA dev app's nightly, whose version
# bump lands at about 04:00 UTC; a bench without a HAOS template has nothing to refresh
cat > /etc/systemd/system/lab-haos-template.service <<EOF
[Unit]
Description=Music Assistant lab: bring the HAOS template up to date
# a run the timer missed starts at boot: after /etc/pve is up and the guests have started
Requires=pve-cluster.service
After=pve-cluster.service pve-guests.service

[Service]
Type=oneshot
ExecStart=$(realpath "$(dirname "${BASH_SOURCE[0]}")")/refresh-haos-template.sh
EOF
cat > /etc/systemd/system/lab-haos-template.timer <<'EOF'
[Unit]
Description=Music Assistant lab: bring the HAOS template up to date every night

[Timer]
OnCalendar=*-*-* 04:30 UTC
RandomizedDelaySec=15m
Persistent=true

[Install]
WantedBy=timers.target
EOF
systemctl daemon-reload && systemctl enable -q --now lab-template.timer lab-haos-template.timer

pct exec "$CTID" -- bash -c 'install -d -m 0755 /run/sshd && sshd -t && systemctl try-restart ssh
  systemctl daemon-reload && systemctl enable -q lab-scheduler && systemctl restart lab-scheduler
  echo "lab-scheduler: $(systemctl is-active lab-scheduler)"'

# the tunnel's routes, kept in lab-control rather than in the Cloudflare dashboard: the scheduler at
# LAB_PUBLIC_HOSTNAME, and the jump host at the same name with -ssh after its first label, where
# bin/lab-book looks for it
routes=unchanged
if [ -n "${LAB_PUBLIC_HOSTNAME:-}" ]; then
  case "$LAB_PUBLIC_HOSTNAME" in
    *.*) ;;
    *) echo "LAB_PUBLIC_HOSTNAME=$LAB_PUBLIC_HOSTNAME is not a full hostname" >&2; exit 1 ;;
  esac
  ssh_hostname="${LAB_PUBLIC_HOSTNAME%%.*}-ssh.${LAB_PUBLIC_HOSTNAME#*.}"
  routes=$(pct exec "$CTID" -- bash -c 'set -euo pipefail
    new=$(cat)
    if [ "$new" = "$(cat /etc/cloudflared/config.yml 2>/dev/null)" ]; then echo unchanged; exit; fi
    install -d -m 700 /etc/cloudflared
    printf "%s\n" "$new" > /etc/cloudflared/config.yml.new
    mv /etc/cloudflared/config.yml.new /etc/cloudflared/config.yml
    echo changed' <<EOF
# Routes of this bench's tunnel, kept here rather than in the Cloudflare dashboard.
# A route set in the dashboard would take their place.
ingress:
  - hostname: $LAB_PUBLIC_HOSTNAME
    service: http://localhost:8470
  - hostname: $ssh_hostname
    service: ssh://localhost:22
  - service: http_status:404
EOF
  )
  echo "tunnel routes for $LAB_PUBLIC_HOSTNAME and $ssh_hostname: $routes"
else
  echo "no LAB_PUBLIC_HOSTNAME in /etc/lab/bench.env: the tunnel's routes stay as they are"
fi

if [ -z "$TOKEN" ]; then
  # a running connector reads new routes only when it restarts
  if [ "$routes" = changed ]; then
    pct exec "$CTID" -- bash -c '! systemctl -q is-active cloudflared || systemctl restart cloudflared'
  fi
  exit 0
fi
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
systemctl enable -q cloudflared
systemctl restart cloudflared
sleep 8
journalctl -u cloudflared --no-pager -n 50 | grep -E "Registered tunnel connection|ERR" | sed -E "s/[A-Za-z0-9_-]{60,}/<redacted>/g" | tail -4'
