"""Typed views of the TR-181 objects hubctl reads.

Most helpers take anything with a ``get(*paths)`` method (``UspClient`` or a
test double) and return plain dataclasses, so the CLI and scripts never deal
with raw parameter dictionaries. A few need ``get_instances``, ``operate`` or
``run_command`` as well.
"""

from __future__ import annotations

import re
import time
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Protocol

from hubctl.errors import UspError
from hubctl.usp import Instance, ObjectResult


class Getter(Protocol):
    def get(self, *paths: str) -> list[ObjectResult]: ...


class InstanceGetter(Getter, Protocol):
    def get_instances(self, *paths: str, first_level_only: bool = False) -> list[Instance]: ...


class Operator(Protocol):
    def operate(self, command: str, args: dict[str, str] | None = None) -> dict[str, str]: ...


class CommandRunner(Protocol):
    def run_command(
        self, command: str, args: dict[str, str] | None = None, *, wait: float = 120.0
    ) -> dict[str, str]: ...


def _bool(value: str | None) -> bool | None:
    if value is None or value == "":
        return None
    return value.strip().lower() in ("true", "1")


def _int(value: str | None) -> int | None:
    try:
        return int(value) if value not in (None, "") else None
    except ValueError:
        return None


def _instances(results: Iterable[ObjectResult], table: str) -> list[tuple[int, ObjectResult]]:
    """Direct rows of a multi-instance table, e.g. ``Device.Hosts.Host.{i}.``."""
    pattern = re.compile(rf"^{re.escape(table)}(\d+)\.$")
    rows = []
    for res in results:
        m = pattern.match(res.path)
        if m:
            rows.append((int(m.group(1)), res))
    return sorted(rows, key=lambda row: row[0])


@dataclass(frozen=True)
class DeviceInfo:
    model: str | None
    manufacturer: str | None
    product_class: str | None
    hardware_version: str | None
    software_version: str | None
    uptime_seconds: int | None
    serial_number: str | None


@dataclass(frozen=True)
class IpInterface:
    index: int
    name: str | None
    alias: str | None
    status: str | None
    enabled: bool | None
    ipv4_addresses: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class Host:
    index: int
    name: str | None
    ip_address: str | None
    mac_address: str | None
    active: bool | None
    address_source: str | None
    interface: str | None
    user_name: str | None = None  # the name shown in Hub Manager (yours, or the hub's own guess)
    device_type: str | None = None  # the hub's guess: Computer, Phone, Printer, ...

    @property
    def label(self) -> str | None:
        """The best name there is: Hub Manager's, else the one the device gave itself."""
        return self.user_name or self.name


@dataclass(frozen=True)
class PortMapping:
    index: int
    enabled: bool | None
    status: str | None
    description: str | None
    protocol: str | None
    external_port: int | None
    external_port_end: int | None
    internal_port: int | None
    internal_client: str | None
    remote_host: str | None
    interface: str | None
    origin: str | None = None  # "Controller" (made in Hub Manager / USP) or "UPnP"

    @property
    def name(self) -> str | None:
        return forward_name(self.description)


def forward_name(description: str | None) -> str | None:
    """Readable name of a port forward. Hub Manager stores ``UserInterface|<ms timestamp>|<name>``,
    and the name is all that follows the second bar, bars included.
    """
    if description and description.startswith("UserInterface|"):
        return description.split("|", 2)[-1] or description
    return description


def device_info(hub: Getter) -> DeviceInfo:
    params: dict[str, str] = {}
    for res in hub.get("Device.DeviceInfo."):
        if res.path == "Device.DeviceInfo.":
            params = res.params
    return DeviceInfo(
        model=params.get("ModelName"),
        manufacturer=params.get("Manufacturer"),
        product_class=params.get("ProductClass"),
        hardware_version=params.get("HardwareVersion"),
        software_version=params.get("SoftwareVersion"),
        uptime_seconds=_int(params.get("UpTime")),
        serial_number=params.get("SerialNumber"),
    )


def ip_interfaces(hub: Getter) -> list[IpInterface]:
    results = hub.get("Device.IP.Interface.")
    out = []
    for index, res in _instances(results, "Device.IP.Interface."):
        addresses = [
            addr.params["IPAddress"]
            for _, addr in _instances(results, f"{res.path}IPv4Address.")
            if addr.params.get("IPAddress")
        ]
        out.append(
            IpInterface(
                index=index,
                name=res.params.get("Name"),
                alias=res.params.get("Alias"),
                status=res.params.get("Status"),
                enabled=_bool(res.params.get("Enable")),
                ipv4_addresses=addresses,
            )
        )
    return out


_ONLY_A_MAC = re.compile(r"^(unknown[_ ]?)?[0-9A-Fa-f]{2}([:-][0-9A-Fa-f]{2}){5}$")


def _user_name(value: str | None) -> str | None:
    """Hub Manager's name for a device, unless it is just the MAC address again."""
    return None if not value or _ONLY_A_MAC.match(value) else value


def hosts(hub: Getter) -> list[Host]:
    return [
        Host(
            index=index,
            name=res.params.get("HostName") or None,
            ip_address=res.params.get("IPAddress") or None,
            mac_address=res.params.get("PhysAddress") or None,
            active=_bool(res.params.get("Active")),
            address_source=res.params.get("AddressSource") or None,
            interface=res.params.get("Layer1Interface") or None,
            user_name=_user_name(res.params.get("X_BT-COM_UserHostName")),
            device_type=(kind if (kind := res.params.get("X_BT-COM_DeviceType")) != "unknown" else None)
            or None,
        )
        for index, res in _instances(hub.get("Device.Hosts.Host."), "Device.Hosts.Host.")
    ]


def port_mappings(hub: Getter) -> list[PortMapping]:
    return [
        PortMapping(
            index=index,
            enabled=_bool(res.params.get("Enable")),
            status=res.params.get("Status") or None,
            description=res.params.get("Description") or None,
            protocol=res.params.get("Protocol") or None,
            external_port=_int(res.params.get("ExternalPort")),
            external_port_end=_int(res.params.get("ExternalPortEndRange")),
            internal_port=_int(res.params.get("InternalPort")),
            internal_client=res.params.get("InternalClient") or None,
            remote_host=res.params.get("RemoteHost") or None,
            interface=res.params.get("Interface") or None,
            origin=res.params.get("Origin") or None,
        )
        for index, res in _instances(hub.get("Device.NAT.PortMapping."), "Device.NAT.PortMapping.")
    ]


@dataclass(frozen=True)
class WifiNetwork:
    index: int
    name: str | None  # internal name, e.g. "main_2G"
    ssid: str | None
    enabled: bool | None  # the SSID's own switch; see broadcasting
    status: str | None
    band: str | None
    channel: int | None
    bandwidth: str | None
    standards: str | None
    clients: int | None
    access_point: int | None = None  # Device.WiFi.AccessPoint.{i} serving this SSID
    access_point_enabled: bool | None = None  # that access point's switch
    radio_enabled: bool | None = None  # the switch of the radio it is on

    @property
    def broadcasting(self) -> bool | None:
        """Whether the network is on air, which takes more than its own switch."""
        return is_broadcasting(self.enabled, self.access_point_enabled, self.radio_enabled)


def is_broadcasting(ssid: bool | None, access_point: bool | None, radio: bool | None) -> bool | None:
    """A network is on air when its own switch, its access point's and its radio's are all on.

    False as soon as one of them is known to be off, True if all three are known to be on,
    and None where the hub didn't say enough to tell.
    """
    switches = (ssid, access_point, radio)
    if False in switches:
        return False
    return True if all(switches) else None


_AP_FIELDS = ("SSIDReference", "AssociatedDeviceNumberOfEntries", "Enable")


def _access_points(hub: InstanceGetter, *, expect: bool, tries: int = 4, wait: float = 1.0) -> list[str]:
    """Paths of the AccessPoint rows.

    Now and then, for minutes at a time, the hub reports the
    AccessPoint table as empty (no error) while the SSIDs are there. Retry
    briefly; if it is still empty the caller gets no access points and must
    not plan changes that need them.
    """
    for attempt in range(tries):
        paths = [i.path for i in hub.get_instances("Device.WiFi.AccessPoint.", first_level_only=True)]
        if paths or not expect:
            return paths
        if attempt < tries - 1:
            time.sleep(wait)
    return []


def wifi_networks(hub: InstanceGetter) -> list[WifiNetwork]:
    """SSIDs with their radio and client count. Never reads the Security (password) objects."""
    ssid_results = hub.get("Device.WiFi.SSID.")
    radio_results = hub.get("Device.WiFi.Radio.")
    aps = _access_points(hub, expect=bool(ssid_results))
    results = ssid_results + (hub.get(*(ap + f for ap in aps for f in _AP_FIELDS)) if aps else [])
    radios = {
        f"Device.WiFi.Radio.{i}": res.params for i, res in _instances(radio_results, "Device.WiFi.Radio.")
    }
    clients: dict[str, int | None] = {}
    access_points: dict[str, int] = {}
    ap_switches: dict[str, bool | None] = {}
    for ap_index, ap in _instances(results, "Device.WiFi.AccessPoint."):
        ref = ap.params.get("SSIDReference", "").rstrip(".")
        if ref:
            clients[ref] = _int(ap.params.get("AssociatedDeviceNumberOfEntries"))
            access_points[ref] = ap_index
            ap_switches[ref] = _bool(ap.params.get("Enable"))
    out = []
    for index, res in _instances(results, "Device.WiFi.SSID."):
        radio = radios.get(res.params.get("LowerLayers", "").rstrip("."), {})
        out.append(
            WifiNetwork(
                index=index,
                name=res.params.get("Name") or None,
                ssid=res.params.get("SSID") or None,
                enabled=_bool(res.params.get("Enable")),
                status=res.params.get("Status") or None,
                band=radio.get("OperatingFrequencyBand") or None,
                channel=_int(radio.get("Channel")),
                bandwidth=radio.get("CurrentOperatingChannelBandwidth") or None,
                standards=radio.get("OperatingStandards") or None,
                clients=clients.get(f"Device.WiFi.SSID.{index}"),
                access_point=access_points.get(f"Device.WiFi.SSID.{index}"),
                access_point_enabled=ap_switches.get(f"Device.WiFi.SSID.{index}"),
                radio_enabled=_bool(radio.get("Enable")),
            )
        )
    return out


@dataclass(frozen=True)
class AccessPointSecurity:
    """One Wi-Fi access point's switch and security mode (never its passphrase)."""

    index: int
    ssid_ref: str | None
    enabled: bool | None
    mode: str | None  # e.g. WPA2-Personal, WPA3-Personal, None (= open)
    wps: bool | None


def access_point_security(hub: Getter) -> list[AccessPointSecurity]:
    results = _get_optional(
        hub,
        "Device.WiFi.AccessPoint.*.Enable",
        "Device.WiFi.AccessPoint.*.SSIDReference",
        "Device.WiFi.AccessPoint.*.Security.ModeEnabled",
        "Device.WiFi.AccessPoint.*.WPS.Enable",
    )
    flat = {k: v for res in results for k, v in res.full().items()}
    rows: dict[int, dict[str, str]] = {}
    for key, value in flat.items():
        m = re.match(r"^Device\.WiFi\.AccessPoint\.(\d+)\.(.+)$", key)
        if m:
            rows.setdefault(int(m.group(1)), {})[m.group(2)] = value
    return [
        AccessPointSecurity(
            index=i,
            ssid_ref=(r.get("SSIDReference") or "").rstrip(".") or None,
            enabled=_bool(r.get("Enable")),
            mode=r.get("Security.ModeEnabled") or None,
            wps=_bool(r.get("WPS.Enable")),
        )
        for i, r in sorted(rows.items())
    ]


def ssid_switches(hub: Getter) -> dict[str, dict[str, str]]:
    """``{"Device.WiFi.SSID.1": {"Enable": ..., "LowerLayers": ..., "SSID": ...}, ...}``"""
    results = _get_optional(
        hub, "Device.WiFi.SSID.*.Enable", "Device.WiFi.SSID.*.LowerLayers", "Device.WiFi.SSID.*.SSID"
    )
    out: dict[str, dict[str, str]] = {}
    for res in results:  # the hub may give one result per parameter asked for
        out.setdefault(res.path.rstrip("."), {}).update(res.params)
    return out


def radios_enabled(hub: Getter) -> dict[str, bool | None]:
    """``{"Device.WiFi.Radio.1": True, ...}``"""
    return {
        res.path.rstrip("."): _bool(res.params.get("Enable"))
        for res in _get_optional(hub, "Device.WiFi.Radio.*.Enable")
    }


# -- NAT-PMP / PCP pinholes -------------------------------------------------------------


@dataclass(frozen=True)
class Pinhole:
    """A firewall rule a LAN device opened itself (NAT-PMP or PCP), which Hub Manager doesn't show.

    The hub keeps these in the firewall chain whose Creator is
    ``PortMapping``, not in ``Device.NAT.PortMapping``.
    """

    chain: int
    index: int
    description: str | None
    protocol: str | None  # TCP / UDP / the IANA number as given
    dest_ip: str | None
    dest_port: int | None
    enabled: bool | None
    expires: str | None  # ISO 8601; 9999-... means never
    dest_port_end: int | None = None  # last port of a range

    @property
    def ports(self) -> str:
        """``5000``, ``5000-5010`` or ``any``."""
        if self.dest_port is None or self.dest_port < 0:
            return "any"
        end = self.dest_port_end
        return f"{self.dest_port}-{end}" if end and end > self.dest_port else str(self.dest_port)

    @property
    def kind(self) -> str:
        text = (self.description or "").upper()
        return "NAT-PMP" if text.startswith("NAT-PMP") else "PCP" if text.startswith("PCP") else "other"

    def expired(self, now: str) -> bool:
        """True if the lease ran out before ``now`` (ISO 8601 with Z or an offset; taken as UTC
        if it has none). The hub may still list it."""
        if not self.expires or self.expires.startswith(("9999", "0001")):
            return False
        try:
            return _when(self.expires) < _when(now)
        except ValueError:
            return False


def _when(text: str) -> datetime:
    """ISO 8601 with Z or an offset (the hub's clock uses local time, +01:00 in summer)."""
    stamp = datetime.fromisoformat(text.replace("Z", "+00:00"))
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=UTC)


_PROTOCOLS = {
    "-1": "any", "255": "any", "1": "ICMP", "2": "IGMP", "6": "TCP", "17": "UDP", "41": "IPv6",
    "47": "GRE", "50": "ESP", "58": "ICMPv6",
}  # fmt: skip


def _get_optional(hub: Getter, *paths: str) -> list[ObjectResult]:
    """A Get that returns nothing (instead of raising) if this hub doesn't have the path."""
    try:
        return hub.get(*paths)
    except UspError as exc:
        if exc.code == 7026:  # Invalid path
            return []
        raise


def pinhole_chains(hub: Getter) -> list[int]:
    """The firewall chains pinholes are kept in (Creator ``PortMapping``).

    The hub keeps such a chain when it is empty. So an empty list here means the firewall
    can't be seen right now, which is not the same as "no pinholes".
    """
    return [
        int(m.group(1))
        for res in _get_optional(hub, "Device.Firewall.Chain.*.Creator")
        if res.params.get("Creator") == "PortMapping"
        and (m := re.match(r"^Device\.Firewall\.Chain\.(\d+)\.$", res.path))
    ]


def pinholes(hub: Getter, chains: Iterable[int] | None = None) -> list[Pinhole]:
    """The pinholes in ``chains`` (default: every chain :func:`pinhole_chains` finds)."""
    out: list[Pinhole] = []
    for chain in pinhole_chains(hub) if chains is None else chains:
        table = f"Device.Firewall.Chain.{chain}.Rule."
        for index, res in _instances(_get_optional(hub, table), table):
            p = res.params
            out.append(
                Pinhole(
                    chain=chain,
                    index=index,
                    description=p.get("Description") or None,
                    protocol=_PROTOCOLS.get(p.get("Protocol", ""), p.get("Protocol") or None),
                    dest_ip=p.get("DestIP") or None,
                    dest_port=_int(p.get("DestPort")),
                    enabled=_bool(p.get("Enable")),
                    expires=p.get("ExpiryDate") or None,
                    dest_port_end=_int(p.get("DestPortRangeMax")),
                )
            )
    return out


@dataclass(frozen=True)
class FirewallRule:
    chain: int
    index: int
    creator: str | None  # who made the chain: Defaults (the hub), PortMapping (pinholes), or someone else
    description: str | None
    enabled: bool | None
    target: str | None  # Accept, Drop, Reject, ...
    ip_version: str  # any, IPv4 or IPv6
    protocol: str | None
    source: str  # where from: an interface and/or address, or "any"
    dest: str
    ports: str  # destination ports
    source_ports: str = "any"


#: Chain creators whose rules are expected: the hub's own, and pinholes (which have their own check).
FIREWALL_CREATORS = ("Defaults", "PortMapping")


def firewall_rules(hub: Getter) -> list[FirewallRule]:
    """Every rule of the hub's firewall, in the order the hub applies them within each chain.

    A rule can say "all but" for a field (TR-181's ``...Exclude`` flags): that field then reads
    ``not 192.168.1.5``, ``not TCP``, ``not 80``.
    """
    results = _get_optional(hub, "Device.Firewall.Chain.")
    names = {f"Device.IP.Interface.{i.index}": i.name for i in ip_interfaces(hub)}

    def but(p: dict[str, str], field: str) -> str:
        return "not " if _bool(p.get(f"{field}Exclude")) else ""

    def end(p: dict[str, str], side: str) -> str:
        iface = p.get(f"{side}Interface", "").rstrip(".")
        parts = [but(p, f"{side}Interface") + (names.get(iface) or iface)] if iface else []
        if p.get(f"{side}IP"):
            mask = f"/{p[f'{side}Mask']}" if p.get(f"{side}Mask") else ""
            parts.append(but(p, f"{side}IP") + p[f"{side}IP"] + mask)
        return " ".join(parts) or "any"

    def span(p: dict[str, str], side: str) -> str:
        first, last = _int(p.get(f"{side}Port")), _int(p.get(f"{side}PortRangeMax"))
        if first is None or first < 0:
            return "any"
        return but(p, f"{side}Port") + (f"{first}-{last}" if last and first and last > first else str(first))

    out: list[tuple[int, FirewallRule]] = []
    for chain, res in _instances(results, "Device.Firewall.Chain."):
        for index, rule in _instances(results, f"{res.path}Rule."):
            p = rule.params
            protocol = _PROTOCOLS.get(p.get("Protocol", ""), p.get("Protocol") or None)
            if protocol not in (None, "any"):
                protocol = but(p, "Protocol") + protocol
            out.append(
                (
                    _int(p.get("Order")) or 0,
                    FirewallRule(
                        chain=chain,
                        index=index,
                        creator=res.params.get("Creator") or None,
                        description=p.get("Description") or None,
                        enabled=_bool(p.get("Enable")),
                        target=p.get("Target") or None,
                        ip_version={"4": "IPv4", "6": "IPv6"}.get(p.get("IPVersion", ""), "any"),
                        protocol=protocol,
                        source=end(p, "Source"),
                        dest=end(p, "Dest"),
                        ports=span(p, "Dest"),
                        source_ports=span(p, "Source"),
                    ),
                )
            )
    out.sort(key=lambda row: (row[1].chain, row[0], row[1].index))
    return [rule for _, rule in out]


# -- broadband ----------------------------------------------------------------------------


@dataclass(frozen=True)
class LanPort:
    name: str  # eth1 .. eth4 are the sockets on the back; eth0 is the broadband side
    mbps: int | None  # 0: nothing plugged in


def _mbps(value: str | None) -> int | None:
    """A port's speed. Below zero is no speed at all: the port didn't say."""
    speed = _int(value)
    return None if speed is None or speed < 0 else speed


@dataclass(frozen=True)
class Wan:
    status: str | None  # of the IP interface called "wan"
    ipv4: list[str]
    ipv6_prefixes: list[str]
    connection: str | None  # PPP: Connected, Disconnected, Connecting...
    connected_seconds: int | None
    last_error: str | None  # why the last connection attempt failed, if one did
    dns_servers: list[str]
    mtu: int | None
    ports: list[LanPort]


def wan(hub: Getter) -> Wan:
    """The broadband connection, and the speed of each network port. Never reads the PPP login."""
    index, status, ipv4 = None, None, []
    for iface in ip_interfaces(hub):
        if (iface.name or "").lower() == "wan":
            index, status, ipv4 = iface.index, iface.status, iface.ipv4_addresses
    base = f"Device.IP.Interface.{index}.IPv6Prefix."
    prefixes = [
        res.params["Prefix"]
        for _, res in (_instances(_get_optional(hub, base), base) if index is not None else [])
        if res.params.get("Prefix")
    ]
    fields = (
        "ConnectionStatus", "LastChange", "LastConnectionError", "CurrentMRUSize", "IPCP.DNSServers",
    )  # fmt: skip
    ppp: dict[str, str] = {}
    for name in fields:  # one at a time: a hub without one of them still shows the rest
        path = f"Device.PPP.Interface.1.{name}"
        for res in _get_optional(hub, path):
            ppp |= {k.removeprefix("Device.PPP.Interface.1."): v for k, v in res.full().items()}
    ports = [
        LanPort(res.params.get("Name") or f"port {i}", _mbps(res.params.get("CurrentBitRate")))
        for i, res in _instances(
            _get_optional(hub, "Device.Ethernet.Interface."), "Device.Ethernet.Interface."
        )
    ]
    error = ppp.get("LastConnectionError")
    return Wan(
        status=status,
        ipv4=list(ipv4),
        ipv6_prefixes=prefixes,
        connection=ppp.get("ConnectionStatus") or None,
        connected_seconds=_int(ppp.get("LastChange")),
        last_error=error if error and error not in ("ERROR_NONE", "NONE") else None,
        dns_servers=[d for d in re.split(r"[,\s]+", ppp.get("IPCP.DNSServers", "")) if d],
        mtu=_int(ppp.get("CurrentMRUSize")),
        ports=sorted(ports, key=lambda p: p.name),
    )


def hub_time(hub: Getter) -> str | None:
    """The hub's clock (ISO 8601), to judge pinhole expiry by the hub's own time."""
    for res in _get_optional(hub, "Device.Time.CurrentLocalTime"):
        return res.params.get("CurrentLocalTime") or None
    return None


def now(hub: Getter) -> str:
    """The time to judge pinhole leases by (ISO 8601): the hub's clock, or this computer's
    if the hub doesn't give one. Without either, a lease that ran out would count as live.
    """
    return hub_time(hub) or datetime.now(UTC).isoformat()


def upnp_enabled(hub: Getter) -> bool | None:
    for res in hub.get("Device.UPnP.Device.Enable"):
        return _bool(res.params.get("Enable"))
    return None


def wan_interface(hub: Getter) -> str | None:
    """Path of the IP interface called ``wan`` (port forwards are bound to it)."""
    for iface in ip_interfaces(hub):
        if (iface.name or "").lower() == "wan":
            return f"Device.IP.Interface.{iface.index}"
    return None


# -- DHCP ---------------------------------------------------------------------------

DHCP_POOL = "Device.DHCPv4.Server.Pool.1."


@dataclass(frozen=True)
class Reservation:
    index: int
    mac: str | None
    ip: str | None
    enabled: bool | None


@dataclass(frozen=True)
class DhcpPool:
    enabled: bool | None
    min_address: str | None
    max_address: str | None
    subnet_mask: str | None
    router: str | None
    dns_servers: str | None
    lease_seconds: int | None
    reservations: list[Reservation] = field(default_factory=list)


def dhcp_pool(hub: Getter) -> DhcpPool:
    results = hub.get(f"{DHCP_POOL}StaticAddress.", *(DHCP_POOL + p for p in _POOL_PARAMS))
    params = {k: v for res in results if res.path == DHCP_POOL for k, v in res.params.items()}
    return DhcpPool(
        enabled=_bool(params.get("Enable")),
        min_address=params.get("MinAddress") or None,
        max_address=params.get("MaxAddress") or None,
        subnet_mask=params.get("SubnetMask") or None,
        router=params.get("IPRouters") or None,
        dns_servers=params.get("DNSServers") or None,
        lease_seconds=_int(params.get("LeaseTime")),
        reservations=[
            Reservation(
                index=i,
                mac=(res.params.get("Chaddr") or "").lower() or None,
                ip=res.params.get("Yiaddr") or None,
                enabled=_bool(res.params.get("Enable")),
            )
            for i, res in _instances(results, f"{DHCP_POOL}StaticAddress.")
        ],
    )


_POOL_PARAMS = ("Enable", "MinAddress", "MaxAddress", "SubnetMask", "IPRouters", "DNSServers", "LeaseTime")


# -- event log ------------------------------------------------------------------------

EVENT_LOG_FETCH = "Device.X_BT-COM_EventLog.Fetch()"
SEVERITIES = ("Emergency", "Alert", "Critical", "Error", "Warning", "Notice", "Info", "Debug")


@dataclass(frozen=True)
class LogEntry:
    time: str | None
    severity: str | None
    type: str | None
    message: str | None


def event_log(
    hub: Operator,
    *,
    severity: str = "Debug",
    type_: str = "",
    limit: int = 50,
    offset: int = 0,
    newest_first: bool = True,
) -> list[LogEntry]:
    """The hub's event log (Hub Manager > Technical log). ``severity`` is the least severe level shown."""
    out = hub.operate(
        EVENT_LOG_FETCH,
        {
            "Severity": severity,
            "Type": type_,
            "Limit": str(limit),
            "Offset": str(offset),
            "Order": "Descending" if newest_first else "Ascending",
        },
    )
    rows: dict[int, dict[str, str]] = {}
    for key, value in out.items():
        m = re.match(r"^Log\.(\d+)\.(\w+)$", key)
        if m:
            rows.setdefault(int(m.group(1)), {})[m.group(2)] = value
    entries = [
        LogEntry(r.get("Timestamp"), r.get("Severity"), r.get("Type"), r.get("Message"))
        for _, r in sorted(rows.items())
    ]
    entries.sort(key=lambda e: e.time or "", reverse=newest_first)  # the hub's own order isn't reliable
    return entries


EVENT_TYPES = ("Network", "WAN", "DSL", "WiFi", "LAN")  # what the hub lists


def event_types(hub: Getter) -> tuple[str, ...]:
    """The kinds of log entry this hub has, spelled its way: ``Fetch()`` matches the type
    letter for letter and answers a kind it doesn't know with an empty log."""
    try:
        results = hub.get("Device.X_BT-COM_EventLog.SupportedEventTypes")
    except UspError:
        return EVENT_TYPES
    listed = [
        kind.strip() for res in results for kind in res.params.get("SupportedEventTypes", "").split(",")
    ]
    return tuple(kind for kind in listed if kind) or EVENT_TYPES


# -- ping (Hub Manager > Advanced > Ping) ---------------------------------------------

IPPING = "Device.IP.Diagnostics.IPPing()"
# A host name, IPv4 or IPv6 address: letters, digits, dots, hyphens and colons,
# never starting with '-' (the hub hands it to its own ping).
_PING_HOST = re.compile(r"^(?!-)[A-Za-z0-9.:-]{1,253}$")


@dataclass(frozen=True)
class PingResult:
    host: str
    status: str
    sent: int
    received: int
    min_ms: float | None
    avg_ms: float | None
    max_ms: float | None
    source_address: str | None  # the hub address the pings were sent from (if it says)

    @property
    def lost(self) -> int:
        return max(0, self.sent - self.received)

    @property
    def ok(self) -> bool:
        return self.status == "Complete" and self.received > 0


def _ms(out: dict[str, str], name: str) -> float | None:
    """Prefer the microsecond ``...Detailed`` value; fall back to whole milliseconds."""
    detailed = _int(out.get(name + "Detailed"))
    if detailed is not None:
        return round(detailed / 1000, 3)
    plain = _int(out.get(name))
    return float(plain) if plain is not None else None


def ping_host(host: str) -> str:
    """``host`` without the spaces around it. ValueError if it is not a name or address."""
    host = host.strip()
    if not _PING_HOST.match(host):
        raise ValueError(f"not a host name or address: {host!r}")
    return host


def ping(
    hub: CommandRunner,
    host: str,
    *,
    count: int = 4,
    size: int = 64,
    timeout_ms: int = 5000,
    ipv6: bool = False,
) -> PingResult:
    """Ping ``host`` from the hub itself (TR-181 ``IPPing()``, asynchronous)."""
    host = ping_host(host)
    if not 1 <= count <= 100:
        raise ValueError("count must be 1-100")
    if not 1 <= size <= 65535:
        raise ValueError("size must be 1-65535 bytes")
    if not 100 <= timeout_ms <= 60000:
        raise ValueError("timeout must be 100-60000 ms")
    out = hub.run_command(
        IPPING,
        {
            "Host": host,
            "ProtocolVersion": "IPv6" if ipv6 else "IPv4",
            "NumberOfRepetitions": str(count),
            "DataBlockSize": str(size),
            "Timeout": str(timeout_ms),
        },
        wait=count * timeout_ms / 1000 + 30,
    )
    received = _int(out.get("SuccessCount")) or 0
    failed = _int(out.get("FailureCount")) or 0
    return PingResult(
        host=host,
        status=out.get("Status") or "Unknown",
        sent=max(count, received + failed) if out.get("Status") == "Complete" else received + failed,
        received=received,
        min_ms=_ms(out, "MinimumResponseTime") if received else None,
        avg_ms=_ms(out, "AverageResponseTime") if received else None,
        max_ms=_ms(out, "MaximumResponseTime") if received else None,
        source_address=out.get("IPAddressUsed") or None,
    )
