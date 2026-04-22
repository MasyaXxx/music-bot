"""Обложки альбомов: Deezer (публичный API), при отсутствии — iTunes Search."""

from __future__ import annotations

import json
import logging
from typing import Any
import aiohttp

DEEZER_SEARCH = "https://api.deezer.com/search"
ITUNES_SEARCH = "https://itunes.apple.com/search"


async def _get_json(session: aiohttp.ClientSession, url: str, params: dict[str, Any]) -> Any:
    async with session.get(url, params=params, timeout=aiohttp.ClientTimeout(total=15)) as resp:
        if resp.status != 200:
            return None
        return await resp.json()


async def fetch_album_cover_url(artist: str, title: str) -> str | None:
    """
    URL картинки обложки (HTTPS) или None.
    Сначала Deezer, затем iTunes — без ключей API.
    """
    artist = (artist or "").strip()
    title = (title or "").strip()
    if not artist and not title:
        return None

    q = f"{artist} {title}".strip()
    headers = {"User-Agent": "MusicTelegramBot/1.0"}

    try:
        async with aiohttp.ClientSession(headers=headers) as session:
            data = await _get_json(
                session,
                DEEZER_SEARCH,
                {"q": q, "limit": 5},
            )
            if isinstance(data, dict):
                tracks = data.get("data") or []
                if isinstance(tracks, list):
                    for tr in tracks:
                        if not isinstance(tr, dict):
                            continue
                        alb = tr.get("album") or {}
                        if isinstance(alb, dict):
                            for key in ("cover_xl", "cover_big", "cover_medium"):
                                u = alb.get(key)
                                if isinstance(u, str) and u.startswith("http"):
                                    return u

            data = await _get_json(
                session,
                ITUNES_SEARCH,
                {"term": q, "limit": 1, "entity": "song"},
            )
            if isinstance(data, dict):
                results = data.get("results") or []
                if results and isinstance(results[0], dict):
                    art = results[0].get("artworkUrl100") or results[0].get("artworkUrl60")
                    if isinstance(art, str) and art.startswith("http"):
                        return art.replace("100x100bb", "600x600bb")
    except (aiohttp.ClientError, TimeoutError, json.JSONDecodeError) as exc:
        logging.debug("Cover fetch: %s", exc)
    return None
