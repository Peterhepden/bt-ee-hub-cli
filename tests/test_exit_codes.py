"""The exit codes, as the `hubctl` command itself gives them: 0 it worked, 1 an error, 2 a
certificate problem or a mistyped command, 3 the hub refused the password, 4 no password is
stored, 5 a change refused before anything was sent, 130 Ctrl+C."""

from __future__ import annotations

import json
import logging
import os
import socket
import ssl
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import NoReturn

import pytest

from hubctl import __version__, cli, credentials, trust, usp
from hubctl.transport import AccessLevel, UspClient
from tests import test_transport_faults as faults
from tests.clock import Clock, ticking
from tests.conftest import DATA_DIR
from tests.direct import DirectHub
from tests.fake_hub import DATA, FakeAgent

HUB_PEM = (DATA_DIR / "hub.pem").read_text(encoding="ascii")


@dataclass(frozen=True)
class Ended:
    code: int
    out: str
    err: str


Run = Callable[..., Ended]


@pytest.fixture(autouse=True)
def nothing_stored(monkeypatch: pytest.MonkeyPatch) -> None:
    """No password is stored unless a test says so, and the real password store is never asked.
    The hub is this computer unless a test says so: some tests here connect for real."""
    monkeypatch.setattr(credentials, "get_password", lambda host: None)
    monkeypatch.setenv("HUBCTL_HOST", "127.0.0.1")
    for name in ("HUBCTL_POLICY", "HUBCTL_WEBHOOK"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def run(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> Iterator[Run]:
    """`hubctl ARGS...` the way the installed command starts: what it printed and the code it ended with."""
    package = logging.getLogger("hubctl")
    before = (list(package.handlers), package.propagate)

    def go(*args: str) -> Ended:
        monkeypatch.setattr(sys, "argv", ["hubctl", *args])
        with pytest.raises(SystemExit) as stop:
            cli.run()
        shown = capsys.readouterr()
        code = stop.value.code
        assert code is None or isinstance(code, int)
        return Ended(code or 0, shown.out, shown.err)

    yield go
    package.handlers[:], package.propagate = before  # run() gives hubctl's own warnings a handler


@pytest.fixture
def connections(lone_agent: FakeAgent, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """A fake hub in place of the real one, and every host a connection to it was opened for.
    Nothing else is faked: no password is stored and no certificate is pinned."""
    opened: list[str] = []

    def open_hub(
        host: str, ctx: ssl.SSLContext, *, password: str | None = None, timeout: float = 30
    ) -> DirectHub:
        opened.append(host)
        return DirectHub(lone_agent, AccessLevel.ADMIN if password else AccessLevel.OPEN)

    monkeypatch.setattr(cli, "open_hub", open_hub)
    return opened


@pytest.fixture
def closed(monkeypatch: pytest.MonkeyPatch) -> list[DirectHub]:
    """Every connection to the fake hub that was closed again."""
    done: list[DirectHub] = []
    monkeypatch.setattr(DirectHub, "close", lambda self: done.append(self))
    return done


def _complaint(ended: Ended, label: str) -> str:
    """What went wrong, as the user reads it: one line on stderr that starts with ``label``."""
    assert "Traceback" not in ended.out + ended.err
    lines = ended.err.splitlines()
    assert lines, "nothing was said on stderr"
    assert lines[-1].startswith(label), ended.err
    return lines[-1]


def _pressed(*args: object, **kwargs: object) -> NoReturn:
    raise KeyboardInterrupt


def _unused_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port: int = probe.getsockname()[1]
    return port


@contextmanager
def _hub_with_another_certificate() -> Iterator[str]:
    """Something that answers on the hub's address with a certificate that isn't the pinned one."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(DATA_DIR / "other.pem", DATA_DIR / "other.key")
    listener = socket.create_server(("127.0.0.1", 0))
    listener.settimeout(10)

    def serve() -> None:
        try:
            conn, _ = listener.accept()
            with ctx.wrap_socket(conn, server_side=True) as tls:
                tls.recv(1)
        except (OSError, ssl.SSLError):  # the client hangs up as soon as it has seen the certificate
            pass

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        yield f"127.0.0.1:{listener.getsockname()[1]}"
    finally:
        listener.close()
        thread.join(5)


# -- 0 and 1 ------------------------------------------------------------------------------


def test_a_command_that_works_ends_with_0(quick: FakeAgent, run: Run) -> None:
    ended = run("status")
    assert ended.code == 0
    assert "Smart Hub TEST" in ended.out
    assert ended.err == ""


def test_a_hub_that_cannot_be_reached_ends_with_1(run: Run) -> None:
    host = f"127.0.0.1:{_unused_port()}"
    trust.save_pinned(host, HUB_PEM)
    ended = run("--host", host, "status")
    assert ended.code == 1
    assert host in _complaint(ended, "Error:")
    assert ended.out == ""


@pytest.mark.parametrize("as_json", [[], ["--json"]])
def test_an_error_from_the_hub_ends_with_1(quick: FakeAgent, run: Run, as_json: list[str]) -> None:
    ended = run(*as_json, "get", "Device.Nope.")
    assert ended.code == 1
    assert "7026" in _complaint(ended, "Error:")
    assert ended.out == ""  # nothing a script would take for an answer


def test_a_file_that_cannot_be_written_ends_with_1(quick: FakeAgent, run: Run, tmp_path: Path) -> None:
    in_the_way = tmp_path / "snapshots"
    in_the_way.write_text("a file where the folder should be")
    ended = run("dump", "--output", str(in_the_way / "hub.json"))
    assert ended.code == 1
    _complaint(ended, "Error:")
    assert in_the_way.read_text() == "a file where the folder should be"


def test_text_that_is_not_unicode_ends_with_1(quick: FakeAgent, run: Run) -> None:
    """Bytes on a Linux command line that aren't UTF-8 reach Python as lone surrogates."""
    ended = run("get", "Device.caf\udce9.")
    assert ended.code == 1
    assert "Unicode" in _complaint(ended, "Error:")
    assert len(ended.err.splitlines()) == 1


# -- 2: certificates and mistyped commands --------------------------------------------------


def test_no_pinned_certificate_ends_with_2(run: Run, connections: list[str]) -> None:
    ended = run("--open", "status")
    assert ended.code == 2
    assert "hubctl trust" in _complaint(ended, "Certificate not pinned:")
    assert ended.out == ""
    assert connections == []


def test_a_certificate_that_changed_ends_with_2(run: Run) -> None:
    with _hub_with_another_certificate() as host:
        trust.save_pinned(host, HUB_PEM)
        ended = run("--host", host, "status")
    assert ended.code == 2
    assert "hubctl trust" in _complaint(ended, "Certificate check failed:")
    assert ended.out == ""


@pytest.mark.parametrize(
    "args",
    [
        ["status", "--no-such-option"],
        ["no-such-command"],
        ["get"],
        ["dhcp", "unreserve"],
        ["wifi", "enable", "one"],
        ["devices", "--json"],
    ],
)
def test_a_mistyped_command_ends_with_2(run: Run, connections: list[str], args: list[str]) -> None:
    ended = run(*args)
    assert ended.code == 2
    assert "Traceback" not in ended.err
    assert "Usage:" in ended.err
    assert "--help" in ended.err
    assert ended.out == ""
    assert connections == []


# -- 3 and 4: the password ------------------------------------------------------------------


def test_a_refused_login_ends_with_3(run: Run, monkeypatch: pytest.MonkeyPatch) -> None:
    with faults.broker(faults.REFUSES) as url:

        def open_hub(
            host: str, ctx: ssl.SSLContext, *, password: str | None = None, timeout: float = 30
        ) -> UspClient:
            client = UspClient(url, "SN", level=AccessLevel.ADMIN, password=password, timeout=5)
            client.connect()
            return client

        monkeypatch.setattr(cli, "open_hub", open_hub)
        monkeypatch.setattr(cli, "_ssl_context", lambda state, **kw: ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT))
        monkeypatch.setattr(credentials, "get_password", lambda host: "an-old-password")
        ended = run("devices")
    assert ended.code == 3
    assert "hubctl login" in _complaint(ended, "Login failed:")
    assert "an-old-password" not in ended.err
    assert ended.out == ""


@pytest.mark.parametrize("args", [["devices"], ["--json", "portmap", "list"], ["upnp", "off", "--apply"]])
def test_no_stored_password_ends_with_4(run: Run, connections: list[str], args: list[str]) -> None:
    ended = run(*args)
    assert ended.code == 4
    assert "hubctl login" in _complaint(ended, "Not logged in:")
    assert ended.out == ""
    assert connections == []


def test_the_open_level_ends_an_admin_command_with_4(
    run: Run, connections: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(credentials, "get_password", lambda host: "secret")
    ended = run("--open", "devices")
    assert ended.code == 4
    assert "--open" in _complaint(ended, "Not logged in:")
    assert connections == []


# -- 5: a change refused before it is sent ----------------------------------------------------


@pytest.mark.parametrize(
    "args",
    [
        ["portmap", "add", "ssh", "--port", "22", "--to", "192.168.1.10"],
        ["upnp", "maybe"],
        ["upnp", "off", "--apply"],
        ["upnp", "off", "--apply", "--plan", "deadbeef"],
        ["wifi", "disable", "9"],
    ],
)
def test_a_change_refused_before_sending_ends_with_5(
    quick: FakeAgent, run: Run, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, args: list[str]
) -> None:
    monkeypatch.setenv("HUBCTL_BACKUP_DIR", str(tmp_path / "backups"))
    ended = run(*args)
    assert ended.code == 5
    _complaint(ended, "Not changed:")
    assert quick.data == DATA
    assert not (tmp_path / "backups").exists()  # no snapshot either: nothing was about to change


# -- 130 and Ctrl+C ---------------------------------------------------------------------------


def test_ctrl_c_in_the_middle_of_a_command_ends_with_130(
    quick: FakeAgent, run: Run, monkeypatch: pytest.MonkeyPatch, closed: list[DirectHub]
) -> None:
    monkeypatch.setattr(quick, "answer", _pressed)  # while waiting for the hub's first answer
    ended = run("devices")
    assert ended.code == 130
    assert "Traceback" not in ended.err
    assert ended.out == ""
    assert len(closed) == 1  # the connection isn't left open behind it


def test_ctrl_c_half_way_through_a_change_puts_it_back_and_ends_with_1(
    quick: FakeAgent, run: Run, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Not 130: the message says what was undone, and that is worth an error of its own."""
    monkeypatch.setenv("HUBCTL_BACKUP_DIR", str(tmp_path / "backups"))
    monkeypatch.setattr("hubctl.changes.time", ticking())
    plan = json.loads(run("--json", "wifi", "disable", "1").out)
    assert len(plan["changes"]) == 2  # the network's own switch, then its access point's
    answer = quick.answer
    sets: list[str] = []

    def pressed_after_the_second_switch(msg: usp.Msg, level: str = "admin") -> usp.Msg:
        answered = answer(msg, level)
        if msg.body.request.WhichOneof("req_type") == "set":
            sets.append(msg.body.request.set.update_objs[0].obj_path)
            if len(sets) == 2:
                raise KeyboardInterrupt  # the hub made the change; its answer never arrived
        return answered

    monkeypatch.setattr(quick, "answer", pressed_after_the_second_switch)
    ended = run("wifi", "disable", "1", "--apply", "--plan", plan["plan_id"])
    assert ended.code == 1
    assert "Ctrl+C" in _complaint(ended, "Error:")
    assert sets[:2] == ["Device.WiFi.SSID.1.", "Device.WiFi.AccessPoint.1."]
    assert quick.data == DATA  # both switches are back on


def test_ctrl_c_ends_watch_with_0(
    quick: FakeAgent, run: Run, monkeypatch: pytest.MonkeyPatch, closed: list[DirectHub]
) -> None:
    monkeypatch.setattr("hubctl.cli.time", Clock(sleep=_pressed))  # during the wait between two checks
    ended = run("watch")
    assert ended.code == 0
    assert "Traceback" not in ended.err
    assert len(closed) == 1


# -- the command as a program of its own --------------------------------------------------------


def _program(tmp_path: Path) -> tuple[list[str], dict[str, str]]:
    """`python -m hubctl` on the code under test, with none of the developer's own settings."""
    unwanted = ("HUBCTL_", "FORCE_COLOR", "TTY_COMPATIBLE")
    env = {name: value for name, value in os.environ.items() if not name.upper().startswith(unwanted)}
    env["PYTHONPATH"] = str(Path(cli.__file__).parents[1])
    env["HUBCTL_CONFIG_DIR"] = str(tmp_path / "config")
    return [sys.executable, "-m", "hubctl"], env


def test_python_m_hubctl_is_the_same_command(tmp_path: Path) -> None:
    command, env = _program(tmp_path)
    done = subprocess.run(
        [*command, "--version"], cwd=tmp_path, env=env, capture_output=True, text=True, timeout=30
    )
    assert done.returncode == 0, done.stderr
    assert done.stdout == f"hubctl {__version__}\n"
    assert done.stderr == ""


def test_a_reader_that_has_gone_ends_quietly_with_1(tmp_path: Path) -> None:
    """`hubctl ... | head -1`: no complaint about the pipe from hubctl, nor from Python on its way out."""
    command, env = _program(tmp_path)
    reader, writer = os.pipe()
    os.close(reader)
    try:
        done = subprocess.run(
            [*command, "--version"], cwd=tmp_path, env=env, stdout=writer, stderr=subprocess.PIPE, timeout=30
        )
    finally:
        os.close(writer)
    assert done.returncode == 1
    assert done.stderr == b""
