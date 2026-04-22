import asyncio
import hashlib
import hmac
import html
import logging
import os
import re
import sys
import tempfile
import time
import uuid
from typing import Any, Literal
from urllib.parse import quote_plus

from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import Command, CommandObject, CommandStart, StateFilter
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from io import BytesIO

from aiogram.types import (
    CallbackQuery,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
    URLInputFile,
)

from config import load_config
from antiflood import FloodControlMiddleware
from user_activity import UserActivityMiddleware
from database import (
    add_listen_history,
    add_revenue_total,
    add_track_to_playlist,
    claim_share_referral_bonus,
    check_download_allowed,
    clear_audio_cache,
    count_premium_users,
    delete_sponsor_link,
    get_admin_stats,
    get_distinct_recipient_user_ids,
    get_listen_history,
    get_monetization_settings,
    get_ops_settings,
    get_cached_audio_file_id,
    get_sponsor_link,
    get_stats_dashboard,
    get_user_playlist,
    grant_premium_user,
    increment_user_daily_download,
    init_db,
    record_track_download,
    revoke_premium_user,
    set_cached_audio_file_id,
    set_daily_download_limit,
    set_downloads_enabled,
    set_limits_enabled,
    set_sponsor_link,
    utc_day_string,
)
from audio_preview import make_mp3_preview_clip
from music_handler import MusicHandler, TrackInfo, track_cache_key
from track_metadata import fetch_album_cover_url
from query_refine import refine_soundcloud_query
from search_ranking import dedupe_tracks_by_title_artist, rank_tracks_for_query
from track_list_format import format_track_button_label
from runtime import heavy_runner, progress_edits
from yandex_playlist import (
    YandexPlaylistAccessError,
    YandexPlaylistError,
    fetch_yandex_playlist_track_pairs,
)
from recognition import (
    RecognizedSnippet,
    RecognitionError,
    chunk_text_for_telegram,
    cleanup_temp_files,
    extract_audio_for_recognition,
    fetch_lyrics_combined,
    format_recognition_caption,
    recognize_with_audd,
)
from broadcast_helper import build_url_markup, parse_url_button_lines, run_broadcast
from recommendations import build_similar, ensure_for_you, ensure_mix_day
from link_urls import detect_video_platform, extract_first_http_url


router = Router()
config = load_config()
music_handler = MusicHandler()
action_logger = logging.getLogger("bot.actions")
download_logger = logging.getLogger("bot.downloads")
error_logger = logging.getLogger("bot.errors")
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
ACTION_LOG_PATH = os.path.join(BASE_DIR, "bot_actions.log")
DOWNLOAD_LOG_PATH = os.path.join(BASE_DIR, "bot_downloads.log")
ERROR_LOG_PATH = os.path.join(BASE_DIR, "bot_errors.log")


def is_admin(user_id: int | None) -> bool:
    if user_id is None:
        return False
    return user_id in config.admin_ids


def log_user_action(user_id: int | None, action: str, detail: str = "") -> None:
    uid = user_id if user_id is not None else "-"
    action_logger.info("user=%s action=%s %s", uid, action, detail.strip())


def log_download(user_id: int, track: TrackInfo, source: str) -> None:
    download_logger.info(
        "user=%s source=%s title=%s artist=%s url=%s",
        user_id,
        source,
        track.title[:200],
        track.artist[:200],
        track.url[:1000],
    )


def _read_last_log_lines(path: str, limit: int = 30) -> list[str]:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            lines = [line.rstrip() for line in f.readlines() if line.strip()]
    except FileNotFoundError:
        return []
    return lines[-limit:]


def _format_log_view(title: str, path: str, limit: int = 30) -> str:
    lines = _read_last_log_lines(path, limit=limit)
    if not lines:
        return f"{title}\n\n<i>Лог пока пуст.</i>"
    body = "\n".join(html.escape(line) for line in lines)
    text = f"{title}\n\n<pre>{body}</pre>"
    if len(text) <= 4000:
        return text
    trimmed: list[str] = []
    total = 0
    for line in reversed(lines):
        esc = html.escape(line)
        add = len(esc) + 1
        if total + add > 3400:
            break
        trimmed.append(esc)
        total += add
    trimmed.reverse()
    return f"{title}\n\n<pre>{'\n'.join(trimmed)}</pre>"


last_found_track: dict[int, TrackInfo] = {}
# Последний распознанный трек (для кнопки «Текст»)
last_recognized_snippet: dict[int, RecognizedSnippet] = {}
# Варианты с SoundCloud после распознавания фрагмента (кнопки «уточни трек»)
last_recognition_alternatives: dict[int, list[TrackInfo]] = {}
catalog_tracks: dict[int, dict[str, list[TrackInfo]]] = {}
# Поиск: полный список + страница для пагинации
search_session: dict[int, dict[str, Any]] = {}

SEARCH_PAGE_SIZE = 6
# Меньше треков в запросе к SoundCloud — быстрее ответ (хватает на несколько страниц кнопок)
SEARCH_FETCH_LIMIT = 36
# Импорт плейлиста Яндекс.Музыки: пауза между поисками на SoundCloud
YANDEX_IMPORT_SEARCH_DELAY = 0.45
YANDEX_IMPORT_MAX_TRACKS = 80
# Импорт Яндекс: не параллелить и не дублировать тот же источник подряд
_yandex_import_inflight: set[int] = set()
_yandex_last_import_anchor: dict[int, tuple[float, str]] = {}
_YANDEX_IMPORT_DEDUP_SEC = 90.0
# Защита от двойного нажатия по одному треку: второй запрос игнорируется, пока идёт отправка
_send_inflight: set[tuple[int, str]] = set()
# Превью: не дублировать параллельно для того же трека
_preview_inflight: set[tuple[int, str]] = set()
# Поделиться: дублирование трека для пересылки
_share_inflight: set[tuple[int, str]] = set()
# Распознавание: сообщение с клавиатурой трека (chat_id, message_id) — обновить при выборе альтернативы
recognition_track_keyboard_message: dict[int, tuple[int, int]] = {}
BOT_CHANNEL_URL = "https://t.me/Your_music_correct_bot"

_SHARE_START_RE = re.compile(r"^share_(\d+)_(\d{4}-\d{2}-\d{2})_([a-f0-9]{10})$")
# Без «tiktok» в списке — иначе отсекается почти вся русскоязычная выдача SC с пометкой TikTok.
_RECO_REMIX_HINT = re.compile(
    r"\b(remix|rmx|rework|slowed|mashup|bootleg|nightcore|sped\s*up|karaoke)\b|\bcover\s+by\b|\(cover\)",
    re.I,
)
_RECO_UNKNOWN_ARTISTS = frozenset(
    {
        "unknown artist",
        "unknown",
        "неизвестный исполнитель",
        "various artists",
        "various artist",
    },
)

_YANDEX_PLAYLIST_LINE = re.compile(
    r"https?://music\.yandex\.(?:ru|com|by|kz)/[^\s]+",
    re.I,
)


async def resolve_bot_page_url(bot: Bot) -> str:
    """Ссылка на бота для кнопки «Поделиться» (t.me/username или запасной URL)."""
    try:
        me = await bot.get_me()
        if me.username:
            return f"https://t.me/{me.username}"
    except Exception:
        logging.warning("resolve_bot_page_url failed", exc_info=True)
    return BOT_CHANNEL_URL


def _make_share_start_arg(sharer_id: int, bot_token: str) -> str:
    day = utc_day_string()
    sig = hmac.new(bot_token.encode(), f"{sharer_id}:{day}".encode(), hashlib.sha256).hexdigest()[:10]
    return f"share_{sharer_id}_{day}_{sig}"


def _parse_share_start_arg(payload: str, bot_token: str) -> int | None:
    m = _SHARE_START_RE.match((payload or "").strip())
    if not m:
        return None
    uid_s, day, sig = m.groups()
    uid = int(uid_s)
    expected = hmac.new(bot_token.encode(), f"{uid}:{day}".encode(), hashlib.sha256).hexdigest()[:10]
    if not hmac.compare_digest(expected, sig):
        return None
    if day != utc_day_string():
        return None
    return uid


def _share_forward_caption_html(
    track: TrackInfo,
    bot_username: str,
    start_arg: str,
) -> str:
    """Текст к дублируемому аудио для пересылки + бонус по ссылке."""
    title = html.escape((track.title or "")[:300])
    artist = html.escape((track.artist or "")[:300])
    uname = bot_username.strip().lstrip("@")
    safe_name = html.escape(f"@{uname}"[:80])
    start_link = f"https://t.me/{uname}?start={start_arg}"
    safe_link = html.escape(start_link, quote=True)
    return (
        "🔥 <b>Скачал трек тут</b>\n"
        f'👉 <a href="{safe_link}">{safe_name}</a>\n\n'
        f"🎵 <b>{title}</b>\n"
        f"👤 <i>{artist}</i>\n\n"
        "✨ Перешли это сообщение в другой чат — друг получит <b>сам трек</b> вместе с текстом.\n\n"
        "<i>Если друг откроет бота по ссылке выше — тебе <b>+2</b> к дневному лимиту скачиваний (раз на друга в сутки).</i>"
    )


def _share_open_bot_markup(bot_username: str, start_arg: str) -> InlineKeyboardMarkup:
    uname = bot_username.strip().lstrip("@")
    url = f"https://t.me/{uname}?start={start_arg}"
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🚀 Перейти в бота", url=url)],
        ]
    )


def _recognition_skip_seconds_for_media(message: Message) -> float:
    """Для длинного видео/аудио берём кусок не с 0 с — часто в начале тишина или джингл."""
    dur: int | None = None
    if message.video and message.video.duration:
        dur = int(message.video.duration)
    elif message.video_note and message.video_note.duration:
        dur = int(message.video_note.duration)
    elif message.audio and message.audio.duration:
        dur = int(message.audio.duration)
    if not dur or dur < 40:
        return 0.0
    # ~12% длины, но в разумных пределах (не съедаем весь клип)
    return float(min(32, max(6, int(dur * 0.12))))


async def _recognition_soundcloud_candidates(snippet: RecognizedSnippet, *, limit: int = 40) -> list[TrackInfo]:
    """Несколько запросов к SoundCloud после AudD — выше шанс найти тот же трек, что в видео."""
    artist = (snippet.artist or "").strip()
    title = (snippet.title or "").strip()
    if not title and not artist:
        return []
    queries: list[str] = []
    seen: set[str] = set()

    def add(q: str) -> None:
        q = " ".join((q or "").split())
        if len(q) < 2:
            return
        k = q.lower()
        if k in seen:
            return
        seen.add(k)
        queries.append(q)

    add(f"{artist} {title}".strip())
    add(f"{title} {artist}".strip())
    add(title)
    t_no_feat = re.sub(r"\s*\((feat|ft|featuring)\.?[^)]+\)", "", title, flags=re.I)
    t_no_feat = re.sub(r"\s*-\s*(feat|ft)\.?\s+.+$", "", t_no_feat, flags=re.I).strip()
    if t_no_feat and t_no_feat.lower() != title.lower():
        add(f"{artist} {t_no_feat}".strip())
        add(f"{t_no_feat} {artist}".strip())
        add(t_no_feat)
    low_a = artist.lower()
    if low_a not in _RECO_UNKNOWN_ARTISTS and artist:
        add(artist)
        add(f"{artist} - {title}".strip())
    return await music_handler.search_tracks_merged(queries, limit)


def _filter_recognition_remixes(candidates: list[TrackInfo], snippet: RecognizedSnippet) -> list[TrackInfo]:
    """Убираем ремиксы/каверы из выдачи, если пользователь сам не указывал это в распознанном треке."""
    if not candidates:
        return candidates
    st = f"{snippet.title} {snippet.artist}".lower()
    allow = any(
        w in st
        for w in (
            "remix",
            "rmx",
            "cover",
            "slowed",
            "микс",
            "ремикс",
            "кавер",
            "reverb",
        )
    )
    if allow:
        return candidates
    filtered = [t for t in candidates if not _RECO_REMIX_HINT.search(f"{t.title} {t.artist}")]
    return filtered if filtered else candidates


def _looks_yandex_playlist_url(text: str) -> bool:
    m = _YANDEX_PLAYLIST_LINE.search(text)
    if not m:
        return False
    u = m.group(0).lower()
    return ("users/" in u and "/playlists/" in u) or "/playlists/" in u


def _yandex_import_fallback(extra: str = "") -> str:
    base = "Не удалось прочитать плейлист, попробуйте загрузить файл"
    return f"{base}\n\n{extra}" if extra else base


def _yandex_import_anchor_from_url(url: str) -> str:
    m = _YANDEX_PLAYLIST_LINE.search(url)
    if m:
        return m.group(0).split("?")[0].rstrip("/").rstrip(").,]}\"'")
    return url.strip()[:512]


def _yandex_recent_duplicate(uid: int, anchor: str) -> bool:
    prev = _yandex_last_import_anchor.get(uid)
    if not prev:
        return False
    ts, key = prev
    return key == anchor and (time.monotonic() - ts) < _YANDEX_IMPORT_DEDUP_SEC


def _yandex_mark_imported(uid: int, anchor: str) -> None:
    _yandex_last_import_anchor[uid] = (time.monotonic(), anchor)


_EXTINF_LINE = re.compile(r"^#EXTINF:\s*(?:-?\d+)\s*,\s*(.+)\s*$", re.I)


def parse_playlist_file_text(raw: str) -> list[tuple[str, str]]:
    """Строки .m3u / .txt → (title, artist) как у импорта с Яндекса."""
    out: list[tuple[str, str]] = []
    for line in raw.splitlines():
        line = line.strip()
        if not line or line == "#EXTM3U":
            continue
        m = _EXTINF_LINE.match(line)
        if m:
            rest = m.group(1).strip()
        elif line.startswith("#"):
            continue
        else:
            rest = line
        if " — " in rest:
            artist, title = rest.split(" — ", 1)
        elif " - " in rest:
            artist, title = rest.split(" - ", 1)
        else:
            artist, title = "", rest
        artist, title = artist.strip(), title.strip()
        if title:
            out.append((title, artist or "Unknown"))
    return out


async def _apply_track_pairs_to_playlist(uid: int, pairs: list[tuple[str, str]]) -> tuple[int, int, int]:
    pairs = pairs[:YANDEX_IMPORT_MAX_TRACKS]
    added = skipped = not_found = 0
    for title, artist in pairs:
        await asyncio.sleep(YANDEX_IMPORT_SEARCH_DELAY)
        q = f"{artist} {title}".strip()
        found = await music_handler.search_tracks(q, limit=1)
        tr = found[0] if found else None
        if not tr:
            not_found += 1
            continue
        track_name = f"{tr.title} - {tr.artist}"
        if await add_track_to_playlist(uid, track_name, tr.url):
            added += 1
        else:
            skipped += 1
    return added, skipped, not_found


async def _finish_import_status(status: Message, report: str) -> None:
    try:
        await status.edit_text(report)
    except Exception:
        try:
            await status.delete()
        except Exception:
            pass
        await status.bot.send_message(status.chat.id, report)


async def _import_yandex_by_url(message: Message, text: str, state: FSMContext | None) -> None:
    if not message.from_user:
        await message.answer("Не удалось определить пользователя.")
        return
    uid = message.from_user.id
    if uid in _yandex_import_inflight:
        await message.answer("⏳ Импорт уже выполняется — дождись окончания.")
        return
    m = _YANDEX_PLAYLIST_LINE.search(text)
    url = m.group(0).rstrip(").,]}\"'") if m else text.strip()
    anchor = _yandex_import_anchor_from_url(url)
    if _yandex_recent_duplicate(uid, anchor):
        await message.answer(
            "Этот плейлист ты только что импортировал. Подожди немного или пришли другую ссылку.",
        )
        return
    _yandex_import_inflight.add(uid)
    if state is not None:
        await state.clear()
    status = await message.answer("⏳ Импортирую треки...")
    try:
        try:
            pairs = await asyncio.to_thread(fetch_yandex_playlist_track_pairs, url)
        except YandexPlaylistAccessError as exc:
            logging.info("yandex playlist access: %s", exc)
            await _finish_import_status(status, _yandex_import_fallback(str(exc)))
            log_user_action(uid, "yandex_import_fail", "access")
            return
        except YandexPlaylistError as exc:
            logging.info("yandex playlist: %s", exc)
            await _finish_import_status(status, _yandex_import_fallback(str(exc)))
            log_user_action(uid, "yandex_import_fail", str(exc)[:80])
            return
        except Exception:
            logging.exception("yandex playlist import")
            await _finish_import_status(status, _yandex_import_fallback())
            log_user_action(uid, "yandex_import_fail", "exception")
            return

        if not pairs:
            await _finish_import_status(status, _yandex_import_fallback("Список треков пуст."))
            return

        added, skipped, not_found = await _apply_track_pairs_to_playlist(uid, pairs)
        _yandex_mark_imported(uid, anchor)
        report = f"✅ Готово! Добавлено: {added} треков"
        if skipped or not_found:
            report += f"\n(уже в плейлисте: {skipped}, не найдено на SoundCloud: {not_found})"
        await _finish_import_status(status, report)
        log_user_action(uid, "yandex_import_ok", f"+{added} dup={skipped} miss={not_found}")
    finally:
        _yandex_import_inflight.discard(uid)


class AdminState(StatesGroup):
    waiting_for_sponsor_link = State()


class BroadcastState(StatesGroup):
    """Рассылка: контент → кнопки (опц.) → подтверждение."""
    waiting_content = State()
    waiting_buttons = State()
    confirm = State()


class MonetizationState(StatesGroup):
    waiting_daily_limit = State()
    waiting_grant_premium = State()
    waiting_revoke_premium = State()
    waiting_revenue_add = State()


class YandexImportState(StatesGroup):
    waiting_link = State()
    waiting_file = State()


def build_main_menu() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="🔥 Популярное"), KeyboardButton(text="🆕 Новинки")],
            [KeyboardButton(text="⭐ Мой плейлист"), KeyboardButton(text="➕ Добавить в группу")],
            [KeyboardButton(text="🕐 Недавние")],
            [KeyboardButton(text="🎯 Рекомендации")],
        ],
        resize_keyboard=True,
        input_field_placeholder="Песня, голосовое или рекомендации…",
    )


def build_recommendations_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="💜 Тебе понравится", callback_data="rec:for_you")],
            [InlineKeyboardButton(text="🎲 Микс дня", callback_data="rec:mix")],
            [InlineKeyboardButton(text="🔗 Похожие треки", callback_data="rec:similar")],
        ],
    )


def build_yandex_import_choice_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="📄 Файл", callback_data="yimport:file"),
                InlineKeyboardButton(text="🔗 Ссылка", callback_data="yimport:link"),
            ],
        ],
    )


def build_recognition_alternatives_kb(tracks: list[TrackInfo]) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for i, t in enumerate(tracks[:5]):
        label = f"{i + 1}. {t.title} — {t.artist}"[:58]
        rows.append([InlineKeyboardButton(text=label, callback_data=f"rec:alt:{i}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _track_match_score(t: TrackInfo, snippet: RecognizedSnippet) -> int:
    """Чем выше — тем ближе название/исполнитель к распознанному треку."""
    st = snippet.title.lower().strip()
    sa = snippet.artist.lower().strip()
    tt = t.title.lower()
    ta = t.artist.lower()
    hay = f"{tt} {ta}"
    score = 0
    if st:
        if st == tt:
            score += 18
        elif st in tt or tt in st:
            score += 10
        else:
            for w in st.split():
                if len(w) > 2 and w in hay:
                    score += 2
    if sa and sa not in ("unknown artist", "unknown"):
        if sa in ta or ta in sa:
            score += 8
        for part in sa.split():
            if len(part) > 2 and part in ta:
                score += 3
    if st and sa and st in hay and sa in hay:
        score += 6
    return score


def _sort_sc_candidates(candidates: list[TrackInfo], snippet: RecognizedSnippet) -> list[TrackInfo]:
    return sorted(candidates, key=lambda tr: (-_track_match_score(tr, snippet), tr.title.lower()))


def _resolve_fragment_media(message: Message) -> tuple[Any, str] | None:
    """Объект для download + расширение файла (ffmpeg / AudD)."""
    if message.voice:
        return message.voice, ".ogg"
    if message.video:
        return message.video, ".mp4"
    if message.video_note:
        return message.video_note, ".mp4"
    if message.audio:
        mt = (message.audio.mime_type or "").lower()
        if "ogg" in mt or "opus" in mt:
            return message.audio, ".ogg"
        if "mpeg" in mt or "mp3" in mt:
            return message.audio, ".mp3"
        if "m4a" in mt or "mp4" in mt or "aac" in mt:
            return message.audio, ".m4a"
        return message.audio, ".audio"
    if message.document and message.document.mime_type:
        mt = message.document.mime_type.lower()
        if not (mt.startswith("audio/") or mt.startswith("video/")):
            return None
        fname = message.document.file_name or ""
        _, ext = os.path.splitext(fname)
        if ext:
            return message.document, ext
        if "ogg" in mt:
            return message.document, ".ogg"
        if "mpeg" in mt or "mp3" in mt:
            return message.document, ".mp3"
        if mt.startswith("video/"):
            return message.document, ".mp4"
        return message.document, ".bin"
    return None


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


def _track_caption_html(title: str, artist: str) -> str:
    return f"<b>{html.escape(title)}</b>\n<i>{html.escape(artist)}</i>"


async def _send_album_cover_if_available(message: Message, track: TrackInfo) -> bool:
    """Отправляет обложку (Deezer / iTunes). True — фото ушло; False — нет картинки или ошибка."""
    try:
        cover_url = await fetch_album_cover_url(track.artist, track.title)
        if not cover_url:
            return False
        await message.answer_photo(
            photo=URLInputFile(cover_url),
            caption=_track_caption_html(track.title, track.artist),
            parse_mode="HTML",
        )
        return True
    except Exception as exc:
        logging.warning("Обложка не отправлена (%s — %s): %s", track.title, track.artist, exc)
        return False


def build_track_keyboard(
    track: TrackInfo,
    sponsor_url: str | None,
    bot_page_url: str,
) -> InlineKeyboardMarkup:
    """Кнопки под треком: превью, плейлист, текст, похожие, поделиться (дубликат для пересылки)."""
    _ = bot_page_url
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(text="🎧 Превью", callback_data="tr:preview"),
            InlineKeyboardButton(text="⭐ В плейлист", callback_data="add_playlist"),
            InlineKeyboardButton(text="📜 Текст", callback_data="rec:lyrics"),
        ],
        [
            InlineKeyboardButton(text="🔥 Похожие", callback_data="rec:sim"),
            InlineKeyboardButton(text="📤 Поделиться", callback_data="tr:share"),
        ],
    ]
    if sponsor_url:
        rows.append([InlineKeyboardButton(text="📢 Спонсор", url=sponsor_url)])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_admin_root_markup() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="📊 Статистика", callback_data="admin:stats")],
            [InlineKeyboardButton(text="👥 Пользователи", callback_data="admin:users")],
            [InlineKeyboardButton(text="📢 Рассылка", callback_data="admin:broadcast")],
            [InlineKeyboardButton(text="📝 Логи", callback_data="admin:logs")],
            [InlineKeyboardButton(text="⚡ Быстрые действия", callback_data="admin:ops")],
            [InlineKeyboardButton(text="💰 Монетизация", callback_data="admin:monetization")],
            [InlineKeyboardButton(text="⚙️ Настройки", callback_data="admin:settings")],
        ]
    )


def _format_monetization_caption(settings: dict[str, Any], premium_n: int) -> str:
    lim = "вкл." if settings["limits_enabled"] else "выкл."
    return (
        "💰 <b>Монетизация</b>\n\n"
        f"• Лимиты скачиваний: <b>{lim}</b> ({settings['daily_download_limit']} в сутки, UTC)\n"
        f"• Премиум-пользователей: <b>{premium_n}</b>\n"
        f"• Учтённый доход: <b>{settings['revenue_total']}</b> ₽\n\n"
        "<i>Доход накапливается вручную (кнопка «Добавить доход»). Лимит считается "
        "по успешной отправке трека; премиум без лимита.</i>"
    )


def build_monetization_markup(settings: dict[str, Any]) -> InlineKeyboardMarkup:
    toggle = "🔕 Выключить лимиты" if settings["limits_enabled"] else "🔔 Включить лимиты"
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=toggle, callback_data="mono:toggle_limits")],
            [InlineKeyboardButton(text="📉 Задать лимит (скач./день)", callback_data="mono:set_limit")],
            [InlineKeyboardButton(text="⭐ Выдать премиум", callback_data="mono:grant")],
            [InlineKeyboardButton(text="⛔ Снять премиум", callback_data="mono:revoke")],
            [InlineKeyboardButton(text="➕ Добавить доход (₽)", callback_data="mono:add_revenue")],
            _admin_back_home_row(),
        ]
    )


def build_logs_markup(active: str = "errors") -> InlineKeyboardMarkup:
    labels = {
        "errors": "🧯 Ошибки",
        "actions": "👤 Действия",
        "downloads": "⬇️ Скачивания",
    }
    row = [
        InlineKeyboardButton(
            text=("• " + labels[key]) if key == active else labels[key],
            callback_data=f"logs:{key}",
        )
        for key in ("errors", "actions", "downloads")
    ]
    return InlineKeyboardMarkup(inline_keyboard=[row, _admin_back_home_row()])


def _format_ops_caption(ops: dict[str, Any], cache_rows: int) -> str:
    downloads = "включены" if ops["downloads_enabled"] else "отключены"
    restart_mode = (
        "внешняя команда"
        if config.restart_services_cmd
        else "soft restart процесса"
    )
    return (
        "⚡ <b>Быстрые действия</b>\n\n"
        f"• Загрузки: <b>{downloads}</b>\n"
        f"• Аудио-кэш: <b>{cache_rows}</b> записей\n"
        f"• Перезапуск: <b>{restart_mode}</b>\n\n"
        "<i>«Очистить кэш» удаляет сохранённые file_id аудио. "
        "«Отключить загрузки» блокирует отправку полных треков пользователям.</i>"
    )


def build_ops_markup(ops: dict[str, Any]) -> InlineKeyboardMarkup:
    toggle = "⛔ Отключить загрузки" if ops["downloads_enabled"] else "✅ Включить загрузки"
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🧹 Очистить кэш", callback_data="ops:clear_cache")],
            [InlineKeyboardButton(text="🔄 Перезапустить сервисы", callback_data="ops:restart")],
            [InlineKeyboardButton(text=toggle, callback_data="ops:toggle_downloads")],
            _admin_back_home_row(),
        ]
    )


def _admin_back_home_row() -> list[InlineKeyboardButton]:
    return [InlineKeyboardButton(text="◀️ В админ-меню", callback_data="admin:home")]


def build_admin_settings_markup() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🔗 Изменить ссылку спонсора", callback_data="admin_set_sponsor")],
            [InlineKeyboardButton(text="🗑 Удалить ссылку спонсора", callback_data="admin_delete_sponsor")],
            _admin_back_home_row(),
        ]
    )


def build_admin_menu() -> InlineKeyboardMarkup:
    """Меню только рекламы (совместимость + вложенные настройки)."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="Изменить ссылку", callback_data="admin_set_sponsor")],
            [InlineKeyboardButton(text="Удалить ссылку", callback_data="admin_delete_sponsor")],
        ]
    )


def format_chart_item(item: dict) -> str:
    title = item.get("title") or "Без названия"
    artists = item.get("artists") or []
    if isinstance(artists, list) and artists and isinstance(artists[0], dict):
        artist = artists[0].get("name") or "Unknown artist"
    else:
        artist = item.get("artist") or "Unknown artist"
    return f"{title} - {artist}"


def track_from_catalog_item(item: dict[str, Any]) -> TrackInfo | None:
    url = item.get("webpage_url") or item.get("url")
    if url and "soundcloud.com" in url:
        title = item.get("title") or "Без названия"
        artist = item.get("artist") or "Unknown artist"
        return TrackInfo(title=title, artist=artist, url=url.split("?")[0])

    video_id = item.get("videoId")
    if not video_id:
        return None
    title = item.get("title") or "Без названия"
    artists = item.get("artists") or []
    if isinstance(artists, list) and artists and isinstance(artists[0], dict):
        artist = artists[0].get("name") or "Unknown artist"
    else:
        artist = item.get("artist") or "Unknown artist"
    url = f"https://music.youtube.com/watch?v={video_id}"
    return TrackInfo(title=title, artist=artist, url=url)


def build_catalog_keyboard(prefix: str, tracks: list[TrackInfo]) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for idx, track in enumerate(tracks):
        label = format_track_button_label(idx + 1, track.title, track.artist)
        rows.append([InlineKeyboardButton(text=label, callback_data=f"{prefix}:{idx}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def format_search_results_caption_html(user_query: str) -> str:
    """Текст списка выдачи: кавычки вокруг запроса пользователя (HTML)."""
    esc = html.escape(user_query.strip())
    return (
        f'Аудио записи по запросу <b>"{esc}"</b>\n'
        "<i>Лучшие совпадения — сверху. Выбери трек или перелистни страницу.</i>"
    )


def build_search_results_keyboard(sess: dict[str, Any]) -> InlineKeyboardMarkup:
    """Кнопки результатов поиска с глобальным индексом и пагинацией (sp / sg)."""
    tracks: list[TrackInfo] = sess["tracks"]
    page: int = sess["page"]
    total = len(tracks)
    if total == 0:
        return InlineKeyboardMarkup(inline_keyboard=[])

    total_pages = max(1, (total + SEARCH_PAGE_SIZE - 1) // SEARCH_PAGE_SIZE)
    page = max(0, min(page, total_pages - 1))
    sess["page"] = page

    start = page * SEARCH_PAGE_SIZE
    chunk = tracks[start : start + SEARCH_PAGE_SIZE]

    rows: list[list[InlineKeyboardButton]] = []
    for i, track in enumerate(chunk):
        global_idx = start + i
        label = format_track_button_label(global_idx + 1, track.title, track.artist)
        rows.append([InlineKeyboardButton(text=label, callback_data=f"sp:{global_idx}")])

    nav: list[InlineKeyboardButton] = []
    if page > 0:
        nav.append(InlineKeyboardButton(text="« Назад", callback_data=f"sg:{page - 1}"))
    nav.append(
        InlineKeyboardButton(
            text=f"📄 {page + 1}/{total_pages}",
            callback_data="noop",
        )
    )
    if page < total_pages - 1:
        nav.append(InlineKeyboardButton(text="Вперёд »", callback_data=f"sg:{page + 1}"))
    rows.append(nav)

    return InlineKeyboardMarkup(inline_keyboard=rows)


@router.message(CommandStart())
async def cmd_start(message: Message, command: CommandObject) -> None:
    user_id = message.from_user.id if message.from_user else None
    menu = build_main_menu()
    if is_admin(user_id):
        menu.keyboard.append([KeyboardButton(text="⚙️ Управление рекламой")])

    bonus_line = ""
    if user_id and command.args:
        sharer_id = _parse_share_start_arg(command.args.strip(), config.bot_token)
        if sharer_id is not None:
            ok, reason = await claim_share_referral_bonus(sharer_id, user_id)
            if ok:
                bonus_line = (
                    "\n\n✅ Ты помог другу: ему начислено <b>+2</b> к дневному лимиту скачиваний на сегодня (UTC)."
                )
            elif reason == "duplicate":
                bonus_line = "\n\n<i>Засчитано ранее: бонус за эту ссылку сегодня уже был.</i>"
            elif reason == "self":
                bonus_line = "\n\n<i>Это твоя ссылка для друзей — бонус получают они, когда открывают бота впервые по ней.</i>"

    intro_common = (
        "Ищу музыку на SoundCloud: введи название или пришли "
        "<b>голосовое / видео / аудиофайл</b> с фрагментом — распознаю трек и покажу кнопки "
        "«Превью», «В плейлист», «Текст», «Похожие», «Поделиться» (бот пришлёт трек для пересылки в другой чат). "
        "Раздел <b>«Рекомендации»</b> подбирает треки по твоей истории и жанрам; "
        "импорт плейлиста Яндекс.Музыки — вставь ссылку в чат или команда <code>/yandex</code>.\n"
        "Ссылку на ролик <b>TikTok, YouTube или Instagram</b> можно просто вставить в чат — бот распознает музыку."
    )
    intro_common += bonus_line
    if is_admin(user_id):
        await message.answer(
            "Привет, админ!\n\n"
            + intro_common
            + "\n\nКоманда /admin — панель. ⚙️ Управление рекламой — кнопкой в меню.",
            reply_markup=menu,
            parse_mode="HTML",
        )
    else:
        await message.answer(
            "Привет!\n\n" + intro_common,
            reply_markup=menu,
            parse_mode="HTML",
        )


@router.message(Command("admin"))
async def admin_panel_cmd(message: Message) -> None:
    uid = message.from_user.id if message.from_user else None
    if not is_admin(uid):
        await message.answer("⛔ Команда доступна только администраторам.")
        log_user_action(uid, "admin_denied", "/admin")
        return
    log_user_action(uid, "admin_panel_open", "cmd")
    await message.answer("🔐 Админ-панель", reply_markup=build_admin_root_markup())


@router.message(F.text == "⚙️ Управление рекламой")
async def admin_panel_from_button(message: Message) -> None:
    uid = message.from_user.id if message.from_user else None
    if not is_admin(uid):
        await message.answer("⛔ Недостаточно прав.")
        return
    log_user_action(uid, "admin_settings_open", "reply_kb")
    await message.answer("⚙️ Настройки — реклама:", reply_markup=build_admin_settings_markup())


def _ascii_new_users_chart(rows: list[tuple[str, int, int]]) -> str:
    if not rows:
        return "— пока нет данных —"
    mx = max((r[1] for r in rows), default=0)
    cap = mx if mx > 0 else 1
    lines: list[str] = []
    for d, nu, _dl in rows:
        w = min(16, int(16 * nu / cap))
        lines.append(f"{d} │{'█' * w} +{nu}")
    return "\n".join(lines)


def _format_downloads_by_day(rows: list[tuple[str, int, int]]) -> str:
    if not rows:
        return "—"
    return "\n".join(f"{d}: {dl} ⬇️" for d, _nu, dl in rows)


def _format_admin_stats_message(dash: dict[str, Any], legacy: dict[str, int]) -> str:
    lines = [
        "📊 <b>Статистика</b>",
        "",
        f"👥 <b>Пользователи:</b> {dash['total_users']}",
        f"🆕 <b>Новые за сегодня:</b> {dash['new_today']} <i>(UTC)</i>",
        f"🔥 <b>Активные:</b> {dash['dau_24h']} <i>(DAU, 24ч)</i>",
        f"⬇️ <b>Скачивания:</b> {dash['total_downloads']}",
        "",
        f"<i>Плейлист ∪ история (старая метрика): {legacy['users_union']} пользователей</i>",
        "",
        "🏆 <b>Топ треков</b> (по числу скачиваний):",
    ]
    top = dash.get("top_tracks") or []
    if not top:
        lines.append("— пока пусто —")
    else:
        for i, (t, a, n) in enumerate(top, 1):
            lines.append(
                f"{i}. {html.escape((t or '')[:45])} — {html.escape((a or '')[:32])} · <b>{n}</b>",
            )
    lines.extend(
        [
            "",
            "📈 <b>График роста</b> (новые пользователи по дням, UTC):",
            _ascii_new_users_chart(dash.get("daily_rows") or []),
            "",
            "📅 <b>Скачивания по дням:</b>",
            _format_downloads_by_day(dash.get("daily_rows") or []),
        ]
    )
    return "\n".join(lines)


async def _ensure_admin_callback(callback: CallbackQuery) -> bool:
    if not callback.from_user or not is_admin(callback.from_user.id):
        await callback.answer("⛔ Нет доступа.", show_alert=True)
        return False
    return True


@router.callback_query(F.data == "admin:home")
async def admin_callback_home(callback: CallbackQuery) -> None:
    if not await _ensure_admin_callback(callback):
        return
    log_user_action(callback.from_user.id, "admin_nav", "home")
    if callback.message:
        try:
            await callback.message.edit_text("🔐 Админ-панель", reply_markup=build_admin_root_markup())
        except Exception:
            await callback.message.answer("🔐 Админ-панель", reply_markup=build_admin_root_markup())
    await callback.answer()


@router.callback_query(F.data == "admin:stats")
async def admin_callback_stats(callback: CallbackQuery) -> None:
    if not await _ensure_admin_callback(callback):
        return
    uid = callback.from_user.id
    log_user_action(uid, "admin_nav", "stats")
    dash = await get_stats_dashboard()
    legacy = await get_admin_stats()
    text = _format_admin_stats_message(dash, legacy)
    extra = (
        f"\n\n📋 Строк плейлиста: {legacy['rows_playlist']} · история: {legacy['rows_listen']}\n"
        f"💾 Кэш аудио: {legacy['rows_cache']} · спонсор: {'да' if legacy['sponsor_configured'] else 'нет'}"
    )
    if len(text) + len(extra) < 4000:
        text = text + extra
    if callback.message:
        try:
            await callback.message.edit_text(
                text,
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[_admin_back_home_row()]),
                parse_mode="HTML",
            )
        except Exception:
            await callback.message.answer(
                text,
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[_admin_back_home_row()]),
                parse_mode="HTML",
            )
    await callback.answer()


@router.callback_query(F.data == "admin:users")
async def admin_callback_users(callback: CallbackQuery) -> None:
    if not await _ensure_admin_callback(callback):
        return
    log_user_action(callback.from_user.id, "admin_nav", "users")
    ids = await get_distinct_recipient_user_ids()
    n = len(ids)
    preview = ", ".join(str(i) for i in ids[:40])
    if len(ids) > 40:
        preview += f" … (+{len(ids) - 40})"
    text = (
        f"👥 <b>Пользователи в базе</b> (для рассылки): <b>{n}</b>\n\n"
        f"<code>{html.escape(preview or '—')}</code>"
    )
    if callback.message:
        try:
            await callback.message.edit_text(
                text,
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[_admin_back_home_row()]),
                parse_mode="HTML",
            )
        except Exception:
            await callback.message.answer(
                text,
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[_admin_back_home_row()]),
                parse_mode="HTML",
            )
    await callback.answer()


@router.callback_query(F.data == "admin:broadcast")
async def admin_callback_broadcast(callback: CallbackQuery, state: FSMContext) -> None:
    if not await _ensure_admin_callback(callback):
        return
    log_user_action(callback.from_user.id, "admin_nav", "broadcast_start")
    await state.set_state(BroadcastState.waiting_content)
    if callback.message:
        await callback.message.answer(
            "📢 <b>Рассылка</b>\n\n"
            "Пришли <b>одним сообщением</b>:\n"
            "• текст, или\n"
            "• фото (с подписью или без).\n\n"
            "Дальше можно добавить кнопки-ссылки или пропустить.\n"
            "/cancel — отмена.",
            parse_mode="HTML",
        )
    await callback.answer()


async def _render_logs_panel(callback: CallbackQuery, kind: str) -> None:
    mapping = {
        "errors": ("🧯 <b>Последние ошибки</b>", ERROR_LOG_PATH),
        "actions": ("👤 <b>Лог действий пользователей</b>", ACTION_LOG_PATH),
        "downloads": ("⬇️ <b>Лог скачиваний</b>", DOWNLOAD_LOG_PATH),
    }
    title, path = mapping.get(kind, mapping["errors"])
    text = _format_log_view(title, path)
    if callback.message:
        try:
            await callback.message.edit_text(
                text,
                reply_markup=build_logs_markup(kind),
                parse_mode="HTML",
            )
        except Exception:
            await callback.message.answer(
                text,
                reply_markup=build_logs_markup(kind),
                parse_mode="HTML",
            )


async def _count_audio_cache_rows() -> int:
    legacy = await get_admin_stats()
    return int(legacy["rows_cache"])


async def _render_ops_panel(callback: CallbackQuery) -> None:
    ops = await get_ops_settings()
    cache_rows = await _count_audio_cache_rows()
    text = _format_ops_caption(ops, cache_rows)
    if callback.message:
        try:
            await callback.message.edit_text(
                text,
                reply_markup=build_ops_markup(ops),
                parse_mode="HTML",
            )
        except Exception:
            await callback.message.answer(
                text,
                reply_markup=build_ops_markup(ops),
                parse_mode="HTML",
            )


@router.callback_query(F.data == "admin:logs")
async def admin_callback_logs(callback: CallbackQuery) -> None:
    if not await _ensure_admin_callback(callback):
        return
    log_user_action(callback.from_user.id, "admin_nav", "logs")
    await _render_logs_panel(callback, "errors")
    await callback.answer()


@router.callback_query(F.data.startswith("logs:"))
async def admin_callback_logs_filter(callback: CallbackQuery) -> None:
    if not await _ensure_admin_callback(callback):
        return
    kind = (callback.data or "").split(":", 1)[1] if callback.data else "errors"
    if kind not in {"errors", "actions", "downloads"}:
        kind = "errors"
    log_user_action(callback.from_user.id, "admin_logs_filter", kind)
    await _render_logs_panel(callback, kind)
    await callback.answer()


@router.callback_query(F.data == "admin:ops")
async def admin_callback_ops(callback: CallbackQuery) -> None:
    if not await _ensure_admin_callback(callback):
        return
    log_user_action(callback.from_user.id, "admin_nav", "ops")
    await _render_ops_panel(callback)
    await callback.answer()


async def _delayed_restart_current_process(delay_sec: float = 1.0) -> None:
    await asyncio.sleep(delay_sec)
    os.execv(sys.executable, [sys.executable, *sys.argv])


@router.callback_query(F.data == "ops:clear_cache")
async def ops_clear_cache(callback: CallbackQuery) -> None:
    if not await _ensure_admin_callback(callback):
        return
    removed = await clear_audio_cache()
    log_user_action(callback.from_user.id, "ops_clear_cache", str(removed))
    await _render_ops_panel(callback)
    await callback.answer(f"Очищено: {removed}", show_alert=True)


@router.callback_query(F.data == "ops:toggle_downloads")
async def ops_toggle_downloads(callback: CallbackQuery) -> None:
    if not await _ensure_admin_callback(callback):
        return
    ops = await get_ops_settings()
    new_state = not ops["downloads_enabled"]
    await set_downloads_enabled(new_state)
    log_user_action(callback.from_user.id, "ops_toggle_downloads", str(new_state))
    await _render_ops_panel(callback)
    await callback.answer("Сохранено")


@router.callback_query(F.data == "ops:restart")
async def ops_restart_services(callback: CallbackQuery) -> None:
    if not await _ensure_admin_callback(callback):
        return
    log_user_action(callback.from_user.id, "ops_restart", "start")
    if callback.message:
        await callback.message.answer("🔄 Перезапуск запущен.")
    await callback.answer("Перезапускаю…")
    if config.restart_services_cmd:
        try:
            proc = await asyncio.create_subprocess_shell(config.restart_services_cmd)
            log_user_action(callback.from_user.id, "ops_restart", f"cmd pid={proc.pid}")
        except Exception as exc:
            logging.exception("restart services command")
            if callback.message:
                await callback.message.answer(f"❌ Не удалось запустить рестарт: {html.escape(str(exc)[:300])}")
        return
    asyncio.create_task(_delayed_restart_current_process())


@router.callback_query(F.data == "admin:settings")
async def admin_callback_settings(callback: CallbackQuery) -> None:
    if not await _ensure_admin_callback(callback):
        return
    log_user_action(callback.from_user.id, "admin_nav", "settings")
    if callback.message:
        try:
            await callback.message.edit_text(
                "⚙️ <b>Настройки</b>\n\nРекламная ссылка под треками.",
                reply_markup=build_admin_settings_markup(),
                parse_mode="HTML",
            )
        except Exception:
            await callback.message.answer(
                "⚙️ Настройки — реклама:",
                reply_markup=build_admin_settings_markup(),
            )
    await callback.answer()


async def _answer_monetization_panel(message: Message) -> None:
    s = await get_monetization_settings()
    prem = await count_premium_users()
    await message.answer(
        _format_monetization_caption(s, prem),
        reply_markup=build_monetization_markup(s),
        parse_mode="HTML",
    )


@router.callback_query(F.data == "admin:monetization")
async def admin_callback_monetization(callback: CallbackQuery) -> None:
    if not await _ensure_admin_callback(callback):
        return
    log_user_action(callback.from_user.id, "admin_nav", "monetization")
    s = await get_monetization_settings()
    prem = await count_premium_users()
    text = _format_monetization_caption(s, prem)
    if callback.message:
        try:
            await callback.message.edit_text(
                text,
                reply_markup=build_monetization_markup(s),
                parse_mode="HTML",
            )
        except Exception:
            await callback.message.answer(
                text,
                reply_markup=build_monetization_markup(s),
                parse_mode="HTML",
            )
    await callback.answer()


@router.callback_query(F.data == "mono:toggle_limits")
async def mono_toggle_limits(callback: CallbackQuery) -> None:
    if not await _ensure_admin_callback(callback):
        return
    s = await get_monetization_settings()
    await set_limits_enabled(not s["limits_enabled"])
    s = await get_monetization_settings()
    prem = await count_premium_users()
    text = _format_monetization_caption(s, prem)
    if callback.message:
        try:
            await callback.message.edit_text(
                text,
                reply_markup=build_monetization_markup(s),
                parse_mode="HTML",
            )
        except Exception:
            pass
    log_user_action(callback.from_user.id, "mono_toggle_limits", str(s["limits_enabled"]))
    await callback.answer("Сохранено")


@router.callback_query(F.data == "mono:set_limit")
async def mono_set_limit_start(callback: CallbackQuery, state: FSMContext) -> None:
    if not await _ensure_admin_callback(callback):
        return
    await state.set_state(MonetizationState.waiting_daily_limit)
    if callback.message:
        await callback.message.answer(
            "Введи лимит: сколько <b>полных отправок трека</b> в сутки на одного пользователя "
            "(UTC), число от 1 до 10000.\n/cancel — отмена.",
            parse_mode="HTML",
        )
    await callback.answer()


@router.callback_query(F.data == "mono:grant")
async def mono_grant_start(callback: CallbackQuery, state: FSMContext) -> None:
    if not await _ensure_admin_callback(callback):
        return
    await state.set_state(MonetizationState.waiting_grant_premium)
    if callback.message:
        await callback.message.answer(
            "Введи <b>user id</b> в Telegram (число), кому выдать премиум.\n/cancel — отмена.",
            parse_mode="HTML",
        )
    await callback.answer()


@router.callback_query(F.data == "mono:revoke")
async def mono_revoke_start(callback: CallbackQuery, state: FSMContext) -> None:
    if not await _ensure_admin_callback(callback):
        return
    await state.set_state(MonetizationState.waiting_revoke_premium)
    if callback.message:
        await callback.message.answer(
            "Введи <b>user id</b>, у кого снять премиум.\n/cancel — отмена.",
            parse_mode="HTML",
        )
    await callback.answer()


@router.callback_query(F.data == "mono:add_revenue")
async def mono_revenue_start(callback: CallbackQuery, state: FSMContext) -> None:
    if not await _ensure_admin_callback(callback):
        return
    await state.set_state(MonetizationState.waiting_revenue_add)
    if callback.message:
        await callback.message.answer(
            "Введи сумму в <b>₽</b> для учёта дохода (целое число; можно с минусом для корректировки).\n"
            "/cancel — отмена.",
            parse_mode="HTML",
        )
    await callback.answer()


@router.message(
    Command("cancel"),
    StateFilter(
        MonetizationState.waiting_daily_limit,
        MonetizationState.waiting_grant_premium,
        MonetizationState.waiting_revoke_premium,
        MonetizationState.waiting_revenue_add,
    ),
)
async def monetization_cancel(message: Message, state: FSMContext) -> None:
    if not is_admin(message.from_user.id if message.from_user else None):
        return
    await state.clear()
    await message.answer("Ок, отменено.")


@router.message(MonetizationState.waiting_daily_limit, F.text)
async def monetization_save_limit(message: Message, state: FSMContext) -> None:
    uid = message.from_user.id if message.from_user else None
    if not is_admin(uid):
        await state.clear()
        return
    raw = (message.text or "").strip()
    if not raw.isdigit():
        await message.answer("Нужно целое число от 1 до 10000.")
        return
    n = int(raw)
    if n < 1 or n > 10000:
        await message.answer("Допустимо от 1 до 10000.")
        return
    await set_daily_download_limit(n)
    await state.clear()
    log_user_action(uid, "mono_set_limit", str(n))
    await message.answer(f"Лимит сохранён: <b>{n}</b> скачиваний в сутки (UTC).", parse_mode="HTML")
    await _answer_monetization_panel(message)


@router.message(MonetizationState.waiting_grant_premium, F.text)
async def monetization_grant_premium(message: Message, state: FSMContext) -> None:
    uid = message.from_user.id if message.from_user else None
    if not is_admin(uid):
        await state.clear()
        return
    raw = (message.text or "").strip()
    if not raw.isdigit():
        await message.answer("Нужен положительный числовой user id.")
        return
    target = int(raw)
    if target <= 0:
        await message.answer("Некорректный id.")
        return
    await grant_premium_user(target)
    await state.clear()
    log_user_action(uid, "mono_grant_premium", str(target))
    await message.answer(f"Премиум выдан пользователю <code>{target}</code>.", parse_mode="HTML")
    await _answer_monetization_panel(message)


@router.message(MonetizationState.waiting_revoke_premium, F.text)
async def monetization_revoke_premium(message: Message, state: FSMContext) -> None:
    uid = message.from_user.id if message.from_user else None
    if not is_admin(uid):
        await state.clear()
        return
    raw = (message.text or "").strip()
    if not raw.isdigit():
        await message.answer("Нужен числовой user id.")
        return
    target = int(raw)
    removed = await revoke_premium_user(target)
    await state.clear()
    log_user_action(uid, "mono_revoke_premium", str(target))
    if removed:
        await message.answer(f"Премиум снят с <code>{target}</code>.", parse_mode="HTML")
    else:
        await message.answer("Такого премиум-пользователя в базе не было.")
    await _answer_monetization_panel(message)


@router.message(MonetizationState.waiting_revenue_add, F.text)
async def monetization_add_revenue(message: Message, state: FSMContext) -> None:
    uid = message.from_user.id if message.from_user else None
    if not is_admin(uid):
        await state.clear()
        return
    raw = (message.text or "").strip().replace(" ", "")
    if raw.startswith("+"):
        raw = raw[1:]
    try:
        delta = int(raw)
    except ValueError:
        await message.answer("Нужно целое число ₽ (допустим минус для корректировки).")
        return
    new_total = await add_revenue_total(delta)
    await state.clear()
    log_user_action(uid, "mono_revenue_add", str(delta))
    await message.answer(
        f"Учтено: <b>{delta:+d}</b> ₽. Итого доход: <b>{new_total}</b> ₽.",
        parse_mode="HTML",
    )
    await _answer_monetization_panel(message)


def _entity_list_dump(message: Message) -> tuple[str | None, list[dict[str, Any]] | None]:
    """Текст/подпись и сущности для последующей отправки с форматированием."""
    if message.photo:
        cap = message.caption or ""
        ents = message.caption_entities
        raw = [e.model_dump(mode="json") for e in ents] if ents else None
        return cap, raw
    if message.text:
        raw = [e.model_dump(mode="json") for e in message.entities] if message.entities else None
        return message.text, raw
    return None, None


@router.message(
    Command("cancel"),
    StateFilter(BroadcastState.waiting_content, BroadcastState.waiting_buttons, BroadcastState.confirm),
)
async def broadcast_cancel(message: Message, state: FSMContext) -> None:
    if not is_admin(message.from_user.id if message.from_user else None):
        return
    await state.clear()
    await message.answer("Рассылка отменена.")
    log_user_action(message.from_user.id if message.from_user else None, "admin_broadcast_cancel", "")


@router.message(BroadcastState.waiting_content, F.photo | F.text)
async def broadcast_got_content(message: Message, state: FSMContext) -> None:
    uid = message.from_user.id if message.from_user else None
    if not is_admin(uid):
        await state.clear()
        return
    if message.photo:
        ph = message.photo[-1]
        cap, cent_raw = _entity_list_dump(message)
        await state.update_data(
            src_chat_id=message.chat.id,
            src_message_id=message.message_id,
            is_photo=True,
            photo_file_id=ph.file_id,
            caption_plain=cap or "",
            caption_entities_raw=cent_raw,
            text_plain=None,
            text_entities_raw=None,
        )
    elif message.text and message.text.strip():
        txt, tent_raw = _entity_list_dump(message)
        await state.update_data(
            src_chat_id=message.chat.id,
            src_message_id=message.message_id,
            is_photo=False,
            photo_file_id=None,
            caption_plain=None,
            caption_entities_raw=None,
            text_plain=txt or "",
            text_entities_raw=tent_raw,
        )
    else:
        await message.answer("Нужен непустой текст или фото. /cancel — отмена.")
        return
    await state.set_state(BroadcastState.waiting_buttons)
    await message.answer(
        "Кнопки (необязательно): каждая строка вида\n"
        "<code>Текст кнопки | https://ссылка</code>\n"
        "до 8 кнопок. Или <b>/skip</b> — без кнопок.\n"
        "/cancel — отмена.",
        parse_mode="HTML",
    )


@router.message(BroadcastState.waiting_content)
async def broadcast_got_content_wrong(message: Message, state: FSMContext) -> None:
    if not is_admin(message.from_user.id if message.from_user else None):
        return
    await message.answer("Нужно прислать текст или фото. /cancel — отмена.")


@router.message(Command("skip"), StateFilter(BroadcastState.waiting_buttons))
async def broadcast_skip_buttons(message: Message, state: FSMContext) -> None:
    if not is_admin(message.from_user.id if message.from_user else None):
        return
    await _broadcast_show_confirm(message, state, [])


@router.message(BroadcastState.waiting_buttons, ~F.text)
async def broadcast_waiting_buttons_non_text(message: Message, state: FSMContext) -> None:
    if not is_admin(message.from_user.id if message.from_user else None):
        return
    await message.answer("Пришли строки кнопок текстом или нажми /skip. /cancel — отмена.")


@router.message(BroadcastState.waiting_buttons, F.text)
async def broadcast_got_buttons(message: Message, state: FSMContext) -> None:
    uid = message.from_user.id if message.from_user else None
    if not is_admin(uid) or not message.text:
        return
    raw = message.text.strip()
    pairs = parse_url_button_lines(raw)
    if not pairs:
        await message.answer(
            "Не нашёл ни одной строки «Текст | https://…». "
            "Исправь формат, пришли кнопки снова или /skip без кнопок.",
        )
        return
    await _broadcast_show_confirm(message, state, pairs)


async def _broadcast_show_confirm(message: Message, state: FSMContext, pairs: list[tuple[str, str]]) -> None:
    data = await state.get_data()
    markup = build_url_markup(pairs) if pairs else None
    use_copy = markup is None
    n = len(await get_distinct_recipient_user_ids())
    is_photo = bool(data.get("is_photo"))
    kind = "фото" if is_photo else "текст"
    btn_line = f"Кнопок: {len(pairs)}" if pairs else "Без кнопок (копия сообщения как у тебя)"
    preview = (
        f"📋 <b>Проверь рассылку</b>\n\n"
        f"• Тип: {kind}\n"
        f"• {btn_line}\n"
        f"• Получателей в базе: <b>{n}</b>\n\n"
        f"Нажми «Отправить» для старта или «Отмена»."
    )
    await state.update_data(button_pairs=pairs, use_copy_only=use_copy)
    await state.set_state(BroadcastState.confirm)
    await message.answer(
        preview,
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="✅ Отправить всем", callback_data="bc:go")],
                [InlineKeyboardButton(text="❌ Отмена", callback_data="bc:abort")],
            ]
        ),
    )


@router.callback_query(F.data == "bc:abort", StateFilter(BroadcastState.confirm))
async def broadcast_confirm_abort(callback: CallbackQuery, state: FSMContext) -> None:
    if not await _ensure_admin_callback(callback):
        return
    await state.clear()
    log_user_action(callback.from_user.id, "admin_broadcast_abort", "confirm")
    if callback.message:
        try:
            await callback.message.edit_text("Рассылка отменена.")
        except Exception:
            await callback.message.answer("Рассылка отменена.")
    await callback.answer()


@router.callback_query(F.data == "bc:go", StateFilter(BroadcastState.confirm))
async def broadcast_confirm_go(callback: CallbackQuery, state: FSMContext) -> None:
    if not await _ensure_admin_callback(callback):
        return
    data = await state.get_data()
    await state.clear()
    await callback.answer("Запускаю…")

    uid = callback.from_user.id
    src_chat_id = data.get("src_chat_id")
    src_message_id = data.get("src_message_id")
    use_copy_only = bool(data.get("use_copy_only", True))
    photo_file_id = data.get("photo_file_id")
    text_plain = data.get("text_plain")
    caption_plain = data.get("caption_plain")
    text_entities_raw = data.get("text_entities_raw")
    caption_entities_raw = data.get("caption_entities_raw")
    pairs: list[tuple[str, str]] = data.get("button_pairs") or []
    markup = build_url_markup(pairs) if pairs else None

    if callback.message:
        try:
            await callback.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass

    if src_chat_id is None or src_message_id is None:
        if callback.message:
            await callback.message.answer("Ошибка: нет исходного сообщения. Начни рассылку заново.")
        return

    recipients = await get_distinct_recipient_user_ids()
    if not recipients:
        if callback.message:
            await callback.message.answer("В базе нет пользователей для рассылки.")
        log_user_action(uid, "admin_broadcast_skip", "no_recipients")
        return

    if not callback.message:
        return
    status_msg = await callback.message.answer(f"⏳ Подготовка… 0 / {len(recipients)}")
    total, ok, err = await run_broadcast(
        callback.bot,
        recipients,
        use_copy_only=use_copy_only,
        src_chat_id=int(src_chat_id),
        src_message_id=int(src_message_id),
        photo_file_id=photo_file_id,
        text_plain=text_plain,
        caption_plain=caption_plain if caption_plain is not None else None,
        text_entities_raw=text_entities_raw,
        caption_entities_raw=caption_entities_raw,
        reply_markup=markup,
        progress_chat_id=status_msg.chat.id,
        progress_message_id=status_msg.message_id,
    )
    report = (
        f"✅ <b>Рассылка завершена</b>\n\n"
        f"• Отправлено (попыток): <b>{total}</b>\n"
        f"• Доставлено без ошибки (принято Telegram): <b>{ok}</b>\n"
        f"• Ошибок: <b>{err}</b>\n\n"
        f"<i>Отчёт о прочтении в личке недоступен; «доставлено» = успешный вызов send/copy.</i>"
    )
    if callback.message:
        await callback.message.answer(report, parse_mode="HTML")
    log_user_action(uid, "admin_broadcast_done", f"total={total} ok={ok} err={err}")


@router.callback_query(F.data == "admin_set_sponsor")
async def admin_set_sponsor(callback: CallbackQuery, state: FSMContext) -> None:
    if not await _ensure_admin_callback(callback):
        return
    log_user_action(callback.from_user.id, "admin_sponsor_edit_start", "")
    await state.set_state(AdminState.waiting_for_sponsor_link)
    if callback.message:
        await callback.message.answer("Отправь новую ссылку спонсора (http:// или https://).")
    await callback.answer()


@router.callback_query(F.data == "admin_delete_sponsor")
async def admin_delete_sponsor(callback: CallbackQuery) -> None:
    if not await _ensure_admin_callback(callback):
        return
    await delete_sponsor_link()
    log_user_action(callback.from_user.id, "admin_sponsor_delete", "")
    if callback.message:
        await callback.message.answer("Ссылка спонсора удалена.")
    await callback.answer("Удалено")


@router.message(AdminState.waiting_for_sponsor_link)
async def save_new_sponsor_link(message: Message, state: FSMContext) -> None:
    user_id = message.from_user.id if message.from_user else None
    text = message.text.strip() if message.text else ""
    if not is_admin(user_id):
        await state.clear()
        await message.answer("⛔ Недостаточно прав.")
        return
    if not (text.startswith("http://") or text.startswith("https://")):
        await message.answer("Некорректная ссылка. Отправь URL с http:// или https://.")
        return

    await set_sponsor_link(text)
    await state.clear()
    log_user_action(user_id, "admin_sponsor_save", text[:80])
    await message.answer("Новая ссылка спонсора сохранена.")


@router.message(F.text == "🆕 Новинки")
async def show_new_releases(message: Message) -> None:
    releases = await music_handler.get_new_releases()
    if not releases:
        await message.answer("Пока не удалось получить список новинок.")
        return

    tracks: list[TrackInfo] = []
    for item in releases:
        track = track_from_catalog_item(item)
        if track:
            tracks.append(track)
        if len(tracks) == 5:
            break
    if not tracks:
        await message.answer("В новинках пока нет доступных треков.")
        return

    if message.from_user:
        user_tracks = catalog_tracks.setdefault(message.from_user.id, {})
        user_tracks["new"] = tracks

    await message.answer(
        "🆕 Новинки: выбери трек кнопкой ниже.",
        reply_markup=build_catalog_keyboard("new_pick", tracks),
    )


@router.message(F.text == "🔥 Популярное")
async def show_popular(message: Message) -> None:
    popular = await music_handler.get_popular()
    if not popular:
        await message.answer("Пока не удалось получить список популярных треков.")
        return

    tracks: list[TrackInfo] = []
    for item in popular:
        track = track_from_catalog_item(item)
        if track:
            tracks.append(track)
        if len(tracks) == 5:
            break
    if not tracks:
        await message.answer("В популярном пока нет доступных треков.")
        return

    if message.from_user:
        user_tracks = catalog_tracks.setdefault(message.from_user.id, {})
        user_tracks["popular"] = tracks

    await message.answer(
        "🔥 Популярное: выбери трек кнопкой ниже.",
        reply_markup=build_catalog_keyboard("popular_pick", tracks),
    )


@router.callback_query(F.data.startswith("new_pick:"))
async def pick_new_track(callback: CallbackQuery) -> None:
    await send_catalog_track(callback, "new")


@router.callback_query(F.data.startswith("popular_pick:"))
async def pick_popular_track(callback: CallbackQuery) -> None:
    await send_catalog_track(callback, "popular")


@router.callback_query(F.data.startswith("hist_pick:"))
async def pick_history_track(callback: CallbackQuery) -> None:
    await send_catalog_track(callback, "history")


@router.callback_query(F.data.startswith("recfy:"))
async def pick_rec_for_you_track(callback: CallbackQuery) -> None:
    await send_catalog_track(callback, "rec_for_you")


@router.callback_query(F.data.startswith("recmx:"))
async def pick_rec_mix_track(callback: CallbackQuery) -> None:
    await send_catalog_track(callback, "rec_mix")


@router.callback_query(F.data.startswith("recsm:"))
async def pick_rec_similar_track(callback: CallbackQuery) -> None:
    await send_catalog_track(callback, "rec_similar")


async def send_catalog_track(callback: CallbackQuery, source: str) -> None:
    if not callback.from_user or not callback.data:
        await callback.answer("Не удалось обработать выбор.", show_alert=True)
        return

    parts = callback.data.split(":")
    if len(parts) != 2 or not parts[1].isdigit():
        await callback.answer("Некорректный выбор.", show_alert=True)
        return
    idx = int(parts[1])

    tracks = catalog_tracks.get(callback.from_user.id, {}).get(source, [])
    if idx < 0 or idx >= len(tracks):
        await callback.answer("Список устарел. Открой раздел заново.", show_alert=True)
        return
    if not callback.message:
        await callback.answer("Сообщение недоступно.", show_alert=True)
        return

    track = tracks[idx]
    sponsor_url = await get_sponsor_link()
    await callback.answer()
    result = await send_track_audio(callback.message, callback.from_user.id, track, sponsor_url)
    if result == "duplicate" and callback.message:
        await callback.message.answer("Этот трек уже отправляется — подождите секунду.")


def _safe_audio_filename(title: str, path: str) -> str:
    safe = "".join(c for c in title if c.isalnum() or c in (" ", "-", "_", "."))[:80]
    ext = os.path.splitext(path)[1].lower() or ".mp3"
    name = (safe or "track").strip()
    return f"{name}{ext}"


async def send_track_audio(
    message: Message,
    user_id: int,
    track: TrackInfo,
    sponsor_url: str | None,
) -> Literal["ok", "duplicate", "limit"]:
    """
    Отправляет аудио.
    duplicate — параллельный повтор того же трека; limit — дневной лимит (сообщение уже отправлено).
    """
    ck = track_cache_key(track.url)
    inflight_key = (user_id, ck or track.url.split("?")[0].rstrip("/"))
    if inflight_key in _send_inflight:
        return "duplicate"
    ops = await get_ops_settings()
    if not ops["downloads_enabled"] and user_id not in config.admin_ids:
        await message.answer("⛔ Загрузки временно отключены администратором. Попробуйте позже.")
        return "limit"
    if user_id not in config.admin_ids:
        allowed, deny_msg = await check_download_allowed(user_id)
        if not allowed:
            if deny_msg:
                await message.answer(deny_msg)
            return "limit"
    _send_inflight.add(inflight_key)
    try:
        bot_page_url = await resolve_bot_page_url(message.bot)
        last_found_track[user_id] = track
        last_recognized_snippet[user_id] = RecognizedSnippet(
            title=track.title,
            artist=track.artist,
        )
        cache_key = ck

        if cache_key:
            cached_file_id = await get_cached_audio_file_id(cache_key)
            if cached_file_id:
                has_cover = await _send_album_cover_if_available(message, track)
                cap = "" if has_cover else _track_caption_html(track.title, track.artist)
                await message.answer_audio(
                    audio=cached_file_id,
                    title=track.title,
                    performer=track.artist,
                    caption=cap or None,
                    parse_mode="HTML" if cap else None,
                    reply_markup=build_track_keyboard(track, sponsor_url, bot_page_url),
                )
                await add_listen_history(user_id, track.title, track.artist, track.url)
                await record_track_download(track.title, track.artist, track.url)
                if user_id not in config.admin_ids:
                    await increment_user_daily_download(user_id)
                log_user_action(user_id, "send_track", f"cached {track.title} — {track.artist}")
                log_download(user_id, track, "cache")
                return "ok"

        progress_msg = await message.answer("⏳ Обрабатываю 12%…")
        audio_path: str | None = None
        try:
            async with progress_edits(progress_msg, initial=12, step=10, interval=1.3, cap=88):
                audio_path = await heavy_runner.run(lambda: music_handler.download_audio(track.url))
        finally:
            try:
                await progress_msg.delete()
            except Exception:
                pass
        if not audio_path:
            await message.answer(
                "Не удалось скачать и сконвертировать в MP3 (нужны `yt-dlp`, `ffmpeg` в PATH и интернет). "
                "Отправляю ссылку на трек:",
                reply_markup=build_track_keyboard(track, sponsor_url, bot_page_url),
            )
            return "ok"

        try:
            has_cover = await _send_album_cover_if_available(message, track)
            cap = "" if has_cover else _track_caption_html(track.title, track.artist)
            audio_file = FSInputFile(audio_path, filename=_safe_audio_filename(track.title, audio_path))
            sent_msg = await message.answer_audio(
                audio=audio_file,
                title=track.title,
                performer=track.artist,
                caption=cap or None,
                parse_mode="HTML" if cap else None,
                reply_markup=build_track_keyboard(track, sponsor_url, bot_page_url),
            )
            if cache_key and sent_msg.audio and sent_msg.audio.file_id:
                await set_cached_audio_file_id(cache_key, sent_msg.audio.file_id)
            await add_listen_history(user_id, track.title, track.artist, track.url)
            await record_track_download(track.title, track.artist, track.url)
            if user_id not in config.admin_ids:
                await increment_user_daily_download(user_id)
            log_user_action(user_id, "send_track", f"download {track.title} — {track.artist}")
            log_download(user_id, track, "download")
        finally:
            try:
                os.remove(audio_path)
            except OSError:
                pass
        return "ok"
    finally:
        _send_inflight.discard(inflight_key)


@router.message(F.text == "⭐ Мой плейлист")
async def show_playlist(message: Message) -> None:
    if not message.from_user:
        await message.answer("Не удалось определить пользователя.")
        return

    playlist = await get_user_playlist(message.from_user.id)
    if not playlist:
        await message.answer("Твой плейлист пока пуст.")
        return

    lines = [f"{idx}. {track_name}\n{track_url}" for idx, (track_name, track_url) in enumerate(playlist, start=1)]
    await message.answer("Твой плейлист:\n\n" + "\n\n".join(lines))


@router.message(F.text == "🕐 Недавние")
async def show_listen_history(message: Message) -> None:
    if not message.from_user:
        await message.answer("Не удалось определить пользователя.")
        return
    rows = await get_listen_history(message.from_user.id, limit=10)
    if not rows:
        await message.answer(
            "Пока пусто: история появится после того, как бот пришлёт трек целиком (из поиска, новинок или популярного).",
        )
        return
    tracks = [TrackInfo(title=t, artist=a, url=u) for t, a, u in rows]
    catalog_tracks.setdefault(message.from_user.id, {})["history"] = tracks
    log_user_action(message.from_user.id, "open_history", f"{len(tracks)} items")
    await message.answer(
        "🕐 Последние треки — нажми, чтобы снова получить файл (быстрее, если трек уже в кэше бота).",
        reply_markup=build_catalog_keyboard("hist_pick", tracks),
    )


@router.message(F.text == "➕ Добавить в группу")
async def add_bot_to_group(message: Message) -> None:
    me = await message.bot.get_me()
    username = me.username
    if not username:
        await message.answer("Не удалось получить username бота.")
        return

    group_url = f"https://t.me/{username}?startgroup=true"
    keyboard = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="➕ Добавить в группу", url=group_url)],
        ]
    )
    await message.answer("Нажми кнопку ниже, чтобы добавить бота в группу:", reply_markup=keyboard)


async def _recognition_dispatch_audd_and_reply(
    message: Message,
    clip_path: str,
    status_msg: Message,
    uid: int,
    *,
    not_found_hint: str = (
        "❌ Фрагмент не сопоставился с известным треком. "
        "Запиши громче, 5–20 сек чистого звука без шума."
    ),
) -> None:
    """AudD + выдача трека на SoundCloud (общий путь для медиа и ссылок на видео)."""
    snippet = await heavy_runner.run(
        lambda: recognize_with_audd(clip_path, config.audd_api_token),
    )
    if not snippet:
        try:
            await status_msg.edit_text(not_found_hint)
        except Exception:
            await message.answer(not_found_hint)
        return

    q = f"{snippet.artist} {snippet.title}"
    raw_candidates = await _recognition_soundcloud_candidates(snippet, limit=40)
    if raw_candidates:
        raw_candidates = _filter_recognition_remixes(raw_candidates, snippet)
    candidates = _sort_sc_candidates(raw_candidates, snippet) if raw_candidates else []
    last_recognition_alternatives.pop(uid, None)
    recognition_track_keyboard_message.pop(uid, None)

    if not candidates:
        track = TrackInfo(
            title=snippet.title,
            artist=snippet.artist,
            url=f"https://soundcloud.com/search/sounds?q={quote_plus(q)}",
        )
    else:
        alternatives = candidates[:5]
        last_recognition_alternatives[uid] = alternatives
        track = alternatives[0]

    last_found_track[uid] = track
    last_recognized_snippet[uid] = snippet
    caption = format_recognition_caption(snippet)
    sponsor_url = await get_sponsor_link()
    bot_page_url = await resolve_bot_page_url(message.bot)
    try:
        await status_msg.delete()
    except Exception:
        pass
    main_msg = await message.answer(
        caption,
        parse_mode="HTML",
        reply_markup=build_track_keyboard(track, sponsor_url, bot_page_url),
    )
    recognition_track_keyboard_message[uid] = (main_msg.chat.id, main_msg.message_id)
    if len(candidates) > 1:
        await message.answer(
            "🎧 <b>Уточни трек</b> — по фрагменту подходят несколько записей на SoundCloud:",
            parse_mode="HTML",
            reply_markup=build_recognition_alternatives_kb(candidates[:5]),
        )


async def _recognition_from_video_link(message: Message, url: str, platform: str) -> None:
    """TikTok / YouTube / Instagram: скачать аудио → распознать (одно статус-сообщение)."""
    if not message.from_user:
        return
    uid = message.from_user.id
    status_msg = await message.answer("⏳ Обрабатываю...")
    mp3_path: str | None = None
    clip_path: str | None = None
    try:
        mp3_path = await heavy_runner.run(lambda: music_handler.download_audio(url))
        if not mp3_path:
            try:
                await status_msg.edit_text(
                    "❌ Не удалось скачать аудио по ссылке. Проверь ссылку, доступ к ролику и интернет.",
                )
            except Exception:
                await message.answer("❌ Не удалось скачать аудио по ссылке.")
            return
        try:
            clip_path = await extract_audio_for_recognition(mp3_path)
        except RecognitionError as exc:
            try:
                await status_msg.edit_text(f"❌ {exc}")
            except Exception:
                await message.answer(f"❌ {exc}")
            return
        log_user_action(uid, "link_audio_recognize", f"{platform} {url[:120]}")
        await _recognition_dispatch_audd_and_reply(
            message,
            clip_path,
            status_msg,
            uid,
            not_found_hint=(
                "❌ Музыка в ролике не распознана. Попробуй другой фрагмент или ссылку."
            ),
        )
    except RecognitionError as exc:
        logging.warning("Recognition: %s", exc)
        err_text = f"❌ {exc}"
        try:
            await status_msg.edit_text(err_text)
        except Exception:
            await message.answer(err_text)
    except Exception:
        logging.exception("_recognition_from_video_link")
        err_text = "❌ Не удалось обработать ссылку. Попробуй ещё раз или позже."
        try:
            await status_msg.edit_text(err_text)
        except Exception:
            await message.answer(err_text)
    finally:
        cleanup_temp_files(mp3_path, clip_path)


async def _fragment_recognition(message: Message) -> None:
    """Распознавание фрагмента (голос, видео, аудиофайл): отпечаток → трек + поиск на SoundCloud."""
    if not message.from_user:
        await message.answer("Не удалось определить пользователя.")
        return

    resolved = _resolve_fragment_media(message)
    if not resolved:
        return

    media, suffix = resolved
    status_msg: Message | None = None
    raw_path: str | None = None
    clip_path: str | None = None
    uid = message.from_user.id
    try:
        status_msg = await message.answer("⏳ Обрабатываю 8%…")
        raw_path = os.path.join(tempfile.gettempdir(), f"tgdl_{uuid.uuid4().hex}{suffix}")
        async with progress_edits(status_msg, initial=8, step=9, interval=1.35, cap=86):
            await message.bot.download(media, destination=raw_path)
            skip = _recognition_skip_seconds_for_media(message)
            clip_path = await extract_audio_for_recognition(raw_path, skip_seconds=skip)
        await _recognition_dispatch_audd_and_reply(message, clip_path, status_msg, uid)
    except RecognitionError as exc:
        logging.warning("Recognition: %s", exc)
        err_text = f"❌ {exc}"
        if status_msg:
            try:
                await status_msg.edit_text(err_text)
            except Exception:
                await message.answer(err_text)
        else:
            await message.answer(err_text)
    except Exception:
        logging.exception("_fragment_recognition")
        err_text = "❌ Не удалось обработать файл. Попробуйте ещё раз или позже."
        if status_msg:
            try:
                await status_msg.edit_text(err_text)
            except Exception:
                await message.answer(err_text)
        else:
            await message.answer(err_text)
    finally:
        cleanup_temp_files(raw_path, clip_path)


@router.message(F.voice | F.video | F.video_note | F.audio)
async def recognize_music_from_media(message: Message) -> None:
    await _fragment_recognition(message)


@router.message(YandexImportState.waiting_file, F.document)
async def yandex_import_receive_file(message: Message, state: FSMContext) -> None:
    if not message.from_user or not message.document:
        return
    uid = message.from_user.id
    doc = message.document
    if uid in _yandex_import_inflight:
        await message.answer("⏳ Импорт уже выполняется — дождись окончания.")
        return
    fname = (doc.file_name or "").lower()
    if not (fname.endswith(".m3u") or fname.endswith(".txt")):
        await message.answer("Нужен файл с расширением .m3u или .txt.")
        return
    anchor = "file:" + hashlib.sha256(
        ((doc.file_unique_id or "") + (doc.file_name or "")).encode("utf-8", errors="replace"),
    ).hexdigest()[:24]
    if _yandex_recent_duplicate(uid, anchor):
        await message.answer("Этот файл уже импортировали недавно. Подожди или пришли другой.")
        return
    _yandex_import_inflight.add(uid)
    await state.clear()
    status = await message.answer("⏳ Импортирую треки...")
    try:
        buf = BytesIO()
        await message.bot.download(doc, destination=buf)
        raw = buf.getvalue().decode("utf-8", errors="replace")
        pairs = parse_playlist_file_text(raw)
        if not pairs:
            await _finish_import_status(status, _yandex_import_fallback("В файле не найдено строк с треками."))
            return
        added, skipped, not_found = await _apply_track_pairs_to_playlist(uid, pairs)
        _yandex_mark_imported(uid, anchor)
        report = f"✅ Готово! Добавлено: {added} треков"
        if skipped or not_found:
            report += f"\n(уже в плейлисте: {skipped}, не найдено на SoundCloud: {not_found})"
        await _finish_import_status(status, report)
        log_user_action(uid, "yandex_file_import_ok", f"+{added}")
    except Exception:
        logging.exception("yandex file import")
        await _finish_import_status(status, _yandex_import_fallback())
    finally:
        _yandex_import_inflight.discard(uid)


@router.message(F.document)
async def recognize_from_audio_document(message: Message) -> None:
    if not message.document or not message.document.mime_type:
        return
    mt = message.document.mime_type.lower()
    if not (mt.startswith("audio/") or mt.startswith("video/")):
        return
    await _fragment_recognition(message)


@router.callback_query(F.data == "tr:preview")
async def track_preview(callback: CallbackQuery) -> None:
    if not callback.from_user:
        await callback.answer("Ошибка.", show_alert=True)
        return
    if not callback.message:
        await callback.answer("Сообщение недоступно.", show_alert=True)
        return
    uid = callback.from_user.id
    track = last_found_track.get(uid)
    if not track:
        await callback.answer("Сначала выбери или распознай трек.", show_alert=True)
        return

    ck = track_cache_key(track.url)
    inflight_key = (uid, ck or track.url.split("?")[0].rstrip("/"))
    if inflight_key in _preview_inflight:
        await callback.answer("Превью уже готовится…", show_alert=True)
        return
    _preview_inflight.add(inflight_key)
    await callback.answer()

    wait_msg = await callback.message.answer("⏳ Обрабатываю 10%…")
    audio_path: str | None = None
    preview_path: str | None = None
    try:
        async with progress_edits(wait_msg, initial=10, step=10, interval=1.3, cap=87):

            async def _preview_job() -> tuple[str | None, str | None]:
                ap = await music_handler.download_audio(track.url)
                if not ap:
                    return None, None
                pp = await make_mp3_preview_clip(ap)
                return ap, pp

            audio_path, preview_path = await heavy_runner.run(lambda: _preview_job())
        if not audio_path:
            await callback.message.answer(
                "Не удалось скачать трек для превью (проверь yt-dlp, ffmpeg и интернет).",
            )
            return
        if not preview_path:
            await callback.message.answer("Не удалось сделать превью — установи ffmpeg в PATH.")
            return
        has_cover = await _send_album_cover_if_available(callback.message, track)
        prev_cap = (
            ""
            if has_cover
            else f"🎧 <b>Превью</b>\n{_track_caption_html(track.title, track.artist)}"
        )
        prev_file = FSInputFile(
            preview_path,
            filename=_safe_audio_filename(f"{track.title} preview", preview_path),
        )
        await callback.message.answer_audio(
            audio=prev_file,
            title=f"{track.title} (превью)",
            performer=track.artist,
            caption=prev_cap or None,
            parse_mode="HTML" if prev_cap else None,
            reply_markup=None,
        )
        log_user_action(uid, "preview", f"{track.title} — {track.artist}")
    finally:
        _preview_inflight.discard(inflight_key)
        if audio_path:
            try:
                os.remove(audio_path)
            except OSError:
                pass
        if preview_path:
            try:
                os.remove(preview_path)
            except OSError:
                pass
        try:
            await wait_msg.delete()
        except Exception:
            pass


@router.callback_query(F.data == "tr:share")
async def track_share_forward(callback: CallbackQuery) -> None:
    """Дублирует трек отдельным сообщением с текстом для пересылки и бонусом по ссылке."""
    if not callback.from_user:
        await callback.answer("Ошибка.", show_alert=True)
        return
    if not callback.message:
        await callback.answer("Сообщение недоступно.", show_alert=True)
        return
    uid = callback.from_user.id
    track = last_found_track.get(uid)
    if not track:
        await callback.answer("Сначала выбери или распознай трек.", show_alert=True)
        return

    ck = track_cache_key(track.url)
    inflight_key = (uid, ck or track.url.split("?")[0].rstrip("/"))
    if inflight_key in _share_inflight:
        await callback.answer("Уже готовлю этот трек…", show_alert=True)
        return
    _share_inflight.add(inflight_key)
    await callback.answer()

    me = await callback.bot.get_me()
    if not me.username:
        _share_inflight.discard(inflight_key)
        await callback.message.answer("У бота нет username — поделиться ссылкой нельзя. Задай @username в BotFather.")
        return

    start_arg = _make_share_start_arg(uid, config.bot_token)
    caption = _share_forward_caption_html(track, me.username, start_arg)
    if len(caption) > 1024:
        caption = caption[:1020] + "…"
    kb = _share_open_bot_markup(me.username, start_arg)

    cached_file_id: str | None = None
    if ck:
        cached_file_id = await get_cached_audio_file_id(ck)

    try:
        if cached_file_id:
            await callback.message.answer_audio(
                audio=cached_file_id,
                title=(track.title or "Трек")[:64],
                performer=(track.artist or "")[:64],
                caption=caption,
                parse_mode="HTML",
                reply_markup=kb,
            )
            log_user_action(uid, "share_track", f"file_id {track.title[:60]}")
            return

        wait_msg = await callback.message.answer("⏳ Готовлю трек для пересылки…")
        audio_path: str | None = None
        try:
            audio_path = await heavy_runner.run(lambda: music_handler.download_audio(track.url))
        finally:
            try:
                await wait_msg.delete()
            except Exception:
                pass

        if not audio_path:
            await callback.message.answer(
                "Не удалось скачать трек для пересылки. Проверь yt-dlp, ffmpeg и интернет.",
            )
            return

        try:
            audio_file = FSInputFile(audio_path, filename=_safe_audio_filename(track.title, audio_path))
            sent_msg = await callback.message.answer_audio(
                audio=audio_file,
                title=track.title,
                performer=track.artist,
                caption=caption,
                parse_mode="HTML",
                reply_markup=kb,
            )
            if ck and sent_msg.audio and sent_msg.audio.file_id:
                await set_cached_audio_file_id(ck, sent_msg.audio.file_id)
            log_user_action(uid, "share_track", f"download {track.title[:60]}")
        finally:
            try:
                os.remove(audio_path)
            except OSError:
                pass
    finally:
        _share_inflight.discard(inflight_key)


@router.callback_query(F.data.startswith("rec:alt:"))
async def recognition_pick_alternative(callback: CallbackQuery) -> None:
    if not callback.from_user or not callback.data:
        await callback.answer("Ошибка.", show_alert=True)
        return
    if not callback.message:
        await callback.answer("Сообщение недоступно.", show_alert=True)
        return
    parts = callback.data.split(":")
    if len(parts) != 3 or not parts[2].isdigit():
        await callback.answer()
        return
    idx = int(parts[2])
    uid = callback.from_user.id
    alts = last_recognition_alternatives.get(uid)
    if not alts or idx < 0 or idx >= len(alts):
        await callback.answer("Список устарел — пришли фрагмент снова.", show_alert=True)
        return
    picked = alts[idx]
    last_found_track[uid] = picked
    sponsor_url = await get_sponsor_link()
    bot_page_url = await resolve_bot_page_url(callback.bot)
    kb = build_track_keyboard(picked, sponsor_url, bot_page_url)
    target = recognition_track_keyboard_message.get(uid)
    if target:
        try:
            await callback.bot.edit_message_reply_markup(
                chat_id=target[0],
                message_id=target[1],
                reply_markup=kb,
            )
        except Exception:
            logging.warning("edit recognition keyboard failed", exc_info=True)
    snippet = last_recognized_snippet.get(uid)
    if snippet:
        last_recognized_snippet[uid] = RecognizedSnippet(title=picked.title, artist=picked.artist)
    await callback.answer(f"Выбран: {picked.title[:45]}")


@router.callback_query(F.data == "rec:lyrics")
async def recognition_lyrics(callback: CallbackQuery) -> None:
    if not callback.from_user:
        await callback.answer("Ошибка.", show_alert=True)
        return
    if not callback.message:
        await callback.answer("Сообщение недоступно.", show_alert=True)
        return
    snippet = last_recognized_snippet.get(callback.from_user.id)
    if not snippet:
        await callback.answer("Сначала выбери или распознай трек.", show_alert=True)
        return

    await callback.answer()
    wait = await callback.message.answer("⏳ Загружаю текст (LRCLIB / lyrics.ovh / Genius)…")
    try:
        lyrics = await fetch_lyrics_combined(
            snippet.artist,
            snippet.title,
            genius_access_token=config.genius_access_token,
        )
    finally:
        try:
            await wait.delete()
        except Exception:
            pass

    if not lyrics:
        await callback.message.answer(
            "❌ Текст песни не найден. Попробуйте другой трек или уточните исполнителя и название.",
        )
        return

    header = f"📜 <b>{html.escape(snippet.title)}</b>\n<i>{html.escape(snippet.artist)}</i>\n\n"
    first = True
    for part in chunk_text_for_telegram(lyrics):
        body = html.escape(part)
        text = header + f"<pre>{body}</pre>" if first else f"<pre>{body}</pre>"
        first = False
        await callback.message.answer(text, parse_mode="HTML")


@router.callback_query(F.data == "rec:sim")
async def recognition_similar(callback: CallbackQuery) -> None:
    if not callback.from_user:
        await callback.answer("Ошибка.", show_alert=True)
        return
    if not callback.message:
        await callback.answer("Сообщение недоступно.", show_alert=True)
        return
    track = last_found_track.get(callback.from_user.id)
    if not track:
        await callback.answer("Сначала распознай трек.", show_alert=True)
        return

    await callback.answer()
    uid = callback.from_user.id
    q_full = f"{track.title} {track.artist}"
    prog = await callback.message.answer("⏳ Обрабатываю 10%…")
    try:
        async with progress_edits(prog, initial=10, step=11, interval=1.2, cap=86):

            async def _similar_job() -> list[TrackInfo]:
                tr = await music_handler.search_tracks(q_full, limit=SEARCH_FETCH_LIMIT)
                if len(tr) < 5:
                    ex = await music_handler.search_tracks(track.artist, limit=SEARCH_FETCH_LIMIT)
                    tr = _merge_dedupe_tracks(tr, ex, SEARCH_FETCH_LIMIT)
                return tr

            tracks = await heavy_runner.run(lambda: _similar_job())
    finally:
        try:
            await prog.delete()
        except Exception:
            pass
    if not tracks:
        await callback.message.answer("Похожие треки не найдены — попробуйте поиск по тексту.")
        return

    display_q = f"похожее: {track.artist} — {track.title}"
    search_session[uid] = {
        "query": display_q,
        "tracks": tracks,
        "page": 0,
    }
    catalog_tracks.setdefault(uid, {})["search"] = tracks
    await callback.message.answer(
        format_search_results_caption_html(display_q),
        parse_mode="HTML",
        reply_markup=build_search_results_keyboard(search_session[uid]),
    )


@router.message(Command("yandex"))
async def yandex_import_cmd(message: Message, state: FSMContext) -> None:
    if not message.from_user:
        return
    st = await state.get_state()
    if st and str(st).startswith("YandexImportState:"):
        await message.answer("Сначала заверши шаг импорта или отправь /cancel.")
        return
    if message.from_user.id in _yandex_import_inflight:
        await message.answer("⏳ Импорт уже выполняется — дождись окончания.")
        return
    await message.answer(
        "📥 Импорт из Яндекс.Музыки в твой плейлист бота.\nВыбери способ:",
        reply_markup=build_yandex_import_choice_kb(),
    )


@router.message(F.text == "🎯 Рекомендации")
async def recommendations_menu(message: Message, state: FSMContext) -> None:
    st = await state.get_state()
    if st and str(st).startswith("YandexImportState:"):
        await message.answer("Сначала заверши шаг импорта или отправь /cancel.")
        return
    if not message.from_user:
        return
    log_user_action(message.from_user.id, "rec_menu_open", "")
    await message.answer(
        "🎯 <b>Рекомендации</b>\n\n"
        "Подборка обновляется <b>каждый день</b> (UTC) для «Тебе понравится» и «Микс дня». "
        "Учитываются твои недавние треки, плейлист и жанры.\n\n"
        "Выбери раздел:",
        reply_markup=build_recommendations_kb(),
        parse_mode="HTML",
    )


@router.callback_query(F.data == "rec:for_you")
async def rec_for_you_callback(callback: CallbackQuery) -> None:
    if not callback.from_user:
        await callback.answer()
        return
    uid = callback.from_user.id
    await callback.answer()
    log_user_action(uid, "rec_for_you", "")
    wait: Message | None = None
    if callback.message:
        wait = await callback.message.answer("⏳ Подбираю «Тебе понравится»…")
    try:
        tracks = await ensure_for_you(uid, music_handler)
    finally:
        if wait:
            try:
                await wait.delete()
            except Exception:
                pass
    if not tracks:
        if callback.message:
            await callback.message.answer("Пока не удалось собрать подборку — попробуй поиск по названию.")
        return
    catalog_tracks.setdefault(uid, {})["rec_for_you"] = tracks
    if callback.message:
        await callback.message.answer(
            "💜 <b>Тебе понравится</b>\n"
            "<i>По истории, плейлисту и жанрам; список обновляется раз в сутки (UTC).</i>",
            reply_markup=build_catalog_keyboard("recfy", tracks),
            parse_mode="HTML",
        )


@router.callback_query(F.data == "rec:mix")
async def rec_mix_callback(callback: CallbackQuery) -> None:
    if not callback.from_user:
        await callback.answer()
        return
    uid = callback.from_user.id
    await callback.answer()
    log_user_action(uid, "rec_mix_day", "")
    wait: Message | None = None
    if callback.message:
        wait = await callback.message.answer("⏳ Собираю «Микс дня»…")
    try:
        tracks = await ensure_mix_day(uid, music_handler)
    finally:
        if wait:
            try:
                await wait.delete()
            except Exception:
                pass
    if not tracks:
        if callback.message:
            await callback.message.answer("Не удалось собрать микс — попробуй позже.")
        return
    catalog_tracks.setdefault(uid, {})["rec_mix"] = tracks
    if callback.message:
        await callback.message.answer(
            "🎲 <b>Микс дня</b>\n"
            "<i>Комбинация новинок и популярного с учётом твоих последних треков; обновляется раз в сутки (UTC).</i>",
            reply_markup=build_catalog_keyboard("recmx", tracks),
            parse_mode="HTML",
        )


@router.callback_query(F.data == "rec:similar")
async def rec_similar_from_menu(callback: CallbackQuery) -> None:
    if not callback.from_user:
        await callback.answer()
        return
    uid = callback.from_user.id
    seed = last_found_track.get(uid)
    if not seed:
        hist = await get_listen_history(uid, 1)
        if hist:
            t, a, u = hist[0]
            seed = TrackInfo(title=t, artist=a, url=u)
    if not seed:
        await callback.answer("Сначала получи любой трек из бота (поиск или чарты).", show_alert=True)
        return
    await callback.answer()
    log_user_action(uid, "rec_similar_menu", f"{seed.title[:40]}")
    wait: Message | None = None
    if callback.message:
        wait = await callback.message.answer("⏳ Ищу похожие…")
    try:
        tracks = await build_similar(seed, music_handler)
    finally:
        if wait:
            try:
                await wait.delete()
            except Exception:
                pass
    if not tracks:
        if callback.message:
            await callback.message.answer("Похожие не найдены — попробуй поиск.")
        return
    catalog_tracks.setdefault(uid, {})["rec_similar"] = tracks
    esc = html.escape(seed.title)
    esa = html.escape(seed.artist)
    if callback.message:
        await callback.message.answer(
            f"🔗 <b>Похожие треки</b>\n"
            f"<i>От: {esa} — {esc}</i>",
            reply_markup=build_catalog_keyboard("recsm", tracks),
            parse_mode="HTML",
        )


@router.callback_query(F.data == "yimport:link")
async def yandex_import_pick_link(callback: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(YandexImportState.waiting_link)
    if callback.message:
        try:
            await callback.message.edit_text(
                "Пришли ссылку на плейлист Яндекс.Музыки (music.yandex… и раздел /playlists/…).",
            )
        except Exception:
            await callback.message.answer(
                "Пришли ссылку на плейлист Яндекс.Музыки (music.yandex… и раздел /playlists/…).",
            )
    await callback.answer()


@router.callback_query(F.data == "yimport:file")
async def yandex_import_pick_file(callback: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(YandexImportState.waiting_file)
    if callback.message:
        try:
            await callback.message.edit_text(
                "Пришли файл .m3u или .txt: по строке на трек — «Исполнитель — Название» "
                "или строки #EXTINF из экспорта.",
            )
        except Exception:
            await callback.message.answer(
                "Пришли файл .m3u или .txt: по строке на трек — «Исполнитель — Название» "
                "или строки #EXTINF из экспорта.",
            )
    await callback.answer()


@router.message(Command("cancel"), StateFilter(YandexImportState.waiting_link, YandexImportState.waiting_file))
async def yandex_import_cancel(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer("Ок, импорт отменён.")


@router.message(YandexImportState.waiting_link, F.text)
async def yandex_import_receive_link(message: Message, state: FSMContext) -> None:
    if not message.from_user or not message.text:
        return
    if not _looks_yandex_playlist_url(message.text):
        await message.answer("Нужна ссылка на плейлист Яндекс.Музыки. Попробуй ещё раз или /cancel.")
        return
    await _import_yandex_by_url(message, message.text, state)


@router.message(F.text)
async def search_by_text(message: Message) -> None:
    if not message.from_user or not message.text:
        await message.answer("Не удалось обработать запрос.")
        return

    query = message.text.strip()
    if _looks_yandex_playlist_url(query):
        await _import_yandex_by_url(message, query, None)
        return

    first_url = extract_first_http_url(query)
    if first_url:
        plat = detect_video_platform(first_url)
        if plat:
            await _recognition_from_video_link(message, first_url, plat)
            return

    if not query or query in {
        "🔥 Популярное",
        "🆕 Новинки",
        "⭐ Мой плейлист",
        "➕ Добавить в группу",
        "🕐 Недавние",
        "🎯 Рекомендации",
        "⚙️ Управление рекламой",
    }:
        return

    status = await message.answer("⏳ Обрабатываю 8%…")
    log_user_action(message.from_user.id, "search", query[:120])

    tracks: list[TrackInfo] = []
    try:
        async with progress_edits(status, initial=8, step=9, interval=1.25, cap=85):

            async def _search_pipeline() -> list[TrackInfo]:
                refined = await refine_soundcloud_query(
                    query,
                    api_key=config.openai_api_key,
                    base_url=config.openai_base_url,
                    model=config.openai_model,
                )
                search_queries: list[str] = [query]
                if refined and refined.strip().lower() != query.strip().lower():
                    search_queries = [refined.strip(), query]
                raw = await music_handler.search_tracks_merged_cached(search_queries, SEARCH_FETCH_LIMIT)
                ranked = rank_tracks_for_query(raw, query, refined)
                return dedupe_tracks_by_title_artist(ranked)

            tracks = await heavy_runner.run(lambda: _search_pipeline())
    except Exception:
        logging.exception("search_by_text")
        try:
            await status.edit_text("❌ Ошибка при поиске. Попробуйте позже.")
        except Exception:
            try:
                await status.delete()
            except Exception:
                pass
            await message.answer("❌ Ошибка при поиске. Попробуйте позже.")
        return
    if not tracks:
        try:
            await status.edit_text("Ничего не нашел. Попробуй другой запрос.")
        except Exception:
            await status.delete()
            await message.answer("Ничего не нашел. Попробуй другой запрос.")
        return

    uid = message.from_user.id
    catalog_tracks.setdefault(uid, {})["search"] = tracks
    search_session[uid] = {"query": query, "tracks": tracks, "page": 0}

    caption_html = format_search_results_caption_html(query)
    kb = build_search_results_keyboard(search_session[uid])
    try:
        await status.edit_text(caption_html, reply_markup=kb, parse_mode="HTML")
    except Exception:
        await status.delete()
        await message.answer(caption_html, reply_markup=kb, parse_mode="HTML")


@router.callback_query(F.data == "noop")
async def search_noop(callback: CallbackQuery) -> None:
    await callback.answer()


@router.callback_query(F.data.startswith("sg:"))
async def search_flip_page(callback: CallbackQuery) -> None:
    if not callback.from_user or not callback.data:
        await callback.answer()
        return
    parts = callback.data.split(":")
    if len(parts) != 2 or not parts[1].isdigit():
        await callback.answer()
        return
    page = int(parts[1])
    sess = search_session.get(callback.from_user.id)
    if not sess or not sess.get("tracks"):
        await callback.answer("Список устарел. Введи запрос снова.", show_alert=True)
        return
    tracks = sess["tracks"]
    total_pages = max(1, (len(tracks) + SEARCH_PAGE_SIZE - 1) // SEARCH_PAGE_SIZE)
    if page < 0 or page >= total_pages:
        await callback.answer()
        return
    sess["page"] = page
    q = sess.get("query", "")
    cap = format_search_results_caption_html(q)
    try:
        await callback.message.edit_text(
            cap,
            reply_markup=build_search_results_keyboard(sess),
            parse_mode="HTML",
        )
    except Exception:
        await callback.message.edit_reply_markup(reply_markup=build_search_results_keyboard(sess))
    await callback.answer()


@router.callback_query(F.data.startswith("sp:"))
async def pick_search_track(callback: CallbackQuery) -> None:
    if not callback.from_user or not callback.data:
        await callback.answer("Ошибка.", show_alert=True)
        return
    parts = callback.data.split(":")
    if len(parts) != 2 or not parts[1].isdigit():
        await callback.answer()
        return
    idx = int(parts[1])
    sess = search_session.get(callback.from_user.id)
    tracks = sess.get("tracks") if sess else None
    if not tracks:
        tracks = catalog_tracks.get(callback.from_user.id, {}).get("search")
    if not tracks or idx < 0 or idx >= len(tracks):
        await callback.answer("Список устарел. Введи запрос снова.", show_alert=True)
        return
    track = tracks[idx]
    sponsor_url = await get_sponsor_link()
    await callback.answer()
    result = await send_track_audio(callback.message, callback.from_user.id, track, sponsor_url)
    if result == "duplicate" and callback.message:
        await callback.message.answer("Этот трек уже отправляется — подождите секунду.")


@router.callback_query(F.data == "add_playlist")
async def add_to_playlist(callback: CallbackQuery) -> None:
    if not callback.from_user:
        await callback.answer("Не удалось определить пользователя.", show_alert=True)
        return

    track = last_found_track.get(callback.from_user.id)
    if not track:
        await callback.answer("Сначала найди трек через поиск.", show_alert=True)
        return

    track_name = f"{track.title} — {track.artist}"
    added = await add_track_to_playlist(callback.from_user.id, track_name, track.url)
    if not added:
        await callback.answer("Этот трек уже есть в плейлисте.")
        return
    log_user_action(callback.from_user.id, "add_playlist", track_name[:100])
    await callback.answer("Трек добавлен в плейлист.")


async def _preload_popular_and_new() -> None:
    """Прогрев кэша чартов в фоне — первые открытия «Популярное» / «Новинки» быстрее."""
    try:
        await asyncio.gather(music_handler.get_popular(), music_handler.get_new_releases())
    except Exception:
        logging.exception("preload charts")


async def main() -> None:
    logging.basicConfig(level=logging.INFO)
    action_logger.setLevel(logging.INFO)
    _fh = logging.FileHandler(ACTION_LOG_PATH, encoding="utf-8")
    _fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    action_logger.addHandler(_fh)
    action_logger.propagate = False
    download_logger.setLevel(logging.INFO)
    _dlh = logging.FileHandler(DOWNLOAD_LOG_PATH, encoding="utf-8")
    _dlh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    download_logger.addHandler(_dlh)
    download_logger.propagate = False
    error_logger.setLevel(logging.WARNING)
    _elh = logging.FileHandler(ERROR_LOG_PATH, encoding="utf-8")
    _elh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
    error_logger.addHandler(_elh)
    error_logger.propagate = False
    root_logger = logging.getLogger()
    root_logger.addHandler(_elh)
    logging.info(
        "Бот запущен: сборка с распознаванием фрагментов (голос/видео/аудио). "
        "После правок кода обязательно перезапусти процесс (Ctrl+C и снова python bot.py). "
        "Действия пользователей пишутся в %s",
        ACTION_LOG_PATH,
    )
    await init_db()

    heavy_runner.start()
    asyncio.create_task(_preload_popular_and_new())

    bot = Bot(token=config.bot_token)
    dp = Dispatcher(storage=MemoryStorage())
    activity = UserActivityMiddleware()
    dp.message.middleware(activity)
    dp.callback_query.middleware(activity)
    flood = FloodControlMiddleware(max_events=22, window_sec=30.0, admin_ids=config.admin_ids)
    dp.message.middleware(flood)
    dp.callback_query.middleware(flood)
    dp.include_router(router)

    await bot.delete_webhook(drop_pending_updates=True)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
