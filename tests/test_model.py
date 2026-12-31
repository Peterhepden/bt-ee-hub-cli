from __future__ import annotations

import json
import re
from typing import Any

import pytest
from typer.testing import CliRunner, Result

from hubctl import changes, cli, model
from hubctl.errors import HubctlError, InvalidChange
from hubctl.usp import Instance, ObjectResult
from tests.clock import Clock
from tests.direct import DirectHub
from tests.fake_hub import FakeAgent


class StubHub:
    def __init__(self, flat: dict[str, str]) -> None:
        self.flat = flat
        self.calls: list[tuple[str, ...]] = []

    def get(self, *paths: str) -> list[ObjectResult]:
        self.calls.append(paths)
        grouped: dict[str, dict[str, str]] = {}
        for key, value in self.flat.items():
            if key.startswith(paths):
                obj, _, name = key.rpartition(".")
                grouped.setdefault(obj + ".", {})[name] = value
        return [ObjectResult(p, v) for p, v in grouped.items()]


def test_device_info() -> None:
    hub = StubHub(
        {
            "Device.DeviceInfo.ModelName": "Smart Hub TEST",
            "Device.DeviceInfo.SoftwareVersion": "r5",
            "Device.DeviceInfo.UpTime": "3600",
        }
    )
    info = model.device_info(hub)
    assert info.model == "Smart Hub TEST"
    assert info.uptime_seconds == 3600
    assert info.serial_number is None


def test_hosts_are_sorted_and_sub_objects_ignored() -> None:
    hub = StubHub(
        {
            "Device.Hosts.Host.10.HostName": "tv",
            "Device.Hosts.Host.10.Active": "false",
            "Device.Hosts.Host.2.HostName": "pc",
            "Device.Hosts.Host.2.Active": "true",
            "Device.Hosts.Host.2.IPv4Address.1.IPAddress": "192.168.1.5",
        }
    )
    found = model.hosts(hub)
    assert [(h.index, h.name, h.active) for h in found] == [(2, "pc", True), (10, "tv", False)]


def test_port_mappings_parse_numbers() -> None:
    hub = StubHub(
        {
            "Device.NAT.PortMapping.1.Enable": "1",
            "Device.NAT.PortMapping.1.ExternalPort": "32400",
            "Device.NAT.PortMapping.1.ExternalPortEndRange": "",
            "Device.NAT.PortMapping.1.InternalClient": "192.168.1.10",
            "Device.NAT.PortMapping.1.Protocol": "TCP",
        }
    )
    [rule] = model.port_mappings(hub)
    assert rule.enabled is True
    assert rule.external_port == 32400
    assert rule.external_port_end is None
    assert rule.internal_client == "192.168.1.10"


def test_ip_interfaces_collect_addresses() -> None:
    hub = StubHub(
        {
            "Device.IP.Interface.3.Name": "wan",
            "Device.IP.Interface.3.Status": "Up",
            "Device.IP.Interface.3.IPv4Address.1.IPAddress": "203.0.113.7",
            "Device.IP.Interface.3.IPv4Address.2.IPAddress": "",
        }
    )
    [wan] = model.ip_interfaces(hub)
    assert wan.name == "wan"
    assert wan.ipv4_addresses == ["203.0.113.7"]


def test_bad_numbers_become_none() -> None:
    hub = StubHub({"Device.DeviceInfo.UpTime": "soon"})
    assert model.device_info(hub).uptime_seconds is None


def test_port_mapping_names() -> None:
    def rule(description: str | None) -> model.PortMapping:
        return model.PortMapping(1, True, None, description, None, None, None, None, None, None, None)

    assert rule("UserInterface|1700000000000|plex").name == "plex"
    assert rule("UserInterface|1700000000000|web|admin").name == "web|admin"  # all after the second bar
    assert changes.row_text({"Description": "UserInterface|1700000000000|web|admin"}).startswith("web|admin:")
    assert rule("port_map_UDP_41641").name == "port_map_UDP_41641"
    assert rule(None).name is None


class LazyAccessPoints:
    """Mimics the hub's quirk: an AccessPoint listing that comes back empty, then works."""

    def __init__(self) -> None:
        self.listings = 0

    def get(self, *paths: str) -> list[ObjectResult]:
        if paths == ("Device.WiFi.SSID.",):
            return [
                ObjectResult("Device.WiFi.SSID.1.", {"SSID": "net", "LowerLayers": "Device.WiFi.Radio.1"})
            ]
        if paths == ("Device.WiFi.Radio.",):
            return [ObjectResult("Device.WiFi.Radio.1.", {"OperatingFrequencyBand": "5GHz"})]
        return [
            ObjectResult("Device.WiFi.AccessPoint.1.", {"SSIDReference": "Device.WiFi.SSID.1", "Enable": "1"})
        ]

    def get_instances(self, *paths: str, first_level_only: bool = False) -> list[Instance]:
        self.listings += 1
        return [] if self.listings == 1 else [Instance("Device.WiFi.AccessPoint.1.")]


def test_wifi_retries_the_empty_first_access_point_read(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("hubctl.model.time", Clock())
    hub = LazyAccessPoints()
    [net] = model.wifi_networks(hub)
    assert net.access_point == 1
    assert net.band == "5GHz"
    assert hub.listings == 2


def test_a_network_is_on_air_only_with_all_three_switches_on() -> None:
    assert model.is_broadcasting(True, True, True) is True
    assert model.is_broadcasting(True, False, True) is False
    assert model.is_broadcasting(True, True, False) is False
    assert model.is_broadcasting(True, None, True) is None  # the hub didn't say, so it isn't known to be on


def test_a_port_that_gives_a_negative_speed_has_none() -> None:
    port = "Device.Ethernet.Interface.1."
    hub = StubHub({port + "Name": "eth1", port + "CurrentBitRate": "-1"})
    assert model.wan(hub).ports == [model.LanPort("eth1", None)]


def test_a_firewall_rule_says_all_but_and_gives_its_source_port() -> None:
    made_up = {
        "SourceIP": "192.168.1.5", "SourceIPExclude": "1", "SourcePort": "68", "Protocol": "6",
        "ProtocolExclude": "true", "DestIP": "192.168.1.9", "DestPort": "80", "DestPortExclude": "1",
    }  # fmt: skip
    hub = StubHub({f"Device.Firewall.Chain.1.Rule.1.{name}": value for name, value in made_up.items()})
    hub.flat["Device.Firewall.Chain.1.Creator"] = "Defaults"
    [rule] = model.firewall_rules(hub)
    assert (rule.source, rule.dest) == ("not 192.168.1.5", "192.168.1.9")
    assert (rule.protocol, rule.ports, rule.source_ports) == ("not TCP", "not 80", "68")


def test_a_upnp_rule_stored_as_tcp_but_named_udp_holds_its_port_for_both(lone_agent: FakeAgent) -> None:
    rule, plex = "Device.NAT.PortMapping.4.", "Device.NAT.PortMapping.1."
    lone_agent.data[rule + "Protocol"] = "TCP"  # its name stays port_map_UDP_41641
    hub = DirectHub(lone_agent)
    with pytest.raises(InvalidChange, match=r"clashes with rule #4 .*UDP going by its name"):
        changes.plan_portmap_add(hub, name="vpn", protocol="UDP", external=41641, to="192.168.1.20")
    assert model.port_mappings(hub)[1].protocol == "TCP"  # shown as the hub gives it
    # The other way round: it can't be switched on while another rule has the port for UDP.
    lone_agent.data.update({rule + "Enable": "0", plex + "Protocol": "UDP", plex + "ExternalPort": "41641"})
    with pytest.raises(InvalidChange, match="UDP 41641 clashes with rule #1"):
        changes.plan_portmap_enable(hub, [4], True)


# -- through the command line ---------------------------------------------------------

runner = CliRunner()


def _run(*args: str) -> Result:
    return runner.invoke(cli.app, list(args))


def _json(*args: str) -> Any:
    result = _run("--json", *args)
    assert result.exit_code == 0, result.output
    return json.loads(result.stdout)


def _said(result: Result) -> str:
    """All it printed, on one line: a note is wrapped wherever the window ends."""
    return " ".join(result.output.split())


def test_wifi_shows_a_network_as_on_only_if_it_is_on_air(quick: FakeAgent) -> None:
    assert [net["broadcasting"] for net in _json("wifi")] == [True, False]
    quick.data["Device.WiFi.AccessPoint.1.Enable"] = "0"
    main = _json("wifi")[0]
    assert (main["enabled"], main["access_point_enabled"], main["broadcasting"]) == (True, False, False)
    result = _run("wifi")
    assert "no" in next(line for line in result.stdout.splitlines() if "main_2G" in line).split()
    assert "Half on, so not broadcasting: 1 (" in _said(result)
    assert "`hubctl wifi enable 1` switches both on" in _said(result)
    # the other way round is a network that is off: nothing to explain, and no advice to switch it on
    quick.data.update({"Device.WiFi.AccessPoint.1.Enable": "1", "Device.WiFi.SSID.1.Enable": "0"})
    off = _run("wifi")
    assert "no" in next(line for line in off.stdout.splitlines() if "main_2G" in line).split()
    assert "Half on" not in _said(off)
    assert "wifi enable" not in _said(off)
    quick.data["Device.WiFi.SSID.1.Enable"] = "1"
    quick.data.update({"Device.WiFi.AccessPoint.1.Enable": "1", "Device.WiFi.Radio.1.Enable": "0"})
    assert _json("wifi")[0]["broadcasting"] is False
    assert "the radio is off, so not broadcasting: 1." in _said(_run("wifi"))


def test_pinholes_that_cannot_be_seen_are_not_called_none(quick: FakeAgent) -> None:
    quick.data = {k: v for k, v in quick.data.items() if ".Firewall." not in k}  # the hub isn't listing it
    for args in (["pinholes"], ["--json", "pinholes"]):
        result = _run(*args)
        assert isinstance(result.exception, HubctlError)
        assert "try again in a minute" in str(result.exception)
        assert result.stdout == ""
    assert "so pinholes can't be seen." in _said(_run("portmap", "list"))
    assert "pinholes can't be seen just now" in _run("upnp").stdout
    assert _json("upnp")["pinholes"] is None
    assert "The hub lists no firewall rules" in _run("firewall", "--extra").stdout


def test_without_a_hub_clock_leases_are_judged_by_this_computers(quick: FakeAgent) -> None:
    del quick.data["Device.Time.CurrentLocalTime"]
    lease = "Device.Firewall.Chain.2.Rule.{}.ExpiryDate"
    quick.data.update({lease.format(1): "2000-01-01T00:00:00Z", lease.format(2): "2999-01-01T00:00:00Z"})
    assert [hole["expired"] for hole in _json("pinholes")] == [True, False]
    assert "1 live NAT-PMP/PCP pinhole." in _run("upnp").stdout


def test_the_firewall_table_shows_a_source_port(quick: FakeAgent) -> None:
    quick.data["Device.Firewall.Chain.2.Rule.1.SourcePort"] = "68"
    assert "any port 68" in _run("firewall").stdout


def test_a_dash_under_on_is_explained(quick: FakeAgent) -> None:
    assert "- under On" not in _said(_run("wifi"))
    del quick.data["Device.WiFi.Radio.1.Enable"]  # the hub doesn't say whether this radio is on
    result = _run("wifi")
    assert "-" in next(line for line in result.stdout.splitlines() if "main_2G" in line).split()
    assert "- under On: the hub didn't say" in _said(result)


def test_the_note_about_unlisted_access_points_names_the_dash_only_if_there_is_one(quick: FakeAgent) -> None:
    quick.data = {k: v for k, v in quick.data.items() if ".WiFi.AccessPoint." not in k}
    shown = _said(_run("wifi"))
    assert "isn't listing its access points just now, so client counts are unknown, and so is" in shown
    assert "a network marked - is on." in shown
    # With every radio off each network is off for certain: no dash, so nothing to say about one.
    quick.data.update({k: "0" for k in quick.data if re.fullmatch(r"Device\.WiFi\.Radio\.\d+\.Enable", k)})
    off = _run("wifi")
    assert "-" not in next(line for line in off.stdout.splitlines() if "main_2G" in line).split()[:5]
    assert "so client counts are unknown." in _said(off)
    assert "marked -" not in _said(off)
