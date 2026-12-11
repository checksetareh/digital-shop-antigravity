"""Prepare a private sandbox checkout at the final plan selection."""

from dataclasses import dataclass, replace
from datetime import datetime

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.db import connections
from django.utils import timezone

from orders.models import Order, PaymentAttempt
from orders.zibal import ZibalSandboxAdapter, bot_checkout_state, bot_checkout_status, start_bot_checkout
from .catalog import HOME, _message, _number, _positive_integer, render_zibal_notice


PREFIX = "catalog:zibal:"
STATUS = PREFIX + "status:"
EXPIRED = "این دکمه دیگر معتبر نیست. از ویترین دوباره پلن آزمایشی را باز کنید."
PRIVATE = "این گزینه فقط در گفت‌وگوی خصوصی ربات آزمایشی برای آزمایش‌کنندهٔ مجاز در دسترس است."


def summary_notice(menu, notice):
    return replace(menu, text=_message(menu.text, notice))


def _order_status(attempt, url):
    order = attempt.order
    expired = order.status == Order.Status.EXPIRED or (
        order.status == Order.Status.PENDING and order.reserved_until and order.reserved_until <= timezone.now()
    )
    if attempt.status in (PaymentAttempt.Status.REVIEW, PaymentAttempt.Status.CREATED):
        state = "در حال بررسی · مهلت رزرو به پایان رسیده است." if expired else "در حال بررسی"
    elif expired:
        state = "مهلت رزرو به پایان رسیده است."
    elif order.status == Order.Status.CANCELLED:
        state = "سفارش لغو شده است."
    elif attempt.status == PaymentAttempt.Status.FAILED:
        state = "درخواست پرداخت رد شده است."
    elif order.status == Order.Status.CONFIRMED and attempt.status == PaymentAttempt.Status.CONFIRMED:
        state = "پرداخت تأیید شده است."
    else:
        state = "در انتظار پرداخت" if url else "در حال بررسی"
    return f"شمارهٔ سفارش · {order.number}\nوضعیت · {state}"


def enabled_for(bot_id, telegram_id):
    if (not settings.ZIBAL_SANDBOX_ENABLED or bot_id != settings.ZIBAL_SANDBOX_BOT_ID
            or telegram_id not in settings.ZIBAL_SANDBOX_TESTER_IDS):
        return False
    try:
        ZibalSandboxAdapter().require_participant(telegram_id, settings.ZIBAL_SANDBOX_PLAN_ID)
    except (ImproperlyConfigured, ValidationError):
        return False
    return True


@dataclass(frozen=True)
class SandboxMenu:
    bot_id: int
    telegram_id: int
    message_id: int
    message_date: datetime

    @property
    def key(self):
        return f"store-zibal:summary:{self.bot_id}:{self.telegram_id}:{self.message_id}"

    def prepare(self, menu):
        selection = menu.selection
        back = selection.back
        try:
            ZibalSandboxAdapter().require_participant(self.telegram_id, selection.plan_id)
            # Keep this message tied to its order even if the customer later starts another purchase.
            saved = cache.get(self.key)
            attempt = bot_checkout_status(telegram_id=self.telegram_id, plan_id=selection.plan_id,
                                          order_id=saved[0]) if saved else None
            if attempt is None:
                generation, attempt = bot_checkout_state(telegram_id=self.telegram_id, plan_id=selection.plan_id,
                                                         menu_date=self.message_date)
                if attempt is None:
                    if selection.price != selection.quoted_price:
                        return menu
                    attempt = start_bot_checkout(telegram_id=self.telegram_id, plan_id=selection.plan_id,
                                                 generation=generation, quoted_price=selection.quoted_price,
                                                 menu_date=self.message_date)
            cache.set(self.key, (attempt.order_id, back), 3600)
            url = ZibalSandboxAdapter().checkout_url(attempt, telegram_id=self.telegram_id)
            if not url:
                return summary_notice(menu, _order_status(attempt, url))
            order = attempt.order
            if order.amount != selection.price:
                menu = summary_notice(menu, f"مبلغ قابل پرداخت این رزرو · {_number(order.amount)} {order.unit}")
            rows = [*menu.markup.inline_keyboard, [InlineKeyboardButton(text="💳 پرداخت آزمایشی زیبال", url=url)]]
            return replace(menu, markup=InlineKeyboardMarkup(inline_keyboard=rows))
        except ValidationError as exc:
            return summary_notice(menu, " ".join(exc.messages))
        except ImproperlyConfigured:
            return menu
        finally:
            connections.close_all()

    def status(self, data):
        # Older messages may contain a create button. Only status callbacks may read an order here.
        order_id = _positive_integer(data[len(STATUS):]) if data.startswith(STATUS) else None
        if not order_id:
            return render_zibal_notice(EXPIRED)
        saved = cache.get(self.key)
        back = saved[1] if saved and saved[0] == order_id else HOME
        try:
            attempt = bot_checkout_status(telegram_id=self.telegram_id, plan_id=settings.ZIBAL_SANDBOX_PLAN_ID,
                                          order_id=order_id)
            if not attempt:
                return render_zibal_notice(EXPIRED, back)
            url = ZibalSandboxAdapter().checkout_url(attempt, telegram_id=self.telegram_id)
            return render_zibal_notice(_order_status(attempt, url), back)
        except (ImproperlyConfigured, ValidationError):
            return render_zibal_notice(PRIVATE, back)
        finally:
            connections.close_all()
