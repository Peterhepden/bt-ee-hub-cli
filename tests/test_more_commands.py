"""Commands the other files don't run: --version, logout, notify-test, wifi enable and disable,
dhcp unreserve, portmap enable and disable, upnp on its own, and what watch prints and sends."""

from __future__ import annotations

import json
import socket
import ssl
import subprocess
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import keyring.errors
import pytest
from typer.testing import CliRunner, Result

from hubctl import __version__, cli, credentials, notify
from hubctl.errors import InvalidChange, NotLoggedIn, PolicyError
from hubctl.hub import DEFAULT_HOST
from hubctl.transport import AccessLevel
from tests.clock import Clock, ticking
from tests.direct import DirectHub
from tests.fake_hub import FakeAgent

runner = CliRunner()
SSID = "Device.WiFi.SSID."
ACCESS_POINT = "Device.WiFi.AccessPoint."
FORWARD = "Device.NAT.PortMapping.1."
RESERVATION = "Device.DHCPv4.Server.Pool.1.StaticAddress."
LAPTOP_RESERVATION = {
    RESERVATION + "2.Enable": "1",
    RESERVATION + "2.Chaddr": "02:00:00:00:00:02",
    RESERVATION + "2.Yiaddr": "192.168.1.20",
}
STRANGER = {
    "Device.Hosts.Host.3.HostName": "stranger",
    "Device.Hosts.Host.3.IPAddress": "192.168.1.77",
    "Device.Hosts.Host.3.PhysAddress": "02:00:00:00:00:77",
    "Device.Hosts.Host.3.Active": "1",
}
LATECOMER = {
    "Device.Hosts.Host.4.HostName": "latecomer",
    "Device.Hosts.Host.4.IPAddress": "192.168.1.78",
    "Device.Hosts.Host.4.PhysAddress": "02:00:00:00:00:78",
    "Device.Hosts.Host.4.Active": "1",
}
PINHOLE = {
    "Device.Firewall.Chain.2.Rule.3.Description": "NAT-PMP 3389 tcp",
    "Device.Firewall.Chain.2.Rule.3.DestIP": "192.168.1.77",
    "Device.Firewall.Chain.2.Rule.3.DestPort": "3389",
    "Device.Firewall.Chain.2.Rule.3.Protocol": "6",
    "Device.Firewall.Chain.2.Rule.3.Enable": "1",
    "Device.Firewall.Chain.2.Rule.3.ExpiryDate": "9999-12-31T23:59:59Z",
}
SECRET = "s3cr3t-t0ken"  # the part of a webhook address that lets anyone post to it


def _run(*args: str) -> Result:
    return runner.invoke(cli.app, list(args))


def _json(*args: str) -> Any:
    result = _run("--json", *args)
    assert result.exit_code == 0, result.output
    return json.loads(result.stdout)


def _apply(*args: str) -> Result:
    """The dry run, then the same command with the plan ID it showed."""
    return _run(*args, "--apply", "--plan", _json(*args)["plan_id"])


@pytest.fixture(autouse=True)
def backups(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Where the snapshot taken before a change goes. Also: nothing the developer has set gets
    the test alerts, they go straight to the local server, and a change doesn't wait for the hub."""
    for name in ("HUBCTL_HOST", "HUBCTL_POLICY", "HUBCTL_WEBHOOK", "HTTP_PROXY", "http_proxy"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("NO_PROXY", "*")
    monkeypatch.setenv("no_proxy", "*")
    monkeypatch.setenv("HUBCTL_BACKUP_DIR", str(tmp_path / "backups"))
    monkeypatch.setattr("hubctl.changes.time", ticking())
    return tmp_path / "backups"


# -- the version ----------------------------------------------------------------------------


def test_version(quick: FakeAgent) -> None:
    result = _run("--version")
    assert result.exit_code == 0
    assert result.stdout == f"hubctl {__version__}\n"
    assert _run("--version", "devices").stdout == f"hubctl {__version__}\n"  # and nothing else is run


# -- logout -----------------------------------------------------------------------------------


class PasswordStore:
    """What the system's password store does, kept in the test."""

    def __init__(self) -> None:
        self.kept: dict[tuple[str, str], str] = {}

    def get_password(self, service: str, username: str) -> str | None:
        return self.kept.get((service, username))

    def set_password(self, service: str, username: str, password: str) -> None:
        self.kept[service, username] = password

    def delete_password(self, service: str, username: str) -> None:
        if (service, username) not in self.kept:
            raise keyring.errors.PasswordDeleteError("there is no such password")
        del self.kept[service, username]


@pytest.fixture
def passwords(lone_agent: FakeAgent, monkeypatch: pytest.MonkeyPatch) -> PasswordStore:
    """The CLI on the fake hub with hubctl's own password handling, on a store that starts empty."""
    store = PasswordStore()
    monkeypatch.setattr("keyring.core._keyring_backend", store)

    def open_hub(
        host: str, ctx: ssl.SSLContext, *, password: str | None = None, timeout: float = 30
    ) -> DirectHub:
        return DirectHub(lone_agent, AccessLevel.ADMIN if password else AccessLevel.OPEN)

    monkeypatch.setattr(cli, "open_hub", open_hub)
    monkeypatch.setattr(cli, "_ssl_context", lambda state, **kw: ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT))
    return store


def test_logout_forgets_the_password_and_a_second_logout_is_harmless(passwords: PasswordStore) -> None:
    credentials.set_password(DEFAULT_HOST, "secret")
    credentials.set_password("192.168.1.1", "of another hub")
    assert _run("devices").exit_code == 0

    first = _run("logout")
    assert first.exit_code == 0, first.output
    assert list(passwords.kept.values()) == ["of another hub"]
    assert isinstance(_run("devices").exception, NotLoggedIn)

    again = _run("logout")
    assert again.exit_code == 0, again.output
    assert list(passwords.kept.values()) == ["of another hub"]
    assert again.output != first.output  # it says which of the two happened


# -- notify-test ------------------------------------------------------------------------------


@dataclass
class Hook:
    """A local server standing in for a notification service. It keeps what was posted to it."""

    url: str
    posts: list[tuple[str, Any]] = field(default_factory=list)  # (path, the JSON that was sent)

    def kinds(self) -> list[list[str]]:
        """The kinds of event in each message, in the order they came."""
        return [[event["kind"] for event in sent["events"]] for _, sent in self.posts]


@contextmanager
def webhook(status: int = 200) -> Iterator[Hook]:
    """With a ``status`` other than 200 the server turns every message down, naming the address."""
    path = f"/hooks/{SECRET}"

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            body = self.rfile.read(int(self.headers["Content-Length"]))
            hook.posts.append((self.path, json.loads(body)))
            self.send_response(status, "OK" if status == 200 else f"Nothing at {path}")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *args: Any) -> None:
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    hook = Hook(f"http://127.0.0.1:{server.server_port}{path}")
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    try:
        yield hook
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)


def test_notify_test_needs_somewhere_to_send() -> None:
    result = _run("notify-test")
    assert result.exit_code == 2
    assert "--webhook" in result.output


def test_notify_test_refuses_an_address_it_cannot_post_to_without_showing_it() -> None:
    result = _run("notify-test", "--webhook", f"gopher://203.0.113.9/hooks/{SECRET}")
    assert result.exit_code == 2
    assert SECRET not in result.output


def test_notify_test_posts_one_message() -> None:
    with webhook() as hook:
        result = _run("notify-test", "--webhook", hook.url)
    assert result.exit_code == 0, result.output
    [(path, sent)] = hook.posts
    assert path == f"/hooks/{SECRET}"
    assert "test" in sent["message"]
    assert "1 of 1" in result.stdout
    assert SECRET not in result.output


def test_notify_test_with_nothing_listening_fails_without_showing_the_address() -> None:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    result = _run("notify-test", "--webhook", f"http://127.0.0.1:{port}/hooks/{SECRET}")
    assert result.exit_code == 1
    assert "0 of 1" in result.stdout
    assert SECRET not in result.output


def test_notify_test_fails_if_one_of_two_is_turned_down() -> None:
    with webhook() as good, webhook(status=404) as bad:
        result = _run("notify-test", "--webhook", bad.url, "--webhook", good.url)
    assert result.exit_code == 1
    assert len(bad.posts) == len(good.posts) == 1  # the one after the failure still got its message
    assert "1 of 2" in result.stdout
    assert "404" in result.stderr
    assert SECRET not in result.output  # the server's answer named it


@pytest.mark.parametrize(("status", "code", "sent"), [(0, 0, "1 of 1"), (1, 1, "0 of 1")])
def test_notify_test_goes_by_how_the_toast_program_ended(
    monkeypatch: pytest.MonkeyPatch, status: int, code: int, sent: str
) -> None:
    ran: list[list[str]] = []

    def program(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        ran.append(command)
        return subprocess.CompletedProcess(command, status, b"", b"no desktop here")

    toast = notify.Toast
    monkeypatch.setattr(notify, "Toast", lambda: toast(platform="darwin", run=program))
    result = _run("notify-test", "--toast")
    assert result.exit_code == code, result.output
    assert len(ran) == 1
    assert sent in result.stdout


# -- commands that change the hub: the plan, then exactly the plan ----------------------------


@dataclass(frozen=True)
class Write:
    args: tuple[str, ...]
    sets: dict[str, str]  # what the hub must hold afterwards
    removes: str = ""  # and everything under this must be gone
    first: dict[str, str] = field(default_factory=dict)  # how the hub is before, where the fake differs
    meanwhile: dict[str, str] = field(default_factory=dict)  # what someone else changes after the dry run

    def expected(self, before: dict[str, str]) -> dict[str, str]:
        kept = {k: v for k, v in before.items() if not (self.removes and k.startswith(self.removes))}
        return {**kept, **self.sets}


WRITES = [
    Write(
        ("wifi", "disable", "1"),
        sets={SSID + "1.Enable": "0", ACCESS_POINT + "1.Enable": "0"},
        meanwhile={SSID + "1.SSID": "RENAMED"},
    ),
    Write(
        ("wifi", "enable", "2"),
        sets={SSID + "2.Enable": "1", ACCESS_POINT + "2.Enable": "1"},
        meanwhile={SSID + "2.SSID": "RENAMED"},
    ),
    Write(
        ("dhcp", "unreserve", "1"),
        sets={},
        removes=RESERVATION + "1.",
        first=LAPTOP_RESERVATION,
        meanwhile={RESERVATION + "1.Yiaddr": "192.168.1.11"},
    ),
    Write(
        ("portmap", "disable", "1"),
        sets={FORWARD + "Enable": "0"},
        meanwhile={FORWARD + "InternalClient": "192.168.1.20"},
    ),
    Write(
        ("portmap", "enable", "1"),
        sets={FORWARD + "Enable": "1"},
        first={FORWARD + "Enable": "0"},
        meanwhile={FORWARD + "InternalClient": "192.168.1.20"},
    ),
]


@pytest.fixture(params=WRITES, ids=lambda write: " ".join(write.args))
def write(request: pytest.FixtureRequest, quick: FakeAgent) -> Write:
    """One command that changes the hub, with the fake hub as it is before that change."""
    chosen: Write = request.param
    quick.data.update(chosen.first)
    return chosen


def test_without_apply_nothing_changes(quick: FakeAgent, write: Write, backups: Path) -> None:
    before = dict(quick.data)
    text = _run(*write.args)
    assert text.exit_code == 0, text.output
    plan = _json(*write.args)
    assert quick.data == before
    assert not backups.exists()  # nor is a snapshot taken: nothing is about to change
    assert plan["applied"] is False
    assert plan["changes"]
    assert f"--apply --plan {plan['plan_id']}" in text.stderr
    for change in plan["changes"]:
        assert change["path"] in text.stdout


def test_apply_without_a_plan_id_changes_nothing(quick: FakeAgent, write: Write, backups: Path) -> None:
    before = dict(quick.data)
    result = _run(*write.args, "--apply")
    assert isinstance(result.exception, InvalidChange)
    assert "--plan" in str(result.exception)
    assert quick.data == before
    assert not backups.exists()


def test_apply_with_another_plan_id_changes_nothing(quick: FakeAgent, write: Write, backups: Path) -> None:
    before = dict(quick.data)
    result = _run(*write.args, "--apply", "--plan", "deadbeef")
    assert isinstance(result.exception, InvalidChange)
    assert "nothing was changed" in str(result.exception)
    assert quick.data == before
    assert not backups.exists()


def test_a_plan_from_before_the_hub_changed_is_not_applied(
    quick: FakeAgent, write: Write, backups: Path
) -> None:
    shown = _json(*write.args)["plan_id"]
    quick.data.update(write.meanwhile)
    before = dict(quick.data)
    result = _run(*write.args, "--apply", "--plan", shown)
    assert isinstance(result.exception, InvalidChange)
    assert quick.data == before
    assert not backups.exists()


def test_apply_with_the_plan_id_makes_that_change_and_no_other(
    quick: FakeAgent, write: Write, backups: Path
) -> None:
    before = dict(quick.data)
    result = _apply(*write.args)
    assert result.exit_code == 0, result.output
    assert quick.data == write.expected(before)
    assert quick.data != before
    [snapshot] = backups.iterdir()  # taken first, so it shows the hub as it was
    saved = json.loads(snapshot.read_text(encoding="utf-8"))["params"]
    changed = [key for key in before if quick.data.get(key) != before[key]]
    assert {key: saved[key] for key in changed} == {key: before[key] for key in changed}


def test_applying_as_json_names_the_snapshot_and_what_was_read_back(quick: FakeAgent, backups: Path) -> None:
    plan = _json("wifi", "disable", "1")
    done = _json("wifi", "disable", "1", "--apply", "--plan", plan["plan_id"])
    assert done["applied"] is True
    assert done["plan_id"] == plan["plan_id"]
    assert done["changes"] == plan["changes"]
    assert done["paths"] == [SSID + "1.", ACCESS_POINT + "1."]
    assert done["read_back"] == [True, True]
    assert [Path(done["backup"])] == list(backups.iterdir())


# -- Wi-Fi ------------------------------------------------------------------------------------


def test_wifi_leaves_alone_a_network_that_is_already_as_asked(quick: FakeAgent) -> None:
    plan = _json("wifi", "enable", "1", "2")  # 1 is on, 2 is off
    assert [change["path"] for change in plan["changes"]] == [SSID + "2.", ACCESS_POINT + "2."]
    assert _json("wifi", "enable", "1") == {"applied": False, "plan_id": None, "changes": []}
    nothing = _run("wifi", "enable", "1", "--apply")
    assert nothing.exit_code == 0
    assert "Nothing to change" in nothing.stderr


@pytest.mark.parametrize("turn", ["enable", "disable"])
def test_wifi_refuses_a_network_the_hub_does_not_have(quick: FakeAgent, turn: str) -> None:
    before = dict(quick.data)
    result = _run("wifi", turn, "1", "2", "9")
    assert isinstance(result.exception, InvalidChange)
    assert "#9" in str(result.exception)
    assert quick.data == before


# -- reservations -----------------------------------------------------------------------------


def test_a_removed_reservation_is_gone_from_the_list_and_the_others_stay(quick: FakeAgent) -> None:
    quick.data.update(LAPTOP_RESERVATION)
    assert [r["index"] for r in _json("dhcp", "list")["reservations"]] == [1, 2]
    result = _apply("dhcp", "unreserve", "1")
    assert result.exit_code == 0, result.output
    assert [(r["index"], r["ip"]) for r in _json("dhcp", "list")["reservations"]] == [(2, "192.168.1.20")]


def test_unreserve_refuses_a_reservation_the_hub_does_not_have(quick: FakeAgent) -> None:
    before = dict(quick.data)
    result = _run("dhcp", "unreserve", "1", "7")
    assert isinstance(result.exception, InvalidChange)
    assert "#7" in str(result.exception)
    assert quick.data == before


# -- port forwards on and off -----------------------------------------------------------------


def test_a_forward_switched_off_stays_in_the_list(quick: FakeAgent) -> None:
    result = _apply("portmap", "disable", "1")
    assert result.exit_code == 0, result.output
    rules = {rule["index"]: rule for rule in _json("portmap", "list")}
    assert (rules[1]["enabled"], rules[1]["external_port"], rules[4]["enabled"]) == (False, 32400, True)
    again = _run("portmap", "disable", "1")
    assert "Nothing to change" in again.stderr


@pytest.mark.parametrize("turn", ["enable", "disable"])
def test_portmap_refuses_a_rule_the_hub_does_not_have(quick: FakeAgent, turn: str) -> None:
    before = dict(quick.data)
    result = _run("portmap", turn, "1", "9")
    assert isinstance(result.exception, InvalidChange)
    assert "#9" in str(result.exception)
    assert quick.data == before


def test_switching_a_forward_on_is_checked_like_adding_it(quick: FakeAgent) -> None:
    quick.data.update(
        {FORWARD + "Enable": "0", FORWARD + "ExternalPort": "3389", FORWARD + "InternalPort": "3389"}
    )
    refused = _run("portmap", "enable", "1")
    assert isinstance(refused.exception, InvalidChange)
    assert "--allow-risky" in str(refused.exception)
    allowed = _apply("portmap", "enable", "1", "--allow-risky")
    assert allowed.exit_code == 0, allowed.output
    assert quick.data[FORWARD + "Enable"] == "1"


def test_a_forward_can_be_switched_off_whatever_state_the_policy_is_in(
    quick: FakeAgent, isolated_config: Path
) -> None:
    isolated_config.mkdir()
    (isolated_config / "policy.toml").write_text("not a policy at all", encoding="utf-8")
    assert isinstance(_run("portmap", "enable", "1").exception, PolicyError)
    result = _apply("portmap", "disable", "1")
    assert result.exit_code == 0, result.output
    assert quick.data[FORWARD + "Enable"] == "0"


# -- upnp on its own --------------------------------------------------------------------------


def test_upnp_on_its_own_counts_what_devices_opened_themselves(quick: FakeAgent, backups: Path) -> None:
    switched_off = {key: "0" if key.endswith(".Enable") else value for key, value in PINHOLE.items()}
    quick.data.update(switched_off)
    before = dict(quick.data)
    said = _json("upnp")
    assert said["enabled"] is True
    assert [rule["index"] for rule in said["upnp_rules"]] == [4]  # not the forward the user made
    # not the pinhole whose lease has run out, nor the one that is switched off
    assert [hole["dest_port"] for hole in said["pinholes"]] == [41641]
    text = _run("upnp").stdout
    assert "UPnP is on" in text
    assert "1 port forward " in text
    assert "1 live " in text

    quick.data["Device.UPnP.Device.Enable"] = "0"
    assert _json("upnp")["enabled"] is False
    assert "UPnP is off" in _run("upnp").stdout
    assert quick.data == {**before, "Device.UPnP.Device.Enable": "0"}  # asking changes nothing
    assert not backups.exists()


# -- watch ------------------------------------------------------------------------------------


def _between_checks(quick: FakeAgent, monkeypatch: pytest.MonkeyPatch, change: dict[str, str]) -> None:
    """The hub changes while watch waits for its next check, and the wait itself takes no time."""
    monkeypatch.setattr("hubctl.cli.time", Clock(sleep=lambda seconds: quick.data.update(change)))


def test_watch_prints_each_change_and_sends_the_alerts_of_one_check_as_one_message(
    quick: FakeAgent, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert _run("known", "baseline").exit_code == 0
    quick.data.update(STRANGER)  # there from the first check on
    _between_checks(quick, monkeypatch, {**PINHOLE, **LATECOMER})
    with webhook() as hook:
        result = _run("watch", "--count", "2", "--webhook", hook.url)
    assert result.exit_code == 0, result.output
    first, *later = result.stdout.splitlines()
    assert "stranger" in first
    assert "02:00:00:00:00:77" in first
    assert len(later) == 3  # the latecomer joined, a port was opened, the latecomer is new
    assert sum("latecomer" in line and "02:00:00:00:00:78" in line for line in later) == 2
    assert sum("3389" in line and "192.168.1.77" in line for line in later) == 1
    # the first check's alert went out before the wait; the second check's two went out together
    # (the new device first), without the join, which is printed but not worth an alert
    assert hook.kinds() == [["device-new"], ["device-new", "pinhole-added"]]
    for _, sent in hook.posts:
        for event in sent["events"]:
            assert any(line.endswith(event["text"]) for line in [first, *later])
    assert SECRET not in result.output


def test_watch_says_the_same_as_text_and_as_json(quick: FakeAgent, monkeypatch: pytest.MonkeyPatch) -> None:
    usual = dict(quick.data)
    _between_checks(quick, monkeypatch, {**PINHOLE, "Device.Hosts.Host.2.Active": "1"})
    text = _run("watch", "--count", "2", "--no-new-devices")
    quick.data = dict(usual)
    as_json = _run("--json", "watch", "--count", "2", "--no-new-devices")
    assert text.exit_code == as_json.exit_code == 0
    events = [json.loads(line) for line in as_json.stdout.splitlines()]
    assert sorted(event["kind"] for event in events) == ["device-joined", "pinhole-added"]
    lines = text.stdout.splitlines()
    assert len(lines) == len(events)
    for line, event in zip(lines, events, strict=True):
        assert line.endswith(event["text"])


def test_watch_only_sends_the_kinds_asked_for(quick: FakeAgent, monkeypatch: pytest.MonkeyPatch) -> None:
    usual = dict(quick.data)
    _between_checks(quick, monkeypatch, {"Device.Hosts.Host.2.Active": "1"})
    with webhook() as hook:
        for kinds in ("default", "device-joined"):
            quick.data = dict(usual)
            result = _run(
                "watch", "--count", "2", "--no-new-devices", "--notify-on", kinds, "--webhook", hook.url
            )
            assert result.exit_code == 0, result.output
            assert "laptop" in result.stdout
    assert hook.kinds() == [["device-joined"]]  # by default a device joining is not worth an alert


def test_watch_refuses_a_kind_of_event_it_does_not_know(quick: FakeAgent) -> None:
    result = _run("watch", "--count", "1", "--notify-on", "device-new,earthquake")
    assert result.exit_code == 2
    assert result.stdout == ""


def test_an_alert_that_fails_does_not_stop_the_watch(
    quick: FakeAgent, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert _run("known", "baseline").exit_code == 0
    quick.data.update(STRANGER)
    _between_checks(quick, monkeypatch, PINHOLE)
    with webhook(status=500) as hook:
        result = _run("watch", "--count", "2", "--webhook", hook.url)
    assert result.exit_code == 0, result.output
    assert "3389" in result.stdout  # the check after the failure was still made
    # and what the server did not take went out again with it
    assert hook.kinds() == [["device-new"], ["device-new", "pinhole-added"]]
    assert "500" in result.stderr
    assert SECRET not in result.output  # the server's answer named it


def test_notify_test_prints_json_when_asked() -> None:
    with webhook() as hook:
        result = _run("--json", "notify-test", "--webhook", hook.url)
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == {"sent": 1, "of": 1, "to": ["webhook 127.0.0.1"], "failed": []}
    with webhook(status=404) as hook:
        refused = _run("--json", "notify-test", "--webhook", hook.url)
    assert refused.exit_code == 1
    said = json.loads(refused.stdout)
    assert (said["sent"], said["of"]) == (0, 1)
    assert "404" in said["failed"][0]
    assert SECRET not in refused.output
