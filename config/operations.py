"""Operational events use fixed names/outcomes and optional integer database IDs."""

import logging
from contextlib import contextmanager
from time import perf_counter


logger = logging.getLogger("shop.operations")


def record_operation(event, started, *, outcome="ok", order_id=None):
    if outcome in ("error", "invalid_response", "invalid_delivery"):
        level = logging.ERROR
    elif outcome in ("ok", "delivered", "completed", "polling", "stale", "rejected"):
        level = logging.INFO
    else:
        level = logging.WARNING
    identifier = f" order_id={order_id}" if type(order_id) is int else ""
    logger.log(level, "event=%s outcome=%s duration_ms=%.3f%s",
               event, outcome, (perf_counter() - started) * 1000, identifier)


@contextmanager
def observe(event, *, expected=()):
    started = perf_counter()
    try:
        yield
    except expected:
        record_operation(event, started, outcome="rejected")
        raise
    except Exception:
        record_operation(event, started, outcome="error")
        raise
    else:
        record_operation(event, started)


class TelegramRuntimeFormatter(logging.Formatter):
    """SDK errors can include serialized Updates, requests and tracebacks."""

    def format(self, record):
        return f"event=telegram.runtime level={record.levelname}"
