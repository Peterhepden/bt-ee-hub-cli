from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner, Result

from hubctl import cli, credentials
from hubctl.errors import CertificateNotPinned, ConnectionFailed, InvalidChange, NotLoggedIn
from tests.clock import Clock
from tests.fake_hub import FakeAgent

runner = CliRunner()


def _apply(args: list[str]) -> Result:
    """Dry run, then apply with the plan ID it showed (the reviewed-plan flow)."""
    dry = runner.invoke(cli.app, ["--json", *args])
    assert dry.exit_code == 0, dry.output
    plan_id = json.loads(dry.stdout)["plan_id"]
    return runner.invoke(cli.app, [*args, "--apply", "--plan", plan_id])


def test_status_open_level(wired: dict[str, Any]) -> None:
    result = runner.invoke(cli.app, ["status"])
    assert result.exit_code == 0, result.output
    assert "Smart Hub TEST" in result.output
    assert "r0.0.0-TEST" in result.output
    assert "Uptime    -" in result.output  # the public level gives the model and firmware, nothing else
    assert "hubctl login" in result.output


def test_status_as_admin(wired: dict[str, Any]) -> None:
    wired["password"] = "secret"
    result = runner.invoke(cli.app, ["status"])
    assert result.exit_code == 0, result.output
    assert "1 day, 2:03:04" in result.output
    assert "br-lan" in result.output


def test_status_json_as_admin(wired: dict[str, Any]) -> None:
    wired["password"] = "secret"
    result = runner.invoke(cli.app, ["--json", "status"])
    data = json.loads(result.stdout)
    assert data["level"] == "admin"
    assert data["device"]["model"] == "Smart Hub TEST"
    assert [i["name"] for i in data["interfaces"]] == ["br-lan", "wan"]


def test_devices_needs_login(wired: dict[str, Any]) -> None:
    result = runner.invoke(cli.app, ["devices"])
    assert isinstance(result.exception, NotLoggedIn)


def test_devices_shows_only_connected_by_default(wired: dict[str, Any]) -> None:
    wired["password"] = "secret"
    result = runner.invoke(cli.app, ["--json", "devices"])
    assert [d["name"] for d in json.loads(result.stdout)] == ["media-server"]
    result = runner.invoke(cli.app, ["--json", "devices", "--all"])
    assert len(json.loads(result.stdout)) == 2


def test_open_flag_ignores_stored_password(wired: dict[str, Any], agent: FakeAgent) -> None:
    wired["password"] = "secret"
    result = runner.invoke(cli.app, ["--open", "status"])
    assert result.exit_code == 0
    assert agent.requests[-1][0] == "open"


def test_portmap_list(wired: dict[str, Any]) -> None:
    wired["password"] = "secret"
    result = runner.invoke(cli.app, ["--json", "portmap", "list"])
    assert result.exit_code == 0, result.output
    rules = json.loads(result.stdout)
    assert [(r["index"], r["internal_client"], r["internal_port"]) for r in rules] == [
        (1, "192.168.1.10", 32400),
        (4, "192.168.1.99", 41641),
    ]


def test_get_raw_paths(wired: dict[str, Any]) -> None:
    result = runner.invoke(cli.app, ["get", "Device.DeviceInfo.ModelName"])
    assert result.stdout.strip() == "Device.DeviceInfo.ModelName = Smart Hub TEST"


def test_instances(wired: dict[str, Any]) -> None:
    wired["password"] = "secret"
    result = runner.invoke(cli.app, ["instances", "Device.NAT.PortMapping.", "--first-level"])
    assert result.stdout.split() == ["Device.NAT.PortMapping.1.", "Device.NAT.PortMapping.4."]


def test_login_stores_password_only_after_it_works(wired: dict[str, Any]) -> None:
    result = runner.invoke(cli.app, ["login"], input="secret\n")
    assert result.exit_code == 0, result.output
    assert wired["password"] == "secret"
    assert "secret" not in result.output


# -- 0.2.0 to 0.4.0 commands -----------------------------------------------------


def test_dump_redacts_and_diff_finds_changes(
    wired: dict[str, Any], agent: FakeAgent, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wired["password"] = "secret"
    monkeypatch.setenv("HUBCTL_BACKUP_DIR", str(tmp_path / "bk"))
    result = runner.invoke(cli.app, ["dump"])
    assert result.exit_code == 0, result.output
    [saved] = list((tmp_path / "bk").glob("*-dump.json"))
    text = saved.read_text(encoding="utf-8")
    assert "correct horse" not in text
    assert "<redacted>" in text

    agent.data["Device.WiFi.SSID.1.SSID"] = "CHANGED"
    diff = runner.invoke(cli.app, ["--json", "diff", str(saved)])
    assert diff.exit_code == 0, diff.output
    assert json.loads(diff.stdout)["changed"] == {"Device.WiFi.SSID.1.SSID": ["TEST-NET", "CHANGED"]}


def test_ls_browses_and_redacts(wired: dict[str, Any]) -> None:
    wired["password"] = "secret"
    result = runner.invoke(cli.app, ["ls", "Device.WiFi.AccessPoint.1.Security"])
    assert result.exit_code == 0, result.output
    assert "X_BT-COM_KeyPassphrase = <redacted>" in result.stdout
    top = runner.invoke(cli.app, ["ls", "Device.NAT"])
    assert "Device.NAT.PortMapping.{i}." in top.stdout


def test_wifi(wired: dict[str, Any]) -> None:
    wired["password"] = "secret"
    result = runner.invoke(cli.app, ["--json", "wifi"])
    main, guest = json.loads(result.stdout)
    assert (main["ssid"], main["band"], main["channel"], main["clients"]) == ("TEST-NET", "2.4GHz", 11, 3)
    assert (guest["name"], guest["enabled"], guest["access_point"]) == ("guest_2G", False, 2)


def test_writes_are_dry_runs_without_apply(wired: dict[str, Any], agent: FakeAgent) -> None:
    wired["password"] = "secret"
    before = dict(agent.data)
    result = runner.invoke(cli.app, ["portmap", "add", "web", "--port", "8443", "--to", "192.168.1.10:443"])
    assert result.exit_code == 0, result.output
    assert "ExternalPort = 8443" in result.stdout
    assert "Dry run" in result.output
    assert agent.data == before


def test_apply_backs_up_first_then_verifies(
    wired: dict[str, Any], agent: FakeAgent, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wired["password"] = "secret"
    monkeypatch.setenv("HUBCTL_BACKUP_DIR", str(tmp_path / "bk"))
    monkeypatch.setattr("hubctl.changes.time", Clock())
    result = _apply(["upnp", "off"])
    assert result.exit_code == 0, result.output
    assert "Done and verified" in result.stdout
    [backup] = list((tmp_path / "bk").glob("*-before-change.json"))
    assert json.loads(backup.read_text(encoding="utf-8"))["params"]["Device.UPnP.Device.Enable"] == "1"
    assert agent.data["Device.UPnP.Device.Enable"] == "0"

    again = runner.invoke(cli.app, ["upnp", "off"])
    assert "already like that" in again.output


def test_apply_needs_the_reviewed_plan_id(
    wired: dict[str, Any], agent: FakeAgent, monkeypatch: pytest.MonkeyPatch
) -> None:
    wired["password"] = "secret"
    monkeypatch.setattr("hubctl.changes.time", Clock())
    bare = runner.invoke(cli.app, ["upnp", "off", "--apply"])
    assert isinstance(bare.exception, InvalidChange)
    assert "--plan" in str(bare.exception)
    wrong = runner.invoke(cli.app, ["upnp", "off", "--apply", "--plan", "deadbeef"])
    assert isinstance(wrong.exception, InvalidChange)
    assert "nothing was changed" in str(wrong.exception)
    assert agent.data["Device.UPnP.Device.Enable"] == "1"

    dry = runner.invoke(cli.app, ["upnp", "off"])
    assert "--apply --plan" in dry.output
    plan_id = json.loads(runner.invoke(cli.app, ["--json", "upnp", "off"]).stdout)["plan_id"]
    agent.data["Device.UPnP.Device.Enable"] = "0"  # the hub changes after the review...
    stale = runner.invoke(cli.app, ["upnp", "on", "--apply", "--plan", plan_id])
    assert isinstance(stale.exception, InvalidChange)  # ...so the old id no longer fits


def test_delete_stale_upnp(wired: dict[str, Any], agent: FakeAgent, monkeypatch: pytest.MonkeyPatch) -> None:
    wired["password"] = "secret"
    monkeypatch.setattr("hubctl.changes.time", Clock())
    result = _apply(["portmap", "delete", "--stale-upnp"])
    assert result.exit_code == 0, result.output
    assert not any(k.startswith("Device.NAT.PortMapping.4.") for k in agent.data)
    assert "Device.NAT.PortMapping.1.Enable" in agent.data


def test_writes_need_login(wired: dict[str, Any]) -> None:
    result = runner.invoke(cli.app, ["set", "Device.UPnP.Device.Enable", "false", "--apply"])
    assert isinstance(result.exception, NotLoggedIn)


def test_invalid_change_message(wired: dict[str, Any]) -> None:
    wired["password"] = "secret"
    result = runner.invoke(cli.app, ["portmap", "add", "x", "--port", "32400", "--to", "192.168.1.10"])
    assert isinstance(result.exception, InvalidChange)
    assert "clashes with rule #1" in str(result.exception)


def test_watch_reports_changes(
    wired: dict[str, Any], agent: FakeAgent, monkeypatch: pytest.MonkeyPatch
) -> None:
    wired["password"] = "secret"
    sleeps: list[float] = []

    def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        agent.data["Device.Hosts.Host.2.Active"] = "1"  # the laptop connects between polls

    monkeypatch.setattr("hubctl.cli.time", Clock(fake_sleep))
    result = runner.invoke(cli.app, ["--json", "watch", "--interval", "5", "--count", "2"])
    assert result.exit_code == 0, result.output
    [event] = [json.loads(line) for line in result.stdout.splitlines()]
    assert event["kind"] == "device-joined"
    assert "laptop" in event["text"]
    assert sleeps == [5]


def test_wifi_guest_and_dhcp_and_log(
    wired: dict[str, Any], agent: FakeAgent, monkeypatch: pytest.MonkeyPatch
) -> None:
    wired["password"] = "secret"
    monkeypatch.setattr("hubctl.changes.time", Clock())
    plan = runner.invoke(cli.app, ["wifi", "guest", "on"])
    assert plan.exit_code == 0, plan.output
    assert "Device.WiFi.AccessPoint.2." in plan.stdout
    assert agent.data["Device.WiFi.SSID.2.Enable"] == "0"

    listing = runner.invoke(cli.app, ["--json", "dhcp", "list"])
    assert json.loads(listing.stdout)["reservations"][0]["ip"] == "192.168.1.10"
    reserve = _apply(["dhcp", "reserve", "laptop"])
    assert reserve.exit_code == 0, reserve.output
    assert agent.data["Device.DHCPv4.Server.Pool.1.StaticAddress.2.Yiaddr"] == "192.168.1.20"

    log = runner.invoke(cli.app, ["log", "--severity", "error"])
    assert log.exit_code == 0, log.output
    assert "Broadband disconnected" in log.stdout
    assert "Radar" not in log.stdout


def test_reboot_needs_apply(wired: dict[str, Any], agent: FakeAgent) -> None:
    wired["password"] = "secret"
    dry = runner.invoke(cli.app, ["reboot"])
    assert "Dry run" in dry.output
    assert agent.commands == []
    real = _apply(["reboot"])
    assert real.exit_code == 0, real.output
    assert agent.commands == [("Device.Reboot()", {})]


# -- 0.5.0: hardening and new commands ---------------------------------------------------


def test_get_redacts_secrets_unless_asked(wired: dict[str, Any]) -> None:
    wired["password"] = "secret"
    path = "Device.WiFi.AccessPoint.1.Security.X_BT-COM_KeyPassphrase"
    hidden = runner.invoke(cli.app, ["get", path])
    assert "correct horse" not in hidden.stdout
    assert "<redacted>" in hidden.stdout
    shown = runner.invoke(cli.app, ["get", path, "--show-secrets"])
    assert "correct horse battery staple" in shown.stdout


@pytest.mark.parametrize("name", ["evil[/]", "[/red]x", "x\x1b[2Jy", "a[bold]b"])
def test_hostile_device_names_are_printed_literally(
    wired: dict[str, Any], agent: FakeAgent, name: str
) -> None:
    wired["password"] = "secret"
    agent.data["Device.Hosts.Host.1.HostName"] = name
    result = runner.invoke(cli.app, ["devices"])
    assert result.exit_code == 0, result.output
    assert "\x1b" not in result.stdout
    if "\x1b" not in name:
        assert name in result.stdout  # shown as typed, not swallowed as markup


def test_nothing_is_pinned_silently(
    broker: object, agent: FakeAgent, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A stored password, so the run gets as far as the certificate check (CI has no keyring).
    monkeypatch.setattr(credentials, "get_password", lambda host: "secret")
    result = runner.invoke(cli.app, ["--host", "127.0.0.1", "status"])
    assert isinstance(result.exception, CertificateNotPinned)


def test_set_refuses_sensitive_paths_without_the_flag(wired: dict[str, Any]) -> None:
    wired["password"] = "secret"
    result = runner.invoke(cli.app, ["set", "Device.DHCPv4.Server.Pool.1.DNSServers", "6.6.6.6"])
    assert isinstance(result.exception, InvalidChange)
    ok = runner.invoke(
        cli.app, ["set", "Device.DHCPv4.Server.Pool.1.DNSServers", "1.1.1.1", "--allow-sensitive"]
    )
    assert ok.exit_code == 0, ok.output


def test_portmap_list_shows_pinholes(wired: dict[str, Any]) -> None:
    wired["password"] = "secret"
    data = json.loads(runner.invoke(cli.app, ["--json", "pinholes"]).stdout)
    holes = {(p["kind"], p["dest_port"], p["expired"]) for p in data}
    assert holes == {("NAT-PMP", 41641, False), ("PCP", 51413, True)}
    table = runner.invoke(cli.app, ["portmap", "list"])
    assert "NAT-PMP" in table.stdout
    assert "expired" in table.stdout


def test_audit_init_then_audit(wired: dict[str, Any], agent: FakeAgent, isolated_config: Path) -> None:
    wired["password"] = "secret"
    missing = runner.invoke(cli.app, ["audit"])
    assert "audit --init" in str(missing.exception)
    init = runner.invoke(cli.app, ["audit", "--init"])
    assert init.exit_code == 0, init.output
    text = (isolated_config / "policy.toml").read_text(encoding="utf-8")
    assert 'to = "192.168.1.10"' in text
    assert "upnp = true" in text
    # The forward a device opened by itself is pointed out, on screen and in the file.
    assert "Look at this one: port_map_UDP_41641: UDP 41641 -> 192.168.1.99" in init.stderr.replace("\n", " ")
    assert "# a device opened this one itself (UPnP)" in text

    result = runner.invoke(cli.app, ["--json", "audit"])
    report = json.loads(result.stdout)
    failed = {(f["check"], f["text"].split(":")[0]) for f in report["findings"] if f["status"] == "fail"}
    # the live NAT-PMP pinhole fails; the open guest network fails only if it broadcasts (it's off)
    assert failed == {("pinholes", "open pinhole a LAN device made itself")}
    assert result.exit_code == 1
    warned = [f["text"] for f in report["findings"] if f["status"] == "warn"]
    assert any("stale pinhole" in w for w in warned)
    table = runner.invoke(cli.app, ["audit"])
    assert "FAIL" in table.output
    assert "[red]" not in table.output  # styled, not printed as markup

    agent.data["Device.WiFi.SSID.2.Enable"] = "1"  # the open guest network starts broadcasting
    agent.data["Device.WiFi.AccessPoint.2.Enable"] = "1"
    agent.data["Device.DHCPv4.Server.Pool.1.DNSServers"] = "6.6.6.6"  # and someone changes DNS
    report = json.loads(runner.invoke(cli.app, ["--json", "audit"]).stdout)
    checks = {f["check"] for f in report["findings"] if f["status"] == "fail"}
    assert {"open_wifi", "dns_servers", "pinholes"} <= checks


def test_known_devices_and_new_device_flag(wired: dict[str, Any], agent: FakeAgent) -> None:
    wired["password"] = "secret"
    base = runner.invoke(cli.app, ["known", "baseline"])
    assert base.exit_code == 0, base.output
    assert "2 added" in base.output
    agent.data.update(
        {
            "Device.Hosts.Host.3.HostName": "stranger",
            "Device.Hosts.Host.3.IPAddress": "192.168.1.77",
            "Device.Hosts.Host.3.PhysAddress": "02:00:00:00:00:77",
            "Device.Hosts.Host.3.Active": "1",
        }
    )
    listed = json.loads(runner.invoke(cli.app, ["--json", "devices"]).stdout)
    assert {d["name"]: d["new"] for d in listed} == {"media-server": False, "stranger": True}
    runner.invoke(cli.app, ["known", "add", "02-00-00-00-00-77", "--name", "stranger"])
    listed = json.loads(runner.invoke(cli.app, ["--json", "devices"]).stdout)
    assert not any(d["new"] for d in listed)


def test_watch_reports_new_devices_and_pinholes(
    wired: dict[str, Any], agent: FakeAgent, monkeypatch: pytest.MonkeyPatch
) -> None:
    wired["password"] = "secret"
    runner.invoke(cli.app, ["known", "baseline"])

    def fake_sleep(seconds: float) -> None:
        agent.data.update(
            {
                "Device.Hosts.Host.3.HostName": "stranger",
                "Device.Hosts.Host.3.IPAddress": "192.168.1.77",
                "Device.Hosts.Host.3.PhysAddress": "02:00:00:00:00:77",
                "Device.Hosts.Host.3.Active": "1",
                "Device.Firewall.Chain.2.Rule.3.Description": "NAT-PMP 3389 tcp",
                "Device.Firewall.Chain.2.Rule.3.DestIP": "192.168.1.77",
                "Device.Firewall.Chain.2.Rule.3.DestPort": "3389",
                "Device.Firewall.Chain.2.Rule.3.Protocol": "6",
                "Device.Firewall.Chain.2.Rule.3.Enable": "1",
                "Device.Firewall.Chain.2.Rule.3.ExpiryDate": "9999-12-31T23:59:59Z",
            }
        )

    monkeypatch.setattr("hubctl.cli.time", Clock(fake_sleep))
    result = runner.invoke(cli.app, ["--json", "watch", "--interval", "5", "--count", "2"])
    assert result.exit_code == 0, result.output
    kinds = [json.loads(line)["kind"] for line in result.stdout.splitlines()]
    assert sorted(kinds) == ["device-joined", "device-new", "pinhole-added"]


def test_watch_backs_off_and_gives_up(wired: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    wired["password"] = "secret"
    attempts: list[float] = []

    def never(state: cli.State, *, need_admin: bool = False) -> object:
        raise ConnectionFailed("disconnected before the login finished")

    monkeypatch.setattr(cli, "_connect", never)
    monkeypatch.setattr("hubctl.cli.time", Clock(attempts.append))
    result = runner.invoke(cli.app, ["watch", "--interval", "30", "--max-failures", "5"])
    assert isinstance(result.exception, ConnectionFailed)
    assert "gave up after 5" in str(result.exception)
    assert attempts == [30, 60, 120, 240]  # doubling, and no fifth login attempt


def test_restore_puts_forwards_and_reservations_back(
    wired: dict[str, Any], agent: FakeAgent, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wired["password"] = "secret"
    monkeypatch.setattr("hubctl.changes.time", Clock())
    monkeypatch.setenv("HUBCTL_BACKUP_DIR", str(tmp_path / "bk"))
    snap = tmp_path / "before.json"
    assert runner.invoke(cli.app, ["--host", "127.0.0.1", "dump", "-o", str(snap)]).exit_code == 0
    # things go wrong: the Plex forward is deleted, UPnP is switched off, a reservation added
    for key in [k for k in agent.data if k.startswith("Device.NAT.PortMapping.1.")]:
        del agent.data[key]
    agent.data["Device.UPnP.Device.Enable"] = "0"
    agent.data["Device.DHCPv4.Server.Pool.1.StaticAddress.2.Enable"] = "1"
    agent.data["Device.DHCPv4.Server.Pool.1.StaticAddress.2.Chaddr"] = "02:00:00:00:00:99"
    agent.data["Device.DHCPv4.Server.Pool.1.StaticAddress.2.Yiaddr"] = "192.168.1.99"

    args = ["--host", "127.0.0.1", "restore", str(snap), "--only", "portmap,dhcp,upnp"]
    dry = runner.invoke(cli.app, ["--json", *args])
    assert dry.exit_code == 0, dry.output
    plan = json.loads(dry.stdout)
    assert [c["kind"] for c in plan["changes"]] == ["delete", "add", "set"]
    done = runner.invoke(cli.app, [*args, "--apply", "--plan", plan["plan_id"]])
    assert done.exit_code == 0, done.output
    assert agent.data["Device.UPnP.Device.Enable"] == "1"
    assert not any(k.startswith("Device.DHCPv4.Server.Pool.1.StaticAddress.2.") for k in agent.data)
    plex = [k for k, v in agent.data.items() if k.endswith(".InternalClient") and v == "192.168.1.10"]
    assert plex, "the Plex forward was re-added"
    again = runner.invoke(cli.app, [*args])
    assert "already like that" in again.output


def test_restore_refuses_another_hubs_snapshot(wired: dict[str, Any], tmp_path: Path) -> None:
    wired["password"] = "secret"
    snap = tmp_path / "before.json"
    runner.invoke(cli.app, ["--host", "10.9.9.9", "dump", "-o", str(snap)])
    result = runner.invoke(cli.app, ["restore", str(snap)])
    assert isinstance(result.exception, InvalidChange)
