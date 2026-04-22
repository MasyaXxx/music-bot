"""Очередь тяжёлых задач, ограничение параллелизма и «живой» прогресс в сообщении."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from typing import Any, TypeVar

from aiogram.types import Message

T = TypeVar("T")


class HeavyJobRunner:
    """
    FIFO-очередь: задачи обрабатываются не более чем max_parallel одновременно.
    Каждая задача — вызов async-функции без аргументов (замыкание).
    """

    def __init__(self, max_parallel: int = 2) -> None:
        self._max_parallel = max(1, max_parallel)
        self._queue: asyncio.Queue[tuple[Callable[[], Awaitable[Any]], asyncio.Future[Any]]] = asyncio.Queue()
        self._workers: list[asyncio.Task[Any]] = []
        self._started = False

    def start(self) -> None:
        if self._started:
            return
        self._started = True
        for _ in range(self._max_parallel):
            self._workers.append(asyncio.create_task(self._worker_loop(), name="heavy_job_worker"))

    async def _worker_loop(self) -> None:
        while True:
            fn, fut = await self._queue.get()
            try:
                if fut.cancelled():
                    continue
                result = await fn()
                if not fut.done():
                    fut.set_result(result)
            except asyncio.CancelledError:
                raise
            except BaseException as exc:
                if not fut.done():
                    fut.set_exception(exc)
            finally:
                self._queue.task_done()

    async def run(self, fn: Callable[[], Awaitable[T]]) -> T:
        self.start()
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[T] = loop.create_future()
        await self._queue.put((fn, fut))
        return await fut


heavy_runner = HeavyJobRunner(max_parallel=2)


@contextlib.asynccontextmanager
async def progress_edits(
    status_message: Message,
    *,
    interval: float = 1.35,
    step: int = 9,
    cap: int = 90,
    initial: int = 10,
) -> Any:
    """
    Периодически обновляет текст «⏳ Обрабатываю N%…» пока идёт длительная операция.
    Процент — ориентир по времени (не реальный прогресс yt-dlp), чтобы бот ощущался «живым».
    """
    stop = asyncio.Event()

    async def tick() -> None:
        pct = initial
        while not stop.is_set():
            await asyncio.sleep(interval)
            if stop.is_set():
                break
            pct = min(pct + step, cap)
            try:
                await status_message.edit_text(f"⏳ Обрабатываю {pct}%…")
            except Exception:
                break

    task = asyncio.create_task(tick())
    try:
        yield
    finally:
        stop.set()
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
