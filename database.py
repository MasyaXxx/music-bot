from __future__ import annotations

import hashlib
import json
import time
from typing import Any

import aiosqlite


DB_PATH = "bot.db"


def _utc_day(ts: int | None = None) -> str:
    if ts is None:
        ts = int(time.time())
    return time.strftime("%Y-%m-%d", time.gmtime(ts))


def utc_day_string() -> str:
    """Текущий UTC-день (как в лимитах скачиваний)."""
    return _utc_day()


async def init_db() -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS user_playlist (
                user_id INTEGER NOT NULL,
                track_name TEXT NOT NULL,
                track_url TEXT NOT NULL,
                UNIQUE(user_id, track_url)
            )
            """
        )
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS admin_settings (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                sponsor_url TEXT NOT NULL
            )
            """
        )
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS audio_cache (
                video_id TEXT PRIMARY KEY,
                file_id TEXT NOT NULL
            )
            """
        )
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS user_listen_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                track_url TEXT NOT NULL,
                track_title TEXT NOT NULL,
                track_artist TEXT NOT NULL
            )
            """
        )
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_listen_user_id ON user_listen_history (user_id, id)"
        )
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS stats_users (
                user_id INTEGER PRIMARY KEY,
                first_seen INTEGER NOT NULL,
                last_seen INTEGER NOT NULL
            )
            """
        )
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS stats_daily (
                day TEXT PRIMARY KEY,
                new_users INTEGER NOT NULL DEFAULT 0,
                downloads INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS stats_track_downloads (
                track_hash TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                artist TEXT NOT NULL,
                url TEXT NOT NULL,
                download_count INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_stats_users_last ON stats_users (last_seen)"
        )
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS monetization_settings (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                limits_enabled INTEGER NOT NULL DEFAULT 0,
                daily_download_limit INTEGER NOT NULL DEFAULT 5,
                revenue_total INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        await db.execute(
            """
            INSERT OR IGNORE INTO monetization_settings (id, limits_enabled, daily_download_limit, revenue_total)
            VALUES (1, 0, 5, 0)
            """
        )
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS premium_users (
                user_id INTEGER PRIMARY KEY,
                created_at INTEGER NOT NULL
            )
            """
        )
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS user_downloads_by_day (
                user_id INTEGER NOT NULL,
                day TEXT NOT NULL,
                count INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (user_id, day)
            )
            """
        )
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_user_dl_day ON user_downloads_by_day (day)"
        )
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS user_bonus_downloads (
                user_id INTEGER NOT NULL,
                day TEXT NOT NULL,
                bonus INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (user_id, day)
            )
            """
        )
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS share_link_claims (
                sharer_id INTEGER NOT NULL,
                claimer_id INTEGER NOT NULL,
                day TEXT NOT NULL,
                PRIMARY KEY (sharer_id, claimer_id, day)
            )
            """
        )
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS ops_settings (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                downloads_enabled INTEGER NOT NULL DEFAULT 1
            )
            """
        )
        await db.execute(
            """
            INSERT OR IGNORE INTO ops_settings (id, downloads_enabled)
            VALUES (1, 1)
            """
        )
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS user_rec_cache (
                user_id INTEGER NOT NULL,
                day TEXT NOT NULL,
                kind TEXT NOT NULL,
                payload TEXT NOT NULL,
                updated_at INTEGER NOT NULL,
                PRIMARY KEY (user_id, day, kind)
            )
            """
        )
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_user_rec_day ON user_rec_cache (day)"
        )
        await db.commit()


async def touch_user_activity(user_id: int) -> None:
    """Первый контакт — first_seen + учёт «новый за день»; иначе только last_seen."""
    now = int(time.time())
    day = _utc_day(now)
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT 1 FROM stats_users WHERE user_id = ?", (user_id,)) as c:
            exists = await c.fetchone()
        if not exists:
            await db.execute(
                """
                INSERT INTO stats_users (user_id, first_seen, last_seen)
                VALUES (?, ?, ?)
                """,
                (user_id, now, now),
            )
            await db.execute(
                """
                INSERT INTO stats_daily (day, new_users, downloads)
                VALUES (?, 1, 0)
                ON CONFLICT(day) DO UPDATE SET new_users = stats_daily.new_users + 1
                """,
                (day,),
            )
        else:
            await db.execute(
                "UPDATE stats_users SET last_seen = ? WHERE user_id = ?",
                (now, user_id),
            )
        await db.commit()


async def record_track_download(title: str, artist: str, url: str) -> None:
    """Учёт полной отправки трека пользователю."""
    now = int(time.time())
    day = _utc_day(now)
    u = (url or "").strip().split("?")[0].rstrip("/")
    track_hash = hashlib.sha256(u.encode("utf-8")).hexdigest()
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            INSERT INTO stats_track_downloads (track_hash, title, artist, url, download_count)
            VALUES (?, ?, ?, ?, 1)
            ON CONFLICT(track_hash) DO UPDATE SET
                download_count = stats_track_downloads.download_count + 1,
                title = excluded.title,
                artist = excluded.artist,
                url = excluded.url
            """,
            (track_hash, title[:500], artist[:500], u[:2000]),
        )
        await db.execute(
            """
            INSERT INTO stats_daily (day, new_users, downloads)
            VALUES (?, 0, 1)
            ON CONFLICT(day) DO UPDATE SET downloads = stats_daily.downloads + 1
            """,
            (day,),
        )
        await db.commit()


async def get_stats_dashboard() -> dict[str, Any]:
    """
    Сводка для админки: пользователи, новые за сегодня, DAU 24ч, скачивания,
    топ треков, ряд по дням (для графика).
    Время — UTC (как в SQLite date('now')).
    """
    cutoff = int(time.time()) - 86400
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT COUNT(*) FROM stats_users") as c:
            total_users = int((await c.fetchone())[0] or 0)
        async with db.execute(
            """
            SELECT COUNT(*) FROM stats_users
            WHERE date(first_seen, 'unixepoch') = date('now')
            """
        ) as c:
            new_today = int((await c.fetchone())[0] or 0)
        async with db.execute(
            "SELECT COUNT(*) FROM stats_users WHERE last_seen >= ?",
            (cutoff,),
        ) as c:
            dau = int((await c.fetchone())[0] or 0)
        async with db.execute("SELECT COALESCE(SUM(downloads), 0) FROM stats_daily") as c:
            total_downloads = int((await c.fetchone())[0] or 0)
        async with db.execute(
            """
            SELECT title, artist, download_count
            FROM stats_track_downloads
            ORDER BY download_count DESC
            LIMIT 8
            """
        ) as c:
            top_rows = await c.fetchall()
        async with db.execute(
            """
            SELECT day, new_users, downloads
            FROM stats_daily
            ORDER BY day DESC
            LIMIT 14
            """
        ) as c:
            daily_raw = await c.fetchall()
        daily = list(reversed(daily_raw))

    top_tracks = [(str(r[0]), str(r[1]), int(r[2])) for r in top_rows]
    daily_rows = [(str(r[0]), int(r[1]), int(r[2])) for r in daily]
    return {
        "total_users": total_users,
        "new_today": new_today,
        "dau_24h": dau,
        "total_downloads": total_downloads,
        "top_tracks": top_tracks,
        "daily_rows": daily_rows,
    }


async def set_sponsor_link(url: str) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            INSERT INTO admin_settings (id, sponsor_url)
            VALUES (1, ?)
            ON CONFLICT(id) DO UPDATE SET sponsor_url = excluded.sponsor_url
            """,
            (url,),
        )
        await db.commit()


async def get_sponsor_link() -> str | None:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT sponsor_url FROM admin_settings WHERE id = 1") as cursor:
            row = await cursor.fetchone()
            if not row:
                return None
            return row[0]


async def delete_sponsor_link() -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("DELETE FROM admin_settings WHERE id = 1")
        await db.commit()


async def add_track_to_playlist(user_id: int, track_name: str, track_url: str) -> bool:
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute(
            """
            INSERT OR IGNORE INTO user_playlist (user_id, track_name, track_url)
            VALUES (?, ?, ?)
            """,
            (user_id, track_name, track_url),
        )
        await db.commit()
        return cursor.rowcount > 0


async def get_cached_audio_file_id(video_id: str) -> str | None:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT file_id FROM audio_cache WHERE video_id = ?",
            (video_id,),
        ) as cursor:
            row = await cursor.fetchone()
            return row[0] if row else None


async def set_cached_audio_file_id(video_id: str, file_id: str) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            INSERT INTO audio_cache (video_id, file_id)
            VALUES (?, ?)
            ON CONFLICT(video_id) DO UPDATE SET file_id = excluded.file_id
            """,
            (video_id, file_id),
        )
        await db.commit()


async def add_listen_history(user_id: int, track_title: str, track_artist: str, track_url: str) -> None:
    """Добавляет прослушивание; храним не более 10 последних на пользователя."""
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            INSERT INTO user_listen_history (user_id, track_url, track_title, track_artist)
            VALUES (?, ?, ?, ?)
            """,
            (user_id, track_url, track_title, track_artist),
        )
        await db.commit()
        async with db.execute(
            """
            SELECT id FROM user_listen_history
            WHERE user_id = ?
            ORDER BY id DESC
            LIMIT -1 OFFSET 10
            """,
            (user_id,),
        ) as cur:
            to_drop = await cur.fetchall()
        for (hist_id,) in to_drop:
            await db.execute("DELETE FROM user_listen_history WHERE id = ?", (hist_id,))
        await db.commit()


async def get_listen_history(user_id: int, limit: int = 10) -> list[tuple[str, str, str]]:
    """Последние треки: (title, artist, url), новые первыми."""
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            """
            SELECT track_title, track_artist, track_url
            FROM user_listen_history
            WHERE user_id = ?
            ORDER BY id DESC
            LIMIT ?
            """,
            (user_id, limit),
        ) as cursor:
            rows = await cursor.fetchall()
            return [(row[0], row[1], row[2]) for row in rows]


async def get_admin_stats() -> dict[str, int]:
    """Сводка для админ-панели (числа — не меньше нуля)."""
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT COUNT(DISTINCT user_id) FROM user_playlist") as c:
            users_playlist = int((await c.fetchone())[0] or 0)
        async with db.execute("SELECT COUNT(DISTINCT user_id) FROM user_listen_history") as c:
            users_listen = int((await c.fetchone())[0] or 0)
        async with db.execute("SELECT COUNT(*) FROM user_playlist") as c:
            rows_playlist = int((await c.fetchone())[0] or 0)
        async with db.execute("SELECT COUNT(*) FROM user_listen_history") as c:
            rows_listen = int((await c.fetchone())[0] or 0)
        async with db.execute("SELECT COUNT(*) FROM audio_cache") as c:
            rows_cache = int((await c.fetchone())[0] or 0)
        async with db.execute("SELECT COUNT(*) FROM admin_settings WHERE id = 1") as c:
            sponsor_rows = int((await c.fetchone())[0] or 0)
        async with db.execute(
            """
            SELECT COUNT(*) FROM (
                SELECT user_id FROM user_playlist
                UNION
                SELECT user_id FROM user_listen_history
            ) AS u
            """
        ) as c:
            users_union = int((await c.fetchone())[0] or 0)
    return {
        "users_playlist": users_playlist,
        "users_listen": users_listen,
        "users_union": users_union,
        "rows_playlist": rows_playlist,
        "rows_listen": rows_listen,
        "rows_cache": rows_cache,
        "sponsor_configured": 1 if sponsor_rows > 0 else 0,
    }


async def get_distinct_recipient_user_ids() -> list[int]:
    """Пользователи для рассылки: когда-либо взаимодействовали с плейлистом или историей."""
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            """
            SELECT DISTINCT user_id FROM (
                SELECT user_id FROM user_playlist
                UNION
                SELECT user_id FROM user_listen_history
            ) AS u
            ORDER BY user_id
            """
        ) as cur:
            rows = await cur.fetchall()
            return [int(r[0]) for r in rows]


async def get_user_playlist(user_id: int) -> list[tuple[str, str]]:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            """
            SELECT track_name, track_url
            FROM user_playlist
            WHERE user_id = ?
            ORDER BY rowid DESC
            """,
            (user_id,),
        ) as cursor:
            rows = await cursor.fetchall()
            return [(row[0], row[1]) for row in rows]


async def get_ops_settings() -> dict[str, Any]:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT downloads_enabled FROM ops_settings WHERE id = 1"
        ) as c:
            row = await c.fetchone()
    return {"downloads_enabled": bool(int(row[0]))} if row else {"downloads_enabled": True}


async def set_downloads_enabled(enabled: bool) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE ops_settings SET downloads_enabled = ? WHERE id = 1",
            (1 if enabled else 0,),
        )
        await db.commit()


async def clear_audio_cache() -> int:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT COUNT(*) FROM audio_cache") as c:
            before = int((await c.fetchone())[0] or 0)
        await db.execute("DELETE FROM audio_cache")
        await db.commit()
    return before


async def get_monetization_settings() -> dict[str, Any]:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            """
            SELECT limits_enabled, daily_download_limit, revenue_total
            FROM monetization_settings WHERE id = 1
            """
        ) as c:
            row = await c.fetchone()
    if not row:
        return {"limits_enabled": False, "daily_download_limit": 5, "revenue_total": 0}
    return {
        "limits_enabled": bool(int(row[0])),
        "daily_download_limit": max(1, int(row[1])),
        "revenue_total": int(row[2] or 0),
    }


async def set_limits_enabled(enabled: bool) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE monetization_settings SET limits_enabled = ? WHERE id = 1",
            (1 if enabled else 0,),
        )
        await db.commit()


async def set_daily_download_limit(n: int) -> None:
    n = max(1, min(n, 10_000))
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE monetization_settings SET daily_download_limit = ? WHERE id = 1",
            (n,),
        )
        await db.commit()


async def add_revenue_total(delta: int) -> int:
    """Добавляет к накопленному доходу (например, ₽). Возвращает новый итог (не ниже 0)."""
    delta = int(delta)
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT revenue_total FROM monetization_settings WHERE id = 1") as c:
            row = await c.fetchone()
        cur = int(row[0] or 0) if row else 0
        new_val = max(0, cur + delta)
        await db.execute(
            "UPDATE monetization_settings SET revenue_total = ? WHERE id = 1",
            (new_val,),
        )
        await db.commit()
    return new_val


async def is_user_premium(user_id: int) -> bool:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT 1 FROM premium_users WHERE user_id = ?",
            (user_id,),
        ) as c:
            return (await c.fetchone()) is not None


async def count_premium_users() -> int:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT COUNT(*) FROM premium_users") as c:
            return int((await c.fetchone())[0] or 0)


async def grant_premium_user(user_id: int) -> None:
    now = int(time.time())
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            INSERT INTO premium_users (user_id, created_at)
            VALUES (?, ?)
            ON CONFLICT(user_id) DO UPDATE SET created_at = excluded.created_at
            """,
            (user_id, now),
        )
        await db.commit()


async def revoke_premium_user(user_id: int) -> bool:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("DELETE FROM premium_users WHERE user_id = ?", (user_id,))
        await db.commit()
        return cur.rowcount > 0


async def get_user_downloads_today(user_id: int) -> int:
    day = _utc_day()
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT count FROM user_downloads_by_day WHERE user_id = ? AND day = ?",
            (user_id, day),
        ) as c:
            row = await c.fetchone()
    return int(row[0]) if row else 0


async def increment_user_daily_download(user_id: int) -> None:
    day = _utc_day()
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            INSERT INTO user_downloads_by_day (user_id, day, count)
            VALUES (?, ?, 1)
            ON CONFLICT(user_id, day) DO UPDATE SET
                count = user_downloads_by_day.count + 1
            """,
            (user_id, day),
        )
        await db.commit()


async def get_user_bonus_downloads_today(user_id: int) -> int:
    """Дополнительные «слоты» скачиваний за день (например, за приглашения по ссылке из «Поделиться»)."""
    day = _utc_day()
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT bonus FROM user_bonus_downloads WHERE user_id = ? AND day = ?",
            (user_id, day),
        ) as c:
            row = await c.fetchone()
    return int(row[0]) if row else 0


async def claim_share_referral_bonus(sharer_id: int, claimer_id: int) -> tuple[bool, str]:
    """
    +2 к дневному лимиту шареру за каждого нового друга, открывшего бота по ссылке (раз в сутки на пару).
    Возвращает (успех, причина: ok|self|duplicate).
    """
    if sharer_id == claimer_id:
        return False, "self"
    day = _utc_day()
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "INSERT OR IGNORE INTO share_link_claims (sharer_id, claimer_id, day) VALUES (?, ?, ?)",
            (sharer_id, claimer_id, day),
        )
        if cur.rowcount == 0:
            await db.commit()
            return False, "duplicate"
        await db.execute(
            """
            INSERT INTO user_bonus_downloads (user_id, day, bonus)
            VALUES (?, ?, 2)
            ON CONFLICT(user_id, day) DO UPDATE SET
                bonus = user_bonus_downloads.bonus + 2
            """,
            (sharer_id, day),
        )
        await db.commit()
    return True, "ok"


async def check_download_allowed(user_id: int) -> tuple[bool, str | None]:
    """
    Лимит только на полные отправки трека (не премиум).
    Возвращает (разрешено, текст при отказе).
    """
    s = await get_monetization_settings()
    if not s["limits_enabled"]:
        return True, None
    if await is_user_premium(user_id):
        return True, None
    limit = s["daily_download_limit"]
    n = await get_user_downloads_today(user_id)
    extra = await get_user_bonus_downloads_today(user_id)
    if n >= limit + extra:
        return (
            False,
            f"⏳ Достигнут дневной лимит скачиваний ({limit} базовых + {extra} бонусных в сутки, UTC). "
            f"Премиум снимает лимит — напиши администратору или вернись завтра.",
        )
    return True, None


REC_KIND_FOR_YOU = "for_you"
REC_KIND_MIX = "mix_day"


async def get_rec_cache_payload(user_id: int, day: str, kind: str) -> str | None:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            """
            SELECT payload FROM user_rec_cache
            WHERE user_id = ? AND day = ? AND kind = ?
            """,
            (user_id, day, kind),
        ) as c:
            row = await c.fetchone()
    return str(row[0]) if row else None


async def set_rec_cache_payload(user_id: int, day: str, kind: str, payload: str) -> None:
    now = int(time.time())
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            INSERT INTO user_rec_cache (user_id, day, kind, payload, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(user_id, day, kind) DO UPDATE SET
                payload = excluded.payload,
                updated_at = excluded.updated_at
            """,
            (user_id, day, kind, payload, now),
        )
        await db.commit()


def tracks_payload_dump(rows: list[dict[str, str]]) -> str:
    return json.dumps(rows, ensure_ascii=False, separators=(",", ":"))


def tracks_payload_load(raw: str) -> list[dict[str, str]]:
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return []
    if not isinstance(data, list):
        return []
    out: list[dict[str, str]] = []
    for item in data:
        if isinstance(item, dict) and item.get("url"):
            out.append(
                {
                    "title": str(item.get("title") or ""),
                    "artist": str(item.get("artist") or ""),
                    "url": str(item.get("url") or ""),
                }
            )
    return out
