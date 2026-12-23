"""
Фоновая генерация превью загруженных макетов.

Загрузка файла больше не ждёт Inkscape/Ghostscript: при сохранении
ставится флаг preview_pending, а этот обработчик по очереди строит
превью и убирает флаг. Запускается отдельным systemd-сервисом, чтобы
тяжёлый рендер не занимал Daphne и HTTP-запросы.

ЗАПУСК:
    python manage.py process_previews
    python manage.py process_previews --once
"""

import time

from django.core.management.base import BaseCommand
from django.db import close_old_connections
from django.db.models import Q
from django.utils import timezone

from web_orders.models import WebOrderItemFile, WebOrderPendingFile
from web_orders.previews import attach_preview_to_file


MAX_PREVIEW_ATTEMPTS = 2


class Command(BaseCommand):
    help = 'Фоновая генерация превью для загруженных файлов'

    def add_arguments(self, parser):
        parser.add_argument(
            '--once',
            action='store_true',
            help='Обработать только один файл и выйти',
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
            processed = self.process_one()

            if options['once']:
                break

            if not processed:
                time.sleep(options['sleep'])

    def process_one(self):
        # Сначала убираем заявки без файла — им превью не нужны.
        WebOrderItemFile.objects.filter(
            preview_pending=True,
        ).filter(Q(file__isnull=True) | Q(file='')).update(
            preview_pending=False,
        )
        WebOrderPendingFile.objects.filter(
            preview_pending=True,
        ).filter(Q(file__isnull=True) | Q(file='')).update(
            preview_pending=False,
        )

        candidates = []

        pending = (
            WebOrderPendingFile.objects
            .filter(preview_pending=True, file__isnull=False)
            .exclude(file='')
            .order_by('created_at', 'id')
            .first()
        )
        if pending is not None:
            candidates.append(('pending', pending))

        item = (
            WebOrderItemFile.objects
            .filter(preview_pending=True, file__isnull=False)
            .exclude(file='')
            .order_by('created_at', 'id')
            .first()
        )
        if item is not None:
            candidates.append(('item', item))

        if not candidates:
            return False

        kind, obj = min(
            candidates,
            key=lambda pair: pair[1].created_at or timezone.now(),
        )

        if obj.preview:
            obj.preview_pending = False
            obj.save(update_fields=['preview_pending'])
            return True

        if obj.preview_attempts >= MAX_PREVIEW_ATTEMPTS:
            obj.preview_pending = False
            obj.save(update_fields=['preview_pending'])
            self.stdout.write(
                f'Превью {kind} #{obj.pk}: лимит попыток исчерпан'
            )
            return True

        obj.preview_attempts += 1
        obj.save(update_fields=['preview_attempts'])

        success = attach_preview_to_file(obj)

        try:
            obj.preview_pending = False
            obj.save(update_fields=['preview_pending'])
        except Exception:
            # Запись могли удалить, пока шёл рендер (например, крестик
            # в /order). Это не ошибка обработчика.
            self.stdout.write(
                f'Превью {kind} #{obj.pk}: запись уже удалена'
            )
            return True

        if success:
            self.stdout.write(
                f'Превью {kind} #{obj.pk}: готово'
            )
        else:
            self.stdout.write(
                f'Превью {kind} #{obj.pk}: не получилось, останется логотип'
            )

        return True
