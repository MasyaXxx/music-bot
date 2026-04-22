"""Фиксация активности пользователей для статистики (middleware)."""

from __future__ import annotations

import logging
from typing import Any, Awaitable, Callable

from aiogram import BaseMiddleware
from aiogram.types import CallbackQuery, Message, TelegramObject

from database import touch_user_activity


class UserActivityMiddleware(BaseMiddleware):
    """Обновляет last_seen / first_seen в stats_users при любом сообщении и callback."""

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
        if uid is not None:
            try:
                await touch_user_activity(uid)
            except Exception:
                logging.exception("touch_user_activity uid=%s", uid)
        return await handler(event, data)
