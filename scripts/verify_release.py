"""Run repository release verification with the current virtual environment."""

import os
from pathlib import Path
import secrets
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread
from http.client import HTTPConnection


ROOT = Path(__file__).resolve().parents[1]


def manage(*args, env=None):
    print("manage.py " + " ".join(args), flush=True)
    subprocess.run([sys.executable, "manage.py", *args], cwd=ROOT, env=env, check=True)


def smoke_web():
    sys.path.insert(0, str(ROOT))
    from config.wsgi import application
    from django.core.management import call_command
    from django.test import override_settings
    from waitress import create_server

    with TemporaryDirectory() as assets, override_settings(STATIC_ROOT=assets):
        call_command("collectstatic", interactive=False, verbosity=0)
        if not (Path(assets) / "admin/css/base.css").is_file() or not list(Path(assets).rglob("*.woff2")):
            raise RuntimeError("Collected admin assets missing")

    server = create_server(application, listen="127.0.0.1:0", threads=2, trusted_proxy="127.0.0.1",
                           trusted_proxy_headers={"x-forwarded-proto"})
    thread = Thread(target=server.run, daemon=True)
    thread.start()
    try:
        for tls in (False, True):
            headers = {"Host": "admin.example.test", "Connection": "close"}
            if tls:
                headers["X-Forwarded-Proto"] = "https"
            client = HTTPConnection("127.0.0.1", server.effective_port, timeout=10)
            try:
                client.request("GET", "/admin/login/", headers=headers)
                response = client.getresponse()
                response.read()
                if tls:
                    if (response.status != 200 or not response.getheader("Strict-Transport-Security")
                            or "Secure" not in response.getheader("Set-Cookie", "")):
                        raise RuntimeError("HTTPS proxy/login check failed")
                elif response.status != 301 or response.getheader("Location") != "https://admin.example.test/admin/login/":
                    raise RuntimeError("HTTPS redirect check failed")
            finally:
                client.close()
    finally:
        server.close()
        server.task_dispatcher.shutdown()
        thread.join(timeout=3)
    print("OK: collected admin assets, loopback HTTP redirect and trusted HTTPS login.", flush=True)


def main():
    if os.environ.get("SHOP_ENVIRONMENT", "development") != "development":
        raise SystemExit("Run release verification with development/test database credentials.")
    manage("check")
    manage("makemigrations", "--check", "--dry-run")
    with TemporaryDirectory() as tmp:
        profile = Path(tmp) / "production.env"
        profile.write_text("", encoding="utf-8")
        # Use a synthetic host and no database or Telegram credentials.
        sandbox_env = dict(os.environ, SHOP_ENVIRONMENT="production", SHOP_ENV_FILE=str(profile),
                           DJANGO_SETTINGS_MODULE="config.settings", DJANGO_DEBUG="False",
                           DJANGO_SECRET_KEY=secrets.token_urlsafe(64), DJANGO_ALLOWED_HOSTS="admin.example.test",
                           DJANGO_HSTS_SECONDS="31536000", DJANGO_HSTS_INCLUDE_SUBDOMAINS="True",
                           DJANGO_HSTS_PRELOAD="True", TELEGRAM_BOT_TOKEN="", TELEGRAM_PROXY_URL="",
                           ZIBAL_SANDBOX_ENABLED="False",
                           DB_HOST="127.0.0.1", DB_NAME="unused_deploy_check", DB_USER="unused",
                           DB_PASSWORD="", STOCK_MASTER_KEY="")
        manage("check", "--deploy", "--fail-level", "WARNING", env=sandbox_env)
        subprocess.run([sys.executable, __file__, "web-smoke"], cwd=ROOT, env=sandbox_env, check=True)
    manage("test", "--parallel", "1")
    manage("test", "orders.benchmark_restore", "--parallel", "1")


if __name__ == "__main__":
    if sys.argv[1:] == ["web-smoke"]:
        smoke_web()
    else:
        main()
