from django.contrib import admin
from django.urls import path

from orders.views import gateway_payment_return, zibal_sandbox_return
from .zibal_sandbox import RETURN_PATH

urlpatterns = [
    path("admin/", admin.site.urls),
    path("payments/return/<str:provider>/<str:token>/", gateway_payment_return, name="gateway_payment_return"),
    path(RETURN_PATH.lstrip("/"), zibal_sandbox_return, name="zibal_sandbox_return"),
    path(RETURN_PATH.lstrip("/") + "<str:token>/", zibal_sandbox_return, name="zibal_sandbox_attempt_return"),
]
