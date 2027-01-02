#!/usr/bin/env bash
# Idempotent Ubuntu 22.04 / 24.04 LTS bootstrap for AI Digital Shop.
# Run as root or with sudo after cloning the repository into /opt/digital-shop.
set -euo pipefail

APP_DIR="${APP_DIR:-/opt/digital-shop}"
APP_USER="${APP_USER:-digitalshop}"
ENV_DIR="/etc/digital-shop"
ENV_FILE="${ENV_DIR}/production.env"

if [[ "${EUID}" -ne 0 ]]; then
  echo "ERROR: Please run this installer as root (sudo bash deploy/scripts/install_ubuntu.sh)." >&2
  exit 1
fi

echo "==> [1/7] Installing system packages (Python, PostgreSQL, Nginx, Certbot)..."
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y --no-install-recommends \
  python3 python3-venv python3-pip \
  postgresql postgresql-contrib \
  nginx certbot python3-certbot-nginx \
  git curl ca-certificates

echo "==> [2/7] Creating dedicated non-root system user '${APP_USER}'..."
if ! id -u "${APP_USER}" >/dev/null 2>&1; then
  useradd --system --home-dir "${APP_DIR}" --shell /usr/sbin/nologin "${APP_USER}"
fi

mkdir -p "${APP_DIR}/media" "${APP_DIR}/staticfiles" "${ENV_DIR}"
chown -R "${APP_USER}:${APP_USER}" "${APP_DIR}"
chmod 750 "${ENV_DIR}"
chown root:"${APP_USER}" "${ENV_DIR}"

echo "==> [3/7] Creating Python virtual environment in ${APP_DIR}/.venv..."
if [[ ! -x "${APP_DIR}/.venv/bin/python" ]]; then
  sudo -u "${APP_USER}" python3 -m venv "${APP_DIR}/.venv"
fi
sudo -u "${APP_USER}" "${APP_DIR}/.venv/bin/python" -m pip install --upgrade pip wheel
sudo -u "${APP_USER}" "${APP_DIR}/.venv/bin/python" -m pip install -r "${APP_DIR}/requirements.txt" "uvicorn[standard]>=0.30,<1"

echo "==> [4/7] Preparing private environment file ${ENV_FILE}..."
if [[ ! -f "${ENV_FILE}" ]]; then
  GEN_SECRET="$("${APP_DIR}/.venv/bin/python" -c 'import secrets; print(secrets.token_urlsafe(50))')"
  GEN_STOCK_KEY="$("${APP_DIR}/.venv/bin/python" -c 'import base64, os; print(base64.urlsafe_b64encode(os.urandom(32)).decode())')"
  cat > "${ENV_FILE}" <<EOF
DJANGO_SECRET_KEY=${GEN_SECRET}
DJANGO_DEBUG=False
DJANGO_ALLOWED_HOSTS=127.0.0.1,localhost,shop.example.com
DJANGO_TRUST_X_FORWARDED_PROTO=True
DJANGO_USE_X_FORWARDED_HOST=True
DJANGO_COOKIE_PREFIX=agy_
DJANGO_TIME_ZONE=Asia/Tehran
DJANGO_HSTS_SECONDS=31536000

DB_NAME=agy_shop_prod
DB_USER=agy_shop_app
DB_PASSWORD=CHANGE_ME_STRONG_DB_PASSWORD
DB_HOST=127.0.0.1
DB_PORT=5432

BOT_STORE_NAME=فروشگاه دیجیتال
STOCK_MASTER_KEY=${GEN_STOCK_KEY}
RESERVATION_TTL_MINUTES=10
STORE_CREDIT_ENABLED=True
SUPPORT_TICKETS_ENABLED=True
FORCED_JOIN_ENABLED=True

TELEGRAM_BOT_TOKEN=
TELEGRAM_BOT_USERNAME=
BOT_ADMIN_IDS=
TELEGRAM_PROXY_URL=

# Default False = Long Polling (digital-shop-bot.service).
# Set True + run configure_telegram_webhook --set for Webhook mode.
TELEGRAM_WEBHOOK_ENABLED=False
TELEGRAM_WEBHOOK_PATH=/telegram/webhook/
TELEGRAM_WEBHOOK_BASE_URL=

PAYMENT_PUBLIC_BASE_URL=https://shop.example.com
ZIBAL_MERCHANT_ID=
ZARINPAL_MERCHANT_ID=
CRYPTOBOT_API_TOKEN=
CCPAYMENT_APP_ID=
CCPAYMENT_APP_SECRET=
EOF
  chown root:"${APP_USER}" "${ENV_FILE}"
  chmod 640 "${ENV_FILE}"
  echo "    Created ${ENV_FILE} with freshly generated DJANGO_SECRET_KEY and STOCK_MASTER_KEY."
  echo "    IMPORTANT: Edit ${ENV_FILE} to set DB_PASSWORD, DJANGO_ALLOWED_HOSTS, and TELEGRAM_BOT_TOKEN!"
else
  chown root:"${APP_USER}" "${ENV_FILE}"
  chmod 640 "${ENV_FILE}"
  echo "    Existing ${ENV_FILE} preserved (never overwritten)."
fi

echo "==> [5/7] Installing systemd units..."
install -m 644 "${APP_DIR}/deploy/systemd/digital-shop-web.service" /etc/systemd/system/digital-shop-web.service
install -m 644 "${APP_DIR}/deploy/systemd/digital-shop-worker.service" /etc/systemd/system/digital-shop-worker.service
install -m 644 "${APP_DIR}/deploy/systemd/digital-shop-bot.service" /etc/systemd/system/digital-shop-bot.service
systemctl daemon-reload

echo "==> [6/7] Installing Nginx site template (if not already present)..."
if [[ ! -f /etc/nginx/sites-available/digital-shop.conf ]]; then
  install -m 644 "${APP_DIR}/deploy/nginx/digital-shop.conf" /etc/nginx/sites-available/digital-shop.conf
  echo "    Copied template to /etc/nginx/sites-available/digital-shop.conf."
fi

echo "==> [7/7] Bootstrap complete!"
echo "Next steps (see docs/production-linux.md for full Persian guide):"
echo "  1. Create PostgreSQL user & database matching ${ENV_FILE}."
echo "  2. Edit ${ENV_FILE} (set DB_PASSWORD, DJANGO_ALLOWED_HOSTS, TELEGRAM_BOT_TOKEN, BOT_ADMIN_IDS)."
echo "  3. Run migrations & collectstatic:"
echo "       sudo -u ${APP_USER} SHOP_ENVIRONMENT=production SHOP_ENV_FILE=${ENV_FILE} ${APP_DIR}/.venv/bin/python ${APP_DIR}/manage.py migrate"
echo "       sudo -u ${APP_USER} SHOP_ENVIRONMENT=production SHOP_ENV_FILE=${ENV_FILE} ${APP_DIR}/.venv/bin/python ${APP_DIR}/manage.py collectstatic --noinput"
echo "  4. Enable services:"
echo "       sudo systemctl enable --now digital-shop-web digital-shop-worker digital-shop-bot"
