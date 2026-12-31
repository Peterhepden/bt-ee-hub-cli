"""Known devices: the MAC addresses you've seen before, so new ones stand out.

Stored as ``<config>/known-devices.json``. `hubctl known baseline` marks
everything the hub knows now; after that `hubctl watch` reports any device
with a new MAC address as ``device-new``, and `hubctl devices` marks it as new
until you accept it.

Only you add devices to that list. What `watch` has already reported goes in a
separate ``seen-devices.json``, so it doesn't repeat itself, and a stranger it
reported still counts as new everywhere else until you accept it.

Note: phones and laptops use a random ("private") MAC per network by default,
and may change it, so a known device can reappear as new now and then.
"""

from __future__ import annotations

import json
import re
from collections.abc import Collection, Iterable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from hubctl import files, model, trust
from hubctl.errors import KnownDevicesError

FORMAT = "hubctl-known/1"
SEEN_FORMAT = "hubctl-seen/1"


@dataclass(frozen=True)
class KnownDevice:
    mac: str
    name: str | None
    first_seen: str


def path() -> Path:
    return trust.config_dir() / "known-devices.json"


def seen_path() -> Path:
    return trust.config_dir() / "seen-devices.json"


_PAIRS = re.compile(r"^[0-9a-f]{1,2}([:-][0-9a-f]{1,2}){5}$")
_CISCO = re.compile(r"^[0-9a-f]{4}([.-][0-9a-f]{4}){2}$")
_PLAIN = re.compile(r"^[0-9a-f]{12}$")


def norm_mac(mac: str) -> str | None:
    """``aa:bb:cc:dd:ee:ff`` from that, ``AA-BB-…``, ``aabb.ccdd.eeff``, ``aabb-ccdd-eeff``,
    ``aabbccddeeff`` or ``a:b:c:d:e:f`` (macOS leaves out a leading zero); else None."""
    text = mac.strip().lower()
    if _PAIRS.match(text):
        return ":".join(pair.zfill(2) for pair in re.split("[:-]", text))
    if not (_CISCO.match(text) or _PLAIN.match(text)):
        return None
    digits = re.sub(r"[^0-9a-f]", "", text)
    return ":".join(digits[i : i + 2] for i in range(0, 12, 2))


def is_private_mac(mac: str | None) -> bool:
    """True for a made-up address: the kind phones and laptops invent per network, not a maker's own."""
    clean = norm_mac(mac or "")
    return clean is not None and int(clean[:2], 16) & 0b11 == 0b10


def _read(source: Path, fmt: str) -> dict[str, Any] | None:
    try:
        data = json.loads(source.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise KnownDevicesError(f"can't read {source}: {exc}") from exc
    except (ValueError, RecursionError) as exc:  # RecursionError: brackets nested thousands deep
        why = "it is nested too deep" if isinstance(exc, RecursionError) else exc
        raise KnownDevicesError(f"{source} is damaged ({why}): fix it, or delete it to start again") from exc
    if not isinstance(data, dict) or data.get("format") != fmt:
        raise KnownDevicesError(f"{source} is not a hubctl known-devices file")
    return data


def load() -> dict[str, KnownDevice] | None:
    """The known devices by MAC, or None if no baseline has been made yet."""
    data = _read(path(), FORMAT)
    if data is None:
        return None
    rows = data.get("devices") or {}
    if not isinstance(rows, dict):
        raise KnownDevicesError(f"{path()} is not a hubctl known-devices file")
    out: dict[str, KnownDevice] = {}
    for mac, row in rows.items():
        clean = norm_mac(mac)
        if clean is None:
            raise KnownDevicesError(f"{path()}: {mac!r} is not a MAC address")
        info = row if isinstance(row, dict) else {}
        name = info.get("name")
        out[clean] = KnownDevice(clean, str(name) if name else None, str(info.get("first_seen") or ""))
    return out


def locked() -> AbstractContextManager[None]:
    """Keeps the list to one program from `load` to `save`. Of two that change it at once
    without this, the second writes over what the first added."""
    return files.locked(path())


def save(devices: dict[str, KnownDevice]) -> Path:
    body = {
        "format": FORMAT,
        "devices": {mac: {"name": d.name, "first_seen": d.first_seen} for mac, d in sorted(devices.items())},
    }
    # Who lives here and what they own: for the owner of the file only.
    return files.write_text(path(), json.dumps(body, indent=1), private=True)


def load_seen() -> set[str]:
    """MAC addresses `watch` has reported as new already. A damaged file only means repeated reports."""
    try:
        data = _read(seen_path(), SEEN_FORMAT)
    except KnownDevicesError:
        return set()
    macs = (data or {}).get("macs")
    return {m for m in macs if isinstance(m, str)} if isinstance(macs, list) else set()


def save_seen(macs: Collection[str]) -> Path:
    """Add ``macs`` to the reported ones. Whatever another program added meanwhile stays."""
    with files.locked(seen_path()):
        return _write_seen(load_seen() | set(macs))


def forget_seen(mac: str) -> None:
    """Take ``mac`` out of the reported ones, so that `watch` reports it again."""
    with files.locked(seen_path()):
        seen = load_seen()
        if mac in seen:
            _write_seen(seen - {mac})


def _write_seen(macs: Collection[str]) -> Path:
    body = {"format": SEEN_FORMAT, "macs": sorted(macs)}
    return files.write_text(seen_path(), json.dumps(body, indent=1), private=True)


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def unknown(hosts: Iterable[model.Host], devices: Collection[str]) -> list[model.Host]:
    """Hosts whose MAC address isn't known (hosts without a MAC are ignored)."""
    out: list[model.Host] = []
    seen: set[str] = set()
    for h in hosts:
        mac = norm_mac(h.mac_address or "")
        if mac and mac not in devices and mac not in seen:
            seen.add(mac)
            out.append(h)
    return out


def remember(devices: dict[str, KnownDevice], hosts: Iterable[model.Host]) -> list[KnownDevice]:
    """Add these hosts to ``devices`` (in place). Returns the ones that were new."""
    added: list[KnownDevice] = []
    for h in hosts:
        mac = norm_mac(h.mac_address or "")
        if mac and mac not in devices:
            devices[mac] = KnownDevice(mac, h.label, _now())
            added.append(devices[mac])
    return added


def add(devices: dict[str, KnownDevice], mac: str, name: str | None = None) -> KnownDevice:
    clean = norm_mac(mac)
    if clean is None:
        raise ValueError(f"{mac!r} is not a MAC address (aa:bb:cc:dd:ee:ff)")
    devices[clean] = devices.get(clean) or KnownDevice(clean, name, _now())
    if name and devices[clean].name != name:
        devices[clean] = KnownDevice(clean, name, devices[clean].first_seen)
    return devices[clean]
