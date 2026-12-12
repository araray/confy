# tests/unit/test_version.py
"""``confy.__version__`` is single-sourced from package metadata.

Guards against the version drifting between ``pyproject.toml`` and a
hardcoded ``__init__.py`` string (which is exactly what happened between
0.4.0 and 0.4.2).
"""

from __future__ import annotations

from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

import pytest

import confy

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10: confy depends on tomli there
    import tomli as tomllib

pytestmark = pytest.mark.unit

# The name on PyPI. The import name is ``confy``.
DISTRIBUTION = "namandu-confy"


def test_version_matches_installed_metadata() -> None:
    try:
        installed = version(DISTRIBUTION)
    except PackageNotFoundError:  # pragma: no cover - source-tree runs only
        pytest.skip("confy is not installed; metadata unavailable")
    assert confy.__version__ == installed


def test_distribution_name_is_the_published_one() -> None:
    """The project is published as ``namandu-confy``.

    ``confy`` on PyPI is an unrelated package. If the distribution were named
    ``confy`` again, a requirement on it could be satisfied from there.
    """
    project = tomllib.loads((Path(__file__).parents[2] / "pyproject.toml").read_text())["project"]
    assert project["name"] == DISTRIBUTION
    assert project["scripts"] == {"confy": "confy.cli:cli"}


def test_version_is_nonempty_string() -> None:
    assert isinstance(confy.__version__, str)
    assert confy.__version__
