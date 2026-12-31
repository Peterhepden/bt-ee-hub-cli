"""The command line against a fake hub without a broker."""

from __future__ import annotations

import errno
import io
import json
import logging
import os
import re
import sys
from pathlib import Path
from typing import Any

import pytest
from rich.console import Console
from rich.text import Text
from typer.testing import CliRunner, Result

from hubctl import cli, known, model, trust, watch
from hubctl.errors import (
    ConnectionFailed,
    HubctlError,
    InvalidChange,
    NotLoggedIn,
    PolicyError,
    UspError,
)
from hubctl.text import clean
from hubctl.transport import AccessLevel
from tests.clock import Clock
from tests.direct import DirectHub
from tests.fake_hub import FakeAgent

runner = CliRunner()
ROW = "Device.NAT.PortMapping.1."


def _run(*args: str, **kw: Any) -> Result:
    return runner.invoke(cli.app, list(args), **kw)


def _json(*args: str) -> Any:
    result = _run("--json", *args)
    assert result.exit_code == 0, result.output
    return json.loads(result.stdout)


def _said(result: Result) -> str:
    """Everything printed, as one line: a usage error comes in a box, wrapped to fit it."""
    return " ".join(re.sub(r"[│╭╮╰╯─]", " ", result.output).split())


# -- reading --------------------------------------------------------------------------


def test_wan(quick: FakeAgent) -> None:
    quick.data.update(
        {
            "Device.IP.Interface.3.IPv6Prefix.1.Prefix": "2001:db8:1::/56",
            "Device.PPP.Interface.1.ConnectionStatus": "Connected",
            "Device.PPP.Interface.1.LastChange": "3600",
            "Device.PPP.Interface.1.LastConnectionError": "ERROR_NONE",
            "Device.PPP.Interface.1.IPCP.DNSServers": "198.51.100.1,198.51.100.2",
            "Device.PPP.Interface.1.CurrentMRUSize": "1492",
            "Device.PPP.Interface.1.Username": "someone@example",
            "Device.Ethernet.Interface.1.Name": "eth1",
            "Device.Ethernet.Interface.1.CurrentBitRate": "0",
            "Device.Ethernet.Interface.5.Name": "eth0",
            "Device.Ethernet.Interface.5.CurrentBitRate": "1000",
        }
    )
    data = _json("wan")
    assert data["up"] is True
    assert data["ipv4"] == ["203.0.113.7"]
    assert data["ipv6_prefixes"] == ["2001:db8:1::/56"]
    assert data["dns_servers"] == ["198.51.100.1", "198.51.100.2"]
    assert data["last_error"] is None
    text = _run("wan").stdout
    assert "Connected for 1:00:00" in text
    assert "nothing plugged in" in text
    assert "1000 Mbit/s (broadband side)" in text
    assert "someone@example" not in json.dumps(data) + text

    quick.data["Device.IP.Interface.3.Status"] = "Down"
    down = _run("wan")
    assert down.exit_code == 1
    assert "Broadband is down" in down.stdout


def test_wan_on_a_hub_that_lacks_most_of_it(quick: FakeAgent) -> None:
    data = _json("wan")
    assert (data["connection"], data["dns_servers"], data["ports"]) == (None, [], [])


def test_firewall(quick: FakeAgent) -> None:
    rows = _json("firewall")
    assert {r["creator"] for r in rows} == {"PortMapping"}  # the fake's own chain has no rules
    assert rows[0]["ports"] == "41641"
    assert "No rules besides the hub's own" in _run("firewall", "--extra").stdout
    assert "2 firewall rules" in _run("firewall").stdout


def test_devices_search_new_and_private_marks(quick: FakeAgent) -> None:
    known.save({"02:00:00:00:00:01": known.KnownDevice("02:00:00:00:00:01", "media-server", "")})
    quick.data["Device.Hosts.Host.2.X_BT-COM_UserHostName"] = "Sam's laptop"
    quick.data["Device.Hosts.Host.2.X_BT-COM_DeviceType"] = "Computer"
    quick.data["Device.Hosts.Host.1.PhysAddress"] = "00:00:5e:00:53:01"

    def names(*args: str) -> list[str]:
        return [d["label"] for d in _json("devices", "--all", *args)]

    assert names() == ["media-server", "Sam's laptop"]
    assert names("sam") == ["Sam's laptop"]
    assert names("computer") == ["Sam's laptop"]
    assert names("192.168.1.10") == ["media-server"]
    assert names("0000.5e00.5301") == ["media-server"]
    assert names("--new") == ["media-server", "Sam's laptop"]
    [laptop] = _json("devices", "--all", "sam")
    assert (laptop["name"], laptop["private_mac"], laptop["new"]) == ("laptop", True, True)


def test_new_devices_need_a_baseline(quick: FakeAgent) -> None:
    result = _run("devices", "--new")
    assert isinstance(result.exception, HubctlError)
    assert not isinstance(result.exception, InvalidChange)  # a read: nothing was to be changed
    assert "known baseline" in str(result.exception)


def test_an_empty_known_list_makes_everything_new(quick: FakeAgent) -> None:
    known.save({})
    assert [d["new"] for d in _json("devices")] == [True]


def test_instances_hide_secrets(quick: FakeAgent, monkeypatch: pytest.MonkeyPatch) -> None:
    from hubctl.usp import Instance

    monkeypatch.setattr(
        DirectHub, "get_instances", lambda *a, **k: [Instance("Device.X.1.", {"Username": "me", "ID": "5"})]
    )
    result = _run("instances", "Device.X.")
    assert "Username=<redacted>, ID=5" in result.stdout


def test_emoji_names_survive_any_console(quick: FakeAgent, monkeypatch: pytest.MonkeyPatch) -> None:
    quick.data["Device.Hosts.Host.1.HostName"] = "tv \U0001f4fa"
    result = _run("--json", "devices")
    assert result.stdout.isascii()
    assert json.loads(result.stdout)[0]["name"] == "tv \U0001f4fa"

    raw = io.BytesIO()
    old = io.TextIOWrapper(raw, encoding="cp1252")
    monkeypatch.setattr(sys, "stdout", old)
    cli._forgiving_output()
    print("tv \U0001f4fa", file=old, flush=True)
    assert raw.getvalue().strip() == b"tv ?"


@pytest.mark.parametrize(
    "args",
    [
        ["--timeout", "0", "status"],
        ["--timeout", "-5", "status"],
        ["log", "--limit", "0"],
        ["log", "--limit", "100000"],
        ["log", "--severity", "bogus"],
    ],
)
def test_values_out_of_range_are_usage_errors(quick: FakeAgent, args: list[str]) -> None:
    assert _run(*args).exit_code == 2


def test_one_of_something_is_not_plural(quick: FakeAgent) -> None:
    assert (cli._count(0, "rule"), cli._count(1, "rule"), cli._count(2, "rule")) == (
        "0 rules",
        "1 rule",
        "2 rules",
    )
    devices = _run("devices").stdout
    assert "1 connected device" in devices
    assert "1 connected devices" not in devices
    assert "1 port forward opened by UPnP, 1 live NAT-PMP/PCP pinhole." in _run("upnp").stdout
    assert "1 reservation" in _run("dhcp", "list").stdout
    assert "1 reservations" not in _run("dhcp", "list").stdout


def test_ls_with_a_wildcard_points_to_get(quick: FakeAgent) -> None:
    """It printed nothing and exited 0: the answer has no child called "*"."""
    result = _run("ls", "Device.WiFi.SSID.*.")
    assert result.exit_code == 2
    assert "use `hubctl get`" in _said(result)
    assert "Device.WiFi.SSID.1.SSID = TEST-NET\n" in _run("get", "Device.WiFi.SSID.*.SSID").stdout


@pytest.mark.parametrize(
    "args", [["get", "Device.WiFi."], ["instances", "Device.Hosts.Host."], ["ls", "Device.WiFi."]]
)
def test_an_empty_answer_at_the_open_level_says_why(quick: FakeAgent, args: list[str]) -> None:
    for extra in ([], ["--json"]):
        result = _run("--open", *extra, *args)
        assert result.exit_code == 0
        assert "The open level hides most of the model" in result.stderr
        assert result.stdout.strip() in ("", "{}", "[]")
    logged_in = _run("--json", *args)
    assert logged_in.stderr == ""
    assert logged_in.stdout.strip() not in ("{}", "[]")


def test_ping_replies_without_times(quick: FakeAgent, monkeypatch: pytest.MonkeyPatch) -> None:
    """A hub that counts the replies and gives no times ended in a traceback."""
    counted = model.PingResult("192.168.1.10", "Complete", 2, 2, None, None, None, None)
    monkeypatch.setattr(model, "ping", lambda hub, host, **kw: counted)
    result = _run("ping", "192.168.1.10")
    assert result.exit_code == 0, result.output
    assert "2/2 replies" in result.stdout
    assert "round trip" not in result.stdout


def test_log_type_in_any_case(quick: FakeAgent) -> None:
    """The hub matches the type letter for letter: `wifi` found nothing and said nothing."""
    assert [e["type"] for e in _json("log", "--type", "wifi")] == ["WiFi"]
    assert [e["type"] for e in _json("log", "--type", " wan ", "--severity", "debug")] == ["WAN", "WAN"]
    result = _run("log", "--type", "bluetooth")
    assert result.exit_code == 2
    assert "this hub has Network, WAN, DSL, WiFi, LAN" in _said(result)
    del quick.data["Device.X_BT-COM_EventLog.SupportedEventTypes"]  # a hub that doesn't list them
    assert [e["type"] for e in _json("log", "--type", "wifi")] == ["WiFi"]


def test_an_uptime_too_big_for_a_clock_is_still_printed(quick: FakeAgent) -> None:
    quick.data["Device.DeviceInfo.UpTime"] = "9" * 30
    result = _run("status")
    assert result.exit_code == 0, result.output
    assert f"Uptime    {'9' * 30} s" in result.stdout


@pytest.mark.parametrize(
    ("seconds", "shown"),
    [("86400", "24 h"), ("1800", "30 min"), ("5400", "1 h 30 min"), ("90", "1 min 30 s"), ("-1", "forever")],
)
def test_the_lease_is_shown_in_the_units_that_fit(quick: FakeAgent, seconds: str, shown: str) -> None:
    """Half an hour was "0 h", and a lease that never runs out was "-1 h"."""
    quick.data["Device.DHCPv4.Server.Pool.1.LeaseTime"] = seconds
    assert f"lease {shown}, DNS" in _run("dhcp", "list").stdout


@pytest.mark.parametrize("port", ["6881-", "-6889", "0", "80-0", "8o", "80,81", "\u0661"])
def test_bad_ports(port: str) -> None:
    with pytest.raises(InvalidChange):
        cli._parse_ports(port)


@pytest.mark.parametrize("target", ["192.168.1.10:0", "192.168.1.10:", "nas", "fe80::1", ""])
def test_bad_targets(target: str) -> None:
    with pytest.raises(InvalidChange):
        cli._parse_target(target)


def test_good_ports_and_targets() -> None:
    assert cli._parse_ports("6881-6889") == (6881, 6889)
    assert cli._parse_ports(" 80 ") == (80, None)
    assert cli._parse_target("192.168.1.10:443") == ("192.168.1.10", 443)


# -- changing -------------------------------------------------------------------------


def _apply(*args: str) -> Result:
    plan = _json(*args)["plan_id"]
    return _run(*args, "--apply", "--plan", plan)


def test_edit_a_forward(quick: FakeAgent) -> None:
    result = _apply("portmap", "edit", "1", "--to", "192.168.1.20:32401", "--name", "films")
    assert result.exit_code == 0, result.output
    assert quick.data[ROW + "InternalClient"] == "192.168.1.20"
    assert quick.data[ROW + "InternalPort"] == "32401"
    assert quick.data[ROW + "Description"].endswith("|films")
    assert isinstance(_run("portmap", "edit", "1").exception, InvalidChange)


def test_the_policy_counts_for_every_way_to_open_a_port(
    quick: FakeAgent, isolated_config: Path, tmp_path: Path
) -> None:
    isolated_config.mkdir()
    rules = isolated_config / "policy.toml"
    rules.write_text('[portmap]\ndeny_hosts = ["192.168.1.10", "192.168.1.20"]\n', encoding="utf-8")
    saved = tmp_path / "s.json"
    assert _run("dump", "-o", str(saved)).exit_code == 0
    quick.data[ROW + "Enable"] = "0"
    for args in (
        ["portmap", "enable", "1"],
        ["portmap", "edit", "1", "--to", "192.168.1.20", "--allow-risky"],
        ["portmap", "add", "x", "-p", "8443", "--to", "192.168.1.20"],
        ["set", ROW + "Enable", "true", "--allow-risky"],
        ["restore", str(saved), "--allow-risky"],
    ):
        result = _run(*args)
        assert isinstance(result.exception, InvalidChange), args
        assert "deny_hosts" in str(result.exception)
    missing = _run("--policy", str(tmp_path / "typo.toml"), "portmap", "enable", "1")
    assert isinstance(missing.exception, PolicyError)


def test_reserve_says_what_is_missing(quick: FakeAgent) -> None:
    quick.data["Device.Hosts.Host.2.IPAddress"] = ""
    result = _run("dhcp", "reserve", "laptop")
    assert isinstance(result.exception, InvalidChange)
    assert "laptop has no address at the moment" in str(result.exception)
    assert "192.168.1.30" in _run("dhcp", "reserve", "laptop", "--ip", "192.168.1.30").stdout
    both = _run("dhcp", "reserve", "laptop", "--mac", "02:00:00:00:00:09")
    assert both.exit_code == 2
    assert "not both" in _said(both)


def test_a_snapshot_into_a_private_copy_is_pointed_out(
    quick: FakeAgent, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    noted: list[str] = []
    monkeypatch.setattr(cli, "_warn_if_private_copy", lambda: noted.append("note"))
    monkeypatch.setattr("hubctl.changes.time", Clock())
    plan = _json("upnp", "off")["plan_id"]
    assert noted == []  # a dry run saves nothing
    assert _run("upnp", "off", "--apply", "--plan", plan).exit_code == 0
    assert noted == ["note"]
    monkeypatch.setenv("HUBCTL_BACKUP_DIR", str(tmp_path / "elsewhere"))
    plan = _json("upnp", "on")["plan_id"]
    assert _run("upnp", "on", "--apply", "--plan", plan).exit_code == 0
    assert noted == ["note"]  # the snapshot went to a folder the user named


def test_set_can_ask_for_a_password(quick: FakeAgent) -> None:
    path = "Device.WiFi.AccessPoint.1.Security.X_BT-COM_KeyPassphrase"
    result = _run("set", path, "-", "--allow-sensitive", input="brand new\n")
    assert result.exit_code == 0, result.output
    assert "brand new" not in result.output
    typed = _run("set", path, "brand new", "--allow-sensitive")
    assert "command history" in typed.output


def test_restore_leaves_out_what_a_partial_dump_lacks(quick: FakeAgent, tmp_path: Path) -> None:
    saved = tmp_path / "wifi.json"
    assert _run("dump", "--path", "Device.WiFi.", "-o", str(saved)).exit_code == 0
    result = _run("restore", str(saved))
    assert result.exit_code == 0, result.output
    assert "doesn't cover portmap, dhcp, upnp" in result.output.replace("\n", " ")
    assert "already like that" in result.output.replace("\n", " ")


def test_diff_does_not_invent_password_changes(quick: FakeAgent, tmp_path: Path) -> None:
    plain, full = tmp_path / "a.json", tmp_path / "b.json"
    assert _run("dump", "-o", str(plain)).exit_code == 0
    assert _run("dump", "--include-secrets", "-o", str(full)).exit_code == 0
    assert _json("diff", str(plain), str(full)) == {"added": {}, "removed": {}, "changed": {}}


def test_backups_are_listed_and_usable_by_name(
    quick: FakeAgent, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HUBCTL_BACKUP_DIR", str(tmp_path / "bk"))
    assert "No snapshots" in _run("backups").output
    assert _run("dump").exit_code == 0
    [entry] = _json("backups")
    assert entry["reason"] == "dump"
    assert _run("restore", Path(entry["path"]).name).exit_code == 0
    assert "dump" in _run("backups").output


class Restart:
    """A clock that only moves when hubctl sleeps, and a hub that, once told to restart,
    doesn't answer between two moments (seconds on that clock)."""

    def __init__(
        self, quick: FakeAgent, monkeypatch: pytest.MonkeyPatch, down: tuple[float, float] = (12, 100)
    ) -> None:
        self.now = 0.0
        self.passwords: list[str | None] = []  # what the hub was asked with after the restart command
        self.not_ready: tuple[float, float] = (0, 0)  # it answers, but only with an error

        def sleep(seconds: float) -> None:
            self.now += max(seconds, 0.01)

        def open_hub(host: str, ctx: Any, *, password: str | None = None, timeout: float = 30) -> DirectHub:
            if quick.commands:
                self.passwords.append(password)
                if down[0] <= self.now < down[1]:
                    raise ConnectionFailed("nothing answers")
                if self.not_ready[0] <= self.now < self.not_ready[1]:
                    raise UspError(7002, "not ready yet")
            return DirectHub(quick, AccessLevel.ADMIN if password else AccessLevel.OPEN)

        monkeypatch.setattr("hubctl.cli.time", Clock(sleep, lambda: self.now))
        monkeypatch.setattr(cli, "open_hub", open_hub)


def test_reboot_wait(quick: FakeAgent, monkeypatch: pytest.MonkeyPatch) -> None:
    hub = Restart(quick, monkeypatch)
    hub.not_ready = (100, 110)
    result = _apply("reboot", "--wait")
    assert result.exit_code == 0, result.output
    assert "The hub is back after 0:01:50" in result.output
    assert quick.commands == [("Device.Reboot()", {})]
    assert hub.passwords
    assert set(hub.passwords) == {None}  # the admin password isn't sent to a hub that is starting


def test_reboot_wait_when_the_hub_never_comes_back(quick: FakeAgent, monkeypatch: pytest.MonkeyPatch) -> None:
    Restart(quick, monkeypatch, down=(12, 1e9))
    quick.commands.append(("Device.Reboot()", {}))
    with pytest.raises(ConnectionFailed, match="hasn't come back after 10 minutes"):
        cli._wait_for_restart(cli.State("h", False, False, 10))


@pytest.mark.parametrize("down", [(0, 0), (12, 17)])  # it never stops answering; one missed check
def test_reboot_wait_when_the_hub_never_goes_away(
    quick: FakeAgent, monkeypatch: pytest.MonkeyPatch, down: tuple[float, float]
) -> None:
    Restart(quick, monkeypatch, down=down)
    quick.commands.append(("Device.Reboot()", {}))
    with pytest.raises(ConnectionFailed, match="doesn't seem to have restarted in the last 10 minutes"):
        cli._wait_for_restart(cli.State("h", False, False, 10))


def test_reboot_wait_goes_by_the_uptime_where_a_hub_shares_it(
    quick: FakeAgent, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("tests.fake_hub.OPEN_VISIBLE", ("Device.DeviceInfo.",))
    Restart(quick, monkeypatch, down=(12, 100))
    quick.commands.append(("Device.Reboot()", {}))
    with pytest.raises(ConnectionFailed, match="doesn't seem to have restarted"):
        cli._wait_for_restart(cli.State("h", False, False, 10))  # up for a day: it only dropped out
    quick.data["Device.DeviceInfo.UpTime"] = "3"
    assert cli._wait_for_restart(cli.State("h", False, False, 10)) == pytest.approx(5, abs=0.1)


# -- known devices and watch ------------------------------------------------------------


def test_known_list_and_forget(quick: FakeAgent) -> None:
    assert _run("known", "baseline").exit_code == 0
    assert len(_json("known", "list")) == len(_json("known")) == 2
    known.save_seen({"02:00:00:00:00:01", "02:00:00:00:00:99"})
    assert _run("known", "forget", "02-00-00-00-00-01").exit_code == 0
    assert known.load_seen() == {"02:00:00:00:00:99"}  # so `watch` reports it again


def test_a_window_with_its_own_appdata_is_pointed_out(
    quick: FakeAgent, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(trust, "in_app_package", lambda: True)
    assert "private copy" not in _run("known", "baseline").output  # HUBCTL_CONFIG_DIR says where
    monkeypatch.setattr("hubctl.cli.os.environ", {})
    assert "private copy" in _capture_warning(monkeypatch)


def _capture_warning(monkeypatch: pytest.MonkeyPatch) -> str:
    from rich.console import Console

    console = Console(file=io.StringIO(), width=300)
    monkeypatch.setattr(cli, "err", console)
    cli._warn_if_private_copy()
    text: str = console.file.getvalue()  # type: ignore[attr-defined]
    return text


@pytest.mark.parametrize("name", ["[/x]", "[bold]tv[/]", "tv \U0001f4fa"])
def test_watch_json_prints_names_as_they_are(
    quick: FakeAgent, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    known.save({})
    quick.data["Device.Hosts.Host.1.HostName"] = name
    result = _run("--json", "watch", "--count", "1")
    assert result.exit_code == 0, result.output
    [event] = [json.loads(line) for line in result.stdout.splitlines()]
    assert name in event["text"]
    assert result.stdout.isascii()


def test_watch_survives_a_hub_that_is_still_starting(
    quick: FakeAgent, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = {"n": 0}
    real = watch.read_state

    def flaky(hub: model.Getter) -> watch.State:
        calls["n"] += 1
        if calls["n"] == 1:
            raise UspError(7002, "Internal error", "Device.Hosts.Host.")
        return real(hub)

    monkeypatch.setattr(watch, "read_state", flaky)
    monkeypatch.setattr("hubctl.cli.time", Clock())
    result = _run("watch", "--count", "2", "--no-new-devices")
    assert result.exit_code == 0, result.output
    assert calls["n"] == 3


# -- the entry point ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("error", "code"),
    [(PermissionError(13, "Permission denied", "x.json"), 1), (HubctlError("odd [/x] text"), 1)],
)
def test_errors_are_one_line_not_a_traceback(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], error: Exception, code: int
) -> None:
    def fail(**_: object) -> None:
        raise error

    monkeypatch.setattr(cli, "app", fail)
    with pytest.raises(SystemExit) as stop:
        cli.run()
    assert stop.value.code == code
    assert "Error:" in capsys.readouterr().err


def test_missing_and_damaged_snapshots(quick: FakeAgent, tmp_path: Path) -> None:
    for args in (["restore", str(tmp_path / "no.json")], ["diff", str(tmp_path / "no.json")]):
        assert isinstance(_run(*args).exception, HubctlError)


# -- what is printed is what the hub said -------------------------------------------------


def test_addresses_are_printed_as_they_are(quick: FakeAgent) -> None:
    # ":AB:" and ":CD:" are emoji names to Rich, and so are ":100:", ":a:" and ":b:"
    quick.data["Device.Hosts.Host.1.PhysAddress"] = "00:AB:12:CD:34:56"
    quick.data["Device.Hosts.Host.1.HostName"] = "cam:on:off :skull:"
    quick.data["Device.IP.Interface.3.IPv6Prefix.1.Prefix"] = "2a00:23c7:ab:100::/56"
    text = _run("devices").stdout
    assert "00:AB:12:CD:34:56" in text
    assert "cam:on:off :skull:" in text
    assert "2a00:23c7:ab:100::/56" in _run("wan").stdout
    assert "Device.Hosts.Host.1.PhysAddress = 00:AB:12:CD:34:56" in _run("get", "Device.Hosts.Host.1.").stdout


@pytest.mark.parametrize(
    "value",
    [
        "plain",
        "C:\\share\\",
        "two\\\\",
        "three\\\\\\",
        "\\",
        "[red]not red[/red]",
        "a\\[bold]b",
        "x[/]",
        "[link=http://example.org]y[/link]\\\\\\",
        ":cd: 00:AB:12:CD:34:56",
        "bell\x07 and \x1b[31mred",
    ],
)
def test_text_from_the_hub_is_never_read_as_markup(value: str) -> None:
    for template in ("{}", "[bold]{}[/]", "{} after", "[bold]{}[/] {} = {}", "{}[red]x[/]"):
        shown = Text.from_markup(template.replace("{}", cli._safe(value)), emoji=False).plain
        plain = template.replace("[bold]", "").replace("[red]", "").replace("[/]", "")
        assert shown == plain.replace("{}", clean(value)), template


def test_a_value_ending_in_a_backslash_is_shown_once(quick: FakeAgent) -> None:
    quick.data["Device.DeviceInfo.ModelName"] = "C:\\share\\"
    assert "Device.DeviceInfo.ModelName = C:\\share\\\n" in _run("get", "Device.DeviceInfo.ModelName").stdout
    assert "C:\\share\\  (192.168.1.254, admin level)" in _run("status").stdout


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ("cam[/", "cam]"),
        ("media-server [x", "y] media-server"),
        ("a[link", "b]click"),
        ("ends with a backslash\\", "[bold]y"),
        ("[", "/]"),
        ("\\", "\\[red]"),
        ("[bold", " red]"),
        ("a\\[1]", "[2\\"),
    ],
)
def test_two_values_never_make_a_tag_between_them(first: str, second: str) -> None:
    """Escaped one at a time, `cam[/` and `cam]` were each left as they were, and on one line
    they read as a closing tag: a traceback, or text that vanished."""
    for template in ("[yellow]~ k: {a} -> {b}[/]", "{a}{b}", "{a}: {b}", "[bold]{a}[/]{b}[dim] x[/]"):
        markup = template.replace("{a}", cli._safe(first)).replace("{b}", cli._safe(second))
        plain = re.sub(r"\[/?[a-z]*\]", "", template).replace("{a}", first).replace("{b}", second)
        assert Text.from_markup(markup, emoji=False).plain == plain, template


def test_a_warning_from_inside_hubctl_is_one_cleaned_line(capsys: pytest.CaptureFixture[str]) -> None:
    """Python's own handler printed the text as it was, and part of it comes from the hub."""
    package = logging.getLogger("hubctl")
    before = (list(package.handlers), package.propagate)
    try:
        cli._own_warnings()
        cli._own_warnings()  # once, however often it is asked for
        logging.getLogger("hubctl.transport").warning("left behind: %s", "row\x1b]0;x\x07 [bold]7[/]")
    finally:
        package.handlers[:], package.propagate = before
    shown = capsys.readouterr().err
    assert shown == "Warning: left behind: row ]0;x  [bold]7[/]\n"


def test_json_stays_json_when_colour_is_forced(quick: FakeAgent, monkeypatch: pytest.MonkeyPatch) -> None:
    # FORCE_COLOR or TTY_COMPATIBLE=1 makes Rich colour its output even into a pipe
    forced = Console(force_terminal=True, color_system="standard", legacy_windows=False, emoji=False)
    monkeypatch.setattr(cli, "out", forced)
    result = _run("--json", "devices", "--all")
    assert "\x1b" not in result.stdout
    assert [d["ip_address"] for d in json.loads(result.stdout)] == ["192.168.1.10", "192.168.1.20"]


def test_in_a_pipe_a_table_row_is_one_line(quick: FakeAgent) -> None:
    name = "the-media-server-in-the-cupboard-under-the-stairs " * 3
    quick.data["Device.Hosts.Host.1.HostName"] = name
    quick.data["Device.Hosts.Host.1.X_BT-COM_DeviceType"] = "Computer"
    rows = [line for line in _run("devices").stdout.splitlines() if "192.168.1.10" in line]
    assert len(rows) == 1
    for cell in (name.strip(), "02:00:00:00:00:01", "Computer", "port 1"):
        assert cell in rows[0]


@pytest.mark.parametrize("width", [20, 40, 56, 80])
def test_a_narrow_window_never_cuts_an_address(
    quick: FakeAgent, monkeypatch: pytest.MonkeyPatch, width: int
) -> None:
    for n, last in enumerate((10, 100, 101, 11, 110), start=1):
        quick.data.update(
            {
                f"Device.Hosts.Host.{n}.HostName": f"device number {n} with a long name",
                f"Device.Hosts.Host.{n}.IPAddress": f"192.168.1.{last}",
                f"Device.Hosts.Host.{n}.PhysAddress": f"06:00:00:00:00:{n:02x}",  # a private one: marked *
                f"Device.Hosts.Host.{n}.Active": "true",
                f"Device.Hosts.Host.{n}.Layer1Interface": "Device.Ethernet.Interface.1.",
            }
        )
    window = Console(force_terminal=True, width=width, color_system=None, legacy_windows=False, emoji=False)
    monkeypatch.setattr(cli, "out", window)
    text = _run("devices").stdout
    for n, last in enumerate((10, 100, 101, 11, 110), start=1):
        assert f"192.168.1.{last} " in text
        assert f"06:00:00:00:00:{n:02x} *" in text
        assert f"number {n}" in text
    assert text.count("port 1") == 5


# -- the command line ---------------------------------------------------------------------


def test_options_for_every_command_go_first(quick: FakeAgent) -> None:
    assert "before the command" in _run("--help").stdout
    assert _run("devices", "--json").exit_code == 2
    assert _json("devices")[0]["ip_address"] == "192.168.1.10"


def test_usage_lines_name_arguments_in_plain_words(quick: FakeAgent) -> None:
    for args, words in (
        (["restore"], ["SNAPSHOT"]),
        (["diff"], ["OLD", "NEW"]),
        (["wifi", "guest"], ["on|off"]),
        (["portmap", "delete"], ["N"]),
        (["known", "add"], ["MAC"]),
    ):
        usage = _run(*args, "--help").stdout.splitlines()[1]
        # The brackets Typer puts round an argument differ from version to version: go by the word.
        for word in words:
            assert re.search(rf"(?<!\w){re.escape(word)}(?!\w)", usage), usage


def test_the_host_is_trimmed(quick: FakeAgent) -> None:
    assert "(192.168.1.254, admin level)" in _run("--host", " 192.168.1.254 ", "status").stdout


def test_open_with_an_admin_command_says_what_to_do(quick: FakeAgent) -> None:
    result = _run("--open", "devices")
    assert isinstance(result.exception, NotLoggedIn)
    assert "--open" in str(result.exception)
    assert "hubctl login" not in str(result.exception)


def test_known_as_json_without_a_list_is_an_empty_list(quick: FakeAgent) -> None:
    assert _json("known") == []
    assert _json("known", "list") == []


def test_arguments_reach_the_hub_as_typed(
    quick: FakeAgent, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    """On Windows Typer would rewrite `$$`, `%%`, `~` and wildcards before hubctl saw them."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "a.py").write_text("")
    typed = "Pa$$w0rd 100%% ~ *.py %PATH% $HOME"
    argv = ["hubctl", "--json", "set", "Device.WiFi.SSID.1.SSID", typed, "--allow-sensitive"]
    monkeypatch.setattr(sys, "argv", argv)
    with pytest.raises(SystemExit) as stop:
        cli.run()
    assert stop.value.code == 0
    assert json.loads(capsys.readouterr().out)["changes"][0]["params"] == {"SSID": typed}


def test_a_path_may_start_with_a_tilde(
    quick: FakeAgent, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    assert _run("dump", "-o", "~/hub.json").exit_code == 0
    assert (tmp_path / "hub.json").exists()
    assert _run("diff", "~/hub.json", "~/hub.json").exit_code == 0


class _ClosedPipe(io.StringIO):
    def flush(self) -> None:
        raise OSError(errno.EINVAL, "Invalid argument")


@pytest.mark.parametrize("error", [BrokenPipeError(errno.EPIPE, "Broken pipe"), OSError(errno.EINVAL, "x")])
def test_a_reader_that_goes_away_is_a_quiet_exit(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], error: OSError
) -> None:
    """`hubctl get Device. | head -1`: Windows calls the closed pipe "Invalid argument"."""

    def fail(**_: object) -> None:
        raise error

    pointed: list[int] = []
    monkeypatch.setattr(cli, "app", fail)
    monkeypatch.setattr(os, "dup2", lambda fd, fd2: pointed.append(fd2))
    monkeypatch.setattr(sys, "stdout", _ClosedPipe())
    with pytest.raises(SystemExit) as stop:
        cli.run()
    assert stop.value.code == 1
    assert capsys.readouterr().err == ""


def test_text_that_is_not_unicode_is_one_line(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Bytes on a Linux command line that aren't UTF-8 reach Python as lone surrogates."""

    def fail(**_: object) -> None:
        "caf\udce9".encode()

    monkeypatch.setattr(cli, "app", fail)
    with pytest.raises(SystemExit) as stop:
        cli.run()
    logging.getLogger("hubctl").handlers.clear()
    logging.getLogger("hubctl").propagate = True
    assert stop.value.code == 1
    assert capsys.readouterr().err.startswith("Error: text that can't be read or sent as Unicode")


def test_invalid_argument_from_a_file_is_still_reported(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def fail(**_: object) -> None:
        raise OSError(errno.EINVAL, "Invalid argument", "a:b?.json")

    monkeypatch.setattr(cli, "app", fail)
    with pytest.raises(SystemExit) as stop:
        cli.run()
    assert stop.value.code == 1
    assert "a:b?.json" in capsys.readouterr().err


# -- what is said first, and a change that is none ----------------------------------------------


def test_ping_checks_the_host_before_it_says_anything(quick: FakeAgent) -> None:
    result = _run("ping", "not a host")
    assert result.exit_code == 2
    assert "Pinging" not in result.output
    assert "not a host name or address" in " ".join(result.output.split())


@pytest.mark.parametrize("command", [["ping", "example.org"], ["watch", "--count", "1"]])
def test_not_logged_in_comes_before_the_first_line(
    quick: FakeAgent, monkeypatch: pytest.MonkeyPatch, command: list[str]
) -> None:
    monkeypatch.setattr("hubctl.credentials.get_password", lambda host: None)
    result = _run(*command)
    assert isinstance(result.exception, NotLoggedIn)
    assert result.output == ""  # no "Pinging...", no "Watching..."


def test_set_to_the_value_the_hub_has_is_no_change(quick: FakeAgent) -> None:
    path = "Device.UPnP.Device.Enable"
    assert quick.data[path] == "1"
    same = _run("set", path, "1")
    assert same.exit_code == 0, same.output
    assert "Nothing to change" in same.output
    assert _json("set", path, "1") == {"applied": False, "plan_id": None, "changes": []}
    other = _json("set", path, "0")
    assert other["plan_id"]
    assert len(other["changes"]) == 1


def test_dump_counts_one_parameter_as_one(quick: FakeAgent, tmp_path: Path) -> None:
    one = _run("dump", "-o", str(tmp_path / "one.json"), "--path", "Device.UPnP.Device.Enable")
    assert one.exit_code == 0, one.output
    assert "Saved 1 parameter (" in one.output


def test_known_add_without_a_name_ends_with_the_address(quick: FakeAgent) -> None:
    assert _run("known", "baseline").exit_code == 0
    added = _run("known", "add", "02-00-00-00-00-99")
    assert added.exit_code == 0, added.output
    assert added.output == "Known: 02:00:00:00:00:99\n"
