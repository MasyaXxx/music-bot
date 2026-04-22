from __future__ import annotations

import asyncio
import html
import json
import logging
import os
import shutil
import tempfile
import uuid
import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote, quote_plus

import aiohttp


AUDD_ENDPOINT = "https://api.audd.io/"
LRCLIB_SEARCH = "https://lrclib.net/api/search"
LYRICS_OVH_BASE = "https://api.lyrics.ovh/v1"
GENIUS_API_SEARCH = "https://api.genius.com/search"


@dataclass(frozen=True)
class RecognizedSnippet:
    """Результат распознавания фрагмента (отпечаток → трек, как Shazam)."""

    title: str
    artist: str
    album: str | None = None
    # Примерное место в полной песне, где звучит ваш фрагмент (из AudD)
    timecode: str | None = None


class RecognitionError(Exception):
    """Ошибка извлечения аудио или API."""


def _safe_unlink(path: str | None) -> None:
    if path and os.path.isfile(path):
        try:
            os.remove(path)
        except OSError:
            pass


def cleanup_temp_files(*paths: str | None) -> None:
    for p in paths:
        _safe_unlink(p)


async def _run_ffmpeg(args: list[str]) -> None:
    proc = await asyncio.create_subprocess_exec(
        *args,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
    )
    _, stderr = await proc.communicate()
    if proc.returncode != 0:
        err = stderr.decode(errors="replace")[-800:] if stderr else ""
        raise RecognitionError(f"ffmpeg завершился с кодом {proc.returncode}: {err}")


def lrc_synced_to_plain(synced: str) -> str:
    """Убирает таймкоды LRC, оставляет строки текста (удобно читать в Telegram)."""
    lines: list[str] = []
    for line in synced.splitlines():
        s = re.sub(r"^\[[\d.:]+\]\s*", "", line).strip()
        if s:
            lines.append(s)
    return "\n".join(lines).strip()


def _pick_lyrics_from_lrclib_records(records: list[dict[str, Any]]) -> str | None:
    for rec in records:
        plain = (rec.get("plainLyrics") or "").strip()
        if plain:
            return plain
    for rec in records:
        synced = (rec.get("syncedLyrics") or "").strip()
        if synced:
            return lrc_synced_to_plain(synced)
    return None


async def fetch_lyrics_lrclib(artist: str, title: str) -> str | None:
    """Текст песни из LRCLIB (открытая база, без ключа) — ближе к опыту Shazam, чем ссылка в Google."""
    headers = {"User-Agent": "TelegramMusicBot/1.0"}
    timeout = aiohttp.ClientTimeout(total=30)
    artist = artist.strip()
    title = title.strip()
    if not artist or not title:
        return None

    try:
        async with aiohttp.ClientSession(headers=headers, timeout=timeout) as session:
            async with session.get(
                LRCLIB_SEARCH,
                params={"artist_name": artist, "track_name": title},
            ) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    if isinstance(data, list) and data:
                        picked = _pick_lyrics_from_lrclib_records(data)
                        if picked:
                            return picked

            async with session.get(
                LRCLIB_SEARCH,
                params={"q": f"{artist} {title}"},
            ) as resp:
                if resp.status != 200:
                    return None
                data = await resp.json()
                if isinstance(data, list) and data:
                    return _pick_lyrics_from_lrclib_records(data)
    except (aiohttp.ClientError, TimeoutError) as exc:
        logging.warning("LRCLIB lyrics: %s", exc)
        return None
    return None


async def fetch_lyrics_ovh(artist: str, title: str) -> str | None:
    """Запасной источник lyrics.ovh (без ключа)."""
    artist = artist.strip()
    title = title.strip()
    if not artist or not title:
        return None
    path = f"{quote(artist, safe='')}/{quote(title, safe='')}"
    url = f"{LYRICS_OVH_BASE}/{path}"
    headers = {"User-Agent": "MusicTelegramBot/1.0"}
    try:
        async with aiohttp.ClientSession(headers=headers, timeout=aiohttp.ClientTimeout(total=20)) as session:
            async with session.get(url) as resp:
                if resp.status != 200:
                    return None
                data = await resp.json()
    except (aiohttp.ClientError, TimeoutError, json.JSONDecodeError) as exc:
        logging.debug("lyrics.ovh: %s", exc)
        return None
    if not isinstance(data, dict):
        return None
    lyrics = (data.get("lyrics") or "").strip()
    return lyrics or None


def _strip_html_tags(html_fragment: str) -> str:
    t = re.sub(r"<br\s*/?>", "\n", html_fragment, flags=re.IGNORECASE)
    t = re.sub(r"<[^>]+>", "", t)
    t = re.sub(r"\n{3,}", "\n\n", t)
    return t.strip()


def _extract_genius_lyrics_from_page(html: str) -> str | None:
    """Текст из HTML страницы Genius (разметка меняется — несколько вариантов)."""
    chunks: list[str] = []
    for m in re.finditer(r'data-lyrics-container="true"[^>]*>([\s\S]*?)</div>', html, re.IGNORECASE):
        chunks.append(m.group(1))
    if not chunks:
        m = re.search(r'<div[^>]+class="[^"]*Lyrics__Container[^"]*"[^>]*>([\s\S]*?)</div>', html)
        if m:
            chunks.append(m.group(1))
    if not chunks:
        return None
    text = "\n\n".join(_strip_html_tags(c) for c in chunks if c.strip())
    return text.strip() or None


async def fetch_lyrics_genius(artist: str, title: str, access_token: str) -> str | None:
    """
    Поиск на api.genius.com + разбор страницы трека.
    Токен: https://genius.com/api-clients → переменная GENIUS_ACCESS_TOKEN
    """
    artist = artist.strip()
    title = title.strip()
    token = access_token.strip()
    if not artist or not title or not token:
        return None
    q = f"{artist} {title}"
    headers = {
        "Authorization": f"Bearer {token}",
        "User-Agent": "MusicTelegramBot/1.0",
    }
    html_page: str | None = None
    try:
        async with aiohttp.ClientSession(headers=headers, timeout=aiohttp.ClientTimeout(total=25)) as session:
            async with session.get(
                GENIUS_API_SEARCH,
                params={"q": q},
            ) as resp:
                if resp.status != 200:
                    return None
                data = await resp.json()
            hits = (data.get("response") or {}).get("hits") or []
            if not hits or not isinstance(hits[0], dict):
                return None
            song_url = (hits[0].get("result") or {}).get("url")
            if not isinstance(song_url, str) or not song_url.startswith("http"):
                return None
            async with session.get(song_url, allow_redirects=True) as page:
                if page.status != 200:
                    return None
                html_page = await page.text()
    except (aiohttp.ClientError, TimeoutError, json.JSONDecodeError, KeyError, TypeError) as exc:
        logging.warning("Genius lyrics: %s", exc)
        return None
    if not html_page:
        return None
    return _extract_genius_lyrics_from_page(html_page)


async def fetch_lyrics_combined(
    artist: str,
    title: str,
    *,
    genius_access_token: str | None = None,
) -> str | None:
    """
    Текст песни: LRCLIB → lyrics.ovh → Genius (если задан токен).
    """
    try:
        lyrics = await fetch_lyrics_lrclib(artist, title)
        if lyrics and lyrics.strip():
            return lyrics.strip()
    except Exception as exc:
        logging.debug("LRCLIB combined: %s", exc)

    try:
        lyrics = await fetch_lyrics_ovh(artist, title)
        if lyrics and lyrics.strip():
            return lyrics.strip()
    except Exception as exc:
        logging.debug("lyrics.ovh combined: %s", exc)

    if genius_access_token:
        try:
            g = await fetch_lyrics_genius(artist, title, genius_access_token)
            if g and g.strip():
                return g.strip()
        except Exception as exc:
            logging.debug("Genius combined: %s", exc)
    return None


def chunk_text_for_telegram(text: str, limit: int = 3900) -> list[str]:
    """Делит длинный текст на части под лимит Telegram."""
    text = text.strip()
    if not text:
        return []
    if len(text) <= limit:
        return [text]
    parts: list[str] = []
    rest = text
    while rest:
        if len(rest) <= limit:
            parts.append(rest)
            break
        cut = rest.rfind("\n", 0, limit)
        if cut < limit // 2:
            cut = limit
        parts.append(rest[:cut].strip())
        rest = rest[cut:].strip()
    return [p for p in parts if p]


async def extract_audio_for_recognition(source_path: str, *, skip_seconds: float = 0.0) -> str:
    """
    Конвертирует фрагмент в MP3 до 20 с (лимит AudD для стандартного метода).
    skip_seconds — сдвиг начала (для длинного видео: не брать только тишину/интро с 0 с).
    Возвращает путь к временному .mp3 (вызывающий удаляет файл).
    """
    if shutil.which("ffmpeg") is None:
        raise RecognitionError("ffmpeg не найден в PATH. Установите ffmpeg.")

    skip_seconds = max(0.0, float(skip_seconds))

    out_dir = tempfile.gettempdir()
    out_mp3 = os.path.join(out_dir, f"rec_{uuid.uuid4().hex}.mp3")

    cmd_mp3 = [
        "ffmpeg",
        "-y",
        "-i",
        source_path,
    ]
    if skip_seconds > 0:
        cmd_mp3.extend(["-ss", f"{skip_seconds:.3f}"])
    cmd_mp3.extend(
        [
        "-t",
        "20",
        "-vn",
        "-acodec",
        "libmp3lame",
        "-ar",
        "44100",
        "-ac",
        "2",
        "-q:a",
        "4",
        out_mp3,
        ]
    )
    try:
        await _run_ffmpeg(cmd_mp3)
    except RecognitionError:
        _safe_unlink(out_mp3)
        out_m4a = os.path.join(out_dir, f"rec_{uuid.uuid4().hex}.m4a")
        cmd_aac = [
            "ffmpeg",
            "-y",
            "-i",
            source_path,
        ]
        if skip_seconds > 0:
            cmd_aac.extend(["-ss", f"{skip_seconds:.3f}"])
        cmd_aac.extend(
            [
            "-t",
            "20",
            "-vn",
            "-acodec",
            "aac",
            "-b:a",
            "192k",
            out_m4a,
            ]
        )
        try:
            await _run_ffmpeg(cmd_aac)
            return out_m4a
        except RecognitionError:
            _safe_unlink(out_m4a)
            raise
    else:
        return out_mp3


def _read_bytes(path: str) -> bytes:
    with open(path, "rb") as f:
        return f.read()


async def recognize_with_audd(audio_path: str, api_token: str) -> RecognizedSnippet | None:
    """Отправляет файл в AudD. Возвращает None, если трек не распознан."""
    if not api_token.strip():
        raise RecognitionError(
            "Не задан токен AudD. Получите бесплатно на https://dashboard.audd.io/ "
            "и укажите audd_api_token в config или переменную окружения AUDD_API_TOKEN."
        )

    ext = os.path.splitext(audio_path)[1].lower() or ".mp3"
    mime = "audio/mpeg" if ext in (".mp3", ".mpeg") else "audio/mp4"
    filename = f"clip{ext}"

    data = aiohttp.FormData()
    data.add_field("api_token", api_token.strip())
    data.add_field("return", "apple_music,spotify,deezer")
    data.add_field(
        "file",
        await asyncio.to_thread(_read_bytes, audio_path),
        filename=filename,
        content_type=mime,
    )

    try:
        async with aiohttp.ClientSession() as session:
            async with session.post(
                AUDD_ENDPOINT,
                data=data,
                timeout=aiohttp.ClientTimeout(total=90),
            ) as resp:
                body = await resp.text()
                if resp.status >= 400:
                    raise RecognitionError(
                        f"AudD HTTP {resp.status}: {body[:400]}"
                    )
    except aiohttp.ClientError as exc:
        raise RecognitionError(f"Сеть при обращении к AudD: {exc}") from exc

    try:
        payload: dict[str, Any] = json.loads(body)
    except json.JSONDecodeError as exc:
        raise RecognitionError(f"Некорректный ответ AudD: {body[:300]}") from exc

    if payload.get("status") == "error":
        err = payload.get("error") or {}
        code = err.get("error_code")
        msg = err.get("error_message") or str(err)
        if code in (901, 900):
            raise RecognitionError("Неверный или отсутствующий токен AudD (проверьте AUDD_API_TOKEN).")
        if code == 400:
            raise RecognitionError("Файл слишком большой для стандартного распознавания (до ~20 с).")
        if code == 500:
            raise RecognitionError("AudD не смог прочитать аудио (попробуйте другое сообщение).")
        if code == 300:
            raise RecognitionError("Фрагмент слишком короткий или битый — запишите подольше.")
        raise RecognitionError(f"AudD: {msg} (код {code})")

    if payload.get("status") != "success":
        logging.warning("Unexpected AudD payload: %s", body[:500])
        raise RecognitionError("Неожиданный ответ сервиса распознавания.")

    result = payload.get("result")
    if not result:
        return None

    title = (result.get("title") or "").strip() or "Без названия"
    artist = (result.get("artist") or "").strip() or "Unknown artist"
    album = (result.get("album") or "").strip() or None
    timecode = (result.get("timecode") or "").strip() or None
    return RecognizedSnippet(
        title=title,
        artist=artist,
        album=album,
        timecode=timecode,
    )


def format_recognition_caption(snippet: RecognizedSnippet) -> str:
    t = html.escape(snippet.title)
    a = html.escape(snippet.artist)
    lines = [
        "🎯 <b>Фрагмент совпал с треком</b> (поиск по отпечатку аудио)",
        f"<b>{t}</b>",
        f"Исполнитель: {a}",
    ]
    if snippet.album:
        lines.append(f"Альбом: {html.escape(snippet.album)}")
    if snippet.timecode:
        lines.append(f"⏱ Примерно в треке: <code>{html.escape(snippet.timecode)}</code>")
    return "\n".join(lines)


def lyrics_search_url(snippet: RecognizedSnippet) -> str:
    q = quote_plus(f"{snippet.title} {snippet.artist} lyrics")
    return f"https://www.google.com/search?q={q}"

