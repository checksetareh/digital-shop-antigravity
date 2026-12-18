from django.conf import settings
from django.db import transaction
from django.http import HttpResponseNotAllowed, HttpResponseNotFound
from django.shortcuts import render
from django.views.decorators.cache import never_cache

from config.operations import observe
from config.zibal_sandbox import require_sandbox
from .gateways import (
    ZARINPAL_AUTHORITY_RE,
    ZIBAL_TRACK_RE,
    adapter_for_web_attempt,
    resolve_gateway_return_attempt,
)
from .models import PaymentAttempt, WalletTopUp
from .payment_attempts import flag_return_mismatch, has_applied_verification, reconcile_attempt
from .wallet_topups import (
    flag_topup_return_mismatch,
    has_applied_topup_credit,
    reconcile_toman_wallet_topup,
    resolve_wallet_topup_return,
)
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


def _check_return_reference(provider: str, expected_ref: str, query_params) -> tuple[bool, int, str]:
    if provider == "zibal":
        tracks = query_params.getlist("trackId")
        if len(tracks) != 1 or not ZIBAL_TRACK_RE.fullmatch(tracks[0]) or tracks[0] != expected_ref:
            return False, 400, "اطلاعات بازگشت درگاه مطابقت ندارد. نتیجه نیازمند بررسی است."
        return True, 200, ""
    if provider == "zarinpal":
        authorities = query_params.getlist("Authority")
        if (
            len(authorities) != 1
            or not ZARINPAL_AUTHORITY_RE.fullmatch(authorities[0])
            or authorities[0] != expected_ref
        ):
            return False, 400, "اطلاعات بازگشت درگاه مطابقت ندارد. نتیجه نیازمند بررسی است."
        return True, 200, ""
    return False, 404, "درگاه مورد نظر یافت نشد."


def _unified_gateway_result(provider: str, token: str, query_params) -> tuple[int, str]:
    attempt = resolve_gateway_return_attempt(provider, token)
    if attempt is not None:
        if not attempt.provider_reference:
            return 200, "نتیجهٔ درخواست پرداخت در حال بررسی است."
        matched, err_code, err_msg = _check_return_reference(provider, attempt.provider_reference, query_params)
        if not matched:
            if err_code == 400:
                flag_return_mismatch(attempt)
            return err_code, err_msg

        adapter = adapter_for_web_attempt(attempt)
        checked = reconcile_attempt(attempt_id=attempt.pk, adapter=adapter)
        if has_applied_verification(checked):
            return 200, "پرداخت شما با موفقیت تأیید شد. سفارش در ربات ارسال می‌شود."
        if checked.status == PaymentAttempt.Status.FAILED:
            return 200, "این تلاش پرداخت ناموفق یا لغو شد."
        if checked.status == PaymentAttempt.Status.PENDING and checked.reason == "awaiting_result":
            return 200, "پرداخت این سفارش هنوز تأیید نشده است."
        return 200, "نتیجهٔ پرداخت در حال بررسی است."

    topup = resolve_wallet_topup_return(provider, token)
    if topup is not None:
        if not topup.provider_reference:
            return 200, "نتیجهٔ درخواست شارژ کیف‌پول در حال بررسی است."
        matched, err_code, err_msg = _check_return_reference(provider, topup.provider_reference, query_params)
        if not matched:
            if err_code == 400:
                flag_topup_return_mismatch(topup)
            return err_code, err_msg

        checked, _ = reconcile_toman_wallet_topup(topup_id=topup.pk)
        if has_applied_topup_credit(checked):
            return 200, "کیف‌پول شما با موفقیت شارژ شد. اکنون می‌توانید در ربات از اعتبار خود استفاده کنید."
        if checked.status == WalletTopUp.Status.FAILED:
            return 200, "این تلاش شارژ کیف‌پول ناموفق یا لغو شد."
        if checked.status == WalletTopUp.Status.PENDING and checked.reason == "awaiting_result":
            return 200, "پرداخت این شارژ هنوز تأیید نشده است."
        return 200, "نتیجهٔ شارژ کیف‌پول در حال بررسی است."

    return 400, "نشانی بازگشت معتبر نیست."


@transaction.non_atomic_requests
@never_cache
def gateway_payment_return(request, provider: str, token: str):
    if provider not in ("zibal", "zarinpal"):
        return HttpResponseNotFound()
    if request.method != "GET":
        return HttpResponseNotAllowed(["GET"])
    bot_username = settings.TELEGRAM_BOT_USERNAME or settings.ZIBAL_SANDBOX_BOT_USERNAME
    try:
        with observe("payment.browser_return"):
            status, result = _unified_gateway_result(provider, token, request.GET)
    except Exception:
        status, result = 503, "بررسی پرداخت فعلاً در دسترس نیست. کمی بعد دوباره تلاش کنید."
    response = render(
        request,
        "orders/zibal_return.html",
        {"result": result, "bot_username": bot_username},
        status=status,
    )
    response["Referrer-Policy"] = "no-referrer"
    response["X-Robots-Tag"] = "noindex, nofollow"
    return response
