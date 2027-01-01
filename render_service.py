"""单图渲染调度：排队和绘图共用截止时间，线程真正结束才归还容量。"""

from __future__ import annotations

import asyncio

from astrbot.api import message_components as Comp

_TIMEOUT = 5.0
_PARALLEL = 2
_QUEUE = 8


def _render(text: str, help_menu: bool, title: str | None) -> Comp.Image:
    # 可选依赖仅在开启后由工作线程加载；图片编码也不占用事件循环。
    from .markdown_render import render_markdown

    if help_menu:
        from .markdown_render import help_markdown

        text = help_markdown(text)
    elif title is not None:
        from .command_format import format_command_markdown

        text = format_command_markdown(text, title=title)
    png = render_markdown(text)
    if not isinstance(png, bytes) or not png.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ValueError("渲染器未返回 PNG")
    return Comp.Image.fromBytes(png)


class RenderService:
    """插件实例独享的有界调度器，不跨消息保存正文或图片。"""

    def __init__(self) -> None:
        self._slots = asyncio.Semaphore(_PARALLEL)
        self._waiting: set[asyncio.Task[bool]] = set()
        self._running: dict[asyncio.Future[Comp.Image], asyncio.Future[Comp.Image]] = {}
        self._closed = False

    def _finished(self, job: asyncio.Future[Comp.Image]) -> None:
        self._running.pop(job)
        self._slots.release()
        if not job.cancelled():
            job.exception()  # 请求已超时也要取走迟到的线程异常。

    async def render(
        self, text: str, *, help_menu: bool = False, title: str | None = None
    ) -> Comp.Image:
        """请求一张图片；超限或失败向调用方报错，由发送出口统一降级。"""
        if self._closed:
            raise asyncio.CancelledError
        if len(text) > 20_000:
            raise ValueError("超出单图字符预算")
        if len(self._waiting) + len(self._running) >= _PARALLEL + _QUEUE:
            raise asyncio.QueueFull
        async with asyncio.timeout(_TIMEOUT):
            waiter = asyncio.create_task(self._slots.acquire())
            self._waiting.add(waiter)
            try:
                await waiter
            except asyncio.CancelledError:
                if not waiter.cancelled() and waiter.result():
                    self._slots.release()
                raise
            finally:
                self._waiting.discard(waiter)
            try:
                if self._closed:
                    raise asyncio.CancelledError
                job = asyncio.get_running_loop().run_in_executor(
                    None, _render, text, help_menu, title
                )
            except BaseException:
                self._slots.release()
                raise
            # 卸载时取消答复，不取消底层 Future；线程仍须受并发限制并收尾。
            reply = asyncio.shield(job)
            self._running[job] = reply
            job.add_done_callback(self._finished)
            return await reply

    async def close(self) -> None:
        """停止接单、取消队列并等待已提交的同步绘图结束。"""
        self._closed = True
        for waiter in (*self._waiting, *self._running.values()):
            waiter.cancel()
        if self._waiting or self._running:
            await asyncio.wait((*self._waiting, *self._running))
