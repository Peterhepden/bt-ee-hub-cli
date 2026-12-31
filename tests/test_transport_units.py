from __future__ import annotations

import paho.mqtt.client as mqtt
import pytest
from paho.mqtt.packettypes import PacketTypes
from paho.mqtt.reasoncodes import ReasonCode

from hubctl.errors import AuthenticationFailed, ConnectionFailed, ConnectionLost
from hubctl.transport import AccessLevel, Endpoint, UspClient, _Pending, _wait, agent_id, build_topics


def test_topics_match_the_hub_gui() -> None:
    topics = build_topics("SN", AccessLevel.ADMIN, "dev-1")
    assert topics.request == "/SN/usp/admin/request"
    assert topics.reply == "/SN/usp/admin/reply-to/dev-1"
    assert topics.publish == "/SN/usp/admin/request/reply-to=%2FSN%2Fusp%2Fadmin%2Freply-to%2Fdev-1"


def test_ids() -> None:
    assert agent_id("SN") == "os::012345-SN"
    assert AccessLevel.OPEN.controller_id == "usp-gui-open"
    assert AccessLevel.ADMIN.controller_id == "usp-gui-admin"


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("wss://192.168.1.254/ws", Endpoint("wss", "192.168.1.254", 443, "/ws")),
        ("ws://localhost:9001/ws", Endpoint("ws", "localhost", 9001, "/ws")),
        ("mqtt://127.0.0.1", Endpoint("mqtt", "127.0.0.1", 1883, "/")),
    ],
)
def test_endpoint_parse(url: str, expected: Endpoint) -> None:
    assert Endpoint.parse(url) == expected


def test_endpoint_rejects_other_schemes() -> None:
    with pytest.raises(ValueError, match="unsupported"):
        Endpoint.parse("https://192.168.1.254/")


def test_admin_level_needs_a_password() -> None:
    with pytest.raises(ValueError, match="password"):
        UspClient("mqtt://127.0.0.1", "SN", level=AccessLevel.ADMIN)


@pytest.mark.parametrize(
    ("code", "error"),
    [(134, AuthenticationFailed), (135, AuthenticationFailed), (136, ConnectionFailed)],
)
def test_connack_failures_map_to_errors(code: int, error: type[Exception]) -> None:
    client = UspClient("mqtt://127.0.0.1", "SN", level=AccessLevel.ADMIN, password="pw")
    client._on_connect(None, None, None, ReasonCode(PacketTypes.CONNACK, identifier=code), None)  # type: ignore[arg-type]
    assert isinstance(client._connect_error, error)
    assert client._connected.is_set()


def test_suback_arriving_before_the_mid_is_known_still_counts() -> None:
    """Regression: paho's network thread can deliver the SUBACK before
    subscribe() returns, which used to make connect() time out."""
    client = UspClient("mqtt://127.0.0.1:1883", "S", timeout=1)
    client._on_subscribe(None, None, 7, [], None)  # type: ignore[arg-type]
    assert client._expect_suback(7).is_set()


def test_suback_for_another_mid_is_ignored() -> None:
    client = UspClient("mqtt://127.0.0.1:1883", "S", timeout=1)
    waiter = client._expect_suback(8)
    client._on_subscribe(None, None, 9, [], None)  # type: ignore[arg-type]
    assert not waiter.is_set()
    client._on_subscribe(None, None, 8, [], None)  # type: ignore[arg-type]
    assert waiter.is_set()


class _Code:
    def __init__(self, failure: bool) -> None:
        self.is_failure = failure


def test_a_refused_subscription_is_an_error_not_a_timeout() -> None:
    client = UspClient("mqtt://127.0.0.1", "SN")

    class Broker:
        def subscribe(self, topic: str, qos: int) -> tuple[int, int]:
            client._on_subscribe(self, None, 7, [_Code(True)], None)  # type: ignore[arg-type]
            return 0, 7

    with pytest.raises(ConnectionFailed, match="refused"):
        client._subscribe(Broker(), "/x")  # type: ignore[arg-type]


def test_a_notification_topic_that_is_refused_is_called_that() -> None:
    client = UspClient("mqtt://127.0.0.1", "SN")

    class Broker:
        def subscribe(self, topic: str, qos: int) -> tuple[int, int]:
            client._on_subscribe(self, None, 7, [_Code(True)], None)  # type: ignore[arg-type]
            return 0, 7

    with pytest.raises(ConnectionFailed, match="its notification topic"):
        client._subscribe(Broker(), client.topics.notify)  # type: ignore[arg-type]
    with pytest.raises(ConnectionFailed, match="its answer topic"):
        client._subscribe(Broker(), client.topics.reply)  # type: ignore[arg-type]


def test_a_subscription_asked_for_after_the_connection_went_does_not_wait() -> None:
    client = UspClient("mqtt://127.0.0.1", "SN", timeout=30)
    client._connected.set()
    client._on_disconnect(None, None, None, "gone", None)  # type: ignore[arg-type]

    class Broker:
        def subscribe(self, topic: str, qos: int) -> tuple[int, int]:
            return 0, 7

    with pytest.raises(ConnectionFailed, match=r"the hub closed the connection \(gone\) before"):
        client._subscribe(Broker(), "/x")  # type: ignore[arg-type]


def test_a_connection_that_is_gone_before_the_subscription_is_asked_for_reads_the_same() -> None:
    """Which of the two happens is a matter of timing, so both get one message."""
    client = UspClient("mqtt://127.0.0.1", "SN", timeout=30)
    client._connected.set()

    class Broker:
        def subscribe(self, topic: str, qos: int) -> tuple[int, None]:
            return mqtt.MQTT_ERR_NO_CONN, None  # the library's "The client is not currently connected."

    with pytest.raises(
        ConnectionFailed, match=r"^the connection closed before the subscription was confirmed$"
    ):
        client._subscribe(Broker(), "/x")  # type: ignore[arg-type]
    client._on_disconnect(None, None, None, "gone", None)  # type: ignore[arg-type]
    with pytest.raises(ConnectionFailed, match=r"the hub closed the connection \(gone\) before"):
        client._subscribe(Broker(), "/x")  # type: ignore[arg-type]


def test_a_serial_number_with_a_wildcard_is_a_connection_problem() -> None:
    """paho refuses to publish to such a topic with a ValueError, which nothing caught."""
    client = UspClient("mqtt://127.0.0.1", "+")

    class Broker:
        def publish(self, topic: str, payload: bytes, qos: int) -> None:
            raise ValueError("Publish topic cannot contain wildcards.")

    client._client = Broker()  # type: ignore[assignment]
    with pytest.raises(ConnectionFailed, match="wildcards"):
        client.get("Device.DeviceInfo.")


def test_wait_gives_up_at_the_deadline_and_returns_early_when_set() -> None:
    import threading
    import time

    event = threading.Event()
    began = time.monotonic()
    assert not _wait(event, 0.5)
    assert 0.45 <= time.monotonic() - began < 2
    threading.Timer(0.1, event.set).start()
    began = time.monotonic()
    assert _wait(event, 30)
    assert time.monotonic() - began < 2


def test_a_dropped_connection_says_the_request_may_have_arrived() -> None:
    client = UspClient("mqtt://127.0.0.1", "SN")
    pending = _Pending()
    client._pending["1"] = pending
    client._connected.set()
    client._on_disconnect(None, None, None, "gone", None)  # type: ignore[arg-type]
    assert isinstance(pending.error, ConnectionLost)
