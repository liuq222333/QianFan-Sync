"""一次运行共享点击节奏。等待发生在定位之前，避免页面变化后点击旧坐标。"""
from __future__ import annotations

import random
import time
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Callable


class RunCancelled(BaseException):
    """越过页面层的异常重试，由运行入口统一收尾。"""


@dataclass
class Interaction:
    cancelled: Callable[[], bool]
    minimum: float
    maximum: float
    last_click: float | None = None
    next_click_at: float | None = None


current: ContextVar[Interaction | None] = ContextVar("interaction", default=None)


def check_cancel() -> None:
    control = current.get()
    if control and control.cancelled():
        raise RunCancelled()


def pause(seconds: float) -> None:
    end = time.monotonic() + seconds
    while True:
        check_cancel()
        remaining = end - time.monotonic()
        if remaining <= 0:
            return
        time.sleep(min(remaining, 0.1))


def before_click() -> None:
    """等待到「上次点击 + 随机间隔」；同一次点击的重复调用沿用已抽好的时间点，不重复抽样/等待。"""
    check_cancel()
    control = current.get()
    if control is None or control.last_click is None:
        return
    if control.next_click_at is None:
        control.next_click_at = control.last_click + random.uniform(control.minimum, control.maximum)
    pause(control.next_click_at - time.monotonic())


def clicked() -> None:
    control = current.get()
    if control:
        control.last_click = time.monotonic()
        control.next_click_at = None
