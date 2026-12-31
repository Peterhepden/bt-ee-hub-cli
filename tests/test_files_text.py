"""Small helpers: safe file writes, safe text, hub discovery."""

from __future__ import annotations

import http.client
import io
import os
import ssl
import stat
import sys
import threading
import urllib.error
from pathlib import Path

import keyring.errors
import pytest
import typer
from typer.testing import CliRunner

from hubctl import cli, credentials, files, hub, text
from hubctl.errors import (
    CertificateNotPinned,
    ConnectionFailed,
    HubctlError,
    InvalidChange,
    KeyringProblem,
    NotLoggedIn,
)
from hubctl.trust import in_app_package, pinned_context
from tests.clock import Clock, ticking
from tests.fake_hub import FakeAgent

runner = CliRunner()
look_in_keyring = credentials.get_password  # the real one: the `quick` fixture puts a stored password there


def test_write_replaces_whole_files_and_cleans_up(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "new" / "x.json"
    files.write_text(target, "één\n")
    files.write_text(target, "two\n", private=True)
    assert target.read_bytes() == b"two\n"  # no \r\n on Windows either
    if os.name == "posix":
        assert stat.S_IMODE(target.stat().st_mode) == 0o600

    def full(*a: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(files, "_replace", full)
    with pytest.raises(OSError, match="disk full"):
        files.write_text(target, "three")
    assert target.read_bytes() == b"two\n"
    assert [p.name for p in target.parent.iterdir()] == ["x.json"]


def test_a_file_someone_is_changing_is_waited_for(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target, order, waiting = tmp_path / "new" / "list.json", list[str](), threading.Event()
    monkeypatch.setattr("hubctl.files.time", Clock(sleep=lambda seconds: waiting.set()))

    def second() -> None:
        with files.locked(target):
            order.append("second")

    with files.locked(target):
        thread = threading.Thread(target=second)
        thread.start()
        assert waiting.wait(5)
        order.append("first")
    thread.join(5)
    assert order == ["first", "second"]


def test_a_file_held_for_too_long_is_reported_in_one_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("hubctl.files.time", ticking())  # the seconds it waits pass at once
    target = tmp_path / "list.json"
    with (
        files.locked(target),
        pytest.raises(HubctlError, match=r"another hubctl is changing list\.json: try again"),
        files.locked(target),
    ):
        pytest.fail("two holders at once")
    with files.locked(target):  # free again
        assert [p.name for p in tmp_path.iterdir()] == [".list.json.lock"]


@pytest.mark.parametrize(
    ("raw", "safe"),
    [
        ("tv\nAll clear", "tv All clear"),
        ("a\x1b[2Jb\x9b1m", "a [2Jb 1m"),
        ("abc\u202egnp.exe", "abc gnp.exe"),  # would read "abcexe.png"
        ("zero\u200bwidth\ufeff", "zero width "),
        ("Zoë's 📱", "Zoë's 📱"),
        (None, "None"),
    ],
)
def test_clean(raw: object, safe: str) -> None:
    assert text.clean(raw) == safe


class FakeOpener:
    def __init__(self, answer: bytes | Exception) -> None:
        self.answer = answer

    def open(self, url: str, timeout: float) -> io.BytesIO:
        if isinstance(self.answer, Exception):
            raise self.answer
        return io.BytesIO(self.answer)


def _serial(monkeypatch: pytest.MonkeyPatch, answer: bytes | Exception) -> str:
    monkeypatch.setattr(hub, "_opener", lambda ctx: FakeOpener(answer))
    return hub.discover_serial("192.168.1.254", ssl.create_default_context())


def test_the_serial_number_is_read(monkeypatch: pytest.MonkeyPatch) -> None:
    # the number on the hub's label, with ":" where the label has "+"
    assert _serial(monkeypatch, b'{"SerialNumber": ":000000:0000000000"}') == ":000000:0000000000"


@pytest.mark.parametrize(
    "answer",
    [
        b"<html>starting up</html>",
        b"[]",
        b"{}",
        b'{"SerialNumber": 5}',
        b'{"SerialNumber": "a/b"}',  # would be another MQTT topic
        b'{"SerialNumber": "#"}',
        b'{"SerialNumber": "+000000+0000000000"}',  # "+" is MQTT's other wildcard
        b'{"SerialNumber": "a%2Fb"}',  # would be read back as a/b
        b'{"SerialNumber": "abc\\n"}',
        b"[" * 100_000,  # nested too deep for the JSON reader
        TimeoutError("timed out"),
        http.client.RemoteDisconnected("closed"),
        http.client.IncompleteRead(b"x"),
        urllib.error.URLError("refused"),
    ],
)
def test_every_bad_answer_is_a_connection_problem(
    monkeypatch: pytest.MonkeyPatch, answer: bytes | Exception
) -> None:
    """`watch` retries those; anything else would end it while the hub restarts."""
    with pytest.raises(ConnectionFailed):
        _serial(monkeypatch, answer)


def test_an_answer_that_trickles_in_is_given_up_on(monkeypatch: pytest.MonkeyPatch) -> None:
    """The timeout urllib takes counts per read: a byte now and then kept a command waiting for days."""

    class Trickle:
        def __init__(self) -> None:
            self.reads = 0

        def __enter__(self) -> Trickle:
            return self

        def __exit__(self, *exc: object) -> None:
            pass

        def read1(self, size: int) -> bytes:
            self.reads += 1
            clock.sleep(4)
            return b" "

    class Opener:
        def open(self, url: str, timeout: float) -> Trickle:
            return answer

    answer = Trickle()
    clock = ticking()
    monkeypatch.setattr(hub, "time", clock)
    monkeypatch.setattr(hub, "_opener", lambda ctx: Opener())
    with pytest.raises(ConnectionFailed, match="no complete answer within 10 s"):
        hub.discover_serial("192.168.1.254", ssl.create_default_context(), timeout=10)
    assert answer.reads == 3


def test_the_hub_is_asked_directly_and_redirects_are_not_followed() -> None:
    opener = hub._opener(ssl.create_default_context())
    kinds = [type(h).__name__ for h in opener.handlers]  # type: ignore[attr-defined]
    assert "_NoRedirects" in kinds
    assert "HTTPRedirectHandler" not in kinds
    assert "ProxyHandler" not in kinds  # an empty one adds no handler: no proxy at all


def test_a_damaged_pin_is_explained() -> None:
    with pytest.raises(CertificateNotPinned, match="damaged"):
        pinned_context("-----BEGIN CERTIFICATE-----\nnonsense\n-----END CERTIFICATE-----\n")


def test_app_package_check_answers() -> None:
    assert in_app_package() in (True, False)


def _no_keyring(*a: object) -> None:
    raise keyring.errors.NoKeyringError("no backend")


def test_no_usable_password_store_is_explained(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("get_password", "set_password", "delete_password"):
        monkeypatch.setattr(f"hubctl.credentials.keyring.{name}", _no_keyring)
    with pytest.raises(KeyringProblem, match="no keyring"):
        credentials.get_password("h")
    with pytest.raises(KeyringProblem, match="no keyring"):
        credentials.set_password("h", "x")
    assert credentials.delete_password("h") is False  # nowhere to keep one, so none was stored


def test_without_a_keyring_only_login_complains(quick: FakeAgent, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("hubctl.credentials.keyring.get_password", _no_keyring)
    monkeypatch.setattr(credentials, "get_password", look_in_keyring)
    assert runner.invoke(cli.app, ["status"]).exit_code == 0  # at the open level
    assert isinstance(runner.invoke(cli.app, ["devices"]).exception, NotLoggedIn)
    result = runner.invoke(cli.app, ["login"], input="secret\n")
    assert isinstance(result.exception, KeyringProblem)
    assert "Hub admin password" not in result.output  # told before the password is asked for, or sent


def test_any_error_from_the_password_store_is_one_line(monkeypatch: pytest.MonkeyPatch) -> None:
    class Refused(Exception):
        """Not a KeyringError: the Windows backend raises its own kind when the system says no."""

    def refused(*a: object) -> None:
        raise Refused(1312, "CredRead", "A specified logon session does not exist")

    for name in ("get_password", "set_password"):
        monkeypatch.setattr(f"hubctl.credentials.keyring.{name}", refused)
    with pytest.raises(KeyringProblem, match="can't read the password store"):
        credentials.get_password("h")
    with pytest.raises(KeyringProblem, match="can't save to the password store"):
        credentials.set_password("h", "x")
    with pytest.raises(KeyringProblem, match="can't read the password store"):
        credentials.delete_password("h")


def test_a_refusal_to_delete_is_not_taken_for_nothing_stored(monkeypatch: pytest.MonkeyPatch) -> None:
    def denied(*a: object) -> None:  # what macOS answers when the Keychain says no, and when there is nothing
        raise keyring.errors.PasswordDeleteError("Keychain Access Denied")

    monkeypatch.setattr("hubctl.credentials.keyring.delete_password", denied)
    monkeypatch.setattr("hubctl.credentials.keyring.get_password", lambda service, account: "stored")
    with pytest.raises(KeyringProblem, match="Denied"):
        credentials.delete_password("h")
    monkeypatch.setattr("hubctl.credentials.keyring.get_password", lambda service, account: None)
    assert credentials.delete_password("h") is False


def _no_hidden_prompt(*a: object, **kw: object) -> str:
    raise AssertionError("a hidden prompt without a terminal waits for a key that never comes")


def test_login_takes_a_piped_password(quick: FakeAgent, monkeypatch: pytest.MonkeyPatch) -> None:
    stored: dict[str, str] = {}
    monkeypatch.setattr(credentials, "set_password", stored.__setitem__)
    monkeypatch.setattr(typer, "prompt", _no_hidden_prompt)
    result = runner.invoke(cli.app, ["login"], input="secret\n")
    assert result.exit_code == 0, result.output
    assert stored == {"192.168.1.254": "secret"}
    assert "Hub admin password" in result.stderr
    assert "Hub admin password" not in result.stdout
    assert "secret" not in result.output


@pytest.mark.parametrize("piped", ["", "\n"])
def test_login_with_nothing_piped_in_says_so(quick: FakeAgent, piped: str) -> None:
    result = runner.invoke(cli.app, ["login"], input=piped)
    assert isinstance(result.exception, InvalidChange)
    assert "standard input" in str(result.exception)


def test_set_takes_a_piped_secret(quick: FakeAgent, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(typer, "prompt", _no_hidden_prompt)
    path = "Device.WiFi.AccessPoint.1.Security.X_BT-COM_KeyPassphrase"
    result = runner.invoke(cli.app, ["set", path, "-", "--allow-sensitive"], input="new passphrase 1\n")
    assert result.exit_code == 0, result.output
    assert "Plan" in result.stdout
    assert "new passphrase 1" not in result.output


def test_the_null_device_is_not_a_keyboard(monkeypatch: pytest.MonkeyPatch) -> None:
    with open(os.devnull) as nothing:  # Windows calls it a terminal
        monkeypatch.setattr("sys.stdin", nothing)
        with pytest.raises(InvalidChange, match="standard input"):
            cli._ask("New value", hidden=True)


@pytest.mark.parametrize("piped", ["secret \n", "\ufeffsecret\r\n", "secret\t"])
def test_a_piped_password_loses_what_the_shell_put_round_it(
    quick: FakeAgent, monkeypatch: pytest.MonkeyPatch, piped: str
) -> None:
    """cmd's `echo secret | hubctl login` sends the space before the bar along."""
    stored: dict[str, str] = {}
    monkeypatch.setattr(credentials, "set_password", stored.__setitem__)
    monkeypatch.setattr(typer, "prompt", _no_hidden_prompt)
    result = runner.invoke(cli.app, ["login"], input=piped)
    assert result.exit_code == 0, result.output
    assert stored == {"192.168.1.254": "secret"}


def test_a_piped_password_that_is_not_text_is_one_line(
    quick: FakeAgent, monkeypatch: pytest.MonkeyPatch
) -> None:
    class NotText:
        def fileno(self) -> int:
            raise OSError("not a real file")

        def readline(self) -> str:
            return b"p\xe4ss".decode("utf-8")

    monkeypatch.setattr(sys, "stdin", NotText())
    with pytest.raises(InvalidChange, match="not text this system can read"):
        cli._ask("Hub admin password", hidden=True)


def test_dump_to_a_folder_names_it_as_it_is_written(quick: FakeAgent, tmp_path: Path) -> None:
    result = runner.invoke(cli.app, ["dump", "-o", str(tmp_path)])
    assert result.exit_code == 2
    assert "\\\\" not in result.output  # no doubled backslashes on Windows
