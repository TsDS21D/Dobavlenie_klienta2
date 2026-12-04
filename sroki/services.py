"""
services.py для приложения sroki

Расчёт сроков изготовления и доставки.

Правила (согласованы 01.12.2026):
  • до 2 000 ₽ — 1 рабочий день, до 12 000 ₽ — 2,
    до 30 000 ₽ — 3, свыше — 4;
  • сумма — изделия без доставки, после скидок;
  • если событие (заказ или оплата) произошло в час отсечки или позже,
    отсчёт начинается со следующего календарного дня;
  • старт — сама точка отсчёта, если это рабочий день, иначе первый
    рабочий день после неё;
  • готовность — через N рабочих дней после старта, в час готовности;
  • доставка — следующий рабочий день после готовности.

Рабочий день определяется по календарю: если на дату есть запись
working — рабочий, off — выходной. Если записи нет: пн–пт рабочий,
сб–вс выходной.
"""

from datetime import date, datetime, time, timedelta
from decimal import Decimal

from django.utils import timezone

from .models import CalendarDay, LeadTimeTier, TermSettings


def is_working_day(day: date) -> bool:
    """Рабочий ли день по календарю (с учётом отметок)."""
    record = CalendarDay.objects.filter(date=day).first()

    if record is not None:
        return record.kind == CalendarDay.KIND_WORKING

    # Записи нет — обычное правило: будни рабочие, выходные нет.
    return day.weekday() < 5


def next_working_day(day: date) -> date:
    """Первый рабочий день строго после указанной даты."""
    current = day + timedelta(days=1)
    while not is_working_day(current):
        current += timedelta(days=1)
    return current


def add_working_days(start: date, days: int) -> date:
    """
    Прибавляет N рабочих дней к старту.

    start не считается первым днём: add_working_days(вторник, 2) = четверг.
    """
    current = start
    remaining = max(0, int(days))

    while remaining > 0:
        current = next_working_day(current)
        remaining -= 1

    return current


def tier_days_for_amount(amount: Decimal) -> int:
    """
    Сколько рабочих дней положено за сумму изделий.

    Уровни берутся из базы, отсортированные по возрастанию суммы.
    Сравнение строгое: сумма, равная границе, попадает в следующий уровень.
    Если уровней нет, действует значение по умолчанию — 2 дня.
    """
    amount = Decimal(str(amount or '0'))

    for tier in LeadTimeTier.objects.all():
        if tier.max_amount is None:
            return int(tier.days)
        if amount < tier.max_amount:
            return int(tier.days)

    return 2


def compute_terms(amount, moment=None, is_delivery=False):
    """
    Считает сроки для суммы и момента события.

    :param amount:      сумма изделий без доставки (Decimal, str или число);
    :param moment:      aware datetime события (по умолчанию — сейчас);
    :param is_delivery: нужна ли дата доставки;
    :return: словарь:
        {
            'days': int,              # рабочих дней по уровню
            'base_date': date,        # точка отсчёта
            'start_date': date,       # старт производства
            'ready_date': date,       # дата готовности
            'ready_at': datetime,     # дата и время готовности (aware)
            'delivery_date': date|None,
            'ready_hour': int,
            'delivery_from': int,
            'delivery_to': int,
        }
    """
    settings_obj = TermSettings.load()

    if moment is None:
        moment = timezone.now()

    local_moment = timezone.localtime(moment)

    # Точка отсчёта: сегодня, если до часа отсечки; иначе — завтра.
    base_date = local_moment.date()
    if local_moment.hour >= settings_obj.cutoff_hour:
        base_date = base_date + timedelta(days=1)

    days = tier_days_for_amount(amount)

    # День заказа считается первым днём производства, если это рабочий
    # день и заказ успели оформить до отсечки. Иначе старт — следующий
    # рабочий день.
    if is_working_day(base_date):
        start_date = base_date
    else:
        start_date = next_working_day(base_date)

    ready_date = add_working_days(start_date, days)

    tz = timezone.get_current_timezone()
    ready_at = timezone.make_aware(
        datetime.combine(
            ready_date,
            time(settings_obj.ready_hour, 0),
        ),
        tz,
    )

    delivery_date = None
    if is_delivery:
        delivery_date = next_working_day(ready_date)

    return {
        'days': days,
        'base_date': base_date,
        'start_date': start_date,
        'ready_date': ready_date,
        'ready_at': ready_at,
        'delivery_date': delivery_date,
        'ready_hour': settings_obj.ready_hour,
        'delivery_from': settings_obj.delivery_from,
        'delivery_to': settings_obj.delivery_to,
    }