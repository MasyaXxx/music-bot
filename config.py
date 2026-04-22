import os
from dataclasses import dataclass

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass


def _parse_id_list(raw: str) -> frozenset[int]:
    ids: list[int] = []
    for part in raw.replace(";", ",").split(","):
        part = part.strip()
        if not part:
            continue
        try:
            ids.append(int(part))
        except ValueError:
            continue
    return frozenset(ids)


@dataclass(frozen=True)
class Config:
    bot_token: str
    admin_ids: frozenset[int]
    admin_id: int
    # Распознавание музыки (AudD, как у Shazam): https://dashboard.audd.io/
    # Удобнее задать через переменную окружения AUDD_API_TOKEN.
    audd_api_token: str
    # Опционально: уточнение поисковых запросов через Chat API (OpenAI, OpenRouter и т.п.)
    openai_api_key: str | None
    openai_base_url: str
    openai_model: str
    # Опционально: тексты через Genius API + страницу трека (https://genius.com/api-clients)
    genius_access_token: str | None
    # Опционально: внешняя команда для рестарта сервиса, например:
    # RESTART_SERVICES_CMD="sudo systemctl restart music-bot.service"
    restart_services_cmd: str | None


def load_config() -> Config:
    bot_token = os.environ.get("BOT_TOKEN", "").strip()
    if not bot_token:
        # fallback для локальной разработки без .env
        bot_token = "8597770782:AAHfw7do16wKkUDX-tJq3MYvptO0RXUD_MQ"

    admin_raw = os.environ.get("ADMIN_IDS", "").strip()
    if not admin_raw:
        admin_raw = os.environ.get("ADMIN_ID", "").strip()
    if admin_raw:
        admin_ids = _parse_id_list(admin_raw)
    else:
        admin_ids = frozenset({1050132490})
    if not admin_ids:
        admin_ids = frozenset({1050132490})
    admin_id = min(admin_ids)

    audd_api_token = os.environ.get("AUDD_API_TOKEN", "").strip()
    if not audd_api_token:
        # Демо-токен из документации AudD; для продакшена возьмите свой ключ.
        audd_api_token = "test"

    openai_api_key = os.environ.get("OPENAI_API_KEY", "").strip() or None
    openai_base_url = os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1").strip().rstrip("/")
    openai_model = os.environ.get("OPENAI_MODEL", "gpt-4o-mini").strip() or "gpt-4o-mini"

    genius_access_token = os.environ.get("GENIUS_ACCESS_TOKEN", "").strip() or None
    restart_services_cmd = os.environ.get("RESTART_SERVICES_CMD", "").strip() or None

    return Config(
        bot_token=bot_token,
        admin_ids=admin_ids,
        admin_id=admin_id,
        audd_api_token=audd_api_token,
        openai_api_key=openai_api_key,
        openai_base_url=openai_base_url,
        openai_model=openai_model,
        genius_access_token=genius_access_token,
        restart_services_cmd=restart_services_cmd,
    )