# Runbook

## What the lab is

The lab runs a Music Assistant ref against a fresh server and virtual players (Sendspin, AirPlay, DLNA, Squeezelite, Snapcast, MPD) on a private Docker network, captures the audio each player received, and returns pytest's exit code, JUnit XML, the server log and the captures. It lives on a dedicated VM on an isolated network segment, so no lab player can reach a real speaker in the house. A run without a music provider gets a fresh data dir seeded from `golden/tier1` (the tone library); a music run mounts the account set's golden. A small broker on the VM hands out leases so several agents can run at once.

`lab` is `bin/lab` on your machine: it rsyncs the repo to `/srv/lab/src` on the VM and runs `labctl` there over ssh. Put it on your PATH. Set `LAB_SSH_HOST` (default `lab`) or `LAB_SRC` (default `/srv/lab/src`) to point it elsewhere.

```
lab run --ref dev                                             # smoke test, every player kind once
lab run --ref pr/7244 --providers sendspin,snapcast           # one PR, core plus two player journeys
lab run --ref pr/7244 --areas queue,streams                   # PR gate: core plus two areas, one rerun of failures
lab run --ref pr/7244 --providers airplay                     # PR gate: core plus the AirPlay journey
lab run --ref pr/7244 --all                                   # PR gate: every area and journey
lab run --ref dev --providers spotify                         # music run on the Spotify account set
lab run --ref dev --deep                                      # daily deep run: virtual players, then every account set
lab run --ref dev --providers sonos-1 -k play_stop            # real device on the bench, see Hardware
lab run --ref dev --frontend pr/3663 --keep                   # the server serves a frontend ref, see Frontend refs
lab run --ref dev --frontend pr/3663 --areas frontend         # browser tests of that frontend, opt-in, see Frontend area
lab runs                                                      # recent runs: purpose, exit code, rerun
lab summary <run id>                                          # failures per area, checkpoint, rerun outcome
lab status                                                    # leases and queue
lab reload                                                    # labd rereads account sets, devices and [bench]
lab logs <run id>                                             # server log of a run
lab release <run id>                                          # tear down a run kept with --keep, end its hold
lab accounts init spotify-a                                   # see Account sets
lab accounts reopen spotify-a                                 # redo a login on an existing set
```

## Network and VM

The network (an isolated VLAN with a drop rule towards the home LAN, an SSID on it, a trunk to
the hypervisor; UniFi and Proxmox as worked examples), the VM, its bootstrap, the config file, images, mirror, tone library and the account
sets are built step by step in [`SETUP.md`](../SETUP.md) at the repo root, together with the
isolation checks to rerun after any network change and the layout of `/srv/lab`. Rebuilding the
VM is the same procedure from step 3 on.

## Running tests

```
lab run --ref <ref> [--providers <list>] [--areas <areas> | --all | --deep] [-k <expr>] [--keep] [--on-demand] [--frontend <ref>]
```

- `--ref` is required.
- `--providers` is a comma-separated list. Each entry is one of:
  - a virtual player provider by its Music Assistant domain: `sendspin`, `airplay`, `dlna`, `squeezelite`, `snapcast`, `mpd` (`slim` and `snap` work too). Repeat one for more players of it: `squeezelite,squeezelite` gives `slim-1` and `slim-2`. Each role shows up in Music Assistant as `lab-<role>`. Without any, a run gets one of each.
  - a music provider by its domain: `spotify`, `apple_music`, `tidal`, `ytmusic`, `qobuz`, `deezer`. It resolves to the frozen account set of that provider (`spotify` is `spotify-a`) and fails when there is none or more than one; a set name such as `spotify-a` works as well.
  - a media server: `jellyfin` or `plex`, see [Media servers](#media-servers).
  - a bench device id from `[devices]` (`sonos-1`), or `devices` for every registered one, over every protocol the device speaks; `<id>:<domain>` (`wiim-1:airplay`) or `devices:<domain>` takes one protocol. See Hardware.
- `--areas` is a comma-separated list of gate areas (`AREA_ROLES` in `labctl/areas.py`: `core`, `queue`, `streams`, `players`, `bridge`, `library`, `tags`, and the opt-in `multi_channel`, `receivers` and `frontend`, see [Frontend area](#frontend-area)).
- `-k` is a pytest `-k` expression. It narrows whichever mode the other flags picked; the smoke test only runs when nothing is listed. The smoke run has the smoke test, parametrized over every role; music runs have `continuity`, `external_pause`, `last_track_ends_clean`, `long_track_starts_fast` and `provider_reload`, see Account sets.
- `--keep` leaves the run up instead of tearing it down and keeps its lease as a hold, see below.
- `--on-demand` adds the on-demand bench scenarios to the device runs. They do what a run must not do unasked, such as cutting a device's power, so other runs leave them out; pick them with `-k`. See Apple setups.
- `--frontend` is a frontend ref: `main`, a branch, a sha or `pr/<n>`. The server then serves a frontend built from it instead of the one the server ref pins, see [Frontend refs](#frontend-refs).

The flags pick what runs:

- `--areas <a>,<b>`: a gate with `-m "gate and (area_core or area_<a> ...)"`, `core` always included. The roles are the union of the areas' roles, or the listed player providers plus `slim-1` for `core`, so `core` never skips. Listed player providers also add their journeys, `or provider_<domain>`, since most areas run on fixed roles and would leave the listed players idle. A narrowed `players`, `bridge` or `frontend` gate still boots that area's roles: the `players` and `bridge` journeys run on `slim-1` with the others as partners, and the browser switches between the frontend area's two players.
- Player providers without `--areas`, `--all` or `--deep`: a gate over `core` and each provider's journey, `-m "gate and (area_core or provider_<domain> ...)"`, on the listed players plus `slim-1` for `core`. `dlna` also boots `cling-1`, a DLNA renderer on another UPnP library (`COMPANION_ROLES`), here and next to `--areas` and `--deep`.
- `--all`: a gate over everything but the opt-in areas, `-m "gate and not (area_frontend or area_multi_channel or area_receivers)"`: every other area and every journey, on those areas' roles plus one player of each kind.
- Music providers: one music run per account set (`-m music`), one after another, each under its own lease, on the first listed player provider or `sendspin-1`. No rerun.
- Media servers: one run per server (`-m media`) under its own lease, on the first listed player provider or `sendspin-1`, rerun once like a gate, see [Media servers](#media-servers).
- Devices: one bench run per protocol, see Hardware.
- `--deep`: the daily deep run: one run with `-m deep` on every deep role (`DEEP_ROLES`, two of slim and snap, four of sendspin, `surround-1` for 5.1 on one player, `cast-1` for the live source release, and `cling-1` for the queue checks on a second DLNA renderer) or the listed player providers, then one music run per frozen account set in name order, each on `sendspin-1` under its own lease. A music run that collects nothing (5) counts as 0.
- Nothing of the above: a smoke run, `-m smoke`, no rerun.

With a music provider in the list the players are only its stage: `--providers squeezelite,spotify` runs Spotify on `slim-1`, no squeezelite gate. `--areas`, `--all` and `--deep` exclude each other, `--deep` refuses `--keep`, `--deep` and `--all` take no music providers, media servers or devices, `--areas` takes no devices, devices go only with `sendspin` players, `--keep` with devices takes one protocol, and `--on-demand` needs devices. `--frontend` goes with every mode, and every run of the command serves the same build. Several runs exit with the worst exit code; each prints its own id.

Every run has a purpose, which the lease, `run.json` and `summary.json` carry and `lab status` and `lab runs` show: `gate <ref> <areas> [<domains>]`, `all <ref>`, `deep <ref>` and `deep <ref> <set>` for its music runs, `music <ref> <set>`, `media <ref> <server>`, `smoke <ref>` or `bench <ref> <ids>`, plus ` keep` with `--keep`. A gate's rerun has the same purpose.

Which areas a PR needs is in [pr-gate.md](pr-gate.md).

Ref forms are `dev`, `stable`, any branch name, a sha, or `pr/<n>` (fetched from `refs/pull/<n>/head`). The mirror is fetched on every run. The base image follows from the sha: a sha on `stable` but not on `dev`, or forked from `stable` more recently than from `dev`, runs on the stable image, anything else on the nightly digest in `lab.toml`. The ref's checkout is mounted read-only at `/src`, and the server container installs the ref's `requirements_all.txt` at start through a shared uv cache.

The CLI prints the run id and sha (and the frontend's ref, sha and version with `--frontend`), how long bootstrap took, and a closing line with the exit code, JUnit totals, duration and output directory. The exit code of `lab run` is pytest's: 0 passed, 1 test failures, 5 nothing collected. Each test fails when it overruns its layer's budget (`pytest.mark.timeout` in the directory's `pytestmark`, else 900 s from `pyproject.toml`), and the run goes on with the next test; the `ctx` fixture stops the test's player at teardown, since a test killed by its budget runs its own `finally` only after the client has closed. A tests container still running after 2 h is killed and `lab run` exits 124. If labd dropped the run's lease during the run (it expired or was released), `lab run` still writes `summary.json` and then fails with `lease <id> was lost during the run`.

Ctrl-C tears the run down (unless `--keep`) and then releases the lease.

Gate rerun. When a gate run exits 1 and wrote `junit.xml` (test failures, not 2 to 5, a failure before pytest or a pytest that died), `lab run` reruns the failed and errored tests once, by node id with the same marker, as a new run in a fresh compose project under the same lease and checkout. The command's exit code is the rerun's, so the gate is red only when a test fails twice. The first run's `summary.json` gets `rerun_run_id` and `reruns` (`[{"test": <node id>, "first": "fail", "second": "pass"|"fail"}]`); the rerun's `junit.xml`, captures and `ma.log` live in its own run dir. `--keep` skips the rerun and keeps the failed run up. A media server run is rerun the same way. Smoke, music, bench and `--deep` runs never rerun.

Flake ledger. Every gate rerun appends one line per rerun test to `/srv/lab/flakes.jsonl` (date, run id, ref, node id, role, check, first and second outcome, and `first_checkpoint` and `second_checkpoint`: the failed or else last checkpoint of each run, `-` when that run passed or recorded none). `lab flakes [--days n]` (default 30) prints the reruns per check in two sections, `flaky (failed, then passed on rerun)` and `steady red (failed twice)`, each most rerun first: `<check>  <k> of <n> reruns  roles <roles>`, where `n` counts all reruns of the check and the roles are those of the section. A check can show up in both. `lab flakes --list` prints the entries themselves, newest first: `<date>  <run id>  <ref>  <node id>  fail (<checkpoint>) -> pass (-)`. Lines written before the checkpoints were recorded show `-`.

```
lab runs [--ref <ref>] [--days <n>]
```

prints one line per run of the last `n` days (default 7), newest first, optionally of one ref: run id, ref, sha, purpose, `exit <code>` (`exit -` while running or when `summary.json` is missing, `exit boot-failed` when the run failed before pytest), duration, and `rerun <id>` for a gate that was rerun.

```
lab summary <run id> [<run id> ...]
```

prints per run either `run <id>: green (<n> tests, <s> s)`, or a header with ref, sha, exit code and duration, one `area <name>: <passed>/<total> passed` line per area (the `area` testcase property, `-` without one; skips left out of the total, known reds named apart) with a `FAIL` line per failed test (node id, the failed checkpoint or else the last one, issues), and the rerun outcome. Known red lines follow either form, see [Known reds](#known-reds). A run without an exit code failed before pytest.

A run leaves `/srv/lab/runs/<run id>/` (the id is a UTC timestamp plus a suffix):

```
summary.json      run_id, ref, sha, frontend (ref, sha and version with --frontend, else null), purpose, base image digest the build used (from its provenance), roles, areas, deep, media_server (domain, version and image digest, else null), duration_s, exit_code, junit totals; a rerun gate run adds rerun_run_id and reruns
junit.xml         pytest results
ma.log            server log, written at teardown
players.log       player and pacer container logs with timestamps, written at teardown; a snapclient or squeezelite that died or hung is diagnosed here
captures/         <role>.pcm, .stamps and .json per role: the audio received, per-write timestamps (a Sendspin role adds how many ns after its play-at time a chunk arrived), format
compose.yml       the rendered compose project, named lab-<run id>
run.json          ref, sha (gc keeps that worktree until the run is torn down, a kept run by `lab release`), frontend, purpose, areas, deep, devices, protocol and media_server; written first, before any slow step. Kept runs add the hold id
src/              copy of what the run mounts from the lab repo (labctl, scenarios, pyproject.toml, tone manifest, mpd and shairport configs)
data/             the server data dir (not in music runs, which use the account set's data dir), read-only at /data in the tests container
music-extra/      not in music runs: writable music folder, /music/extra in the server (the tone library is /music/tones) and /run/music-extra in the tests container
tones             not in music runs: link to the tone library of src/, mounted read-only at /music/tones in the server
media/            in a media server run: artists.json, albums.json and tracks.json, with Plex also audiobooks.json and chapters.json: the server's own listings after its scan
media-library     in a media server run: link to the media library of src/, mounted read-only in the server
<server>.log      in a media server run: the media server's log, such as jellyfin.log, written at teardown
tags/             not in music runs: files of the tag test set, read-only at /tags in the server and /run/tags in the tests container; the check empties it again
frontend/         with --frontend: the run's copy of its frontend build, hard links into cache/frontend/<sha>, read-only at /frontend/music_assistant_frontend in the server
browser/          with the frontend area: browser/<module>/<test>/ per failed browser test, with trace.zip, screenshot.png, video.webm and console.log, see Frontend area
```

When pytest finishes (exit 0 or 1), `lab run` deletes the captures of every role no failed or errored test ran on (the `[<role>]` of its node id) or used (its `role` properties, recorded when a check addresses a role or reads its capture), so a green run keeps none. A run that failed before pytest, an interrupted or killed pytest and a `--keep` run keep all of them.

Reading a failed run:

1. Look at `summary.json`. `exit_code: null` and `junit: null` mean the run failed before pytest, and the CLI error says where. Bootstrap waits 180 s for the server, 60 s for the library to hold the manifest's tracks, 60 s for all roles and devices to register, a device once the server has linked all its providers into its player and, in a run over one protocol, lists its output of that protocol as available (`players missing after 60 s: [...]`, `<id> without <domain>` for a device still missing one) and 30 s for the devices to hold their start volume for 5 s (`volume 2 did not hold for 5 s within 30 s: <device> at <level>, ...`).
2. `lab summary <run id>` names the failing tests per area with their checkpoint, and the files a failed browser test kept (see [Frontend area](#frontend-area)). A `PROBE` line per test that ran a probe, which only reports, follows the areas, in a green run too, and `lab run` prints them at its end. Open `junit.xml` for the failing test and its message. When one role is missing, only that role's case errors at setup (`player not available after 60 s: <role>`).
3. `lab logs <run id>` prints `ma.log`. Search it for the player's name (`lab-<role>`), provider errors and stream start and stop lines. A role that went unavailable: `players.log` starts with each player container's exit status and holds its log.
4. For audio problems read the capture with the analyzer. Segment kinds are a tone id (`a1t1` and so on), `silence` (below -60 dB), `mixed` and `unknown`. Times are wall-clock epoch seconds, and -12 dB is the tone at full volume.

```
ssh lab 'cd /srv/lab/src && .venv/bin/python' <<'EOF'
from pathlib import Path
from labctl.analyze import Capture, Manifest

manifest = Manifest.load(Path("tones/manifest.json"))
cap = Capture.load(Path("/srv/lab/runs/<run id>/captures"), "airplay-1", manifest)
for segment in cap.timeline():
    print(segment)
print(cap.gaps(), cap.overlaps(), cap.markers())
EOF
```

5. To listen, convert a capture (the format is in `<role>.json`).

```
ssh lab 'ffmpeg -f s16le -ar 48000 -ac 2 -i /srv/lab/runs/<run id>/captures/airplay-1.pcm /tmp/airplay-1.wav'
```

6. A failed testcase in `junit.xml` has `checkpoint` and `issues` properties, and `failed_checkpoint` and `failed_issues` for the step that failed. A checkpoint is `<check>.<step>`, such as `album_plays_through.tones_in_order`, so a journey's failure names the check as well as the step. `started_at` and `ended_at` are the test's wall-clock start and end in epoch seconds, the clock of the capture timelines and of the events below. The failure text of a test that failed in its call phase ends with an `events` section: the test's last 20 server events, one per line with time, event type, object id and the state, index, elapsed time or volume they carry.

`--keep` skips teardown, so the compose project `lab-<run id>` stays up and `ma.log` and `players.log` do not exist yet. The server is published on the VM's loopback only. To poke at it:

```
ssh lab 'docker compose -p lab-<run id> logs ma'
ssh lab 'docker compose -p lab-<run id> port ma 8095'
ssh lab 'cd /srv/lab/runs/<run id> && docker compose -p lab-<run id> -f compose.yml run --rm -T tests'   # rerun pytest
lab release <run id>                                                                                      # tear down, writes ma.log and players.log, ends the hold
```

When `lab run --keep` returns, labd turns the run's lease into a hold of `keep_ttl_s` seconds (`[broker]` in `lab.toml`, default 14400, so 4 h) and `run.json` records its id. The kept run keeps its slot and account set and shows in `lab status` as a lease until `lab release <run id>` tears it down and releases the hold. If the hold expires first, the project stays up but no longer counts against capacity. Rerunning pytest uses the run's own `src/` copy, so later syncs of the repo do not reach it.

Timings, warm (images, worktree, golden and uv cache present), wall clock from the machine running `bin/lab`:

- All six roles: 64 to 68 s.
- One role each: airplay 41 s, dlna 37 s, snap 30 s, mpd 26 s, slim 23 s.
- A cold uv cache adds about 30 s at server start, a warm one 2.5 s.

### Frontend refs

`--frontend <ref>` resolves the ref through a bare mirror of the frontend repo, `frontend.git` in the lab root (`[refs] frontend_upstream` in `lab.toml`, default `https://github.com/music-assistant/frontend.git`; a mirror follows a changed upstream at its next fetch, as the server's does), fetched on every such run, with the server's ref forms: `main`, a branch, a sha or `pr/<n>`. It builds the frontend once per sha into `cache/frontend/<sha>/music_assistant_frontend` in the lab root, before the run leases, and prints `frontend <ref> at <sha> (<version>)` with `built in <n> s` or `cached`. The version is the newest release tag before the sha with the commits since (`git describe --tags`), such as `2.17.409-11-g65033527e`, as `package.json` always says `0.0.0`.

- `--frontend` builds and runs the ref's own code on the bench, with network access, as `--ref` does with the server's, so run a frontend ref only when you would run it as a server ref (see the trust model in [lab-v2.md](lab-v2.md#access)).
- The build runs in a throwaway `node:22` container (the frontend's release workflow builds on Node 22) as the user who runs `lab`, with nothing mounted but its workspace and no secrets: `corepack pnpm install --frozen-lockfile`, then `vite build`. The `build` script's `vue-tsc --noEmit` only checks types and takes about two thirds of the time, so the lab skips it while the script is `vue-tsc --noEmit && vite build` and `package.json` has no `prebuild` or `postbuild` script, and runs `pnpm build` otherwise. It needs github.com and its release assets, registry.npmjs.org, fonts.googleapis.com and fonts.gstatic.com.
- The container gets at most 4 GB of memory, swap included (`--memory 4g --memory-swap 4g`), so a runaway build hits its own limit instead of squeezing the session's runs; a build it stops fails with exit 137. The build reserves no broker capacity: it needs no devices and runs before the lease.
- The workspace, the tree of the sha from the mirror with its dependencies, takes about 650 MB in `/var/tmp`, on the host's or session's own disk: the build peaks at about 3.6 GB of memory and filled a session's swap from its tmpfs `/tmp`. The build's output goes to a log file next to it, out of the container's reach. Both go after the build, also after a failure, or a SIGTERM or SIGHUP (a dropped ssh session) while the container builds, which then exits `lab run` with 143 or 129; what a harder end, such as SIGKILL, leaves (containers named `lab-frontend-<lab>-*`, workspaces `/var/tmp/lab-frontend-<lab>-*`) the next build removes first, under `.build.lock`, with a warning. `<lab>` is 8 hex digits of the hash of the lab's cache dir, so a lab removes only its own: two labs on one host have a build lock each.
- Only the package's static files, about 21 MB, go into the cache: no `*.py`, `*.pyc`, `*.pyd`, `*.so` or `__pycache__` of the ref, with the lab's own `__init__.py` instead, whose `where()` is all the server calls. So the server runs no Python of the frontend ref. A build that leaves a symlink or another special file in its package, or replaced its tree or package by a symlink, fails: a copy would publish the host file a symlink points to. The files are copied into `cache/frontend/.staging`, without following anything, and renamed into their place, so no run sees half a build.
- Two locks in `cache/frontend` guard the cache. `.build.lock` is held for the mirror's fetch, the resolve and a build, so one build runs at a time on the bench: a run that wants a sha another run is building waits for it and then finds it in the cache. `.lock` is held only to check, publish, link or prune an entry, for moments. A run links its build under its lease with `.lock` alone, so it never waits for another sha's build. Only a builder, under `.build.lock`, clears what an interrupted build left in `.staging`, which pruning never touches. A build failure ends `lab run` before it leases, with the last 40 lines of the build's log.
- After each build the cache keeps the five builds used last. Runs serve copies of their own (below), so a build can go while runs use it.
- A build took 73 s in a session, 93 s in a fresh one that first cloned the mirror and pulled `node:22`; a cached sha took under a second.

Each run, a gate's rerun too, gets its own copy of the build in its run dir, `frontend/music_assistant_frontend`, when it is created: hard links into the cache, so it costs no room, which pruning the cache never reaches and `lab gc` removes with the run. A build that left the cache while the run waited for its lease is built again first, under `.build.lock`. The run's server gets that copy read-only at `/frontend/music_assistant_frontend`, a mount that fails the run when its source is missing instead of serving an empty directory, and the lab image's entrypoint puts `/frontend` ahead of `/src` on `PYTHONPATH` and logs `lab: serving the frontend build in /frontend/music_assistant_frontend`; the server serves whatever `music_assistant_frontend` imports as. Mounted over the frontend the venv installs from the ref's pin it would not work: installing the pin touches that directory. `run.json` and `summary.json` record `frontend`, its `ref`, `sha` and `version`, `null` without `--frontend`.

### Frontend area

`--areas frontend` runs browser tests of the frontend the run's server serves: Playwright drives a headless Chromium in the tests container. The area is opt-in: `--all` and `--deep` leave it out (`--all` collects `-m "gate and not (area_frontend or area_multi_channel or area_receivers)"`) until it has run green often enough to join the nightly runs. As in every gate, `core` runs too and a failed test is rerun once.

```
lab run --ref dev --frontend main --areas frontend            # the frontend's main branch
lab run --ref dev --frontend pr/3663 --areas frontend         # a frontend PR
lab run --ref pr/7244 --areas frontend                        # a server PR, against the frontend it pins
```

It runs with or without `--frontend`: with it, the browser tests that frontend ref; without, the frontend the server ref pins, which checks a server change against the UI it ships with. Its roles are `slim-1` and `sendspin-1` to `sendspin-3`: players for the browser to switch between, and a Sendspin leader with two members to group; listed player providers add to them.

`test_ui_smoke` in `scenarios/frontend/test_ui.py` checks the UI at large, with a checkpoint `ui_smoke.<step>` per step:

- `logged_in`: the sidebar's user menu shows `lab`, and no login form shows;
- `secure_context`: the page is a secure context, see below;
- `players_listed`: Discover lists the player of every role of the run but the audio source `source-1` (which `--areas streams,frontend` boots), a player in Music Assistant the frontend lists nowhere. Before the flow starts, `players` waits up to 60 s for each of these roles and fails on one that never shows up (`player not available after 60 s: <role>`);
- `player_selected`: the player bar's selector opens the list of players, and the flow selects the player the bar does not show;
- `player_bar_follows`: the player bar shows that player instead;
- `no_page_errors`: the page raised no uncaught error.

It finds elements by role and accessible name, with the player names as data, and asserts with Playwright's web-first assertions, which retry for up to 15 s; it never sleeps. The flow takes about 4 s; a run of it alone (`-k ui_smoke`) took 27 s and the area with `core` about 70 s, on a built image and frontend (2026-12-22).

The flows in `scenarios/frontend/test_groups.py` take the leader out of its group in the UI, as a user does: they group the Sendspin players through the API, have the frontend select the leader when it opens (`activePlayerId`, a preference of the `lab` user on the server, which carries over from test to test, so each flow sets it), open the player bar's group panel (the button `Group members: <n> Players`) and untick the leader's checkbox, found by its accessible name, the player name. Before and after each flow the Sendspin players are stopped, taken out of their groups and their queues emptied, so the next flow and `test_ui_smoke` find every player on its own.

- `test_leader_leaves_stopped_group` (frontend#3663), checkpoints `leader_leaves_stopped.<step>`: `sendspin-1` leads `sendspin-2` and `sendspin-3`, stopped, with an empty queue. The player bar shows a member within 2 s of the untick (`selection_moves_at_once`), the page sends `players/cmd/set_members` with the leader in `player_ids_to_remove` within 5 s of the untick (`removal_sent`, read from the page's WebSocket frames), and the server reports the leader out of the group within 10 s of the untick (`server_ungroups`).
- `test_leader_leaves_playing_group[pair]` and `[trio]` (frontend#3666), checkpoints `leader_leaves_playing.<step>`: the leader leads one or two members and plays the 60 s tone `a1t4`, heard on every member (`group_plays`). After the untick no dialog asks whether the music goes on (`no_prompt`), the player bar shows a member within 2 s (`selection_moves_at_once`), a member plays the leader's queue item on its own queue within 15 s of the untick (`member_plays`), the selection ends on that member within 10 s of the untick (`selection_follows_queue`), the server has the leader out of the group and idle within 10 s of the untick (`leader_out`), and the member's capture hears the tone go on, while the player bar still shows that member and no dialog came up (`tone_continues`).

The deadlines after the untick are judged on what watchers recorded from the click on (`scenarios/frontend/watch.py`): one samples the player the player bar shows every 0.1 s, one how the server has the leader and one which member plays the leader's queue item on its own queue, each every 0.05 s, all on the monotonic clock with the time its sample came back, so a recorded time is late by at most a sample, never early. `removal_sent` judges the time the page's command went out, and `selection_moves_at_once` the page's stopwatch, from the click too. A step that comes after a slow one, `selection_follows_queue` after `member_plays`, still judges when it happened: a time by the deadline passes, a later one fails with that time, and while nothing is recorded the step waits only for the time left, then fails with what the watcher saw. Their JUnit properties say how it went: `selection_moved_ms`, from the click to the player bar showing the member, on the page's clock; `removal_sent_ms`; `leader_out_s`, from the click to the server first having the leader out and idle; `first_selected`, `queue_member` and `plays_on_s`; `selection_follows_s`, from the click to the player bar showing the queue's member since; and `new_leader`, the member that leads the others afterwards, `-` when none does. A run of the area with `core` took about 90 s with the frontend built, the flows 4 to 8 s each (2026-12-22).

The playing flows run a probe of the offer `<player> is playing ... Join | Move here` on the player bar, `scenarios/frontend/offer_probe.py`, which only reports and never fails a test. While the selection passes on, the offer can flash: for a moment the selected member is idle while the old leader still plays. On server dev before server#9234 it showed for 32 to 111 ms, painted in at most one frame; since then it no longer shows (2026-12-22). An init script watches the offer by its test id `move-or-join-offer`: a MutationObserver times its insertions and removals on the page's clock, and a requestAnimationFrame loop counts the frames at whose callback the offer is in the DOM with a layout box, the frames it was painted in. It runs from just before the untick to the end of the flow and records `offer_probe` (`measured`, `inconclusive` or `not measurable`), `offer_shown`, `offer_in_dom_ms`, `offer_painted_frames`, `raf_frames`, `raf_median_ms` and `raf_p95_ms`, and a `probe` line, which `lab summary` and `lab run` print as `PROBE <test>  <line>`. With a median interval between frames over 25 ms a flash of a frame can go unpainted, and the reading is inconclusive. It needs a frontend with the lab's test ids, in frontend main since music-assistant/frontend#3740: against one without them, such as any release before it, it reports `not measurable`, which it tells by the test id `player-select-button` of the player bar's player button, which always shows and came with the offer's.

- The tests container of a run with the area runs `lab/browser:latest` instead of the players image: the players image plus Playwright, pinned in `images/browser/Dockerfile` and in the `browser` extra of `pyproject.toml` (a unit test keeps the two equal), its Chromium, ffmpeg for the video and their system libraries, in one layer of 738 MB (Chromium 431 MB, the Playwright package with its Node driver 168 MB). The session template builds it after the players image, and `lab run` builds it before it leases, for every run with the area: 78 s the first time, after that a cached no-op of about 2 s that still picks up a new pin or a rebuilt players image. It prints `browser image lab/browser:latest, ready after <n> s`. The container runs with `init: true`, which reaps Chromium's ended processes. The players image has no Playwright, so other runs leave `scenarios/frontend` out of their collection.
- The browser reaches the server at `LAB_MA_URL`, `http://ma:8095`. Plain HTTP to a host other than localhost is no secure context, and there the frontend goes without `crypto.subtle`, `crypto.randomUUID` and its service worker. So Chromium starts with `--unsafely-treat-insecure-origin-as-secure=http://ma:8095`, which leaves the compose network as it is. In headless mode only the full Chromium honours the switch, the headless shell Playwright launches by default ignores it (Chromium 161, 2026-12-22): the image holds the full Chromium only, which the tests launch with `channel="chromium"`.
- One Chromium per pytest session, and a fresh context per test: 1280x800, `en-US`, UTC, logged in as `lab` by an init script that puts the run's token in `localStorage` as `ma_access_token`. A toast that asks users of some weeks to take a survey covers the bottom right, where the player list opens; the page closes it whenever it shows, as a user would.
- The browser lives in pytest-asyncio's session event loop, so every module in `scenarios/frontend` marks itself `pytest.mark.asyncio(loop_scope="session")` (a unit test checks it), and `scenarios/frontend/conftest.py` sets up `client` and `players` in that loop as well; there `players` maps every role the UI lists, see `scenarios/frontend/listed.py`.

Every test is traced (screenshots and DOM snapshots), filmed at 800x500 and its console logged, into a scratch directory in the tests container's own `/tmp`, outside the run dir; the page saves its trace and a screenshot there as it closes. Whether the test failed is known once its teardown report is in, after every fixture, so a test that passed but whose fixture failed at teardown counts as failed. A failed test keeps the files in the run dir, in `browser/<module>/<test>/`: `trace.zip` (open it with `playwright show-trace trace.zip`, or at trace.playwright.dev), `screenshot.png` of the page at the end of the test, `video.webm` and `console.log` (console messages and uncaught page errors, with epoch times). It records their paths, relative to the run dir, in the JUnit properties `browser_trace`, `browser_screenshot`, `browser_video` and `browser_console`, and `lab summary` names them under the test's FAIL line. A green test keeps nothing; the scratch directory goes either way. A trace records the page's WebSocket frames too, among them the frontend's `auth` command with the run's token, so the trace is masked in the scratch directory and only the masked copy enters the run dir, with `<LAB_MA_TOKEN>` in the token's place, as in the console log: traces get shared, in a PR for one. A trace that fails to mask stays out, as does a file the run dir has no room for, and `console.log` says why; files that cannot be kept at all leave the test's outcome as it was, and pytest prints why with the failure.

To add a browser test, write a module `scenarios/frontend/test_<name>.py` with `pytestmark = [pytest.mark.gate, pytest.mark.area_frontend, pytest.mark.asyncio(loop_scope="session"), pytest.mark.timeout(<s>)]` whose tests take `page`, and `page_errors`, `players`, `client` or `events` as they need them. Name its steps with `step(record_property, "<flow>.<step>")` from `scenarios/checks/context.py`, so that `lab summary` names the step that failed. Find elements by role and accessible name; `scenarios/frontend/player_bar.py` has the player bar's. Test ids (`data-testid`) are for what has no role or name to find it by, such as the offer the probe watches, and a flow that needs one runs only against a frontend that has it.

## Leases

A run takes one capacity slot, plus `account:<set>` for a music run and `device:<id>` per leased device. Capacity is `[broker] capacity` in `lab.toml` (2 in the example), so by default two runs go at once and a third queues. Waiters are served first in, first out (runs in a session with bench hardware go first, see below), but a waiter blocked on a busy account does not hold up a later waiter whose resources are free. A `lab run` that has to wait prints `queued at position N` on stderr.

Sessions ([lab-v2.md](lab-v2.md)) lease the same way. A session lease holds a session's devices and
account sets, plus room microphones (`mic:<n>`), line inputs (`line:<n>`) and HAOS slots
(`haos:<n>`), counted in `[bench]` in `lab.toml`. A microphone or line input brings `audio`, the
whole audio interface: only one container can capture from it, so another session with any of its
inputs waits. A session lease takes no capacity slot. Inside a session,
`LAB_SESSION` holds the session's lease id and every run leases from it: a run may name only what
the session holds, and only the session's other runs wait for those names. Runs still take a slot
each, so `capacity` caps the runs on the bench across all sessions. Releasing a session releases
its runs. Runs in a session that holds bench hardware get a free slot before other runs that queued
earlier, since such a session's time is limited; each group stays first in, first out, and a
granted run keeps its slot. Other runs wait for them at most while such sessions last: 240 minutes
as booked, plus any extension.

```
lab status
lab release <run id>
```

`lab status` prints `capacity: <used>/<total> in use`, one line per granted lease (id, purpose, resources, the session a run leases from, seconds until it expires), one line per blocked device (`blocked`, see Firmware under Hardware) and one line per queued request (`queued #n`). For manual debugging, run with `--keep`: `lab release <run id>` tears the kept run down and releases the hold it kept.

A running `lab run` heartbeats every 30 s (`heartbeat_s`) from a helper thread and its lease lasts 120 s (`lease_ttl_s`). If the client dies, the lease is freed within the TTL. A failed heartbeat is retried at the next interval; if labd no longer knows the lease, the run finishes and `lab run` then fails (see Running tests). Queued requests stay alive by polling in the same way.

labd keeps its state in `/srv/lab/state.json`, rewritten after every change, and loads it on start. After a restart the granted leases, the queue and the blocked devices are back, clients retry the socket for 15 s, and a lease that expired while labd was down is dropped by the first sweep. labd reads the `[accounts]`, `[devices]`, `[bench]` and `[power]` tables at start. `lab reload` makes it reread them without a restart; `lab accounts freeze` and `lab accounts remove` do that themselves. systemd restarts labd after a crash.

## Sessions

On a lab v2 bench ([lab-v2.md](lab-v2.md)), `lab-scheduler` in `lab-control` books sessions over
a WebSocket at `/session` (port 8470 on localhost), and the open connection keeps the session
alive. `bin/lab-book` holds one from your machine; it needs only `uv`:

```
bin/lab-book --list                                            # the bench's resource names
bin/lab-book device:sonos-1 mic:1 --minutes 90 --purpose "pr 2817 grouping"
bin/lab-book --resume <session>                                # reattach within a minute
bin/lab-book --extend <session> 30                             # 30 more minutes, from another shell
```

It prints every scheduler message as a JSON line (`hello`, `queued`, `booting`, `ready`, `ending`,
`ended`) and holds the session until it exits: Ctrl-C or SIGTERM ends the session. A session lasts
60 minutes by default and at most 240 with bench hardware (`device:`, `mic:`, `line:`, `haos:`,
`audio`); one on account sets or virtual players only may run longer. It can be extended while
nobody waits for its resources. A dropped connection keeps the session for 60 s, for a resume.
`LAB_SCHEDULER` sets the URL; the protocol is in `labctl/scheduler.py`.

`bin/lab-book --extend <session> <minutes>` extends a session from another shell, for example
while an agent holds it in a background one. It asks the `bin/lab-book` on this machine that holds
the session, through the socket `~/.ssh/lab-<session>-control` that one listens on, and prints the
scheduler's answer as a JSON line: `extended` with the new `ends`, or `error` or `ended`, with exit
code 1. The holder prints the answer too: there, an `error` from a refused extension leaves the
session running. It swaps in the certificate that comes with `extended`, valid until the new end.

When the session starts, the scheduler clones its container and signs your public ssh key
(`--key`, default `~/.ssh/id_*.pub`) with a certificate that opens only that container, through
`lab-control` as the jump host, until the session ends. `ready` carries the ssh command. Your ssh
reaches `lab-control` at `--jump` (or `LAB_JUMP`), by default the jump host of the scheduler's URL
(see [From outside the bench](#from-outside-the-bench)). The container goes when the session ends;
until it is destroyed, the session's lease stays and the scheduler retries.

`ready` also carries `ssh_host`, `lab-<session>`: `bin/lab-book` writes that alias to
`~/.ssh/lab-<session>-config` while the session runs. Once, put this as the first line of
`~/.ssh/config` (ssh applies an `Include` globally only before any `Host` block):

```
Include ~/.ssh/lab-*-config
```

Then `ssh lab-<session>` opens the container, and `bin/lab` runs in the session. Session
containers keep the checkout and venv in `/opt/lab`; never sync to `/srv/lab`, the volume shared by
all sessions:

```
LAB_SSH_HOST=lab-<session> LAB_SRC=/opt/lab bin/lab run ...
```

The container gets the bench hardware the session holds as device nodes. The bench owner maps it
in `/etc/lab/devices` on the Proxmox host, out of reach of the sessions, one `<name> <path>` per
line: `audio` to the audio interface's `/dev/snd/by-id/` or `/dev/snd/by-path/` link, and
`device:<id>` to a USB serial device's `/dev/serial/by-id/` link, a sound card's link or a video
capture device's `/dev/v4l/by-id/` or `/dev/v4l/by-path/` link. A name gets a line for each of its
devices, a `device:<id>` at most one video device; a name without a line, such as a network
speaker, brings nothing. labd also flashes and resets a device over its serial link (see
[Firmware](#firmware)). On the bench, the Apple TV gets the sound and video of its HDMI capture
card:

```
audio /dev/snd/by-id/usb-BEHRINGER_UMC1820_AA76BBE1-00
device:appletv-1 /dev/snd/by-id/usb-MACROSILICON_UGREEN_25854-02
device:appletv-1 /dev/v4l/by-id/usb-MACROSILICON_UGREEN_25854-video-index0
```

Inside, the nodes keep their host names, such as `/dev/ttyACM0` or `/dev/video0`, not the links,
and `/etc/environment` gives a device's video device as `LAB_VIDEO_<ID>` (`LAB_VIDEO_APPLETV_1`).
`lab` reaches them through the `audio`, `dialout` and `video` groups.

The bench is a Proxmox host with one lab network, a VLAN, that carries `lab-control`, the session
containers, the HAOS VMs and the bench devices; runs reach production devices, if any, by IP.
`/etc/lab/bench.env` on the host names the bridge on that network and the lab's addresses
([example](lab-v2.md#network)), and the `deploy/v2` scripts and the `lab-session` helper read it.
Session n's container gets the n-th address from `LAB_SESSION_START`, for at most 16 sessions.

### From outside the bench

From outside the bench, the scheduler and ssh both go through the bench's Cloudflare Tunnel and
Access. You log in with GitHub, and the Music Assistant core team gets in. Once, on your machine:

```
brew install cloudflared     # on Linux, the cloudflared package from pkg.cloudflare.com
cloudflared access login https://lab-<bench>.music-assistant.io   # in the browser, cached
```

and in `~/.ssh/config`:

```
Host lab-*-ssh.music-assistant.io
  ProxyCommand cloudflared access ssh --hostname %h
```

then:

```
export LAB_SCHEDULER=wss://lab-<bench>.music-assistant.io/session
bin/lab-book device:sonos-1 --minutes 90 --purpose "pr 2817 grouping"
```

`bin/lab-book` takes the jump host from the scheduler's URL: `lab-<bench>-ssh.music-assistant.io`
for `wss://lab-<bench>.music-assistant.io/session`. For a `ws://` URL it is the URL's host, unless
that is `localhost`: then the URL is a port forward, and `bin/lab-book` needs `--jump`, the ssh
destination the forward goes to. `--jump` or `LAB_JUMP` always wins.

The first session stores the jump host's key in `~/.ssh/known_hosts` without asking, since an agent
cannot answer ssh's question. The ssh into the session is still checked against the container's
key from the scheduler. If the jump host's key changes, for example after `lab-control` was
rebuilt, ssh refuses it; remove the old key with `ssh-keygen -R lab-<bench>-ssh.music-assistant.io`.
When your Access login runs out, `bin/lab-book` says so; log in again the same way.

Read the bench's house rules before you work in a session: `ssh lab-<session> cat /srv/lab/AGENTS.md`.

An automated client, such as a bot, cannot log in in a browser. It would need an Access service
token, which the lab does not support yet.

### Opening a bench to maintainers

The infra team does this once per bench, in Cloudflare:

- a tunnel, whose token goes to the bench owner;
- DNS records for its two hostnames, `lab-<bench>.music-assistant.io` and
  `lab-<bench>-ssh.music-assistant.io`, that point at the tunnel;
- one Access application for both hostnames, with a GitHub login for the Music Assistant core team.

The infra team sets no routes. The tunnel's routes live in `lab-control`, in
`/etc/cloudflared/config.yml`. Put the bench's hostname in `/etc/lab/bench.env` on the host,
`LAB_PUBLIC_HOSTNAME=lab-<bench>.music-assistant.io`, and give `setup-lab-control.sh` the token on
stdin. It writes the routes: `lab-<bench>` to `http://localhost:8470` (the scheduler) and
`lab-<bench>-ssh` to `ssh://localhost:22` (the jump host). A rerun writes them again, and restarts
`cloudflared` only when they changed. A route set in the Cloudflare dashboard would take their
place, so the dashboard keeps none. A rerun also restarts the scheduler, which ends the sessions:
to change only the routes on a busy bench, edit the file in `lab-control` and restart
`cloudflared`.

The bench's house rules go in `/srv/lab/AGENTS.md` on the host. It is on the shared volume, so every
session reads it at that path. Start from `deploy/v2/AGENTS.example.md`.

## HAOS

A session that holds `haos:<n>` (`[bench] haos_slots` in `lab.toml` counts them) gets a HAOS VM of
its own: before it makes the session's container, the scheduler has the host's helper clone the
newest HAOS template as VM `LAB_HAOS_FIRST_ID`+n (default 300+n) with `LAB_HAOS_MEMORY`, start it
and wait for its address from the lab network's DHCP. `ready` lists each one, and the container
has its address in `/etc/environment`:

```
"haos": [{"slot": 1, "address": "10.50.0.57", "url": "http://10.50.0.57"}]
LAB_HAOS_1=10.50.0.57
```

`ready` comes about 80 s after the booking on a nested bench, and Home Assistant answers half a
minute later, on port 80: under Supervisor it does not use 8123. Every clone has the template's
owner `lab`, with the password in `/srv/lab/secrets/haos-password` and a long-lived access token in
`/srv/lab/secrets/haos-token`, the template's ESPHome devices (`LAB_HAOS_ESPHOME`), and the MA dev
app, installed but not started. The VM goes when the session ends; until it is gone, the session
keeps its lease. A VM cloned before a template rebuild keeps the older token.

To run the dev app on a MA ref, in the session (it starts the app, or restarts it when it runs):

```
lab haos ref 1 pr/2817        # or dev, a branch, a full sha; "" for the nightly in the app's image
```

The app then installs that ref, which takes about 4 minutes for `dev`, and MA answers on
`http://<address>:8095`, on a fresh data dir. Its log, like any call of Home Assistant's REST API,
takes the token:

```
curl -H "Authorization: Bearer $(cat /srv/lab/secrets/haos-token)" \
  http://$LAB_HAOS_1/api/hassio/addons/d5369777_music_assistant_dev/logs
```

To open Home Assistant from your machine, forward a port over the session:
`ssh -L 8123:<address>:80 lab-<session>`, then `http://localhost:8123`.

### A HAOS to try MA by hand

`bin/lab-haos` does all of that in one command from your machine, with the app seeded the way a
run is: it books `haos:1` with the bench devices and account sets you name, has the dev app
install a server and a frontend ref, and holds the session until Ctrl-C or five minutes before
the booking ends.

```
bin/lab-haos --server pr/2817 --devices sonos-1,homepods-1
bin/lab-haos --frontend pr/1234 --accounts spotify-a,tidal-a --hours 1
```

It books through `bin/lab-book`, with `LAB_SCHEDULER` and the same jump host; `--jump` overrides it.

| Option | |
|---|---|
| `--server` | server ref: `dev` (default), a branch, a full sha, `pr/<n>` |
| `--frontend` | frontend ref: `main`, a branch, `pr/<n>`; default the frontend the server pins |
| `--devices` | bench devices, comma-separated; the app gets their stored pairing |
| `--accounts` | account sets, comma-separated; the app gets their providers, logged in |
| `--hours` | how long to book, default 2, at most 4 |
| `--max-volume` | the most each device plays at, in percent, default 30 |
| `--port` | local port for Home Assistant, default 8123 |

Once the app answers, it forwards Home Assistant to `http://localhost:8123` (user `lab`, password
in `/srv/lab/secrets/haos-password`) and MA to `http://localhost:8095`; MA is also in Home
Assistant's sidebar, where it opens as the admin without a login. Installing the refs takes a
few minutes: server `dev` with frontend `main` was up 216 s after the start, on the nested bench.

In the session it runs `lab haos up 1` (the same options, account sets as repeated `--accounts`)
and, when it ends, `lab haos down 1`. `up` leases the slot, the devices and the sets from the
session, so the session's own runs wait for them, and keeps that lease as a hold until `down`
releases it or the session ends; a slot that is up takes no second `up` before its `down`, and
`up` and `down` of a slot never run at once: `up` refuses while another runs, and `down` waits up
to a minute for an `up` that is stopping, as after a Ctrl-C. A set such as `hometheater-1` joins
as its members, each its own player, so it has to be uncoupled first (`lab hw uncouple`). `up`
refuses a set whose login instance is open, and YT Music, whose PO token server only music runs
start. `up`:

1. builds a data dir like a run's: the golden of runs without an account set, under a new server
   id, or the first account set's golden, under its server id, with the credential providers of
   the other sets added. Their credentials are encrypted again with the first set's
   `encryption_key`, as each set's settings have their own. A player provider a set's install
   has, such as DLNA, stays out, as it would find every speaker on the bench network; Sendspin
   and sync groups, which every server loads, stay. The pairing of the session's devices goes in
   as for a run.
2. waits for the VM's Home Assistant and Supervisor to finish starting up (the session is ready
   once the VM has an address, a minute or two before that), then takes a partial backup of the
   app and `/media` through Supervisor, downloads it, swaps in that
   data dir and the tone library as `/media/lab-tones`, uploads it under a new slug and restores
   it. The app's image stays out of the new backup, so the restore keeps the image the app has
   installed, and takes a second. The two backups are removed afterwards.
3. sets `server_repo` and `frontend_repo`, starts the app and waits for the server, at most 30
   minutes.
4. adds the tone library as a music folder, the providers of the session's devices and their
   players, which start at volume 2 and then get `max_volume`. In that order: the server scales a
   capped player's volume onto the device's range, so a device that rounds its level, as a
   Chromecast does, never reports 2 under a cap of 30.
5. disables every other player the app found on the bench network, such as a speaker another
   session holds, and prints their names; sync groups stay. A speaker the app finds later stays
   enabled: disable it in MA's settings before playing on it.

A provider may renew its credentials while the app runs: Tidal renewed its tokens on the first
start, and Spotify renews its refresh token, after which the old one stops working. `down` stops
the app, so it leaves the devices alone once their hold is released, reads its settings back
from a backup and puts each changed credential, an encrypted value of a provider's setup data,
back into its set's golden, encrypted with that set's key; other changes, settings and the rest
of setup data alike, stay in the app. So when `bin/lab-haos` cannot run it, as when its machine
sleeps, run `lab haos down 1` in the session before it ends, or a music run may find the set
logged out. Without account sets `down` only stops the app.

`lab haos ref` goes through Home Assistant's WebSocket API, `ws://<address>/api/websocket`, which
passes Supervisor calls on for an admin; the REST proxy `/api/hassio/` passes only logs, backups
and docs. After `{"type": "auth", "access_token": "<token>"}`, each call is `{"id": <n>, "type":
"supervisor/api", "endpoint": ..., "method": ..., "data": ...}`, with the dev app at
`/addons/d5369777_music_assistant_dev`:

| Call | `endpoint`, `method`, `data` |
|---|---|
| the app's state, version and options | `<app>/info`, `get` |
| its server ref | `<app>/options`, `post`, `{"options": {<the options from info>, "server_repo": "pr-2817"}}` |
| start, restart or stop it | `<app>/start`, `<app>/restart` or `<app>/stop`, `post` |
| the installed apps | `/addons`, `get` |
| a partial backup | `/backups/new/partial`, `post`, `{"addons": [<app>], "folders": ["media"], "homeassistant": false}` |
| restore one | `/backups/<slug>/restore/partial`, `post`, the same keys |
| remove one | `/backups/<slug>`, `delete` |

A backup file goes through the REST proxy: `GET /api/hassio/backups/<slug>/download`, and
`POST /api/hassio/backups/new/upload` with the file as multipart field `file`. Supervisor takes the
slug from the file's `backup.json`, so an upload under a slug it has already replaces nothing.

`server_repo` takes a branch, `pr-<n>`, a commit or `<owner>/<repo>@<ref>`; empty runs the
nightly the app's image holds. `frontend_repo` takes the same for the frontend, whose default
branch is `main`; empty runs the frontend the server pins.

The bench owner builds the HAOS template as root on the Proxmox host, once, and the nightly
refresh keeps it up to date (below); build it anew only to start over:

```
deploy/v2/make-haos-template.sh                     # the current stable HAOS
HAOS_VERSION=18.4 deploy/v2/make-haos-template.sh   # a given release
```

It boots the official HAOS image for KVM (`haos_ova-<version>.qcow2.xz`) as a VM on the lab
network, which gives it an address by DHCP, and `setup-haos.py` sets it up through Home
Assistant's API: onboarding with the owner `lab`, a long-lived access token, and the MA dev app
(`d5369777_music_assistant_dev`) from the Music Assistant app repository
(`https://github.com/music-assistant/home-assistant-addon`, which Supervisor has built in),
installed and set to start only when asked. The VM then shuts down and becomes the newest
template, at a VM id from 900 up. A build takes about 15 minutes on a nested bench: the first
boot downloads Home Assistant Core, and the install builds the app's image.

- The owner's password is in `/srv/lab/secrets/haos-password`, kept across builds, and the token
  in `/srv/lab/secrets/haos-token`, both readable by `lab` only. Each build makes a new token, so a
  clone of an older template no longer takes the one in the file; a refresh keeps it.
- A template takes the lowest free VM id from 900 to 999 that no session's HAOS VM may take, and
  its name carries the second it was built, in UTC (`haos-template-<YYYYMMDDHHMMSS>`): the newest
  by that name is the one sessions clone. A build or refresh whose template does not sort as the
  newest, as when the clock went back, removes it again and fails, so the older template and its
  token stay.
- An older template goes once no clone uses it, else at the next build or refresh, which also
  waits for a session's clone being made of it. A build that fails removes its VM. One build or
  refresh runs at a time.
- The VM's memory is `LAB_HAOS_MEMORY` in the bench config, in MB (default 4096).
- `LAB_HAOS_ESPHOME` in the bench config lists ESPHome devices, such as a Voice PE, by address or
  hostname. The build gives each an encryption key of its own, saved in
  `/srv/lab/secrets/esphome-<device>.key` and reused by later builds, and the template's Home
  Assistant adds it with that key, so every clone has it. `lab-esphome` in `lab-control` holds an
  API connection to each device with a key there: without one, an ESPHome device reboots every
  15 minutes. Restart it (`systemctl restart lab-esphome`) after removing a key file.

Every night at 04:30 UTC, after the MA dev app's nightly version lands at about 04:00 UTC, the
`lab-haos-template` timer on the host runs `deploy/v2/refresh-haos-template.sh`: a full clone of
the newest template boots on the lab network, and `setup-haos.py --update` installs the updates
Supervisor offers, in its order: Supervisor, Home Assistant Core, HAOS and the dev app, each
waited for until its new version runs, through Core's restart and, for HAOS, which Supervisor
installs in the other boot slot, a reboot into it. The clone then becomes the newest template,
with the owner, password and token it had, so the token in the file and running clones of the
older template keep working.

- The template's description records the versions it was made with. A refresh that ends with the
  same versions drops its clone; Supervisor updating itself as the clone starts counts as a
  change. A template from `make-haos-template.sh` records none, so its first refresh replaces it.
- The refresh's VM comes on top of the bench's budget of one HAOS VM next to sessions, so it waits
  for the next night when the host has less than `LAB_HAOS_MEMORY` + 2 GB available.
- A refresh that fails leaves the template as it was. `journalctl -u lab-haos-template` shows the
  last night's; `systemctl start lab-haos-template` runs one now.
- The build installs `python3-websocket` on the host if it is missing.

## Account sets

An account set is a Music Assistant data dir with streaming providers logged in (for example
`spotify-a`, `apple-a`). Music runs boot it in place, one run per set at a time: every set is an
exclusive lease `account:<set>` next to the run slot. Everything lives in `/srv/lab/accounts/<set>/`:
`data/` (the golden data dir), `password` (UI login), `token` (API token for runs).

The server reads the Spotify, Apple Music and Tidal client ids from the app vars file
(`[secrets] app_vars_file` in `lab.toml`, `/srv/lab/secrets/app_vars.json`, copied from the
`appvars` repo). Login instances and music runs refuse to start without it.

### Log in

```
lab accounts init spotify-a [--ref dev]
```

starts a login instance on a fresh data dir: compose project `lab-acct-spotify-a` on its own
bridge, no players, published on the VM's VLAN address. The command prints the URL
(`http://10.50.0.10:8095`, the next free port from 8095 up when another set is logging in),
user `lab` and the password. Open the URL from the house LAN, add the providers and finish their
sign-ins (Spotify OAuth and Soloist pairing, Apple Music, Tidal, YT Music). The instance is a
detached compose project with `restart: unless-stopped`, so it stays up across shells and VM
reboots until it is frozen. `lab accounts status` lists the sets, the running login instances and
which sets are frozen.

One set per service (`spotify-a`, `apple-a`, `tidal-a`, `ytm-a`, `qobuz-a`, `deezer-a`): a login
that expires is redone for that set alone, a broken provider cannot fail another service's run,
and the sets lease independently. Keep one provider per set.

Spotify with the Soloist backend pairs from the Spotify app on a phone, which must discover the
server over mDNS. A container on a private bridge is invisible to it, so start that set with
`lab accounts init spotify-a --host-network`: the server then shares the VM's network (web and
stream ports picked free on every interface), and a phone on the VM's network finds it (in the
setup above the `MA Lab` Wi-Fi; a VM on the house LAN needs no other network).
Autoplay must be OFF on the Spotify account, see Music scenarios.

A host-network login also starts the set's stage player `lab-sendspin-1`, with the identity music
runs give that role and its audio discarded. The Spotify Connect plugin runs a Connect device only
for a player that is up, so this is where the plugin's device pairs: add the plugin with the
Soloist backend, connect it to `lab-sendspin-1`, and pick that device once in the Spotify app on
the phone. Its engine keeps the credentials in the golden, so in music runs the device logs in by
itself and `spotify_connect_plays` can find it.

YT Music needs a PO token server. Login instances (except host-network ones) and music runs start
a `potoken` sidecar (`[images] potoken`, bgutil-ytdlp-pot-provider); enter `http://potoken:4416`
as the PO token server URL in the YT Music setup flow so the golden keeps a URL every run resolves.

### Freeze

```
lab accounts freeze spotify-a
```

mints a 365 day API token into `token`, stops and removes the login instance, deletes the
`webrtc_*.pem` pair (the remote access identity), sets the webserver base URL back to auto, adds
`spotify-a = "/srv/lab/accounts/spotify-a/data"` under `[accounts]` in `lab.toml` and makes labd
reread its lease names, so the lease `account:spotify-a` exists. Running jobs are not affected.

### Run

```
lab run --ref dev --providers spotify [-k expr] [--keep]
```

holds a run slot plus `account:spotify-a`, mounts the set's `data/` at `/data` without copying
(whatever the run changes stays in the golden: player providers, players, library; player identities are fixed per set and role, so the players are reused across runs), passes the app
vars file, and runs `pytest -m music`. Bootstrap only adds the player providers of the requested
roles; the account's providers come with the golden. Runs have internet through the bridge NAT
and no route to the house LAN.

In a music run the tests container shares the server's network namespace
(`network_mode: service:ma`) and mounts the set's data dir read-only at `/data`: scenarios read the
live server log (`/data/musicassistant.log`) and reach the Soloist engine's WebSocket, which listens
on the server's loopback and publishes its port in `/data/spotify/<instance>/soloist-data/ws.port`.
Like every run, it also gets the docker socket and its compose project, so scenarios can run
commands in the run's containers.

### Music scenarios

- `continuity` (every set): two tracks of 1 to 4 minutes (the first two library tracks by name,
  else the first two hits of a `The Beatles` search, asked up to 4 times 5 s apart because a
  provider that misses the server's 8 s search budget only answers a later search), seek item 1
  to 20 s before its end, then the queue must advance to item 2 without going idle or paused, the
  capture must have no silence over 1 s until 3 s before the end and no gap of 3 s or more at the
  boundary, and the server log must have no `stopping queue` line. This is support#6860: with
  Autoplay OFF on the Spotify account, a Soloist engine reports `paused` at the end of every item.
- `external_pause` (sets with a `spotify` provider, skipped elsewhere): 10 s into a track the test
  sends `pause` on the engine's own WebSocket, as the Spotify app would. The queue must stop within
  3 s (first queue update with a resume position) and go idle on item 1 with that position kept
  (support#6752).
- `last_track_ends_clean` (every set): one track of 1 to 4 minutes, seeked to 20 s before its
  end. The queue must go idle without a `paused` queue or player state, the capture must have no
  silence over 1 s until 3 s before the end and no sound from 5 s after it (a replay), and the
  server log no ERROR line since the play (#6860, #6667, #6222).
- `long_track_starts_fast` (every set): one track of 10 to 30 minutes (library first, else a
  `Shine On You Crazy Diamond` search), played from a stopped queue. The first non-zero sample must
  reach the capture within 3 s of `play_media` (an idle player writes zeros); the test waits up to 20 s so a slow start still reports its
  time. This is support#7205: ffmpeg read every fMP4 fragment of an Apple Music track before its
  first output, about 7 s at 814 s.
- `provider_reload` (every set, once): reloads every non-builtin music provider, which must be
  available again within 60 s and return `The Beatles` tracks from its own domain (#6119). A
  server restart would cut the tests container's network, which it shares with the server.
- `spotify_connect_plays` (sets with a `spotify` provider and the Spotify Connect plugin connected
  to the role's player, skipped elsewhere): waits up to 30 s for the plugin's device, named after
  `lab-<role>`, in the account's Connect devices, then plays a track of the set on it through the
  Web API (`PUT /v1/me/player/play` with the device and the track), as picking a song in the Spotify
  app with that device selected does. A transfer (`PUT /v1/me/player`) would move whatever the
  account played last, and a Soloist single-track run leaves a context no other device plays. The
  player must report playing and the capture must hear audio within 20 s. A stop of the player must
  then end the device's turn as the account's active Connect device within 10 s
  (`GET /v1/me/player/devices`, `is_active`; `released_s`), and a second start must be played and
  heard as the first (`start_again_s`). The plugin runs the Soloist build the server downloads, so
  the Soloist canary covers it as well. The Web API calls use the access token of the run's own
  Spotify provider, which the server keeps in memory only: the test runs a few lines inside the
  server process with Python's `sys.remote_exec` (a `docker exec` into the server container, which
  has `SYS_PTRACE` in music runs, as a host's Yama `ptrace_scope=1` allows the attach only with it),
  and they hand the token over an abstract unix socket in the network namespace the tests container
  shares with the server. The token is never logged or written to disk.

Music tests carry no area marker: their `area` property is `music_<provider>` of the account
set (`ACCOUNT_SET_PROVIDERS` in `labctl/areas.py`), passed as `LAB_ACCOUNT_SET`.

The tracks used (`tracks` or `track`), the boundary gap (`boundary_gap_s`), the stop latency
(`stop_s`), the start latency (`start_s`), the reloaded providers (`providers`), their time to available (`available_s`) and the Connect device (`device`) are
testcase properties in `junit.xml`, next to the checkpoints.

### Re-login

```
lab accounts reopen spotify-a [--ref dev] [--host-network]
```

starts a login instance on the set's existing golden, with the same options as `init` and the
same `password`. Redo the expired sign-in, then `lab accounts freeze spotify-a` again: it mints a
new token and leaves `lab.toml` as is. Reopen refuses while a run holds or waits for
`account:<set>`, and a music run on the set refuses while the set has a login instance.

### Remove a set

```
lab accounts remove spotify-a
```

stops the set's login instance if one runs, deletes `/srv/lab/accounts/<set>`, drops its line from
`lab.toml` and makes labd reread its lease names. It refuses while a run holds or waits for `account:<set>`.

## Media servers

`--providers jellyfin` or `--providers plex` runs that server next to Music Assistant, a throwaway container in the run's own compose project: it boots empty, scans a small library, is tested and goes with the run. Nothing stays up between runs, and it needs no account.

```
lab run --ref pr/<n> --providers jellyfin
lab run --ref pr/<n> --providers plex
```

The media library (`tones/media.json`, generated by `tones/media.py`) is 50 files, 8 MB. `music/` has 47 tracks: a two-disc album and a compilation tagged like the real releases, with their MusicBrainz ids, and an invented album without ids. `audiobooks/` has an invented audiobook of 3 chapters, for Plex only. Only names and ids are taken over, from the MusicBrainz core data (CC0); the audio is the lab's own tones, so a capture shows which track was played.

labctl sets the server up, adds the library and waits for the scan. Then bootstrap adds the provider through its own setup flow, and Music Assistant's library holds what the server has and nothing else.

Jellyfin: labctl completes the first-run setup with a password made up for the run (in `compose.yml` only, as the run's token). Jellyfin resolves no internet names, so it reports what the files say and nothing from online services; artists therefore have no MusicBrainz ids there.

Plex: the server has no Plex account and no password; the run's network is allowed in without signing in. Plex gets its MusicBrainz ids from plex.tv, also for files that are tagged with them, so a run needs internet and plex.tv. A library added before Plex has reached plex.tv is scanned without ids, so labctl first waits for the line about it in Plex's log, and stops with `plex got no answer from plex.tv` when it does not come. For a track Plex reports the release track id only. It lists the artists of albums, not those of a compilation's tracks. Music Assistant gets a provider instance per library, music and audiobooks.

The checks are in `scenarios/checks/media_server.py`: `library_syncs` (artists, albums, tracks, discs and the artists of the compilation), `ids_match` (each MusicBrainz id is stored as the type it is: a recording id is no release track id), `browses`, `track_plays` and, with Plex, `audiobook_syncs` (the author and chapters of the audiobook). A run takes about a minute. When `ids_match` fails at `server_reports_ids`, the server stopped reporting the ids; at any later step Music Assistant stored them wrong.

What the server itself reports. Every run keeps its listings in `media/`. To ask something else, keep a run up:

```
lab run --ref dev --providers jellyfin --keep
lab media get <run id> '/Items?recursive=true&includeItemTypes=Audio&limit=1&fields=ProviderIds'
lab release <run id>
```

For Plex the ids are in `'/library/sections/1/all?type=10&includeGuids=1'`: section 1 is the music library and 2 the audiobook library, type 8 is artists, 9 albums and 10 tracks.

`lab media get` only sends a GET, logs in by itself and prints the JSON answer without the run's password and token. A kept run holds its slot, so release it when done.

The images follow the newest stable release: the session template pulls them every night, and a run pulls its image when the copy is over a day old. `summary.json` names the version and digest a run used. `[images] jellyfin` or `plex` in `lab.toml` pins another one while a release is bad.

## Adding a player role

A role is `<kind>-<n>`, and Music Assistant must show it as an available player named `lab-<role>`. Bootstrap (`_wait_players`) and the `players` test fixture both find a role by that name, so a role that registers under another name fails the run. Verified flags for the existing roles are in [players.md](players.md); do not repeat them here.

1. Add the kind to `PLAYER_KINDS` in `labctl/config.py` and its provider domain to `PLAYER_DOMAINS` in `labctl/areas.py`. The domain becomes a valid `--providers` value and the kind part of the default list. Give it a journey in `scenarios/gate/test_player_kind.py` with a `provider_<domain>` marker, registered in `pyproject.toml`.
2. Add its compose service to `_player_service` in `labctl/runs.py`: image, command, mounts. The command must write 48 kHz 16-bit PCM to `/fifo/pcm`, in stereo or in the number of channels `FIFO_CHANNELS` gives its kind, take the name `lab-<role>` from the player's own flag or hostname, and use an identifier seeded by `run.identity_scope` and the role (see the uuid5 for DLNA and the MAC for Squeezelite): unique per run, stable per account set in a music run so the golden does not collect a player config per run. `render_compose` then adds the rest: a `<role>-pacer` sidecar that creates the FIFO and stamps what the player writes, a per-role FIFO volume, and a `depends_on` on the healthy pacer so compose stops the player first. If the player writes faster than real time, add the kind to `UNPACED_KINDS` so its pacer drains at the PCM rate. A player that writes its own capture, like Sendspin, gets its own branch in `render_compose` instead.
3. Teach `labctl/bootstrap.py` about the provider: add `<kind>: <provider domain>` to `PROVIDER_DOMAINS` when the provider needs no setup values. Anything more, such as MPD's manual host list or a rename to `lab-<role>`, goes in `_add_player_providers` or a step of its own next to `_name_mpd_players`. Bootstrap already sets players with volume control to 100, because several providers start low enough to put the tone under the analyzer's silence floor.
4. Rebuild the players image when the role needs a new binary (add the package to `images/players/Dockerfile`) and after any change to the pacer, the MPD pipe copier or the Sendspin client, which the image installs as a copy and does not reload.

```
ssh lab 'cd /srv/lab/src && docker build -f images/players/Dockerfile -t lab/players:latest .'
```

5. Run the smoke test on the new kind. It is parametrized over every role, so no test change is needed. The capture must show tone `a1t1` at about -12 dB after play and silence within 2 s after stop.

```
lab run --ref dev
```

6. Add the verified command, provider setup and dead ends to `docs/players.md`, and extend the compose rendering tests in `tests/test_runs.py`.

## Adding a check

A check is one behaviour of the server, checked on one role or device, in a module of `scenarios/checks/`. Tests call checks; they do not hold the logic themselves.

- Signature `@check` + `async def <name>(ctx: CheckContext, role: str) -> None` (`device: str` for bench checks). `@check` from `scenarios/checks/context.py` names the checkpoints of its steps `<name>.<step>`.
- Wrap each phase in `with ctx.step("<step>", ISSUES):`, where `ISSUES` is a module constant with the support issues and PRs the check guards, such as `("#6860",)`. A failure records `failed_checkpoint` and adds the checkpoint to the error.
- Whatever the check starts, it stops in a `finally`, so a failed step does not leave a player playing into the next test.
- Timeouts and tolerances are module constants. Give each one that is not self-explanatory a one-line comment with the why, such as a measurement or the server behaviour it allows for.
- Record measurements with `ctx.record_property("<name>_s", value)`; the role is already in the node id.
- Give every check one deep test of its own in `scenarios/deep/test_<area>.py`, a one-liner on the area's roles via `pytest.mark.roles(*AREA_ROLES["<area>"])` (bench checks get a test in `scenarios/bench/`, music checks in `scenarios/music/`, media server checks in `scenarios/media/`). Gate journeys in `scenarios/gate/` chain checks on the same roles.
- New roles for an area go in `AREA_ROLES` in `labctl/areas.py`, not in a test's marker.

Two unit tests enforce this: `tests/test_scenario_coverage.py` fails on a check without `@check` or without a deep, bench, music, media or smoke test that calls it, and `tests/test_gate_roles.py` fails when a gate module asks for roles outside `gate_roles` of its area.

## Known reds

A known red is a step that fails every time for a known reason that waits on a fix elsewhere, such as a bug in a player library. Listed in `scenarios/known_red.toml`, it no longer fails the gate, is not rerun, stays out of the flake ledger, and the test goes on with its next check.

Add an entry only for a step that fails steadily and whose cause is known and tracked elsewhere:

```
[[known_red]]
step = "next_drops_previous.next_heard"   # <check>.<step>
role = "airplay-1"                        # optional: role or device id the test runs on
account_set = "spotify-a"                 # optional: account set of a music run
since = "2026-10-30"
note = "libraop warm skip ..., philippe44/libraop#60"
```

An entry applies when its step matches and every filter it gives matches. When the step fails an assertion, the step records `known_red`, `known_red_note` and `known_red_error` (the first line of the assertion) and its check ends: the steps after it in that check do not run, the check's own cleanup does. Any other error in the step, a timeout or `pytest.fail` (such as a tone that is never heard) stays a real failure. A test that hit a known red and otherwise passed is reported as xfail (`<skipped type="pytest.xfail">` in `junit.xml`). A test that also fails elsewhere is a normal failure and is rerun.

`lab run` and `lab summary` print one line per known red, `KNOWN <node id>  checkpoint <step>  <error>  (<note>)`, and count them in the area line or after `green (...)`. When a listed step passes, the step records `known_red_passed` and both print `KNOWN RED PASSED <node id>  checkpoint <step>: remove it from scenarios/known_red.toml`. Remove the entry then, so the step guards again.

In `lab flakes`, `steady red` lists the checks that failed twice: a server regression, or a candidate for an entry once its cause is known and tracked. `flaky` lists the checks that passed on their rerun.

## Hardware

Real speakers on the bench join a run with `--providers <device id>`, or `--providers devices` for all of them; a device runs once over each protocol it speaks, see below. Each run leases its devices exclusively, so a second run asking for a busy device queues while runs on other devices go ahead.

Prerequisites:

- The devices are on the lab network.
- Each device has an entry in `[devices]` in `config/lab.toml`: `<kind>-<n> = { providers = ["<MA provider domain>", ...], name = "<player name in MA>" }`, see `config/lab.example.toml`. `providers` lists every protocol the device speaks, its native one and the ones the server links into its player, such as `["wiim", "airplay", "dlna", "chromecast"]`; `provider = "<domain>"` is the one-provider form, and next to `providers` it must name one of them. A player is the device when its name equals `name` and its provider is one of those domains, an instance of one (`<domain>--<id>`), or one of its output protocols. The kind is free text but not a virtual player kind. Run `lab reload` after a change, so labd knows the device's lease name.
- `[hardware]` in `config/lab.toml` describes the macvlan network. The example's IP plan: subnet `10.50.0.0/24`, gateway `.1`, VM `.10`, shim `.11`, containers `.32-.63` (`ip_range`), outside the DHCP pool.
- Optionally, devices on switchable power sockets, see Power below.
- A device that plays only once paired, such as an AirPlay device that asks for a PIN, needs a stored pairing, see Pairings below.
- An Apple TV with AirPlay speakers as its audio output is a home theater set, an entry of its own, see Apple setups below.

```
lab hw init      # once per VM: shim files under /etc/systemd/network, networkctl reload, docker network lab-hw
lab hw status    # checks the shim link is up and the network has the configured parent; lists the registry and each set's state
```

`lab hw init` writes only files whose content changed and skips the network when it exists, so it is safe to repeat. To change the IP plan, remove the network first (`docker network rm lab-hw`, no run may be up) and run `lab hw init` again; `lab hw status` does not compare the network's addresses with `[hardware]`. A macvlan container cannot reach its host's parent address, so the VM gets the `lab-shim` interface with its own /32 and a route to the container range. A device run does the same checks before leasing and asks for `lab hw init` when one fails.

In a lab v2 session, the host's `lab-session` helper sets up the shim and `lab-hw` when it creates the container, on the container's `eth0` in the session's own /29: session n gets the n-th block from `LAB_RUN_START` in the bench config, its first address is the shim and the rest go to run containers. It writes them to `/etc/environment` as `LAB_HW_<KEY>` for each `[hardware]` key, which override the table, so a session needs neither `[hardware]` nor `lab hw init`; the container's `lab-shim.service` sets the shim up again after a reboot (`sudo systemctl restart lab-shim` restores it). A session's /29 gives 7 run addresses (6 for a block that ends at .255, the broadcast address, such as session 16's in the example), and a device run takes 3 plus 1 per Sendspin role, plus 1 for the audio source in a run over `chromecast` or `sonos`; its recorders take none.

What a device run changes:

- The whole compose project joins the shared macvlan network `lab-hw` (external, so `docker compose down` leaves it). Several runs share that network, and Docker's DNS would answer a plain service name such as `ma` with any run's container, so every service also answers to `<project>-<service>` (`lab-<run id>-ma`) and the run's own containers use those names (`LAB_MA_URL`, Sendspin's `--server`, `LAB_RADIO_URL`).
- Virtual player providers other than `sendspin` are refused: AirPlay, DLNA and the others are discovered over the network, and two device runs would see each other's `lab-<role>` players. A music provider next to devices gets its own run after the device run, without the devices: the bench scenarios run on a fresh data dir, and bootstrap would otherwise write a device provider into the frozen account set.
- The server publishes no port. The VM reaches it at its container address (`docker inspect` of the `ma` container), and the server discovers the devices on the LAN.
- The tests container gets `LAB_DEVICES` (registry entries of the leased devices) and `LAB_MEMBERS` (those of the members of a home theater set), and pytest runs `-m "(bench) and not on_demand"`, or `-m "(smoke or bench) and not on_demand"` when `sendspin` players are listed too: the play and stop test in `scenarios/bench/test_play_stop.py` (playing after play, idle after stop, on every leased device), the bench journeys, the state checks, the Apple setup checks (see Apple setups below) and, in a run over `chromecast` or `sonos`, the live source check of [players.md](players.md#bench-devices). The state checks include one server restart, so a device run takes about 19 min for five devices. With `--on-demand` the run leaves out the `and not on_demand`, and its tests container also gets labd's socket at `/labd.sock` and `LAB_BROKER_LEASE`, the run's lease, which its scenarios power-cycle devices under. labd refuses a socket that also feeds a device of another lease, a sibling run in the same session included.
- One run per protocol: `--providers wiim-1,homepod-1` with the example registry starts the runs `bench <ref> homepod-1,wiim-1 airplay`, `bench <ref> wiim-1 dlna` and `bench <ref> wiim-1 wiim`, in protocol order, each under its own lease. Each run sets up every provider of its devices, waits until the server has linked them into each device's player, and then pins the player's output (`preferred_output_protocol`) to the run's protocol: `native` when that is the device's native protocol, else the output over it. `test_output_protocol` checks the device then plays over it (`active_output_protocol`). A device without audio over the run's protocol, such as a speaker its `wiim` provider only controls, skips its tests in that run. A `devices` marker selects a test by the run's protocol.
- `test_bench` adds group skip to the lowest-named device that keeps a group on the run's protocol, can group (`set_members`) and lists another leased device in `can_group_with`, with the first such device, and records the pair as `group_pair`. A device keeps its group on the run's protocol when that is its own protocol (`native`), or when it has no own protocol and the run's protocol groups by itself: AirPlay does, Cast and DLNA do not, so a speaker with only AirPlay and Cast leads in an AirPlay run and not in a Cast run. Speakers with their own multiroom, such as LinkPlay, group on it whatever output the run pinned, so they lead no pair in a run over another protocol of theirs. While grouped, the member has to play over its pinned output (`active_output_protocol`, recorded as `member_active_output_protocol`; a member that follows its leader natively reports none). A member without an output over the run's protocol, such as a speaker its `wiim` provider only controls, is not checked and records why as `member_output_skipped`.
- Each device adds a `device:<id>` lease. Gates and `--deep` do not collect `bench` scenarios, so `--areas`, `--all` and `--deep` refuse devices.
- The run records what the bench hears of its devices: an Apple TV's HDMI, and in a session the room microphone, see Listening below.

Without `sendspin` in `--providers` the device run has no virtual players. A run over `chromecast` or `sonos` boots the audio source `source-1` for the live source check: those speakers take a live source in FLAC only as live HLS.

### Power

A bench owner can put devices on switchable power sockets, so they are off while nobody uses them. labd switches them on and off by running `/etc/lab/power on|off <socket>` on its own host (`lab-control` on a lab v2 bench); how that switches a socket is up to the owner. `[power]` in `lab.toml` turns it on:

```toml
[power]
idle_off_min = 30   # a socket goes off after this long without a lease on any of its devices
boot_s = 90         # a device counts as ready this long after its socket went on

[devices]
wiim-1 = { provider = "wiim", name = "Office WiiM", power = ["4"] }
sonos-1 = { provider = "sonos", name = "Office Sonos" }   # no power: always on, never switched
sonos-2 = { provider = "sonos", name = "Desk Sonos", power = ["5"], probe = "192.0.2.10:1400" }
```

- `power` lists the sockets a device needs, as ids labd passes to the command as they are. A device may need several sockets (a stereo pair), and one socket may feed several devices (a USB charger). `power` without a `[power]` table is a config error. `lab reload` picks up a change, and `lab hw status` lists each device's sockets.
- `probe` is an `ip:port` where the device accepts TCP connections while it has power, such as a Sonos's port 1400. A power cycle checks there that the sockets really switched, see below; a device without one is not checked. A device on several sockets answers its `probe` through the first one: a stereo pair lists the socket of the HomePod at its `probe` first.
- When a lease with `device:<id>` is granted, for a session or a run, labd switches on every socket of its devices that it does not know to be on. The lease holds the device from then on, but its holder waits until all those sockets have been on for `boot_s`, counted from when the command finished: `lab run` prints `devices powered on, waiting <n> s for them to boot`, and a session gets `booting {in_s}` before `ready`. A device that is on already costs no wait.
- A socket goes off once no granted lease has held a device on it for `idle_off_min`. labd cannot read a socket's state. After a restart it switches the sockets of the leases granted before it on again, so their devices count as booting once more, and it counts every socket as just used, so nothing goes off right away and an unused socket goes off after the idle time.
- `lab hw power-cycle <device> [--socket <id> ...]`, in a session that holds `device:<id>`: labd switches the device's sockets off, or only those `--socket` names, waits until every device whose first socket went off and that has a `probe` stops answering it, and switches them on again 5 s later; the command returns once `boot_s` has passed and the device answers its `probe` again, which it skips when the device's first socket stayed on. Use it to recover a hung device, or to test how MA handles a device that drops and comes back; `--socket` cuts one speaker of a pair. A device without `power` that has USB gets its chip reset instead (see Firmware below). A device without `power` or USB, a socket it is not on, and a socket that also feeds a device another lease holds, or one labd keeps blocked while it checks its firmware (see Firmware below), are refused. A failing command fails it, and so does a device that still answers its `probe` 20 s after the off (labd switches the sockets on all the same) or does not answer it within 60 s after `boot_s`.

The command runs as labd's user (`lab`) and exits 0 once the socket is switched, or once the system that switches it has accepted the request; on a failure, its stderr goes to labd's log. labd kills it, with any process it started, after 30 s, and never holds up other requests for it: a failure or timeout is logged as a warning and the lease goes ahead, and labd sends a failed command again a minute later while it is still wanted: an `on` while a lease needs the socket, an `off` while none does. It must be idempotent: labd switches on a socket it does not know to be on, which may be on already. It sits outside the lab config on purpose: `lab.toml` is on the volume every session can write, so the command must accept only the bench's own socket ids. For example, through a webhook of a home automation system:

```sh
#!/bin/sh
# /etc/lab/power: switch socket $2 on or off ($1)
case "$1 $2" in
  "on "[1-6] | "off "[1-6]) ;;
  *) echo "no socket $2 to switch $1" >&2; exit 2 ;;
esac
exec curl -fsS --max-time 10 -X POST -H 'Content-Type: application/json' \
  -d "{\"socket\": \"$2\", \"state\": \"$1\"}" https://automation.example/api/webhook/lab-power
```

A webhook only tells labd that the request arrived: Home Assistant answers one before its automation runs, also while that automation is not loaded yet because Home Assistant is starting, and the automation skips a switch that is unavailable without an error. A socket that did not switch then goes unnoticed, except in a power cycle that probes a device on it, which then fails; `lab hw power-cycle <device>` switches it again.

### Pairings

A device that plays only for a server it is paired with, such as an AirPlay device that asks for a PIN, stays unavailable in a run's fresh server. The bench owner pairs it once and stores the result in a pairing file; `pairing` in the device's entry names that file, and every run that leases the device starts its server with the pairing:

```toml
[devices]
tv-1 = { provider = "airplay", name = "Office TV", pairing = "/srv/lab/secrets/tv-1.json" }
```

The file holds what the server itself stores for a paired device, in its own terms:

```json
{
  "server_id": "<32 lowercase hex characters>",
  "setup_data": {
    "<protocol id>": { "<setup data key>": "<value>" }
  }
}
```

- `server_id` is the server id the device was paired under; the run's server takes it instead of a fresh one, because AirPlay pairs a device with an identity the server derives from its server id. Make one with `python3 -c 'import uuid; print(uuid.uuid4().hex)'` before pairing.
- `setup_data` holds, by protocol id, what the server stores under `player_protocols/<protocol id>/setup_data` in `settings.json`, such as `airplay_credentials`. The lab writes it there before the server boots, and the server completes the protocol's record once it discovers the device. An AirPlay protocol id is `ap` and the device id the device announces, lowercased and without colons.
- An AirPlay device pairs the way the server's own setup flow does it, with the cliairplay the lab caches under `cache/cliairplay/<version>/` in the lab root: `cliairplay --pair-setup --client-name "Music Assistant" --port 7000 --dacp <first 16 characters of server_id, uppercased> <device address>` asks for the PIN the device shows and prints `CREDENTIALS: <hex>`, its `airplay_credentials`. 7000 is the usual AirPlay port; a device that announces another one for `_airplay._tcp` pairs on that.
- Devices paired under different server ids cannot share a run: `lab run` refuses them before leasing, as it does a pairing file that does not load.
- The file holds credentials: keep it in the secrets dir, mode 600. The lab names the file and its keys in errors, never a value, and writes the values only into the run's data dir (`runs/<run id>/data/settings.json`), which `lab gc` deletes with the run.

### Apple setups

An Apple TV and a HomePod stereo pair give three setups to test, each with its own `--providers` value:

| Setup | Run | Book |
|---|---|---|
| The Apple TV on its own speakers | `lab run --ref <ref> --providers appletv-1` | `device:appletv-1` |
| The HomePod pair on its own | `lab run --ref <ref> --providers homepods-1` | `device:homepods-1` |
| The HomePods as the TV's audio output, a home theater set | `lab run --ref <ref> --providers hometheater-1` | `device:appletv-1 device:homepods-1` |

The set is a `[devices]` entry of its own, with `members`, the TV first, and `name`, the player name of the coupled set in MA:

```toml
[devices]
appletv-1 = { provider = "airplay", name = "Office", pairing = "/srv/lab/secrets/appletv-1.json", deviceids = ["<TV device id>"], remote = "/srv/lab/secrets/<file>.json", capture = "hw:CARD=<card>,DEV=0" }
homepods-1 = { provider = "airplay", name = "HomePods", deviceids = ["<HomePod 1 device id>", "<HomePod 2 device id>"], input = "mic:1" }
hometheater-1 = { provider = "airplay", name = "Home Cinema", members = ["appletv-1", "homepods-1"], input = "mic:1" }
```

- `deviceids` are the AirPlay device ids a member announces as `deviceid` in its `_airplay._tcp` TXT records, one per speaker. The lab finds the members by them, not by address: a HomePod of a pair may change its address. The set gets those of its members, the TV first.
- `remote` names the lab's own remote pairing with the TV, independent of the one MA uses: a JSON object with the pyatv credentials of the TV's Companion and AirPlay protocols under `companion` and `airplay`. Pair each once with pyatv, such as `atvremote --id <TV device id> --protocol companion pair`, and store the credentials it prints; pyatv's pair-setup needs `srptools` 1.0.1, connecting works with the current release. The file holds credentials: keep it in the secrets dir, mode 600. The lab names the file and its keys in errors, never a value.
- `capture` is the ALSA capture device the TV's HDMI goes into. tvOS ignores `menu` and app launches while no HDMI sink is present, so the lab records the card's audio into nothing from a few seconds before it wakes the TV until the keys are done; without a recording the keys change nothing. A session that holds `device:appletv-1` gets the card's nodes through `/etc/lab/devices` (see Sessions). A TV on a display needs no `capture`.
- To see the TV's screen, `lab hw screenshot appletv-1` in a session that holds `device:appletv-1` writes one frame of the card's picture as a JPEG and prints its path: `appletv-1-<UTC time>.jpg` in the current directory, or `--out <file>`. It needs the card's video device in `/etc/lab/devices` (see Sessions).
- The set has no lease name of its own. A run of the set leases its members, starts its server with their pairings and powers their sockets. It runs the bench scenarios once, over `airplay`, on the one player `name`. `devices` and `devices:<domain>` never select the set, and a run of the set next to one of its members is refused.

Next to the bench scenarios, `scenarios/bench/test_apple.py` checks what the server promises for each setup: the pair and the set are each one multi-channel player with a stereo layout, and no other player has the AirPlay protocol of one of their `deviceids`; the Apple TV, alone or as the set, powers off on command and wakes when it is played to; and the set on "Play on HomePods only" has no power control and plays, and plays on with power control back when the option goes off. Each test skips on the setups and devices it does not cover. Where the run records what hears the device (see Listening), they listen too: the Apple TV's wake has to come out of its HDMI, the set's wake and its play on HomePods only have to be heard on the set's `input` with the TV's HDMI silent, and the play after a power loss has to be heard.

On demand, `test_speaker_power_loss` cuts the power of one HomePod of the pair while the pair, or the set, plays:

```
lab run --ref <ref> --providers homepods-1 --on-demand -k power_loss      # or hometheater-1
```

It cuts the pair's first socket, the one of the HomePod at its `probe`, through labd, and checks that the queue leaves playing, and that once the HomePod booted the player is available again and plays; see [players.md](players.md#bench-devices). It needs a pair on two or more sockets, as `power = ["1", "4"]` on the bench: socket 1 feeds that HomePod alone, socket 4 the other HomePod, the TV and three other devices. A pair on one socket, or whose first socket also feeds another device of the run, skips it. The test takes about 2 min.

Coupling. The lab couples and uncouples the set the way a person does: it wakes the TV over Companion and walks Settings > Video and Audio > Audio Output to the HomePods' row under HOME CINEMA. Selecting that row toggles the HomePods as the TV's output, so the same keys couple and uncouple. It verifies the result in the TXT records, which needs no credentials:

- coupled: the TV has `psgtp=1`, `pgmid=0` and a `psgid`; each HomePod has the same `psgid`, `psgtp=1` and a `pgmid` above 0. The TV's `gpn` becomes "Home Cinema".
- uncoupled: no record carries `psgid` or `psgtp`, and each HomePod's `gid` starts with its `tsid`, the pair's own group. A member without a record, such as one whose socket is off, does not count against it while another member has one.
- anything else is unknown, such as TV Speakers picked by hand on a coupled set. One toggle takes that back to uncoupled.

A toggle takes about a minute: 55 s of keys, and the records follow within 11 s. Coupling reads the state, toggles only when needed, waits up to 60 s for the records and reads again; after two toggles it gives up with an error that lists the TXT keys it saw. A run of the set couples it before the server boots and uncouples it after the teardown, also after Ctrl-C, so it costs about two minutes. If the uncouple fails, the run still writes `summary.json`, then fails and names `lab hw uncouple <set>`. With `--keep` the set stays coupled until `lab release <run id>`, which uncouples it after the teardown while the run's hold lasts; after the hold expired a later run may hold the members, so the set stays as it is.

Every other run with a member among its devices reads the state before the server boots. A set that is not uncoupled is uncoupled first when the run leases all its members, as `--providers devices` does; any other run fails before it boots with the command that fixes it.

```
lab hw status                    # the set's members and state: coupled, uncoupled or unknown
lab hw couple hometheater-1      # in a session that holds all members
lab hw uncouple hometheater-1
```

A lab left coupled: book all members, run `lab hw uncouple hometheater-1` and check `lab hw status`. A `recording hw:... failed` error means the session cannot record the capture card (`arecord -l` lists it); nothing toggles until it is back. The card can hang off USB: `lsusb` on the bench host then lacks `2b89:5854` and `dmesg` shows errors -71, -110 and -62 for its port. A port reset does not bring it back, a replug on the bench host does. A HomePod can drop off the network after an uncouple, with no ping and no TXT record, which `lab hw status` does not count against uncoupled. `lab hw power-cycle homepods-1` brings it back; on the bench that also cuts socket 4, and with it the TV and three other devices.

A tvOS update can move the rows of Settings. Automatic updates are off on the bench TV, so this happens only when the bench owner updates it. The key path is `TOGGLE` in `labctl/hometheater.py`, recorded on `TVOS_VERSION`. Each step in Settings first presses `up` past the top of its list and then `down` to its row, so it does not depend on where the focus was left. After an update, count the rows again on a display or with `lab hw screenshot appletv-1`, update the steps and `TVOS_VERSION`, and check both directions with `lab hw couple` and `lab hw uncouple`. The first step picks the leftmost profile on the profile picker the TV shows after a longer standby; on the Home screen it opens a splash that the next step covers. Never start with `menu` or `home`: on the picker they start a screensaver that nothing dismisses.

To reproduce a user's setup:

1. Ask which of the three it is (on the TV, Settings > Video and Audio > Audio Output shows the HomePods under HOME CINEMA when they are its output) and which tvOS version the TV runs.
2. Book its devices from the table and run its `--providers` value on the user's ref, with `--keep` to poke at the server.
3. `lab release <run id>`, and check that `lab hw status` shows the set uncoupled.

### Listening

A device run hears its devices instead of only trusting what the server reports: next to the captures of its players, it records the bench's sound cards, and `test_heard` checks that a device's recording hears it play and then stop.

What a run records, each as a capture of its own in `captures/`:

- the `capture` of every device it leases, the HDMI capture card of an Apple TV, in stereo under the device id (`appletv-1`); a run of a home theater set records its TV's.
- each microphone or line input of `[inputs]` that its session holds along with `audio`, in mono under the lease name with `-` for `:` (`mic-1`). The run adds the input and `audio` to its own lease, so the session's runs take turns on them. A run outside a session, or in one without `audio`, records no input.

```toml
[inputs]
"mic:1" = { capture = "plughw:CARD=Interface,DEV=0", channels = 8, channel = 1 }
"line:1" = { capture = "plughw:CARD=Interface,DEV=0", channels = 8, channel = 3 }

[devices]
edifier-1 = { providers = ["wiim", "airplay", "dlna"], name = "EDIFIER MS50A 6C54", input = "mic:1" }
```

- An `[inputs]` key is a microphone or line input of `[bench]`. `capture` is the ALSA capture device it comes in on (`arecord -l` lists them in a session that holds `audio`); the recorder reads S16_LE at 48 kHz, so an interface that captures another format, such as 24-bit in S32_LE, goes through `plughw:`, which converts, `channels` that device's channel count as `arecord -D <device> --dump-hw-params` reports it (default 1), and `channel` the input's own channel of it (1-based, default 1). The inputs of one device, such as an audio interface's, agree on its channel count and each have a channel of their own.
- `input` on a device names the input that hears it: `mic:<n>` for a speaker in that microphone's room, or the `line:<n>` its output is wired to. A home theater set has its own, the microphone that hears its speakers. A device without a speaker of its own, such as a streamer whose line out goes nowhere, has none.

Each ALSA device a run records gets one sidecar, `<name>-recorder` after its first recording, on the players image; it runs `labctl.pacer --alsa <device>` from the run's copy. `arecord` reads all of the device's channels at 48 kHz S16LE, and the pacer writes each input's channel into a capture of its own and a device's capture with all of them, stamped like a player's capture, each chunk at the time its first frame came in. Of an interface it writes only the channels of the inputs the run holds. It gets the session's `/dev/snd` and no network, so it takes none of the session's run addresses. `players.log` has its exit status and `arecord`'s errors. As for the players, a finished run keeps a recording only for a failed test that used it, or a failed test of the device it is named after.

The recorders start with the run and stop at its teardown: the HDMI recorder starts after a set is coupled and stops before it is uncoupled, so it never holds the card while coupling records it. A run kept with `--keep` stops its recorders when it returns, which keeps their captures, saves the disk and frees the card for `lab hw couple` and `lab hw uncouple`. To listen again in a pytest rerun on the kept run, `docker compose -p lab-<run id> start <name>-recorder` starts a recorder anew, with fresh captures.

`test_heard` in `scenarios/bench/test_play_stop.py` listens to a device on its own capture when it has one, else on its `input`; on a home theater set, its TV's capture has to stay silent meanwhile, as the set plays on its speakers. It skips a device without either (`no input hears <device>`) and one whose input the run does not record (`the run records no mic:1`), as in a session without the microphone. A recording that is missing, stopped or wrote nothing for 2 s, such as when its sound card went away or hangs, fails it with `no recording <name>`: a fault of the bench, not of the server; for the HDMI card see Apple setups. What it asserts and the levels it measured are in [players.md](players.md#bench-devices).

A microphone hears a speaker at volume 2 far below the -60 dBFS under which the oracle takes a player's capture for silent, and under the room's own noise. So the check does not go by level: it compares the level at the tone's frequency (`a2t4`, 1324 Hz, clear of the hum's harmonics) with the median of the spectrum within 250 Hz of it (`Capture.narrowband`), and hears the tone once it stands 15 dB out for 6 windows of 4096 samples in a row (0.51 s). A sound of the room can stand that far out at the tone's frequency, but briefly: in 24 runs of the room microphone (2026-12-15 to 21) for at most 4 windows in a row, while a device's tone holds for seconds. Music played in the room held it longer, so keep the room free of music while a run listens. Counting a single window made a clink 5 s after a stop fail `silent_after_stop` (run 20261218-063224-e283) and one before the tone started fail `heard` on the Nest Hub (run 20261218-090830-fbae). It sets the device to volume 5 while it listens, and back to 2 after. On the UMC1820 (2026-12-17) every speaker stood 31 to 50 dB out at volume 5 on the ECM8000 and every line input 31 to 54 dB, with the Edifier over AirPlay as the exception that plays far too loud (`docs/players.md`).

### Firmware

A session can put its own firmware on an ESPHome device it holds, such as a Voice PE with a build of a firmware PR, and labd puts the device's stock firmware back once the session is done with it. Such a device needs three things: `esphome = "<host>"` in its `[devices]` entry, the address of its ESPHome API and OTA; its API key in `secrets/esphome-<host>.key` under the lab root, as the HAOS template's devices have (see HAOS); and its stock firmware pinned on labd's host:

```
sudo -u lab env LAB_CONFIG=/srv/lab/lab.toml /opt/lab/.venv/bin/labctl firmware pin vpe-1 \
  https://github.com/esphome/home-assistant-voice-pe/releases/download/26.11.0/ha-voice-8mb-esp32s3.ota.bin \
  c70d679550e8373e582a553f2792b2e535c18c52fdf5b2c7e050b39424d619a6
lab flash device:vpe-1 https://example.com/my-build.ota.bin    # in a session that holds device:vpe-1
lab hw restore vpe-1                                           # after a failed restore
```

- `labctl firmware pin <device> <url> <sha256>` downloads the ESPHome `.ota.bin`, checks its sha256 and that it carries ESPHome's build time, writes it to `/etc/lab/firmware/<device>.bin` with its pin `<device>.json`, and makes labd reload. `/etc/lab` is outside the volume the sessions share, so no session can change what labd puts back. Pin again to move to another version; remove both files and run `lab reload` to stop, which also lets go of a device a failed restore left blocked.
- `lab flash device:<id> <file or URL>` works only in a session that holds the device. It reads the image (a file in the session, or a URL), and labd uploads it over ESPHome's OTA (port 3232, no password), or writes it over USB when that upload fails and the device has USB (below), waits up to 120 s until the device answers on its API with the image's build, and prints the builds it ran and runs, such as `26.11.0, ESPHome 2026.11.0b4, built 2026-11-13 21:34:54 +0000`. A device that gets a reset or loses power within a minute of an OTA flash boots its previous firmware again, so wait a minute before power-cycling it; a flash over USB has no such wait. It refuses a device without pinned stock firmware, an image without ESPHome's build time (by which the lab tells that the device runs it) and, unless `--force`, an image for another chip, flash size or project than the stock one. The lab builds nothing: the image comes from a firmware PR's CI or a build in the session (below).
- When the last lease on a device with pinned stock firmware ends, labd blocks the device before anyone else gets it and asks it for its build. When that is the stock image's build, it lets it go; otherwise it flashes the stock image, keeps the device blocked 65 s after it answers with the stock build and checks its build again, in up to 3 tries 60 s apart. ESPHome keeps an image from an OTA update only once it ran a minute (`safe_mode`'s `boot_is_good_after`); a reset before then boots the previous one. A check that finds another build counts as a failed try. A session or run that asks for the device meanwhile waits in the queue, and `lab status` shows the step. After 3 failed tries the device stays blocked, `lab status` says why, and `lab hw restore <id>` tries again and returns once it runs its stock firmware. A restart of labd checks a blocked device again. A blocked device keeps its power sockets on.
- A build is told apart by the build time ESPHome stamps into the image, which the device reports as its `compilation_time`. Images of one release built together share it, such as the VPE's 8 MB and 16 MB images; only the chip, flash size and project check of `lab flash` keeps those apart.
- Only an image with ESPHome's OTA, whose API takes the lab's key, can be undone over the network. A device whose image takes no OTA upload gets the stock image over USB, if it has USB; without, it stays blocked until the bench owner flashes it by hand.

labd flashes and resets a device over USB on the bench host when its `device:<id>` line in `/etc/lab/devices` (see Sessions) is a `/dev/serial/by-id/` link, at most one per device:

```
device:vpe-1 /dev/serial/by-id/usb-Espressif_USB_JTAG_serial_debug_unit_<mac>-if00
device:aux-1 /dev/serial/by-id/usb-1a86_USB_Single_Serial_<serial>-if00
```

- OTA goes first, for `lab flash` and for the stock firmware at the end of a lease alike. When the upload fails (refused, timed out, an OTA error), labd reads the device's partition table over USB and writes the image to the app partition the bootloader boots with blank otadata: the factory app when the table has one, else `ota_0`. It refuses an image larger than that partition, blanks otadata and resets the chip into the image. The other partitions stay, NVS with the WiFi and the API key among them, so the device comes back on the network and labd checks its build on its API, as after an OTA upload.
- `lab hw power-cycle <device>` of a device without `power` resets its chip, as its reset button does; it cuts no power. It returns once the device answers its `probe`, when it has one.
- The host's `lab-usb` helper (`deploy/v2/lab-usb`) does the work as root, with upstream `esptool` 5.7.0 in `/opt/esptool` (Debian's lacks the flasher stubs of the ESP32 and ESP32-S3), at 460800 baud on a USB-UART, one command at a time per device; esptool resets the chip into its bootloader and out again around each. labd reaches it through `/etc/lab/usb` in `lab-control`, as it switches power through `/etc/lab/power`, with an ssh key of its own that may run nothing else. `setup-pve.sh` installs that `esptool`, and `setup-lab-control.sh` the helper, the key and `/etc/lab/usb`. Without `/etc/lab/usb` or a link for the device, labd has no USB for it and reports the OTA failure.
- A session that holds the device gets its serial node too. A program there that keeps the port open, such as a serial log, can make a USB flash or reset fail, so close it first. The stock firmware goes back after the session's container is gone.

A session builds firmware with ESPHome itself, on the bench's build cache `/srv/lab-cache`: a volume of its own on the host, which `setup-pve.sh` makes with `LAB_CACHE_GB` and every session mounts at that path. ESPHome keeps its ESP-IDF toolchains and ccache there (`ESPHOME_ESP_IDF_PREFIX`) and its build directories and downloaded components (`ESPHOME_DATA_DIR`); pip keeps its downloads there, and each ESPHome version its own install, so only the first build with a version installs ESPHome and its toolchain. The sessions share these directories, so a lock in the cache runs one build at a time. The Voice PE's stock firmware, from its release tag with the ESPHome version and project version of its release:

```
flock /srv/lab-cache/esphome.lock bash -s <<'EOF'
set -euo pipefail
esphome=esphome==2026.11.0b4    # or git+https://github.com/esphome/esphome@<commit>
cache=/srv/lab-cache/esphome
export ESPHOME_DATA_DIR=$cache/data ESPHOME_ESP_IDF_PREFIX=$cache/idf PIP_CACHE_DIR=$cache/pip
venv=$cache/venv/${esphome//[^[:alnum:].=-]/_}
[ -x "$venv/bin/esphome" ] || { python3 -m venv --clear "$venv" && "$venv/bin/pip" install -q "$esphome"; }
rm -rf ~/vpe ~/ha-voice-8mb.ota.bin
git clone -q --depth 1 -b 26.11.0 https://github.com/esphome/home-assistant-voice-pe ~/vpe
sed -i 's/version: dev/version: 26.11.0/' ~/vpe/home-assistant-voice.8mb.yaml
"$venv/bin/esphome" compile ~/vpe/home-assistant-voice.8mb.yaml
cp "$ESPHOME_DATA_DIR/build/ha-voice-8mb/build/firmware.ota.bin" ~/ha-voice-8mb.ota.bin
EOF
/opt/lab/.venv/bin/labctl flash device:vpe-1 ~/ha-voice-8mb.ota.bin
```

On a bench NUC the first build takes about 10 minutes and leaves 3.2 GB in the cache; the same build again takes 26 s, one with another ESPHome release under 3 minutes, and one without its build directory 82 s, from ccache. The image is copied out of the build directory under the lock, as the next build reuses that directory. The block runs in the session, so it calls `labctl` itself (`lab flash` from your machine does the same). The YAML takes its `voice_kit` component from the firmware repo's `dev` branch, so a rebuild of a tag is close to the release, not identical to it. For a firmware PR, clone its branch and point that `voice_kit` source at the clone (`type: local`, `path: esphome/components`). For an ESPHome fix, name a commit rather than a branch, as each value of `esphome` keeps its first install, and remove the YAML's own pinned source of any component the fix touches, or that source overrides it. Nothing prunes the cache; when it runs full, remove what is no longer needed under `/srv/lab-cache/esphome` while holding the lock.

## Maintenance

Old runs and worktrees. `lab gc --days <n>` deletes run directories whose mtime is older than `n` days (it chowns each one back to `lab` first, because kept or failed runs leave root-owned files), then removes every worktree under `refs/` that no account login instance and no run that is not torn down yet uses (teardown writes the run's `ma.log`, for a kept run that is `lab release`); the next run recreates what it needs. It does that under the refs lock (`refs/.lock`), which runs and login instances hold from checkout until their `run.json` exists, and a gate's rerun while it recreates its first run's worktree and writes its own `run.json`, so a worktree that is about to be used is never removed. With `--min-free-gb <n>` it then deletes the oldest finished runs until the disk has `n` GB free; a run that is up, or that changed within the last hour, stays. A busy day writes over 10 GB of runs (kept and failed runs keep their captures), so the age limit alone does not keep the disk from filling. The `lab-gc.timer` runs `labctl gc --days 14 --min-free-gb 10` hourly as `lab` (`Persistent=true`, so a missed run happens at the next boot). `gc` is hidden from `lab --help`, because the timer is its caller.

```
ssh lab 'systemctl list-timers lab-gc.timer'
ssh lab 'journalctl -u lab-gc'
ssh lab 'docker ps'              # leftover lab-<run id> projects point at forgotten --keep runs
```

Soloist canary. Spotify replaces the Soloist build on its CDN without notice and serves only the newest one per architecture. A new Music Assistant setup downloads whatever is newest, while an existing install, such as an account set's, only looks for a new build once its own is 76 days old, so the music runs would keep testing an old build. The `lab-soloist-canary.timer` runs `labctl soloist-canary` as `lab` at 07:00 (`Persistent=true`). It sends a `HEAD` for the x86_64 archive and compares its etag with the build stored in `/srv/lab/soloist-canary/state.json`; the first call only stores the current build. On a new etag it:

1. downloads the archive into a new temporary directory, reads `soloist --version` and `CHANGELOG.md`, and deletes the directory again: Spotify forbids redistributing the archive, so the lab keeps neither archive nor binary;
2. takes the Spotify account set's lease (`--providers spotify` resolves the set) and deletes the set's install, `data/soloist/`, so the server downloads the new build itself as a new setup does, then runs the set's music scenarios on `dev` under that lease;
3. runs the same on `stable`, on the build the first run installed;
4. stores the new build and POSTs one message as JSON with `title` and `message` to `[notify] webhook_url` in `lab.toml`: the version, its build date, the headings the changelog gained, a line when the set does not run the new build after the first run, and each run's outcome and id. Without a URL, or when the POST fails, the message is only printed.

The canary's runs show as `music <ref> <set> canary` in `lab status` and `lab runs`, wait in the queue for the set like any run, and keep their run directories. A failed CDN request, download or version read ends the call before anything is stored, so the next tick tries again; failed runs do not, the message reports them. A lock in the state directory makes a second call exit at once while one is running. `labctl soloist-canary --test` on the VM (or `lab soloist-canary --test`) gates the current build as if it were new, stores nothing and titles the message `Test: ...`.

```
ssh lab 'systemctl list-timers lab-soloist-canary.timer'
ssh lab 'journalctl -u lab-soloist-canary'
```

Images. The server image `lab/ma:<tag>` is rebuilt by every `lab run` with `--pull`, so a tag-only base such as `server:stable` moves to its latest release; it is a cached no-op unless the base or `images/ma/entrypoint.sh` changed. The players image is not: rebuild it after a change to `images/players/` (its first stage builds snapclient 0.31 from source with `snapclient-file-player-alive.patch`, see the Dockerfile; drop the stage once the snapclient package the image installs carries the fix; another stage builds `lab-source` on a pinned sendspin-cpp commit), to `labctl/pacer.py` or `labctl/sendspin_client.py`, or to the dependencies in `pyproject.toml` (the tests run from the venv baked into it), otherwise the old code runs (the first AirPlay run after a pacer change died on a missing FIFO). Scenarios and `labctl` are copied from the synced repo into the run's `src/` when the run is created and need no rebuild. The browser image `lab/browser:latest`, the tests image of runs with the frontend area, builds on the players image: `lab run` rebuilds it for every such run, a cached no-op unless the players image or `images/browser/` changed (see [Frontend area](#frontend-area)). The 5.1 player's image `lab/surround-player:latest` is rebuilt the same way by every run that boots `surround-1`: with the `multi_channel` area and with `--deep`. So is `lab/cling-player:latest`, which builds on the players image, by every run that boots `cling-1`: with `--providers dlna` and with `--deep`.

Nightly digest. The nightly image is pinned in `[images] nightly` in `/srv/lab/src/config/lab.toml`. To move it, pull the tag, read the digest, edit the line, then prewarm:

```
ssh lab 'docker pull ghcr.io/music-assistant/server:nightly'
ssh lab "docker image inspect --format '{{index .RepoDigests 0}}' ghcr.io/music-assistant/server:nightly"
ssh lab 'nano /srv/lab/src/config/lab.toml'
lab run --ref dev
```

Then run the `receivers` area on `dev`:

```
lab run --ref dev --areas receivers
```

A run takes its binaries from the pinned image and only the Python source from the ref, so this is the run that shows whether the image's `shairport-sync` and `go-librespot` still work with Music Assistant. The tests record the versions they ran on in `junit.xml` (`shairport_sync`, `go_librespot`).

labd does not read `[images]`, so it needs no restart. Update the digest when a ref fails at server start with `this ref needs a newer base image` (its PyAV pin is newer than the one in the base image). The stable image follows the `stable` tag and every run pulls it.

Tone library. A run without an account set mounts `/srv/lab/music/<version>`, named after a hash of the run's copy of `tones/generate.py` and `tones/manifest.json` (`src/`), and generates it from that copy first when it is missing. It is built aside and renamed, so runs that generate one version at the same time, in any session, never see half a library. A tone change therefore needs no manual step and leaves the libraries of older checkouts alone; delete old version directories by hand when no run uses them. The media library is stored next to it in the same way, as `media-<version>`, for the first run with a media server.

Fresh data dir golden. `golden/tier1/` is built once, on the first run without a music provider, and is not rebuilt automatically. If a server change makes it stale, delete the directory and the next such run builds it again.

Known limitations:

- Nightly runs (a timer around `--deep`) and per-PR triggers (around `--areas`) are not built.
- The AirPlay role is pinned to `ap2_compat`. Native AirPlay 2 timing (PTP) stays silent against shairport-sync with nqptp in a container, and it is untested whether LAN shairport receivers behave the same.
- No role plays to Spotify Connect receivers, because Music Assistant has no provider for them. The Sendspin lab client has no volume control.
- Modules that import `labctl/seed.py` need `music_assistant_client`, which a venv on your machine lacks, so their unit tests only run on the VM.
