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


@pytest.mark.parametrize("humanize", [False, True])
def test_create_browser_humanize(monkeypatch, humanize):
    launch = AsyncMock()
    monkeypatch.setattr(cloakbrowser, "launch_async", launch)

    async def check_async():
        platform = Mock(spec=BasePlatform)
        browser = await BasePlatform.create_browser(platform, headless=True, humanize=humanize)
        await _browser.create_context(browser)
        assert launch.call_args.kwargs["humanize"] is humanize
        # 统一入口保持窗口自适应；拟人化默认关闭，避免与 no_viewport 冲突。
        assert browser.new_context.call_args.kwargs["no_viewport"] is True

    asyncio.run(check_async())


def test_browser_defaults(monkeypatch):
    launch = AsyncMock()
    persistent = AsyncMock()
    sync = Mock()
    monkeypatch.setattr(cloakbrowser, "launch_async", launch)
    monkeypatch.setattr(cloakbrowser, "launch_persistent_context_async", persistent)
    monkeypatch.setattr(cloakbrowser, "launch", sync)

    async def check_async():
        platform = Mock(spec=BasePlatform)
        await BasePlatform.create_browser(platform, headless=True)
        assert launch.call_args.kwargs["humanize"] is False

        await BasePlatform.create_persistent_context(platform, "profile")
        assert persistent.call_args.kwargs["headless"] is False
        assert "humanize" not in persistent.call_args.kwargs

    asyncio.run(check_async())

    browser = _browser.create_browser_sync()
    assert "humanize" not in sync.call_args.kwargs
    _browser.create_context_sync(browser)
    assert browser.new_context.call_args.kwargs["no_viewport"] is True
