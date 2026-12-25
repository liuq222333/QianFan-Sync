"""检查浏览器入口的拟人化参数与视口配置，无需下载 Chromium。"""
import asyncio
import sys
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import cloakbrowser
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from impl import _browser
from impl.base_platform import BasePlatform


@pytest.mark.parametrize("options, expected", [
    ({}, False),
    ({"humanize": False}, False),
    ({"humanize": True}, True),
])
def test_browser_humanize(monkeypatch, options, expected):
    launch = AsyncMock()
    persistent = AsyncMock()
    sync = Mock()
    monkeypatch.setattr(cloakbrowser, "launch_async", launch)
    monkeypatch.setattr(cloakbrowser, "launch_persistent_context_async", persistent)
    monkeypatch.setattr(cloakbrowser, "launch", sync)

    async def check_async():
        platform = Mock(spec=BasePlatform)
        await _browser.create_browser(headless=True, **options)
        assert launch.call_args.kwargs["humanize"] is expected
        browser = await BasePlatform.create_browser(platform, headless=True, **options)
        await _browser.create_context(browser)
        assert launch.call_args.kwargs["humanize"] is expected
        assert browser.new_context.call_args.kwargs["no_viewport"] is True

        await BasePlatform.create_persistent_context(platform, "profile", **options)
        assert persistent.call_args.kwargs["headless"] is False
        assert persistent.call_args.kwargs["humanize"] is expected
        assert persistent.call_args.kwargs["no_viewport"] is True

    asyncio.run(check_async())

    browser = _browser.create_browser_sync(**options)
    assert sync.call_args.kwargs["humanize"] is expected
    _browser.create_context_sync(browser)
    assert browser.new_context.call_args.kwargs["no_viewport"] is True
