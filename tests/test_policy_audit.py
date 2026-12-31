"""The policy file and the audit, against a fake hub without a broker."""

from __future__ import annotations

import tomllib
from pathlib import Path

import pytest

from hubctl import audit, model, policy
from hubctl.errors import PolicyError
from tests.direct import DirectHub
from tests.fake_hub import DATA, FakeAgent

PLEX = policy.Forward("TCP", 32400, "192.168.1.10")
VPN = policy.Forward("UDP", 41641, "192.168.1.99")


@pytest.mark.parametrize(
    ("toml", "message"),
    [
        ('[portmap]\ndeny_host = ["192.168.1.40"]', r"\[portmap\]: deny_host "),  # a typo
        ('[portmap]\ndeny_hosts = "192.168.1.40"', "must be a list"),
        ("[portmap]\nallow_ports = [true]", "not a port number"),
        ('[forward]\nproto = "TCP"', "double brackets"),
        ('[[forward]]\nproto = "TCP"\nport = 1\nto = "192.168.1.1"\nport_ned = 5', "port_ned"),
        ('[[forward]]\nproto = "TCP"\nport = 90\nport_end = 80\nto = "192.168.1.1"', "below port 90"),
        ('[[forward]]\nproto = "TCP"\nport = 90\ninternal_port = 0\nto = "192.168.1.1"', "not a port"),
        ('[[reservation]]\nmac = "a:b:c:d:e:g"\nip = "192.168.1.1"', "not a MAC"),
        ('[[reservation]]\nmac = "02:00:00:00:00:01"\nip = "192.168.1.1"\nname = 5', "name must be text"),
        ("dns_servers = 5", "address in quotes"),
        ("upnq = false", "upnq"),
        ("upnp = 0", "true or false"),
    ],
)
def test_mistakes_in_the_policy_are_errors(tmp_path: Path, toml: str, message: str) -> None:
    path = tmp_path / "policy.toml"
    path.write_text(toml, encoding="utf-8")
    with pytest.raises(PolicyError, match=message) as exc:
        policy.load(path)
    assert str(path) in str(exc.value)


def test_a_policy_named_on_the_command_line_must_exist(tmp_path: Path) -> None:
    assert policy.load_or_empty() == policy.Policy()  # none written yet: fine
    with pytest.raises(PolicyError, match="no policy at"):
        policy.load_or_empty(tmp_path / "typo.toml")
    folder = tmp_path / "folder.toml"
    folder.mkdir()
    with pytest.raises(PolicyError, match="can't read"):
        policy.load(folder)


def test_any_device_name_survives_writing_the_policy(tmp_path: Path) -> None:
    names = ["tv \U0001f4fa", 'say "hi" \\ there', "del\x7f", "line\nbreak"]
    made = policy.Policy(
        forwards=[policy.Forward("TCP", i + 1, "192.168.1.1", name=n) for i, n in enumerate(names)],
        firewall_rules=False,
    )
    back = policy.load(policy.save(made, tmp_path / "p.toml"))
    assert back is not None
    assert [f.name for f in back.forwards or []] == [names[0], names[1], "del ", "line break"]
    assert back.firewall_rules is False


def test_the_old_policy_is_kept(tmp_path: Path) -> None:
    path = tmp_path / "policy.toml"
    policy.save(policy.Policy(upnp=False), path)
    policy.save(policy.Policy(upnp=True), path)
    assert tomllib.loads(path.read_text(encoding="utf-8"))["upnp"] is True
    old = path.with_name("policy.toml.bak").read_text(encoding="utf-8")
    assert tomllib.loads(old)["upnp"] is False


# -- audit ------------------------------------------------------------------------------


def _hub(**over: str) -> DirectHub:
    return DirectHub(FakeAgent(data={**DATA, **{k.replace("__", "."): v for k, v in over.items()}}))


def _without(part: str) -> DirectHub:
    return DirectHub(FakeAgent(data={k: v for k, v in DATA.items() if part not in k}))


def _status(findings: list[audit.Finding]) -> dict[str, str]:
    return {f.check: f.status for f in findings}


def test_the_inside_port_counts() -> None:
    rules = policy.Policy(forwards=[PLEX, VPN])
    good = model.port_mappings(_hub())
    assert _status(audit.check_forwards(rules, good)) == {"forwards": "ok"}
    ssh = model.port_mappings(_hub(Device__NAT__PortMapping__1__InternalPort="22"))
    [bad, _] = audit.check_forwards(rules, ssh)
    assert bad.status == "fail"
    assert ":22" in bad.text
    meant = policy.Policy(forwards=[policy.Forward("TCP", 32400, "192.168.1.10", internal_port=22), VPN])
    assert _status(audit.check_forwards(meant, ssh)) == {"forwards": "ok"}


def test_unknown_on_off_states_count_as_on() -> None:
    unknown = model.port_mappings(_hub(Device__NAT__PortMapping__1__Enable=""))
    assert "fail" in _status(audit.check_forwards(policy.Policy(forwards=[VPN]), unknown)).values()
    hole = model.Pinhole(2, 1, "PCP x", "TCP", "192.168.1.5", 22, None, None)
    [finding] = audit.check_pinholes(policy.Policy(pinholes=False), [hole], "2026-01-01T00:00:00Z")
    assert finding.status == "fail"


def test_deny_hosts_alone_is_reported_ok() -> None:
    rules = policy.Policy(deny_hosts=frozenset({"192.168.1.40"}))
    assert _status(audit.check_forwards(rules, model.port_mappings(_hub()))) == {"forwards": "ok"}


def test_a_hub_that_lists_nothing_is_not_all_clear() -> None:
    want = policy.Policy(wifi_radios=False, wps=False, open_wifi=False)
    assert _status(audit._wifi(_without(".Radio."), want))["wifi_radios"] == "warn"
    assert _status(audit._wifi(_without(".WiFi.SSID."), want))["wifi"] == "warn"
    assert _status(audit._wifi(_without(".AccessPoint."), want))["wifi"] == "warn"
    rules = policy.Policy(firewall_rules=False)
    assert _status(audit.check_firewall(rules, model.firewall_rules(_without(".Firewall.")))) == {
        "firewall_rules": "warn"
    }


def test_wep_is_as_good_as_open() -> None:
    hub = _hub(Device__WiFi__AccessPoint__1__Security__ModeEnabled="WEP-128")
    [finding] = audit._wifi(hub, policy.Policy(open_wifi=False))
    assert finding.status == "fail"
    assert "WEP-128" in finding.text


def test_an_open_network_with_an_unknown_switch_counts() -> None:
    hub = _hub(Device__WiFi__AccessPoint__1__Security__ModeEnabled="None", Device__WiFi__Radio__1__Enable="")
    [finding] = audit._wifi(hub, policy.Policy(open_wifi=False))
    assert finding.status == "fail"


def test_someone_elses_firewall_rule_fails() -> None:
    rules = policy.Policy(firewall_rules=False)
    own = {
        "Device__Firewall__Chain__1__Rule__1__Description": "Allow-HTTP",
        "Device__Firewall__Chain__1__Rule__1__DestPort": "80",
        "Device__Firewall__Chain__1__Rule__1__Target": "Accept",
        "Device__Firewall__Chain__1__Rule__1__SourceInterface": "Device.IP.Interface.1",
    }
    assert _status(audit.run(_hub(**own), rules)) == {"firewall_rules": "ok"}
    extra = {
        "Device__Firewall__Chain__3__Creator": "Somebody",
        "Device__Firewall__Chain__3__Rule__1__Target": "Accept",
        "Device__Firewall__Chain__3__Rule__1__Protocol": "6",
        "Device__Firewall__Chain__3__Rule__1__DestIP": "192.168.1.10",
        "Device__Firewall__Chain__3__Rule__1__DestPort": "5000",
        "Device__Firewall__Chain__3__Rule__1__DestPortRangeMax": "5010",
        "Device__Firewall__Chain__3__Rule__1__Enable": "1",
    }
    [finding] = audit.run(_hub(**own, **extra), rules)
    assert finding.status == "fail"
    assert "Somebody: Accept TCP any -> 192.168.1.10 port 5000-5010" in finding.text
    assert audit.policy_from_hub(_hub(**own)).firewall_rules is False
    assert audit.policy_from_hub(_hub(**own, **extra)).firewall_rules is None


def test_a_policy_made_from_the_hub_marks_what_nobody_chose() -> None:
    """The file allows whatever is in it, so a forward a device opened, or one on a risky port,
    is pointed out: in the file, above its block."""
    hub = _hub(
        Device__NAT__PortMapping__4__ExternalPort="2222",
        Device__NAT__PortMapping__4__InternalPort="22",
    )
    made = audit.policy_from_hub(hub)
    assert made.forwards is not None
    by_port = {f.port: f for f in made.forwards}
    assert by_port[32400].remark is None  # made in Hub Manager, an ordinary port
    assert by_port[2222].remark == (
        "a device opened this one itself (UPnP): delete it unless you want it kept; risky: 22 (SSH)"
    )
    text = policy.render(made)
    assert "# a device opened this one itself (UPnP)" in text
    assert text.index("# a device opened this one itself") < text.index("port = 2222")
    assert text.count("\n# a device opened") == 1  # only above that block
    # The comment changes nothing about what the file means.
    again = policy.parse(tomllib.loads(text))
    assert again.forwards == made.forwards
    assert _status(audit.check_forwards(again, model.port_mappings(hub))) == {"forwards": "ok"}


@pytest.mark.parametrize(
    ("first", "last", "internal", "risky"),
    [
        (32400, 32400, None, []),
        (22, 22, None, [22]),
        (2222, 2222, 22, [22]),  # the device's own port counts
        (3380, 3390, None, [3389]),  # anywhere in a range
        (40000, 40010, 3380, [3389]),  # a range that lands on a risky port on the device
    ],
)
def test_risky_ports_of_a_forward(first: int, last: int, internal: int | None, risky: list[int]) -> None:
    assert policy.risky_ports(first, last, internal) == risky


def test_a_policy_made_from_the_hub_passes() -> None:
    hub = _hub(Device__Firewall__Chain__2__Rule__1__Enable="0", Device__UPnP__Device__Enable="0")
    made = audit.policy_from_hub(hub)
    assert "fail" not in _status(audit.run(hub, made)).values()
