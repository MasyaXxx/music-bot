# Деплой бота на VPS (Ubuntu 22.04)

Цель: бот крутится **24/7**, перезапускается при падении и после перезагрузки сервера, без ручного `python bot.py` в screen.

## Что будет установлено

- **Python 3** (из репозитория Ubuntu 22.04), **venv**, **pip**
- **ffmpeg** (нужен боту для аудио / yt-dlp)
- Зависимости из **`requirements.txt`** в каталог **`.venv`** внутри проекта
- Юнит **systemd** с **`Restart=always`**

## 1. Подготовка сервера

```bash
sudo apt update && sudo apt upgrade -y
```

Создай каталог и склонируй репозиторий (подставь свой URL):

```bash
sudo mkdir -p /opt/music-bot
sudo chown "$USER:$USER" /opt/music-bot
cd /opt/music-bot
git clone <URL_РЕПОЗИТОРИЯ> .
```

Либо склонируй в домашний каталог и работай оттуда — пути в systemd подставятся автоматически из текущего расположения `deploy.sh`.

## 2. Переменные окружения

```bash
cp .env.example .env
nano .env   # или vim
```

Обязательно задай как минимум:

| Переменная | Описание |
|------------|----------|
| `BOT_TOKEN` | Токен от [@BotFather](https://t.me/BotFather) |
| `ADMIN_IDS` или `ADMIN_ID` | Числовые id админов через запятую |
| `AUDD_API_TOKEN` | Для распознавания музыки: [dashboard.audd.io](https://dashboard.audd.io/) |

Опционально: `OPENAI_API_KEY`, `GENIUS_ACCESS_TOKEN`, `RESTART_SERVICES_CMD` и др. (см. `config.py` / `.env.example`).

Файл **`.env` не коммить** в git.

## 3. Запуск скрипта деплоя

Скрипт должен лежать в **корне репозитория** (рядом с `bot.py` и `requirements.txt`):

```bash
chmod +x deploy.sh
sudo ./deploy.sh
```

Скрипт:

1. Ставит пакеты через **apt**
2. Создаёт пользователя **`musicbot`** (если его ещё нет)
3. Создаёт **`.venv`** и ставит зависимости из `requirements.txt`
4. Копирует **`.env` из `.env.example`**, если `.env` нет (один раз)
5. Пишет **`/etc/systemd/system/music-bot.service`** из шаблона `deploy/music-bot.service.in`
6. Выставляет владельца каталога на **`musicbot`**
7. Выполняет **`systemctl enable --now music-bot`**

### Другие имена сервиса / пользователя

```bash
sudo SERVICE_NAME=my-bot SERVICE_USER=mybotuser ./deploy.sh
```

Шаблон unit-файла: `deploy/music-bot.service.in` (подстановка `@@APP_DIR@@` и `@@SERVICE_USER@@`).

## 4. Полезные команды systemd

```bash
# статус
sudo systemctl status music-bot

# логи в реальном времени
sudo journalctl -u music-bot -f

# перезапуск после правок кода / .env
sudo systemctl restart music-bot

# остановка
sudo systemctl stop music-bot
```

После изменения **`.env`** или кода:

```bash
sudo systemctl restart music-bot
```

Если менялся только **unit-файл** в `/etc/systemd/system/`:

```bash
sudo systemctl daemon-reload
sudo systemctl restart music-bot
```

## 5. Обновление бота (новый код)

После деплоя каталог принадлежит пользователю **`musicbot`**, поэтому `git pull` из-под обычного пользователя может не иметь прав. Варианты:

```bash
cd /opt/music-bot
sudo git pull
sudo ./deploy.sh
```

Или временно вернуть владельца себе, подтянуть код и снова задеплоить:

```bash
cd /opt/music-bot
sudo chown -R "$USER:$USER" .
git pull
sudo ./deploy.sh
```

Только перезапуск (код не менялся):

```bash
sudo systemctl restart music-bot
```

## 6. Авто-перезапуск

В юните уже задано:

- **`Restart=always`** — процесс поднимется снова после падения
- **`RestartSec=10`** — пауза перед повторным стартом
- **`StartLimitBurst=5`** за 5 минут — защита от бесконечного цикла при ошибке в коде (посмотри `journalctl`)

## 7. Частые проблемы

| Симптом | Что проверить |
|---------|----------------|
| `Active: failed` | `journalctl -u music-bot -n 50 --no-pager` |
| Нет прав на `bot.db` | Каталог должен принадлежать пользователю из `User=` в unit |
| ffmpeg не найден | `which ffmpeg`, снова `sudo apt install -y ffmpeg` |
| Неверный токен | `.env`, строка `BOT_TOKEN` |

## 8. Файрвол

Если включён **ufw**, исходящие HTTPS обычно разрешены по умолчанию; входящих портов для Telegram-бота **не нужно**.

---

Итог: один раз настроил **`.env`**, запустил **`sudo ./deploy.sh`** — бот работает под **systemd** с автозапуском и перезапуском.
