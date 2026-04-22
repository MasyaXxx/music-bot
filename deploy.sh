#!/usr/bin/env bash
# Деплой Telegram-бота на Ubuntu 22.04: зависимости, venv, systemd.
# Запуск: из корня репозитория — sudo ./deploy.sh
set -euo pipefail

SERVICE_NAME="${SERVICE_NAME:-music-bot}"
SERVICE_USER="${SERVICE_USER:-musicbot}"
APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
UNIT_TEMPLATE="${APP_DIR}/deploy/music-bot.service.in"
UNIT_DST="/etc/systemd/system/${SERVICE_NAME}.service"

log() { echo "[deploy] $*"; }

require_root() {
  if [[ "${EUID:-}" -ne 0 ]]; then
    echo "Запусти от root: sudo $0" >&2
    exit 1
  fi
}

install_packages() {
  log "Обновление apt и установка python3, venv, pip, ffmpeg…"
  export DEBIAN_FRONTEND=noninteractive
  apt-get update -y
  apt-get install -y \
    python3 \
    python3-venv \
    python3-pip \
    ffmpeg \
    ca-certificates \
    curl
}

ensure_service_user() {
  if id -u "${SERVICE_USER}" &>/dev/null; then
    log "Пользователь ${SERVICE_USER} уже существует"
    return
  fi
  log "Создаю системного пользователя ${SERVICE_USER}"
  useradd --system --no-create-home --shell /usr/sbin/nologin "${SERVICE_USER}"
}

setup_venv() {
  log "Виртуальное окружение: ${APP_DIR}/.venv"
  if [[ ! -d "${APP_DIR}/.venv" ]]; then
    python3 -m venv "${APP_DIR}/.venv"
  fi
  "${APP_DIR}/.venv/bin/pip" install --upgrade pip setuptools wheel
  "${APP_DIR}/.venv/bin/pip" install -r "${APP_DIR}/requirements.txt"
}

ensure_env_file() {
  if [[ ! -f "${APP_DIR}/.env" ]]; then
    if [[ -f "${APP_DIR}/.env.example" ]]; then
      cp "${APP_DIR}/.env.example" "${APP_DIR}/.env"
      log "Создан ${APP_DIR}/.env из .env.example — отредактируй (BOT_TOKEN, ADMIN_IDS, AUDD_API_TOKEN и т.д.)"
    else
      log "Внимание: нет .env и .env.example — создай ${APP_DIR}/.env вручную"
    fi
  else
    log ".env уже есть"
  fi
}

install_systemd_unit() {
  if [[ ! -f "${UNIT_TEMPLATE}" ]]; then
    echo "Не найден шаблон: ${UNIT_TEMPLATE}" >&2
    exit 1
  fi
  log "Установка systemd unit → ${UNIT_DST}"
  sed \
    -e "s|@@APP_DIR@@|${APP_DIR}|g" \
    -e "s|@@SERVICE_USER@@|${SERVICE_USER}|g" \
    "${UNIT_TEMPLATE}" > "${UNIT_DST}"
  chmod 644 "${UNIT_DST}"
}

set_permissions() {
  log "Права на каталог приложения для ${SERVICE_USER} (бот пишет bot.db и логи в этой папке)"
  chown -R "${SERVICE_USER}:${SERVICE_USER}" "${APP_DIR}"
}

reload_systemd() {
  log "systemctl daemon-reload; enable + start ${SERVICE_NAME}"
  systemctl daemon-reload
  systemctl enable "${SERVICE_NAME}.service"
  systemctl restart "${SERVICE_NAME}.service"
}

main() {
  require_root
  install_packages
  ensure_service_user
  setup_venv
  ensure_env_file
  install_systemd_unit
  set_permissions
  reload_systemd
  log "Готово. Статус: systemctl status ${SERVICE_NAME}"
  log "Логи: journalctl -u ${SERVICE_NAME} -f"
}

main "$@"
