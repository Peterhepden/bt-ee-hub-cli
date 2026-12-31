"""The policy file: what the hub should look like, and what hubctl must never do.

It lives at ``<config>/policy.toml``, or wherever ``--policy`` points. ``<config>`` is
``HUBCTL_CONFIG_DIR``, else ``%APPDATA%\\hubctl`` on Windows, else
``$XDG_CONFIG_HOME/hubctl``, else ``~/.config/hubctl``. ``hubctl audit --init``
writes one from the hub as it is now, for you to review. Every key is
optional; a check whose key is missing is skipped. Example::

    upnp = false            # UPnP must be off
    wifi_radios = false     # the hub's own Wi-Fi radios must be off (true: on)
    wps = false             # no broadcasting network may have WPS on
    open_wifi = false       # no broadcasting network may be open (no password)
    pinholes = false        # no NAT-PMP / PCP pinholes opened by LAN devices
    firewall_rules = false  # no firewall rules besides the hub's own (and pinholes)
    dns_servers = "192.168.1.254"   # the DNS server DHCP hands out

    [portmap]
    deny_hosts = ["192.168.1.40"]   # hubctl never forwards to these
    allow_ports = []                # risky ports you allow anyway (e.g. 22)

    [[forward]]             # the only port forwards allowed; `forward = []` for none
    name = "plex"
    proto = "TCP"
    port = 32400
    to = "192.168.1.10"
                            # port_end = 32410: a range; internal_port = 443: when the
                            # device's own port differs (left out, it must be the same)

    [[reservation]]         # DHCP reservations that must exist
    mac = "02:00:00:00:00:01"
    ip = "192.168.1.10"
    name = "media-server"

This file holds your real addresses: it is local configuration, not something
to commit anywhere.
"""

from __future__ import annotations

import ipaddress
import json
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from hubctl import files, trust
from hubctl.errors import PolicyError
from hubctl.known import norm_mac
from hubctl.text import clean

FILENAME = "policy.toml"

#: Ports that hubctl refuses to open to the internet unless allowed (adding, editing,
#: switching on, restoring or a raw `set`): remote-admin, file-sharing, database and camera
#: services that are routinely attacked. Web ports (80, 443, 8080...) and game/media ports are
#: fine.
RISKY_PORTS: dict[int, str] = {
    21: "FTP",
    22: "SSH",
    23: "Telnet",
    25: "SMTP",
    53: "DNS",
    69: "TFTP",
    111: "RPC",
    135: "Windows RPC",
    137: "NetBIOS",
    138: "NetBIOS",
    139: "NetBIOS/SMB",
    161: "SNMP",
    389: "LDAP",
    445: "SMB file sharing",
    512: "rexec",
    513: "rlogin",
    514: "rsh/syslog",
    554: "RTSP (cameras)",
    873: "rsync",
    1433: "SQL Server",
    1521: "Oracle",
    1723: "PPTP VPN",
    1900: "UPnP/SSDP",
    2049: "NFS",
    2375: "Docker",
    2376: "Docker",
    3306: "MySQL",
    3389: "Remote Desktop",
    5000: "UPnP",
    5353: "mDNS",
    5432: "PostgreSQL",
    5555: "Android adb",
    5900: "VNC",
    5901: "VNC",
    5985: "WinRM",
    5986: "WinRM",
    6379: "Redis",
    7547: "TR-069 router management",
    8000: "Hikvision camera/DVR",
    8291: "MikroTik admin",
    9100: "printer",
    9200: "Elasticsearch",
    11211: "memcached",
    27017: "MongoDB",
    37777: "Dahua camera/DVR",
}


@dataclass(frozen=True)
class Forward:
    proto: str  # TCP or UDP
    port: int
    to: str
    port_end: int | None = None
    internal_port: int | None = None
    name: str | None = None
    #: Why to look twice at this one (a device opened it itself, a risky port). `audit --init`
    #: writes it above the block as a comment; it is never read back and two forwards that
    #: differ only in this are the same forward.
    remark: str | None = field(default=None, compare=False)

    def describe(self) -> str:
        span = (
            f"{self.port}-{self.port_end}" if self.port_end and self.port_end != self.port else str(self.port)
        )
        target = f"{self.to}:{self.internal_port}" if self.internal_port else self.to
        return f"{self.name + ': ' if self.name else ''}{self.proto} {span} -> {target}"


@dataclass(frozen=True)
class Reservation:
    mac: str
    ip: str
    name: str | None = None


@dataclass
class Policy:
    upnp: bool | None = None
    wifi_radios: bool | None = None
    wps: bool | None = None
    open_wifi: bool | None = None
    pinholes: bool | None = None
    firewall_rules: bool | None = None
    dns_servers: str | None = None
    forwards: list[Forward] | None = None  # None: not checked
    reservations: list[Reservation] | None = None
    deny_hosts: frozenset[str] = field(default_factory=frozenset)
    allow_ports: frozenset[int] = field(default_factory=frozenset)
    path: Path | None = None
    #: What `audit --init` could not put in, and why. Written into the file as comments.
    notes: tuple[str, ...] = ()


def default_path() -> Path:
    return trust.config_dir() / FILENAME


def _bool(data: dict[str, Any], key: str) -> bool | None:
    value = data.get(key)
    if value is None or isinstance(value, bool):
        return value
    raise PolicyError(f"{key} must be true or false, not {value!r}")


def _ip(value: Any, where: str) -> str:
    try:
        return str(ipaddress.IPv4Address(str(value)))
    except ValueError as exc:
        raise PolicyError(f"{where}: {value!r} is not an IPv4 address") from exc


def _port(value: Any, where: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or not 1 <= value <= 65535:
        raise PolicyError(f"{where}: {value!r} is not a port number (1-65535)")
    return value


def _only(table: Any, allowed: set[str], where: str) -> dict[str, Any]:
    """The table, if every key is one we know: a typo must not quietly switch a rule off."""
    if not isinstance(table, dict):
        raise PolicyError(f"{where} must be a table")
    unknown = sorted(set(table) - allowed)
    if unknown:
        raise PolicyError(
            f"unknown key(s) in {where}: {', '.join(unknown)} (it can have {', '.join(sorted(allowed))})"
        )
    return table


def _rows(data: dict[str, Any], key: str, allowed: set[str]) -> list[dict[str, Any]]:
    rows = data[key]
    if not isinstance(rows, list):
        raise PolicyError(f"write [[{key}]] with double brackets, once per {key} (or `{key} = []` for none)")
    return [_only(row, allowed, f"{key} #{i}") for i, row in enumerate(rows, 1)]


def _list(table: dict[str, Any], key: str) -> list[Any]:
    value = table.get(key, [])
    if not isinstance(value, list):
        raise PolicyError(f"portmap.{key} must be a list, e.g. {key} = [...]")
    return value


def _name(row: dict[str, Any], where: str) -> str | None:
    value = row.get("name")
    if value is not None and not isinstance(value, str):
        raise PolicyError(f"{where}: name must be text in quotes, not {value!r}")
    return value or None


def parse(data: dict[str, Any], path: Path | None = None) -> Policy:
    known = {
        "upnp", "wifi_radios", "wps", "open_wifi", "pinholes", "firewall_rules", "dns_servers",
        "portmap", "forward", "reservation",
    }  # fmt: skip
    _only(data, known, "the policy")
    forwards: list[Forward] | None = None
    if "forward" in data:
        forwards = []
        keys = {"name", "proto", "port", "port_end", "to", "internal_port"}
        for i, row in enumerate(_rows(data, "forward", keys), 1):
            where = f"forward #{i}"
            proto = str(row.get("proto", "")).upper()
            if proto not in ("TCP", "UDP"):
                raise PolicyError(f"{where}: proto must be TCP or UDP (write two entries for both)")
            if "port_end" in row and _port(row["port_end"], where) < _port(row.get("port"), where):
                raise PolicyError(f"{where}: port_end {row['port_end']} is below port {row['port']}")
            forwards.append(
                Forward(
                    proto=proto,
                    port=_port(row.get("port"), where),
                    to=_ip(row.get("to"), where),
                    port_end=_port(row["port_end"], where) if "port_end" in row else None,
                    internal_port=_port(row["internal_port"], where) if "internal_port" in row else None,
                    name=_name(row, where),
                )
            )
    reservations: list[Reservation] | None = None
    if "reservation" in data:
        reservations = []
        for i, row in enumerate(_rows(data, "reservation", {"mac", "ip", "name"}), 1):
            where = f"reservation #{i}"
            mac = norm_mac(str(row.get("mac", "")))
            if mac is None:
                raise PolicyError(f"{where}: {row.get('mac')!r} is not a MAC address")
            reservations.append(Reservation(mac, _ip(row.get("ip"), where), _name(row, where)))
    portmap = _only(data.get("portmap", {}), {"deny_hosts", "allow_ports"}, "[portmap]")
    dns = data.get("dns_servers")
    if isinstance(dns, list):  # ["a", "b"] or "a,b": both mean the same
        dns = ",".join(_ip(d, "dns_servers") for d in dns)
    elif dns is not None and not isinstance(dns, str):
        raise PolicyError(f"dns_servers must be an address in quotes, not {dns!r}")
    return Policy(
        upnp=_bool(data, "upnp"),
        wifi_radios=_bool(data, "wifi_radios"),
        wps=_bool(data, "wps"),
        open_wifi=_bool(data, "open_wifi"),
        pinholes=_bool(data, "pinholes"),
        firewall_rules=_bool(data, "firewall_rules"),
        dns_servers=dns,
        forwards=forwards,
        reservations=reservations,
        deny_hosts=frozenset(_ip(h, "portmap.deny_hosts") for h in _list(portmap, "deny_hosts")),
        allow_ports=frozenset(_port(p, "portmap.allow_ports") for p in _list(portmap, "allow_ports")),
        path=path,
    )


def load(path: Path | None = None) -> Policy | None:
    """The policy at ``path`` (default: the config folder), or None if there is no file."""
    path = path or default_path()
    try:
        text = path.read_text(encoding="utf-8-sig")  # Windows editors like to put a mark in front
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError) as exc:
        raise PolicyError(f"can't read {path}: {exc}") from exc
    try:
        return parse(tomllib.loads(text), path)
    except tomllib.TOMLDecodeError as exc:
        raise PolicyError(f"{path}: {exc}") from exc
    except PolicyError as exc:
        raise PolicyError(f"{path}: {exc}") from exc


def load_or_empty(path: Path | None = None) -> Policy:
    """The policy, or an empty one if there is none yet. A file you named yourself must exist."""
    found = load(path)
    if found is None and path is not None:
        raise PolicyError(f"no policy at {path}")
    return found or Policy()


def _toml(value: Any) -> str:
    """Strings, numbers, booleans and lists of them: JSON's form is valid TOML too, except that
    TOML wants DEL escaped and doesn't take JSON's surrogate pairs (so other text goes in as it is)."""
    if isinstance(value, str):
        value = clean(value)
    return json.dumps(value, ensure_ascii=False)


def risky_ports(first: int, last: int, internal: int | None = None) -> list[int]:
    """The risky ports a forward of ``first``..``last`` exposes, outside or on the device."""
    offset = (internal or first) - first
    return sorted(p for p in RISKY_PORTS if first <= p <= last or first <= p - offset <= last)


def render(policy: Policy) -> str:
    """The policy as TOML, with comments, for `audit --init`."""
    lines = ["# hubctl policy: what `hubctl audit` checks. Delete a line to skip that check.", ""]
    if policy.notes:
        lines += ["# Not in this file when it was written:"]
        lines += [f"#   {clean(note)}" for note in policy.notes]
        lines += [""]

    def flag(key: str, value: bool | None, comment: str) -> None:
        if value is not None:
            lines.append(f"{key} = {_toml(value)}".ljust(27) + f" # {comment}")

    flag("upnp", policy.upnp, "UPnP must be on (true) / off (false)")
    flag("wifi_radios", policy.wifi_radios, "the hub's own Wi-Fi radios must be on / off")
    flag("wps", policy.wps, "false: no broadcasting network may have WPS on")
    flag("open_wifi", policy.open_wifi, "false: no broadcasting network may be open")
    flag("pinholes", policy.pinholes, "false: no NAT-PMP/PCP pinholes from LAN devices")
    flag("firewall_rules", policy.firewall_rules, "false: no firewall rules besides the hub's own")
    if policy.dns_servers is not None:
        lines.append(f"dns_servers = {_toml(policy.dns_servers)}".ljust(27) + " # what DHCP hands out")
    # Top-level keys must come before the first [table] header.
    if policy.forwards == []:
        lines.append("forward = []".ljust(27) + " # no port forwards allowed at all")
    if policy.reservations == []:
        lines.append("reservation = []".ljust(27) + " # no DHCP reservations expected")
    lines += [
        "",
        "[portmap]",
        f"deny_hosts = {_toml(sorted(policy.deny_hosts))}   # hubctl never forwards to these",
        f"allow_ports = {_toml(sorted(policy.allow_ports))}  # risky ports allowed anyway",
    ]
    if policy.forwards:
        lines += ["", "# The only port forwards allowed (any other enabled forward fails the audit)."]
        for f in policy.forwards:
            lines.append("")
            if f.remark:
                lines.append(f"# {clean(f.remark)}")
            lines.append("[[forward]]")
            if f.name:
                lines.append(f"name = {_toml(f.name)}")
            lines += [f"proto = {_toml(f.proto)}", f"port = {f.port}", f"to = {_toml(f.to)}"]
            if f.port_end and f.port_end != f.port:
                lines.append(f"port_end = {f.port_end}")
            if f.internal_port and f.internal_port != f.port:
                lines.append(f"internal_port = {f.internal_port}")
    if policy.reservations:
        lines += ["", "# DHCP reservations that must exist."]
        for r in policy.reservations:
            lines += ["", "[[reservation]]", f"mac = {_toml(r.mac)}", f"ip = {_toml(r.ip)}"]
            if r.name:
                lines.append(f"name = {_toml(r.name)}")
    return "\n".join(lines) + "\n"


def keep_old(path: Path) -> Path | None:
    """Copy the file at ``path`` next to it, byte for byte, and return the copy (None: no file).

    The copy is ``<name>.bak``, or ``<name>.bak2``, ``<name>.bak3``... if that is taken by
    something else: an earlier copy is never written over.
    """
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return None
    number = 1
    while True:
        copy = path.with_name(f"{path.name}.bak{'' if number == 1 else number}")
        if not copy.exists():
            return files.write_bytes(copy, data)
        if copy.read_bytes() == data:
            return copy  # already kept
        number += 1


def save(policy: Policy, path: Path) -> Path:
    """Write the policy. One that is already there is kept next to it (see :func:`keep_old`)."""
    keep_old(path)
    return files.write_text(path, render(policy))
