"""Async worker bridging external supplier API provisioning to private Telegram delivery & operator fallback alerts."""

import asyncio

from asgiref.sync import sync_to_async
from django.db import connections

from orders.suppliers import run_one_supplier_job_sync
from . import broadcast_worker, delivery_worker


def _run_one_sync() -> tuple[str, int | None]:
    try:
        return run_one_supplier_job_sync()
    finally:
        connections.close_all()


async def process_one_supplier_job(bot) -> bool:
    """Process one due SupplierFulfillmentJob; flush buyer delivery or operator fallback notification immediately."""
    outcome, _order_id = await asyncio.to_thread(_run_one_sync)
    if outcome == "idle":
        return False
    if outcome == "completed":
        try:
            await delivery_worker.process_one(bot)
        finally:
            await sync_to_async(connections.close_all)()
    elif outcome in ("fallback_manual", "failed"):
        await broadcast_worker.flush_customer_notifications(bot)
    return True


async def flush_supplier_jobs(bot, *, max_jobs: int = 8) -> int:
    """Drain up to `max_jobs` ready supplier fulfillment jobs right after checkout or retry."""
    processed = 0
    for _ in range(max_jobs):
        worked = await process_one_supplier_job(bot)
        if not worked:
            break
        processed += 1
    return processed
