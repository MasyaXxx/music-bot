"""Рассылка админом: разбор кнопок, отправка частями с задержкой."""

from __future__ import annotations

import asyncio
import logging
import re
from typing import Any

from aiogram import Bot
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, MessageEntity

# ~14 сообщ/сек — ниже лимитов Telegram
BROADCAST_DELAY_SEC = 0.07
PROGRESS_EVERY = 20


def parse_url_button_lines(text: str) -> list[tuple[str, str]]:
    """Строки вида «Текст | https://...», до 8 кнопок."""
    out: list[tuple[str, str]] = []
    for line in text.strip().splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if "|" not in line:
            continue
        left, _, right = line.partition("|")
        label = left.strip()
        url = right.strip()
        if not label or not url:
            continue
        if not re.match(r"^https?://", url, re.I):
            continue
        out.append((label[:64], url[:500]))
        if len(out) >= 8:
            break
    return out


def build_url_markup(pairs: list[tuple[str, str]]) -> InlineKeyboardMarkup | None:
    if not pairs:
        return None
    rows: list[list[InlineKeyboardButton]] = []
    for i in range(0, len(pairs), 2):
        chunk = pairs[i : i + 2]
        rows.append([InlineKeyboardButton(text=t, url=u) for t, u in chunk])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _entities_from_stored(raw: list[dict[str, Any]] | None) -> list[MessageEntity] | None:
    if not raw:
        return None
    out: list[MessageEntity] = []
    for d in raw:
        try:
            out.append(MessageEntity.model_validate(d))
        except Exception:
            continue
    return out or None


async def run_broadcast(
    bot: Bot,
    recipients: list[int],
    *,
    use_copy_only: bool,
    src_chat_id: int,
    src_message_id: int,
    photo_file_id: str | None,
    text_plain: str | None,
    caption_plain: str | None,
    text_entities_raw: list[dict[str, Any]] | None,
    caption_entities_raw: list[dict[str, Any]] | None,
    reply_markup: InlineKeyboardMarkup | None,
    progress_chat_id: int,
    progress_message_id: int,
) -> tuple[int, int, int]:
    """
    Возвращает (total, success, errors).
    use_copy_only — copy_message без изменений (без своих кнопок).
    """
    total = len(recipients)
    ok = err = 0
    te = _entities_from_stored(text_entities_raw)
    ce = _entities_from_stored(caption_entities_raw)

    for i, rid in enumerate(recipients, start=1):
        try:
            if use_copy_only:
                await bot.copy_message(
                    chat_id=rid,
                    from_chat_id=src_chat_id,
                    message_id=src_message_id,
                )
            elif photo_file_id:
                await bot.send_photo(
                    chat_id=rid,
                    photo=photo_file_id,
                    caption=caption_plain if caption_plain else None,
                    caption_entities=ce,
                    reply_markup=reply_markup,
                )
            else:
                await bot.send_message(
                    chat_id=rid,
                    text=text_plain or "",
                    entities=te,
                    reply_markup=reply_markup,
                )
            ok += 1
        except Exception as exc:
            logging.warning("broadcast -> %s: %s", rid, exc)
            err += 1
        if i % PROGRESS_EVERY == 0 or i == total:
            try:
                await bot.edit_message_text(
                    chat_id=progress_chat_id,
                    message_id=progress_message_id,
                    text=(
                        f"⏳ Рассылка… {i} / {total}\n"
                        f"📤 Отправлено (успешно): {ok}\n"
                        f"❌ Ошибок: {err}"
                    ),
                )
            except Exception:
                pass
        await asyncio.sleep(BROADCAST_DELAY_SEC)
    return total, ok, err
