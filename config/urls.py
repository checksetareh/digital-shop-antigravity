from django.conf import settings
from django.contrib import admin
from django.urls import path

from orders.views import ccpayment_webhook, cryptobot_webhook, gateway_payment_return, zibal_sandbox_return
from telegram_bot.webhook_views import telegram_webhook_view
from .zibal_sandbox import RETURN_PATH

urlpatterns = [
    path("admin/", admin.site.urls),
    path(settings.TELEGRAM_WEBHOOK_PATH.lstrip("/"), telegram_webhook_view, name="telegram_webhook"),
    path("payments/return/<str:provider>/<str:token>/", gateway_payment_return, name="gateway_payment_return"),
    path("payments/webhook/cryptobot/", cryptobot_webhook, name="cryptobot_webhook"),
    path("payments/webhook/ccpayment/", ccpayment_webhook, name="ccpayment_webhook"),
    path(RETURN_PATH.lstrip("/"), zibal_sandbox_return, name="zibal_sandbox_return"),
    path(RETURN_PATH.lstrip("/") + "<str:token>/", zibal_sandbox_return, name="zibal_sandbox_attempt_return"),
]
