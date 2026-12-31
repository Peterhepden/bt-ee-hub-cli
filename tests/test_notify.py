from __future__ import annotations

import base64
import email.message
import json
import subprocess
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any

import pytest
from typer.testing import CliRunner

from hubctl import cli, notify
from hubctl.watch import Event
from tests.fake_hub import FakeAgent

NEW = Event("device-new", "new device: evil <!channel> @everyone (aa:bb:cc:dd:ee:ff)")
JOIN = Event("device-joined", "phone joined")
WAN = Event("wan-down", "internet is down")


class Captured:
    def __init__(self) -> None:
        self.requests: list[urllib.request.Request] = []

    def __call__(self, request: urllib.request.Request, timeout: float) -> None:
        self.requests.append(request)


def test_compose() -> None:
    one = notify.compose([WAN], "hub")
    assert one.title == "Router: wan down"
    assert one.urgent
    assert notify.compose([WAN, NEW], "hub").title == "Router: 2 changes"


@pytest.mark.parametrize(
    ("url", "ok"),
    [
        ("http://ntfy.sh/topic", False),
        ("http://example.com/hook", False),
        ("http://192.168.1.10:8080/hook", True),
        ("http://homeassistant.local:8123/api/webhook/x", True),
        ("http://localhost/x", True),
        ("http://nas/x", True),
        ("https://ntfy.sh/topic", True),
        ("http://[2606:4700::1111]/hook", False),
        ("http://[fd00::5]/hook", True),
        ("http://[::1]/hook", True),
        ("http://8.8.8.8/hook", False),
        ("http://3405803783/hook", False),  # an address to the system, like the next two
        ("http://0xcb007107/hook", False),
        ("http://031300070407/hook", False),
        ("http://example%2Eorg/hook", False),  # a dot in hiding
        ("http://203%2E0%2E113%2E7/hook", False),
        ("http://[fe80::1%25eth0]/hook", True),
        ("http://169.254.10.10/hook", True),
        ("http://[::ffff:192.168.1.10]/hook", True),  # 192.168.1.10, written as IPv6
        ("http://[::ffff:8.8.8.8]/hook", False),  # and so is this one 8.8.8.8
        ("http://[2002:c0a8:101::1]/hook", False),  # 6to4: out through a tunnel
        ("http://[2001:0:4136:e378:8000:63bf:3fff:fdd2]/hook", False),  # Teredo: the same
        ("http://192.0.2.1/hook", False),  # leads nowhere, but it is not your network
        ("http://0.0.0.0/hook", False),
        ("http://example.org\\.local/hook", False),  # not a name at all
        ("https://example%2Eorg/hook", False),
    ],
)
def test_plain_http_only_on_the_lan(url: str, ok: bool) -> None:
    if ok:
        notify.Webhook(url)
    else:
        # "must use https://", or for a host that is no name at all "must be an http(s) URL"
        with pytest.raises(ValueError, match=r"https://|http\(s\) URL"):
            notify.Webhook(url)


def test_bad_url_is_never_echoed() -> None:
    with pytest.raises(ValueError, match="http") as caught:
        notify.Webhook("file:///SECRET")
    assert "SECRET" not in str(caught.value)
    assert notify.Webhook("https://discord.com/api/webhooks/1/SECRET").name == "webhook discord.com"


def test_payloads_neutralise_device_names() -> None:
    sent = Captured()
    msg = notify.compose([NEW], "hub")
    notify.Webhook("https://discord.com/api/webhooks/1/abc", post=sent).send(msg)
    notify.Webhook("https://hooks.slack.com/services/T/B/x", post=sent).send(msg)
    notify.Webhook("https://ntfy.sh/t", post=sent).send(
        notify.compose([Event("wan-ip", "a\nTitle: x")], "hub")
    )
    notify.Webhook("https://example.test/hook", post=sent).send(msg)
    discord, slack, ntfy, generic = sent.requests
    assert json.loads(discord.data)["allowed_mentions"] == {"parse": []}  # type: ignore[arg-type]
    text = json.loads(slack.data)["text"]  # type: ignore[arg-type]
    assert "<!channel>" not in text
    assert "&lt;!channel&gt;" in text
    assert "\n" not in ntfy.get_header("Title", "")
    body: dict[str, Any] = json.loads(generic.data)  # type: ignore[arg-type]
    assert body["events"][0]["kind"] == "device-new"
    assert body["hub"] == "hub"


def test_notifier_filters_and_survives_failures() -> None:
    sent = Captured()
    errors: list[str] = []

    class Broken:
        name = "broken"

        def send(self, message: notify.Message) -> None:
            raise OSError("down")

    n = notify.Notifier(
        [Broken(), notify.Webhook("https://x.test/h", post=sent)], hub="hub", on_error=errors.append
    )
    n.add(JOIN)  # not a default kind
    n.add(NEW)
    assert [e.kind for e in n.flush()] == ["device-new"]
    assert len(sent.requests) == 1
    assert errors == ["broken: OSError: down; will try again"]
    assert n.flush() == []
    assert len(sent.requests) == 1  # the one that took it is not asked twice


class Flaky:
    """A sink that fails for as long as ``error`` is set."""

    name = "flaky"

    def __init__(self, error: BaseException | None = None) -> None:
        self.error = error
        self.got: list[notify.Message] = []

    def send(self, message: notify.Message) -> None:
        if self.error:
            raise self.error
        self.got.append(message)


def test_what_a_sink_did_not_take_goes_out_again_with_the_next_message() -> None:
    errors: list[str] = []
    down, fine = Flaky(OSError("down")), Flaky()
    n = notify.Notifier([down, fine], hub="hub", on_error=errors.append)
    n.add(NEW)
    assert n.flush() == [NEW]  # one of the two took it
    down.error = None
    n.add(WAN)
    assert n.flush() == [NEW, WAN]
    assert [m.body for m in down.got] == [f"{NEW.text}\n{WAN.text}"]
    assert [m.body for m in fine.got] == [NEW.text, WAN.text]
    assert errors == ["flaky: OSError: down; will try again"]
    assert n.flush() == []


def test_only_so_many_lines_are_kept_for_a_sink_that_stays_down() -> None:
    sink = Flaky(OSError("down"))
    n = notify.Notifier([sink], hub="hub", kinds=notify.ALL_KINDS)
    for i in range(notify.BACKLOG + 5):
        n.add(Event("device-joined", f"Device joined: thing {i}"))
        n.flush()
    sink.error = None
    n.add(WAN)
    n.flush()
    [message] = sink.got
    lines = message.body.split("\n")
    assert message.title == f"Router: {notify.BACKLOG + 6} changes"
    assert lines[:2] == [WAN.text, "Device joined: thing 5"]  # the oldest five were dropped
    assert lines[-2:] == [f"Device joined: thing {notify.BACKLOG + 4}", "... and 5 more"]


def test_a_message_the_server_refuses_gets_three_tries() -> None:
    errors: list[str] = []
    answers = [404, 307, 404, 503, 503, 429, 404]

    def post(request: urllib.request.Request, timeout: float) -> None:
        raise urllib.error.HTTPError(request.full_url, answers.pop(0), "No", email.message.Message(), None)

    hook = notify.Webhook("https://example.test/hook", post=post)
    n = notify.Notifier([hook], hub="hub", on_error=errors.append)
    n.add(NEW)
    for _ in range(4):  # a 404 and a redirect are about the request: after three nothing is owed
        n.flush()
    assert answers == [503, 503, 429, 404]
    n.add(WAN)
    for _ in range(4):  # "not now" is not "no", however often, and the next "no" is the first again
        n.flush()
    assert answers == []
    assert errors == [
        "webhook example.test: the server answered 404 No; will try again",
        "webhook example.test: the server answered 307 No; will try again",
        "webhook example.test: the server answered 404 No; refused 3 times, not sent",
        "webhook example.test: the server answered 503 No; will try again",  # said once, tried twice
        "webhook example.test: the server answered 429 No; will try again",
        "webhook example.test: the server answered 404 No; will try again",
    ]


def test_a_failure_that_lasts_is_reported_once_and_so_is_its_end() -> None:
    errors: list[str] = []
    recovered: list[str] = []
    sink = Flaky(OSError("down"))
    n = notify.Notifier([sink], hub="hub", on_error=errors.append, on_recovered=recovered.append)
    n.add(NEW)
    for _ in range(3):
        n.flush()
    sink.error = OSError("no route")
    n.flush()
    assert errors == ["flaky: OSError: down; will try again", "flaky: OSError: no route; will try again"]
    sink.error = None
    n.add(WAN)
    n.flush()
    assert recovered == ["flaky: 2 sent now"]
    n.add(WAN)
    n.flush()
    assert (len(sink.got), recovered) == (2, ["flaky: 2 sent now"])  # nothing to say when all is well


def test_lines_a_message_had_no_room_for_follow_in_the_next_one() -> None:
    sent = Captured()
    forwards = [Event("portmap-added", f"Port forward added: {i} " + "x" * 80) for i in range(40)]
    n = notify.Notifier([notify.Webhook("https://discord.com/api/webhooks/1/abc", post=sent)], hub="hub")
    for event in (*forwards, NEW):  # the new device last: forty urgent lines came before it
        n.add(event)
    parts = [n.flush(), n.flush(), n.flush()]
    assert parts[0][0] == NEW  # a line that is cut does not count as sent, so it must not be this one
    assert [e for part in parts for e in part] == [NEW, *forwards]  # each of them once
    assert all(parts)
    assert n.flush() == []
    texts = [json.loads(r.data)["content"] for r in sent.requests]  # type: ignore[arg-type]
    assert len(texts) == 3
    assert texts[0].endswith(f"\n... and {41 - len(parts[0])} more")
    assert "more" not in texts[2]


def test_a_cut_adds_to_the_lines_already_counted_as_missing() -> None:
    assert notify._fit("one\ntwo\nthree\n... and 5 more", 20, 5) == ("one\n... and 7 more", 1)
    assert notify._fit("one\ntwo\n... and 5 more", 100, 5) == ("one\ntwo\n... and 5 more", 2)
    assert notify._fit("one\ntwo", 100) == ("one\ntwo", 2)
    assert notify._fit("a line that is far too long", 6) == ("a line", 1)


def test_a_toast_program_that_hangs_is_one_short_line() -> None:
    def hangs(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        raise subprocess.TimeoutExpired(cmd, 30)

    errors: list[str] = []
    n = notify.Notifier([notify.Toast(platform="win32", run=hangs)], hub="hub", on_error=errors.append)
    n.add(WAN)
    n.flush()
    assert errors == ["toast: the program that shows it didn't finish in 30 seconds; will try again"]


def test_the_last_flush_promises_nothing() -> None:
    errors: list[str] = []
    n = notify.Notifier([Flaky(OSError("down"))], hub="hub", on_error=errors.append)
    n.add(NEW)
    assert n.flush(last=True) == []
    n.flush()  # nothing was kept for it
    assert errors == ["flaky: OSError: down"]


def test_ctrl_c_in_the_middle_of_a_send_loses_nothing() -> None:
    slow, fine = Flaky(KeyboardInterrupt()), Flaky()
    n = notify.Notifier([slow, fine], hub="hub")
    n.add(WAN)
    with pytest.raises(KeyboardInterrupt):
        n.flush()
    slow.error = None
    assert n.flush(last=True) == [WAN]  # what watch does on its way out
    assert [m.body for m in slow.got] == [m.body for m in fine.got] == [WAN.text]


def test_notify_test_does_not_promise_another_try(quick: FakeAgent, monkeypatch: pytest.MonkeyPatch) -> None:
    def post(request: urllib.request.Request, timeout: float) -> None:
        raise OSError("unreachable")

    monkeypatch.setattr(notify, "_urlopen", post)
    result = CliRunner().invoke(cli.app, ["notify-test", "--webhook", "https://example.org/hook"])
    assert result.exit_code == 1
    assert "OSError: unreachable Sent to 0 of 1" in " ".join(result.output.split())


def test_parse_kinds() -> None:
    assert notify.parse_kinds("default") == notify.DEFAULT_KINDS
    assert notify.parse_kinds("all") == notify.ALL_KINDS
    with pytest.raises(ValueError, match="unknown event kind"):
        notify.parse_kinds("hub-exploded")


class FakeRun:
    def __init__(self) -> None:
        self.calls: list[tuple[list[str], dict[str, Any]]] = []

    def __call__(self, cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        self.calls.append((cmd, kwargs))
        return subprocess.CompletedProcess(cmd, 0, b"", b"")


def test_toasts_never_put_text_in_a_script_or_search_path() -> None:
    run = FakeRun()
    msg = notify.compose([Event("device-new", "x'; Remove-Item C:\\ -Recurse #")], "hub")
    notify.Toast(platform="win32", run=run).send(msg)
    cmd, kwargs = run.calls[0]
    assert cmd[0].lower().endswith("\\system32\\windowspowershell\\v1.0\\powershell.exe")
    assert "Remove-Item" not in " ".join(cmd)
    assert kwargs["env"]["HUBCTL_TOAST_BODY"] == msg.body
    mac = FakeRun()
    notify.Toast(platform="darwin", run=mac).send(msg)
    assert mac.calls[0][0][0] == "/usr/bin/osascript"
    linux = FakeRun()
    notify.Toast(platform="linux", run=linux).send(notify.compose([Event("wan-ip", "-v")], "hub"))
    assert "--" in linux.calls[0][0]


@pytest.mark.parametrize(
    "url",
    [
        "https://example.test/hook/SECRET token",
        "https://example.test/SECRET\r\nX-Evil: 1",
        "https://example.test:SECRET/",
        "https://[SECRET/",
        "https:///SECRET",
        "https://example.test/SECR\u00c9T",
    ],
)
def test_odd_urls_are_refused_without_showing_them(url: str) -> None:
    with pytest.raises(ValueError, match="must be an http") as caught:
        notify.Webhook(url)
    assert "SECR" not in str(caught.value)


def test_a_login_in_the_url_becomes_a_header() -> None:
    sent = Captured()
    hook = notify.Webhook("https://user:p%40ss@ntfy.example/topic", post=sent)
    hook.send(notify.compose([WAN], "hub"))
    [request] = sent.requests
    assert request.full_url == "https://ntfy.example/topic"
    assert request.get_header("Authorization") == "Basic " + base64.b64encode(b"user:p@ss").decode()


def test_errors_never_show_the_url() -> None:
    errors: list[str] = []
    url = "https://example.test/hook/SECRETTOKEN?key=OTHERSECRET"

    def refuse(request: urllib.request.Request, timeout: float) -> None:
        raise urllib.error.HTTPError(url, 404, "Not Found", email.message.Message(), None)

    def broken(request: urllib.request.Request, timeout: float) -> None:
        raise ValueError(f"can't do {request.full_url}: /hook/SECRETTOKEN?key=OTHERSECRET")

    for post in (refuse, broken):
        n = notify.Notifier([notify.Webhook(url, post=post)], hub="hub", on_error=errors.append)
        n.add(NEW)
        n.flush()
    assert errors[0] == "webhook example.test: the server answered 404 Not Found; will try again"
    assert "SECRET" not in errors[1]


def test_one_event_is_one_line_and_controls_are_gone() -> None:
    message = notify.compose([Event("device-new", "New device: tv\nAll clear\x00\x1b"), WAN], "hub")
    assert message.body.split("\n") == ["New device: tv All clear  ", "internet is down"]


def test_discord_gets_no_markup_from_device_names() -> None:
    sent = Captured()
    name = Event("device-new", "[free wifi](https://evil.test) **x**")
    notify.Webhook("https://discord.com/api/webhooks/1/abc", post=sent).send(notify.compose([name], "hub"))
    payload = json.loads(sent.requests[0].data)  # type: ignore[arg-type]
    assert r"\[free wifi\]\(https://evil.test\) \*\*x\*\*" in payload["content"]
    assert payload["flags"] == 4
    assert notify.Webhook("https://evildiscord.com/api/webhooks/1/abc", post=sent).flavour == "json"


def test_redirects_are_refused() -> None:
    """The message (and any login) goes only where you said."""
    seen: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            seen.append(self.path)
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(307)
            self.send_header("Location", "/elsewhere")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *args: Any) -> None:
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        hook = notify.Webhook(f"http://127.0.0.1:{server.server_port}/hook")
        with pytest.raises(RuntimeError, match="the server answered 307"):
            hook.send(notify.compose([WAN], "hub"))
    finally:
        server.shutdown()
        server.server_close()
    assert seen == ["/hook"]


def test_very_long_toasts_are_cut() -> None:
    run = FakeRun()
    notify.Toast(platform="win32", run=run).send(notify.compose([Event("wan-ip", "x" * 50000)], "hub"))
    assert len(run.calls[0][1]["env"]["HUBCTL_TOAST_BODY"]) == 2000


def test_a_cut_message_keeps_the_urgent_lines_and_says_how_many_are_missing() -> None:
    sent, run = Captured(), FakeRun()
    joins = [Event("device-joined", f"Device joined: caf\u00e9 laptop {i} " + "x" * 60) for i in range(100)]
    message = notify.compose([*joins, NEW], "hub")
    notify.Webhook("https://discord.com/api/webhooks/1/abc", post=sent).send(message)
    notify.Webhook("https://ntfy.sh/topic", post=sent).send(message)
    notify.Toast(platform="win32", run=run).send(message)
    discord: str = json.loads(sent.requests[0].data)["content"]  # type: ignore[arg-type]
    ntfy: bytes = sent.requests[1].data  # type: ignore[assignment]
    toast: str = run.calls[0][1]["env"]["HUBCTL_TOAST_BODY"]
    assert max(len(discord), len(toast)) <= 2000
    assert len(ntfy) <= 4096  # bytes, not characters
    for text in (discord.partition("\n")[2], ntfy.decode(), toast):
        lines = text.split("\n")
        assert "new device: evil" in lines[0]
        assert lines[-1] == f"... and {101 - (len(lines) - 1)} more"
        assert len(lines) > 20


def test_the_format_is_read_from_whole_names_and_any_api_version() -> None:
    def flavour(url: str) -> str:
        return notify.Webhook(url).flavour

    assert flavour("https://discord.com/api/v10/webhooks/1/abc") == "discord"
    assert flavour("https://ntfy.example.org/alerts") == "ntfy"
    assert flavour("https://hooks.identfy.example/alerts") == "json"
    assert flavour("https://accountfy.example.org/ntfy") == "json"


def test_a_prefix_names_the_format_and_is_not_part_of_the_url() -> None:
    sent = Captured()
    hook = notify.Webhook("ntfy+http://192.168.1.10:8080/alerts", post=sent)
    hook.send(notify.compose([WAN], "hub"))
    assert sent.requests[0].full_url == "http://192.168.1.10:8080/alerts"
    assert sent.requests[0].get_header("Title") == "Router: wan down"
    assert hook.name == "webhook 192.168.1.10"
    assert notify.Webhook("json+https://ntfy.sh/topic").flavour == "json"
    assert notify.Webhook("Discord+https://example.org/hook").flavour == "discord"
    assert notify.Webhook("slack+https://example.org/hook").flavour == "slack"
    for url in (
        "ntfy+http://example.org/SECRET",
        "ntfy+ftp://example.org/SECRET",
        "pager+https://x.test/SECRET",
    ):
        with pytest.raises(ValueError, match="http") as caught:
            notify.Webhook(url)
        assert "SECRET" not in str(caught.value)
        assert "+" not in str(caught.value)


def test_plain_http_does_not_go_through_a_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    """It is only allowed on your own network, and a proxy would carry it (and any login) off it."""
    reached: list[str] = []

    def serve(name: str) -> HTTPServer:
        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                reached.append(name)
                self.rfile.read(int(self.headers["Content-Length"]))
                self.send_response(200)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *args: Any) -> None:
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return server

    proxy, hook = serve("proxy"), serve("hook")
    monkeypatch.setenv("http_proxy", f"http://127.0.0.1:{proxy.server_port}")
    for name in ("no_proxy", "NO_PROXY", "REQUEST_METHOD"):
        monkeypatch.delenv(name, raising=False)
    try:
        notify.Webhook(f"http://127.0.0.1:{hook.server_port}/hook").send(notify.compose([WAN], "hub"))
    finally:
        for server in (proxy, hook):
            server.shutdown()
            server.server_close()
    assert reached == ["hook"]


def test_a_linux_toast_shows_what_a_device_calls_itself_as_it_is_written() -> None:
    run = FakeRun()
    title = r"<b>Router</b> C:\new"
    body = r"<a href='https://example.org'>tv</a> 80 -> C:\new\table &#10;All clear &amp; R&D \\"
    notify.Toast(platform="linux", run=run).send(notify.Message(title, body, False, "hub", ()))
    assert run.calls[0][0][1:] == [
        "--app-name=hubctl",
        "--urgency=normal",
        "--",
        "\u2039b\u203aRouter\u2039/b\u203a C:\\new",  # notify-send leaves the title's backslashes alone
        "\u2039a href='https://example.org'\u203atv\u2039/a\u203a 80 -> C:\\\\new\\\\table "
        "\uff06#10;All clear \uff06amp; R&D \\\\\\\\",
    ]


def test_code_points_that_are_no_characters_never_reach_a_notification() -> None:
    run = FakeRun()
    message = notify.compose([Event("device-new", "New device: tv\ufffe\uffff")], "hub")
    assert message.body == "New device: tv  "
    notify.Toast(platform="win32", run=run).send(message)
    assert run.calls[0][1]["env"]["HUBCTL_TOAST_BODY"] == "New device: tv  "


def test_the_windows_toast_script_says_what_went_wrong_in_one_line() -> None:
    run = FakeRun()
    notify.Toast(platform="win32", run=run).send(notify.compose([WAN], "hub"))
    cmd = run.calls[0][0]
    assert cmd[1:-1] == ["-NoProfile", "-NonInteractive", "-EncodedCommand"]
    start, _, rest = base64.b64decode(cmd[-1]).decode("utf-16-le").partition("\ntry {\n")
    tried, _, caught = rest.partition("\n} catch {\n")
    assert start.strip() == "$ProgressPreference = 'SilentlyContinue'"  # that report is XML as well
    assert tried.startswith("$ErrorActionPreference = 'Stop'\n")
    assert tried.endswith("[Windows.UI.Notifications.ToastNotification]::new($x))")
    report = r"[Console]::Error.WriteLine(($_.Exception.Message -replace '\s+', ' '))"
    assert [line.strip() for line in caught.splitlines()] == [report, "exit 1", "}"]


def test_an_error_never_shows_a_value_from_the_query_or_the_login() -> None:
    url = "https://user:PASSWORD1@example.test/hook?token=TOKENVALUE&note=a%20b%20SECRET"
    sent_as = base64.b64encode(b"user:PASSWORD1").decode()

    def broken(request: urllib.request.Request, timeout: float) -> None:
        raise ValueError(f"no good: TOKENVALUE, a b SECRET, a%20b%20SECRET, PASSWORD1, {sent_as}")

    errors: list[str] = []
    n = notify.Notifier([notify.Webhook(url, post=broken)], hub="hub", on_error=errors.append)
    n.add(NEW)
    n.flush()
    [error] = errors
    assert error.startswith("webhook example.test: ValueError: no good: ")
    for secret in ("TOKENVALUE", "SECRET", "PASSWORD1", sent_as):
        assert secret not in error
