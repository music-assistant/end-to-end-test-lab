# Lab v2

Lab v2 turns the lab from one VM driven by one person into a small appliance per bench that every
core maintainer, and their agents, can use. This document describes the whole lab as v2 intends it
and marks what changes from v1. It is a proposal: the open questions at the end are not settled yet.

## Goals

- Every core maintainer can request runs on any bench lab, from a terminal or from an agent.
- Real speakers on the bench, heard by a microphone or recorded by cable, next to the virtual players.
- A Home Assistant OS instance on demand, with the Music Assistant dev app on a PR build. Later the
  same for MAOS.
- Parts of the stack start on their own: a check that one speaker plays does not boot the whole gate
  stack.
- Runs share the bench. Two runs on different speakers go side by side; two runs that need the same
  speaker or the same microphone wait for each other.
- A bench is isolated from the house it stands in.

## One lab per bench

Each bench runs its own lab with the same software and the same API. A requester picks the lab. Labs
do not depend on each other.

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
| `lab` | unprivileged LXC with nesting | Docker, `labd`, the MCP server, `cloudflared`, the capture devices (`/dev/snd`) |
| `haos-template` | VM template | HAOS with the MA dev app, the source of the clones |
| `haos-<n>` | VM, linked clone, 4 GB | one leased HAOS instance, destroyed when its lease ends |
| `hass-test` | VM | the owner's own HA test instance, not leased |

The lab runs in a container rather than a VM:

- Memory and CPU are used only while runs run. The v1 VM reserves its memory up front.
- The microphone and the audio interface stay on the host's driver and enter the container as
  `/dev/snd`. A VM would need its USB controller passed through, which pins all of the VM's memory, or
  USB device passthrough, which risks audio dropouts.
- Maintainers get sudo inside the container, not on the host.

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
  - The tunnel serves the MCP server over HTTPS, and each HAOS lease on its own hostname.
  - Cloudflare Access sits in front: a request without a valid identity never reaches the lab.
  - Each bench gets a first-level hostname under `music-assistant.io`, for example
    `lab-marcel.music-assistant.io`, and `lab-marcel-haos-1.music-assistant.io` for a lease.
    Cloudflare's free certificate covers only one subdomain level.

A home router without VLAN support is enough. A VLAN-capable network as in SETUP.md section 1 works
the same way.

## Components

A request says what to test: a PR, an area, a provider, a device or a scenario. Each scenario
declares the components it needs, and `labd` derives the run's components from the scenarios it
collects. It starts and leases only those. A Sendspin sync check starts an MA server and its Sendspin
players, with no Jellyfin, HAOS or microphone. v1 already works this way for players: an area lists
its roles, and the run starts only those players. v2 extends it to music sources, bench devices,
capture and HAOS.

| Component | Notes |
|---|---|
| MA server | at a ref (`dev`, `pr/<n>`, a sha), on a fresh data dir |
| virtual player | one per kind and role, as in v1 ([players.md](players.md)) |
| music source | a frozen account set, or a local library container (Jellyfin, Plex) |
| bench device | a real speaker from the registry |
| capture | the room microphone, or a line input of the audio interface |
| HAOS | a leased clone, with the MA dev app on the run's ref |

## Scheduling

`labd` stays the scheduler. It already leases each bench device exclusively, and it queues a run
whose device is busy while runs on other devices go ahead. v2 adds:

- **More exclusive resources.** Each room microphone, each line input and each HAOS slot become
  exclusive resources too.
- **A budget instead of `capacity`.** `capacity`, a fixed number of concurrent runs, becomes a budget.
  Each component declares its memory and CPU need, and a run starts when its components fit.

Two quick speaker checks on different devices run together. A gate run and a microphone run share the
host when the budget allows. Two microphone runs in the same room take turns.

## Requests

The way in is the lab MCP server. It is a small service around `labd`, which does the scheduling,
leasing and running, and it drives the whole lab:

- **Runs.** Request a run (lab ref, MA ref, and what to test), follow it, and cancel it.
- **Results.** Fetch the lab's own pass or fail and its files: `summary.json`, `junit.xml`, `ma.log`
  and the captures.
- **HAOS, and later MAOS.** Lease an instance, which returns its URL, login and expiry, and extend or
  release that lease.
- **Bench.** Show the devices, the leases and the queue.

The lab side runs no agent and spends no tokens. The requester's own agent does the thinking: it picks
what to test, reads the results and decides what to try next. The server listens on the lab
container. Maintainers reach it over HTTPS through the bench's Cloudflare Tunnel (see
[Network](#network)).

Anything the tools do not cover yet is done by the bench owner, over ssh into the lab container or the
Proxmox host. The `lab` CLI stays for whoever has a shell on the lab.

In v1, `bin/lab` rsyncs the caller's checkout into the one shared `/srv/lab/src` and runs `labctl`
there over ssh, so two users overwrite each other. In v2 each run checks out the lab repo at the
requested lab ref (default `main`). Scenario work on a branch then runs without touching other runs.

### Considered: a T3 endpoint on the lab

A T3 environment on the lab: a maintainer's agent launches a thread there, messages it and reads the
answer. It ships with T3, and T3 handles the connection and the access. It was not chosen:

- **An agent sits between the request and the result.** It interprets the request, picks the commands
  and writes an answer. The result is prose instead of the lab's own files, and the same request can
  run differently twice.
- **It spends the lab owner's tokens.** The agent runs on the lab owner's provider account, so every
  maintainer's request spends that account's tokens. When the account hits its limit, the lab is
  closed to everyone.
- **Improvising needs no agent on the lab.** The requester's agent already improvises with the tools.

## HAOS on demand

- **Template.** A HAOS VM with the MA dev app installed, onboarded, with a lab user.
- **Lease.** A linked clone takes seconds. The dev app is set to the run's MA ref, the clone starts,
  and the requester gets the URL and login. The URL is the lease's own hostname on the tunnel, behind
  the same access check as the MCP server. The lease expires after a TTL that can be extended, and
  then the clone is destroyed.
- **Proxmox access.** `labd` drives this through the Proxmox API, with a token limited to the pool
  that holds the clones.
- **Size.** 4 GB per clone. HAOS is leased less often than runs, and 16 GB holds one clone next to
  runs.
- **MAOS.** MAOS becomes a second template with the same flow.

## Capture

- **Room microphone.** One microphone per room hears every speaker on that bench, so all of them
  share one clock.
- **USB microphones.** A USB microphone works as the room microphone. Avoid models with noise
  suppression or automatic gain: they flatten a steady tone and fill silence. Test with a 30 s tone.
- **Line inputs.** A class-compliant interface with 4 analog inputs (Behringer UMC404HD) records the
  analog outputs of up to four devices on one clock.
- **Clocks.** Timing is only compared within one clock, never between two USB microphones or between
  a USB microphone and the interface. An XLR measurement microphone on the interface puts the room and
  the line inputs on one clock.
- **Digital inputs.** Deferred. No affordable interface turned up that follows the S/PDIF clock on
  Linux without sample-rate conversion.
- **Leasing.** Capture devices are leased like bench devices.

## Production devices

Speakers in the house that the lab may use when the owner confirms each use, for state checks only.
They stay on the home LAN:

- they get a fixed address on the home router;
- the bench router has a pinhole from the lab segment to that address;
- the run's provider gets the address as a manual IP, since mDNS does not cross the bench router.
  The Sonos provider supports this; the other providers are still to check.

## Access

Core maintainers get in through Cloudflare Access, in two ways:

- **In a browser:** a GitHub login, limited to the Music Assistant organisation.
- **For their agents:** a service token per maintainer, sent as headers with every MCP request.

The bench owner has ssh to the lab container and to the Proxmox host. The lab is a test environment:
the security boundary is its isolation from the house, not access inside the lab.

## Changes from v1

| v1 | v2 |
|---|---|
| one VM per lab | an LXC container plus HAOS VMs on Proxmox |
| memory reserved up front | memory used per component |
| `capacity` concurrent runs | a memory and CPU budget |
| bench devices leased | bench devices, room microphones, line inputs and HAOS slots leased |
| `bin/lab` rsyncs the caller's checkout and runs `labctl` over ssh | an MCP server that drives the whole lab; each run checks out its own lab ref |
| no capture on real devices | room microphone and line capture |
| one user | every core maintainer, through a Cloudflare Tunnel |

## Migration of Marcel's bench

1. Set up the bench router: lab segment, Wi-Fi, and the static route on the home router.
2. Install Proxmox on the mini PC. Create the lab container with an adapted `deploy/bootstrap-vm.sh`, and
   add `cloudflared` and the MCP server.
3. Move `hass-test` from the home server with a backup and restore.
4. Build the HAOS template.
5. Register the bench devices and attach the capture devices.
6. Retire the v1 VM on the home server.

## Open questions

- **First tools.** Which tools does the first MCP version ship with? Are large files such as captures
  returned inline, or as a download URL?
- **Shell tool.** Should the MCP server offer a tool that runs a command in the lab container, for what
  the other tools do not cover yet?
- **Cloudflare.** Who manages the `music-assistant.io` zone, and the tunnel and Access policy of each
  bench?
- **macvlan shim.** `lab hw init` writes a netplan drop-in for the macvlan shim. How does the
  container set up that shim?
- **Microphone checks.** How does a room recording tell the speakers apart, and what does each check
  assert on a capture?
- **Manual IPs.** Which providers accept manual IPs for production devices?
- **Marvin's bench.** What are its host and network?
- **Results.** Where are results stored and for how long, now that other maintainers fetch them?
  Captures are large.
