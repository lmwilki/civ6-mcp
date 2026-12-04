"""Dashboard API listener config: loopback by default, explicit opt-out/override.

These tests build the uvicorn config but never start the server, so no
socket is opened.
"""

from unittest.mock import MagicMock

import pytest

from civ_mcp import server
from civ_mcp.settings import env_flag
from civ_mcp.web_api import web_api_settings

_WEB_VARS = ("CIV_MCP_WEB_HOST", "CIV_MCP_WEB_PORT", "CIV_MCP_DISABLE_WEB")


@pytest.fixture
def clean_env(monkeypatch):
    for var in _WEB_VARS:
        monkeypatch.delenv(var, raising=False)
    return monkeypatch


class TestWebApiSettings:
    def test_default_is_loopback(self):
        s = web_api_settings({})
        assert s.enabled is True
        assert s.host == "127.0.0.1"
        assert s.port == 8000

    def test_host_and_port_override(self):
        s = web_api_settings(
            {"CIV_MCP_WEB_HOST": "0.0.0.0", "CIV_MCP_WEB_PORT": "9001"}
        )
        assert (s.host, s.port) == ("0.0.0.0", 9001)

    @pytest.mark.parametrize("bad", ["abc", "0", "70000", "-1"])
    def test_invalid_port_falls_back(self, bad):
        assert web_api_settings({"CIV_MCP_WEB_PORT": bad}).port == 8000

    def test_blank_host_is_loopback(self):
        assert web_api_settings({"CIV_MCP_WEB_HOST": "  "}).host == "127.0.0.1"

    @pytest.mark.parametrize("value", ["1", "true", "yes"])
    def test_disable(self, value):
        assert web_api_settings({"CIV_MCP_DISABLE_WEB": value}).enabled is False

    @pytest.mark.parametrize("value", ["", "0", "false", "no", "off", "False"])
    def test_falsey_disable_values_leave_it_on(self, value):
        assert web_api_settings({"CIV_MCP_DISABLE_WEB": value}).enabled is True


class TestServerStartupConfig:
    """What the MCP lifespan would actually hand to uvicorn."""

    def test_default_startup_binds_loopback(self, clean_env):
        uvi = server._web_server(MagicMock())
        assert uvi is not None
        assert uvi.config.host == "127.0.0.1"
        assert uvi.config.port == 8000

    def test_startup_honours_overrides(self, clean_env):
        clean_env.setenv("CIV_MCP_WEB_HOST", "0.0.0.0")
        clean_env.setenv("CIV_MCP_WEB_PORT", "8123")
        uvi = server._web_server(MagicMock())
        assert (uvi.config.host, uvi.config.port) == ("0.0.0.0", 8123)

    def test_disabled_creates_no_server(self, clean_env):
        clean_env.setenv("CIV_MCP_DISABLE_WEB", "1")
        assert server._web_server(MagicMock()) is None


class TestEnvFlag:
    def test_unset_is_false(self):
        assert env_flag("X", {}) is False

    def test_truthy(self):
        assert env_flag("X", {"X": "1"}) is True
        assert env_flag("X", {"X": "on"}) is True

    def test_falsey_spellings(self):
        for v in ("", " ", "0", "false", "FALSE", "no", "off"):
            assert env_flag("X", {"X": v}) is False
