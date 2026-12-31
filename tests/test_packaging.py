"""The version number is written in two places and a release goes by both."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

import pytest

import hubctl

ROOT = Path(__file__).resolve().parent.parent


def _pyproject() -> dict[str, object]:
    path = ROOT / "pyproject.toml"
    if not path.is_file():  # the tests were copied somewhere without the project around them
        pytest.skip("no pyproject.toml next to the tests")
    with path.open("rb") as handle:
        project = tomllib.load(handle)["project"]
    assert isinstance(project, dict)
    return project


def test_the_version_is_the_same_in_both_places() -> None:
    # `uv build` names the files after pyproject.toml; `hubctl --version` prints __version__.
    assert _pyproject()["version"] == hubctl.__version__


def test_the_changelog_has_an_entry_for_this_version() -> None:
    changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    assert re.search(rf"^## \[?{re.escape(hubctl.__version__)}\b", changelog, re.MULTILINE)


def test_the_licence_names_both_licences() -> None:
    # MIT for hubctl; BSD-3-Clause for the modules generated from the Broadband Forum's files.
    project = _pyproject()
    assert project["license"] == "MIT AND BSD-3-Clause"
    assert project["license-files"] == ["LICENSE", "proto/LICENSE-BBF"]
    for name in ("LICENSE", "proto/LICENSE-BBF"):
        assert (ROOT / name).is_file()
