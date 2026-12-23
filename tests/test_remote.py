"""Tests for the containerised Playwright server support."""

from __future__ import annotations

import asyncio
import socket
import warnings
from unittest.mock import AsyncMock, MagicMock

import pytest

from windshield import remote
from windshield._errors import WindshieldError
from windshield.adapters._factory import create_page


def test_no_endpoint_means_local_launch() -> None:
    assert remote.resolve_endpoint(env={}) is None
    pw = MagicMock()
    remote.launch_or_connect(pw, headless=True, env={})
    pw.chromium.launch.assert_called_once_with(headless=True)
    pw.chromium.connect.assert_not_called()


@pytest.mark.parametrize("bad", ["http://127.0.0.1:3000", "127.0.0.1:3000", "ws://"])
def test_invalid_endpoint_is_rejected(bad: str) -> None:
    with pytest.raises(WindshieldError, match="endpoint_invalid"):
        remote.resolve_endpoint(bad, env={})


def test_non_loopback_requires_explicit_opt_in() -> None:
    with pytest.raises(WindshieldError, match="not_loopback"):
        remote.resolve_endpoint("ws://10.0.0.5:3000", env={})
    ok = remote.resolve_endpoint("ws://10.0.0.5:3000", env={remote.ALLOW_REMOTE_ENV: "1"})
    assert ok == "ws://10.0.0.5:3000"


@pytest.fixture
def listening_port():
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    yield server.getsockname()[1]
    server.close()


def test_connects_when_server_is_reachable(listening_port: int) -> None:
    pw = MagicMock()
    endpoint = f"ws://127.0.0.1:{listening_port}/"
    browser = remote.launch_or_connect(pw, env={remote.ENDPOINT_ENV: endpoint})
    pw.chromium.connect.assert_called_once_with(endpoint)
    pw.chromium.launch.assert_not_called()
    assert browser is pw.chromium.connect.return_value


def _closed_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def test_unreachable_server_falls_back_with_warning() -> None:
    pw = MagicMock()
    env = {remote.ENDPOINT_ENV: f"ws://127.0.0.1:{_closed_port()}/"}
    with pytest.warns(UserWarning, match="falling back"):
        remote.launch_or_connect(pw, headless=True, env=env)
    pw.chromium.launch.assert_called_once_with(headless=True)


def test_strict_mode_refuses_to_fall_back() -> None:
    pw = MagicMock()
    env = {
        remote.ENDPOINT_ENV: f"ws://127.0.0.1:{_closed_port()}/",
        remote.STRICT_ENV: "1",
    }
    with pytest.raises(WindshieldError, match="server_unreachable"):
        remote.launch_or_connect(pw, env=env)
    pw.chromium.launch.assert_not_called()


def test_version_mismatch_gets_an_actionable_message(listening_port: int) -> None:
    pw = MagicMock()
    pw.chromium.connect.side_effect = RuntimeError(
        "Playwright version mismatch: server 1.50.0, client 1.58.0\nstack..."
    )
    env = {remote.ENDPOINT_ENV: f"ws://127.0.0.1:{listening_port}/"}
    with pytest.raises(WindshieldError, match="versions differ") as info:
        remote.launch_or_connect(pw, env=env)
    assert "1.50.0" in str(info.value)
    assert "stack" not in str(info.value)


def test_other_connect_errors_point_at_the_container(listening_port: int) -> None:
    pw = MagicMock()
    pw.chromium.connect.side_effect = RuntimeError("boom")
    env = {remote.ENDPOINT_ENV: f"ws://127.0.0.1:{listening_port}/"}
    with pytest.raises(WindshieldError, match="container running"):
        remote.launch_or_connect(pw, env=env)


def test_async_connect_and_fallback(listening_port: int) -> None:
    import asyncio
    from unittest.mock import AsyncMock

    pw = MagicMock()
    pw.chromium.connect = AsyncMock(return_value="remote")
    pw.chromium.launch = AsyncMock(return_value="local")
    env = {remote.ENDPOINT_ENV: f"ws://127.0.0.1:{listening_port}/"}
    assert asyncio.run(remote.async_launch_or_connect(pw, env=env)) == "remote"
    assert asyncio.run(remote.async_launch_or_connect(pw, env={})) == "local"
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        env = {remote.ENDPOINT_ENV: f"ws://127.0.0.1:{_closed_port()}/"}
        assert asyncio.run(remote.async_launch_or_connect(pw, env=env)) == "local"


def test_factory_uses_remote_browser_when_configured(
    monkeypatch: pytest.MonkeyPatch, listening_port: int
) -> None:
    pw = MagicMock()
    fake_api = MagicMock()
    fake_api.sync_playwright.return_value.start.return_value = pw
    monkeypatch.setitem(__import__("sys").modules, "playwright.sync_api", fake_api)
    monkeypatch.setenv(remote.ENDPOINT_ENV, f"ws://127.0.0.1:{listening_port}/")
    adapter = create_page("playwright", headless=True)
    pw.chromium.connect.assert_called_once()
    pw.chromium.launch.assert_not_called()
    assert adapter.backend_name == "playwright"


def test_transient_connect_errors_are_retried(
    monkeypatch: pytest.MonkeyPatch, listening_port: int
) -> None:
    monkeypatch.setattr(remote, "CONNECT_RETRY_SECONDS", 0)
    pw = MagicMock()
    pw.chromium.connect.side_effect = [RuntimeError("connect ECONNRESET"), "browser"]
    env = {remote.ENDPOINT_ENV: f"ws://127.0.0.1:{listening_port}/"}
    assert remote.launch_or_connect(pw, env=env) == "browser"
    assert pw.chromium.connect.call_count == 2


def test_version_mismatch_is_not_retried(
    monkeypatch: pytest.MonkeyPatch, listening_port: int
) -> None:
    monkeypatch.setattr(remote, "CONNECT_RETRY_SECONDS", 0)
    pw = MagicMock()
    pw.chromium.connect.side_effect = RuntimeError("Playwright version mismatch ECONNRESET")
    env = {remote.ENDPOINT_ENV: f"ws://127.0.0.1:{listening_port}/"}
    with pytest.raises(WindshieldError):
        remote.launch_or_connect(pw, env=env)
    assert pw.chromium.connect.call_count == 1


def test_persistent_transient_errors_give_up(
    monkeypatch: pytest.MonkeyPatch, listening_port: int
) -> None:
    monkeypatch.setattr(remote, "CONNECT_RETRY_SECONDS", 0)
    pw = MagicMock()
    pw.chromium.connect.side_effect = RuntimeError("connect ECONNREFUSED")
    env = {remote.ENDPOINT_ENV: f"ws://127.0.0.1:{listening_port}/"}
    with pytest.raises(WindshieldError, match="connect_failed"):
        remote.launch_or_connect(pw, env=env)
    assert pw.chromium.connect.call_count == remote.CONNECT_ATTEMPTS


def test_version_placeholder_becomes_the_client_major_minor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(remote, "client_version", lambda: "1.64.1")
    assert (
        remote.resolve_endpoint("ws://127.0.0.1:3000/{version}", env={})
        == "ws://127.0.0.1:3000/1.64"
    )


def test_version_placeholder_needs_the_client(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(remote, "client_version", lambda: None)
    with pytest.raises(WindshieldError, match="endpoint_invalid"):
        remote.resolve_endpoint("ws://127.0.0.1:3000/{version}", env={})


def test_endpoint_without_placeholder_is_untouched() -> None:
    assert remote.resolve_endpoint("ws://127.0.0.1:3000/", env={}) == "ws://127.0.0.1:3000/"


def test_client_version_is_the_installed_package(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("importlib.metadata.version", lambda name: f"{name}-1.65.1")
    assert remote.client_version() == "playwright-1.65.1"


def test_async_transient_errors_are_retried_then_succeed(
    listening_port: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(remote, "CONNECT_RETRY_SECONDS", 0)
    pw = MagicMock()
    pw.chromium.connect = AsyncMock(side_effect=[Exception("ECONNRESET"), "browser"])
    env = {remote.ENDPOINT_ENV: f"ws://127.0.0.1:{listening_port}"}
    assert asyncio.run(remote.async_launch_or_connect(pw, env=env)) == "browser"
    assert pw.chromium.connect.await_count == 2


def test_async_version_mismatch_is_raised(listening_port: int) -> None:
    pw = MagicMock()
    pw.chromium.connect = AsyncMock(side_effect=Exception("Playwright version mismatch"))
    env = {remote.ENDPOINT_ENV: f"ws://127.0.0.1:{listening_port}"}
    with pytest.raises(WindshieldError, match="versions differ"):
        asyncio.run(remote.async_launch_or_connect(pw, env=env))
    assert pw.chromium.connect.await_count == 1


def test_async_unreachable_server_falls_back_with_warning() -> None:
    pw = MagicMock()
    pw.chromium.launch = AsyncMock(return_value="local")
    env = {remote.ENDPOINT_ENV: "ws://127.0.0.1:1"}
    with pytest.warns(UserWarning, match="falling back"):
        assert asyncio.run(remote.async_launch_or_connect(pw, env=env)) == "local"
    pw.chromium.launch.assert_awaited_once_with(headless=False)
