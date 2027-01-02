"""Exceptions raised by hubctl."""

from __future__ import annotations


class HubctlError(Exception):
    """Base class for every error hubctl raises."""


class ConnectionFailed(HubctlError):
    """The hub could not be reached, or the connection dropped."""


class ConnectionLost(ConnectionFailed):
    """The connection dropped after a request was sent: the hub may still have acted on it."""


class AuthenticationFailed(HubctlError):
    """The hub rejected the username or password."""


class CertificateMismatch(HubctlError):
    """The hub presented a certificate that does not match the pinned one."""


class CertificateNotPinned(HubctlError):
    """No certificate is pinned for this hub yet: run `hubctl trust` (or `login`) first."""


class NotLoggedIn(HubctlError):
    """The command needs the admin level and no password is stored."""


class RequestTimeout(HubctlError):
    """The hub did not answer a request in time."""


class UspError(HubctlError):
    """The hub answered with a USP error.

    ``code`` is the USP error code (7000-7999 range is defined by TR-369).
    """

    def __init__(self, code: int, message: str, path: str | None = None) -> None:
        self.code = code
        self.message = message
        self.path = path
        where = f" ({path})" if path else ""
        super().__init__(f"USP error {code}{where}: {message}")


class UnclearAnswer(UspError):
    """An answer hubctl can't make sense of: the hub may have done what was asked all the same."""


class InvalidChange(HubctlError):
    """A planned change is invalid or would conflict with the hub's current state."""


class VerificationFailed(HubctlError):
    """The hub accepted a change but reading it back shows something else."""


class ApplyFailed(HubctlError):
    """A change failed part-way; the message says what was rolled back and what wasn't."""


class SnapshotError(HubctlError, ValueError):
    """A snapshot file is missing, damaged or not one of ours."""


class KnownDevicesError(HubctlError, ValueError):
    """The known-devices file can't be read."""


class KeyringProblem(HubctlError):
    """The operating system's password store can't be used."""


class PolicyError(HubctlError):
    """The policy file (policy.toml) is missing or invalid."""
