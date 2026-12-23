"""Tests for the browser factory."""

from __future__ import annotations

import asyncio
import sys
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from windshield.adapters._factory import create_async_playwright_page, create_page
from windshield.adapters._protocol import BackendType


class TestCreatePage:
    def test_unknown_backend_raises(self) -> None:
        with pytest.raises(ValueError, match="Unknown backend"):
            create_page("bogus")

    def test_backend_string_normalised(self) -> None:
        adapter = create_page("HTTP", html="<p>hi</p>")
        assert adapter.backend_name == "http"

    def test_backend_enum(self) -> None:
        adapter = create_page(BackendType.HTTP, html="<p>hi</p>")
        assert adapter.backend_name == "http"

    def test_http_with_html(self) -> None:
        adapter = create_page("http", html="<title>Hello</title><p>World</p>")
        assert adapter.title() == "Hello"
        assert adapter.locator("p").count() == 1

    def test_http_with_url(self) -> None:
        mock_session = MagicMock()
        mock_response = MagicMock()
        mock_response.text = "<title>Fetched</title>"
        mock_response.url = "https://example.com"
        mock_session.get.return_value = mock_response
        adapter = create_page("http", raw=mock_session, url="https://example.com")
        assert adapter.title() == "Fetched"

    def test_playwright_with_raw_page(self) -> None:
        mock_page = MagicMock()
        adapter = create_page("playwright", raw=mock_page)
        assert adapter.backend_name == "playwright"
        assert adapter.raw is mock_page

    def test_selenium_with_raw_driver(self) -> None:
        mock_driver = MagicMock()
        adapter = create_page("selenium", raw=mock_driver)
        assert adapter.backend_name == "selenium"
        assert adapter.raw is mock_driver

    def test_undetected_with_raw_driver(self) -> None:
        mock_driver = MagicMock()
        adapter = create_page("undetected", raw=mock_driver)
        assert adapter.backend_name == "undetected"
        assert adapter.raw is mock_driver

    def test_playwright_no_raw_requires_import(self) -> None:
        with patch.dict("sys.modules", {"playwright": None, "playwright.sync_api": None}):
            with pytest.raises(ImportError, match="playwright"):
                create_page("playwright")

    def test_selenium_no_raw_requires_import(self) -> None:
        with patch.dict("sys.modules", {"selenium": None, "selenium.webdriver": None}):
            with pytest.raises(ImportError, match="selenium"):
                create_page("selenium")


class TestLaunchPaths:
    """Factory launches with the backend libraries replaced by mocks (no browser)."""

    def test_async_page_launches_or_connects(self) -> None:
        browser = MagicMock()
        browser.new_page = AsyncMock(return_value=MagicMock())
        api = MagicMock()
        api.async_playwright.return_value.start = AsyncMock(return_value=MagicMock())
        connect = AsyncMock(return_value=browser)
        with (
            patch.dict(sys.modules, {"playwright": MagicMock(), "playwright.async_api": api}),
            patch("windshield.remote.async_launch_or_connect", connect),
        ):
            adapter = asyncio.run(create_async_playwright_page(headless=True))
        assert adapter.raw is browser.new_page.return_value
        assert connect.await_args.kwargs == {"headless": True}

    def test_async_page_without_playwright(self) -> None:
        with (
            patch.dict(sys.modules, {"playwright.async_api": None}),
            pytest.raises(ImportError, match="async Playwright backend"),
        ):
            asyncio.run(create_async_playwright_page())

    def test_selenium_options(self, tmp_path) -> None:
        selenium = MagicMock()
        options_module = MagicMock()
        modules = {
            "selenium": selenium,
            "selenium.webdriver": selenium.webdriver,
            "selenium.webdriver.chrome": MagicMock(),
            "selenium.webdriver.chrome.options": options_module,
        }
        with patch.dict(sys.modules, modules):
            create_page(
                "selenium",
                profile_dir=tmp_path,
                headless=True,
                user_agent="agent",
                proxy="http://127.0.0.1:1",
            )
        options = options_module.Options.return_value
        assert [c.args[0] for c in options.add_argument.call_args_list] == [
            f"--user-data-dir={tmp_path.resolve()}",
            "--headless=new",
            "--user-agent=agent",
            "--proxy-server=http://127.0.0.1:1",
        ]
        selenium.webdriver.Chrome.assert_called_once_with(options=options)

    def test_undetected_forwards_arguments(self) -> None:
        with patch("windshield.adapters._undetected.create_undetected_browser") as launch:
            assert create_page("undetected", headless=True) is launch.return_value
        launch.assert_called_once_with(profile_dir=None, headless=True, user_agent=None, proxy=None)
