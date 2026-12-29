"""labctl: the lab command line, talking to labd and preparing server checkouts."""

from __future__ import annotations

import asyncio
import contextlib
import json
import shutil
import subprocess
import sys
import tarfile
import time
from collections.abc import Callable, Coroutine, Iterable, Iterator
from dataclasses import replace
from http.client import HTTPException
from pathlib import Path
from typing import Any

import click

from labctl import (
    accounts,
    areas,
    bootstrap,
    canary,
    firmware,
    flakes,
    frontend,
    haos,
    haos_session,
    hardware,
    hometheater,
    pairing,
    refs,
    runs,
    screen,
    seed,
)
from labctl.analyze import Manifest
from labctl.broker_client import BrokerClient, BrokerError, HeldLease, is_unknown
from labctl.config import LabConfig, config_path, load_config, session_lease
from labctl.devices import leased, wait_answer
from labctl.leases import AUDIO, account_resource, device_resource
from labctl.media_library import MediaLibrary
from labctl.media_server import MediaServer
from labctl.plan import RunSpec, plan
from labctl.summary import format_run, format_runs, known_red_lines, probe_lines

# pytest's exit code when it collected nothing
NO_TESTS_COLLECTED = 5
# how long a power-cycled device may take after its boot time to answer its probe again
BACK_TIMEOUT_S = 60.0
# the hold `lab haos up` leaves for `lab haos down`; the session's end releases it before then
HAOS_HOLD_TTL_S = 7 * 24 * 3600.0


@click.group()
@click.pass_context
def cli(ctx: click.Context) -> None:
    """Music Assistant end-to-end test lab."""
    ctx.obj = load_config()


@cli.command()
@click.option("--ref", required=True, help="dev, stable, a branch, a sha or pr/<n>.")
@click.option(
    "--providers",
    "provider_csv",
    help=(
        "Comma-separated player and music provider domains, bench device ids or `devices`;"
        " `<device>:<domain>` runs devices over one of their protocols."
    ),
)
@click.option("--areas", "area_csv", help="Comma-separated gate areas; core always runs.")
@click.option("--all", "all_areas", is_flag=True, help="Gate over every area and player journey.")
@click.option("--deep", is_flag=True, help="Daily deep run: virtual players, then account sets.")
@click.option("-k", "test_expr", help="pytest -k expression.")
@click.option("--keep", is_flag=True, help="Leave the run up; `lab release <run id>` ends it.")
@click.option(
    "--on-demand",
    is_flag=True,
    help="Add the on-demand bench scenarios, such as a device losing power; pick them with -k.",
)
@click.option(
    "--frontend",
    "frontend_ref",
    callback=lambda ctx, param, value: _check_frontend_ref(value),
    help="Serve the frontend at this ref: main, a branch, a sha or pr/<n>; default the pinned one.",
)
@click.pass_obj
def run(
    config: LabConfig,
    ref: str,
    provider_csv: str | None,
    area_csv: str | None,
    all_areas: bool,
    deep: bool,
    test_expr: str | None,
    keep: bool,
    on_demand: bool,
    frontend_ref: str | None,
) -> None:
    """Run scenarios on a ref: a gate, a smoke, music, bench or the deep run, see the runbook."""
    selected = _parse_providers(config, provider_csv) if provider_csv else areas.Providers()
    gate_areas = _parse_areas(area_csv) if area_csv is not None else ()
    try:
        specs = plan(
            ref,
            selected,
            gate_areas,
            all_areas,
            deep,
            keep,
            test_expr,
            config.accounts,
            config.devices,
            on_demand,
        )
    except ValueError as err:
        raise click.UsageError(str(err)) from err
    if selected.devices:
        _check_pairings(config, specs)
        _check_hardware(config)
    try:
        # built before the lease, so the build holds no slot
        served = _prepare_frontend(config, frontend_ref) if frontend_ref is not None else None
        if any(areas.FRONTEND_AREA in spec.areas for spec in specs):
            _build_image("browser", runs.build_browser_image)
        if any(areas.SURROUND_ROLE in spec.roles for spec in specs):
            _build_image("surround player", runs.build_surround_image)
        if any(areas.CLING_ROLE in spec.roles for spec in specs):
            _build_image("Cling player", runs.build_cling_image)
        exit_code = _run_all(config, ref, specs, test_expr, keep, served)
    except subprocess.CalledProcessError as err:
        raise click.ClickException(f"{' '.join(err.cmd)} failed: {err.stderr or ''}") from err
    except (RuntimeError, OSError, BrokerError) as err:
        raise click.ClickException(str(err)) from err
    sys.exit(exit_code)


@cli.command("runs")
@click.option("--ref", help="Only runs of this ref.")
@click.option("--days", type=int, default=7, show_default=True, help="Look back this many days.")
@click.pass_obj
def list_runs(config: LabConfig, ref: str | None, days: int) -> None:
    """List runs newest first: ref, sha, purpose, exit code, duration and rerun."""
    click.echo(format_runs(config.runs_dir, ref, days))


@cli.command("summary")
@click.argument("run_ids", nargs=-1, required=True)
@click.pass_obj
def run_summary(config: LabConfig, run_ids: tuple[str, ...]) -> None:
    """Print the outcome of runs: failures per area with their checkpoint, and reruns."""
    for run_id in run_ids:
        run_dir = config.runs_dir / run_id
        try:
            data = json.loads((run_dir / "summary.json").read_text())
        except FileNotFoundError as err:
            raise click.ClickException(f"no summary.json in {run_dir}") from err
        click.echo(format_run(data, run_dir / "junit.xml"))


@cli.command("flakes")
@click.option("--days", type=int, default=30, show_default=True, help="Look back this many days.")
@click.option("--list", "as_list", is_flag=True, help="Print every rerun with its checkpoints.")
@click.pass_obj
def flakes_report(config: LabConfig, days: int, as_list: bool) -> None:
    """Print gate reruns per check, flaky (passed on rerun) and steady red (failed twice) apart."""
    if as_list:
        click.echo(flakes.listing(config.flakes_file, days))
    else:
        click.echo(flakes.report(config.flakes_file, days))


@cli.command()
@click.pass_obj
def status(config: LabConfig) -> None:
    """Show granted leases and the queue."""
    state = _run(_client(config).status())
    now = time.time()
    slots = sum(lease.get("slot", True) for lease in state["leases"])
    click.echo(f"capacity: {slots}/{state['capacity']} in use")
    for lease in state["leases"]:
        click.echo(f"  {_describe(lease)}  expires in {lease['expires'] - now:.0f}s")
    # an older labd blocks nothing
    for name, reason in sorted(state.get("blocked", {}).items()):
        click.echo(f"  blocked  {name}  {reason}")
    for position, lease in enumerate(state["queue"], start=1):
        click.echo(f"  queued #{position}  {_describe(lease)}")


@cli.command()
@click.pass_obj
def reload(config: LabConfig) -> None:
    """Make labd reread the account sets, devices, bench resources and power sockets in lab.toml."""
    _run(_client(config).reload())
    click.echo("labd reread its lease names")


@cli.command()
@click.argument("run_id")
@click.pass_obj
def release(config: LabConfig, run_id: str) -> None:
    """Tear down a run kept with --keep, uncouple its home theater set and release its hold.

    A run whose hold expired leaves its set as it is, since a later run may hold the members.
    """
    if not (config.runs_dir / run_id / "compose.yml").exists():
        raise click.ClickException(f"no run {run_id}")
    kept = runs.load(config, run_id)
    hold = runs.hold_id(kept)
    if runs.is_up(kept):
        runs.teardown(kept)
        click.echo(f"tore down run {kept.id}")
    elif hold is None:
        raise click.ClickException(f"run {kept.id} is not up")
    failure = None
    # the set's members are the run's only while its hold lasts; a later run may use them by now
    if hold is not None and _lease_names(config, hold) is not None:
        failure = _uncouple_sets(config, kept)
    if hold is not None:
        # the hold may have expired already
        with contextlib.suppress(BrokerError):
            asyncio.run(_client(config).release(hold))
        click.echo(f"released hold {hold}")
    if failure is not None:
        raise click.ClickException(failure)


@cli.command("flash")
@click.argument("device")
@click.argument("image")
@click.option(
    "--force",
    is_flag=True,
    help="Flash an image for another chip, flash size or project than the stock firmware.",
)
@click.pass_obj
def flash_device(config: LabConfig, device: str, image: str, force: bool) -> None:
    """Flash IMAGE, the file or URL of an ESPHome .ota.bin, onto DEVICE of this session over OTA.

    When the OTA upload fails, labd writes the image over USB, if the device has USB. It returns
    once the device answers on its new build. When the session's lease on the device ends, labd puts
    its stock firmware back.
    """
    device = device.removeprefix("device:")
    session = session_lease()
    if session is None:
        raise click.ClickException(f"only a session that holds device:{device} can flash it")
    with _cli_errors():
        data = firmware.download(image) if "://" in image else Path(image).read_bytes()
    if len(data) > firmware.MAX_IMAGE_BYTES:
        limit = firmware.MAX_IMAGE_BYTES // 1024 // 1024
        msg = f"the image has {len(data)} bytes, more than the {limit} MiB the lab flashes"
        raise click.ClickException(msg)
    before, after = _run(_client(config).flash(session, device, data, force))
    if before == after:
        click.echo(f"{device} runs that build already: {after}")
        return
    click.echo(f"{device} ran:  {before or 'nothing that answered on its API'}")
    click.echo(f"{device} runs: {after}")


@cli.command()
@click.argument("run_id")
@click.pass_obj
def logs(config: LabConfig, run_id: str) -> None:
    """Print the Music Assistant log of a run."""
    path = config.runs_dir / run_id / "ma.log"
    try:
        click.echo(path.read_text(), nl=False)
    except FileNotFoundError as err:
        raise click.ClickException(f"no log at {path}") from err


# the lab-gc timer runs it, not people
@cli.command(hidden=True)
@click.option("--days", type=int, required=True, help="Delete runs older than this.")
@click.option(
    "--min-free-gb",
    type=float,
    default=0,
    show_default=True,
    help="Then delete the oldest finished runs until the disk has this much free.",
)
@click.pass_obj
def gc(config: LabConfig, days: int, min_free_gb: float) -> None:
    """Delete old runs, the worktrees no run uses, then runs that take room the disk needs."""
    cutoff = time.time() - days * 86400
    run_dirs = list(config.runs_dir.iterdir()) if config.runs_dir.exists() else []
    for run_dir in run_dirs:
        if run_dir.stat().st_mtime < cutoff:
            # a kept or failed run still has root-owned files from its containers
            runs.chown_to_me(run_dir)
            shutil.rmtree(run_dir)
            click.echo(f"removed run {run_dir.name}")
    try:
        if config.refs_dir.exists():
            # under the refs lock, a checkout's run.json exists before its worktree is visible here
            with refs.locked(config):
                run_metas = config.runs_dir.glob(f"*/{runs.RUN_META}")
                # login instances of account sets mount a worktree as well
                metas = [
                    *(meta for meta in run_metas if runs.uses_worktree(meta.parent)),
                    *config.accounts_dir.glob(f"*/{runs.RUN_META}"),
                ]
                keep = {json.loads(meta.read_text())["sha"] for meta in metas}
                removed = refs.remove_worktrees(config.mirror, config.refs_dir, keep)
            for path in removed:
                click.echo(f"removed worktree {path.name}")
    finally:
        # a failing worktree sweep must not keep the disk from getting room
        if min_free_gb > 0:
            for run_id in runs.prune_for_space(config, int(min_free_gb * 1_000_000_000)):
                click.echo(f"removed run {run_id} to free disk space")


# the lab-soloist-canary timer runs it, not people
@cli.command("soloist-canary", hidden=True)
@click.option(
    "--test",
    is_flag=True,
    help="Gate the current build as if it were new, store nothing and title the message a test.",
)
@click.pass_obj
def soloist_canary(config: LabConfig, test: bool) -> None:
    """Gate a new Soloist build on the Spotify account set and notify; the first call records it."""
    try:
        with canary.locked(config.soloist_canary_dir):
            _soloist_canary(config, test)
    except canary.Busy:
        click.echo("another soloist canary is running")
    except (
        HTTPException,
        KeyError,
        OSError,
        RuntimeError,
        ValueError,
        subprocess.SubprocessError,
        tarfile.TarError,
    ) as err:
        raise click.ClickException(str(err)) from err


@cli.group("accounts")
def accounts_group() -> None:
    """Account sets for music runs: log in once on a login instance, then freeze the data dir."""


@accounts_group.command("init")
@click.argument("name")
@click.option("--ref", default="dev", show_default=True, help="Server ref the login instance runs.")
@click.option(
    "--host-network",
    is_flag=True,
    help="Share the VM's network so a phone on VLAN 50 can discover it (Soloist pairing).",
)
@click.pass_obj
def accounts_init(config: LabConfig, name: str, ref: str, host_network: bool) -> None:
    """Start a login instance for a new account set, reachable from the house LAN."""
    with _cli_errors():
        login = accounts.init(config, name, ref, host_network)
    _print_login(name, ref, login)


@accounts_group.command("reopen")
@click.argument("name")
@click.option("--ref", default="dev", show_default=True, help="Server ref the login instance runs.")
@click.option(
    "--host-network",
    is_flag=True,
    help="Share the VM's network so a phone on VLAN 50 can discover it (Soloist pairing).",
)
@click.pass_obj
def accounts_reopen(config: LabConfig, name: str, ref: str, host_network: bool) -> None:
    """Start a login instance on an existing set's golden to redo a provider login."""
    with _cli_errors():
        login = accounts.reopen(
            config, name, ref, lambda: _account_leased(config, name), host_network
        )
    _print_login(name, ref, login)


@accounts_group.command("status")
@click.pass_obj
def accounts_status(config: LabConfig) -> None:
    """List account sets, their login instances and which ones are frozen."""
    with _cli_errors():
        sets = accounts.statuses(config)
    for account_set in sets:
        login = f"login up at {account_set.login_url}" if account_set.login_url else "no login"
        frozen = "frozen" if account_set.frozen else "not frozen"
        click.echo(f"{account_set.name}  {frozen}  {login}")


@accounts_group.command("freeze")
@click.argument("name")
@click.pass_obj
def accounts_freeze(config: LabConfig, name: str) -> None:
    """Stop a set's login instance, mint its token and make it leasable."""
    with _cli_errors():
        accounts.freeze(config, name, config_path())
        _run(_client(config).reload())
    click.echo(f"froze {name}: {config.accounts_dir / name}, labd reloaded")


@accounts_group.command("remove")
@click.argument("name")
@click.pass_obj
def accounts_remove(config: LabConfig, name: str) -> None:
    """Delete an account set: its login instance, its directory and its lab.toml line."""
    if _account_leased(config, name):
        raise click.ClickException(f"account:{name} is leased or queued, try again after the run")
    with _cli_errors():
        accounts.remove(config, name, config_path())
        if name in config.accounts:
            _run(_client(config).reload())
    click.echo(f"removed {name}")


@cli.group("media")
def media_group() -> None:
    """Ask the media server of a run kept with --keep."""


@media_group.command("get")
@click.argument("run_id")
@click.argument("path")
@click.pass_obj
def media_get(config: LabConfig, run_id: str, path: str) -> None:
    """Print the media server's own JSON answer to a GET of PATH, such as `/Items?limit=5`.

    It logs in with the run's credentials, which it leaves out of what it prints.
    """
    if not path.startswith("/"):
        raise click.BadParameter("starts with a /", param_hint="PATH")
    if not (config.runs_dir / run_id / "compose.yml").exists():
        raise click.ClickException(f"no run {run_id}")
    kept = runs.load(config, run_id)
    with _cli_errors():
        if not runs.is_up(kept):
            raise RuntimeError(f"run {run_id} is not up, start one with --keep")
        server = runs.media_server(kept)
        answer = json.dumps(asyncio.run(server.get(path)), indent=2, ensure_ascii=False)
    click.echo(server.redact(answer))


@cli.group("hw")
def hw_group() -> None:
    """Real devices: the network device runs join, the registry, power, home theater sets."""


@hw_group.command("init")
@click.pass_obj
def hw_init(config: LabConfig) -> None:
    """Install the host shim and create the macvlan network from [hardware]; safe to repeat."""
    with _cli_errors():
        changed = hardware.install(config)
    for line in changed or ["shim and network already in place"]:
        click.echo(line)


@hw_group.command("status")
@click.pass_obj
def hw_status(config: LabConfig) -> None:
    """Check the shim and the macvlan network; list the device registry and each set's state."""
    with _cli_errors():
        failed = hardware.check(config)
    for line in failed or ["shim and network ready"]:
        click.echo(line)
    for device_id, device in sorted(config.devices.items()):
        power = f"  power {','.join(device.power)}" if device.power else ""
        members = ""
        if device.members:
            with _cli_errors():
                state = asyncio.run(hometheater.read(config, device_id))
            members = f"  members {','.join(device.members)}  {state}"
        click.echo(f"  {device_id}  {','.join(device.providers)}  {device.name}{power}{members}")
    if failed:
        sys.exit(1)


@hw_group.command("power-cycle")
@click.argument("device")
@click.option(
    "--socket", "sockets", multiple=True, help="Cut only this socket of the device; repeatable."
)
@click.pass_obj
def hw_power_cycle(config: LabConfig, device: str, sockets: tuple[str, ...]) -> None:
    """Switch a device of this session off and on again; return once it has booted.

    A device without power sockets gets its chip reset over USB instead.
    """
    session = session_lease()
    if session is None:
        raise click.ClickException(f"only a session that holds device:{device} can power-cycle it")
    booting = _run(_client(config).power_cycle(session, device, sockets))
    entry = config.devices[device]
    if entry.power:
        click.echo(f"{device} is back on, waiting {booting:.0f} s for it to boot")
        time.sleep(booting)
    else:
        click.echo(f"{device} was reset over USB")
    # the probe answers through the first socket, so it says nothing when only others went off
    address = entry.probe if not sockets or entry.power[0] in sockets else ""
    if address and not asyncio.run(wait_answer(address, answering=True, timeout_s=BACK_TIMEOUT_S)):
        cause = "its socket went on" if entry.power else "its reset"
        msg = (
            f"{device} did not come back after {cause}:"
            f" no answer on {address} within {booting + BACK_TIMEOUT_S:.0f} s"
        )
        raise click.ClickException(msg)


@hw_group.command("restore")
@click.argument("device")
@click.pass_obj
def hw_restore(config: LabConfig, device: str) -> None:
    """Try again to put back the stock firmware of a device that labd keeps blocked."""
    device = device.removeprefix("device:")
    _run(_client(config).restore(device))
    click.echo(f"{device} runs its stock firmware again")


@hw_group.command("couple")
@click.argument("set_id")
@click.pass_obj
def hw_couple(config: LabConfig, set_id: str) -> None:
    """Couple a home theater set of this session: its speakers become the TV's audio output."""
    _ensure_set(config, set_id, coupled=True)


@hw_group.command("uncouple")
@click.argument("set_id")
@click.pass_obj
def hw_uncouple(config: LabConfig, set_id: str) -> None:
    """Uncouple a home theater set of this session: the TV plays on its own speakers again."""
    _ensure_set(config, set_id, coupled=False)


@hw_group.command("screenshot")
@click.argument("device")
@click.option(
    "--out",
    type=click.Path(dir_okay=False, path_type=Path),
    help="JPEG to write; default <device>-<UTC time>.jpg in the current directory.",
)
def hw_screenshot(device: str, out: Path | None) -> None:
    """Take a screenshot of a device of this session, from the capture card its HDMI goes into."""
    with _cli_errors():
        click.echo(screen.screenshot(device, out))


@cli.group("firmware")
def firmware_group() -> None:
    """Stock firmware that labd puts back on a device; run on labd's host, as its user."""


@firmware_group.command("pin")
@click.argument("device")
@click.argument("url")
@click.argument("sha256")
@click.pass_obj
def firmware_pin(config: LabConfig, device: str, url: str, sha256: str) -> None:
    """Pin the ESPHome .ota.bin at URL, with SHA256, as DEVICE's stock firmware; labd reloads."""
    entry = config.devices.get(device)
    if entry is None or not entry.esphome:
        raise click.ClickException(f"{device} is no device with an esphome host in [devices]")
    with _cli_errors():
        pin = firmware.write_pin(device, url, sha256, firmware.download(url))
    _run(_client(config).reload())
    click.echo(f"pinned {device}: {pin.image}")


@cli.group("haos")
def haos_group() -> None:
    """Run the MA dev app on the session's HAOS VMs."""


@haos_group.command("ref")
@click.argument("slot", type=int)
@click.argument("ref")
@click.pass_obj
def haos_ref(config: LabConfig, slot: int, ref: str) -> None:
    """Run the MA dev app on HAOS SLOT with the server at REF: dev, a branch, a full sha, pr/<n>."""
    with _cli_errors():
        info = asyncio.run(haos.run_ref(config, slot, ref))
    click.echo(f"haos:{slot} {info['name']} {info['version']} {info['state']}, {ref or 'nightly'}")


@haos_group.command("up")
@click.argument("slot", type=int)
@click.option("--server", help="server ref: dev, a branch, a full sha, pr/<n>; default dev")
@click.option("--frontend", help="frontend ref: main, a branch, pr/<n>; default the server's own")
@click.option(
    "--accounts", "account_sets", multiple=True, help="account set this session holds; repeatable"
)
@click.option(
    "--max-volume",
    type=click.IntRange(1, 100),
    default=haos_session.MAX_VOLUME,
    show_default=True,
    help="the most each bench device plays at, in percent",
)
@click.pass_obj
def haos_up(
    config: LabConfig,
    slot: int,
    server: str | None,
    frontend: str | None,
    account_sets: tuple[str, ...],
    max_volume: int,
) -> None:
    """Seed the MA dev app on HAOS SLOT like a run and start it with this session's devices.

    It gets the lab admin, the tone library in /media, the stored pairing of the session's
    devices and the providers of the account sets it names, which the session has to hold. Until
    `lab haos down SLOT`, it holds the slot, the devices and the sets against the session's own
    runs; run that before the session ends when it names account sets.
    """
    held = set(_lease_names(config, session_lease() or "") or ())
    missing = [
        name for name in (f"haos:{slot}", *map(account_resource, account_sets)) if name not in held
    ]
    if missing:
        raise click.ClickException(f"this session does not hold {', '.join(missing)}")
    unknown = [name for name in account_sets if name not in config.accounts]
    if unknown:
        raise click.ClickException(f"unknown account set {', '.join(unknown)}")
    if open_sets := [name for name in account_sets if accounts.is_open(config, name)]:
        raise click.ClickException(
            f"account set {', '.join(open_sets)} has a login instance, freeze it first"
        )
    devices = {
        device: config.devices[device]
        for name in sorted(held)
        if (device := name.removeprefix("device:")) != name and device in config.devices
    }
    names = [
        f"haos:{slot}",
        *map(device_resource, devices),
        *map(account_resource, dict.fromkeys(account_sets)),
    ]
    # a home theater set's members join as their own players
    members = leased(config.devices, devices)
    players = {device: config.devices[device] for device in members}
    src = Path(__file__).resolve().parent.parent
    with _cli_errors(), haos_session.slot_lock(slot):
        haos_session.check_down(slot)
        paired = pairing.of_devices(config.pairings, members)
        tones = seed.ensure_tones(config, src)
        with _client(config).lease_sync(
            f"haos:{slot} by hand", server or "dev", names, _print_position
        ) as lease:
            _ensure_uncoupled(config, set(members), set(), f"haos:{slot}", f"haos:{slot}")
            try:
                started = asyncio.run(
                    haos_session.up(
                        config,
                        slot,
                        server or "dev",
                        frontend,
                        players,
                        account_sets,
                        paired,
                        tones,
                        max_volume,
                        hold=lease.id,
                    )
                )
            finally:
                # once `up` began, the lease stays as a hold until `down` releases it; the
                # session's end releases it too, so it may outlast any session
                if haos_session.hold_of(slot) is not None:
                    lease.keep_ttl = HAOS_HOLD_TTL_S
    click.echo(f"haos:{slot} Home Assistant  {started.home_assistant}  (user lab)")
    click.echo(f"haos:{slot} Music Assistant {started.music_assistant}")
    for device, player_id in started.players.items():
        click.echo(f"  {device}  {player_id}  at most {max_volume}%")
    if started.disabled:
        click.echo(f"  disabled, as other sessions may use them: {', '.join(started.disabled)}")


@haos_group.command("down")
@click.argument("slot", type=int)
@click.pass_obj
def haos_down(config: LabConfig, slot: int) -> None:
    """Stop the app on HAOS SLOT, put its account sets' credentials back, release what `up` held."""
    # an `up` that is stopping, as after a Ctrl-C, gets a moment to let go
    with _cli_errors(), haos_session.slot_lock(slot, haos_session.LOCK_WAIT_S):
        written = asyncio.run(haos_session.down(config, slot))
        if (hold := haos_session.hold_of(slot)) is not None:
            try:
                asyncio.run(_client(config).release(hold))
            except BrokerError as err:
                # gone already when the session released it; else `down` can be run again
                if not is_unknown(err, hold):
                    raise
        haos_session.clear(slot)
    if written:
        click.echo(f"credentials back in their sets: {', '.join(written)}")
    elif written is not None:
        click.echo("no credentials changed")
    click.echo(f"haos:{slot} is down")


def main() -> None:
    """Entry point for the `labctl` script."""
    cli()


def _check_frontend_ref(ref: str | None) -> str | None:
    """Fail on a `--frontend` that names no ref, as an empty one; pass on the rest."""
    if ref is not None and not ref.strip():
        msg = "names no ref; give main, a branch, a sha or pr/<n>, or leave it out"
        raise click.BadParameter(msg, param_hint="--frontend")
    return ref


def _prepare_frontend(config: LabConfig, ref: str) -> frontend.Frontend:
    """Resolve a frontend ref and build it unless the cache has it; print which it was."""
    started = time.monotonic()

    def building(sha: str, version: str) -> None:
        click.echo(f"frontend {ref} at {sha[:12]} ({version}): not cached, building")

    served, built = frontend.prepare(config, ref, building)
    how = f"built in {time.monotonic() - started:.0f} s" if built else "cached"
    click.echo(f"frontend {ref} at {served.sha[:12]} ({served.version}), {how}")
    return served


def _build_image(name: str, build: Callable[[], str]) -> None:
    """Build an image only some runs need, a cached no-op once built; print how long it took."""
    started = time.monotonic()
    image = build()
    click.echo(f"{name} image {image}, ready after {time.monotonic() - started:.0f} s")


def _pin_frontend(config: LabConfig, run: runs.Run, served: frontend.Frontend) -> Path:
    """Give a run its own copy of its frontend build; build it again if it left the cache."""

    def building(sha: str, version: str) -> None:
        click.echo(f"run {run.id}: frontend {served.ref} at {sha[:12]} left the cache, building")

    return frontend.pin(config, served, run.frontend_dir, building)


def _run_all(
    config: LabConfig,
    ref: str,
    specs: tuple[RunSpec, ...],
    test_expr: str | None,
    keep: bool,
    served: frontend.Frontend | None = None,
) -> int:
    """Lease and run each planned run in order, serving `served`; return the worst exit code."""
    worst = 0
    for spec in specs:
        exit_code = _one_run(config, ref, spec, test_expr, keep, served)
        # a set whose providers no music scenario covers collects nothing
        if spec.deep and spec.account_set is not None and exit_code == NO_TESTS_COLLECTED:
            exit_code = 0
        worst = max(worst, exit_code)
    return worst


def _one_run(
    config: LabConfig,
    ref: str,
    spec: RunSpec,
    test_expr: str | None,
    keep: bool,
    served: frontend.Frontend | None = None,
) -> int:
    """Lease and run one planned run, with one rerun of its failures for a gate."""
    names = [account_resource(spec.account_set)] if spec.account_set else []
    names += [device_resource(device) for device in leased(config.devices, spec.devices)]
    # a device run also records the microphones and line inputs its session holds
    inputs = _recorded_inputs(config) if spec.devices else ()
    names += [*inputs, AUDIO] if inputs else []
    # synchronous, so Ctrl-C lands in _test and tears the run down before the release
    with _client(config).lease_sync(
        spec.purpose, ref, names, on_queued=_print_position, on_booting=_print_booting
    ) as lease:
        selection = runs.Selection(spec.marker, test_expr)
        run, checkout, exit_code = _execute(
            config, lease, ref, spec, selection, keep, inputs, served
        )
        # a kept run stays up as it failed, for debugging
        if spec.rerun and exit_code == 1 and not keep:
            if (run.dir / "junit.xml").exists():
                exit_code = _rerun(config, lease, run, checkout, spec.marker)
            else:
                click.echo(f"run {run.id}: no junit.xml, pytest did not finish, not rerunning")
    return exit_code


def _execute(
    config: LabConfig,
    lease: HeldLease,
    ref: str,
    spec: RunSpec,
    selection: runs.Selection,
    keep: bool,
    inputs: tuple[str, ...] = (),
    served: frontend.Frontend | None = None,
) -> tuple[runs.Run, refs.Checkout, int]:
    """Check out `ref`, create a run and test it; return the run, checkout and pytest's exit."""
    started = time.monotonic()
    run, checkout = _create_run(config, ref, spec, inputs, served)
    broker_lease = lease.id if spec.on_demand else None
    exit_code = _test(
        config, lease, run, checkout, spec.account_set, selection, keep, started, broker_lease
    )
    return run, checkout, exit_code


def _create_run(
    config: LabConfig,
    ref: str,
    spec: RunSpec,
    inputs: tuple[str, ...] = (),
    served: frontend.Frontend | None = None,
) -> tuple[runs.Run, refs.Checkout]:
    """Check out `ref` and create a run for `spec` that records the bench `inputs`.

    With `served`, the run's server serves that frontend build.
    """
    account_set = spec.account_set
    if account_set is not None and accounts.is_open(config, account_set):
        msg = f"account set {account_set} has a login instance, freeze it first"
        raise RuntimeError(msg)
    account_data = config.accounts[account_set] if account_set else None
    with refs.checkout(config, ref) as checkout:
        checkout = replace(checkout, frontend=served)
        run = runs.create(
            config,
            checkout,
            spec.roles,
            account_data,
            spec.areas,
            spec.deep,
            spec.devices,
            spec.purpose,
            spec.protocol,
            runs.recordings(config, spec.devices, inputs),
            spec.media_server,
        )
    return run, checkout


def _rerun(
    config: LabConfig, lease: HeldLease, first: runs.Run, checkout: refs.Checkout, marker: str
) -> int:
    """Rerun a gate run's failed tests in a fresh run; record the outcome in the first summary."""
    started = time.monotonic()
    failed = runs.failed_node_ids(first.dir / "junit.xml")
    # the first run's summary lets gc remove the worktree, so the rerun claims it again
    with refs.locked(config):
        refs.ensure_worktree(config.mirror, config.refs_dir, checkout.sha)
        rerun = runs.create(
            config,
            checkout,
            first.roles,
            areas=first.areas,
            devices=first.devices,
            purpose=first.purpose,
            protocol=first.protocol,
            recordings=first.recordings,
            media_server=first.media_server,
        )
    click.echo(f"run {first.id}: rerunning {len(failed)} failed tests as run {rerun.id}")
    selection = runs.Selection(marker, node_ids=failed)
    exit_code = _test(config, lease, rerun, checkout, None, selection, False, started)
    rerun_junit = rerun.dir / "junit.xml"
    # a rerun whose pytest died counts every test as failed again
    failed_again = runs.failed_node_ids(rerun_junit) if rerun_junit.exists() else failed
    reruns = runs.rerun_outcomes(failed, failed_again)
    runs.record_rerun(first, rerun.id, reruns)
    first_checkpoints = runs.failed_checkpoints(first.dir / "junit.xml")
    second_checkpoints = runs.failed_checkpoints(rerun_junit) if rerun_junit.exists() else {}
    flakes.record(
        config.flakes_file, first.id, checkout.ref, reruns, first_checkpoints, second_checkpoints
    )
    return exit_code


def _test(
    config: LabConfig,
    lease: HeldLease,
    run: runs.Run,
    checkout: refs.Checkout,
    account_set: str | None,
    selection: runs.Selection,
    keep: bool,
    started: float,
    broker_lease: str | None = None,
) -> int:
    """Prepare, boot, bootstrap and test a created run, then tear it down; return pytest's exit.

    With `broker_lease`, the scenarios may power-cycle the run's devices under that lease.
    """
    roles = ",".join(run.roles) or "-"
    on = f", devices {','.join(run.devices)}" if run.devices else ""
    on += f" over {run.protocol}" if run.protocol else ""
    on += f", accounts {account_set}" if account_set else ""
    on += f", media server {run.media_server}" if run.media_server else ""
    served = checkout.frontend
    ui = f", frontend {served.ref} at {served.sha[:12]} ({served.version})" if served else ""
    click.echo(f"run {run.id}: {checkout.ref} at {checkout.sha[:12]}{ui}, roles {roles}{on}")
    package = _pin_frontend(config, run, served) if served else None
    cliairplay = refs.fetch_cliairplay(checkout.worktree, config.cache_dir)
    runs.prepare_worktree(checkout.worktree, cliairplay)
    ma_image, base_digest = runs.build_ma_image(checkout.image)
    tracks: int | None = None
    library: MediaLibrary | None = None
    if account_set is None:
        golden = seed.ensure_golden(config, checkout.worktree, ma_image)
        token = seed.prepare_data(golden, checkout.worktree, run.data_dir)
        if paired := pairing.of_devices(config.pairings, leased(config.devices, run.devices)):
            seed.store_pairing(run.data_dir, paired)
        run.tones_dir.symlink_to(seed.ensure_tones(config, run.src_dir))
        tracks = len(Manifest.load(run.src_dir / "tones" / "manifest.json").tracks)
        if run.media_server is not None:
            run.media_library_dir.symlink_to(seed.ensure_media(config, run.src_dir))
            library = MediaLibrary.load(run.src_dir / "tones" / "media.json")
            tracks = len(library.tracks)
    else:
        seed.refresh_default_providers(run.data_dir, checkout.worktree)
        token = accounts.token(config, account_set)
    seed.store_autoplay_off(run.data_dir)
    project = runs.render_compose(
        run,
        config,
        checkout.worktree,
        ma_image,
        token,
        selection,
        broker_lease,
        package,
    )
    runs.write_compose(run, project)
    exit_code: int | None = None
    completed = False
    media: dict[str, str] | None = None
    try:
        _prepare_sets(config, run)
        runs.up(run)
        server = runs.media_server(run) if run.media_server is not None else None
        if server is not None and library is not None:
            media = asyncio.run(_prepare_media_server(run, server, library))
        devices = {device: config.devices[device] for device in run.devices}
        url = runs.ma_url(run, config)
        asyncio.run(
            bootstrap.bootstrap(url, token, run.roles, tracks, devices, run.protocol, server)
        )
        click.echo(f"run {run.id}: bootstrapped after {time.monotonic() - started:.0f} s")
        exit_code = runs.run_tests(run)
        completed = True
    finally:
        failure: str | None = None
        if keep:
            # the lease turns into a hold on exit, so the run keeps its slot until `lab release`
            lease.keep_ttl = config.broker.keep_ttl_s
            runs.record_hold(run, lease.id)
            # kept up, they would fill the disk and hold the HDMI card that coupling records
            try:
                runs.stop_recorders(run)
            except RuntimeError as err:
                failure = f"stopping its recorders failed: {err}"
        else:
            runs.teardown(run)
            failure = _uncouple_sets(config, run)
        summary = runs.write_summary(
            run, checkout, base_digest, time.monotonic() - started, exit_code, media
        )
        # an interrupted pytest leaves no testcase for the test it stopped
        if not keep and exit_code in (0, 1):
            runs.prune_captures(run)
        click.echo(
            f"run {run.id}: exit {exit_code}, junit {summary['junit']}, "
            f"{summary['duration_s']:.0f} s, output in {run.dir}"
        )
        junit = run.dir / "junit.xml"
        cases = runs.testcases(junit) if junit.exists() else {}
        if lines := [*known_red_lines(cases), *probe_lines(cases)]:
            click.echo("\n".join(lines))
        if failure is not None and completed:
            raise RuntimeError(failure)
        if failure is not None:
            # the run's own error goes up, so this one is only reported
            click.echo(f"run {run.id}: {failure}", err=True)
    return exit_code


async def _prepare_media_server(
    run: runs.Run, server: MediaServer, library: MediaLibrary
) -> dict[str, str]:
    """Set up a run's media server and save its listings; return its `media_server` summary."""
    await server.prepare(library)
    run.media_dir.mkdir()
    for name, path in server.listings.items():
        listing = json.dumps(await server.get(path), indent=2, ensure_ascii=False)
        (run.media_dir / f"{name}.json").write_text(listing + "\n")
    version = await server.version()
    click.echo(f"run {run.id}: {server.domain} {version} scanned {len(library.tracks)} tracks")
    image = runs.image_digest(run, server.domain)
    return {"domain": server.domain, "version": version, "image": image}


def _soloist_canary(config: LabConfig, test: bool) -> None:
    """Compare the CDN's Soloist build with the stored one; gate, store and report a new one."""
    account_set = _spotify_set(config)
    state_file = config.soloist_canary_dir / canary.STATE_FILE
    stored = canary.load_state(state_file)
    etag = canary.remote_etag()
    change = canary.compare(stored, etag)
    if change is canary.Change.SAME and not test:
        click.echo(f"soloist build unchanged, etag {etag}")
        return
    build = canary.fetch_build()
    if change is canary.Change.FIRST and not test:
        canary.save_state(state_file, build)
        click.echo(f"recorded the current soloist build: {build.version_line}")
        return
    click.echo(f"new soloist build: {build.version_line}")
    dev = _canary_gate(config, "dev", account_set, fresh_install=True)
    installed = canary.installed_version(config.accounts[account_set])
    stable = _canary_gate(config, "stable", account_set)
    if not test:
        canary.save_state(state_file, build)
    title, text = canary.message(build, stored, (dev, stable), installed, test)
    click.echo(f"{title}\n{text}")
    _notify(config, title, text)


def _canary_gate(
    config: LabConfig, ref: str, account_set: str, fresh_install: bool = False
) -> canary.Gate:
    """Run the music scenarios of `account_set` on `ref`, first deleting its Soloist if asked."""
    selected = areas.Providers(account_sets=(account_set,))
    (spec,) = plan(ref, selected, (), False, False, False, None, config.accounts, config.devices)
    spec = replace(spec, purpose=f"{spec.purpose} canary")
    names = [account_resource(account_set)]
    run: runs.Run | None = None
    try:
        with _client(config).lease_sync(spec.purpose, ref, names, _print_position) as lease:
            if fresh_install:
                # a login instance runs the set's Soloist
                if accounts.is_open(config, account_set):
                    msg = f"account set {account_set} has a login instance"
                    raise RuntimeError(msg)
                canary.remove_install(config.accounts[account_set])
            started = time.monotonic()
            run, checkout = _create_run(config, ref, spec)
            selection = runs.Selection(spec.marker)
            exit_code = _test(config, lease, run, checkout, account_set, selection, False, started)
    except (subprocess.CalledProcessError, RuntimeError, OSError, BrokerError) as err:
        # a run that failed before its tests keeps its dir, with the server log
        return canary.Gate(ref, run.id if run else None, error=str(err))
    junit = run.dir / "junit.xml"
    totals = runs.junit_totals(junit) if junit.exists() else None
    return canary.Gate(ref, run.id, exit_code, totals)


def _spotify_set(config: LabConfig) -> str:
    """Return the frozen account set `--providers spotify` resolves to."""
    (account_set,) = areas.parse_providers("spotify", config.accounts, config.devices).account_sets
    return account_set


def _notify(config: LabConfig, title: str, text: str) -> None:
    """Send a notification to the [notify] webhook; a failure is only logged."""
    if config.notify_url is None:
        click.echo("no [notify] webhook_url in lab.toml, not notifying")
        return
    try:
        canary.notify(config.notify_url, title, text)
    except (HTTPException, OSError) as err:
        click.echo(f"notification failed: {err}")


def _parse_areas(area_csv: str) -> tuple[str, ...]:
    """Validate a comma-separated --areas value against the known gate areas."""
    selected = tuple(area.strip() for area in area_csv.split(","))
    if unknown := [area for area in selected if area not in areas.AREA_ROLES]:
        msg = f"unknown areas {', '.join(unknown)}, known: {', '.join(areas.AREA_ROLES)}"
        raise click.BadParameter(msg, param_hint="--areas")
    return selected


def _parse_providers(config: LabConfig, provider_csv: str) -> areas.Providers:
    """Resolve a --providers value against the frozen account sets and the device registry."""
    try:
        return areas.parse_providers(provider_csv, config.accounts, config.devices)
    except ValueError as err:
        raise click.BadParameter(str(err), param_hint="--providers") from err


def _check_pairings(config: LabConfig, specs: tuple[RunSpec, ...]) -> None:
    """Fail before leasing when the pairing files of a run's devices do not load or do not match."""
    with _cli_errors():
        for spec in specs:
            pairing.of_devices(config.pairings, leased(config.devices, spec.devices))


def _check_hardware(config: LabConfig) -> None:
    """Fail before leasing when the shim or the macvlan network a device run needs is missing."""
    with _cli_errors():
        failed = hardware.check(config)
    if failed:
        # a session's host sets up its shim and network, and its lab-shim unit the shim at boot
        fix = "sudo systemctl restart lab-shim" if session_lease() else "lab hw init"
        raise click.ClickException(f"{'; '.join(failed)}; run `{fix}`")


def _prepare_sets(config: LabConfig, run: runs.Run) -> None:
    """Couple the home theater sets a run tests, and check the sets of its other devices.

    Those must be uncoupled: one that is not gets uncoupled when the run leases all its members,
    else the run fails before it boots.
    """
    held = set(leased(config.devices, run.devices))
    for set_id, device in sorted(config.devices.items()):
        if device.members and set_id in run.devices:
            click.echo(f"run {run.id}: coupling {set_id}")
            asyncio.run(hometheater.ensure(config, set_id, coupled=True))
    _ensure_uncoupled(config, held, set(run.devices), f"run {run.id}", "this run")


def _ensure_uncoupled(
    config: LabConfig, held: set[str], skip: set[str], label: str, needer: str
) -> None:
    """Uncouple each home theater set with members in `held`, other than those in `skip`.

    A set coupled while `held` lacks some of its members fails, with how to uncouple it.
    """
    sets = {set_id: device.members for set_id, device in config.devices.items() if device.members}
    for set_id, members in sorted(sets.items()):
        if set_id in skip or not held.intersection(members):
            continue
        state = asyncio.run(hometheater.read(config, set_id))
        if state is hometheater.State.UNCOUPLED:
            continue
        if not held.issuperset(members):
            names = " and ".join(device_resource(member) for member in members)
            msg = (
                f"{set_id} is {state} and {needer} needs it uncoupled:"
                f" run `lab hw uncouple {set_id}` in a session that holds {names}"
            )
            raise RuntimeError(msg)
        click.echo(f"{label}: {set_id} is {state}, uncoupling it")
        asyncio.run(hometheater.ensure(config, set_id, coupled=False))


def _uncouple_sets(config: LabConfig, run: runs.Run) -> str | None:
    """Uncouple the home theater sets a run tested; return what failed, or None."""
    failures = []
    sets = [d for d in run.devices if d in config.devices and config.devices[d].members]
    for set_id in sets:
        click.echo(f"run {run.id}: uncoupling {set_id}")
        try:
            asyncio.run(hometheater.ensure(config, set_id, coupled=False))
        except (RuntimeError, OSError, ValueError) as err:
            failures.append(f"uncoupling {set_id} failed: {err}; run `lab hw uncouple {set_id}`")
    return "; ".join(failures) or None


def _ensure_set(config: LabConfig, set_id: str, coupled: bool) -> None:
    """Couple or uncouple a home theater set of which this session holds every member."""
    members = config.devices[set_id].members if set_id in config.devices else ()
    if not members:
        raise click.ClickException(f"{set_id} is no home theater set")
    names = [device_resource(member) for member in members]
    if not _session_holds(config, names):
        verb = "couple" if coupled else "uncouple"
        msg = f"only a session that holds {' and '.join(names)} can {verb} {set_id}"
        raise click.ClickException(msg)
    with _cli_errors():
        toggles = asyncio.run(hometheater.ensure(config, set_id, coupled))
    wanted = hometheater.State.COUPLED if coupled else hometheater.State.UNCOUPLED
    click.echo(f"{set_id} {wanted}" if toggles else f"{set_id} was {wanted} already")


def _recorded_inputs(config: LabConfig) -> tuple[str, ...]:
    """Return the bench inputs of [inputs] that this lab's session holds, with `audio`."""
    session = session_lease()
    if session is None or not config.inputs:
        return ()
    held = set(_lease_names(config, session) or ())
    if AUDIO not in held:
        return ()
    return tuple(sorted(name for name in config.inputs if name in held))


def _session_holds(config: LabConfig, names: Iterable[str]) -> bool:
    """Return whether this lab runs in a session that holds all of `names`."""
    session = session_lease()
    if session is None:
        return False
    return set(names) <= set(_lease_names(config, session) or ())


def _lease_names(config: LabConfig, lease_id: str) -> list[str] | None:
    """Return the names labd holds for the lease or hold `lease_id`, or None without one."""
    state = _run(_client(config).status())
    names: list[str] | None = next(
        (lease["names"] for lease in state["leases"] if lease["id"] == lease_id), None
    )
    return names


def _print_login(name: str, ref: str, login: accounts.LoginInstance) -> None:
    """Print where and as whom to log in to a set's login instance."""
    click.echo(f"login instance for {name}: {ref} at {login.sha[:12]}")
    click.echo(f"url       {login.url}")
    click.echo(f"user      {login.username}")
    click.echo(f"password  {login.password}")
    click.echo(f"log in to the providers there, then `lab accounts freeze {name}`")


def _account_leased(config: LabConfig, name: str) -> bool:
    """Return whether a run holds or waits for the set's lease."""
    state = _run(_client(config).status())
    resource = account_resource(name)
    return any(resource in lease["names"] for lease in [*state["leases"], *state["queue"]])


@contextlib.contextmanager
def _cli_errors() -> Iterator[None]:
    """Turn the expected failures of a lab command into CLI errors."""
    try:
        yield
    except subprocess.CalledProcessError as err:
        raise click.ClickException(f"{' '.join(err.cmd)} failed: {err.stderr or ''}") from err
    except (RuntimeError, OSError, ValueError) as err:
        raise click.ClickException(str(err)) from err


def _client(config: LabConfig) -> BrokerClient:
    """Return a broker client for this lab, leasing inside the session when it runs in one."""
    return BrokerClient(config.broker.socket, config.broker.heartbeat_s, session_lease())


def _run[T](coro: Coroutine[Any, Any, T]) -> T:
    """Run a broker coroutine, turning broker errors into CLI errors."""
    try:
        return asyncio.run(coro)
    except BrokerError as err:
        raise click.ClickException(str(err)) from err


def _print_position(position: int) -> None:
    """Report the queue position while blocked."""
    click.echo(f"queued at position {position}", err=True)


def _print_booting(seconds: float) -> None:
    """Report the wait for devices whose power just came on."""
    click.echo(f"devices powered on, waiting {seconds:.0f} s for them to boot", err=True)


def _describe(lease: dict[str, Any]) -> str:
    """Format one lease for status output."""
    names = ",".join(lease["names"]) or "-"
    # the broker's owner field carries the run's purpose, which names the ref
    session = f"  in session {lease['parent']}" if lease.get("parent") else ""
    return f"{lease['id']}  {lease['owner']}  {names}{session}"
