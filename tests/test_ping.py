"""Ping from the hub: an asynchronous Operate answered by an OperationComplete notification."""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Iterator
from typing import Any

import pytest
from typer.testing import CliRunner

from hubctl import cli, model, usp
from hubctl.errors import RequestTimeout, UspError
from hubctl.transport import AccessLevel, UspClient
from tests.fake_hub import SERIAL, FakeAgent, FakeBroker

runner = CliRunner()


@pytest.fixture
def hub(broker: FakeBroker, agent: FakeAgent) -> Iterator[UspClient]:
    with UspClient(
        f"mqtt://127.0.0.1:{broker.tcp_port}", SERIAL, level=AccessLevel.ADMIN, password="pw", timeout=10
    ) as client:
        yield client


def _subscriptions(agent: FakeAgent) -> set[str]:
    return {
        v
        for k, v in agent.data.items()
        if k.startswith("Device.LocalAgent.Subscription.") and k.endswith(".ID")
    }


def test_ping_waits_for_its_own_operation_complete(hub: UspClient, agent: FakeAgent) -> None:
    result = model.ping(hub, "8.8.8.8", count=3)
    assert result == model.PingResult("8.8.8.8", "Complete", 3, 3, 11.484, 13.706, 15.734, None)
    assert result.ok
    assert result.lost == 0
    command, args = agent.commands[-1]
    assert command == model.IPPING
    assert args["NumberOfRepetitions"] == "3"
    assert args["ProtocolVersion"] == "IPv4"


def test_the_temporary_subscription_is_removed(hub: UspClient, agent: FakeAgent) -> None:
    before = _subscriptions(agent)
    model.ping(hub, "8.8.8.8", count=1)
    assert _subscriptions(agent) == before == {"boot"}


def test_subscription_is_removed_even_after_a_timeout(hub: UspClient, agent: FakeAgent) -> None:
    agent.async_silent = True
    with pytest.raises(RequestTimeout, match="did not finish"):
        hub.run_command(model.IPPING, {"Host": "8.8.8.8"}, wait=1)
    assert _subscriptions(agent) == {"boot"}


def test_subscription_is_removed_when_the_answer_to_its_add_came_too_late(
    broker: FakeBroker, agent: FakeAgent, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without the answer the row's path isn't known, so it is found by its ID."""
    add = agent._add
    made = threading.Event()

    def slow_add(msg: usp.Msg, resp: usp.Msg) -> None:
        time.sleep(1.3)  # longer than the client waits
        add(msg, resp)
        made.set()

    monkeypatch.setattr(agent, "_add", slow_add)
    url = f"mqtt://127.0.0.1:{broker.tcp_port}"
    with UspClient(url, SERIAL, level=AccessLevel.ADMIN, password="pw", timeout=1) as client:
        with pytest.raises(RequestTimeout, match="ADD"):
            client.run_command(model.IPPING, {"Host": "8.8.8.8"}, wait=1)
        assert made.wait(5)  # the hub did make the row, after the client had given up on the answer
        assert _subscriptions(agent) == {"boot"}


def test_a_refused_subscription_row_is_not_looked_for(hub: UspClient, agent: FakeAgent) -> None:
    agent.tables.discard("Device.LocalAgent.Subscription.")  # the fake hub then refuses the Add
    asked = len(agent.requests)
    with pytest.raises(UspError):
        hub.run_command(model.IPPING, {"Host": "8.8.8.8"}, wait=1)
    assert len(agent.requests) == asked + 1  # the Add alone


def test_ping_works_again_after_connecting_again(hub: UspClient, agent: FakeAgent) -> None:
    """The second connection never listened for results: it thought it still did."""
    assert model.ping(hub, "8.8.8.8", count=1).ok
    hub.close()
    hub.connect()
    assert model.ping(hub, "8.8.8.8", count=1, timeout_ms=100).ok
    assert _subscriptions(agent) == {"boot"}


def test_command_failure_in_the_notification_is_raised(hub: UspClient, agent: FakeAgent) -> None:
    with pytest.raises(UspError, match="Internal error"):
        model.ping(hub, "crash.invalid")
    assert _subscriptions(agent) == {"boot"}


def test_unresolvable_host_and_total_loss(hub: UspClient) -> None:
    bad = model.ping(hub, "nowhere.invalid", count=2)
    assert bad.status == "Error_CannotResolveHostName"
    assert not bad.ok
    assert bad.avg_ms is None
    lost = model.ping(hub, "192.0.2.1", count=2)
    assert (lost.sent, lost.received, lost.lost, lost.ok) == (2, 0, 2, False)


def test_synchronous_commands_still_work_through_run_command(hub: UspClient) -> None:
    assert hub.run_command("Device.Reboot()") == {}


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"host": "two words"}, "not a host"),
        ({"host": "x", "count": 0}, "count"),
        ({"host": "x", "size": 0}, "size"),
        ({"host": "x", "timeout_ms": 5}, "timeout"),
    ],
)
def test_ping_validates_input(hub: UspClient, kwargs: dict[str, Any], message: str) -> None:
    with pytest.raises(ValueError, match=message):
        model.ping(hub, **kwargs)


# -- protocol pieces ----------------------------------------------------------------


def test_operation_complete_round_trip() -> None:
    note = usp.build_oper_complete_notify(
        "sub-1", "Device.IP.Diagnostics.IPPing()", "k1", {"Status": "Complete"}
    )
    _, msg = usp.unwrap(usp.wrap(note, to_id="a", from_id="b"))
    assert usp.is_notify(msg)
    done = usp.parse_operation_complete(msg)
    assert done == usp.OperationComplete(
        "sub-1", "k1", "Device.IP.Diagnostics.IPPing()", {"Status": "Complete"}
    )
    failed = usp.parse_operation_complete(
        usp.build_oper_complete_notify("s", "Device.X()", "k", error=(7002, "boom"))
    )
    assert failed is not None
    with pytest.raises(UspError, match="boom"):
        failed.raise_for_error()


def test_parse_operate_start_async_and_sync() -> None:
    msg = usp.Msg()
    res = msg.body.response.operate_resp.operation_results.add(
        executed_command="Device.IP.Diagnostics.IPPing()"
    )
    res.req_obj_path = "Device.LocalAgent.Request.1"
    assert usp.parse_operate_start(msg) == usp.OperateStarted(request_path="Device.LocalAgent.Request.1")
    msg2 = usp.Msg()
    msg2.body.response.operate_resp.operation_results.add().req_output_args.output_args["A"] = "1"
    assert usp.parse_operate_start(msg2) == usp.OperateStarted(outputs={"A": "1"})


def test_notify_resp() -> None:
    msg = usp.build_notify_resp("sub-1", "m1")
    assert msg.header.msg_id == "m1"
    assert msg.body.response.notify_resp.subscription_id == "sub-1"


# -- CLI ----------------------------------------------------------------------------


def test_cli_ping(wired: dict[str, Any]) -> None:
    wired["password"] = "secret"
    result = runner.invoke(cli.app, ["ping", "8.8.8.8", "-c", "2"])
    assert result.exit_code == 0, result.output
    assert "2/2 replies" in result.stdout
    assert "11.484/13.706/15.734 ms" in result.stdout
    result = runner.invoke(cli.app, ["--json", "ping", "192.0.2.1", "-c", "2"])
    assert result.exit_code == 1
    data = json.loads(result.stdout)
    assert data["ok"] is False
    assert data["lost"] == 2


def test_cli_ping_bad_input(wired: dict[str, Any]) -> None:
    wired["password"] = "secret"
    result = runner.invoke(cli.app, ["ping", "8.8.8.8", "-c", "0"])
    assert result.exit_code == 2
