"""在后台线程里跑一个 asyncio 事件循环，供 Qt 主线程调用。

pymobiledevice3 v10 的接口全是 async 的，而 Qt 要求界面操作留在主线程。
所以：事件循环独占一条线程，界面通过 ``submit()`` 把协程丢进去，
结果用 Qt 信号回到主线程。
"""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable, Coroutine
from concurrent.futures import Future
from typing import Any, TypeVar

_T = TypeVar("_T")


class AsyncRunner:
    """一条后台事件循环线程。"""

    def __init__(self) -> None:
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()

    def start(self) -> None:
        if self._thread is not None:
            return

        def run() -> None:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            self._loop = loop
            self._ready.set()
            loop.run_forever()

        self._thread = threading.Thread(target=run, name="ifd-aio", daemon=True)
        self._thread.start()
        self._ready.wait(timeout=10)

    def stop(self) -> None:
        if self._loop is None:
            return
        self._loop.call_soon_threadsafe(self._loop.stop)
        if self._thread is not None:
            self._thread.join(timeout=5)
        self._loop = None
        self._thread = None

    @property
    def loop(self) -> asyncio.AbstractEventLoop:
        if self._loop is None:
            raise RuntimeError("事件循环尚未启动")
        return self._loop

    def submit(self, coro: Coroutine[Any, Any, _T]) -> Future[_T]:
        """把协程丢到后台循环执行，拿到一个 concurrent.futures.Future。"""
        return asyncio.run_coroutine_threadsafe(coro, self.loop)

    def submit_with_callbacks(
        self,
        coro: Coroutine[Any, Any, _T],
        on_done: Callable[[_T], None] | None = None,
        on_error: Callable[[BaseException], None] | None = None,
    ) -> Future[_T]:
        """同 submit，但自动在完成后调回调（回调在后台线程被调用，
        界面侧请只在回调里 emit Qt 信号，不要直接动控件）。"""
        future = self.submit(coro)

        def _done(fut: Future[_T]) -> None:
            try:
                result = fut.result()
            except BaseException as exc:  # noqa: BLE001
                if on_error is not None:
                    on_error(exc)
                return
            if on_done is not None:
                on_done(result)

        future.add_done_callback(_done)
        return future
