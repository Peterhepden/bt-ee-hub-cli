"""The transport when the hub says no, says nothing or goes away. Mostly against a broker
answered by hand over a loopback socket: a real one won't refuse a login or hang up on request."""

from __future__ import annotations

import socket
import ssl
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from typing import Any
from urllib.parse import unquote

import paho.mqtt.client as mqtt
import pytest
from typer.testing import CliRunner

from hubctl import cli, hub, model, trust, usp
from hubctl.errors import (
    AuthenticationFailed,
    CertificateMismatch,
    ConnectionFailed,
    ConnectionLost,
    UspError,
)
from hubctl.transport import AccessLevel, UspClient, agent_id
from tests.conftest import DATA_DIR
from tests.fake_hub import SERIAL, FakeAgent

ACCEPTED, UNAVAILABLE, BAD_PASSWORD, NOT_AUTHORISED = 0, 3, 4, 5  # answers to a login (CONNACK)
CONNECT, PUBLISH, SUBSCRIBE = 1, 3, 8  # MQTT packet types


class Broker:
    """An MQTT 3.1.1 broker for one connection at a time, which keeps count of what it is sent.

    ``connack`` is its answer to a login (None: no answer at all) and ``suback`` whether it
    confirms subscriptions. With an ``agent`` behind it requests are answered as a hub would;
    without one they get no answer. The connection is closed when a request of the kind
    ``drop_at`` arrives, or once one of the kind ``drop_after`` has been answered.
    """

    def __init__(
        self,
        connack: int | None = ACCEPTED,
        *,
        suback: bool = True,
        agent: FakeAgent | None = None,
        drop_at: str | None = None,
        drop_after: str | None = None,
    ) -> None:
        self._server = socket.create_server(("127.0.0.1", 0))
        self._server.settimeout(0.05)
        self.url = f"mqtt://127.0.0.1:{self._server.getsockname()[1]}"
        self.seen: list[int] = []  # the type of every packet, in the order they came
        self._connack, self._suback, self._agent = connack, suback, agent
        self._drop_at, self._drop_after = drop_at, drop_after
        self._stopped = threading.Event()
        self._second_login = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stopped.set()
        self._thread.join(5)
        self._server.close()

    def logins(self, wait: float = 0.0) -> int:
        """How many times a client has logged in, after giving another one ``wait`` seconds to come."""
        self._second_login.wait(wait)
        return self.seen.count(CONNECT)

    def _serve(self) -> None:
        while not self._stopped.is_set():
            try:
                conn, _ = self._server.accept()
            except TimeoutError:
                continue
            with conn, suppress(OSError):  # a client that left while it was being answered
                conn.settimeout(0.05)
                self._talk(conn)

    def _talk(self, conn: socket.socket) -> None:
        while (packet := self._packet(conn)) is not None:
            kind, flags, body = packet
            self.seen.append(kind)
            if kind == CONNECT:
                if self.seen.count(CONNECT) > 1:
                    self._second_login.set()
                if self._connack is not None:
                    conn.sendall(bytes([0x20, 2, 0, self._connack]))
            elif kind == SUBSCRIBE and self._suback:
                conn.sendall(bytes([0x90, 3]) + body[:2] + b"\x01")
            elif kind == PUBLISH and not self._answer(conn, flags, body):
                return

    def _answer(self, conn: socket.socket, flags: int, body: bytes) -> bool:
        """Deal with one request. False: the connection is to be closed now."""
        size = int.from_bytes(body[:2], "big")
        topic, rest = body[2 : 2 + size].decode(), body[2 + size :]
        if flags & 0b0110:  # sent with QoS 1: it carries a packet number, to be acknowledged
            conn.sendall(bytes([0x40, 2]) + rest[:2])
            rest = rest[2:]
        record, msg = usp.unwrap(rest)
        asked: str | None = msg.body.request.WhichOneof("req_type")
        if asked == self._drop_at:
            return False
        if self._agent is not None:
            _, serial, _, level, *_ = topic.split("/")
            answer = usp.wrap(self._agent.answer(msg, level), to_id=record.from_id, from_id=agent_id(serial))
            reply_to = unquote(topic.split("/reply-to=", 1)[1]).encode()
            packet = len(reply_to).to_bytes(2, "big") + reply_to + answer
            conn.sendall(bytes([0x30]) + _length(len(packet)) + packet)
        return asked != self._drop_after

    def _packet(self, conn: socket.socket) -> tuple[int, int, bytes] | None:
        """The next packet as (type, flags, body), or None once the client has gone."""
        head = self._read(conn, 1)
        if not head:
            return None
        length = shift = 0
        while True:
            byte = self._read(conn, 1)
            if not byte:
                return None
            length |= (byte[0] & 0x7F) << shift
            shift += 7
            if not byte[0] & 0x80:
                break
        body = self._read(conn, length)
        return (head[0] >> 4, head[0] & 0x0F, body) if len(body) == length else None

    def _read(self, conn: socket.socket, size: int) -> bytes:
        data = b""
        while len(data) < size and not self._stopped.is_set():
            try:
                more = conn.recv(size - len(data))
            except TimeoutError:
                continue
            except OSError:
                break
            if not more:
                break
            data += more
        return data


def _length(size: int) -> bytes:
    """A packet's length as MQTT writes it: seven bits a byte, the lowest first."""
    out = bytearray()
    while True:
        size, low = divmod(size, 128)
        out.append(low | (0x80 if size else 0))
        if not size:
            return bytes(out)


@contextmanager
def broker(connack: int | None = ACCEPTED, **behaviour: Any) -> Iterator[Broker]:
    server = Broker(connack, **behaviour)
    try:
        yield server
    finally:
        server.stop()


def _admin(server: Broker, timeout: float = 5) -> UspClient:
    return UspClient(server.url, SERIAL, level=AccessLevel.ADMIN, password="pw", timeout=timeout)


def _all_ended(threads: set[threading.Thread]) -> bool:
    """True once every thread started since ``threads`` was noted has finished (given a moment)."""
    started = [thread for thread in threading.enumerate() if thread not in threads]
    for thread in started:
        thread.join(3)
    return not any(thread.is_alive() for thread in started)


# -- logging in -------------------------------------------------------------------------


@pytest.mark.parametrize("answer", [BAD_PASSWORD, NOT_AUTHORISED])
def test_a_refused_login_is_tried_once_and_never_again(answer: int) -> None:
    """The hub counts failed logins and locks its web page after a few."""
    with broker(answer) as server:
        running = set(threading.enumerate())
        client = _admin(server)
        with pytest.raises(AuthenticationFailed):
            client.connect()
        assert _all_ended(running)  # nothing of the client is left that could try again
        assert server.logins(wait=0.3) == 1


def test_a_connection_the_hub_drops_is_not_logged_in_to_again() -> None:
    """Left to itself the MQTT library reconnects a second later, with the admin password."""
    with broker(drop_at="get") as server:
        running = set(threading.enumerate())
        client = _admin(server)
        client.connect()
        try:
            with pytest.raises(ConnectionLost):
                client.get("Device.DeviceInfo.")
            assert _all_ended(running)
            assert server.logins() == 1
        finally:
            client.close()


def test_a_hub_that_is_not_ready_is_not_called_a_wrong_password() -> None:
    with broker(UNAVAILABLE) as server:
        client = _admin(server)
        with pytest.raises(ConnectionFailed, match="refused the connection"):
            client.connect()
        assert server.logins() == 1


def test_a_login_that_gets_no_answer_is_given_up_at_the_timeout() -> None:
    with broker(connack=None) as server:
        client = UspClient(server.url, SERIAL, timeout=0.5)
        began = time.monotonic()
        with pytest.raises(ConnectionFailed, match="no answer from the MQTT broker"):
            client.connect()
        assert 0.45 <= time.monotonic() - began < 5
        assert server.seen.count(SUBSCRIBE) == 0
        assert server.logins() == 1


def test_a_subscription_that_is_never_confirmed_is_given_up_at_the_timeout() -> None:
    with broker(suback=False) as server:
        client = UspClient(server.url, SERIAL, timeout=0.5)
        began = time.monotonic()
        with pytest.raises(ConnectionFailed, match="did not confirm the subscription"):
            client.connect()
        assert 0.45 <= time.monotonic() - began < 5


def test_a_subscription_that_could_not_be_sent_is_not_waited_for() -> None:
    client = UspClient("mqtt://127.0.0.1", "SN", timeout=1)

    class Full:
        def subscribe(self, topic: str, qos: int) -> tuple[int, None]:
            return mqtt.MQTT_ERR_QUEUE_SIZE, None

    with pytest.raises(ConnectionFailed, match="subscribe failed"):
        client._subscribe(Full(), "/x")  # type: ignore[arg-type]


def test_a_certificate_that_changed_is_called_that_not_a_connection_problem() -> None:
    """The first thing asked of a hub is its serial number, over HTTPS."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(DATA_DIR / "other.pem", DATA_DIR / "other.key")
    listener = socket.create_server(("127.0.0.1", 0))
    listener.settimeout(10)

    def serve() -> None:
        try:
            conn, _ = listener.accept()
            with context.wrap_socket(conn, server_side=True) as tls:
                tls.recv(1)
        except (OSError, ssl.SSLError):
            pass

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    pinned = trust.pinned_context((DATA_DIR / "hub.pem").read_text())
    try:
        with pytest.raises(CertificateMismatch):
            hub.discover_serial(f"127.0.0.1:{listener.getsockname()[1]}", pinned, timeout=5)
    finally:
        thread.join(5)
        listener.close()


# -- once connected ---------------------------------------------------------------------


def test_a_request_in_flight_when_the_connection_drops_fails_at_once() -> None:
    with broker(drop_at="get") as server:
        client = _admin(server, timeout=10)
        client.connect()
        began = time.monotonic()
        try:
            with pytest.raises(ConnectionLost):
                client.get("Device.DeviceInfo.")
        finally:
            client.close()
        assert time.monotonic() - began < 5


def test_a_request_after_the_connection_dropped_fails_without_waiting() -> None:
    with broker(drop_at="get") as server:
        client = _admin(server, timeout=2)
        client.connect()
        try:
            with pytest.raises(ConnectionLost):
                client.get("Device.DeviceInfo.")
            with pytest.raises(ConnectionFailed, match="publish failed"):
                client.get_instances("Device.Hosts.Host.")
        finally:
            client.close()


def test_a_command_in_flight_when_the_connection_drops_fails_at_once() -> None:
    with broker(agent=FakeAgent(), drop_after="operate") as server:
        client = _admin(server)
        client.connect()
        began = time.monotonic()
        try:
            with pytest.raises(ConnectionLost):
                client.run_command(model.IPPING, {"Host": "192.0.2.1"}, wait=10)
        finally:
            client.close()
        assert time.monotonic() - began < 5


def test_a_command_needs_a_connection() -> None:
    with pytest.raises(ConnectionFailed, match="not connected"):
        UspClient("mqtt://127.0.0.1", "SN").run_command("Device.Reboot()")


class MakesNoRow(FakeAgent):
    def _add(self, msg: usp.Msg, resp: usp.Msg) -> None:
        resp.body.response.add_resp.SetInParent()


def test_an_add_the_hub_answers_without_a_row_is_an_error() -> None:
    with broker(agent=MakesNoRow()) as server, _admin(server) as client:
        with pytest.raises(UspError, match="expected one created object, got 0"):
            client.add("Device.NAT.PortMapping.", {"Enable": "false"})
        assert server.seen.count(PUBLISH) == 1


# -- the command line, through the real client -------------------------------------------


def test_a_ping_the_hub_refuses_at_once_is_an_error_and_leaves_nothing_behind(
    wired: dict[str, Any], agent: FakeAgent, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(msg: usp.Msg, resp: usp.Msg) -> None:
        command = msg.body.request.operate.command
        failure = resp.body.response.operate_resp.operation_results.add(executed_command=command).cmd_failure
        failure.err_code, failure.err_msg = 7022, "Command failure"

    wired["password"] = "secret"
    monkeypatch.setattr(agent, "_operate", refuse)
    began = time.monotonic()
    result = CliRunner().invoke(cli.app, ["ping", "192.0.2.1", "-c", "1"])
    assert isinstance(result.exception, UspError)  # the hub's own reason, not "no replies"
    assert result.exception.code == 7022
    assert time.monotonic() - began < 5  # it did not wait for a result that was never coming
    ids = {v for k, v in agent.data.items() if k.startswith("Device.LocalAgent.Subscription.") and ".ID" in k}
    assert ids == {"boot"}
