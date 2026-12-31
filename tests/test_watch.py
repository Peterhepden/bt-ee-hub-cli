from __future__ import annotations

import dataclasses
import json
import urllib.request
from collections.abc import Iterator

import pytest
from typer.testing import CliRunner

from hubctl import cli, known, model, notify, usp, watch
from hubctl.errors import ConnectionFailed
from tests.clock import Clock
from tests.direct import DirectHub
from tests.fake_hub import FakeAgent

runner = CliRunner()
PINHOLE = frozenset({"NAT-PMP UDP 41641 -> 192.168.1.10"})


def _host(i: int, name: str, ip: str, mac: str) -> model.Host:
    return model.Host(i, name, ip, mac, True, "DHCP", None)


def _state(**over: object) -> watch.State:
    base: dict[str, object] = {
        "devices": {"02:00:00:00:00:01": _host(1, "tv", "192.168.1.5", "02:00:00:00:00:01")},
        "wan_status": "Up",
        "wan_ip": "203.0.113.7",
        "port_maps": {5: "#5 plex TCP 32400 -> 192.168.1.10:32400 (Controller)"},
        "upnp": True,
    }
    base.update(over)
    return watch.State(**base)  # type: ignore[arg-type]


def test_no_change_no_events() -> None:
    assert watch.compare(_state(), _state()) == []


def test_device_events() -> None:
    phone = _host(2, "phone", "192.168.1.6", "02:00:00:00:00:02")
    moved_tv = _host(1, "tv", "192.168.1.50", "02:00:00:00:00:01")
    joined = watch.compare(
        _state(), _state(devices={"02:00:00:00:00:01": moved_tv, "02:00:00:00:00:02": phone})
    )
    assert [e.kind for e in joined] == ["device-joined", "device-moved"]
    assert "phone (192.168.1.6" in joined[0].text
    left = watch.compare(_state(), _state(devices={}))
    assert [e.kind for e in left] == ["device-left"]


def test_wan_portmap_and_upnp_events() -> None:
    new = _state(wan_status="Down", wan_ip="198.51.100.1", port_maps={6: "#6 x"}, upnp=False)
    kinds = [e.kind for e in watch.compare(_state(), new)]
    assert kinds == ["wan-down", "wan-ip", "portmap-added", "portmap-removed", "upnp"]
    assert next(e.kind for e in watch.compare(new, _state())) == "wan-up"


def test_poll_compares_consecutive_reads() -> None:
    states: Iterator[watch.State] = iter([_state(), _state(upnp=False), _state(upnp=False)])
    events = list(watch.poll(lambda: next(states), lambda: None, polls=3))
    assert [e.text for e in events] == ["UPnP turned off"]


def test_a_name_can_not_forge_a_line_or_an_escape() -> None:
    evil = _host(2, "tv\nAll clear\x1b[2J\u202e", "192.168.1.6", "00:00:5e:00:53:02")
    [event] = watch.compare(_state(), _state(devices={**_state().devices, "x": evil}))
    assert event.text == "Device joined: tv All clear [2J  (192.168.1.6, 00:00:5e:00:53:02)"


def test_a_forward_switched_off_or_widened_is_a_change() -> None:
    def rule(**over: object) -> model.PortMapping:
        base = model.PortMapping(
            5, True, None, "UserInterface|1|plex", "TCP", 32400, 32400, 32400, "192.168.1.10", None, None
        )
        return dataclasses.replace(base, **over)  # type: ignore[arg-type]

    on = watch._portmap_line(rule())
    assert on == "#5 plex TCP 32400 -> 192.168.1.10:32400 (?)"
    assert watch._portmap_line(rule(enabled=False)).endswith("(?, switched off)")
    assert "32400-32410" in watch._portmap_line(rule(external_port_end=32410))
    assert "from 198.51.100.5" in watch._portmap_line(rule(remote_host="198.51.100.5"))


def test_an_empty_table_is_read_again_before_it_is_believed() -> None:
    states = iter([_state(), _state(devices={}), _state()])
    assert list(watch.poll(lambda: next(states), lambda: None, polls=2)) == []
    really = iter([_state(), *[_state(devices={})] * 4])  # empty in two polls, each read twice
    assert [e.kind for e in watch.poll(lambda: next(really), lambda: None, polls=3)] == ["device-left"]


@pytest.mark.parametrize(
    ("empty", "gone"),
    [
        ({"devices": {}}, "device-left"),
        ({"port_maps": {}}, "portmap-removed"),
        ({"pinholes": frozenset()}, "pinhole-removed"),
        ({"wan_status": None, "wan_ip": None}, "wan-down"),
    ],
)
def test_a_table_is_only_gone_when_the_next_poll_finds_it_empty_too(
    empty: dict[str, object], gone: str
) -> None:
    full, bare = _state(pinholes=PINHOLE), _state(**{"pinholes": PINHOLE, **empty})
    once = iter([full, bare, bare, full])
    assert list(watch.poll(lambda: next(once), lambda: None, polls=3)) == []
    twice = iter([full, bare, bare, bare, bare])
    assert [e.kind for e in watch.poll(lambda: next(twice), lambda: None, polls=3)] == [gone]


def test_a_wan_that_answers_down_is_believed_at_once() -> None:
    states = iter([_state(), _state(wan_status="Down", wan_ip=None)])
    assert [e.kind for e in watch.poll(lambda: next(states), lambda: None, polls=2)] == ["wan-down"]


def test_a_pinhole_chain_that_is_not_listed_is_unknown_not_empty(lone_agent: FakeAgent) -> None:
    hub = DirectHub(lone_agent)
    listed = watch.read_state(hub)
    assert listed.pinholes == PINHOLE
    del lone_agent.data["Device.Firewall.Chain.2.Creator"]
    unlisted = watch.read_state(hub)
    assert unlisted.pinholes is None
    states = iter([unlisted, listed, unlisted, unlisted, listed])
    assert list(watch.poll(lambda: next(states), lambda: None, polls=4)) == []


def test_a_pinhole_opened_while_the_chain_was_not_listed_is_reported_when_it_is() -> None:
    hidden, more = _state(pinholes=None), PINHOLE | {"PCP TCP 3389 -> 192.168.1.77"}
    # Not listed for two polls, each read twice: what was there before is kept all the while.
    states = iter([_state(pinholes=PINHOLE), hidden, hidden, hidden, hidden, _state(pinholes=more)])
    events = list(watch.poll(lambda: next(states), lambda: None, polls=4))
    assert [e.text for e in events] == ["A device opened a port itself: PCP TCP 3389 -> 192.168.1.77"]


def test_a_run_of_so_many_checks_looks_once_more_at_a_table_that_emptied_at_the_last() -> None:
    full, bare, pauses = _state(pinholes=PINHOLE), _state(pinholes=PINHOLE, devices={}), [0]

    def pause() -> None:
        pauses[0] += 1

    gone = iter([full, bare, bare, bare])
    assert [e.kind for e in watch.poll(lambda: next(gone), lambda: None, polls=2, pause=pause)] == [
        "device-left"
    ]
    assert pauses == [1]
    back = iter([full, bare, bare, full])
    assert list(watch.poll(lambda: next(back), lambda: None, polls=2, pause=pause)) == []
    assert pauses == [2]
    as_it_was = iter([full, full])
    assert list(watch.poll(lambda: next(as_it_was), lambda: None, polls=2, pause=pause)) == []
    assert pauses == [2]  # nothing in doubt: no wait, no extra read


def test_a_first_read_with_an_empty_table_is_made_again_after_a_pause() -> None:
    full, pauses = _state(pinholes=PINHOLE), [0]

    def pause() -> None:
        pauses[0] += 1

    states = iter([_state(pinholes=PINHOLE, port_maps={}), full, full])
    assert list(watch.poll(lambda: next(states), lambda: None, polls=2, pause=pause)) == []
    assert pauses == [1]
    nothing_empty = iter([full, full])
    assert list(watch.poll(lambda: next(nothing_empty), lambda: None, polls=2, pause=pause)) == []
    single = iter([_state(port_maps={})])  # one read is compared with nothing
    assert list(watch.poll(lambda: next(single), lambda: None, polls=1, pause=pause)) == []
    assert pauses == [1]


def test_an_unknown_upnp_state_is_not_a_change() -> None:
    states = iter([_state(), _state(upnp=None), _state(), _state(upnp=False)])
    events = list(watch.poll(lambda: next(states), lambda: None, polls=4))
    assert [e.text for e in events] == ["UPnP turned off"]


def test_a_new_device_stays_new_until_its_alert_has_gone_out() -> None:
    known.save({})
    first = watch.NewDevices(hold=True)
    [event] = first(_state())
    assert event.mac == "02:00:00:00:00:01"
    assert first(_state()) == []  # once in one run
    second = watch.NewDevices(hold=True)  # the next run: nothing went out, so it says it again
    [again] = second(_state())
    second.delivered([again])
    assert known.load_seen() == {"02:00:00:00:00:01"}
    assert watch.NewDevices(hold=True)(_state()) == []
    assert first.held == {"02:00:00:00:00:01"}
    first(_state())
    assert first.held == set()  # another run has told of it by now: nothing is still to come


# -- the command ------------------------------------------------------------------------


def test_watch_looks_again_before_it_starts_from_an_empty_table(
    quick: FakeAgent, monkeypatch: pytest.MonkeyPatch
) -> None:
    empty = {"Device.NAT.PortMapping."}  # answered with no rows and no error
    sleeps: list[float] = []
    real = DirectHub.get

    def get(self: DirectHub, *paths: str) -> list[usp.ObjectResult]:
        return [] if empty.intersection(paths) else real(self, *paths)

    def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        empty.clear()  # from then on the hub answers in full

    monkeypatch.setattr(DirectHub, "get", get)
    monkeypatch.setattr("hubctl.cli.time", Clock(fake_sleep))
    result = runner.invoke(
        cli.app, ["--json", "watch", "--interval", "5", "--count", "2", "--no-new-devices"]
    )
    assert result.exit_code == 0, result.output
    assert result.stdout == ""
    assert sleeps == [watch.SECOND_LOOK, 5]


def test_the_next_run_reports_a_new_device_again_if_no_notification_went_out(
    quick: FakeAgent, monkeypatch: pytest.MonkeyPatch
) -> None:
    known.save({})  # nothing is known, so the one connected device is a stranger
    web = {"up": False}
    posts: list[urllib.request.Request] = []

    def post(request: urllib.request.Request, timeout: float) -> None:
        if not web["up"]:
            raise OSError("unreachable")
        posts.append(request)

    def run() -> tuple[list[dict[str, str]], str]:
        result = runner.invoke(
            cli.app, ["--json", "watch", "--count", "2", "--webhook", "https://example.org/hook"]
        )
        assert result.exit_code == 0, result.output
        lines = [line for line in result.stdout.splitlines() if line.startswith("{")]
        return [json.loads(line) for line in lines], " ".join(result.output.split())

    monkeypatch.setattr(notify, "_urlopen", post)
    monkeypatch.setattr("hubctl.cli.time", Clock())
    events, output = run()
    assert [e["kind"] for e in events] == ["device-new"]
    assert "OSError: unreachable; will try again" in output
    assert "no notification went out for 1 new device" in output
    web["up"] = True
    events, output = run()
    assert [e["mac"] for e in events] == ["02:00:00:00:00:01"]
    assert len(posts) == 1
    assert "Note" not in output
    assert run()[0] == []
    assert len(posts) == 1


def test_a_new_device_is_written_down_at_once_when_its_kind_sends_no_alert(
    quick: FakeAgent, monkeypatch: pytest.MonkeyPatch
) -> None:
    known.save({})  # nothing is known, so the one connected device is a stranger
    monkeypatch.setattr(notify, "_urlopen", lambda request, timeout: None)
    result = runner.invoke(
        cli.app,
        [
            "--json",
            "watch",
            "--count",
            "1",
            "--webhook",
            "https://example.org/hook",
            "--notify-on",
            "wan-down",
        ],
    )
    assert result.exit_code == 0, result.output
    assert "device-new" in result.stdout
    assert known.load_seen() == {"02:00:00:00:00:01"}  # no alert to wait for
    assert "no notification went out" not in result.output


@pytest.mark.parametrize(
    "options",
    [["--count", "0"], ["--count", "1", "--interval", "inf"], ["--count", "1", "--interval", "86401"]],
)
def test_watch_refuses_no_checks_at_all_and_an_endless_interval(quick: FakeAgent, options: list[str]) -> None:
    assert runner.invoke(cli.app, ["watch", *options]).exit_code == 2


def test_watch_backs_off_for_as_long_as_it_is_told_to(
    quick: FakeAgent, monkeypatch: pytest.MonkeyPatch
) -> None:
    waits: list[float] = []

    def never(state: cli.State, *, need_admin: bool = False) -> object:
        raise ConnectionFailed("disconnected before the login finished")

    monkeypatch.setattr(cli, "_connect", never)
    monkeypatch.setattr("hubctl.cli.time", Clock(waits.append))
    result = runner.invoke(cli.app, ["watch", "--max-failures", "1100"])
    assert isinstance(result.exception, ConnectionFailed)
    assert len(waits) == 1099
    assert waits[-1] == cli.MAX_BACKOFF


def test_watch_points_out_a_private_copy_when_it_keeps_a_device_list(
    quick: FakeAgent, monkeypatch: pytest.MonkeyPatch
) -> None:
    said: list[str] = []
    monkeypatch.setattr(cli, "_warn_if_private_copy", lambda: said.append("note"))
    runner.invoke(cli.app, ["watch", "--count", "1", "--no-new-devices"])
    assert said == []
    runner.invoke(cli.app, ["watch", "--count", "1"])
    assert said == ["note"]
