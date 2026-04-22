"""Ранжирование результатов поиска: лучшие совпадения сверху (жанр, настроение, совпадение слов)."""

from __future__ import annotations

import re

from music_handler import TrackInfo

_RE_NON_ID = re.compile(r"[^\w\s\u0400-\u04ff]", re.UNICODE)

_WORD = re.compile(r"[\w\u0400-\u04ff]+", re.UNICODE)

# Ключи настроения/жанра: бонус, если есть и в запросе, и в title/artist
_MOOD_GENRE = frozenset(
    {
        "sad",
        "happy",
        "chill",
        "trap",
        "rap",
        "house",
        "techno",
        "edm",
        "rock",
        "pop",
        "jazz",
        "lofi",
        "ambient",
        "phonk",
        "drill",
        "rnb",
        "soul",
        "metal",
        "punk",
        "indie",
        "folk",
        "funk",
        "disco",
        "dubstep",
        "trance",
        "melancholic",
        "energetic",
        "dark",
        "bright",
        "summer",
        "winter",
        "night",
        "morning",
        "romantic",
        "груст",
        "весел",
        "весёлы",
        "ночь",
        "утро",
        "лето",
        "зима",
        "романт",
        "рэп",
        "хип",
        "хоп",
        "клуб",
        "танц",
        "меланхол",
        "энерг",
        "спокой",
        "грустн",
        "печаль",
        "радост",
    }
)


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").strip().lower())


def normalize_track_identity(title: str, artist: str) -> str:
    """Ключ для сравнения «тот же трек»: нормализованные название + исполнитель."""
    def strip_id(s: str) -> str:
        s = (s or "").lower()
        s = _RE_NON_ID.sub(" ", s)
        return re.sub(r"\s+", " ", s).strip()

    return f"{strip_id(title)}|{strip_id(artist)}"


def dedupe_tracks_by_title_artist(tracks: list[TrackInfo]) -> list[TrackInfo]:
    """Убирает повторы с одинаковой парой название+исполнитель; оставляет вариант с лучшим местом в выдаче SC."""
    by_key: dict[str, TrackInfo] = {}
    key_order: list[str] = []
    for t in tracks:
        key = normalize_track_identity(t.title, t.artist)
        if not key.strip("|"):
            key = (t.url or "").split("?")[0].rstrip("/")
        if key not in by_key:
            by_key[key] = t
            key_order.append(key)
        elif t.source_order < by_key[key].source_order:
            by_key[key] = t
    return [by_key[k] for k in key_order]


# Вес позиции в выдаче SoundCloud (выше в поиске ≈ популярнее; смешивается с релевантностью).
_POPULARITY_WEIGHT = 58.0


def rank_tracks_for_query(
    tracks: list[TrackInfo],
    original_query: str,
    refined_query: str | None,
) -> list[TrackInfo]:
    """Сортирует треки: релевантность запросу + приоритет верхних позиций выдачи SoundCloud (популярные варианты выше)."""
    if not tracks:
        return tracks

    n = len(tracks)
    orig = _norm(original_query)
    ref = _norm(refined_query) if refined_query else ""
    raw_pool = f"{orig} {ref}".strip()
    tok_set = {t.lower() for t in _WORD.findall(raw_pool) if len(t) >= 2}

    def relevance_only(t: TrackInfo) -> float:
        title = _norm(t.title or "")
        artist = _norm(t.artist or "")
        hay = f"{title} {artist}"
        s = 0.0

        if len(orig) >= 3 and orig in hay:
            s += 42.0
        if len(ref) >= 6:
            if ref in hay:
                s += 36.0
            else:
                parts = [w for w in ref.split() if len(w) >= 3]
                if parts:
                    hit = sum(1 for w in parts if w in hay)
                    s += 14.0 * (hit / len(parts))

        for tok in tok_set:
            tl = len(tok)
            if tl < 2:
                continue
            mult = 3.2 if tl >= 4 else 1.6
            if tok in title:
                s += 5.2 * mult
            if tok in artist:
                s += 4.8 * mult
            elif tok in hay:
                s += 1.6 * mult

        for kw in _MOOD_GENRE:
            if kw in raw_pool and kw in hay:
                s += 7.0

        return s

    def combined_score(t: TrackInfo) -> float:
        rel = relevance_only(t)
        if t.source_order >= 9000:
            return rel
        # Чем выше трек в сырой выдаче SoundCloud, тем больше бонус (первая страница — «самые популярные»).
        pop = _POPULARITY_WEIGHT * (n - t.source_order) / max(n, 1)
        return rel + pop

    scored: list[tuple[float, str, str, TrackInfo]] = []
    for t in tracks:
        sc = combined_score(t)
        scored.append((sc, (t.title or "").lower(), (t.artist or "").lower(), t))

    scored.sort(key=lambda x: (-x[0], x[1], x[2]))
    return [x[3] for x in scored]
