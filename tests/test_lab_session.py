"""The host's lab-session helper: its bench config and the addresses it gives a session."""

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


def test_haos_esphome(tmp_path: Path) -> None:
    """ESPHome devices for the HAOS template go by address or hostname, apart by spaces."""
    bench = f"{BENCH}LAB_HAOS_ESPHOME='10.50.0.86 ha-voice-8mb-7e955c.local'\n"
    result = helper(tmp_path, bench, "echo $LAB_HAOS_ESPHOME")
    assert result.stdout == "10.50.0.86 ha-voice-8mb-7e955c.local\n"
