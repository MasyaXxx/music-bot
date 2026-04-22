"""Извлечение и классификация ссылок на видео для распознавания музыки."""

from __future__ import annotations

import re
from typing import Literal

_URL_RE = re.compile(r"https?://[^\s<>\[\]()\"']+", re.IGNORECASE)


def extract_first_http_url(text: str) -> str | None:
    """Первая http(s) ссылка в сообщении (без хвостовых знаков препинания)."""
    m = _URL_RE.search((text or "").strip())
    if not m:
        return None
    url = m.group(0)
    while url and url[-1] in ".,);:]'\"»":
        url = url[:-1]
    return url or None


def detect_video_platform(url: str) -> Literal["tiktok", "youtube", "instagram"] | None:
    """
    Платформа для обработки через yt-dlp + AudD.
    Не пересекается с импортом Яндекс.Музыки.
    """
    u = url.lower()
    if "music.yandex." in u or "yandex.ru/music" in u:
        return None
    if "tiktok.com" in u or "vm.tiktok.com" in u:
        return "tiktok"
    if "youtube.com" in u or "youtu.be" in u or "music.youtube.com" in u:
        return "youtube"
    if "instagram.com" in u or "instagr.am" in u:
        return "instagram"
    return None
