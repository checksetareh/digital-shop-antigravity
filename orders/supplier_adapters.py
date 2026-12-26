"""Extensible upstream supplier / external Telegram bot resell API adapter registry and built-in connectors."""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
import ipaddress
import json
import ssl
from typing import Literal
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import BaseHandler, HTTPSHandler, Request, build_opener

from django.conf import settings
from django.core.exceptions import ValidationError


MAX_RESPONSE_BYTES = 512 * 1024  # 512 KiB bound against oversized upstream responses


@dataclass(frozen=True, slots=True)
class SupplierConnectionConfig:
    provider_id: int
    name: str
    adapter_key: str
    base_url: str
    api_key: str = field(repr=False)
    auth_scheme: str = "bearer"
    timeout_seconds: int = 15
    extra_config: dict = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class SupplierBalanceResult:
    ok: bool
    balance: Decimal | None = None
    currency: str = ""
    message: str = ""


@dataclass(frozen=True, slots=True)
class SupplierRemoteService:
    service_id: str
    name: str
    category: str = ""
    cost_price: Decimal | None = None
    currency: str = ""
    requires_input: bool = False
    description: str = ""


@dataclass(frozen=True, slots=True)
class SupplierOrderRequest:
    order_number: str
    idempotency_key: str
    service_id: str
    quantity: int = 1
    duration_days: int = 30
    customer_input: str = ""
    extra_params: dict = field(default_factory=dict)


SupplierOutcome = Literal["completed", "processing", "transient_error", "permanent_error"]


@dataclass(frozen=True, slots=True)
class SupplierOrderResult:
    outcome: SupplierOutcome
    remote_order_id: str = ""
    delivery_payload: str = field(default="", repr=False)
    error_reason: str = ""
    poll_after_seconds: int = 15


class _NoRedirectHandler(BaseHandler):
    """Block 3xx redirects so API credentials are never forwarded across origins."""

    def http_error_301(self, req, fp, code, msg, headers):
        raise HTTPError(req.full_url, code, "Redirect disallowed for supplier API", headers, fp)

    http_error_302 = http_error_303 = http_error_307 = http_error_308 = http_error_301


def validate_supplier_https_base_url(raw_url: str) -> str:
    """Validate and normalize an upstream supplier HTTPS base URL, blocking local/private hosts."""
    cleaned = (raw_url or "").strip().rstrip("/")
    if not cleaned:
        raise ValidationError("نشانی پایهٔ API الزامی است.")
    parsed = urlsplit(cleaned)
    if parsed.scheme.lower() != "https" or not parsed.hostname:
        raise ValidationError("نشانی پایهٔ API باید با پیشوند امن https:// و دامنهٔ معتبر ثبت شود.")
    if parsed.username or parsed.password:
        raise ValidationError("نشانی پایهٔ API نباید حاوی نام کاربری یا گذرواژه در URL باشد.")

    host = parsed.hostname.strip().lower()
    allow_private = bool(getattr(settings, "SUPPLIER_ALLOW_PRIVATE_HOSTS", False))
    if not allow_private:
        if host in {"localhost", "localhost.localdomain"} or host.endswith(".local") or host.endswith(".internal"):
            raise ValidationError("اتصال به میزبان‌های محلی (localhost / internal) مجاز نیست.")
        try:
            ip_obj = ipaddress.ip_address(host)
        except ValueError:
            ip_obj = None
        if ip_obj is not None and (
            ip_obj.is_private
            or ip_obj.is_loopback
            or ip_obj.is_link_local
            or ip_obj.is_multicast
            or ip_obj.is_reserved
            or ip_obj.is_unspecified
        ):
            raise ValidationError("اتصال مستقیم به IP خصوصی یا محلی مجاز نیست.")
    return cleaned


def _extract_by_path(data, dotted_path: str):
    cur = data
    for part in (dotted_path or "").split("."):
        if not part:
            continue
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        else:
            return None
    return cur


def _first_present(data: dict, paths: tuple[str, ...]):
    for p in paths:
        val = _extract_by_path(data, p)
        if val is not None and val != "":
            return val
    return None


def _parse_decimal(raw_val) -> Decimal | None:
    if raw_val is None or isinstance(raw_val, bool):
        return None
    text = str(raw_val).strip().replace(",", "")
    if not text:
        return None
    try:
        dec = Decimal(text)
    except InvalidOperation:
        return None
    if not dec.is_finite():
        return None
    return dec.quantize(Decimal("0.01")) if dec % 1 else dec.quantize(Decimal("1"))


def perform_supplier_http_request(
    *,
    url: str,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    json_body: dict | None = None,
    form_body: dict | None = None,
    timeout_seconds: int = 15,
) -> tuple[int, dict | list]:
    """Execute a bounded, no-redirect HTTPS request and parse JSON response."""
    validate_supplier_https_base_url(url)
    req_headers = {
        "Accept": "application/json",
        "User-Agent": "DigitalShop-SupplierConnector/1.0",
        **(headers or {}),
    }
    raw_body: bytes | None = None
    if json_body is not None:
        raw_body = json.dumps(json_body, ensure_ascii=False).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/json; charset=utf-8")
    elif form_body is not None:
        raw_body = urlencode({k: str(v) for k, v in form_body.items() if v is not None}).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/x-www-form-urlencoded; charset=utf-8")

    request = Request(url=url, data=raw_body, headers=req_headers, method=method.upper())
    opener = build_opener(HTTPSHandler(context=ssl.create_default_context()), _NoRedirectHandler())
    timeout = max(3, min(int(timeout_seconds or 15), 60))

    try:
        with opener.open(request, timeout=timeout) as resp:
            status_code = int(getattr(resp, "status", 200))
            payload_bytes = resp.read(MAX_RESPONSE_BYTES + 1)
    except HTTPError as exc:
        status_code = int(exc.code)
        try:
            payload_bytes = exc.read(MAX_RESPONSE_BYTES) if exc.fp else b"{}"
        except OSError:
            payload_bytes = b"{}"
    if len(payload_bytes) > MAX_RESPONSE_BYTES:
        raise ValueError("پاسخ سرور تأمین‌کننده بیش از حد بزرگ است.")
    decoded = payload_bytes.decode("utf-8", errors="replace").strip()
    if not decoded:
        return status_code, {}
    parsed = json.loads(decoded)
    if not isinstance(parsed, (dict, list)):
        raise ValueError("ساختار JSON پاسخ تأمین‌کننده معتبر نیست.")
    return status_code, parsed


class BaseSupplierAdapter:
    """Base contract for connecting any external Telegram bot or digital product supplier API."""

    key: str = ""
    label: str = ""
    description: str = ""
    requires_base_url: bool = True

    def build_auth_headers_and_body(self, cfg: SupplierConnectionConfig) -> tuple[dict[str, str], dict[str, str]]:
        headers: dict[str, str] = {}
        body: dict[str, str] = {}
        token = (cfg.api_key or "").strip()
        custom_headers = cfg.extra_config.get("headers")
        if isinstance(custom_headers, dict):
            for hk, hv in custom_headers.items():
                if isinstance(hk, str) and isinstance(hv, str) and hk.strip():
                    headers[hk.strip()] = hv.strip()
        if not token:
            return headers, body
        scheme = (cfg.auth_scheme or "bearer").strip().lower()
        if scheme == "bearer":
            headers["Authorization"] = f"Bearer {token}"
        elif scheme == "token_header":
            headers["Authorization"] = f"Token {token}"
        elif scheme == "x_api_key":
            header_name = str(cfg.extra_config.get("api_key_header") or "X-API-Key").strip() or "X-API-Key"
            headers[header_name] = token
        elif scheme == "body_key":
            field_name = str(cfg.extra_config.get("api_key_field") or "api_key").strip() or "api_key"
            body[field_name] = token
        return headers, body

    def check_health_and_balance(self, cfg: SupplierConnectionConfig) -> SupplierBalanceResult:
        raise NotImplementedError

    def fetch_services(self, cfg: SupplierConnectionConfig) -> list[SupplierRemoteService]:
        raise NotImplementedError

    def place_order(self, cfg: SupplierConnectionConfig, req: SupplierOrderRequest) -> SupplierOrderResult:
        raise NotImplementedError

    def check_order_status(self, cfg: SupplierConnectionConfig, remote_order_id: str) -> SupplierOrderResult:
        return SupplierOrderResult(
            outcome="permanent_error",
            remote_order_id=remote_order_id,
            error_reason="استعلام وضعیت سفارش در این آداپتور پیاده‌سازی نشده است.",
        )


_ADAPTER_REGISTRY: dict[str, BaseSupplierAdapter] = {}


def register_supplier_adapter(adapter_cls: type[BaseSupplierAdapter]) -> type[BaseSupplierAdapter]:
    instance = adapter_cls()
    if not instance.key:
        raise ValueError("Supplier adapter key must not be empty.")
    _ADAPTER_REGISTRY[instance.key] = instance
    return adapter_cls


def get_supplier_adapter(key: str) -> BaseSupplierAdapter | None:
    return _ADAPTER_REGISTRY.get((key or "").strip())


def list_supplier_adapters() -> list[BaseSupplierAdapter]:
    return list(_ADAPTER_REGISTRY.values())


def supplier_adapter_choices() -> list[tuple[str, str]]:
    return [(ad.key, ad.label) for ad in _ADAPTER_REGISTRY.values()]


def _join_endpoint(base_url: str, path: str) -> str:
    clean_base = validate_supplier_https_base_url(base_url)
    clean_path = "/" + (path or "").strip().lstrip("/")
    return clean_base + clean_path


def _format_delivery_from_payload(data: dict, custom_fields: tuple[str, ...]) -> str:
    val = _first_present(
        data,
        (
            *custom_fields,
            "delivery_payload",
            "delivery_text",
            "delivery",
            "payload",
            "credentials",
            "code",
            "license_key",
            "voucher",
            "account",
            "link",
            "config_url",
            "data.delivery_payload",
            "data.delivery_text",
            "data.payload",
            "data.credentials",
            "data.code",
            "data.account",
            "data.link",
            "result.delivery",
            "result.code",
            "result.credentials",
        ),
    )
    if val is None:
        return ""
    if isinstance(val, (dict, list)):
        if isinstance(val, dict):
            lines = [f"{k}: {v}" for k, v in val.items() if v not in (None, "")]
            return "\n".join(lines).strip()
        return "\n".join(str(item) for item in val if item not in (None, "")).strip()
    return str(val).strip()


@register_supplier_adapter
class GenericJsonRestBotAdapter(BaseSupplierAdapter):
    """
    Universal, JSON-configurable REST connector for external Telegram shop bots & license/account panels.

    Configurable via `adapter_config` JSON (all optional with sensible defaults):
      - `balance_path`: default `"/balance"` (`balance_method`: `"GET"` or `"POST"`)
      - `services_path`: default `"/services"`
      - `order_path`: default `"/orders"`
      - `status_path`: default `"/orders/{order_id}"`
      - `delivery_fields`: list of dot-paths for extracting delivery text/credentials
      - `headers`: extra static headers dict
    """

    key = "generic_json_rest"
    label = "وب‌سرویس استاندارد JSON / REST ربات‌های تلگرامی (عمومی و قابل تنظیم)"
    description = (
        "مناسب اتصال به انواع ربات‌های تلگرامی و پنل‌های فروش اکانت/لایسنس/اشتراک با خروجی JSON. "
        "مسیر Endpointها و نام فیلدها بدون نیاز به تغییر کد از بخش JSON قابل سفارشی‌سازی است."
    )
    requires_base_url = True

    def check_health_and_balance(self, cfg: SupplierConnectionConfig) -> SupplierBalanceResult:
        headers, body_auth = self.build_auth_headers_and_body(cfg)
        path = str(cfg.extra_config.get("balance_path") or "/balance")
        method = str(cfg.extra_config.get("balance_method") or ("POST" if body_auth else "GET")).upper()
        try:
            status_code, data = perform_supplier_http_request(
                url=_join_endpoint(cfg.base_url, path),
                method=method,
                headers=headers,
                json_body=body_auth if method == "POST" else None,
                timeout_seconds=cfg.timeout_seconds,
            )
        except ValidationError as exc:
            return SupplierBalanceResult(ok=False, message=" ".join(exc.messages))
        except (URLError, TimeoutError, OSError):
            return SupplierBalanceResult(ok=False, message="عدم پاسخ‌گویی یا خطای شبکه در اتصال به API تأمین‌کننده.")
        except ValueError as exc:
            return SupplierBalanceResult(ok=False, message=str(exc)[:220])

        if status_code in (401, 403):
            return SupplierBalanceResult(ok=False, message=f"خطای احراز هویت API (کد {status_code}) — کلید API را بررسی کنید.")
        if status_code >= 400 or not isinstance(data, dict):
            return SupplierBalanceResult(ok=False, message=f"پاسخ ناموفق از سرور تأمین‌کننده (کد {status_code}).")
        if data.get("ok") is False or data.get("success") is False or data.get("error"):
            err = str(data.get("error") or data.get("message") or "خطای اعلام‌شده از سمت تأمین‌کننده")[:200]
            return SupplierBalanceResult(ok=False, message=err)

        raw_bal = _first_present(
            data,
            ("balance", "credit", "wallet", "data.balance", "data.credit", "result.balance"),
        )
        currency = str(
            _first_present(data, ("currency", "unit", "data.currency", "data.unit", "result.currency")) or "تومان"
        )[:24]
        bal = _parse_decimal(raw_bal)
        msg = f"اتصال برقرار است (کد {status_code})"
        if bal is not None:
            msg = f"اتصال برقرار · موجودی: {bal:,} {currency}"
        return SupplierBalanceResult(ok=True, balance=bal, currency=currency, message=msg)

    def fetch_services(self, cfg: SupplierConnectionConfig) -> list[SupplierRemoteService]:
        headers, body_auth = self.build_auth_headers_and_body(cfg)
        path = str(cfg.extra_config.get("services_path") or "/services")
        method = str(cfg.extra_config.get("services_method") or ("POST" if body_auth else "GET")).upper()
        status_code, data = perform_supplier_http_request(
            url=_join_endpoint(cfg.base_url, path),
            method=method,
            headers=headers,
            json_body=body_auth if method == "POST" else None,
            timeout_seconds=cfg.timeout_seconds,
        )
        if status_code >= 400:
            raise ValidationError(f"دریافت فهرست سرویس‌ها از تأمین‌کننده ناموفق بود (کد {status_code}).")

        items = data
        if isinstance(data, dict):
            items = (
                data.get("services")
                or data.get("products")
                or data.get("plans")
                or data.get("items")
                or data.get("data")
                or []
            )
        if not isinstance(items, list):
            return []

        results: list[SupplierRemoteService] = []
        for row in items[:100]:
            if not isinstance(row, dict):
                continue
            sid = str(row.get("service_id") or row.get("id") or row.get("service") or row.get("code") or "").strip()
            name = str(row.get("name") or row.get("title") or sid).strip()
            if not sid:
                continue
            results.append(
                SupplierRemoteService(
                    service_id=sid[:160],
                    name=name[:160],
                    category=str(row.get("category") or "")[:100],
                    cost_price=_parse_decimal(row.get("price") or row.get("rate") or row.get("cost")),
                    currency=str(row.get("currency") or row.get("unit") or "تومان")[:24],
                    requires_input=bool(row.get("requires_input") or row.get("requires_account_info")),
                    description=str(row.get("description") or "")[:240],
                )
            )
        return results

    def _interpret_order_payload(self, status_code: int, data, extra_cfg: dict, fallback_remote_id: str = "") -> SupplierOrderResult:
        if status_code in (408, 429) or status_code >= 500:
            return SupplierOrderResult(
                outcome="transient_error",
                remote_order_id=fallback_remote_id,
                error_reason=f"خطای موقت سرور تأمین‌کننده (کد HTTP {status_code})",
            )
        if not isinstance(data, dict):
            return SupplierOrderResult(
                outcome="permanent_error",
                remote_order_id=fallback_remote_id,
                error_reason="پاسخ غیرمنتظره از API تأمین‌کننده دریافت شد.",
            )
        if status_code >= 400 or data.get("ok") is False or data.get("success") is False or data.get("error"):
            err_msg = str(data.get("error") or data.get("message") or f"رد درخواست توسط تأمین‌کننده (کد {status_code})")
            return SupplierOrderResult(
                outcome="permanent_error",
                remote_order_id=fallback_remote_id,
                error_reason=err_msg[:250],
            )

        remote_id = str(
            _first_present(
                data,
                ("order_id", "remote_order_id", "id", "order", "data.order_id", "data.id", "result.order_id"),
            )
            or fallback_remote_id
        ).strip()[:160]

        custom_fields_raw = extra_cfg.get("delivery_fields")
        custom_fields = (
            tuple(str(f).strip() for f in custom_fields_raw if str(f).strip())
            if isinstance(custom_fields_raw, list)
            else ()
        )
        delivery_text = _format_delivery_from_payload(data, custom_fields)

        raw_status = str(
            _first_present(data, ("status", "state", "data.status", "result.status")) or ""
        ).strip().lower()

        if raw_status in {"failed", "cancelled", "canceled", "rejected", "refunded", "error"}:
            reason = str(data.get("reason") or data.get("message") or f"وضعیت ناموفق نزد تأمین‌کننده: {raw_status}")
            return SupplierOrderResult(
                outcome="permanent_error",
                remote_order_id=remote_id,
                error_reason=reason[:250],
            )

        if delivery_text and raw_status not in {"pending", "processing", "queued", "in_progress"}:
            return SupplierOrderResult(
                outcome="completed",
                remote_order_id=remote_id,
                delivery_payload=delivery_text,
            )

        if raw_status in {"pending", "processing", "queued", "in_progress", "waiting"} and remote_id:
            poll_sec = int(extra_cfg.get("poll_interval_seconds") or 15)
            return SupplierOrderResult(
                outcome="processing",
                remote_order_id=remote_id,
                poll_after_seconds=max(5, min(poll_sec, 120)),
            )

        if delivery_text:
            return SupplierOrderResult(
                outcome="completed",
                remote_order_id=remote_id,
                delivery_payload=delivery_text,
            )

        if remote_id and status_code in (200, 201, 202):
            poll_sec = int(extra_cfg.get("poll_interval_seconds") or 15)
            return SupplierOrderResult(
                outcome="processing",
                remote_order_id=remote_id,
                poll_after_seconds=max(5, min(poll_sec, 120)),
            )

        return SupplierOrderResult(
            outcome="permanent_error",
            remote_order_id=remote_id,
            error_reason="پاسخ تأمین‌کننده فاقد محتوای تحویل یا شناسهٔ پیگیری سفارش بود.",
        )

    def place_order(self, cfg: SupplierConnectionConfig, req: SupplierOrderRequest) -> SupplierOrderResult:
        headers, body_auth = self.build_auth_headers_and_body(cfg)
        headers["X-Idempotency-Key"] = req.idempotency_key
        path = str(cfg.extra_config.get("order_path") or "/orders")
        payload: dict = {
            **body_auth,
            "service_id": req.service_id,
            "quantity": req.quantity,
            "duration_days": req.duration_days,
            "client_order_id": req.order_number,
            "idempotency_key": req.idempotency_key,
        }
        if req.customer_input:
            input_key = str(cfg.extra_config.get("customer_input_field") or "customer_input").strip() or "customer_input"
            payload[input_key] = req.customer_input
        if isinstance(req.extra_params, dict):
            for ek, ev in req.extra_params.items():
                if isinstance(ek, str) and ek not in payload:
                    payload[ek] = ev

        try:
            status_code, data = perform_supplier_http_request(
                url=_join_endpoint(cfg.base_url, path),
                method="POST",
                headers=headers,
                json_body=payload,
                timeout_seconds=cfg.timeout_seconds,
            )
        except ValidationError as exc:
            return SupplierOrderResult(outcome="permanent_error", error_reason=" ".join(exc.messages)[:250])
        except (URLError, TimeoutError, OSError):
            return SupplierOrderResult(
                outcome="transient_error",
                error_reason="عدم ارتباط یا پایان مهلت پاسخ API تأمین‌کننده.",
            )
        except ValueError as exc:
            return SupplierOrderResult(outcome="permanent_error", error_reason=str(exc)[:250])

        return self._interpret_order_payload(status_code, data, cfg.extra_config)

    def check_order_status(self, cfg: SupplierConnectionConfig, remote_order_id: str) -> SupplierOrderResult:
        if not remote_order_id:
            return SupplierOrderResult(outcome="permanent_error", error_reason="شناسهٔ سفارش راه دور خالی است.")
        headers, body_auth = self.build_auth_headers_and_body(cfg)
        tpl = str(cfg.extra_config.get("status_path") or "/orders/{order_id}")
        path = tpl.replace("{order_id}", remote_order_id)
        method = str(cfg.extra_config.get("status_method") or ("POST" if body_auth else "GET")).upper()
        try:
            status_code, data = perform_supplier_http_request(
                url=_join_endpoint(cfg.base_url, path),
                method=method,
                headers=headers,
                json_body={**body_auth, "order_id": remote_order_id} if method == "POST" else None,
                timeout_seconds=cfg.timeout_seconds,
            )
        except (URLError, TimeoutError, OSError):
            return SupplierOrderResult(
                outcome="transient_error",
                remote_order_id=remote_order_id,
                error_reason="خطای موقت شبکه هنگام استعلام وضعیت سفارش از تأمین‌کننده.",
            )
        except (ValidationError, ValueError) as exc:
            return SupplierOrderResult(
                outcome="permanent_error",
                remote_order_id=remote_order_id,
                error_reason=str(exc)[:250],
            )

        return self._interpret_order_payload(status_code, data, cfg.extra_config, fallback_remote_id=remote_order_id)


@register_supplier_adapter
class StandardResellerApiV2Adapter(BaseSupplierAdapter):
    """
    Standard Reseller / Bot Panel API v2 connector (`action=balance`, `action=services`, `action=add`, `action=status`).
    """

    key = "reseller_api_v2"
    label = "پروتکل استاندارد نمایندگی پنل‌ها و ربات‌ها (Reseller API v2 — action=add/status)"
    description = (
        "سازگار با ربات‌ها و پنل‌های عمده‌فروشی که با پارامترهای استاندارد key و action=balance / services / add / status کار می‌کنند."
    )
    requires_base_url = True

    def _call_action(self, cfg: SupplierConnectionConfig, action: str, **params) -> tuple[int, dict | list]:
        headers, _ = self.build_auth_headers_and_body(cfg)
        form_payload = {
            "key": (cfg.api_key or "").strip(),
            "action": action,
            **params,
        }
        use_json = bool(cfg.extra_config.get("send_json", False))
        return perform_supplier_http_request(
            url=validate_supplier_https_base_url(cfg.base_url),
            method="POST",
            headers=headers,
            json_body=form_payload if use_json else None,
            form_body=None if use_json else form_payload,
            timeout_seconds=cfg.timeout_seconds,
        )

    def check_health_and_balance(self, cfg: SupplierConnectionConfig) -> SupplierBalanceResult:
        try:
            status_code, data = self._call_action(cfg, "balance")
        except ValidationError as exc:
            return SupplierBalanceResult(ok=False, message=" ".join(exc.messages))
        except (URLError, TimeoutError, OSError):
            return SupplierBalanceResult(ok=False, message="خطای شبکه در اتصال به API نمایندگی.")
        except ValueError as exc:
            return SupplierBalanceResult(ok=False, message=str(exc)[:220])

        if status_code >= 400 or not isinstance(data, dict) or data.get("error"):
            err = data.get("error") if isinstance(data, dict) else f"HTTP {status_code}"
            return SupplierBalanceResult(ok=False, message=f"خطا از پنل تأمین‌کننده: {err}"[:220])
        bal = _parse_decimal(data.get("balance"))
        currency = str(data.get("currency") or "تومان")[:24]
        msg = f"متصل · موجودی: {bal:,} {currency}" if bal is not None else "اتصال برقرار است."
        return SupplierBalanceResult(ok=True, balance=bal, currency=currency, message=msg)

    def fetch_services(self, cfg: SupplierConnectionConfig) -> list[SupplierRemoteService]:
        status_code, data = self._call_action(cfg, "services")
        if status_code >= 400 or not isinstance(data, list):
            err = data.get("error") if isinstance(data, dict) else f"HTTP {status_code}"
            raise ValidationError(f"خطا در دریافت سرویس‌ها: {err}")
        out: list[SupplierRemoteService] = []
        for row in data[:100]:
            if not isinstance(row, dict):
                continue
            sid = str(row.get("service") or row.get("id") or "").strip()
            if not sid:
                continue
            out.append(
                SupplierRemoteService(
                    service_id=sid[:160],
                    name=str(row.get("name") or sid)[:160],
                    category=str(row.get("category") or "")[:100],
                    cost_price=_parse_decimal(row.get("rate") or row.get("price")),
                    currency=str(row.get("currency") or "تومان")[:24],
                    requires_input=True,
                )
            )
        return out

    def place_order(self, cfg: SupplierConnectionConfig, req: SupplierOrderRequest) -> SupplierOrderResult:
        params: dict = {
            "service": req.service_id,
            "quantity": req.quantity,
        }
        if req.customer_input:
            params["link"] = req.customer_input
        if isinstance(req.extra_params, dict):
            params.update({k: v for k, v in req.extra_params.items() if k not in params})

        try:
            status_code, data = self._call_action(cfg, "add", **params)
        except (URLError, TimeoutError, OSError):
            return SupplierOrderResult(outcome="transient_error", error_reason="خطای ارتباط با API نمایندگی.")
        except (ValidationError, ValueError) as exc:
            return SupplierOrderResult(outcome="permanent_error", error_reason=str(exc)[:250])

        if status_code in (408, 429) or status_code >= 500:
            return SupplierOrderResult(outcome="transient_error", error_reason=f"خطای موقت سرور تأمین‌کننده ({status_code})")
        if not isinstance(data, dict) or data.get("error") or status_code >= 400:
            err = data.get("error") if isinstance(data, dict) else f"HTTP {status_code}"
            return SupplierOrderResult(outcome="permanent_error", error_reason=str(err)[:250])

        delivery_text = _format_delivery_from_payload(data, ())
        remote_id = str(data.get("order") or data.get("order_id") or "").strip()[:160]
        if delivery_text:
            return SupplierOrderResult(outcome="completed", remote_order_id=remote_id, delivery_payload=delivery_text)
        if remote_id:
            return SupplierOrderResult(outcome="processing", remote_order_id=remote_id, poll_after_seconds=15)
        return SupplierOrderResult(outcome="permanent_error", error_reason="شناسهٔ سفارش از پنل تأمین‌کننده دریافت نشد.")

    def check_order_status(self, cfg: SupplierConnectionConfig, remote_order_id: str) -> SupplierOrderResult:
        try:
            status_code, data = self._call_action(cfg, "status", order=remote_order_id)
        except (URLError, TimeoutError, OSError):
            return SupplierOrderResult(
                outcome="transient_error",
                remote_order_id=remote_order_id,
                error_reason="خطای موقت شبکه در استعلام وضعیت سفارش.",
            )
        except (ValidationError, ValueError) as exc:
            return SupplierOrderResult(
                outcome="permanent_error",
                remote_order_id=remote_order_id,
                error_reason=str(exc)[:250],
            )
        if status_code >= 500:
            return SupplierOrderResult(outcome="transient_error", remote_order_id=remote_order_id, error_reason="خطای سرور تأمین‌کننده")
        if not isinstance(data, dict) or data.get("error"):
            err = data.get("error") if isinstance(data, dict) else f"HTTP {status_code}"
            return SupplierOrderResult(outcome="permanent_error", remote_order_id=remote_order_id, error_reason=str(err)[:250])

        st = str(data.get("status") or "").strip().lower()
        if st in {"completed", "complete", "success", "delivered"}:
            payload = _format_delivery_from_payload(data, ()) or (
                f"✅ سفارش شما با شناسهٔ پیگیری {remote_order_id} با موفقیت تکمیل و فعال شد."
            )
            return SupplierOrderResult(outcome="completed", remote_order_id=remote_order_id, delivery_payload=payload)
        if st in {"canceled", "cancelled", "refunded", "failed", "partial"}:
            return SupplierOrderResult(
                outcome="permanent_error",
                remote_order_id=remote_order_id,
                error_reason=f"سفارش نزد تأمین‌کننده در وضعیت {st} قرار گرفت.",
            )
        return SupplierOrderResult(outcome="processing", remote_order_id=remote_order_id, poll_after_seconds=15)


@register_supplier_adapter
class SandboxSimulatorAdapter(BaseSupplierAdapter):
    """Offline self-contained simulator for testing supplier resell workflows in Web & Telegram."""

    key = "sandbox_simulator"
    label = "شبیه‌ساز آزمایشی داخلی (تست کامل فروش مجدد بدون نیاز به سرور خارجی)"
    description = (
        "برای تست فوری جریان خرید، استعلام موجودی، دریافت کاتالوگ سرویس‌ها و رفتار Fallback در پنل وب و ربات بدون اتصال به اینترنت."
    )
    requires_base_url = False

    def check_health_and_balance(self, cfg: SupplierConnectionConfig) -> SupplierBalanceResult:
        if cfg.extra_config.get("simulate_mode") == "auth_error":
            return SupplierBalanceResult(ok=False, message="خطای شبیه‌سازی‌شدهٔ کلید API نامعتبر.")
        bal = Decimal(str(cfg.extra_config.get("simulated_balance", "5000000")))
        return SupplierBalanceResult(
            ok=True,
            balance=bal,
            currency="تومان",
            message=f"شبیه‌ساز آماده است · موجودی آزمایشی: {bal:,} تومان",
        )

    def fetch_services(self, cfg: SupplierConnectionConfig) -> list[SupplierRemoteService]:
        return [
            SupplierRemoteService(
                service_id="SIM-LICENSE-30D",
                name="لایسنس ۳۰ روزه فوری (تحویل آنی کد)",
                category="لایسنس‌های خودکار",
                cost_price=Decimal("140000"),
                currency="تومان",
                requires_input=False,
                description="تحویل آنی کد لایسنس از ربات تأمین‌کننده آزمایشی",
            ),
            SupplierRemoteService(
                service_id="SIM-EMAIL-UPGRADE-30D",
                name="ارتقای اکانت روی ایمیل مشتری (با ورودی مشتری)",
                category="اکانت‌های شخصی",
                cost_price=Decimal("210000"),
                currency="تومان",
                requires_input=True,
                description="دریافت ایمیل از مشتری و ارسال به ربات تأمین‌کننده",
            ),
        ]

    def place_order(self, cfg: SupplierConnectionConfig, req: SupplierOrderRequest) -> SupplierOrderResult:
        mode = str(cfg.extra_config.get("simulate_mode") or req.extra_params.get("simulate_mode") or "instant")
        if mode == "permanent_error":
            return SupplierOrderResult(
                outcome="permanent_error",
                error_reason="موجودی حساب نزد ربات تأمین‌کنندهٔ آزمایشی کافی نیست.",
            )
        if mode == "transient_error":
            return SupplierOrderResult(
                outcome="transient_error",
                error_reason="اختلال موقت شبکه در ارتباط با ربات تأمین‌کنندهٔ آزمایشی.",
            )
        remote_id = f"SIM-{req.order_number[:10].upper()}"
        if mode == "delayed":
            return SupplierOrderResult(outcome="processing", remote_order_id=remote_id, poll_after_seconds=5)

        target_line = f"\nاکانت فعال‌شده: {req.customer_input}" if req.customer_input else ""
        if req.quantity > 1:
            codes = "\n".join(
                f"VIP-{req.service_id}-{req.order_number[:8].upper()}-{idx:02d}"
                for idx in range(1, req.quantity + 1)
            )
            code_text = f"{codes}{target_line}"
        else:
            code_text = f"کد/اطلاعات تحویلی تأمین‌کننده: VIP-{req.service_id}-{req.order_number[:8].upper()}{target_line}"
        return SupplierOrderResult(
            outcome="completed",
            remote_order_id=remote_id,
            delivery_payload=code_text,
        )

    def check_order_status(self, cfg: SupplierConnectionConfig, remote_order_id: str) -> SupplierOrderResult:
        return SupplierOrderResult(
            outcome="completed",
            remote_order_id=remote_order_id,
            delivery_payload=f"تحویل نهایی پس از آماده‌سازی تأمین‌کننده · کد پیگیری: {remote_order_id}",
        )
