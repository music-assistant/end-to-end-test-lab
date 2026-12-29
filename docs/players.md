# Virtual player roles

Every role is `<kind>-<n>` and shows up in Music Assistant as `lab-<role>`. Verified on the lab VM
on 2026-10-27 against `dev` at 291ddf91 (nightly 2.11.0.dev2026102704 base) with
`lab run --ref dev` (the smoke test on every kind) and `lab run --ref dev --providers <domain>`
(the provider's journey).

All roles except Sendspin and the source write 48 kHz 16-bit PCM into a FIFO at `/fifo/pcm` on a
per-role volume, in stereo except for `surround`, which writes six channels. A `<role>-pacer`
sidecar (`lab-pacer --input /fifo/pcm`) creates the FIFO, stamps every read and is the player's
`depends_on` with `service_healthy` (healthy once the FIFO exists), so compose stops the player
first and the pacer finalizes after the last bytes. Bootstrap sets every player that has volume
control to 100 (unity gain): AirPlay starts at 20 and the Snapcast builtin server at 25, which puts
the tone below the analyzer's -60 dB silence floor.

Evidence: tone A (`a1t1`, 433.6 Hz, -12 dBFS) played on each role of one all-roles run
(20261027-095037-2c09), 8 s of play then stop. "After play" is the first tone sample after the
play command; "after stop" is the last non-silent sample after the stop command. The level is the
analyzer's peak for the tone segment. The mpd "after stop" is from 2026-10-29 with `lab-pipecopy`
(run 20261029-083614-f57b, 0.14 to 0.16 s over four stops; `dd` measured 0.76 to 0.81 s). The
cast row is from a smoke run on 2026-12-13 (20261213-024528-7a7a, `dev` at 668f9d5f), timed from
MA's `User lab requested playback.` line and the receiver's `media STOP` line.

| Role | Tone found | Level | After play | After stop |
|---|---|---|---|---|
| sendspin | a1t1 | -12.0 dB | 0.36 s | 0.00 s |
| airplay | a1t1 | -12.0 dB | 0.62 s | 0.97 s |
| dlna | a1t1 | -12.0 dB | 0.41 s | 0.39 s |
| slim | a1t1 | -12.0 dB | 0.68 s | 0.42 s |
| snap | a1t1 | -12.0 dB | 1.07 s | 0.03 s |
| mpd | a1t1 | -12.0 dB | 0.12 s | 0.16 s |
| cast | a1t1 | -12.0 dB | 0.56 s | 0.39 s |

## sendspin

`lab-sendspin --role sendspin-1 --dir /captures --server ma --identity <run id>-sendspin-1`
(`labctl/sendspin_client.py`, writes its own capture at the play-at time, no pacer). A chunk that
arrived late stays at its play-at time, because the client cannot tell its own stall from a server
that sent late; a fifth field in `.stamps` records how many ns late it arrived. Provider:
builtin `sendspin`, nothing to set up; the client is auto-trusted through unpaired access. The
player has no volume control, so bootstrap skips it. The provider allows legacy clients by
default, which leaves the player without enqueue: its only playback method is the flow stream.

The client takes 48 kHz 16-bit stereo and the capture keeps the two channels apart:
`Capture.load(..., channel=0)` reads the left one, without `channel` it reads the mix. As a speaker of
a multi-channel player it can so hold two channels, which the server sends in the order they
are listed when the set is made, the first on the left. The
`multi_channel` area plays `a6t1` on such a player, a 5.1 file with a tone of its own per channel
(`channel_freqs_hz` in `tones/manifest.json`).

## airplay

Image `mikebrady/shairport-sync:latest` (5.6.2, AirPlay 2 build, `[images] shairport` in
`lab.toml`), command `-a lab-airplay-1`, with `images/shairport/shairport-sync.conf` mounted at
`/etc/shairport-sync.conf`: `output_backend = "pipe"`, pipe `name = "/fifo/pcm"`,
`output_rate = 48000`, `output_format = "S16_LE"`, `output_channels = 2`, and
`audio_backend_buffer_desired_length_in_seconds = 0.15` in `general`: the pipe cannot take back
what it has written, so with shairport's default of one second a flushed track stays in the
capture for that second. `log_verbosity = 2` in `diagnostics` makes
shairport log every RTSP connection, a TEARDOWN (`TEARDOWN (Classic) is stopping a player
thread`) and the session end after it (`Connection <n>: terminating -- closing RTSP connection
socket`); a sender that only closes the socket gets a `closed by client` line
instead. Level 1 logs none of these. `stop_sends_teardown` reads them from the container log over
the docker socket. The image entrypoint
starts dbus, avahi and nqptp; each container has its own IP on the run bridge, so no host
networking. Pacer without rate limit (shairport output is real time).

Provider: `airplay` (`config/providers/setup`, no values). MA discovers the receiver over mDNS,
names it after the advertised name and wraps it in a universal player `lab-airplay-1`. Bootstrap
pins `streaming_mode = ap2_compat` on the AirPlay protocol player (the `output_protocols` entry
with `protocol_domain` `airplay`); MA logs `Streaming to lab-airplay-1 via AirPlay 2
(raop-compat, NTP)`.

Did not work, same receiver, one play per mode:

- Automatic (`AirPlay 2 (buffered, PTP)`) and `ap2_ptp`: silent. MA warns `has not answered the
  server's PTP clock (0 clock exchange(s))`. tcpdump in the receiver's netns shows MA's
  Sync/Follow_Up/Announce/Signaling arriving unicast on 319/320 and nqptp answering only with
  Announce, never Delay_Req. shairport accepts the session, logs `NQPTP master clock
  d8cb39c291464f5a` and `Play started`, receives and deciphers buffered audio blocks, but never
  writes a frame to the backend until MA stops.
- `ap2_ntp`: shairport answers session SETUP with `501 Not Implemented` (no NTP timing for
  AirPlay 2 in shairport).
- `raop` (AirPlay 1) works as well and is the fallback if `ap2_compat` ever breaks.

Without the volume step the capture holds the tone at about -60 dB (MA's AirPlay default volume
20), which the analyzer counts as silence.

## dlna

`gmediarender -f lab-dlna-1 -u <uuid5 of run id and role> --logfile stdout --gstout-audiopipe
"audioconvert ! audioresample ! audio/x-raw,format=S16LE,rate=48000,channels=2 ! filesink
location=/fifo/pcm sync=true"` (Debian trixie gmediarender 0.3). `sync=true` makes the filesink
real time; the pipeline reopens the FIFO per track, which the pacer handles by reopening on EOF.
Pacer without rate limit.

Provider: `dlna` (`config/providers/setup`, no values). SSDP discovery on the run bridge finds the
renderer at provider load; MA names it after the friendly name (`-f`) and wraps it in a universal
player `lab-dlna-1`.

## cling

A second DLNA renderer, on Cling 2.1.2: a UPnP library in Java that apps and streamers with a DLNA
renderer build on, no longer maintained since 2019. gmediarender is on another library, `libupnp`,
and the two answer differently, so a DLNA change is tried on both. It is no player kind:
`--providers dlna` and the deep run boot it, the smoke test, `--all` and the `queue` area do not.

Image `lab/cling-player:latest`: the players image plus a Java runtime, Cling built from its source
at a pinned commit, and the player in `images/cling-player/`. Which actions it offers in which
state, and what it answers and refuses, is Cling's own `AVTransportService`; the player adds only
what Cling leaves to its maker:

- `ClingPlayer.java`: what each transport state does, the volume, and the current and next track.
- `Audio.java`: ffmpeg fetches and decodes the stream, and the next one starts right after it. The
  pacer drains the FIFO at the PCM rate.
- `EventClient.java`: sends the events, as Cling's own HTTP client does not start on a current
  Java.

Command: `ClingPlayer lab-cling-1 <uuid5 of run id and role> /fifo/pcm`. Provider: `dlna`, nothing
to set up; discovery finds it next to `dlna-1`.

Where it differs from gmediarender:

- It refuses an empty next URI with error 402, so the server cannot take back a next track it has
  set. gmediarender accepts one. Both keep the next track when they get a new current one, so here
  it goes on to a leftover one after that. The server answers with 404 once the playback that track
  belonged to has ended.
- It starts without media (`NO_MEDIA_PRESENT`), where `Stop` is the only action it offers and even
  that one is refused with error 701. gmediarender starts stopped and offers `PLAY`.
- It offers `Next` and `Previous` while it plays, and no `Seek` while it is paused.

## slim

`sh -c "exec squeezelite -o - -a 16 -r 48000 -R -u X -s ma -m <locally administered MAC from run id and
role> -n lab-slim-1 > /fifo/pcm"` (Debian trixie squeezelite 2.0). squeezelite writes as fast as
its output drains and writes silence while idle, so the pacer runs with `--bytes-per-second
192000` (48000 x 2 x 2) and the FIFO back-pressure paces the player; measured 192023 B/s over
180 s. MA did not report stalls. `-R -u X` resamples to 48 kHz: announcements render at 44.1 kHz
(`controllers/streams/announcements.py`), and without it squeezelite wrote 44.1 kHz PCM that the pacer
read as 48 kHz (clip pitched up by 1.088, found 2026-10-27). `-R` alone keeps 44.1 kHz, because
squeezelite only resamples to a multiple of the source rate unless `X` (async) is set.

Provider: `squeezelite` (`config/providers/setup`, no values). The player connects to `ma:3483`
itself; MA takes the name from `-n`.

The capture trails the position squeezelite reports by 384.0 to 405.3 ms. Its stdout output
reports no device delay: it counts a frame as played when the write before it returned
(`output_stdout.c`), which is when the pacer took a page out of the full 64 KiB FIFO. That frame
is stamped 18 pacer reads later (the 16 pages of the FIFO, the page the pacer holds, and its stamp
at the end of the wait: 18 x 21.33 ms = 384 ms), plus what sat in front of it in squeezelite's
4096 byte stdio buffer, which is where its stream began within a page (0 to 21.3 ms, fixed for a
stream). Two squeezelite roles share the delay and differ by their page offsets. Against a role
that is stamped at its play-at time, such as `sendspin-1`, a squeezelite role that plays in sync
lags by that delay: the `bridge` checks expect it (`FIFO_DELAY_S` in `scenarios/checks/bridge.py`).
Measured on 8 starts of a squeezelite player bridged into a Sendspin group (run
20261115-053044-fae1): 384.1 to 404.2 ms, each within 1.1 ms of 384 ms plus the page offset read
from the capture. A stream at another rate than 48 kHz is 1 dB quieter, the default attenuation
of squeezelite's resampler (`-R`).

## snap

`snapclient --player file:filename=/fifo/pcm --hostID lab-snap-1 -h ma`, container `hostname:
lab-snap-1` (snapclient 0.31 built from source with `images/players/snapclient-file-player-alive.patch`:
the stock file player ticks on a destroyed player at every stream change and hangs or crashes). The file
player is real time and writes silence while idle (measured 191960 B/s); pacer without rate limit.

Provider: `snapcast` (`config/providers/setup`, no values). The official image ships `snapserver`,
so the provider defaults to its builtin server on 1704/1705. MA names the client after the
snapserver's `config.name` or else `host.name`, which is the container hostname, so the hostname is
set as well; the player id comes from `--hostID` (`ma_labsnap1`).

Observed on dev, not lab specific: MA logs `Finished Queue Flow stream` about 30 ms after
`Start Queue Flow stream` for the Snapcast queue while the tone plays for the full 8 s, and
`End of queue reached` about 5 s after the stop.

## mpd

`mpd --no-daemon --stderr /etc/mpd.conf` (Debian trixie MPD 0.24.4) with
`images/players/mpd.conf` mounted: no library, `bind_to_address "0.0.0.0"`, port 6600, one `pipe`
output with `command "exec lab-pipecopy /fifo/pcm"`, `format "48000:16:2"`,
`mixer_type "software"` (so MA's volume commands work). The pipe output writes as fast as it can,
so the pacer runs with `--bytes-per-second 192000`. `lab-pipecopy` (`labctl/pipecopy.py`) shrinks
its stdin pipe and the FIFO to one page, so after a stop or a stream change only about 0.15 s of
the old audio is left between MPD and the pacer.

Provider: `mpd` (`config/providers/setup`, then `config/providers/save` with
`manual_discovery_ip_addresses = ["mpd-1:6600"]`, the compose service name). MA registers
`mpd_mpd-1_6600` named `MPD (mpd-1)`; bootstrap renames it to `lab-mpd-1` with
`config/players/save values={"name": "lab-mpd-1"}`. MA serves MPD an MP3 flow stream.

Did not work as well:

- `command "cat > /fifo/pcm"`: about 1.1 s of tone after stop, the content of cat's 128 KiB buffer
  drained at the paced rate.
- `command "exec dd of=/fifo/pcm bs=4096 status=none"`: 0.76 to 0.81 s after stop, the two 64 KiB
  pipes (MPD to dd, dd to the pacer) drained at the paced rate; next played the skipped track
  for 1.8 s.
- `fifo` output instead of `pipe` (MPD paces itself, pacer without rate limit): 0.0 to 0.07 s after
  stop, but one of two plays had a 0.09 s `unknown` window inside the tone. That output drops data
  when the FIFO is full, so a capture can lose audio; kept the lossless pipe output.

## cast

`python3 -m labctl.cast_receiver --name lab-cast-1 --uuid <uuid5 of run id and role> --mac
<locally administered MAC from run id and role> /fifo/pcm` (`labctl/cast_receiver.py`), run from
the run's copy at `/src` like the lab radio, so an edit needs no image rebuild. A Google Cast
speaker without a display: it announces `_googlecast._tcp` over mDNS under names made from its
model and device id, as a Google device does, with its name in `fn` and a model pychromecast does
not know (`Lab Cast Receiver`), so MA reads `/setup/eureka_info` (8008,
and 8443 over TLS), which names manufacturer `Google Inc.`. To MA that makes Cast the player's
native protocol, and a receiver that seeks in a file itself (`can_seek_in_file`). CASTV2 runs over
TLS on 8009 with a self-signed certificate made at start.

Two apps run on it, Music Assistant (`C35B0678`) and the Default Media Receiver (`CC1AD845`). A
launch of any other app, such as MA's Sendspin Cast app (`938CBF87`, an output that is off by
default), gets `LAUNCH_ERROR` `NOT_FOUND`. The receiver ignores the Music Assistant app's namespace
`urn:x-cast:io.music-assistant.cast`, which MA uses only for dashboards on a display. It handles
one message at a time, whichever sender sent it. A status goes to every connected sender, with
the `requestId` of the request it answers to that request's sender and 0 to the others. The media
status lists PAUSE, SEEK, and queue next and previous in `supportedMediaCommands`, and
the queue in `items`, from which MA queues the next item after the current one (QUEUE_INSERT)
unless the queue has it already. Metadata the sender sent as null stays out of the status, as on
a real receiver: pychromecast fails on null images.

One ffmpeg per queue item fetches the url and decodes it to 48 kHz 16-bit stereo. The receiver
writes as fast as the FIFO drains, so the pacer runs with `--bytes-per-second 192000`. At its
default quality (`compressed`) MA serves each item as an MP3 file (`fetches_files`): a pause ends
the fetch and keeps the position, and a resume or a seek fetches the file again from there
(`-fflags +fastseek -ss`, one Range request). The journey's `resume_advances` resumes with
`player_queues/resume`, which sends a new LOAD, so the PLAY that `player_queues/play` sends to a
paused receiver is only unit tested. A live HLS stream, such as the live
source, starts at the start of its window (`-live_start_index 0`), as MA's `currentTime` 0 asks.
Volume scales the samples linearly (level 0.4 plays 8 dB lower); mute writes silence.

The next item starts fetching 5 s before the current one ends (`PRELOAD_S`), so MA sees that
request early. That is this receiver's own choice, not a model of a real receiver: MA asks for no
preload (`preloadTime` 0 in QUEUE_INSERT).

Not modelled: a display, Cast groups (`multizone` is empty), stream volume and mute, and
LOAD_FAILED: a fetch that fails ends the item idle with reason ERROR.

Provider: `chromecast` (`config/providers/setup`, no values). MA discovers the receiver over mDNS
and names it after `fn`. Verified on 2026-12-13 against `dev` at 3107508b: `--providers chromecast`
(run 20261213-034159-4336) passes the journey in 125 s, volume 40 at -20.0 dB against -12.0 dB at
100, and then `seek_resumes`, with a seek to 40 s reported at 40.2 s and the track ending 20.6 s
later; `source_released` passes on `cast-1` in the `streams` gate (run 20261213-034547-4bfb) and
the deep run (20261213-035626-09d7). MA logged no error in the two gate runs.

## source

`lab-source --server ma --name lab-source-1 --frequency 1535.15625` (`images/players/lab-source`,
built in the players image on a pinned sendspin-cpp commit). A Sendspin client with only the source
role, no player: it dials `ws://ma:8927/sendspin` itself (no mDNS, no inbound connections), again
every 5 s while it is not connected. While the server has its input open, it streams a sine at
-20 dBFS as PCM 48 kHz 16-bit stereo. The analyzer names that tone `source` (`SOURCE_TONE_HZ` in
`labctl/analyze.py`, 117 Hz from the nearest library tone). It reports no signal, so line-in
autostart and autostop never act. Its client id is random per container start.

Bootstrap approves it through its setup flow (`config/players/setup`): `approve_device_source` with
`connect_method = unpaired_with_input`, then `source_autostart` off. A check plays it on a player
with `players/cmd/select_source` and its uri from `music/live_sources`, and stops it with
`players/cmd/stop`: a queue stop leaves a source playing. It has no capture or pacer and is never a
test's `role`; the `source` fixture hands it to `source_plays` and `source_released` and skips
those tests in a run without it. The `streams` area (`SOURCE_AREAS`) and the deep run boot it, also
when `--providers` picks their players, and so do device runs over `chromecast` and `sonos`
(`SOURCE_PROTOCOLS`): those speakers take a live source in FLAC only as live HLS, and so does
`cast-1`. It logs `streaming started` and `streaming stopped` when the server opens and closes
its input, which tells when the server released it. Verified on 2026-12-10 against `dev` (runs
20261210-143016-3cb8, 20261210-143156-3763 and 20261210-144529-923e): the tone is heard 1.0 s after
the select on `sendspin-1` and 1.3 to 1.4 s on `slim-1`, and the source stays connected through a
whole streams gate.

## surround

The Sendspin player people run on a desktop (`sendspin` from PyPI, pinned in
`images/surround-player/Dockerfile`) on a virtual 5.1 sound card. It plays to the card as to any
other, so its own channel order and its own timing are under test, unlike the lab's client behind
the `sendspin` roles. Only the `multi_channel` area and the deep run boot it: it is no player kind,
so the smoke test, `--all` and `--providers` do not know it.

Image `lab/surround-player:latest`: Debian with PipeWire and the player in a venv of its own. The
card is a PipeWire null sink with the positions `FL FR FC LFE RL RR` (`sound-card.conf`), which the
player opens through ALSA's `pipewire` device. The entrypoint `on-sound-card <fifo> <player
command>` starts the card, records what it plays with `pw-record` into the FIFO as 48 kHz 16-bit
PCM in six channels, and then runs the player command. It knows nothing of the player, so another
player for this card only needs its own command. The pacer runs with `--channels 6`
(`FIFO_CHANNELS` in `labctl/runs.py`) and `Capture.load(..., channel=n)` reads one output:

| Channel | 0 | 1 | 2 | 3 | 4 | 5 |
|---|---|---|---|---|---|---|
| Output of the card | front left | front right | center | LFE | rear left | rear right |

The surround pair of 5.1, `side_left` and `side_right` in the server and in `channel_freqs_hz`,
plays on the card's rear outputs.

Command: `sendspin daemon --url ws://ma:8927/sendspin --name lab-surround-1 --audio-device pipewire
--hardware-volume false --log-level DEBUG`. The provider is the builtin `sendspin`, nothing to set
up. The player asks the device how many channels it takes, and ALSA's `pipewire` device takes more
than the card has, so the server offers 7.1 next to 5.1. It starts in stereo; a check picks the
layout with the `output_channels` setting (`Output channels` in the player's settings).

At the start of a stream the player is about 43 ms off its play-at time. It repeats up to 96 samples
a second until it is in time, about 26 s later, and logs its distance as `Sync error`. Meanwhile a
tone reads up to 1.3 dB low, and the tones of `a6t1` that belong to other outputs read up to
-37.2 dBFS beside it. `surround_card_plays` measures right after the start, so it has limits of its
own: the output's tone within 2 dB, and no other tone above -30 dBFS. A channel in the wrong place
is at -12 dBFS, and of the channels the server mixes into others the loudest is at -23.7 dBFS or
more, so both are found. A lone channel that leaks into another below -30 dBFS is not found on this
role; the check of the 5.1 set finds one from -60 dBFS.

# Bench devices

Real speakers on the bench, leased per run. The bench journeys in `scenarios/bench/test_bench.py`
run only with `lab run --providers <id>,<id>` or `--providers devices`, one run per protocol a
device speaks: the registry is `[devices]` in `config/lab.toml`, `lab hw init` sets the devices
up, and the run leases them and adds a macvlan network so MA reaches them on the LAN. Entry format
and the network setup are in the runbook's [Hardware](runbook.md#hardware) section. The journey
runs once per leased device; with none leased it is skipped.

The measurements below come from one bench. Any registered device works; the registry decides what
runs.

Measured on the bench 2026-10-28 (dev at `8192482d`, run `20261028-095230-0310`), all five devices
in one run with `--providers devices`, the nightly shape: play and stop, bench journeys and state
checks, wall clock 1110 s. Play to `playing` and stop to `idle` from `test_play_stop.py`, the
journey from `test_bench.py`, the state checks from `test_state.py` (long pause is about 70 s on
every device, the rest 2 to 14 s each; the Sonos group 3 s; the restart 19.5 s with every device
back 11 to 16 s after the restart command):

| Device | play -> playing | stop -> idle | journey | state checks |
|---|---|---|---|---|
| HomePod mini | 2.0 s | 0.01 s | 97 s | 120 s |
| Nest Mini | 2.1 s | 0.03 s | 105 s | 117 s |
| Sonos Play:1 (first) | 0.35 s | 0.25 s | 91 s | 111 s |
| Sonos Play:1 (second) | 0.2 s | 0.25 s | 91 s | 108 s |
| WiiM Ultra | 0.06 s | 0.01 s | failed `position_not_past_end` (#6839, see below) | 107 s |

The WiiM failure in that run came from a source copy that predates the `bench_stop_position` fix
of 2026-10-28 (positions counted only for the tested item); with the fix the journey passes.

The WiiM Ultra (firmware Linkplay.5.2.829661) reported an elapsed time of 59.8 s after the 10 s
`a3t1` ended, which is the length of the `a1t4` track the seek check played just before: the
same stale-position shape as #6839.

Real devices bootstrap at volume 2, quiet for the people in the room; `bench_heard` turns a
device up to 5 while it listens. The server takes a device's own level when it connects to it, so bootstrap
sets the level again until the server has reported nothing else for 5 s, and fails the run when
that takes over 30 s. Not 1: a HomePod at 1 reports 10 at every session start and resume, and the
server follows it on a resume.

Real devices have no capture of what the server sends them, so the checks in
`scenarios/checks/bench.py` assert queue state, `elapsed_time` and position; only `bench_heard`
listens to what the bench records of a device. Margins are wider than on the virtual players: 20 s to start
and 20 s past each track's length to advance or end.

Every device runs the same journey: album, pause and resume, seek, stop at end position, next
skips one. The lowest-named device that keeps a group on the run's protocol and can group with
another leased device also runs group skip with it: a device whose own protocol is the run's, or
one without an own protocol in an AirPlay run, since AirPlay groups by itself. The checks are
provider agnostic; the issues they came from (#6839 on WiiM, server#7147 on Cast, server#6611 on
Sonos, #6672 on AirPlay 2) are tagged on the steps.

What each check asserts:

- `bench_album`: the 10 s album `a3t1 a3t2 a3t3` starts, reaches index 1 and 2, leaves playing
  with `elapsed_time` within the last track, and reports the `a3t2` title at index 1.
- `bench_pause_resume`: `a1t4` paused after 5 s leaves `playing`, is still not playing 15 s
  later, and 2 s after resume reports an elapsed time 1 s before to 6 s after the paused one.
- `bench_seek`: a seek to 40 s in `a1t4` reports 39 to 48 s within 8 s, and the track ends 12 to
  35 s after the seek (no restart from 0, no early end).
- `bench_stop_position`: `a3t1` played to its end never reports an elapsed time or resume
  position over 1 s past its length, and a replay reports under 5 s elapsed 2 s after it plays.
- `bench_next_skips_one`: next 3 s into the album reaches index 1 and not index 2 within 5 s.
- `bench_group_skip`: with the second device grouped, next reaches index 1, both players report
  playing and the member stays synced to the leader. In a run pinned to a protocol, the member
  then reports its output of that protocol as its active output (`member_active_output_protocol`;
  none for a member that follows its leader natively). A member without such an output is not
  checked and records why (`member_output_skipped`).

`scenarios/bench/test_state.py` runs the state checks below, one test per check, on every leased
device; the group check only on Sonos and the restart check once. They carry the same `bench`
marker, so they run in the nightly routine's device run and in per-PR device runs.
Devices bootstrap at volume 2 and the volume checks stay at 3 or below, then set 2 again.

- `bench_volume_reported`: with `a1t4` playing, volume 3 is reported within 10 s, then volume 2.
  A device without `VOLUME_SET` skips the test (`<device> has no VOLUME_SET`).
- `bench_mute`: with `a1t4` playing at volume 3, mute is reported within 10 s and unmute reports
  unmuted at volume 3. A device without `VOLUME_SET` or `VOLUME_MUTE` skips the test.
- `bench_volume_kept`: volume 3 is still reported 1 s after the album reports playing and 1 s
  after each of pause, resume and next, recorded as `volume_after_<command>`. Same
  `VOLUME_SET` skip.
- `bench_long_pause`: `a1t4` paused after 5 s leaves `playing`; the queue is `idle` within 40 s
  (`idle_after_s`: at once for a stop-style pause, the player queue controller's 30 s limit for a
  held one), still `idle` 60 s after the pause, and resume plays on from the paused position
  within the `bench_pause_resume` window.
- `bench_stop_then_play`: stop 5 s into `a1t4` reports the queue `idle` within 10 s
  (`stopped_s`), and a new play reports under 5 s elapsed 2 s after it plays.
- `bench_radio_starts`: the lab radio's ICY stream plays within 15 s (`radio_playing_s`) and the
  queue still reports playing 10 s later.
- `bench_group_state` (`test_sonos_group`, the first leased Sonos as leader, skipped with one): both Sonos report playing within 15 s of
  `a1t4` starting, next reaches index 1 with both playing and the member still synced, and
  ungroup leaves the member idle and unsynced while the leader plays on.
- `flow_album_ends_once` and `flow_rate_switch_ends_once` (`scenarios/bench/test_flow.py`, checks
  in `scenarios/checks/streams.py`, also deep tests on the queue roles): with flow mode on, the
  10 s album, and the `a5t1 a5t2 a5t3 a5t4` queue whose first two tracks are 44.1 kHz and last two
  48 kHz (the rate change starts a new flow stream), make each index current once and in order
  (`current_indexes`), leave playing on the last index within the audio plus 30 s, and do not play
  again for 10 s after. A player that does not stream the queue in flow mode skips both.
- `bench_restart_rediscovers` (`test_restart_rediscovers`, once per run, needs the docker socket of
  the run): after a server restart every leased device is available within 90 s of the server
  answering again, with all its providers linked, recorded per device as `rediscovered_s_<id>`
  counted from the restart command, and the first device with audio over the run's protocol plays
  `a1t4`.
- `bench_output_protocol` (`test_output_protocol` in `test_play_stop.py`, on every leased device):
  with `a1t4` playing, the player reports the output of the run's protocol as its active output
  within 10 s (`native` for the device's native protocol), recorded as `active_output_protocol`.
- `bench_heard` (`test_heard` in `test_play_stop.py`, on every leased device the run records, by
  its own `capture` or else by its `input`; see Listening in the runbook): unmuted at volume 5,
  with `a2t4` queued twice so the queue still plays through the silence check when it ignores the
  stop, the recording hears `a2t4` (1324 Hz) within 20 s of the play (`heard_s`): 6 windows of
  4096 samples in a row (0.51 s) whose level at the tone stands 15 dB above the median of the
  spectrum within 250 Hz of it, longer than a sound of the room stands out there (see Listening in
  the runbook). Over the 3 s after, the tone stands at least 15 dB out in the median (`heard_db`,
  `prominence_db`). After the stop, still at volume 5, it is not heard so later than 5 s on, over
  7 s (`silent_s`, the last window of the last such row); then the volume goes back to 2. On a home
  theater set, the captures of its members that the run records, its TV's HDMI, hear nothing of
  the tone from the play until 3 s after it was first heard: no single window stands 15 dB out
  (`prominence_db_<name>`, the loudest), as a digital capture hears no room. A device the
  run does not record skips the test; a recording that is missing, stopped or wrote nothing for 2 s
  fails it (`no recording <name>`).
- `source_released` (`scenarios/checks/sources.py`; `test_source_released` in `test_sources.py`,
  devices in a run over `chromecast` or `sonos`, needs the docker socket of the run): with the live
  source quality of the run's protocol at `lossless_compressed` (FLAC; the default, uncompressed,
  goes out as a WAV stream), selecting `source-1` makes the player report playing and the source
  log `streaming started` within 20 s. A stop leaves playing within 10 s and the source logs
  `streaming stopped` within 5 s (`source_released_s`,
  server#8677: a live HLS stream has no connection that the stop ends). Selecting it again 10 s
  after the stop plays and streams within 20 s and still plays 5 s later, without a
  `streaming stopped`. The setting is put back at the end. Against `dev` (2026-12-12 and 13) the
  source played 5.3 to 9.4 s after the select on a Chromecast Audio, a Nest Hub, a Music Frame and
  a WiiM Pro over Cast, was released 0.06 to 0.25 s after the stop and played again 3.5 s after the
  second select, in a test of 24 to 28 s (runs 20261212-201619-f081, 20261213-000702-c659 and
  20261213-005351-718e). On two Sonos speakers it played after 0.3 s, was released 2.0 s after the
  stop, which came 0.3 s into playback, and played again after 0.3 s, in 16 s
  (run 20261213-010239-6af5). The `streams` gate runs it on `cast-1` as well: the source played
  0.26 s after the select, was released 0.02 s after the stop and played again 0.27 s after the
  second select, in 16 s (run 20261213-034547-4bfb).
- `pair_is_one_player` (`scenarios/bench/test_apple.py`, on a device with two or more `deviceids`
  and no `members`, a stereo pair): within 30 s the device's player is the only player with the
  AirPlay protocol (`ap<device id>`) of one of its HomePods, recorded as `players_found`, and it is
  `multi_channel` with layout `stereo`.
- `set_is_one_player` (`test_apple.py`, on a home theater set): the same over the set's
  `deviceids`, those of its members, and the set's player has the TV's protocol; the stereo layout
  only for a set with a HomePod pair.
- `standby_wake` (`test_apple.py`, on a device whose player the server reports as an Apple TV: the
  Apple TV alone and the set): the player has `POWER`; switched on first when it is not, a power
  off reports `powered` false within 10 s (`power_off_s`), and `a2t4`, queued twice, then wakes it:
  the queue plays within 20 s (`wake_start_s`) and the player reports powered and playing within
  10 s. It waits 10 s after each power change, as tvOS ignores a power command for a few seconds
  after the last one, and switches the player back as it found it (`powered_before`). Where the
  run records what hears the device, the Apple TV's HDMI capture or the set's `input`, the player
  goes to volume 5 before the power off and the wake has to be heard as `bench_heard` hears a
  tone, within 20 s of the play (`heard_after_wake`), with the set's TV capture silent; the volume
  goes back to 2 after.
- `homepods_only` (`test_apple.py`, on a set): with the player option `homepods_only` ("Play on
  HomePods only") on, `POWER` goes within 10 s and `a2t4`, queued twice, plays; switched off while
  it plays, `POWER` is back within 10 s and the queue does not leave playing for 10 s. The option
  goes off at the end. Where the run records the set's `input`, the set plays at volume 5 and the
  HomePods have to be heard there as `bench_heard` hears a tone, with nothing on the TV's capture
  (`heard_on_homepods`), before the option goes off; the volume goes back to 2 after.
- `speaker_power_loss` (`test_speaker_power_loss` in `test_apple.py`, marked `on_demand`, so only
  in `lab run --on-demand`; on a stereo pair on two or more sockets whose first feeds no other
  device of the run, and on a set with such a pair):
  5 s into `a1t4`, queued twice so the queue still plays when the stop is due, labd switches the
  pair's first socket, the one of the HomePod at its `probe`, off and on again (`socket_cut`,
  `power_off_s`); the queue leaves playing within 60 s of the cut (`stopped_s`). Once `boot_s` has
  passed after the socket went on, the device's player, found by its registry name, is available
  within 180 s (`available_s`, counted from the socket going on; `player_id_changed`) and `a2t4`,
  queued twice, plays within 20 s (`replay_start_s`). Where the run records what hears the pair or
  the set, it first checks that recording, so a missing one costs no power cut, and plays the
  replay at volume 5, which has to be heard as `bench_heard` hears a tone (`heard_again`); the
  volume goes back to 2 after. The test may take 600 s.

The Apple setup checks against `dev` (2026-12-15): the pair and the set were one player at the
first look (runs 20261215-100354-5c52 and 20261215-095120-8585). The power off was reported after
0.3 s, and the queue played 3.3 s after the play on the Apple TV alone and 8.8 s after it on the
set, in a test of 40 and 25 s (runs 20261215-101253-1756 and 20261215-095120-8585);
`homepods_only` took 19 s. Without the wait, a play 0.3 s after the power off played only after
28 s, as tvOS ignored the server's first wake (run 20261215-091410-3a17).

The power loss against `dev` (2026-12-15, runs 20261215-121105-6135 on the pair and
20261215-121544-c7d2 on the set): labd had the socket off for 8.1 s. The pair's queue left playing
22.9 s after the cut: the server lost the HomePods' control keepalive after 12 s, restarted the
queue once and gave up when HomePod 1 did not connect within 10 s. The set's queue left playing
after 12.8 s, without a restart. Both players stayed available with their id, and played again
4.0 s (pair) and 3.9 s (set) after the play at the end of the boot time; each test took 117 s.
Uncoupled, HomePod 1 answered its probe 35 s after its socket went on. Cut while the set was
coupled, it came back on another address, which its probe does not cover, and went back to its own
when the set was uncoupled.

The listening check against `dev` (2026-12-17) on a Behringer UMC1820: an ECM8000 measurement
microphone on input 1 (+48 V, gain at about 12 o'clock) and five line inputs, each one channel of a
device's line out at minimum gain (the right one of the AUX-2, the left one of the others),
recorded through `plughw` as one 10-channel stream. The
microphone's noise in the bench room is acoustic: rumble around 10 Hz at -67 dBFS and -88 dBFS
between 500 Hz and 2 kHz, some 34 dB above the interface's own floor, so more gain would raise the
tone and the noise around it alike. A Bookshelf played the tone 33 dB out at volume 5, 50 dB at 10
and 59 dB at 20, its level then still at -63 dBFS. Played at volume 5 (runs 20261217-000307-bfaa to
20261217-001534-0238), `a2t4` was:

| Device | Over | Recorded by | Heard after | Level | Prominence | Silent after the stop |
|---|---|---|---|---|---|---|
| Apple TV | airplay | HDMI capture | 2.41 s | -40.5 dBFS | 91.1 dB | 0.57 s |
| AUX-2 | sendspin | line:4 | 0.69 s | -47.4 dBFS | 54.0 dB | 0.21 s |
| Voice PE | sendspin | line:5 | 0.63 s | -56.7 dBFS | 45.4 dB | 0.22 s |
| Chromecast Audio | chromecast | line:3 | 3.50 s | -64.0 dBFS | 31.0 dB | 0.00 s |
| WiiM Pro | airplay | line:2 | 2.50 s | -70.9 dBFS | 44.8 dB | 0.06 s |
| WiiM Pro | chromecast | line:2 | 7.97 s | -70.9 dBFS | 45.0 dB | 0.02 s |
| WiiM Pro | dlna | line:2 | 2.30 s | -70.9 dBFS | 43.3 dB | 0.21 s |
| WiiM Pro | squeezelite | line:2 | 1.74 s | -70.9 dBFS | 46.8 dB | 0.29 s |
| WiiM Pro | wiim | line:2 | 1.85 s | -70.9 dBFS | 43.3 dB | 0.23 s |
| Sonos Port | sonos | line:1 | 0.39 s | -87.7 dBFS | 42.8 dB | 0.00 s |
| SYMFONISK Bookshelf | sonos | mic:1 | 0.51 s | -79.6 dBFS | 31.2 dB | 0.04 s |
| Nest Hub | chromecast | mic:1 | 3.73 s | -79.0 dBFS | 32.2 dB | 0.05 s |
| HomePods (pair) | airplay | mic:1 | 3.43 s | -69.3 dBFS | 41.3 dB | 0.64 s |
| Music Frame | airplay | mic:1 | 3.17 s | -79.2 dBFS | 31.3 dB | 0.10 s |
| Music Frame | chromecast | mic:1 | 2.58 s | -67.3 dBFS | 43.0 dB | 0.05 s |
| Edifier MS50A | dlna | mic:1 | 1.45 s | -61.5 dBFS | 49.5 dB | 0.29 s |
| Edifier MS50A | airplay | mic:1 | 2.32 s | -20.8 dBFS | 73.9 dB | 0.45 s |

Every channel heard only its own device. The Edifier over AirPlay played some 60 dB louder than the
other speakers at the same volume and 41 dB louder than itself over DLNA, while its own volume read
2 before and after. An AirPlay session that starts without a volume makes the MS50A restore the
level it had when it last left AirPlay, and after a power cut that level is 100. Music Assistant
sent it no start volume until server#9072 (2026-12-17), so this row was measured before that fix.
Over `wiim` it plays no audio, so that run skips the test. With the temporary USB microphone
(2026-12-15) the Chromecast Audio was not heard at all, as its output then reached no speaker.

To add a family: add a test with `@pytest.mark.devices("<provider>")` (a provider domain of the
registry, matched against the run's protocol) to `scenarios/bench/test_bench.py` that takes
`device` and `ctx` and passes the `bench_*` checks that fit the device to `_journey`.
