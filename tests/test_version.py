"""The version comes from the installed distribution's metadata.

The pyproject.toml fallback only exists in a source checkout, so a wrong
distribution name goes unnoticed in development and reports 0.0.0-dev from
an installed wheel.
"""

import importlib.metadata

from civ_mcp.version import _get_version


def test_version_reads_installed_distribution():
    assert _get_version() == importlib.metadata.version("civ6-mcp")
