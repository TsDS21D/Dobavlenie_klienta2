# -*- coding: utf-8 -*-
"""
Management-команда восстановления из полной копии.

Запускается отдельным процессом (systemd-run) из интерфейса ИС:
    python manage.py restore_full_backup /path/to/upload.zip --job <hex> --files 1

Вручную с сервера тоже можно — но помните: база и media будут заменены.
"""

from django.core.management.base import BaseCommand, CommandError

from orders.full_restore import perform_restore


class Command(BaseCommand):
    help = 'Восстанавливает базу и файлы media из полной копии (full_backup_*.zip)'

    def add_arguments(self, parser):
        parser.add_argument('zip_path', help='путь к загруженному архиву полной копии')
        parser.add_argument('--job', default='', help='идентификатор задания (для статуса)')
        parser.add_argument('--files', default='1', help='1 — восстанавливать файлы media, 0 — только база')

    def handle(self, *args, **options):
        include_media = str(options['files']) != '0'
        ok, problems = perform_restore(
            options['zip_path'],
            include_media=include_media,
            job=options['job'],
        )
        if not ok:
            raise CommandError(
                'Восстановление завершено с ошибками: %s'
                % '; '.join(problems[:5])
            )
        self.stdout.write(self.style.SUCCESS('Восстановление завершено, расхождений нет.'))
