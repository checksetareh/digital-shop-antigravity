from django.contrib.admin.apps import AdminConfig
from django.conf import settings


class StoreAdminConfig(AdminConfig):
    default_site = "config.admin_site.StoreAdminSite"

    def ready(self):
        super().ready()
        if settings.ZIBAL_SANDBOX_ENABLED:
            from .zibal_sandbox import require_sandbox
            require_sandbox()
