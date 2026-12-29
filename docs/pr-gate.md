# PR gate

Which lab runs a server diff needs, and what they check. Agents read this before marking a server
PR ready.

Paths are relative to `server/music_assistant/`. Rows are matched top to bottom, the first match
wins. A path that matches no row runs `core` only. A row with areas and a `--providers` entry is
two runs, for example `lab run --ref pr/<n> --areas streams` and
`lab run --ref pr/<n> --providers squeezelite`: next to `--areas`, `--providers` narrows the areas
to those players, so the areas' other roles would go untested.

A device run tests a player provider on every registered device that speaks it, in one run of its
own: `lab run --ref pr/<n> --providers devices:<domain>` pins each of those devices to that
protocol and checks it plays over it, and two of them that can group also run the group check.
`--providers` takes `devices:<domain>`, not the bare domain: `airplay` there is the virtual player.
A lab without a device that speaks the provider has no device run for it
(`no device speaks '<domain>'`).

The `frontend` area is opt-in: no row below maps to it, and `--all` leaves it out, until it has run
green about 20 times. Run it for a frontend PR, `lab run --ref dev --frontend pr/<n> --areas
frontend`, and next to the rows' runs for a server PR that changes what the UI shows or sends,
`lab run --ref pr/<n> --areas frontend`, which tests the frontend the PR's server pins.

The `multi_channel` area is opt-in too until it has proven steady: `--all` leaves it out. The rows
below do map to it.

The `receivers` area is opt-in in the same way, and the rows below map to it. It is also the run to
do on `dev` after the nightly image pin moved: `shairport-sync` and `go-librespot` come from that
image, not from the ref, so a PR that only changes their versions in `Dockerfile.base` is not tested
by a run on that PR (see [Maintenance](runbook.md#maintenance)).

The live source device run is a short one on one device that speaks `chromecast`:
`lab run --ref pr/<n> --providers <device>:chromecast -k source_released`. It checks that a stop
releases a live source that goes out as live HLS, and that selecting it again plays
(`source_released`). The `streams` area runs the same check on the virtual Cast receiver `cast-1`;
a real Cast or Sonos speaker stays the reference for that route.

## Path to area

| Path | Area |
|---|---|
| `controllers/players/announcements.py`, `controllers/players/audio_sources.py` | `players`, `streams` |
| `controllers/player_queues/stream_feeder.py` | `queue`, `streams` |
| `helpers/audio.py` | `streams`, `queue`, `players` |
| `helpers/ffmpeg.py` | `streams`, `players`, `multi_channel` |
| `helpers/dsp.py`, `controllers/config/dsp.py` | `streams`, `players` |
| `helpers/playlists.py` | `library`, `streams` |
| `controllers/storage/**` | `library` |
| `helpers/hls.py` | `music:bbc_sounds`, `music:nicovideo` (no lab area) |
| `providers/sync_group/**`, `providers/universal_group/**` | `players` |
| `controllers/config/players.py` | `players`, `multi_channel` |
| `providers/squeezelite/sendspin_bridge.py`, `providers/squeezelite/bridge_*.py` | `--providers squeezelite`, `bridge`, `players`, plus the device run |
| `providers/snapcast/ma_stream.py` | `--providers snapcast`, `streams`, plus the device run |
| `providers/sendspin/playback.py`, `providers/sendspin/sources.py` | `--providers sendspin`, `streams`, `multi_channel`, plus the device run |
| `providers/airplay/stream.py` | `--providers airplay`, plus the device run |
| `controllers/config/queues.py`, `controllers/player_queues/**` | `queue` |
| `controllers/players/playback.py` | `players`, `streams`, plus the live source device run |
| `controllers/streams/controller.py`, `controllers/streams/live_sources.py`, `controllers/streams/live_hls_stream.py`, `controllers/streams/hls_stream.py`, `controllers/streams/kept_streams.py`, `controllers/streams/delivery.py` | `streams`, plus the live source device run |
| `controllers/streams/audio.py` | `streams`, `multi_channel` |
| `controllers/streams/**`, `helpers/mp3.py`, `helpers/buffered_generator.py`, `helpers/named_pipe.py`, `providers/smart_fades/**`, `providers/loudness_analysis/**` | `streams` |
| `controllers/players/multi_channel.py` | `players`, `multi_channel` |
| `controllers/players/**`, `helpers/player.py`, `helpers/virtual_player.py`, `helpers/wake_on_lan.py` | `players` |
| `helpers/tags.py`, `helpers/lyrics.py`, `providers/filesystem_local/**` | `library`, `tags` |
| `controllers/music/**`, `controllers/metadata/**`, `controllers/config/filesystem_consolidation.py`, `helpers/mount.py`, `helpers/images.py`, `helpers/compare.py`, `helpers/external_ids.py`, `helpers/track_filter.py`, `helpers/podcast_parsers.py`, `providers/filesystem_cloud/**`, `providers/filesystem_google_drive/**`, `providers/filesystem_onedrive/**`, `providers/filesystem_yandex_disk/**`, `providers/builtin/**`, `providers/music247e/**`, `providers/sonic_analysis/**`, `providers/acoustid_lookup/**`, `providers/<name>/**` of type `metadata` or `audio_analysis` | `library` |
| `providers/sendspin/**` | `--providers sendspin`, `multi_channel`, plus the device run |
| `providers/airplay/**` | `--providers airplay`, plus the device run |
| `providers/dlna/**` | `--providers dlna`, plus the device run |
| `providers/squeezelite/**` | `--providers squeezelite`, plus the device run |
| `providers/snapcast/**` | `--providers snapcast`, plus the device run |
| `providers/mpd/**` | `--providers mpd`, plus the device run |
| `providers/chromecast/**` | `--providers chromecast`, plus the device run |
| `providers/<name>/**` of type `player` | the device run; without a registered device of it, no lab coverage: write that in the PR |
| `providers/jellyfin/**` | `--providers jellyfin`: the provider against a Jellyfin server of the run's own |
| `providers/plex/**` | `--providers plex`: the provider against a Plex server of the run's own, with a music and an audiobook library |
| `providers/<name>/**` of type `music` | music run on the matching frozen set: `lab run --ref pr/<n> --providers <domain>` with `spotify`, `apple_music`, `tidal`, `ytmusic`, `qobuz` or `deezer`. Other music providers have no lab coverage. |
| `providers/airplay_receiver/**` | `receivers` |
| `providers/spotify_connect/go_librespot/**` | `receivers`: the daemon starts, without an account; no login and no playback |
| `providers/<name>/**` of type `plugin` | no lab area |
| `models/**` | every area and player journey: `lab run --ref pr/<n> --all` |
| `mass.py`, `__main__.py`, `constants.py`, `controllers/webserver/**`, `controllers/config/core.py`, `controllers/config/migrations.py`, `controllers/config/providers.py`, `controllers/cache/**`, `controllers/tasks/**`, `controllers/discovery/**`, `controllers/dashboard/**`, `helpers/webserver.py`, `helpers/database.py`, `helpers/config_entries.py`, `helpers/aiohttp_client.py`, `helpers/logging.py`, `helpers/security.py`, `helpers/jwt_auth.py`, `helpers/oauth.py`, `helpers/pkce.py`, `helpers/ssl.py`, `helpers/webrtc_certificate.py`, `helpers/app_vars.py`, `helpers/redirect_validation.py`, `helpers/guest_access.py` | `core` |
| anything else | `core` |

## Commands

```
lab run --ref pr/<n> --areas <a>[,<b>]     # core is always added; roles come from the areas
lab run --ref pr/<n> --providers <player domain>   # core plus that provider's journey
lab run --ref pr/<n> --providers <music domain>    # music run on its frozen account set
lab run --ref pr/<n> --providers jellyfin  # media run on a Jellyfin server of its own
lab run --ref pr/<n> --providers plex      # media run on a Plex server of its own
lab run --ref pr/<n> --all                 # every area and journey on every player kind, not the opt-in ones
lab run --ref dev --frontend pr/<n> --areas frontend   # a frontend PR in a browser, opt-in
lab summary <run id>                       # failures per area with checkpoint and issues
lab runs --ref pr/<n>                      # the PR's runs: purpose, exit code, rerun
lab run --ref dev --deep                   # daily deep run, not a PR check
lab run --ref dev --deep --providers slim,slim -k test_member_rejoins   # one deep test, no account sets
lab run --ref pr/<n> --providers devices:<player domain>   # bench checks on every device that speaks it, pinned to it
lab run --ref pr/<n> --providers devices   # every device over every protocol it speaks, one run per protocol
```

A gate (`--areas`, `--all`, or player providers alone) that fails is rerun once in a fresh
project. It is red only when a test fails twice, and exits 0 when green. A step listed in
`scenarios/known_red.toml` that fails its assertion is reported as a known red: it runs once, is
not rerun and does not make the gate red, and the test goes on with its remaining checks. A listed
step that passes prints a notice to remove it.

Examples:

- `controllers/player_queues/controller.py` changed: `lab run --ref pr/<n> --areas queue`
- `controllers/players/announcements.py` changed: `lab run --ref pr/<n> --areas players,streams`
- `providers/wiim/player.py` changed: `lab run --ref pr/<n> --providers devices:wiim`; when no
  device speaks `wiim`, the PR says the lab has no coverage for it
- `providers/sendspin/multi_channel.py` changed: `lab run --ref pr/<n> --providers sendspin`,
  `lab run --ref pr/<n> --areas multi_channel` and the device run
- `controllers/streams/live_hls_stream.py` changed: `lab run --ref pr/<n> --areas streams` and
  `lab run --ref pr/<n> --providers <device>:chromecast -k source_released` with one device that
  speaks `chromecast`

## What each area checks

The checks are provider agnostic on purpose: a player that behaves differently is fixed in its
provider, never in a check. They assert behaviour, not labels: a pause leaves `playing`, goes
silent and resumes near where it paused, whether the player pauses in place or stops and restarts.
Every run stores Autoplay off, so a queue ends after the last item a check put in it.

- `core`: `boot_clean` (providers loaded, roles registered, no error at boot) and `album_plays_through` on `slim-1`.
- `queue`: `album_plays_through`, `resume_advances`, `now_playing_follows` on airplay, dlna, slim, snap and sendspin.
- `streams`: `flow_continuous`, `flow_next_skips_one`, `crossfade_overlap`, `seek_resumes`, `elapsed_tracks_pause`, `stop_after_end_position`, `short_file_plays` on slim and sendspin; `flow_crossfade_overlap`, `radio_start_latency`, `radio_icy_plays`, `radio_hls_plays`, `radio_403_rejected` and `source_plays` (with the Sendspin audio source `source-1`) on slim only; `source_released` (`source-1` as live HLS) on `cast-1`. Sendspin plays every queue as one flow stream, so its `crossfade_overlap` already is the flow crossfade.
- `players`: group, announce, volume and pause checks on `slim-1` and `slim-2`.
- `bridge`: `bridge_output_listed`, `mixed_group_plays_in_sync`, `bridge_member_joins_and_leaves`, `mixed_group_stops_and_ends` on `slim-1` grouped with `sendspin-1`, and `squeezelite_group_plays_over_sendspin` on `slim-1` with `slim-2`.
- `multi_channel` (opt-in): `multi_channel_set_plays` combines `sendspin-1` (front left and right), `sendspin-2` (center and subwoofer) and `sendspin-3` (surround pair) into a 5.1 player. A 5.1 file with a tone per channel plays each tone at its level (the LFE 4 dB louder, as the server plays it on a subwoofer) on its own output of its own speaker and no other tone there; stereo music plays on the front pair only; with the set removed the speakers are players again and each plays a track of its own. `multi_channel_set_as_loud` groups a 5.1 and then a 4.0 set of those speakers with the stereo speaker `sendspin-4` and plays the 5.1 file with volume normalization on: the front left and right tones are as loud on the set as on the stereo speaker, within 0.1 dB. For that check only, tracks are normalized and the Sendspin provider does not allow legacy clients, as with them such a group plays one stereo stream on every player. `multi_channel_set_as_loud_alone` compares the same levels with the provider as shipped, where a queue plays as one continuous stream: the stereo speaker and each set play the file by themselves, one after the other, and the surround speaker must be heard. `surround_card_plays` sets `surround-1`, one player on a virtual 5.1 sound card, to 5.1 in its settings: the same file plays each tone at its level (the LFE as loud as the others) on its own output of the card and no other tone above -30 dBFS there (see [players.md](players.md#surround)), and stereo music plays on the front pair only.
- `receivers` (opt-in): `airplay_receiver_plays` adds the AirPlay Receiver plugin with the role connected, finds the receiver over mDNS and plays a tone to it with `cliairplay`, the server's own AirPlay sender, from inside the server's container. The tone is heard on the role, goes silent when the sender stops, and the player stops once the receiver ends the session. On `sendspin-1`, which plays a live source at its play times, and `slim-1`, which plays it as it arrives. `go_librespot_starts` adds Spotify Connect on the go-librespot engine: the daemon is announced over mDNS, answers `getInfo` and still does on the same port 10 s later. It needs internet but no Spotify account. The versions of both binaries are recorded as the properties `shairport_sync` and `go_librespot`. Not covered: "Receive AirPlay 2", a sender from Apple, pause, volume and metadata from the sender, and a Spotify login or playback.
- `library`: `scan_matches_manifest`, `rows_survive_restart`.
- `tags`: `files_read_as_tagged`, without a player: a Local files source of its own reads files the check generates with the tag shapes users have (formats, ID3 versions, multi-value tags, Unicode, CUE sheets, untagged files and support cases), one step per case in `scenarios/checks/tag_set.py`, then follows a retag and a delete. On a stable ref the cases whose fix is newer than that release fail.
- `frontend` (opt-in): `test_ui_smoke` in a headless Chromium on the frontend the run's server serves: logged in as `lab` without a login form, a secure context, every player of the run listed on Discover (the audio source is none), the player bar's selector switches to the other player and the bar follows, and no uncaught page error. Then the group flows: unticking the selected leader in the player bar's group panel moves the selection to a member at once and takes the leader out of its group, in a stopped group (frontend#3663) and in a playing group of two and of three, where no dialog asks first and the selection ends on the member the server gave the queue, which plays it on (frontend#3666); the playing flows report how long the move or join offer flashed, and never fail on it. On `slim-1` and `sendspin-1` to `sendspin-3`. A failed test keeps its trace, screenshot, video and console log, see [Frontend area](runbook.md#frontend-area).
- `--providers <domain>`: album, resume, next drops the previous track, volume when the player advertises it, and announce on that provider's one role (`gate/test_player_kind.py`, marker `provider_<domain>`, area `<domain>` in `lab summary`); DLNA runs it on two, `dlna-1` and [`cling-1`](players.md#cling), renderers on different UPnP libraries; AirPlay adds `stop_sends_teardown` (the receiver logs a TEARDOWN within 5 s of stop and ends the session), Cast adds `seek_resumes`.
- `--providers jellyfin`: `library_syncs`, `ids_match`, `browses` and `track_plays` against a Jellyfin server the run starts, see [Media servers](runbook.md#media-servers).
- `--providers plex`: the same checks against a Plex server, plus `audiobook_syncs`: one audiobook with its author and chapters.

Every check records the support issue ids it covers as JUnit properties. `lab summary` prints them for
failed tests.
