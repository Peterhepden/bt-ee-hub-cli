"""Planned changes to the hub: build, show, apply, verify.

Every write goes through a :class:`Change`. The CLI prints the plan and its
:func:`plan_id` first, and only applies it with ``--apply --plan <id>``, so
what gets applied is exactly what was shown. Applying saves a snapshot of the
whole data model first, checks just before each write that the hub still has
what the plan expected to find, and reads each change back afterwards to prove
the hub really did it. If a change fails part-way, the ones already made are
rolled back where possible.
"""

from __future__ import annotations

import dataclasses
import hashlib
import ipaddress
import json
import re
import time
from collections.abc import Collection, Sequence
from dataclasses import dataclass, field
from typing import Literal, Protocol

from hubctl import known, model
from hubctl.errors import (
    ApplyFailed,
    ConnectionLost,
    HubctlError,
    InvalidChange,
    RequestTimeout,
    UnclearAnswer,
    UspError,
    VerificationFailed,
)
from hubctl.policy import RISKY_PORTS
from hubctl.snapshot import REDACTED, is_secret
from hubctl.text import clean
from hubctl.usp import Instance, ObjectResult

PORTMAP_TABLE = "Device.NAT.PortMapping."
RESERVATION_TABLE = f"{model.DHCP_POOL}StaticAddress."
INVALID_PATH = 7026  # USP "Invalid path": what one value of a deleted row reads back as
REBOOT = "Device.Reboot()"
#: What identifies a port forward: shown in the plan's fingerprint, and enough to make it again.
PORTMAP_PARAMS = (
    "Enable", "Description", "Protocol", "ExternalPort", "ExternalPortEndRange", "InternalPort",
    "InternalClient", "Interface", "AllInterfaces", "RemoteHost",
)  # fmt: skip
RESERVATION_PARAMS = ("Enable", "Chaddr", "Yiaddr")


class Hub(Protocol):
    def get(self, *paths: str) -> list[ObjectResult]: ...
    def get_instances(self, *paths: str, first_level_only: bool = False) -> list[Instance]: ...
    def set(self, updates: dict[str, dict[str, str]]) -> dict[str, dict[str, str]]: ...
    def add(self, table: str, params: dict[str, str]) -> str: ...
    def delete(self, *obj_paths: str) -> list[str]: ...
    def operate(self, command: str, args: dict[str, str] | None = None) -> dict[str, str]: ...


@dataclass(frozen=True)
class Change:
    kind: Literal["set", "add", "delete", "operate"]
    path: str  # object path for set/delete, table path for add, command for operate
    params: dict[str, str] = field(default_factory=dict)
    summary: str = ""
    before: dict[str, str] = field(default_factory=dict)  # what the hub has now; checked before writing
    undo: dict[str, str] = field(default_factory=dict)  # for a delete: what to add to put the row back

    def describe(self) -> list[str]:
        """The plan, one line per parameter. Passwords and passphrases are never shown."""
        head = f"{self.kind.upper():6} {self.path}" + (f"  ({self.summary})" if self.summary else "")
        lines = [head]
        for name, value in self.params.items():
            old = self.before.get(name)
            if is_secret(name):
                value, old = REDACTED, (REDACTED if old is not None else None)
            lines.append(
                f"         {name}: {old} -> {value}" if old is not None else f"         {name} = {value}"
            )
        return lines

    def public(self) -> Change:
        """A copy safe to print as JSON (secret values redacted)."""

        def hide(d: dict[str, str]) -> dict[str, str]:
            return {k: (REDACTED if is_secret(k) else v) for k, v in d.items()}

        return Change(
            self.kind, self.path, hide(self.params), self.summary, hide(self.before), hide(self.undo)
        )


_STAMP = re.compile(r"^UserInterface\|\d+\|")


def _canon(values: dict[str, str]) -> dict[str, str]:
    """Values as the fingerprint sees them.

    A secret goes in through a slow hash: the plan ID is printed (and may end
    up in a log), and must not be a quick way to test guesses at a password.
    """
    out: dict[str, str] = {}
    for name, value in sorted(values.items()):
        if value and is_secret(name):
            digest = hashlib.scrypt(value.encode(), salt=b"hubctl-plan/" + name.encode(), n=2**14, r=8, p=1)
            out[name] = "secret:" + digest.hex()
        else:
            out[name] = _STAMP.sub("UserInterface||", value)
    return out


def plan_id(planned: Sequence[Change]) -> str:
    """A short fingerprint of a plan: what it changes, what that is, and what it expects to find.

    The dry run shows it; ``--apply --plan <id>`` refuses to apply anything if
    the plan worked out now is different (the hub changed in between, or the
    command was edited), so what gets applied is what was reviewed. The
    timestamp Hub Manager-style descriptions carry is left out.
    """
    canon = [
        {
            "kind": c.kind,
            "path": c.path,
            "summary": c.summary,
            "params": _canon(c.params),
            "before": _canon(c.before),
        }
        for c in planned
    ]
    return hashlib.sha256(json.dumps(canon, sort_keys=True).encode()).hexdigest()[:8]


@dataclass(frozen=True)
class Applied:
    change: Change
    result_path: str  # the created row for add, otherwise the change's path
    #: False if the hub has nothing to show for it: a command, or a password it never reads back.
    read_back: bool = True


def _same(a: str, b: str) -> bool:
    """Compare values the way the hub stores them ("1" == "true", MAC addresses in any case)."""
    bools = {"1": "true", "0": "false", "true": "true", "false": "false"}
    if bools.get(a.lower(), a) == bools.get(b.lower(), b):
        return True
    mac = known.norm_mac(a)
    return mac is not None and mac == known.norm_mac(b)


def _bool_str(value: bool) -> str:
    return "true" if value else "false"


def _read(hub: model.Getter, *paths: str) -> dict[str, str]:
    try:
        return {k: v for res in hub.get(*paths) for k, v in res.full().items()}
    except UspError as exc:
        if exc.code == INVALID_PATH:
            return {}
        raise


def table_rows(hub: model.Getter, table: str) -> dict[int, dict[str, str]]:
    """The direct parameters of every row of ``table``, as the hub has them."""
    rx = re.compile(rf"{re.escape(table)}(\d+)\.([^.]+)")
    rows: dict[int, dict[str, str]] = {}
    for key, value in _read(hub, table).items():
        if m := rx.fullmatch(key):
            rows.setdefault(int(m.group(1)), {})[m.group(2)] = value
    return rows


def _pick(row: dict[str, str], names: Sequence[str]) -> dict[str, str]:
    return {k: row[k] for k in names if k in row}


def _check_unchanged(hub: Hub, change: Change) -> None:
    """Refuse if the hub no longer has what the plan expected to find.

    Between planning and writing there is a 12 s snapshot, and row numbers can
    be reused: without this a delete could hit a different rule.
    """
    if not change.before:
        return
    now = _read(hub, *(change.path + name for name in change.before))
    for name, was in change.before.items():
        got = now.get(change.path + name)
        if got is None or not _same(got, was):
            what = "is gone" if not now else f"now has a different {name}"
            raise InvalidChange(f"{change.path} {what}: the hub changed since the plan was made")


def _write(hub: Hub, change: Change) -> Applied:
    if change.kind == "set":
        hub.set({change.path: dict(change.params)})
        return Applied(change, change.path)
    if change.kind == "add":
        return Applied(change, hub.add(change.path, dict(change.params)))
    if change.kind == "operate":
        try:
            hub.operate(change.path, dict(change.params))
        except ConnectionLost:
            if change.path != REBOOT:
                raise  # a restart may cut us off before it has answered; anything else shouldn't
        return Applied(change, change.path)
    hub.delete(change.path)
    return Applied(change, change.path)


def _rollback(hub: Hub, done: Sequence[Applied]) -> tuple[list[str], list[str]]:
    """Undo what can be undone, newest first: remove added rows, put set values back, re-add
    deleted rows. Commands, and rows that belong to UPnP, can't be undone here.
    Returns (undone, not undone) descriptions.
    """
    undone: list[str] = []
    left: list[str] = []
    for item in reversed(done):
        change = item.change
        what = f"{change.kind} {item.result_path}"
        try:
            if change.kind == "add":
                hub.delete(item.result_path)
                undone.append(what)
            elif change.kind == "set" and set(change.params) <= set(change.before):
                hub.set({change.path: {k: change.before[k] for k in change.params}})
                undone.append(what)
            elif change.kind == "delete" and change.undo:
                table = re.sub(r"\d+\.$", "", change.path)
                undone.append(f"{what} (put back as {hub.add(table, dict(change.undo))})")
            else:
                left.append(what)
        except HubctlError as exc:
            left.append(f"{what} (undo failed: {exc})")
    return undone, left


def _uncertain(exc: BaseException) -> bool:
    """True if the hub may have done what was asked although no clear answer came back."""
    return isinstance(exc, (RequestTimeout, ConnectionLost, UnclearAnswer, KeyboardInterrupt))


def _listed(items: Sequence[str]) -> str:
    """``a; b.`` to end a sentence with, without a second full stop after an object path."""
    text = "; ".join(items)
    return text if text.endswith(".") else text + "."


def apply(
    hub: Hub, changes: Sequence[Change], *, settle: float = 0.5, patience: float = 10.0
) -> list[Applied]:
    """Apply changes in order, then read each one back.

    If one fails (or you press Ctrl+C), the ones before it are rolled back
    where possible and :class:`ApplyFailed` says what was and wasn't undone.
    The hub can take some seconds to show a change, a delete most of all, so
    reading back goes on for up to ``patience`` seconds. Ctrl+C while reading
    back undoes nothing: the changes are made by then, and the error says so.
    """
    done: list[Applied] = []
    for number, change in enumerate(changes, 1):
        sent = False
        try:
            _check_unchanged(hub, change)
            sent = True
            done.append(_write(hub, change))
        except (HubctlError, KeyboardInterrupt) as exc:
            unsure = _uncertain(exc)
            if not done and not unsure:
                raise
            why = "stopped by Ctrl+C" if isinstance(exc, KeyboardInterrupt) else f"failed: {exc}"
            message = (
                f"change {number} of {len(changes)} ({change.kind} {change.path}"
                f"{', ' + change.summary if change.summary else ''}) {why}."
            )
            started = list(done)
            if unsure and not sent:  # it happened while checking the hub first
                message += " That was before it was sent, so this one was not made."
            elif unsure:
                message += (
                    " No clear answer came back, so the hub may have made that change anyway: check it."
                )
                if change.kind == "set" and set(change.params) <= set(change.before):
                    started.append(Applied(change, change.path))  # safe to put back either way
            undone, left = _rollback(hub, started)
            if undone:
                message += f" Rolled back: {_listed(undone)}"
            if left:
                message += (
                    f" NOT rolled back: {_listed(left)} The snapshot saved before applying shows "
                    "how the hub was (without passwords); `hubctl restore` puts port forwards, "
                    "reservations, UPnP and the Wi-Fi switches back from it."
                )
            if not done and not sent:
                message += " Nothing was changed."
            raise ApplyFailed(message) from exc
    try:
        return _verify_all(hub, done, settle=settle, patience=patience)
    except KeyboardInterrupt as exc:
        made = _listed([f"{item.change.kind} {item.result_path}" for item in done])
        raise ApplyFailed(
            "stopped by Ctrl+C while reading the hub back. Nothing was undone: "
            f"made, still in place and not checked: {made}"
        ) from exc


def _verify_all(hub: Hub, done: Sequence[Applied], *, settle: float, patience: float) -> list[Applied]:
    """Read every change back until the hub shows them all, or time is up.

    Returns ``done`` with :attr:`Applied.read_back` filled in.
    """
    deadline = time.monotonic() + patience
    added = {item.result_path for item in done if item.change.kind == "add"}
    waiting = list(range(len(done)))
    blind: set[int] = set()  # nothing to read back
    time.sleep(settle)
    while True:
        problems: list[str] = []
        still: list[int] = []
        unseen: list[int] = []
        for position in waiting:
            item = done[position]
            try:
                shown = verify(hub, item, added)
            except VerificationFailed as exc:
                problems.append(str(exc))
                still.append(position)
                continue
            except HubctlError as exc:
                raise VerificationFailed(
                    f"the hub accepted the change, but it could not be read back ({exc}): check it"
                ) from exc
            if not shown and item.change.kind == "operate":
                blind.add(position)
            elif not shown:
                unseen.append(position)  # a hub that is slow to show it gets until time is up
        late = time.monotonic() >= deadline
        if not still and (late or not unseen):
            blind.update(unseen)
            return [
                dataclasses.replace(item, read_back=position not in blind)
                for position, item in enumerate(done)
            ]
        if late:
            raise VerificationFailed(
                f"the hub accepted the change but doesn't show it: {'; '.join(problems)}. "
                "Nothing was rolled back; look again in a minute"
            )
        waiting = still + unseen
        time.sleep(min(1.0, max(0.05, deadline - time.monotonic())))


def verify(hub: Hub, item: Applied, added: Collection[str] = ()) -> bool:
    """Read one change back. True if the hub shows it; False if the hub has nothing to
    show (a command, or a password it reads back as empty whatever it holds).
    Raises :class:`VerificationFailed` if it shows something else.

    ``added`` are the rows the same plan made: the hub may give a new row the number of
    one that was just deleted, and that is not the deleted row still being there.
    """
    change = item.change
    if change.kind == "operate":
        return False  # commands have no state to read back (a reboot drops the connection anyway)
    current = _read(hub, item.result_path)
    if change.kind == "delete":
        if current and item.result_path not in added:
            raise VerificationFailed(f"{item.result_path} still exists after the delete")
        return True
    shown = True
    for name, wanted in change.params.items():
        got = current.get(item.result_path + name)
        if got == "" and wanted and is_secret(name) and name not in change.before:
            shown = False  # it read as empty before the change too: the hub keeps it to itself
            continue
        if got is None or not _same(got, wanted):
            if is_secret(name):
                raise VerificationFailed(f"{item.result_path}{name} is not the value that was set")
            raise VerificationFailed(f"{item.result_path}{name} reads {got!r}, expected {wanted!r}")
    return shown


# -- generic -------------------------------------------------------------------


#: Raw `set` paths that are everyday switches. Anything else (DNS, firewall,
#: WAN, remote management, passwords, the controller list...) is sensitive and
#: needs ``allow_sensitive``.
ROUTINE_SET = re.compile(
    r"^Device\.("
    r"WiFi\.Radio\.\d+\.(Enable|Channel|AutoChannelEnable|OperatingChannelBandwidth|TransmitPower)"
    r"|WiFi\.SSID\.\d+\.(Enable|SSID)"
    r"|WiFi\.AccessPoint\.\d+\.(Enable|SSIDAdvertisementEnabled|IsolationEnable|WPS\.Enable)"
    r"|UPnP\.Device\.Enable"
    r"|NAT\.PortMapping\.\d+\.Enable"
    r"|DHCPv4\.Server\.Pool\.\d+\.StaticAddress\.\d+\.Enable"
    r"|LEDs\.LED\.\d+\.[A-Za-z]+"
    r")$"
)


_PORTMAP_PARAM = re.compile(rf"{re.escape(PORTMAP_TABLE)}(\d+)\.([A-Za-z]+)")
_PORT_FIELDS = ("ExternalPort", "ExternalPortEndRange", "InternalPort")


def is_forward_path(path: str) -> bool:
    """True for a parameter of a port forward: a raw `set` of one has to pass the forward checks."""
    return _PORTMAP_PARAM.fullmatch(path) is not None


_PLAIN_NUMBER = re.compile(r"0|[1-9][0-9]{0,4}")


def _check_port_text(name: str, value: str) -> None:
    """A forward's port as it is written to the hub: plain digits, and 0 only for "no range"."""
    if (
        not _PLAIN_NUMBER.fullmatch(value)
        or int(value) > 65535
        or (value == "0" and name != "ExternalPortEndRange")
    ):
        # Anything else the hub might read as another number than the one checked here.
        raise InvalidChange(f"{name} must be a port number in plain digits (1-65535)")


def plan_set(
    hub: Hub,
    path: str,
    value: str,
    *,
    allow_sensitive: bool = False,
    deny_hosts: Collection[str] = (),
    allow_ports: Collection[int] = (),
    allow_risky: bool = False,
) -> Change:
    """``Device.UPnP.Device.Enable`` + ``false`` -> one Set change (the path must exist).

    Only everyday switches (see :data:`ROUTINE_SET`) are allowed unless
    ``allow_sensitive``: a raw `set` can otherwise change DNS, the firewall,
    the admin password or who may manage the hub. A port forward changed this
    way must pass the same checks as one made with `portmap add`.
    """
    obj, _, name = path.rpartition(".")
    if not obj or not name:
        raise InvalidChange(f"{path!r} is not a parameter path (expected Device.Object.Param)")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise InvalidChange("the value must not contain control characters")
    if not allow_sensitive and (is_secret(name) or not ROUTINE_SET.fullmatch(path)):
        raise InvalidChange(
            f"{path} is not one of the everyday switches `set` changes on its own "
            "(Wi-Fi/radio/UPnP/forward/reservation on-off, SSID, channel, LEDs). "
            "Settings like DNS, the firewall, passwords or remote management need --allow-sensitive"
        )
    current = _read(hub, path)
    if path not in current:
        raise InvalidChange(f"{path} does not exist on this hub")
    summary = ""
    before = {name: current[path]}
    if is_secret(name) and not current[path]:
        # The hub reads a password it keeps to itself back as empty. That is not its value:
        # there is nothing to compare with afterwards, and nothing that may be written back.
        before = {}
        summary = "the hub doesn't show this value, so it can't be read back or put back"
    if m := _PORTMAP_PARAM.fullmatch(path):
        if name in _PORT_FIELDS:
            _check_port_text(name, value)
        index = int(m.group(1))
        row = table_rows(hub, PORTMAP_TABLE).get(index, {})
        after = {**row, name: value}
        if after.get("Enable", "true").lower() not in ("0", "false"):
            check_forward_row(
                hub, after, deny_hosts=deny_hosts, allow_ports=allow_ports, allow_risky=allow_risky
            )
            _check_live_clash(model.port_mappings(hub), index, after)
        summary = row_text(row)
        before = {**_pick(row, PORTMAP_PARAMS), **before}  # so the plan ID is for this very rule
    return Change("set", obj + ".", {name: value}, summary, before=before)


def plan_upnp(hub: Hub, enabled: bool) -> list[Change]:
    now = model.upnp_enabled(hub)
    if now is enabled:
        return []
    before = {} if now is None else {"Enable": _bool_str(now)}
    summary = "turn UPnP " + ("on" if enabled else "off")
    return [Change("set", "Device.UPnP.Device.", {"Enable": _bool_str(enabled)}, summary, before)]


# -- port forwarding -----------------------------------------------------------

PortProtocol = Literal["TCP", "UDP", "BOTH"]


def _port(value: int, what: str) -> int:
    if not 1 <= value <= 65535:
        raise InvalidChange(f"{what} {value} is outside 1-65535")
    return value


def _overlaps(a: tuple[int, int], b: tuple[int, int]) -> bool:
    return a[0] <= b[1] and b[0] <= a[1]


def _range(rule: model.PortMapping) -> tuple[int, int] | None:
    if rule.external_port is None:
        return None
    end = rule.external_port_end or rule.external_port
    return (rule.external_port, max(end, rule.external_port))


def _unique(indexes: Sequence[int]) -> list[int]:
    """The same number twice means once (a second delete of it would fail half-way through)."""
    return list(dict.fromkeys(indexes))


def check_forward(
    hub: model.Getter,
    *,
    external: int,
    external_end: int | None,
    to: str,
    internal_port: int | None,
    deny_hosts: Collection[str] = (),
    allow_ports: Collection[int] = (),
    allow_risky: bool = False,
) -> tuple[ipaddress.IPv4Address, int, int]:
    """Refuse a port forward that must not be live. Returns (device, last external port, internal port).

    The target must be an ordinary device on the hub's own LAN (not the hub,
    not a network or broadcast address, not in ``deny_hosts``), and ports for
    remote-admin, file-sharing, database or camera services
    (:data:`~hubctl.policy.RISKY_PORTS`) are refused unless in ``allow_ports``
    or ``allow_risky``. Every command that can make a forward live comes
    through here: adding, editing, switching on, restoring and raw `set`.
    """
    _port(external, "external port")
    end = _port(external_end, "external end port") if external_end else external
    if end < external:
        raise InvalidChange(f"port range {external}-{end} is backwards")
    target_port = _port(internal_port, "internal port") if internal_port else external
    _port(target_port + (end - external), "last internal port of the range")
    try:
        client = ipaddress.IPv4Address(to)
    except ValueError as exc:
        raise InvalidChange(f"{to!r} is not an IPv4 address") from exc
    if not client.is_private or client.is_loopback or client.is_link_local or client.is_unspecified:
        raise InvalidChange(f"{client} is not a LAN address")
    pool = model.dhcp_pool(hub)
    lan = _lan(pool)
    if client not in lan:
        raise InvalidChange(f"{client} is not on the hub's LAN ({lan})")
    if client in (lan.network_address, lan.broadcast_address):
        raise InvalidChange(f"{client} is the LAN's network or broadcast address")
    if str(client) in _hub_addresses(hub, pool):
        raise InvalidChange(f"{client} is the hub itself: forwarding to it would expose its admin pages")
    if str(client) in deny_hosts:
        raise InvalidChange(f"{client} is on the policy's deny_hosts list: never forward to it")
    if not allow_risky:
        offset = target_port - external
        risky = sorted(
            p
            for p in RISKY_PORTS
            if p not in allow_ports and (external <= p <= end or external <= p - offset <= end)
        )
        if risky:
            names = ", ".join(f"{p} ({RISKY_PORTS[p]})" for p in risky)
            raise InvalidChange(
                f"refusing to open {names} to the internet: these services are attacked constantly. "
                "Use a VPN instead, or add --allow-risky if you really mean it"
            )
    return client, end, target_port


def _lan(pool: model.DhcpPool) -> ipaddress.IPv4Network:
    """The hub's LAN. Without it an address can't be checked, and that is a reason to refuse:
    the hub does answer some of its tables as empty now and then.
    """
    if not pool.router or not pool.subnet_mask:
        raise InvalidChange(
            "the hub isn't giving its LAN address and subnet mask right now, so the address "
            "can't be checked: try again in a minute"
        )
    try:
        return ipaddress.IPv4Network(f"{pool.router}/{pool.subnet_mask}", strict=False)
    except ValueError as exc:
        raise InvalidChange(f"the hub gives an odd LAN address: {pool.router}/{pool.subnet_mask}") from exc


def _hub_addresses(hub: model.Getter, pool: model.DhcpPool) -> set[str]:
    """The hub's own addresses: the router its DHCP hands out, and each of its interfaces'
    (the two differ where DHCP was pointed at another gateway).
    """
    own = {address for iface in model.ip_interfaces(hub) for address in iface.ipv4_addresses}
    return own | ({pool.router} if pool.router else set())


def _number(text: str | None) -> int:
    try:
        return int(text or 0)
    except ValueError:
        return 0


def check_forward_row(
    hub: model.Getter,
    row: dict[str, str],
    *,
    deny_hosts: Collection[str] = (),
    allow_ports: Collection[int] = (),
    allow_risky: bool = False,
) -> None:
    """:func:`check_forward` for a row given as the hub's own parameters."""
    check_forward(
        hub,
        external=_number(row.get("ExternalPort")),
        external_end=_number(row.get("ExternalPortEndRange")) or None,
        to=row.get("InternalClient", ""),
        internal_port=_number(row.get("InternalPort")) or None,
        deny_hosts=deny_hosts,
        allow_ports=allow_ports,
        allow_risky=allow_risky,
    )


def _check_name(name: str) -> str:
    name = name.strip()
    # clean() is what every listing shows: a name it would alter reads as another on the hub.
    if not name or "|" in name or clean(name) != name:
        raise InvalidChange(
            "the name must be non-empty and must not contain '|', control characters or invisible ones"
        )
    return name


def check_forward_values(row: dict[str, str]) -> None:
    """Refuse a forward whose values aren't of the kind `portmap add` writes.

    For a row that comes out of a file and goes to the hub as it is, switched on or not: a
    name `portmap add` would take, TCP or UDP, ports in plain digits, an address or nothing
    for RemoteHost, and never the mark a redacted snapshot leaves in place of a value.
    """
    for name, value in row.items():
        if value == REDACTED:
            raise InvalidChange(f"{name} is {REDACTED}: the snapshot doesn't have the real value")
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
            raise InvalidChange(f"{name} must not contain control characters")
    _check_name(model.forward_name(row.get("Description")) or "")
    if row.get("Protocol") not in ("TCP", "UDP"):
        raise InvalidChange("the protocol must be TCP or UDP")
    for name in _PORT_FIELDS:
        _check_port_text(name, row.get(name, "0"))  # left out counts as 0: only a range's end may be
    if remote := row.get("RemoteHost"):
        try:
            ipaddress.IPv4Address(remote)
        except ValueError as exc:
            raise InvalidChange(f"RemoteHost {remote!r} is not an IPv4 address") from exc
    for name in ("Enable", "AllInterfaces"):
        if row.get(name, "false") not in ("0", "1", "false", "true"):
            raise InvalidChange(f"{name} must be true or false")


def _protocols(text: str | None) -> set[str]:
    proto = (text or "").upper()
    return {"TCP", "UDP"} if proto in ("BOTH", "TCP/UDP", "ALL") else {proto}


_UPNP_NAME = re.compile(r"port_map_(TCP|UDP)_\d+")


def _named_protocol(rule: model.PortMapping) -> str | None:
    """The protocol in a UPnP rule's name (``port_map_UDP_<port>``), where the hub stores the
    rule as the other one. It does that to some, and which of the two is true can't be told
    from here, so such a rule counts as holding its ports for both.
    """
    m = _UPNP_NAME.fullmatch(rule.description or "") if rule.origin == "UPnP" else None
    return m.group(1) if m and m.group(1) != (rule.protocol or "").upper() else None


def _check_clash(
    rules: Sequence[model.PortMapping], proto: str, span: tuple[int, int], *, but: int | None = None
) -> None:
    text = f"{span[0]}-{span[1]}" if span[1] != span[0] else str(span[0])
    for rule in rules:
        other = _range(rule)
        named = _named_protocol(rule)
        same_proto = bool((_protocols(rule.protocol) | {named}) & _protocols(proto))
        if rule.index != but and other and same_proto and _overlaps(other, span):
            raise InvalidChange(
                f"{proto} {text} clashes with rule "
                f"#{rule.index} ({rule.name or '-'}: {rule.protocol} {other[0]}-{other[1]} -> "
                f"{rule.internal_client}{f', {named} going by its name' if named else ''})"
            )


def _check_live_clash(rules: Sequence[model.PortMapping], index: int, row: dict[str, str]) -> None:
    """Refuse to make rule ``index`` live while another rule that is on has its ports."""
    first = _number(row.get("ExternalPort"))
    last = max(_number(row.get("ExternalPortEndRange")), first)
    live = [r for r in rules if r.enabled]
    _check_clash(live, row.get("Protocol", ""), (first, last), but=index)
    named = next((_named_protocol(r) for r in rules if r.index == index), None)
    if named:
        _check_clash(live, named, (first, last), but=index)


def plan_portmap_add(
    hub: Hub,
    *,
    name: str,
    protocol: PortProtocol,
    external: int,
    to: str,
    internal_port: int | None = None,
    external_end: int | None = None,
    enabled: bool = True,
    now_ms: int | None = None,
    deny_hosts: Collection[str] = (),
    allow_ports: Collection[int] = (),
    allow_risky: bool = False,
) -> list[Change]:
    """One Add per protocol (BOTH -> a TCP and a UDP rule, as Hub Manager does).

    The description uses Hub Manager's ``UserInterface|<ms>|<name>`` format so
    the rule shows up with its name in the hub's own web page too. What may be
    forwarded is up to :func:`check_forward`.
    """
    name = _check_name(name)
    client, end, target_port = check_forward(
        hub,
        external=external,
        external_end=external_end,
        to=to,
        internal_port=internal_port,
        deny_hosts=deny_hosts,
        allow_ports=allow_ports,
        allow_risky=allow_risky,
    )
    wan = model.wan_interface(hub)
    if wan is None:
        raise InvalidChange("could not find the hub's WAN interface (an IP interface named 'wan')")
    existing = model.port_mappings(hub)
    protocols = ["TCP", "UDP"] if protocol == "BOTH" else [protocol]
    span_text = f"{external}-{end}" if end != external else str(external)
    stamp = now_ms if now_ms is not None else int(time.time() * 1000)
    changes = []
    for proto in protocols:
        _check_clash(existing, proto, (external, end))
        changes.append(
            Change(
                "add",
                PORTMAP_TABLE,
                {
                    "Enable": _bool_str(enabled),
                    "Description": f"UserInterface|{stamp}|{name}",
                    "Protocol": proto,
                    "ExternalPort": str(external),
                    "ExternalPortEndRange": str(end),
                    "InternalPort": str(target_port),
                    "InternalClient": str(client),
                    "Interface": wan,
                    "AllInterfaces": "false",
                    "RemoteHost": "",
                    "LeaseDuration": "0",
                },
                summary=f"{name}: {proto} {span_text} -> {client}:{target_port}",
            )
        )
    return changes


def _rules_by_index(hub: Hub, indexes: Sequence[int]) -> list[tuple[model.PortMapping, dict[str, str]]]:
    """Each rule asked for, once, with the hub's own parameters for it."""
    indexes = _unique(indexes)
    rules = {r.index: r for r in model.port_mappings(hub)}
    rows = table_rows(hub, PORTMAP_TABLE)
    missing = [i for i in indexes if i not in rules or i not in rows]
    if missing:
        raise InvalidChange(f"no port forwarding rule #{', #'.join(map(str, missing))}")
    return [(rules[i], rows[i]) for i in indexes]


def _rule_text(rule: model.PortMapping) -> str:
    span = _range(rule)
    ports = f"{span[0]}-{span[1]}" if span and span[1] != span[0] else str(rule.external_port)
    return (
        f"{rule.name or '-'}: {rule.protocol} {ports} -> "
        f"{rule.internal_client}:{rule.internal_port}, {rule.origin or '?'}"
    )


def row_text(row: dict[str, str]) -> str:
    """One forward, given as the hub's own parameters: ``name: TCP 5000-5010 -> 192.168.1.20:5000``."""
    name = model.forward_name(row.get("Description")) or "-"
    first, last = row.get("ExternalPort"), row.get("ExternalPortEndRange")
    ports = f"{first}-{last}" if _number(last) > _number(first) else f"{first}"
    target = f"{row.get('InternalClient')}:{row.get('InternalPort')}"
    return f"{name}: {row.get('Protocol')} {ports} -> {target}"


def delete_portmap(index: int, row: dict[str, str], summary: str) -> Change:
    """Delete one forward. UPnP's own rules aren't put back by a rollback: the device does that itself."""
    kept = _pick(row, PORTMAP_PARAMS)
    undo = {} if row.get("Origin") == "UPnP" else {**kept, "LeaseDuration": "0"}
    return Change("delete", f"{PORTMAP_TABLE}{index}.", summary=summary, before=kept, undo=undo)


def plan_portmap_delete(hub: Hub, indexes: Sequence[int]) -> list[Change]:
    return [delete_portmap(r.index, row, _rule_text(r)) for r, row in _rules_by_index(hub, indexes)]


def plan_portmap_enable(
    hub: Hub,
    indexes: Sequence[int],
    enabled: bool,
    *,
    deny_hosts: Collection[str] = (),
    allow_ports: Collection[int] = (),
    allow_risky: bool = False,
) -> list[Change]:
    """Switch rules on or off. Switching one on must pass the same checks as adding it,
    and its ports must not be taken by a rule that is on already.
    """
    out: list[Change] = []
    live = model.port_mappings(hub) if enabled else []
    for rule, row in _rules_by_index(hub, indexes):
        if rule.enabled is enabled:
            continue
        if enabled:
            try:
                check_forward_row(
                    hub, row, deny_hosts=deny_hosts, allow_ports=allow_ports, allow_risky=allow_risky
                )
                _check_live_clash(live, rule.index, row)
            except InvalidChange as exc:
                raise InvalidChange(f"rule #{rule.index} ({_rule_text(rule)}): {exc}") from exc
            live = [dataclasses.replace(r, enabled=True) if r.index == rule.index else r for r in live]
        out.append(
            Change(
                "set",
                f"{PORTMAP_TABLE}{rule.index}.",
                {"Enable": _bool_str(enabled)},
                summary=_rule_text(rule),
                before={**_pick(row, PORTMAP_PARAMS), "Enable": _bool_str(bool(rule.enabled))},
            )
        )
    return out


def plan_portmap_edit(
    hub: Hub,
    index: int,
    *,
    name: str | None = None,
    to: str | None = None,
    internal_port: int | None = None,
    external: int | None = None,
    external_end: int | None = None,
    now_ms: int | None = None,
    deny_hosts: Collection[str] = (),
    allow_ports: Collection[int] = (),
    allow_risky: bool = False,
) -> list[Change]:
    """Change a rule where it stands: its name, the device it goes to, or its ports.

    What isn't given stays as it is, except that a rule whose inside and
    outside port were the same keeps them the same.
    """
    [(rule, row)] = _rules_by_index(hub, [index])
    if rule.origin == "UPnP":
        raise InvalidChange(
            f"rule #{index} was made by a device over UPnP, which would only make it again: "
            "delete it, or switch UPnP off"
        )
    after = dict(row)
    if name is not None:
        stamp = now_ms if now_ms is not None else int(time.time() * 1000)
        if (rule.name or "") != (name := _check_name(name)):
            after["Description"] = f"UserInterface|{stamp}|{name}"
    old_external, old_internal = _number(row.get("ExternalPort")), _number(row.get("InternalPort"))
    if external is not None:
        after["ExternalPort"] = str(external)
        after["ExternalPortEndRange"] = str(external_end or external)
        if internal_port is None and old_internal in (0, old_external):
            internal_port = external
    if internal_port is not None:
        after["InternalPort"] = str(internal_port)
    if to is not None:
        after["InternalClient"] = to
    changed = {k: v for k, v in after.items() if not _same(row.get(k, ""), v)}
    old_end = _number(row.get("ExternalPortEndRange")) or old_external
    if _number(after.get("ExternalPortEndRange")) == old_end:
        changed.pop("ExternalPortEndRange", None)  # 0 and "same as the first port" mean the same
    if not changed:
        return []
    client, end, target_port = check_forward(
        hub,
        external=_number(after.get("ExternalPort")),
        external_end=_number(after.get("ExternalPortEndRange")) or None,
        to=after.get("InternalClient", ""),
        internal_port=_number(after.get("InternalPort")) or None,
        deny_hosts=deny_hosts,
        allow_ports=allow_ports,
        allow_risky=allow_risky,
    )
    first = _number(after.get("ExternalPort"))
    _check_clash(model.port_mappings(hub), (rule.protocol or "").upper(), (first, end), but=index)
    span = f"{first}-{end}" if end != first else str(first)
    label = name or rule.name or "-"
    return [
        Change(
            "set",
            f"{PORTMAP_TABLE}{index}.",
            changed,
            summary=f"{label}: {rule.protocol} {span} -> {client}:{target_port}",
            before={**_pick(row, PORTMAP_PARAMS), **{k: row.get(k, "") for k in changed}},
        )
    ]


def stale_upnp_rules(hub: Hub) -> list[model.PortMapping]:
    """UPnP-made rules that point at an address no connected device has."""
    live = {h.ip_address for h in model.hosts(hub) if h.active and h.ip_address}
    if not live:  # then every rule would look stale
        raise InvalidChange("the hub lists no connected devices right now; try again in a minute")
    return [
        r for r in model.port_mappings(hub) if (r.origin or "") == "UPnP" and r.internal_client not in live
    ]


# -- Wi-Fi -----------------------------------------------------------------------


def _wifi_toggle(net: model.WifiNetwork, enabled: bool, summary: str, ap_now: str | None) -> list[Change]:
    """An SSID only broadcasts when both it and its access point are enabled, so each of
    the two switches that isn't as asked gets set. ``ap_now`` is the access point's switch
    as the hub gives it (None: it didn't say).
    """
    value = _bool_str(enabled)
    out: list[Change] = []
    if net.enabled is not enabled:
        before = {} if net.enabled is None else {"Enable": _bool_str(net.enabled)}
        out.append(Change("set", f"Device.WiFi.SSID.{net.index}.", {"Enable": value}, summary, before))
    if net.access_point is not None and (ap_now is None or not _same(ap_now, value)):
        path = f"Device.WiFi.AccessPoint.{net.access_point}."
        out.append(
            Change("set", path, {"Enable": value}, summary, {} if ap_now is None else {"Enable": ap_now})
        )
    return out


def plan_wifi_enable(hub: Hub, indexes: Sequence[int], enabled: bool) -> list[Change]:
    indexes = _unique(indexes)
    nets = {n.index: n for n in model.wifi_networks(hub)}
    missing = [i for i in indexes if i not in nets]
    if missing:
        raise InvalidChange(f"no Wi-Fi network #{', #'.join(map(str, missing))} (see `hubctl wifi`)")
    out: list[Change] = []
    for i in indexes:
        net = nets[i]
        if net.access_point is None:
            raise InvalidChange(
                "the hub isn't listing its Wi-Fi access points right now (it does this now and then); "
                "nothing was changed, try again in a minute"
            )
        path = f"Device.WiFi.AccessPoint.{net.access_point}."
        now = _read(hub, path + "Enable").get(path + "Enable")
        summary = f"turn {net.ssid} ({net.name}, {net.band}) {'on' if enabled else 'off'}"
        out += _wifi_toggle(net, enabled, summary, now)
    return out


def plan_guest_wifi(hub: Hub, enabled: bool) -> list[Change]:
    guests = [n for n in model.wifi_networks(hub) if (n.name or "").lower().startswith("guest")]
    if not guests:
        raise InvalidChange("this hub has no Wi-Fi network named guest_*")
    return plan_wifi_enable(hub, [n.index for n in guests], enabled)


# -- DHCP reservations ---------------------------------------------------------------


def _norm_mac(mac: str) -> str:
    clean = known.norm_mac(mac)
    if clean is None or int(clean[:2], 16) & 1 or clean == "00:00:00:00:00:00":  # group address
        raise InvalidChange(f"{mac!r} is not a MAC address of a device (aa:bb:cc:dd:ee:ff)")
    return clean


def _is_ipv4(text: str) -> bool:
    try:
        ipaddress.IPv4Address(text)
    except ValueError:
        return False
    return True


def resolve_device(hub: Hub, who: str) -> model.Host:
    """Find a device the hub knows by name (its own or Hub Manager's, any case), IP or MAC.

    A name has to fit one device, connected or not. Devices name themselves, so "the one
    that is connected" could be a stranger using the name of a device that is switched off.
    An address is only looked for among addresses, for the same reason.
    """
    wanted = who.strip().lower()
    if not wanted:
        raise InvalidChange("give a device name, IP or MAC address")
    hosts = model.hosts(hub)
    mac = known.norm_mac(wanted)
    if mac is not None:
        matches = [h for h in hosts if known.norm_mac(h.mac_address or "") == mac]
    elif _is_ipv4(wanted):
        matches = [h for h in hosts if h.ip_address == wanted]
        matches = [h for h in matches if h.active] or matches  # the device that has it now
    else:
        matches = [h for h in hosts if wanted in ((h.name or "").lower(), (h.user_name or "").lower())]
    if not matches:
        raise InvalidChange(f"no device called {who!r} (see `hubctl devices --all`)")
    if len({known.norm_mac(h.mac_address or "") or h.mac_address for h in matches}) > 1:
        listed = "; ".join(
            f"{h.mac_address or 'no MAC'}, {'connected' if h.active else 'not connected'}, "
            f"{h.ip_address or 'no address'}"
            for h in matches
        )
        raise InvalidChange(f"{who!r} fits {len(matches)} devices ({listed}): use the MAC address of yours")
    return next((h for h in matches if h.active), matches[0])


def check_reservation(
    hub: model.Getter, pool: model.DhcpPool, mac: str, ip: str
) -> tuple[str, ipaddress.IPv4Address]:
    """What any reservation must be, wherever it comes from: for a device's own MAC address,
    and of an address a device on the hub's LAN can have. Returns the two, tidied.
    """
    mac = _norm_mac(mac)
    try:
        addr = ipaddress.IPv4Address(ip)
    except ValueError as exc:
        raise InvalidChange(f"{ip!r} is not an IPv4 address") from exc
    net = _lan(pool)
    if addr not in net or addr in (net.network_address, net.broadcast_address):
        raise InvalidChange(f"{addr} is not a usable address in the LAN ({net})")
    if str(addr) in _hub_addresses(hub, pool):
        raise InvalidChange(f"{addr} is the hub itself")
    return mac, addr


def plan_reserve(hub: Hub, *, mac: str, ip: str) -> list[Change]:
    """Always give the device with ``mac`` the address ``ip``."""
    pool = model.dhcp_pool(hub)
    mac, addr = check_reservation(hub, pool, mac, ip)
    for r in pool.reservations:
        if r.mac == mac and r.ip == str(addr):
            if r.enabled is not False:
                return []
            row = table_rows(hub, RESERVATION_TABLE).get(r.index, {})
            return [
                Change(
                    "set",
                    f"{RESERVATION_TABLE}{r.index}.",
                    {"Enable": "true"},
                    summary=f"switch the reservation of {addr} for {mac} back on",
                    before=_pick(row, RESERVATION_PARAMS),
                )
            ]
        if r.mac == mac:
            raise InvalidChange(f"{mac} already has reservation #{r.index} ({r.ip}); remove it first")
        if r.ip == str(addr):
            raise InvalidChange(f"{addr} is already reserved for {r.mac} (#{r.index})")
    hosts = model.hosts(hub)

    def same(host: model.Host) -> bool:  # however the hub wrote the MAC (dashes, dots, capitals)
        return known.norm_mac(host.mac_address or "") == mac

    owner = next((h for h in hosts if h.active and h.ip_address == str(addr)), None)
    if owner and not same(owner):
        raise InvalidChange(f"{addr} is in use right now by {owner.name or owner.mac_address}")
    # Name the device, so the plan shows whose address this is and not only a MAC to compare.
    device = next((h for h in hosts if same(h)), None)
    who = "a device the hub hasn't seen" if device is None else (device.label or "a device with no name")
    return [
        Change(
            "add",
            RESERVATION_TABLE,
            {"Enable": "true", "Chaddr": mac, "Yiaddr": str(addr)},
            summary=f"always give {mac} ({who}) the address {addr}",
        )
    ]


def delete_reservation(index: int, row: dict[str, str], summary: str) -> Change:
    kept = _pick(row, RESERVATION_PARAMS)
    return Change("delete", f"{RESERVATION_TABLE}{index}.", summary=summary, before=kept, undo=dict(kept))


def plan_unreserve(hub: Hub, indexes: Sequence[int]) -> list[Change]:
    indexes = _unique(indexes)
    rows = table_rows(hub, RESERVATION_TABLE)
    missing = [i for i in indexes if i not in rows]
    if missing:
        raise InvalidChange(f"no reservation #{', #'.join(map(str, missing))} (see `hubctl dhcp list`)")
    return [
        delete_reservation(i, rows[i], f"{rows[i].get('Chaddr', '').lower()} -> {rows[i].get('Yiaddr')}")
        for i in indexes
    ]


# -- reboot ----------------------------------------------------------------------------


def plan_reboot() -> list[Change]:
    return [
        Change(
            "operate",
            REBOOT,
            summary="restart the hub: internet and Wi-Fi drop for about 3 minutes",
        )
    ]
