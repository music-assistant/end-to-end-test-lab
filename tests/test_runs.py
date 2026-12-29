"""Compose rendering and run summary totals."""

import dataclasses
import json
import os
import time
import tomllib
import xml.etree.ElementTree as ET
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace

import pytest

from labctl import runs
from labctl.analyze import SOURCE_TONE_HZ
from labctl.config import REPO_ROOT, AudioInput, BrokerConfig, HardwareConfig, LabConfig
from labctl.devices import Device, from_env
from labctl.frontend import Frontend
from labctl.refs import Checkout

JUNIT = """<?xml version="1.0" encoding="utf-8"?>
<testsuites><testsuite name="pytest" errors="1" failures="2" skipped="1" tests="7" time="3.2">
<testcase classname="x" name="a" time="1"/></testsuite></testsuites>
"""
# one failed, one errored at setup, one passed, one skipped
GATE_JUNIT = """<?xml version="1.0" encoding="utf-8"?>
<testsuites><testsuite name="pytest" errors="1" failures="1" skipped="1" tests="4">
<testcase classname="scenarios.gate.test_queue" name="test_queue[slim-1]"><failure/></testcase>
<testcase classname="scenarios.gate.test_queue" name="test_queue[dlna-1]"><error/></testcase>
<testcase classname="scenarios.gate.test_core" name="test_core"/>
<testcase classname="scenarios.gate.test_core" name="test_skip"><skipped/></testcase>
</testsuite></testsuites>
"""
SMOKE = runs.Selection("smoke")
MUSIC = runs.Selection("music")


@pytest.fixture
def config(tmp_path: Path) -> LabConfig:
    """Return a lab rooted in a temp dir."""
    broker = BrokerConfig(tmp_path / "sock", tmp_path / "state.json", 1, 120, 30)
    images = {"shairport": "mikebrady/shairport-sync:latest", "potoken": "pot:latest"}
    return LabConfig(tmp_path, broker, tmp_path / "server.git", "upstream", images)


def render(config: LabConfig, players: str) -> dict[str, dict[str, object]]:
    """Render the compose services of a run with the given player kinds."""
    run = runs.Run("r1", config.runs_dir / "r1", runs.parse_roles(players))
    project = runs.render_compose(
        run, config, Path("/wt"), "lab/ma:nightly", "tok", runs.Selection("smoke", "smoke")
    )
    services: dict[str, dict[str, object]] = project["services"]
    return services


def with_bench(config: LabConfig) -> LabConfig:
    """Add a hardware network and two registry devices to a lab."""
    hw = HardwareConfig(
        "lab-hw", "eth0", "10.50.0.0/24", "10.50.0.1", "10.50.0.32/27", "10.50.0.11"
    )
    devices = {"sonos-1": Device(("sonos",), "Office"), "wiim-1": Device(("wiim",), "Desk")}
    return dataclasses.replace(config, hardware=hw, devices=devices)


def test_one_sendspin(config: LabConfig) -> None:
    """One sendspin role gets one capture sidecar next to ma and tests."""
    services = render(config, "sendspin")
    assert list(services) == ["ma", "radio", "sendspin-1", "tests"]
    assert services["sendspin-1"]["command"] == [
        "lab-sendspin",
        "--role",
        "sendspin-1",
        "--dir",
        "/captures",
        "--server",
        "ma",
        "--identity",
        "r1-sendspin-1",
    ]
    assert "/wt:/src:ro" in services["ma"]["volumes"]  # type: ignore[operator]
    env = services["tests"]["environment"]
    assert env["LAB_ROLES"] == "sendspin-1"  # type: ignore[index]
    assert env["LAB_MA_URL"] == "http://ma:8095"  # type: ignore[index]
    assert services["tests"]["profiles"] == ["tests"]
    assert services["tests"]["command"][-4:] == [  # type: ignore[index]
        "-k",
        "smoke",
        "--junitxml",
        "/run/junit.xml",
    ]


def test_two_sendspin(config: LabConfig) -> None:
    """Repeating a kind numbers its roles."""
    services = render(config, "sendspin,sendspin")
    assert list(services) == ["ma", "radio", "sendspin-1", "sendspin-2", "tests"]
    assert services["tests"]["environment"]["LAB_ROLES"] == "sendspin-1,sendspin-2"  # type: ignore[index]


def test_source(config: LabConfig) -> None:
    """The audio source dials the run's server and has no capture or pacer of its own."""
    run = runs.Run("r1", config.runs_dir / "r1", ("slim-1", "source-1"))
    project = runs.render_compose(run, config, Path("/wt"), "img", "tok", SMOKE)
    services = project["services"]
    assert list(services) == ["ma", "radio", "slim-1-pacer", "slim-1", "source-1", "tests"]
    assert services["source-1"]["command"] == [
        "lab-source",
        "--server",
        "ma",
        "--name",
        "lab-source-1",
        "--frequency",
        str(SOURCE_TONE_HZ),
    ]
    assert "volumes" not in services["source-1"]
    assert project["volumes"] == {"slim-1-fifo": {}}
    assert services["tests"]["environment"]["LAB_ROLES"] == "slim-1,source-1"


@pytest.mark.parametrize(
    ("kind", "command_head"),
    [
        ("airplay", ["-a", "lab-airplay-1"]),
        ("dlna", ["gmediarender", "-f", "lab-dlna-1"]),
        ("cling", ["lab-cling-1"]),
        ("slim", ["sh", "-c"]),
        ("snap", ["snapclient", "--player", "file:filename=/fifo/pcm", "--hostID", "lab-snap-1"]),
        ("mpd", ["mpd", "--no-daemon"]),
        ("cast", ["python3", "-m", "labctl.cast_receiver", "--name", "lab-cast-1"]),
    ],
)
def test_fifo_player(config: LabConfig, kind: str, command_head: list[str]) -> None:
    """A FIFO-writing player starts after its pacer sidecar and shares the FIFO volume with it."""
    role = f"{kind}-1"
    project = runs.render_compose(
        runs.Run("r1", config.runs_dir / "r1", (role,)), config, Path("/wt"), "img", "tok", SMOKE
    )
    services = project["services"]
    assert list(services) == ["ma", "radio", f"{role}-pacer", role, "tests"]
    player, pacer = services[role], services[f"{role}-pacer"]
    assert player["command"][: len(command_head)] == command_head
    assert player["depends_on"] == {f"{role}-pacer": {"condition": "service_healthy"}}
    assert f"{role}-fifo:/fifo" in player["volumes"]
    assert f"{role}-fifo:/fifo" in pacer["volumes"]
    assert project["volumes"] == {f"{role}-fifo": {}}
    # only players that write as fast as the FIFO drains get a rate-limited pacer
    assert ("--bytes-per-second" in pacer["command"]) == (kind in ("slim", "mpd", "cast", "cling"))


def test_surround_player(config: LabConfig) -> None:
    """The player on a 5.1 sound card runs its own image; its pacer reads six channels."""
    run = runs.Run("r1", config.runs_dir / "r1", ("surround-1",))
    services = runs.render_compose(run, config, Path("/wt"), "img", "tok", SMOKE)["services"]
    player, pacer = services["surround-1"], services["surround-1-pacer"]
    assert player["image"] == runs.SURROUND_IMAGE
    assert player["command"][:7] == [
        "/fifo/pcm",
        "sendspin",
        "daemon",
        "--url",
        "ws://ma:8927/sendspin",
        "--name",
        "lab-surround-1",
    ]
    assert pacer["image"] == runs.PLAYERS_IMAGE
    assert pacer["command"][-2:] == ["--channels", "6"]


def test_load_roles_from_compose(config: LabConfig) -> None:
    """Pacer sidecars are not roles when a kept run is loaded back."""
    run = runs.Run("r1", config.runs_dir / "r1", runs.parse_roles("slim,sendspin"))
    run.dir.mkdir(parents=True)
    runs.write_compose(run, runs.render_compose(run, config, Path("/wt"), "img", "tok", SMOKE))
    (run.dir / runs.RUN_META).write_text("{}")
    assert runs.load(config, "r1").roles == ("slim-1", "sendspin-1")


def test_music_golden_and_app_vars(config: LabConfig, tmp_path: Path) -> None:
    """A music run mounts the account golden in place and the app vars file read-only."""
    app_vars = tmp_path / "app_vars.json"
    app_vars.write_text("{}")
    config = dataclasses.replace(config, app_vars_file=app_vars)
    golden = tmp_path / "accounts" / "spotify-a" / "data"
    run = runs.Run("r1", config.runs_dir / "r1", ("sendspin-1",), golden)
    project = runs.render_compose(run, config, Path("/wt"), "img", "tok", MUSIC)
    ma, tests = project["services"]["ma"], project["services"]["tests"]
    assert f"{golden}:/data" in ma["volumes"]
    assert f"{app_vars}:/secrets/app_vars.json:ro" in ma["volumes"]
    assert ma["environment"] == {"MASS_APP_VARS_FILE": "/secrets/app_vars.json"}
    assert not any(volume.endswith(":/music:ro") for volume in ma["volumes"])
    assert tests["command"][4:6] == ["-m", "music"]
    assert tests["environment"]["LAB_ACCOUNT_SET"] == "spotify-a"
    assert project["services"]["potoken"] == {"image": "pot:latest"}
    run.dir.mkdir(parents=True)
    runs.write_compose(run, project)
    (run.dir / runs.RUN_META).write_text("{}")
    assert runs.load(config, "r1").account_data == golden


def test_music_tests_share_server_network(config: LabConfig, tmp_path: Path) -> None:
    """Music scenarios reach the server's loopback; every run reads the server's data dir."""
    app_vars = tmp_path / "app_vars.json"
    app_vars.write_text("{}")
    config = dataclasses.replace(config, app_vars_file=app_vars)
    golden = tmp_path / "data"
    music = runs.Run("r1", config.runs_dir / "r1", ("sendspin-1",), golden)
    project = runs.render_compose(music, config, Path("/wt"), "img", "tok", MUSIC)
    tests = project["services"]["tests"]
    assert tests["network_mode"] == "service:ma"
    assert f"{golden}:/data:ro" in tests["volumes"]
    fresh = runs.Run("r2", config.runs_dir / "r2", ("sendspin-1",))
    project = runs.render_compose(fresh, config, Path("/wt"), "img", "tok", SMOKE)
    tests = project["services"]["tests"]
    assert "network_mode" not in tests
    assert f"{fresh.data_dir}:/data:ro" in tests["volumes"]


def test_music_server_can_be_traced(config: LabConfig, tmp_path: Path) -> None:
    """Only a music run's server takes SYS_PTRACE, for the Spotify Web API token."""
    app_vars = tmp_path / "app_vars.json"
    app_vars.write_text("{}")
    config = dataclasses.replace(config, app_vars_file=app_vars)
    music = runs.Run("r1", config.runs_dir / "r1", ("sendspin-1",), tmp_path / "data")
    services = runs.render_compose(music, config, Path("/wt"), "img", "tok", MUSIC)["services"]
    caps = {name: service["cap_add"] for name, service in services.items() if "cap_add" in service}
    assert caps == {"ma": ["SYS_PTRACE"]}
    fresh = runs.Run("r2", config.runs_dir / "r2", ("sendspin-1",))
    services = runs.render_compose(fresh, config, Path("/wt"), "img", "tok", SMOKE)["services"]
    assert not any("cap_add" in service for service in services.values())


def test_music_player_identities_per_set(config: LabConfig, tmp_path: Path) -> None:
    """Music run player identities follow the account set, not the run id."""
    app_vars = tmp_path / "app_vars.json"
    app_vars.write_text("{}")
    config = dataclasses.replace(config, app_vars_file=app_vars)
    golden = tmp_path / "accounts" / "spotify-a" / "data"
    roles = ("sendspin-1", "dlna-1", "slim-1")
    first, second = (
        runs.render_compose(
            runs.Run(run_id, config.runs_dir / run_id, roles, golden),
            config,
            Path("/wt"),
            "img",
            "tok",
            MUSIC,
        )["services"]
        for run_id in ("r1", "r2")
    )
    assert first["sendspin-1"]["command"][-1] == "spotify-a-sendspin-1"
    for role in roles:
        assert first[role]["command"] == second[role]["command"]


def test_music_needs_app_vars_file(config: LabConfig, tmp_path: Path) -> None:
    """A missing app vars file fails before docker turns its path into a directory."""
    config = dataclasses.replace(config, app_vars_file=tmp_path / "missing.json")
    run = runs.Run("r1", config.runs_dir / "r1", ("sendspin-1",), tmp_path / "data")
    with pytest.raises(RuntimeError, match="app vars file"):
        runs.render_compose(run, config, Path("/wt"), "img", "tok", MUSIC)


def test_unknown_kind() -> None:
    """Only implemented player kinds are accepted."""
    with pytest.raises(ValueError, match="unknown player kind"):
        runs.parse_roles("sendspin,chromecast")


def test_junit_totals(tmp_path: Path) -> None:
    """Totals come from the testsuite attributes."""
    path = tmp_path / "junit.xml"
    path.write_text(JUNIT)
    assert runs.junit_totals(path) == {"tests": 7, "failures": 2, "errors": 1, "skipped": 1}


@pytest.mark.parametrize(
    ("selection", "args"),
    [
        (runs.Selection("smoke"), ["/src/scenarios", "-p", "no:cacheprovider", "-m", "smoke"]),
        (
            runs.Selection("gate", "smoke"),
            ["/src/scenarios", "-p", "no:cacheprovider", "-m", "gate", "-k", "smoke"],
        ),
        (
            runs.Selection("gate", node_ids=("/src/a.py::t[x]", "/src/b.py::t")),
            ["/src/a.py::t[x]", "/src/b.py::t", "-p", "no:cacheprovider", "-m", "gate"],
        ),
    ],
)
def test_pytest_command(selection: runs.Selection, args: list[str]) -> None:
    """Node ids replace the scenarios dir; -k only follows the marker when given."""
    assert selection.pytest_command() == ["pytest", *args, "--junitxml", "/run/junit.xml"]


def test_run_json_round_trip(config: LabConfig) -> None:
    """Areas, the deep flag and the purpose come back from run.json when a run is loaded."""
    checkout = Checkout("dev", "a" * 40, Path("/wt"), "img")
    run = runs.create(
        config, checkout, ("slim-1",), areas=("queue",), deep=True, purpose="gate dev queue"
    )
    runs.write_compose(run, runs.render_compose(run, config, Path("/wt"), "img", "tok", SMOKE))
    loaded = runs.load(config, run.id)
    assert (loaded.areas, loaded.deep, loaded.purpose) == (("queue",), True, "gate dev queue")


def test_account_run_owns_its_set(
    config: LabConfig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run on an account set hands the set's data to the invoking user when it is created.

    A run without an account set has no set to hand back.
    """
    owned: list[Path] = []
    monkeypatch.setattr(runs, "chown_to_me", owned.append)
    checkout = Checkout("dev", "a" * 40, Path("/wt"), "img")
    golden = tmp_path / "accounts" / "spotify-a" / "data"
    runs.create(config, checkout, ("slim-1",))
    assert owned == []
    runs.create(config, checkout, ("sendspin-1",), golden)
    assert owned == [golden]


def test_frontend_build_is_served(config: LabConfig) -> None:
    """A run on a frontend ref mounts its copy of the build where the entrypoint looks for it.

    A missing copy fails the run instead of becoming an empty directory, and the run still loads.
    """
    checkout = Checkout("dev", "a" * 40, Path("/wt"), "img")
    run = runs.create(config, checkout, ("slim-1",))
    package = run.frontend_dir / "music_assistant_frontend"
    project = runs.render_compose(run, config, Path("/wt"), "img", "tok", SMOKE, frontend=package)
    assert project["services"]["ma"]["volumes"][3] == {
        "type": "bind",
        "source": str(package),
        "target": "/frontend/music_assistant_frontend",
        "read_only": True,
        "bind": {"create_host_path": False},
    }
    pinned = render(config, "slim")["ma"]["volumes"]
    assert not any("/frontend" in str(volume) for volume in pinned)  # type: ignore[attr-defined]
    runs.write_compose(run, project)
    assert runs.load(config, run.id).data_dir == run.dir / "data"


@pytest.mark.parametrize(
    ("served", "recorded"),
    [
        (None, None),
        (
            Frontend("pr/12", "f" * 40, "2.17.409-3-gfff", Path("/p")),
            {"ref": "pr/12", "sha": "f" * 40, "version": "2.17.409-3-gfff"},
        ),
    ],
)
def test_frontend_is_recorded(
    config: LabConfig, served: Frontend | None, recorded: dict[str, str] | None
) -> None:
    """run.json and summary.json record the frontend's ref, sha and version, null without one."""
    checkout = Checkout("dev", "a" * 40, Path("/wt"), "img", served)
    run = runs.create(config, checkout, ("slim-1",))
    summary = runs.write_summary(run, checkout, "digest", 1.0, 0)
    assert json.loads((run.dir / runs.RUN_META).read_text())["frontend"] == recorded
    assert summary["frontend"] == recorded
    assert json.loads((run.dir / "summary.json").read_text())["frontend"] == recorded


def test_frontend_area_runs_its_tests_in_the_browser_image(config: LabConfig) -> None:
    """A run with the frontend area runs its tests in the browser image, under an init process.

    Its players keep the players image, and a run without the area is unchanged.
    """
    run = runs.Run("r1", config.runs_dir / "r1", ("slim-1", "sendspin-1"), areas=("frontend",))
    services = runs.render_compose(run, config, Path("/wt"), "img", "tok", SMOKE)["services"]
    assert (services["tests"]["image"], services["tests"]["init"]) == (runs.BROWSER_IMAGE, True)
    assert services["sendspin-1"]["image"] == services["slim-1"]["image"] == runs.PLAYERS_IMAGE
    for areas in [(), ("queue",)]:
        plain = dataclasses.replace(run, areas=areas)
        tests = runs.render_compose(plain, config, Path("/wt"), "img", "tok", SMOKE)["services"]
        assert tests["tests"]["image"] == runs.PLAYERS_IMAGE
        assert "init" not in tests["tests"]


@pytest.mark.parametrize(
    ("build", "image", "directory"),
    [
        (runs.build_browser_image, "lab/browser:latest", "images/browser"),
        (runs.build_surround_image, "lab/surround-player:latest", "images/surround-player"),
        (runs.build_cling_image, "lab/cling-player:latest", "images/cling-player"),
    ],
)
def test_build_image(
    monkeypatch: pytest.MonkeyPatch, build: Callable[[], str], image: str, directory: str
) -> None:
    """An image only some runs need builds from its directory, with docker's cache and no pull."""
    built: list[tuple[str, ...]] = []

    def docker(*args: str) -> str:
        built.append(args)
        return ""

    monkeypatch.setattr(runs, "_docker", docker)
    assert build() == image
    assert built == [("build", "-q", "-t", image, str(REPO_ROOT / directory))]


def test_browser_image_matches_players_image_and_pin() -> None:
    """The browser image builds on the players image, with the Playwright of the `browser` extra."""
    dockerfile = (REPO_ROOT / "images/browser/Dockerfile").read_text()
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text())
    [pin] = pyproject["project"]["optional-dependencies"]["browser"]
    assert f"FROM {runs.PLAYERS_IMAGE}\n" in dockerfile
    assert f"pip install --no-cache-dir {pin} " in dockerfile


def test_runs_mount_docker_socket(config: LabConfig, tmp_path: Path) -> None:
    """Fresh and music runs hand the tests container the docker socket and their project."""
    tests = render(config, "slim")["tests"]
    assert "/var/run/docker.sock:/var/run/docker.sock" in tests["volumes"]  # type: ignore[operator]
    assert tests["environment"]["LAB_COMPOSE_PROJECT"] == "lab-r1"  # type: ignore[index]
    app_vars = tmp_path / "app_vars.json"
    app_vars.write_text("{}")
    config = dataclasses.replace(config, app_vars_file=app_vars)
    run = runs.Run("r1", config.runs_dir / "r1", ("slim-1",), tmp_path / "data")
    music = runs.render_compose(run, config, Path("/wt"), "img", "tok", MUSIC)["services"]["tests"]
    assert "/var/run/docker.sock:/var/run/docker.sock" in music["volumes"]
    assert music["environment"]["LAB_COMPOSE_PROJECT"] == "lab-r1"


def test_on_demand_run_reaches_labd(config: LabConfig) -> None:
    """An on-demand run hands the tests container labd's socket and the lease to cycle under."""
    run = runs.Run("r1", config.runs_dir / "r1", ("slim-1",))
    project = runs.render_compose(run, config, Path("/wt"), "img", "tok", SMOKE, "lease-1")
    tests = project["services"]["tests"]
    assert f"{config.broker.socket}:/labd.sock" in tests["volumes"]
    assert tests["environment"]["LAB_BROKER_SOCKET"] == "/labd.sock"
    assert tests["environment"]["LAB_BROKER_LEASE"] == "lease-1"
    plain = render(config, "slim")["tests"]
    assert f"{config.broker.socket}:/labd.sock" not in plain["volumes"]  # type: ignore[operator]
    assert "LAB_BROKER_LEASE" not in plain["environment"]  # type: ignore[operator]


def test_fresh_run_music_folders(config: LabConfig) -> None:
    """Without an account set the tone library and the run's writable folder are below /music.

    The tag test set has a folder of its own, outside /music.
    """
    checkout = Checkout("dev", "a" * 40, Path("/wt"), "img")
    run = runs.create(config, checkout, ("slim-1",))
    assert run.music_extra_dir.is_dir()
    assert run.tags_dir.is_dir()
    services = runs.render_compose(run, config, Path("/wt"), "img", "tok", SMOKE)["services"]
    assert services["ma"]["volumes"][-4:] == [
        "/music",
        f"{run.tones_dir}:/music/tones:ro",
        f"{run.music_extra_dir}:/music/extra",
        f"{run.tags_dir}:/tags:ro",
    ]
    assert f"{run.dir}:/run" in services["tests"]["volumes"]


def test_failed_node_ids(tmp_path: Path) -> None:
    """Failures and errors are failed, as container node ids; passes and skips are not."""
    path = tmp_path / "junit.xml"
    path.write_text(GATE_JUNIT)
    assert runs.failed_node_ids(path) == (
        "/src/scenarios/gate/test_queue.py::test_queue[slim-1]",
        "/src/scenarios/gate/test_queue.py::test_queue[dlna-1]",
    )


def test_known_red_outcome() -> None:
    """An xfail skip is a known red, apart from a plain skip; neither counts as failed."""
    known = ET.fromstring('<testcase><skipped type="pytest.xfail" message="known red"/></testcase>')
    skipped = ET.fromstring('<testcase><skipped type="pytest.skip" message="no role"/></testcase>')
    assert (runs.outcome(known), runs.outcome(skipped)) == ("known", "skip")


def test_failed_checkpoints(tmp_path: Path) -> None:
    """Failed tests map to their failed or else last checkpoint, `-` without one."""
    path = tmp_path / "junit.xml"
    path.write_text(
        GATE_JUNIT.replace(
            "<failure/>",
            '<properties><property name="checkpoint" value="play"/>'
            '<property name="failed_checkpoint" value="seek"/></properties><failure/>',
        )
    )
    assert runs.failed_checkpoints(path) == {
        "/src/scenarios/gate/test_queue.py::test_queue[slim-1]": "seek",
        "/src/scenarios/gate/test_queue.py::test_queue[dlna-1]": "-",
    }


def test_prune_captures(tmp_path: Path) -> None:
    """Only roles a failed test ran on or used keep their capture files."""
    run = runs.Run("r1", tmp_path, ())
    run.captures_dir.mkdir()
    for role in ("slim-1", "slim-2", "dlna-1", "snap-1"):
        for suffix in (".pcm", ".stamps", ".json"):
            (run.captures_dir / f"{role}{suffix}").write_text("")
    (tmp_path / "junit.xml").write_text(
        GATE_JUNIT.replace(
            "<failure/>",
            '<properties><property name="role" value="slim-2"/></properties><failure/>',
        )
    )
    runs.prune_captures(run)
    kept = {path.stem for path in run.captures_dir.iterdir()}
    assert kept == {"slim-1", "slim-2", "dlna-1"}
    assert len(list(run.captures_dir.iterdir())) == 9


def test_rerun_outcomes() -> None:
    """A rerun test passes on the second try unless it failed again."""
    assert runs.rerun_outcomes(("a", "b"), ("b",)) == [
        {"test": "a", "first": "fail", "second": "pass"},
        {"test": "b", "first": "fail", "second": "fail"},
    ]


def test_fresh_run_radio(config: LabConfig, tmp_path: Path) -> None:
    """A run without an account set has the mock radio; a music run has none."""
    services = render(config, "sendspin")
    assert services["radio"]["image"] == runs.PLAYERS_IMAGE
    assert services["tests"]["environment"]["LAB_RADIO_URL"] == "http://radio:8000"  # type: ignore[index]
    app_vars = tmp_path / "app_vars.json"
    app_vars.write_text("{}")
    config = dataclasses.replace(config, app_vars_file=app_vars)
    run = runs.Run("r1", config.runs_dir / "r1", ("sendspin-1",), tmp_path / "data")
    services = runs.render_compose(run, config, Path("/wt"), "img", "tok", MUSIC)["services"]
    assert "radio" not in services
    assert "LAB_RADIO_URL" not in services["tests"]["environment"]


def test_hardware_profile(config: LabConfig) -> None:
    """A device run joins the shared macvlan network, publishes no port and lists its devices."""
    config = with_bench(config)
    run = runs.Run(
        "r1", config.runs_dir / "r1", ("sendspin-1",), devices=("sonos-1",), protocol="sonos"
    )
    project = runs.render_compose(run, config, Path("/wt"), "img", "tok", SMOKE)
    assert project["networks"] == {"default": {"name": "lab-hw", "external": True}}
    assert "ports" not in project["services"]["ma"]
    env = project["services"]["tests"]["environment"]
    assert env["LAB_DEVICES"] == (
        '{"sonos-1": {"capture": "", "deviceids": [], "esphome": "", "input": "", "members": [],'
        ' "name": "Office", "power": [], "probe": "", "providers": ["sonos"]}}'
    )
    assert env["LAB_PROTOCOL"] == "sonos"
    # service names are shared with other runs on that network: containers use scoped aliases
    assert project["services"]["ma"]["networks"] == {"default": {"aliases": ["lab-r1-ma"]}}
    assert env["LAB_MA_URL"] == "http://lab-r1-ma:8095"
    assert env["LAB_RADIO_URL"] == "http://lab-r1-radio:8000"
    assert "lab-r1-ma" in project["services"]["sendspin-1"]["command"]


def test_set_run_lists_its_members(config: LabConfig) -> None:
    """A home theater set's run hands the scenarios the set and the entries of its members."""
    members = {
        "tv-1": Device(("airplay",), "Office TV", ("4",)),
        "homepods-1": Device(("airplay",), "HomePods", ("1", "4")),
    }
    home_cinema = Device(("airplay",), "Home Cinema", members=tuple(members))
    config = dataclasses.replace(
        with_bench(config), devices={**members, "hometheater-1": home_cinema}
    )
    run = runs.Run("r1", config.runs_dir / "r1", (), devices=("hometheater-1",), protocol="airplay")
    project = runs.render_compose(run, config, Path("/wt"), "img", "tok", SMOKE)
    env = project["services"]["tests"]["environment"]
    assert from_env(env["LAB_DEVICES"]) == {"hometheater-1": home_cinema}
    assert from_env(env["LAB_MEMBERS"]) == members


def test_recordings(config: LabConfig) -> None:
    """A run records each leased device's capture under its id, and each input it holds."""
    tv = Device(("airplay",), "Office TV", deviceids=("02:00:00:00:00:01",), capture="hw:CARD=U")
    homepods = Device(("airplay",), "HomePods", deviceids=("02:00:00:00:00:02",))
    home_cinema = Device(("airplay",), "Home Cinema", members=("tv-1", "homepods-1"))
    config = dataclasses.replace(
        with_bench(config),
        devices={"tv-1": tv, "homepods-1": homepods, "hometheater-1": home_cinema},
        inputs={"mic:1": AudioInput("hw:2", 4, 1), "line:3": AudioInput("hw:2", 4, 3)},
    )
    hdmi = runs.Recording("tv-1", "hw:CARD=U", 2)
    line = runs.Recording("line-3", "hw:2", 4, 3)
    assert runs.recordings(config, ("hometheater-1",), ("line:3",)) == (hdmi, line)
    assert runs.recordings(config, ("homepods-1",), ()) == ()


def test_recorders(config: LabConfig) -> None:
    """Each sound card gets one sidecar, outside the run's network, that writes its recordings."""
    config = with_bench(config)
    recordings = (
        runs.Recording("tv-1", "hw:CARD=U25854,DEV=0", 2),
        runs.Recording("mic-1", "hw:CARD=Interface,DEV=0", 8, 1),
        runs.Recording("line-3", "hw:CARD=Interface,DEV=0", 8, 5),
    )
    run = runs.Run("r1", config.runs_dir / "r1", (), devices=("sonos-1",), recordings=recordings)
    services = runs.render_compose(run, config, Path("/wt"), "img", "tok", SMOKE)["services"]
    assert "line-3-recorder" not in services
    recorder = services["mic-1-recorder"]
    assert recorder["command"] == [
        *("python3", "-m", "labctl.pacer", "--dir", "/captures"),
        *("--channels", "8", "--alsa", "hw:CARD=Interface,DEV=0"),
        *("--capture", "mic-1=1", "--capture", "line-3=5"),
    ]
    assert recorder["devices"] == ["/dev/snd:/dev/snd"]
    assert f"{run.captures_dir}:/captures" in recorder["volumes"]
    assert recorder["network_mode"] == "none"
    assert "networks" not in recorder
    tv = services["tv-1-recorder"]["command"]
    assert tv[-6:] == ["--channels", "2", "--alsa", "hw:CARD=U25854,DEV=0", "--capture", "tv-1"]
    assert services["tests"]["environment"]["LAB_RECORDINGS"] == "tv-1,mic-1,line-3"
    assert render(config, "slim")["tests"]["environment"]["LAB_RECORDINGS"] == ""  # type: ignore[index]


def test_stop_recorders(config: LabConfig, monkeypatch: pytest.MonkeyPatch) -> None:
    """Stopping a run's recorders stops one sidecar per sound card, and nothing without one."""
    calls: list[tuple[str, ...]] = []
    monkeypatch.setattr(runs, "_compose", lambda run, *args: calls.append(args) or "")
    recordings = (
        runs.Recording("tv-1", "hw:CARD=U25854,DEV=0", 2),
        runs.Recording("mic-1", "hw:CARD=Interface,DEV=0", 8, 1),
        runs.Recording("line-3", "hw:CARD=Interface,DEV=0", 8, 5),
    )
    runs.stop_recorders(runs.Run("r1", config.runs_dir / "r1", (), recordings=recordings))
    runs.stop_recorders(runs.Run("r2", config.runs_dir / "r2", ()))
    assert calls == [("stop", "-t", str(runs.STOP_TIMEOUT_S), "tv-1-recorder", "mic-1-recorder")]


def test_bridge_profile_has_no_devices(config: LabConfig) -> None:
    """A bridge run publishes the server port and hands the scenarios an empty device map."""
    services = render(config, "sendspin")
    assert services["ma"]["ports"] == ["127.0.0.1::8095"]
    assert services["tests"]["environment"]["LAB_DEVICES"] == "{}"  # type: ignore[index]
    assert services["tests"]["environment"]["LAB_MEMBERS"] == "{}"  # type: ignore[index]


def test_load_devices(config: LabConfig) -> None:
    """Leased devices come back from run.json when a run is loaded."""
    config = with_bench(config)
    checkout = Checkout("dev", "a" * 40, Path("/wt"), "img")
    run = runs.create(config, checkout, ("sendspin-1",), devices=("sonos-1",), protocol="sonos")
    runs.write_compose(run, runs.render_compose(run, config, Path("/wt"), "img", "tok", SMOKE))
    loaded = runs.load(config, run.id)
    assert (loaded.devices, loaded.protocol) == (("sonos-1",), "sonos")


def test_load_recordings(config: LabConfig) -> None:
    """A run's recordings come back from run.json when it is loaded."""
    config = with_bench(config)
    checkout = Checkout("dev", "a" * 40, Path("/wt"), "img")
    recordings = (runs.Recording("tv-1", "hw:1", 2), runs.Recording("mic-1", "hw:2", 4, 1))
    run = runs.create(config, checkout, (), devices=("sonos-1",), recordings=recordings)
    runs.write_compose(run, runs.render_compose(run, config, Path("/wt"), "img", "tok", SMOKE))
    assert runs.load(config, run.id).recordings == recordings


GB = 1_000_000_000


def _old_run(config: LabConfig, name: str, *, compose: bool = False) -> Path:
    """Create a run directory last changed two hours ago."""
    run_dir = config.runs_dir / name
    run_dir.mkdir(parents=True)
    if compose:
        (run_dir / "compose.yml").write_text("services: {}\n")
    stamp = time.time() - 7200
    os.utime(run_dir, (stamp, stamp))
    return run_dir


def _disk(monkeypatch: pytest.MonkeyPatch, config: LabConfig, size_gb: int) -> None:
    """Fake a disk of `size_gb` GB on which every run directory takes 1 GB."""

    def usage(_path: object) -> SimpleNamespace:
        return SimpleNamespace(free=(size_gb - len(list(config.runs_dir.iterdir()))) * GB)

    monkeypatch.setattr(runs.shutil, "disk_usage", usage)
    monkeypatch.setattr(runs, "chown_to_me", lambda _path: None)


def test_prune_for_space_deletes_the_oldest_finished_runs(
    config: LabConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Runs go oldest first until the disk has room; a run that is up and a fresh one stay."""
    for name in ("20261101-000000-aaaa", "20261103-000000-cccc", "20261104-000000-dddd"):
        _old_run(config, name)
    _old_run(config, "20261102-000000-bbbb", compose=True)
    (config.runs_dir / "20261105-000000-eeee").mkdir()
    monkeypatch.setattr(runs, "is_up", lambda run: run.dir.name == "20261102-000000-bbbb")
    _disk(monkeypatch, config, size_gb=5)

    removed = runs.prune_for_space(config, 2 * GB)

    assert removed == ["20261101-000000-aaaa", "20261103-000000-cccc"]
    assert sorted(path.name for path in config.runs_dir.iterdir()) == [
        "20261102-000000-bbbb",
        "20261104-000000-dddd",
        "20261105-000000-eeee",
    ]


def test_prune_for_space_leaves_everything_when_the_disk_has_room(
    config: LabConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nothing is deleted while the disk has the room asked for."""
    _old_run(config, "20261101-000000-aaaa")
    _disk(monkeypatch, config, size_gb=12)

    assert runs.prune_for_space(config, 10 * GB) == []
    assert (config.runs_dir / "20261101-000000-aaaa").exists()


def test_prune_for_space_never_deletes_a_fresh_run(
    config: LabConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run that changed within the last hour stays, however full the disk is."""
    (config.runs_dir / "20261105-000000-eeee").mkdir(parents=True)
    _disk(monkeypatch, config, size_gb=1)

    assert runs.prune_for_space(config, 10 * GB) == []
    assert (config.runs_dir / "20261105-000000-eeee").exists()


def test_media_server(config: LabConfig, monkeypatch: pytest.MonkeyPatch) -> None:
    """A media server run starts its server with the media library, on the VM's loopback only."""
    checkout = Checkout("dev", "a" * 40, Path("/wt"), "img")
    run = runs.create(config, checkout, ("sendspin-1",), media_server="jellyfin")
    project = runs.render_compose(run, config, Path("/wt"), "img", "tok", SMOKE)
    service = project["services"]["jellyfin"]
    # lab.toml names no image for it, so it follows the stable release
    assert (service["image"], service["pull_policy"]) == ("jellyfin/jellyfin:latest", "daily")
    assert service["ports"] == ["127.0.0.1::8096"]
    assert service["volumes"] == [f"{run.media_library_dir}:/media:ro"]
    assert service["dns"] == ["127.0.0.1"]
    assert project["services"]["tests"]["environment"]["LAB_MEDIA_SERVER"] == "jellyfin"

    runs.write_compose(run, project)
    loaded = runs.load(config, run.id)
    assert loaded.media_server == "jellyfin"
    monkeypatch.setattr(runs, "_compose", lambda run, *args: "127.0.0.1:32768\n")
    user = runs.media_server(loaded).setups()[0]["user"]
    assert user["url"] == "http://jellyfin:8096"
    assert user["password"] == service["environment"]["LAB_MEDIA_PASSWORD"]


def test_media_server_image_and_password(config: LabConfig) -> None:
    """`[images]` can name another image, and every run gets a password of its own."""
    config = dataclasses.replace(config, images={**config.images, "jellyfin": "jf:old"})
    run = runs.Run("r1", config.runs_dir / "r1", ("sendspin-1",), media_server="jellyfin")
    first, second = (
        runs.render_compose(run, config, Path("/wt"), "img", "tok", SMOKE)["services"]["jellyfin"]
        for _ in range(2)
    )
    assert first["image"] == "jf:old"
    assert first["environment"] != second["environment"]


def test_plex(config: LabConfig, monkeypatch: pytest.MonkeyPatch) -> None:
    """Plex runs with its own settings: open to the run's network, with internet, no password."""
    run = runs.create(
        config, Checkout("dev", "a" * 40, Path("/wt"), "img"), ("sendspin-1",), media_server="plex"
    )
    project = runs.render_compose(run, config, Path("/wt"), "img", "tok", SMOKE)
    service = project["services"]["plex"]
    assert (service["image"], service["hostname"]) == ("plexinc/pms-docker:latest", "plex")
    assert list(service["environment"]) == ["ALLOWED_NETWORKS"]
    assert "dns" not in service
    runs.write_compose(run, project)
    monkeypatch.setattr(runs, "_compose", lambda run, *args: "127.0.0.1:32768\n")
    assert len(runs.media_server(runs.load(config, run.id)).setups()) == 2


def test_other_runs_have_no_media_server(config: LabConfig) -> None:
    """A run without a media server renders none and has no client for one."""
    run = runs.Run("r1", config.runs_dir / "r1", ("sendspin-1",))
    services = runs.render_compose(run, config, Path("/wt"), "img", "tok", SMOKE)["services"]
    assert "jellyfin" not in services
    with pytest.raises(RuntimeError, match="r1 has no media server"):
        runs.media_server(run)
