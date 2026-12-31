"""Whole-tree snapshots of the hub's data model: dump, redact, compare, browse.

A full ``Get Device.`` takes several seconds and returns
thousands of parameters. The hub returns Wi-Fi passphrases in clear text, so
snapshots redact anything that looks like a secret unless asked not to.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from hubctl import files, trust
from hubctl.errors import HubctlError, SnapshotError
from hubctl.model import Getter, _get_optional

FORMAT = "hubctl-snapshot/1"
REDACTED = "<redacted>"
_SECRET = re.compile(
    r"(?i)password|passphrase|passwd|passcode|passkey|pwd|psk|presharedkey|privatekey|secret|wepkey|token"
    r"|credential|username|(key|keyvalue|pin|pincode|cookie)$"
)
# Names that say something about a secret without holding one: PasswordRequired, PasswordUserSelectable.
_NO_SECRET = re.compile(r"(?i)(required|enabled?|supported|selectable|interval|length|status)$")
KEEP_DEFAULT = 50  # automatic before-change snapshots kept per hub (HUBCTL_BACKUP_KEEP)
# Counters and clocks that change on every read; ignored by `diff` unless asked.
_VOLATILE = re.compile(
    r"(?i)(Stats\.|\.UpTime$|LeaseTimeRemaining$|LastChange$|CurrentLocalTime$|Lifetime$|"
    r"\.CurrentCycleElement\.|"
    r"\.(Noise|SignalStrength|LastDataDownlinkRate|LastDataUplinkRate|Retransmissions)$)"
)


def is_secret(path: str) -> bool:
    name = path.rsplit(".", 1)[-1]
    return bool(_SECRET.search(name)) and not _NO_SECRET.search(name)


def redact(params: Mapping[str, str]) -> dict[str, str]:
    return {k: (REDACTED if v and is_secret(k) else v) for k, v in params.items()}


@dataclass
class Snapshot:
    host: str
    taken: str  # ISO 8601, UTC
    model: str | None
    firmware: str | None
    redacted: bool
    params: dict[str, str] = field(default_factory=dict)
    format: str = FORMAT
    root: str | None = "Device."  # the part of the tree it holds; None in files from before 0.6
    serial: str | None = None  # the hub's serial number: every Smart Hub answers at the same address

    def covers(self, table: str) -> bool:
        """True if this snapshot recorded ``table``, so a row it lacks really wasn't there.

        Older files don't say what part of the tree they hold: those count only
        if they look like a dump of the whole hub. Having rows of the table is
        not enough, because a dump of one row has those too.
        """
        if self.root is not None:
            return table.startswith(self.root)
        whole = ("Device.DeviceInfo.", "Device.IP.", "Device.Hosts.", "Device.DHCPv4.")
        return all(any(k.startswith(part) for k in self.params) for part in whole)


def take(hub: Getter, host: str, *, include_secrets: bool = False, root: str = "Device.") -> Snapshot:
    flat = {k: v for res in hub.get(root) for k, v in res.full().items()}
    serial = flat.get("Device.DeviceInfo.SerialNumber")
    if serial is None:  # a dump of one part of the tree: ask, so that it still says which hub it is of
        try:
            answer = _get_optional(hub, "Device.DeviceInfo.SerialNumber")
        except HubctlError:
            answer = []  # what was asked for has been read: it is not thrown away over this
        serial = next((res.params.get("SerialNumber") for res in answer), None)
    return Snapshot(
        host=host,
        taken=datetime.now(UTC).isoformat(timespec="seconds"),
        model=flat.get("Device.DeviceInfo.ModelName"),
        firmware=flat.get("Device.DeviceInfo.SoftwareVersion"),
        redacted=not include_secrets,
        params=dict(sorted((flat if include_secrets else redact(flat)).items())),
        root=root,
        serial=serial or None,
    )


def save(snap: Snapshot, path: Path) -> Path:
    return files.write_text(path, json.dumps(asdict(snap), indent=1), private=True)


def load(path: Path) -> Snapshot:
    """Read a snapshot. A bare file name that isn't here is looked for in the backup folder."""
    if not path.exists() and path.name == str(path) and (backup_dir() / path).exists():
        path = backup_dir() / path
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise SnapshotError(f"can't read {path}: {exc.strerror or exc}") from exc
    except RecursionError as exc:  # brackets nested thousands deep
        raise SnapshotError(f"{path} is not a hubctl snapshot (it is nested too deep)") from exc
    except ValueError as exc:
        raise SnapshotError(f"{path} is not a hubctl snapshot ({exc})") from exc
    if not isinstance(data, dict) or data.get("format") != FORMAT:
        raise SnapshotError(f"{path} is not a hubctl snapshot")
    params = data.get("params")
    if not isinstance(params, dict) or not all(isinstance(v, str) for v in params.values()):
        raise SnapshotError(f"{path} is damaged: its parameters can't be read")
    try:
        snap = Snapshot(**{"root": None, **data})
    except TypeError as exc:
        raise SnapshotError(f"{path} was not written by this version of hubctl ({exc})") from exc
    if not (isinstance(snap.host, str) and isinstance(snap.taken, str) and isinstance(snap.root, str | None)):
        raise SnapshotError(f"{path} is damaged: its host, time or root is not text")
    return snap


@dataclass(frozen=True)
class Backup:
    path: Path
    host: str
    taken: datetime  # UTC
    reason: str  # before-change, dump, ...
    bytes: int


_BACKUP_NAME = re.compile(r"(?P<host>.+)-(?P<stamp>\d{8}-\d{6})(?:-(?P<nth>\d+))?-(?P<reason>[a-z-]+)\.json")


def backups() -> list[Backup]:
    """The snapshots in the backup folder, newest first."""
    out: list[tuple[tuple[datetime, int, str], Backup]] = []
    folder = backup_dir()
    for path in folder.glob("*.json") if folder.is_dir() else ():
        m = _BACKUP_NAME.fullmatch(path.name)
        if m:
            try:
                taken = datetime.strptime(m["stamp"], "%Y%m%d-%H%M%S").replace(tzinfo=UTC)
            except ValueError:  # 20261332: not one of ours
                continue
            # Within one second the number in the name gives the order (the first has none).
            order = (taken, int(m["nth"] or 1), path.name)
            out.append((order, Backup(path, m["host"], taken, m["reason"], path.stat().st_size)))
    return [backup for _, backup in sorted(out, key=lambda pair: pair[0], reverse=True)]


def backup_dir() -> Path:
    """Where automatic pre-change snapshots go: ``HUBCTL_BACKUP_DIR`` or ``<config>/backups``."""
    override = os.environ.get("HUBCTL_BACKUP_DIR")
    return Path(override) if override else trust.config_dir() / "backups"


def _safe_host(host: str) -> str:
    return re.sub(r"[^A-Za-z0-9.-]", "_", host)


def save_backup(snap: Snapshot, reason: str = "backup") -> Path:
    """Save to the backup folder. Automatic ``before-change`` snapshots are pruned to the newest
    ``HUBCTL_BACKUP_KEEP`` (default 50) per hub; manual dumps are never pruned."""
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    path = backup_dir() / f"{_safe_host(snap.host)}-{stamp}-{reason}.json"
    extra = 1
    while not _claim(path):  # two in the same second: never overwrite one
        extra += 1
        path = path.with_name(f"{_safe_host(snap.host)}-{stamp}-{extra}-{reason}.json")
    try:
        save(snap, path)
    except BaseException:
        with contextlib.suppress(OSError):
            path.unlink()  # don't leave the empty file that held the name
        raise
    if reason == "before-change":
        prune(snap.host, reason, spare=path)
    return path


def _claim(path: Path) -> bool:
    """Create ``path`` as an empty file, unless it exists. Of two programs asking at once, one gets it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.close(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
    except FileExistsError:
        return False
    return True


def backup_keep() -> int:
    try:
        return max(1, int(os.environ.get("HUBCTL_BACKUP_KEEP", KEEP_DEFAULT)))
    except ValueError:
        return KEEP_DEFAULT


def prune(
    host: str, reason: str = "before-change", keep: int | None = None, spare: Path | None = None
) -> list[Path]:
    """Delete all but the newest ``keep`` snapshots of one kind for one hub. Returns what went.

    ``spare`` is one of those kept whatever its date: the snapshot just saved must not go
    because files from a clock that ran ahead look newer.
    """
    keep = backup_keep() if keep is None else keep
    found = [b.path for b in backups() if b.host == _safe_host(host) and b.reason == reason]
    if spare is not None and spare in found:
        found.remove(spare)
        keep -= 1
    gone: list[Path] = []
    for path in found[max(keep, 0) :]:
        with contextlib.suppress(OSError):  # in use by another program: it goes next time
            path.unlink(missing_ok=True)
            gone.append(path)
    return gone


@dataclass(frozen=True)
class Diff:
    added: dict[str, str]
    removed: dict[str, str]
    changed: dict[str, tuple[str, str]]

    def __bool__(self) -> bool:
        return bool(self.added or self.removed or self.changed)


def diff(old: Mapping[str, str], new: Mapping[str, str], *, include_volatile: bool = False) -> Diff:
    def keep(path: str) -> bool:
        return include_volatile or not _VOLATILE.search(path)

    return Diff(
        added={k: new[k] for k in sorted(new.keys() - old.keys()) if keep(k)},
        removed={k: old[k] for k in sorted(old.keys() - new.keys()) if keep(k)},
        changed={
            k: (old[k], new[k]) for k in sorted(old.keys() & new.keys()) if old[k] != new[k] and keep(k)
        },
    )


@dataclass(frozen=True)
class Child:
    name: str  # "Host.", "Host.{i}." for tables, or a parameter name
    is_object: bool
    value: str | None = None  # parameters only
    instances: list[int] = field(default_factory=list)  # tables only
    params_below: int = 0  # objects only


def children(params: Mapping[str, str], prefix: str) -> list[Child]:
    """The direct children of ``prefix`` (an object path ending in '.'), for browsing."""
    if not prefix.endswith("."):
        prefix += "."
    objects: dict[str, int] = {}
    tables: dict[str, set[int]] = {}
    leaves: dict[str, str] = {}
    for key, value in params.items():
        if not key.startswith(prefix):
            continue
        rest = key[len(prefix) :]
        head, dot, tail = rest.partition(".")
        if not dot:
            leaves[head] = value
            continue
        nxt = tail.partition(".")[0]
        if nxt.isdigit() and "." in tail:
            tables.setdefault(head, set()).add(int(nxt))
        objects[head] = objects.get(head, 0) + 1
    out: list[Child] = []
    for name in sorted(objects):
        if name.isdigit():
            out.append(Child(f"{name}.", True, params_below=objects[name]))
        elif name in tables:
            out.append(
                Child(f"{name}.{{i}}.", True, instances=sorted(tables[name]), params_below=objects[name])
            )
        else:
            out.append(Child(f"{name}.", True, params_below=objects[name]))
    out.sort(key=lambda c: (int(c.name[:-1]) if c.name[:-1].isdigit() else 0, c.name))
    out += [Child(name, False, value=leaves[name]) for name in sorted(leaves)]
    return out
