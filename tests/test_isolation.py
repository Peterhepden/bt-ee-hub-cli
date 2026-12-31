"""The tests take nothing from the shell they are run in.

Someone who uses hubctl has its settings in their own shell: a webhook that reaches their phone,
a policy file, perhaps another hub's address. They may force colours, have a narrow window, or sit
behind a proxy. None of that may reach a test. Every test in this file starts in such a shell.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import urllib.request
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from hubctl import cli
from hubctl.hub import DEFAULT_HOST
from tests.clock import Clock, ticking
from tests.conftest import clean_environment
from tests.direct import DirectHub
from tests.fake_hub import FakeAgent

runner = CliRunner()
NOWHERE = "http://127.0.0.1:9"  # nothing listens there
PROXIES = ("http_proxy", "HTTP_PROXY", "https_proxy", "HTTPS_PROXY", "all_proxy", "ALL_PROXY")
SENTENCE = " ".join(["word"] * 12)  # 59 letters: one line in a window of 80, two in one of 40
LONGER = " ".join(["word"] * 20)  # 99 letters


class Inbox(HTTPServer):
    """A web server on this PC that keeps the path of everything sent to it."""

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _Letter)
        self.paths: list[str] = []
        self.url = f"http://127.0.0.1:{self.server_port}"


class _Letter(BaseHTTPRequestHandler):
    server: Inbox

    def do_POST(self) -> None:
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        self.server.paths.append(self.path)
        self.send_response(204)
        self.end_headers()

    def log_message(self, *args: Any) -> None:
        pass


@pytest.fixture(scope="module")
def inbox() -> Iterator[Inbox]:
    server = Inbox()
    serving = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    serving.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        serving.join(5)


@pytest.fixture
def shell(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, inbox: Inbox) -> dict[str, str]:
    """A developer's own shell, as it is before the harness has done anything about it."""
    inbox.paths.clear()
    mine = tmp_path / "mine"
    settings = {
        "HUBCTL_WEBHOOK": inbox.url + "/my-phone",
        "HUBCTL_POLICY": str(mine / "policy.toml"),
        "HUBCTL_HOST": "10.9.9.9",
        "HUBCTL_CONFIG_DIR": str(mine),
        "HUBCTL_BACKUP_DIR": str(mine / "backups"),
        "HUBCTL_BACKUP_KEEP": "1",
        "FORCE_COLOR": "1",
        "NO_COLOR": "1",
        "PY_COLORS": "1",
        "TTY_COMPATIBLE": "1",
        "TTY_INTERACTIVE": "1",
        "GITHUB_ACTIONS": "true",
        "TERMINAL_WIDTH": "40",
        "COLUMNS": "40",
        **dict.fromkeys(PROXIES, NOWHERE),
    }
    for name, value in settings.items():
        monkeypatch.setenv(name, value)
    return settings


@pytest.fixture(autouse=True)
def isolated_config(shell: dict[str, str], isolated_config: Path) -> Path:
    """The harness's own fixture, which here finds that shell when it starts."""
    return isolated_config


# -- the cleaning itself ----------------------------------------------------------------


@pytest.mark.parametrize(
    "name",
    [
        "HUBCTL_WEBHOOK",
        "HUBCTL_POLICY",
        "HUBCTL_HOST",
        "HUBCTL_CONFIG_DIR",
        "HUBCTL_BACKUP_DIR",
        "HUBCTL_BACKUP_KEEP",
        "HUBCTL_A_SETTING_ADDED_LATER",
        "FORCE_COLOR",
        "NO_COLOR",
        "PY_COLORS",
        "TTY_COMPATIBLE",
        "TTY_INTERACTIVE",
        "GITHUB_ACTIONS",
        "TERMINAL_WIDTH",
        "TYPER_USE_RICH",
        "_TYPER_FORCE_DISABLE_TERMINAL",
        *PROXIES,
    ],
)
def test_cleaning_takes_out_a_setting_of_whoever_runs_the_tests(
    monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    monkeypatch.setenv(name, "1")
    clean_environment(monkeypatch)
    assert name not in os.environ


def test_cleaning_leaves_a_window_80_columns_wide(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COLUMNS", "40")
    clean_environment(monkeypatch)
    assert os.environ["COLUMNS"] == "80"


def test_cleaning_leaves_urllib_no_proxy_to_ask_for(monkeypatch: pytest.MonkeyPatch) -> None:
    """With no proxy variable at all urllib asks the system for one, on Windows the registry.
    One that says "no proxy for any host" is a variable, so the system is never asked."""
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
    assert urllib.request.getproxies_environment() == {}
    clean_environment(monkeypatch)
    assert urllib.request.getproxies_environment() == {"no": "*"}
    assert urllib.request.proxy_bypass("203.0.113.5")


@pytest.mark.skipif(
    sys.platform != "win32", reason="only on Windows does urllib read a proxy from the registry"
)
def test_a_proxy_in_the_windows_settings_is_not_used(monkeypatch: pytest.MonkeyPatch, inbox: Inbox) -> None:
    monkeypatch.setattr(urllib.request, "getproxies_registry", lambda: {"http": NOWHERE})
    monkeypatch.setattr(urllib.request, "proxy_bypass_registry", lambda host: False)
    with urllib.request.build_opener().open(inbox.url + "/direct", data=b"", timeout=5):
        pass
    assert inbox.paths == ["/direct"]


# -- what a test finds --------------------------------------------------------------------


def test_nothing_of_the_shell_is_left_when_a_test_starts(
    shell: dict[str, str], isolated_config: Path
) -> None:
    left = {name: os.environ[name] for name in shell if name in os.environ}
    assert left == {"COLUMNS": "80", "HUBCTL_CONFIG_DIR": str(isolated_config)}
    assert urllib.request.getproxies_environment() == {"no": "*"}


def test_watch_posts_where_it_is_told_to_and_nowhere_else(
    quick: FakeAgent, inbox: Inbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    def someone_switches_upnp(seconds: float) -> None:
        now = quick.data["Device.UPnP.Device.Enable"]
        quick.data["Device.UPnP.Device.Enable"] = "0" if now == "1" else "1"

    monkeypatch.setattr("hubctl.cli.time", Clock(someone_switches_upnp))  # between its two looks
    told = runner.invoke(cli.app, ["watch", "--count", "2", "--webhook", inbox.url + "/told"])
    assert told.exit_code == 0, told.output
    assert inbox.paths  # straight there, with no proxy in between
    assert set(inbox.paths) == {"/told"}
    del inbox.paths[:]
    untold = runner.invoke(cli.app, ["watch", "--count", "2"])
    assert untold.exit_code == 0, untold.output
    assert inbox.paths == []


def test_a_policy_is_written_in_the_tests_own_folder(
    quick: FakeAgent, shell: dict[str, str], isolated_config: Path
) -> None:
    result = runner.invoke(cli.app, ["audit", "--init"])
    assert result.exit_code == 0, result.output
    assert (isolated_config / "policy.toml").is_file()
    assert not Path(shell["HUBCTL_POLICY"]).exists()


def test_the_hub_asked_is_the_one_hubctl_asks_by_default(
    quick: FakeAgent, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[str] = []

    def open_hub(host: str, ctx: Any, *, password: str | None = None, timeout: float = 30) -> DirectHub:
        asked.append(host)
        return DirectHub(quick)

    monkeypatch.setattr(cli, "open_hub", open_hub)
    assert runner.invoke(cli.app, ["status"]).exit_code == 0
    assert asked == [DEFAULT_HOST]


def test_every_snapshot_before_a_change_is_kept_in_the_tests_own_folder(
    quick: FakeAgent, shell: dict[str, str], isolated_config: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("hubctl.changes.time", ticking())
    for turn in ("off", "on"):
        plan = json.loads(runner.invoke(cli.app, ["--json", "upnp", turn]).stdout)["plan_id"]
        done = runner.invoke(cli.app, ["upnp", turn, "--apply", "--plan", plan])
        assert done.exit_code == 0, done.output
    assert len(list(isolated_config.rglob("*.json"))) == 2  # the shell said to keep one
    assert not Path(shell["HUBCTL_BACKUP_DIR"]).exists()


def test_a_table_is_printed_as_into_a_pipe(quick: FakeAgent) -> None:
    """In a terminal, which the shell says this is, a long name is wrapped over several lines."""
    name = "the-media-server-in-the-cupboard-under-the-stairs " * 3
    quick.data["Device.Hosts.Host.1.HostName"] = name
    listed = runner.invoke(cli.app, ["devices"])
    assert "\x1b" not in listed.output
    [row] = [line for line in listed.stdout.splitlines() if "192.168.1.10" in line]
    assert name.strip() in row


def test_a_line_is_wrapped_at_80_columns(capsys: pytest.CaptureFixture[str]) -> None:
    cli.err.print(SENTENCE)
    assert capsys.readouterr().err == SENTENCE + "\n"
    cli.err.print(LONGER)
    # 16 words are 79 letters: Rich keeps the last column free on Windows, and breaks here on both.
    # On Linux it leaves the space it broke at on the end of the first line.
    lines = [line.rstrip(" ") for line in capsys.readouterr().err.splitlines()]
    assert lines == [LONGER[:79], LONGER[80:]]


def test_a_test_can_ask_for_a_window_of_its_own(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("COLUMNS", "200")
    cli.err.print(LONGER)
    assert capsys.readouterr().err == LONGER + "\n"


# -- what was in the shell before Python started --------------------------------------------

_A_TEST_RUN = """
import json, os
import tests.conftest as harness  # pytest reads it before the first test, in the shell as it is
import pytest
from typer.testing import CliRunner
from hubctl import cli

kept = {name: os.environ.get(name) for name in ("FORCE_COLOR", "COLUMNS")}
with pytest.MonkeyPatch.context() as test:
    harness.clean_environment(test)  # as before every test
    with cli.out.capture() as printed:
        cli.out.print("[bold red]%s[/]")
    usage = CliRunner().invoke(cli.app, ["--no-such-option"]).output
print(json.dumps({"kept": kept, "printed": printed.get(), "usage": usage}))
"""


def test_hubctls_consoles_are_made_without_the_shells_colour_and_width() -> None:
    """They are made when hubctl.cli is imported, before any fixture runs, and keep for good
    what the environment says at that moment. Typer reads its own settings then as well."""
    shell = {
        **os.environ,
        "PYTHONPATH": os.pathsep.join(path for path in sys.path if path),
        "FORCE_COLOR": "1",
        "COLUMNS": "40",
        "TYPER_USE_RICH": "0",
    }
    run = subprocess.run(
        [sys.executable, "-c", _A_TEST_RUN % SENTENCE],
        cwd=Path(__file__).parent.parent,
        env=shell,
        capture_output=True,
        text=True,
        timeout=50,
        check=False,
    )
    assert run.returncode == 0, run.stderr
    seen = json.loads(run.stdout)
    assert seen["printed"] == SENTENCE + "\n"  # no colour codes, and on one line
    assert "\u2500" in seen["usage"]  # the box Typer draws round a mistake, when it may use Rich
    # afterwards the shell is as it was: how pytest itself prints is not the harness's business
    assert seen["kept"] == {"FORCE_COLOR": "1", "COLUMNS": "40"}
