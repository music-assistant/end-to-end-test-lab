"""What one `lab run` starts: the runs its flags and --providers select, in order."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from labctl import areas
from labctl.config import PLAYER_KINDS
from labctl.devices import Device
from labctl.runs import parse_roles, role_kind


@dataclass(frozen=True)
class RunSpec:
    """One run of a `lab run`: its roles, pytest marker, leased resources and whether it reruns."""

    mode: str
    purpose: str
    roles: tuple[str, ...]
    marker: str
    # gate areas recorded in run.json and summary.json
    areas: tuple[str, ...] = ()
    account_set: str | None = None
    # provider domain of the media server the run starts
    media_server: str | None = None
    devices: tuple[str, ...] = ()
    # provider domain the run pins its devices' output to
    protocol: str | None = None
    rerun: bool = False
    deep: bool = False
    # collects the on-demand bench scenarios, whose tests container reaches labd
    on_demand: bool = False


def plan(
    ref: str,
    selected: areas.Providers,
    gate_areas: tuple[str, ...],
    all_areas: bool,
    deep: bool,
    keep: bool,
    test_expr: str | None,
    frozen_sets: Iterable[str],
    registry: Mapping[str, Device],
    on_demand: bool = False,
) -> tuple[RunSpec, ...]:
    """Return the runs to start, in order; raise ValueError for flags that contradict each other.

    `frozen_sets` are the account sets a deep run covers after the virtual players, `registry` the
    bench devices by id. `on_demand` adds the on-demand scenarios to the bench runs.
    """
    _check(selected, bool(gate_areas), all_areas, deep, keep, registry, on_demand)
    listed = parse_roles(",".join(selected.kinds)) if selected.kinds else ()
    if deep:
        # a deep run covers every area, so it keeps the audio source when --providers picks players
        players = areas.with_companion_roles(listed, _domains(listed)) or areas.DEEP_ROLES
        roles = areas.with_source(players, areas.AREA_ROLES)
        return _deep(ref, roles, test_expr, frozen_sets)
    specs: list[RunSpec] = []
    if all_areas:
        # the opt-in areas run only when --areas names them
        everything, marker = areas.all_areas(), areas.all_expression()
        purpose = areas.purpose("all", ref, keep=keep)
        specs.append(RunSpec("all", purpose, areas.all_roles(), marker, everything, rerun=True))
    elif gate_areas:
        domains = _domains(listed)
        purpose = areas.purpose("gate", ref, ",".join(gate_areas), ",".join(domains), keep=keep)
        roles = _narrowed(listed, gate_areas) if listed else areas.gate_roles(gate_areas)
        roles = areas.with_companion_roles(roles, domains)
        # --providers picks only the players, so a narrowed run keeps the areas' audio source
        roles = areas.with_source(roles, gate_areas)
        # most areas run on fixed roles, so the listed players get their own journeys
        marker = areas.gate_expression(gate_areas, domains)
        specs.append(RunSpec("gate", purpose, roles, marker, gate_areas, rerun=True))
    elif selected.passes:
        # without virtual roles only the bench scenarios have a player to run on
        marker = "smoke or bench" if listed else "bench"
        if not on_demand:
            marker = f"({marker}) and not on_demand"
        for protocol, devices in _by_protocol(selected.passes).items():
            purpose = areas.purpose("bench", ref, ",".join(devices), protocol, keep=keep)
            source = (areas.SOURCE_ROLE,) if protocol in areas.SOURCE_PROTOCOLS else ()
            spec = RunSpec(
                "bench",
                purpose,
                (*listed, *source),
                marker,
                devices=devices,
                protocol=protocol,
                on_demand=on_demand,
            )
            specs.append(spec)
    elif selected.account_sets or selected.media_servers:
        # the listed players are the stage of the runs below, not a gate of their own
        pass
    elif listed:
        domains = _domains(listed)
        purpose = areas.purpose("gate", ref, ",".join(domains), keep=keep)
        roles = areas.with_companion_roles(_with_core(listed), domains)
        marker = areas.gate_expression((), domains)
        specs.append(RunSpec("gate", purpose, roles, marker, rerun=True))
    else:
        roles = parse_roles(",".join(PLAYER_KINDS))
        purpose = areas.purpose("smoke", ref, keep=keep)
        specs.append(RunSpec("smoke", purpose, roles, "smoke"))
    stage = listed[:1] or ("sendspin-1",)
    for account_set in selected.account_sets:
        purpose = areas.purpose("music", ref, account_set, keep=keep)
        specs.append(RunSpec("music", purpose, stage, "music", account_set=account_set))
    for server in selected.media_servers:
        purpose = areas.purpose("media", ref, server, keep=keep)
        specs.append(RunSpec("media", purpose, stage, "media", media_server=server, rerun=True))
    return tuple(specs)


def _check(
    selected: areas.Providers,
    gate: bool,
    all_areas: bool,
    deep: bool,
    keep: bool,
    registry: Mapping[str, Device],
    on_demand: bool,
) -> None:
    """Raise ValueError for flag combinations `lab run` refuses."""
    if sum((gate, all_areas, deep)) > 1:
        raise ValueError("--areas, --all and --deep exclude each other")
    if deep and keep:
        raise ValueError("--deep starts several runs, --keep keeps one")
    if deep and (selected.account_sets or selected.media_servers or selected.devices):
        raise ValueError("--deep takes player providers only")
    if all_areas and selected != areas.Providers():
        raise ValueError("--all runs every provider, drop --providers")
    others = gate + bool(selected.passes)
    if keep and others + len(selected.account_sets + selected.media_servers) > 1:
        raise ValueError("--keep keeps one run, name one music provider and no areas or devices")
    if keep and len(_by_protocol(selected.passes)) > 1:
        raise ValueError("--keep keeps one run, name one protocol: <id>:<domain>")
    if gate and selected.devices:
        raise ValueError("gates do not collect bench scenarios, run the devices without --areas")
    if on_demand and not selected.devices:
        raise ValueError("--on-demand adds bench scenarios, list devices in --providers")
    if selected.devices and any(kind != "sendspin" for kind in selected.kinds):
        # the other kinds are discovered over the network device runs share, so two runs
        # would see each other's players under the same names
        raise ValueError("devices combine with sendspin players only")
    chosen = set(selected.devices)
    for set_id in chosen & set(registry):
        if members := chosen.intersection(registry[set_id].members):
            msg = f"{set_id} couples {', '.join(sorted(members))}, list the set or its members"
            raise ValueError(msg)


def _deep(
    ref: str, roles: tuple[str, ...], test_expr: str | None, frozen_sets: Iterable[str]
) -> tuple[RunSpec, ...]:
    """Return the deep run, then a music run per frozen account set on `sendspin-1`."""
    specs = [RunSpec("deep", areas.purpose("deep", ref), roles, "deep", deep=True)]
    # a -k expression names specific deep tests, so it skips the account sets
    if not test_expr:
        specs += [
            RunSpec(
                "deep",
                areas.purpose("deep", ref, name),
                ("sendspin-1",),
                "music",
                account_set=name,
                deep=True,
            )
            for name in sorted(frozen_sets)
        ]
    return tuple(specs)


def _by_protocol(passes: tuple[tuple[str, str], ...]) -> dict[str, tuple[str, ...]]:
    """Return the device ids of `passes` per protocol, both in sorted order."""
    devices: dict[str, list[str]] = {}
    for device_id, protocol in sorted(passes, key=lambda p: (p[1], p[0])):
        devices.setdefault(protocol, []).append(device_id)
    return {protocol: tuple(ids) for protocol, ids in devices.items()}


def _narrowed(listed: tuple[str, ...], gate_areas: tuple[str, ...]) -> tuple[str, ...]:
    """Return core's role and the journey areas' roles ahead of `listed`."""
    journeys = tuple(area for area in gate_areas if area in areas.JOURNEY_AREAS)
    return tuple(dict.fromkeys((*areas.gate_roles(journeys), *listed)))


def _with_core(roles: tuple[str, ...]) -> tuple[str, ...]:
    """Return core's own role ahead of `roles`, so core never skips for want of its player."""
    return tuple(dict.fromkeys((*areas.AREA_ROLES[areas.CORE_AREA], *roles)))


def _domains(roles: tuple[str, ...]) -> tuple[str, ...]:
    """Return the provider domains of `roles`, each once."""
    kinds = dict.fromkeys(role_kind(role) for role in roles)
    return tuple(areas.PLAYER_DOMAINS[kind] for kind in kinds)
