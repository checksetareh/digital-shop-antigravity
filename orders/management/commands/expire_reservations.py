from django.core.management.base import BaseCommand, CommandError

from orders.reservations import expire_due_reservations


class Command(BaseCommand):
    help = "بررسی رزروهای سررسیدشده و آزادسازی واحدهای واجد شرایط"

    def add_arguments(self, parser):
        parser.add_argument("--limit", type=int, default=200)

    def handle(self, *args, **options):
        if options["limit"] < 1:
            raise CommandError("--limit must be positive.")
        checked, busy = expire_due_reservations(options["limit"])
        if options["verbosity"]:
            self.stdout.write(f"checked={checked} busy={busy}")
