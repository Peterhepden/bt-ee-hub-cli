"""The ``hubctl`` command line."""

from __future__ import annotations

import dataclasses
import errno
import io
import ipaddress
import json
import logging
import os
import re
import ssl
import sys
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager, suppress
from datetime import datetime, timedelta
from pathlib import Path
from typing import Annotated, Any

import typer
from rich.console import Console
from rich.measure import Measurement
from rich.table import Table
from rich.text import Text

from hubctl import __version__, changes, credentials, known, model, policy, snapshot, trust, usp
from hubctl import audit as audit_mod
from hubctl import notify as notify_mod
from hubctl import restore as restore_mod
from hubctl import watch as watch_mod
from hubctl.errors import (
    AuthenticationFailed,
    CertificateMismatch,
    CertificateNotPinned,
    ConnectionFailed,
    HubctlError,
    InvalidChange,
    NotLoggedIn,
    PolicyError,
    RequestTimeout,
    UspError,
)
from hubctl.hub import DEFAULT_HOST, open_hub
from hubctl.text import clean
from hubctl.transport import DEFAULT_TIMEOUT, AccessLevel, UspClient

app = typer.Typer(
    help="Check and manage an EE Smart Hub Plus or BT Smart Hub 3 from the command line "
    "(USP / TR-369 over MQTT).\n\n"
    "The options on this page go before the command: `hubctl --json devices`, not `hubctl devices --json`."
    "\n\nMost commands need the hub's admin password: run `hubctl login` once. Without it, `status`, "
    "`get`, `ls` and `instances` show what the hub gives to anyone on your network.",
    no_args_is_help=True,
    add_completion=False,
    pretty_exceptions_enable=False,
)
portmap_app = typer.Typer(help="Port forwarding rules.", no_args_is_help=True)
app.add_typer(portmap_app, name="portmap")
wifi_app = typer.Typer(help="Wi-Fi networks: list (no subcommand), enable, disable, guest.")
app.add_typer(wifi_app, name="wifi")
dhcp_app = typer.Typer(help="DHCP: the address range and fixed-address reservations.", no_args_is_help=True)
app.add_typer(dhcp_app, name="dhcp")
known_app = typer.Typer(help="Known devices, so `watch` and `devices` can flag new ones.")
app.add_typer(known_app, name="known")

# emoji=False: Rich would print the :cd: in a MAC address or a certificate fingerprint as an emoji.
out = Console(emoji=False)
err = Console(stderr=True, emoji=False)

MAX_BACKOFF = 600.0  # seconds: the longest `watch` waits between reconnect attempts


@dataclasses.dataclass
class State:
    host: str
    as_json: bool
    open_only: bool
    timeout: float
    policy_path: Path | None = None


def _version(value: bool) -> None:
    if value:
        out.print(f"hubctl {__version__}")
        raise typer.Exit()


@app.callback()
def main(
    ctx: typer.Context,
    host: Annotated[
        str, typer.Option(envvar="HUBCTL_HOST", help="Hub address: a name or an IP address.")
    ] = DEFAULT_HOST,
    as_json: Annotated[bool, typer.Option("--json", help="Print JSON instead of tables.")] = False,
    open_only: Annotated[
        bool, typer.Option("--open", help="Use the open (no login) level even if a password is stored.")
    ] = False,
    timeout: Annotated[
        float, typer.Option(min=1, max=600, help="Seconds to wait for the hub.")
    ] = DEFAULT_TIMEOUT,
    policy_path: Annotated[
        Path | None,
        typer.Option(
            "--policy",
            envvar="HUBCTL_POLICY",
            help="Policy file (default: policy.toml in hubctl's config folder).",
        ),
    ] = None,
    version: Annotated[
        bool, typer.Option("--version", callback=_version, is_eager=True, help="Show the version.")
    ] = False,
) -> None:
    ctx.obj = State(
        host=_address(host),
        as_json=as_json,
        open_only=open_only,
        timeout=timeout,
        policy_path=policy_path.expanduser() if policy_path else None,
    )


# -- helpers ----------------------------------------------------------------


def _address(host: str) -> str:
    """The hub's address as it goes into a URL: an IPv6 address gets its square brackets."""
    host = host.strip()  # `set HUBCTL_HOST=192.168.1.254 && ...` in cmd.exe leaves a space behind
    try:
        ipaddress.IPv6Address(host)
    except ValueError:
        return host
    return f"[{host}]"


_MARKUP = re.compile(r"\\+(?=\[|\Z)|\[")


def _safe(value: object) -> str:
    """Text from the hub (device names, log messages...) made safe to print: control
    characters (terminal escape sequences) become spaces, and none of it is read as Rich
    markup, whatever is printed before or after it.

    Rich's own escape() only looks for whole tags, so two values could make one between
    them: ``cam[/`` and ``cam]`` on one line read as a closing tag.
    """

    def literal(found: re.Match[str]) -> str:
        if found[0] == "[":
            return "\\["  # always printed as a bracket, never the start of a tag
        # Backslashes in front of a bracket, or at the end where anything may follow, would be
        # read as escapes. Doubled, with an empty tag after them, each is printed once.
        return found[0] * 2 + "[dim][/dim]"

    return _MARKUP.sub(literal, clean(value))


class _SafeTable(Table):
    def add_row(self, *cells: Any, **kwargs: Any) -> None:
        super().add_row(*(_safe(c) if isinstance(c, str) else c for c in cells), **kwargs)


def _state(ctx: typer.Context) -> State:
    state = ctx.obj
    assert isinstance(state, State)
    return state


def _pin(host: str, *, yes: bool, pem: str | None = None) -> str:
    """Show the fingerprint of the hub's certificate (``pem``, or fetched now), and pin it once
    the user agrees."""
    if pem is None:
        pem = trust.fetch_certificate(host)
    _warn_if_private_copy()
    err.print(f"{_safe(host)} presents a certificate with SHA-256 {trust.fingerprint(pem)}", soft_wrap=True)
    if not yes:
        typer.confirm(f"Pin this certificate and trust only it for {host} from now on?", abort=True, err=True)
    path = trust.save_pinned(host, pem)
    err.print(f"Pinned; saved to {_safe(path)}", soft_wrap=True)
    return pem


def _ask(label: str, *, hidden: bool) -> str:
    """Ask for one line on stderr. With ``hidden`` what is typed is not shown.

    A hidden prompt reads the keyboard itself, not standard input: with the input piped in,
    or with no terminal at all, it waits for ever on Windows. So unless standard input is a
    terminal, a hidden answer is read from it as one plain line.
    """
    typed = not hidden
    if hidden:
        with suppress(AttributeError, OSError, ValueError):  # no standard input, or not a real file
            if sys.platform == "win32":
                import ctypes
                import msvcrt

                # Windows calls NUL a terminal too: only a console answers GetConsoleMode.
                handle = ctypes.c_void_p(msvcrt.get_osfhandle(sys.stdin.fileno()))
                typed = bool(ctypes.windll.kernel32.GetConsoleMode(handle, ctypes.byref(ctypes.c_uint32())))
            else:
                typed = sys.stdin.isatty()
    if typed:
        answer: str = typer.prompt(label, hide_input=hidden, err=True)
        return answer
    err.print(f"{label} (not hidden, standard input is not a terminal):")
    try:
        line = sys.stdin.readline() if sys.stdin else ""
    except ValueError:  # bytes that are not text in this system's encoding
        raise InvalidChange(
            f"the {label.lower()} on standard input is not text this system can read: "
            "run this in a terminal and type it"
        ) from None
    # Without a byte order mark some shells put in front, and without the space that cmd's
    # `echo secret | hubctl login` puts behind. One that really ends in a space can be typed.
    line = line.lstrip("\ufeff").rstrip(" \t\r\n")
    if not line:
        raise InvalidChange(
            f"no {label.lower()} on standard input: pipe one line in, or run this in a terminal to type it"
        )
    return line


def _ssl_context(state: State, *, pin_first: bool = False) -> ssl.SSLContext:
    """The pinned context. Nothing is pinned silently: without a pin, only `login`
    and `trust` (which ask first) may pin one."""
    pem = trust.load_pinned(state.host)
    if pem is None:
        if not pin_first:
            raise CertificateNotPinned(
                f"no certificate is pinned for {state.host} yet: run `hubctl trust` (or `hubctl login`) "
                "to check and pin it"
            )
        pem = _pin(state.host, yes=False)
    return trust.pinned_context(pem)


def _password(state: State, *, need_admin: bool = False) -> str | None:
    """The stored admin password, or None for the open level. NotLoggedIn if the command needs
    the admin level and there is no password to get it with."""
    try:
        password = None if state.open_only else credentials.get_password(state.host)
    except credentials.NoKeyring:
        password = None  # nowhere to keep a password, so none is stored: the open level still works
    if need_admin and state.open_only:
        raise NotLoggedIn("the hub only shares this with the admin login: leave out --open")
    if need_admin and not password:
        raise NotLoggedIn(
            "the hub only shares this with the admin login. "
            "Run `hubctl login` once to store the admin password."
        )
    return password


def _connect(state: State, *, need_admin: bool = False) -> UspClient:
    password = _password(state, need_admin=need_admin)
    return open_hub(state.host, _ssl_context(state), password=password, timeout=state.timeout)


@contextmanager
def _session(state: State, *, need_admin: bool = False) -> Iterator[UspClient]:
    client = _connect(state, need_admin=need_admin)
    try:
        yield client
    finally:
        client.close()


def _warn_if_private_copy() -> None:
    """Say so if what is about to be written would only exist inside one app."""
    if trust.in_app_package() and not os.environ.get("HUBCTL_CONFIG_DIR"):
        err.print(
            "[yellow]Note:[/] this window belongs to an app that keeps its own private copy of %APPDATA%. "
            "What hubctl saves here is invisible to other programs: use an ordinary terminal for this.",
            soft_wrap=True,
        )


def _emit_json(data: Any) -> None:
    """Print JSON as plain ASCII, so an emoji in a device name survives any pipe or code page."""

    def default(obj: Any) -> Any:
        if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
            return dataclasses.asdict(obj)
        if isinstance(obj, (set, frozenset)):
            return sorted(obj)
        if isinstance(obj, Path):
            return str(obj)
        if isinstance(obj, datetime):
            return obj.isoformat()
        raise TypeError(type(obj).__name__)

    # Not through Rich, which colours JSON whenever FORCE_COLOR says so, even into a pipe.
    print(json.dumps(data, default=default, indent=2, ensure_ascii=True), flush=True)


def _table(*headers: str, title: str) -> Table:
    """Tables wrap long cells instead of truncating them (no "..." glyph on legacy consoles)."""
    table = _SafeTable(title=_safe(title))
    for header in headers:
        # Addresses stay in one piece when the window is narrow; names wrap instead.
        table.add_column(header, overflow="fold", no_wrap=header in _KEEP_WHOLE)
    return table


_KEEP_WHOLE = frozenset({"#", "On", "IP", "MAC", "Proto", "Rule", "Made by", "New", "Active", "Port", "Does"})
_NO_LIMIT = 100_000  # columns: wider than any table
_WRAP_FLOOR = 20  # columns a name keeps when it has to wrap; an IPv4 address or a time still fits


def _show(table: Table) -> None:
    """Print a table whole. Left to itself Rich crops cells, without a mark, when they don't fit,
    after squeezing the names to a letter a line."""
    unlimited = out.options.update_width(_NO_LIMIT)
    for column in table.columns:
        if not column.no_wrap:
            cells = [column.header, *column.cells]
            longest = max(Measurement.get(out, unlimited, cell).maximum for cell in cells)
            column.min_width = min(longest, _WRAP_FLOOR)
    room = Measurement.get(out, unlimited, table)
    if not out.is_terminal:  # a pipe or a file: one row per line, for grep and findstr
        table.width = room.maximum
    elif room.minimum > out.width:  # too narrow for the addresses: the window wraps the lines
        table.width = room.minimum
    out.print(table, crop=False)


def _where(interface: str | None) -> str:
    """``Device.Ethernet.Interface.4`` -> ``port 4``, ``Device.WiFi.SSID.1.`` -> ``Wi-Fi 1``."""
    m = re.fullmatch(r"Device\.(Ethernet\.Interface|WiFi\.SSID)\.(\d+)\.?", interface or "")
    if m:
        return f"{'port' if m[1].startswith('Ethernet') else 'Wi-Fi'} {m[2]}"
    return (interface or "-").removeprefix("Device.")


def _yes_no(value: bool | None) -> str:
    return "-" if value is None else ("yes" if value else "no")


def _uptime(seconds: int | None) -> str:
    if seconds is None:
        return "-"
    try:
        return str(timedelta(seconds=seconds))
    except OverflowError:  # a number no hub has been up for
        return f"{seconds} s"


def _duration(seconds: int | None) -> str:
    """``24 h``, ``30 min``, ``1 h 30 min``. A lease of -1 never runs out."""
    if not seconds:
        return "-"
    if seconds < 0:
        return "forever"
    parts = ((seconds // 3600, "h"), (seconds % 3600 // 60, "min"), (seconds % 60, "s"))
    return " ".join(f"{number} {unit}" for number, unit in parts if number)


def _nothing_found(level: AccessLevel, what: str, *, as_json: bool) -> None:
    """Say that a read came back empty, and why if the open level is the likely reason.
    On stderr, so `--json` output stays as it is."""
    if level is AccessLevel.OPEN:
        hint = " The open level hides most of the model: log in with `hubctl login`, or leave out --open."
    elif as_json:
        return
    else:
        hint = ""
    err.print(f"[dim]No {what}.{hint}[/]", soft_wrap=True)


def _count(number: int, thing: str) -> str:
    """``1 device``, ``2 devices``."""
    return f"{number} {thing}{'' if number == 1 else 's'}"


def _policy(state: State) -> policy.Policy:
    return policy.load_or_empty(state.policy_path)


# -- commands -----------------------------------------------------------------


@app.command()
def status(ctx: typer.Context) -> None:
    """Model and firmware; with the admin login, uptime and IP interfaces too."""
    state = _state(ctx)
    with _session(state) as hub:
        info = model.device_info(hub)
        interfaces = model.ip_interfaces(hub) if hub.level is AccessLevel.ADMIN else []
        level = hub.level.value
    if state.as_json:
        _emit_json({"level": level, "device": info, "interfaces": interfaces})
        return
    out.print(f"[bold]{_safe(info.model or 'Unknown hub')}[/]  ({_safe(state.host)}, {level} level)")
    out.print(f"  Firmware  {_safe(info.software_version or '-')}")
    out.print(f"  Uptime    {_uptime(info.uptime_seconds)}")
    if interfaces:
        table = _table("#", "Name", "Status", "IPv4", title="IP interfaces")
        for iface in interfaces:
            table.add_row(
                str(iface.index),
                iface.name or iface.alias or "-",
                iface.status or "-",
                ", ".join(iface.ipv4_addresses) or "-",
            )
        _show(table)
    elif level == "open":
        err.print("[dim]This is what `status` shows without a login. Run `hubctl login` for more.[/]")


@app.command()
def devices(
    ctx: typer.Context,
    search: Annotated[
        str | None,
        typer.Argument(metavar="SEARCH", help="Only devices with this in their name, IP, MAC or type."),
    ] = None,
    show_all: Annotated[
        bool, typer.Option("--all", help="Include devices that are not connected now.")
    ] = False,
    only_new: Annotated[
        bool, typer.Option("--new", help="Only devices that aren't in the known-devices list.")
    ] = False,
) -> None:
    """Connected devices, or with --all every device the hub remembers.

    New = not in the known-devices list.

    A MAC marked * is a private address: made up by the device (phones and
    laptops do that), so it says nothing about the maker and may change.
    """
    state = _state(ctx)
    known_now = known.load()
    if only_new and known_now is None:
        raise HubctlError("there is no known-devices list yet: run `hubctl known baseline` first")
    with _session(state, need_admin=True) as hub:
        found = model.hosts(hub)
    if not show_all:
        found = [h for h in found if h.active]
    if search:
        text = search.strip().lower()
        text_mac = known.norm_mac(text) or text.replace("-", ":")
        found = [
            h
            for h in found
            if any(text in (v or "").lower() for v in (h.name, h.user_name, h.ip_address, h.device_type))
            or text_mac in (h.mac_address or "").lower()
        ]
    new_macs = (
        {known.norm_mac(h.mac_address or "") for h in known.unknown(found, known_now)}
        if known_now is not None
        else set()
    )
    if only_new:
        found = [h for h in found if known.norm_mac(h.mac_address or "") in new_macs]
    if state.as_json:
        _emit_json(
            [
                {
                    **dataclasses.asdict(h),
                    "label": h.label,
                    "private_mac": known.is_private_mac(h.mac_address),
                    "new": known.norm_mac(h.mac_address or "") in new_macs,
                }
                for h in found
            ]
        )
        return
    kind = "new " if only_new else ("" if show_all else "connected ")
    # Names matter most, so the less useful columns make room for them in a narrow window.
    wide = not out.is_terminal or out.width >= 100
    headers = [
        "Name",
        "IP",
        "MAC",
        *(["Type"] if wide else []),
        "On",
        *(["Active"] if show_all else []),
        "New",
    ]
    table = _table(*headers, title=_count(len(found), f"{kind}device"))
    for h in found:
        is_new = known.norm_mac(h.mac_address or "") in new_macs
        cells = {
            "Name": h.label or "-",
            "IP": h.ip_address or "-",
            "MAC": (h.mac_address or "-") + (" *" if known.is_private_mac(h.mac_address) else ""),
            "Type": h.device_type or "-",
            "On": _where(h.interface),
            "Active": _yes_no(h.active),
            "New": "NEW" if is_new else "",
        }
        table.add_row(*(cells[name] for name in headers))
    _show(table)
    if known_now is None:
        err.print("[dim]Run `hubctl known baseline` once to start flagging new devices.[/]")


@portmap_app.command("list")
def portmap_list(ctx: typer.Context) -> None:
    """Port forwarding rules, plus pinholes devices opened themselves (NAT-PMP/PCP).

    With --json, only the rules are printed; `hubctl --json pinholes` has the pinholes.
    """
    state = _state(ctx)
    with _session(state, need_admin=True) as hub:
        rules = model.port_mappings(hub)
        chains = [] if state.as_json else model.pinhole_chains(hub)
        holes = model.pinholes(hub, chains)
        now = "" if state.as_json else model.now(hub)
    if state.as_json:
        _emit_json(rules)
        return
    table = _table(
        "#",
        "On",
        "Name",
        "Origin",
        "Proto",
        "External",
        "Forwards to",
        title=_count(len(rules), "port forwarding rule"),
    )
    for r in rules:
        external = str(r.external_port or "-")
        if r.external_port_end and r.external_port_end != r.external_port:
            external += f"-{r.external_port_end}"
        target = f"{r.internal_client or '-'}:{r.internal_port or '-'}"
        table.add_row(
            str(r.index),
            _yes_no(r.enabled),
            r.name or "-",
            r.origin or "-",
            r.protocol or "-",
            external,
            target,
        )
    _show(table)
    if holes:
        _show(_pinhole_table(holes, now))
    elif not chains:  # the hub keeps that chain when it is empty: not listed is not the same as none
        err.print("[dim]The hub isn't listing its firewall just now, so pinholes can't be seen.[/]")


def _pinhole_table(holes: Sequence[model.Pinhole], now: str) -> Table:
    table = _table(
        "Kind",
        "Proto",
        "Port",
        "To",
        "Lease ends",
        "State",
        title=f"{_count(len(holes), 'pinhole')} (NAT-PMP/PCP)",
    )
    for p in holes:
        state = "expired (still listed)" if p.expired(now) else ("off" if p.enabled is False else "on")
        table.add_row(p.kind, p.protocol or "-", p.ports, p.dest_ip or "-", p.expires or "-", state)
    return table


@app.command()
def pinholes(ctx: typer.Context) -> None:
    """Ports LAN devices opened themselves with NAT-PMP or PCP (not shown in Hub Manager)."""
    state = _state(ctx)
    with _session(state, need_admin=True) as hub:
        chains = model.pinhole_chains(hub)
        if not chains:  # the hub keeps that chain when it is empty: not listed is not the same as none
            raise HubctlError(
                "the hub isn't listing its firewall just now, so pinholes can't be seen: "
                "try again in a minute"
            )
        holes = model.pinholes(hub, chains)
        now = model.now(hub)
    if state.as_json:
        _emit_json([{**dataclasses.asdict(p), "kind": p.kind, "expired": p.expired(now)} for p in holes])
        return
    if not holes:
        out.print("No NAT-PMP/PCP pinholes.")
        return
    _show(_pinhole_table(holes, now))


@app.command()
def wan(ctx: typer.Context) -> None:
    """The broadband connection: up or down, for how long, addresses, DNS, and each port's speed.

    Exit code 1 if the connection is down.
    """
    state = _state(ctx)
    with _session(state, need_admin=True) as hub:
        info = model.wan(hub)
    up = (info.status or "").lower() == "up"
    if state.as_json:
        _emit_json({**dataclasses.asdict(info), "up": up})
    else:
        how = "up" if up else _safe((info.status or "unknown").lower())
        out.print(f"Broadband is [{'green' if up else 'red'}]{how}[/]")
        lasted = _uptime(info.connected_seconds) if info.connected_seconds else None
        rows = [
            ("Connection", " for ".join(x for x in (info.connection, lasted) if x)),
            ("Last error", None if up else info.last_error),  # an old one says nothing once it's up
            ("IPv4", ", ".join(info.ipv4)),
            ("IPv6 range", ", ".join(info.ipv6_prefixes)),
            ("DNS servers", ", ".join(info.dns_servers)),
            ("Packet size", str(info.mtu) if info.mtu else None),
        ]
        for label, value in rows:
            if value:
                out.print(f"  {label:12}{_safe(value)}", highlight=False, soft_wrap=True)
        for port in info.ports:
            speed = "nothing plugged in" if port.mbps == 0 else f"{port.mbps} Mbit/s" if port.mbps else "-"
            side = " (broadband side)" if port.name == "eth0" else ""
            out.print(f"  {_safe(port.name):12}{speed}{side}", highlight=False)
    if not up:
        raise typer.Exit(1)


@app.command()
def firewall(
    ctx: typer.Context,
    extra: Annotated[
        bool, typer.Option("--extra", help="Only rules that aren't the hub's own or pinholes.")
    ] = False,
) -> None:
    """Every rule in the hub's firewall, which Hub Manager doesn't show."""
    state = _state(ctx)
    with _session(state, need_admin=True) as hub:
        rules = model.firewall_rules(hub)
    listed = bool(rules)  # the hub has rules of its own: none at all means it isn't listing them
    if extra:
        rules = [r for r in rules if r.creator not in model.FIREWALL_CREATORS]
    if state.as_json:
        _emit_json(rules)
        return
    if not rules:
        out.print(
            "No rules besides the hub's own and pinholes." if listed else "The hub lists no firewall rules."
        )
        return
    table = _table(
        "Rule", "Made by", "On", "Does", "IP", "Proto", "From", "To", "Port", "Name",
        title=_count(len(rules), "firewall rule"),
    )  # fmt: skip
    for r in rules:
        table.add_row(
            f"{r.chain}.{r.index}",
            r.creator or "-",
            _yes_no(r.enabled),
            r.target or "-",
            r.ip_version,
            r.protocol or "-",
            r.source if r.source_ports == "any" else f"{r.source} port {r.source_ports}",
            r.dest,
            r.ports,
            r.description or "-",
        )
    _show(table)


@app.command()
def get(
    ctx: typer.Context,
    paths: Annotated[
        list[str],
        typer.Argument(
            metavar="PATH", help="TR-181 paths, e.g. Device.DeviceInfo. or Device.WiFi.SSID.*.SSID"
        ),
    ],
    show_secrets: Annotated[
        bool,
        typer.Option("--show-secrets", help="Show Wi-Fi passphrases and passwords (redacted by default)."),
    ] = False,
) -> None:
    """Read raw TR-181 parameters. Passwords and passphrases are redacted unless --show-secrets."""
    state = _state(ctx)
    with _session(state) as hub:
        results = hub.get(*paths)
        level = hub.level
    flat = {k: v for res in results for k, v in res.full().items()}
    if not show_secrets:
        flat = snapshot.redact(flat)
    if not flat:
        _nothing_found(level, "values", as_json=state.as_json)
    if state.as_json:
        _emit_json(flat)
        return
    for key in sorted(flat):
        out.print(f"{_safe(key)} = {_safe(flat[key])}", highlight=False, soft_wrap=True)


@app.command()
def instances(
    ctx: typer.Context,
    paths: Annotated[list[str], typer.Argument(metavar="PATH", help="Object paths, e.g. Device.Hosts.Host.")],
    first_level: Annotated[bool, typer.Option("--first-level", help="Only direct children.")] = False,
) -> None:
    """List object instances (USP GetInstances)."""
    state = _state(ctx)
    with _session(state) as hub:
        found = [
            usp.Instance(i.path, snapshot.redact(i.unique_keys))
            for i in hub.get_instances(*paths, first_level_only=first_level)
        ]
        level = hub.level
    if not found:
        _nothing_found(level, "instances", as_json=state.as_json)
    if state.as_json:
        _emit_json(found)
        return
    for inst in found:
        keys = ", ".join(f"{k}={v}" for k, v in inst.unique_keys.items())
        out.print(_safe(f"{inst.path}  {keys}".rstrip()), highlight=False, soft_wrap=True)


@app.command()
def login(ctx: typer.Context) -> None:
    """Check the hub admin password and keep it in the system's password store.

    Pins the hub's certificate first if that hasn't been done.
    """
    state = _state(ctx)
    # Nowhere to keep the password (no keyring, a locked one)? Then say so now, not after the hub was sent it.
    credentials.get_password(state.host)
    context = _ssl_context(state, pin_first=True)
    password = _ask("Hub admin password", hidden=True)
    if not password.strip():
        raise InvalidChange("no password given")
    client = open_hub(state.host, context, password=password, timeout=state.timeout)
    try:
        info = model.device_info(client)
    finally:
        client.close()
    credentials.set_password(state.host, password)
    err.print(
        f"[green]Logged in to {_safe(info.model or state.host)}.[/] "
        "The password is in the system's password store."
    )


@app.command()
def logout(ctx: typer.Context) -> None:
    """Forget the stored admin password."""
    state = _state(ctx)
    removed = credentials.delete_password(state.host)
    err.print("Password removed." if removed else "No password was stored.")


@app.command(name="trust")
def trust_cmd(
    ctx: typer.Context,
    replace: Annotated[
        bool, typer.Option("--replace", help="Pin the hub's current certificate even if it changed.")
    ] = False,
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Don't ask before pinning.")] = False,
) -> None:
    """Show the fingerprint of the hub's TLS certificate, or pin it (asks first)."""
    state = _state(ctx)
    current = trust.fetch_certificate(state.host)
    try:
        pinned = trust.pinned_fingerprint(state.host)
    except CertificateNotPinned:  # the saved one is damaged: --replace is the way out, so it goes on
        if not replace:
            raise
        pinned = None
    fp = trust.fingerprint(current)
    if pinned == fp:
        if state.as_json:
            _emit_json({"host": state.host, "fingerprint": fp, "pinned": True})
        else:
            out.print(f"Pinned and matching: SHA-256 {fp}", soft_wrap=True)
        return
    if pinned and not replace:
        err.print(
            f"[red]The certificate changed.[/] Pinned {pinned}, hub now shows {fp}.",
            soft_wrap=True,
        )
        err.print("If you expected this (firmware update, hub swap), run `hubctl trust --replace`.")
        raise typer.Exit(2)
    _pin(state.host, yes=yes, pem=current)  # the one whose fingerprint was compared, not a second fetch
    if state.as_json:
        _emit_json({"host": state.host, "fingerprint": fp, "pinned": True})


# -- writes: shared plan / backup / apply / verify ----------------------------

ApplyOpt = Annotated[
    bool, typer.Option("--apply", help="Make the change (with --plan). Without it, only show the plan.")
]
PlanOpt = Annotated[
    str | None,
    typer.Option(
        "--plan", help="The plan ID the dry run showed; --apply refuses if the plan is different now."
    ),
]


RiskyOpt = Annotated[
    bool,
    typer.Option(
        "--allow-risky", help="Allow ports like RDP, SMB, SSH or camera ports (refused by default)."
    ),
]


def _run_plan(
    state: State, hub: UspClient, planned: Sequence[changes.Change], apply: bool, expected: str | None
) -> None:
    """Show the plan and its ID. With --apply --plan <ID>: snapshot the hub, apply, read every change back."""
    if not planned:
        if state.as_json:
            _emit_json({"applied": False, "plan_id": None, "changes": []})
        else:
            err.print("Nothing to change: the hub is already like that.")
        return
    pid = changes.plan_id(planned)
    if not state.as_json:
        out.print(f"[bold]Plan {pid}[/] ({len(planned)} change{'s' * (len(planned) != 1)}):")
        for change in planned:
            for line in change.describe():
                out.print(f"  {_safe(line)}", highlight=False, soft_wrap=True)
    if not apply:
        if state.as_json:
            _emit_json({"applied": False, "plan_id": pid, "changes": [c.public() for c in planned]})
        else:
            err.print(
                f"[yellow]Dry run:[/] nothing was changed. To make exactly this change, re-run with "
                f"[bold]--apply --plan {pid}[/].",
                soft_wrap=True,
            )
        return
    if expected is None:
        raise InvalidChange(
            f"--apply needs the plan ID from the dry run: review the plan, then add --plan {pid}"
        )
    if expected.strip().lower() != pid:
        raise InvalidChange(
            f"the plan is now {pid}, not {expected}: the hub or the command changed since the dry run, "
            "so nothing was changed. Run it once more without --apply to see the new plan"
        )
    if not os.environ.get("HUBCTL_BACKUP_DIR"):
        _warn_if_private_copy()
    backup = snapshot.save_backup(snapshot.take(hub, state.host), reason="before-change")
    # On stderr, also with --json: if the change fails, this is the only place the file is named.
    err.print(f"Saved a snapshot of the hub first: {_safe(backup)}", soft_wrap=True)
    done = changes.apply(hub, planned)
    if state.as_json:
        _emit_json(
            {
                "applied": True,
                "plan_id": pid,
                "backup": str(backup),
                "changes": [d.change.public() for d in done],
                "paths": [d.result_path for d in done],
                "read_back": [d.read_back for d in done],
            }
        )
        return
    for item in done:
        what = f"{item.change.kind} {_safe(item.result_path)}"
        if item.read_back:
            out.print(f"[green]Done and verified:[/] {what}", highlight=False, soft_wrap=True)
        elif item.change.kind == "operate":  # a command leaves nothing to read back
            out.print(f"[green]Done:[/] {what}", highlight=False, soft_wrap=True)
        else:
            out.print(
                f"[green]Done:[/] {what} [dim](the hub doesn't show this value, so it wasn't read back)[/]",
                highlight=False,
                soft_wrap=True,
            )


# -- snapshots --------------------------------------------------------------------


@app.command()
def dump(
    ctx: typer.Context,
    output: Annotated[
        Path | None,
        typer.Option("--output", "-o", help="File to write ('-' for stdout). Default: backup folder."),
    ] = None,
    include_secrets: Annotated[
        bool,
        typer.Option(
            "--include-secrets", help="Keep Wi-Fi and other passwords (they are redacted by default)."
        ),
    ] = False,
    root: Annotated[str, typer.Option("--path", help="Only this part of the tree.")] = "Device.",
) -> None:
    """Save the hub's whole data model to JSON (for backups, `diff` and `restore`)."""
    state = _state(ctx)
    target = None if output is None or str(output) == "-" else output.expanduser()
    if target is not None and (not target.name or target.is_dir()):  # said now, not after the long read
        raise typer.BadParameter(f"'{target}' is a folder: give a file name", param_hint="--output")
    with _session(state, need_admin=True) as hub:
        snap = snapshot.take(hub, state.host, include_secrets=include_secrets, root=root)
    if output is not None and str(output) == "-":
        _emit_json(snap)
        return
    if target is None and snapshot.backup_dir().is_relative_to(trust.config_dir()):
        _warn_if_private_copy()
    path = snapshot.save(snap, target) if target else snapshot.save_backup(snap, reason="dump")
    secret_note = "secrets INCLUDED, keep it private" if include_secrets else "secrets redacted"
    saved = _count(len(snap.params), "parameter")
    err.print(f"Saved {saved} ({secret_note}) to {_safe(path)}", soft_wrap=True)


@app.command(name="diff")
def diff_cmd(
    ctx: typer.Context,
    old: Annotated[Path, typer.Argument(metavar="OLD", help="A snapshot from `hubctl dump`.")],
    new: Annotated[
        Path | None, typer.Argument(metavar="NEW", help="Another snapshot. Default: the hub as it is now.")
    ] = None,
    include_volatile: Annotated[
        bool, typer.Option("--all", help="Include counters and clocks that change all the time.")
    ] = False,
    show_secrets: Annotated[
        bool, typer.Option("--show-secrets", help="Show secret values from snapshots that include them.")
    ] = False,
) -> None:
    """Show what changed between two snapshots, or between a snapshot and the hub now."""
    state = _state(ctx)
    before = snapshot.load(old.expanduser())
    if new is not None:
        after = snapshot.load(new.expanduser())
    else:
        with _session(state, need_admin=True) as hub:
            after = snapshot.take(
                hub, state.host, include_secrets=not before.redacted, root=before.root or "Device."
            )
    if before.root != after.root and None not in (before.root, after.root):
        err.print(
            f"[yellow]Note:[/] one covers {_safe(before.root)} and the other {_safe(after.root)}, "
            "so much of this is not a real difference."
        )
    a, b = before.params, after.params
    if before.redacted or after.redacted:
        # By today's rule on both sides, or every password looks changed where only one side has
        # them. A file saved by an older version may still hide a setting that doesn't count as a
        # secret now: hidden on one side only, it can't be compared.
        a, b = snapshot.redact(a), snapshot.redact(b)
        lone = {
            key
            for key in a.keys() & b.keys()
            if not snapshot.is_secret(key) and (a[key] == snapshot.REDACTED) != (b[key] == snapshot.REDACTED)
        }
        a = {key: value for key, value in a.items() if key not in lone}
        b = {key: value for key, value in b.items() if key not in lone}
        if before.redacted != after.redacted:
            err.print("[dim]One of the two has its passwords removed, so those aren't compared.[/]")
        else:
            err.print(
                "[dim]Both have their secrets hidden, so a change in a password or key doesn't show.[/]"
            )
        if lone:
            err.print(
                f"[dim]Not compared: {_count(len(lone), 'setting')} that one of the two hides and the "
                "other shows (an older hubctl hid more names).[/]"
            )
    d = snapshot.diff(a, b, include_volatile=include_volatile)

    def show(key: str, value: str) -> str:
        return value if show_secrets or not (value and snapshot.is_secret(key)) else snapshot.REDACTED

    if state.as_json:
        _emit_json(
            {
                "added": {k: show(k, v) for k, v in d.added.items()},
                "removed": {k: show(k, v) for k, v in d.removed.items()},
                "changed": {k: [show(k, was), show(k, now)] for k, (was, now) in d.changed.items()},
            }
        )
        return
    if not d:
        err.print("No differences.")
        return
    for k, v in d.added.items():
        out.print(f"[green]+ {_safe(k)} = {_safe(show(k, v))}[/]", highlight=False, soft_wrap=True)
    for k, v in d.removed.items():
        out.print(f"[red]- {_safe(k)} = {_safe(show(k, v))}[/]", highlight=False, soft_wrap=True)
    for k, (was, now) in d.changed.items():
        out.print(
            f"[yellow]~ {_safe(k)}: {_safe(show(k, was))} -> {_safe(show(k, now))}[/]",
            highlight=False,
            soft_wrap=True,
        )
    err.print(f"{len(d.added)} added, {len(d.removed)} removed, {len(d.changed)} changed")


@app.command(name="ls")
def ls_cmd(
    ctx: typer.Context,
    path: Annotated[
        str, typer.Argument(metavar="PATH", help="Object path to browse, e.g. Device.WiFi.")
    ] = "Device.",
) -> None:
    """Browse the data model one level at a time."""
    state = _state(ctx)
    if "*" in path or "[" in path:
        raise typer.BadParameter("ls shows one object at a time. For a path with * in it use `hubctl get`")
    if not path.endswith("."):
        path += "."
    with _session(state) as hub:
        flat = {k: v for res in hub.get(path) for k, v in res.full().items()}
        level = hub.level
    kids = snapshot.children(snapshot.redact(flat), path)
    if not kids:
        _nothing_found(level, f"entries under {_safe(path.rstrip('.'))}", as_json=state.as_json)
    if state.as_json:
        _emit_json(kids)
        return
    for child in kids:
        if child.is_object:
            extra = f"  [dim]instances {', '.join(map(str, child.instances))}[/]" if child.instances else ""
            out.print(
                f"[bold]{_safe(path + child.name)}[/]  [dim]{child.params_below} params[/]{extra}",
                soft_wrap=True,
            )
    for child in kids:
        if not child.is_object:
            out.print(f"{_safe(path + child.name)} = {_safe(child.value)}", highlight=False, soft_wrap=True)


@app.command()
def backups(ctx: typer.Context) -> None:
    """The snapshots in the backup folder, newest first (`restore` and `diff` take their names)."""
    state = _state(ctx)
    found = snapshot.backups()
    if state.as_json:
        _emit_json(found)
        return
    if not found:
        err.print(f"No snapshots in {_safe(snapshot.backup_dir())}.", soft_wrap=True)
        return
    table = _table("Taken", "Kind", "Size", "File", title=_count(len(found), "snapshot"))
    for b in found:
        when = b.taken.astimezone().strftime("%Y-%m-%d %H:%M:%S")
        table.add_row(when, b.reason, f"{b.bytes / 1024:.0f} KB", b.path.name)
    _show(table)
    err.print(f"[dim]In {_safe(snapshot.backup_dir())}[/]", soft_wrap=True)


@app.command()
def restore(
    ctx: typer.Context,
    snapshot_file: Annotated[
        Path,
        typer.Argument(metavar="SNAPSHOT", help="A snapshot from `dump`, or a name from `hubctl backups`."),
    ],
    only: Annotated[
        str | None,
        typer.Option(
            "--only",
            help=f"Comma list of: {', '.join(restore_mod.SECTIONS)}. Default: all the snapshot has.",
        ),
    ] = None,
    other_hub: Annotated[
        bool, typer.Option("--other-hub", help="Allow a snapshot of another hub (refused by default).")
    ] = False,
    allow_risky: RiskyOpt = False,
    apply: ApplyOpt = False,
    plan: PlanOpt = None,
) -> None:
    """Put forwards, reservations, UPnP and Wi-Fi switches back as a snapshot had them.

    A dry run unless --apply --plan ID.
    """
    state = _state(ctx)
    snap = snapshot.load(snapshot_file.expanduser())
    if snap.host != state.host:
        raise InvalidChange(f"that snapshot is of {snap.host}, not {state.host}")
    has = restore_mod.covered(snap)
    sections = [s.strip().lower() for s in only.split(",") if s.strip()] if only is not None else has
    if only is not None and not sections:
        raise InvalidChange(f"--only is empty: name one or more of {', '.join(restore_mod.SECTIONS)}")
    why = (
        " (wifi: it was taken while the hub wasn't listing all of its Wi-Fi, so it has only half "
        "of each network's switch)"
        if restore_mod.half_wifi(snap)
        else ""
    )
    if not sections:
        raise InvalidChange(f"there is nothing in that snapshot that hubctl can restore{why}")
    if only is None and len(has) < len(restore_mod.SECTIONS):
        left = [s for s in restore_mod.SECTIONS if s not in has]
        err.print(f"[yellow]Note:[/] that snapshot doesn't cover {', '.join(left)}: left alone{why}.")
    rules = _policy(state)
    with _session(state, need_admin=True) as hub:
        note = restore_mod.check_hub(snap, model.device_info(hub).serial_number, other_hub=other_hub)
        if note:
            err.print(f"[yellow]Note:[/] {note}.")
        if not state.as_json:
            what = _safe(", ".join(sections))
            err.print(f"Comparing the hub with the snapshot taken {_safe(snap.taken)} ({what})")
        planned = restore_mod.plan_restore(
            hub,
            snap,
            sections,
            deny_hosts=rules.deny_hosts,
            allow_ports=rules.allow_ports,
            allow_risky=allow_risky,
        )
        _run_plan(state, hub, planned, apply, plan)


# -- more reads -------------------------------------------------------------------


@wifi_app.callback(invoke_without_command=True)
def wifi(ctx: typer.Context) -> None:
    """Wi-Fi networks, bands, channels and client counts. Never shows passwords."""
    if ctx.invoked_subcommand is not None:
        return
    state = _state(ctx)
    with _session(state, need_admin=True) as hub:
        nets = model.wifi_networks(hub)
    if state.as_json:
        _emit_json([{**dataclasses.asdict(n), "broadcasting": n.broadcasting} for n in nets])
        return
    if nets and all(n.access_point is None for n in nets):
        # With the radio off a network is off whatever its access point says, and shows no dash.
        dash = (
            ", and so is whether a network marked - is on"
            if any(n.broadcasting is None for n in nets)
            else ""
        )
        err.print(
            f"[dim]The hub isn't listing its access points just now, so client counts are unknown{dash}.[/]"
        )
    table = _table("#", "SSID", "Name", "On", "Band", "Channel", "Width", "Clients", title="Wi-Fi networks")
    for n in nets:
        table.add_row(
            str(n.index),
            n.ssid or "-",
            n.name or "-",
            _yes_no(n.broadcasting),
            n.band or "-",
            str(n.channel or "-"),
            n.bandwidth or "-",
            "-" if n.clients is None else str(n.clients),
        )
    _show(table)
    if any(n.broadcasting is None for n in nets) and not all(n.access_point is None for n in nets):
        err.print(
            "[dim]- under On: the hub didn't say whether that network's access point or radio is on.[/]"
        )
    # A network and its access point each have a switch, and it takes both (and the radio).
    switches = [(str(n.index), n.enabled, n.access_point_enabled, n.radio_enabled) for n in nets]
    # Only a network that is switched on: one that is off with its access point left on is just
    # off (the hub keeps unused ones that way), and nobody should be told to switch it on.
    half = [i for i, ssid, ap, _ in switches if ssid is True and ap is False]
    if half:
        err.print(
            f"[dim]Half on, so not broadcasting: {', '.join(half)} (switched on, but its access point "
            f"is off). `hubctl wifi enable {' '.join(half)}` switches both on.[/]"
        )
    no_radio = [i for i, ssid, ap, radio in switches if ssid and ap and radio is False]
    if no_radio:
        err.print(f"[dim]Switched on, but the radio is off, so not broadcasting: {', '.join(no_radio)}.[/]")


@wifi_app.command("enable")
def wifi_enable(
    ctx: typer.Context,
    indexes: Annotated[list[int], typer.Argument(metavar="N", help="Network numbers from `hubctl wifi`.")],
    apply: ApplyOpt = False,
    plan: PlanOpt = None,
) -> None:
    """Switch Wi-Fi networks on (dry run unless --apply --plan ID)."""
    state = _state(ctx)
    with _session(state, need_admin=True) as hub:
        _run_plan(state, hub, changes.plan_wifi_enable(hub, indexes, True), apply, plan)


@wifi_app.command("disable")
def wifi_disable(
    ctx: typer.Context,
    indexes: Annotated[list[int], typer.Argument(metavar="N", help="Network numbers from `hubctl wifi`.")],
    apply: ApplyOpt = False,
    plan: PlanOpt = None,
) -> None:
    """Switch Wi-Fi networks off (dry run unless --apply --plan ID)."""
    state = _state(ctx)
    with _session(state, need_admin=True) as hub:
        _run_plan(state, hub, changes.plan_wifi_enable(hub, indexes, False), apply, plan)


@wifi_app.command("guest")
def wifi_guest(
    ctx: typer.Context,
    turn: Annotated[str, typer.Argument(metavar="on|off", help="'on' or 'off'.")],
    apply: ApplyOpt = False,
    plan: PlanOpt = None,
) -> None:
    """Switch the guest Wi-Fi (both bands) on or off (dry run unless --apply --plan ID)."""
    if turn.lower() not in ("on", "off"):
        raise InvalidChange("say 'on' or 'off'")
    state = _state(ctx)
    with _session(state, need_admin=True) as hub:
        _run_plan(state, hub, changes.plan_guest_wifi(hub, turn.lower() == "on"), apply, plan)


# -- DHCP ---------------------------------------------------------------------------


@dhcp_app.command("list")
def dhcp_list(ctx: typer.Context) -> None:
    """The LAN's DHCP range and the fixed-address reservations."""
    state = _state(ctx)
    with _session(state, need_admin=True) as hub:
        pool = model.dhcp_pool(hub)
        names = {(h.mac_address or "").lower(): h.label for h in model.hosts(hub)}
    if state.as_json:
        _emit_json(pool)
        return
    out.print(
        _safe(
            f"DHCP {'on' if pool.enabled else 'off'}: {pool.min_address} - {pool.max_address}, "
            f"lease {_duration(pool.lease_seconds)}, DNS {pool.dns_servers or '-'}"
        ),
        highlight=False,
        soft_wrap=True,
    )
    table = _table(
        "#", "Device", "MAC", "Always gets", "On", title=_count(len(pool.reservations), "reservation")
    )
    for r in pool.reservations:
        table.add_row(
            str(r.index), names.get(r.mac or "") or "-", r.mac or "-", r.ip or "-", _yes_no(r.enabled)
        )
    _show(table)


@dhcp_app.command("reserve")
def dhcp_reserve(
    ctx: typer.Context,
    device: Annotated[
        str | None,
        typer.Argument(
            metavar="DEVICE", help="Device name, IP or MAC from `hubctl devices`. Keeps its current IP."
        ),
    ] = None,
    mac: Annotated[str | None, typer.Option("--mac", help="MAC address (instead of a device).")] = None,
    ip: Annotated[
        str | None, typer.Option("--ip", help="Address to reserve (default: the device's current one).")
    ] = None,
    apply: ApplyOpt = False,
    plan: PlanOpt = None,
) -> None:
    """Always give a device the same IP address (dry run unless --apply --plan ID)."""
    state = _state(ctx)
    if device and mac:
        raise typer.BadParameter("give a device or --mac, not both")
    with _session(state, need_admin=True) as hub:
        if device:
            host = changes.resolve_device(hub, device)
            mac, ip = host.mac_address, ip or host.ip_address
            if not mac:
                raise InvalidChange(f"the hub has no MAC address for {host.label or device}: use --mac")
            if not ip:
                raise InvalidChange(
                    f"{host.label or device} has no address at the moment: say which to reserve with --ip"
                )
        if not mac or not ip:
            raise InvalidChange("give a device, or both --mac and --ip")
        _run_plan(state, hub, changes.plan_reserve(hub, mac=mac, ip=ip), apply, plan)


@dhcp_app.command("unreserve")
def dhcp_unreserve(
    ctx: typer.Context,
    indexes: Annotated[
        list[int], typer.Argument(metavar="N", help="Reservation numbers from `hubctl dhcp list`.")
    ],
    apply: ApplyOpt = False,
    plan: PlanOpt = None,
) -> None:
    """Remove fixed-address reservations (dry run unless --apply --plan ID)."""
    state = _state(ctx)
    with _session(state, need_admin=True) as hub:
        _run_plan(state, hub, changes.plan_unreserve(hub, indexes), apply, plan)


# -- event log and reboot ---------------------------------------------------------------


@app.command(name="log")
def log_cmd(
    ctx: typer.Context,
    limit: Annotated[int, typer.Option("--limit", "-n", min=1, max=1000, help="How many entries.")] = 30,
    severity: Annotated[
        str, typer.Option(help="Least severe level to show: " + ", ".join(model.SEVERITIES) + ".")
    ] = "Info",
    type_: Annotated[
        str, typer.Option("--type", help="Network, WAN, DSL, WiFi or LAN, in any case. Default: all.")
    ] = "",
    oldest_first: Annotated[bool, typer.Option("--oldest-first", help="Oldest entries first.")] = False,
) -> None:
    """The hub's event log, newest first."""
    level = next((s for s in model.SEVERITIES if s.lower() == severity.lower()), None)
    if level is None:
        raise typer.BadParameter(f"unknown severity {severity!r}; use one of {', '.join(model.SEVERITIES)}")
    state = _state(ctx)
    with _session(state, need_admin=True) as hub:
        if type_.strip():
            # The hub matches the type letter for letter: `wifi` would find nothing, without a word.
            kinds = model.event_types(hub)
            match = next((kind for kind in kinds if kind.lower() == type_.strip().lower()), None)
            if match is None:
                raise typer.BadParameter(f"unknown type {type_!r}; this hub has {', '.join(kinds)}")
            type_ = match
        entries = model.event_log(
            hub, severity=level, type_=type_.strip(), limit=limit, newest_first=not oldest_first
        )
    if state.as_json:
        _emit_json(entries)
        return
    if not entries:
        err.print("No log entries.")
    for e in entries:
        stamp = (e.time or "-").replace("T", " ").replace("Z", "")
        out.print(
            _safe(f"{stamp}  {e.severity or '-':8} {e.type or '-':8} {e.message or ''}"),
            highlight=False,
            soft_wrap=True,
        )


@app.command()
def ping(
    ctx: typer.Context,
    host: Annotated[
        str, typer.Argument(metavar="HOST", help="Host name or IP address to ping from the hub.")
    ],
    count: Annotated[int, typer.Option("--count", "-c", min=1, max=100, help="Number of pings.")] = 4,
    size: Annotated[int, typer.Option("--size", "-s", min=1, max=65535, help="Payload bytes.")] = 64,
    timeout_ms: Annotated[
        int, typer.Option("--timeout-ms", min=100, max=60000, help="Wait per ping, in milliseconds.")
    ] = 5000,
    ipv6: Annotated[bool, typer.Option("--ipv6", "-6", help="Ping over IPv6.")] = False,
) -> None:
    """Ping a host from the hub itself, e.g. to tell a broadband fault from a Wi-Fi one.

    Exit code 1 if no reply came back. Changes nothing on the hub (it adds a
    temporary notification subscription and removes it again).
    """
    state = _state(ctx)
    try:
        host = model.ping_host(host)  # before anything is said or the hub is asked
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from exc
    with _session(state, need_admin=True) as hub:
        if not state.as_json:
            err.print(f"Pinging {_safe(host)} from the hub ({count} x {size} bytes)...")
        result = model.ping(hub, host, count=count, size=size, timeout_ms=timeout_ms, ipv6=ipv6)
    if state.as_json:
        _emit_json({**dataclasses.asdict(result), "lost": result.lost, "ok": result.ok})
    else:
        if result.status != "Complete":
            out.print(f"[red]{_safe(result.status)}[/]: the hub could not ping {_safe(host)}.")
        else:
            colour = "green" if result.lost == 0 else ("yellow" if result.ok else "red")
            out.print(
                f"[{colour}]{result.received}/{result.sent} replies[/] from {_safe(host)} "
                f"({result.lost} lost)"
                + (f", sent from {_safe(result.source_address)}" if result.source_address else ""),
                highlight=False,
            )
            times = (result.min_ms, result.avg_ms, result.max_ms)
            if result.ok and None not in times:  # a hub may count the replies without timing them
                out.print(
                    "round trip min/avg/max = " + "/".join(f"{ms:g}" for ms in times) + " ms",
                    highlight=False,
                )
    if not result.ok:
        raise typer.Exit(1)


@app.command()
def reboot(
    ctx: typer.Context,
    wait: Annotated[
        bool, typer.Option("--wait", help="Wait until the hub answers again (up to 10 minutes).")
    ] = False,
    apply: ApplyOpt = False,
    plan: PlanOpt = None,
) -> None:
    """Restart the hub. Internet and Wi-Fi drop for a few minutes (dry run unless --apply --plan ID).

    A restart's plan ID is always the same: nothing on the hub goes into it.
    """
    state = _state(ctx)
    with _session(state, need_admin=True) as hub:
        _run_plan(state, hub, changes.plan_reboot(), apply, plan)
    if not apply:
        return
    if not wait:
        if not state.as_json:
            err.print("The hub is restarting. Give it about 3 minutes, then try `hubctl status`.")
        return
    err.print("The hub is restarting. Waiting for it to answer again...")
    took = _wait_for_restart(state)
    err.print(f"[green]The hub is back[/] after {_uptime(int(took))}.")


def _wait_for_restart(state: State, limit: float = 600.0, pause: float = 5.0) -> float:
    """Until the hub has gone away and answers again. Returns the seconds it took.

    Uses the open level only, so no password is sent to a hub that is still starting.
    That level doesn't say how long the hub has been up, so
    a restart shows as two checks in a row without an answer, then an answer. If a hub
    does share its uptime there, the uptime decides instead.
    """
    begun = time.monotonic()
    context = _ssl_context(state)
    missed = 0  # checks in a row without an answer
    went_away = answers = False
    while (waited := time.monotonic() - begun) < limit:
        time.sleep(pause)
        answers = False
        try:
            client = open_hub(state.host, context, password=None, timeout=10)
            try:
                uptime = model.device_info(client).uptime_seconds
            finally:
                client.close()
        except UspError:  # an answer, from a hub that isn't ready yet (or is on its way down)
            missed = 0
            continue
        except (HubctlError, OSError):
            missed += 1
            went_away = went_away or missed >= 2
            continue
        missed, answers = 0, True
        waited = time.monotonic() - begun
        if went_away if uptime is None else uptime <= waited:
            return waited
    if answers:
        raise ConnectionFailed(
            f"the hub answers, but it doesn't seem to have restarted in the last {limit / 60:.0f} minutes"
        )
    raise ConnectionFailed(f"the hub hasn't come back after {limit / 60:.0f} minutes: check its lights")


# -- writes -----------------------------------------------------------------------


@app.command(name="set")
def set_cmd(
    ctx: typer.Context,
    path: Annotated[
        str, typer.Argument(metavar="PATH", help="Parameter path, e.g. Device.WiFi.SSID.3.Enable")
    ],
    value: Annotated[
        str, typer.Argument(metavar="VALUE", help="New value, or - to be asked for it (for a password).")
    ],
    allow_sensitive: Annotated[
        bool,
        typer.Option(
            "--allow-sensitive",
            help="Allow settings beyond everyday switches (DNS, firewall, passwords, remote management...).",
        ),
    ] = False,
    allow_risky: RiskyOpt = False,
    apply: ApplyOpt = False,
    plan: PlanOpt = None,
) -> None:
    """Change one raw TR-181 parameter (dry run unless --apply --plan ID)."""
    state = _state(ctx)
    if value == "-":
        value = _ask("New value", hidden=snapshot.is_secret(path))
    elif snapshot.is_secret(path):
        err.print("[yellow]Note:[/] a password typed here stays in your command history; `-` asks for it.")
    # The policy only has a say about port forwards: a mistake in it must not block other switches.
    rules = _policy(state) if changes.is_forward_path(path) else policy.Policy()
    with _session(state, need_admin=True) as hub:
        change = changes.plan_set(
            hub,
            path,
            value,
            allow_sensitive=allow_sensitive,
            deny_hosts=rules.deny_hosts,
            allow_ports=rules.allow_ports,
            allow_risky=allow_risky,
        )
        # Exactly what the hub has already: nothing to plan. (A value the hub keeps to itself has
        # no `before`, so a password is always written.)
        same = all(change.before.get(name) == new for name, new in change.params.items())
        _run_plan(state, hub, [] if same else [change], apply, plan)


@app.command()
def upnp(
    ctx: typer.Context,
    turn: Annotated[
        str | None,
        typer.Argument(metavar="on|off", help="'on' or 'off'. Leave out to show the current state."),
    ] = None,
    apply: ApplyOpt = False,
    plan: PlanOpt = None,
) -> None:
    """Show UPnP (devices opening ports on their own), or switch it (dry run unless --apply --plan ID)."""
    state = _state(ctx)
    if turn is not None and turn.lower() not in ("on", "off"):
        raise InvalidChange("say 'on' or 'off'")
    with _session(state, need_admin=True) as hub:
        if turn is None:
            enabled = model.upnp_enabled(hub)
            rules = [r for r in model.port_mappings(hub) if r.origin == "UPnP"]
            chains = model.pinhole_chains(hub)
            holes: list[model.Pinhole] | None = None
            seen = "pinholes can't be seen just now (the hub isn't listing its firewall)"
            if chains:  # the hub keeps that chain when it is empty: not listed is not the same as none
                now = model.now(hub)
                holes = [
                    p for p in model.pinholes(hub, chains) if p.enabled is not False and not p.expired(now)
                ]
                seen = _count(len(holes), "live NAT-PMP/PCP pinhole")
            if state.as_json:
                _emit_json({"enabled": enabled, "upnp_rules": rules, "pinholes": holes})
                return
            out.print(
                f"UPnP is {'on' if enabled else 'off' if enabled is False else 'unknown'}; "
                f"{_count(len(rules), 'port forward')} opened by UPnP, {seen}.",
                soft_wrap=True,
            )
            return
        _run_plan(state, hub, changes.plan_upnp(hub, turn.lower() == "on"), apply, plan)


def _parse_ports(text: str) -> tuple[int, int | None]:
    m = re.fullmatch(r"\s*([0-9]{1,5})(?:-([0-9]{1,5}))?\s*", text)
    if not m:
        raise InvalidChange(f"bad port {text!r} (use 32400 or 6881-6889)")
    first, last = int(m[1]), int(m[2]) if m[2] else None
    if first == 0 or last == 0:
        raise InvalidChange("port 0 doesn't exist (use 1-65535)")
    return first, last


def _parse_target(text: str) -> tuple[str, int | None]:
    m = re.fullmatch(r"\s*([0-9.]+)(?::([0-9]{1,5}))?\s*", text)
    if not m or (m[2] and int(m[2]) == 0):
        raise InvalidChange(f"bad target {text!r} (use 192.168.1.10 or 192.168.1.10:8080)")
    return m[1], int(m[2]) if m[2] else None


@portmap_app.command("add")
def portmap_add(
    ctx: typer.Context,
    name: Annotated[str, typer.Argument(metavar="NAME", help="Name shown in Hub Manager, e.g. plex.")],
    port: Annotated[str, typer.Option("--port", "-p", help="External port or range: 32400 or 6881-6889.")],
    to: Annotated[
        str, typer.Option("--to", help="LAN device, optionally with its port: 192.168.1.10[:32400].")
    ],
    proto: Annotated[str, typer.Option("--proto", help="TCP, UDP or BOTH.")] = "TCP",
    disabled: Annotated[bool, typer.Option("--disabled", help="Create the rule switched off.")] = False,
    allow_risky: RiskyOpt = False,
    apply: ApplyOpt = False,
    plan: PlanOpt = None,
) -> None:
    """Add a port forwarding rule (dry run unless --apply --plan ID)."""
    state = _state(ctx)
    protocol: changes.PortProtocol
    if proto.upper() == "TCP":
        protocol = "TCP"
    elif proto.upper() == "UDP":
        protocol = "UDP"
    elif proto.upper() == "BOTH":
        protocol = "BOTH"
    else:
        raise InvalidChange("--proto must be TCP, UDP or BOTH")
    external, external_end = _parse_ports(port)
    host, internal = _parse_target(to)
    rules = _policy(state)
    with _session(state, need_admin=True) as hub:
        planned = changes.plan_portmap_add(
            hub,
            name=name,
            protocol=protocol,
            external=external,
            external_end=external_end,
            to=host,
            internal_port=internal,
            enabled=not disabled,
            deny_hosts=rules.deny_hosts,
            allow_ports=rules.allow_ports,
            allow_risky=allow_risky,
        )
        _run_plan(state, hub, planned, apply, plan)


@portmap_app.command("delete")
def portmap_delete(
    ctx: typer.Context,
    indexes: Annotated[
        list[int] | None, typer.Argument(metavar="N", help="Rule numbers from `portmap list`.")
    ] = None,
    stale_upnp: Annotated[
        bool,
        typer.Option("--stale-upnp", help="Also every UPnP rule pointing at a device that isn't connected."),
    ] = False,
    apply: ApplyOpt = False,
    plan: PlanOpt = None,
) -> None:
    """Delete port forwarding rules (dry run unless --apply --plan ID)."""
    state = _state(ctx)
    wanted = list(indexes or [])
    if not wanted and not stale_upnp:
        raise InvalidChange("give rule numbers, or --stale-upnp")
    with _session(state, need_admin=True) as hub:
        if stale_upnp:
            wanted += [r.index for r in changes.stale_upnp_rules(hub) if r.index not in wanted]
        _run_plan(state, hub, changes.plan_portmap_delete(hub, wanted), apply, plan)


@portmap_app.command("edit")
def portmap_edit(
    ctx: typer.Context,
    index: Annotated[int, typer.Argument(metavar="N", help="Rule number from `portmap list`.")],
    name: Annotated[str | None, typer.Option("--name", help="New name.")] = None,
    port: Annotated[str | None, typer.Option("--port", "-p", help="New external port or range.")] = None,
    to: Annotated[
        str | None, typer.Option("--to", help="New device, optionally with its port: 192.168.1.10[:32400].")
    ] = None,
    allow_risky: RiskyOpt = False,
    apply: ApplyOpt = False,
    plan: PlanOpt = None,
) -> None:
    """Change a rule's name, ports or device without deleting it (dry run unless --apply --plan ID)."""
    if name is None and port is None and to is None:
        raise InvalidChange("give --name, --port and/or --to")
    state = _state(ctx)
    external, external_end = _parse_ports(port) if port is not None else (None, None)
    host, internal = _parse_target(to) if to is not None else (None, None)
    rules = _policy(state)
    with _session(state, need_admin=True) as hub:
        planned = changes.plan_portmap_edit(
            hub,
            index,
            name=name,
            to=host,
            internal_port=internal,
            external=external,
            external_end=external_end,
            deny_hosts=rules.deny_hosts,
            allow_ports=rules.allow_ports,
            allow_risky=allow_risky,
        )
        _run_plan(state, hub, planned, apply, plan)


def _toggle(
    ctx: typer.Context,
    indexes: list[int],
    enabled: bool,
    apply: bool,
    plan: str | None,
    allow_risky: bool = False,
) -> None:
    state = _state(ctx)
    rules = _policy(state) if enabled else policy.Policy()  # switching off needs nobody's leave
    with _session(state, need_admin=True) as hub:
        planned = changes.plan_portmap_enable(
            hub,
            indexes,
            enabled,
            deny_hosts=rules.deny_hosts,
            allow_ports=rules.allow_ports,
            allow_risky=allow_risky,
        )
        _run_plan(state, hub, planned, apply, plan)


@portmap_app.command("enable")
def portmap_enable(
    ctx: typer.Context,
    indexes: Annotated[list[int], typer.Argument(metavar="N", help="Rule numbers.")],
    allow_risky: RiskyOpt = False,
    apply: ApplyOpt = False,
    plan: PlanOpt = None,
) -> None:
    """Switch rules on, with the same checks as adding them (dry run unless --apply --plan ID)."""
    _toggle(ctx, indexes, True, apply, plan, allow_risky)


@portmap_app.command("disable")
def portmap_disable(
    ctx: typer.Context,
    indexes: Annotated[list[int], typer.Argument(metavar="N", help="Rule numbers.")],
    apply: ApplyOpt = False,
    plan: PlanOpt = None,
) -> None:
    """Switch rules off without deleting them (dry run unless --apply --plan ID)."""
    _toggle(ctx, indexes, False, apply, plan)


# -- audit ---------------------------------------------------------------------------


@app.command()
def audit(
    ctx: typer.Context,
    init: Annotated[
        bool, typer.Option("--init", help="Write a policy from the hub as it is now, for you to review.")
    ] = False,
    force: Annotated[
        bool, typer.Option("--force", help="With --init: overwrite an existing policy.")
    ] = False,
) -> None:
    """Check the hub against the policy file: forwards, pinholes, firewall, UPnP, Wi-Fi, DNS, reservations.

    Exit code 1 if any check failed (warnings don't count).
    """
    state = _state(ctx)
    path = state.policy_path or policy.default_path()
    if init:
        if path.exists() and not force:
            raise PolicyError(f"{path} already exists; review it, or add --force to overwrite it")
        # deny_hosts and allow_ports are your own rules, not something the hub can be asked for.
        old, unreadable = None, False
        try:
            old = policy.load(path)
        except PolicyError:
            unreadable = True
        with _session(state, need_admin=True) as hub:
            made = audit_mod.policy_from_hub(hub)
        if old is not None:
            made.deny_hosts, made.allow_ports = old.deny_hosts, old.allow_ports
        _warn_if_private_copy()
        kept = policy.keep_old(path)
        policy.save(made, path)
        if kept is not None:
            err.print(f"The old policy is kept as {_safe(kept)}", soft_wrap=True)
        if old is not None and (old.deny_hosts or old.allow_ports):
            err.print("Its deny_hosts and allow_ports were carried over.")
        if unreadable:
            err.print(
                "[yellow]Note:[/] the old policy couldn't be read, so its deny_hosts and allow_ports "
                "were not carried over: copy them from the kept file by hand."
            )
        for note in made.notes:
            err.print(f"[yellow]Not in the policy:[/] {_safe(note)}", soft_wrap=True)
        for forward in made.forwards or []:
            if forward.remark:
                err.print(
                    f"[yellow]Look at this one:[/] {_safe(forward.describe())}: {_safe(forward.remark)}",
                    soft_wrap=True,
                )
        err.print(
            f"Wrote {_safe(path)} from the hub as it is now. Read it, delete anything that shouldn't be "
            "there, add `deny_hosts`, then run `hubctl audit`.",
            soft_wrap=True,
        )
        return
    rules = policy.load(path)
    if rules is None:
        raise PolicyError(
            f"no policy at {path}: run `hubctl audit --init` to write one from the hub as it is now"
        )
    with _session(state, need_admin=True) as hub:
        findings = audit_mod.run(hub, rules)
    failed = [f for f in findings if f.status == "fail"]
    if state.as_json:
        _emit_json({"ok": not failed, "policy": str(path), "findings": findings})
    else:
        table = _table("Check", "Result", "Detail", title=f"Audit of {state.host}")
        colour = {"ok": "green", "warn": "yellow", "fail": "red"}
        for f in findings:
            table.add_row(f.check, Text(f.status.upper(), style=colour[f.status]), f.text)
        _show(table)
        warned = sum(f.status == "warn" for f in findings)
        out.print(f"{len(failed)} failed, {warned} warning(s), {len(findings) - len(failed) - warned} ok")
    if failed:
        raise typer.Exit(1)


# -- known devices ------------------------------------------------------------------------


@known_app.callback(invoke_without_command=True)
def known_list(ctx: typer.Context) -> None:
    """Known devices, so `watch` and `devices` can flag new ones. Lists them without a subcommand."""
    if ctx.invoked_subcommand is None:
        _show_known(ctx)


@known_app.command("list")
def known_list_cmd(ctx: typer.Context) -> None:
    """List the known devices."""
    _show_known(ctx)


def _show_known(ctx: typer.Context) -> None:
    state = _state(ctx)
    devices = known.load()
    if devices is None:
        err.print("No known-devices list yet: run `hubctl known baseline`.")
        if state.as_json:
            _emit_json([])
        return
    if state.as_json:
        _emit_json(list(devices.values()))
        return
    table = _table("MAC", "Name", "First seen", title=_count(len(devices), "known device"))
    for d in devices.values():
        table.add_row(d.mac, d.name or "-", d.first_seen)
    _show(table)


@known_app.command("baseline")
def known_baseline(ctx: typer.Context) -> None:
    """Mark every device the hub knows now (connected or not) as known."""
    state = _state(ctx)
    with _session(state, need_admin=True) as hub:
        hosts = model.hosts(hub)
    if not hosts:  # the hub's table is empty for a moment now and then: an empty list would be no baseline
        raise InvalidChange("the hub lists no devices right now; try again in a minute")
    _warn_if_private_copy()
    with known.locked():
        devices = known.load() or {}
        added = known.remember(devices, hosts)
        where = known.save(devices)
    err.print(f"{len(added)} added, {len(devices)} known in total ({_safe(where)})", soft_wrap=True)


@known_app.command("add")
def known_add(
    ctx: typer.Context,
    mac: Annotated[str, typer.Argument(metavar="MAC", help="MAC address.")],
    name: Annotated[str | None, typer.Option("--name", help="A name to remember it by.")] = None,
) -> None:
    """Mark one device as known."""
    _warn_if_private_copy()
    with known.locked():
        devices = known.load()
        if devices is None:  # a list of one would have `watch` report every other device as new
            raise InvalidChange("there is no known-devices list yet: run `hubctl known baseline` first")
        try:
            entry = known.add(devices, mac, name)
        except ValueError as exc:
            raise InvalidChange(str(exc)) from exc
        known.save(devices)
    err.print(_safe(f"Known: {entry.mac} {entry.name or ''}".rstrip()))


@known_app.command("forget")
def known_forget(
    ctx: typer.Context, mac: Annotated[str, typer.Argument(metavar="MAC", help="MAC address.")]
) -> None:
    """Forget one device (it will be reported as new next time it connects)."""
    _warn_if_private_copy()
    wanted = known.norm_mac(mac)
    with known.locked():
        devices = known.load() or {}
        if wanted is None or wanted not in devices:
            raise InvalidChange(f"{mac!r} is not in the known-devices list")
        del devices[wanted]
        known.save(devices)
    known.forget_seen(wanted)
    err.print(f"Forgot {_safe(wanted)}")


# -- watch --------------------------------------------------------------------------


def _notifier(host: str, webhooks: list[str], toast: bool, kinds: str) -> notify_mod.Notifier | None:
    sinks: list[notify_mod.Sink] = []
    try:
        wanted = notify_mod.parse_kinds(kinds)
        sinks += [notify_mod.Webhook(url) for url in webhooks]
        if toast:
            sinks.append(notify_mod.Toast())
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from exc
    if not sinks:
        return None
    return notify_mod.Notifier(
        sinks,
        hub=host,
        kinds=wanted,
        on_error=lambda text: err.print(f"[yellow]Notification failed:[/] {_safe(text)}"),
        on_recovered=lambda text: err.print(f"[dim]Notification working again: {_safe(text)}[/]"),
    )


WebhookOpt = Annotated[
    list[str] | None,
    typer.Option(
        "--webhook",
        envvar="HUBCTL_WEBHOOK",
        help="Send events to this URL (ntfy, Discord, Slack or any JSON webhook). "
        "It must be https unless the host is on your own network. If the URL doesn't show "
        "which of them it is, put ntfy+, discord+, slack+ or json+ in front of it. Repeatable.",
    ),
]
ToastOpt = Annotated[bool, typer.Option("--toast", help="Show events as desktop notifications.")]


@app.command()
def watch(
    ctx: typer.Context,
    interval: Annotated[float, typer.Option(min=5, max=86400, help="Seconds between checks.")] = 30.0,
    count: Annotated[int | None, typer.Option(min=1, help="Stop after this many checks.")] = None,
    max_failures: Annotated[
        int,
        typer.Option(
            min=1, help="Give up after this many failed reconnects in a row (they back off up to 10 min)."
        ),
    ] = 10,
    new_devices: Annotated[
        bool, typer.Option("--new-devices/--no-new-devices", help="Report devices never seen before.")
    ] = True,
    webhook: WebhookOpt = None,
    toast: ToastOpt = False,
    notify_on: Annotated[
        str,
        typer.Option(
            help="Which events notify: default (new devices, WAN, forwards, new pinholes, UPnP), "
            "all (also joins, leaves, address changes, closed pinholes), "
            "or a comma list of kinds such as device-new,wan-down."
        ),
    ] = "default",
) -> None:
    """Report devices joining/leaving/new, WAN changes, new forwards and pinholes, UPnP switches."""
    state = _state(ctx)
    notifier = _notifier(state.host, webhook or [], toast, notify_on)
    holder: dict[str, UspClient | None] = {"client": None}
    failures = 0

    def drop() -> None:
        client, holder["client"] = holder["client"], None
        if client is not None:
            client.close()

    def read() -> watch_mod.State:
        nonlocal failures
        while True:
            try:
                if holder["client"] is None:
                    holder["client"] = _connect(state, need_admin=True)
                client = holder["client"]
                assert client is not None
                result = watch_mod.read_state(client)
                failures = 0
                return result
            except (ConnectionFailed, RequestTimeout, UspError) as exc:
                # Each reconnect sends the admin password again: back off, and give up
                # in the end, so a hub that keeps dropping us can't be hammered into a lockout.
                # A UspError is an answer (a hub that has just restarted answers before its
                # tables are ready), so then the connection is kept.
                if not isinstance(exc, UspError):
                    drop()
                failures += 1
                if failures >= max_failures:
                    raise ConnectionFailed(
                        f"gave up after {failures} failed attempts in a row ({exc})"
                    ) from exc
                # 2 ** 16 is far past MAX_BACKOFF for any interval; uncapped, the power outgrows a float.
                delay = min(interval * 2 ** min(failures - 1, 16), MAX_BACKOFF)
                err.print(f"[yellow]Lost the hub ({_safe(exc)}); retrying in {delay:.0f} s[/]")
                time.sleep(delay)

    def send(last: bool = False) -> None:
        if notifier is not None:
            reached = notifier.flush(last=last)
            if extra is not None:
                extra.delivered(reached)

    def nap() -> None:
        send()
        time.sleep(interval)

    # Said before the first line, not after "Watching...": no login, or no pinned certificate.
    _password(state, need_admin=True)
    _ssl_context(state)
    if new_devices:
        _warn_if_private_copy()
    # With somewhere to send it, a new device only counts as reported once its alert has gone out.
    hold = notifier is not None and "device-new" in notifier.kinds
    extra = watch_mod.NewDevices(hold=hold) if new_devices else None
    if not state.as_json:
        err.print(f"Watching {_safe(state.host)} every {interval:.0f} s. Ctrl+C to stop.")
        if extra is not None and extra.baselined:
            err.print("[dim]No known-devices list yet: the devices seen now become the baseline.[/]")
    try:
        for event in watch_mod.poll(read, nap, count, extra, pause=lambda: time.sleep(watch_mod.SECOND_LOOK)):
            if notifier is not None:
                notifier.add(event)
            if state.as_json:  # one event per line; not through Rich, which would read [x] as markup
                print(json.dumps(dataclasses.asdict(event)), flush=True)
            else:
                colour = (
                    "red"
                    if event.kind in ("device-new", "wan-down", "pinhole-added", "portmap-added")
                    else "default"
                )
                out.print(f"{event.time}  [{colour}]{_safe(event.text)}[/]", highlight=False, soft_wrap=True)
    except KeyboardInterrupt:
        pass
    finally:
        try:
            send(last=True)
            if extra is not None and extra.held:
                waiting = len(extra.held)
                err.print(
                    f"[yellow]Note:[/] no notification went out for {_count(waiting, 'new device')}: "
                    f"the next run of watch reports {'it' if waiting == 1 else 'them'} again"
                )
        finally:
            drop()


@app.command("notify-test")
def notify_test(ctx: typer.Context, webhook: WebhookOpt = None, toast: ToastOpt = False) -> None:
    """Send a test notification, to check --webhook / --toast before relying on `watch`."""
    state = _state(ctx)
    notifier = _notifier(state.host, webhook or [], toast, "all")
    if notifier is None:
        err.print("[red]Error:[/] give --webhook URL and/or --toast")
        raise typer.Exit(2)
    failures: list[str] = []
    notifier.on_error = failures.append
    notifier.add(watch_mod.Event("device-new", "hubctl notify-test: this is only a test"))
    notifier.flush(last=True)
    for text in failures:
        err.print(f"[red]Failed:[/] {_safe(text)}")
    sent = len(notifier.sinks) - len(failures)
    names = [sink.name for sink in notifier.sinks]
    if state.as_json:
        _emit_json({"sent": sent, "of": len(names), "to": names, "failed": failures})
    else:
        out.print(f"Sent to {sent} of {len(names)}: {_safe(', '.join(names))}")
    if failures:
        raise typer.Exit(1)


def _forgiving_output() -> None:
    """A character this console can't show becomes '?' instead of ending the program."""
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, io.TextIOWrapper):
            stream.reconfigure(errors="replace")


def _reader_gone(exc: OSError) -> bool:
    """True if the program reading our output went away (`hubctl ... | head -1`).

    Windows reports that as "Invalid argument" where other systems say "Broken pipe".
    """
    if isinstance(exc, BrokenPipeError):
        return True
    if exc.errno != errno.EINVAL or exc.filename is not None:
        return False
    try:
        sys.stdout.flush()
    except (OSError, ValueError):
        return True
    return False


def _quiet_exit() -> None:
    """Leave without the complaint Python makes when its last flush finds the pipe closed."""
    with suppress(OSError, ValueError):
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
    sys.exit(1)


class _Warnings(logging.Handler):
    """What hubctl's own modules log (a temporary row that couldn't be removed, say) as one
    line on stderr. Left to Python the text would go out as it is, and some of it is the hub's."""

    def emit(self, record: logging.LogRecord) -> None:
        text = record.getMessage()
        if record.exc_info and record.exc_info[1] is not None:
            text += f" ({type(record.exc_info[1]).__name__}: {record.exc_info[1]})"
        err.print(f"[yellow]Warning:[/] {_safe(text)}", soft_wrap=True)


def _own_warnings() -> None:
    package = logging.getLogger("hubctl")
    if not any(isinstance(handler, _Warnings) for handler in package.handlers):
        package.addHandler(_Warnings(level=logging.WARNING))
    package.propagate = False


def run() -> None:
    """Console-script entry point with friendly error messages."""
    _forgiving_output()
    _own_warnings()
    try:
        # windows_expand_args=False: on Windows Typer would otherwise put every argument
        # through ~, %VAR%, $VAR and wildcard expansion, so `Pa$$w0rd` arrived as `Pa$w0rd`.
        app(windows_expand_args=False)
    except NotLoggedIn as exc:
        err.print(f"[yellow]Not logged in:[/] {_safe(exc)}", soft_wrap=True)
        sys.exit(4)
    except AuthenticationFailed as exc:
        err.print(
            f"[red]Login failed:[/] {_safe(exc)}. Run `hubctl login` if the password changed.", soft_wrap=True
        )
        sys.exit(3)
    except InvalidChange as exc:
        err.print(f"[red]Not changed:[/] {_safe(exc)}", soft_wrap=True)
        sys.exit(5)
    except CertificateNotPinned as exc:
        err.print(f"[yellow]Certificate not pinned:[/] {_safe(exc)}", soft_wrap=True)
        sys.exit(2)
    except CertificateMismatch as exc:
        err.print(f"[red]Certificate check failed:[/] {_safe(exc)}. See `hubctl trust`.", soft_wrap=True)
        sys.exit(2)
    except HubctlError as exc:
        err.print(f"[red]Error:[/] {_safe(exc)}", soft_wrap=True)
        sys.exit(1)
    except OSError as exc:  # a file that can't be read or written, a full disk, a closed pipe
        if _reader_gone(exc):
            _quiet_exit()
        err.print(f"[red]Error:[/] {_safe(exc)}", soft_wrap=True)
        sys.exit(1)
    except UnicodeError as exc:  # bytes on the command line that aren't text, for one
        err.print(f"[red]Error:[/] text that can't be read or sent as Unicode ({_safe(exc)})", soft_wrap=True)
        sys.exit(1)


if __name__ == "__main__":
    run()
