"""Telegram transport for the storefront and private customer account."""

import asyncio
from contextlib import nullcontext
from functools import partial
from io import BytesIO
from pathlib import Path
from secrets import randbelow

from dataclasses import replace

from aiogram import Dispatcher, F
from aiogram.dispatcher.event.bases import UNHANDLED
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InlineQuery,
    Message,
    MessageEntity,
    PreCheckoutQuery,
    ReplyKeyboardRemove,
    User,
)
from aiogram.types.update import UpdateTypeLookupError
from asgiref.sync import sync_to_async
from django.conf import settings
from django.core.cache import cache
from django.db import close_old_connections, connections

from config.operations import logger, observe
from catalog.selectors import get_storefront_config, normalize_product_search
from orders.bot_permissions import (
    ROLE_PERMISSION_DENIED_NOTICE,
    SCOPE_ANY_STAFF,
    SCOPE_C2C_REVIEW,
    SCOPE_COUPONS,
    SCOPE_MANUAL_FULFILL,
    SCOPE_STOCK,
    SCOPE_SUPER,
    SCOPE_TICKETS,
    has_bot_permission,
)
from orders.delivery import request_redelivery
from orders.loyalty import bind_customer_referrer_from_start
from orders.security_guards import check_bot_user_rate_limit
from orders.services import get_credit_balance, get_or_update_customer
from orders.vip import get_customer_ban_notice_by_telegram_id

from .catalog import (
    ACCOUNT, CATEGORY_SELECTION_PREFIX, CatalogMenu, HOME, MAX_OBJECT_ID, PURCHASES, RESEND_PREFIX,
    RESULTS, SEARCH, SEARCH_FROM, SEARCH_SELECTION_PREFIX, _shorten, _text_length, expired_search,
    parse_redelivery, render_account, render_menu, render_purchases, search_back, search_prompt, search_results,
)
from .menu_threads import MenuThreads
from . import (
    admin_alerts,
    admin_broadcast,
    admin_bulk,
    admin_crypto,
    admin_faq,
    admin_features,
    admin_joins,
    admin_manual_orders,
    admin_panel,
    admin_security,
    admin_stock_catalog,
    admin_suppliers,
    admin_users_vip,
    alert_worker,
    bot_commands,
    broadcast_worker,
    card_to_card_bot,
    customer_input_checkout,
    deep_links,
    delivery_worker,
    discount_checkout,
    forced_join,
    gateway_checkout,
    loyalty_bot,
    phone_verification_bot,
    quantity_checkout,
    renewals_bot,
    supplier_worker,
    support_tickets,
    support_worker,
    terms_checkout,
    waitlist_bot,
    wallet_checkout,
    wallet_topup,
    zibal_checkout,
)


UNAVAILABLE_MESSAGE = "این پیام در دسترس نیست. برای باز کردن ویترین /start را بفرستید."
PRIVATE_ACCOUNT_NOTICE = "حساب من را در گفت‌وگوی خصوصی خودتان با ربات باز کنید."
PRIVATE_SEARCH_NOTICE = "برای جست‌وجو، ویترین را در گفت‌وگوی خصوصی ربات باز کن."
SEARCH_TTL = 3600
CHECKOUT_PROGRESS_DELAY = 1.0
_BOT_USERNAME_CACHE: dict[int, str] = {}


def _purchase_callback(data: str) -> bool:
    return data == PURCHASES or data.startswith(PURCHASES + ":")


async def read_menu(
    data,
    *,
    threads,
    chat_id,
    owner=None,
    search=None,
    wallet_context=None,
    coupon_input_args=None,
    quantity_input_args=None,
    customer_account_input_args=None,
    topup_input_args=None,
    ticket_input_args=None,
    admin_alert_input_args=None,
    admin_join_input_args=None,
    admin_loyalty_input_args=None,
    admin_broadcast_input_args=None,
    admin_manual_input_args=None,
    admin_supplier_input_args=None,
    admin_users_vip_input_args=None,
    admin_bulk_input_args=None,
):
    return await threads.run(
        chat_id,
        _read_menu,
        data,
        owner=owner,
        search=search,
        wallet_context=wallet_context,
        coupon_input_args=coupon_input_args,
        quantity_input_args=quantity_input_args,
        customer_account_input_args=customer_account_input_args,
        topup_input_args=topup_input_args,
        ticket_input_args=ticket_input_args,
        admin_alert_input_args=admin_alert_input_args,
        admin_join_input_args=admin_join_input_args,
        admin_loyalty_input_args=admin_loyalty_input_args,
        admin_broadcast_input_args=admin_broadcast_input_args,
        admin_manual_input_args=admin_manual_input_args,
        admin_supplier_input_args=admin_supplier_input_args,
        admin_users_vip_input_args=admin_users_vip_input_args,
        admin_bulk_input_args=admin_bulk_input_args,
    )


def _decorate_private_summary(menu, *, user, bot_id, message_id, summary_callback, flash_notice=""):
    if menu.selection is not None and not menu.selection.is_purchasable:
        return waitlist_bot.decorate_out_of_stock_summary(
            menu,
            user=user,
            bot_id=bot_id,
            message_id=message_id,
            summary_callback=summary_callback,
            flash_notice=flash_notice,
        )
    menu, quantity = quantity_checkout.decorate_summary_with_quantity(
        menu,
        user=user,
        bot_id=bot_id,
        message_id=message_id,
        summary_callback=summary_callback,
        flash_notice=flash_notice,
    )
    gross_price = (
        menu.selection.price * quantity
        if menu.selection is not None and menu.selection.is_purchasable
        else 0
    )
    vip_quote = (
        discount_checkout.get_vip_quote_for_telegram_user(user.id, gross_price)
        if menu.selection is not None and menu.selection.is_purchasable and gross_price > 0
        else None
    )
    menu, discount_quote = discount_checkout.decorate_summary_with_discount(
        menu,
        user=user,
        bot_id=bot_id,
        message_id=message_id,
        summary_callback=summary_callback,
        quantity=quantity,
    )
    menu, ready_for_payment = customer_input_checkout.decorate_summary_with_customer_input(
        menu,
        user=user,
        bot_id=bot_id,
        message_id=message_id,
        summary_callback=summary_callback,
    )
    if not ready_for_payment:
        return menu
    menu, terms_ready = terms_checkout.decorate_summary_with_terms(
        menu,
        user=user,
        bot_id=bot_id,
        message_id=message_id,
        summary_callback=summary_callback,
    )
    if not terms_ready:
        return menu
    menu = wallet_checkout.attach_wallet_option(
        menu,
        user=user,
        bot_id=bot_id,
        message_id=message_id,
        summary_callback=summary_callback,
        quantity=quantity,
        discount_quote=discount_quote,
        vip_quote=vip_quote,
    )
    return gateway_checkout.attach_gateway_options(
        menu,
        user=user,
        bot_id=bot_id,
        message_id=message_id,
        summary_callback=summary_callback,
        quantity=quantity,
        discount_quote=discount_quote,
        vip_quote=vip_quote,
    )


def _read_menu(
    data: str,
    *,
    owner: User | None = None,
    search=None,
    wallet_context=None,
    coupon_input_args=None,
    quantity_input_args=None,
    customer_account_input_args=None,
    topup_input_args=None,
    ticket_input_args=None,
    admin_alert_input_args=None,
    admin_join_input_args=None,
    admin_loyalty_input_args=None,
    admin_broadcast_input_args=None,
    admin_manual_input_args=None,
    admin_supplier_input_args=None,
    admin_users_vip_input_args=None,
    admin_bulk_input_args=None,
):
    # The polling worker doesn't pass through Django's HTTP connection lifecycle.
    close_old_connections()
    try:
        if search is not None:
            return search_results(*search)
        if data == "__bot_security_command__" and owner is not None:
            if not has_bot_permission(owner.id, SCOPE_SUPER):
                return None
            return admin_security.render_admin_security_hub()
        if data == "__bot_crypto_command__" and owner is not None:
            if not has_bot_permission(owner.id, SCOPE_SUPER):
                return None
            return admin_crypto.render_admin_crypto_hub()
        if data == "__bot_faq_command__" and owner is not None:
            if not has_bot_permission(owner.id, SCOPE_SUPER):
                return None
            return admin_faq.render_admin_faq_hub()
        if data == "__bot_operators_command__" and owner is not None:
            if not has_bot_permission(owner.id, SCOPE_SUPER):
                return None
            return admin_security.render_admin_operators_hub(viewer_telegram_id=owner.id)
        if data == "__bot_stock_command__" and owner is not None:
            if not has_bot_permission(owner.id, SCOPE_STOCK):
                return None
            return admin_stock_catalog.render_admin_stock_hub()
        if data == "__bot_coupons_command__" and owner is not None:
            if not has_bot_permission(owner.id, SCOPE_COUPONS):
                return None
            return admin_stock_catalog.render_admin_coupons_hub()
        if data == "__bot_phone_command__" and owner is not None:
            if not has_bot_permission(owner.id, SCOPE_SUPER):
                return None
            return phone_verification_bot.render_admin_phone_verification_hub()
        if data == "__bot_features_command__" and owner is not None:
            if not has_bot_permission(owner.id, SCOPE_SUPER):
                return None
            return admin_features.render_admin_features_hub()
        if data == "__bot_renewals_command__" and owner is not None:
            if not has_bot_permission(owner.id, SCOPE_SUPER):
                return None
            return renewals_bot.render_admin_renewals_hub()
        if data == "__bot_backup_command__" and owner is not None:
            if not has_bot_permission(owner.id, SCOPE_SUPER):
                return None
            return admin_features.render_admin_backup_hub(include_live_health=True)
        if data == "__bot_cards_command__" and owner is not None:
            if not has_bot_permission(owner.id, SCOPE_C2C_REVIEW):
                return None
            return card_to_card_bot.render_admin_c2c_hub(
                can_manage_cards=has_bot_permission(owner.id, SCOPE_SUPER)
            )
        if data == "__bot_bulk_command__" and owner is not None:
            if not has_bot_permission(owner.id, SCOPE_STOCK):
                return None
            return admin_bulk.render_admin_bulk_hub()
        if admin_bulk_input_args is not None:
            raw_text, pending_state, user, bot_id, chat_id = admin_bulk_input_args
            if not has_bot_permission(user.id, SCOPE_STOCK):
                admin_bulk.clear_pending_input(bot_id, chat_id)
                return None
            return admin_bulk.apply_typed_admin_bulk_input(
                raw_text,
                pending_state=pending_state,
                bot_id=bot_id,
                chat_id=chat_id,
            )
        if data == "__bot_vip_command__" and owner is not None:
            if not has_bot_permission(owner.id, SCOPE_SUPER):
                return None
            return admin_users_vip.render_vip_settings_hub()
        if data == "__bot_users_command__" and owner is not None:
            if not has_bot_permission(owner.id, SCOPE_SUPER):
                return None
            return admin_users_vip.render_users_admin_hub()
        if admin_users_vip_input_args is not None:
            raw_text, pending_state, user, bot_id, chat_id = admin_users_vip_input_args
            if not has_bot_permission(user.id, SCOPE_SUPER):
                admin_users_vip.clear_pending_input(bot_id, chat_id)
                return None
            return admin_users_vip.apply_typed_admin_users_vip_input(
                raw_text,
                pending_state=pending_state,
                bot_id=bot_id,
                chat_id=chat_id,
            )
        if data == "__bot_admin_command__" and owner is not None:
            if not admin_panel.is_authorized_bot_admin(owner.id, scope=SCOPE_ANY_STAFF):
                return None
            return admin_panel.render_bot_admin_panel(viewer_telegram_id=owner.id)
        if data == "__bot_alerts_command__" and owner is not None:
            if not has_bot_permission(owner.id, SCOPE_SUPER):
                return None
            return admin_alerts.render_admin_alerts_panel()
        if data == "__bot_joins_command__" and owner is not None:
            if not has_bot_permission(owner.id, SCOPE_SUPER):
                return None
            return admin_joins.render_admin_joins_panel()
        if data == "__bot_loyalty_command__" and owner is not None:
            if not has_bot_permission(owner.id, SCOPE_SUPER):
                return None
            return loyalty_bot.render_admin_loyalty_panel()
        if data == "__bot_broadcast_command__" and owner is not None:
            if not has_bot_permission(owner.id, SCOPE_SUPER):
                return None
            return admin_broadcast.render_admin_broadcast_hub()
        if data == "__bot_manual_command__" and owner is not None:
            if not has_bot_permission(owner.id, SCOPE_MANUAL_FULFILL):
                return None
            return admin_manual_orders.render_manual_admin_hub(
                can_create_plans=has_bot_permission(owner.id, SCOPE_STOCK)
            )
        if data == "__bot_suppliers_command__" and owner is not None:
            if not has_bot_permission(owner.id, SCOPE_STOCK):
                return None
            return admin_suppliers.render_suppliers_hub()
        if admin_supplier_input_args is not None:
            raw_text, pending_state, user, bot_id, chat_id = admin_supplier_input_args
            if not has_bot_permission(user.id, SCOPE_STOCK):
                admin_suppliers.clear_all_state(bot_id, chat_id)
                return None
            return admin_suppliers.apply_typed_admin_supplier_input(
                raw_text,
                pending_state=pending_state,
                bot_id=bot_id,
                chat_id=chat_id,
            )
        if admin_manual_input_args is not None:
            raw_text, pending_state, user, bot_id, chat_id = admin_manual_input_args
            mode_str = str(pending_state[0])
            req_scope = SCOPE_MANUAL_FULFILL if mode_str.startswith(("deliver:", "refund:")) else SCOPE_STOCK
            if not has_bot_permission(user.id, req_scope):
                admin_manual_orders.clear_all_state(bot_id, chat_id)
                return None
            return admin_manual_orders.apply_typed_admin_manual_input(
                raw_text,
                pending_state=pending_state,
                bot_id=bot_id,
                chat_id=chat_id,
            )
        if admin_loyalty_input_args is not None:
            raw_text, pending_state, user, bot_id, chat_id = admin_loyalty_input_args
            if not has_bot_permission(user.id, SCOPE_SUPER):
                loyalty_bot.clear_pending_input(bot_id, chat_id)
                return None
            return loyalty_bot.apply_typed_admin_loyalty_input(
                raw_text,
                pending_state=pending_state,
                bot_id=bot_id,
                chat_id=chat_id,
            )
        if admin_broadcast_input_args is not None:
            raw_text, pending_state, user, bot_id, chat_id = admin_broadcast_input_args
            if not has_bot_permission(user.id, SCOPE_SUPER):
                admin_broadcast.clear_all_state(bot_id, chat_id)
                return None
            return admin_broadcast.apply_typed_admin_broadcast_input(
                raw_text,
                pending_state=pending_state,
                bot_id=bot_id,
                chat_id=chat_id,
            )
        if data == "__bot_joins_diag__" and wallet_context is not None:
            user, bot_id, _msg_id, diag_notice = wallet_context
            if not has_bot_permission(user.id, SCOPE_SUPER):
                return None
            admin_joins.clear_pending_input(bot_id, user.id)
            return admin_joins.render_admin_joins_panel(notice=diag_notice)
        if admin_join_input_args is not None:
            raw_text, pending_state, user, bot_id, chat_id = admin_join_input_args
            if not has_bot_permission(user.id, SCOPE_SUPER):
                admin_joins.clear_pending_input(bot_id, chat_id)
                return None
            return admin_joins.apply_typed_admin_join_input(
                raw_text,
                pending_state=pending_state,
                bot_id=bot_id,
                chat_id=chat_id,
            )
        if data == "__bind_group_alerts__" and wallet_context is not None:
            user, _, _, target_meta = wallet_context
            if not has_bot_permission(user.id, SCOPE_SUPER):
                return None
            group_chat_id, group_title = target_meta
            return admin_alerts.bind_group_from_command_sync(
                chat_id=group_chat_id, chat_title=group_title,
            )
        if admin_alert_input_args is not None:
            raw_text, pending_state, user, bot_id, chat_id = admin_alert_input_args
            if not has_bot_permission(user.id, SCOPE_SUPER):
                admin_alerts.clear_pending_input(bot_id, chat_id)
                return None
            return admin_alerts.apply_typed_admin_alert_input(
                raw_text,
                pending_state=pending_state,
                bot_id=bot_id,
                chat_id=chat_id,
            )
        if data == "__bot_report_command__" and owner is not None:
            if not has_bot_permission(owner.id, SCOPE_SUPER):
                return None
            return admin_panel.render_bot_financial_report("30d")
        if data == "__bot_tickets_command__" and owner is not None:
            if not has_bot_permission(owner.id, SCOPE_TICKETS):
                return None
            return support_tickets.render_admin_tickets_list(filter_mode="open", page_num=1)
        if data == "__support_command__" and owner is not None:
            customer = get_or_update_customer(
                telegram_id=owner.id, display_name=owner.full_name, username=owner.username,
            )
            return support_tickets.render_customer_tickets_hub(customer, page_num=1)
        if data == "__wallet_command__" and owner is not None:
            customer = get_or_update_customer(
                telegram_id=owner.id, display_name=owner.full_name, username=owner.username,
            )
            return render_account(customer, get_credit_balance(customer))
        if data == "__invite_command__" and wallet_context is not None:
            user, _bot_id, _msg_id, bot_uname = wallet_context
            customer = get_or_update_customer(
                telegram_id=user.id, display_name=user.full_name, username=user.username,
            )
            return loyalty_bot.render_customer_referral_hub(customer, bot_username=bot_uname or "")
        if data == loyalty_bot.CUSTOMER_REF_OPEN and wallet_context is not None:
            user, _bot_id, _msg_id, bot_uname = wallet_context
            customer = get_or_update_customer(
                telegram_id=user.id, display_name=user.full_name, username=user.username,
            )
            return loyalty_bot.render_customer_referral_hub(customer, bot_username=bot_uname or "")
        if data.startswith(admin_panel.PREFIX) and wallet_context is not None:
            user, bot_id, message_id, _ = wallet_context
            return admin_panel.handle_bot_admin_callback(
                data,
                telegram_id=user.id,
                bot_id=bot_id,
                chat_id=user.id,
                message_id=message_id,
            )
        if ticket_input_args is not None:
            raw_text, pending_state, user, bot_id, chat_id = ticket_input_args
            return support_tickets.apply_typed_ticket_message(
                raw_text,
                pending_state=pending_state,
                user=user,
                bot_id=bot_id,
                chat_id=chat_id,
                is_admin=has_bot_permission(user.id, SCOPE_TICKETS),
            )
        if data.startswith(admin_security.BUYER_OPEN_RES_PREFIX) and wallet_context is not None:
            user, _bot_id, _message_id, _ = wallet_context
            return admin_security.handle_buyer_open_reservations_callback(data, user=user)
        if data.startswith(support_tickets.PREFIX) and wallet_context is not None:
            user, bot_id, message_id, _ = wallet_context
            return support_tickets.handle_customer_ticket_callback(
                data,
                user=user,
                bot_id=bot_id,
                chat_id=user.id,
                message_id=message_id,
            )
        if topup_input_args is not None:
            raw_text, user, bot_id, chat_id, target_msg_id, back_cb = topup_input_args
            return wallet_topup.apply_typed_topup_amount(
                raw_text,
                user=user,
                bot_id=bot_id,
                chat_id=chat_id,
                target_message_id=target_msg_id,
                back_callback=back_cb,
            )
        if data.startswith(wallet_topup.PREFIX) and wallet_context is not None:
            user, bot_id, message_id, _ = wallet_context
            return wallet_topup.handle_topup_menu_callback(
                data,
                user=user,
                bot_id=bot_id,
                chat_id=user.id,
                message_id=message_id,
            )
        if data.startswith(wallet_topup.USD_PREFIX) and wallet_context is not None:
            user, bot_id, message_id, _ = wallet_context
            return wallet_topup.handle_usd_topup_menu_callback(
                data,
                user=user,
                bot_id=bot_id,
                chat_id=user.id,
                message_id=message_id,
            )
        if quantity_input_args is not None:
            raw_text, user, bot_id, chat_id, target_msg_id, plan_id, summary_cb = quantity_input_args
            menu, applied_cb, flash = quantity_checkout.apply_typed_quantity(
                raw_text,
                user=user,
                bot_id=bot_id,
                chat_id=chat_id,
                target_message_id=target_msg_id,
                plan_id=plan_id,
                summary_callback=summary_cb,
            )
            if applied_cb is not None and menu.selection is not None:
                return _decorate_private_summary(
                    menu,
                    user=user,
                    bot_id=bot_id,
                    message_id=target_msg_id,
                    summary_callback=applied_cb,
                    flash_notice=flash,
                )
            return menu
        if data.startswith(quantity_checkout.PREFIX) and wallet_context is not None:
            user, bot_id, message_id, _ = wallet_context
            menu, redecorate_cb, flash = quantity_checkout.handle_quantity_callback(
                data,
                user=user,
                bot_id=bot_id,
                chat_id=user.id,
                message_id=message_id,
            )
            if redecorate_cb is not None and menu.selection is not None:
                return _decorate_private_summary(
                    menu,
                    user=user,
                    bot_id=bot_id,
                    message_id=message_id,
                    summary_callback=redecorate_cb,
                    flash_notice=flash,
                )
            return menu
        if coupon_input_args is not None:
            raw_text, user, bot_id, chat_id, target_msg_id, plan_id, summary_cb = coupon_input_args
            menu, applied_cb, flash = discount_checkout.apply_typed_coupon(
                raw_text,
                user=user,
                bot_id=bot_id,
                chat_id=chat_id,
                target_message_id=target_msg_id,
                plan_id=plan_id,
                summary_callback=summary_cb,
            )
            if applied_cb is not None and menu.selection is not None:
                return _decorate_private_summary(
                    menu,
                    user=user,
                    bot_id=bot_id,
                    message_id=target_msg_id,
                    summary_callback=applied_cb,
                    flash_notice=flash,
                )
            return menu
        if customer_account_input_args is not None:
            raw_text, user, bot_id, chat_id, target_msg_id, plan_id, summary_cb = customer_account_input_args
            menu, saved_cb, flash = customer_input_checkout.apply_typed_customer_input(
                raw_text,
                user=user,
                bot_id=bot_id,
                chat_id=chat_id,
                target_message_id=target_msg_id,
                plan_id=plan_id,
                summary_callback=summary_cb,
            )
            if saved_cb is not None and menu.selection is not None:
                return _decorate_private_summary(
                    menu,
                    user=user,
                    bot_id=bot_id,
                    message_id=target_msg_id,
                    summary_callback=saved_cb,
                    flash_notice=flash,
                )
            return menu
        if data.startswith(customer_input_checkout.PREFIX) and wallet_context is not None:
            user, bot_id, message_id, _ = wallet_context
            return customer_input_checkout.handle_customer_input_callback(
                data,
                user=user,
                bot_id=bot_id,
                chat_id=user.id,
                message_id=message_id,
            )
        if data.startswith(terms_checkout.PREFIX) and wallet_context is not None:
            user, bot_id, message_id, _ = wallet_context
            menu, redecorate_cb, flash = terms_checkout.handle_terms_callback(
                data,
                user=user,
                bot_id=bot_id,
                message_id=message_id,
            )
            if redecorate_cb is not None and menu.selection is not None:
                return _decorate_private_summary(
                    menu,
                    user=user,
                    bot_id=bot_id,
                    message_id=message_id,
                    summary_callback=redecorate_cb,
                    flash_notice=flash,
                )
            return menu
        if data.startswith(discount_checkout.PREFIX) and wallet_context is not None:
            user, bot_id, message_id, _ = wallet_context
            menu, redecorate_cb = discount_checkout.handle_discount_callback(
                data,
                user=user,
                bot_id=bot_id,
                chat_id=user.id,
                message_id=message_id,
            )
            if redecorate_cb is not None and menu.selection is not None:
                return _decorate_private_summary(
                    menu,
                    user=user,
                    bot_id=bot_id,
                    message_id=message_id,
                    summary_callback=redecorate_cb,
                    flash_notice="کد تخفیف حذف شد.",
                )
            return menu
        if data.startswith(wallet_checkout.PREFIX) and wallet_context is not None:
            user, bot_id, message_id, button_present = wallet_context
            return wallet_checkout.handle_wallet_callback(
                data,
                user=user,
                bot_id=bot_id,
                message_id=message_id,
                button_present=button_present,
            )
        if data.startswith(waitlist_bot.PREFIX) and wallet_context is not None:
            user, bot_id, message_id, _ = wallet_context
            summary_cb, flash = waitlist_bot.handle_waitlist_callback(
                data,
                user=user,
                bot_id=bot_id,
                message_id=message_id,
            )
            base_menu = render_menu(summary_cb)
            if base_menu.selection is not None:
                return _decorate_private_summary(
                    base_menu,
                    user=user,
                    bot_id=bot_id,
                    message_id=message_id,
                    summary_callback=summary_cb,
                    flash_notice=flash,
                )
            return base_menu
        if data.startswith(renewals_bot.BUYER_RENEW_PREFIX) and wallet_context is not None:
            user, bot_id, message_id, _ = wallet_context
            plan_cb, flash, fallback_menu = renewals_bot.prepare_buyer_one_click_renewal(
                data,
                user=user,
                bot_id=bot_id,
                message_id=message_id,
            )
            if fallback_menu is not None:
                return fallback_menu
            base_menu = render_menu(plan_cb)
            if base_menu.selection is not None:
                return _decorate_private_summary(
                    base_menu,
                    user=user,
                    bot_id=bot_id,
                    message_id=message_id,
                    summary_callback=plan_cb,
                    flash_notice=flash,
                )
            return base_menu
        loaded_customer = None
        if owner is not None:
            loaded_customer = customer = get_or_update_customer(
                telegram_id=owner.id, display_name=owner.full_name, username=owner.username,
            )
            if data == ACCOUNT:
                return render_account(customer, get_credit_balance(customer))
            if _purchase_callback(data):
                notice = ""
                if data.startswith(RESEND_PREFIX):
                    selection = parse_redelivery(data)
                    if selection:
                        order_id, page, attempt = selection
                        if request_redelivery(customer=customer, order_id=order_id, expected_attempts=attempt):
                            notice = "درخواست دریافت دوباره ثبت شد."
                        data = f"{PURCHASES}:detail:{order_id}:{page}"
                return render_purchases(customer, data, notice=notice)
        menu = render_menu(data)
        admin_viewer_id = owner.id if owner is not None else (wallet_context[0].id if wallet_context is not None else None)
        if data == HOME and admin_viewer_id is not None and admin_panel.is_authorized_bot_admin(
            admin_viewer_id, customer=loaded_customer,
        ):
            admin_btn = InlineKeyboardButton(text="⚙️ پنل مدیریت درگاه‌ها", callback_data=admin_panel.OPEN_PANEL)
            rows = [*menu.markup.inline_keyboard, [admin_btn]]
            menu = replace(menu, markup=InlineKeyboardMarkup(inline_keyboard=rows))
        if wallet_context is not None and menu.selection is not None:
            user, bot_id, message_id, _ = wallet_context
            menu = _decorate_private_summary(
                menu,
                user=user,
                bot_id=bot_id,
                message_id=message_id,
                summary_callback=data,
            )
        return menu
    finally:
        close_old_connections()


def _own_private_chat(message: Message, user: User | None) -> bool:
    return user is not None and message.chat.type == "private" and message.chat.id == user.id


async def _observe_handler(handler, event, data):
    message = event.message if isinstance(event, CallbackQuery) else event
    # Inline-only callbacks are acknowledged without a catalog read.
    chat_id = message.chat.id if message is not None else event.from_user.id
    data["menu_reader"] = partial(read_menu, threads=data["menu_threads"], chat_id=chat_id)
    if data["handler"].callback is search_input:
        operation = "bot.search"
    elif data["handler"].callback is coupon_input:
        operation = "bot.discount"
    elif data["handler"].callback in (customer_account_input, quantity_text_input):
        operation = "bot.selection"
    elif data["handler"].callback in (c2c_buyer_photo_input, c2c_buyer_text_input):
        operation = "bot.c2c_receipt"
    elif data["handler"].callback in (buyer_contact_verification_input, buyer_phone_text_guard_input):
        operation = "bot.phone_verification"
    elif data["handler"].callback in (topup_amount_input, usd_topup_amount_input):
        operation = "bot.wallet_topup"
    elif data["handler"].callback in (ticket_text_input, support_command):
        operation = "bot.support"
    elif data["handler"].callback in (wallet_command, invite_command):
        operation = "bot.account"
    elif data["handler"].callback in (
        admin_command,
        report_command,
        admin_tickets_command,
        alerts_command,
        joins_command,
        loyalty_admin_command,
        broadcast_admin_command,
        manual_admin_command,
        suppliers_admin_command,
        vip_admin_command,
        users_admin_command,
        bulk_admin_command,
        cards_admin_command,
        stock_admin_command,
        coupons_admin_command,
        phone_admin_command,
        bind_alerts_command,
        admin_alert_text_input,
        admin_join_text_input,
        admin_loyalty_text_input,
        admin_broadcast_text_input,
        admin_manual_text_input,
        admin_supplier_text_input,
        admin_users_vip_text_input,
        admin_bulk_text_input,
        admin_c2c_text_input,
        admin_stock_text_input,
        admin_stock_document_input,
        admin_stock_photo_input,
        admin_phone_text_input,
        security_admin_command,
        operators_admin_command,
        admin_security_text_input,
        crypto_admin_command,
        admin_crypto_text_input,
    ):
        operation = "bot.admin"
    elif data["handler"].callback is handle_successful_payment:
        operation = "bot.stars_paid"
    else:
        operation = "bot.start"
    if isinstance(event, CallbackQuery):
        callback = event.data or ""
        if _purchase_callback(callback):
            operation = "bot.purchases"
        elif callback in (ACCOUNT, loyalty_bot.CUSTOMER_REF_OPEN):
            operation = "bot.account"
        elif callback.startswith((SEARCH, RESULTS)):
            operation = "bot.search"
        elif callback == HOME:
            operation = "bot.home"
        elif callback.startswith(admin_panel.PREFIX):
            operation = "bot.admin"
        elif callback.startswith(forced_join.JOIN_PREFIX):
            operation = "bot.forced_join"
        elif callback.startswith(support_tickets.PREFIX):
            operation = "bot.support"
        elif callback.startswith((wallet_topup.PREFIX, wallet_topup.USD_PREFIX)):
            operation = "bot.wallet_topup"
        elif callback.startswith(gateway_checkout.PREFIX):
            operation = "bot.gateway"
        elif callback.startswith(card_to_card_bot.C2C_PREFIX):
            operation = "bot.c2c"
        elif callback.startswith(phone_verification_bot.BUYER_PV_PREFIX):
            operation = "bot.phone_verification"
        elif callback.startswith(discount_checkout.PREFIX):
            operation = "bot.discount"
        elif callback.startswith((
            customer_input_checkout.PREFIX,
            quantity_checkout.PREFIX,
            terms_checkout.PREFIX,
            waitlist_bot.PREFIX,
            admin_security.BUYER_OPEN_RES_PREFIX,
        )):
            operation = "bot.selection"
        elif callback.startswith(wallet_checkout.PREFIX):
            operation = "bot.wallet"
        elif callback.startswith(zibal_checkout.PREFIX):
            operation = "bot.zibal"
        elif callback.startswith(("catalog:P", "catalog:S", "catalog:product:", "catalog:plan:", CATEGORY_SELECTION_PREFIX)):
            operation = "bot.selection"
        else:
            operation = "bot.catalog"
    if isinstance(event, Message):
        if _own_private_chat(event, event.from_user) and not getattr(event, "successful_payment", None):
            is_staff_cmd = bool(
                event.text
                and (
                    event.text.strip() == bot_commands.BTN_ADMIN
                    or event.text.strip().split()[0].lower().split("@")[0]
                    in {
                        "/admin",
                        "/panel",
                        "/crypto",
                        "/security",
                        "/maintenance",
                        "/operators",
                        "/features",
                        "/ux",
                        "/stock",
                        "/catalog",
                        "/coupons",
                        "/discounts",
                        "/cards",
                        "/c2c",
                        "/tickets",
                        "/manual",
                        "/suppliers",
                        "/resell",
                        "/bulk",
                        "/report",
                        "/stats",
                        "/backup",
                        "/renewals",
                        "/vip",
                        "/users",
                        "/broadcast",
                        "/alerts",
                        "/joins",
                        "/channels",
                        "/loyalty",
                        "/phone",
                        "/antifraud",
                    }
                )
            )
            allowed, retry_after, maint_menu = await asyncio.to_thread(
                _evaluate_front_door_guards_sync,
                bot_id=event.bot.id,
                telegram_id=event.from_user.id,
                check_maintenance=not is_staff_cmd,
            )
            if not allowed:
                await event.answer(
                    f"⏳ تعداد درخواست‌های شما بیش از حد مجاز است. لطفاً {retry_after} ثانیه صبر کنید.",
                    parse_mode=None,
                )
                return None
            if maint_menu is not None:
                _clear_all_pending_inputs(event)
                await event.answer(
                    maint_menu.text,
                    entities=maint_menu.entities,
                    reply_markup=maint_menu.markup,
                    parse_mode=None,
                )
                return None
    elif isinstance(event, CallbackQuery):
        cb_data = event.data or ""
        skip_maint = cb_data.startswith(
            (
                admin_panel.PREFIX,
                card_to_card_bot.ADMIN_C2C_PREFIX,
                gateway_checkout.CHECK_PREFIX,
                wallet_topup.CHECK_PREFIX,
                wallet_topup.USD_CHECK_PREFIX,
                card_to_card_bot.C2C_CHECK_PREFIX,
                zibal_checkout.PREFIX,
            )
        )
        allowed, retry_after, maint_menu = await asyncio.to_thread(
            _evaluate_front_door_guards_sync,
            bot_id=event.bot.id,
            telegram_id=event.from_user.id,
            check_maintenance=not skip_maint,
        )
        if not allowed:
            await _safe_answer_callback(
                event,
                text=f"⏳ لطفاً کمی آهسته‌تر کلیک کنید ({retry_after} ثانیه صبر نمایید).",
                show_alert=True,
            )
            return None
        if maint_menu is not None:
            if isinstance(event.message, Message) and _own_private_chat(event.message, event.from_user):
                _clear_all_pending_inputs_for_chat(event.bot.id, event.message.chat.id)
                await _safe_answer_callback(
                    event,
                    text="🛠️ فروشگاه موقتاً در حالت بروزرسانی و تعمیرات است.",
                    show_alert=True,
                )
                await _edit_menu(event.bot, event.message.chat.id, event.message.message_id, maint_menu)
            else:
                await _safe_answer_callback(
                    event,
                    text="🛠️ فروشگاه موقتاً در حالت بروزرسانی و تعمیرات است.",
                    show_alert=True,
                )
            return None
    with observe(operation):
        return await handler(event, data)


def _clear_all_pending_inputs_for_chat(bot_id: int, chat_id: int) -> None:
    cache.delete(f"store-search:{bot_id}:{chat_id}:input")
    discount_checkout.clear_pending_input(bot_id, chat_id)
    quantity_checkout.clear_pending_input(bot_id, chat_id)
    customer_input_checkout.clear_pending_input(bot_id, chat_id)
    wallet_topup.clear_pending_input(bot_id, chat_id)
    support_tickets.clear_pending_input(bot_id, chat_id)
    admin_alerts.clear_pending_input(bot_id, chat_id)
    admin_joins.clear_pending_input(bot_id, chat_id)
    loyalty_bot.clear_pending_input(bot_id, chat_id)
    admin_broadcast.clear_pending_input(bot_id, chat_id)
    admin_manual_orders.clear_pending_input(bot_id, chat_id)
    admin_suppliers.clear_pending_input(bot_id, chat_id)
    admin_users_vip.clear_pending_input(bot_id, chat_id)
    admin_bulk.clear_pending_input(bot_id, chat_id)
    card_to_card_bot.clear_pending_buyer_receipt(bot_id, chat_id)
    card_to_card_bot.clear_pending_admin_input(bot_id, chat_id)
    admin_stock_catalog.clear_pending_input(bot_id, chat_id)
    phone_verification_bot.clear_pending_buyer_phone(bot_id, chat_id)
    phone_verification_bot.clear_pending_admin_phone_input(bot_id, chat_id)
    renewals_bot.clear_pending_admin_renewal_input(bot_id, chat_id)
    admin_features.clear_pending_admin_backup_input(bot_id, chat_id)
    admin_security.clear_pending_admin_security_input(bot_id, chat_id)
    admin_crypto.clear_pending_admin_crypto_input(bot_id, chat_id)
    admin_faq.clear_pending_admin_faq_input(bot_id, chat_id)


def _clear_all_pending_inputs(message: Message) -> None:
    _clear_all_pending_inputs_for_chat(message.bot.id, message.chat.id)


def _run_db_thread_clean(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    finally:
        connections.close_all()


def _check_is_bot_admin_sync(telegram_id: int, scope: str = SCOPE_ANY_STAFF) -> bool:
    try:
        return admin_panel.is_authorized_bot_admin(telegram_id, scope=scope)
    finally:
        connections.close_all()


async def _is_bot_admin_async(telegram_id: int, *, scope: str = SCOPE_ANY_STAFF) -> bool:
    if telegram_id in settings.BOT_ADMIN_IDS:
        return True
    return await asyncio.to_thread(_check_is_bot_admin_sync, telegram_id, scope)


def _evaluate_front_door_guards_sync(*, bot_id: int, telegram_id: int, check_maintenance: bool) -> tuple[bool, int, CatalogMenu | None]:
    """Check 10-second rate limit and maintenance mode in a single DB thread hop. Staff are always exempt."""
    try:
        cfg = get_storefront_config()
        allowed, retry_after = check_bot_user_rate_limit(bot_id=bot_id, telegram_id=telegram_id, cfg=cfg)
        if not allowed:
            return False, retry_after, None
        if check_maintenance and cfg.maintenance_mode_enabled and not has_bot_permission(telegram_id, SCOPE_ANY_STAFF):
            return True, 0, admin_security.render_maintenance_gate_menu(
                message_text=cfg.maintenance_message,
                support_url=cfg.support_url,
            )
        return True, 0, None
    finally:
        connections.close_all()


def _check_ban_notice_sync(telegram_id: int) -> str:
    try:
        return get_customer_ban_notice_by_telegram_id(telegram_id)
    finally:
        connections.close_all()


async def _get_ban_notice_async(telegram_id: int) -> str:
    if telegram_id in settings.BOT_ADMIN_IDS:
        return ""
    return await asyncio.to_thread(_check_ban_notice_sync, telegram_id)


async def _enforce_not_banned_for_message(message: Message) -> bool:
    if not _own_private_chat(message, message.from_user):
        return True
    ban_text = await _get_ban_notice_async(message.from_user.id)
    if not ban_text:
        return True
    _clear_all_pending_inputs(message)
    await message.answer(ban_text, parse_mode=None)
    return False


async def _enforce_private_join_gate_for_message(message: Message, *, resume_key: str = "home") -> bool:
    if not _own_private_chat(message, message.from_user):
        return True
    if not await _enforce_not_banned_for_message(message):
        return False
    evaluation = await forced_join.evaluate_user_forced_join(message.bot, message.from_user.id)
    if evaluation.passed:
        return True
    _clear_all_pending_inputs(message)
    is_admin = await _is_bot_admin_async(message.from_user.id)
    gate_menu = forced_join.render_forced_join_gate(
        evaluation,
        resume_key=resume_key,
        is_admin=is_admin,
    )
    await message.answer(gate_menu.text, entities=gate_menu.entities, reply_markup=gate_menu.markup, parse_mode=None)
    return False


def _bind_referrer_sync(user: User, ref_code: str) -> None:
    try:
        bind_customer_referrer_from_start(
            telegram_id=user.id,
            display_name=user.full_name,
            username=user.username,
            raw_ref_code=ref_code,
        )
    finally:
        connections.close_all()


async def _resolve_bot_username(bot) -> str:
    if settings.TELEGRAM_BOT_USERNAME:
        return settings.TELEGRAM_BOT_USERNAME
    cached = _BOT_USERNAME_CACHE.get(bot.id)
    if cached is not None:
        return cached
    try:
        identity = await bot.me()
        uname = (identity.username or "").strip().lstrip("@")
    except Exception:
        uname = ""
    _BOT_USERNAME_CACHE[bot.id] = uname
    return uname


def _resolve_persistent_kb_for_start_sync(telegram_id: int):
    try:
        is_adm = admin_panel.is_authorized_bot_admin(telegram_id)
        return bot_commands.build_persistent_main_keyboard(is_admin=is_adm)
    finally:
        connections.close_all()


def _persistent_kb_active_key(bot_id: int, chat_id: int) -> str:
    return f"store-persistent-kb:{bot_id}:{chat_id}"


async def _send_catalog_menu_message(bot, chat_id: int, menu: CatalogMenu, *, user: User | None = None, summary_callback: str = ""):
    """Send a CatalogMenu (either text or product banner photo), re-decorating if message_id-bound checkout buttons exist."""
    target_photo = getattr(menu, "photo", None)
    if target_photo is not None:
        caption, cap_entities = _prepare_photo_caption(menu.text, menu.entities)
        try:
            photo_arg, was_local_upload = await _resolve_banner_photo_input(bot.id, target_photo)
            sent = await bot.send_photo(
                chat_id=chat_id,
                photo=photo_arg,
                caption=caption,
                caption_entities=cap_entities,
                reply_markup=menu.markup,
                parse_mode=None,
            )
            if was_local_upload and getattr(sent, "photo", None):
                cache.set(
                    _uploaded_banner_fid_key(bot.id, target_photo.cache_token),
                    sent.photo[-1].file_id,
                    86400,
                )
            cache.set(_photo_msg_key(bot.id, chat_id, sent.message_id), target_photo.cache_token, PHOTO_STATE_TTL)
            if user is not None and summary_callback and menu.selection is not None:
                cache.set(gateway_checkout._back_key(bot.id, user.id, sent.message_id), summary_callback, 3600)
                cache.set(wallet_checkout._back_key(bot.id, user.id, sent.message_id), summary_callback, 3600)
            return sent
        except (TelegramBadRequest, OSError):
            logger.warning("event=bot.product_banner outcome=fallback_text product_id=%s", target_photo.product_id)

    sent_txt = await bot.send_message(
        chat_id=chat_id,
        text=menu.text,
        entities=menu.entities,
        reply_markup=menu.markup,
        parse_mode=None,
    )
    if user is not None and summary_callback and menu.selection is not None:
        cache.set(gateway_checkout._back_key(bot.id, user.id, sent_txt.message_id), summary_callback, 3600)
        cache.set(wallet_checkout._back_key(bot.id, user.id, sent_txt.message_id), summary_callback, 3600)
    return sent_txt


async def start(message: Message, menu_reader):
    owner = message.from_user if _own_private_chat(message, message.from_user) else None
    dl = deep_links.parse_start_deep_link(message.text)
    if owner:
        if not await _enforce_not_banned_for_message(message):
            return
        if dl.referral_code:
            await asyncio.to_thread(_bind_referrer_sync, owner, dl.referral_code)
        if not await _enforce_private_join_gate_for_message(message, resume_key=dl.forced_join_resume_key):
            return
        _clear_all_pending_inputs(message)
        kb = await asyncio.to_thread(_resolve_persistent_kb_for_start_sync, owner.id)
        kb_cache_key = _persistent_kb_active_key(message.bot.id, message.chat.id)
        if kb is not None:
            cache.set(kb_cache_key, True, 86400 * 14)
            await message.answer("⌨️ منوی دسترسی سریع فروشگاه فعال است.", reply_markup=kb, parse_mode=None)
        elif cache.get(kb_cache_key):
            cache.delete(kb_cache_key)
            await message.answer(
                "منوی ثابت پایین بسته شد.",
                reply_markup=ReplyKeyboardRemove(remove_keyboard=True),
                parse_mode=None,
            )
        if dl.target_kind != "home":
            target_cb, fallback_notice = await asyncio.to_thread(
                _run_db_thread_clean,
                deep_links.resolve_deep_link_catalog_callback_sync,
                dl,
            )
            if target_cb != HOME:
                menu = await menu_reader(
                    target_cb,
                    wallet_context=(owner, message.bot.id, message.message_id, True),
                )
                await _send_catalog_menu_message(
                    message.bot,
                    message.chat.id,
                    menu,
                    user=owner,
                    summary_callback=target_cb,
                )
                return
            if fallback_notice:
                await message.answer(fallback_notice, parse_mode=None)
    menu = await menu_reader(HOME, owner=owner)
    await message.answer(menu.text, entities=menu.entities, reply_markup=menu.markup, parse_mode=None)


async def invite_command(message: Message, menu_reader):
    if not _own_private_chat(message, message.from_user):
        await message.answer(PRIVATE_ACCOUNT_NOTICE, parse_mode=None)
        return
    if not await _enforce_private_join_gate_for_message(message, resume_key="invite"):
        return
    _clear_all_pending_inputs(message)
    bot_uname = await _resolve_bot_username(message.bot)
    menu = await menu_reader(
        "__invite_command__",
        wallet_context=(message.from_user, message.bot.id, message.message_id, bot_uname),
    )
    await message.answer(menu.text, entities=menu.entities, reply_markup=menu.markup, parse_mode=None)


async def wallet_command(message: Message, menu_reader):
    if not _own_private_chat(message, message.from_user):
        await message.answer(PRIVATE_ACCOUNT_NOTICE, parse_mode=None)
        return
    if not await _enforce_private_join_gate_for_message(message, resume_key="wallet"):
        return
    _clear_all_pending_inputs(message)
    menu = await menu_reader("__wallet_command__", owner=message.from_user)
    await message.answer(menu.text, entities=menu.entities, reply_markup=menu.markup, parse_mode=None)


async def support_command(message: Message, menu_reader):
    if not _own_private_chat(message, message.from_user):
        await message.answer(support_tickets.PRIVATE_NOTICE, parse_mode=None)
        return
    if not await _enforce_private_join_gate_for_message(message, resume_key="support"):
        return
    _clear_all_pending_inputs(message)
    menu = await menu_reader("__support_command__", owner=message.from_user)
    await message.answer(menu.text, entities=menu.entities, reply_markup=menu.markup, parse_mode=None)


async def admin_command(message: Message, menu_reader):
    if not _own_private_chat(message, message.from_user):
        return
    _clear_all_pending_inputs(message)
    menu = await menu_reader("__bot_admin_command__", owner=message.from_user)
    if menu is None:
        await message.answer(admin_panel.DENIED_NOTICE, parse_mode=None)
        return
    await message.answer(menu.text, entities=menu.entities, reply_markup=menu.markup, parse_mode=None)


async def report_command(message: Message, menu_reader):
    if not _own_private_chat(message, message.from_user):
        return
    _clear_all_pending_inputs(message)
    menu = await menu_reader("__bot_report_command__", owner=message.from_user)
    if menu is None:
        await message.answer(admin_panel.DENIED_NOTICE, parse_mode=None)
        return
    await message.answer(menu.text, entities=menu.entities, reply_markup=menu.markup, parse_mode=None)


async def admin_tickets_command(message: Message, menu_reader):
    if not _own_private_chat(message, message.from_user):
        return
    _clear_all_pending_inputs(message)
    menu = await menu_reader("__bot_tickets_command__", owner=message.from_user)
    if menu is None:
        await message.answer(admin_panel.DENIED_NOTICE, parse_mode=None)
        return
    await message.answer(menu.text, entities=menu.entities, reply_markup=menu.markup, parse_mode=None)


async def alerts_command(message: Message, menu_reader):
    if not _own_private_chat(message, message.from_user):
        return
    _clear_all_pending_inputs(message)
    menu = await menu_reader("__bot_alerts_command__", owner=message.from_user)
    if menu is None:
        await message.answer(admin_panel.DENIED_NOTICE, parse_mode=None)
        return
    await message.answer(menu.text, entities=menu.entities, reply_markup=menu.markup, parse_mode=None)


async def joins_command(message: Message, menu_reader):
    if not _own_private_chat(message, message.from_user):
        return
    _clear_all_pending_inputs(message)
    menu = await menu_reader("__bot_joins_command__", owner=message.from_user)
    if menu is None:
        await message.answer(admin_panel.DENIED_NOTICE, parse_mode=None)
        return
    await message.answer(menu.text, entities=menu.entities, reply_markup=menu.markup, parse_mode=None)


async def loyalty_admin_command(message: Message, menu_reader):
    if not _own_private_chat(message, message.from_user):
        return
    _clear_all_pending_inputs(message)
    menu = await menu_reader("__bot_loyalty_command__", owner=message.from_user)
    if menu is None:
        await message.answer(admin_panel.DENIED_NOTICE, parse_mode=None)
        return
    await message.answer(menu.text, entities=menu.entities, reply_markup=menu.markup, parse_mode=None)


async def broadcast_admin_command(message: Message, menu_reader):
    if not _own_private_chat(message, message.from_user):
        return
    _clear_all_pending_inputs(message)
    menu = await menu_reader("__bot_broadcast_command__", owner=message.from_user)
    if menu is None:
        await message.answer(admin_panel.DENIED_NOTICE, parse_mode=None)
        return
    await message.answer(menu.text, entities=menu.entities, reply_markup=menu.markup, parse_mode=None)


async def manual_admin_command(message: Message, menu_reader):
    if not _own_private_chat(message, message.from_user):
        return
    _clear_all_pending_inputs(message)
    menu = await menu_reader("__bot_manual_command__", owner=message.from_user)
    if menu is None:
        await message.answer(admin_panel.DENIED_NOTICE, parse_mode=None)
        return
    await message.answer(menu.text, entities=menu.entities, reply_markup=menu.markup, parse_mode=None)


async def suppliers_admin_command(message: Message, menu_reader):
    if not _own_private_chat(message, message.from_user):
        return
    _clear_all_pending_inputs(message)
    menu = await menu_reader("__bot_suppliers_command__", owner=message.from_user)
    if menu is None:
        await message.answer(admin_panel.DENIED_NOTICE, parse_mode=None)
        return
    await message.answer(menu.text, entities=menu.entities, reply_markup=menu.markup, parse_mode=None)


async def vip_admin_command(message: Message, menu_reader):
    if not _own_private_chat(message, message.from_user):
        return
    _clear_all_pending_inputs(message)
    menu = await menu_reader("__bot_vip_command__", owner=message.from_user)
    if menu is None:
        await message.answer(admin_panel.DENIED_NOTICE, parse_mode=None)
        return
    await message.answer(menu.text, entities=menu.entities, reply_markup=menu.markup, parse_mode=None)


async def users_admin_command(message: Message, menu_reader):
    if not _own_private_chat(message, message.from_user):
        return
    _clear_all_pending_inputs(message)
    menu = await menu_reader("__bot_users_command__", owner=message.from_user)
    if menu is None:
        await message.answer(admin_panel.DENIED_NOTICE, parse_mode=None)
        return
    await message.answer(menu.text, entities=menu.entities, reply_markup=menu.markup, parse_mode=None)


async def bulk_admin_command(message: Message, menu_reader):
    if not _own_private_chat(message, message.from_user):
        return
    _clear_all_pending_inputs(message)
    menu = await menu_reader("__bot_bulk_command__", owner=message.from_user)
    if menu is None:
        await message.answer(admin_panel.DENIED_NOTICE, parse_mode=None)
        return
    await message.answer(menu.text, entities=menu.entities, reply_markup=menu.markup, parse_mode=None)


async def cards_admin_command(message: Message, menu_reader):
    if not _own_private_chat(message, message.from_user):
        return
    _clear_all_pending_inputs(message)
    menu = await menu_reader("__bot_cards_command__", owner=message.from_user)
    if menu is None:
        await message.answer(admin_panel.DENIED_NOTICE, parse_mode=None)
        return
    await message.answer(menu.text, entities=menu.entities, reply_markup=menu.markup, parse_mode=None)


async def stock_admin_command(message: Message, menu_reader):
    if not _own_private_chat(message, message.from_user):
        return
    _clear_all_pending_inputs(message)
    menu = await menu_reader("__bot_stock_command__", owner=message.from_user)
    if menu is None:
        await message.answer(admin_panel.DENIED_NOTICE, parse_mode=None)
        return
    await message.answer(menu.text, entities=menu.entities, reply_markup=menu.markup, parse_mode=None)


async def coupons_admin_command(message: Message, menu_reader):
    if not _own_private_chat(message, message.from_user):
        return
    _clear_all_pending_inputs(message)
    menu = await menu_reader("__bot_coupons_command__", owner=message.from_user)
    if menu is None:
        await message.answer(admin_panel.DENIED_NOTICE, parse_mode=None)
        return
    await message.answer(menu.text, entities=menu.entities, reply_markup=menu.markup, parse_mode=None)


async def phone_admin_command(message: Message, menu_reader):
    if not _own_private_chat(message, message.from_user):
        return
    _clear_all_pending_inputs(message)
    menu = await menu_reader("__bot_phone_command__", owner=message.from_user)
    if menu is None:
        await message.answer(admin_panel.DENIED_NOTICE, parse_mode=None)
        return
    await message.answer(menu.text, entities=menu.entities, reply_markup=menu.markup, parse_mode=None)


async def features_admin_command(message: Message, menu_reader):
    if not _own_private_chat(message, message.from_user):
        return
    _clear_all_pending_inputs(message)
    menu = await menu_reader("__bot_features_command__", owner=message.from_user)
    if menu is None:
        await message.answer(admin_panel.DENIED_NOTICE, parse_mode=None)
        return
    await message.answer(menu.text, entities=menu.entities, reply_markup=menu.markup, parse_mode=None)


async def renewals_admin_command(message: Message, menu_reader):
    if not _own_private_chat(message, message.from_user):
        return
    _clear_all_pending_inputs(message)
    menu = await menu_reader("__bot_renewals_command__", owner=message.from_user)
    if menu is None:
        await message.answer(admin_panel.DENIED_NOTICE, parse_mode=None)
        return
    await message.answer(menu.text, entities=menu.entities, reply_markup=menu.markup, parse_mode=None)


async def backup_admin_command(message: Message, menu_reader):
    if not _own_private_chat(message, message.from_user):
        return
    _clear_all_pending_inputs(message)
    menu = await menu_reader("__bot_backup_command__", owner=message.from_user)
    if menu is None:
        await message.answer(admin_panel.DENIED_NOTICE, parse_mode=None)
        return
    await message.answer(menu.text, entities=menu.entities, reply_markup=menu.markup, parse_mode=None)


async def security_admin_command(message: Message, menu_reader):
    if not _own_private_chat(message, message.from_user):
        return
    _clear_all_pending_inputs(message)
    menu = await menu_reader("__bot_security_command__", owner=message.from_user)
    if menu is None:
        await message.answer(admin_panel.DENIED_NOTICE, parse_mode=None)
        return
    await message.answer(menu.text, entities=menu.entities, reply_markup=menu.markup, parse_mode=None)


async def operators_admin_command(message: Message, menu_reader):
    if not _own_private_chat(message, message.from_user):
        return
    _clear_all_pending_inputs(message)
    menu = await menu_reader("__bot_operators_command__", owner=message.from_user)
    if menu is None:
        await message.answer(admin_panel.DENIED_NOTICE, parse_mode=None)
        return
    await message.answer(menu.text, entities=menu.entities, reply_markup=menu.markup, parse_mode=None)


async def crypto_admin_command(message: Message, menu_reader):
    if not _own_private_chat(message, message.from_user):
        return
    _clear_all_pending_inputs(message)
    menu = await menu_reader("__bot_crypto_command__", owner=message.from_user)
    if menu is None:
        await message.answer(admin_panel.DENIED_NOTICE, parse_mode=None)
        return
    await message.answer(menu.text, entities=menu.entities, reply_markup=menu.markup, parse_mode=None)


async def faq_admin_command(message: Message, menu_reader):
    if not _own_private_chat(message, message.from_user):
        return
    _clear_all_pending_inputs(message)
    menu = await menu_reader("__bot_faq_command__", owner=message.from_user)
    if menu is None:
        await message.answer(admin_panel.DENIED_NOTICE, parse_mode=None)
        return
    await message.answer(menu.text, entities=menu.entities, reply_markup=menu.markup, parse_mode=None)


async def inline_catalog_search_handler(inline_query: InlineQuery):
    with observe("bot.inline_query"):
        bot_uname = await _resolve_bot_username(inline_query.bot)
        sender_id = inline_query.from_user.id if inline_query.from_user else None
        results = await asyncio.to_thread(
            _run_db_thread_clean,
            deep_links.build_inline_query_results_sync,
            raw_query=inline_query.query or "",
            sender_telegram_id=sender_id,
            bot_username=bot_uname,
            limit=20,
        )
        await inline_query.answer(
            results=results,
            cache_time=5,
            is_personal=True,
        )


async def persistent_menu_button_handler(message: Message, menu_reader):
    if not _own_private_chat(message, message.from_user):
        return
    btn = (message.text or "").strip()
    if btn == bot_commands.BTN_ADMIN:
        await admin_command(message, menu_reader)
        return
    if btn == bot_commands.BTN_SUPPORT:
        await support_command(message, menu_reader)
        return
    if btn == bot_commands.BTN_INVITE:
        await invite_command(message, menu_reader)
        return
    if btn == bot_commands.BTN_ACCOUNT:
        await wallet_command(message, menu_reader)
        return
    if btn == bot_commands.BTN_PURCHASES:
        if not await _enforce_private_join_gate_for_message(message, resume_key="wallet"):
            return
        _clear_all_pending_inputs(message)
        menu = await menu_reader(PURCHASES, owner=message.from_user)
        await message.answer(menu.text, entities=menu.entities, reply_markup=menu.markup, parse_mode=None)
        return
    if btn == bot_commands.BTN_STOREFRONT:
        if not await _enforce_private_join_gate_for_message(message, resume_key="home"):
            return
        _clear_all_pending_inputs(message)
        menu = await menu_reader(HOME, owner=message.from_user)
        await message.answer(menu.text, entities=menu.entities, reply_markup=menu.markup, parse_mode=None)
        return


async def bind_alerts_command(message: Message, menu_reader):
    if message.from_user is None or message.from_user.is_bot:
        return
    if message.chat.type in ("group", "supergroup"):
        reply_text = await menu_reader(
            "__bind_group_alerts__",
            wallet_context=(
                message.from_user,
                message.bot.id,
                message.message_id,
                (message.chat.id, message.chat.title or ""),
            ),
        )
        if reply_text:
            await message.answer(reply_text, parse_mode=None)
        return
    if _own_private_chat(message, message.from_user):
        _clear_all_pending_inputs(message)
        menu = await menu_reader("__bot_alerts_command__", owner=message.from_user)
        if menu is None:
            await message.answer(admin_panel.DENIED_NOTICE, parse_mode=None)
            return
        await message.answer(
            "💡 برای اتصال گروه، ربات را عضو گروه تلگرام مورد نظر کنید و دستور /bind_alerts را داخل همان گروه بفرستید؛ "
            "یا از منوی زیر شناسهٔ عددی گروه را وارد نمایید:\n\n" + menu.text,
            reply_markup=menu.markup,
            parse_mode=None,
        )


async def handle_pre_checkout(query: PreCheckoutQuery):
    with observe("bot.stars_precheckout"):
        ok, error_message = await asyncio.to_thread(
            gateway_checkout.run_stars_pre_checkout_sync,
            bot_id=query.bot.id,
            telegram_user_id=query.from_user.id,
            invoice_payload=query.invoice_payload,
            currency=query.currency,
            total_amount=query.total_amount,
        )
        await query.bot.answer_pre_checkout_query(
            pre_checkout_query_id=query.id,
            ok=ok,
            error_message=error_message or None,
        )


async def handle_successful_payment(message: Message):
    if not _own_private_chat(message, message.from_user) or not message.successful_payment:
        return
    sp = message.successful_payment
    notification = await asyncio.to_thread(
        gateway_checkout.run_stars_successful_payment_sync,
        bot_id=message.bot.id,
        telegram_user_id=message.from_user.id,
        invoice_payload=sp.invoice_payload,
        currency=sp.currency,
        total_amount=sp.total_amount,
        telegram_payment_charge_id=sp.telegram_payment_charge_id,
        provider_payment_charge_id=sp.provider_payment_charge_id or "",
    )
    await message.answer(notification.text, reply_markup=notification.markup, parse_mode=None)
    await alert_worker.flush_admin_alerts(message.bot)
    await broadcast_worker.flush_customer_notifications(message.bot)
    await supplier_worker.flush_supplier_jobs(message.bot)


def _pending_key(message):
    return f"store-search:{message.bot.id}:{message.chat.id}:input"


def _results_key(message, target, token):
    return f"store-search:{message.bot.id}:{message.chat.id}:{target}:{token}"


async def pending_search(message: Message):
    if not _own_private_chat(message, message.from_user):
        return False
    pending = cache.get(_pending_key(message))
    return {"search_target": pending} if pending else False


async def search_input(message: Message, search_target, menu_reader):
    if not await _enforce_private_join_gate_for_message(message, resume_key="home"):
        return
    target, back = search_target
    term = " ".join(message.text.split())
    if not normalize_product_search(term) or len(term) > 200:
        menu = search_prompt(back, invalid=True)
    else:
        cache.delete(_pending_key(message))
        token = 1 + randbelow(MAX_OBJECT_ID)
        cache.set(_results_key(message, target, token), (term, back), SEARCH_TTL)
        menu = await menu_reader(RESULTS, search=(term, token, 1, back))
    await _edit_menu(message.bot, message.chat.id, target, menu)


async def pending_coupon(message: Message):
    if not _own_private_chat(message, message.from_user):
        return False
    pending = cache.get(discount_checkout.pending_input_key(message.bot.id, message.chat.id))
    return {"coupon_target": pending} if pending else False


async def pending_quantity_input(message: Message):
    if not _own_private_chat(message, message.from_user):
        return False
    pending = cache.get(quantity_checkout.pending_input_key(message.bot.id, message.chat.id))
    return {"qty_target": pending} if pending else False


async def quantity_text_input(message: Message, qty_target, menu_reader):
    if not await _enforce_private_join_gate_for_message(message, resume_key="home"):
        return
    target_message_id, plan_id, summary_callback = qty_target
    menu = await menu_reader(
        quantity_checkout.PREFIX,
        quantity_input_args=(
            message.text,
            message.from_user,
            message.bot.id,
            message.chat.id,
            target_message_id,
            plan_id,
            summary_callback,
        ),
    )
    await _edit_menu(message.bot, message.chat.id, target_message_id, menu)


async def coupon_input(message: Message, coupon_target, menu_reader):
    if not await _enforce_private_join_gate_for_message(message, resume_key="home"):
        return
    target_message_id, plan_id, summary_callback = coupon_target
    menu = await menu_reader(
        discount_checkout.PREFIX,
        coupon_input_args=(
            message.text,
            message.from_user,
            message.bot.id,
            message.chat.id,
            target_message_id,
            plan_id,
            summary_callback,
        ),
    )
    await _edit_menu(message.bot, message.chat.id, target_message_id, menu)


async def pending_topup_amount(message: Message):
    if not _own_private_chat(message, message.from_user):
        return False
    pending = cache.get(wallet_topup.pending_input_key(message.bot.id, message.chat.id))
    return {"topup_target": pending} if pending else False


async def topup_amount_input(message: Message, topup_target, menu_reader):
    if not await _enforce_private_join_gate_for_message(message, resume_key="wallet"):
        return
    target_message_id, back_callback = topup_target
    menu = await menu_reader(
        wallet_topup.PREFIX,
        topup_input_args=(
            message.text,
            message.from_user,
            message.bot.id,
            message.chat.id,
            target_message_id,
            back_callback,
        ),
    )
    await _edit_menu(message.bot, message.chat.id, target_message_id, menu)


async def pending_usd_topup_amount(message: Message):
    if not _own_private_chat(message, message.from_user):
        return False
    if message.text and message.text.strip().startswith("/"):
        return False
    pending = cache.get(wallet_topup.pending_usd_input_key(message.bot.id, message.chat.id))
    return {"usd_topup_target": pending} if pending else False


async def usd_topup_amount_input(message: Message, usd_topup_target):
    if not await _enforce_private_join_gate_for_message(message, resume_key="wallet"):
        return
    target_message_id, back_callback = usd_topup_target
    menu = await asyncio.to_thread(
        _run_db_thread_clean,
        wallet_topup.apply_typed_usd_topup_amount,
        message.text or "",
        user=message.from_user,
        bot_id=message.bot.id,
        chat_id=message.chat.id,
        target_message_id=target_message_id,
        back_callback=back_callback,
    )
    await _edit_menu(message.bot, message.chat.id, target_message_id, menu)


async def pending_ticket_input(message: Message):
    if not _own_private_chat(message, message.from_user):
        return False
    if message.text and message.text.strip().startswith("/"):
        return False
    pending = cache.get(support_tickets.pending_input_key(message.bot.id, message.chat.id))
    return {"ticket_target": pending} if pending else False


async def ticket_photo_input(message: Message, ticket_target):
    if not message.photo:
        return
    if ticket_target[0] != "admin_reply":
        if not await _enforce_private_join_gate_for_message(message, resume_key="support"):
            return
    target_message_id = ticket_target[1]
    photo_file_id = message.photo[-1].file_id
    caption = (message.caption or "").strip()
    is_admin = await _is_bot_admin_async(message.from_user.id, scope=SCOPE_TICKETS)
    menu = await asyncio.to_thread(
        _run_db_thread_clean,
        support_tickets.apply_photo_ticket_message,
        photo_file_id=photo_file_id,
        caption=caption,
        pending_state=ticket_target,
        user=message.from_user,
        bot_id=message.bot.id,
        chat_id=message.chat.id,
        is_admin=is_admin,
    )
    await _edit_menu(message.bot, message.chat.id, target_message_id, menu)
    await support_worker.flush_support_notifications(message.bot)


async def ticket_text_input(message: Message, ticket_target, menu_reader):
    if ticket_target[0] != "admin_reply":
        if not await _enforce_private_join_gate_for_message(message, resume_key="support"):
            return
    target_message_id = ticket_target[1]
    menu = await menu_reader(
        support_tickets.PREFIX,
        ticket_input_args=(
            message.text,
            ticket_target,
            message.from_user,
            message.bot.id,
            message.chat.id,
        ),
    )
    await _edit_menu(message.bot, message.chat.id, target_message_id, menu)
    await support_worker.flush_support_notifications(message.bot)


async def pending_admin_alert_input(message: Message):
    if not _own_private_chat(message, message.from_user):
        return False
    pending = cache.get(admin_alerts.pending_input_key(message.bot.id, message.chat.id))
    return {"alert_input_target": pending} if pending else False


async def admin_alert_text_input(message: Message, alert_input_target, menu_reader):
    target_message_id = alert_input_target[1]
    menu = await menu_reader(
        admin_alerts.ALERTS_PREFIX,
        admin_alert_input_args=(
            message.text,
            alert_input_target,
            message.from_user,
            message.bot.id,
            message.chat.id,
        ),
    )
    if menu is None:
        await message.answer(admin_panel.DENIED_NOTICE, parse_mode=None)
        return
    await _edit_menu(message.bot, message.chat.id, target_message_id, menu)


async def pending_admin_join_input(message: Message):
    if not _own_private_chat(message, message.from_user):
        return False
    pending = cache.get(admin_joins.pending_input_key(message.bot.id, message.chat.id))
    return {"join_input_target": pending} if pending else False


async def admin_join_text_input(message: Message, join_input_target, menu_reader):
    target_message_id = join_input_target[1]
    menu = await menu_reader(
        admin_joins.JOINS_PREFIX,
        admin_join_input_args=(
            message.text,
            join_input_target,
            message.from_user,
            message.bot.id,
            message.chat.id,
        ),
    )
    if menu is None:
        await message.answer(admin_panel.DENIED_NOTICE, parse_mode=None)
        return
    await _edit_menu(message.bot, message.chat.id, target_message_id, menu)


async def pending_admin_loyalty_input(message: Message):
    if not _own_private_chat(message, message.from_user):
        return False
    pending = cache.get(loyalty_bot.pending_input_key(message.bot.id, message.chat.id))
    return {"loyalty_input_target": pending} if pending else False


async def admin_loyalty_text_input(message: Message, loyalty_input_target, menu_reader):
    target_message_id = loyalty_input_target[1]
    menu = await menu_reader(
        loyalty_bot.LOYALTY_ADMIN_PREFIX,
        admin_loyalty_input_args=(
            message.text,
            loyalty_input_target,
            message.from_user,
            message.bot.id,
            message.chat.id,
        ),
    )
    if menu is None:
        await message.answer(admin_panel.DENIED_NOTICE, parse_mode=None)
        return
    await _edit_menu(message.bot, message.chat.id, target_message_id, menu)


async def pending_admin_broadcast_input(message: Message):
    if not _own_private_chat(message, message.from_user):
        return False
    pending = cache.get(admin_broadcast.pending_input_key(message.bot.id, message.chat.id))
    return {"broadcast_input_target": pending} if pending else False


async def admin_broadcast_text_input(message: Message, broadcast_input_target, menu_reader):
    target_message_id = broadcast_input_target[1]
    menu = await menu_reader(
        admin_broadcast.BROADCAST_PREFIX,
        admin_broadcast_input_args=(
            message.text,
            broadcast_input_target,
            message.from_user,
            message.bot.id,
            message.chat.id,
        ),
    )
    if menu is None:
        await message.answer(admin_panel.DENIED_NOTICE, parse_mode=None)
        return
    await _edit_menu(message.bot, message.chat.id, target_message_id, menu)


async def pending_customer_account_input(message: Message):
    if not _own_private_chat(message, message.from_user):
        return False
    pending = cache.get(customer_input_checkout.pending_input_key(message.bot.id, message.chat.id))
    return {"cust_input_target": pending} if pending else False


async def customer_account_input(message: Message, cust_input_target, menu_reader):
    if not await _enforce_private_join_gate_for_message(message, resume_key="home"):
        return
    target_message_id, plan_id, summary_callback = cust_input_target
    menu = await menu_reader(
        customer_input_checkout.PREFIX,
        customer_account_input_args=(
            message.text,
            message.from_user,
            message.bot.id,
            message.chat.id,
            target_message_id,
            plan_id,
            summary_callback,
        ),
    )
    await _edit_menu(message.bot, message.chat.id, target_message_id, menu)


async def _flush_one_delivery_safe(bot) -> None:
    try:
        await delivery_worker.process_one(bot)
    finally:
        await sync_to_async(connections.close_all)()


async def _flush_ready_deliveries_safe(bot, *, max_batch: int = 10) -> None:
    try:
        for _ in range(max_batch):
            worked = await delivery_worker.process_one(bot)
            if not worked:
                break
    finally:
        await sync_to_async(connections.close_all)()


async def pending_admin_manual_input(message: Message):
    if not _own_private_chat(message, message.from_user):
        return False
    pending = cache.get(admin_manual_orders.pending_input_key(message.bot.id, message.chat.id))
    return {"manual_input_target": pending} if pending else False


async def admin_manual_text_input(message: Message, manual_input_target, menu_reader):
    target_message_id = manual_input_target[1]
    result = await menu_reader(
        admin_manual_orders.MANUAL_ADMIN_PREFIX,
        admin_manual_input_args=(
            message.text,
            manual_input_target,
            message.from_user,
            message.bot.id,
            message.chat.id,
        ),
    )
    if result is None:
        await message.answer(admin_panel.DENIED_NOTICE, parse_mode=None)
        return
    menu, side_effect = result
    await _edit_menu(message.bot, message.chat.id, target_message_id, menu)
    if side_effect == "delivered":
        await _flush_one_delivery_safe(message.bot)
    elif side_effect == "refunded":
        await broadcast_worker.flush_customer_notifications(message.bot)


async def pending_admin_supplier_input(message: Message):
    if not _own_private_chat(message, message.from_user):
        return False
    pending = cache.get(admin_suppliers.pending_input_key(message.bot.id, message.chat.id))
    return {"supplier_input_target": pending} if pending else False


async def admin_supplier_text_input(message: Message, supplier_input_target, menu_reader):
    target_message_id = supplier_input_target[1]
    menu = await menu_reader(
        admin_suppliers.SUPPLIER_ADMIN_PREFIX,
        admin_supplier_input_args=(
            message.text,
            supplier_input_target,
            message.from_user,
            message.bot.id,
            message.chat.id,
        ),
    )
    if menu is None:
        await message.answer(admin_panel.DENIED_NOTICE, parse_mode=None)
        return
    await _edit_menu(message.bot, message.chat.id, target_message_id, menu)


async def pending_admin_users_vip_input(message: Message):
    if not _own_private_chat(message, message.from_user):
        return False
    pending = cache.get(admin_users_vip.pending_input_key(message.bot.id, message.chat.id))
    return {"usrvip_input_target": pending} if pending else False


async def admin_users_vip_text_input(message: Message, usrvip_input_target, menu_reader):
    target_message_id = usrvip_input_target[1]
    result = await menu_reader(
        admin_users_vip.USER_ADMIN_PREFIX,
        admin_users_vip_input_args=(
            message.text,
            usrvip_input_target,
            message.from_user,
            message.bot.id,
            message.chat.id,
        ),
    )
    if result is None:
        await message.answer(admin_panel.DENIED_NOTICE, parse_mode=None)
        return
    menu, flush_notifs = result
    await _edit_menu(message.bot, message.chat.id, target_message_id, menu)
    if flush_notifs:
        await broadcast_worker.flush_customer_notifications(message.bot)


async def pending_admin_bulk_input(message: Message):
    if not _own_private_chat(message, message.from_user):
        return False
    pending = cache.get(admin_bulk.pending_input_key(message.bot.id, message.chat.id))
    return {"bulk_input_target": pending} if pending else False


async def admin_bulk_text_input(message: Message, bulk_input_target, menu_reader):
    target_message_id = bulk_input_target[1]
    menu = await menu_reader(
        admin_bulk.BULK_ADMIN_PREFIX,
        admin_bulk_input_args=(
            message.text,
            bulk_input_target,
            message.from_user,
            message.bot.id,
            message.chat.id,
        ),
    )
    if menu is None:
        await message.answer(admin_panel.DENIED_NOTICE, parse_mode=None)
        return
    await _edit_menu(message.bot, message.chat.id, target_message_id, menu)


async def pending_buyer_c2c_receipt(message: Message):
    if not _own_private_chat(message, message.from_user):
        return False
    if message.text and message.text.strip().startswith("/"):
        return False
    pending = cache.get(card_to_card_bot.pending_buyer_receipt_key(message.bot.id, message.chat.id))
    return {"c2c_receipt_target": pending} if pending else False


async def c2c_buyer_photo_input(message: Message, c2c_receipt_target):
    if not await _enforce_private_join_gate_for_message(message, resume_key="home"):
        return
    if not message.photo:
        return
    target_message_id = c2c_receipt_target[0]
    photo_file_id = message.photo[-1].file_id
    caption = (message.caption or "").strip()
    menu, submitted = await asyncio.to_thread(
        card_to_card_bot.apply_buyer_c2c_receipt_sync,
        pending_state=c2c_receipt_target,
        user=message.from_user,
        bot_id=message.bot.id,
        chat_id=message.chat.id,
        tracking_code=caption[:160],
        photo_file_id=photo_file_id,
        customer_note=caption,
    )
    await _edit_menu(message.bot, message.chat.id, target_message_id, menu)
    if submitted is not None:
        await card_to_card_bot.notify_operators_of_c2c_submission(message.bot, submitted)


async def c2c_buyer_text_input(message: Message, c2c_receipt_target):
    if not await _enforce_private_join_gate_for_message(message, resume_key="home"):
        return
    target_message_id = c2c_receipt_target[0]
    raw_text = (message.text or "").strip()
    menu, submitted = await asyncio.to_thread(
        card_to_card_bot.apply_buyer_c2c_receipt_sync,
        pending_state=c2c_receipt_target,
        user=message.from_user,
        bot_id=message.bot.id,
        chat_id=message.chat.id,
        tracking_code=raw_text,
        photo_file_id="",
        customer_note="",
    )
    await _edit_menu(message.bot, message.chat.id, target_message_id, menu)
    if submitted is not None:
        await card_to_card_bot.notify_operators_of_c2c_submission(message.bot, submitted)


async def pending_admin_c2c_input(message: Message):
    if not _own_private_chat(message, message.from_user):
        return False
    if message.text and message.text.strip().startswith("/"):
        return False
    pending = cache.get(card_to_card_bot.pending_admin_input_key(message.bot.id, message.chat.id))
    return {"admin_c2c_target": pending} if pending else False


async def admin_c2c_text_input(message: Message, admin_c2c_target):
    if not await _is_bot_admin_async(message.from_user.id, scope=SCOPE_C2C_REVIEW):
        card_to_card_bot.clear_pending_admin_input(message.bot.id, message.chat.id)
        await message.answer(ROLE_PERMISSION_DENIED_NOTICE, parse_mode=None)
        return
    outcome = await asyncio.to_thread(
        card_to_card_bot.apply_typed_admin_c2c_input_sync,
        message.text or "",
        pending_state=admin_c2c_target,
        telegram_id=message.from_user.id,
        bot_id=message.bot.id,
        chat_id=message.chat.id,
    )
    target_msg_id = outcome["target_msg_id"]
    menu = outcome["menu"]
    await _edit_menu(message.bot, message.chat.id, target_msg_id, menu)
    source_photo_id = outcome.get("source_photo_msg_id") or 0
    if source_photo_id > 0 and outcome.get("photo_rejected_caption"):
        await _edit_caption(
            message.bot,
            message.chat.id,
            source_photo_id,
            outcome["photo_rejected_caption"],
            InlineKeyboardMarkup(inline_keyboard=[]),
        )
    if outcome.get("flush_customer_notifs"):
        await broadcast_worker.flush_customer_notifications(message.bot)


async def pending_admin_stock_input(message: Message):
    if not _own_private_chat(message, message.from_user):
        return False
    if message.text and message.text.strip().startswith("/"):
        return False
    pending = cache.get(admin_stock_catalog.pending_input_key(message.bot.id, message.chat.id))
    return {"stock_admin_target": pending} if pending else False


async def admin_stock_text_input(message: Message, stock_admin_target):
    req_scope = SCOPE_COUPONS if str(stock_admin_target[0]) == "new_coupon" else SCOPE_STOCK
    if not await _is_bot_admin_async(message.from_user.id, scope=req_scope):
        admin_stock_catalog.clear_pending_input(message.bot.id, message.chat.id)
        await message.answer(ROLE_PERMISSION_DENIED_NOTICE, parse_mode=None)
        return
    target_message_id = stock_admin_target[1]
    menu, flush_notifs = await asyncio.to_thread(
        admin_stock_catalog.apply_typed_or_file_admin_stock_input_sync,
        message.text or "",
        pending_state=stock_admin_target,
        bot_id=message.bot.id,
        chat_id=message.chat.id,
    )
    await _edit_menu(message.bot, message.chat.id, target_message_id, menu)
    if flush_notifs:
        await broadcast_worker.flush_customer_notifications(message.bot)


async def admin_stock_document_input(message: Message, stock_admin_target):
    if not await _is_bot_admin_async(message.from_user.id, scope=SCOPE_STOCK):
        admin_stock_catalog.clear_pending_input(message.bot.id, message.chat.id)
        await message.answer(ROLE_PERMISSION_DENIED_NOTICE, parse_mode=None)
        return
    doc = message.document
    if doc is None:
        return
    mode, target_message_id, _target_id = stock_admin_target
    if mode not in ("restock_code", "restock_link", "restock_single_text"):
        await message.answer("در این مرحله لطفاً مقدار را به‌صورت متن ارسال کنید.", parse_mode=None)
        return
    if doc.file_size and doc.file_size > 512 * 1024:
        await message.answer("حجم فایل متنی بیش از حد مجاز (۵۱۲ کیلوبایت) است.", parse_mode=None)
        return
    fname = (doc.file_name or "").lower()
    if fname and not fname.endswith((".txt", ".csv", ".text")):
        await message.answer("لطفاً فقط فایل متنی با پسوند .txt ارسال کنید.", parse_mode=None)
        return
    buf = BytesIO()
    try:
        await message.bot.download(doc, destination=buf)
        raw_text = buf.getvalue().decode("utf-8")
    except UnicodeDecodeError:
        await message.answer("کدگذاری فایل باید UTF-8 باشد.", parse_mode=None)
        return
    except Exception:
        await message.answer("خطا در دانلود فایل از سرور تلگرام. می‌توانید لیست را به‌صورت متن نیز بفرستید.", parse_mode=None)
        return

    menu, flush_notifs = await asyncio.to_thread(
        admin_stock_catalog.apply_typed_or_file_admin_stock_input_sync,
        raw_text,
        pending_state=stock_admin_target,
        bot_id=message.bot.id,
        chat_id=message.chat.id,
    )
    await _edit_menu(message.bot, message.chat.id, target_message_id, menu)
    if flush_notifs:
        await broadcast_worker.flush_customer_notifications(message.bot)


async def admin_stock_photo_input(message: Message, stock_admin_target):
    if not await _is_bot_admin_async(message.from_user.id, scope=SCOPE_STOCK):
        admin_stock_catalog.clear_pending_input(message.bot.id, message.chat.id)
        await message.answer(ROLE_PERMISSION_DENIED_NOTICE, parse_mode=None)
        return
    if not message.photo:
        return
    target_message_id = stock_admin_target[1]
    photo_file_id = message.photo[-1].file_id
    menu = await asyncio.to_thread(
        admin_stock_catalog.apply_uploaded_admin_product_photo_sync,
        photo_file_id,
        pending_state=stock_admin_target,
        bot_id=message.bot.id,
        chat_id=message.chat.id,
    )
    if menu is None:
        await message.answer("در این مرحله لطفاً مقدار را به‌صورت متن یا فایل .txt ارسال کنید.", parse_mode=None)
        return
    await _edit_menu(message.bot, message.chat.id, target_message_id, menu)


async def pending_buyer_phone_text(message: Message):
    if not _own_private_chat(message, message.from_user):
        return False
    if message.text and message.text.strip().startswith("/"):
        return False
    pending = cache.get(phone_verification_bot.pending_buyer_phone_key(message.bot.id, message.chat.id))
    return {"phone_verif_target": pending} if pending else False


async def buyer_phone_text_guard_input(message: Message, phone_verif_target):
    if not await _enforce_private_join_gate_for_message(message, resume_key="home"):
        return
    await message.answer(
        phone_verification_bot.build_manual_typed_phone_rejection_text(),
        reply_markup=phone_verification_bot.build_share_contact_reply_keyboard(),
        parse_mode=None,
    )


async def buyer_contact_verification_input(message: Message, menu_reader):
    if not _own_private_chat(message, message.from_user) or message.contact is None:
        return
    if not await _enforce_private_join_gate_for_message(message, resume_key="home"):
        return
    is_fwd = phone_verification_bot.is_forwarded_telegram_message(message)
    outcome = await asyncio.to_thread(
        phone_verification_bot.process_buyer_shared_contact_sync,
        user=message.from_user,
        bot_id=message.bot.id,
        chat_id=message.chat.id,
        contact_user_id=message.contact.user_id,
        raw_phone_number=message.contact.phone_number,
        is_forwarded=is_fwd,
    )
    await message.answer(
        outcome.reply_text,
        reply_markup=outcome.reply_markup,
        parse_mode=None,
    )
    if not outcome.verified:
        return
    resume_cb = outcome.resume_callback or ACCOUNT
    target_msg_id = outcome.target_message_id
    if resume_cb == ACCOUNT:
        resumed_menu = await menu_reader(ACCOUNT, owner=message.from_user)
    else:
        ctx_msg_id = target_msg_id or message.message_id
        resumed_menu = await menu_reader(
            resume_cb,
            wallet_context=(message.from_user, message.bot.id, ctx_msg_id, True),
        )
    if target_msg_id:
        await _edit_menu(message.bot, message.chat.id, target_msg_id, resumed_menu)
    else:
        await message.answer(
            resumed_menu.text,
            entities=resumed_menu.entities,
            reply_markup=resumed_menu.markup,
            parse_mode=None,
        )


async def pending_admin_phone_input(message: Message):
    if not _own_private_chat(message, message.from_user):
        return False
    if message.text and message.text.strip().startswith("/"):
        return False
    pending = cache.get(phone_verification_bot.pending_admin_phone_input_key(message.bot.id, message.chat.id))
    return {"admin_phone_target": pending} if pending else False


async def admin_phone_text_input(message: Message, admin_phone_target):
    if not await _is_bot_admin_async(message.from_user.id, scope=SCOPE_SUPER):
        phone_verification_bot.clear_pending_admin_phone_input(message.bot.id, message.chat.id)
        await message.answer(ROLE_PERMISSION_DENIED_NOTICE, parse_mode=None)
        return
    target_message_id = admin_phone_target[1]
    menu = await asyncio.to_thread(
        phone_verification_bot.apply_typed_admin_phone_input,
        message.text or "",
        pending_state=admin_phone_target,
        bot_id=message.bot.id,
        chat_id=message.chat.id,
    )
    await _edit_menu(message.bot, message.chat.id, target_message_id, menu)


async def pending_admin_renewal_input(message: Message):
    if not _own_private_chat(message, message.from_user):
        return False
    if message.text and message.text.strip().startswith("/"):
        return False
    pending = cache.get(renewals_bot.pending_admin_renewal_input_key(message.bot.id, message.chat.id))
    return {"admin_renewal_target": pending} if pending else False


async def admin_renewal_text_input(message: Message, admin_renewal_target):
    if not await _is_bot_admin_async(message.from_user.id, scope=SCOPE_SUPER):
        renewals_bot.clear_pending_admin_renewal_input(message.bot.id, message.chat.id)
        await message.answer(ROLE_PERMISSION_DENIED_NOTICE, parse_mode=None)
        return
    target_message_id = admin_renewal_target[1]
    menu = await asyncio.to_thread(
        renewals_bot.apply_typed_admin_renewal_input,
        message.text or "",
        pending_state=admin_renewal_target,
        bot_id=message.bot.id,
        chat_id=message.chat.id,
    )
    await _edit_menu(message.bot, message.chat.id, target_message_id, menu)


async def pending_admin_backup_input(message: Message):
    if not _own_private_chat(message, message.from_user):
        return False
    if message.text and message.text.strip().startswith("/"):
        return False
    pending = cache.get(admin_features.pending_admin_backup_input_key(message.bot.id, message.chat.id))
    return {"admin_backup_target": pending} if pending else False


async def admin_backup_text_input(message: Message, admin_backup_target):
    if not await _is_bot_admin_async(message.from_user.id, scope=SCOPE_SUPER):
        admin_features.clear_pending_admin_backup_input(message.bot.id, message.chat.id)
        await message.answer(ROLE_PERMISSION_DENIED_NOTICE, parse_mode=None)
        return
    target_message_id = admin_backup_target[1]
    menu = await asyncio.to_thread(
        admin_features.apply_typed_admin_backup_input,
        message.text or "",
        pending_state=admin_backup_target,
        bot_id=message.bot.id,
        chat_id=message.chat.id,
    )
    await _edit_menu(message.bot, message.chat.id, target_message_id, menu)


async def pending_admin_security_input(message: Message):
    if not _own_private_chat(message, message.from_user):
        return False
    if message.text and message.text.strip().startswith("/"):
        return False
    pending = cache.get(admin_security.pending_admin_security_input_key(message.bot.id, message.chat.id))
    return {"admin_security_target": pending} if pending else False


async def admin_security_text_input(message: Message, admin_security_target):
    if not await _is_bot_admin_async(message.from_user.id, scope=SCOPE_SUPER):
        admin_security.clear_pending_admin_security_input(message.bot.id, message.chat.id)
        await message.answer(ROLE_PERMISSION_DENIED_NOTICE, parse_mode=None)
        return
    target_message_id = admin_security_target[1]
    menu = await asyncio.to_thread(
        admin_security.apply_typed_admin_security_input,
        message.text or "",
        pending_state=admin_security_target,
        viewer_telegram_id=message.from_user.id,
        bot_id=message.bot.id,
        chat_id=message.chat.id,
    )
    await _edit_menu(message.bot, message.chat.id, target_message_id, menu)


async def pending_admin_crypto_input(message: Message):
    if not _own_private_chat(message, message.from_user):
        return False
    if message.text and message.text.strip().startswith("/"):
        return False
    pending = cache.get(admin_crypto.pending_admin_crypto_input_key(message.bot.id, message.chat.id))
    return {"admin_crypto_target": pending} if pending else False


async def admin_crypto_text_input(message: Message, admin_crypto_target):
    if not await _is_bot_admin_async(message.from_user.id, scope=SCOPE_SUPER):
        admin_crypto.clear_pending_admin_crypto_input(message.bot.id, message.chat.id)
        await message.answer(ROLE_PERMISSION_DENIED_NOTICE, parse_mode=None)
        return
    target_message_id = admin_crypto_target[1]
    menu = await asyncio.to_thread(
        admin_crypto.apply_typed_admin_crypto_input_sync,
        message.text or "",
        pending_state=admin_crypto_target,
        bot_id=message.bot.id,
        chat_id=message.chat.id,
    )
    await _edit_menu(message.bot, message.chat.id, target_message_id, menu)


async def pending_admin_faq_input(message: Message):
    if not _own_private_chat(message, message.from_user):
        return False
    if message.text and message.text.strip().startswith("/"):
        return False
    pending = cache.get(admin_faq.pending_admin_faq_input_key(message.bot.id, message.chat.id))
    return {"admin_faq_target": pending} if pending else False


async def admin_faq_text_input(message: Message, admin_faq_target):
    if not await _is_bot_admin_async(message.from_user.id, scope=SCOPE_SUPER):
        admin_faq.clear_pending_admin_faq_input(message.bot.id, message.chat.id)
        await message.answer(ROLE_PERMISSION_DENIED_NOTICE, parse_mode=None)
        return
    target_message_id = admin_faq_target[1]
    menu = await asyncio.to_thread(
        _run_db_thread_clean,
        admin_faq.apply_typed_admin_faq_input,
        message.text or "",
        pending_state=admin_faq_target,
        bot_id=message.bot.id,
        chat_id=message.chat.id,
    )
    await _edit_menu(message.bot, message.chat.id, target_message_id, menu)


async def _present_phone_verification_prompt(
    bot,
    chat_id: int,
    message_id: int,
    envelope: phone_verification_bot.PhoneVerificationPromptEnvelope,
) -> None:
    await _edit_menu(bot, chat_id, message_id, envelope.inline_menu)
    await bot.send_message(
        chat_id=chat_id,
        text=envelope.reply_keyboard_text,
        reply_markup=envelope.reply_keyboard_markup,
        parse_mode=None,
    )


def _button_in_message(message, data):
    return bool(message.reply_markup and any(
        button.callback_data == data for row in message.reply_markup.inline_keyboard for button in row
    ))


async def _safe_answer_callback(query: CallbackQuery, *, text: str | None = None, show_alert: bool = False) -> bool:
    try:
        await query.answer(text=text, show_alert=show_alert)
    except TelegramBadRequest as exc:
        detail = exc.message.lower()
        if "query is too old" not in detail and "query id is invalid" not in detail:
            raise
        return False
    return True


async def navigate(query: CallbackQuery, menu_reader, sandbox_locks, wallet_locks):
    message = query.message
    data = query.data or ""
    private_page = data in (ACCOUNT, loyalty_bot.CUSTOMER_REF_OPEN) or _purchase_callback(data)
    search_page = data.startswith((SEARCH, RESULTS, SEARCH_SELECTION_PREFIX))
    wallet_page = data.startswith(wallet_checkout.PREFIX)
    discount_page = data.startswith(discount_checkout.PREFIX)
    qty_page = data.startswith(quantity_checkout.PREFIX)
    waitlist_page = data.startswith(waitlist_bot.PREFIX)
    terms_page = data.startswith(terms_checkout.PREFIX)
    cust_input_page = data.startswith(customer_input_checkout.PREFIX)
    gateway_page = data.startswith(gateway_checkout.PREFIX)
    c2c_buyer_page = data.startswith(card_to_card_bot.C2C_PREFIX)
    pv_buyer_page = data.startswith(phone_verification_bot.BUYER_PV_PREFIX)
    renew_buyer_page = data.startswith(renewals_bot.BUYER_RENEW_PREFIX)
    open_res_buyer_page = data.startswith(admin_security.BUYER_OPEN_RES_PREFIX)
    topup_page = data.startswith((wallet_topup.PREFIX, wallet_topup.USD_PREFIX))
    support_page = data.startswith(support_tickets.PREFIX)
    join_page = data.startswith(forced_join.JOIN_PREFIX)
    topup_io_page = data.startswith((
        wallet_topup.PAY_TOMAN_PREFIX,
        wallet_topup.PAY_STARS_PREFIX,
        wallet_topup.PAY_C2C_PREFIX,
        wallet_topup.CHECK_PREFIX,
        wallet_topup.PAY_CRYPTOBOT_PREFIX,
        wallet_topup.PAY_CCPAYMENT_PREFIX,
        wallet_topup.USD_CHECK_PREFIX,
    ))
    admin_page = data.startswith(admin_panel.PREFIX)
    notice = None
    if not isinstance(message, Message):
        notice = UNAVAILABLE_MESSAGE
    elif admin_page and not _own_private_chat(message, query.from_user):
        notice = admin_panel.DENIED_NOTICE
    elif join_page and not _own_private_chat(message, query.from_user):
        notice = forced_join.PRIVATE_JOIN_NOTICE
    elif support_page and not _own_private_chat(message, query.from_user):
        notice = support_tickets.PRIVATE_NOTICE
    elif topup_page and not _own_private_chat(message, query.from_user):
        notice = wallet_topup.PRIVATE_NOTICE
    elif c2c_buyer_page and not _own_private_chat(message, query.from_user):
        notice = card_to_card_bot.PRIVATE_NOTICE
    elif pv_buyer_page and not _own_private_chat(message, query.from_user):
        notice = phone_verification_bot.PRIVATE_PV_NOTICE
    elif renew_buyer_page and not _own_private_chat(message, query.from_user):
        notice = renewals_bot.PRIVATE_RENEW_NOTICE
    elif open_res_buyer_page and not _own_private_chat(message, query.from_user):
        notice = PRIVATE_ACCOUNT_NOTICE
    elif gateway_page and not _own_private_chat(message, query.from_user):
        notice = gateway_checkout.PRIVATE_NOTICE
    elif discount_page and not _own_private_chat(message, query.from_user):
        notice = discount_checkout.PRIVATE_NOTICE
    elif qty_page and not _own_private_chat(message, query.from_user):
        notice = quantity_checkout.PRIVATE_NOTICE
    elif waitlist_page and not _own_private_chat(message, query.from_user):
        notice = waitlist_bot.PRIVATE_NOTICE
    elif terms_page and not _own_private_chat(message, query.from_user):
        notice = terms_checkout.PRIVATE_NOTICE
    elif cust_input_page and not _own_private_chat(message, query.from_user):
        notice = customer_input_checkout.PRIVATE_NOTICE
    elif wallet_page and not _own_private_chat(message, query.from_user):
        notice = wallet_checkout.PRIVATE_NOTICE
    elif data.startswith(zibal_checkout.PREFIX) and not _own_private_chat(message, query.from_user):
        notice = zibal_checkout.PRIVATE
    elif private_page and not _own_private_chat(message, query.from_user):
        notice = PRIVATE_ACCOUNT_NOTICE
    elif search_page and not _own_private_chat(message, query.from_user):
        notice = PRIVATE_SEARCH_NOTICE

    if notice is None and isinstance(message, Message) and _own_private_chat(message, query.from_user):
        if data.startswith(card_to_card_bot.ADMIN_C2C_PREFIX):
            await _handle_admin_c2c_callback(query, message, data)
            return

        payment_status_inquiry = data.startswith(
            (
                gateway_checkout.CHECK_PREFIX,
                wallet_topup.CHECK_PREFIX,
                wallet_topup.USD_CHECK_PREFIX,
                card_to_card_bot.C2C_CHECK_PREFIX,
                zibal_checkout.PREFIX,
            )
        )
        if not admin_page and not payment_status_inquiry:
            ban_text = await _get_ban_notice_async(query.from_user.id)
            if ban_text:
                _clear_all_pending_inputs_for_chat(query.bot.id, message.chat.id)
                await _safe_answer_callback(
                    query,
                    text="🚫 دسترسی حساب کاربری شما به فروشگاه مسدود شده است.",
                    show_alert=True,
                )
                await _edit_menu(
                    query.bot,
                    message.chat.id,
                    message.message_id,
                    CatalogMenu(ban_text, InlineKeyboardMarkup(inline_keyboard=[])),
                )
                return

        if join_page:
            resume_key = forced_join.parse_resume_key(data)
            evaluation = await forced_join.evaluate_user_forced_join(query.bot, query.from_user.id)
            if not evaluation.passed:
                await _safe_answer_callback(query, text=forced_join.STILL_NOT_JOINED_ALERT, show_alert=True)
                is_admin = await _is_bot_admin_async(query.from_user.id)
                gate_menu = forced_join.render_forced_join_gate(
                    evaluation,
                    resume_key=resume_key,
                    is_admin=is_admin,
                )
                await _edit_menu(query.bot, message.chat.id, message.message_id, gate_menu)
                return
            await _safe_answer_callback(query, text=forced_join.JOIN_CONFIRMED_TOAST, show_alert=False)
            if resume_key == "invite":
                bot_uname = await _resolve_bot_username(query.bot)
                menu = await menu_reader(
                    "__invite_command__",
                    wallet_context=(query.from_user, query.bot.id, message.message_id, bot_uname),
                )
            elif resume_key.startswith(("prod:", "plan:", "cat:")):
                rk_kind, rk_oid = resume_key.split(":", 1)
                kind_map = {"prod": "product", "plan": "plan", "cat": "category"}
                target_cb, _ = await asyncio.to_thread(
                    _run_db_thread_clean,
                    deep_links.resolve_deep_link_catalog_callback_sync,
                    deep_links.DeepLinkResolution(kind_map[rk_kind], int(rk_oid)),
                )
                if target_cb != HOME:
                    menu = await menu_reader(
                        target_cb,
                        wallet_context=(query.from_user, query.bot.id, message.message_id, True),
                    )
                else:
                    menu = await menu_reader(HOME, owner=query.from_user)
            else:
                destination_map = {
                    "home": HOME,
                    "wallet": "__wallet_command__",
                    "support": "__support_command__",
                }
                target_data = destination_map.get(resume_key, HOME)
                menu = await menu_reader(target_data, owner=query.from_user)
            await _edit_menu(query.bot, message.chat.id, message.message_id, menu)
            return

        if not admin_page and not payment_status_inquiry:
            evaluation = await forced_join.evaluate_user_forced_join(query.bot, query.from_user.id)
            if not evaluation.passed:
                _clear_all_pending_inputs_for_chat(query.bot.id, message.chat.id)
                await _safe_answer_callback(query, text=forced_join.REJOIN_REQUIRED_ALERT, show_alert=True)
                resume_key = (
                    "wallet"
                    if (data == ACCOUNT or topup_page)
                    else ("support" if support_page else "home")
                )
                is_admin = await _is_bot_admin_async(query.from_user.id)
                gate_menu = forced_join.render_forced_join_gate(
                    evaluation,
                    resume_key=resume_key,
                    is_admin=is_admin,
                )
                await _edit_menu(query.bot, message.chat.id, message.message_id, gate_menu)
                return

    try:
        await query.answer(text=notice, show_alert=notice is not None)
    except TelegramBadRequest as exc:
        detail = exc.message.lower()
        if "query is too old" not in detail and "query id is invalid" not in detail:
            raise
        if data.startswith((
            zibal_checkout.PREFIX, wallet_checkout.PREFIX, discount_checkout.PREFIX,
            quantity_checkout.PREFIX, waitlist_bot.PREFIX, terms_checkout.PREFIX,
            customer_input_checkout.PREFIX, gateway_checkout.PREFIX,
            card_to_card_bot.C2C_PREFIX, phone_verification_bot.BUYER_PV_PREFIX,
            wallet_topup.PREFIX, wallet_topup.USD_PREFIX, support_tickets.PREFIX, admin_panel.PREFIX, forced_join.JOIN_PREFIX,
        )):
            return
        acknowledged = False
    else:
        acknowledged = True
    if notice is not None:
        return

    if data == admin_joins.DIAGNOSE and _own_private_chat(message, query.from_user):
        if not await _is_bot_admin_async(query.from_user.id, scope=SCOPE_SUPER):
            await query.bot.send_message(chat_id=message.chat.id, text=ROLE_PERMISSION_DENIED_NOTICE, parse_mode=None)
            return
        diag_notice = await forced_join.diagnose_bot_join_targets(query.bot)
        menu = await menu_reader(
            "__bot_joins_diag__",
            wallet_context=(query.from_user, query.bot.id, message.message_id, diag_notice),
        )
        if menu is not None:
            await _edit_menu(query.bot, message.chat.id, message.message_id, menu)
        return

    if isinstance(message, Message) and getattr(message, "photo", None):
        existing_tok = cache.get(_photo_msg_key(query.bot.id, message.chat.id, message.message_id))
        if not existing_tok:
            cache.set(
                _photo_msg_key(query.bot.id, message.chat.id, message.message_id),
                f"live:{message.photo[-1].file_unique_id}",
                7200,
            )

    legacy_checkout = data.startswith(zibal_checkout.PREFIX)
    priced_button = data.startswith(("catalog:S", CATEGORY_SELECTION_PREFIX, SEARCH_SELECTION_PREFIX))
    sandbox = None
    lock = sandbox_locks.get(query.from_user.id)
    if (
        acknowledged and (legacy_checkout or priced_button) and _button_in_message(message, data)
        and _own_private_chat(message, query.from_user) and not query.from_user.is_bot
        and message.from_user and message.from_user.is_bot and message.from_user.id == query.bot.id
        and zibal_checkout.enabled_for(query.bot.id, query.from_user.id)
    ):
        sandbox = zibal_checkout.SandboxMenu(query.bot.id, query.from_user.id, message.message_id, message.date)
        lock = sandbox_locks.setdefault(query.from_user.id, asyncio.Lock())
    if (wallet_page or gateway_page or topup_page or c2c_buyer_page) and acknowledged and _own_private_chat(message, query.from_user) and not query.from_user.is_bot:
        lock = wallet_locks.setdefault(query.from_user.id, asyncio.Lock())
    # Keep Back/Home behind an in-flight checkout edit for this tester.
    async with lock if lock is not None else nullcontext():
        if legacy_checkout:
            if sandbox:
                menu = await asyncio.to_thread(sandbox.status, data)
                await _edit_menu(query.bot, message.chat.id, message.message_id, menu)
            return
        if gateway_page:
            await _handle_gateway_navigation(query, message, data)
            return
        if c2c_buyer_page:
            menu = await asyncio.to_thread(
                card_to_card_bot.handle_buyer_c2c_callback_sync,
                data,
                user=query.from_user,
                bot_id=query.bot.id,
                chat_id=message.chat.id,
                message_id=message.message_id,
            )
            await _edit_menu(query.bot, message.chat.id, message.message_id, menu)
            return
        if topup_io_page:
            await _handle_topup_payment_navigation(query, message, data)
            return
        await _navigate_menu(query, menu_reader, sandbox=sandbox)


async def _handle_gateway_navigation(query: CallbackQuery, message: Message, data: str):
    _clear_all_pending_inputs_for_chat(query.bot.id, message.chat.id)
    if data.startswith((gateway_checkout.CRYPTOBOT_PREFIX, gateway_checkout.CCPAYMENT_PREFIX)):
        provider = "cryptobot" if data.startswith(gateway_checkout.CRYPTOBOT_PREFIX) else "ccpayment"
        task = asyncio.create_task(
            asyncio.to_thread(
                gateway_checkout.prepare_crypto_checkout_sync,
                data,
                provider=provider,
                user=query.from_user,
                bot_id=query.bot.id,
                message_id=message.message_id,
            )
        )
        done, _ = await asyncio.wait((task,), timeout=CHECKOUT_PROGRESS_DELAY)
        if not done:
            progress = zibal_checkout.render_zibal_notice("در حال ساخت فاکتور درگاه کریپتو…")
            await _edit_menu(query.bot, message.chat.id, message.message_id, progress)
        menu = await task
        if isinstance(menu, phone_verification_bot.PhoneVerificationPromptEnvelope):
            await _present_phone_verification_prompt(query.bot, message.chat.id, message.message_id, menu)
            return
        await _edit_menu(query.bot, message.chat.id, message.message_id, menu)
        return

    if data.startswith(gateway_checkout.TOMAN_PREFIX):
        task = asyncio.create_task(
            asyncio.to_thread(
                gateway_checkout.prepare_toman_checkout_sync,
                data,
                user=query.from_user,
                bot_id=query.bot.id,
                message_id=message.message_id,
            )
        )
        done, _ = await asyncio.wait((task,), timeout=CHECKOUT_PROGRESS_DELAY)
        if not done:
            progress = zibal_checkout.render_zibal_notice("در حال اتصال به درگاه پرداخت…")
            await _edit_menu(query.bot, message.chat.id, message.message_id, progress)
        menu = await task
        if isinstance(menu, phone_verification_bot.PhoneVerificationPromptEnvelope):
            await _present_phone_verification_prompt(query.bot, message.chat.id, message.message_id, menu)
            return
        await _edit_menu(query.bot, message.chat.id, message.message_id, menu)
        return

    if data.startswith(gateway_checkout.STARS_PREFIX):
        outcome = await asyncio.to_thread(
            gateway_checkout.prepare_stars_checkout_sync,
            data,
            user=query.from_user,
            bot_id=query.bot.id,
            message_id=message.message_id,
        )
        if isinstance(outcome, phone_verification_bot.PhoneVerificationPromptEnvelope):
            await _present_phone_verification_prompt(query.bot, message.chat.id, message.message_id, outcome)
            return
        if isinstance(outcome, gateway_checkout.StarsInvoiceEnvelope):
            await _edit_menu(query.bot, message.chat.id, message.message_id, outcome.menu)
            await query.bot.send_invoice(
                chat_id=query.from_user.id,
                title=outcome.title,
                description=outcome.description,
                payload=outcome.payload,
                provider_token="",
                currency="XTR",
                prices=gateway_checkout.stars_labeled_prices(outcome),
            )
        else:
            await _edit_menu(query.bot, message.chat.id, message.message_id, outcome)
        return

    if data.startswith(gateway_checkout.C2C_ORDER_PREFIX):
        saved_back = cache.get(gateway_checkout._back_key(query.bot.id, query.from_user.id, message.message_id))
        back_cb = saved_back if isinstance(saved_back, str) and saved_back else HOME
        menu = await asyncio.to_thread(
            card_to_card_bot.prepare_order_c2c_checkout_sync,
            data,
            user=query.from_user,
            bot_id=query.bot.id,
            chat_id=message.chat.id,
            message_id=message.message_id,
            back_callback=back_cb,
        )
        if isinstance(menu, phone_verification_bot.PhoneVerificationPromptEnvelope):
            await _present_phone_verification_prompt(query.bot, message.chat.id, message.message_id, menu)
            return
        await _edit_menu(query.bot, message.chat.id, message.message_id, menu)
        return

    if data.startswith(gateway_checkout.CHECK_PREFIX):
        menu = await asyncio.to_thread(
            gateway_checkout.check_gateway_order_status_sync,
            data,
            user=query.from_user,
            bot_id=query.bot.id,
            message_id=message.message_id,
        )
        await _edit_menu(query.bot, message.chat.id, message.message_id, menu)
        await delivery_worker.flush_deliveries(query.bot)
        await alert_worker.flush_admin_alerts(query.bot)
        await broadcast_worker.flush_customer_notifications(query.bot)
        await supplier_worker.flush_supplier_jobs(query.bot)
        return


async def _handle_topup_payment_navigation(query: CallbackQuery, message: Message, data: str):
    _clear_all_pending_inputs_for_chat(query.bot.id, message.chat.id)

    if data.startswith(wallet_topup.PAY_TOMAN_PREFIX):
        task = asyncio.create_task(
            asyncio.to_thread(
                wallet_topup.prepare_toman_topup_sync,
                data,
                user=query.from_user,
                bot_id=query.bot.id,
                message_id=message.message_id,
            )
        )
        done, _ = await asyncio.wait((task,), timeout=CHECKOUT_PROGRESS_DELAY)
        if not done:
            progress = zibal_checkout.render_zibal_notice("در حال اتصال به درگاه پرداخت…")
            await _edit_menu(query.bot, message.chat.id, message.message_id, progress)
        menu = await task
        if isinstance(menu, phone_verification_bot.PhoneVerificationPromptEnvelope):
            await _present_phone_verification_prompt(query.bot, message.chat.id, message.message_id, menu)
            return
        await _edit_menu(query.bot, message.chat.id, message.message_id, menu)
        return

    if data.startswith(wallet_topup.PAY_STARS_PREFIX):
        outcome = await asyncio.to_thread(
            wallet_topup.prepare_stars_topup_sync,
            data,
            user=query.from_user,
            bot_id=query.bot.id,
            message_id=message.message_id,
        )
        if isinstance(outcome, phone_verification_bot.PhoneVerificationPromptEnvelope):
            await _present_phone_verification_prompt(query.bot, message.chat.id, message.message_id, outcome)
            return
        if isinstance(outcome, gateway_checkout.StarsInvoiceEnvelope):
            await _edit_menu(query.bot, message.chat.id, message.message_id, outcome.menu)
            await query.bot.send_invoice(
                chat_id=query.from_user.id,
                title=outcome.title,
                description=outcome.description,
                payload=outcome.payload,
                provider_token="",
                currency="XTR",
                prices=gateway_checkout.stars_labeled_prices(outcome),
            )
        else:
            await _edit_menu(query.bot, message.chat.id, message.message_id, outcome)
        return

    if data.startswith(wallet_topup.PAY_C2C_PREFIX):
        back_cb = wallet_topup.get_return_target(query.bot.id, query.from_user.id, message.message_id)
        menu = await asyncio.to_thread(
            card_to_card_bot.prepare_topup_c2c_sync,
            data,
            user=query.from_user,
            bot_id=query.bot.id,
            chat_id=message.chat.id,
            message_id=message.message_id,
            back_callback=back_cb,
        )
        if isinstance(menu, phone_verification_bot.PhoneVerificationPromptEnvelope):
            await _present_phone_verification_prompt(query.bot, message.chat.id, message.message_id, menu)
            return
        await _edit_menu(query.bot, message.chat.id, message.message_id, menu)
        return

    if data.startswith((wallet_topup.PAY_CRYPTOBOT_PREFIX, wallet_topup.PAY_CCPAYMENT_PREFIX)):
        provider = "cryptobot" if data.startswith(wallet_topup.PAY_CRYPTOBOT_PREFIX) else "ccpayment"
        task = asyncio.create_task(
            asyncio.to_thread(
                wallet_topup.prepare_crypto_usd_topup_sync,
                data,
                provider=provider,
                user=query.from_user,
                bot_id=query.bot.id,
                message_id=message.message_id,
            )
        )
        done, _ = await asyncio.wait((task,), timeout=CHECKOUT_PROGRESS_DELAY)
        if not done:
            progress = zibal_checkout.render_zibal_notice("در حال ساخت فاکتور شارژ کریپتو…")
            await _edit_menu(query.bot, message.chat.id, message.message_id, progress)
        menu = await task
        if isinstance(menu, phone_verification_bot.PhoneVerificationPromptEnvelope):
            await _present_phone_verification_prompt(query.bot, message.chat.id, message.message_id, menu)
            return
        await _edit_menu(query.bot, message.chat.id, message.message_id, menu)
        return

    if data.startswith(wallet_topup.USD_CHECK_PREFIX):
        menu = await asyncio.to_thread(
            wallet_topup.check_usd_topup_status_sync,
            data,
            user=query.from_user,
            bot_id=query.bot.id,
            message_id=message.message_id,
        )
        await _edit_menu(query.bot, message.chat.id, message.message_id, menu)
        await alert_worker.flush_admin_alerts(query.bot)
        return

    if data.startswith(wallet_topup.CHECK_PREFIX):
        menu = await asyncio.to_thread(
            wallet_topup.check_topup_status_sync,
            data,
            user=query.from_user,
            bot_id=query.bot.id,
            message_id=message.message_id,
        )
        await _edit_menu(query.bot, message.chat.id, message.message_id, menu)
        await alert_worker.flush_admin_alerts(query.bot)
        return


async def _navigate_menu(query, menu_reader, *, sandbox=None):
    message = query.message
    data = query.data or ""
    ticket_prompt_prefixes = (
        support_tickets.CATEGORY_PREFIX,
        support_tickets.ORDER_PREFIX,
        support_tickets.WARRANTY_PREFIX,
        support_tickets.REPLY_PREFIX,
        support_tickets.ADMIN_REPLY_PREFIX,
    )
    alert_prompt_prefixes = (admin_alerts.ASK_THRESHOLD, admin_alerts.ASK_CHAT_ID)
    join_prompt_prefixes = (admin_joins.ADD_CHANNEL, admin_joins.ADD_GROUP, admin_joins.EDIT_MESSAGE)
    loyalty_prompt_prefixes = (loyalty_bot.ASK_FIELD_PREFIX,)
    broadcast_prompt_prefixes = (
        admin_broadcast.AUDIENCE_PREFIX,
        admin_broadcast.PICK_PRODUCT_PREFIX,
        admin_broadcast.BTN_ASK_URL,
    )
    manual_prompt_prefixes = (
        admin_manual_orders.DELIVER_ASK_PREFIX,
        admin_manual_orders.REFUND_ASK_PREFIX,
        admin_manual_orders.ASK_NEW_CAT,
        admin_manual_orders.ASK_NEW_PROD_PREFIX,
        admin_manual_orders.MODE_WITH_INPUT,
        admin_manual_orders.MODE_NO_INPUT,
    )
    supplier_prompt_prefixes = (
        admin_suppliers.PICK_ADAPTER_PREFIX,
        admin_suppliers.ASK_API_KEY_PREFIX,
        admin_suppliers.RP_ASK_NEW_CAT,
        admin_suppliers.RP_ASK_NEW_PROD_PREFIX,
        admin_suppliers.RP_MODE_NO_INPUT,
        admin_suppliers.RP_MODE_WITH_INPUT,
    )
    usrvip_prompt_prefixes = (
        admin_users_vip.VIP_EDIT_TIER_PREFIX,
        admin_users_vip.USER_SEARCH_ASK,
        admin_users_vip.USER_PDISC_ASK_PREFIX,
        admin_users_vip.USER_BAN_ASK_PREFIX,
    )
    bulk_admin_prompt_prefixes = (admin_bulk.ASK_BULK_PRESETS, admin_bulk.ASK_BULK_MAX)
    phone_admin_prompt_prefixes = (phone_verification_bot.ADMIN_PV_ASK_MIN,)
    renewal_admin_prompt_prefixes = (renewals_bot.ADMIN_REN_ASK_DAYS, renewals_bot.ADMIN_REN_ASK_DISC)
    backup_admin_prompt_prefixes = (admin_features.BACKUP_ASK_HOURS, admin_features.BACKUP_ASK_CHAT)
    security_admin_prompt_prefixes = (
        admin_security.SEC_ASK_MAX_RES,
        admin_security.SEC_ASK_RATE_LIM,
        admin_security.SEC_ASK_MAINT_MSG,
        admin_security.SEC_ASK_PAUSE_MSG,
        admin_security.OP_ASK_ADD,
    )
    crypto_admin_prompt_prefixes = (
        admin_crypto.ASK_CB_TOKEN,
        admin_crypto.ASK_CB_ASSETS,
        admin_crypto.ASK_CCP_KEYS,
        admin_crypto.ASK_MANUAL_RATE,
        admin_crypto.ASK_RATE_PERCENT,
    )
    stock_admin_prompt_prefixes = (
        admin_stock_catalog.ASK_NEW_AUTO_PLAN,
        admin_stock_catalog.ASK_RESTOCK_CODE_PREFIX,
        admin_stock_catalog.ASK_RESTOCK_SINGLE_PREFIX,
        admin_stock_catalog.ASK_RESTOCK_LINK_PREFIX,
        admin_stock_catalog.ASK_PRICE_PREFIX,
        admin_stock_catalog.ASK_USD_PRICE_PREFIX,
        admin_stock_catalog.ASK_STARS_PREFIX,
        admin_stock_catalog.ASK_DAYS_PREFIX,
        admin_stock_catalog.ASK_GUIDE_PREFIX,
        admin_stock_catalog.ASK_PROD_BANNER_PREFIX,
        admin_stock_catalog.ASK_PROD_TERMS_PREFIX,
        admin_stock_catalog.ASK_NEW_COUPON,
    )
    all_prompt_starters = (
        discount_checkout.ASK_PREFIX,
        quantity_checkout.ASK_PREFIX,
        customer_input_checkout.ASK_PREFIX,
        wallet_topup.CUSTOM_CALLBACK,
        wallet_topup.USD_CUSTOM_CALLBACK,
        *ticket_prompt_prefixes,
        *alert_prompt_prefixes,
        *join_prompt_prefixes,
        *loyalty_prompt_prefixes,
        *broadcast_prompt_prefixes,
        *manual_prompt_prefixes,
        *supplier_prompt_prefixes,
        *usrvip_prompt_prefixes,
        *bulk_admin_prompt_prefixes,
        *phone_admin_prompt_prefixes,
        *renewal_admin_prompt_prefixes,
        *backup_admin_prompt_prefixes,
        *security_admin_prompt_prefixes,
        *crypto_admin_prompt_prefixes,
        *stock_admin_prompt_prefixes,
    )
    if _own_private_chat(message, query.from_user):
        pending = cache.get(_pending_key(message))
        if (pending and pending[0] == message.message_id) or data.startswith(all_prompt_starters):
            cache.delete(_pending_key(message))
        pending_disc = cache.get(discount_checkout.pending_input_key(query.bot.id, message.chat.id))
        if not data.startswith(discount_checkout.ASK_PREFIX) and (
            (pending_disc and pending_disc[0] == message.message_id) or data.startswith(all_prompt_starters)
        ):
            discount_checkout.clear_pending_input(query.bot.id, message.chat.id)
        pending_qty = cache.get(quantity_checkout.pending_input_key(query.bot.id, message.chat.id))
        if not data.startswith(quantity_checkout.ASK_PREFIX) and (
            (pending_qty and pending_qty[0] == message.message_id) or data.startswith(all_prompt_starters)
        ):
            quantity_checkout.clear_pending_input(query.bot.id, message.chat.id)
        pending_ci = cache.get(customer_input_checkout.pending_input_key(query.bot.id, message.chat.id))
        if not data.startswith(customer_input_checkout.ASK_PREFIX) and (
            (pending_ci and pending_ci[0] == message.message_id) or data.startswith(all_prompt_starters)
        ):
            customer_input_checkout.clear_pending_input(query.bot.id, message.chat.id)
        pending_topup = cache.get(wallet_topup.pending_input_key(query.bot.id, message.chat.id))
        if data != wallet_topup.CUSTOM_CALLBACK and (
            (pending_topup and pending_topup[0] == message.message_id) or data.startswith(all_prompt_starters)
        ):
            cache.delete(wallet_topup.pending_input_key(query.bot.id, message.chat.id))
        pending_usd_topup = cache.get(wallet_topup.pending_usd_input_key(query.bot.id, message.chat.id))
        if data != wallet_topup.USD_CUSTOM_CALLBACK and (
            (pending_usd_topup and pending_usd_topup[0] == message.message_id) or data.startswith(all_prompt_starters)
        ):
            cache.delete(wallet_topup.pending_usd_input_key(query.bot.id, message.chat.id))
        pending_ticket = cache.get(support_tickets.pending_input_key(query.bot.id, message.chat.id))
        if not data.startswith(ticket_prompt_prefixes) and (
            (pending_ticket and pending_ticket[1] == message.message_id) or data.startswith(all_prompt_starters)
        ):
            support_tickets.clear_pending_input(query.bot.id, message.chat.id)
        pending_alert = cache.get(admin_alerts.pending_input_key(query.bot.id, message.chat.id))
        if not data.startswith(alert_prompt_prefixes) and (
            (pending_alert and pending_alert[1] == message.message_id) or data.startswith(all_prompt_starters)
        ):
            admin_alerts.clear_pending_input(query.bot.id, message.chat.id)
        pending_join = cache.get(admin_joins.pending_input_key(query.bot.id, message.chat.id))
        if not data.startswith(join_prompt_prefixes) and (
            (pending_join and pending_join[1] == message.message_id) or data.startswith(all_prompt_starters)
        ):
            admin_joins.clear_pending_input(query.bot.id, message.chat.id)
        pending_ly = cache.get(loyalty_bot.pending_input_key(query.bot.id, message.chat.id))
        if not data.startswith(loyalty_prompt_prefixes) and (
            (pending_ly and pending_ly[1] == message.message_id) or data.startswith(all_prompt_starters)
        ):
            loyalty_bot.clear_pending_input(query.bot.id, message.chat.id)
        pending_bc = cache.get(admin_broadcast.pending_input_key(query.bot.id, message.chat.id))
        if not data.startswith(broadcast_prompt_prefixes) and (
            (pending_bc and pending_bc[1] == message.message_id) or data.startswith(all_prompt_starters)
        ):
            admin_broadcast.clear_pending_input(query.bot.id, message.chat.id)
        pending_mn = cache.get(admin_manual_orders.pending_input_key(query.bot.id, message.chat.id))
        if not data.startswith(manual_prompt_prefixes) and (
            (pending_mn and pending_mn[1] == message.message_id) or data.startswith(all_prompt_starters)
        ):
            admin_manual_orders.clear_pending_input(query.bot.id, message.chat.id)
        pending_sp = cache.get(admin_suppliers.pending_input_key(query.bot.id, message.chat.id))
        if not data.startswith(supplier_prompt_prefixes) and (
            (pending_sp and pending_sp[1] == message.message_id) or data.startswith(all_prompt_starters)
        ):
            admin_suppliers.clear_pending_input(query.bot.id, message.chat.id)
        pending_uv = cache.get(admin_users_vip.pending_input_key(query.bot.id, message.chat.id))
        if not data.startswith(usrvip_prompt_prefixes) and (
            (pending_uv and pending_uv[1] == message.message_id) or data.startswith(all_prompt_starters)
        ):
            admin_users_vip.clear_pending_input(query.bot.id, message.chat.id)
        pending_bk = cache.get(admin_bulk.pending_input_key(query.bot.id, message.chat.id))
        if not data.startswith(bulk_admin_prompt_prefixes) and (
            (pending_bk and pending_bk[1] == message.message_id) or data.startswith(all_prompt_starters)
        ):
            admin_bulk.clear_pending_input(query.bot.id, message.chat.id)
        pending_c2c_b = cache.get(card_to_card_bot.pending_buyer_receipt_key(query.bot.id, message.chat.id))
        if not data.startswith(card_to_card_bot.C2C_ASK_PREFIX) and (
            (pending_c2c_b and pending_c2c_b[0] == message.message_id) or data.startswith(all_prompt_starters)
        ):
            card_to_card_bot.clear_pending_buyer_receipt(query.bot.id, message.chat.id)
        pending_c2c_a = cache.get(card_to_card_bot.pending_admin_input_key(query.bot.id, message.chat.id))
        if (pending_c2c_a and pending_c2c_a[1] == message.message_id) or data.startswith(all_prompt_starters):
            card_to_card_bot.clear_pending_admin_input(query.bot.id, message.chat.id)
        pending_stk = cache.get(admin_stock_catalog.pending_input_key(query.bot.id, message.chat.id))
        if not data.startswith(stock_admin_prompt_prefixes) and (
            (pending_stk and pending_stk[1] == message.message_id) or data.startswith(all_prompt_starters)
        ):
            admin_stock_catalog.clear_pending_input(query.bot.id, message.chat.id)
        pending_pv_adm = cache.get(phone_verification_bot.pending_admin_phone_input_key(query.bot.id, message.chat.id))
        if not data.startswith(phone_admin_prompt_prefixes) and (
            (pending_pv_adm and pending_pv_adm[1] == message.message_id) or data.startswith(all_prompt_starters)
        ):
            phone_verification_bot.clear_pending_admin_phone_input(query.bot.id, message.chat.id)
        pending_ren_adm = cache.get(renewals_bot.pending_admin_renewal_input_key(query.bot.id, message.chat.id))
        if not data.startswith(renewal_admin_prompt_prefixes) and (
            (pending_ren_adm and pending_ren_adm[1] == message.message_id) or data.startswith(all_prompt_starters)
        ):
            renewals_bot.clear_pending_admin_renewal_input(query.bot.id, message.chat.id)
        pending_bak_adm = cache.get(admin_features.pending_admin_backup_input_key(query.bot.id, message.chat.id))
        if not data.startswith(backup_admin_prompt_prefixes) and (
            (pending_bak_adm and pending_bak_adm[1] == message.message_id) or data.startswith(all_prompt_starters)
        ):
            admin_features.clear_pending_admin_backup_input(query.bot.id, message.chat.id)
        pending_sec_adm = cache.get(admin_security.pending_admin_security_input_key(query.bot.id, message.chat.id))
        if not data.startswith(security_admin_prompt_prefixes) and (
            (pending_sec_adm and pending_sec_adm[1] == message.message_id) or data.startswith(all_prompt_starters)
        ):
            admin_security.clear_pending_admin_security_input(query.bot.id, message.chat.id)
        pending_cry_adm = cache.get(admin_crypto.pending_admin_crypto_input_key(query.bot.id, message.chat.id))
        if not data.startswith(crypto_admin_prompt_prefixes) and (
            (pending_cry_adm and pending_cry_adm[1] == message.message_id) or data.startswith(all_prompt_starters)
        ):
            admin_crypto.clear_pending_admin_crypto_input(query.bot.id, message.chat.id)

        if data.startswith((
            admin_stock_catalog.PLAN_LINKS_PREFIX,
            admin_stock_catalog.PLAN_SEND_CHANNEL_POST_PREFIX,
        )):
            if not await _is_bot_admin_async(query.from_user.id, scope=SCOPE_STOCK):
                await query.bot.send_message(chat_id=message.chat.id, text=ROLE_PERMISSION_DENIED_NOTICE, parse_mode=None)
                return
            bot_uname = await _resolve_bot_username(query.bot)
            if data.startswith(admin_stock_catalog.PLAN_LINKS_PREFIX):
                raw_pid = data[len(admin_stock_catalog.PLAN_LINKS_PREFIX):]
                pid = int(raw_pid) if raw_pid.isascii() and raw_pid.isdecimal() else 0
                menu = await asyncio.to_thread(
                    _run_db_thread_clean,
                    deep_links.render_admin_plan_channel_links_menu,
                    pid,
                    bot_username=bot_uname,
                )
                await _edit_menu(query.bot, message.chat.id, message.message_id, menu)
                return
            raw_pid = data[len(admin_stock_catalog.PLAN_SEND_CHANNEL_POST_PREFIX):]
            pid = int(raw_pid) if raw_pid.isascii() and raw_pid.isdecimal() else 0
            post_menu = await asyncio.to_thread(
                _run_db_thread_clean,
                deep_links.build_channel_promotional_post_sync,
                pid,
                bot_username=bot_uname,
            )
            if post_menu is not None:
                await _send_catalog_menu_message(query.bot, message.chat.id, post_menu)
            return

        if data == admin_features.FEAT_SYNC_COMMANDS:
            if not await _is_bot_admin_async(query.from_user.id, scope=SCOPE_SUPER):
                await query.bot.send_message(chat_id=message.chat.id, text=ROLE_PERMISSION_DENIED_NOTICE, parse_mode=None)
                return
            sync_res = await bot_commands.sync_telegram_bot_commands(query.bot)
            notice_txt = (
                f"✅ منوی دستورات تلگرام همگام‌سازی شد ({sync_res['public_count']} دستور عمومی · {sync_res['admin_chats_synced']} ادمین)."
                if sync_res["enabled"]
                else "✅ منوی دستورات تلگرام (دکمهٔ Menu) پاک‌سازی و غیرفعال شد."
            )
            menu = await asyncio.to_thread(_run_db_thread_clean, admin_features.render_admin_features_hub, notice=notice_txt)
            await _edit_menu(query.bot, message.chat.id, message.message_id, menu)
            return

        if data == admin_features.BACKUP_SEND_NOW:
            if not await _is_bot_admin_async(query.from_user.id, scope=SCOPE_SUPER):
                await query.bot.send_message(chat_id=message.chat.id, text=ROLE_PERMISSION_DENIED_NOTICE, parse_mode=None)
                return
            from orders.backups import send_backup_to_telegram_async

            try:
                bundle = await send_backup_to_telegram_async(
                    query.bot,
                    target_chat_id=message.chat.id,
                    mark_scheduled=False,
                )
                notice_txt = f"✅ فایل بکاپ «{bundle.filename}» در همین گفت‌وگو ارسال شد."
            except Exception as exc:
                notice_txt = f"❌ خطا در تولید یا ارسال بکاپ: {exc}"
            menu = await asyncio.to_thread(_run_db_thread_clean, admin_features.render_admin_backup_hub, notice=notice_txt)
            await _edit_menu(query.bot, message.chat.id, message.message_id, menu)
            return

        if data.startswith((support_tickets.VIEW_PHOTOS_PREFIX, support_tickets.ADMIN_VIEW_PHOTOS_PREFIX)):
            is_adm_view = data.startswith(support_tickets.ADMIN_VIEW_PHOTOS_PREFIX)
            if is_adm_view and not await _is_bot_admin_async(query.from_user.id, scope=SCOPE_TICKETS):
                await query.bot.send_message(chat_id=message.chat.id, text=ROLE_PERMISSION_DENIED_NOTICE, parse_mode=None)
                return
            raw_tid = data[len(support_tickets.ADMIN_VIEW_PHOTOS_PREFIX if is_adm_view else support_tickets.VIEW_PHOTOS_PREFIX):]
            tid = support_tickets._decode_id(raw_tid)
            _ticket, attachments = (
                await asyncio.to_thread(
                    _run_db_thread_clean,
                    support_tickets.load_ticket_attachments_for_chat,
                    tid,
                    customer_telegram_id=query.from_user.id,
                    for_admin=is_adm_view,
                )
                if tid
                else (None, [])
            )
            if not attachments:
                await query.bot.send_message(
                    chat_id=message.chat.id,
                    text="📎 تصویری برای نمایش در این تیکت یافت نشد.",
                    parse_mode=None,
                )
                return
            for att in attachments[:10]:
                photo_arg = None
                if att["telegram_file_id"]:
                    photo_arg = att["telegram_file_id"]
                elif att["local_path"]:
                    p = Path(att["local_path"])
                    try:
                        raw_bytes = await asyncio.to_thread(p.read_bytes)
                        photo_arg = BufferedInputFile(raw_bytes, filename=p.name)
                    except OSError:
                        photo_arg = None
                if photo_arg is not None:
                    try:
                        await query.bot.send_photo(
                            chat_id=message.chat.id,
                            photo=photo_arg,
                            caption=att["caption"][:1024],
                            parse_mode=None,
                        )
                    except TelegramBadRequest:
                        pass
            return

        if data == phone_verification_bot.BUYER_PV_CANCEL:
            had_pending_pv = bool(
                cache.get(phone_verification_bot.pending_buyer_phone_key(query.bot.id, message.chat.id))
            )
            data = phone_verification_bot.pop_cancelled_buyer_phone_resume(query.bot.id, message.chat.id)
            if had_pending_pv:
                post_kb = await asyncio.to_thread(
                    bot_commands.resolve_post_prompt_reply_markup_sync,
                    telegram_id=query.from_user.id,
                    is_admin=await _is_bot_admin_async(query.from_user.id),
                )
                await query.bot.send_message(
                    chat_id=message.chat.id,
                    text="↩️ فرایند تأیید شماره موبایل لغو شد.",
                    reply_markup=post_kb,
                    parse_mode=None,
                )
        elif data == phone_verification_bot.BUYER_PV_OPEN:
            _clear_all_pending_inputs_for_chat(query.bot.id, message.chat.id)
            already_ok, _ = await asyncio.to_thread(
                phone_verification_bot.check_already_verified_for_account_sync,
                user=query.from_user,
            )
            if already_ok:
                menu = await menu_reader(ACCOUNT, owner=query.from_user)
                await _edit_menu(query.bot, message.chat.id, message.message_id, menu)
                return
            envelope = await asyncio.to_thread(
                phone_verification_bot.build_phone_verification_prompt_envelope,
                bot_id=query.bot.id,
                chat_id=message.chat.id,
                target_message_id=message.message_id,
                resume_callback=ACCOUNT,
            )
            await _present_phone_verification_prompt(query.bot, message.chat.id, message.message_id, envelope)
            return
        else:
            pending_pv_b = cache.get(phone_verification_bot.pending_buyer_phone_key(query.bot.id, message.chat.id))
            if pending_pv_b:
                phone_verification_bot.clear_pending_buyer_phone(query.bot.id, message.chat.id)
                post_kb = await asyncio.to_thread(
                    bot_commands.resolve_post_prompt_reply_markup_sync,
                    telegram_id=query.from_user.id,
                    is_admin=await _is_bot_admin_async(query.from_user.id),
                )
                await query.bot.send_message(
                    chat_id=message.chat.id,
                    text="↩️ کیبورد تأیید شماره موبایل بسته شد.",
                    reply_markup=post_kb,
                    parse_mode=None,
                )
    if data == SEARCH or data.startswith(SEARCH_FROM):
        _clear_all_pending_inputs_for_chat(query.bot.id, message.chat.id)
        back = search_back(data)
        cache.set(_pending_key(message), (message.message_id, back), SEARCH_TTL)
        menu = search_prompt(back)
    elif data.startswith(RESULTS):
        fields = data[len(RESULTS):].split(":")
        menu = expired_search()
        if len(fields) == 2 and all(v.isascii() and v.isdecimal() and len(v) <= 19 for v in fields):
            token, page = map(int, fields)
            saved = cache.get(_results_key(message, message.message_id, token))
            if saved and 0 < page <= MAX_OBJECT_ID:
                term, back = saved
                menu = await menu_reader(data, search=(term, token, page, back))
    elif data == loyalty_bot.CUSTOMER_REF_OPEN:
        bot_uname = await _resolve_bot_username(query.bot)
        menu = await menu_reader(
            data,
            wallet_context=(query.from_user, query.bot.id, message.message_id, bot_uname),
        )
    elif data == ACCOUNT or _purchase_callback(data):
        menu = await menu_reader(data, owner=query.from_user)
    else:
        wallet_ctx = None
        if (
            _own_private_chat(message, query.from_user)
            and not query.from_user.is_bot
            and message.from_user
            and message.from_user.is_bot
            and message.from_user.id == query.bot.id
        ):
            wallet_ctx = (
                query.from_user,
                query.bot.id,
                message.message_id,
                _button_in_message(message, data),
            )
        menu = await menu_reader(data, wallet_context=wallet_ctx)
        if menu is None and data.startswith(admin_panel.PREFIX):
            await query.bot.send_message(chat_id=message.chat.id, text=admin_panel.DENIED_NOTICE, parse_mode=None)
            return
    if isinstance(menu, phone_verification_bot.PhoneVerificationPromptEnvelope):
        await _present_phone_verification_prompt(query.bot, message.chat.id, message.message_id, menu)
        return
    if (sandbox and menu.selection and menu.selection.quoted_price is not None
            and menu.selection.plan_id == settings.ZIBAL_SANDBOX_PLAN_ID):
        menu = await _prepare_summary(query, menu, sandbox)
    await _edit_menu(query.bot, message.chat.id, message.message_id, menu)
    if data.startswith((
        wallet_checkout.PAY_PREFIX,
        wallet_checkout.PAY_USD_PREFIX,
        admin_alerts.SEND_TEST,
        support_tickets.ADMIN_WARRANTY_CONFIRM_PREFIX,
    )):
        await alert_worker.flush_admin_alerts(query.bot)
    if data.startswith((
        wallet_checkout.PAY_PREFIX,
        wallet_checkout.PAY_USD_PREFIX,
        admin_users_vip.USER_SET_TIER_PREFIX,
        admin_users_vip.USER_UNBAN_PREFIX,
        admin_stock_catalog.TOGGLE_PLAN_PREFIX,
        renewals_bot.ADMIN_REN_RUN_NOW,
    )):
        await broadcast_worker.flush_customer_notifications(query.bot)
    if data.startswith(support_tickets.ADMIN_WARRANTY_CONFIRM_PREFIX):
        await delivery_worker.flush_deliveries(query.bot)
        await support_worker.flush_support_notifications(query.bot)
    if data == f"{admin_features.FEAT_TOGGLE_PREFIX}tg_commands":
        try:
            await bot_commands.sync_telegram_bot_commands(query.bot)
        except Exception:
            pass
    if data.startswith((wallet_checkout.PAY_PREFIX, wallet_checkout.PAY_USD_PREFIX)):
        await supplier_worker.flush_supplier_jobs(query.bot)
    if data.startswith(admin_suppliers.RETRY_ORDER_PREFIX):
        await supplier_worker.flush_supplier_jobs(query.bot)
    if data == admin_broadcast.CONFIRM_SEND or data.startswith(admin_broadcast.RESUME_PREFIX):
        await broadcast_worker.flush_broadcast_batch(query.bot, max_batch=25, spacing_seconds=0.01)


async def _prepare_summary(query, menu, sandbox):
    # Keep the gateway off the catalog reader pool. Fast and already saved links need just the final edit.
    checkout = asyncio.create_task(asyncio.to_thread(sandbox.prepare, menu))
    try:
        done, _ = await asyncio.wait((checkout,), timeout=CHECKOUT_PROGRESS_DELAY)
        if not done:
            progress = zibal_checkout.summary_notice(menu, "در حال آماده‌کردن لینک آزمایشی…")
            await _edit_menu(query.bot, query.message.chat.id, query.message.message_id, progress)
    finally:
        # Finish the in-flight checkout before releasing the tester's lock, even if the progress edit fails.
        summary = await checkout
    return summary


async def _edit_caption(bot, chat_id, message_id, caption: str, markup: InlineKeyboardMarkup | None = None):
    try:
        await bot.edit_message_caption(
            chat_id=chat_id,
            message_id=message_id,
            caption=caption[:1024],
            reply_markup=markup,
            parse_mode=None,
        )
    except TelegramBadRequest as exc:
        detail = exc.message.lower()
        if not any(reason in detail for reason in (
            "message is not modified",
            "message to edit not found",
            "message can't be edited",
        )):
            raise


async def _handle_admin_c2c_callback(query: CallbackQuery, message: Message, data: str):
    if not await _is_bot_admin_async(query.from_user.id, scope=SCOPE_C2C_REVIEW):
        await _safe_answer_callback(query, text=ROLE_PERMISSION_DENIED_NOTICE, show_alert=True)
        return

    admin_panel._clear_admin_subpanel_inputs(query.bot.id, message.chat.id, keep="c2c")
    is_photo = bool(getattr(message, "photo", None))
    outcome = await asyncio.to_thread(
        card_to_card_bot.handle_admin_c2c_callback_sync,
        data,
        telegram_id=query.from_user.id,
        bot_id=query.bot.id,
        chat_id=message.chat.id,
        message_id=message.message_id,
        is_photo_message=is_photo,
    )

    toast = outcome.get("toast")
    show_alert = bool(outcome.get("alert", False))
    await _safe_answer_callback(query, text=toast, show_alert=show_alert)

    if outcome.get("send_photo"):
        try:
            await query.bot.send_photo(
                chat_id=message.chat.id,
                photo=outcome["send_photo"],
                caption=outcome.get("photo_caption", "")[:1024],
                reply_markup=outcome.get("photo_markup"),
                parse_mode=None,
            )
        except TelegramBadRequest:
            pass
        return

    if outcome.get("send_reject_prompt_for"):
        sub_id = outcome["send_reject_prompt_for"]
        cancel_mk = InlineKeyboardMarkup(
            inline_keyboard=[[
                InlineKeyboardButton(
                    text="↩️ انصراف",
                    callback_data=f"{card_to_card_bot.SUB_VIEW_PREFIX}{sub_id}",
                )
            ]]
        )
        sent = await query.bot.send_message(
            chat_id=message.chat.id,
            text=outcome["prompt_text"],
            reply_markup=cancel_mk,
            parse_mode=None,
        )
        cache.set(
            card_to_card_bot.pending_admin_input_key(query.bot.id, message.chat.id),
            ("reject_reason", sent.message_id, sub_id, outcome.get("source_photo_msg_id", 0)),
            card_to_card_bot.STATE_TTL,
        )
        return

    menu = outcome.get("menu")
    if menu is not None:
        if is_photo:
            await _edit_caption(query.bot, message.chat.id, message.message_id, menu.text, menu.markup)
        else:
            await _edit_menu(query.bot, message.chat.id, message.message_id, menu)

    if outcome.get("flush_delivery"):
        await _flush_ready_deliveries_safe(query.bot)
    if outcome.get("flush_supplier"):
        await supplier_worker.flush_supplier_jobs(query.bot)
    if outcome.get("flush_customer_notifs"):
        await broadcast_worker.flush_customer_notifications(query.bot)
    if outcome.get("flush_alerts"):
        await alert_worker.flush_admin_alerts(query.bot)


PHOTO_CAPTION_LIMIT = 1024
PHOTO_STATE_TTL = 7200


def _photo_msg_key(bot_id: int, chat_id: int, message_id: int) -> str:
    return f"store-photo-msg:{bot_id}:{chat_id}:{message_id}"


def _uploaded_banner_fid_key(bot_id: int, cache_token: str) -> str:
    return f"store-banner-fid:{bot_id}:{cache_token}"


def _prepare_photo_caption(
    text: str,
    entities: list[MessageEntity] | None,
) -> tuple[str, list[MessageEntity] | None]:
    caption = _shorten(text or "", PHOTO_CAPTION_LIMIT)
    cap_len = _text_length(caption)
    if not entities:
        return caption, None
    clamped: list[MessageEntity] = []
    for ent in entities:
        if ent.offset >= cap_len:
            continue
        rem = min(ent.length, cap_len - ent.offset)
        if rem > 0:
            clamped.append(ent.model_copy(update={"length": rem}))
    return caption, (clamped or None)


async def _resolve_banner_photo_input(bot_id: int, spec):
    if spec.telegram_file_id:
        return spec.telegram_file_id, False
    if spec.local_path:
        cached_fid = cache.get(_uploaded_banner_fid_key(bot_id, spec.cache_token))
        if isinstance(cached_fid, str) and cached_fid:
            return cached_fid, False
        p = Path(spec.local_path)
        raw_bytes = await asyncio.to_thread(p.read_bytes)
        return BufferedInputFile(raw_bytes, filename=p.name), True
    return spec.https_url, False


def _migrate_message_bound_state(bot_id: int, chat_id: int, old_msg_id: int, new_msg_id: int) -> None:
    if old_msg_id == new_msg_id:
        return
    per_msg_keys = (
        gateway_checkout._back_key(bot_id, chat_id, old_msg_id),
        wallet_checkout._back_key(bot_id, chat_id, old_msg_id),
        wallet_topup._back_key(bot_id, chat_id, old_msg_id),
        customer_input_checkout.summary_back_key(bot_id, chat_id, old_msg_id),
        quantity_checkout.selected_qty_key(bot_id, chat_id, old_msg_id),
        quantity_checkout.summary_back_key(bot_id, chat_id, old_msg_id),
        discount_checkout.active_coupon_key(bot_id, chat_id, old_msg_id),
        discount_checkout.summary_back_key(bot_id, chat_id, old_msg_id),
        waitlist_bot._summary_back_key(bot_id, chat_id, old_msg_id),
        terms_checkout.summary_back_key(bot_id, chat_id, old_msg_id),
    )
    new_msg_keys = (
        gateway_checkout._back_key(bot_id, chat_id, new_msg_id),
        wallet_checkout._back_key(bot_id, chat_id, new_msg_id),
        wallet_topup._back_key(bot_id, chat_id, new_msg_id),
        customer_input_checkout.summary_back_key(bot_id, chat_id, new_msg_id),
        quantity_checkout.selected_qty_key(bot_id, chat_id, new_msg_id),
        quantity_checkout.summary_back_key(bot_id, chat_id, new_msg_id),
        discount_checkout.active_coupon_key(bot_id, chat_id, new_msg_id),
        discount_checkout.summary_back_key(bot_id, chat_id, new_msg_id),
        waitlist_bot._summary_back_key(bot_id, chat_id, new_msg_id),
        terms_checkout.summary_back_key(bot_id, chat_id, new_msg_id),
    )
    for src_k, dst_k in zip(per_msg_keys, new_msg_keys):
        val = cache.get(src_k)
        if val is not None:
            cache.set(dst_k, val, 3600)

    # Also update any pending typed-input tuple whose first element points at old_msg_id
    first_slot_pending_keys = (
        f"store-search:{bot_id}:{chat_id}:input",
        discount_checkout.pending_input_key(bot_id, chat_id),
        quantity_checkout.pending_input_key(bot_id, chat_id),
        customer_input_checkout.pending_input_key(bot_id, chat_id),
        wallet_topup.pending_input_key(bot_id, chat_id),
        wallet_topup.pending_usd_input_key(bot_id, chat_id),
        card_to_card_bot.pending_buyer_receipt_key(bot_id, chat_id),
        phone_verification_bot.pending_buyer_phone_key(bot_id, chat_id),
    )
    for pk in first_slot_pending_keys:
        pending_val = cache.get(pk)
        if isinstance(pending_val, tuple) and pending_val and pending_val[0] == old_msg_id:
            cache.set(pk, (new_msg_id, *pending_val[1:]), 1800)


async def _safe_delete_message(bot, chat_id: int, message_id: int) -> None:
    try:
        await bot.delete_message(chat_id=chat_id, message_id=message_id)
    except TelegramBadRequest:
        pass


async def _edit_menu(bot, chat_id, message_id, menu):
    current_photo_tok = cache.get(_photo_msg_key(bot.id, chat_id, message_id))
    target_photo = getattr(menu, "photo", None)

    # 1. Text -> Text (standard fast path)
    if not current_photo_tok and target_photo is None:
        try:
            await bot.edit_message_text(
                chat_id=chat_id,
                message_id=message_id,
                text=menu.text,
                entities=menu.entities,
                reply_markup=menu.markup,
                parse_mode=None,
            )
            return
        except TelegramBadRequest as exc:
            detail = exc.message.lower()
            if "no text in the message to edit" in detail:
                sent = await bot.send_message(
                    chat_id=chat_id,
                    text=menu.text,
                    entities=menu.entities,
                    reply_markup=menu.markup,
                    parse_mode=None,
                )
                _migrate_message_bound_state(bot.id, chat_id, message_id, sent.message_id)
                await _safe_delete_message(bot, chat_id, message_id)
                return
            if not any(reason in detail for reason in (
                "message is not modified",
                "message to edit not found",
                "message can't be edited",
            )):
                raise
            return

    # 2. Photo -> Photo on the exact same product banner (in-place caption edit, zero flicker!)
    if current_photo_tok and target_photo is not None and current_photo_tok == target_photo.cache_token:
        caption, cap_entities = _prepare_photo_caption(menu.text, menu.entities)
        try:
            await bot.edit_message_caption(
                chat_id=chat_id,
                message_id=message_id,
                caption=caption,
                caption_entities=cap_entities,
                reply_markup=menu.markup,
                parse_mode=None,
            )
            cache.set(_photo_msg_key(bot.id, chat_id, message_id), target_photo.cache_token, PHOTO_STATE_TTL)
            return
        except TelegramBadRequest as exc:
            detail = exc.message.lower()
            if not any(reason in detail for reason in (
                "message is not modified",
                "message to edit not found",
                "message can't be edited",
            )):
                raise
            return

    # 3. Text -> Photo (or Banner A -> Banner B): send new photo card, migrate state, delete old message
    if target_photo is not None:
        caption, cap_entities = _prepare_photo_caption(menu.text, menu.entities)
        try:
            photo_arg, was_local_upload = await _resolve_banner_photo_input(bot.id, target_photo)
            sent = await bot.send_photo(
                chat_id=chat_id,
                photo=photo_arg,
                caption=caption,
                caption_entities=cap_entities,
                reply_markup=menu.markup,
                parse_mode=None,
            )
        except (TelegramBadRequest, OSError):
            # Graceful fallback if an external banner URL is unreachable: never block product sales!
            logger.warning("event=bot.product_banner outcome=fallback_text product_id=%s", target_photo.product_id)
            cache.delete(_photo_msg_key(bot.id, chat_id, message_id))
            if current_photo_tok:
                sent_txt = await bot.send_message(
                    chat_id=chat_id,
                    text=menu.text,
                    entities=menu.entities,
                    reply_markup=menu.markup,
                    parse_mode=None,
                )
                _migrate_message_bound_state(bot.id, chat_id, message_id, sent_txt.message_id)
                await _safe_delete_message(bot, chat_id, message_id)
            else:
                await _edit_menu(bot, chat_id, message_id, replace(menu, photo=None))
            return

        if was_local_upload and getattr(sent, "photo", None):
            cache.set(
                _uploaded_banner_fid_key(bot.id, target_photo.cache_token),
                sent.photo[-1].file_id,
                86400,
            )
        cache.delete(_photo_msg_key(bot.id, chat_id, message_id))
        cache.set(_photo_msg_key(bot.id, chat_id, sent.message_id), target_photo.cache_token, PHOTO_STATE_TTL)
        _migrate_message_bound_state(bot.id, chat_id, message_id, sent.message_id)
        await _safe_delete_message(bot, chat_id, message_id)
        return

    # 4. Photo -> Text (e.g. Back to Home, Payment Invoice, or Coupon/Input prompt)
    sent = await bot.send_message(
        chat_id=chat_id,
        text=menu.text,
        entities=menu.entities,
        reply_markup=menu.markup,
        parse_mode=None,
    )
    cache.delete(_photo_msg_key(bot.id, chat_id, message_id))
    _migrate_message_bound_state(bot.id, chat_id, message_id, sent.message_id)
    await _safe_delete_message(bot, chat_id, message_id)


def create_dispatcher() -> Dispatcher:
    threads = MenuThreads()
    threads.open()  # Executors acquire threads and database connections on first use.
    dispatcher = Dispatcher(disable_fsm=True, menu_threads=threads, sandbox_locks={}, wallet_locks={})
    dispatcher.message.middleware(_observe_handler)
    dispatcher.callback_query.middleware(_observe_handler)

    @dispatcher.update.outer_middleware()
    async def ignore_unknown_update(handler, event, data):
        # aiogram's fallback RuntimeWarning embeds the entire unrecognized Update.
        try:
            event.event_type
        except UpdateTypeLookupError:
            logger.warning("event=telegram.unknown_update outcome=rejected")
            return UNHANDLED
        return await handler(event, data)

    @dispatcher.startup()
    async def open_catalog():
        threads.open()

    @dispatcher.shutdown()
    async def close_catalog():
        await threads.close()

    dispatcher.pre_checkout_query.register(handle_pre_checkout)
    dispatcher.message.register(handle_successful_payment, F.successful_payment)
    dispatcher.message.register(start, CommandStart())
    dispatcher.message.register(wallet_command, Command("wallet"))
    dispatcher.message.register(invite_command, Command("invite", "referral"))
    dispatcher.message.register(support_command, Command("support", "ticket"))
    dispatcher.message.register(admin_command, Command("admin", "panel"))
    dispatcher.message.register(report_command, Command("report", "stats"))
    dispatcher.message.register(admin_tickets_command, Command("tickets"))
    dispatcher.message.register(alerts_command, Command("alerts"))
    dispatcher.message.register(joins_command, Command("joins", "channels"))
    dispatcher.message.register(loyalty_admin_command, Command("loyalty"))
    dispatcher.message.register(broadcast_admin_command, Command("broadcast"))
    dispatcher.message.register(manual_admin_command, Command("manual"))
    dispatcher.message.register(suppliers_admin_command, Command("suppliers", "resell"))
    dispatcher.message.register(vip_admin_command, Command("vip"))
    dispatcher.message.register(users_admin_command, Command("users"))
    dispatcher.message.register(bulk_admin_command, Command("bulk"))
    dispatcher.message.register(cards_admin_command, Command("cards", "c2c"))
    dispatcher.message.register(stock_admin_command, Command("stock", "catalog"))
    dispatcher.message.register(coupons_admin_command, Command("coupons", "discounts"))
    dispatcher.message.register(phone_admin_command, Command("phone", "antifraud"))
    dispatcher.message.register(features_admin_command, Command("features", "ux"))
    dispatcher.message.register(renewals_admin_command, Command("renewals"))
    dispatcher.message.register(backup_admin_command, Command("backup"))
    dispatcher.message.register(security_admin_command, Command("security", "maintenance"))
    dispatcher.message.register(operators_admin_command, Command("operators", "roles"))
    dispatcher.message.register(crypto_admin_command, Command("crypto"))
    dispatcher.message.register(faq_admin_command, Command("faq", "faqs"))
    dispatcher.message.register(bind_alerts_command, Command("bind_alerts", "set_alert_group"))
    dispatcher.message.register(buyer_contact_verification_input, F.contact)
    dispatcher.message.register(c2c_buyer_photo_input, F.photo, pending_buyer_c2c_receipt)
    dispatcher.message.register(ticket_photo_input, F.photo, pending_ticket_input)
    dispatcher.message.register(admin_stock_photo_input, F.photo, pending_admin_stock_input)
    dispatcher.message.register(admin_stock_document_input, F.document, pending_admin_stock_input)
    dispatcher.message.register(
        persistent_menu_button_handler,
        F.text.in_(bot_commands.ALL_PERSISTENT_MENU_BUTTONS),
    )
    dispatcher.message.register(buyer_phone_text_guard_input, F.text, pending_buyer_phone_text)
    dispatcher.message.register(search_input, F.text, pending_search)
    dispatcher.message.register(coupon_input, F.text, pending_coupon)
    dispatcher.message.register(quantity_text_input, F.text, pending_quantity_input)
    dispatcher.message.register(customer_account_input, F.text, pending_customer_account_input)
    dispatcher.message.register(topup_amount_input, F.text, pending_topup_amount)
    dispatcher.message.register(usd_topup_amount_input, F.text, pending_usd_topup_amount)
    dispatcher.message.register(c2c_buyer_text_input, F.text, pending_buyer_c2c_receipt)
    dispatcher.message.register(ticket_text_input, F.text, pending_ticket_input)
    dispatcher.message.register(admin_alert_text_input, F.text, pending_admin_alert_input)
    dispatcher.message.register(admin_join_text_input, F.text, pending_admin_join_input)
    dispatcher.message.register(admin_loyalty_text_input, F.text, pending_admin_loyalty_input)
    dispatcher.message.register(admin_broadcast_text_input, F.text, pending_admin_broadcast_input)
    dispatcher.message.register(admin_manual_text_input, F.text, pending_admin_manual_input)
    dispatcher.message.register(admin_supplier_text_input, F.text, pending_admin_supplier_input)
    dispatcher.message.register(admin_users_vip_text_input, F.text, pending_admin_users_vip_input)
    dispatcher.message.register(admin_bulk_text_input, F.text, pending_admin_bulk_input)
    dispatcher.message.register(admin_c2c_text_input, F.text, pending_admin_c2c_input)
    dispatcher.message.register(admin_stock_text_input, F.text, pending_admin_stock_input)
    dispatcher.message.register(admin_phone_text_input, F.text, pending_admin_phone_input)
    dispatcher.message.register(admin_renewal_text_input, F.text, pending_admin_renewal_input)
    dispatcher.message.register(admin_backup_text_input, F.text, pending_admin_backup_input)
    dispatcher.message.register(admin_security_text_input, F.text, pending_admin_security_input)
    dispatcher.message.register(admin_crypto_text_input, F.text, pending_admin_crypto_input)
    dispatcher.message.register(admin_faq_text_input, F.text, pending_admin_faq_input)
    dispatcher.inline_query.register(inline_catalog_search_handler)
    dispatcher.callback_query.register(navigate, F.data.startswith(("catalog:", CATEGORY_SELECTION_PREFIX, SEARCH_SELECTION_PREFIX)))
    return dispatcher
