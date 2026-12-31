"""Certificate pinning against a real local TLS server."""

from __future__ import annotations

import json
import socket
import ssl
import threading
from collections.abc import Iterator
from contextlib import contextmanager

import pytest
from typer.testing import CliRunner

from hubctl import cli, trust
from hubctl.errors import CertificateNotPinned, ConnectionFailed
from tests.conftest import DATA_DIR

HUB_PEM = (DATA_DIR / "hub.pem").read_text()
OTHER_PEM = (DATA_DIR / "other.pem").read_text()
HOST = "192.168.1.254"
runner = CliRunner()


@contextmanager
def tls_server(name: str) -> Iterator[int]:
    """A one-shot TLS server presenting tests/data/<name>.pem."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(DATA_DIR / f"{name}.pem", DATA_DIR / f"{name}.key")
    listener = socket.create_server(("127.0.0.1", 0))
    port = listener.getsockname()[1]

    def serve() -> None:
        listener.settimeout(10)
        try:
            conn, _ = listener.accept()
            with ctx.wrap_socket(conn, server_side=True) as tls:
                tls.recv(1)
        except (OSError, ssl.SSLError):
            pass

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        yield port
    finally:
        listener.close()
        thread.join(5)


def _handshake(ctx: ssl.SSLContext, port: int) -> None:
    with socket.create_connection(("127.0.0.1", port), timeout=5) as raw, ctx.wrap_socket(raw) as tls:
        tls.sendall(b"x")


def test_pinned_certificate_is_accepted() -> None:
    with tls_server("hub") as port:
        _handshake(trust.pinned_context(HUB_PEM), port)


def test_different_certificate_is_rejected() -> None:
    with tls_server("other") as port, pytest.raises(ssl.SSLCertVerificationError):
        _handshake(trust.pinned_context(HUB_PEM), port)


def test_fetch_and_pin_round_trip() -> None:
    with tls_server("hub") as port:
        pem = trust.fetch_certificate("127.0.0.1", port)
    assert trust.fingerprint(pem) == trust.fingerprint(HUB_PEM)
    path = trust.save_pinned("127.0.0.1", pem)
    assert path.exists()
    assert trust.load_pinned("127.0.0.1") == pem
    assert trust.load_pinned("10.0.0.1") is None


def test_fingerprint_format() -> None:
    fp = trust.fingerprint(HUB_PEM)
    assert len(fp.split(":")) == 32
    assert fp == fp.upper()


def test_a_byte_order_mark_and_notes_around_the_certificate_do_no_harm() -> None:
    trust.save_pinned(HOST, "\ufeffsaved by hand\n" + HUB_PEM)
    with tls_server("hub") as port:
        _handshake(trust.pinned_context(trust.load_pinned(HOST) or ""), port)
    assert trust.pinned_fingerprint(HOST) == trust.fingerprint(HUB_PEM)


def test_a_pin_file_with_two_certificates_trusts_neither() -> None:
    with pytest.raises(CertificateNotPinned, match="2 certificates"):
        trust.pinned_context(HUB_PEM + OTHER_PEM)
    # two in one block, one after the other: the reader of certificates would take both
    both = ssl.PEM_cert_to_DER_cert(HUB_PEM) + ssl.PEM_cert_to_DER_cert(OTHER_PEM)
    one_block = ssl.DER_cert_to_PEM_cert(both)
    with pytest.raises(CertificateNotPinned, match="not one certificate"):
        trust.pinned_context(one_block)
    with pytest.raises(ValueError, match="not one certificate"):
        trust.fingerprint(one_block)
    cut_off = ssl.DER_cert_to_PEM_cert(ssl.PEM_cert_to_DER_cert(HUB_PEM)[:-20])
    with pytest.raises(CertificateNotPinned, match="damaged"):
        trust.pinned_context(cut_off)


def test_only_the_certificate_block_of_a_pin_file_is_trusted() -> None:
    """Another certificate under another label was once read along with it."""
    other = OTHER_PEM.replace("CERTIFICATE-----", "X509 CERTIFICATE-----")
    with tls_server("other") as port, pytest.raises(ssl.SSLCertVerificationError):
        _handshake(trust.pinned_context(HUB_PEM + other), port)


@pytest.mark.parametrize(
    "saved",
    [HUB_PEM[:400].encode(), HUB_PEM.encode("utf-16"), (HUB_PEM + OTHER_PEM).encode()],
    ids=["cut off", "utf-16", "two certificates"],
)
def test_trust_reports_a_damaged_pin_and_replace_repairs_it(
    monkeypatch: pytest.MonkeyPatch, saved: bytes
) -> None:
    monkeypatch.setattr(trust, "fetch_certificate", lambda host: HUB_PEM)
    trust.save_pinned(HOST, "").write_bytes(saved)
    result = runner.invoke(cli.app, ["trust"])
    assert isinstance(result.exception, CertificateNotPinned)
    assert "hubctl trust --replace" in str(result.exception)
    assert runner.invoke(cli.app, ["trust", "--replace", "--yes"]).exit_code == 0
    assert trust.pinned_fingerprint(HOST) == trust.fingerprint(HUB_PEM)


@pytest.mark.parametrize("host", ["192.168.1..254", "a" * 64 + ".example.org"])
def test_a_host_name_no_lookup_accepts_is_a_connection_problem(host: str) -> None:
    with pytest.raises(ConnectionFailed, match="not a host name"):
        trust.fetch_certificate(host)


def test_the_certificate_comes_from_the_port_the_host_names() -> None:
    with tls_server("hub") as port:
        pem = trust.fetch_certificate(f"127.0.0.1:{port}")
    assert trust.fingerprint(pem) == trust.fingerprint(HUB_PEM)


@pytest.mark.parametrize(
    "host",
    ["192.168.1.254/x", "admin@192.168.1.254", "192.168.1.254:https", "[fe80::1", "", "192.168.1.254?x=1"],
)
def test_a_host_that_is_more_than_a_name_and_a_port_is_refused_before_any_connection(host: str) -> None:
    with pytest.raises(ConnectionFailed, match="not a host name"):
        trust.fetch_certificate(host)


@pytest.mark.parametrize(
    ("given", "used"),
    [
        (" 192.168.1.254 ", "192.168.1.254"),
        ("bthomehub.home", "bthomehub.home"),
        ("192.168.1.254:8443", "192.168.1.254:8443"),
        ("fe80::1", "[fe80::1]"),  # as a URL needs it
        ("[fe80::1]", "[fe80::1]"),
    ],
)
def test_an_ipv6_address_gets_its_square_brackets(given: str, used: str) -> None:
    assert cli._address(given) == used


def test_trust_pins_the_certificate_whose_fingerprint_it_compared(monkeypatch: pytest.MonkeyPatch) -> None:
    shown = iter([HUB_PEM, OTHER_PEM])  # a second fetch would get another one
    monkeypatch.setattr(trust, "fetch_certificate", lambda host: next(shown))
    assert runner.invoke(cli.app, ["trust", "--yes"]).exit_code == 0
    assert trust.pinned_fingerprint(HOST) == trust.fingerprint(HUB_PEM)


def test_trust_prints_json_when_asked(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(trust, "fetch_certificate", lambda host: HUB_PEM)
    said = {"host": HOST, "fingerprint": trust.fingerprint(HUB_PEM), "pinned": True}
    pinning = runner.invoke(cli.app, ["--json", "trust", "--yes"])
    assert pinning.exit_code == 0, pinning.output
    assert json.loads(pinning.stdout) == said
    pinned = runner.invoke(cli.app, ["--json", "trust"])
    assert json.loads(pinned.stdout) == said
    monkeypatch.setattr(trust, "fetch_certificate", lambda host: OTHER_PEM)
    changed = runner.invoke(cli.app, ["--json", "trust"])
    assert (changed.exit_code, changed.stdout) == (2, "")  # an error is text on stderr and an exit code
