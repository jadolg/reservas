import logging
import time

from django.core.management.base import BaseCommand
from django.db import close_old_connections

from booking.gcal import push_changes
from booking.notifications import send_due

log = logging.getLogger(__name__)


class Command(BaseCommand):
    help = "Send emails and copy appointments to the linked calendar."

    def add_arguments(self, parser):
        parser.add_argument("--once", action="store_true", help="Run once and exit.")

    def handle(self, *args, once=False, **options):
        while True:
            close_old_connections()
            for job in (send_due, push_changes):
                try:
                    job()
                except Exception:
                    log.exception("%s failed", job.__name__)
            if once:
                return
            time.sleep(10)
