"""
Простая модель рекомендаций: история прослушиваний, плейлист, эвристика жанров, чарты SoundCloud.
Кэш «Тебе понравится» и «Микс дня» на календарный день UTC (user_rec_cache).
«Похожие» считаются на лету от последнего выбранного трека.
"""

from __future__ import annotations

import hashlib
import random
import re
from typing import Any

from music_handler import MusicHandler, TrackInfo
from database import (
    REC_KIND_FOR_YOU,
    REC_KIND_MIX,
    _utc_day,
    get_listen_history,
    get_rec_cache_payload,
    get_user_playlist,
    set_rec_cache_payload,
    tracks_payload_dump,
    tracks_payload_load,
)

REC_SEARCH_LIMIT = 15
LIST_TARGET = 8

# Ключевые слова → slug жанра в URL charts/top?genre=
_GENRE_SLUG_KEYWORDS: list[tuple[str, tuple[str, ...]]] = [
    ("hiphop", ("hip hop", "hip-hop", "rap", "trap", "drill", "рэп", "хип", "биг")),
    ("electronic", ("techno", "house", "edm", "dubstep", "electro", "электро", "техно", "хаус")),
    ("dance", ("dance", "edm", "club", "танцев")),
    ("pop", ("pop", "поп", "radio", "hit")),
    ("rock", ("rock", "рок", "punk", "гитар")),
    ("indie", ("indie", "инди", "alternative")),
    ("metal", ("metal", "метал", "core")),
    ("rnb", ("r&b", "rnb", "soul", "соул")),
    ("latin", ("latin", "reggaeton", "латин")),
    ("jazz", ("jazz", "джаз")),
    ("classical", ("classical", "классик", "piano", "фортеп")),
    ("ambient", ("ambient", "эмбиент", "chill")),
    ("reggae", ("reggae", "dancehall", "регги")),
    ("country", ("country", "кантри")),
    ("folk", ("folk", "фолк", "acoustic")),
]


def _dedupe_tracks(tracks: list[TrackInfo]) -> list[TrackInfo]:
    seen: set[str] = set()
    out: list[TrackInfo] = []
    for t in tracks:
        u = t.url.split("?")[0].rstrip("/")
        if u in seen:
            continue
        seen.add(u)
        out.append(t)
    return out


def _merge_dedupe_tracks(primary: list[TrackInfo], extra: list[TrackInfo], limit: int) -> list[TrackInfo]:
    seen: set[str] = set()
    out: list[TrackInfo] = []
    for t in primary + extra:
        u = t.url.split("?")[0].rstrip("/")
        if u in seen:
            continue
        seen.add(u)
        out.append(t)
        if len(out) >= limit:
            break
    return out


def _catalog_dict_to_track(item: dict[str, Any]) -> TrackInfo | None:
    url = item.get("webpage_url") or item.get("url")
    if not url or "soundcloud.com" not in url:
        return None
    return TrackInfo(
        title=(item.get("title") or "Без названия").strip(),
        artist=(item.get("artist") or "Unknown artist").strip(),
        url=url.split("?")[0],
    )


def _artist_from_playlist_row(track_name: str) -> str | None:
    if " — " in track_name:
        _, right = track_name.rsplit(" — ", 1)
        return right.strip()
    if " - " in track_name:
        _, right = track_name.rsplit(" - ", 1)
        return right.strip()
    return None


def _infer_genre_slug(blob: str) -> str | None:
    b = blob.lower()
    scores: list[tuple[str, int]] = []
    for slug, kws in _GENRE_SLUG_KEYWORDS:
        n = sum(1 for kw in kws if kw in b)
        if n:
            scores.append((slug, n))
    if not scores:
        return None
    scores.sort(key=lambda x: -x[1])
    return scores[0][0]


def _payload_to_tracks(raw: list[dict[str, str]]) -> list[TrackInfo]:
    out: list[TrackInfo] = []
    for row in raw:
        u = (row.get("url") or "").strip()
        if not u:
            continue
        out.append(
            TrackInfo(
                title=row.get("title") or "Без названия",
                artist=row.get("artist") or "Unknown artist",
                url=u.split("?")[0],
            )
        )
    return out


def _tracks_to_payload(tracks: list[TrackInfo]) -> list[dict[str, str]]:
    return [{"title": t.title, "artist": t.artist, "url": t.url} for t in tracks]


async def ensure_for_you(user_id: int, mh: MusicHandler) -> list[TrackInfo]:
    day = _utc_day()
    cached = await get_rec_cache_payload(user_id, day, REC_KIND_FOR_YOU)
    if cached:
        loaded = tracks_payload_load(cached)
        if loaded:
            return _payload_to_tracks(loaded)[:LIST_TARGET]
    tracks = await _build_for_you(user_id, mh)
    await set_rec_cache_payload(user_id, day, REC_KIND_FOR_YOU, tracks_payload_dump(_tracks_to_payload(tracks)))
    return tracks


async def ensure_mix_day(user_id: int, mh: MusicHandler) -> list[TrackInfo]:
    day = _utc_day()
    cached = await get_rec_cache_payload(user_id, day, REC_KIND_MIX)
    if cached:
        loaded = tracks_payload_load(cached)
        if loaded:
            return _payload_to_tracks(loaded)[:LIST_TARGET]
    tracks = await _build_mix_day(user_id, mh)
    await set_rec_cache_payload(user_id, day, REC_KIND_MIX, tracks_payload_dump(_tracks_to_payload(tracks)))
    return tracks


async def build_similar(seed: TrackInfo, mh: MusicHandler) -> list[TrackInfo]:
    q_full = f"{seed.title} {seed.artist}".strip()
    raw = await mh.search_tracks(q_full, limit=REC_SEARCH_LIMIT)
    if len(raw) < 5:
        ex = await mh.search_tracks(seed.artist, limit=REC_SEARCH_LIMIT)
        raw = _merge_dedupe_tracks(raw, ex, REC_SEARCH_LIMIT)
    return raw[:LIST_TARGET]


async def _build_for_you(user_id: int, mh: MusicHandler) -> list[TrackInfo]:
    history = await get_listen_history(user_id, 15)
    playlist = await get_user_playlist(user_id)

    blob_parts: list[str] = []
    weights: dict[str, float] = {}

    for i, (title, artist, _url) in enumerate(history):
        blob_parts.append(f"{title} {artist}")
        a = artist.strip().lower()
        if a and a != "unknown artist":
            w = 3.0 if i < 3 else 2.0 if i < 8 else 1.0
            weights[a] = weights.get(a, 0.0) + w

    for track_name, _u in playlist[:30]:
        blob_parts.append(track_name)
        art = _artist_from_playlist_row(track_name)
        if art:
            al = art.strip().lower()
            if al:
                weights[al] = weights.get(al, 0.0) + 0.85

    blob = " ".join(blob_parts)
    genre = _infer_genre_slug(blob) or "all-music"
    chart_tracks = await mh.get_chart_genre_tracks(genre, 14)

    ranked = sorted(weights.items(), key=lambda x: -x[1])[:6]
    search_pool: list[TrackInfo] = []
    for artist, _w in ranked[:4]:
        art = re.sub(r"[^\w\s\-'\.]", " ", artist).strip()
        if len(art) < 2:
            continue
        found = await mh.search_tracks_merged([f"{art} official", art], limit=6)
        search_pool.extend(found)

    merged = _dedupe_tracks(chart_tracks[:5] + search_pool)
    if len(merged) < LIST_TARGET:
        extra = await mh.search_tracks("soundcloud trending", limit=12)
        merged = _dedupe_tracks(merged + extra)
    if len(merged) < LIST_TARGET:
        pop = await mh.get_popular()
        for item in pop[:20]:
            t = _catalog_dict_to_track(item)
            if t:
                merged.append(t)
        merged = _dedupe_tracks(merged)
    return merged[:LIST_TARGET]


async def _build_mix_day(user_id: int, mh: MusicHandler) -> list[TrackInfo]:
    day = _utc_day()
    seed = int(hashlib.sha256(f"{user_id}:{day}".encode("utf-8")).hexdigest(), 16)
    rng = random.Random(seed)

    popular = await mh.get_popular()
    new_rels = await mh.get_new_releases()
    pt: list[TrackInfo] = []
    for x in popular[:30]:
        t = _catalog_dict_to_track(x)
        if t:
            pt.append(t)
    nr: list[TrackInfo] = []
    for x in new_rels[:30]:
        t = _catalog_dict_to_track(x)
        if t:
            nr.append(t)
    pool = _dedupe_tracks(pt + nr)

    history = await get_listen_history(user_id, 3)
    for title, artist, _ in history:
        q = f"{artist} {title}".strip()
        if len(q) > 3:
            found = await mh.search_tracks(q, limit=2)
            pool.extend(found)
    pool = _dedupe_tracks(pool)

    if len(pool) < LIST_TARGET:
        pool.extend(await mh.search_tracks("charts", limit=12))
        pool = _dedupe_tracks(pool)

    rng.shuffle(pool)
    return pool[:LIST_TARGET]
