"""
Команда наполнения приложения «Сроки» значениями по умолчанию.

Создаёт четыре уровня сроков, если таблица пуста:
    до 2 000 ₽     — 1 рабочий день
    до 12 000 ₽    — 2 рабочих дня
    до 30 000 ₽    — 3 рабочих дня
    свыше          — 4 рабочих дня

Настройки (отсечка 18:00, готовность 15:00, окно 11:00–17:00) создаются
автоматически при первом обращении к ним, здесь их не трогаем.

Запуск:
    python manage.py seed_sroki
"""

from decimal import Decimal

from django.core.management.base import BaseCommand

from sroki.models import LeadTimeTier


class Command(BaseCommand):
    help = 'Создаёт уровни сроков по умолчанию (если таблица пуста)'

    def handle(self, *args, **options):
        if LeadTimeTier.objects.exists():
            self.stdout.write(self.style.WARNING(
                'Уровни сроков уже заданы — ничего не меняю.'
            ))
            return

        defaults = [
            (Decimal('2000.00'), 1, 10),
            (Decimal('12000.00'), 2, 20),
            (Decimal('30000.00'), 3, 30),
            (None, 4, 40),
        ]

        for max_amount, days, sort in defaults:
            LeadTimeTier.objects.create(
                max_amount=max_amount,
                days=days,
                sort=sort,
            )

        self.stdout.write(self.style.SUCCESS(
            f'Создано уровней: {len(defaults)}'
        ))