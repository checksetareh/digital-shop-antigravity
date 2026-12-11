from django.conf import settings
from django.db import transaction
from django.http import HttpResponseNotAllowed, HttpResponseNotFound
from django.shortcuts import render
from django.views.decorators.cache import never_cache

from config.operations import observe
from config.zibal_sandbox import require_sandbox
from .models import PaymentAttempt
from .payment_attempts import flag_return_mismatch, has_applied_verification, reconcile_attempt
from .zibal import TRACK_ID, ZibalSandboxAdapter
from .zibal_return import resolve_attempt


def _recorded_result(token, tracks):
    if token is None:
        return 200, "این لینک قدیمی است. وضعیت سفارش را در ربات آزمایشی ببینید."
    attempt = resolve_attempt(token)
    if attempt is None:
        return 400, "نشانی بازگشت معتبر نیست."
    if not attempt.provider_reference:
        return 200, "نتیجهٔ درخواست در حال بررسی است."
    if len(tracks) != 1 or not TRACK_ID.fullmatch(tracks[0]) or tracks[0] != attempt.provider_reference:
        flag_return_mismatch(attempt)
        return 400, "اطلاعات بازگشت مطابقت ندارد. نتیجه نیازمند بررسی است."
    checked = reconcile_attempt(attempt_id=attempt.pk, adapter=ZibalSandboxAdapter())
    if has_applied_verification(checked):
        return 200, "پرداخت آزمایشی تأیید شد."
    if checked.status == PaymentAttempt.Status.FAILED:
        return 200, "این تلاش پرداخت ناموفق بود."
    if checked.status == PaymentAttempt.Status.PENDING and checked.reason == "awaiting_result":
        return 200, "پرداخت این سفارش هنوز تأیید نشده است."
    return 200, "نتیجهٔ پرداخت در حال بررسی است."


@transaction.non_atomic_requests
@never_cache
def zibal_sandbox_return(request, token=None):
    if not settings.ZIBAL_SANDBOX_ENABLED:
        return HttpResponseNotFound()
    if request.method != "GET":
        return HttpResponseNotAllowed(["GET"])
    bot_username = ""
    try:
        with observe("payment.browser_return"):
            require_sandbox()
            bot_username = settings.ZIBAL_SANDBOX_BOT_USERNAME
            status, result = _recorded_result(token, request.GET.getlist("trackId"))
    except Exception:
        # observe records a fixed event. A public browser must never receive a debug traceback.
        status, result = 503, "بررسی پرداخت فعلاً در دسترس نیست. کمی بعد دوباره تلاش کنید."
    response = render(request, "orders/zibal_return.html", {
        "result": result, "bot_username": bot_username,
    }, status=status)
    response["Referrer-Policy"] = "no-referrer"
    response["X-Robots-Tag"] = "noindex, nofollow"
    return response
