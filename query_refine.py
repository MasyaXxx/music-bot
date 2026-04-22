"""Уточнение текстового запроса для поиска музыки (OpenAI-совместимый Chat API)."""

from __future__ import annotations

import json
import logging
from typing import Any

import aiohttp


REFINE_PROMPT = """Ты помогаешь искать музыку на SoundCloud.
Пользователь вводит запрос на любом языке: неточное название, опечатки, описание настроения, жанра, года, сравнения («грустный рэп 2020», «что-то как у the weeknd», «медленный джаз вечером»).

Ответь ОДНОЙ короткой строкой — то, что лучше ввести в поиск музыки: ключевые слова на английском или русском (что уместнее для треков), 4–16 слов.
Обязательно включай в строку жанр и настроение, если пользователь о них говорит или они явно подразумеваются (chill, sad rap, summer vibe, меланхоличный indie и т.д.).
Исправляй опечатки и очевидные искажения имён к более узнаваемому виду.
Без кавычек, без пояснений, без префиксов — только строка поиска.
Если запрос уже выглядит как конкретное название трека или исполнителя — верни его с минимальными исправлениями опечаток."""


async def refine_soundcloud_query(
    user_text: str,
    *,
    api_key: str | None,
    base_url: str,
    model: str,
    timeout_sec: float = 45.0,
) -> str | None:
    """
    Преобразует размытый/описательный запрос в строку для SoundCloud.
    Без API-ключа возвращает None (используется исходный текст).
    """
    text = user_text.strip()
    if not text or not api_key:
        return None

    url = f"{base_url.rstrip('/')}/chat/completions"
    payload: dict[str, Any] = {
        "model": model,
        "temperature": 0.35,
        "max_tokens": 120,
        "messages": [
            {"role": "system", "content": REFINE_PROMPT},
            {"role": "user", "content": text},
        ],
    }
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }

    try:
        async with aiohttp.ClientSession() as session:
            async with session.post(
                url,
                headers=headers,
                json=payload,
                timeout=aiohttp.ClientTimeout(total=timeout_sec),
            ) as resp:
                body = await resp.text()
                if resp.status >= 400:
                    logging.warning("Query refine HTTP %s: %s", resp.status, body[:400])
                    return None
                data = json.loads(body)
    except (aiohttp.ClientError, TimeoutError, json.JSONDecodeError) as exc:
        logging.warning("Query refine failed: %s", exc)
        return None

    try:
        choice = data["choices"][0]["message"]["content"]
        if isinstance(choice, str):
            refined = choice.strip().splitlines()[0].strip()
            if len(refined) > 200:
                refined = refined[:200].rsplit(" ", 1)[0]
            return refined if refined else None
    except (KeyError, IndexError, TypeError):
        pass
    return None
