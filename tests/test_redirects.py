"""A redirect is never followed. An alert, and the login in its URL, goes only to the address
it was given; the hub's serial number comes only from the hub whose certificate is pinned.

Each test has two servers on 127.0.0.1: the one hubctl is sent to, which answers with a
redirect, and the one the redirect points at, which must hear nothing."""

from __future__ import annotations

import ssl
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any

import pytest

from hubctl import hub, notify, trust
from hubctl.errors import ConnectionFailed
from hubctl.watch import Event
from tests.conftest import DATA_DIR

REDIRECTS = [301, 302, 303, 307, 308]


@pytest.fixture(autouse=True)
def no_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    """Straight to the local servers, whatever proxy this computer is set up to use."""
    for name in ("http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.upper(), raising=False)
    monkeypatch.setenv("no_proxy", "127.0.0.1")


def _handler(heard: list[str], status: int, headers: dict[str, str], body: bytes = b"") -> type:
    class Handler(BaseHTTPRequestHandler):
        def answer(self) -> None:
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            heard.append(f"{self.command} {self.path}")
            self.send_response(status)
            for name, value in headers.items():
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        do_GET = do_POST = answer

        def log_message(self, *args: Any) -> None:
            pass

    return Handler


@contextmanager
def serving(handler: type, certificate: str | None = None) -> Iterator[int]:
    """A local web server, over TLS with tests/data/<certificate>.pem if one is named. Gives its port."""
    server = HTTPServer(("127.0.0.1", 0), handler)
    if certificate:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(DATA_DIR / f"{certificate}.pem", DATA_DIR / f"{certificate}.key")
        server.socket = ctx.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    try:
        yield server.server_port
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)


@contextmanager
def redirecting(
    status: int, path: str, certificate: str | None = None
) -> Iterator[tuple[int, list[str], list[str]]]:
    """The port of a server that answers everything with ``status`` and the address of a second
    server, then what each of the two heard. The second would answer 200 with a serial number."""
    here: list[str] = []
    elsewhere: list[str] = []
    found = _handler(elsewhere, 200, {"Content-Type": "application/json"}, b'{"SerialNumber": "ELSEWHERE"}')
    with serving(found) as other:
        moved = _handler(here, status, {"Location": f"http://127.0.0.1:{other}{path}"})
        with serving(moved, certificate) as port:
            yield port, here, elsewhere


@pytest.mark.parametrize("status", REDIRECTS)
def test_an_alert_is_not_sent_on_to_where_the_webhook_points(status: int) -> None:
    """Left to Python, a 301, 302 or 303 turns the POST into a GET to the new address, login
    and all, without the alert, and the alert counts as delivered. (A 307 or 308 it refuses
    for a POST by itself.)"""
    alert = notify.compose([Event("wan-down", "internet is down")], "hub")
    with (
        redirecting(status, "/elsewhere") as (port, here, elsewhere),
        pytest.raises(RuntimeError, match=str(status)),
    ):
        notify.Webhook(f"http://user:secret@127.0.0.1:{port}/hook").send(alert)
    assert here == ["POST /hook"]
    assert elsewhere == []


@pytest.mark.parametrize("status", REDIRECTS)
def test_the_serial_number_is_not_fetched_from_where_the_hub_points(status: int) -> None:
    """Only the first answer is checked against the pin: the next address could be anyone's."""
    pinned = trust.pinned_context((DATA_DIR / "hub.pem").read_text(encoding="ascii"))
    with (
        redirecting(status, "/config.json", certificate="hub") as (port, here, elsewhere),
        pytest.raises(ConnectionFailed),
    ):
        hub.discover_serial(f"127.0.0.1:{port}", pinned, timeout=5)
    assert here == ["GET /config.json"]
    assert elsewhere == []
