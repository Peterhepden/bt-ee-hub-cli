"""`hubctl restore`: put parts of the hub back the way a snapshot recorded them.

Restores only what hubctl knows how to write safely:

* ``portmap``: port forwards made by a person (Hub Manager or hubctl): re-adds
  missing ones, deletes ones that weren't there, puts on/off back. Forwards
  that are alike are counted: the hub keeps as many as the snapshot had. UPnP
  rules the snapshot had aren't re-added (devices make those themselves); UPnP
  rules that weren't there are deleted. A forward that would come back live
  must pass the same checks as `portmap add`, and one that is re-added, on or
  off, must hold the kind of values `portmap add` writes.
* ``dhcp``: DHCP reservations. One that is put back must pass the checks of
  `dhcp reserve`.
* ``upnp``: UPnP on/off.
* ``wifi``: the on/off switches of the radios, SSIDs and access points. Not
  from a snapshot taken while the hub hid its access points or its networks:
  it has only half of each network's switch.

Never secrets (a redacted snapshot doesn't have them, and passphrases aren't
written back even from one that does), and never a part of the hub the
snapshot didn't record: a `dump --path Device.WiFi.` says nothing about port
forwards, which is not the same as saying there were none. The result is an
ordinary plan: dry run, plan ID, snapshot first, read back after.
"""

from __future__ import annotations

import re
from collections.abc import Collection

from hubctl import known, model
from hubctl.changes import (
    PORTMAP_PARAMS,
    PORTMAP_TABLE,
    RESERVATION_TABLE,
    Change,
    _pick,
    _same,
    check_forward_row,
    check_forward_values,
    check_reservation,
    delete_portmap,
    delete_reservation,
    row_text,
    table_rows,
)
from hubctl.errors import InvalidChange
from hubctl.snapshot import REDACTED, Snapshot

SECTIONS = ("portmap", "dhcp", "upnp", "wifi")
_PORTMAP_PARAMS = (
    "Enable", "Description", "Protocol", "ExternalPort", "ExternalPortEndRange",
    "InternalPort", "InternalClient", "AllInterfaces", "RemoteHost",
)  # fmt: skip
#: What a snapshot must have recorded for each section to be restored from it.
_NEEDS = {
    "portmap": PORTMAP_TABLE,
    "dhcp": RESERVATION_TABLE,
    "upnp": "Device.UPnP.Device.",
    "wifi": "Device.WiFi.",
}
_WIFI_SWITCH = re.compile(r"^(Device\.WiFi\.(?:Radio|SSID|AccessPoint)\.\d+\.)Enable$")


def covered(snap: Snapshot) -> list[str]:
    """The sections this snapshot has the information for."""
    return [
        name for name in SECTIONS if snap.covers(_NEEDS[name]) and not (name == "wifi" and half_wifi(snap))
    ]


def half_wifi(snap: Snapshot) -> bool:
    """True for a snapshot taken while the hub hid its access points or its networks, as it
    does now and then.

    It has the networks' switches without their access points', or the other way round, and a
    network needs both: put back from it, a network that was on would come back half on, which
    is off.
    """
    switches = [k for k in snap.params if _WIFI_SWITCH.match(k)]
    networks = any(".SSID." in k for k in switches)
    access_points = any(".AccessPoint." in k for k in switches)
    return snap.covers(_NEEDS["wifi"]) and networks != access_points


def serial_number(snap: Snapshot) -> str | None:
    """Serial number of the hub a snapshot is of: from its header, else from what it recorded."""
    for value in (snap.serial, snap.params.get("Device.DeviceInfo.SerialNumber")):
        # The header is taken as the file has it, so it need not be text.
        if isinstance(value, str) and value and value != REDACTED:
            return value
    return None


def check_hub(snap: Snapshot, serial: str | None, *, other_hub: bool = False) -> str | None:
    """Refuse a snapshot of another hub than the one with ``serial``, unless ``other_hub``.

    Every Smart Hub answers at the same address, so the serial number is all that tells two
    apart, and a row number means something else on another hub. Returns a note for the user
    if there is something to say and the restore can go on. No serial number goes in a message.
    """
    theirs = serial_number(snap)
    if theirs is None:
        return "that snapshot doesn't say which hub it is from"
    if theirs == serial:
        return None
    if serial:
        wrong = "that snapshot is of a different hub (another serial number)"
        fix = "add --other-hub if you mean to put its settings on this hub"
    else:
        wrong = "the hub isn't giving its serial number just now, so the snapshot can't be matched to it"
        fix = "try again in a minute"
    if not other_hub:
        raise InvalidChange(f"{wrong}: {fix}")
    return wrong


def _rows(params: dict[str, str], table: str) -> dict[int, dict[str, str]]:
    """Direct parameters of each row of ``table`` in a flat snapshot."""
    # Nine digits at most: no hub numbers its rows higher, and int() gives up on thousands of them.
    rx = re.compile(rf"^{re.escape(table)}(\d{{1,9}})\.([^.]+)$")
    rows: dict[int, dict[str, str]] = {}
    for key, value in params.items():
        m = rx.match(key)
        if m:
            rows.setdefault(int(m.group(1)), {})[m.group(2)] = value
    return rows


def _num(text: str | None) -> int:
    try:
        return int(text or 0)
    except ValueError:
        return 0


PortKey = tuple[str, int, int, str, int, str]


def _key(row: dict[str, str]) -> PortKey:
    """What makes two forwards the same one, whatever their row number, name or on/off state."""
    ext, end, port = (
        _num(row.get("ExternalPort")),
        _num(row.get("ExternalPortEndRange")),
        row.get("InternalPort"),
    )
    return (
        row.get("Protocol", "").upper(),
        ext,
        end or ext,
        row.get("InternalClient", ""),
        _num(port) or ext,
        row.get("RemoteHost", ""),  # open to one address only is not the same as open to everyone
    )


def _by_upnp(row: dict[str, str]) -> bool:
    """True for a rule a device asked for itself; restore doesn't re-add those."""
    return row.get("Origin", "Controller") == "UPnP"


def _portmap(
    hub: model.Getter,
    old: dict[str, str],
    *,
    deny_hosts: Collection[str],
    allow_ports: Collection[int],
    allow_risky: bool,
) -> tuple[list[Change], list[Change], list[Change]]:
    def check(row: dict[str, str], *, live: bool = True, written: bool = False) -> None:
        try:
            if written:  # as the file has them: they must be the kind of values `portmap add` writes
                check_forward_values(row)
            if live:
                check_forward_row(
                    hub, row, deny_hosts=deny_hosts, allow_ports=allow_ports, allow_risky=allow_risky
                )
            elif written:
                # Off, so it opens nothing yet and the policy has no say. Its ports and its device
                # must still be ones a forward can have: Hub Manager would switch it on unasked.
                check_forward_row(hub, row, allow_risky=True)
        except InvalidChange as exc:
            raise InvalidChange(f"can't put back {row_text(row)}: {exc}") from exc

    def switched(then: dict[str, str], now: dict[str, str]) -> bool:
        was, is_now = then.get("Enable"), now.get("Enable")
        return was is not None and is_now is not None and not _same(was, is_now)

    def fits(then: dict[str, str], now: dict[str, str], same: tuple[bool, bool, bool]) -> bool:
        same_name, same_maker, same_state = same
        if same_name and then.get("Description") != now.get("Description"):
            return False
        if same_maker and _by_upnp(then) != _by_upnp(now):
            return False
        return not (same_state and switched(then, now))

    deletes: list[Change] = []
    adds: list[Change] = []
    sets: list[Change] = []
    # Two forwards can be alike in all the key holds (a device that maps one port for TCP and
    # for UDP can show up as two TCP rows), so they are counted rather than taken for one.
    old_rows: dict[PortKey, list[dict[str, str]]] = {}
    for r in _rows(old, PORTMAP_TABLE).values():
        old_rows.setdefault(_key(r), []).append(r)
    spare = sorted(table_rows(hub, PORTMAP_TABLE).items())
    kept: list[tuple[int, dict[str, str], dict[str, str]]] = []  # row number, the row now, the row then
    # Of several alike, a row stands for the one with its name that is on or off as it was, as
    # long as there is one. Failing that for one made the same way (by UPnP, or by a person) and
    # on or off as it was. So the row that goes is the one the snapshot didn't have, a UPnP rule
    # isn't kept in place of a person's forward, and nothing is switched that needn't be.
    passes = (
        (True, True, True),
        (False, True, True),
        (False, True, False),
        (False, False, True),
        (False, False, False),
    )
    for same in passes:
        unmatched = []
        for index, row in spare:
            left = old_rows.get(_key(row), [])
            match = next((r for r in left if fits(r, row, same)), None)
            if match is None:
                unmatched.append((index, row))
            else:
                left.remove(match)
                kept.append((index, row, match))
        spare = unmatched
    for index, row in spare:
        # The snapshot had none like it, or it had some and the hub now has more of them.
        why = "one more than the snapshot had" if _key(row) in old_rows else "not in the snapshot"
        deletes.append(delete_portmap(index, row, f"{why}: {row_text(row)}"))
    for index, row, then in sorted(kept, key=lambda found: found[0]):
        if switched(then, row):
            turn_on = _same(then["Enable"], "true")
            if turn_on:
                check(row)
            sets.append(
                Change(
                    "set",
                    f"{PORTMAP_TABLE}{index}.",
                    {"Enable": "true" if turn_on else "false"},
                    summary=f"back to {'on' if turn_on else 'off'}: {row_text(row)}",
                    before={**_pick(row, PORTMAP_PARAMS), "Enable": row["Enable"]},
                )
            )
    missing = [r for left in old_rows.values() for r in left if not _by_upnp(r)]
    if missing:
        wan = model.wan_interface(hub)
        if wan is None:
            raise InvalidChange("could not find the hub's WAN interface to re-add port forwards to")
        for r in missing:
            params = {k: r[k] for k in _PORTMAP_PARAMS if k in r}
            check(params, live=not _same(params.get("Enable", "true"), "false"), written=True)
            params.update({"Interface": wan, "LeaseDuration": "0"})
            adds.append(Change("add", PORTMAP_TABLE, params, summary=f"re-add {row_text(r)}"))
    return deletes, adds, sets


def _mac(text: str) -> str:
    """A MAC address in one form (aa:bb:cc:dd:ee:ff), however a file or the hub writes it."""
    return known.norm_mac(text) or text.lower()


def _dhcp(hub: model.Getter, old: dict[str, str]) -> tuple[list[Change], list[Change], list[Change]]:
    deletes: list[Change] = []
    adds: list[Change] = []
    sets: list[Change] = []
    was = {_mac(r["Chaddr"]): r for r in _rows(old, RESERVATION_TABLE).values() if r.get("Chaddr")}
    pool = model.dhcp_pool(hub)
    # A row without a MAC address is nobody's: left alone here, as it is in the snapshot.
    now = {_mac(r.mac): r for r in pool.reservations if r.mac}
    rows = table_rows(hub, RESERVATION_TABLE)

    def check(mac: str, ip: str) -> tuple[str, str]:
        try:
            mac, address = check_reservation(hub, pool, mac, ip)
        except InvalidChange as exc:
            raise InvalidChange(f"can't put back the reservation {mac} -> {ip}: {exc}") from exc
        return mac, str(address)

    moved: list[tuple[str, str]] = []  # reservations the hub keeps, with the address they go back to
    for mac, r in now.items():
        if mac not in was:
            text = f"not in the snapshot: {mac} -> {r.ip}"
            deletes.append(delete_reservation(r.index, rows.get(r.index, {}), text))
            continue
        want: dict[str, str] = {}
        before: dict[str, str] = {}
        if was[mac].get("Yiaddr") and was[mac]["Yiaddr"] != r.ip:
            want["Yiaddr"], before["Yiaddr"] = check(mac, was[mac]["Yiaddr"])[1], r.ip or ""
            moved.append((mac, want["Yiaddr"]))
        old_on = was[mac].get("Enable")
        if (
            old_on is not None
            and r.enabled is not None
            and not _same(old_on, "true" if r.enabled else "false")
        ):
            want["Enable"] = "true" if _same(old_on, "true") else "false"
            before["Enable"] = "true" if r.enabled else "false"
        if want:
            sets.append(
                Change("set", f"{RESERVATION_TABLE}{r.index}.", want, f"reservation for {mac}", before)
            )
    # The reservations the hub keeps, as the restore leaves them: none that is moved or put back
    # may take the address of another. (Two that share one already, and stay, are not this plan's.)
    after = [(mac, was[mac].get("Yiaddr") or r.ip) for mac, r in now.items() if mac in was]
    after += [("a reservation without a MAC address", r.ip) for r in pool.reservations if not r.mac]

    def taken(mac: str, ip: str) -> None:
        twin = next((m for m, i in after if m != mac and i == ip), None)
        if twin:
            raise InvalidChange(
                f"can't put back the reservation {mac} -> {ip}: {twin} has that address"
                + ("" if " " in twin else " reserved")
            )

    for mac, ip in moved:
        taken(mac, ip)
    for mac, row in was.items():
        if mac not in now and row.get("Yiaddr"):
            mac, ip = check(mac, row["Yiaddr"])
            taken(mac, ip)
            after.append((mac, ip))
            params = {
                "Enable": "true" if _same(row.get("Enable", "1"), "true") else "false",
                "Chaddr": mac,
                "Yiaddr": ip,
            }
            adds.append(Change("add", RESERVATION_TABLE, params, summary=f"re-add {mac} -> {ip}"))
    return deletes, adds, sets


def _switches(hub: model.Getter, old: dict[str, str], keys: list[str]) -> list[Change]:
    """Set changes for the Wi-Fi ``<table>.{i}.Enable`` switches whose value differs from the snapshot."""
    if not keys:
        return []
    tables = sorted({k.rsplit(".", 2)[0] + ".*.Enable" for k in keys})  # Device.WiFi.Radio.*.Enable ...
    now = {k: v for res in hub.get(*tables) for k, v in res.full().items()}
    out: list[Change] = []
    for key in sorted(keys):
        if key not in now:
            continue  # the object isn't there now (or the hub is hiding it); nothing to switch
        if not _same(old[key], now[key]):
            want = "true" if _same(old[key], "true") else "false"
            obj = key.rsplit(".", 1)[0] + "."
            out.append(
                Change(
                    "set",
                    obj,
                    {"Enable": want},
                    summary=f"back to {'on' if want == 'true' else 'off'}",
                    before={"Enable": "true" if _same(now[key], "true") else "false"},
                )
            )
    return out


def plan_restore(
    hub: model.InstanceGetter,
    snap: Snapshot,
    sections: Collection[str] = SECTIONS,
    *,
    deny_hosts: Collection[str] = (),
    allow_ports: Collection[int] = (),
    allow_risky: bool = False,
) -> list[Change]:
    """The changes that would bring ``sections`` back to the snapshot. Deletes first, then adds, then sets."""
    unknown = set(sections) - set(SECTIONS)
    if unknown:
        raise InvalidChange(f"unknown section(s) {', '.join(sorted(unknown))}; use {', '.join(SECTIONS)}")
    if "wifi" in sections and half_wifi(snap):
        rest = covered(snap)
        raise InvalidChange(
            "that snapshot was taken while the hub wasn't listing all of its Wi-Fi (its networks or their "
            "access points), so it has only half of each network's switch: take wifi from another snapshot"
            + (f", or leave it out with --only {','.join(rest)}" if rest else "")
        )
    missing = [s for s in SECTIONS if s in sections and s not in covered(snap)]
    if missing:
        raise InvalidChange(
            f"that snapshot doesn't have {', '.join(missing)} in it (it holds {snap.root or 'only a part'}): "
            f"restore only what it has, with --only {','.join(covered(snap)) or '...'}"
        )
    old = snap.params
    deletes: list[Change] = []
    adds: list[Change] = []
    sets: list[Change] = []
    if "portmap" in sections:
        d, a, s = _portmap(hub, old, deny_hosts=deny_hosts, allow_ports=allow_ports, allow_risky=allow_risky)
        deletes, adds, sets = deletes + d, adds + a, sets + s
    if "dhcp" in sections:
        d, a, s = _dhcp(hub, old)
        deletes, adds, sets = deletes + d, adds + a, sets + s
    if "upnp" in sections and "Device.UPnP.Device.Enable" in old:
        want_on = _same(old["Device.UPnP.Device.Enable"], "true")
        now_on = model.upnp_enabled(hub)
        if now_on is not None and now_on is not want_on:
            sets.append(
                Change(
                    "set",
                    "Device.UPnP.Device.",
                    {"Enable": "true" if want_on else "false"},
                    summary=f"UPnP back to {'on' if want_on else 'off'}",
                    before={"Enable": "true" if now_on else "false"},
                )
            )
    if "wifi" in sections:
        keys = [k for k in old if _WIFI_SWITCH.match(k)]
        if any(".AccessPoint." in k for k in keys) and not hub.get_instances(
            "Device.WiFi.AccessPoint.", first_level_only=True
        ):
            raise InvalidChange(
                "the hub isn't listing its Wi-Fi access points right now (it does this now and then); "
                "nothing was planned, try again in a minute"
            )
        sets += _switches(hub, old, keys)
    return deletes + adds + sets
