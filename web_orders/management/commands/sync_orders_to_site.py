"""
Фоновая отправка полных снимков заказов на сайт bukva-a.ru.

Запускается отдельным systemd-сервисом (beauty-order-sync.service),
чтобы HTTP-запрос к сайту не задерживал работу менеджера в ИС.

ЗАПУСК:
    python manage.py sync_orders_to_site
    python manage.py sync_orders_to_site --once
"""
import time

from django.core.management.base import BaseCommand
from django.db import close_old_connections

from web_orders.site_sync import process_one_sync_job


class Command(BaseCommand):
    help = 'Отправка изменений заказов ИС и составных данных на сайт'

    def add_arguments(self, parser):
        parser.add_argument(
            '--once',
            action='store_true',
            help='Обработать одно задание и выйти',
        )
        parser.add_argument(
            '--sleep',
            type=float,
            default=2.0,
            help='Пауза, если очередь пуста (секунды)',
        )

    def handle(self, *args, **options):
        while True:
            close_old_connections()
            processed = process_one_sync_job()

            if options['once']:
                break

            if not processed:
                time.sleep(options['sleep'])
