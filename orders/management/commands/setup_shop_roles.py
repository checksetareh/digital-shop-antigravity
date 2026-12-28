from django.contrib.auth.models import Group, Permission
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction


SUPPORT = "پشتیبانی فروشگاه"
CATALOG = "مدیر کاتالوگ"
OPERATIONS = "مدیر عملیات"


class Command(BaseCommand):
    help = "Create or synchronize the three shop admin groups without changing user memberships."

    @transaction.atomic
    def handle(self, *args, **options):
        sales_read = {"orders.view_order", "orders.view_deliveryjob"}
        catalog_models = (
            "category", "product", "productplan", "stockunit",
            "storefrontsettings", "storefrontbutton", "requiredjointarget", "discountcode",
            "supplierprovider",
        )
        catalog_read = {f"catalog.view_{model}" for model in catalog_models}
        catalog_write = {
            f"catalog.{verb}_{model}" for verb in ("add", "change")
            for model in catalog_models
        }
        join_target_manage = {
            "catalog.add_requiredjointarget",
            "catalog.change_requiredjointarget",
            "catalog.delete_requiredjointarget",
        }
        supplier_manage = {
            "catalog.add_supplierprovider",
            "catalog.change_supplierprovider",
            "catalog.delete_supplierprovider",
        }
        support_ticket_rw = {
            "orders.view_supportticket",
            "orders.change_supportticket",
            "orders.view_supportmessage",
            "orders.add_supportmessage",
        }
        roles = {
            SUPPORT: sales_read | support_ticket_rw | {
                "orders.view_customer",
                "orders.moderate_customer",
                "orders.view_vipprogramsettings",
                "orders.fulfill_manual_order",
                "orders.view_supplierfulfillmentjob",
                "orders.retry_supplier_order",
                "orders.view_destinationbankcard",
                "orders.view_cardtocardsubmission",
                "orders.view_stockwaitlistentry",
            },
            CATALOG: catalog_read | catalog_write | {
                "catalog.delete_requiredjointarget",
                "catalog.delete_supplierprovider",
                "orders.view_adminalertsettings",
                "orders.view_loyaltyrewardsettings",
                "orders.view_vipprogramsettings",
                "orders.view_broadcastcampaign",
                "orders.view_stockwaitlistentry",
                "orders.change_stockwaitlistentry",
            },
            OPERATIONS: sales_read | catalog_read | support_ticket_rw | join_target_manage | supplier_manage | {
                "orders.fulfill_manual_order",
                "orders.retry_supplier_order",
                "orders.view_supplierfulfillmentjob",
                "orders.moderate_customer",
                "orders.view_vipprogramsettings",
                "orders.add_vipprogramsettings",
                "orders.change_vipprogramsettings",
                "orders.view_supportnotification",
                "orders.view_adminalertsettings",
                "orders.add_adminalertsettings",
                "orders.change_adminalertsettings",
                "orders.view_adminalertevent",
                "orders.view_loyaltyrewardsettings",
                "orders.add_loyaltyrewardsettings",
                "orders.change_loyaltyrewardsettings",
                "orders.view_customernotification",
                "orders.view_broadcastcampaign",
                "orders.add_broadcastcampaign",
                "orders.change_broadcastcampaign",
                "orders.view_broadcastrecipient",
                "orders.retry_deliveryjob", "orders.view_ordersettlement", "orders.view_paymentreceipt",
                "orders.view_paymentattempt", "orders.view_wallettopup", "orders.view_customer",
                "orders.view_creditentry", "orders.add_creditentry", "orders.view_paymentgatewaysettings",
                "orders.add_paymentgatewaysettings", "orders.change_paymentgatewaysettings",
                "orders.view_destinationbankcard", "orders.add_destinationbankcard", "orders.change_destinationbankcard",
                "orders.view_cardtocardsubmission", "orders.review_card_to_card",
                "orders.view_stockwaitlistentry", "orders.change_stockwaitlistentry",
            },
        }
        permissions = {
            f"{perm.content_type.app_label}.{perm.codename}": perm
            for perm in Permission.objects.filter(content_type__app_label__in=["catalog", "orders"])
            .select_related("content_type")
        }
        if set.union(*roles.values()) - permissions.keys():
            raise CommandError("ابتدا migrationهای پروژه را اجرا کنید تا مجوزهای فروشگاه ساخته شوند.")
        for name, codes in roles.items():
            group, _ = Group.objects.get_or_create(name=name)
            group.permissions.set(permissions[code] for code in codes)
        self.stdout.write(self.style.SUCCESS("مجوزهای سه گروه فروشگاه تنظیم شد."))
