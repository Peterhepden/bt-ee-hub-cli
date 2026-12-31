"""Certificate pinning for the hub's HTTPS/WSS endpoint.

The hub's certificate is issued by a private BT CA and names ``bthomehub.home``,
so normal verification cannot work. Instead of disabling verification, hubctl
pins the certificate once (`hubctl trust` or `hubctl login`, after you confirm
its fingerprint) and afterwards accepts only that exact certificate: it is the
sole trust anchor, with partial-chain verification so a non-root anchor is
allowed. Its dates are not checked: the pin is the identity, and the hub's
certificate expires long before most hubs are replaced.

Limit: the certificate looks the same on every hub with the same
firmware (issuer "BT Hub Intermediate CA-firmware"). The pin proves you're
talking to *a* hub of this kind with that firmware, not necessarily *your* hub.
"""

from __future__ import annotations

import ctypes
import hashlib
import os
import re
import ssl
import sys
from pathlib import Path
from urllib.parse import urlsplit

from hubctl import files
from hubctl.errors import CertificateNotPinned, ConnectionFailed

# OpenSSL's X509_V_FLAG_NO_CHECK_TIME (not exposed by the ssl module).
_NO_CHECK_TIME = 0x200000
_CERTIFICATE = re.compile(r"-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----", re.DOTALL)


def config_dir() -> Path:
    """Where hubctl keeps its files: ``HUBCTL_CONFIG_DIR``; else ``hubctl`` under ``%APPDATA%`` on
    Windows, under ``$XDG_CONFIG_HOME`` elsewhere; else ``~/.config/hubctl``."""
    override = os.environ.get("HUBCTL_CONFIG_DIR")
    if override:
        return Path(override)
    appdata = os.environ.get("APPDATA") if sys.platform == "win32" else None
    if appdata:
        return Path(appdata) / "hubctl"
    xdg = os.environ.get("XDG_CONFIG_HOME") or ""
    # The XDG rules: a path that is not absolute is not valid and is to be passed over.
    base = Path(xdg) if os.path.isabs(xdg) else Path.home() / ".config"
    return base / "hubctl"


def in_app_package() -> bool:
    """True if Windows runs this inside an app package (a desktop app from the Store or an MSIX).

    Such a program gets a private copy of %APPDATA%: what it writes there is
    invisible to a normal terminal and to every other program.
    """
    if sys.platform != "win32":
        return False
    length = ctypes.c_uint32(0)
    try:
        code = ctypes.windll.kernel32.GetCurrentPackageFullName(ctypes.byref(length), None)
    except (AttributeError, OSError):
        return False
    return bool(code == 122)  # ERROR_INSUFFICIENT_BUFFER: there is a name. 15700 means no package


def _cert_path(host: str) -> Path:
    safe = "".join(ch if ch.isalnum() or ch in ".-" else "_" for ch in host)
    return config_dir() / "certs" / f"{safe}.pem"


def fetch_certificate(host: str, port: int = 443, timeout: float = 10.0) -> str:
    """Download the certificate the server presents, without verifying it.

    ``host`` is what ``--host`` takes: a name or an address, an IPv6 address in square brackets,
    and a port of its own if it names one (``192.168.1.254:8443``).
    """
    wrong = ConnectionFailed(f"{host!r} is not a host name or address: check --host")
    try:
        parts = urlsplit(f"//{host}")
        name, own_port = parts.hostname, parts.port
    except ValueError:  # a port that is not a number, brackets that don't close
        raise wrong from None
    if not name or parts.username is not None or parts.path or parts.query or parts.fragment:
        raise wrong
    try:
        return ssl.get_server_certificate((name, own_port or port), timeout=timeout)
    except OSError as exc:
        raise ConnectionFailed(
            f"cannot fetch the certificate from {name} (port {own_port or port}): {exc}"
        ) from exc
    except ValueError:  # the name lookup refuses an empty or over-long part, as in "a..b"
        raise wrong from None


def _one_object(der: bytes) -> bool:
    """True if ``der`` is one DER sequence from its first byte to its last."""
    if len(der) < 2 or der[0] != 0x30:
        return False
    head, length = 2, der[1]
    if length >= 0x80:  # the length is written in the next few bytes
        count = length & 0x7F
        head, length = 2 + count, int.from_bytes(der[2 : 2 + count], "big")
        if not 1 <= count <= 4 or len(der) < head:
            return False
    return head + length == len(der)


def _der(pem: str) -> bytes:
    """The one certificate in ``pem``, in binary form. ValueError unless it holds exactly one."""
    found = _CERTIFICATE.findall(pem)
    if not found:
        raise ValueError("there is no certificate in it")
    if len(found) > 1:
        raise ValueError(f"there are {len(found)} certificates in it, not one")
    try:
        der = ssl.PEM_cert_to_DER_cert(found[0])
    except ValueError as exc:  # not base64
        raise ValueError(f"it can't be read ({exc})") from exc
    if not _one_object(der):
        # Two certificates can sit in one block, one after the other: every one of them would be
        # trusted, and the fingerprint would be of neither.
        raise ValueError("what is between its BEGIN and END lines is not one certificate")
    return der


def fingerprint(pem: str) -> str:
    """SHA-256 fingerprint in the usual colon-separated form."""
    digest = hashlib.sha256(_der(pem)).hexdigest().upper()
    return ":".join(digest[i : i + 2] for i in range(0, len(digest), 2))


def _damaged(why: object) -> CertificateNotPinned:
    return CertificateNotPinned(f"the saved certificate is damaged ({why}): run `hubctl trust --replace`")


def load_pinned(host: str) -> str | None:
    """The text of the certificate file saved for ``host``, or None if there is none."""
    try:
        return _cert_path(host).read_text(encoding="utf-8-sig")  # a byte order mark in front does no harm
    except FileNotFoundError:
        return None
    except UnicodeDecodeError as exc:
        raise _damaged("it is not plain text") from exc


def save_pinned(host: str, pem: str) -> Path:
    path = _cert_path(host)
    return files.write_text(path, pem)


def pinned_context(pem: str) -> ssl.SSLContext:
    """An SSL context that trusts exactly one certificate."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False  # the cert names bthomehub.home; we connect by IP and pin instead
    ctx.verify_mode = ssl.CERT_REQUIRED
    ctx.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN | _NO_CHECK_TIME
    try:
        # As binary: what is trusted is the one certificate `fingerprint` shows, nothing else in the file.
        ctx.load_verify_locations(cadata=_der(pem))
    except (ssl.SSLError, ValueError) as exc:
        raise _damaged(exc) from exc
    if ctx.cert_store_stats()["x509"] != 1:
        raise _damaged("it does not hold exactly one certificate")
    return ctx


def pinned_fingerprint(host: str) -> str | None:
    """The fingerprint of the certificate pinned for ``host``, or None if none is.

    Raises CertificateNotPinned for a damaged one, as connecting with it would.
    """
    pem = load_pinned(host)
    if pem is None:
        return None
    pinned_context(pem)
    return fingerprint(pem)
