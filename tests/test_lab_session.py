"""The host's lab-session helper: its bench config, and the addresses and devices of a session."""

import subprocess
from pathlib import Path

import pytest

from labctl.config import REPO_ROOT

HELPER = REPO_ROOT / "deploy" / "v2" / "lab-session"
BENCH = """\
LAB_BRIDGE=vmbr0
LAB_VLAN=
LAB_SUBNET=10.50.0.0/24
LAB_GATEWAY=10.50.0.1
LAB_HOST_IP=10.50.0.10
LAB_CONTROL_IP=10.50.0.2
LAB_CHORES_IP=10.50.0.3
LAB_BUILD_IP=10.50.0.30
LAB_SESSION_START=10.50.0.101
LAB_RUN_START=10.50.0.128
"""
# a HAOS VM's interfaces as its guest agent reports them, through `qm guest cmd`
AGENT_INTERFACES = """\
[
   {
      "ip-addresses" : [{"ip-address" : "127.0.0.1", "ip-address-type" : "ipv4", "prefix" : 8}],
      "name" : "lo"
   },
   {
      "ip-addresses" : [
         {"ip-address" : "10.50.0.73", "ip-address-type" : "ipv4", "prefix" : 24},
         {"ip-address" : "fe80::b906:7c96:722f:b823", "ip-address-type" : "ipv6", "prefix" : 64}
      ],
      "name" : "enp6s18"
   },
   {
      "ip-addresses" : [{"ip-address" : "172.30.232.1", "ip-address-type" : "ipv4", "prefix" : 23}],
      "name" : "hassio"
   }
]
"""


def helper(tmp_path: Path, bench: str, script: str) -> subprocess.CompletedProcess[str]:
    """Run `script` after the helper read `bench` as its bench config."""
    bench_file = tmp_path / "bench.env"
    bench_file.write_text(bench)
    command = f'source "$1"; BENCH="$2"; read_bench; {script}'
    return subprocess.run(
        ["bash", "-c", command, "bash", HELPER, bench_file],
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.mark.parametrize(("session", "address"), [(1, "10.50.0.101"), (16, "10.50.0.116")])
def test_session_address(tmp_path: Path, session: int, address: str) -> None:
    """Session n gets the n-th address from LAB_SESSION_START."""
    assert helper(tmp_path, BENCH, f"session_address {session}").stdout.strip() == address


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("LAB_BRIDGE", "vmbr0,firewall=1"),
        ("LAB_VLAN", "4095"),
        ("LAB_SUBNET", "10.50.0.0/16"),
        ("LAB_SUBNET", "10.50.0.1/24"),
        ("LAB_GATEWAY", "10.50.0.1 x"),
        ("LAB_BUILD_IP", "10.51.0.30"),
        ("LAB_SESSION_START", "10.50.0.0"),
        # session 16 would be past .254
        ("LAB_SESSION_START", "10.50.0.240"),
        # inside the session addresses
        ("LAB_HOST_IP", "10.50.0.110"),
        ("LAB_RUN_START", "10.50.0.130"),
        # session 16's block would be past .255
        ("LAB_RUN_START", "10.50.0.136"),
        ("LAB_HAOS_MEMORY", "512"),
        ("LAB_HAOS_MEMORY", "4G"),
        ("LAB_HAOS_ESPHOME", "10.50.0.86;reboot"),
        ("LAB_HAOS_ESPHOME", "voice-*"),
        ("LAB_HAOS_FIRST_ID", "99"),
        ("LAB_HAOS_FIRST_ID", "3e2"),
        # HAOS VMs that would share ids with the session containers, 201-216
        ("LAB_HAOS_FIRST_ID", "190"),
        ("LAB_HAOS_FIRST_ID", "215"),
    ],
)
def test_bad_bench_value(tmp_path: Path, key: str, value: str) -> None:
    """The helper refuses a bench config value it cannot use as it is."""
    result = helper(tmp_path, f"{BENCH}{key}='{value}'\n", "echo read")
    assert (result.returncode, result.stdout) == (1, "")
    assert f"bad {key}" in result.stderr


@pytest.mark.parametrize(
    ("session", "shim", "ip_range"),
    [(1, "10.50.0.128", "10.50.0.128/29"), (16, "10.50.0.248", "10.50.0.248/29")],
)
def test_run_network(tmp_path: Path, session: int, shim: str, ip_range: str) -> None:
    """Session n's device runs get the n-th /29 from LAB_RUN_START, its first address the shim."""
    assert helper(tmp_path, BENCH, f"run_network {session}").stdout.split() == [shim, ip_range]


def test_vlan_tag(tmp_path: Path) -> None:
    """A VLAN tag for a VLAN-aware bridge passes."""
    assert helper(tmp_path, f"{BENCH}LAB_VLAN=50\n", "echo $LAB_VLAN").stdout == "50\n"


@pytest.mark.parametrize(
    ("bench", "slot", "vmid"),
    [(BENCH, 1, 301), (f"{BENCH}LAB_HAOS_FIRST_ID=184\n", 16, 200), (BENCH, 16, 316)],
)
def test_haos_vmid(tmp_path: Path, bench: str, slot: int, vmid: int) -> None:
    """HAOS VM n is VM LAB_HAOS_FIRST_ID+n, 300+n by default."""
    assert helper(tmp_path, bench, f"haos_vmid {slot}").stdout == f"{vmid}\n"


@pytest.mark.parametrize("slot", ["0", "17", "1x"])
def test_bad_haos_number(tmp_path: Path, slot: str) -> None:
    """A HAOS number outside 1-16 is refused."""
    result = helper(tmp_path, BENCH, f"haos_vmid {slot}")
    assert (result.returncode, result.stdout) == (2, "")


def test_haos_memory_default(tmp_path: Path) -> None:
    """A bench config without LAB_HAOS_MEMORY gives HAOS VMs 4 GB."""
    assert helper(tmp_path, BENCH, "echo $LAB_HAOS_MEMORY").stdout == "4096\n"


def test_vm_address(tmp_path: Path) -> None:
    """A VM's address is the one its guest agent reports on the lab network."""
    agent = tmp_path / "agent.json"
    agent.write_text(AGENT_INTERFACES)
    result = helper(tmp_path, BENCH, f'qm() {{ cat "{agent}"; }}; vm_address 900')
    assert result.stdout == "10.50.0.73\n"


def test_vm_address_without_agent(tmp_path: Path) -> None:
    """A VM whose guest agent does not answer yet has no address."""
    script = 'qm() { echo "QEMU guest agent is not running" >&2; return 255; }; vm_address 900'
    assert helper(tmp_path, BENCH, script).stdout == ""


def _vm_conf(confs: Path, vmid: int, name: str, tags: str, *, template: bool = True) -> None:
    lines = [f"name: {name}", f"tags: {tags}", *(["template: 1"] if template else [])]
    (confs / f"{vmid}.conf").write_text("\n".join(lines) + "\n")


def test_haos_templates_by_build_time(tmp_path: Path) -> None:
    """Templates go oldest first by the build time in their name, not by id, which refreshes reuse.

    One from before those names comes first; a clone and a VM that is no template are no templates.
    """
    confs = tmp_path / "qemu-server"
    confs.mkdir()
    _vm_conf(confs, 901, "haos-template", "haos-template;lab-v2")
    _vm_conf(confs, 900, "haos-template-20261223053000", "haos-template;lab-v2")
    _vm_conf(confs, 902, "haos-template-20261222053000", "haos-template;lab-v2")
    _vm_conf(confs, 903, "haos-template-20261224053000", "lab-v2", template=False)
    _vm_conf(confs, 301, "haos-1", "haos-clone;lab-v2", template=False)
    result = helper(tmp_path, BENCH, f'QEMU_CONFS="{confs}"; haos_templates')
    assert result.stdout == "901\n902\n900\n"


def test_haos_templates_none(tmp_path: Path) -> None:
    """A bench without a HAOS template lists none, and that is no failure."""
    result = helper(tmp_path, BENCH, f'QEMU_CONFS="{tmp_path}"; set -o pipefail; haos_templates')
    assert (result.returncode, result.stdout) == (0, "")


def test_haos_templates_of_one_name_by_id(tmp_path: Path) -> None:
    """Templates of one name, as from before the build times, go by id as a number."""
    confs = tmp_path / "qemu-server"
    confs.mkdir()
    _vm_conf(confs, 1000, "haos-template", "haos-template;lab-v2")
    _vm_conf(confs, 999, "haos-template", "haos-template;lab-v2")
    result = helper(tmp_path, BENCH, f'QEMU_CONFS="{confs}"; haos_templates')
    assert result.stdout == "999\n1000\n"


def test_haos_template_is_newest(tmp_path: Path) -> None:
    """Only the template that sorts last by its build time is the newest, whatever its id."""
    confs = tmp_path / "qemu-server"
    confs.mkdir()
    _vm_conf(confs, 900, "haos-template-20261223053000", "haos-template;lab-v2")
    _vm_conf(confs, 901, "haos-template-20261222053000", "haos-template;lab-v2")
    newest = "haos_template_is_newest 901 || echo old; haos_template_is_newest 900"
    script = f'QEMU_CONFS="{confs}"; {newest}'
    result = helper(tmp_path, BENCH, script)
    assert (result.returncode, result.stdout) == (0, "old\n")


def test_haos_template_name_orders_by_time(tmp_path: Path) -> None:
    """A new template's name carries the second it was built, in UTC."""
    script = 'date() { [ "$1" = -u ] && echo 20261222053000; }; haos_template_name'
    assert helper(tmp_path, BENCH, script).stdout == "haos-template-20261222053000\n"


def test_haos_template_id_takes_the_lowest_free(tmp_path: Path) -> None:
    """A new template takes the lowest id from 900 that no VM or container has."""
    script = (
        'qm() { [ "$2" = 900 ] || [ "$2" = 902 ]; }; pct() { [ "$2" = 901 ]; }; haos_template_id'
    )
    assert helper(tmp_path, BENCH, script).stdout == "903\n"


def test_haos_template_id_leaves_the_sessions_haos_ids(tmp_path: Path) -> None:
    """A template takes no id a session's HAOS VM may get, from LAB_HAOS_FIRST_ID + 1 on."""
    bench = f"{BENCH}LAB_HAOS_FIRST_ID=899\n"
    script = "qm() { false; }; pct() { false; }; haos_template_id"
    assert helper(tmp_path, bench, script).stdout == "916\n"


def test_haos_template_id_none_free(tmp_path: Path) -> None:
    """With every id up to 999 taken there is no id for a template."""
    result = helper(tmp_path, BENCH, "qm() { true; }; haos_template_id")
    assert result.returncode == 1
    assert "no free id from 900 to 999" in result.stderr


def test_haos_esphome(tmp_path: Path) -> None:
    """ESPHome devices for the HAOS template go by address or hostname, apart by spaces."""
    bench = f"{BENCH}LAB_HAOS_ESPHOME='10.50.0.86 ha-voice-8mb-7e955c.local'\n"
    result = helper(tmp_path, bench, "echo $LAB_HAOS_ESPHOME")
    assert result.stdout == "10.50.0.86 ha-voice-8mb-7e955c.local\n"


# links and the nodes they lead to; the sound cards have numbers no host has, so the helper finds
# none of their pcm and hw nodes
UMC = "/dev/snd/by-id/usb-BEHRINGER_UMC1820_AA76BBE1-00"
GRABBER_SOUND = "/dev/snd/by-id/usb-MACROSILICON_UGREEN_25854-02"
GRABBER_VIDEO = "/dev/v4l/by-id/usb-MACROSILICON_UGREEN_25854-video-index0"
NODES = {
    UMC: "/dev/snd/controlC98",
    GRABBER_SOUND: "/dev/snd/controlC99",
    GRABBER_VIDEO: "/dev/video0",
    "/dev/v4l/by-path/pci-0000:00:14.0-usb-0:2:1.0-video-index0": "/dev/video2",
    "/dev/v4l/by-id/usb-UMC-video-index0": "/dev/snd/controlC98",
}


def add_devices(tmp_path: Path, devices: str, *names: str) -> subprocess.CompletedProcess[str]:
    """Run `add_devices` for `names` with DEVICES `devices`; print `devices` and `environment`."""
    devices_file = tmp_path / "devices"
    devices_file.write_text(devices)
    cases = "".join(f"'{link}') echo {node} ;; " for link, node in NODES.items())
    script = (
        f'DEVICES="{devices_file}"; devices=(); environment=()\n'
        f'device_node() {{ case "$1" in {cases}*) return 1 ;; esac; }}\n'
        f"for name in {' '.join(names)}; do add_devices $name; done\n"
        'echo "${devices[*]:-}"; echo "${environment[*]:-}"'
    )
    return helper(tmp_path, BENCH, script)


def test_devices_of_a_session(tmp_path: Path) -> None:
    """Every line of a name brings its hardware, each node once; a video device names its node."""
    devices = (
        f"audio {UMC}\n"
        f"device:appletv-1 {GRABBER_SOUND}\n"
        f"device:appletv-1 {GRABBER_VIDEO}\n"
        "# device:appletv-1 /dev/v4l/by-id/usb-other-video-index0\n"
    )
    result = add_devices(tmp_path, devices, "audio", "device:appletv-1", "device:sonos-1")
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [
        "/dev/snd/controlC98,gid=29,mode=0660 /dev/snd/timer,gid=29,mode=0660"
        " /dev/snd/controlC99,gid=29,mode=0660 /dev/video0,gid=44,mode=0660",
        "LAB_VIDEO_APPLETV_1=/dev/video0",
    ]


def test_video_device_by_path(tmp_path: Path) -> None:
    """A video device's /dev/v4l/by-path link passes too, with the video group."""
    link = "/dev/v4l/by-path/pci-0000:00:14.0-usb-0:2:1.0-video-index0"
    result = add_devices(tmp_path, f"device:tv-2 {link}\n", "device:tv-2")
    assert result.stdout.splitlines() == [
        "/dev/video2,gid=44,mode=0660",
        "LAB_VIDEO_TV_2=/dev/video2",
    ]


@pytest.mark.parametrize(
    ("devices", "error"),
    [
        (
            f"device:appletv-1 {GRABBER_VIDEO}\n"
            "device:appletv-1 /dev/v4l/by-path/pci-0000:00:14.0-usb-0:2:1.0-video-index0\n",
            "device:appletv-1 has more than one video device",
        ),
        (f"audio {GRABBER_VIDEO}\n", "a video device needs a device:<id>, not audio"),
        (
            "device:appletv-1 /dev/v4l/by-id/usb-UMC-video-index0\n",
            "/dev/v4l/by-id/usb-UMC-video-index0 is not a video device",
        ),
        (
            "device:appletv-1 /dev/v4l/by-id/usb-gone-video-index0\n",
            "bad device path /dev/v4l/by-id/usb-gone-video-index0",
        ),
        ("device:appletv-1 /dev/v4l/by-id/../../video0\n", "bad device path"),
        ("device:appletv-1 /dev/video0\n", "bad device path /dev/video0"),
    ],
)
def test_bad_devices(tmp_path: Path, devices: str, error: str) -> None:
    """A video device that is not one, not a device's or a second of a name is refused."""
    result = add_devices(tmp_path, devices, "audio", "device:appletv-1")
    assert (result.returncode, result.stdout) == (2, "")
    assert error in result.stderr


def test_session_mounts(tmp_path: Path) -> None:
    """A session gets the shared volume, and the build cache only on a bench that has one."""
    cache = tmp_path / "lab-cache"
    script = f'BUILD_CACHE="{cache}"; session_mounts; echo "${{mounts[*]}}"'
    assert helper(tmp_path, BENCH, script).stdout == "--mp0 /srv/lab,mp=/srv/lab\n"
    cache.mkdir()
    assert helper(tmp_path, BENCH, script).stdout == (
        f"--mp0 /srv/lab,mp=/srv/lab --mp1 {cache},mp={cache}\n"
    )
