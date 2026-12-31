"""What hubctl refuses to do, run the way a user runs it: the exit code, what it says, and what
is on the hub and on disk afterwards. Against a fake hub without a broker."""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any, NamedTuple, NoReturn

import pytest
from typer.testing import CliRunner

from hubctl import __version__, cli, credentials, files, known, notify, usp
from hubctl.errors import AuthenticationFailed
from hubctl.watch import Event
from tests.clock import Clock, ticking
from tests.direct import DirectHub
from tests.fake_hub import INVALID_PATH, FakeAgent

ROW = "Device.NAT.PortMapping.1."
STRANGER = "02:00:00:00:00:55"
LAPTOP = "02:00:00:00:00:02"


class Ended(NamedTuple):
    code: object  # what the program exited with
    out: str
    err: str  # on one line, without the box a usage error comes in


Hubctl = Callable[..., Ended]


@pytest.fixture
def hubctl(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> Iterator[Hubctl]:
    """Run ``hubctl`` through its entry point. Anything but a clean exit (a traceback) fails the test."""
    package = logging.getLogger("hubctl")
    handlers, propagate = list(package.handlers), package.propagate

    def run(*args: str) -> Ended:
        monkeypatch.setattr(sys, "argv", ["hubctl", *args])
        with pytest.raises(SystemExit) as stop:
            cli.run()
        printed = capsys.readouterr()
        return Ended(stop.value.code, printed.out, " ".join(re.sub(r"[│╭╮╰╯─]", " ", printed.err).split()))

    yield run
    package.handlers[:], package.propagate = handlers, propagate


def _without(agent: FakeAgent, part: str) -> None:
    """Take every parameter with ``part`` in its path off the fake hub."""
    agent.data = {key: value for key, value in agent.data.items() if part not in key}


def _dump(hubctl: Hubctl, path: Path, *args: str) -> Path:
    assert hubctl("dump", "-o", str(path), *args).code == 0
    return path


# -- changes that are refused before anything is sent (exit code 5) ---------------------


def test_an_address_another_device_is_using_right_now_cannot_be_reserved(
    quick: FakeAgent, hubctl: Hubctl
) -> None:
    reserve = ("dhcp", "reserve", "--ip", "192.168.1.20", "--mac")
    assert hubctl(*reserve, STRANGER).code == 0  # the laptop that had it is switched off
    quick.data["Device.Hosts.Host.2.Active"] = "true"
    refused = hubctl(*reserve, STRANGER)
    assert refused.code == 5
    assert "in use right now by laptop" in refused.err
    assert refused.out == ""
    assert hubctl(*reserve, LAPTOP).code == 0  # the laptop itself may keep it


def test_a_name_no_device_has_cannot_be_reserved(quick: FakeAgent, hubctl: Hubctl) -> None:
    refused = hubctl("dhcp", "reserve", "nosuchdevice")
    assert refused.code == 5
    assert "no device called 'nosuchdevice'" in refused.err


def test_a_device_without_a_mac_address_cannot_be_reserved_by_name(quick: FakeAgent, hubctl: Hubctl) -> None:
    del quick.data["Device.Hosts.Host.2.PhysAddress"]
    refused = hubctl("dhcp", "reserve", "laptop")
    assert refused.code == 5
    assert "no MAC address for laptop" in refused.err


@pytest.mark.parametrize("given", [[], ["--ip", "192.168.1.30"], ["--mac", STRANGER]])
def test_reserve_needs_a_device_or_both_a_mac_and_an_address(
    quick: FakeAgent, hubctl: Hubctl, given: list[str]
) -> None:
    refused = hubctl("dhcp", "reserve", *given)
    assert refused.code == 5
    assert "both --mac and --ip" in refused.err


def test_a_reservation_that_is_not_there_cannot_be_removed(quick: FakeAgent, hubctl: Hubctl) -> None:
    refused = hubctl("dhcp", "unreserve", "1", "99")
    assert refused.code == 5
    assert "no reservation #99" in refused.err
    assert refused.out == ""  # nor is the one that is there planned for removal


def test_a_forward_cannot_be_added_while_the_hub_shows_no_wan_interface(
    quick: FakeAgent, hubctl: Hubctl
) -> None:
    add = ("portmap", "add", "game", "-p", "27015", "--to", "192.168.1.10")
    assert hubctl(*add).code == 0
    _without(quick, "Device.IP.Interface.3.")
    refused = hubctl(*add)
    assert refused.code == 5
    assert "WAN interface" in refused.err


def test_guest_wifi_is_refused_on_a_hub_that_has_no_guest_network(quick: FakeAgent, hubctl: Hubctl) -> None:
    _without(quick, "Device.WiFi.SSID.2.")
    refused = hubctl("wifi", "guest", "off")  # "already like that" would be a wrong answer
    assert refused.code == 5
    assert "guest" in refused.err


@pytest.mark.parametrize("command", [["wifi", "guest"], ["upnp"]])
def test_a_switch_takes_on_or_off_and_nothing_else(
    quick: FakeAgent, hubctl: Hubctl, command: list[str]
) -> None:
    """A typing mistake must not be read as "off"."""
    refused = hubctl(*command, "of")
    assert refused.code == 5
    assert "'on' or 'off'" in refused.err
    assert refused.out == ""  # no plan
    assert hubctl(*command, "OFF").code == 0


def test_portmap_delete_needs_to_be_told_which_rules(quick: FakeAgent, hubctl: Hubctl) -> None:
    refused = hubctl("portmap", "delete")
    assert refused.code == 5
    assert "rule numbers" in refused.err


# -- what the hub refuses ---------------------------------------------------------------


def test_a_delete_the_hub_refuses_is_an_error_and_the_rule_stays(
    quick: FakeAgent, hubctl: Hubctl, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(msg: usp.Msg, resp: usp.Msg) -> None:
        for path in msg.body.request.delete.obj_paths:
            result = resp.body.response.delete_resp.deleted_obj_results.add(requested_path=path)
            failure = result.oper_status.oper_failure
            failure.err_code, failure.err_msg = 7002, "Request denied"

    monkeypatch.setattr(quick, "_delete", refuse)
    monkeypatch.setattr("hubctl.changes.time", ticking())
    before = dict(quick.data)
    plan = json.loads(hubctl("--json", "portmap", "delete", "1").out)["plan_id"]
    ended = hubctl("portmap", "delete", "1", "--apply", "--plan", plan)
    assert ended.code == 1
    assert "Request denied" in ended.err  # the hub's own reason
    assert "Done" not in ended.out
    assert ROW + "InternalClient" in quick.data
    assert quick.data == before  # and nothing else was done to make up for it


def test_an_error_about_instances_is_an_error_not_an_empty_list(
    quick: FakeAgent, hubctl: Hubctl, monkeypatch: pytest.MonkeyPatch
) -> None:
    answer = quick._answer

    def refuse(msg: usp.Msg, visible: dict[str, str]) -> usp.Msg:
        resp = answer(msg, visible)
        for asked in resp.body.response.get_instances_resp.req_path_results:
            asked.err_code, asked.err_msg = INVALID_PATH, "Invalid path"
        return resp

    monkeypatch.setattr(quick, "_answer", refuse)
    ended = hubctl("instances", "Device.Nope.")
    assert ended.code == 1
    assert "Invalid path" in ended.err
    assert "Device.Nope." in ended.err


# -- files that are kept, and files that can't be read ----------------------------------


def test_audit_init_leaves_an_existing_policy_alone_unless_forced(
    quick: FakeAgent, hubctl: Hubctl, isolated_config: Path
) -> None:
    assert hubctl("audit", "--init").code == 0
    policy = isolated_config / "policy.toml"
    mine = policy.read_bytes() + b'\n# my own\n[[forward]]\nproto = "TCP"\nport = 8443\nto = "192.168.1.20"\n'
    policy.write_bytes(mine)
    refused = hubctl("audit", "--init")
    assert refused.code == 1
    assert "--force" in refused.err
    assert policy.read_bytes() == mine
    assert sorted(p.name for p in isolated_config.iterdir() if p.is_file()) == ["policy.toml"]

    assert hubctl("audit", "--init", "--force").code == 0
    assert b"8443" not in policy.read_bytes()  # written afresh from the hub
    assert (isolated_config / "policy.toml.bak").read_bytes() == mine


PLEX = '[[forward]]\nproto = "TCP"\nport = 32400\nto = "192.168.1.10"\n'


@pytest.mark.parametrize(
    ("policy", "named"),
    [
        (PLEX + '[[forward]]\nproto = "ICMP"\nport = 8443\nto = "192.168.1.20"\n', "forward #2: proto must"),
        (PLEX + '[[forward]]\nport = 8443\nto = "192.168.1.20"\n', "forward #2: proto must"),
        ("forward = [5]\n", "forward #1 must be a table"),
        ("portmap = true\n", "[portmap] must be a table"),
    ],
)
def test_a_mistake_in_the_policy_is_refused_by_the_name_of_the_entry(
    quick: FakeAgent, hubctl: Hubctl, isolated_config: Path, policy: str, named: str
) -> None:
    isolated_config.mkdir()
    (isolated_config / "policy.toml").write_text(policy, encoding="utf-8")
    ended = hubctl("audit")
    assert ended.code == 1
    assert named in ended.err
    assert "policy.toml" in ended.err


@pytest.mark.parametrize("params", [{"Device.UPnP.Device.Enable": 1}, ["Device.UPnP.Device.Enable"]])
def test_a_snapshot_whose_values_are_not_text_is_refused(
    quick: FakeAgent, hubctl: Hubctl, tmp_path: Path, params: object
) -> None:
    saved = _dump(hubctl, tmp_path / "hub.json")
    damaged = {**json.loads(saved.read_text(encoding="utf-8")), "params": params}
    saved.write_text(json.dumps(damaged), encoding="utf-8")
    for command in (["diff", str(saved), str(saved)], ["restore", str(saved)]):
        ended = hubctl(*command)
        assert ended.code == 1, command
        assert "hub.json" in ended.err


def test_a_known_devices_file_that_holds_a_list_is_refused(hubctl: Hubctl, isolated_config: Path) -> None:
    isolated_config.mkdir()
    damaged = json.dumps({"format": known.FORMAT, "devices": [LAPTOP]})
    known.path().write_text(damaged, encoding="utf-8")
    for command in (["known", "list"], ["known", "add", STRANGER], ["known", "forget", LAPTOP]):
        ended = hubctl(*command)
        assert ended.code == 1, command
        assert known.path().name in ended.err
    assert known.path().read_text(encoding="utf-8") == damaged


def test_only_a_mac_address_can_be_made_known(hubctl: Hubctl) -> None:
    assert hubctl("known", "add", "not-a-mac").code == 5
    assert not known.path().exists()


@pytest.mark.parametrize("mac", [STRANGER, "not-a-mac"])
def test_a_device_that_is_not_known_cannot_be_forgotten(hubctl: Hubctl, mac: str) -> None:
    known.save({LAPTOP: known.KnownDevice(LAPTOP, "laptop", "")})
    before = known.path().read_bytes()
    assert hubctl("known", "forget", mac).code == 5
    assert known.path().read_bytes() == before


def test_a_file_that_can_not_be_replaced_is_an_error_and_the_old_one_stays(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Giving up without a word would pass for a file that was written."""
    target = tmp_path / "x.json"
    files.write_text(target, "old")

    def busy(*paths: object) -> None:
        raise PermissionError(13, "The process cannot access the file")

    monkeypatch.setattr(files, "time", Clock(), raising=False)
    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", busy)
        with pytest.raises(PermissionError):
            files.write_text(target, "new")
    assert target.read_text(encoding="utf-8") == "old"
    assert [p.name for p in tmp_path.iterdir()] == ["x.json"]


# -- restore ----------------------------------------------------------------------------


def test_restore_refuses_while_the_hub_lists_no_wifi_access_points(
    quick: FakeAgent, hubctl: Hubctl, tmp_path: Path
) -> None:
    """The hub does that now and then. A plan made then would hold half of each switch."""
    saved = _dump(hubctl, tmp_path / "hub.json")
    quick.data["Device.WiFi.SSID.2.Enable"] = "1"
    assert hubctl("restore", str(saved), "--only", "wifi").code == 0  # there is something to put back
    _without(quick, ".AccessPoint.")
    refused = hubctl("restore", str(saved), "--only", "wifi")
    assert refused.code == 5
    assert refused.out == ""  # no plan


def test_restore_refuses_to_add_a_forward_back_while_the_hub_shows_no_wan_interface(
    quick: FakeAgent, hubctl: Hubctl, tmp_path: Path
) -> None:
    saved = _dump(hubctl, tmp_path / "hub.json")
    _without(quick, ROW)
    assert hubctl("restore", str(saved), "--only", "portmap").code == 0
    _without(quick, "Device.IP.Interface.3.")
    refused = hubctl("restore", str(saved), "--only", "portmap")
    assert refused.code == 5
    assert refused.out == ""


@pytest.mark.parametrize("only", ["nonsense", "wifi,nonsense"])
def test_restore_refuses_a_part_it_does_not_know(
    quick: FakeAgent, hubctl: Hubctl, tmp_path: Path, only: str
) -> None:
    saved = _dump(hubctl, tmp_path / "hub.json")
    assert hubctl("restore", str(saved), "--only", only).code == 5


def test_restore_refuses_a_snapshot_with_nothing_in_it_to_restore(
    quick: FakeAgent, hubctl: Hubctl, tmp_path: Path
) -> None:
    saved = _dump(hubctl, tmp_path / "info.json", "--path", "Device.DeviceInfo.")
    assert hubctl("restore", str(saved)).code == 5  # not "the hub is already like that"


# -- logging in -------------------------------------------------------------------------


def test_a_blank_password_is_not_tried_on_the_hub_or_stored(
    quick: FakeAgent, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The hub counts wrong passwords, and a stored blank would pass for being logged in."""
    tried: list[str | None] = []
    stored: list[str] = []

    def counting(
        host: str, context: object, *, password: str | None = None, timeout: float = 30
    ) -> DirectHub:
        tried.append(password)
        return DirectHub(quick)

    monkeypatch.setattr(cli, "open_hub", counting)
    monkeypatch.setattr(credentials, "set_password", lambda host, password: stored.append(password))
    result = CliRunner().invoke(cli.app, ["login"], input="   \n")
    assert result.exit_code != 0
    assert (tried, stored) == ([], [])


def test_watch_stops_at_a_refused_login_and_does_not_try_again(
    quick: FakeAgent, hubctl: Hubctl, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It reconnects by itself when the connection is lost. A password tried over and over locks the hub."""
    tried: list[str | None] = []

    def refused(host: str, context: object, *, password: str | None = None, timeout: float = 30) -> NoReturn:
        tried.append(password)
        raise AuthenticationFailed("the hub refused the admin login")

    monkeypatch.setattr(cli, "open_hub", refused)
    monkeypatch.setattr("hubctl.cli.time", Clock())
    assert hubctl("watch", "--count", "3").code == 3
    assert tried == ["secret"]


# -- notifications ----------------------------------------------------------------------


@contextmanager
def _webhook(status: int) -> Iterator[tuple[str, list[str]]]:
    """A local web server that answers every POST with ``status``: its URL and the paths asked for."""
    asked: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            asked.append(self.path)
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(status)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *args: Any) -> None:
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/hook", asked
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)


@pytest.mark.parametrize(("status", "code"), [(200, 0), (500, 1)])
def test_notify_test_fails_when_the_webhook_does(
    hubctl: Hubctl, monkeypatch: pytest.MonkeyPatch, status: int, code: int
) -> None:
    for name in ("HUBCTL_WEBHOOK", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("NO_PROXY", "*")
    with _webhook(status) as (url, asked):
        assert hubctl("notify-test", "--webhook", url).code == code
    assert asked == ["/hook"]


def test_notify_test_with_nowhere_to_send_to_is_a_usage_error(
    hubctl: Hubctl, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("HUBCTL_WEBHOOK", raising=False)
    assert hubctl("notify-test").code == 2


@pytest.mark.parametrize("platform", ["win32", "darwin", "linux"])
def test_a_toast_whose_helper_fails_counts_as_failed(platform: str) -> None:
    def failing(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        return subprocess.CompletedProcess(command, 1, b"", b"it broke\n")

    failures: list[str] = []
    notifier = notify.Notifier(
        [notify.Toast(platform=platform, run=failing)], hub="hub", on_error=failures.append
    )
    notifier.add(Event("device-new", "new device: phone"))
    notifier.flush()
    assert len(failures) == 1


def test_toasts_on_linux_without_notify_send_are_refused_at_the_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(shutil, "which", lambda name: None)
    with pytest.raises(ValueError, match="notify-send"):
        notify.Toast(platform="linux")


@pytest.mark.parametrize("kinds", ["", " , "])
def test_notifying_about_no_kind_of_event_is_refused(kinds: str) -> None:
    """It would run for weeks and never send a thing."""
    with pytest.raises(ValueError, match="kind"):
        notify.parse_kinds(kinds)


# -- the version ------------------------------------------------------------------------


def test_the_version_is_printed_without_a_command_or_a_hub(hubctl: Hubctl) -> None:
    ended = hubctl("--version")
    assert (ended.code, ended.out.strip()) == (0, f"hubctl {__version__}")
