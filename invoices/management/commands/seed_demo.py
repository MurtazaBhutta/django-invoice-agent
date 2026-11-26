from django.core.management.base import BaseCommand

from invoices.evaluation import load_world
from invoices.models import Tenant


class Command(BaseCommand):
    help = "Create the synthetic demo tenant (suppliers, sites, jobs) and print its API key."

    def add_arguments(self, parser):
        parser.add_argument(
            "--key-file", help="also write the API key to this file (used by the Docker demo)"
        )

    def handle(self, *args, key_file=None, **options):
        if Tenant.objects.filter(slug="northfield").exists():
            self.stdout.write("Demo tenant already exists; delete it to get a fresh API key.")
            return
        tenant, api_key = load_world()
        if key_file:
            with open(key_file, "w", encoding="utf-8") as fh:
                fh.write(api_key)
        self.stdout.write(f"Created tenant {tenant.name!r}.")
        self.stdout.write(f"API key (shown once): {api_key}")
