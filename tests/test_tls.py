"""The certificate pin over real TLS on 127.0.0.1: which certificates it accepts and refuses,
then the way every real hub is reached (config.json over https, MQTT over WebSocket over TLS,
both checked against the pin) with a TLS front for the fake hub, and the commands that pin."""

from __future__ import annotations

import contextlib
import json
import logging
import select
import socket
import ssl
import sys
import threading
from collections.abc import Iterator

import keyring
import keyring.errors
import pytest
from typer.testing import CliRunner

from hubctl import cli, credentials, hub, trust
from hubctl.errors import CertificateMismatch
from hubctl.transport import AccessLevel, UspClient
from tests.conftest import DATA_DIR
from tests.fake_hub import SERIAL, FakeAgent, FakeBroker

ACCEPTED = 0  # OpenSSL's X509_V_OK
HAS_EXPIRED = 10  # X509_V_ERR_CERT_HAS_EXPIRED
NO_ISSUER = 20  # X509_V_ERR_UNABLE_TO_GET_ISSUER_CERT_LOCALLY

runner = CliRunner()


def _pem(name: str) -> str:
    return (DATA_DIR / f"{name}.pem").read_text(encoding="ascii")


def _server_context(name: str) -> ssl.SSLContext:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(DATA_DIR / f"{name}.pem", DATA_DIR / f"{name}.key")
    return ctx


def _ordinary(pem: str) -> ssl.SSLContext:
    """One trusted certificate, checked the usual way: what the pin would be without its two flags."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_flags &= ~ssl.VERIFY_X509_PARTIAL_CHAIN  # off already, unless a later Python turns it on
    ctx.load_verify_locations(cadata=pem)
    return ctx


def _verdict(ctx: ssl.SSLContext, shown: str) -> int:
    """What OpenSSL makes of a server that shows tests/data/<shown>.pem: 0 when it is accepted."""
    with socket.create_server(("127.0.0.1", 0)) as listener:
        listener.settimeout(10)

        def serve() -> None:
            with contextlib.suppress(OSError):  # a client that refuses the certificate hangs up
                conn, _ = listener.accept()
                with conn, _server_context(shown).wrap_socket(conn, server_side=True) as tls:
                    tls.recv(1)

        server = threading.Thread(target=serve, daemon=True)
        server.start()
        try:
            with (
                socket.create_connection(listener.getsockname(), timeout=5) as raw,
                ctx.wrap_socket(raw) as tls,
            ):
                tls.sendall(b"x")
        except ssl.SSLCertVerificationError as refused:
            return refused.verify_code
        finally:
            server.join(5)
    return ACCEPTED


# -- what the pin accepts and refuses ----------------------------------------------------


def test_a_pinned_certificate_is_still_accepted_after_it_has_expired() -> None:
    """The pin is the identity. The hub's certificate runs out before most hubs do."""
    assert _verdict(_ordinary(_pem("expired")), "expired") == HAS_EXPIRED  # what the dates alone would do
    assert _verdict(trust.pinned_context(_pem("expired")), "expired") == ACCEPTED


def test_a_certificate_issued_by_a_ca_can_be_pinned_on_its_own() -> None:
    """A real hub's certificate comes from BT's CA, which hubctl neither has nor trusts."""
    assert _verdict(_ordinary(_pem("leaf")), "leaf") == NO_ISSUER  # it is not its own issuer
    assert _verdict(trust.pinned_context(_pem("leaf")), "leaf") == ACCEPTED


def test_another_certificate_from_the_same_ca_is_refused() -> None:
    """Same issuer, same name, another key: the pin is one certificate, not everything its CA signs."""
    assert _verdict(_ordinary(_pem("ca")), "leaf2") == ACCEPTED  # fine for someone who trusts the CA
    assert _verdict(trust.pinned_context(_pem("leaf")), "leaf2") != ACCEPTED


@pytest.mark.parametrize(
    ("pinned", "shown"),
    [
        ("leaf", "other"),
        ("leaf", "expired"),  # self-signed, with the name the pinned one has
        ("expired", "other"),
        ("expired", "leaf"),
    ],
)
def test_any_other_certificate_is_refused(pinned: str, shown: str) -> None:
    assert _verdict(trust.pinned_context(_pem(pinned)), shown) != ACCEPTED


# -- the fake hub behind TLS -------------------------------------------------------------


class Front:
    """What a real hub has on port 443, for the fake one: TLS, with /config.json answered here
    and everything else passed on to the fake broker's WebSocket listener."""

    def __init__(self, ws_port: int) -> None:
        self.shows = "hub"  # the certificate in tests/data that the next connection is shown
        self.heard: list[str] = []  # the start of every request that came through TLS
        self._ws_port = ws_port
        self._listener = socket.create_server(("127.0.0.1", 0))
        self.port: int = self._listener.getsockname()[1]
        self.host = f"127.0.0.1:{self.port}"
        self._stopped = threading.Event()
        self._sockets: list[socket.socket] = []
        self._serving: list[threading.Thread] = []
        self._accepting = threading.Thread(target=self._accept, daemon=True)
        self._accepting.start()

    def stop(self) -> None:
        self._stopped.set()
        # Closing a listener doesn't end an accept() on every system; one more caller does.
        with contextlib.suppress(OSError), socket.create_connection(("127.0.0.1", self.port), timeout=5):
            pass
        self._accepting.join(5)
        self._listener.close()
        for sock in self._sockets:
            with contextlib.suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)
        for thread in self._serving:
            thread.join(5)

    def _accept(self) -> None:
        while True:
            try:
                conn, _ = self._listener.accept()
            except OSError:  # a caller that had gone again before it was answered
                if self._stopped.is_set():
                    return
                continue
            if self._stopped.is_set():
                conn.close()
                return
            thread = threading.Thread(target=self._serve, args=(conn,), daemon=True)
            self._serving.append(thread)
            thread.start()

    def _serve(self, conn: socket.socket) -> None:
        conn.settimeout(10)
        try:
            tls = _server_context(self.shows).wrap_socket(conn, server_side=True)
        except OSError:  # the client would not have the certificate
            conn.close()
            return
        self._sockets.append(tls)
        # ValueError: stop() shut the socket while it was being used here
        with tls, contextlib.suppress(OSError, ValueError):
            head = b""
            while b"\r\n\r\n" not in head:
                more = tls.recv(65536)
                if not more:
                    return  # nothing was asked: someone only came to look at the certificate
                head += more
            self.heard.append(" ".join(head.split(b"\r\n", 1)[0].decode("latin-1").split(" ")[:2]))
            if head.startswith(b"GET /config.json "):
                body = json.dumps({"SerialNumber": SERIAL}).encode()
                answer = b"HTTP/1.1 200 OK\r\nConnection: close\r\nContent-Length: %d\r\n\r\n" % len(body)
                tls.sendall(answer + body)
            else:
                self._pass_on(tls, head)

    def _pass_on(self, tls: ssl.SSLSocket, head: bytes) -> None:
        with socket.create_connection(("127.0.0.1", self._ws_port), timeout=10) as broker:
            self._sockets.append(broker)
            broker.sendall(head)
            while True:
                ready = [tls] if tls.pending() else select.select([tls, broker], [], [], 30)[0]
                if not ready:
                    return
                for source, sink in ((tls, broker), (broker, tls)):
                    if source in ready:
                        data = source.recv(65536)
                        if not data:
                            return
                        sink.sendall(data)


@pytest.fixture
def passwords(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """An empty password store in memory, in place of the operating system's."""
    stored: dict[str, str] = {}

    def set_password(service_name: str, username: str, password: str) -> None:
        stored[username] = password

    def delete_password(service_name: str, username: str) -> None:
        if username not in stored:
            raise keyring.errors.PasswordDeleteError("no such password")
        del stored[username]

    monkeypatch.setattr(keyring, "get_password", lambda service_name, username: stored.get(username))
    monkeypatch.setattr(keyring, "set_password", set_password)
    monkeypatch.setattr(keyring, "delete_password", delete_password)
    return stored


@pytest.fixture
def front(
    broker: FakeBroker, agent: FakeAgent, passwords: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> Iterator[Front]:
    front = Front(broker.ws_port)

    def fetch(host: str, *args: object, **kwargs: object) -> str:
        assert host == front.host  # the hub that was named, and no other, is the one to pin
        return ssl.get_server_certificate(("127.0.0.1", front.port), timeout=5)

    # `trust` and `login` look for the certificate on port 443; the front is on another one.
    monkeypatch.setattr(trust, "fetch_certificate", fetch)
    try:
        yield front
    finally:
        front.stop()


def test_the_way_to_a_real_hub_works_with_its_certificate_pinned(front: Front, agent: FakeAgent) -> None:
    client = hub.open_hub(front.host, trust.pinned_context(_pem("hub")), password="secret", timeout=10)
    try:
        assert client.endpoint.scheme == "wss"
        assert client.get("Device.DeviceInfo.ModelName")[0].params == {"ModelName": "Smart Hub TEST"}
    finally:
        client.close()
    assert front.heard == ["GET /config.json", "GET /ws"]
    assert [level for level, _ in agent.requests] == ["admin"]


def test_another_certificate_ends_it_before_anything_is_sent(front: Front, agent: FakeAgent) -> None:
    with pytest.raises(CertificateMismatch):
        hub.open_hub(front.host, trust.pinned_context(_pem("other")), password="secret", timeout=10)
    assert front.heard == []
    assert agent.requests == []


def test_the_mqtt_connection_checks_the_pin_as_well(front: Front, agent: FakeAgent) -> None:
    """The serial number may be known already; the login must still not go to another certificate."""
    client = UspClient(
        f"wss://{front.host}/ws",
        SERIAL,
        level=AccessLevel.ADMIN,
        password="secret",
        ssl_context=trust.pinned_context(_pem("other")),
        timeout=10,
    )
    with pytest.raises(CertificateMismatch):
        client.connect()
    assert front.heard == []
    assert agent.requests == []


# -- the commands, through the real entry point ------------------------------------------


def _hubctl(front: Front, *argv: str, typed: str = "") -> tuple[int, str]:
    """`hubctl` pointed at the front, with ``typed`` as what the user types: the exit code
    a shell would get and what was printed on standard output."""
    package = logging.getLogger("hubctl")
    handlers, propagate = package.handlers[:], package.propagate
    code: object = 0
    with pytest.MonkeyPatch.context() as patch, runner.isolation(input=typed) as streams:
        patch.setattr(sys, "argv", ["hubctl", "--host", front.host, "--timeout", "10", *argv])
        patch.setattr(sys, "excepthook", sys.excepthook)  # Typer leaves its own there
        try:
            cli.run()
        except SystemExit as stop:
            code = stop.code
        finally:
            sys.stdout.flush()
            package.handlers[:], package.propagate = handlers, propagate
        printed = streams[0].getvalue().decode()
    assert isinstance(code, int), code
    return code, printed


def _pinned(front: Front) -> str | None:
    """Which of the test certificates is pinned for the front, if any."""
    pem = trust.load_pinned(front.host)
    if pem is None:
        return None
    der = ssl.PEM_cert_to_DER_cert(pem)
    return next(name for name in ("hub", "other") if ssl.PEM_cert_to_DER_cert(_pem(name)) == der)


# One command line for the next three tests, which differ only in what is pinned. A mistake in
# the command line exits 2 as well, so the two that expect a 2 lean on the one that works.
READ = ("--json", "get", "Device.DeviceInfo.ModelName")


def test_a_command_exits_2_while_nothing_is_pinned(
    front: Front, agent: FakeAgent, passwords: dict[str, str]
) -> None:
    credentials.set_password(front.host, "secret")
    code, _ = _hubctl(front, *READ)
    assert code == 2
    assert _pinned(front) is None  # and it did not pin one on its own
    assert front.heard == []
    assert agent.requests == []


def test_a_command_works_once_the_certificate_is_pinned(
    front: Front, agent: FakeAgent, passwords: dict[str, str]
) -> None:
    trust.save_pinned(front.host, _pem("hub"))
    credentials.set_password(front.host, "secret")
    code, printed = _hubctl(front, *READ)
    assert code == 0
    assert json.loads(printed) == {"Device.DeviceInfo.ModelName": "Smart Hub TEST"}
    assert front.heard == ["GET /config.json", "GET /ws"]
    assert {level for level, _ in agent.requests} == {"admin"}


def test_a_command_exits_2_when_the_hub_shows_another_certificate(
    front: Front, agent: FakeAgent, passwords: dict[str, str]
) -> None:
    trust.save_pinned(front.host, _pem("other"))
    credentials.set_password(front.host, "secret")
    code, _ = _hubctl(front, *READ)
    assert code == 2
    assert front.heard == []
    assert agent.requests == []


def test_trust_pins_only_after_a_yes(front: Front) -> None:
    code, _ = _hubctl(front, "trust", typed="n\n")
    assert code != 0
    assert _pinned(front) is None
    code, _ = _hubctl(front, "trust", typed="y\n")
    assert code == 0
    assert _pinned(front) == "hub"
    assert _hubctl(front, "trust")[0] == 0  # pinned and still the same: nothing to ask


def test_trust_pins_without_asking_when_told_yes(front: Front) -> None:
    code, _ = _hubctl(front, "trust", "--yes")  # nothing is typed: a question would end it
    assert code == 0
    assert _pinned(front) == "hub"


def test_trust_refuses_a_changed_certificate_and_keeps_the_old_pin(front: Front) -> None:
    trust.save_pinned(front.host, _pem("hub"))
    front.shows = "other"
    for argv in (["trust"], ["trust", "--yes"]):
        code, _ = _hubctl(front, *argv, typed="y\n")
        assert code == 2
        assert _pinned(front) == "hub"


def test_replace_still_asks_before_it_pins_the_new_certificate(front: Front) -> None:
    trust.save_pinned(front.host, _pem("hub"))
    front.shows = "other"
    code, _ = _hubctl(front, "trust", "--replace", typed="n\n")
    assert code != 0
    assert _pinned(front) == "hub"
    code, _ = _hubctl(front, "trust", "--replace", typed="y\n")
    assert code == 0
    assert _pinned(front) == "other"


def test_login_stops_when_the_certificate_is_turned_down(
    front: Front, agent: FakeAgent, passwords: dict[str, str]
) -> None:
    code, _ = _hubctl(front, "login", typed="n\nsecret\n")
    assert code != 0
    assert _pinned(front) is None
    assert passwords == {}
    assert front.heard == []  # no password was sent anywhere either
    assert agent.requests == []


def test_login_pins_the_certificate_then_logs_in_over_tls(
    front: Front, agent: FakeAgent, passwords: dict[str, str]
) -> None:
    code, _ = _hubctl(front, "login", typed="y\nsecret\n")
    assert code == 0
    assert _pinned(front) == "hub"
    assert credentials.get_password(front.host) == "secret"
    assert front.heard == ["GET /config.json", "GET /ws"]
    assert {level for level, _ in agent.requests} == {"admin"}


def test_login_does_not_send_the_password_to_a_hub_whose_certificate_changed(
    front: Front, agent: FakeAgent, passwords: dict[str, str]
) -> None:
    trust.save_pinned(front.host, _pem("hub"))
    front.shows = "other"
    code, _ = _hubctl(front, "login", typed="secret\n")
    assert code == 2
    assert _pinned(front) == "hub"
    assert passwords == {}
    assert front.heard == []
    assert agent.requests == []
