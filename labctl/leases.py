"""Lease bookkeeping for the broker: capacity slots plus named exclusive resources.

A lease takes one capacity slot unless it is a session lease, and may also name exclusive
resources such as `account:<set>` or `device:<id>`. Runs inside a session lease with the
session as their parent: they may lease only names the session holds, and only their sibling
runs compete with them for those. Releasing a session releases its runs.

Requests that cannot be granted wait in a queue: runs in a session that holds bench hardware
first, as that session's time is limited, then everything else, each first in, first out.
Waiters are granted in queue order, and a waiter blocked on a busy name does not hold up later
waiters whose resources are free. Leases and waiters expire unless heartbeated.

A name in `checked` is blocked once its last lease ends, before any waiter can get it, and stays
blocked until `unblock`: labd checks such a device before it leases it out again.
"""

from __future__ import annotations

import secrets
import time
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from labctl.config import BenchConfig

# the bench's audio interface, which carries its microphones and line inputs
AUDIO = "audio"
# resource kinds that are bench hardware
HARDWARE_KINDS = ("device", "mic", "line", "haos", AUDIO)
# why a checked name is blocked until its check says more
CHECK_PENDING = "waiting for its check"


@dataclass
class Lease:
    """A granted lease or a queued request for one."""

    id: str
    owner: str
    ref: str
    names: tuple[str, ...]
    ttl: float
    expires: float
    started: float | None = None
    # the session lease this run leases from
    parent: str | None = None
    # whether the lease takes a capacity slot; session leases do not, their runs do
    slot: bool = True

    @property
    def granted(self) -> bool:
        """Whether this lease holds its resources."""
        return self.started is not None


class LeaseManager:
    """Grant, queue, renew and expire leases against a fixed capacity."""

    def __init__(
        self,
        capacity: int,
        names: Iterable[str],
        default_ttl: float,
        clock: Callable[[], float] = time.time,
    ) -> None:
        """Create an empty manager; `names` are the exclusive resources that may be leased."""
        self.capacity = capacity
        self.names = frozenset(names)
        # names blocked once their last lease ends, until `unblock`
        self.checked: frozenset[str] = frozenset()
        self._default_ttl = default_ttl
        self._clock = clock
        self._leases: dict[str, Lease] = {}
        self._queue: list[Lease] = []
        # blocked names, with why
        self._blocked: dict[str, str] = {}

    @property
    def leases(self) -> list[Lease]:
        """Granted leases."""
        return list(self._leases.values())

    @property
    def queue(self) -> list[Lease]:
        """Waiting requests in queue order."""
        return list(self._queue)

    @property
    def blocked(self) -> dict[str, str]:
        """Blocked names, with why each is blocked."""
        return dict(self._blocked)

    def request(
        self,
        owner: str,
        ref: str,
        names: Iterable[str] = (),
        ttl: float | None = None,
        parent: str | None = None,
        slot: bool = True,
    ) -> Lease:
        """Queue a lease request and grant it right away when its resources are free.

        With `parent`, the request is a run inside that granted session lease and may name only
        resources the session holds. With `slot` false, it takes no capacity slot.
        """
        wanted = tuple(names)
        unknown = set(wanted) - self.names
        if unknown:
            msg = f"unknown resources: {', '.join(sorted(unknown))}"
            raise ValueError(msg)
        if parent is not None:
            session = self._get(parent)
            if session.slot:
                msg = f"lease {parent} is not a session"
                raise ValueError(msg)
            if not session.granted:
                msg = f"lease {parent} is not granted yet"
                raise ValueError(msg)
            outside = set(wanted) - set(session.names)
            if outside:
                msg = f"lease {parent} does not hold {', '.join(sorted(outside))}"
                raise ValueError(msg)
        lease = Lease(
            id=secrets.token_hex(4),
            owner=owner,
            ref=ref,
            names=wanted,
            ttl=ttl or self._default_ttl,
            expires=self._clock() + self._default_ttl,
            parent=parent,
            slot=slot,
        )
        self._queue.append(lease)
        self._grant()
        return lease

    def position(self, lease_id: str) -> int:
        """Return 0 for a granted lease, else the 1-based queue position."""
        if lease_id in self._leases:
            return 0
        return self._queue.index(self._get(lease_id)) + 1

    def heartbeat(self, lease_id: str) -> Lease:
        """Push back the expiry of a lease or a waiting request."""
        lease = self._get(lease_id)
        lease.expires = self._clock() + (lease.ttl if lease.granted else self._default_ttl)
        return lease

    def keep(self, lease_id: str, ttl: float) -> Lease:
        """Turn a lease into a hold that lasts `ttl` seconds from now without heartbeats."""
        lease = self._get(lease_id)
        lease.ttl = ttl
        lease.expires = self._clock() + ttl
        return lease

    def release(self, lease_id: str) -> None:
        """Drop a lease or waiting request with its runs, and grant whoever can now run.

        The checked names that no lease holds any more are blocked first.
        """
        lease = self._get(lease_id)
        everything = [*self._leases.values(), *self._queue]
        runs = [other for other in everything if other.parent == lease_id]
        for dropped in [lease, *runs]:
            if dropped.granted:
                del self._leases[dropped.id]
            else:
                self._queue.remove(dropped)
        if lease.granted:
            held = {name for other in self._leases.values() for name in other.names}
            for name in (self.checked & set(lease.names)) - held:
                self._blocked.setdefault(name, CHECK_PENDING)
        self._grant()

    def block(self, name: str, reason: str) -> None:
        """Keep a name from new leases until `unblock`, saying why."""
        self._blocked[name] = reason

    def unblock(self, name: str) -> None:
        """Let a blocked name be leased again, and grant whoever can now run."""
        self._blocked.pop(name, None)
        self._grant()

    def sweep(self) -> bool:
        """Drop everything past its expiry; return whether anything changed."""
        now = self._clock()
        everything = [*self._leases.values(), *self._queue]
        expired = [lease.id for lease in everything if lease.expires <= now]
        for lease_id in expired:
            # a run is gone already when its expired session went first
            if self._find(lease_id) is not None:
                self.release(lease_id)
        return bool(expired)

    def to_dict(self) -> dict[str, Any]:
        """Serialize leases and queue for the state file."""
        return {
            "leases": [asdict(lease) for lease in self._leases.values()],
            "queue": [asdict(lease) for lease in self._queue],
            "blocked": dict(self._blocked),
        }

    def load(self, data: dict[str, Any]) -> None:
        """Replace the current state with a `to_dict` snapshot."""
        self._leases = {raw["id"]: _lease_from_dict(raw) for raw in data["leases"]}
        self._queue = [_lease_from_dict(raw) for raw in data["queue"]]
        self._blocked = dict(data.get("blocked", {}))
        self._grant()

    def _get(self, lease_id: str) -> Lease:
        """Look up a granted or queued lease."""
        lease = self._find(lease_id)
        if lease is None:
            msg = f"unknown lease {lease_id}"
            raise KeyError(msg)
        return lease

    def _find(self, lease_id: str) -> Lease | None:
        """Return a granted or queued lease, or None."""
        if lease_id in self._leases:
            return self._leases[lease_id]
        return next((lease for lease in self._queue if lease.id == lease_id), None)

    def _grant(self) -> None:
        """Put the queue in order and grant the waiters whose resources are free."""
        # a stable sort, so each group keeps its arrival order
        self._queue.sort(key=lambda lease: not self._in_hardware_session(lease))
        for lease in list(self._queue):
            slots = sum(held.slot for held in self._leases.values())
            if lease.slot and slots >= self.capacity:
                continue
            # a run shares its session's names and competes only with its siblings for them
            others = [held for held in self._leases.values() if held.id != lease.parent]
            free = set(lease.names).isdisjoint(self._blocked)
            if free and all(set(lease.names).isdisjoint(held.names) for held in others):
                now = self._clock()
                self._queue.remove(lease)
                lease.started = now
                lease.expires = now + lease.ttl
                self._leases[lease.id] = lease

    def _in_hardware_session(self, lease: Lease) -> bool:
        """Return whether a lease is a run in a session that holds bench hardware."""
        session = self._leases.get(lease.parent) if lease.parent is not None else None
        return session is not None and has_hardware(session.names)


def resource_names(
    accounts: Iterable[str], devices: Iterable[str], bench: BenchConfig | None = None
) -> frozenset[str]:
    """Return every leasable exclusive resource.

    These are account sets, registered devices, and the bench's microphones, line inputs and
    HAOS slots as `mic:<n>`, `line:<n>` and `haos:<n>`, plus `audio` for the audio interface
    when the bench has microphones or line inputs.
    """
    numbered = (
        [("mic", bench.microphones), ("line", bench.line_inputs), ("haos", bench.haos_slots)]
        if bench is not None
        else []
    )
    audio = bench is not None and bench.microphones + bench.line_inputs > 0
    return frozenset(
        [
            *(account_resource(name) for name in accounts),
            *(device_resource(d) for d in devices),
            *(f"{kind}:{n}" for kind, count in numbered for n in range(1, count + 1)),
            *([AUDIO] if audio else []),
        ]
    )


def account_resource(name: str) -> str:
    """Return the lease resource name of an account set."""
    return f"account:{name}"


def device_resource(device_id: str) -> str:
    """Return the lease resource name of a registry device."""
    return f"device:{device_id}"


def has_hardware(names: Iterable[str]) -> bool:
    """Return whether any of the names is bench hardware."""
    return any(name.split(":", 1)[0] in HARDWARE_KINDS for name in names)


def _lease_from_dict(raw: dict[str, Any]) -> Lease:
    """Rebuild a lease from its state file form."""
    return Lease(**{**raw, "names": tuple(raw["names"])})
