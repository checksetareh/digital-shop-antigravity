import json

from django.conf import settings
from django.db import transaction
from django.http import (
    HttpResponseBadRequest,
    HttpResponseForbidden,
    HttpResponseNotAllowed,
    HttpResponseNotFound,
    JsonResponse,
)
from django.shortcuts import render
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_exempt

from config.operations import observe
from config.zibal_sandbox import require_sandbox
from .crypto_gateways import (
    adapter_for_crypto_attempt,
    has_applied_usd_topup_credit,
    reconcile_crypto_wallet_topup,
    verify_ccpayment_webhook_signature,
    verify_cryptobot_webhook_signature,
)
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


MAX_WEBHOOK_BODY_BYTES = 64 * 1024


def _reconcile_crypto_reference(provider: str, provider_reference: str) -> None:
    ref = (provider_reference or "").strip()
    if not ref or len(ref) > 160:
        return
    attempt = (
        PaymentAttempt.objects.select_related("order")
        .filter(provider=provider, provider_reference=ref)
        .order_by("-pk")
        .first()
    )
    if attempt is not None:
        if not has_applied_verification(attempt):
            reconcile_attempt(attempt_id=attempt.pk, adapter=adapter_for_crypto_attempt(attempt))
        return

    topup = WalletTopUp.objects.filter(provider=provider, provider_reference=ref).order_by("-pk").first()
    if topup is not None and not has_applied_usd_topup_credit(topup):
        reconcile_crypto_wallet_topup(topup_id=topup.pk)


@csrf_exempt
@transaction.non_atomic_requests
@never_cache
def cryptobot_webhook(request):
    """HMAC-SHA256 verified Telegram @CryptoBot webhook endpoint (`/payments/webhook/cryptobot/`)."""
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])
    raw_body = request.body
    if not raw_body or len(raw_body) > MAX_WEBHOOK_BODY_BYTES:
        return HttpResponseBadRequest("Invalid payload size")
    sig = request.headers.get("Crypto-Pay-API-Signature", "")
    if not verify_cryptobot_webhook_signature(raw_body=raw_body, signature_header=sig):
        return HttpResponseForbidden("Invalid signature")
    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return HttpResponseBadRequest("Invalid JSON")
    if not isinstance(payload, dict):
        return HttpResponseBadRequest("Invalid JSON object")

    inv_obj = payload.get("payload")
    if isinstance(inv_obj, dict):
        inv_id = str(inv_obj.get("invoice_id") or "").strip()
        if inv_id:
            with observe("payment.webhook.cryptobot"):
                _reconcile_crypto_reference("cryptobot", inv_id)
    return JsonResponse({"ok": True})


@csrf_exempt
@transaction.non_atomic_requests
@never_cache
def ccpayment_webhook(request):
    """HMAC-SHA256 verified CCPayment v2 webhook endpoint (`/payments/webhook/ccpayment/`)."""
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])
    raw_body = request.body
    if not raw_body or len(raw_body) > MAX_WEBHOOK_BODY_BYTES:
        return HttpResponseBadRequest("Invalid payload size")
    ok = verify_ccpayment_webhook_signature(
        raw_body=raw_body,
        app_id_header=request.headers.get("App-Id", ""),
        timestamp_header=request.headers.get("App-Timestamp", ""),
        sign_header=request.headers.get("Sign", ""),
    )
    if not ok:
        return HttpResponseForbidden("Invalid signature")
    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return HttpResponseBadRequest("Invalid JSON")
    if not isinstance(payload, dict):
        return HttpResponseBadRequest("Invalid JSON object")

    inner = (
        payload.get("msg")
        if isinstance(payload.get("msg"), dict)
        else (payload.get("data") if isinstance(payload.get("data"), dict) else payload)
    )
    rec_id = str(inner.get("recordId") or inner.get("orderId") or "").strip()
    if rec_id:
        with observe("payment.webhook.ccpayment"):
            _reconcile_crypto_reference("ccpayment", rec_id)
    return JsonResponse({"msg": "success"})
