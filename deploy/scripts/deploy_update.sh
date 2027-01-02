#!/usr/bin/env bash
# Zero-secret fast-forward deployment update script for AI Digital Shop on Ubuntu Linux.
set -euo pipefail

APP_DIR="${APP_DIR:-/opt/digital-shop}"
APP_USER="${APP_USER:-digitalshop}"
ENV_FILE="${SHOP_ENV_FILE:-/etc/digital-shop/production.env}"
PYTHON="${APP_DIR}/.venv/bin/python"

if [[ "${EUID}" -ne 0 ]]; then
  echo "ERROR: Run deploy_update.sh with sudo (sudo bash deploy/scripts/deploy_update.sh)." >&2
  exit 1
fi

cd "${APP_DIR}"

echo "==> [1/5] Pulling latest commits (fast-forward only)..."
sudo -u "${APP_USER}" git pull --ff-only

echo "==> [2/5] Updating Python dependencies inside .venv..."
sudo -u "${APP_USER}" "${PYTHON}" -m pip install -r "${APP_DIR}/requirements.txt" "uvicorn[standard]>=0.30,<1"

echo "==> [3/5] Running Django deployment checks, database migrations, and collectstatic..."
sudo -u "${APP_USER}" env SHOP_ENVIRONMENT=production SHOP_ENV_FILE="${ENV_FILE}" \
  "${PYTHON}" "${APP_DIR}/manage.py" check --deploy
sudo -u "${APP_USER}" env SHOP_ENVIRONMENT=production SHOP_ENV_FILE="${ENV_FILE}" \
  "${PYTHON}" "${APP_DIR}/manage.py" migrate --noinput
sudo -u "${APP_USER}" env SHOP_ENVIRONMENT=production SHOP_ENV_FILE="${ENV_FILE}" \
  "${PYTHON}" "${APP_DIR}/manage.py" collectstatic --noinput

echo "==> [4/5] Reloading systemd units and restarting active services..."
install -m 644 "${APP_DIR}/deploy/systemd/digital-shop-web.service" /etc/systemd/system/digital-shop-web.service
install -m 644 "${APP_DIR}/deploy/systemd/digital-shop-worker.service" /etc/systemd/system/digital-shop-worker.service
install -m 644 "${APP_DIR}/deploy/systemd/digital-shop-bot.service" /etc/systemd/system/digital-shop-bot.service
systemctl daemon-reload

systemctl restart digital-shop-web.service
systemctl restart digital-shop-worker.service
if systemctl is-enabled --quiet digital-shop-bot.service 2>/dev/null; then
  systemctl restart digital-shop-bot.service
fi

echo "==> [5/5] Running post-deploy healthcheck..."
bash "${APP_DIR}/deploy/scripts/healthcheck.sh"
echo "✅ Deployment update completed cleanly."
