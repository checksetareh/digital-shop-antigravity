# انتشار و بازیابی فروشگاه در ویندوز

این راهنما برای پنل Django روی Windows، PostgreSQL و ربات polling است. برای هر انتشار، شناسهٔ کامل commit، نسخهٔ Python و PostgreSQL، زمان بکاپ، شناسهٔ نسخهٔ کلید در خزانه و نتیجهٔ آزمون را در دفتر عملیات ثبت کنید. یک پوشه و یک محیط مجازی برای هر نسخه نگه دارید تا نسخهٔ نصب‌شده قابل بازسازی باشد.

## نصب و جداسازی محیط‌ها

از ریشهٔ یک کپی تازه از نسخهٔ مورد نظر، در PowerShell اجرا کنید. نسخهٔ مرجع این آزمون Python 3.14 با معماری ۶۴ بیت و PostgreSQL 18 است.

```powershell
git rev-parse HEAD
py -3.14 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m pip check
```

| محیط | انتخاب فرایند | فایل پیش‌فرض | داده و دسترسی |
|---|---|---|---|
| توسعه و تست | `development` | `.env` | دیتابیس توسعه، نقش دارای CREATEDB برای تست، توکن ربات آزمایشی |
| پیش‌انتشار | `staging` | `.env.staging` | دیتابیس، نقش، کلید موجودی، کلید Django و ربات مستقل. فقط حساب و موجودی ساختگی |
| اصلی | `production` | `.env.production` | دیتابیس و نقش مختص سرویس، کلیدهای اصلی و توکن ربات اصلی |

در ماشین سرویس، فایل خصوصی را بیرون پوشهٔ انتشار بگذارید. دسترسی NTFS را به حساب سرویس مربوط و مسئول اسرار محدود کنید. پوشهٔ خصوصی را از قبل با این دسترسی بسازید. این نمونه در یک PowerShell **تازه** پروفایل staging را انتخاب می‌کند. همین دو متغیر باید در تمام فرایندهای همان محیط، از جمله اجرای migration و Task Scheduler، تنظیم شوند.

```powershell
$env:SHOP_ENVIRONMENT = 'staging'
$env:SHOP_ENV_FILE = 'C:\ProgramData\DigitalShop\secrets\staging.env'
if (-not (Test-Path -LiteralPath $env:SHOP_ENV_FILE)) {
    Copy-Item -LiteralPath '.env.example' -Destination $env:SHOP_ENV_FILE -ErrorAction Stop
}
```

فایل را خصوصی ویرایش کنید. برای اصلی، نام محیط را به `production` و مسیر را به فایل مستقل آن تغییر دهید. پیش‌فرض‌ها فقط فایل همان محیط را انتخاب می‌کنند. متغیرهایی که فرایند از قبل به ارث برده بر فایل اولویت دارند. حساب اجرایی هر محیط باید با متغیرهای پاک شروع کند.

- `DB_NAME`، `DB_USER`، `DB_PASSWORD`، `DB_HOST` و `DB_PORT` را مخصوص همان محیط تنظیم کنید. دسترسی نقش runtime محدود به دیتابیس خودش باشد. ساخت دیتابیس تست و بازیابی را با نقش جداگانه انجام دهید.
- `DJANGO_DEBUG=False`، یک `DJANGO_SECRET_KEY` بلند و تصادفی و `DJANGO_ALLOWED_HOSTS` شامل نام دقیق میزبان پنل لازم است. `STOCK_MASTER_KEY` باید همان کلید ثابت موجودی آن محیط باشد. در اولین نصب کلید تازه را در خزانه بسازید. تعویض کلید موجود با تولید کلید تازه، محتوای تاریخی را غیرقابل خواندن می‌کند.
- `TELEGRAM_BOT_TOKEN` برای poller و worker **یک محیط** یکسان است. پنل در تنظیمات عادی بدون توکن اجرا می‌شود. `PAYMENTS_ENABLED=False` است. ساخت لینک آزمایشی زیبال، ربات و دیتابیس مشخصی می‌خواهد و فقط در توسعه و staging قابل فعال‌سازی است. در اصلی `ZIBAL_SANDBOX_ENABLED=False` بماند. [تنظیم و آزمون سندباکس در README](../README.md#ساخت-لینک-وب-در-سندباکس-زیبال)
- HSTS در staging و اصلی به‌طور پیش‌فرض ۳۶۰۰ ثانیه است. پیش از افزایش زمان یا فعال‌کردن `DJANGO_HSTS_INCLUDE_SUBDOMAINS` و `DJANGO_HSTS_PRELOAD`، پوشش HTTPS همهٔ زیردامنه‌های مربوط و سیاست دامنه را بررسی کنید. در پروفایل واقعی نتیجهٔ `check --deploy` و تصمیم دربارهٔ هشدارهای HSTS را ثبت کنید. آزمون خودکار برای یک دامنهٔ ساختگی سیاست کامل HSTS دارد.

## بررسی نسخه و ارتقا

در PowerShell تازهٔ توسعه یا CI با PostgreSQL و نقش تست دارای CREATEDB اجرا کنید. نمونه از فایل توسعهٔ ریشهٔ مخزن استفاده می‌کند. `PG_BIN` را در صورت نیاز به مسیر ابزارهای همان نسخهٔ PostgreSQL تنظیم کنید. داده‌های آزمون در دیتابیس جداگانه ساخته می‌شوند.

```powershell
$env:SHOP_ENVIRONMENT = 'development'
$env:SHOP_ENV_FILE = (Resolve-Path -LiteralPath '.env').Path
$env:PG_BIN = 'C:\Program Files\PostgreSQL\18\bin'
.\.venv\Scripts\python.exe scripts\verify_release.py
```

اسکریپت با اولین شکست متوقف می‌شود. بررسی Django، نبود migration ثبت‌نشده، بررسی تنظیمات شبه‌اصلی، جمع‌آوری فایل‌های استاتیک، ورود از پشت پراکسی روی loopback، تست‌های کامل PostgreSQL و تمرین واقعی dump/restore را انجام می‌دهد. شبیه‌سازی تلگرام و پرداخت در تست‌ها محلی است. برای اجرای مستقل تمرین بازیابی از `.\.venv\Scripts\python.exe manage.py test orders.benchmark_restore --parallel 1` استفاده کنید.

برای نصب یا ارتقا در محیط هدف، ابتدا بکاپ و کلید بازیابی آن را بررسی کنید. هنگام ارتقا ثبت سفارش و تغییرات پنل را متوقف کنید، poller، worker و زمان‌بند انقضا را ببندید و اجازه دهید تراکنش‌های جاری به پایان برسند. برنامه‌های نسخه‌های مختلف هم‌زمان روی صف کار نکنند. سپس با پروفایل همان محیط اجرا کنید. پس از هر فرمان، در صورت خروج غیرصفر توقف کنید.

```powershell
.\.venv\Scripts\python.exe manage.py check --deploy
.\.venv\Scripts\python.exe manage.py migrate --plan
.\.venv\Scripts\python.exe manage.py migrate --noinput
.\.venv\Scripts\python.exe manage.py migrate --check
.\.venv\Scripts\python.exe manage.py setup_shop_roles
.\.venv\Scripts\python.exe manage.py collectstatic --noinput
```

در نصب تازه مدیر اولیه را یک بار با `.\.venv\Scripts\python.exe manage.py createsuperuser` بسازید. اپراتورها حساب کارمندی شخصی و گروه مختص خود داشته باشند. فرمان نقش‌ها، مجوز گروه‌های مدیریت‌شده را همگام می‌کند. عضویت و مجوز مستقیم کاربران را مدیر بررسی می‌کند.

## فرایندهای اجرا

| نقش | فرمان از ریشهٔ نسخه در PowerShell | بررسی |
|---|---|---|
| پنل توسعه | `.\.venv\Scripts\python.exe manage.py runserver 127.0.0.1:8000` | `http://127.0.0.1:8000/admin/` |
| پنل staging و اصلی | `.\.venv\Scripts\waitress-serve.exe --listen=127.0.0.1:8080 --threads=4 --trusted-proxy=127.0.0.1 --trusted-proxy-headers=x-forwarded-proto config.wsgi:application` | صفحهٔ ورود `/admin/login/` از دامنهٔ HTTPS |
| دریافت پیام | `.\.venv\Scripts\python.exe manage.py runbot --check` سپس `.\.venv\Scripts\python.exe manage.py runbot` | یک poller برای هر توکن. در گفت‌وگوی خصوصی `/start` |
| تحویل | `.\.venv\Scripts\python.exe manage.py run_delivery_worker` | `shop_health` و آخرین کار تحویل در پنل |
| انقضای مستقل | `.\.venv\Scripts\python.exe manage.py expire_reservations --limit 200` | یک نوبت. برای انقضا حتی هنگام توقف worker قابل زمان‌بندی است |

worker خودش در شروع و حدود هر ۶۰ ثانیه انقضا را بررسی می‌کند. در استقرار معمول همان worker کافی است. اگر اجرای مستقل لازم است، Task Scheduler را هر دقیقه با سیاست جلوگیری از هم‌پوشانی اجرا کنید. برای فرایندهای مداوم، شروع در راه‌اندازی ویندوز و شروع مجدد در صورت خروج ناموفق را در مدیر سرویس تنظیم کنید. مسیر برنامهٔ اجرایی و **Start in** را با مسیر مطلق همان نسخه و حساب سرویس تعیین کنید. `run_delivery_worker --once` واقعی است و می‌تواند یک پیام ارسال کند.

پراکسی HTTPS و Waitress روی یک ماشین اجرا می‌شوند. فقط پراکسی به پورت داخلی دسترسی داشته باشد. پراکسی باید Host مجاز را حفظ کند، سرآیند `X-Forwarded-Proto` ورودی کاربر را پاک و بر اساس اتصال واقعی بازنویسی کند، HTTP عمومی را به HTTPS ببرد و فقط `/static/` را از `staticfiles\` همین نسخه سرو کند. ریشهٔ مخزن، پوشهٔ خصوصی و بکاپ را publish نکنید. اگر وب را چندفرایندی اجرا می‌کنید، پیش‌نمایش ثبت گروهی موجودی از کش محلی استفاده می‌کند و مرحلهٔ تأیید باید به همان فرایند برسد. پیکربندی بالا یک فرایند چندریسمانی دارد. [پراکسی در Waitress](https://docs.pylonsproject.org/projects/waitress/en/stable/reverse-proxy.html) · [راهنمای استقرار Django](https://docs.djangoproject.com/en/5.2/howto/deployment/checklist/)

## پذیرش staging و اقدام اپراتور

1. در دامنهٔ staging با HTTPS، ورود، خروج، CSRF فرم و بارگیری CSS و فونت را بررسی کنید. با حساب پشتیبانی سفارش را ببینید، با مدیر کاتالوگ یک واحد ساختگی اضافه و بایگانی کنید و با مدیر عملیات یک کار ناموفق آزمایشی را با صفحهٔ تأیید دوباره در صف بگذارید. نام عامل، زمان و نتیجه را در تاریخچهٔ رکورد بررسی کنید.
2. با دو حساب آزمایشی در پیام خصوصی، ویترین، حساب و خریدهای همان کاربر را بررسی کنید. سند تحویل بلند هم فقط به گفت‌وگوی خصوصی خریدار می‌رسد. پنل خروجی CSV تحویل یا لینک عمومی دانلود ندارد. شمارهٔ واحد و وضعیت برای پیگیری کافی است. متن تحویل را در تیکت یا لاگ پراکسی ذخیره نکنید.
3. مسیر پرداخت و صف را روی دادهٔ ساختگی با مجموعهٔ تست اجرا کنید. برای تست گوشی از سناریوی **توسعه** در README با `simulate_purchase` و ربات آزمایشی استفاده کنید. در staging و اصلی حالت debug خاموش می‌ماند. ورودی پیام‌ها polling است. `runbot --check` توکن و وضعیت webhook را از تلگرام می‌پرسد. اگر webhook فعال است، مالک اتصال را مشخص کنید. هیچ مسیر HTTP دریافت webhook در این نسخه وجود ندارد.
4. `.\.venv\Scripts\python.exe manage.py shop_health` را قبل و بعد از راه‌اندازی ثبت کنید. زمان، شمارهٔ سفارش یا شناسهٔ داخلی، نوع رویداد و نتیجه برای گزارش کافی است. لاگ پراکسی را بدون بدنه، کوکی، توکن و عبارت جست‌وجو نگه دارید.

| علامت | اقدام |
|---|---|
| خطای ۴۰۰، CSRF یا حلقهٔ redirect | دامنهٔ مجاز، گواهی، Host و بازنویسی پروتکل در پراکسی را بررسی کنید. برای رفع خطا DEBUG را روشن نکنید. |
| ورود بدون CSS یا فونت | مقصد `collectstatic` نسخه و نگاشت `/static/` پراکسی را بررسی کنید. |
| قطع PostgreSQL یا خطای ۵۰۰ | سرویس دیتابیس، فضای دیسک، تعداد اتصال و دسترسی نقش همان محیط را بررسی کنید. وضعیت تراکنش را پیش از تکرار عملیات حساس بخوانید. |
| افزایش سن صف، تلاش مجدد یا lease منقضی | وضعیت فرایند و شبکهٔ worker، محدودیت زمانی تلگرام و `/admin/orders/deliveryjob/?delayed=1` را بررسی کنید. retry دستی پس از بررسی نتیجهٔ ارسال قبلی انجام می‌شود. |
| رزرو سررسیدشده یا پرداخت نامشخص | فهرست‌های `/admin/orders/order/?due=1` و `?review=1` را ببینید. پیش از تعیین وضعیت مالی، واحد را دستی آزاد یا دوباره تخصیص ندهید. |
| خطای کلید موجودی | نسخهٔ کلید همان دیتابیس را از خزانه بازیابی کنید. کلید تازه برای موجودی تاریخی تولید نکنید. |

## بکاپ و تمرین بازیابی

آرشیو PostgreSQL شامل تاریخچهٔ مالی و اطلاعات مشتری است. فرمت custom فشرده است. فایل بکاپ به رمزنگاریِ فضای ذخیره‌سازی، کنترل دسترسی و نسخهٔ جدا از میزبان نیاز دارد. نقش‌ها و مجوزهای کلاستر و تنظیمات سرویس را در برنامهٔ پشتیبان‌گیری جداگانه نگه دارید. برای بازیابی تحویل، نسخهٔ قابل بازیابی **همان** `STOCK_MASTER_KEY` در خزانه‌ای مستقل از آرشیو ضروری است. شناسهٔ نسخهٔ کلید را کنار مشخصات بکاپ ثبت کنید، خود کلید را جدا و با دسترسی محدود نگه دارید. فاصلهٔ بکاپ، نگهداری و نیاز به WAL/PITR را بر اساس بیشترین داده و زمان قابل‌قبول برای از دست دادن سرویس تعیین کنید.

نمونهٔ زیر برای پایگاه staging است. مسیرها و نام نقش را با مقادیر تأییدشدهٔ اپراتور جایگزین کنید. پوشهٔ مقصد باید از قبل در فضای امن ساخته شده باشد. رمز libpq از فایل خصوصی با ACL محدود خوانده می‌شود. زمان و checksum را در فهرست بکاپ مورد اعتماد نگه دارید.

```powershell
$pgBin = 'C:\Program Files\PostgreSQL\18\bin'
$env:PGPASSFILE = 'C:\ProgramData\DigitalShop\secrets\backup.pgpass'
$archive = Join-Path 'D:\ShopBackups' ('staging-' + [guid]::NewGuid().ToString('N') + '.dump')
& "$pgBin\pg_dump.exe" --host=127.0.0.1 --port=5432 --username=shop_backup --dbname=shop_staging --no-password --format=custom --file=$archive
if ($LASTEXITCODE) { throw 'Backup failed' }
Get-FileHash -LiteralPath $archive -Algorithm SHA256
```

در ماشین/کلاستر بازیابیِ ایزوله، مسیر آرشیو منتقل‌شده را در `$archive` تنظیم کنید و checksum را با مقدار ثبت‌شده مقایسه کنید. دسترسی خروجی تلگرام و درگاه، ورودی برنامه، worker، poller و زمان‌بند را پیش از بازیابی بسته نگه دارید. نقش بازیابی تهیه‌شده در مثال، مالک DB جدید و مجاز به ساخت آن است. در این نشست `PGPASSFILE` متعلق به کلاستر بازیابی باشد.

```powershell
$pgBin = 'C:\Program Files\PostgreSQL\18\bin'
$env:PGPASSFILE = 'C:\ProgramData\DigitalShop\secrets\restore.pgpass'
$archive = Read-Host 'Path to the transferred backup'
$expectedHash = Read-Host 'SHA256 from the backup inventory'
if ((Get-FileHash -LiteralPath $archive -Algorithm SHA256).Hash -ne $expectedHash) { throw 'Checksum mismatch' }
$targetDb = 'shop_restore_' + [guid]::NewGuid().ToString('N')
& "$pgBin\createdb.exe" --host=127.0.0.1 --port=5432 --username=shop_restore --template=template0 --owner=shop_restore $targetDb
if ($LASTEXITCODE) { throw 'New database not created' }
& "$pgBin\pg_restore.exe" --host=127.0.0.1 --port=5432 --username=shop_restore --dbname=$targetDb --no-password --no-owner --no-privileges --exit-on-error --single-transaction $archive
if ($LASTEXITCODE) { throw 'Restore failed' }
```

فقط آرشیو مورد اعتماد را بازگردانید. نقش runtime و دسترسی‌های محدود آن را پس از بازیابی بازبینی و اعمال کنید. در پروفایل بازیابی، میزبان و نام DB تازه، کلید موجودی متناظر و نسخهٔ برنامهٔ سازگار را انتخاب کنید. روی همین کپی، `.\.venv\Scripts\python.exe manage.py migrate --check` و `.\.venv\Scripts\python.exe manage.py shop_health` را اجرا کنید. برای دیتابیسی که موجودی دارد، فرمان زیر تطابق کلید تاریخی و امکان رمزگشایی واحدها را فقط به‌صورت نتیجهٔ کلی بررسی می‌کند. [رفتار pg_restore](https://www.postgresql.org/docs/18/app-pgrestore.html)

```powershell
@'
from catalog.models import StockKeyIdentity, StockUnit
from catalog.stock_crypto import open_payload, stock_key_identity

if not StockKeyIdentity.objects.filter(pk=1, digest=stock_key_identity()).exists():
    raise SystemExit("Stock key identity missing or mismatched")
checked = 0
for ciphertext in StockUnit.objects.values_list("ciphertext", flat=True).iterator(chunk_size=500):
    open_payload(ciphertext)
    checked += 1
print(f"Verified stock units: {checked}")
'@ | .\.venv\Scripts\python.exe manage.py shell --no-imports -c "import sys; exec(sys.stdin.read())"
if ($LASTEXITCODE) { throw 'Stock recovery verification failed' }
```

### پیش از شروع دوبارهٔ پردازش

- زمان قطع بکاپ، آخرین سفارش و تلاش پرداخت، واحدهای رزروشده و فروخته‌شده و صف انتظار/پردازش/تحویل‌شده/ناموفق را ثبت کنید. سفارش‌های پس از زمان بکاپ را با سوابق معتبر یا PITR بازیابی و تطبیق دهید. به‌خصوص موجودی واقعاً فروخته‌شده نباید دوباره آزاد نمایش داده شود.
- برای هر پرداخت نامشخص، دیررس یا تکراری، مرجع، پذیرنده، سفارش، مبلغ و واحد تسویه را با سابقهٔ سرور ارائه‌دهنده تطبیق دهید. مبلغ تاریخی تومانی مستقل است. نتیجهٔ نامعلوم در فهرست بررسی مالی می‌ماند. Verify زیبال در محیط آزمایشی فعال‌شده در دسترس است. برای بازگشت مرورگر و پیگیری اپراتوری، [راهنمای سندباکس](../README.md#ساخت-لینک-وب-در-سندباکس-زیبال) را ببینید.
- برای هر کار، خریدار، سفارش تأییدشده و واحد فروخته‌شدهٔ همان سفارش را تطبیق دهید. وضعیت تحویل و شناسهٔ پیام ثبت‌شده را با شواهد بیرونی بررسی کنید. بین پذیرفته شدن پیام توسط تلگرام و ثبت پاسخ در DB فاصله وجود دارد. کار منتظر یا lease منقضی پس از بازیابی ممکن است قبلاً به خریدار رسیده باشد. در موارد مبهم از شواهد اپراتور یا تأیید خریدار کمک بگیرید. تا تعیین تکلیف کارهایی که ممکن است دوباره ارسال شوند، worker خاموش بماند. `--once` برای بازرسی صف مناسب نیست.
- پس از تأیید تطبیق، ابتدا پنل محدود و `shop_health`، سپس poller، worker و در صورت استفاده زمان‌بند مستقل را راه‌اندازی کنید. ورودی عمومی را بعد از کنترل یک چرخه باز کنید. شمارهٔ سفارش و تصمیم اپراتور را ثبت کنید.

## برگشت نسخه با حفظ داده

پیش از ارتقا، کپی برنامه و محیط مجازی نسخهٔ پیشین را نگه دارید. هنگام خرابی ابتدا ورودی و پردازش را متوقف و از **وضعیت فعلی** DB بکاپ بگیرید. روی کپی بازیابی‌شده سازگاری برنامهٔ قدیمی با شِمای جدید، مالکیت، مبلغ و صف‌های ایجادشده پس از ارتقا را بررسی کنید. فقط اگر نسخهٔ قبلی تمام رکوردهای فعلی را درست می‌خواند و پردازش می‌کند، فرایندها و مسیر استاتیک را به آن نسخه برگردانید و DB فعلی را حفظ کنید.

نسخهٔ پیش از معرفی موجودی و صف، worker سازگار با سفارش‌های جدید ندارد. در این وضعیت پردازش را متوقف نگه دارید و نسخهٔ اصلاحی سازگار با داده را جلو ببرید. برگرداندن migration یا جایگزینی DB با بکاپ قدیمی می‌تواند سفارش‌های جدید را حذف کند. اگر بازیابی دیتابیس ضروری است، ابتدا روی مقصد جدا با تطبیق مالی، موجودی و صف بالا و بازیابی تغییرات بعد از بکاپ انجام دهید.
