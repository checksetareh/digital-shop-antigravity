# راهنمای استقرار عملیاتی روی سرور لینوکس (Ubuntu 22.04 / 24.04 LTS)

این راهنما مراحل کامل راه‌اندازی عملیاتی فروشگاه دیجیتال و ربات تلگرام را روی یک سرور لینوکس اوبونتو با بالاترین استاندارد امنیتی (`PostgreSQL` + `Uvicorn ASGI` + `systemd` + `Nginx` + گواهی رایگان `Let's Encrypt SSL`) توضیح می‌دهد.

---

## ۱. معماری سرویس‌ها در سرور عملیاتی

سیستم بر اساس نحوهٔ دریافت پیام‌های تلگرام در **دو حالت استاندارد** قابل اجراست (که هر زمان بخواهید در کمتر از ۳۰ ثانیه قابل جابه‌جایی بین یکدیگرند):

### حالت الف — Long Polling (پیش‌فرض؛ بدون نیاز به دامنه برای ربات)
در این حالت `TELEGRAM_WEBHOOK_ENABLED=False` است و سه سرویس `systemd` اجرا می‌شوند:
1. `digital-shop-web.service`: اجرای پنل مدیریت وب Django و وب‌هوک/بازگشت درگاه‌های پرداخت روی `127.0.0.1:8010` (پشت Nginx).
2. `digital-shop-bot.service`: دریافت لحظه‌ای پیام‌های تلگرام با `manage.py runbot`.
3. `digital-shop-worker.service`: پردازش صف تحویل آنی سفارش‌ها، اعلان تیکت‌ها (متن و تصویر)، اعلان گروه مدیریت، پیام همگانی، استعلام خودکار شاپرک، یادآور تمدید اشتراک و بکاپ رمزنگاری‌شدهٔ خودکار (`manage.py run_delivery_worker`).

### حالت ب — Telegram Webhook (پیشنهادی برای ترافیک بالا روی سرور دارای دامنه و HTTPS)
در این حالت `TELEGRAM_WEBHOOK_ENABLED=True` است:
- تلگرام آپدیت‌ها را با هدر امنیتی امضاشده (`X-Telegram-Bot-Api-Secret-Token`) مستقیماً به مسیر `https://YOUR_DOMAIN/telegram/webhook/` ارسال می‌کند.
- فقط **دو سرویس** `digital-shop-web.service` و `digital-shop-worker.service` اجرا می‌شوند و نیازی به اجرای `digital-shop-bot.service` نیست (صرفه‌جویی در مصرف RAM و پاسخ‌دهی آنی در ترافیک بالا).

---

## ۲. نصب خودکار پیش‌نیازها و ساختار سرور

۱. با SSH وارد سرور اوبونتو شوید و مخزن پروژه را در `/opt/digital-shop` کلون کنید:

```bash
sudo mkdir -p /opt/digital-shop
sudo git clone https://github.com/<YOUR_GITHUB_USER>/<YOUR_REPO>.git /opt/digital-shop
cd /opt/digital-shop
```

۲. اسکریپت نصب خودکار را اجرا کنید:

```bash
sudo bash deploy/scripts/install_ubuntu.sh
```

این اسکریپت به‌طور خودکار:
- بسته‌های `python3-venv`، `postgresql`، `nginx` و `certbot` را نصب می‌کند.
- کاربر غیرریشه و امن `digitalshop` را می‌سازد.
- محیط مجازی `.venv` و بسته‌های `requirements.txt` و `uvicorn[standard]` را نصب می‌کند.
- فایل خصوصی `/etc/digital-shop/production.env` را با دسترسی محدود `640` و کلیدهای تصادفی یکتای `DJANGO_SECRET_KEY` و `STOCK_MASTER_KEY` می‌سازد (اگر از قبل وجود داشته باشد هرگز آن را بازنویسی نمی‌کند).
- فایل‌های سرویس `systemd` را در `/etc/systemd/system/` ثبت می‌کند.

---

## ۳. ساخت دیتابیس PostgreSQL و تنظیم `/etc/digital-shop/production.env`

۱. یک کاربر و دیتابیس اختصاصی در PostgreSQL بسازید (رمز قوی جایگزین کنید):

```bash
sudo -u postgres psql <<'SQL'
CREATE USER agy_shop_app WITH PASSWORD 'YOUR_STRONG_DB_PASSWORD';
CREATE DATABASE agy_shop_prod OWNER agy_shop_app ENCODING 'UTF8';
SQL
```

۲. فایل تنظیمات خصوصی سرور را ویرایش کنید:

```bash
sudo nano /etc/digital-shop/production.env
```

مقادیر کلیدی زیر را دقیق تنظیم کنید:
- `DJANGO_ALLOWED_HOSTS=127.0.0.1,localhost,shop.yourdomain.com`
- `DJANGO_TRUST_X_FORWARDED_PROTO=True` و `DJANGO_USE_X_FORWARDED_HOST=True`
- `DB_PASSWORD=YOUR_STRONG_DB_PASSWORD`
- `STOCK_MASTER_KEY`: کلید تولیدشده را حتماً در یک جای امن خارج از سرور هم یادداشت کنید (موجودی اکانت‌ها و بکاپ‌ها با این کلید رمزنگاری می‌شوند).
- `TELEGRAM_BOT_TOKEN`: توکن ربات اصلی از `@BotFather`
- `TELEGRAM_BOT_USERNAME`: یوزرنیم ربات بدون `@`
- `BOT_ADMIN_IDS`: شناسهٔ عددی تلگرام مدیر اصلی (مثلاً `123456789`)
- `PAYMENT_PUBLIC_BASE_URL=https://shop.yourdomain.com`

۳. جدول‌های دیتابیس، فایل‌های استاتیک و حساب مدیر پنل وب را بسازید:

```bash
sudo -u digitalshop env SHOP_ENVIRONMENT=production SHOP_ENV_FILE=/etc/digital-shop/production.env \
  /opt/digital-shop/.venv/bin/python /opt/digital-shop/manage.py migrate

sudo -u digitalshop env SHOP_ENVIRONMENT=production SHOP_ENV_FILE=/etc/digital-shop/production.env \
  /opt/digital-shop/.venv/bin/python /opt/digital-shop/manage.py collectstatic --noinput

sudo -u digitalshop env SHOP_ENVIRONMENT=production SHOP_ENV_FILE=/etc/digital-shop/production.env \
  /opt/digital-shop/.venv/bin/python /opt/digital-shop/manage.py createsuperuser
```

---

## ۴. تنظیم Nginx و دریافت گواهی SSL رایگان (Let's Encrypt)

۱. در فایل `/etc/nginx/sites-available/digital-shop.conf` عبارت `shop.example.com` را با دامنهٔ واقعی خود جایگزین کنید:

```bash
sudo sed -i 's/shop.example.com/shop.yourdomain.com/g' /etc/nginx/sites-available/digital-shop.conf
```

۲. برای دریافت اولیهٔ گواهی SSL با Certbot، اگر هنوز گواهی صادر نشده است می‌توانید با `certbot --nginx` گواهی رایگان بگیرید:

```bash
sudo ln -sf /etc/nginx/sites-available/digital-shop.conf /etc/nginx/sites-enabled/digital-shop.conf
sudo rm -f /etc/nginx/sites-enabled/default
sudo certbot --nginx -d shop.yourdomain.com
sudo nginx -t && sudo systemctl reload nginx
```

> **نکتهٔ امنیتی مهم:** در پیکربندی `deploy/nginx/digital-shop.conf` مسیر عمومی `/media/` به‌طور کامل مسدود شده است (`deny all; return 404;`) تا تصاویر پیوست تیکت‌های مشتریان هرگز بدون ورود به حساب کاربری ادمین در پنل Django قابل دانلود نباشند.

---

## ۵. راه‌اندازی سرویس‌ها (انتخاب بین Polling یا Webhook)

### روش اول: راه‌اندازی با Long Polling (ساده و سریع)
در `/etc/digital-shop/production.env` مقدار `TELEGRAM_WEBHOOK_ENABLED=False` باشد:

```bash
sudo systemctl enable --now digital-shop-web.service digital-shop-worker.service digital-shop-bot.service
sudo bash /opt/digital-shop/deploy/scripts/healthcheck.sh
```

### روش دوم: فعال‌سازی حالت حرفه‌ای Telegram Webhook
۱. در `/etc/digital-shop/production.env` مقدار `TELEGRAM_WEBHOOK_ENABLED=True` قرار دهید.
۲. سرویس Polling را متوقف و غیرفعال کنید و سرویس وب و worker را فعال نمایید:

```bash
sudo systemctl disable --now digital-shop-bot.service
sudo systemctl enable --now digital-shop-web.service digital-shop-worker.service
sudo systemctl restart digital-shop-web.service
```

۳. وب‌هوک امضاشده را در سرورهای تلگرام ثبت کنید:

```bash
sudo -u digitalshop env SHOP_ENVIRONMENT=production SHOP_ENV_FILE=/etc/digital-shop/production.env \
  /opt/digital-shop/.venv/bin/python /opt/digital-shop/manage.py configure_telegram_webhook --set
```

۴. برای استعلام وضعیت وب‌هوک در هر زمان:

```bash
sudo -u digitalshop env SHOP_ENVIRONMENT=production SHOP_ENV_FILE=/etc/digital-shop/production.env \
  /opt/digital-shop/.venv/bin/python /opt/digital-shop/manage.py configure_telegram_webhook --info
```

*(هر زمان خواستید به حالت Long Polling برگردید، کافی است همان دستور را با `--delete` بزنید، `TELEGRAM_WEBHOOK_ENABLED=False` کنید و `digital-shop-bot.service` را روشن نمایید.)*

---

## ۶. نشانی‌های Webhook درگاه‌های پرداخت

در پنل درگاه‌های پرداخت، نشانی‌های زیر را روی دامنهٔ HTTPS خود ثبت کنید:

| سرویس | نشانی Webhook / Callback |
| --- | --- |
| بازگشت درگاه زیبال و زرین‌پال | به‌صورت خودکار از `PAYMENT_PUBLIC_BASE_URL` ساخته می‌شود (`/payments/return/<provider>/<token>/`) |
| وب‌هوک تلگرام CryptoBot (`@CryptoBot` → Crypto Pay) | `https://shop.yourdomain.com/payments/webhook/cryptobot/` |
| وب‌هوک درگاه کریپتوی CCPayment | `https://shop.yourdomain.com/payments/webhook/ccpayment/` |
| وب‌هوک ربات تلگرام (در حالت Webhook) | `https://shop.yourdomain.com/telegram/webhook/` |

---

## ۷. بروزرسانی، مشاهدهٔ لاگ‌ها و پشتیبان‌گیری

### بروزرسانی نسخهٔ جدید از Git بدون قطعی داده
پس از هر `git push` جدید به مخزن، روی سرور تنها یک دستور اجرا کنید:

```bash
sudo bash /opt/digital-shop/deploy/scripts/deploy_update.sh
```

### مشاهدهٔ زندهٔ لاگ سرویس‌ها
```bash
sudo journalctl -u digital-shop-web -f
sudo journalctl -u digital-shop-worker -f
sudo journalctl -u digital-shop-bot -f
```

### ارسال بکاپ رمزنگاری‌شده به تلگرام مدیر
علاوه بر بکاپ زمان‌بندی‌شدهٔ خودکار (قابل روشن‌کردن از دستور `/backup` داخل ربات)، هر زمان می‌توانید از خط فرمان سرور نیز بکاپ فوری بفرستید:

```bash
sudo -u digitalshop env SHOP_ENVIRONMENT=production SHOP_ENV_FILE=/etc/digital-shop/production.env \
  /opt/digital-shop/.venv/bin/python /opt/digital-shop/manage.py send_telegram_backup
```
