"""Ограничение частоты сообщений и callback (антифлуд)."""

from __future__ import annotations

import logging
from collections import defaultdict
from time import monotonic
from typing import Any, Awaitable, Callable

from aiogram import BaseMiddleware
from aiogram.types import CallbackQuery, Message, TelegramObject


class FloodControlMiddleware(BaseMiddleware):
    """Не более `max_events` событий от пользователя за `window_sec` секунд."""

    def __init__(
        self,
        max_events: int = 22,
        window_sec: float = 30.0,
        admin_ids: frozenset[int] | None = None,
    ) -> None:
        self.max_events = max_events
        self.window_sec = window_sec
        self.admin_ids = admin_ids or frozenset()
        self._events: dict[int, list[float]] = defaultdict(list)

    def _allow(self, user_id: int) -> bool:
        if user_id in self.admin_ids:
            return True
        now = monotonic()
        lst = self._events[user_id]
        lst[:] = [t for t in lst if now - t < self.window_sec]
        if len(lst) >= self.max_events:
            return False
        lst.append(now)
        return True

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        uid: int | None = None
        if isinstance(event, Message) and event.from_user:
            uid = event.from_user.id
        elif isinstance(event, CallbackQuery) and event.from_user:
            uid = event.from_user.id
        if uid is None:
            return await handler(event, data)
        if not self._allow(uid):
            logging.info("antiflood: blocked user_id=%s", uid)
            if isinstance(event, Message):
                await event.answer("⏳ Слишком много запросов. Подождите 20–30 секунд и попробуйте снова.")
            elif isinstance(event, CallbackQuery):
                await event.answer("Не так быстро 🙂 Подождите немного.", show_alert=True)
            return None
        return await handler(event, data)
