"""Two answers that depend on the system: whether Windows runs hubctl inside an app package,
and which folder hubctl keeps its files in. Both are asked here of a made-up system, so every
answer is checked on whichever system runs the tests."""

from __future__ import annotations

import ctypes
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from hubctl import trust


class Kernel32:
    """``ctypes.windll.kernel32`` with a GetCurrentPackageFullName that gives one answer."""

    def __init__(self, answer: int | Exception) -> None:
        self.answer = answer

    def GetCurrentPackageFullName(self, length: object, name: object) -> int:
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


def _system(monkeypatch: pytest.MonkeyPatch, platform: str, kernel32: object) -> None:
    monkeypatch.setattr(sys, "platform", platform)
    # raising=False: outside Windows ctypes has no windll to replace
    monkeypatch.setattr(ctypes, "windll", SimpleNamespace(kernel32=kernel32), raising=False)


@pytest.mark.parametrize(
    ("kernel32", "packaged"),
    [
        (Kernel32(122), True),  # "the buffer is too small": there is a package name to give
        (Kernel32(15700), False),  # "this process has no package"
        (Kernel32(87), False),  # any other error: not known to be one
        (Kernel32(OSError("the call failed")), False),
        (object(), False),  # a Windows without the call
    ],
    ids=["a-package", "no-package", "another-error", "the-call-fails", "no-such-call"],
)
def test_windows_says_whether_hubctl_runs_inside_an_app_package(
    monkeypatch: pytest.MonkeyPatch, kernel32: object, packaged: bool
) -> None:
    _system(monkeypatch, "win32", kernel32)
    assert trust.in_app_package() is packaged


@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_other_systems_have_no_app_packages_and_are_not_asked(
    monkeypatch: pytest.MonkeyPatch, platform: str
) -> None:
    _system(monkeypatch, platform, Kernel32(122))
    assert trust.in_app_package() is False


EVERY = {"HUBCTL_CONFIG_DIR": "chosen", "APPDATA": "appdata", "XDG_CONFIG_HOME": "xdg"}
EMPTY = {"HUBCTL_CONFIG_DIR": "", "APPDATA": "", "XDG_CONFIG_HOME": ""}


@pytest.mark.parametrize(
    ("platform", "variables", "folder"),
    [
        ("win32", EVERY, ("chosen",)),
        ("linux", EVERY, ("chosen",)),
        ("win32", {"APPDATA": "appdata", "XDG_CONFIG_HOME": "xdg"}, ("appdata", "hubctl")),
        ("linux", {"APPDATA": "appdata", "XDG_CONFIG_HOME": "xdg"}, ("xdg", "hubctl")),
        ("darwin", {"APPDATA": "appdata"}, ("home", ".config", "hubctl")),
        ("win32", {"XDG_CONFIG_HOME": "xdg"}, ("xdg", "hubctl")),
        ("linux", {"XDG_CONFIG_HOME": "xdg"}, ("xdg", "hubctl")),
        ("linux", {}, ("home", ".config", "hubctl")),
        ("win32", EMPTY, ("home", ".config", "hubctl")),
    ],
    ids=[
        "HUBCTL_CONFIG_DIR-on-Windows",
        "HUBCTL_CONFIG_DIR-on-Linux",
        "APPDATA-on-Windows",
        "APPDATA-is-nothing-to-Linux",
        "APPDATA-is-nothing-to-macOS",
        "XDG_CONFIG_HOME-on-Windows",
        "XDG_CONFIG_HOME-on-Linux",
        "none-of-them",
        "all-of-them-empty",
    ],
)
def test_where_hubctl_keeps_its_files(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    platform: str,
    variables: dict[str, str],
    folder: tuple[str, ...],
) -> None:
    """The folder that is named, else hubctl under %APPDATA% on Windows, else under
    $XDG_CONFIG_HOME, else .config/hubctl in the home folder."""
    monkeypatch.setattr(sys, "platform", platform)
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(tmp_path / "home"))
    for name in ("HUBCTL_CONFIG_DIR", "APPDATA", "XDG_CONFIG_HOME"):
        if name not in variables:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, str(tmp_path / variables[name]) if variables[name] else "")
    assert trust.config_dir() == tmp_path.joinpath(*folder)


def test_an_xdg_folder_that_is_not_a_full_path_is_passed_over(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(tmp_path / "home"))
    for name in ("HUBCTL_CONFIG_DIR", "APPDATA"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", "somewhere/under/the/current/folder")
    assert trust.config_dir() == tmp_path / "home" / ".config" / "hubctl"
