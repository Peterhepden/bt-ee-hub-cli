from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from hubctl import cli, snapshot
from hubctl.errors import SnapshotError
from hubctl.usp import ObjectResult
from tests.fake_hub import FakeAgent

runner = CliRunner()


class StubHub:
    def __init__(self, flat: dict[str, str]) -> None:
        self.flat = flat

    def get(self, *paths: str) -> list[ObjectResult]:
        out: dict[str, dict[str, str]] = {}
        for k, v in self.flat.items():
            if any(k.startswith(p) for p in paths):
                obj, _, name = k.rpartition(".")
                out.setdefault(obj + ".", {})[name] = v
        return [ObjectResult(p, params) for p, params in out.items()]


FLAT = {
    "Device.DeviceInfo.ModelName": "Hub",
    "Device.DeviceInfo.SoftwareVersion": "r1",
    "Device.DeviceInfo.UpTime": "10",
    "Device.WiFi.AccessPoint.1.Security.X_BT-COM_KeyPassphrase": "hunter2",
    "Device.WiFi.AccessPoint.1.Security.ModeEnabled": "WPA2-Personal",
    "Device.PPP.Interface.1.Password": "",
    "Device.Hosts.HostNumberOfEntries": "2",
    "Device.Hosts.Host.1.HostName": "a",
    "Device.Hosts.Host.2.HostName": "b",
    "Device.Hosts.Host.2.IPv4Address.1.IPAddress": "192.168.1.2",
}


@pytest.mark.parametrize(
    ("path", "secret"),
    [
        ("Device.WiFi.AccessPoint.1.Security.X_BT-COM_KeyPassphrase", True),
        ("Device.WiFi.AccessPoint.1.Security.PreSharedKey", True),
        ("Device.UserInterface.X_BT-COM_GUIPassword", True),
        ("Device.WiFi.AccessPoint.1.Accounting.Secret", True),
        ("Device.WiFi.AccessPoint.1.WPS.PIN", True),
        ("Device.UPA.Interface.1.EncryptionKey", True),
        ("Device.Routing.Babel.MACKeySet.1.MACKey.1.KeyValue", True),
        ("Device.L2TPv3.Tunnel.1.Interface.1.Cookie", True),
        ("Device.WiFi.AccessPoint.1.WPS.X_EXAMPLE_Pin", True),
        ("Device.WiFi.AccessPoint.1.WPS.X_EXAMPLE_PINCode", True),
        ("Device.WiFi.AccessPoint.1.Security.X_EXAMPLE_wpa_key", True),
        ("Device.Users.User.1.X_EXAMPLE_Passcode", True),
        ("Device.Users.User.1.X_EXAMPLE_Passwd", True),
        ("Device.Users.User.1.X_EXAMPLE_AdminPwd", True),
        ("Device.WiFi.AccessPoint.1.Security.ModeEnabled", False),
        ("Device.WiFi.AccessPoint.1.Security.RekeyingInterval", False),
        ("Device.Hosts.Host.1.Pinned", False),
        ("Device.Hosts.Host.1.HostName", False),
        ("Device.Hosts.Host.1.X_BT-COM_UserHostName", False),
        ("Device.DHCPv6.Server.Pool.1.UserClassID", False),
        ("Device.Cellular.Interface.1.USIM.PINCheck", False),
        ("Device.UserInterface.PasswordRequired", False),
        ("Device.UserInterface.PasswordUserSelectable", False),
    ],
)
def test_is_secret(path: str, secret: bool) -> None:
    assert snapshot.is_secret(path) is secret


@pytest.mark.parametrize(
    "ending", ["Required", "Enable", "Enabled", "Supported", "Selectable", "Interval", "Length", "Status"]
)
def test_a_name_that_only_says_something_about_a_secret_is_shown(ending: str) -> None:
    assert not snapshot.is_secret(f"Device.Users.User.1.X_EXAMPLE_Password{ending}")
    assert snapshot.is_secret(f"Device.Users.User.1.X_EXAMPLE_{ending}Password")


def test_take_redacts_secrets_by_default() -> None:
    snap = snapshot.take(StubHub(FLAT), "hub")
    assert snap.redacted is True
    assert snap.params["Device.WiFi.AccessPoint.1.Security.X_BT-COM_KeyPassphrase"] == snapshot.REDACTED
    assert snap.params["Device.PPP.Interface.1.Password"] == ""  # nothing to hide
    assert snap.model == "Hub"
    assert snap.firmware == "r1"
    full = snapshot.take(StubHub(FLAT), "hub", include_secrets=True)
    assert full.params["Device.WiFi.AccessPoint.1.Security.X_BT-COM_KeyPassphrase"] == "hunter2"


def test_save_load_roundtrip(tmp_path: Path) -> None:
    snap = snapshot.take(StubHub(FLAT), "hub")
    path = snapshot.save(snap, tmp_path / "s.json")
    assert snapshot.load(path) == snap


def test_load_rejects_other_json(tmp_path: Path) -> None:
    path = tmp_path / "x.json"
    path.write_text('{"a": 1}', encoding="utf-8")
    with pytest.raises(ValueError, match="not a hubctl snapshot"):
        snapshot.load(path)


def test_backup_dir_override(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HUBCTL_BACKUP_DIR", str(tmp_path / "bk"))
    path = snapshot.save_backup(snapshot.take(StubHub(FLAT), "192.168.1.254"), reason="test")
    assert path.parent == tmp_path / "bk"
    assert path.name.startswith("192.168.1.254-")
    assert path.name.endswith("-test.json")


def test_diff_ignores_volatile_values_unless_asked() -> None:
    old = dict(FLAT)
    new = dict(FLAT, **{"Device.DeviceInfo.UpTime": "99", "Device.Hosts.Host.1.HostName": "renamed"})
    del new["Device.Hosts.Host.2.HostName"]
    new["Device.Hosts.Host.3.HostName"] = "c"
    d = snapshot.diff(old, new)
    assert d.changed == {"Device.Hosts.Host.1.HostName": ("a", "renamed")}
    assert d.removed == {"Device.Hosts.Host.2.HostName": "b"}
    assert d.added == {"Device.Hosts.Host.3.HostName": "c"}
    assert "Device.DeviceInfo.UpTime" in snapshot.diff(old, new, include_volatile=True).changed
    assert not snapshot.diff(old, old)


@pytest.mark.parametrize(
    "path",
    [
        "Device.Hosts.Host.3.WANStats.BytesSent",
        "Device.WiFi.SSID.1.Stats.PacketsSent",
        "Device.DHCPv6.Server.Pool.1.Client.2.IPv6Address.1.PreferredLifetime",
        "Device.LEDs.LED.1.CurrentCycleElement.Color",
    ],
)
def test_counters_are_volatile(path: str) -> None:
    assert not snapshot.diff({path: "1"}, {path: "2"})


def test_children_lists_objects_tables_and_params() -> None:
    kids = snapshot.children(FLAT, "Device.Hosts.")
    assert [(c.name, c.is_object, c.instances) for c in kids] == [
        ("Host.{i}.", True, [1, 2]),
        ("HostNumberOfEntries", False, []),
    ]
    rows = snapshot.children(FLAT, "Device.Hosts.Host")
    assert [c.name for c in rows] == ["1.", "2."]
    assert rows[1].params_below == 2


@pytest.mark.parametrize(
    "content",
    ["{half", "[]", '{"format": "hubctl-snapshot/1"}', '{"format": "hubctl-snapshot/1", "params": {"a": 1}}',
     '{"format": "hubctl-snapshot/1", "params": {}}', pytest.param("[" * 100_000, id="nested too deep")],
)  # fmt: skip
def test_damaged_snapshots_are_explained(tmp_path: Path, content: str) -> None:
    path = tmp_path / "x.json"
    path.write_text(content, encoding="utf-8")
    with pytest.raises(SnapshotError, match=r"x\.json"):
        snapshot.load(path)
    with pytest.raises(SnapshotError, match="can't read"):
        snapshot.load(tmp_path / "missing.json")


@pytest.mark.parametrize("field", ["host", "taken", "root"])
def test_a_snapshot_with_a_number_where_text_belongs_is_damaged(tmp_path: Path, field: str) -> None:
    path = snapshot.save(snapshot.take(StubHub(FLAT), "hub"), tmp_path / "x.json")
    path.write_text(json.dumps(json.loads(path.read_text("utf-8")) | {field: 5}), encoding="utf-8")
    with pytest.raises(SnapshotError, match="is damaged"):
        snapshot.load(path)


def test_backups_are_listed_pruned_and_never_overwritten(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HUBCTL_BACKUP_DIR", str(tmp_path / "bk"))
    snap = snapshot.take(StubHub(FLAT), "192.168.1.254")
    paths = [snapshot.save_backup(snap, reason="dump") for _ in range(3)]
    assert len(set(paths)) == 3  # all within one second
    assert {(b.reason, b.host) for b in snapshot.backups()} == {("dump", "192.168.1.254")}
    assert snapshot.load(Path(paths[0].name)) == snap  # found in the backup folder by name alone
    for n in range(4):
        (tmp_path / "bk" / f"192.168.1.254-2026010{n + 1}-000000-before-change.json").write_text("{}")
    (tmp_path / "bk" / "192.168.1.2-20260101-000000-before-change.json").write_text("{}")
    gone = snapshot.prune("192.168.1.254", keep=2)
    assert sorted(p.name[14:22] for p in gone) == ["20260101", "20260102"]
    assert len(snapshot.backups()) == 6
    assert snapshot.backups()[0].reason == "dump"


def test_a_file_with_an_impossible_date_is_not_a_backup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HUBCTL_BACKUP_DIR", str(tmp_path))
    (tmp_path / "192.168.1.254-20261332-256199-before-change.json").write_text("{}")
    assert snapshot.backups() == []
    snapshot.save_backup(snapshot.take(StubHub(FLAT), "192.168.1.254"), reason="before-change")
    assert len(snapshot.backups()) == 1


def test_backups_of_one_second_are_listed_in_the_order_they_were_made(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HUBCTL_BACKUP_DIR", str(tmp_path))
    made = [f"192.168.1.254-20260101-000000{nth}-before-change.json" for nth in ("", "-2", "-10")]
    for name in made:
        (tmp_path / name).write_text("{}")
    assert [b.path.name for b in snapshot.backups()] == made[::-1]
    assert [p.name for p in snapshot.prune("192.168.1.254", keep=1)] == [made[1], made[0]]


def test_the_snapshot_just_saved_is_never_the_one_pruned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HUBCTL_BACKUP_DIR", str(tmp_path))
    monkeypatch.setenv("HUBCTL_BACKUP_KEEP", "1")
    ahead = tmp_path / "192.168.1.254-29990101-000000-before-change.json"  # from a clock that ran ahead
    ahead.write_text("{}")
    saved = snapshot.save_backup(snapshot.take(StubHub(FLAT), "192.168.1.254"), reason="before-change")
    assert saved.exists()
    assert not ahead.exists()


def test_a_name_another_program_takes_at_the_same_moment_is_not_used_twice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HUBCTL_BACKUP_DIR", str(tmp_path))
    monkeypatch.setattr(Path, "exists", lambda self: False)  # the other's file appears just after the look
    snap = snapshot.take(StubHub(FLAT), "192.168.1.254")
    assert len({snapshot.save_backup(snap, reason="dump") for _ in range(3)}) == 3


def test_dump_to_a_folder_is_refused_before_the_hub_is_read(
    quick: FakeAgent, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli, "open_hub", lambda *args, **kw: pytest.fail("the hub was read first"))
    assert runner.invoke(cli.app, ["dump", "-o", str(tmp_path)]).exit_code == 2
    result = runner.invoke(cli.app, ["dump", "-o", ""])
    assert result.exit_code == 2
    assert "'.' is a folder: give a file name" in result.output


def test_dump_points_out_a_private_backup_folder_but_not_a_file_elsewhere(
    quick: FakeAgent, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    warned: list[bool] = []
    monkeypatch.setattr(cli, "_warn_if_private_copy", lambda: warned.append(True))
    assert runner.invoke(cli.app, ["dump", "-o", str(tmp_path / "x.json")]).exit_code == 0
    assert warned == []
    assert runner.invoke(cli.app, ["dump"]).exit_code == 0
    assert warned == [True]


def test_diff_says_when_secrets_are_hidden_on_both_sides(quick: FakeAgent, tmp_path: Path) -> None:
    assert runner.invoke(cli.app, ["dump", "-o", str(tmp_path / "old.json")]).exit_code == 0
    quick.data["Device.WiFi.AccessPoint.1.Security.X_BT-COM_KeyPassphrase"] = "another one"
    result = runner.invoke(cli.app, ["diff", str(tmp_path / "old.json")])
    assert "No differences" in result.output
    assert "Both have their secrets hidden" in result.output


def test_diff_does_not_call_a_setting_changed_that_an_older_dump_hid(
    quick: FakeAgent, tmp_path: Path
) -> None:
    """What counts as a secret has changed: an older file hides a few settings that are shown now."""
    old = tmp_path / "old.json"
    assert runner.invoke(cli.app, ["dump", "-o", str(old)]).exit_code == 0
    shown_now = "Device.DeviceInfo.ModelName"  # stands for a name an older hubctl took for a secret
    data = json.loads(old.read_text(encoding="utf-8"))
    assert data["params"][shown_now] != snapshot.REDACTED
    data["params"][shown_now] = snapshot.REDACTED
    old.write_text(json.dumps(data), encoding="utf-8")
    result = runner.invoke(cli.app, ["diff", str(old)])
    assert result.exit_code == 0, result.output
    assert "No differences" in result.output
    assert "Not compared: 1 setting that one of the two hides" in " ".join(result.output.split())
    quick.data["Device.UPnP.Device.Enable"] = "0"  # a real change still shows
    changed = runner.invoke(cli.app, ["diff", str(old)])
    assert "Device.UPnP.Device.Enable" in changed.stdout
    assert shown_now not in changed.stdout
