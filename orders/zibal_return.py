"""Bind the browser's return path to the exact checkout issued by this shop."""

import re

from django.conf import settings
from django.core.signing import BadSignature, Signer

from .models import PaymentAttempt


def _signer():
    scope = f"zibal.sandbox.return.v1:{settings.SHOP_ENVIRONMENT}:{settings.ZIBAL_SANDBOX_DB_NAME}:{settings.ZIBAL_SANDBOX_BOT_ID}"
    return Signer(salt=scope, sep="~")


def callback_url(attempt):
    token = _signer().sign(f"{attempt.pk}.{attempt.order_id}")
    return f"{settings.ZIBAL_SANDBOX_CALLBACK_URL}{token}/"


def resolve_attempt(token):
    if not token or len(token) > 100:
        return None
    try:
        pair = _signer().unsign(token)
    except BadSignature:
        return None
    if not re.fullmatch(r"[1-9][0-9]{0,18}\.[1-9][0-9]{0,18}", pair):
        return None
    attempt_id, order_id = map(int, pair.split("."))
    return PaymentAttempt.objects.select_related("order__customer").filter(
        pk=attempt_id, order_id=order_id, channel=PaymentAttempt.Channel.WEB, provider="zibal",
        environment="sandbox", merchant_account="zibal", expected_unit="ریال",
        order__plan_id=settings.ZIBAL_SANDBOX_PLAN_ID,
        order__customer__telegram_id__in=settings.ZIBAL_SANDBOX_TESTER_IDS,
    ).first()
