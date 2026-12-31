"""Finding a hub and opening a USP session to it."""

from __future__ import annotations

import http.client
import json
import re
import ssl
import time
import urllib.error
import urllib.request
from typing import Any

from hubctl.errors import CertificateMismatch, ConnectionFailed
from hubctl.transport import DEFAULT_TIMEOUT, AccessLevel, UspClient

DEFAULT_HOST = "192.168.1.254"
MAX_CONFIG_BYTES = 1_000_000
# The serial number becomes part of MQTT topics, so nothing that would change their meaning:
# no level separator, no wildcard, and no "%" (the answer topic travels inside the request
# topic with its slashes written as %2F).
_SERIAL = re.compile(r"^[^/#+%\x00-\x20\x7f]{1,64}\Z")


class _NoRedirects(urllib.request.HTTPRedirectHandler):
    """The answer must come from the pinned hub itself, not from wherever it points."""

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


def _opener(ssl_context: ssl.SSLContext) -> urllib.request.OpenerDirector:
    """Straight to the hub: no system proxy, no redirects, only the pinned certificate."""
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=ssl_context), _NoRedirects()
    )


def _read(resp: Any, limit: int, seconds: float) -> bytes:
    """At most ``limit`` bytes, in at most ``seconds`` altogether. The timeout urllib takes
    counts for each read on its own, so a byte now and then would keep a command waiting
    for days."""
    deadline = time.monotonic() + seconds
    chunks: list[bytes] = []
    size = 0
    while size < limit:
        chunk = resp.read1(min(65536, limit - size))
        if not chunk:
            break
        chunks.append(chunk)
        size += len(chunk)
        if time.monotonic() > deadline:
            raise TimeoutError(f"no complete answer within {seconds:.0f} s")
    return b"".join(chunks)


def discover_serial(host: str, ssl_context: ssl.SSLContext, timeout: float = 10.0) -> str:
    """Read the serial number the hub's GUI uses in its MQTT topics.

    It comes from ``https://<hub>/config.json`` and is used exactly as given.
    """
    url = f"https://{host}/config.json"
    try:
        with _opener(ssl_context).open(url, timeout=timeout) as resp:
            data = json.loads(_read(resp, MAX_CONFIG_BYTES, timeout))
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, ssl.SSLCertVerificationError):
            raise CertificateMismatch(f"{host}: {exc.reason.verify_message}") from exc
        raise ConnectionFailed(f"cannot read {url}: {exc.reason}") from exc
    except (OSError, http.client.HTTPException) as exc:  # dropped half-way, e.g. while the hub restarts
        raise ConnectionFailed(f"cannot read {url}: {type(exc).__name__}: {exc}") from exc
    except (ValueError, RecursionError) as exc:  # RecursionError: brackets nested thousands deep
        raise ConnectionFailed(f"{url} is not valid JSON; is this an EE or BT Smart Hub?") from exc
    serial = data.get("SerialNumber") if isinstance(data, dict) else None
    if not isinstance(serial, str) or not _SERIAL.match(serial):
        raise ConnectionFailed(f"{url} has no usable SerialNumber; is this an EE or BT Smart Hub?")
    return serial


def open_hub(
    host: str,
    ssl_context: ssl.SSLContext,
    *,
    password: str | None = None,
    timeout: float = DEFAULT_TIMEOUT,
) -> UspClient:
    """Connect to a hub: admin level if a password is given, otherwise open."""
    serial = discover_serial(host, ssl_context, timeout=min(timeout, 10.0))
    level = AccessLevel.ADMIN if password else AccessLevel.OPEN
    client = UspClient(
        f"wss://{host}/ws",
        serial,
        level=level,
        password=password,
        ssl_context=ssl_context,
        timeout=timeout,
    )
    client.connect()
    return client
