"""WebSocket keepalive interval and timeout are separate settings (issue #1265).

WEBSOCKET_KEEPALIVE_INTERVAL_SECONDS drives Uvicorn's ws_ping_interval and
WEBSOCKET_KEEPALIVE_TIMEOUT_SECONDS drives ws_ping_timeout. Both must be
positive, and every Uvicorn entrypoint must pass each one through on its own.
"""

import json
import os
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from pydantic import ValidationError

from atlas.modules.config.settings import AppSettings

_ENV_NAMES = ("WEBSOCKET_KEEPALIVE_INTERVAL_SECONDS", "WEBSOCKET_KEEPALIVE_TIMEOUT_SECONDS")


@pytest.fixture
def clean_keepalive_env(monkeypatch):
    for name in _ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


def test_defaults_are_15s_interval_and_120s_timeout(clean_keepalive_env):
    settings = AppSettings(_env_file=None)
    assert settings.websocket_keepalive_interval_seconds == 15
    assert settings.websocket_keepalive_timeout_seconds == 120


def test_interval_and_timeout_are_independently_configurable(clean_keepalive_env):
    clean_keepalive_env.setenv("WEBSOCKET_KEEPALIVE_TIMEOUT_SECONDS", "300")
    settings = AppSettings(_env_file=None)
    assert settings.websocket_keepalive_interval_seconds == 15
    assert settings.websocket_keepalive_timeout_seconds == 300

    clean_keepalive_env.delenv("WEBSOCKET_KEEPALIVE_TIMEOUT_SECONDS")
    clean_keepalive_env.setenv("WEBSOCKET_KEEPALIVE_INTERVAL_SECONDS", "7")
    settings = AppSettings(_env_file=None)
    assert settings.websocket_keepalive_interval_seconds == 7
    assert settings.websocket_keepalive_timeout_seconds == 120


@pytest.mark.parametrize("name", _ENV_NAMES)
@pytest.mark.parametrize("value", ["0", "-5"])
def test_non_positive_values_are_rejected(clean_keepalive_env, name, value):
    clean_keepalive_env.setenv(name, value)
    with pytest.raises(ValidationError, match=f"(?s){name}.*greater than 0"):
        AppSettings(_env_file=None)


@pytest.mark.parametrize("reload", [False, True])
def test_server_cli_passes_interval_and_timeout_separately(monkeypatch, reload):
    import uvicorn

    from atlas import server_cli
    from atlas.modules.config import config_manager

    settings = SimpleNamespace(
        debug_mode=False,
        environment="development",
        allow_debug_non_loopback=False,
        allow_debug_production=False,
        capability_token_secret="a" * 32,
        websocket_keepalive_interval_seconds=11,
        websocket_keepalive_timeout_seconds=77,
        atlas_tls_cert_file=None,
        atlas_tls_key_file=None,
    )
    monkeypatch.setitem(sys.modules, "atlas.main", SimpleNamespace(app=object()))
    monkeypatch.setattr(type(config_manager), "app_settings", property(lambda self: settings))
    run = Mock()
    monkeypatch.setattr(uvicorn, "run", run)
    args = server_cli.build_parser().parse_args(
        ["--host", "127.0.0.1"] + (["--reload"] if reload else [])
    )
    assert server_cli.run_server(args) == 0
    assert run.call_args.kwargs["ws_ping_interval"] == 11
    assert run.call_args.kwargs["ws_ping_timeout"] == 77


def test_main_entrypoint_passes_interval_and_timeout_separately():
    env = os.environ | {
        "DEBUG_MODE": "false",
        "ATLAS_HOST": "127.0.0.1",
        "WEBSOCKET_KEEPALIVE_INTERVAL_SECONDS": "13",
        "WEBSOCKET_KEEPALIVE_TIMEOUT_SECONDS": "99",
        "CAPABILITY_TOKEN_SECRET": "x" * 32,
    }
    script = (
        "import json, runpy, uvicorn; "
        "uvicorn.run = lambda *a, **k: print('UVICORN_KWARGS=' + json.dumps("
        "{'ws_ping_interval': k.get('ws_ping_interval'), "
        "'ws_ping_timeout': k.get('ws_ping_timeout')})); "
        "runpy.run_module('atlas.main', run_name='__main__')"
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        env=env, capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, result.stderr
    line = next(
        ln for ln in result.stdout.splitlines() if ln.startswith("UVICORN_KWARGS=")
    )
    assert json.loads(line.split("=", 1)[1]) == {"ws_ping_interval": 13, "ws_ping_timeout": 99}
