"""Tests for the HTTP entrypoint's argv construction."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from mcp_kubecost.config.settings import is_http_mode
from mcp_kubecost.otel_entrypoint import (
    _FASTMCP_ARGS,
    _fastmcp_args,
    _load_env_file,
    main,
)


class TestFastmcpArgs:
    def test_http_config_lives_under_config(self):
        assert _FASTMCP_ARGS[2] == "config/fastmcp-http.json"
        assert Path(_FASTMCP_ARGS[2]).is_file()

    def test_http_config_binds_loopback(self):
        config = json.loads(Path(_FASTMCP_ARGS[2]).read_text())
        assert config["deployment"]["host"] == "127.0.0.1"

    def test_container_listens_on_all_interfaces(self):
        args = _fastmcp_args()
        assert args[args.index("--host") + 1] == "0.0.0.0"

    def test_docker_recipe_stays_on_loopback_with_the_strict_guard(self):
        recipe = Path("justfile").read_text().split("\ndocker-build-run:", 1)[1].split("\n\n# ", 1)[0]
        assert "-p 127.0.0.1:3030:3030 " in recipe
        assert "-e FASTMCP_HTTP_HOST_ORIGIN_PROTECTION=true " in recipe

    def test_mcp_path_is_pinned(self):
        assert _fastmcp_args() == _FASTMCP_ARGS
        assert _FASTMCP_ARGS[-2:] == ("--path", "/mcp")

    def test_pinned_path_is_still_detected_as_http_mode(self):
        assert is_http_mode(list(_fastmcp_args())) is True


_GUARD = "FASTMCP_HTTP_HOST_ORIGIN_PROTECTION"


@pytest.fixture
def unset_guard(monkeypatch):
    """Unset the guard variable and have monkeypatch remove whatever ``main()`` writes.

    ``delenv`` on an absent name records nothing to undo, so set it first.
    """
    monkeypatch.setenv(_GUARD, "x")
    monkeypatch.delenv(_GUARD)


def _guard_at_exec(monkeypatch) -> str | None:
    """Run ``main()`` and return the guard value the new process would inherit."""
    monkeypatch.setenv("FASTMCP_TELEMETRY_MODE", "off")
    # main() overwrites these; setting them first has monkeypatch restore them.
    monkeypatch.setenv("FASTMCP_ENABLE_RICH_LOGGING", "true")
    monkeypatch.setenv("FASTMCP_SHOW_SERVER_BANNER", "true")
    seen: list[str | None] = []

    def record_then_stop(*_args):
        seen.append(os.environ.get(_GUARD))
        raise RuntimeError("stop before replacing the test process")

    monkeypatch.setattr("os.execvp", record_then_stop)
    with pytest.raises(RuntimeError, match="stop before replacing"):
        main()
    return seen[0]


@pytest.mark.usefixtures("unset_guard")
class TestHostOriginProtectionDefault:
    def test_defaults_to_auto(self, monkeypatch, tmp_path):
        monkeypatch.chdir(tmp_path)

        assert _guard_at_exec(monkeypatch) == "auto"

    @pytest.mark.parametrize("value", ["true", "false"])
    def test_process_value_is_left_alone(self, monkeypatch, tmp_path, value):
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv(_GUARD, value)

        assert _guard_at_exec(monkeypatch) == value

    def test_dotenv_value_wins(self, monkeypatch, tmp_path):
        (tmp_path / ".env").write_text(f"{_GUARD}=true\n")
        monkeypatch.chdir(tmp_path)

        assert _guard_at_exec(monkeypatch) == "true"


@pytest.mark.usefixtures("unset_guard")
class TestMain:
    def test_configures_plain_logging_before_exec(self, monkeypatch):
        monkeypatch.setenv("FASTMCP_ENABLE_RICH_LOGGING", "true")
        monkeypatch.setenv("FASTMCP_SHOW_SERVER_BANNER", "true")
        monkeypatch.setenv("FASTMCP_TELEMETRY_MODE", "off")

        def inspect_environment_then_stop(*_args):
            assert os.environ["FASTMCP_ENABLE_RICH_LOGGING"] == "false"
            assert os.environ["FASTMCP_SHOW_SERVER_BANNER"] == "false"
            raise RuntimeError("stop before replacing the test process")

        monkeypatch.setattr("os.execvp", inspect_environment_then_stop)

        with pytest.raises(RuntimeError, match="stop before replacing"):
            main()


class TestLoadEnvFile:
    def test_dotenv_is_loaded_before_exec(self, monkeypatch, tmp_path):
        (tmp_path / ".env").write_text("FASTMCP_TELEMETRY_MODE=off\n")
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("FASTMCP_TELEMETRY_MODE", raising=False)

        _load_env_file()

        assert os.environ["FASTMCP_TELEMETRY_MODE"] == "off"

    def test_process_env_wins_over_dotenv(self, monkeypatch, tmp_path):
        (tmp_path / ".env").write_text("FASTMCP_TELEMETRY_MODE=native\n")
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("FASTMCP_TELEMETRY_MODE", "off")

        _load_env_file()

        assert os.environ["FASTMCP_TELEMETRY_MODE"] == "off"
