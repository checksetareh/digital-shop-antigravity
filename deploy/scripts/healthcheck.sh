#!/usr/bin/env bash
# Operational healthcheck for AI Digital Shop on Linux.
set -euo pipefail

APP_DIR="${APP_DIR:-/opt/digital-shop}"
APP_USER="${APP_USER:-digitalshop}"
ENV_FILE="${SHOP_ENV_FILE:-/etc/digital-shop/production.env}"
PYTHON="${APP_DIR}/.venv/bin/python"
LOCAL_WEB_URL="${LOCAL_WEB_URL:-http://127.0.0.1:8010/admin/login/}"

echo "==> Checking Django configuration & PostgreSQL connection..."
sudo -u "${APP_USER}" env SHOP_ENVIRONMENT=production SHOP_ENV_FILE="${ENV_FILE}" \
  "${PYTHON}" "${APP_DIR}/manage.py" check

echo "==> Checking systemd services..."
for svc in digital-shop-web.service digital-shop-worker.service; do
  if systemctl is-active --quiet "${svc}"; then
    echo "  [OK] ${svc} is active"
  else
    echo "  [FAIL] ${svc} is NOT active!" >&2
    exit 1
  fi
done

WEBHOOK_ON="$(sudo -u "${APP_USER}" env SHOP_ENVIRONMENT=production SHOP_ENV_FILE="${ENV_FILE}" \
  "${PYTHON}" -c 'import os, django; os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings"); django.setup(); from django.conf import settings; print("1" if settings.TELEGRAM_WEBHOOK_ENABLED else "0")')"

if [[ "${WEBHOOK_ON}" == "1" ]]; then
  echo "  [OK] Telegram mode: Webhook (TELEGRAM_WEBHOOK_ENABLED=True)"
else
  if systemctl is-active --quiet digital-shop-bot.service; then
    echo "  [OK] Telegram mode: Long Polling (digital-shop-bot.service is active)"
  else
    echo "  [FAIL] TELEGRAM_WEBHOOK_ENABLED=False, so digital-shop-bot.service must be active!" >&2
    exit 1
  fi
fi

echo "==> Checking local ASGI HTTP upstream (${LOCAL_WEB_URL})..."
HTTP_CODE="$(curl -s -o /dev/null -w '%{http_code}' -H 'X-Forwarded-Proto: https' -H 'Host: localhost' "${LOCAL_WEB_URL}" || true)"
if [[ "${HTTP_CODE}" == "200" || "${HTTP_CODE}" == "301" || "${HTTP_CODE}" == "302" || "${HTTP_CODE}" == "400" ]]; then
  echo "  [OK] ASGI upstream responded (HTTP ${HTTP_CODE})"
else
  echo "  [FAIL] ASGI upstream did not respond properly (HTTP ${HTTP_CODE})" >&2
  exit 1
fi

echo "✅ All health checks passed."
