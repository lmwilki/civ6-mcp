"""Dashboard API listener config: off by default, loopback when enabled.

These tests build the uvicorn config but never start the server, so no
socket is opened.
"""

import logging
from unittest.mock import MagicMock

import pytest

from civ_mcp import server
from civ_mcp.settings import env_flag
from civ_mcp.web_api import web_api_settings

_WEB_VARS = (
    "CIV_MCP_ENABLE_WEB",
    "CIV_MCP_DISABLE_WEB",
    "CIV_MCP_WEB_HOST",
    "CIV_MCP_WEB_PORT",
)

_ON = {"CIV_MCP_ENABLE_WEB": "1"}


@pytest.fixture
def clean_env(monkeypatch):
    for var in _WEB_VARS:
        monkeypatch.delenv(var, raising=False)
    return monkeypatch


class TestWebApiSettings:
    def test_default_is_off(self):
        s = web_api_settings({})
        assert s.enabled is False
        assert s.host == "127.0.0.1"
        assert s.port == 8000

    @pytest.mark.parametrize("value", ["1", "true", "yes", "on", "TRUE"])
    def test_enable(self, value):
        s = web_api_settings({"CIV_MCP_ENABLE_WEB": value})
        assert s.enabled is True
        assert (s.host, s.port) == ("127.0.0.1", 8000)

    @pytest.mark.parametrize("value", ["", " ", "0", "false", "no", "off", "False"])
    def test_falsey_enable_values_leave_it_off(self, value):
        assert web_api_settings({"CIV_MCP_ENABLE_WEB": value}).enabled is False

    def test_host_and_port_alone_do_not_enable(self):
        s = web_api_settings(
            {"CIV_MCP_WEB_HOST": "0.0.0.0", "CIV_MCP_WEB_PORT": "9001"}
        )
        assert s.enabled is False

    def test_host_and_port_override(self):
        s = web_api_settings(
            {**_ON, "CIV_MCP_WEB_HOST": "0.0.0.0", "CIV_MCP_WEB_PORT": "9001"}
        )
        assert s.enabled is True
        assert (s.host, s.port) == ("0.0.0.0", 9001)

    @pytest.mark.parametrize("bad", ["abc", "0", "70000", "-1"])
    def test_invalid_port_falls_back(self, bad):
        assert web_api_settings({**_ON, "CIV_MCP_WEB_PORT": bad}).port == 8000

    def test_blank_host_is_loopback(self):
        assert web_api_settings({**_ON, "CIV_MCP_WEB_HOST": "  "}).host == "127.0.0.1"

    @pytest.mark.parametrize("value", ["1", "true", "yes"])
    def test_disable_wins_over_enable(self, value):
        s = web_api_settings({**_ON, "CIV_MCP_DISABLE_WEB": value})
        assert s.enabled is False

    @pytest.mark.parametrize("value", ["1", "true", "yes"])
    def test_disable_alone_is_off(self, value):
        assert web_api_settings({"CIV_MCP_DISABLE_WEB": value}).enabled is False

    @pytest.mark.parametrize("value", ["", "0", "false", "no", "off", "False"])
    def test_falsey_disable_values_do_not_block_enable(self, value):
        s = web_api_settings({**_ON, "CIV_MCP_DISABLE_WEB": value})
        assert s.enabled is True

    @pytest.mark.parametrize("value", ["", "0", "false", "no", "off", "False"])
    def test_falsey_disable_values_do_not_enable(self, value):
        assert web_api_settings({"CIV_MCP_DISABLE_WEB": value}).enabled is False


class TestServerStartupConfig:
    """What the MCP lifespan would actually hand to uvicorn."""

    def test_default_startup_opens_no_listener(self, clean_env, caplog):
        with caplog.at_level(logging.INFO, logger=server.log.name):
            assert server._web_server(MagicMock()) is None
        assert "Web API disabled, set CIV_MCP_ENABLE_WEB=1 to enable" in caplog.text

    def test_host_and_port_alone_open_no_listener(self, clean_env):
        clean_env.setenv("CIV_MCP_WEB_HOST", "0.0.0.0")
        clean_env.setenv("CIV_MCP_WEB_PORT", "8123")
        assert server._web_server(MagicMock()) is None

    def test_opt_in_binds_loopback(self, clean_env, caplog):
        clean_env.setenv("CIV_MCP_ENABLE_WEB", "1")
        with caplog.at_level(logging.INFO, logger=server.log.name):
            uvi = server._web_server(MagicMock())
        assert uvi is not None
        assert uvi.config.host == "127.0.0.1"
        assert uvi.config.port == 8000
        assert "Web API listening on http://127.0.0.1:8000" in caplog.text

    def test_opt_in_honours_overrides(self, clean_env):
        clean_env.setenv("CIV_MCP_ENABLE_WEB", "1")
        clean_env.setenv("CIV_MCP_WEB_HOST", "0.0.0.0")
        clean_env.setenv("CIV_MCP_WEB_PORT", "8123")
        uvi = server._web_server(MagicMock())
        assert (uvi.config.host, uvi.config.port) == ("0.0.0.0", 8123)

    def test_disable_wins_over_enable(self, clean_env, caplog):
        clean_env.setenv("CIV_MCP_ENABLE_WEB", "1")
        clean_env.setenv("CIV_MCP_DISABLE_WEB", "1")
        with caplog.at_level(logging.INFO, logger=server.log.name):
            assert server._web_server(MagicMock()) is None
        assert "Web API disabled (CIV_MCP_DISABLE_WEB is set)" in caplog.text
        assert "to enable" not in caplog.text

    def test_disable_alone_creates_no_server(self, clean_env):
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
