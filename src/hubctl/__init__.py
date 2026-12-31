"""hubctl: a USP (TR-369) client and CLI for the EE Smart Hub Plus and BT Smart Hub 3."""

from hubctl.errors import (
    AuthenticationFailed,
    CertificateMismatch,
    ConnectionFailed,
    HubctlError,
    NotLoggedIn,
    RequestTimeout,
    UspError,
)
from hubctl.hub import discover_serial, open_hub
from hubctl.transport import AccessLevel, UspClient

__version__ = "0.6.2"

__all__ = [
    "AccessLevel",
    "AuthenticationFailed",
    "CertificateMismatch",
    "ConnectionFailed",
    "HubctlError",
    "NotLoggedIn",
    "RequestTimeout",
    "UspClient",
    "UspError",
    "discover_serial",
    "open_hub",
]
