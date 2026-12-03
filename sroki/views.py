"""
views.py для приложения sroki

Страницы «Сроки»:
  • index           — календарь на год: 12 месяцев сеткой 4×3;
  • tiers           — уровни сроков;
  • settings_view   — настройки расчёта;
  • api_set_day     — AJAX-переключение дня (рабочий / выходной);
  • api_load_month  — AJAX-загрузка месяца из производственного календаря.

День хранится двумя значениями: working (рабочий) или off (выходной).
Если у дня нет записи, он считается по умолчанию: пн–пт рабочий, сб–вс выходной.
Месяц считается заполненным, когда запись есть на каждый его день.
"""

import json
import urllib.error
import urllib.request
from calendar import monthrange
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

from django.db import transaction
from django.http import JsonResponse
from django.shortcuts import render
from django.views.decorators.http import require_POST

from .models import CalendarDay, LeadTimeTier, TermSettings


MONTH_NAMES = [
    '', 'Январь', 'Февраль', 'Март', 'Апрель', 'Май', 'Июнь',
    'Июль', 'Август', 'Сентябрь', 'Октябрь', 'Ноябрь', 'Декабрь',
]

WEEKDAY_NAMES = ['Пн', 'Вт', 'Ср', 'Чт', 'Пт', 'Сб', 'Вс']

CALENDAR_API_URL = 'https://isdayoff.ru/api/getdata'


def _month_grid(year, month):
    """
    Список недель месяца: каждая неделя — 7 элементов,
    где элемент либо date, либо None (пустая клетка).
    Неделя начинается с понедельника.
    """
    first_day = date(year, month, 1)
    days_in_month = monthrange(year, month)[1]

    cells = [None] * first_day.weekday()

    for day_number in range(1, days_in_month + 1):
        cells.append(date(year, month, day_number))

    while len(cells) % 7:
        cells.append(None)

    return [cells[i:i + 7] for i in range(0, len(cells), 7)]


def _build_month(year, month, marks, filled):
    """
    Готовит месяц для шаблона.

    marks  — словарь {date: kind} с отметками из базы;
    filled — True, если запись есть на каждый день месяца.
    """
    rows = []

    for week in _month_grid(year, month):
        row = []
        for cell in week:
            if cell is None:
                row.append({'date': None})
                continue

            kind = marks.get(cell, '')
            is_weekend = cell.weekday() >= 5

            row.append({
                'date': cell,
                'day': cell.day,
                'kind': kind,
                'is_weekend': is_weekend,
                'is_today': cell == date.today(),
            })
        rows.append(row)

    return {
        'number': month,
        'name': MONTH_NAMES[month],
        'rows': rows,
        'filled': filled,
    }


def index(request):
    """Календарь на год: 12 месяцев сеткой."""
    today = date.today()

    try:
        year = int(request.GET.get('year', today.year))
    except (TypeError, ValueError):
        year = today.year

    if not (1900 <= year <= 2100):
        year = today.year

    # Все отметки выбранного года одним запросом.
    marks = {}
    counts = {}

    for item in CalendarDay.objects.filter(date__year=year):
        marks[item.date] = item.kind
        counts[item.date.month] = counts.get(item.date.month, 0) + 1

    months = []
    for month in range(1, 13):
        days_in_month = monthrange(year, month)[1]
        filled = counts.get(month, 0) >= days_in_month
        months.append(_build_month(year, month, marks, filled))

    context = {
        'active_app': 'sroki',
        'year': year,
        'months': months,
        'weekday_names': WEEKDAY_NAMES,
        'today': today,
        'prev_year': year - 1,
        'next_year': year + 1,
    }
    return render(request, 'sroki/index.html', context)


def tiers(request):
    """Уровни сроков."""
    context = {
        'active_app': 'sroki',
        'tiers': LeadTimeTier.objects.all(),
        'settings': TermSettings.load(),
    }
    return render(request, 'sroki/tiers.html', context)


def settings_view(request):
    """Настройки расчёта сроков."""
    context = {
        'active_app': 'sroki',
        'settings': TermSettings.load(),
    }
    return render(request, 'sroki/settings.html', context)


@require_POST
def api_set_day(request):
    """
    Переключает день: рабочий / выходной / без отметки.

    Принимает JSON:
        {"date": "2026-12-31", "kind": "working" | "off" | ""}

    kind = "" — удалить отметку; день снова считается по умолчанию.
    """
    try:
        payload = json.loads(request.body.decode('utf-8') or '{}')
    except (ValueError, UnicodeDecodeError):
        return JsonResponse({'ok': False, 'error': 'Некорректный JSON'}, status=400)

    raw_date = (payload.get('date') or '').strip()
    kind = (payload.get('kind') or '').strip()

    if kind not in ('', CalendarDay.KIND_WORKING, CalendarDay.KIND_OFF):
        return JsonResponse({'ok': False, 'error': 'Неизвестный тип дня'}, status=400)

    try:
        day = datetime.strptime(raw_date, '%Y-%m-%d').date()
    except ValueError:
        return JsonResponse({'ok': False, 'error': 'Некорректная дата'}, status=400)

    existed = CalendarDay.objects.filter(date=day).first()

    if kind == '':
        if existed:
            existed.delete()
        return JsonResponse({'ok': True, 'date': day.isoformat(), 'kind': ''})

    user = request.user if request.user.is_authenticated else None

    if existed:
        existed.kind = kind
        existed.updated_by = user
        existed.save(update_fields=['kind', 'updated_by', 'updated_at'])
    else:
        CalendarDay.objects.create(date=day, kind=kind, updated_by=user)

    return JsonResponse({'ok': True, 'date': day.isoformat(), 'kind': kind})


# ============================================================================
# ЗАГРУЗКА ПРОИЗВОДСТВЕННОГО КАЛЕНДАРЯ ИЗ ИНТЕРНЕТА
# ============================================================================

def _fetch_month_bits(year, month):
    """
    Забирает календарь месяца с isdayoff.ru.

    Возвращает строку из «0» и «1» длиной в число дней месяца:
      0 — рабочий день, 1 — выходной или праздник.
    """
    url = f'{CALENDAR_API_URL}?year={year}&month={month}'

    try:
        with urllib.request.urlopen(url, timeout=15) as response:
            raw = response.read().decode('ascii', 'replace').strip()
    except (urllib.error.URLError, TimeoutError) as error:
        raise ValueError(f'Сервис календаря недоступен: {error}') from error

    days_in_month = monthrange(year, month)[1]

    if len(raw) != days_in_month or any(ch not in '01' for ch in raw):
        raise ValueError(f'Сервис вернул неожиданный ответ: {raw[:50]}')

    return raw


@require_POST
def api_load_month(request):
    """
    Загружает календарь одного месяца и сохраняет запись на каждый день.

    Принимает JSON: {"year": 2026, "month": 12}

    0 от сервиса → working, 1 → off. После загрузки месяц считается
    заполненным, и календарь раскрашивает все дни.
    """
    try:
        payload = json.loads(request.body.decode('utf-8') or '{}')
    except (ValueError, UnicodeDecodeError):
        return JsonResponse({'ok': False, 'error': 'Некорректный JSON'}, status=400)

    try:
        year = int(payload.get('year'))
        month = int(payload.get('month'))
    except (TypeError, ValueError):
        return JsonResponse({'ok': False, 'error': 'Некорректный год или месяц'}, status=400)

    if not (1900 <= year <= 2100) or not (1 <= month <= 12):
        return JsonResponse({'ok': False, 'error': 'Год или месяц вне диапазона'}, status=400)

    try:
        bits = _fetch_month_bits(year, month)
    except ValueError as error:
        return JsonResponse({'ok': False, 'error': str(error)}, status=502)

    days_in_month = monthrange(year, month)[1]
    result = {}

    user = request.user if request.user.is_authenticated else None

    for day_number in range(1, days_in_month + 1):
        day = date(year, month, day_number)
        kind = CalendarDay.KIND_OFF if bits[day_number - 1] == '1' else CalendarDay.KIND_WORKING

        existed = CalendarDay.objects.filter(date=day).first()

        if existed:
            existed.kind = kind
            existed.updated_by = user
            existed.save(update_fields=['kind', 'updated_by', 'updated_at'])
        else:
            CalendarDay.objects.create(date=day, kind=kind, updated_by=user)

        result[day.isoformat()] = kind

    return JsonResponse({
        'ok': True,
        'year': year,
        'month': month,
        'days': result,
    })


# ============================================================================
# УРОВНИ СРОКОВ: СОХРАНЕНИЕ
# ============================================================================

@require_POST
def api_save_tiers(request):
    """
    Сохраняет таблицу уровней сроков целиком.

    Принимает JSON:
        {"rows": [
            {"max_amount": "2000.00", "days": 1},
            {"max_amount": "12000.00", "days": 2},
            {"max_amount": "", "days": 4}
        ]}

    Правила:
      • дней — от 1 до 90;
      • сумма — положительное число или пусто;
      • пустая сумма допустима только в последней строке («свыше»);
      • суммы должны возрастать.

    Старые уровни заменяются новыми.
    """
    try:
        payload = json.loads(request.body.decode('utf-8') or '{}')
    except (ValueError, UnicodeDecodeError):
        return JsonResponse({'ok': False, 'error': 'Некорректный JSON'}, status=400)

    rows = payload.get('rows') or []

    if not isinstance(rows, list) or not rows:
        return JsonResponse({'ok': False, 'error': 'Нужен хотя бы один уровень'}, status=400)

    parsed = []

    for index, row in enumerate(rows, start=1):
        try:
            days = int(row.get('days'))
        except (TypeError, ValueError):
            return JsonResponse(
                {'ok': False, 'error': f'Строка {index}: дни должны быть числом'},
                status=400,
            )

        if not (1 <= days <= 90):
            return JsonResponse(
                {'ok': False, 'error': f'Строка {index}: дней должно быть от 1 до 90'},
                status=400,
            )

        raw_amount = (row.get('max_amount') or '').strip().replace(',', '.')

        if raw_amount == '':
            amount = None
        else:
            try:
                amount = Decimal(raw_amount)
            except (InvalidOperation, ValueError):
                return JsonResponse(
                    {'ok': False, 'error': f'Строка {index}: некорректная сумма'},
                    status=400,
                )

            if amount <= 0:
                return JsonResponse(
                    {'ok': False, 'error': f'Строка {index}: сумма должна быть больше нуля'},
                    status=400,
                )

        parsed.append((amount, days))

    last_index = len(parsed) - 1

    for index, (amount, _days) in enumerate(parsed):
        if amount is None and index != last_index:
            return JsonResponse(
                {'ok': False, 'error': 'Пустая сумма допустима только в последней строке'},
                status=400,
            )

        if amount is not None and index == last_index:
            return JsonResponse(
                {'ok': False, 'error': 'У последней строки сумма должна быть пустой («свыше»)'},
                status=400,
            )

        if index > 0:
            previous_amount = parsed[index - 1][0]
            if previous_amount is not None and amount is not None and amount <= previous_amount:
                return JsonResponse(
                    {'ok': False, 'error': f'Строка {index + 1}: сумма должна быть больше предыдущей'},
                    status=400,
                )

    with transaction.atomic():
        LeadTimeTier.objects.all().delete()
        for position, (amount, days) in enumerate(parsed, start=1):
            LeadTimeTier.objects.create(
                max_amount=amount,
                days=days,
                sort=position * 10,
            )

    return JsonResponse({'ok': True, 'count': len(parsed)})


# ============================================================================
# НАСТРОЙКИ РАСЧЁТА: СОХРАНЕНИЕ
# ============================================================================

@require_POST
def api_save_settings(request):
    """
    Сохраняет настройки расчёта сроков.

    Принимает JSON:
        {"cutoff_hour": 18, "ready_hour": 15,
         "delivery_from": 11, "delivery_to": 17}

    Часы — целые от 0 до 23; начало окна доставки меньше конца.
    """
    try:
        payload = json.loads(request.body.decode('utf-8') or '{}')
    except (ValueError, UnicodeDecodeError):
        return JsonResponse({'ok': False, 'error': 'Некорректный JSON'}, status=400)

    values = {}

    for field in ('cutoff_hour', 'ready_hour', 'delivery_from', 'delivery_to'):
        try:
            value = int(payload.get(field))
        except (TypeError, ValueError):
            return JsonResponse(
                {'ok': False, 'error': 'Все значения должны быть целыми числами'},
                status=400,
            )

        if not (0 <= value <= 23):
            return JsonResponse(
                {'ok': False, 'error': 'Часы должны быть от 0 до 23'},
                status=400,
            )

        values[field] = value

    if values['delivery_from'] >= values['delivery_to']:
        return JsonResponse(
            {'ok': False, 'error': 'Начало окна доставки должно быть раньше конца'},
            status=400,
        )

    settings_obj = TermSettings.load()

    for field, value in values.items():
        setattr(settings_obj, field, value)

    settings_obj.save()

    return JsonResponse({'ok': True})