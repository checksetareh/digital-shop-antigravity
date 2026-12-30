import asyncio
from time import monotonic

from aiogram import Bot
from aiogram.utils.token import TokenValidationError
from asgiref.sync import sync_to_async
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import InterfaceError, OperationalError, close_old_connections, connections

from config.operations import logger
from orders.auto_reconcile import reconcile_due_pending_web_transactions
from orders.backups import run_scheduled_auto_backup_if_due
from orders.renewals import enqueue_due_subscription_renewal_reminders
from orders.reservations import expire_due_reservations
from telegram_bot.alert_worker import process_one_admin_alert
from telegram_bot.broadcast_worker import (
    process_one_broadcast_recipient,
    process_one_customer_notification,
)
from telegram_bot.db_connections import close_worker_connection, configure_worker_connection
from telegram_bot.delivery_worker import process_one
from telegram_bot.supplier_worker import process_one_supplier_job
from telegram_bot.support_worker import process_one_support_notification
from telegram_bot.transport import make_session


class Command(BaseCommand):
    help = "Process private Telegram deliveries and expire due reservations."

    def add_arguments(self, parser):
        parser.add_argument("--once", action="store_true", help="Check expiry and process at most one delivery, then exit.")

    def handle(self, *args, **options):
        token = settings.TELEGRAM_BOT_TOKEN.strip()
        if not token:
            raise CommandError("برای تحویل، TELEGRAM_BOT_TOKEN را تنظیم کنید.")
        try:
            asyncio.run(self.work(token, once=options["once"], verbose=options["verbosity"] > 0))
        except TokenValidationError:
            raise CommandError("توکن worker معتبر نیست.") from None
        except KeyboardInterrupt:
            pass
        except CommandError:
            raise
        except Exception:
            logger.error("event=worker.runtime outcome=error")
            raise CommandError("اجرای worker با خطای غیرمنتظره متوقف شد.") from None

    async def work(self, token, *, once, verbose):
        async with Bot(token, session=make_session(settings.TELEGRAM_PROXY_URL)) as bot:
            next_expiry = monotonic()
            if verbose and not once:
                self.stdout.write("Delivery worker running. Press Ctrl+C to stop.")
            try:
                await sync_to_async(configure_worker_connection)()
                while True:
                    try:
                        await sync_to_async(close_old_connections)()
                        if monotonic() >= next_expiry:
                            try:
                                await sync_to_async(reconcile_due_pending_web_transactions)()
                            except Exception:
                                logger.warning("event=worker.auto_reconcile outcome=error")
                            await sync_to_async(expire_due_reservations)()
                            try:
                                await sync_to_async(enqueue_due_subscription_renewal_reminders)()
                            except Exception:
                                logger.warning("event=worker.renewal_reminders outcome=error")
                            if not once:
                                try:
                                    await run_scheduled_auto_backup_if_due(bot)
                                except Exception:
                                    logger.warning("event=worker.auto_backup outcome=error")
                            next_expiry = monotonic() + 60
                        worked = await process_one_supplier_job(bot)
                        if not worked:
                            worked = await process_one(bot)
                        if not worked:
                            worked = await process_one_support_notification(bot)
                        if not worked:
                            worked = await process_one_admin_alert(bot)
                        if not worked:
                            worked = await process_one_customer_notification(bot)
                        if not worked:
                            worked = await process_one_broadcast_recipient(bot)
                            if worked and not once:
                                await asyncio.sleep(0.05)
                    except (OperationalError, InterfaceError):
                        await sync_to_async(connections.close_all)()
                        logger.warning("event=worker.database outcome=unavailable")
                        if once:
                            raise CommandError("پایگاه داده در دسترس نیست.") from None
                        await asyncio.sleep(5)
                        continue
                    if once:
                        if verbose:
                            self.stdout.write(f"delivery_attempted={int(worked)}")
                        return
                    if not worked:
                        await asyncio.sleep(2)
            finally:
                await sync_to_async(close_worker_connection)()
