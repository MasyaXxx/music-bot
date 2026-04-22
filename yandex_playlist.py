"""
Импорт треков из плейлиста Яндекс.Музыки: requests + BeautifulSoup.
Пауза между HTTP-запросами — чтобы не долбить сервер.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from typing import Any

import requests
from bs4 import BeautifulSoup

_MIN_INTERVAL_SEC = 1.1
_th_lock = threading.Lock()
_last_request_mono = 0.0

_RE_USERS_PLAYLIST = re.compile(
    r"https?://music\.yandex\.(?:ru|com|by|kz)/users/(\d+)/playlists/(\d+)",
    re.I,
)


class YandexPlaylistError(Exception):
    """Базовая ошибка чтения плейлиста."""


class YandexPlaylistAccessError(YandexPlaylistError):
    """403 / приват / регион."""


class YandexPlaylistFetchError(YandexPlaylistError):
    """Сеть, не JSON, пустой ответ."""


def _throttle() -> None:
    global _last_request_mono
    with _th_lock:
        now = time.monotonic()
        wait = _MIN_INTERVAL_SEC - (now - _last_request_mono)
        if wait > 0:
            time.sleep(wait)
        _last_request_mono = time.monotonic()


def _session() -> requests.Session:
    s = requests.Session()
    s.headers.update(
        {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/121.0.0.0 Safari/537.36"
            ),
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "ru,en-US;q=0.9,en;q=0.8",
        }
    )
    return s


def _parse_jsx_tracks(data: dict[str, Any]) -> list[tuple[str, str]]:
    pl = data.get("playlist")
    if not isinstance(pl, dict):
        return []
    raw = pl.get("tracks")
    if not isinstance(raw, list):
        return []
    out: list[tuple[str, str]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        track = item.get("track")
        if not isinstance(track, dict):
            continue
        title = (track.get("title") or "").strip()
        artists = track.get("artists")
        names: list[str] = []
        if isinstance(artists, list):
            for a in artists:
                if isinstance(a, dict) and a.get("name"):
                    names.append(str(a["name"]).strip())
        artist = ", ".join(names).strip()
        if title and artist:
            out.append((title, artist))
    return out


def _fetch_via_playlist_jsx(session: requests.Session, owner: str, kind: str) -> list[tuple[str, str]]:
    _throttle()
    referer = f"https://music.yandex.ru/users/{owner}/playlists/{kind}"
    r = session.get(
        "https://music.yandex.ru/handlers/playlist.jsx",
        params={"owner": owner, "kinds": kind},
        timeout=28,
        headers={"Referer": referer, "X-Requested-With": "XMLHttpRequest"},
    )
    if r.status_code == 403:
        raise YandexPlaylistAccessError("Доступ к плейлисту закрыт или ограничен (403).")
    if r.status_code == 401:
        raise YandexPlaylistAccessError("Нужна авторизация: плейлист приватный.")
    if r.status_code != 200:
        raise YandexPlaylistFetchError(f"Сервер вернул HTTP {r.status_code}.")
    try:
        data = r.json()
    except json.JSONDecodeError as e:
        raise YandexPlaylistFetchError("Ответ не похож на JSON.") from e
    tracks = _parse_jsx_tracks(data)
    if not tracks:
        raise YandexPlaylistFetchError("В ответе нет списка треков (пусто или неизвестный формат).")
    return tracks


def _owner_kind_from_html(html: str) -> tuple[str, str] | None:
    m = re.search(r"/users/(\d+)/playlists/(\d+)", html)
    if m:
        return m.group(1), m.group(2)
    m2 = re.search(r'"uid"\s*:\s*(\d+)[^}]{0,400}?"kind"\s*:\s*(\d+)', html)
    if m2:
        return m2.group(1), m2.group(2)
    return None


def _parse_tracks_from_html_bs4(html: str) -> list[tuple[str, str]]:
    """Ищем встроенный JSON в <script> (страница плейлиста)."""
    soup = BeautifulSoup(html, "html.parser")
    scripts = soup.find_all("script")
    for sc in scripts:
        text = sc.string or sc.get_text() or ""
        if len(text) < 800:
            continue
        if "tracks" not in text and "playlist" not in text.lower():
            continue
        # Пробуем вытащить JSON-блоки с ключом tracks
        for m in re.finditer(r"\{[^{]*\"tracks\"\s*:\s*\[", text):
            start = m.start()
            chunk = text[start : start + 2_000_000]
            depth = 0
            end = None
            for i, ch in enumerate(chunk):
                if ch == "{":
                    depth += 1
                elif ch == "}":
                    depth -= 1
                    if depth == 0:
                        end = i + 1
                        break
            if not end:
                continue
            blob = chunk[:end]
            try:
                data = json.loads(blob)
            except json.JSONDecodeError:
                continue
            if not isinstance(data, dict):
                continue
            tracks = _parse_jsx_tracks(data)
            if not tracks and isinstance(data.get("playlist"), dict):
                tracks = _parse_jsx_tracks({"playlist": data["playlist"]})
            if not tracks and isinstance(data.get("tracks"), list):
                tracks = _parse_jsx_tracks({"playlist": data})
            if tracks:
                return tracks
    return []


def fetch_yandex_playlist_track_pairs(playlist_url: str) -> list[tuple[str, str]]:
    """
    Возвращает список (название, исполнитель) из публичного плейлиста.
    Сначала users/.../playlists/N → handlers/playlist.jsx, иначе GET страницы + BS4 / поиск owner/kind.
    """
    url = playlist_url.strip()
    session = _session()
    m = _RE_USERS_PLAYLIST.search(url)
    if m:
        return _fetch_via_playlist_jsx(session, m.group(1), m.group(2))

    _throttle()
    try:
        r = session.get(url, timeout=28, allow_redirects=True)
    except requests.RequestException as e:
        raise YandexPlaylistFetchError(f"Ошибка сети: {e}") from e

    if r.status_code == 403:
        raise YandexPlaylistAccessError("Страница недоступна (403): плейлист приватный или регион.")
    if r.status_code == 401:
        raise YandexPlaylistAccessError("Нужна авторизация (401).")
    if r.status_code != 200:
        raise YandexPlaylistFetchError(f"HTTP {r.status_code} при загрузке страницы.")

    html = r.text
    ok = _RE_USERS_PLAYLIST.search(r.url) or _RE_USERS_PLAYLIST.search(html)
    if ok:
        try:
            return _fetch_via_playlist_jsx(session, ok.group(1), ok.group(2))
        except YandexPlaylistError:
            logging.info("playlist.jsx после редиректа не сработал, пробуем HTML")

    pair = _owner_kind_from_html(html)
    if pair:
        try:
            return _fetch_via_playlist_jsx(session, pair[0], pair[1])
        except YandexPlaylistError as e:
            logging.info("playlist.jsx по owner/kind из HTML: %s", e)

    from_html = _parse_tracks_from_html_bs4(html)
    if from_html:
        return from_html

    logging.warning("yandex_playlist: не удалось извлечь треки, len(html)=%s", len(html))
    raise YandexPlaylistFetchError("Не удалось разобрать страницу плейлиста.")
