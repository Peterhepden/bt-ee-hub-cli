"""Notifications from `hubctl watch`: desktop toasts and webhooks (phone push, chat).

Events found in one poll are sent together as one notification: new devices
first, then the other urgent ones. A failed notification is reported and never
stops the watch: what was not taken is sent again after the next poll, with
whatever is new by then. Lines that did not fit into a message follow in the
next one. A message the server itself refuses (a 404, say) gets three tries.

Webhook formats, picked from the URL:

* Discord (``discord.com/api/webhooks/...``): ``{"content": ...}``, with
  mentions and previews switched off and formatting escaped, so a device name
  can't ping ``@everyone`` or pose as a link
* Slack (``hooks.slack.com/...``): ``{"text": ...}``, with ``<``, ``>`` and ``&``
  escaped so a device name can't become ``<!channel>`` or a link
* ntfy (``ntfy`` as one part of the host name: ``ntfy.sh``, ``ntfy.example.org``):
  the text, with ``Title``, ``Priority`` and ``Tags`` headers
* anything else: JSON with ``title``, ``message``, ``urgent``, ``hub`` and ``events``

Where the URL doesn't show it, a prefix names the format:
``ntfy+http://192.168.1.10:8080/alerts`` (or ``discord+``, ``slack+``, ``json+``).

Webhook URLs must be ``https://``, except to an address on your own network
(a private, loopback or link-local IP address, a name without a dot such as
``localhost``, or a ``.local``/``.lan``/``.home.arpa``/``.internal`` name).
Redirects are refused, so the message can't be sent on somewhere else. A
``user:password@`` in the URL is sent as a proper login header. The URL is
never printed, not even in an error: it usually contains a secret token.

Names chosen by devices are cleaned first: one event is always one line, and
control characters can't break a notification or hide it.
"""

from __future__ import annotations

import base64
import ipaddress
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import urllib.error
import urllib.request
from collections.abc import Callable, Iterable, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import PureWindowsPath
from typing import Any, Protocol
from urllib.parse import unquote, urlsplit, urlunsplit

from hubctl.text import clean
from hubctl.watch import Event

#: Kinds that notify by default. Ordinary joins and leaves are left out: they're constant.
DEFAULT_KINDS = frozenset(
    {
        "device-new",
        "wan-down",
        "wan-up",
        "wan-ip",
        "portmap-added",
        "portmap-removed",
        "portmap-changed",
        "pinhole-added",
        "upnp",
    }
)
ALL_KINDS = DEFAULT_KINDS | {"device-joined", "device-left", "device-moved", "pinhole-removed"}
_URGENT = frozenset({"device-new", "wan-down", "portmap-added", "pinhole-added", "upnp"})

#: Lines kept for a sink that isn't taking them. Beyond that the oldest are dropped.
BACKLOG = 200
#: Times in a row a sink may refuse what it was sent before those lines are given up.
TRIES = 3


@dataclass(frozen=True)
class Message:
    title: str
    body: str
    urgent: bool
    hub: str
    events: tuple[Event, ...]
    more: int = 0  # changes that are not in ``events``: the last line of ``body`` says how many


def compose(events: Sequence[Event], hub: str, more: int = 0) -> Message:
    """One message: new devices first, then the other urgent lines, then the rest.

    ``more`` changes are only counted, not listed.
    """
    # A new device is written down as reported once its line has gone out, so it must not be the
    # line a length limit cuts off. The order within each group stays.
    events = sorted(events, key=lambda e: (e.kind != "device-new", e.kind not in _URGENT))
    urgent = any(e.kind in _URGENT for e in events)
    if len(events) == 1 and not more:
        title = f"Router: {events[0].kind.replace('-', ' ')}"
    else:
        title = f"Router: {len(events) + more} changes"
    lines = [clean(e.text) for e in events]
    if more:
        lines.append(f"... and {more} more")
    return Message(title, "\n".join(lines), urgent, hub, tuple(events), more)


def _fit(text: str, limit: int, more: int = 0, *, utf8: bool = False) -> tuple[str, int]:
    """``text`` if it fits in ``limit`` characters (UTF-8 bytes with ``utf8``). Otherwise as many of
    its lines as do, and a last line that says how many are missing. With it, how many lines of
    ``text`` are in what comes back.

    ``more`` is the number the last line of ``text`` already says are missing; that line is not
    counted.
    """

    def size(part: str) -> int:
        return len(part.encode("utf-8")) if utf8 else len(part)

    lines = text.split("\n")
    if more:
        lines.pop()
    if size(text) <= limit:
        return text, len(lines)
    for keep in range(len(lines) - 1, 0, -1):
        short = "\n".join([*lines[:keep], f"... and {len(lines) - keep + more} more"])
        if size(short) <= limit:
            return short, keep
    # Not even the first line fits: as much of it as does.
    tail = f"\n... and {len(lines) - 1 + more} more" if len(lines) > 1 or more else ""
    room = limit - size(tail)
    first = lines[0].encode("utf-8")[:room].decode("utf-8", "ignore") if utf8 else lines[0][:room]
    return first + tail, 1


class Refused(RuntimeError):
    """The sink said no to this message itself: sending it again will mostly get the same answer."""


class Sink(Protocol):
    name: str

    def send(self, message: Message) -> int | None:
        """Send it. Returns how many of the message's events it had room to list (they are
        listed from the first on), or None for all of them."""


# ---------------------------------------------------------------- webhooks

Post = Callable[[urllib.request.Request, float], None]


class _NoRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None  # the 3xx answer then counts as an error


def _urlopen(request: urllib.request.Request, timeout: float) -> None:
    handlers: list[urllib.request.BaseHandler] = [_NoRedirects()]
    if request.type == "http":
        # Plain http is only allowed on your own network, so it doesn't leave it through a proxy either.
        handlers.append(urllib.request.ProxyHandler({}))
    with urllib.request.build_opener(*handlers).open(request, timeout=timeout) as resp:
        resp.read(65536)


def _is_number(host: str) -> bool:
    """True for ``3405803783``, ``0xcb007107`` and the like, which the system reads as an IPv4 address."""
    try:
        socket.inet_aton(host)
    except OSError:
        return False
    return True


# What counts as your own network for plain http. Python's `is_private` is far wider: it takes
# in addresses that lead out to the internet through a tunnel (6to4, Teredo) or wrap any IPv4
# address at all (::ffff:8.8.8.8).
_OWN_NETWORK = tuple(
    ipaddress.ip_network(block)
    for block in (
        "10.0.0.0/8",
        "172.16.0.0/12",
        "192.168.0.0/16",
        "127.0.0.0/8",
        "169.254.0.0/16",
        "::1/128",
        "fc00::/7",
        "fe80::/10",
    )
)


def _is_local(host: str) -> bool:
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        # A name: without a dot it can only be looked up on this network. Unless a dot is hidden
        # in it (%2E), or it is a number, which is an address anywhere.
        if "%" in host or _is_number(host):
            return False
        local = (".local", ".lan", ".home.arpa", ".internal")
        return "." not in host or host.endswith(local)
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped:
        addr = addr.ipv4_mapped  # ::ffff:192.168.1.10 is 192.168.1.10
    return any(addr in block for block in _OWN_NETWORK if block.version == addr.version)


def _discord_escape(text: str) -> str:
    return re.sub(r"([\\*_~`|>\[\]()#])", r"\\\1", text)


def _slack_escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


_FLAVOURS = ("discord", "slack", "ntfy", "json")


class Webhook:
    def __init__(self, url: str, *, timeout: float = 10.0, post: Post | None = None) -> None:
        url = url.strip()
        # "ntfy+http://192.168.1.10/alerts": the format, said outright.
        named, plus, rest = url.partition("+")
        self._flavour = named.lower() if plus and named.lower() in _FLAVOURS else None
        if self._flavour:
            url = rest
        bad = "the webhook must be an http(s) URL (the URL itself is not shown: it may be secret)"
        try:
            parts = urlsplit(url)
            host, _ = (parts.hostname or "").lower(), parts.port
        except ValueError:
            raise ValueError(bad) from None
        if parts.scheme not in ("http", "https") or not host or not re.fullmatch(r"[!-~]+", url):
            raise ValueError(bad)
        try:
            ipaddress.ip_address(host.partition("%")[0])  # an IPv6 address may name its interface
        except ValueError:
            # A name. Anything but these in it (a backslash, a hidden dot written %2E) and the
            # host that is checked here need not be the host the message goes to.
            if not re.fullmatch(r"[a-z0-9._-]+", host):
                raise ValueError(bad) from None
        self._login: str | None = None
        if parts.username is not None:
            pair = f"{unquote(parts.username)}:{unquote(parts.password or '')}"
            self._login = "Basic " + base64.b64encode(pair.encode("utf-8")).decode("ascii")
            url = urlunsplit(parts._replace(netloc=parts.netloc.rpartition("@")[2]))
        if parts.scheme == "http" and not _is_local(host):
            raise ValueError(
                f"webhook to {host} must use https:// (plain http is only allowed on your own network)"
            )
        self.url = url
        self.host = host
        self.path = parts.path
        self.timeout = timeout
        self._post = post or _urlopen
        self.name = f"webhook {self.host}"  # never print the full URL: it is often a secret

    @property
    def flavour(self) -> str:
        if self._flavour:
            return self._flavour
        discord = re.fullmatch(r"(.+\.)?discord(app)?\.com", self.host)
        if discord and re.match(r"/api/(v\d+/)?webhooks/", self.path):
            return "discord"
        if self.host == "hooks.slack.com":
            return "slack"
        if "ntfy" in self.host.split("."):
            return "ntfy"
        return "json"

    def _lines(self, message: Message) -> tuple[str, int]:
        """The message's lines as this format takes them, and how many of them that is."""
        flavour = self.flavour
        if flavour == "ntfy":
            # ntfy turns a longer message into an attached file.
            return _fit(message.body, 4096, message.more, utf8=True)
        if flavour == "discord":
            room = 2000 - len(f"**{message.title}**\n")  # Discord's limit
            return _fit(_discord_escape(message.body), room, message.more)
        text = _slack_escape(message.body) if flavour == "slack" else message.body
        return text, len(message.events)

    def request(self, message: Message) -> urllib.request.Request:
        headers = {"User-Agent": "hubctl"}
        if self._login:
            headers["Authorization"] = self._login
        flavour = self.flavour
        text, _ = self._lines(message)
        if flavour == "ntfy":
            data = text.encode("utf-8")
            headers.update(
                {
                    "Content-Type": "text/plain; charset=utf-8",
                    "Title": _header_safe(message.title),
                    "Priority": "high" if message.urgent else "default",
                    "Tags": "warning" if message.urgent else "globe_with_meridians",
                }
            )
        else:
            if flavour == "discord":
                payload: dict[str, object] = {
                    "content": f"**{message.title}**\n{text}",
                    "allowed_mentions": {"parse": []},
                    "flags": 4,  # no link previews
                }
            elif flavour == "slack":
                payload = {"text": f"*{_slack_escape(message.title)}*\n{text}"}
            else:
                payload = {
                    "title": message.title,
                    "message": message.body,
                    "urgent": message.urgent,
                    "hub": message.hub,
                    "events": [asdict(e) for e in message.events],
                }
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        return urllib.request.Request(self.url, data=data, headers=headers, method="POST")

    def send(self, message: Message) -> int:
        """Post it. Errors say what went wrong without the URL, which some of Python's own include."""
        try:
            self._post(self.request(message), self.timeout)
        except urllib.error.HTTPError as exc:
            text = f"the server answered {exc.code} {self._scrub(str(exc.reason))}"
            # A 5xx, a 408 or a 429 is about the server or the moment. Anything else is about
            # the request, and the same request mostly gets the same answer.
            later = exc.code >= 500 or exc.code in (408, 429)
            raise (RuntimeError if later else Refused)(text) from None
        except Exception as exc:
            raise RuntimeError(f"{type(exc).__name__}: {self._scrub(str(exc))}") from None
        return self._lines(message)[1]

    def _scrub(self, text: str) -> str:
        parts = urlsplit(self.url)
        secrets = [self.url, f"{parts.path}?{parts.query}", parts.path, parts.query, *parts.path.split("/")]
        for pair in parts.query.split("&"):  # ?token=abc: the value on its own as well
            secrets += [pair.partition("=")[2], unquote(pair.partition("=")[2])]
        if self._login:  # user:password, as it was written in the URL and as it is sent
            pair = base64.b64decode(self._login.removeprefix("Basic ")).decode("utf-8")
            secrets += [pair, pair.partition(":")[2], self._login.removeprefix("Basic ")]
        for secret in sorted((s for s in secrets if len(s) >= 4), key=len, reverse=True):
            text = text.replace(secret, "...")
        return text


def _header_safe(text: str) -> str:
    text = text.replace("\r", " ").replace("\n", " ")
    try:
        text.encode("latin-1")
    except UnicodeEncodeError:
        return "=?UTF-8?B?" + base64.b64encode(text.encode("utf-8")).decode("ascii") + "?="
    return text


# ---------------------------------------------------------------- desktop toasts

# Left to itself, PowerShell reports an error (and its own start-up progress) as a page of XML
# when its output is captured. So the script says what went wrong itself, in one line.
_WINDOWS_TOAST = r"""
$ProgressPreference = 'SilentlyContinue'
try {
$ErrorActionPreference = 'Stop'
[void][Windows.UI.Notifications.ToastNotificationManager,Windows.UI.Notifications,ContentType=WindowsRuntime]
[void][Windows.Data.Xml.Dom.XmlDocument,Windows.Data.Xml.Dom.XmlDocument,ContentType=WindowsRuntime]
$t = [Security.SecurityElement]::Escape($env:HUBCTL_TOAST_TITLE)
$b = [Security.SecurityElement]::Escape($env:HUBCTL_TOAST_BODY)
$x = New-Object Windows.Data.Xml.Dom.XmlDocument
$texts = "<text>$t</text><text>$b</text>"
$x.LoadXml("<toast><visual><binding template='ToastGeneric'>$texts</binding></visual></toast>")
$app = '{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe'
[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($app).Show(
    [Windows.UI.Notifications.ToastNotification]::new($x))
} catch {
    [Console]::Error.WriteLine(($_.Exception.Message -replace '\s+', ' '))
    exit 1
}
"""

Run = Callable[..., subprocess.CompletedProcess[bytes]]


def _no_markup(text: str) -> str:
    """Text that a notification daemon which renders markup shows as it stands.

    Look-alikes, not ``&lt;`` and the like: a daemon that renders no markup would show those as written.
    """
    # With no "<" left to start a tag, the ">" of hubctl's own "->" can stay.
    text = re.sub(r"(?<!-)>", "\u203a", text.replace("<", "\u2039"))
    # A daemon that reads tags reads character references too: &#10; is a new line and &#8238; turns
    # the text round. So an ampersand that starts one becomes a full-width one; any other stays.
    return re.sub(r"&(?=#|\w+;)", "\uff06", text)


def windows_powershell() -> str:
    """The full path of Windows PowerShell, so the current folder is never searched for it."""
    root = os.environ.get("SYSTEMROOT") or os.environ.get("WINDIR") or r"C:\Windows"
    return str(PureWindowsPath(root, "System32", "WindowsPowerShell", "v1.0", "powershell.exe"))


class Toast:
    """A desktop notification: a toast on Windows, a notification on macOS, notify-send on Linux."""

    name = "toast"

    def __init__(self, *, platform: str | None = None, run: Run | None = None) -> None:
        self.platform = platform or sys.platform
        self._run: Run = run or subprocess.run
        self._notify_send = shutil.which("notify-send") if self.platform.startswith("linux") else None
        if self.platform.startswith("linux") and run is None and self._notify_send is None:
            raise ValueError("--toast needs notify-send on Linux (package libnotify-bin)")

    def _lines(self, message: Message) -> tuple[str, int]:
        """The message's lines as this system takes them, and how many of them that is."""
        if self.platform == "win32":
            # Windows shows about four lines; a very long value would make the program fail to start.
            return _fit(message.body, 2000, message.more)
        return message.body, len(message.events)

    def command(self, message: Message) -> tuple[list[str], dict[str, str] | None]:
        """The program to run and any extra environment. Text never goes into a script."""
        if self.platform == "win32":
            script = base64.b64encode(_WINDOWS_TOAST.encode("utf-16-le")).decode("ascii")
            body, _ = self._lines(message)
            env = {"HUBCTL_TOAST_TITLE": message.title[:200], "HUBCTL_TOAST_BODY": body}
            return [windows_powershell(), "-NoProfile", "-NonInteractive", "-EncodedCommand", script], env
        if self.platform == "darwin":
            return [
                "/usr/bin/osascript",
                "-e", "on run argv",
                "-e", "display notification (item 2 of argv) with title (item 1 of argv)",
                "-e", "end run",
                message.title,
                message.body,
            ], None  # fmt: skip
        urgency = "critical" if message.urgent else "normal"
        return [
            self._notify_send or "notify-send",
            "--app-name=hubctl",
            f"--urgency={urgency}",
            "--",
            _no_markup(message.title),
            # notify-send expands \n, \t, \0 and so on in the body (not in the title): doubled, a
            # backslash comes out as itself.
            _no_markup(message.body).replace("\\", "\\\\"),
        ], None

    def send(self, message: Message) -> int:
        cmd, extra = self.command(message)
        env = {**os.environ, **extra} if extra else None
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if self.platform == "win32" else 0
        try:
            result = self._run(
                cmd, env=env, capture_output=True, timeout=30, check=False, creationflags=flags
            )
        except subprocess.TimeoutExpired:  # its own text is the whole command line
            raise RuntimeError("the program that shows it didn't finish in 30 seconds") from None
        if result.returncode != 0:
            detail = (result.stderr or b"").decode("utf-8", "replace").strip().splitlines()
            raise RuntimeError(f"exit code {result.returncode}" + (f": {detail[-1]}" if detail else ""))
        return self._lines(message)[1]


# ---------------------------------------------------------------- the notifier


@dataclass
class _Owed:
    """What one sink has not taken yet."""

    events: list[Event] = field(default_factory=list)
    dropped: int = 0  # older ones, given up to keep ``events`` short
    refused: int = 0  # times in a row the sink said no to what it was sent
    said: str | None = None  # the failure last reported, so every poll doesn't repeat it


class Notifier:
    """Collects the events from one poll, then sends one message to every sink.

    A sink that fails gets the same events again with the next flush, together
    with whatever is new by then: never more than one request for each flush.
    So does a sink that had no room for some of them, for those. A sink that
    refuses a message itself gets it :data:`TRIES` times, then its lines are
    given up, so that one message it will never take can't hold up the rest.

    ``on_error`` gets one line for a failure (the same failure only once while
    it lasts), ``on_recovered`` one when a sink takes what it was owed.
    """

    def __init__(
        self,
        sinks: Iterable[Sink],
        *,
        hub: str,
        kinds: Iterable[str] = DEFAULT_KINDS,
        on_error: Callable[[str], None] | None = None,
        on_recovered: Callable[[str], None] | None = None,
    ) -> None:
        self.sinks = list(sinks)
        self.hub = hub
        self.kinds = frozenset(kinds)
        self.on_error = on_error or (lambda text: None)
        self.on_recovered = on_recovered or (lambda text: None)
        self._queued: list[Event] = []
        self._owed = [_Owed() for _ in self.sinks]

    def add(self, event: Event) -> None:
        if event.kind in self.kinds:
            self._queued.append(event)

    def flush(self, *, last: bool = False) -> list[Event]:
        """Send each sink what it has not had yet. Returns the events that at least one listed.

        ``last`` says no flush will follow, so nothing is kept for one.
        """
        new, self._queued = self._queued, []
        for owed in self._owed:  # for every sink before anything is sent: Ctrl+C in mid-send loses nothing
            owed.events += new
        reached: dict[Event, None] = {}
        for sink, owed in zip(self.sinks, self._owed, strict=True):
            if not owed.events:
                continue
            message = compose(owed.events, self.hub, owed.dropped)
            try:
                listed = sink.send(message)
            except Exception as exc:  # a notification problem must never stop the watch
                self._failed(sink, owed, exc, last)
                continue
            # At least one, or a sink with no room at all would be sent the same line for ever.
            took = message.events if listed is None else message.events[: max(listed, 1)]
            reached.update(dict.fromkeys(took))
            if owed.said is not None:
                self.on_recovered(f"{sink.name}: {len(took) + owed.dropped} sent now")
            rest = [] if last else [e for e in owed.events if e not in took]
            owed.events, owed.dropped, owed.refused, owed.said = rest, 0, 0, None
        return list(reached)

    def _failed(self, sink: Sink, owed: _Owed, exc: Exception, last: bool) -> None:
        # A RuntimeError is already worded for people.
        reason = str(exc) if isinstance(exc, RuntimeError) else f"{type(exc).__name__}: {exc}"
        owed.refused = owed.refused + 1 if isinstance(exc, Refused) else 0
        if last or owed.refused >= TRIES:
            tried = f"; refused {owed.refused} times, not sent" if owed.refused > 1 else ""
            self.on_error(f"{sink.name}: {reason}{tried}")
            owed.events, owed.dropped, owed.refused, owed.said = [], 0, 0, None
            return
        text = f"{sink.name}: {reason}; will try again"
        if text != owed.said:
            self.on_error(text)
            owed.said = text
        owed.dropped += max(len(owed.events) - BACKLOG, 0)
        del owed.events[:-BACKLOG]


def parse_kinds(text: str) -> frozenset[str]:
    """``"default"``, ``"all"`` or a comma-separated list such as ``"device-new,wan-down"``."""
    wanted: set[str] = set()
    for part in (p.strip().lower() for p in text.split(",")):
        if not part:
            continue
        if part == "default":
            wanted |= DEFAULT_KINDS
        elif part == "all":
            wanted |= ALL_KINDS
        elif part in ALL_KINDS:
            wanted.add(part)
        else:
            raise ValueError(
                f"unknown event kind {part!r}; use {', '.join(sorted(ALL_KINDS))}, default or all"
            )
    if not wanted:
        raise ValueError("no event kinds given")
    return frozenset(wanted)
