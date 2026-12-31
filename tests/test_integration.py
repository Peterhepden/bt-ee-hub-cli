"""End-to-end tests: UspClient <-> real MQTT broker <-> fake USP agent."""

from __future__ import annotations

import pytest

from hubctl import model
from hubctl.errors import ConnectionFailed, RequestTimeout, UspError
from hubctl.transport import AccessLevel, UspClient
from tests.fake_hub import SERIAL, FakeAgent, FakeBroker, free_port


def _client(broker: FakeBroker, *, admin: bool = False, ws: bool = False, timeout: float = 10) -> UspClient:
    url = f"ws://127.0.0.1:{broker.ws_port}/ws" if ws else f"mqtt://127.0.0.1:{broker.tcp_port}"
    if admin:
        return UspClient(url, SERIAL, level=AccessLevel.ADMIN, password="secret", timeout=timeout)
    return UspClient(url, SERIAL, timeout=timeout)


def test_open_level_reads_device_info(broker: FakeBroker, agent: FakeAgent) -> None:
    with _client(broker) as hub:
        info = model.device_info(hub)
    assert info.model == "Smart Hub TEST"
    assert agent.requests == [("open", "usp-gui-open")]


def test_open_level_gets_no_values_for_private_data(broker: FakeBroker, agent: FakeAgent) -> None:
    with _client(broker) as hub:
        assert hub.get("Device.Hosts.Host.") == []


def test_admin_level_reads_hosts_and_port_maps(broker: FakeBroker, agent: FakeAgent) -> None:
    with _client(broker, admin=True) as hub:
        hosts = model.hosts(hub)
        rules = model.port_mappings(hub)
        interfaces = model.ip_interfaces(hub)
    assert [h.name for h in hosts] == ["media-server", "laptop"]
    assert rules[0].name == "Plex"
    assert rules[0].origin == "Controller"
    assert rules[0].external_port == 32400
    assert interfaces[1].ipv4_addresses == ["203.0.113.7"]
    assert {level for level, _ in agent.requests} == {"admin"}


def test_websocket_transport(broker: FakeBroker, agent: FakeAgent) -> None:
    with _client(broker, ws=True) as hub:
        assert model.device_info(hub).software_version == "r0.0.0-TEST"


def test_several_requests_on_one_connection(broker: FakeBroker, agent: FakeAgent) -> None:
    with _client(broker, admin=True) as hub:
        for _ in range(5):
            assert hub.get("Device.DeviceInfo.ModelName")[0].params == {"ModelName": "Smart Hub TEST"}
    assert len(agent.requests) == 5


def test_wildcard_get(broker: FakeBroker, agent: FakeAgent) -> None:
    with _client(broker, admin=True) as hub:
        flat = {k: v for r in hub.get("Device.Hosts.Host.*.HostName") for k, v in r.full().items()}
    assert flat == {"Device.Hosts.Host.1.HostName": "media-server", "Device.Hosts.Host.2.HostName": "laptop"}


def test_get_instances(broker: FakeBroker, agent: FakeAgent) -> None:
    with _client(broker, admin=True) as hub:
        found = hub.get_instances("Device.Hosts.Host.", first_level_only=True)
    assert [i.path for i in found] == ["Device.Hosts.Host.1.", "Device.Hosts.Host.2."]


def test_invalid_path_raises(broker: FakeBroker, agent: FakeAgent) -> None:
    with _client(broker, admin=True) as hub, pytest.raises(UspError) as exc:
        hub.get("Device.NoSuchThing.")
    assert exc.value.code == 7026


def test_silent_agent_times_out(broker: FakeBroker, agent: FakeAgent) -> None:
    agent.silent = True
    with _client(broker, timeout=1) as hub, pytest.raises(RequestTimeout):
        hub.get("Device.DeviceInfo.")


def test_nothing_listening() -> None:
    client = UspClient(f"mqtt://127.0.0.1:{free_port()}", SERIAL, timeout=2)
    with pytest.raises(ConnectionFailed):
        client.connect()


def test_request_after_close_fails(broker: FakeBroker, agent: FakeAgent) -> None:
    hub = _client(broker)
    hub.connect()
    hub.close()
    with pytest.raises(ConnectionFailed):
        hub.get("Device.DeviceInfo.")
