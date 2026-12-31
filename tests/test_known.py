"""The known-devices list, and what `watch` does with it."""

from __future__ import annotations

import dataclasses
import json
import os
import stat
from pathlib import Path

import pytest
from typer.testing import CliRunner

from hubctl import cli, known, model, watch
from hubctl.errors import InvalidChange, KnownDevicesError
from tests.clock import ticking
from tests.fake_hub import FakeAgent

PHONE = "02:00:00:00:00:77"
runner = CliRunner()


def _host(name: str | None, mac: str, ip: str = "192.168.1.9") -> model.Host:
    return model.Host(1, name, ip, mac, True, "DHCP", None)


def _state(*hosts: model.Host) -> watch.State:
    return watch.State({(h.mac_address or ""): h for h in hosts}, "Up", None, {}, False, everyone=hosts)


@pytest.mark.parametrize(
    "text",
    [PHONE, "02-00-00-00-00-77", "0200.0000.0077", "0200-0000-0077", "020000000077", " 02:00:00:00:00:77 ",
     "2:0:0:0:0:77"],  # the last as macOS prints them
)  # fmt: skip
def test_mac_addresses_in_any_usual_form(text: str) -> None:
    assert known.norm_mac(text) == PHONE
    assert known.norm_mac(text.upper()) == PHONE


@pytest.mark.parametrize(
    "text", ["", "02:00:00:00:00", "02:00:00:00:00:7g", "02:0000000077", "02:00:00:00:00:077", "nonsense"]
)
def test_not_mac_addresses(text: str) -> None:
    assert known.norm_mac(text) is None


def test_private_addresses() -> None:
    assert known.is_private_mac("02:00:00:00:00:77")
    assert known.is_private_mac("DE-AD-BE-EF-00-01")
    assert not known.is_private_mac("00:00:5E:00:53:01")
    assert not known.is_private_mac("01:00:5e:00:00:01")  # a group address
    assert not known.is_private_mac(None)


def test_a_list_edited_by_hand_still_matches(isolated_config: Path) -> None:
    isolated_config.mkdir()
    known.path().write_text(
        json.dumps({"format": known.FORMAT, "devices": {"02-00-00-00-00-77".upper(): {"name": "phone"}}}),
        encoding="utf-8",
    )
    loaded = known.load()
    assert loaded is not None
    assert list(loaded) == [PHONE]
    assert known.unknown([_host("phone", PHONE.upper())], loaded) == []


@pytest.mark.parametrize(
    "content",
    ["{half", "[]", '{"format": "other"}', '{"format": "hubctl-known/1", "devices": {"x": {}}}',
     pytest.param("[" * 100_000, id="nested too deep")],
)  # fmt: skip
def test_a_damaged_list_is_explained(isolated_config: Path, content: str) -> None:
    isolated_config.mkdir()
    known.path().write_text(content, encoding="utf-8")
    with pytest.raises(KnownDevicesError):
        known.load()
    with pytest.raises(ValueError, match="known-devices"):  # for a program that catches ValueError
        known.load()


def test_a_name_that_is_not_text_is_still_listed(isolated_config: Path) -> None:
    isolated_config.mkdir()
    known.path().write_text(
        json.dumps({"format": known.FORMAT, "devices": {PHONE: {"name": 5}}}), encoding="utf-8"
    )
    assert (known.load() or {})[PHONE].name == "5"
    assert runner.invoke(cli.app, ["known"]).exit_code == 0


@pytest.mark.parametrize("second", ["baseline", "add 02:00:00:00:00:55", f"forget {PHONE}"])
def test_a_change_that_starts_during_another_is_not_lost_quietly(
    quick: FakeAgent, monkeypatch: pytest.MonkeyPatch, second: str
) -> None:
    """The second command starts when the first has read the list and not yet saved it."""
    monkeypatch.setattr("hubctl.files.time", ticking())  # the seconds the second one waits pass at once
    known.save({PHONE: known.KnownDevice(PHONE, "phone", "")})
    read, results = known.load, []

    def read_and_then_the_second_command_runs() -> dict[str, known.KnownDevice] | None:
        monkeypatch.setattr(known, "load", read)
        devices = read()
        results.append(runner.invoke(cli.app, ["known", *second.split()]))
        return devices

    monkeypatch.setattr(known, "load", read_and_then_the_second_command_runs)
    assert runner.invoke(cli.app, ["known", "add", "02:00:00:00:00:66"]).exit_code == 0
    assert set(read() or {}) == {PHONE, "02:00:00:00:00:66"}  # the second changed nothing...
    assert "try again in a moment" in str(results[0].exception)  # ...and was told so


def test_known_add_needs_a_list_to_add_to() -> None:
    result = runner.invoke(cli.app, ["known", "add", PHONE])
    assert isinstance(result.exception, InvalidChange)
    assert "hubctl known baseline" in str(result.exception)
    assert known.load() is None  # a list of one would make every other device new


def test_a_baseline_while_the_hub_lists_no_devices_is_refused(
    quick: FakeAgent, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(model, "hosts", lambda hub: [])
    result = runner.invoke(cli.app, ["known", "baseline"])
    assert isinstance(result.exception, InvalidChange)
    assert "try again" in str(result.exception)
    assert known.load() is None  # not an empty list: with that every device would be new


def test_what_watch_has_reported_is_added_to_not_replaced() -> None:
    known.save_seen({PHONE})
    known.save_seen({"02:00:00:00:00:99"})  # by another `watch`, which had not read the first one's yet
    assert known.load_seen() == {PHONE, "02:00:00:00:00:99"}
    known.forget_seen(PHONE)
    assert known.load_seen() == {"02:00:00:00:00:99"}


def test_a_reported_stranger_is_not_made_known() -> None:
    known.save({PHONE: known.KnownDevice(PHONE, "phone", "")})
    stranger = _host("intruder", "02:00:00:00:00:99")
    first = watch.NewDevices()
    assert [e.kind for e in first(_state(stranger))] == ["device-new"]
    assert first(_state(stranger)) == []  # reported once...
    assert watch.NewDevices()(_state(stranger)) == []  # ...also after a restart
    assert list(known.load() or {}) == [PHONE]  # but still not accepted
    assert known.unknown([stranger], known.load() or {}) == [stranger]


def test_devices_accepted_while_watching_are_kept() -> None:
    known.save({PHONE: known.KnownDevice(PHONE, "phone", "")})
    new_devices = watch.NewDevices()
    devices = known.load() or {}
    known.add(devices, "02:00:00:00:00:55", "added by hand")
    known.save(devices)
    assert new_devices(_state(_host("x", "02:00:00:00:00:55"))) == []
    assert [e.kind for e in new_devices(_state(_host("y", "02:00:00:00:00:66")))] == ["device-new"]
    assert "02:00:00:00:00:55" in (known.load() or {})


def test_the_first_run_makes_the_baseline_quietly() -> None:
    new_devices = watch.NewDevices()
    assert new_devices(_state()) == []
    assert known.load() is None  # an empty answer is not a baseline
    assert new_devices(_state(_host("phone", PHONE))) == []
    assert list(known.load() or {}) == [PHONE]


def test_a_damaged_list_does_not_stop_the_watch(isolated_config: Path) -> None:
    known.save({PHONE: known.KnownDevice(PHONE, "phone", "")})
    new_devices = watch.NewDevices()
    known.path().write_text("{half", encoding="utf-8")
    assert new_devices(_state(_host("phone", PHONE))) == []


def test_hub_manager_names() -> None:
    assert model._user_name("Sam's laptop") == "Sam's laptop"
    assert model._user_name("AA:BB:CC:DD:EE:FF") is None
    assert model._user_name("unknown_aa:bb:cc:dd:ee:ff") is None
    assert model._user_name("") is None
    host = dataclasses.replace(_host("DESKTOP-1", PHONE), user_name="Sam's PC")
    assert host.label == "Sam's PC"
    assert _host("DESKTOP-1", PHONE).label == "DESKTOP-1"


def test_the_device_lists_are_for_their_owner_only() -> None:
    known.save({})
    known.save_seen({PHONE})
    assert known.load() == {}
    assert known.load_seen() == {PHONE}
    if os.name == "posix":  # on Windows the folder's own permissions apply
        for path in (known.path(), known.seen_path()):
            assert stat.S_IMODE(path.stat().st_mode) == 0o600
