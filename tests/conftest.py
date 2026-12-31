from __future__ import annotations

import logging
import os
import ssl
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from hubctl.transport import AccessLevel, UspClient
from tests.direct import DirectHub
from tests.fake_hub import DATA, SERIAL, FakeAgent, FakeBroker, running_hub, tables_of

#: The width of the window every test prints into, so Rich wraps the same lines on every machine.
COLUMNS = "80"
#: What Rich and Typer colour and size their output by, hubctl's own two consoles included.
_OUTPUT_SETTINGS = (
    "FORCE_COLOR",
    "NO_COLOR",
    "PY_COLORS",
    "TTY_COMPATIBLE",
    "TTY_INTERACTIVE",
    "GITHUB_ACTIONS",  # Typer colours its usage errors there, into a pipe too
    "TERMINAL_WIDTH",
    "TYPER_USE_RICH",
    "_TYPER_FORCE_DISABLE_TERMINAL",
)


def clean_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Take the settings of whoever runs the tests out of the environment, until ``monkeypatch`` is undone.

    Their own hubctl settings go (with ``HUBCTL_WEBHOOK`` left in, `watch` would send the tests'
    alarms to a real phone, and ``HUBCTL_POLICY`` names a real file to write), and so do the
    variables that decide colour and width, and every proxy. ``NO_PROXY=*`` is for the proxy
    that is not in a variable: with none set at all, urllib asks the system for one (the
    registry on Windows); with this set it asks nobody, and goes straight to every host.
    """
    for name in list(os.environ):
        ours = name.upper().startswith("HUBCTL_")
        if ours or name.lower().endswith("_proxy") or name.upper() in _OUTPUT_SETTINGS:
            monkeypatch.delenv(name)
    monkeypatch.setenv("NO_PROXY", "*")
    monkeypatch.setenv("no_proxy", "*")
    monkeypatch.setenv("COLUMNS", COLUMNS)


# hubctl.cli makes its two consoles while it is imported, and they keep the colour and the width
# the environment asks for at that moment for as long as they live; Typer reads its settings then
# too. So it is imported with a clean environment, which is put back at once: how pytest itself
# prints is still up to whoever runs it.
with pytest.MonkeyPatch.context() as _importing:
    clean_environment(_importing)
    _importing.delenv("COLUMNS")  # left open in the consoles, so that a test can still try a width
    from hubctl import cli, credentials


@pytest.fixture(scope="session")
def fake_hub() -> Iterator[tuple[FakeBroker, FakeAgent]]:
    with running_hub() as hub:
        yield hub


@pytest.fixture
def agent(fake_hub: tuple[FakeBroker, FakeAgent]) -> Iterator[FakeAgent]:
    _, agent = fake_hub
    agent.silent = False
    agent.requests.clear()
    agent.data = dict(DATA)  # tests may write to the fake hub
    agent.tables = tables_of(DATA)
    agent.commands.clear()
    agent.async_silent = False
    yield agent
    agent.silent = False
    agent.async_silent = False


@pytest.fixture
def broker(fake_hub: tuple[FakeBroker, FakeAgent]) -> FakeBroker:
    return fake_hub[0]


@pytest.fixture(autouse=True)
def isolated_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Never touch the real pinned certificates, settings, webhook or network while testing."""
    clean_environment(monkeypatch)
    monkeypatch.setenv("HUBCTL_CONFIG_DIR", str(tmp_path / "config"))
    return tmp_path / "config"


class NoPasswordStore:
    """In place of the machine's password store: any use of it fails the test."""

    def _reached(self, *args: object) -> None:
        raise AssertionError("a test reached the real password store")

    get_password = set_password = delete_password = _reached


@pytest.fixture(autouse=True)
def no_real_password_store(monkeypatch: pytest.MonkeyPatch) -> None:
    """No test reads, writes or clears the password store of the machine it runs on. A test that
    needs one puts its own in place of this one, or of the calls that reach it."""
    monkeypatch.setattr("keyring.core._keyring_backend", NoPasswordStore())


@pytest.fixture(autouse=True)
def hubctl_logger_as_it_was() -> Iterator[None]:
    """`cli.run()` takes the "hubctl" logger over; hand it back, so no test depends on which ran first."""
    package = logging.getLogger("hubctl")
    handlers, propagate = list(package.handlers), package.propagate
    yield
    package.handlers[:] = handlers
    package.propagate = propagate


DATA_DIR = Path(__file__).parent / "data"


@pytest.fixture
def lone_agent() -> FakeAgent:
    """A fake hub with no broker: for :class:`DirectHub`."""
    return FakeAgent()


@pytest.fixture
def quick(lone_agent: FakeAgent, monkeypatch: pytest.MonkeyPatch) -> FakeAgent:
    """The CLI talking to a fake hub directly, logged in as admin. Returns the fake hub."""

    def fake_open_hub(
        host: str, ctx: ssl.SSLContext, *, password: str | None = None, timeout: float = 30
    ) -> DirectHub:
        return DirectHub(lone_agent, AccessLevel.ADMIN if password else AccessLevel.OPEN)

    monkeypatch.setattr(cli, "open_hub", fake_open_hub)
    monkeypatch.setattr(cli, "_ssl_context", lambda state, **kw: ssl.create_default_context())
    monkeypatch.setattr(credentials, "get_password", lambda host: "secret")
    return lone_agent


@pytest.fixture
def wired(broker: FakeBroker, agent: FakeAgent, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Point the CLI at the fake hub and an in-memory keyring."""
    store: dict[str, Any] = {"password": None}

    def fake_open_hub(
        host: str, ctx: ssl.SSLContext, *, password: str | None = None, timeout: float = 30
    ) -> UspClient:
        level = AccessLevel.ADMIN if password else AccessLevel.OPEN
        client = UspClient(
            f"mqtt://127.0.0.1:{broker.tcp_port}", SERIAL, level=level, password=password, timeout=10
        )
        client.connect()
        return client

    monkeypatch.setattr(cli, "open_hub", fake_open_hub)
    monkeypatch.setattr(cli, "_ssl_context", lambda state, **kw: ssl.create_default_context())
    monkeypatch.setattr(credentials, "get_password", lambda host: store["password"])
    monkeypatch.setattr(credentials, "set_password", lambda host, pw: store.update(password=pw))
    return store
