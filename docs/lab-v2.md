# Lab v2

Lab v2 turns the lab from one VM driven by one person into a small appliance per bench that every
core maintainer, and their agents, can use. This document describes the whole lab as v2 intends it
and marks what changes from v1. It is a proposal: the open questions at the end are not settled yet.

## Goals

- Every core maintainer, and their agents, can book a session on any bench lab and test there.
- Real speakers on the bench, heard by a microphone or recorded by cable, next to the virtual players.
- A Home Assistant OS instance on demand, with the Music Assistant dev app on a PR build. Later the
  same for MAOS.
- Parts of the stack start on their own: a check that one speaker plays does not boot the whole gate
  stack.
- A bench is isolated from the house it stands in.

## One lab per bench

Each bench runs its own lab with the same software and the same scheduler. A requester picks the lab.
Labs do not depend on each other.

### Marcel's bench

A dedicated room, so speakers can play at real volume.

| How the lab uses it | Devices |
|---|---|
| Heard by the room microphone | HomePod mini 2 x2 (stereo pair), Apple TV 4K (through the pair), Nest Hub v2, Samsung Music Frame, Denon Home x2 (to buy) |
| Line out, recorded by cable | Chromecast Audio, WiiM Pro, Sendspin AUX-2, Apollo CAST PRO 1, Voice PE |
| Production, owner confirms each use | Sonos Beam with surrounds, Era 100 (pairs and single), Symfonisk (frame, pair, single), Roam 1, Roam 2 pair, Move 2, Sonos Port, Edifier MS50A x2, JBL MA9100 |

### Marvin's bench

The recorder runs on the Mac Studio.

| How the lab uses it | Devices |
|---|---|
| Heard by the room microphone | Sonos Play:1 x2, HomePod mini, Nest Mini x2, Bluesound speaker x2 (to buy) |
| Line out, recorded by cable | WiiM Ultra, WiiM Mini, Sonos Port S1, Squeezelite player, Sendspin AUX-2, Apollo CAST, Apollo CAST PRO (source) |
| Production, owner confirms each use | NAD with BluOS, WiiM Sound, WiiM Bar, WiiM Amp Pro, Sonos One SL, Sonos Move 2, Nest Hub |

Line-out devices are recorded once the bench has its audio interface. Production devices get state
checks only.

## Host

Marcel's bench runs Proxmox VE 9 on a small x86 mini PC with 16 GB, about 512 GB and an Intel NIC.
The exact model is still to be chosen.

| Guest | Kind | Holds |
|---|---|---|
| `lab` | unprivileged LXC with nesting | Docker, `labd` and its scheduler, `cloudflared`, the capture devices (`/dev/snd`) |
| `haos-template` | VM template | HAOS with the MA dev app, the source of the clones |
| `haos-<n>` | VM, linked clone, 4 GB | one leased HAOS instance, destroyed when its lease ends |
| `hass-test` | VM | the owner's own HA test instance, not leased |

The lab runs in a container rather than a VM:

- Memory and CPU are used only while runs run. The v1 VM reserves its memory up front.
- The microphones and the audio interface stay on the host's driver and enter the container as
  `/dev/snd`. A VM would need its USB controller passed through, which pins all of the VM's memory, or
  USB device passthrough, which risks audio dropouts.

Docker does not run on the Proxmox host itself: its firewall rules clash with the bridges the VMs use,
and Proxmox advises against it. Proxmox's documentation recommends a VM for Docker. Docker in an
unprivileged container with nesting is a common setup that works well in practice.

Memory: on 7 Dec 2026, gate runs with 15 containers ran in the 3.9 GB v1 VM, without swap and
without an OOM kill. On 16 GB, after the host (about 1.5 GB) and one HAOS (4 GB), about 10 GB is left
for runs.

## Network

- **Bench router.** An OpenWrt-based travel router with its WAN port on the home LAN. The lab segment
  sits behind it (`10.50.0.0/24`, as in SETUP.md), with a Wi-Fi SSID for wireless bench devices.
  Wired and Wi-Fi share one bridge, with no guest or IoT network and IGMP snooping off, so mDNS reaches
  every device.
- **Home to lab.** A static route on the home router sends the lab segment to the bench router. The
  owner reaches the lab from the house without the tunnel.
- **Lab to home.** Blocked, with one pinhole per production device (see
  [Production devices](#production-devices)).
- **Remote maintainers.** `cloudflared` in the lab container keeps an outbound Cloudflare Tunnel
  open, so no port is opened on the home router or the bench router.
  - The tunnel serves the scheduler's WebSocket over HTTPS, SSH, and each HAOS lease on its own
    hostname.
  - SSH runs `cloudflared access ssh` as its ProxyCommand, which opens the tunnel for each
    connection, so `ssh lab-marcel` just works.
  - Cloudflare Access sits in front: a request without a valid identity never reaches the lab.
  - Each bench gets first-level hostnames under `music-assistant.io`, for example
    `lab-marcel.music-assistant.io`, and `lab-marcel-haos-1.music-assistant.io` for a lease.
    Cloudflare's free certificate covers only one subdomain level.

A home router without VLAN support is enough. A VLAN-capable network as in SETUP.md section 1 works
the same way.

## Sessions

The lab hands out sessions, and the requester's agent does the work.

1. **Request.** A maintainer's agent opens a WebSocket to the lab's scheduler, reached through the
   tunnel, and asks for a session with an expected duration and its SSH public key.
   - The scheduler is a thin layer over `labd`.
   - A small client, `lab book`, does this from the command line, and an agent runs it in the
     background.
2. **Turn.** While the request waits, the scheduler pushes its place in the queue. When the session
   starts, it signs the public key as an OpenSSH certificate that is valid for this session only, and
   pushes that to the client.
3. **Keep-alive.** The open connection is the keep-alive. When it drops, the request leaves the queue,
   or the session ends after a short grace period.
4. **Work.** The agent logs in over SSH and does everything itself. It builds a PR, changes a file,
   restarts MA, flashes firmware, leases a HAOS, runs `lab run`, and reads logs and captures in
   place. Its own model and tokens do the thinking; the lab spends none.
5. **End.** The client closes the connection, or the session's time runs out. The certificate
   expires, and the lab closes any logins that are left.

MCP's [events extension](https://modelcontextprotocol.io/extensions/events/overview) would give the
same push. It is in beta, though, and the MCP client matrix does not list Claude Code yet. An MCP
wrapper around the scheduler can come later.

A session holds the whole lab. Requests queue, and the next session starts when the current one ends.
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
components it needs, and `labd` derives the run's components from the scenarios it collects. It
starts and leases only those. A Sendspin sync check starts an MA server and its Sendspin players, with
no Jellyfin, HAOS or microphone. v1 already works this way for players: an area lists its roles, and
the run starts only those players. v2 extends it to music sources, bench devices, capture and HAOS.

| Component | Notes |
|---|---|
| MA server | at a ref (`dev`, `pr/<n>`, a sha), on a fresh data dir |
| virtual player | one per kind and role, as in v1 ([players.md](players.md)) |
| music source | a frozen account set, or a local library container (Jellyfin, Plex) |
| bench device | a real speaker from the registry |
| capture | the room microphone array, or a line input of the audio interface |
| HAOS | a leased clone, with the MA dev app on the run's ref |

## Scheduling

`labd` stays the scheduler, on two levels:

- **Sessions.** It queues session requests, and one session holds the whole lab at a time.
- **Runs inside a session.** `lab run` still leases what each run uses, so an agent can start
  several runs at once. Each bench device, the room microphone, each line input and each HAOS slot
  is exclusive.
- **A budget instead of `capacity`.** `capacity`, a fixed number of concurrent runs, becomes a memory
  and CPU budget. Each component declares its need, and a run starts when its components fit.

## HAOS on demand

- **Template.** A HAOS VM with the MA dev app installed, onboarded, with a lab user.
- **Lease.** A linked clone takes seconds. The session leases one with `lab`, the dev app is set to
  the requested MA ref, and the clone starts. The URL is the lease's own hostname on the tunnel,
  behind the same access check. The lease ends with the session at the latest, and then the clone is
  destroyed.
- **Proxmox access.** `labd` drives this through the Proxmox API, with a token limited to the pool
  that holds the clones.
- **Size.** 4 GB per clone. HAOS is leased less often than runs, and 16 GB holds one clone next to
  runs.
- **MAOS.** MAOS becomes a second template with the same flow.

## Capture

- **Room microphone.** A ReSpeaker XVF3800 USB 4-Mic Array per room.
  - Its 6-channel USB firmware gives four raw microphone channels on one clock, next to two processed
    ones. The lab records the raw channels: the processing (noise suppression, automatic gain)
    flattens a steady test tone.
  - With four microphones the lab can tell which direction a sound comes from, so it knows which
    speaker plays. It tunes this by playing one speaker at a time and checking that it identifies each.
- **Line inputs.** A class-compliant interface with 4 analog inputs (Behringer UMC404HD) records the
  analog outputs of up to four devices on one clock. One channel per device is enough for timing and
  dropouts.
- **Clocks.** Timing is compared within one device. Across the microphone array and the line
  interface, it goes through the host clock, which is fine for short checks.
- **Digital inputs.** Deferred. No affordable interface turned up that follows the S/PDIF clock on
  Linux without sample-rate conversion.
- **Leasing.** Capture devices are leased like bench devices.

## Production devices

Speakers in the house that the lab may use when the owner confirms each use, for state checks only.
They stay on the home LAN:

- each one gets a static address on the home router;
- the bench router has a pinhole from the lab segment to each of those addresses.

## Access

Core maintainers get in through Cloudflare Access, in two ways:

- **In a browser:** a GitHub login, limited to the Music Assistant organisation.
- **For their agents:** a service token per maintainer, for the scheduler and for
  `cloudflared access ssh`.

Behind Access, a session's SSH certificate opens the lab for that session only. The bench
owner keeps permanent SSH access. The lab is a test environment: the security boundary is its
isolation from the house, not access inside the lab.

## Changes from v1

| v1 | v2 |
|---|---|
| one VM per lab | an LXC container plus HAOS VMs on Proxmox |
| memory reserved up front | memory used per component |
| `capacity` concurrent runs | a memory and CPU budget |
| bench devices leased | sessions queued; inside a session, bench devices, the room microphone, line inputs and HAOS slots leased |
| `bin/lab` rsyncs the caller's checkout and runs `labctl` over ssh | a session scheduler; the requester's agent works over SSH, in its own checkout |
| no capture on real devices | a room microphone array and line capture |
| one user | every core maintainer, one session at a time, through a Cloudflare Tunnel |

## Migration of Marcel's bench

1. Set up the bench router: lab segment, Wi-Fi, and the static route on the home router.
2. Install Proxmox on the mini PC. Create the lab container with an adapted `deploy/bootstrap-vm.sh`,
   and add `cloudflared` and the scheduler.
3. Move `hass-test` from the home server with a backup and restore.
4. Build the HAOS template.
5. Register the bench devices, and attach the microphone array and the audio interface.
6. Write the lab's `AGENTS.md`.
7. Retire the v1 VM on the home server.

## Open questions

- **Session root.** Where does a session get root?
  - On the Proxmox host. It can then drive everything, but the host needs a full reset after each
    session.
  - In the lab container, plus a Proxmox API token for the VMs. The reset is then a snapshot rollback.
- **Session length.** What are the default and the maximum session length? Can a session be extended
  while others wait?
- **Cloudflare.** Who manages the `music-assistant.io` zone, and the tunnel and Access policy of each
  bench?
- **macvlan shim.** `lab hw init` writes a netplan drop-in for the macvlan shim. How does the
  container set up that shim?
- **Marvin's bench.** What are its host and network?
