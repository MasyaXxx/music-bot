"""Единый формат строк списка треков для кнопок (короткие подписи без «ломаных» обрезок)."""

from __future__ import annotations

# Telegram InlineKeyboardButton: безопасно держать подпись до 64 символов (UTF-16 единиц).
TRACK_BUTTON_MAX_LEN = 64


def _shorten(s: str, max_len: int) -> str:
    s = (s or "").strip()
    if not s:
        return ""
    if max_len <= 0:
        return ""
    if len(s) <= max_len:
        return s
    if max_len == 1:
        return "…"
    cut = max_len - 1
    # обрезка по пробелу, если есть
    chunk = s[:cut]
    sp = chunk.rfind(" ")
    if sp > cut * 0.45:
        chunk = chunk[:sp]
    return chunk.rstrip() + "…"


def format_track_button_label(
    index_one_based: int,
    title: str,
    artist: str,
    *,
    max_len: int = TRACK_BUTTON_MAX_LEN,
) -> str:
    """
    Формат: «1. 🎧 Название — Автор» с аккуратным укладыванием в max_len.
    """
    t = (title or "").strip() or "Без названия"
    a = (artist or "").strip() or "Неизвестный исполнитель"
    prefix = f"{index_one_based}. 🎧 "
    sep = " — "
    budget = max_len - len(prefix) - len(sep)
    if budget < 10:
        return _shorten(prefix + t, max_len)

    # Делим бюджет: названию чуть больше, автору — остаток
    t_part = max(6, int(budget * 0.58))
    a_part = budget - t_part
    ts = _shorten(t, t_part)
    au = _shorten(a, a_part)
    line = prefix + ts + sep + au
    if len(line) <= max_len:
        return line
    # Если всё ещё длинно (редкий случай с широкими символами) — жёсткая обрезка всей строки
    return _shorten(line, max_len)
