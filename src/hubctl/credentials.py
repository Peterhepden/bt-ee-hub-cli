"""The admin password lives in the OS keyring (Windows Credential Manager,
macOS Keychain, Secret Service), never in a file or an environment variable."""

from __future__ import annotations

import keyring
import keyring.errors

from hubctl.errors import KeyringProblem

SERVICE = "hubctl"


class NoKeyring(KeyringProblem):
    """This machine has no keyring at all, so there is nowhere a password could be kept."""


def _account(host: str) -> str:
    return f"admin@{host}"


def _problem(doing: str, exc: Exception) -> KeyringProblem:
    """One line for whatever the keyring raised. Its backends raise errors of their own too
    (the Windows one for anything but "not found"), so the callers catch every Exception."""
    if isinstance(exc, keyring.errors.NoKeyringError):
        return NoKeyring(
            "this machine has no keyring to store the password in: install one "
            "(https://pypi.org/project/keyring lists them), then run `hubctl login` again"
        )
    return KeyringProblem(f"can't {doing} the password store ({type(exc).__name__}: {exc})")


def get_password(host: str) -> str | None:
    """The stored password, or None. Raises NoKeyring where there is no keyring to look in."""
    try:
        return keyring.get_password(SERVICE, _account(host))
    except Exception as exc:
        raise _problem("read", exc) from exc


def set_password(host: str, password: str) -> None:
    try:
        keyring.set_password(SERVICE, _account(host), password)
    except Exception as exc:
        raise _problem("save to", exc) from exc


def delete_password(host: str) -> bool:
    """Forget the password. False if none was stored."""
    # Look first: when asked to delete, macOS answers "there is none" and "you may not" alike.
    try:
        if get_password(host) is None:
            return False
    except NoKeyring:
        return False
    try:
        keyring.delete_password(SERVICE, _account(host))
    except Exception as exc:
        raise _problem("use", exc) from exc
    return True
