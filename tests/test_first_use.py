"""A hub nobody has set anything up on yet: no port forwards, no reservations, no pinholes.

Most hubs start like that, and every one of those tables is then empty. First what the fake hub
answers for an empty table (what the real hub answers), then the commands someone runs first.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner, Result

from hubctl import cli, policy, usp, watch
from hubctl.errors import ApplyFailed, UspError
from tests.clock import Clock, ticking
from tests.direct import DirectHub
from tests.fake_hub import DATA, FakeAgent

runner = CliRunner()
FORWARDS = "Device.NAT.PortMapping."
RESERVATIONS = "Device.DHCPv4.Server.Pool.1.StaticAddress."
PINHOLES = "Device.Firewall.Chain.2.Rule."
INVALID_PATH = 7026
PLEX = ("portmap", "add", "Plex", "-p", "32400", "--to", "192.168.1.10")
RESERVE = ("dhcp", "reserve", "media-server")


def _emptied(agent: FakeAgent) -> FakeAgent:
    """The fake hub without its forwards, reservations and pinholes."""
    agent.data = {k: v for k, v in agent.data.items() if not k.startswith((FORWARDS, RESERVATIONS, PINHOLES))}
    return agent


# -- what the hub answers for an empty table ------------------------------------------------


@pytest.fixture
def bare(lone_agent: FakeAgent) -> DirectHub:
    return DirectHub(_emptied(lone_agent))


@pytest.mark.parametrize("table", [FORWARDS, RESERVATIONS, PINHOLES])
def test_an_empty_table_reads_as_nothing(bare: DirectHub, table: str) -> None:
    assert bare.get(table) == []
    assert bare.get(table + "*.Enable") == []
    assert bare.get_instances(table) == []


def test_an_empty_table_does_not_spoil_the_rest_of_the_answer(bare: DirectHub) -> None:
    [pool] = bare.get(RESERVATIONS, "Device.DHCPv4.Server.Pool.1.MinAddress")
    assert pool.params == {"MinAddress": "192.168.1.64"}


def test_a_row_that_is_not_there_reads_as_nothing(lone_agent: FakeAgent) -> None:
    hub = DirectHub(lone_agent)
    assert hub.get(FORWARDS + "7.") == []  # the table has rows 1 and 4
    assert hub.get(FORWARDS + "7.", FORWARDS + "1.Protocol")[0].params == {"Protocol": "TCP"}
    assert DirectHub(_emptied(lone_agent)).get(PINHOLES + "1.") == []  # and here it has none


def test_one_value_of_a_row_that_is_not_there_is_an_invalid_path(lone_agent: FakeAgent) -> None:
    with pytest.raises(UspError) as refused:
        DirectHub(lone_agent).get(FORWARDS + "7.Enable")
    assert refused.value.code == INVALID_PATH


@pytest.mark.parametrize(
    "path", [FORWARDS + "*.NoSuchName", FORWARDS + "1.NoSuchName.", PINHOLES + "*.Enabled"]
)
@pytest.mark.parametrize("rows", ["with its rows", "empty"])
def test_a_name_no_row_of_a_table_has_is_an_invalid_path(lone_agent: FakeAgent, rows: str, path: str) -> None:
    hub = DirectHub(_emptied(lone_agent) if rows == "empty" else lone_agent)
    with pytest.raises(UspError) as refused:
        hub.get(path)
    assert refused.value.code == INVALID_PATH


@pytest.mark.parametrize(
    "path", ["Device.NAT.NoSuchTable.", "Device.NAT.NoSuchTable.*.Enable", "Device.NAT.NoSuchTable.1."]
)
def test_a_table_the_hub_does_not_have_is_an_invalid_path(bare: DirectHub, path: str) -> None:
    with pytest.raises(UspError) as refused:
        bare.get(path)
    assert refused.value.code == INVALID_PATH


@pytest.mark.parametrize("table", [FORWARDS, RESERVATIONS, PINHOLES])
def test_the_first_row_of_an_empty_table_is_row_one(bare: DirectHub, table: str) -> None:
    assert bare.add(table, {"Enable": "true"}) == table + "1."
    assert bare.add(table, {"Enable": "false"}) == table + "2."
    assert [row.path for row in bare.get_instances(table)] == [table + "1.", table + "2."]
    assert bare.get(table + "*.Enable")[0].params == {"Enable": "1"}


def test_a_row_can_not_be_added_to_a_table_the_hub_does_not_have(bare: DirectHub) -> None:
    with pytest.raises(UspError) as refused:
        bare.add("Device.NAT.NoSuchTable.", {"Enable": "true"})
    assert refused.value.code == INVALID_PATH
    assert not any(path.startswith("Device.NAT.NoSuchTable.") for path in bare.agent.data)


def test_a_test_can_give_the_hub_a_table_that_starts_empty(lone_agent: FakeAgent) -> None:
    hub = DirectHub(lone_agent)
    with pytest.raises(UspError):
        hub.get("Device.PPP.Interface.")
    lone_agent.tables.add("Device.PPP.Interface.")
    assert hub.get("Device.PPP.Interface.", "Device.PPP.Interface.*.Name") == []
    assert hub.add("Device.PPP.Interface.", {"Name": "ppp0"}) == "Device.PPP.Interface.1."


def test_a_hub_made_with_no_rows_in_a_table_still_has_the_table() -> None:
    hub = DirectHub(FakeAgent(data={k: v for k, v in DATA.items() if not k.startswith(FORWARDS)}))
    assert hub.get(FORWARDS) == []
    assert hub.add(FORWARDS, {"Enable": "true"}) == FORWARDS + "1."


def test_an_empty_answer_is_still_an_answer_after_the_wire(bare: DirectHub) -> None:
    answer = bare.agent.answer(usp.build_get([FORWARDS, PINHOLES + "*.Enable"]))
    _, received = usp.unwrap(usp.wrap(answer, to_id="controller", from_id="agent"))
    assert usp.parse_get_resp(received) == []


# -- the command line on a new hub ----------------------------------------------------------


def _run(*args: str) -> Result:
    return runner.invoke(cli.app, list(args))


def _json(*args: str) -> Any:
    result = _run("--json", *args)
    assert result.exit_code == 0, result.output
    return json.loads(result.stdout)


def _apply(*args: str) -> Result:
    """The dry run, then the same again with the plan it showed."""
    plan = _json(*args)["plan_id"]
    assert plan, "the dry run found something to change"
    return _run(*args, "--apply", "--plan", plan)


def _rows(hub: FakeAgent, table: str) -> dict[str, str]:
    """What the fake hub holds of a table: ``{"1.Enable": "1", ...}``."""
    return {k.removeprefix(table): v for k, v in hub.data.items() if k.startswith(table)}


def _differs(saved: Path) -> set[str]:
    """The paths `diff` finds different between a saved snapshot and the hub."""
    found = _json("diff", str(saved))
    return {path for part in ("added", "removed", "changed") for path in found[part]}


@pytest.fixture
def new_hub(quick: FakeAgent, monkeypatch: pytest.MonkeyPatch) -> FakeAgent:
    """A hub as it comes: its own firewall rule, and nothing a person or a device has added."""
    _emptied(quick)
    quick.data.update(
        {
            "Device.Firewall.Chain.1.Rule.1.Description": "Allow-Ping",
            "Device.Firewall.Chain.1.Rule.1.Target": "Accept",
            "Device.Firewall.Chain.1.Rule.1.Enable": "1",
        }
    )
    monkeypatch.setattr("hubctl.changes.time", ticking())  # no waiting for the hub to show a change
    return quick


def test_listing_forwards_when_there_are_none(new_hub: FakeAgent) -> None:
    listed = _run("portmap", "list")
    assert listed.exit_code == 0, listed.output
    assert "0 port forwarding rules" in listed.stdout
    assert "pinhole" not in listed.stdout
    assert _json("portmap", "list") == []


def test_listing_reservations_when_there_are_none(new_hub: FakeAgent) -> None:
    listed = _run("dhcp", "list")
    assert listed.exit_code == 0, listed.output
    assert "192.168.1.64 - 192.168.1.253" in listed.stdout  # the range is asked for with the table
    assert "0 reservations" in listed.stdout
    pool = _json("dhcp", "list")
    assert (pool["min_address"], pool["reservations"]) == ("192.168.1.64", [])


def test_upnp_and_pinholes_when_nothing_is_open(new_hub: FakeAgent) -> None:
    shown = _run("upnp")
    assert shown.exit_code == 0, shown.output
    assert "UPnP is on" in shown.stdout
    assert "0 port forwards" in shown.stdout
    assert "0 live" in shown.stdout
    assert _json("upnp") == {"enabled": True, "upnp_rules": [], "pinholes": []}
    holes = _run("pinholes")
    assert holes.exit_code == 0, holes.output
    assert "No NAT-PMP/PCP pinholes" in holes.stdout
    assert _json("pinholes") == []


def test_reading_an_empty_table_by_its_path(new_hub: FakeAgent) -> None:
    got = _run("get", FORWARDS)
    assert (got.exit_code, got.stdout) == (0, "")
    assert "No values" in got.stderr
    assert _json("get", FORWARDS) == {}
    assert _json("instances", FORWARDS) == []
    missing = _run("get", "Device.NAT.NoSuchTable.")
    assert isinstance(missing.exception, UspError)
    assert missing.exception.code == INVALID_PATH


def test_the_first_forward(new_hub: FakeAgent) -> None:
    dry = _run(*PLEX)
    assert dry.exit_code == 0, dry.output
    assert _rows(new_hub, FORWARDS) == {}
    done = _apply(*PLEX)
    assert done.exit_code == 0, done.output
    row = _rows(new_hub, FORWARDS)
    assert {key.split(".")[0] for key in row} == {"1"}
    assert (row["1.Protocol"], row["1.ExternalPort"], row["1.InternalClient"], row["1.InternalPort"]) == (
        "TCP",
        "32400",
        "192.168.1.10",
        "32400",
    )
    assert row["1.Enable"] == "1"
    [rule] = _json("portmap", "list")
    assert (rule["index"], rule["external_port"], rule["enabled"]) == (1, 32400, True)
    assert rule["description"].endswith("Plex")
    listed = _run("portmap", "list").stdout
    assert "1 port forwarding rule" in listed
    assert "192.168.1.10:32400" in listed
    assert _run(*PLEX).exit_code != 0  # a second one on the same port is refused, as on any hub


def test_the_first_reservation(new_hub: FakeAgent) -> None:
    dry = _run(*RESERVE)
    assert dry.exit_code == 0, dry.output
    assert _rows(new_hub, RESERVATIONS) == {}
    done = _apply(*RESERVE)
    assert done.exit_code == 0, done.output
    assert _rows(new_hub, RESERVATIONS) == {
        "1.Enable": "1",
        "1.Chaddr": "02:00:00:00:00:01",
        "1.Yiaddr": "192.168.1.10",
    }
    [kept] = _json("dhcp", "list")["reservations"]
    assert (kept["index"], kept["mac"], kept["ip"], kept["enabled"]) == (
        1,
        "02:00:00:00:00:01",
        "192.168.1.10",
        True,
    )
    listed = _run("dhcp", "list").stdout
    assert "1 reservation" in listed
    assert "media-server" in listed
    assert _json(*RESERVE)["plan_id"] is None  # asked again, there is nothing left to do


def test_a_policy_written_from_a_new_hub_allows_no_forward_at_all(
    new_hub: FakeAgent, isolated_config: Path
) -> None:
    assert _run("audit", "--init").exit_code == 0
    rules = policy.load(isolated_config / "policy.toml")
    assert rules is not None
    assert (rules.forwards, rules.reservations, rules.pinholes) == ([], [], False)
    clean = _json("audit")
    assert clean["ok"] is True
    assert {finding["status"] for finding in clean["findings"]} == {"ok"}
    assert "0 failed" in _run("audit").stdout

    assert _apply(*PLEX).exit_code == 0
    audited = _run("--json", "audit")
    assert audited.exit_code == 1
    failed = [
        finding["check"] for finding in json.loads(audited.stdout)["findings"] if finding["status"] == "fail"
    ]
    assert failed == ["forwards"]


def test_watch_finds_nothing_to_report_and_then_the_first_forward(
    new_hub: FakeAgent, monkeypatch: pytest.MonkeyPatch
) -> None:
    waits: list[float] = []

    def someone_adds_a_forward(seconds: float) -> None:
        waits.append(seconds)
        if seconds != 40:  # the short wait before a second read of a first state with nothing in it
            return
        new_hub.data.update(
            {
                FORWARDS + "1.Enable": "1",
                FORWARDS + "1.Protocol": "TCP",
                FORWARDS + "1.ExternalPort": "32400",
                FORWARDS + "1.InternalPort": "32400",
                FORWARDS + "1.InternalClient": "192.168.1.10",
            }
        )

    monkeypatch.setattr("hubctl.cli.time", Clock(someone_adds_a_forward))  # between two looks
    one_look = _run("--json", "watch", "--count", "1")
    assert (one_look.exit_code, one_look.stdout) == (0, "")
    assert waits == []  # one look is compared with nothing: no wait, no second read
    two_looks = _run("--json", "watch", "--count", "2", "--interval", "40")
    assert waits == [watch.SECOND_LOOK, 40]
    assert two_looks.exit_code == 0, two_looks.output
    [event] = two_looks.stdout.splitlines()
    assert "portmap-added" in event
    assert "32400" in event


def test_a_snapshot_of_a_new_hub_can_be_compared_and_put_back(new_hub: FakeAgent, tmp_path: Path) -> None:
    saved = tmp_path / "new-hub.json"
    assert _run("dump", "-o", str(saved)).exit_code == 0
    assert saved.is_file()
    assert _differs(saved) == set()
    nothing = _json("restore", str(saved))
    assert (nothing["plan_id"], nothing["changes"]) == (None, [])

    assert _apply(*PLEX).exit_code == 0
    assert _apply(*RESERVE).exit_code == 0
    assert {FORWARDS + "1.ExternalPort", RESERVATIONS + "1.Yiaddr"} <= _differs(saved)
    plan = _json("restore", str(saved))["changes"]
    assert {(change["kind"], change["path"]) for change in plan} == {
        ("delete", FORWARDS + "1."),
        ("delete", RESERVATIONS + "1."),
    }
    back = _apply("restore", str(saved))
    assert back.exit_code == 0, back.output
    assert _rows(new_hub, FORWARDS) == {}
    assert _rows(new_hub, RESERVATIONS) == {}
    assert _differs(saved) == set()


def test_a_snapshot_with_rows_can_be_put_back_on_a_hub_that_has_none(
    new_hub: FakeAgent, tmp_path: Path
) -> None:
    assert _apply(*PLEX).exit_code == 0
    assert _apply(*RESERVE).exit_code == 0
    saved = tmp_path / "set-up.json"
    assert _run("dump", "-o", str(saved)).exit_code == 0
    forward, reservation = _rows(new_hub, FORWARDS), _rows(new_hub, RESERVATIONS)

    _emptied(new_hub)  # as after a factory reset
    assert {FORWARDS + "1.ExternalPort", RESERVATIONS + "1.Yiaddr"} <= _differs(saved)
    plan = _json("restore", str(saved))["changes"]
    assert {(change["kind"], change["path"]) for change in plan} == {("add", FORWARDS), ("add", RESERVATIONS)}
    back = _apply("restore", str(saved))
    assert back.exit_code == 0, back.output
    assert _rows(new_hub, RESERVATIONS) == reservation
    again = _rows(new_hub, FORWARDS)
    kept = ("1.Enable", "1.Protocol", "1.ExternalPort", "1.InternalPort", "1.InternalClient")
    assert {name: again[name] for name in kept} == {name: forward[name] for name in kept}
    assert _json("restore", str(saved))["changes"] == []


def test_the_first_forward_through_the_broker(
    wired: dict[str, Any], agent: FakeAgent, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Over MQTT an answer with nothing in it is a message like any other, and has to arrive as one."""
    wired["password"] = "secret"
    _emptied(agent)
    monkeypatch.setattr("hubctl.changes.time", ticking())
    assert _json("portmap", "list") == []
    assert _json("dhcp", "list")["reservations"] == []
    done = _apply(*PLEX)
    assert done.exit_code == 0, done.output
    assert agent.data[FORWARDS + "1.ExternalPort"] == "32400"
    [rule] = _json("portmap", "list")
    assert rule["index"] == 1


def test_the_only_reservation_can_be_removed_and_made_again(new_hub: FakeAgent) -> None:
    assert _apply(*RESERVE).exit_code == 0
    gone = _apply("dhcp", "unreserve", "1")
    assert gone.exit_code == 0, gone.output
    assert _rows(new_hub, RESERVATIONS) == {}
    assert _json("dhcp", "list")["reservations"] == []
    again = _apply(*RESERVE)
    assert again.exit_code == 0, again.output
    [kept] = _json("dhcp", "list")["reservations"]
    assert (kept["mac"], kept["ip"], kept["enabled"]) == ("02:00:00:00:00:01", "192.168.1.10", True)


def test_a_rollback_puts_back_the_only_row_of_a_table(
    new_hub: FakeAgent, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    saved = tmp_path / "new-hub.json"
    assert _run("dump", "-o", str(saved)).exit_code == 0
    assert _apply(*PLEX).exit_code == 0
    assert _apply(*RESERVE).exit_code == 0
    before = dict(new_hub.data)
    delete = DirectHub.delete
    at_the_second: list[dict[str, str]] = []

    def refuses_the_second(hub: DirectHub, *paths: str) -> list[str]:
        if at_the_second:
            return delete(hub, *paths)  # whatever the rollback itself deletes
        if len(new_hub.data) == len(before):
            return delete(hub, *paths)
        at_the_second.append(dict(new_hub.data))
        raise UspError(7004, "Invalid arguments", paths[0])

    monkeypatch.setattr(DirectHub, "delete", refuses_the_second)
    # going back to the snapshot deletes both rows, each the only one of its table
    stopped = _apply("restore", str(saved))
    assert isinstance(stopped.exception, ApplyFailed)
    [between] = at_the_second
    emptied = {table for table in (FORWARDS, RESERVATIONS) if not any(k.startswith(table) for k in between)}
    assert len(emptied) == 1  # the first delete was done, and left its table empty
    assert new_hub.data == before
