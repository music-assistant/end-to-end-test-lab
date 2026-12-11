# Lab v2

Lab v2 turns the lab from one VM driven by one person into a small appliance per bench that every
core maintainer, and their agents, can use. This document describes the whole lab as v2 intends it
and marks what changes from v1. It is a proposal: the open questions at the end are not settled yet.

## Goals

- Every core maintainer, and their agents, can book a session on any bench lab and test there.
- Most testing needs only virtual players (Sendspin and the other player kinds). Real speakers on a
  bench are for the short list of protocols and brands the core team focuses on; the rest is left to
  the community.
- Real speakers are heard by a microphone or recorded by cable, next to the virtual players.
- A Home Assistant OS instance on demand, with the Music Assistant dev app on a PR build. Later the
  same for MAOS.
- Parts of the stack start on their own: a check that one speaker plays does not boot the whole gate
  stack.
- Sessions lease only what they need and share the bench. A weekend-long run on virtual players
  leaves the speakers free for others.
- A bench is isolated from the house it stands in.

## One lab per bench

Each bench runs its own lab with the same software and the same scheduler. Labs do not depend on each
other.

Each lab announces its **capabilities**:

- its bench devices;
- its capture (a room microphone, the number of line inputs);
- its HAOS and MAOS templates;
- its video acceleration;
- how many sessions it runs side by side;
- when it is available.

A requester's agent reads these and picks the lab that has what it needs. A run that checks whether a
HomePod mini and a Sonos play in sync over AirPlay needs a lab with both speakers and a room
microphone. A lab without a microphone does not offer microphone capture.

A lab can be part-time. Paulus offers his office, mainly Sendspin, every morning before 08:00.

### Marcel's bench

A dedicated room, so speakers can play at real volume.

| How the lab uses it | Devices |
|---|---|
| Heard by the room microphone | HomePod (2nd gen) x2 (stereo pair), Apple TV 4K (through the pair), Nest Hub v2, Samsung Music Frame, SYMFONISK Bookshelf, Edifier MS50A, Denon Home 150 (to buy) |
| Line out, recorded by cable | Chromecast Audio, WiiM Pro, Sendspin AUX-2, Voice PE, Sonos Port, Bluesound Node Nano (to buy), Apollo CAST PRO 1 (source, a new one to come) |
| Production, owner confirms each use | Sonos Beam with surrounds, Era 100 (pairs and single), Symfonisk (frame, pair, single), Roam 1, Roam 2 pair, Move 2, Edifier MS50A, JBL MA9100 |

### Marvin's bench

It runs without a room microphone. Its speakers get state checks, and its line-out devices are
recorded by cable.

| How the lab uses it | Devices |
|---|---|
| On the bench, state checks | Sonos Play:1 x2, HomePod mini, Nest Mini x2 |
| Line out, recorded by cable | WiiM Ultra, WiiM Mini, Sonos Port S1, Squeezelite player, Sendspin AUX-2, Apollo CAST, Apollo CAST PRO (source) |
| Production, owner confirms each use | NAD with BluOS, WiiM Sound, WiiM Bar, WiiM Amp Pro, Sonos One SL, Sonos Move 2, Nest Hub |

Line-out devices are recorded once the bench has its line inputs. Production devices get state checks
only.

Bench devices may sit on switchable power sockets. `labd` switches a device on when a lease needs it
and off once it has been idle, through a command the bench owner provides, so the lab does not care
how a socket is switched ([runbook](runbook.md#power)).

### Which providers get bench devices

Not every player provider gets hardware. The choice weighs the issues a provider gets against how many
people own its devices, and prefers protocols that many brands share over a single brand.

| Level | Providers | What the lab does |
|---|---|---|
| Every night | airplay, sendspin, sonos, chromecast, dlna, wiim, squeezelite, snapcast and mpd (virtual), sync_group and universal_group, hass_players (on a HAOS) | Real devices where brands behave differently, virtual players for the logic |
| Now and then | heos, bluesound, sonos_s1 | One device each, for a PR on that provider and before a release |
| Community | musiccast, bose_soundtouch, fully_kiosk, alexa, samsung_wam, raumfeld, roku_media_assistant, yandex_station, amplipi | No bench devices: the codeowner tests, and the lab runs the generic gates |

This is where the benches are heading. The [PR gate](pr-gate.md) lists what the lab covers today: a
provider moves there once a bench has registered its device and a device run on it passes.

The numbers behind it, from December 2026: support issues of the last six months, and Home Assistant
installations with the matching integration ([analytics](https://analytics.home-assistant.io)).

| Provider | Issues | HA installations |
|---|---|---|
| airplay | 130 | 95k (Apple devices only) |
| sendspin | 100 | not in HA |
| sonos | 60 | 97k |
| chromecast | 57 | 306k (with TVs) |
| dlna | 35 | 164k (with TVs) |
| squeezelite | 31 | – |
| wiim | 22 | 7-13k |
| heos | 16-26 | 19k, and 27k Denon receivers |
| bluesound | 10-12 | 2.4k |
| musiccast | 6-9 | 11k |
| snapcast | 6 | 0.6k |

## Host

A bench runs Proxmox VE 9. 16 GB of memory holds a few sessions next to one HAOS clone, and video
tests need the host's hardware video acceleration.

| Guest | Kind | Holds |
|---|---|---|
| `lab-control` | unprivileged LXC | `labd` with the session scheduler, the SSH CA, `cloudflared`, and the key for the host's `lab-session` helper; the SSH jump host into the sessions; only the bench owner logs in here |
| `session-template` | LXC template, unprivileged, with nesting | Docker and the lab tooling |
| `session-<n>` | linked clone of `session-template` | one running session: its holder is root inside, it gets the USB and audio devices it leased, and it is destroyed when the session ends |
| `haos-template` | VM template | HAOS with the MA dev app, the source of the clones |
| `haos-<n>` | VM, linked clone, 4 GB | a HAOS instance in a session's pool, destroyed with that session |
| `lab-chores` | unprivileged LXC, set up like a session | `lab gc` and the Soloist canary on timers, which need Docker |
| `hass-test` | VM | the owner's own HA test instance, outside the lab |

Data that has to outlive a session sits on the shared volume, `/srv/lab` on the host, which
`lab-control` and every session container mount at that same path: `labd`'s socket, the lab config,
the frozen account sets, the git mirror and worktrees, the caches and the run results. Docker images
stay out of it: each session runs its own Docker daemon, and daemons cannot share an image store, so
the template brings the images pre-pulled. Everything else goes with the container. A session works
in its own checkout of the lab repo, in `/opt/lab`.

A new `session-template` is built every night, with OS updates and pre-pulled images. New sessions
start from the newest version. On LVM-thin a linked clone does not depend on its template, so the
older version goes right away and running sessions keep their containers.

The session runs in a container rather than a VM:

- **Memory.** Memory and CPU are used only while runs run. The v1 VM reserves its memory up front.
- **Devices.** The microphones, the line inputs and the USB serial devices stay on the host's
  drivers and enter the container as device nodes. A VM would need its USB controller passed through,
  which pins all of the VM's memory, or USB device passthrough, which risks audio dropouts.
- **Root.** Root inside an unprivileged container maps to an unprivileged user on the host. The
  session holder can install, flash and break things without touching the host.
- **Reset.** A fresh clone per session is the reset. Nothing a session changes outlives it, except
  what it writes to the shared volume.

Docker does not run on the Proxmox host itself: its firewall rules clash with the bridges the VMs use,
and Proxmox advises against it. Proxmox's documentation recommends a VM for Docker. Docker in an
unprivileged container with nesting is a common setup that works well in practice.

Memory: on 7 Dec 2026, gate runs with 15 containers ran in the 3.9 GB v1 VM, without swap and
without an OOM kill. On 16 GB, after the host (about 1.5 GB) and one HAOS (4 GB), about 10 GB is left
for sessions.

Tested on 7 Dec 2026 in a nested Proxmox VE 9.3: the v1 lab runs unchanged in an unprivileged
container with nesting and keyctl, with Docker on overlayfs and cgroup v2. With `labd` in
`lab-control` and the session leasing through the socket on the shared volume, its smoke run passed
on all six player kinds, also as a run inside a session lease. On 8 Dec 2026 the whole session
worked there: booked, a cloned container, the SSH certificate through the jump host, a run inside
the session, and the container gone at its end.

`deploy/v2/` holds the scripts that set up a bench:

- `setup-pve.sh`: a check of the host against its bench config, then repos, the shared volume and
  the Debian template;
- `setup-lab-control.sh`: `lab-control` with `labd`, the scheduler, the SSH CA, the jump host, the
  tunnel connector and `lab-esphome`, which keeps the bench's ESPHome devices connected; on the
  host, the `lab-session` helper and the nightly template timer;
- `rebuild-template.sh`: a new `session-template`, through `setup-session.sh` and `make-template.sh`,
  every night and once at setup;
- `lab-session`: the host helper that clones and destroys session containers and HAOS VMs;
- `setup-chores.sh`: `lab-chores`, the standing container for `lab gc` and the Soloist canary;
- `make-haos-template.sh`: a new `haos-template` from the official HAOS image, set up by
  `setup-haos.py`, whenever the bench owner runs it.

## Network

A bench is a Proxmox VE host and one lab network of its own, a VLAN, that carries the lab's
containers and VMs and the bench devices, so runs discover the devices on it. Proxmox VE runs on a
physical box, or as a VM in an existing hypervisor with nested virtualization, as the test bench
does. A separate mini PC dedicated to the lab is recommended. The lab network is kept apart from
the owner's other networks, and runs reach production devices, if a bench uses any, by IP only
through what the owner opens. Routing, DHCP, NAT and the firewall around the lab network are up to
the bench owner.

The bench config, `/etc/lab/bench.env` on the host and owned by root, names the Proxmox bridge on
the lab network and the addresses the lab uses there; the scripts in `deploy/v2/` and the
`lab-session` helper read it. Those addresses, and the session addresses and run blocks that follow
from them, must be outside the lab network's DHCP pool. For example:

```sh
# the Proxmox bridge on the lab network, and the VLAN tag of the lab's containers and VMs on a
# VLAN-aware bridge (empty otherwise)
LAB_BRIDGE=vmbr0
LAB_VLAN=
LAB_SUBNET=10.50.0.0/24
LAB_GATEWAY=10.50.0.1
# this host on the lab network, where lab-control reaches the lab-session helper
LAB_HOST_IP=10.50.0.10
LAB_CONTROL_IP=10.50.0.2
LAB_CHORES_IP=10.50.0.3
# the session template while it is built
LAB_BUILD_IP=10.50.0.30
# session n at the n-th address from here, for at most 16 sessions
LAB_SESSION_START=10.50.0.101
# session n's device runs in the n-th /29 from here
LAB_RUN_START=10.50.0.128
# optional: the memory of a HAOS VM in MB (default 4096), HAOS VM n at VM id 300+n, and the
# ESPHome devices, by address or hostname, that the HAOS template's Home Assistant adds
LAB_HAOS_MEMORY=4096
LAB_HAOS_FIRST_ID=300
LAB_HAOS_ESPHOME=
```

HAOS VMs take their address from the lab network's DHCP.

Device runs in a session join a macvlan network on the session container's own interface, in that
session's /29. The `lab-session` helper sets it up when it creates the container, with a shim at
the block's first address through which the container reaches the runs; a unit in the container
sets the shim up again at every boot.

Remote maintainers come in through `cloudflared` in `lab-control`, which keeps an outbound
Cloudflare Tunnel open, so no inbound port is opened.

- The tunnel serves the scheduler's WebSocket over HTTPS, SSH, and each HAOS lease on its own
  hostname.
- SSH runs `cloudflared access ssh` as its ProxyCommand, which opens the tunnel for each connection,
  so `ssh lab-marcel` just works.
- Cloudflare Access sits in front: a request without a valid identity never reaches the lab.
- Each bench gets first-level hostnames under `music-assistant.io`, for example
  `lab-marcel.music-assistant.io`. Cloudflare's free certificate covers only one subdomain level.
- HAOS uses a fixed set of names per bench, such as `lab-marcel-haos-1.music-assistant.io`, so the
  zone does not change per clone.
- The infra team sets this up once per bench: the tunnel, the hostnames and one Access
  application. The Access policy follows a GitHub team, so nothing changes when a maintainer joins
  or leaves.

## Sessions

The lab hands out sessions, and the requester's agent does the work.

1. **Request.** A maintainer's agent opens a WebSocket to the lab's scheduler, reached through the
   tunnel. It asks for a session with what it needs, an expected duration and its SSH public key.
   - The request names capabilities, and specific devices where they matter: a room microphone, a
     HomePod mini and a Sonos, two line inputs, a HAOS, or nothing but virtual players.
   - The scheduler turns that into leases.
   - A small client, `bin/lab-book`, does this from the command line, and an agent runs it in the
     background.
2. **Turn.** While the request waits, the scheduler pushes its place in the queue. When the session
   starts, it signs the public key as an OpenSSH certificate that is valid for this session only, and
   pushes that to the client. The certificate opens only this session's container, through
   `lab-control` as the jump host.
   - The container comes from the host's `lab-session` helper: a linked clone of the newest
     `session-template`, with its own address, the shared volume, and the session's lease id
     (`LAB_SESSION`). It is ready in about 10 seconds.
   - The helper runs as root on the host, as the only command the scheduler's SSH key may run.
     Proxmox lets only root give a container the shared volume, and it does not clone that mount.
   - Before the container, the helper clones a HAOS VM for each `haos:<n>` the session holds.
3. **Keep-alive.** The open connection is the keep-alive. When it drops, the request leaves the queue,
   or the session ends after a short grace period.
4. **Work.** The agent logs into the session container as root over SSH and does everything itself.
   It builds a PR, changes a file, restarts MA, flashes a Voice PE over USB, clones a HAOS, runs
   `lab run`, and reads logs and captures in place. Its own model and tokens do the thinking; the lab
   spends none.
   - VMs go through a **session token**: a Proxmox API token that expires with the session.
   - The token is limited to the session's own pool, where it can create, start, stop and configure
     VMs.
   - Nobody but the bench owner has root on the Proxmox host.
5. **End.** The client closes the connection, or the session's time runs out. The certificate and the
   session token expire. The scheduler destroys the session container and everything in its pool, and
   releases the leases.

MCP's [events extension](https://modelcontextprotocol.io/extensions/events/overview) would give the
same push. It is in beta, though, and the MCP client matrix does not list Claude Code yet. An MCP
wrapper around the scheduler can come later.

There is no whole-lab claim: a session leases only what it needs, so the queue stays short. Sessions
run side by side when their leases do not overlap; otherwise a request waits.

- **Hardware.** USB and audio devices go only into the container of the session that leased them.
  The bench owner maps resource names to them in `/etc/lab/devices` on the host.
- **Network speakers.** These cannot be fenced off that way. Another session's speakers are off limits
  by the house rules in `AGENTS.md`.

Session length:

- **With bench hardware.** A session that holds bench hardware runs 1 hour by default and 4 hours at
  most. It can be extended while nobody waits for that hardware.
- **Virtual players only.** A session may run long, for example a weekend run of the WAV and HLS
  tests, since it blocks no hardware.
- **When done.** A session ends as soon as its agent is done and closes the connection.

The bench owner keeps permanent SSH access.

Each session works in its own checkout of the lab repo, at the lab ref it wants (default `main`). In
v1, `bin/lab` rsyncs the caller's checkout into the one shared `/srv/lab/src`, so two users overwrite
each other.

Each lab keeps an `AGENTS.md` on the host with its house rules: what the bench holds, which
production devices need the owner's confirmation, and what not to touch.

### Considered: a T3 endpoint on the lab

A T3 environment on the lab: a maintainer's agent launches a thread there, messages it and reads the
answer. It ships with T3, and T3 handles the connection and the access. As the way in, it was not
chosen:

- **An agent sits between the request and the result.** It interprets the request, picks the commands
  and writes an answer. The result is prose instead of the lab's own files, and the same request can
  run differently twice.
- **It spends the lab owner's tokens.** The agent runs on the lab owner's provider account, so every
  maintainer's request spends that account's tokens. When the account hits its limit, the lab is
  closed to everyone.
- **The requester's agent can do the work itself.** It does so over SSH, with its own tokens.

Inside a session, a T3 agent on the lab remains an alternative to SSH.

## Components

A run says what to test: a PR, an area, a provider, a device or a scenario. Each scenario declares the
components it needs, and the run starts only those. A Sendspin sync check starts an MA server and its
Sendspin players, with no Jellyfin, HAOS or microphone. v1 already works this way for players: an area
lists its roles, and the run starts only those players. v2 extends it to music sources, bench devices,
capture and HAOS.

| Component | Notes |
|---|---|
| MA server | at a ref (`dev`, `pr/<n>`, a sha), on a fresh data dir |
| virtual player | one per kind and role, as in v1 ([players.md](players.md)) |
| music source | a frozen account set, or a local library container (Jellyfin, Plex) |
| bench device | a real speaker from the registry |
| capture | the room microphone, or a line input |
| HAOS | a leased clone, with the MA dev app on the run's ref |

## Scheduling

`labd`, the v1 lease broker, moves into `lab-control` and leases to sessions the way v1 leases to runs.
v1 already gives each run its devices exclusively, queues a run whose device is busy while runs on
other devices go ahead, and runs up to `capacity` runs side by side. Marvin's lab runs four.

- **Exclusive leases.** Each bench device, each room microphone, each line input and each HAOS slot.
  The audio interface goes to one session at a time, with all its inputs: only one container can
  capture from it. A session with a microphone or a line input holds it, and its runs lease the
  inputs one by one.
- **Capacity.** `capacity` still caps the concurrent runs, now across all sessions of the bench. A
  session takes no slot itself: a container uses memory only while its runs run, so an idle session
  costs nothing. A HAOS clone does reserve its memory, which is why HAOS slots are leases.
- **Inside a session.** The agent starts as many runs as it likes on what its session holds. Each run
  leases from the session, so two runs of one session take turns on a device. When the session holds
  bench hardware, its runs get a free slot before other runs that queued earlier, as its time is
  limited.

## HAOS on demand

- **Template.** A HAOS VM, onboarded with the owner `lab`, with the MA dev app installed. The app
  is not started, so each clone starts it on a fresh data dir. The owner's password and a
  long-lived access token are on the shared volume, readable by `lab` only.
  `make-haos-template.sh` builds a new one, and the newest one wins.
- **Clone.** For each `haos:<n>` a session holds, the scheduler has the host's helper clone the
  newest template as VM 300+n and start it, before the session's container. A linked clone takes
  seconds; HAOS takes its address from the lab network's DHCP, and `ready` and the container
  (`LAB_HAOS_<n>`) get it. The session sets the dev app to the requested MA ref with the token,
  through `lab haos ref`, and the app starts.
- **URL.** For now `http://<address>` on the lab network, which the session's holder reaches
  through an SSH forward over the session. Home Assistant under Supervisor serves on port 80. Later
  the clone's own hostname on the tunnel, behind the same access check.
- **End.** The clone goes when the session ends. Until it is gone, the session keeps its lease.
- **Size.** 4 GB per clone. HAOS is leased less often than runs, and 16 GB holds one clone next to
  other sessions.
- **MAOS.** MAOS becomes a second template with the same flow.

## Capture

- **One interface.** A Behringer UMC1820 per bench: 8 class-compliant inputs on one clock. Each is a
  combo input that takes a plain jack cable or a phantom-powered microphone.
- **Room microphone.** A Behringer ECM8000 measurement microphone on one of those inputs.
  - It records at 48 kHz, without processing, on the same clock as the line inputs.
  - The lab tells the speakers apart by the test signal it gives each one.
  - Not every bench has one: Marvin's runs without a room microphone.
- **Line inputs.** Marcel's bench uses 5 next to the microphone, Marvin's 7.
  - One channel per device is enough for timing and dropouts.
  - Line-out devices connect with 3.5 mm or RCA to 6.35 mm cables.
- **Clocks.** The microphone and the line inputs share the interface's clock, so timing between them
  is sample-accurate.
- **Considered: ReSpeaker XVF3800.** Its four raw microphone channels and its direction finding tell
  speakers apart by where the sound comes from. Its USB firmware records at 16 kHz, though, so it
  hears only up to 8 kHz. It stays an option for direction experiments.
- **Digital inputs.** The UMC1820 also has a Toslink input (S/PDIF or ADAT) and a coaxial S/PDIF
  input.
  - On Linux, the ALSA mixer's `WordClockSource` picks the clock. Clocked from the optical input,
    the interface follows the device's own clock and records its digital output bit-exact.
  - The analog inputs then run on that clock too, so a digital capture holds the whole interface. It
    is meant for occasional measurements, such as the optical output of a Sendspin AUX-2.
  - It shows bit-exactness, dropped or inserted samples, and the device's clock drift against the
    host clock.
  - It does not show the jitter of the optical signal itself: the interface's receiver absorbs that,
    so the samples look the same either way.
  - The lab does not measure interface jitter. If that is ever needed, a device goes out for review,
    for example to Audio Science Review.
  - This still has to be verified on the hardware.
- **Leasing.** Capture devices are leased like bench devices.

## Production devices

Speakers in the house that the lab may use, for state checks only.

- **Address.** They stay where they are, and runs reach them by IP through what the bench owner
  opens from the lab network. The bench opens nothing per session: the device's lease is the only
  gate.
- **Who may use them.** Only a maintainer's session, with the owner's confirmation, gets a production
  device. Automated runs, such as the ones Bot-Marley starts, are limited to bench devices.

## Access

Core maintainers get in through Cloudflare Access, in two ways:

- **In a browser:** a GitHub login, limited to a Music Assistant team.
- **For their agents:** the maintainer's own login, cached by `cloudflared access`, for the scheduler
  and for SSH. There are no per-person service tokens, which would need the infra team for every new
  maintainer.

Behind Access, a session's SSH certificate opens the session container for that session only. The
bench owner keeps permanent SSH access. The lab is a test environment: the security boundary is its
isolation from the house, not access inside the lab. Sessions share `labd` and the shared volume, so
a session's root could meddle with another session's leases or results; maintainers trust each
other not to.

## Changes from v1

| v1 | v2 |
|---|---|
| one VM per lab | a fresh container per session, plus HAOS VMs, on Proxmox |
| memory reserved up front | memory used per session |
| `capacity` concurrent runs | `capacity` concurrent runs across all sessions |
| runs lease bench devices | sessions lease bench devices, room microphones, line inputs and HAOS slots, with the same broker |
| `bin/lab` rsyncs the caller's checkout and runs `labctl` over ssh | a session scheduler; the requester's agent works over SSH, in its own checkout |
| no capture on real devices | a room microphone and line capture on one interface |
| one user | every core maintainer, in parallel sessions, through a Cloudflare Tunnel |
| one lab | labs per bench that announce their capabilities |

## Migration of Marcel's bench

1. Set up the lab network. Ask the infra team for the bench's tunnel, hostnames and Access
   application.
2. Install Proxmox on the bench host, on the lab network, and write its bench config.
   - Create `lab-control` with `labd`, the scheduler, the SSH CA and `cloudflared`.
   - Create `session-template` with an adapted `deploy/bootstrap-vm.sh` and the shared volume.
3. Move `hass-test` from the home server with a backup and restore.
4. Build the HAOS template.
5. Register the bench devices, and attach the audio interface with the microphone and the line inputs.
6. Write the lab's `AGENTS.md`.
7. Retire the v1 VM on the home server.

## Open questions

- **Capabilities.** In what format does a lab announce its capabilities and its hours, and where can
  a requester list all labs?
- **Digital capture.** Does the UMC1820 lock to a device's optical S/PDIF output on Linux, and is the
  capture bit-exact?
- **USB re-enumeration.** A board that resets into its bootloader re-enumerates with a new device
  node, which the session's container does not have: it got the node the board had when the session
  started. How does a session flash such a board?
- **Session token.** A session gets the HAOS VMs it leases from the scheduler, through the host's
  helper. Does it still need a Proxmox API token of its own, limited to its pool, for other VMs
  such as MAOS?
