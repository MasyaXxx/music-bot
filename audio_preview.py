"""Обрезка фрагмента трека для превью (ffmpeg)."""

from __future__ import annotations

import asyncio
import os
import shutil
import tempfile
import uuid


PREVIEW_SECONDS_DEFAULT = 25
PREVIEW_SECONDS_MIN = 10
PREVIEW_SECONDS_MAX = 30


def _clamp_seconds(sec: int) -> int:
    return max(PREVIEW_SECONDS_MIN, min(PREVIEW_SECONDS_MAX, sec))


async def _run_ffmpeg_preview(args: list[str]) -> None:
    proc = await asyncio.create_subprocess_exec(
        *args,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
    )
    _, stderr = await proc.communicate()
    if proc.returncode != 0:
        err = stderr.decode(errors="replace")[-600:] if stderr else ""
        raise RuntimeError(f"ffmpeg {proc.returncode}: {err}")


async def make_mp3_preview_clip(source_path: str, seconds: int = PREVIEW_SECONDS_DEFAULT) -> str | None:
    """
    Берёт начало аудиофайла (10–30 с), сохраняет во временный .mp3.
    Возвращает путь к файлу или None при ошибке.
    """
    if shutil.which("ffmpeg") is None:
        return None
    if not os.path.isfile(source_path):
        return None

    sec = _clamp_seconds(seconds)
    out_dir = tempfile.gettempdir()
    out_mp3 = os.path.join(out_dir, f"preview_{uuid.uuid4().hex}.mp3")

    cmd_mp3 = [
        "ffmpeg",
        "-y",
        "-i",
        source_path,
        "-t",
        str(sec),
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
    try:
        await _run_ffmpeg_preview(cmd_mp3)
    except RuntimeError:
        try:
            os.remove(out_mp3)
        except OSError:
            pass
        out_m4a = os.path.join(out_dir, f"preview_{uuid.uuid4().hex}.m4a")
        cmd_aac = [
            "ffmpeg",
            "-y",
            "-i",
            source_path,
            "-t",
            str(sec),
            "-vn",
            "-acodec",
            "aac",
            "-b:a",
            "192k",
            out_m4a,
        ]
        try:
            await _run_ffmpeg_preview(cmd_aac)
            return out_m4a
        except RuntimeError:
            try:
                os.remove(out_m4a)
            except OSError:
                pass
            return None

    if os.path.isfile(out_mp3) and os.path.getsize(out_mp3) > 0:
        return out_mp3
    try:
        os.remove(out_mp3)
    except OSError:
        pass
    return None
