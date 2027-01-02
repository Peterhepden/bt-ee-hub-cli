"""The transport against a broker that misbehaves on purpose: it goes quiet, hangs up or
refuses a login. Answered by hand over a loopback socket, since a real broker won't do these."""

from __future__ import annotations

import _thread
import socket
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager

import paho.mqtt.client as mqtt
import pytest
from paho.mqtt.enums import CallbackAPIVersion

from hubctl.errors import AuthenticationFailed, ConnectionFailed, RequestTimeout
from hubctl.transport import AccessLevel, UspClient

FINE = "fine"  # logs in and confirms subscriptions; requests get no answer (there is no hub behind it)
HANGS_UP = "hangs up"  # logs in, then closes the connection when asked to subscribe
REFUSES = "refuses"  # answers the login with "not authorised"


class Broker:
    """One MQTT 3.1.1 connection after another, each handled the way ``script`` says."""

    def __init__(self, *script: str) -> None:
        self._server = socket.create_server(("127.0.0.1", 0))
        self.url = f"mqtt://127.0.0.1:{self._server.getsockname()[1]}"
        self._script = script
        threading.Thread(target=self._serve, daemon=True).start()

    def stop(self) -> None:
        self._server.close()

    def _serve(self) -> None:
        for behaviour in self._script:
            try:
                conn, _ = self._server.accept()
            except OSError:  # stopped
                return
            with conn:
                self._talk(conn, behaviour)

    def _talk(self, conn: socket.socket, behaviour: str) -> None:
        while (packet := _packet(conn)) is not None:
            kind, body = packet
            if kind == 1:  # CONNECT
                conn.sendall(bytes([0x20, 2, 0, 5 if behaviour == REFUSES else 0]))
            elif kind == 8:  # SUBSCRIBE
                if behaviour == HANGS_UP:
                    return
                conn.sendall(bytes([0x90, 3]) + body[:2] + b"\x01")
            # anything else (a request, a keepalive ping) gets no answer


def _packet(conn: socket.socket) -> tuple[int, bytes] | None:
    """The next MQTT packet as (type, body), or None once the client has gone."""
    try:
        head = conn.recv(1)
        if not head:
            return None
        length = shift = 0
        while True:
            byte = conn.recv(1)[0]
            length |= (byte & 0x7F) << shift
            shift += 7
            if not byte & 0x80:
                break
        body = b""
        while len(body) < length:
            more = conn.recv(length - len(body))
            if not more:
                return None
            body += more
    except (OSError, IndexError):
        return None
    return head[0] >> 4, body


@contextmanager
def broker(*script: str) -> Iterator[str]:
    server = Broker(*script)
    try:
        yield server.url
    finally:
        server.stop()


def test_close_is_quick_when_the_hub_has_stopped_answering() -> None:
    """It took about a minute: close() waited for the network thread before telling it to stop,
    and that thread doesn't stop while a request is still unanswered."""
    with broker(FINE) as url:
        client = UspClient(url, "SN", timeout=0.5)
        client.connect()
        with pytest.raises(RequestTimeout):
            client.get("Device.DeviceInfo.")
        began = time.monotonic()
        client.close()
        assert time.monotonic() - began < 5


def test_ctrl_c_ends_a_wait_within_a_moment() -> None:
    """On Windows one long wait can't be interrupted: Ctrl+C did nothing until the timeout."""
    with broker(FINE) as url:
        client = UspClient(url, "SN", timeout=30)
        client.connect()
        ctrl_c = threading.Timer(0.3, _thread.interrupt_main)
        ctrl_c.start()
        began = time.monotonic()
        try:
            with pytest.raises(KeyboardInterrupt):
                client.get("Device.DeviceInfo.")
        finally:
            ctrl_c.cancel()
            client.close()
        assert time.monotonic() - began < 5


def test_a_connection_lost_while_subscribing_is_noticed_at_once() -> None:
    """It waited the whole timeout, then said the broker hadn't confirmed the subscription."""
    with broker(HANGS_UP) as url:
        client = UspClient(url, "SN", timeout=30)
        began = time.monotonic()
        with pytest.raises(ConnectionFailed, match="before the subscription was confirmed"):
            client.connect()
        assert time.monotonic() - began < 5


def test_connecting_again_starts_from_nothing() -> None:
    """A second connect() on the same client believed the first one's answers: a login the hub
    now refuses passed for a success."""
    with broker(FINE, REFUSES) as url:
        client = UspClient(url, "SN", level=AccessLevel.ADMIN, password="pw", timeout=5)
        client.connect()
        client.close()
        with pytest.raises(AuthenticationFailed):
            client.connect()


def test_with_on_a_connected_client_does_not_log_in_again() -> None:
    """`open_hub` hands over a client that is connected. `with` connected it a second time, and
    at the admin level that sent the password a second time."""
    with broker(FINE, REFUSES) as url:  # a second login would be refused
        client = UspClient(url, "SN", level=AccessLevel.ADMIN, password="pw", timeout=5)
        assert not client.connected
        client.connect()
        assert client.connected
        with client as same:
            assert same is client
            assert client.connected
        assert not client.connected


def test_with_connects_a_client_that_is_not_connected() -> None:
    with broker(FINE) as url, UspClient(url, "SN", timeout=5) as client:
        assert client.connected


def test_a_refused_login_is_not_raised_again_once_the_hub_accepts() -> None:
    with broker(REFUSES, FINE) as url:
        client = UspClient(url, "SN", level=AccessLevel.ADMIN, password="pw", timeout=5)
        with pytest.raises(AuthenticationFailed):
            client.connect()
        client.connect()
        client.close()


def test_a_message_with_a_broken_topic_does_not_end_the_network_thread() -> None:
    client = UspClient("mqtt://127.0.0.1:1", "012345-X")
    message = mqtt.MQTTMessage(topic=b"\xff")  # not text: even reading .topic fails
    message.payload = b"junk"
    client._on_message(mqtt.Client(CallbackAPIVersion.VERSION2), None, message)
