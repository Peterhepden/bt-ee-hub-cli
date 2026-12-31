"""Restoring from snapshots, against a fake hub without a broker."""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner, Result

from hubctl import cli, restore, snapshot
from hubctl.changes import Change
from hubctl.errors import InvalidChange, RequestTimeout
from tests.direct import DirectHub
from tests.fake_hub import FakeAgent

ROW = "Device.NAT.PortMapping.1."
RESERVED = "Device.DHCPv4.Server.Pool.1.StaticAddress."
runner = CliRunner()


@pytest.fixture
def hub(lone_agent: FakeAgent) -> DirectHub:
    return DirectHub(lone_agent)


def _what(plan: list[Change]) -> list[str]:
    return [f"{c.kind} {c.path}" for c in plan]


def test_a_partial_snapshot_says_nothing_about_the_rest(hub: DirectHub) -> None:
    wifi = snapshot.take(hub, "h", root="Device.WiFi.")
    assert restore.covered(wifi) == ["wifi"]
    with pytest.raises(InvalidChange, match="doesn't have portmap, dhcp, upnp"):
        restore.plan_restore(hub, wifi)
    assert restore.plan_restore(hub, wifi, ["wifi"]) == []
    old = dataclasses.replace(wifi, root=None)  # written before snapshots said what they cover
    assert restore.covered(old) == []


def test_an_old_dump_of_one_forward_does_not_speak_for_the_rest(hub: DirectHub) -> None:
    one = snapshot.take(hub, "h", root=ROW)
    assert restore.covered(dataclasses.replace(one, root=None)) == []


def test_a_whole_snapshot_covers_everything_even_without_forwards(
    hub: DirectHub, lone_agent: FakeAgent
) -> None:
    lone_agent.data = {k: v for k, v in lone_agent.data.items() if ".PortMapping." not in k}
    whole = snapshot.take(hub, "h")
    assert restore.covered(whole) == list(restore.SECTIONS)
    assert restore.covered(dataclasses.replace(whole, root=None)) == list(restore.SECTIONS)


def test_restoring_is_checked_like_adding(hub: DirectHub, lone_agent: FakeAgent) -> None:
    lone_agent.data.update({ROW + "InternalPort": "3389"})
    then = snapshot.take(hub, "h")
    lone_agent.data[ROW + "Enable"] = "0"
    with pytest.raises(InvalidChange, match=r"can't put back Plex.*Remote Desktop"):
        restore.plan_restore(hub, then, ["portmap"])
    assert _what(restore.plan_restore(hub, then, ["portmap"], allow_risky=True)) == [f"set {ROW}"]
    hub.delete(ROW)
    with pytest.raises(InvalidChange, match="Remote Desktop"):
        restore.plan_restore(hub, then, ["portmap"])
    with pytest.raises(InvalidChange, match="deny_hosts"):
        restore.plan_restore(hub, then, ["portmap"], allow_risky=True, deny_hosts={"192.168.1.10"})


def test_a_forward_limited_to_one_address_is_not_the_same_as_an_open_one(
    hub: DirectHub, lone_agent: FakeAgent
) -> None:
    lone_agent.data[ROW + "RemoteHost"] = "198.51.100.5"
    then = snapshot.take(hub, "h")
    lone_agent.data[ROW + "RemoteHost"] = ""  # now anyone can use it
    plan = restore.plan_restore(hub, then, ["portmap"])
    assert _what(plan) == [f"delete {ROW}", "add Device.NAT.PortMapping."]
    assert plan[1].params["RemoteHost"] == "198.51.100.5"


def test_nothing_changed_means_nothing_to_do(hub: DirectHub) -> None:
    assert restore.plan_restore(hub, snapshot.take(hub, "h")) == []


def _alike(number: int, name: str, **more: str) -> dict[str, str]:
    """A forward of TCP 6881 as row ``number``: two of these differ in their name only."""
    row = {
        "Enable": "1", "Description": name, "Origin": "Controller", "Protocol": "TCP", "ExternalPort": "6881",
        "ExternalPortEndRange": "0", "InternalPort": "6881", "InternalClient": "192.168.1.10", **more,
    }  # fmt: skip
    return {f"Device.NAT.PortMapping.{number}.{k}": v for k, v in row.items()}


def test_forwards_that_are_alike_are_counted(hub: DirectHub, lone_agent: FakeAgent) -> None:
    lone_agent.data.update(_alike(5, "one") | _alike(6, "two"))
    then = snapshot.take(hub, "h")
    assert restore.plan_restore(hub, then, ["portmap"]) == []
    lone_agent.data.update(_alike(7, "three"))  # one more than the snapshot had
    assert _what(restore.plan_restore(hub, then, ["portmap"])) == ["delete Device.NAT.PortMapping.7."]
    hub.delete("Device.NAT.PortMapping.6.", "Device.NAT.PortMapping.7.")  # and now one fewer
    assert _what(restore.plan_restore(hub, then, ["portmap"])) == ["add Device.NAT.PortMapping."]


def test_two_alike_are_not_switched_round_when_the_other_one_is_off(
    hub: DirectHub, lone_agent: FakeAgent
) -> None:
    lone_agent.data.update(_alike(5, "one", Enable="0") | _alike(6, "two"))
    then = snapshot.take(hub, "h")
    lone_agent.data.update(_alike(5, "one") | _alike(6, "two", Enable="0"))
    assert restore.plan_restore(hub, then, ["portmap"]) == []


def test_a_upnp_rule_does_not_stand_for_the_forward_it_is_like(hub: DirectHub, lone_agent: FakeAgent) -> None:
    lone_agent.data.update(_alike(5, "port_map_TCP_6881", Origin="UPnP") | _alike(6, "mine"))
    then = snapshot.take(hub, "h")
    hub.delete("Device.NAT.PortMapping.6.")
    assert _what(restore.plan_restore(hub, then, ["portmap"])) == ["add Device.NAT.PortMapping."]
    hub.delete("Device.NAT.PortMapping.5.")
    lone_agent.data.update(_alike(8, "mine"))  # put back, the UPnP rule gone: it is not added once more
    assert restore.plan_restore(hub, then, ["portmap"]) == []


def test_a_upnp_rule_made_since_goes_and_not_the_forward_it_is_like(
    hub: DirectHub, lone_agent: FakeAgent
) -> None:
    lone_agent.data.update(_alike(6, "mine"))
    then = snapshot.take(hub, "h")
    lone_agent.data.update(_alike(5, "port_map_TCP_6881", Origin="UPnP"))
    assert _what(restore.plan_restore(hub, then, ["portmap"])) == ["delete Device.NAT.PortMapping.5."]


def test_a_row_number_too_long_to_be_one_is_ignored(hub: DirectHub) -> None:
    then = snapshot.take(hub, "h")
    then.params[f"Device.NAT.PortMapping.{'9' * 5000}.Enable"] = "1"
    assert restore.plan_restore(hub, then) == []


@pytest.mark.parametrize(
    ("field", "value", "why"),
    [
        ("ExternalPort", "22_000", "plain digits"),
        ("Description", "UserInterface|1|x\x1b[2J", "control characters"),
        ("Description", "UserInterface|1|", "the name must be non-empty"),
        ("Protocol", "TCP,UDP", "TCP or UDP"),
        ("RemoteHost", "example.org", "not an IPv4 address"),
        ("AllInterfaces", "maybe", "true or false"),
        ("Enable", "", "true or false"),
        ("InternalPort", "0", "plain digits"),
        ("InternalClient", snapshot.REDACTED, "is <redacted>"),
        ("InternalClient", "example.org", "not an IPv4 address"),
        ("InternalClient", "8.8.8.8", "not a LAN address"),
        ("InternalClient", "192.168.1.254", "the hub itself"),
        ("ExternalPortEndRange", "1", "is backwards"),
    ],
)
def test_a_forward_is_put_back_only_with_values_portmap_add_would_write(
    hub: DirectHub, field: str, value: str, why: str
) -> None:
    then = snapshot.take(hub, "h")
    # Off: it opens nothing, so the policy and the risky ports have no say. The rest is checked.
    then.params.update({ROW + "Enable": "0", ROW + field: value})
    hub.delete(ROW)
    with pytest.raises(InvalidChange, match=f"can't put back .*{why}"):
        restore.plan_restore(hub, then, ["portmap"])


@pytest.mark.parametrize(
    ("mac", "ip", "why"),
    [
        ("02:00:00:00:00:05", "192.168.1.254", "the hub itself"),
        ("ff:ff:ff:ff:ff:ff", "192.168.1.50", "not a MAC address of a device"),
        ("02:00:00:00:00:05", "203.0.113.5", "not a usable address"),
        ("02:00:00:00:00:05", snapshot.REDACTED, "not an IPv4 address"),
        ("02:00:00:00:00:05", "192.168.1.10", "02:00:00:00:00:01 has that address reserved"),
    ],
)
def test_a_reservation_is_put_back_only_if_dhcp_reserve_would_make_it(
    hub: DirectHub, mac: str, ip: str, why: str
) -> None:
    then = snapshot.take(hub, "h")
    then.params.update({RESERVED + "7.Chaddr": mac, RESERVED + "7.Yiaddr": ip})
    with pytest.raises(InvalidChange, match=f"can't put back the reservation .*{why}"):
        restore.plan_restore(hub, then, ["dhcp"])


def test_a_reservation_is_not_moved_to_an_address_dhcp_reserve_would_refuse(hub: DirectHub) -> None:
    then = snapshot.take(hub, "h")
    then.params[RESERVED + "1.Yiaddr"] = "192.168.1.254"
    with pytest.raises(InvalidChange, match=r"can't put back the reservation .*the hub itself"):
        restore.plan_restore(hub, then, ["dhcp"])


def test_a_reservation_is_known_again_however_its_mac_address_is_written(hub: DirectHub) -> None:
    then = snapshot.take(hub, "h")
    then.params[RESERVED + "1.Chaddr"] = "02-00-00-00-00-01"  # the hub gives it as 02:00:00:00:00:01
    assert restore.plan_restore(hub, then, ["dhcp"]) == []


def test_a_reservation_without_a_mac_address_is_left_alone(hub: DirectHub, lone_agent: FakeAgent) -> None:
    lone_agent.data.update({RESERVED + "2.Chaddr": "", RESERVED + "2.Yiaddr": "192.168.1.77"})
    assert restore.plan_restore(hub, snapshot.take(hub, "h"), ["dhcp"]) == []


def _without_access_points(agent: FakeAgent) -> dict[str, str]:
    """Hide the access points, as the hub does now and then. Returns them, to put back."""
    hidden = {k: v for k, v in agent.data.items() if ".AccessPoint." in k}
    agent.data = {k: v for k, v in agent.data.items() if k not in hidden}
    return hidden


def test_a_snapshot_with_half_of_the_wifi_switches_leaves_wifi_alone(
    hub: DirectHub, lone_agent: FakeAgent
) -> None:
    hidden = _without_access_points(lone_agent)
    then = snapshot.take(hub, "h")
    lone_agent.data.update(hidden)
    assert restore.covered(then) == ["portmap", "dhcp", "upnp"]
    with pytest.raises(InvalidChange, match="wasn't listing all of its Wi-Fi"):
        restore.plan_restore(hub, then, ["wifi"])


# -- through the command line ---------------------------------------------------------


def _run(*args: str) -> Result:
    return runner.invoke(cli.app, list(args))


def _dump(folder: Path, *args: str) -> str:
    saved = folder / "s.json"
    assert _run("dump", *args, "-o", str(saved)).exit_code == 0
    return str(saved)


def _said(result: Result) -> str:
    """All it printed, on one line: a note is wrapped wherever the window ends."""
    return " ".join(result.output.split())


def test_restore_says_why_it_leaves_wifi_alone(quick: FakeAgent, tmp_path: Path) -> None:
    hidden = _without_access_points(quick)
    saved = _dump(tmp_path)
    quick.data.update(hidden)
    result = _run("restore", saved)
    assert result.exit_code == 0, result.output
    assert "doesn't cover wifi: left alone (wifi: it was taken" in _said(result)


def test_a_snapshot_of_another_hub_is_refused(quick: FakeAgent, tmp_path: Path) -> None:
    saved = _dump(tmp_path, "--path", "Device.NAT.")  # a dump of one part says which hub it is of, too
    quick.data["Device.DeviceInfo.SerialNumber"] = "1111111111"
    refused = _run("restore", saved)
    assert isinstance(refused.exception, InvalidChange)
    assert "--other-hub" in str(refused.exception)
    allowed = _run("restore", saved, "--other-hub")
    assert allowed.exit_code == 0, allowed.output
    assert "Note: that snapshot is of a different hub" in _said(allowed)
    for result in (refused, allowed):
        assert "0000000000" not in result.output + str(result.exception)
        assert "1111111111" not in result.output + str(result.exception)
    del quick.data["Device.DeviceInfo.SerialNumber"]
    assert "isn't giving its serial number" in str(_run("restore", saved).exception)


def test_a_snapshot_that_does_not_say_which_hub_it_is_of_gets_a_note(
    quick: FakeAgent, tmp_path: Path
) -> None:
    saved = Path(_dump(tmp_path, "--path", "Device.NAT."))
    data = json.loads(saved.read_text(encoding="utf-8"))
    data.pop("serial", None)  # as files written before the serial number was kept
    saved.write_text(json.dumps(data), encoding="utf-8")
    result = _run("restore", str(saved))
    assert result.exit_code == 0, result.output
    assert "doesn't say which hub it is from" in _said(result)


@pytest.mark.parametrize("only", ["", " , "])
def test_only_with_nothing_in_it_says_what_can_be_named(quick: FakeAgent, tmp_path: Path, only: str) -> None:
    result = _run("restore", _dump(tmp_path), "--only", only)
    assert isinstance(result.exception, InvalidChange)
    assert "portmap, dhcp, upnp, wifi" in str(result.exception)


def test_of_forwards_that_are_alike_the_one_the_snapshot_did_not_have_goes(
    hub: DirectHub, lone_agent: FakeAgent
) -> None:
    lone_agent.data.update(_alike(5, "one") | _alike(6, "two"))
    then = snapshot.take(hub, "h")
    lone_agent.data.update(_alike(2, "stranger"))  # made since, with a lower row number
    [gone] = restore.plan_restore(hub, then, ["portmap"])
    assert (gone.kind, gone.path) == ("delete", "Device.NAT.PortMapping.2.")
    assert gone.summary.startswith("one more than the snapshot had: stranger")


def test_a_forward_made_by_a_person_stands_for_one_whatever_it_is_switched_to(
    hub: DirectHub, lone_agent: FakeAgent
) -> None:
    """Without this the snapshot's own forward was re-added once more by the second restore."""
    lone_agent.data.update(_alike(5, "mine") | _alike(6, "port_map_TCP_6881", Origin="UPnP"))
    then = snapshot.take(hub, "h")
    hub.delete("Device.NAT.PortMapping.5.", "Device.NAT.PortMapping.6.")
    lone_agent.data.update(_alike(7, "port_map_TCP_6881", Origin="UPnP", Enable="0"))
    assert _what(restore.plan_restore(hub, then, ["portmap"])) == [
        "add Device.NAT.PortMapping.",
        "set Device.NAT.PortMapping.7.",
    ]


def test_two_reservations_are_not_moved_onto_one_address(hub: DirectHub, lone_agent: FakeAgent) -> None:
    lone_agent.data.update(
        {
            RESERVED + "2.Enable": "1",
            RESERVED + "2.Chaddr": "02:00:00:00:00:02",
            RESERVED + "2.Yiaddr": "192.168.1.20",
        }
    )
    then = snapshot.take(hub, "h")
    assert restore.plan_restore(hub, then, ["dhcp"]) == []
    then.params[RESERVED + "2.Yiaddr"] = "192.168.1.10"  # the file says both had this one
    with pytest.raises(InvalidChange, match="02:00:00:00:00:01 has that address reserved"):
        restore.plan_restore(hub, then, ["dhcp"])


def test_a_reservation_is_not_put_back_onto_the_address_of_a_row_without_a_mac_address(
    hub: DirectHub, lone_agent: FakeAgent
) -> None:
    then = snapshot.take(hub, "h")
    then.params.update({RESERVED + "7.Chaddr": "02:00:00:00:00:05", RESERVED + "7.Yiaddr": "192.168.1.77"})
    lone_agent.data.update({RESERVED + "2.Chaddr": "", RESERVED + "2.Yiaddr": "192.168.1.77"})
    with pytest.raises(InvalidChange, match="a reservation without a MAC address has that address"):
        restore.plan_restore(hub, then, ["dhcp"])


def test_a_snapshot_without_the_networks_switches_leaves_wifi_alone_too(
    hub: DirectHub, lone_agent: FakeAgent
) -> None:
    hidden = {k: v for k, v in lone_agent.data.items() if ".WiFi.SSID." in k}
    lone_agent.data = {k: v for k, v in lone_agent.data.items() if k not in hidden}
    then = snapshot.take(hub, "h")
    lone_agent.data.update(hidden)
    assert restore.covered(then) == ["portmap", "dhcp", "upnp"]
    with pytest.raises(InvalidChange, match=r"only half of each network's switch.*--only portmap,dhcp,upnp"):
        restore.plan_restore(hub, then, ["wifi"])
    only_wifi = snapshot.take(hub, "h", root="Device.WiFi.")
    only_wifi.params = {k: v for k, v in only_wifi.params.items() if ".AccessPoint." not in k}
    with pytest.raises(InvalidChange, match=r"take wifi from another snapshot$"):
        restore.plan_restore(hub, only_wifi, ["wifi"])  # nothing else in it to restore instead


def test_which_hub_a_snapshot_is_of(hub: DirectHub) -> None:
    then = snapshot.take(hub, "h")
    serial = then.serial
    assert serial
    assert restore.serial_number(dataclasses.replace(then, serial=None)) == serial  # from what it recorded
    assert restore.serial_number(dataclasses.replace(then, serial=5)) == serial  # type: ignore[arg-type]
    assert restore.serial_number(dataclasses.replace(then, serial=snapshot.REDACTED, params={})) is None
    part = snapshot.take(hub, "h", root="Device.NAT.")
    assert (part.serial, "Device.DeviceInfo.SerialNumber" in part.params) == (serial, False)


def test_a_dump_of_one_part_is_made_even_if_the_hub_will_not_say_which_hub_it_is(
    hub: DirectHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = DirectHub.get

    def get(self: DirectHub, *paths: str) -> list[Any]:
        if paths == ("Device.DeviceInfo.SerialNumber",):
            raise RequestTimeout("no answer from the hub within 30 s")
        return real(self, *paths)

    monkeypatch.setattr(DirectHub, "get", get)
    part = snapshot.take(hub, "h", root="Device.NAT.")
    assert part.serial is None
    assert part.params
