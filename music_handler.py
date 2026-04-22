from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
import time
from collections import OrderedDict
import shutil
import tempfile
import uuid
from dataclasses import dataclass
from typing import Any

import yt_dlp


# Плейлисты SoundCloud для разделов (через yt-dlp)
SC_CHARTS_POPULAR = "https://soundcloud.com/charts/top?genre=all-music"
SC_CHARTS_NEW = "https://soundcloud.com/charts/new?genre=all-music"


def track_cache_key(url: str) -> str | None:
    """Стабильный ключ для кэша file_id (один трек — один ключ)."""
    if not url:
        return None
    u = url.strip().split("?")[0].rstrip("/")
    return hashlib.sha256(u.encode("utf-8")).hexdigest()


def _to_youtube_watch_url(url: str) -> str:
    m = re.search(r"(?:v=|youtu\.be/)([a-zA-Z0-9_-]{11})", url)
    if m:
        return f"https://www.youtube.com/watch?v={m.group(1)}"
    return url


@dataclass(frozen=True)
class TrackInfo:
    title: str
    artist: str
    url: str
    #: Позиция в объединённой выдаче поиска (0 = самый верх в SoundCloud). Прокси популярности.
    source_order: int = 10_000


def _entry_to_track(entry: dict[str, Any]) -> TrackInfo | None:
    if not entry:
        return None
    url = entry.get("webpage_url") or entry.get("url")
    if not url or "soundcloud.com" not in url:
        return None
    title = (entry.get("title") or "Без названия").strip()
    artist = (
        entry.get("uploader")
        or entry.get("artist")
        or entry.get("channel")
        or "Unknown artist"
    )
    if isinstance(artist, str):
        artist = artist.strip()
    else:
        artist = "Unknown artist"
    return TrackInfo(title=title, artist=artist, url=url.split("?")[0])


class MusicHandler:
    """Поиск и загрузка через SoundCloud (yt-dlp: scsearch / плейлисты)."""

    _charts_ttl_sec = 300.0
    _popular_cache: tuple[float, list[dict[str, Any]]] | None = None
    _new_releases_cache: tuple[float, list[dict[str, Any]]] | None = None

    _search_cache: OrderedDict[str, tuple[float, list[TrackInfo]]] = OrderedDict()
    _search_cache_ttl_sec = 180.0
    _search_cache_max = 150
    _search_cache_lock: asyncio.Lock | None = None

    @classmethod
    def _search_lock(cls) -> asyncio.Lock:
        if cls._search_cache_lock is None:
            cls._search_cache_lock = asyncio.Lock()
        return cls._search_cache_lock

    # extract_flat: не ходить на страницу каждого трека при разборе выдачи — заметно быстрее поиск.
    _ydl_search_opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "ignoreerrors": True,
        "extract_flat": True,
    }

    _ydl_playlist_opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "ignoreerrors": True,
        "extract_flat": False,
    }

    @staticmethod
    def _soundcloud_search_sync(query: str, limit: int) -> list[TrackInfo]:
        if not query.strip():
            return []
        q = f"scsearch{limit}:{query}"
        tracks: list[TrackInfo] = []
        try:
            with yt_dlp.YoutubeDL(MusicHandler._ydl_search_opts) as ydl:
                info = ydl.extract_info(q, download=False)
        except Exception as exc:
            logging.warning("SoundCloud search error: %s", exc)
            return []

        entries = info.get("entries") if isinstance(info, dict) else None
        if not entries:
            return []

        for entry in entries:
            if not entry:
                continue
            t = _entry_to_track(entry)
            if t:
                tracks.append(t)
            if len(tracks) >= limit:
                break
        return tracks

    @staticmethod
    def _playlist_to_tracks(url: str, max_items: int) -> list[TrackInfo]:
        tracks: list[TrackInfo] = []
        try:
            with yt_dlp.YoutubeDL(MusicHandler._ydl_playlist_opts) as ydl:
                info = ydl.extract_info(url, download=False)
        except Exception as exc:
            logging.warning("SoundCloud playlist error for %s: %s", url, exc)
            return []

        entries = info.get("entries") if isinstance(info, dict) else None
        if not entries:
            return []

        for entry in entries:
            if not entry:
                continue
            t = _entry_to_track(entry)
            if t:
                tracks.append(t)
            if len(tracks) >= max_items:
                break
        return tracks

    async def search_track(self, query: str) -> TrackInfo | None:
        found = await self.search_tracks(query, limit=1)
        return found[0] if found else None

    async def search_tracks(self, query: str, limit: int = 30) -> list[TrackInfo]:
        return await asyncio.to_thread(self._soundcloud_search_sync, query, limit)

    async def search_tracks_merged(self, queries: list[str], limit: int) -> list[TrackInfo]:
        """Несколько запросов подряд, без дубликатов по URL (сначала более приоритетные строки)."""
        seen: set[str] = set()
        out: list[TrackInfo] = []
        order = 0
        for q in queries:
            q = (q or "").strip()
            if not q:
                continue
            batch = await self.search_tracks(q, limit=limit)
            for t in batch:
                u = t.url.split("?")[0].rstrip("/")
                if u in seen:
                    continue
                seen.add(u)
                out.append(
                    TrackInfo(
                        title=t.title,
                        artist=t.artist,
                        url=t.url,
                        source_order=order,
                    )
                )
                order += 1
                if len(out) >= limit:
                    return out
        return out

    @staticmethod
    def _merged_search_cache_key(queries: list[str], limit: int) -> str:
        parts = [re.sub(r"\s+", " ", (q or "").strip().lower()) for q in queries if (q or "").strip()]
        raw = f"{limit}\x1e" + "\x1e".join(parts)
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    async def search_tracks_merged_cached(self, queries: list[str], limit: int) -> list[TrackInfo]:
        """Кэш результатов merged-поиска (TTL), чтобы повторные запросы отвечали быстрее."""
        key = self._merged_search_cache_key(queries, limit)
        now = time.monotonic()
        async with self._search_lock():
            if key in self._search_cache:
                ts, cached = self._search_cache[key]
                if now - ts < self._search_cache_ttl_sec:
                    self._search_cache.move_to_end(key)
                    return list(cached)
                del self._search_cache[key]
        result = await self.search_tracks_merged(queries, limit)
        async with self._search_lock():
            self._search_cache[key] = (now, list(result))
            while len(self._search_cache) > self._search_cache_max:
                self._search_cache.popitem(last=False)
        return list(result)

    async def get_new_releases(self) -> list[dict[str, Any]]:
        """Совместимость с main: отдаём список dict для track_from_catalog_item."""
        now = time.monotonic()
        c = MusicHandler._new_releases_cache
        if c is not None and now - c[0] < self._charts_ttl_sec:
            return c[1]
        tracks = await asyncio.to_thread(self._playlist_to_tracks, SC_CHARTS_NEW, 50)
        if not tracks:
            tracks = await self.search_tracks("new music", limit=15)
        out = [_track_to_catalog_dict(t) for t in tracks]
        MusicHandler._new_releases_cache = (now, out)
        return out

    async def get_popular(self, country: str = "US") -> list[dict[str, Any]]:
        _ = country
        now = time.monotonic()
        c = MusicHandler._popular_cache
        if c is not None and now - c[0] < self._charts_ttl_sec:
            return c[1]
        tracks = await asyncio.to_thread(self._playlist_to_tracks, SC_CHARTS_POPULAR, 50)
        if not tracks:
            tracks = await self.search_tracks("popular", limit=15)
        out = [_track_to_catalog_dict(t) for t in tracks]
        MusicHandler._popular_cache = (now, out)
        return out

    async def get_chart_genre_tracks(self, genre_slug: str, max_items: int = 20) -> list[TrackInfo]:
        """Чарт SoundCloud по жанру (slug), например hiphop, electronic, all-music."""
        g = (genre_slug or "all-music").strip().lower().replace(" ", "-") or "all-music"
        url = f"https://soundcloud.com/charts/top?genre={g}"
        tracks = await asyncio.to_thread(self._playlist_to_tracks, url, max_items)
        if not tracks and g != "all-music":
            return await self.get_chart_genre_tracks("all-music", max_items)
        return tracks

    async def download_audio(self, track_url: str) -> str | None:
        return await asyncio.to_thread(self._download_audio_sync, track_url)

    @staticmethod
    def _download_audio_sync(track_url: str) -> str | None:
        if shutil.which("ffmpeg") is None:
            logging.warning("ffmpeg не найден в PATH — без него MP3 невозможен")
            return None

        url = track_url.strip()
        if "youtube.com" in url or "youtu.be" in url:
            url = _to_youtube_watch_url(url)

        temp_dir = tempfile.gettempdir()
        file_id = uuid.uuid4().hex
        output_template = os.path.join(temp_dir, f"{file_id}.%(ext)s")

        mp3_opts: dict[str, Any] = {
            "format": "bestaudio/best",
            "outtmpl": output_template,
            "noplaylist": True,
            "quiet": True,
            "no_warnings": True,
            "postprocessors": [
                {
                    "key": "FFmpegExtractAudio",
                    "preferredcodec": "mp3",
                    "preferredquality": "192",
                }
            ],
        }

        try:
            with yt_dlp.YoutubeDL(mp3_opts) as ydl:
                ydl.download([url])
        except Exception as exc:
            logging.warning("yt-dlp download error for %s: %s", url, exc)
            return None

        mp3_path = os.path.join(temp_dir, f"{file_id}.mp3")
        if os.path.isfile(mp3_path) and os.path.getsize(mp3_path) > 0:
            return mp3_path
        return None


def _track_to_catalog_dict(t: TrackInfo) -> dict[str, Any]:
    """Для track_from_catalog_item в main: videoId не используется — берём url."""
    return {
        "title": t.title,
        "artist": t.artist,
        "videoId": None,
        "webpage_url": t.url,
        "url": t.url,
    }
