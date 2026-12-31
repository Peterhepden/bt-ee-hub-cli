"""Watch the hub for changes by polling and comparing.

The hub's own USP subscriptions only cover boot, reboot and firmware events,
and adding new ones would be a write, so ``watch`` reads a small state every
30 seconds (``--interval``) and reports what changed: devices joining or leaving, devices
never seen before, the WAN going down or changing address, port forwards and
NAT-PMP/PCP pinholes appearing or disappearing, UPnP being switched.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime

from hubctl import known, model
from hubctl.errors import KnownDevicesError
from hubctl.text import clean

#: Seconds to wait before a first read with an empty table is read once more.
SECOND_LOOK = 3.0


@dataclass(frozen=True)
class State:
    devices: dict[str, model.Host]  # active hosts by MAC (or IP if no MAC)
    wan_status: str | None  # None: the hub lists no WAN interface
    wan_ip: str | None
    port_maps: dict[int, str]  # index -> one-line description
    upnp: bool | None
    # One line per live (not expired) pinhole. None: the hub isn't listing the chain they are kept in.
    pinholes: frozenset[str] | None = frozenset()
    everyone: tuple[model.Host, ...] = ()  # every host the hub knows, connected or not


@dataclass(frozen=True)
class Event:
    kind: str  # one of notify.ALL_KINDS: device-joined, device-new, wan-down, portmap-added, ...
    text: str
    time: str = field(default_factory=lambda: datetime.now(UTC).isoformat(timespec="seconds"))
    mac: str | None = None  # device-new: the address `hubctl known add` takes


def _portmap_line(r: model.PortMapping) -> str:
    end = r.external_port_end
    ports = f"{r.external_port}-{end}" if end and end != r.external_port else str(r.external_port)
    source = f" from {r.remote_host}" if r.remote_host else ""
    off = ", switched off" if r.enabled is False else ""
    target = f"{r.internal_client}:{r.internal_port}"
    return clean(
        f"#{r.index} {r.name or '-'} {r.protocol} {ports}{source} -> {target} ({r.origin or '?'}{off})"
    )


def _pinhole_line(p: model.Pinhole) -> str:
    return clean(f"{p.kind} {p.protocol} {p.ports} -> {p.dest_ip}")


def _pinholes(hub: model.Getter, now: str) -> frozenset[str] | None:
    chains = model.pinhole_chains(hub)
    if not chains:
        return None  # the hub keeps that chain when it is empty: not listed is not the same as none
    live = (p for p in model.pinholes(hub, chains) if p.enabled is not False and not p.expired(now))
    return frozenset(_pinhole_line(p) for p in live)


def read_state(hub: model.Getter) -> State:
    everyone = model.hosts(hub)
    hosts = [h for h in everyone if h.active]
    wan = next((i for i in model.ip_interfaces(hub) if (i.name or "").lower() == "wan"), None)
    now = model.hub_time(hub) or datetime.now(UTC).isoformat()
    return State(
        devices={(h.mac_address or h.ip_address or f"#{h.index}").lower(): h for h in hosts},
        wan_status=wan.status if wan else None,
        wan_ip=(wan.ipv4_addresses[0] if wan and wan.ipv4_addresses else None),
        port_maps={r.index: _portmap_line(r) for r in model.port_mappings(hub)},
        upnp=model.upnp_enabled(hub),
        pinholes=_pinholes(hub, now),
        everyone=tuple(everyone),
    )


def _who(h: model.Host) -> str:
    note = ", private address" if known.is_private_mac(h.mac_address) else ""
    return clean(f"{h.label or 'unnamed'} ({h.ip_address or '?'}, {h.mac_address or '?'}{note})")


def compare(old: State, new: State) -> list[Event]:
    events: list[Event] = []
    for key in sorted(new.devices.keys() - old.devices.keys()):
        events.append(Event("device-joined", f"Device joined: {_who(new.devices[key])}"))
    for key in sorted(old.devices.keys() - new.devices.keys()):
        events.append(Event("device-left", f"Device left: {_who(old.devices[key])}"))
    for key in sorted(old.devices.keys() & new.devices.keys()):
        a, b = old.devices[key], new.devices[key]
        if a.ip_address != b.ip_address:
            text = clean(f"{b.label or key} changed IP {a.ip_address} -> {b.ip_address}")
            events.append(Event("device-moved", text))
    if old.wan_status != new.wan_status:
        kind = "wan-up" if (new.wan_status or "").lower() == "up" else "wan-down"
        events.append(Event(kind, f"WAN {old.wan_status} -> {new.wan_status}"))
    if old.wan_ip != new.wan_ip and new.wan_ip:
        events.append(Event("wan-ip", f"WAN address {old.wan_ip} -> {new.wan_ip}"))
    for idx in sorted(new.port_maps.keys() - old.port_maps.keys()):
        events.append(Event("portmap-added", f"Port forward added: {new.port_maps[idx]}"))
    for idx in sorted(old.port_maps.keys() - new.port_maps.keys()):
        events.append(Event("portmap-removed", f"Port forward removed: {old.port_maps[idx]}"))
    for idx in sorted(old.port_maps.keys() & new.port_maps.keys()):
        if old.port_maps[idx] != new.port_maps[idx]:
            events.append(Event("portmap-changed", f"Port forward changed: {new.port_maps[idx]}"))
    if old.pinholes is not None and new.pinholes is not None:
        for line in sorted(new.pinholes - old.pinholes):
            events.append(Event("pinhole-added", f"A device opened a port itself: {line}"))
        for line in sorted(old.pinholes - new.pinholes):
            events.append(Event("pinhole-removed", f"Pinhole closed or expired: {line}"))
    if old.upnp != new.upnp and None not in (old.upnp, new.upnp):
        events.append(Event("upnp", f"UPnP turned {'on' if new.upnp else 'off'}"))
    return events


class NewDevices:
    """Reports active devices whose MAC isn't in the known-devices file, once each.

    With no file yet, every device in the first state read (connected or not)
    becomes the baseline silently. After that the known-devices list is only
    read, never written: a device that was reported stays "new" in
    `hubctl devices` until you accept it. The list is read again
    every time, so a device you accept while this runs counts at once.

    With ``hold``, a device is only written down as reported once
    :meth:`delivered` says its alert went out. Until then this run doesn't
    repeat it, and the next run reports it again.
    """

    def __init__(self, *, hold: bool = False) -> None:
        loaded = known.load()
        self.baselined = loaded is None
        self.devices = loaded or {}
        self.hold = hold
        self.held: set[str] = set()  # reported in this run; the alert has not gone out yet

    def __call__(self, state: State) -> list[Event]:
        hosts = list(state.devices.values())
        try:
            loaded = known.load()
        except KnownDevicesError:
            loaded = self.devices  # half-edited by hand, say: go on with what we had
        if loaded is None and self.baselined and state.everyone:
            self.devices = {}
            known.remember(self.devices, [*state.everyone, *hosts])
            known.save(self.devices)
            self.baselined = False
            return []
        if loaded is not None:
            self.baselined = False
            self.devices = loaded
        seen = known.load_seen()
        self.held -= self.devices.keys() | seen  # accepted, or reported by another watch, since then
        fresh = known.unknown(hosts, {*self.devices, *seen, *self.held})
        new = {m: h for h in fresh if (m := known.norm_mac(h.mac_address or ""))}
        if self.hold:
            self.held |= new.keys()
        elif new:
            known.save_seen(seen | new.keys())
        return [Event("device-new", f"New device on the network: {_who(h)}", mac=m) for m, h in new.items()]

    def delivered(self, events: Iterable[Event]) -> None:
        """A notification with these events went out: their devices need no second report."""
        macs = {e.mac for e in events if e.mac} & self.held
        if macs:
            self.held -= macs
            known.save_seen(known.load_seen() | macs)


# What the hub keeps in one table each, under the field that tells whether that table has rows.
_TABLES = {
    "devices": ("devices", "everyone"),
    "port_maps": ("port_maps",),
    "pinholes": ("pinholes",),
    "wan_status": ("wan_status", "wan_ip"),
}


def _empty(state: State) -> set[str]:
    return {table for table in _TABLES if not getattr(state, table)}


def _emptied(old: State, new: State) -> set[str]:
    """Tables that had rows and now read empty: the hub does that now and then for a moment."""
    return _empty(new) - _empty(old)


def poll(
    read: Callable[[], State],
    sleep: Callable[[], None],
    polls: int | None = None,
    extra: Callable[[State], list[Event]] | None = None,
    pause: Callable[[], None] | None = None,
) -> Iterator[Event]:
    """Yield events forever (or for ``polls`` reads). ``read`` may raise; the caller decides.

    ``extra`` sees every state read (the first one too) and may add events,
    e.g. :class:`NewDevices`.

    A table that had rows and reads empty is read a second time at once. If it
    is still empty its rows are kept for now: they only count as gone when the
    next poll finds the table empty too. With ``pause`` (a short wait), a first
    state with an empty table is read once more after it, so that what a later
    read finds there is not reported as new. And when the last of ``polls``
    reads leaves a table in doubt, it is read once more after a ``pause``, so
    that rows which have really gone are reported before the run ends.
    """
    previous = read()
    if pause and polls != 1 and _empty(previous):  # a single read is compared with nothing
        pause()
        previous = read()
    if extra:
        yield from extra(previous)
    count = 1
    doubted: set[str] = set()  # tables that read empty at the last poll and were not believed
    while polls is None or count < polls:
        sleep()
        current = read()
        count += 1
        if _emptied(previous, current):
            current = read()
        if current.upnp is None and previous.upnp is not None:
            current = replace(current, upnp=previous.upnp)  # unknown isn't a change
        if current.pinholes is None and previous.pinholes is not None:
            current = replace(current, pinholes=previous.pinholes)  # nor is a chain that isn't listed
        doubted = _emptied(previous, current) - doubted
        kept = {name: getattr(previous, name) for table in doubted for name in _TABLES[table]}
        current = replace(current, **kept)
        yield from compare(previous, current)
        if extra:
            yield from extra(current)
        previous = current
    if doubted and pause:  # no next poll will settle it
        pause()
        still = doubted & _empty(final := read())
        gone = {name: getattr(final, name) for table in still for name in _TABLES[table]}
        yield from compare(previous, replace(previous, **gone))
