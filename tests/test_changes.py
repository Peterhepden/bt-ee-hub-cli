"""Planning and applying changes against the fake hub."""

from __future__ import annotations

import dataclasses

import pytest

from hubctl import changes, model, snapshot
from hubctl.errors import (
    ApplyFailed,
    ConnectionLost,
    InvalidChange,
    RequestTimeout,
    UnclearAnswer,
    UspError,
    VerificationFailed,
)
from hubctl.transport import AccessLevel
from hubctl.usp import Instance, ObjectResult
from tests.clock import Clock, ticking
from tests.direct import DirectHub
from tests.fake_hub import FakeAgent


@pytest.fixture
def agent(lone_agent: FakeAgent) -> FakeAgent:
    return lone_agent


@pytest.fixture
def hub(agent: FakeAgent) -> DirectHub:
    return DirectHub(agent)


def test_add_port_forward_both_protocols(hub: DirectHub, agent: FakeAgent) -> None:
    plan = changes.plan_portmap_add(
        hub, name="game", protocol="BOTH", external=27015, to="192.168.1.20", now_ms=1700000000000
    )
    assert [c.params["Protocol"] for c in plan] == ["TCP", "UDP"]
    assert plan[0].params["Description"] == "UserInterface|1700000000000|game"
    assert plan[0].params["Interface"] == "Device.IP.Interface.3"
    assert len(model.port_mappings(hub)) == 2  # planning changes nothing

    done = changes.apply(hub, plan, settle=0)
    assert [d.result_path for d in done] == ["Device.NAT.PortMapping.5.", "Device.NAT.PortMapping.6."]
    added = {r.index: r for r in model.port_mappings(hub)}[5]
    assert (added.name, added.enabled, added.internal_client, added.internal_port) == (
        "game",
        True,
        "192.168.1.20",
        27015,
    )
    assert agent.data["Device.NAT.PortMapping.5.Enable"] == "1"  # stored as 1, verified as "true"


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"external": 32400, "protocol": "TCP"}, "clashes with rule #1"),
        ({"external": 32000, "external_end": 32500, "protocol": "TCP"}, "clashes with rule #1"),
        ({"external": 70000, "protocol": "TCP"}, "outside 1-65535"),
        ({"external": 90, "external_end": 80, "protocol": "TCP"}, "backwards"),
        ({"external": 80, "protocol": "TCP", "to": "8.8.8.8"}, "not a LAN address"),
        ({"external": 80, "protocol": "TCP", "to": "nas"}, "not an IPv4 address"),
        ({"external": 80, "protocol": "TCP", "name": "a|b"}, "must not contain"),
    ],
)
def test_add_port_forward_rejects_bad_input(hub: DirectHub, kwargs: dict[str, object], message: str) -> None:
    args: dict[str, object] = {"name": "x", "to": "192.168.1.20", **kwargs}
    with pytest.raises(InvalidChange, match=message):
        changes.plan_portmap_add(hub, **args)  # type: ignore[arg-type]


def test_same_port_other_protocol_is_fine(hub: DirectHub) -> None:
    [change] = changes.plan_portmap_add(
        hub, name="plex-udp", protocol="UDP", external=32400, to="192.168.1.10"
    )
    assert change.params["Protocol"] == "UDP"


def test_delete_and_toggle(hub: DirectHub, agent: FakeAgent) -> None:
    [disable] = changes.plan_portmap_enable(hub, [1], enabled=False)
    assert disable.before["Enable"] == "true"
    changes.apply(hub, [disable], settle=0)
    assert agent.data["Device.NAT.PortMapping.1.Enable"] == "0"
    assert changes.plan_portmap_enable(hub, [1], enabled=False) == []  # already off

    plan = changes.plan_portmap_delete(hub, [4])
    assert "192.168.1.99" in plan[0].summary
    changes.apply(hub, plan, settle=0)
    assert [r.index for r in model.port_mappings(hub)] == [1]
    with pytest.raises(InvalidChange, match="no port forwarding rule #4"):
        changes.plan_portmap_delete(hub, [4])


def test_stale_upnp_rules(hub: DirectHub) -> None:
    assert [r.index for r in changes.stale_upnp_rules(hub)] == [4]  # .99 is not a connected host


def test_upnp_and_raw_set(hub: DirectHub, agent: FakeAgent) -> None:
    assert changes.plan_upnp(hub, True) == []
    plan = changes.plan_upnp(hub, False)
    changes.apply(hub, plan, settle=0)
    assert model.upnp_enabled(hub) is False

    change = changes.plan_set(hub, "Device.WiFi.SSID.1.SSID", "NEW-NAME")
    assert change.before == {"SSID": "TEST-NET"}
    changes.apply(hub, [change], settle=0)
    assert agent.data["Device.WiFi.SSID.1.SSID"] == "NEW-NAME"
    with pytest.raises(InvalidChange, match="does not exist"):
        changes.plan_set(hub, "Device.WiFi.SSID.1.Nope", "x", allow_sensitive=True)
    with pytest.raises(InvalidChange, match="not a parameter path"):
        changes.plan_set(hub, "Enable", "x")


@pytest.mark.parametrize(
    "path",
    [
        "Device.DHCPv4.Server.Pool.1.DNSServers",  # DNS hijack
        "Device.WiFi.AccessPoint.1.Security.X_BT-COM_KeyPassphrase",  # a secret
        "Device.IP.Interface.3.Enable",  # the WAN
    ],
)
def test_raw_set_refuses_sensitive_settings(hub: DirectHub, path: str) -> None:
    with pytest.raises(InvalidChange, match="--allow-sensitive"):
        changes.plan_set(hub, path, "x")


def test_sensitive_set_never_shows_the_secret(hub: DirectHub) -> None:
    change = changes.plan_set(
        hub, "Device.WiFi.AccessPoint.1.Security.X_BT-COM_KeyPassphrase", "new secret!", allow_sensitive=True
    )
    text = "\n".join(change.describe())
    assert "new secret!" not in text
    assert "correct horse" not in text
    assert "<redacted>" in text
    assert change.public().params["X_BT-COM_KeyPassphrase"] == "<redacted>"


def test_plan_id_is_stable_and_tracks_the_hub(hub: DirectHub, agent: FakeAgent) -> None:
    first = changes.plan_portmap_add(
        hub, name="g", protocol="TCP", external=8443, to="192.168.1.20", now_ms=1
    )
    again = changes.plan_portmap_add(
        hub, name="g", protocol="TCP", external=8443, to="192.168.1.20", now_ms=2
    )
    assert changes.plan_id(first) == changes.plan_id(again)  # the description timestamp doesn't count
    other = changes.plan_portmap_add(
        hub, name="g", protocol="TCP", external=8444, to="192.168.1.20", now_ms=1
    )
    assert changes.plan_id(other) != changes.plan_id(first)
    [toggle] = changes.plan_portmap_enable(hub, [1], enabled=False)
    agent.data["Device.NAT.PortMapping.1.Enable"] = "0"  # someone else switched it off...
    agent.data["Device.NAT.PortMapping.1.Enable"] = "1"  # ...and on again: same state, same plan
    assert changes.plan_id(changes.plan_portmap_enable(hub, [1], enabled=False)) == changes.plan_id([toggle])


@pytest.mark.parametrize(
    ("to", "kwargs", "message"),
    [
        ("192.168.1.254", {}, "the hub itself"),
        ("10.0.0.5", {}, "not on the hub's LAN"),
        ("192.168.1.255", {}, "broadcast"),
        ("127.0.0.1", {}, "not a LAN address"),
        ("192.168.1.40", {"deny_hosts": {"192.168.1.40"}}, "deny_hosts"),
    ],
)
def test_port_forward_targets_are_checked(
    hub: DirectHub, to: str, kwargs: dict[str, object], message: str
) -> None:
    with pytest.raises(InvalidChange, match=message):
        changes.plan_portmap_add(hub, name="x", protocol="TCP", external=8443, to=to, **kwargs)  # type: ignore[arg-type]


def test_risky_ports_need_allowing(hub: DirectHub) -> None:
    with pytest.raises(InvalidChange, match=r"3389 \(Remote Desktop\)"):
        changes.plan_portmap_add(hub, name="rdp", protocol="TCP", external=3389, to="192.168.1.20")
    with pytest.raises(InvalidChange, match="445"):  # hidden behind a harmless external port
        changes.plan_portmap_add(
            hub, name="smb", protocol="TCP", external=44500, internal_port=445, to="192.168.1.20"
        )
    with pytest.raises(InvalidChange, match="5555"):  # inside a range
        changes.plan_portmap_add(
            hub, name="r", protocol="TCP", external=5550, external_end=5560, to="192.168.1.20"
        )
    assert changes.plan_portmap_add(
        hub, name="ssh", protocol="TCP", external=22, to="192.168.1.20", allow_ports={22}
    )
    assert changes.plan_portmap_add(
        hub, name="rdp", protocol="TCP", external=3389, to="192.168.1.20", allow_risky=True
    )


class FailSecondAdd:
    """Passes everything to the real hub, but the second Add fails (like the hub refusing UDP)."""

    def __init__(self, hub: DirectHub) -> None:
        self.hub = hub
        self.adds = 0

    def __getattr__(self, name: str) -> object:
        return getattr(self.hub, name)

    def add(self, table: str, params: dict[str, str]) -> str:
        self.adds += 1
        if self.adds == 2:
            raise UspError(7004, "Invalid value", table)
        return self.hub.add(table, params)


def test_a_failed_change_rolls_back_the_earlier_ones(hub: DirectHub, agent: FakeAgent) -> None:
    plan = changes.plan_portmap_add(hub, name="game", protocol="BOTH", external=27015, to="192.168.1.20")
    with pytest.raises(ApplyFailed, match=r"Rolled back: add Device\.NAT\.PortMapping\.5\.") as exc:
        changes.apply(FailSecondAdd(hub), plan, settle=0)  # type: ignore[arg-type]
    assert "change 2 of 2" in str(exc.value)
    assert [r.index for r in model.port_mappings(hub)] == [1, 4]  # the TCP rule is gone again
    assert agent.data["Device.UPnP.Device.Enable"] == "1"


def test_open_level_cannot_write(agent: FakeAgent) -> None:
    with pytest.raises(UspError) as exc:
        DirectHub(agent, AccessLevel.OPEN).set({"Device.UPnP.Device.": {"Enable": "false"}})
    assert exc.value.code == 7006
    assert agent.data["Device.UPnP.Device.Enable"] == "1"


class IgnoringHub:
    """Says yes to every write but changes nothing: verification must catch it."""

    def get(self, *paths: str) -> list[ObjectResult]:
        return [ObjectResult("Device.UPnP.Device.", {"Enable": "1"})]

    def get_instances(self, *paths: str, first_level_only: bool = False) -> list[Instance]:
        return []

    def set(self, updates: dict[str, dict[str, str]]) -> dict[str, dict[str, str]]:
        return {}

    def add(self, table: str, params: dict[str, str]) -> str:
        return table + "1."

    def delete(self, *obj_paths: str) -> list[str]:
        return list(obj_paths)

    def operate(self, command: str, args: dict[str, str] | None = None) -> dict[str, str]:
        return {}


def test_verification_catches_a_hub_that_ignored_the_change() -> None:
    change = changes.Change("set", "Device.UPnP.Device.", {"Enable": "false"})
    with pytest.raises(VerificationFailed, match="expected 'false'"):
        changes.apply(IgnoringHub(), [change], settle=0, patience=0)
    gone = changes.Change("delete", "Device.UPnP.Device.")
    with pytest.raises(VerificationFailed, match="still exists"):
        changes.apply(IgnoringHub(), [gone], settle=0, patience=0)


# -- Wi-Fi, DHCP, reboot ----------------------------------------------------------


def test_guest_wifi_switches_ssid_and_access_point(hub: DirectHub, agent: FakeAgent) -> None:
    plan = changes.plan_guest_wifi(hub, True)
    assert [c.path for c in plan] == ["Device.WiFi.SSID.2.", "Device.WiFi.AccessPoint.2."]
    changes.apply(hub, plan, settle=0)
    assert agent.data["Device.WiFi.SSID.2.Enable"] == "1"
    assert agent.data["Device.WiFi.AccessPoint.2.Enable"] == "1"
    assert changes.plan_guest_wifi(hub, True) == []
    with pytest.raises(InvalidChange, match="no Wi-Fi network #9"):
        changes.plan_wifi_enable(hub, [9], False)


def test_the_reservation_plan_names_the_device(hub: DirectHub, agent: FakeAgent) -> None:
    """A MAC address alone is hard to check by eye; the name the hub has for it is shown too,
    and it is part of the plan, so a plan made for one device can't be applied for another."""
    stranger = changes.plan_reserve(hub, mac="02:00:00:00:00:77", ip="192.168.1.77")
    assert stranger[0].summary == (
        "always give 02:00:00:00:00:77 (a device the hub hasn't seen) the address 192.168.1.77"
    )
    before = changes.plan_id(changes.plan_reserve(hub, mac="02:00:00:00:00:02", ip="192.168.1.20"))
    agent.data["Device.Hosts.Host.2.HostName"] = "somebody-else"
    [renamed] = changes.plan_reserve(hub, mac="02:00:00:00:00:02", ip="192.168.1.20")
    assert "(somebody-else)" in renamed.summary
    assert changes.plan_id([renamed]) != before


@pytest.mark.parametrize("written", ["02-00-00-00-00-02", "0200.0000.0002", "02:00:00:00:00:02".upper()])
def test_a_device_can_reserve_the_address_it_has_however_the_hub_writes_its_mac(
    hub: DirectHub, agent: FakeAgent, written: str
) -> None:
    agent.data["Device.Hosts.Host.2.PhysAddress"] = written
    agent.data["Device.Hosts.Host.2.Active"] = "true"
    [add] = changes.plan_reserve(hub, mac=written, ip="192.168.1.20")
    assert add.params["Chaddr"] == "02:00:00:00:00:02"
    assert "(laptop)" in add.summary


def test_reserve_by_device_and_unreserve(hub: DirectHub, agent: FakeAgent) -> None:
    laptop = changes.resolve_device(hub, "LAPTOP")
    assert laptop.ip_address == "192.168.1.20"
    [add] = changes.plan_reserve(hub, mac=laptop.mac_address or "", ip=laptop.ip_address or "")
    assert add.summary == "always give 02:00:00:00:00:02 (laptop) the address 192.168.1.20"
    [done] = changes.apply(hub, [add], settle=0)
    assert done.result_path == "Device.DHCPv4.Server.Pool.1.StaticAddress.2."
    reservations = model.dhcp_pool(hub).reservations
    assert [(r.mac, r.ip) for r in reservations][-1] == ("02:00:00:00:00:02", "192.168.1.20")

    changes.apply(hub, changes.plan_unreserve(hub, [2]), settle=0)
    assert len(model.dhcp_pool(hub).reservations) == 1


@pytest.mark.parametrize(
    ("mac", "ip", "message"),
    [
        ("02:00:00:00:00:01", "192.168.1.11", "already has reservation #1"),
        ("02:00:00:00:00:09", "192.168.1.10", "already reserved for"),
        ("nonsense", "192.168.1.30", "not a MAC address"),
        ("02:00:00:00:00:09", "10.0.0.5", "not a usable address"),
        ("02:00:00:00:00:09", "192.168.1.254", "the hub itself"),
        ("02:00:00:00:00:09", "192.168.1.255", "not a usable address"),
    ],
)
def test_reserve_rejects(hub: DirectHub, mac: str, ip: str, message: str) -> None:
    with pytest.raises(InvalidChange, match=message):
        changes.plan_reserve(hub, mac=mac, ip=ip)


def test_reserve_same_again_is_a_no_op(hub: DirectHub) -> None:
    assert changes.plan_reserve(hub, mac="02-00-00-00-00-01", ip="192.168.1.10") == []


def test_reboot_is_an_operate(hub: DirectHub, agent: FakeAgent) -> None:
    [done] = changes.apply(hub, changes.plan_reboot(), settle=0)
    assert agent.commands == [("Device.Reboot()", {})]
    assert done.read_back is False  # a command leaves nothing to read back


def test_event_log(hub: DirectHub) -> None:
    entries = model.event_log(hub, severity="Info")
    assert [e.message for e in entries] == [
        "Broadband disconnected",
        "Radar detected, changing channel",
        "Broadband connected",
    ]
    wan = model.event_log(hub, type_="WAN", newest_first=False, limit=1)
    assert [e.message for e in wan] == ["Broadband connected"]


def test_unknown_command_fails(hub: DirectHub) -> None:
    with pytest.raises(UspError, match="7022"):
        hub.operate("Device.SelfDestruct()")


def test_wifi_change_refused_while_access_points_are_missing(
    hub: DirectHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = model.wifi_networks

    def without_aps(h: model.InstanceGetter) -> list[model.WifiNetwork]:
        return [dataclasses.replace(n, access_point=None) for n in real(h)]

    monkeypatch.setattr(model, "wifi_networks", without_aps)
    with pytest.raises(InvalidChange, match="isn't listing its Wi-Fi access points"):
        changes.plan_guest_wifi(hub, True)


# -- a forward can't be made live around the checks ---------------------------------------

ROW = "Device.NAT.PortMapping.1."


def _rdp_forward_that_is_off(agent: FakeAgent) -> None:
    agent.data.update({ROW + "Enable": "0", ROW + "ExternalPort": "33890", ROW + "InternalPort": "3389"})


def test_switching_a_forward_on_is_checked_like_adding_it(hub: DirectHub, agent: FakeAgent) -> None:
    _rdp_forward_that_is_off(agent)
    with pytest.raises(InvalidChange, match=r"rule #1 .*3389 \(Remote Desktop\)"):
        changes.plan_portmap_enable(hub, [1], True)
    with pytest.raises(InvalidChange, match="Remote Desktop"):
        changes.plan_set(hub, ROW + "Enable", "true")
    assert changes.plan_portmap_enable(hub, [1], True, allow_risky=True)
    assert changes.plan_portmap_enable(hub, [1], True, allow_ports={3389})
    with pytest.raises(InvalidChange, match="deny_hosts"):  # never, even with --allow-risky
        changes.plan_portmap_enable(hub, [1], True, allow_risky=True, deny_hosts={"192.168.1.10"})
    assert changes.plan_set(hub, ROW + "Enable", "0").params == {"Enable": "0"}  # off is always fine


def test_raw_set_can_not_point_a_live_forward_at_a_denied_host(hub: DirectHub) -> None:
    with pytest.raises(InvalidChange, match="deny_hosts"):
        changes.plan_set(
            hub,
            ROW + "InternalClient",
            "192.168.1.40",
            allow_sensitive=True,
            allow_risky=True,
            deny_hosts={"192.168.1.40"},
        )


@pytest.mark.parametrize("value", ["a\nb", "a\x1b[2J", "\x00"])
def test_raw_set_refuses_control_characters(hub: DirectHub, value: str) -> None:
    with pytest.raises(InvalidChange, match="control characters"):
        changes.plan_set(hub, "Device.WiFi.SSID.1.SSID", value)


def test_a_range_must_fit_inside_too(hub: DirectHub) -> None:
    with pytest.raises(InvalidChange, match="last internal port"):
        changes.plan_portmap_add(
            hub, name="x", protocol="TCP", external=8000, external_end=8010, internal_port=65530,
            to="192.168.1.20", allow_risky=True,
        )  # fmt: skip


# -- editing -----------------------------------------------------------------------------


def test_edit_changes_only_what_was_asked(hub: DirectHub, agent: FakeAgent) -> None:
    [change] = changes.plan_portmap_edit(hub, 1, to="192.168.1.20")
    assert change.params == {"InternalClient": "192.168.1.20"}
    assert change.before["InternalClient"] == "192.168.1.10"
    assert change.before["ExternalPort"] == "32400"  # the rest of the rule is checked before writing too
    changes.apply(hub, [change], settle=0)
    assert agent.data[ROW + "InternalClient"] == "192.168.1.20"
    assert changes.plan_portmap_edit(hub, 1, to="192.168.1.20", name="Plex") == []  # already so

    [renamed] = changes.plan_portmap_edit(hub, 1, name="films", now_ms=5)
    assert renamed.params == {"Description": "UserInterface|5|films"}


def test_edit_keeps_equal_ports_equal(hub: DirectHub) -> None:
    [change] = changes.plan_portmap_edit(hub, 1, external=32500)
    assert (change.params["ExternalPort"], change.params["InternalPort"]) == ("32500", "32500")
    [split] = changes.plan_portmap_edit(hub, 1, external=32500, internal_port=32400)
    assert "InternalPort" not in split.params


@pytest.mark.parametrize(
    ("index", "kwargs", "message"),
    [
        (1, {"internal_port": 22}, "SSH"),
        (1, {"to": "192.168.1.254"}, "the hub itself"),
        (4, {"name": "x"}, "made by a device over UPnP"),
        (9, {"name": "x"}, "no port forwarding rule #9"),
        (1, {"name": "a|b"}, "must not contain"),
    ],
)
def test_edit_refuses(hub: DirectHub, index: int, kwargs: dict[str, object], message: str) -> None:
    with pytest.raises(InvalidChange, match=message):
        changes.plan_portmap_edit(hub, index, **kwargs)  # type: ignore[arg-type]


def test_edit_can_not_move_onto_another_rule(hub: DirectHub, agent: FakeAgent) -> None:
    agent.data["Device.NAT.PortMapping.4.Protocol"] = "TCP"
    with pytest.raises(InvalidChange, match="clashes with rule #4"):
        changes.plan_portmap_edit(hub, 1, external=41641)


# -- what gets applied is what was reviewed -------------------------------------------------


def test_plan_id_covers_what_is_being_deleted(hub: DirectHub, agent: FakeAgent) -> None:
    first = changes.plan_id(changes.plan_portmap_delete(hub, [1]))
    agent.data[ROW + "InternalClient"] = "192.168.1.77"  # row 1 is another rule now
    assert changes.plan_id(changes.plan_portmap_delete(hub, [1])) != first


def test_plan_id_does_not_give_a_password_away(hub: DirectHub) -> None:
    path = "Device.WiFi.AccessPoint.1.Security.X_BT-COM_KeyPassphrase"
    plan = [changes.plan_set(hub, path, "new secret!", allow_sensitive=True)]
    assert "new secret!" not in str(changes._canon(plan[0].params))
    other = [changes.plan_set(hub, path, "another one", allow_sensitive=True)]
    assert changes.plan_id(plan) != changes.plan_id(other)


def test_nothing_is_written_if_the_hub_changed_after_the_plan(hub: DirectHub, agent: FakeAgent) -> None:
    delete = changes.plan_portmap_delete(hub, [1])
    agent.data[ROW + "InternalClient"] = "192.168.1.77"
    before = dict(agent.data)
    with pytest.raises(InvalidChange, match="different InternalClient: the hub changed"):
        changes.apply(hub, delete, settle=0)
    assert agent.data == before
    gone = changes.plan_portmap_delete(hub, [4])
    hub.delete("Device.NAT.PortMapping.4.")
    with pytest.raises(InvalidChange, match="is gone"):
        changes.apply(hub, gone, settle=0)


def test_the_same_number_twice_counts_once(hub: DirectHub) -> None:
    assert len(changes.plan_portmap_delete(hub, [4, 4])) == 1
    assert len(changes.plan_portmap_enable(hub, [1, 1], False)) == 1
    assert len(changes.plan_unreserve(hub, [1, 1])) == 1
    assert len(changes.plan_wifi_enable(hub, [1, 1], False)) == 2  # the SSID and its access point


# -- applying ---------------------------------------------------------------------------------


class SlowDelete(DirectHub):
    """Shows a deleted row for a few more reads, as the real hub does for some seconds."""

    def __init__(self, agent: FakeAgent, reads: int) -> None:
        super().__init__(agent)
        self.reads = reads
        self.ghost: list[ObjectResult] = []

    def delete(self, *obj_paths: str) -> list[str]:
        self.ghost = self.get(*obj_paths)
        return super().delete(*obj_paths)

    def get(self, *paths: str) -> list[ObjectResult]:
        if self.ghost and self.reads > 0:
            self.reads -= 1
            return self.ghost
        return super().get(*paths)


def test_a_slow_delete_is_waited_for(agent: FakeAgent, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("hubctl.changes.time", Clock())
    hub = SlowDelete(agent, reads=3)
    [done] = changes.apply(hub, changes.plan_portmap_delete(hub, [4]), settle=0)
    assert done.result_path == "Device.NAT.PortMapping.4."
    assert hub.reads == 0


def test_verification_never_prints_a_secret() -> None:
    path = "Device.WiFi.AccessPoint.1.Security."
    change = changes.Change("set", path, {"X_BT-COM_KeyPassphrase": "NEWSECRET"})
    with pytest.raises(VerificationFailed) as exc:
        changes.apply(IgnoringHub(), [change], settle=0, patience=0)
    assert "NEWSECRET" not in str(exc.value)


class Breaks(DirectHub):
    """Does the write, but the n-th one ends in ``error`` instead of an answer."""

    def __init__(self, agent: FakeAgent, nth: int, error: BaseException, *, reaches: bool = True) -> None:
        super().__init__(agent)
        self.left, self.error, self.reaches = nth, error, reaches

    def _count(self) -> bool:
        self.left -= 1
        return self.left == 0

    def set(self, updates: dict[str, dict[str, str]]) -> dict[str, dict[str, str]]:
        if self._count():
            if self.reaches:
                super().set(updates)
            raise self.error
        return super().set(updates)

    def add(self, table: str, params: dict[str, str]) -> str:
        if self._count():
            raise self.error
        return super().add(table, params)

    def operate(self, command: str, args: dict[str, str] | None = None) -> dict[str, str]:
        raise self.error


def test_deleted_rows_come_back_when_a_later_change_fails(agent: FakeAgent) -> None:
    hub = Breaks(agent, 1, UspError(7004, "no", ""), reaches=False)
    rows = snapshot.take(hub, "x").params
    plan = [*changes.plan_portmap_delete(hub, [1]), *changes.plan_unreserve(hub, [1])]
    plan += changes.plan_upnp(hub, False)
    agent.data["Device.DHCPv4.Server.Pool.1.StaticAddress.7.Chaddr"] = "02:00:00:00:00:07"
    with pytest.raises(ApplyFailed, match="put back as Device") as exc:
        changes.apply(hub, plan, settle=0)
    assert "NOT rolled back" not in str(exc.value)
    [plex] = [r for r in model.port_mappings(hub) if r.external_port == 32400]
    assert (plex.name, plex.internal_client, plex.enabled) == ("Plex", "192.168.1.10", True)
    assert ("02:00:00:00:00:01", "192.168.1.10") in [(r.mac, r.ip) for r in model.dhcp_pool(hub).reservations]
    assert rows["Device.UPnP.Device.Enable"] == agent.data["Device.UPnP.Device.Enable"]


@pytest.mark.parametrize(
    "error",
    [
        RequestTimeout("no answer"),
        ConnectionLost("closed"),
        UnclearAnswer(7000, "not an answer"),
        KeyboardInterrupt(),
    ],
)
def test_no_answer_is_reported_as_unsure_and_put_back(agent: FakeAgent, error: BaseException) -> None:
    hub = Breaks(agent, 1, error)
    with pytest.raises(ApplyFailed, match=r"may have made that change anyway.*Rolled back"):
        changes.apply(hub, changes.plan_upnp(hub, False), settle=0)
    assert agent.data["Device.UPnP.Device.Enable"] == "1"


def test_an_add_whose_answer_names_no_row_says_to_check(agent: FakeAgent) -> None:
    hub = Breaks(agent, 1, UnclearAnswer(7000, "the hub's answer doesn't name the row it made"))
    plan = changes.plan_portmap_add(hub, name="game", protocol="TCP", external=27015, to="192.168.1.20")
    with pytest.raises(ApplyFailed, match="may have made that change anyway: check it"):
        changes.apply(hub, plan, settle=0)


def test_a_refused_first_change_is_just_an_error(agent: FakeAgent) -> None:
    hub = Breaks(agent, 1, UspError(7004, "no", ""), reaches=False)
    with pytest.raises(UspError):
        changes.apply(hub, changes.plan_upnp(hub, False), settle=0)


def test_a_restart_that_cuts_us_off_worked(agent: FakeAgent) -> None:
    assert changes.apply(Breaks(agent, 1, ConnectionLost("closed")), changes.plan_reboot(), settle=0)
    other = changes.Change("operate", "Device.Something()")
    with pytest.raises(ApplyFailed):
        changes.apply(Breaks(agent, 1, ConnectionLost("closed")), [other], settle=0)


# -- small print ----------------------------------------------------------------------------


def test_an_empty_host_list_does_not_make_every_rule_stale(
    hub: DirectHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(model, "hosts", lambda h: [])
    with pytest.raises(InvalidChange, match="no connected devices"):
        changes.stale_upnp_rules(hub)


@pytest.mark.parametrize("mac", ["ff:ff:ff:ff:ff:ff", "01:00:5e:00:00:01", "00:00:00:00:00:00"])
def test_reserving_for_a_group_address_is_refused(hub: DirectHub, mac: str) -> None:
    with pytest.raises(InvalidChange, match="not a MAC address of a device"):
        changes.plan_reserve(hub, mac=mac, ip="192.168.1.30")


def test_a_mac_address_verifies_in_any_case(hub: DirectHub, agent: FakeAgent) -> None:
    assert changes._same("AA:BB:CC:00:00:01", "aa:bb:cc:00:00:01")
    assert not changes._same("AA:BB:CC:00:00:01", "aa:bb:cc:00:00:02")
    assert not changes._same("Hello", "hello")


def test_devices_are_found_by_the_name_in_hub_manager(hub: DirectHub, agent: FakeAgent) -> None:
    agent.data["Device.Hosts.Host.2.X_BT-COM_UserHostName"] = "Sam's laptop"
    assert changes.resolve_device(hub, "sam's LAPTOP").ip_address == "192.168.1.20"
    assert changes.resolve_device(hub, "02-00-00-00-00-02").ip_address == "192.168.1.20"
    with pytest.raises(InvalidChange, match="give a device"):
        changes.resolve_device(hub, "  ")


def test_a_name_two_devices_use_is_refused_whichever_is_connected(hub: DirectHub, agent: FakeAgent) -> None:
    """The laptop is switched off; a stranger that calls itself "laptop" was picked without a word."""
    agent.data.update(
        {
            "Device.Hosts.Host.3.HostName": "Laptop",
            "Device.Hosts.Host.3.IPAddress": "192.168.1.66",
            "Device.Hosts.Host.3.PhysAddress": "02:00:00:00:00:66",
            "Device.Hosts.Host.3.Active": "true",
        }
    )
    with pytest.raises(InvalidChange) as refused:
        changes.resolve_device(hub, "laptop")
    assert "fits 2 devices" in str(refused.value)
    assert "02:00:00:00:00:02, not connected, 192.168.1.20" in str(refused.value)
    assert "02:00:00:00:00:66, connected, 192.168.1.66" in str(refused.value)
    assert changes.resolve_device(hub, "02:00:00:00:00:02").ip_address == "192.168.1.20"


def test_an_address_is_not_looked_for_among_names(hub: DirectHub, agent: FakeAgent) -> None:
    agent.data.update(
        {
            "Device.Hosts.Host.3.HostName": "192.168.1.20",  # what a device chose to call itself
            "Device.Hosts.Host.3.IPAddress": "192.168.1.66",
            "Device.Hosts.Host.3.PhysAddress": "02:00:00:00:00:66",
            "Device.Hosts.Host.3.Active": "true",
        }
    )
    assert changes.resolve_device(hub, "192.168.1.20").mac_address == "02:00:00:00:00:02"
    assert changes.resolve_device(hub, "192.168.1.66").mac_address == "02:00:00:00:00:66"


def test_an_address_two_devices_had_goes_to_the_one_that_has_it_now(hub: DirectHub, agent: FakeAgent) -> None:
    agent.data.update(
        {
            "Device.Hosts.Host.3.HostName": "old-phone",
            "Device.Hosts.Host.3.IPAddress": "192.168.1.10",  # where it was when the hub last saw it
            "Device.Hosts.Host.3.PhysAddress": "02:00:00:00:00:66",
            "Device.Hosts.Host.3.Active": "false",
        }
    )
    assert changes.resolve_device(hub, "192.168.1.10").mac_address == "02:00:00:00:00:01"


@pytest.mark.parametrize("name", ["abc\u202egnp.exe", "zero\u200bwidth", "tab\there", "bar|bar", "  "])
def test_a_name_that_would_read_differently_is_refused(hub: DirectHub, name: str) -> None:
    with pytest.raises(InvalidChange, match="the name must"):
        changes.plan_portmap_add(hub, name=name, protocol="TCP", external=8443, to="192.168.1.20")


# -- a password the hub keeps to itself ---------------------------------------------------------

GUI_PASSWORD = "Device.UserInterface.X_BT-COM_GUIPassword"


def test_a_hidden_password_is_set_but_not_compared(hub: DirectHub, agent: FakeAgent) -> None:
    agent.data[GUI_PASSWORD] = "the old one"
    change = changes.plan_set(hub, GUI_PASSWORD, "the new one", allow_sensitive=True)
    assert change.before == {}  # it read back as empty, and that is not its value
    assert "can't be read back or put back" in change.summary
    assert "the new one" not in "\n".join(change.describe())
    [done] = changes.apply(hub, [change], settle=0, patience=0)
    assert done.read_back is False
    assert agent.data[GUI_PASSWORD] == "the new one"


def test_a_secret_the_hub_does_show_is_still_compared(hub: DirectHub, agent: FakeAgent) -> None:
    path = "Device.WiFi.AccessPoint.1.Security.X_BT-COM_KeyPassphrase"
    change = changes.plan_set(hub, path, "new secret!", allow_sensitive=True)
    assert change.before == {"X_BT-COM_KeyPassphrase": "correct horse battery staple"}
    [done] = changes.apply(hub, [change], settle=0)
    assert done.read_back is True


def test_a_hidden_password_gets_until_time_is_up_to_show(
    hub: DirectHub, agent: FakeAgent, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = ticking()
    monkeypatch.setattr("hubctl.changes.time", clock)
    agent.data[GUI_PASSWORD] = "the old one"
    change = changes.plan_set(hub, GUI_PASSWORD, "the new one", allow_sensitive=True)
    [done] = changes.apply(hub, [change])
    assert done.read_back is False
    assert clock.monotonic() >= 10


@pytest.mark.parametrize(
    "error",
    [
        RequestTimeout("no answer"),
        ConnectionLost("closed"),
        UnclearAnswer(7000, "not an answer"),
        KeyboardInterrupt(),
    ],
)
def test_a_hidden_password_is_never_put_back_as_empty(agent: FakeAgent, error: BaseException) -> None:
    agent.data[GUI_PASSWORD] = "the old one"
    hub = Breaks(agent, 1, error)
    change = changes.plan_set(hub, GUI_PASSWORD, "the new one", allow_sensitive=True)
    with pytest.raises(ApplyFailed, match="may have made that change anyway") as exc:
        changes.apply(hub, [change], settle=0)
    assert "Rolled back" not in str(exc.value)
    assert "Nothing was changed" not in str(exc.value)
    assert agent.data[GUI_PASSWORD] == "the new one"  # what Breaks wrote; nothing wrote "" over it


# -- what is said when it stops half-way ----------------------------------------------------------


class NoAnswerToReads(DirectHub):
    def get(self, *paths: str) -> list[ObjectResult]:
        raise RequestTimeout("no answer to GET within 30 s")

    def set(self, updates: dict[str, dict[str, str]]) -> dict[str, dict[str, str]]:
        raise AssertionError("nothing may be written")


def test_a_failure_while_checking_first_was_before_anything_was_sent(agent: FakeAgent) -> None:
    plan = changes.plan_upnp(DirectHub(agent), False)
    with pytest.raises(ApplyFailed, match=r"before it was sent.*Nothing was changed\.$"):
        changes.apply(NoAnswerToReads(agent), plan, settle=0)
    assert agent.data["Device.UPnP.Device.Enable"] == "1"


def test_ctrl_c_while_reading_back_says_the_changes_stay(
    hub: DirectHub, agent: FakeAgent, monkeypatch: pytest.MonkeyPatch
) -> None:
    def stop(seconds: float) -> None:
        raise KeyboardInterrupt

    plan = changes.plan_upnp(hub, False)
    monkeypatch.setattr("hubctl.changes.time", Clock(sleep=stop))
    with pytest.raises(ApplyFailed, match=r"still in place and not checked: set Device\.UPnP\.Device\.$"):
        changes.apply(hub, plan)
    assert agent.data["Device.UPnP.Device.Enable"] == "0"


def test_a_sentence_about_a_path_ends_with_one_full_stop(agent: FakeAgent) -> None:
    hub = Breaks(agent, 1, RequestTimeout("no answer"))
    with pytest.raises(ApplyFailed) as exc:
        changes.apply(hub, changes.plan_upnp(hub, False), settle=0)
    assert str(exc.value).endswith("Rolled back: set Device.UPnP.Device.")


# -- more that a forward must pass ------------------------------------------------------------------

POOL = "Device.DHCPv4.Server.Pool.1."
ROW5 = "Device.NAT.PortMapping.5."


def _copy_of_rule_1_as_rule_5(agent: FakeAgent, **changed: str) -> None:
    agent.data.update({ROW5 + k.removeprefix(ROW): v for k, v in agent.data.items() if k.startswith(ROW)})
    agent.data.update({ROW5 + k: v for k, v in changed.items()})


@pytest.mark.parametrize("missing", ["IPRouters", "SubnetMask"])
def test_no_lan_details_is_a_reason_to_refuse(hub: DirectHub, agent: FakeAgent, missing: str) -> None:
    agent.data[POOL + missing] = ""
    with pytest.raises(InvalidChange, match="can't be checked"):
        changes.plan_portmap_add(hub, name="x", protocol="TCP", external=8443, to="192.168.1.254")
    with pytest.raises(InvalidChange, match="can't be checked"):
        changes.plan_portmap_edit(hub, 1, to="192.168.1.254")
    with pytest.raises(InvalidChange, match="can't be checked"):
        changes.plan_reserve(hub, mac="02:00:00:00:00:09", ip="192.168.1.254")


def test_the_hub_is_itself_whichever_router_dhcp_hands_out(hub: DirectHub, agent: FakeAgent) -> None:
    agent.data[POOL + "IPRouters"] = "192.168.1.2"  # DHCP pointed at another gateway
    with pytest.raises(InvalidChange, match="the hub itself"):
        changes.plan_portmap_add(hub, name="x", protocol="TCP", external=8443, to="192.168.1.254")
    with pytest.raises(InvalidChange, match="the hub itself"):
        changes.plan_reserve(hub, mac="02:00:00:00:00:09", ip="192.168.1.254")


def test_switching_on_checks_for_a_rule_that_has_the_port(hub: DirectHub, agent: FakeAgent) -> None:
    _copy_of_rule_1_as_rule_5(agent, Enable="0", InternalClient="192.168.1.20")
    with pytest.raises(InvalidChange, match=r"rule #5 .*clashes with rule #1"):
        changes.plan_portmap_enable(hub, [5], True)
    with pytest.raises(InvalidChange, match="clashes with rule #1"):
        changes.plan_set(hub, ROW5 + "Enable", "true")
    agent.data[ROW + "Enable"] = "0"  # with the other one off there is nothing to clash with
    assert len(changes.plan_portmap_enable(hub, [5], True)) == 1
    with pytest.raises(InvalidChange, match="clashes with rule #1"):  # but not both at once
        changes.plan_portmap_enable(hub, [1, 5], True)


def test_a_rule_for_both_protocols_clashes_with_either(hub: DirectHub, agent: FakeAgent) -> None:
    agent.data[ROW + "Protocol"] = "BOTH"
    with pytest.raises(InvalidChange, match="clashes with rule #4"):  # rule 4 is UDP 41641
        changes.plan_portmap_edit(hub, 1, external=41641)


@pytest.mark.parametrize("value", ["0xD3D", "3389x", "3389.0", "06475", "", " 80", "0", "70000"])
def test_raw_set_takes_a_port_in_plain_digits_only(hub: DirectHub, value: str) -> None:
    with pytest.raises(InvalidChange, match="plain digits"):
        changes.plan_set(hub, ROW + "InternalPort", value, allow_sensitive=True)


def test_the_plan_of_a_raw_set_is_for_that_very_rule(hub: DirectHub, agent: FakeAgent) -> None:
    agent.data[ROW + "Enable"] = "0"
    first = changes.plan_set(hub, ROW + "Enable", "true")
    agent.data[ROW + "ExternalPortEndRange"] = "32410"  # row 1 is a wider rule now
    wider = changes.plan_set(hub, ROW + "Enable", "true")
    assert "TCP 32400-32410 ->" in wider.summary
    assert changes.plan_id([first]) != changes.plan_id([wider])
    with pytest.raises(InvalidChange, match="different ExternalPortEndRange: the hub changed"):
        changes.apply(hub, [first], settle=0)
    assert agent.data[ROW + "Enable"] == "0"


def test_a_new_row_may_take_the_number_of_a_deleted_one(hub: DirectHub, agent: FakeAgent) -> None:
    _copy_of_rule_1_as_rule_5(agent, ExternalPort="8443", InternalPort="8443")
    plan = [
        *changes.plan_portmap_delete(hub, [5]),  # the last row: the fake hub gives its number out again
        *changes.plan_portmap_add(hub, name="game", protocol="TCP", external=27015, to="192.168.1.20"),
    ]
    done = changes.apply(hub, plan, settle=0, patience=0)
    assert [d.result_path for d in done] == [ROW5, ROW5]
    assert all(d.read_back for d in done)
    assert [r.external_port for r in model.port_mappings(hub)] == [32400, 41641, 27015]


# -- Wi-Fi and DHCP switches that are half on -------------------------------------------------------


def test_wifi_on_means_both_of_its_switches(hub: DirectHub, agent: FakeAgent) -> None:
    agent.data["Device.WiFi.AccessPoint.1.Enable"] = "0"  # so the network isn't broadcasting
    [change] = changes.plan_wifi_enable(hub, [1], True)
    assert (change.path, change.before) == ("Device.WiFi.AccessPoint.1.", {"Enable": "0"})
    changes.apply(hub, [change], settle=0)
    assert changes.plan_wifi_enable(hub, [1], True) == []
    agent.data["Device.WiFi.SSID.1.Enable"] = "0"
    [off] = changes.plan_wifi_enable(hub, [1], False)  # only the one that is still on
    assert off.path == "Device.WiFi.AccessPoint.1."


def test_reserving_again_switches_a_reservation_back_on(hub: DirectHub, agent: FakeAgent) -> None:
    agent.data[POOL + "StaticAddress.1.Enable"] = "0"
    [change] = changes.plan_reserve(hub, mac="02:00:00:00:00:01", ip="192.168.1.10")
    assert (change.kind, change.path, change.params) == ("set", POOL + "StaticAddress.1.", {"Enable": "true"})
    changes.apply(hub, [change], settle=0)
    assert changes.plan_reserve(hub, mac="02:00:00:00:00:01", ip="192.168.1.10") == []
