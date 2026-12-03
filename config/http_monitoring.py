import logging
from time import perf_counter

from .operations import record_operation


def admin_timing(get_response):
    def middleware(request):
        started = perf_counter()
        response = get_response(request)
        match = request.resolver_match
        if match and match.namespace == "admin":
            event = "admin.orders" if match.url_name == "orders_order_changelist" else "admin.request"
            if response.status_code >= 500:
                outcome = "error"
            elif response.status_code >= 400:
                outcome = "rejected"
            else:
                outcome = "ok"
            record_operation(event, started, outcome=outcome)
        return response

    return middleware


class SafeHttpFormatter(logging.Formatter):
    """The development server's raw request line may include a private search or URL."""

    def format(self, record):
        status = getattr(record, "status_code", None)
        code = f" status={status}" if isinstance(status, int) else ""
        return f"event=http.request level={record.levelname}{code}"
