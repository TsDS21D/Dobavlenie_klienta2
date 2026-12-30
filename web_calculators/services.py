# web_calculators/services.py
"""
Сервисный слой приложения "Веб-калькуляторы".

Здесь сосредоточена вся логика расчёта публичного калькулятора:
- подготовка структуры опций для сайта (get_options),
- расчёт заказа по параметрам клиента (calculate_price).

Оба входа НЕ ПИШУТ В БД. Все объекты — PrintComponent, VichisliniyaListovModel,
VichisliniyaMultipageModel, Laminate, AdditionalWork — создаются в памяти
и используются только для расчёта. Это даёт высокую скорость (нет INSERT'ов)
и не засоряет базу тысячами временных записей.

Все ошибки валидации бросаются как OrderCalculationError — view ловит их
и превращает в JSON со статусом 400.
"""

# ===== СТАНДАРТНЫЕ ИМПОРТЫ =====
import logging
import math
import os
from decimal import Decimal, InvalidOperation

from django.conf import settings
from django.urls import reverse

# ============================================================================
# ОБЩИЕ ДАННЫЕ МОДУЛЯ
# ============================================================================
# Логгер — чтобы ошибки обмена с Moguta не терялись, но и не роняли
# сохранение названия просчёта.
logger = logging.getLogger(__name__)

# Расшифровка комбинаций печати. Используется в двух местах:
#   1. в названии изделия (build_webcalc_title);
#   2. в характеристиках товара (build_product_for_webcalc).
# Вынесено на уровень модуля, чтобы не держать два одинаковых словаря.
COMBO_TEXTS = {
    'color_single': 'цветная односторонняя',
    'color_duplex': 'цветная двусторонняя',
    'bw_single':    'ч/б односторонняя',
    'bw_duplex':    'ч/б двусторонняя',
}

# Название и подсказка поля «Количество» по умолчанию. В админке у связки
# «компонент ↔ работа» можно задать свои (quantity_label, quantity_hint);
# здесь — значения, если они не заполнены.
DEFAULT_QUANTITY_LABEL = 'Количество макетов'
DEFAULT_QUANTITY_HINT = (
    'Количество уникальных макетов в тираже. '
    'Если у вас 200 одинаковых визиток — это 1 макет. '
    'Если по 100 шт. с разными данными для двух человек — это 2 макета.'
)


def _quantity_hint(link):
    """Подсказка к полю количества: своя, стандартная или никакой."""
    if link.quantity_hint:
        return link.quantity_hint
    if not link.quantity_label:
        return DEFAULT_QUANTITY_HINT
    return ''

# ===== ИМПОРТЫ DJANGO =====
from django.db import transaction

# ===== ИМПОРТЫ МОДЕЛЕЙ =====
from calculator.models_lamination import Laminate
from calculator.models_list_proschet import Proschet, PrintComponent, AdditionalWork
# Единое правило округления «цена за штуку вверх» — то же, что
# на странице просчёта и в API для сайта.
from calculator.services_webcalc import apply_unit_price_rounding
from vichisliniya_listov.models import VichisliniyaListovModel
from vichisliniya_listov.multipage_models import VichisliniyaMultipageModel
from print_price.utils import calculate_price_for_printer_and_copies
from sklad.models import Material
from spravochnik_dopolnitelnyh_rabot.models import Work
from spravochnik_dopolnitelnyh_rabot.utils import (
    calculate_price_for_work,
    calculate_price_for_work_by_circulation,
    calculate_price_for_work_by_quantity,
)

from .models import WebCalculator, WebCalculatorComponent


# ============================================================================
# ИСКЛЮЧЕНИЕ
# ============================================================================

class OrderCalculationError(Exception):
    """
    Ошибка валидации или расчёта. Содержит код ошибки (error_code) и
    произвольные детали (details) — чтобы клиент мог их обработать.
    """
    def __init__(self, message, error_code='validation_error', details=None):
        super().__init__(message)
        self.message = message
        self.error_code = error_code
        self.details = details or {}

    def to_dict(self):
        """Возвращает словарь для JSON-ответа."""
        return {
            'success': False,
            'error': self.message,
            'error_code': self.error_code,
            'details': self.details,
        }


# ============================================================================
# ПУБЛИЧНЫЙ ВХОД: OPTIONS
# ============================================================================

def _webcalc_file_url(file_field):
    """Абсолютный HTTPS-URL загруженного файла ИС или пустая строка."""
    if not file_field:
        return ''
    url = file_field.url
    if url.startswith('http://') or url.startswith('https://'):
        return url
    base = getattr(settings, 'WEB_ORDER_PUBLIC_BASE_URL', 'https://beauty-print.ru')
    return base.rstrip('/') + url


def _paper_preview_images(paper_link):
    """До двух картинок материала: уменьшенная и полная."""
    images = []
    for preview_field, full_field in (
        (paper_link.preview_image_1, paper_link.full_image_1),
        (paper_link.preview_image_2, paper_link.full_image_2),
    ):
        preview_url = _webcalc_file_url(preview_field)
        full_url = _webcalc_file_url(full_field)
        if not preview_url and not full_url:
            continue
        images.append({
            'preview': preview_url or full_url,
            'full': full_url or preview_url,
        })
    return images


def get_options(calculator):
    """
    Возвращает структуру опций веб-калькулятора для внешнего сайта.
    Сайт по этому ответу строит форму: выпадающие списки бумаг, плёнок,
    работы, допустимые комбинации печати и т.д.
    """
    # Пресеты тиража (значения, которые клиент видит в выпадающем списке).
    circulation_presets = [
        p.value for p in calculator.circulation_presets.all().order_by('order', 'value')
    ]

    # Пресеты количества (для работ с флагом show_quantity).
    quantity_presets = [
        p.value for p in calculator.quantity_presets.all().order_by('order', 'value')
    ]

    components_data = []
    for comp in calculator.components.all().order_by('order', 'id'):
        # Собираем разрешённые комбинации печати.
        print_options = []
        if comp.allow_color_single:
            print_options.append({'value': 'color_single', 'label': 'Цветная односторонняя'})
        if comp.allow_color_duplex:
            print_options.append({'value': 'color_duplex', 'label': 'Цветная двусторонняя'})
        if comp.allow_bw_single:
            print_options.append({'value': 'bw_single', 'label': 'Ч/б односторонняя'})
        if comp.allow_bw_duplex:
            print_options.append({'value': 'bw_duplex', 'label': 'Ч/б двусторонняя'})

        # Бумаги: в API отдаём клиентское название, а если его нет —
        # полное складское. Привязка — через новую модель papers.
        #
        # allow_lamination — можно ли ламинировать эту бумагу в данном
        # компоненте. По этому флагу калькулятор отключает неподходящие
        # бумаги, когда клиент включает ламинацию.
        paper_links = list(
            comp.papers.all().select_related('material', 'category').order_by('order', 'id')
        )
        # Сортировка для выпадающего списка: сначала по порядку категории,
        # затем по порядку бумаги внутри категории. Бумаги без категории —
        # в конце, в группе «Без категории».
        paper_links.sort(key=lambda cp: (
            cp.category is None,
            cp.category.order if cp.category else 0,
            cp.category.id if cp.category else 0,
            cp.order,
            cp.id,
        ))
        papers = []
        has_lamination_paper = False
        for cp in paper_links:
            papers.append({
                'id': cp.material.id,
                'name': cp.customer_name or cp.material.name,
                'allow_lamination': cp.allow_lamination,
                'category_id': cp.category_id,
                'category_name': cp.category.name if cp.category else '',
                'images': _paper_preview_images(cp),
            })
            if cp.allow_lamination:
                has_lamination_paper = True

        # Ламинация.
        #
        # Блок отдаём, только если ламинация разрешена у компонента
        # И есть хотя бы одна бумага, которую можно ламинировать.
        # Иначе клиент увидел бы галочку, с которой ничего нельзя выбрать.
        lamination_data = None
        if comp.lamination_enabled and has_lamination_paper:
            sides = []
            if comp.allow_lamination_single:
                sides.append({'value': 'single', 'label': 'Односторонняя'})
            if comp.allow_lamination_duplex:
                sides.append({'value': 'duplex', 'label': 'Двусторонняя'})
            films = []
            for cf in comp.films.all().select_related('material').order_by('order', 'id'):
                films.append({
                    'id': cf.material.id,
                    'name': cf.customer_name or cf.material.name,
                })
            lamination_data = {'enabled': True, 'sides': sides, 'films': films, 'default_side': comp.default_lamination_side,}

        # Работы: в API отдаём только опциональные (галочки в калькуляторе).
        # Работы с trigger='always' и 'lamination' — серверные, клиент их
        # не видит, но они всегда (или при определённых условиях) участвуют
        # в расчёте. Отправляем их отдельным списком для отладки.
        optional_works = []
        always_on_works = []
        quantity_works = []
        for cw in comp.works.all().select_related('work').order_by('order', 'id'):
            item = {
                'id': cw.work.id,
                'name': cw.work.name,
                'trigger': cw.trigger,
                'times': cw.times,
                'preview_effect': cw.preview_effect,
                'show_quantity': cw.show_quantity,
            }
            if cw.trigger == 'optional':
                optional_works.append(item)
            else:
                # И 'always', и 'lamination' — не показываем в форме,
                # но возвращаем клиенту для отладки.
                always_on_works.append(item)

            # Работы, для которых в калькуляторе нужна строка «Количество».
            # Отдельный список — JS рендерит по нему отдельный подблок.
            # Подпись и подсказку можно задать свои на связке компонент ↔ работа.
            if cw.show_quantity:
                quantity_works.append({
                    'id': cw.work.id,
                    'name': cw.work.name,
                    'times': cw.times,
                    'default_quantity': 1,
                    'label': cw.quantity_label or DEFAULT_QUANTITY_LABEL,
                    'hint': _quantity_hint(cw),
                })

        # Пресеты размеров.
        presets = [
            {
                'id': p.id,  # <--- ДОБАВЛЕНО
                'w': float(p.width_mm),
                'h': float(p.height_mm),
                'label': p.label or f"{p.width_mm}×{p.height_mm}",
            }
            for p in comp.size_presets.all().order_by('order', 'width_mm')
        ]

        # Скрепление и многостраничность.
        binding_data = None
        multipage_data = None
        if calculator.product_type == 'multipage':
            if comp.binding:
                binding_data = {
                    'id': comp.binding.id,
                    'name': comp.binding.name,
                    'page_multiple': comp.binding.page_multiple,
                }
            multipage_data = {
                'allow_portrait': comp.allow_booklet_portrait,
                'allow_landscape': comp.allow_booklet_landscape,
                'min_pages': comp.min_pages,
                'max_pages': comp.max_pages,
            }

        components_data.append({
            'id': comp.id,
            'name': comp.name,
            'order': comp.order,
            'printer': {'id': comp.printer.id, 'name': comp.printer.name} if comp.printer else None,
            'print_options': print_options,
            'papers': papers,
            'lamination': lamination_data,
            'works': optional_works,
            'always_on_works': always_on_works,
            'quantity_works': quantity_works,
            'size': {
                'min_width_mm': float(comp.min_width_mm),
                'max_width_mm': float(comp.max_width_mm),
                'min_height_mm': float(comp.min_height_mm),
                'max_height_mm': float(comp.max_height_mm),
                'presets': presets,
            },
            'binding': binding_data,
            'multipage': multipage_data,
            # Лист принтера и вылет: по ним калькулятор рисует схему раскладки
            # (тип отображения «На листе с насечкой»).
            'sheet': (
                {
                    'name': comp.printer.sheet_format.name,
                    'width_mm': float(comp.printer.sheet_format.width_mm),
                    'height_mm': float(comp.printer.sheet_format.height_mm),
                    'margin_mm': float(comp.printer.margin_mm or 0),
                }
                if comp.printer and comp.printer.sheet_format else None
            ),
            'vyleta_mm': float(comp.vyleta_mm) if comp.vyleta_mm is not None else 0.0,
            # === НОВЫЕ ПОЛЯ ===
            'default_print_combo': comp.default_print_combo,
            'default_paper_id': comp.default_paper.material.id if comp.default_paper else None,
            'default_size_preset_id': comp.default_size_preset.id if comp.default_size_preset else None,
        })

    technical_file = calculator.technical_requirements_file
    technical_requirements = None
    if technical_file:
        technical_name = os.path.basename(technical_file.name)
        technical_requirements = {
            'url': _webcalc_file_url(technical_file),
            'download_url': reverse(
                'web_calculators:technical_requirements',
                args=[calculator.slug],
            ),
            'name': technical_name,
            'label': calculator.technical_requirements_label or technical_name,
        }

    return {
        'success': True,
        'calculator': {
            'name': calculator.name,
            'slug': calculator.slug,
            'product_type': calculator.product_type,
            # Форма изделия: rectangle / freeform / circle.
            # По ней JS строит ввод размера и рисует превью.
            'item_shape': calculator.item_shape,
            'min_circulation': calculator.min_circulation,
            'max_circulation': calculator.max_circulation,
            'circulation_step': calculator.circulation_step,
            'default_circulation': calculator.default_circulation,
            'circulation_presets': circulation_presets,
            'quantity_presets': quantity_presets,
        },
        'technical_requirements': technical_requirements,
        'components': components_data,
    }


# ============================================================================
# ПУБЛИЧНЫЙ ВХОД: PRICE
# ============================================================================

def calculate_price(calculator, data):
    """
    Считает заказ по данным от клиента. Возвращает dict для JSON-ответа.

    Не пишет в БД. Все проверки делаются здесь.
    """
    circulation = _validate_circulation(calculator, data.get('circulation'))

    # Параметры многостраничного изделия (для product_type='multipage').
    total_pages = data.get('total_pages')
    booklet_orientation = data.get('booklet_orientation')  # 'portrait' или 'landscape'

    # Компоненты.
    components_in = data.get('components') or []
    if not isinstance(components_in, list) or not components_in:
        raise OrderCalculationError(
            'Поле "components" обязательно и должно содержать хотя бы один компонент',
            'bad_request',
        )

    comps_by_id = {c.id: c for c in calculator.components.all()}
    provided_ids = set()

    result_components = []
    total_price = Decimal('0.00')
    total_mass_g = Decimal('0.00')
    total_volume_cm3 = Decimal('0.00')
    stacks = []
    warnings = []

    for comp_in in components_in:
        comp_id = comp_in.get('component_id')
        if comp_id not in comps_by_id:
            raise OrderCalculationError(
                f'Компонент id={comp_id} не относится к этому калькулятору',
                'unknown_component',
                {'component_id': comp_id},
            )
        if comp_id in provided_ids:
            raise OrderCalculationError(
                f'Компонент id={comp_id} передан дважды',
                'duplicate_component',
                {'component_id': comp_id},
            )
        provided_ids.add(comp_id)

        comp = comps_by_id[comp_id]
        res = _calculate_component(
            calculator, comp, comp_in, circulation,
            total_pages=total_pages,
            booklet_orientation=booklet_orientation,
        )
        result_components.append(res)
        total_price += Decimal(str(res['component_total']))
        total_mass_g += Decimal(str(res['mass_g']))
        total_volume_cm3 += Decimal(str(res['volume_cm3']))
        if res.get('stack'):
            stacks.append(res['stack'])

    missing = set(comps_by_id.keys()) - provided_ids
    if missing:
        names = ', '.join(comps_by_id[i].name for i in missing)
        raise OrderCalculationError(
            f'Не указаны обязательные компоненты: {names}',
            'missing_components',
            {'missing_ids': list(missing)},
        )

    # Коэффициент 1.02 на массу (краска, упаковка) — как в секции "Масса и объём".
    total_mass_g = (total_mass_g * Decimal('1.02')).quantize(Decimal('0.01'))

    # Сначала округляем цену за штуку, потом пересчитываем итог от неё.
    # Так цифры сходятся: price_per_unit × circulation = total_price.
    #
    # ВАЖНО: округляем ВВЕРХ — тем же правилом, что страница просчёта
    # и API для сайта (см. apply_unit_price_rounding). Иначе получалось
    # расхождение: калькулятор показывал 4 169,00 ₽ (7,58 × 550),
    # а просчёт — 4 174,50 ₽ (7,59 × 550).
    total_price = apply_unit_price_rounding(total_price, circulation)

    # После подгонки итог кратен тиражу, поэтому цена за штуку
    # получается ровно с двумя знаками.
    price_per_unit = (Decimal(str(total_price)) / Decimal(circulation)).quantize(Decimal('0.01'))

    return {
        'success': True,
        'total_price': float(total_price),
        'price_per_unit': float(price_per_unit),
        'total_mass_g': float(total_mass_g),
        'total_volume_cm3': float(total_volume_cm3),
        'components': result_components,
        'stacks': stacks,
        'warnings': warnings,
    }


# ============================================================================
# ВАЛИДАЦИЯ ТИРАЖА
# ============================================================================

def _validate_circulation(calculator, value):
    """
    Проверяет тираж. Округляет его до ближайшего кратного circulation_step
    (математически — .5 и выше идут вверх, меньше .5 — вниз).

    Возвращает округлённое int-значение или бросает OrderCalculationError.
    """
    if value is None:
        raise OrderCalculationError('Не указан тираж', 'missing_circulation')
    try:
        n = int(value)
    except (ValueError, TypeError):
        raise OrderCalculationError('Тираж должен быть целым числом', 'invalid_circulation')

    if n <= 0:
        raise OrderCalculationError('Тираж должен быть положительным', 'invalid_circulation')

    # Округляем до ближайшего кратного шагу.
    step = calculator.circulation_step or 1
    if step > 1:
        # (x + step/2) // step * step — округление к ближайшему кратному.
        # Например, при step=50: 74 → 50, 75 → 100, 100 → 100.
        n = ((n + step // 2) // step) * step

    # Проверяем, что после округления тираж в границах.
    if n < calculator.min_circulation:
        n = calculator.min_circulation
    if n > calculator.max_circulation:
        # Округляем вниз до ближайшего кратного, не превышающего max.
        n = (calculator.max_circulation // step) * step

    return n


# ============================================================================
# РАСЧЁТ ОДНОГО КОМПОНЕНТА
# ============================================================================

def _calculate_component(calculator, comp, comp_in, circulation,
                        total_pages=None, booklet_orientation=None):
    """
    Считает один печатный компонент. Возвращает словарь с разбивкой.
    """
    # --- 1. Параметры печати ---
    print_type, printing_mode = _validate_print_combination(comp, comp_in)

    # --- 2. Бумага ---
    paper = _get_allowed_paper(comp, comp_in.get('paper_id'))

    # --- 3. Размеры изделия ---
    width_mm = _to_decimal(comp_in.get('width_mm'), 'width_mm')
    height_mm = _to_decimal(comp_in.get('height_mm'), 'height_mm')
    _validate_size(comp, width_mm, height_mm)

    # --- 4. Количество листов ---
    if calculator.product_type == 'multipage':
        sheets_count, cuts_count = _calc_sheets_multipage(
            comp, width_mm, height_mm, total_pages, booklet_orientation,
            circulation, printing_mode,
        )
    else:
        sheets_count, cuts_count = _calc_sheets_single(
            comp, width_mm, height_mm, circulation,
        )

    sheets_count_int = int(sheets_count)

    # --- 5. Цена за лист (интерполяция) ---
    price_per_sheet = Decimal('0.00')
    if comp.printer and sheets_count_int > 0:
        price_per_sheet = calculate_price_for_printer_and_copies(
            comp.printer, sheets_count_int, print_type,
        )

    # --- 6. Прогоны (для двусторонней — ×2) ---
    runs_count = sheets_count_int * (2 if printing_mode == 'duplex' else 1)

    # --- 7. Стоимость печати и бумаги ---
    printing_cost = (price_per_sheet * Decimal(runs_count)).quantize(Decimal('0.01'))
    paper_price = paper.get_price() if hasattr(paper, 'get_price') else Decimal('0.00')
    paper_cost = (paper_price * Decimal(sheets_count_int)).quantize(Decimal('0.01'))

    # --- 8. Ламинация ---
    lamination_cost = Decimal('0.00')
    lamination_data = None
    lamination_side = None
    film = None
    if comp_in.get('lamination_enabled') and comp.lamination_enabled:
        _validate_paper_lamination(comp, paper)
        lamination_side = comp_in.get('lamination_side', 'single')
        _validate_lamination_side(comp, lamination_side)
        film = _get_allowed_film(comp, comp_in.get('film_id'))
        if not comp.laminator:
            raise OrderCalculationError(
                f'У компонента "{comp.name}" не задан ламинатор',
                'no_laminator',
            )
        lamination_cost = _calc_lamination(comp, lamination_side, film, sheets_count_int)
        lamination_data = {
            'enabled': True,
            'side': lamination_side,
            'film_id': film.id,
            'film_name': film.name,
            'cost': float(lamination_cost),
        }

    # --- 9. Дополнительные работы ---
    # У каждой работы есть trigger:
    #   'optional'   — участвует, если пришла в work_ids;
    #   'always'     — всегда участвует;
    #   'lamination' — участвует, если у компонента включена ламинация.
    # Дубликаты (работа и в trigger, и в work_ids) считаются один раз.
    works_cost = Decimal('0.00')
    works_list = []
    always_on_list = []

    # 9.1. Сначала определяем, включена ли ламинация у этого компонента.
    # ВАЖНО: клиент передаёт lamination_enabled=True, но это только его желание.
    # Учитываем его как «включено», если у компонента разрешена ламинация.
    client_lamination_on = bool(comp_in.get('lamination_enabled')) and comp.lamination_enabled

    provided_ids = set(comp_in.get('work_ids') or [])
    provided_quantities = comp_in.get('work_quantities') or {}
    processed_work_ids = set()      # защита от дубликатов

    for cw in comp.works.all().select_related('work').order_by('order', 'id'):
        work = cw.work

        # 9.2. Определяем, участвует ли работа в расчёте.
        if cw.trigger == 'always':
            is_selected = True
        elif cw.trigger == 'lamination':
            is_selected = client_lamination_on
        else:  # 'optional' и любое неизвестное значение
            is_selected = work.id in provided_ids

        if not is_selected:
            continue
        if work.id in processed_work_ids:
            continue
        processed_work_ids.add(work.id)

        # 9.3. Количество работы. Если у работы стоит флаг show_quantity —
        # количество берём из work_quantities (по ключу-строке ID работы).
        # Если клиент не прислал значение — по умолчанию 1.
        work_qty = 1
        if cw.show_quantity:
            raw = provided_quantities.get(str(work.id))
            if raw is not None:
                try:
                    work_qty = int(raw)
                    if work_qty < 1:
                        work_qty = 1
                except (ValueError, TypeError):
                    work_qty = 1

        cost = _calc_work_cost(
            work, Decimal(sheets_count), cuts_count, circulation, quantity=work_qty,
        )
        # Количество повторов: две приладки плоттера — это одна работа
        # с количеством повторов 2, стоимость удваивается.
        if cw.times > 1:
            cost = cost * cw.times
        works_cost += cost

        entry = {
            'id': work.id,
            'name': work.name,
            'cost': float(cost),
            'quantity': work_qty,
            'times': cw.times,
            'trigger': cw.trigger,
            'preview_effect': cw.preview_effect,
            'show_quantity': cw.show_quantity,
        }
        works_list.append(entry)
        # Для отладки в результат отдаём все не-опциональные работы.
        if cw.trigger != 'optional':
            always_on_list.append(entry)

    # --- 10. Итог по компоненту ---
    component_total = (printing_cost + paper_cost + lamination_cost + works_cost).quantize(Decimal('0.01'))

    # --- 11. Масса и объём ---
    mass_g, volume_cm3 = _calc_mass_volume(
        paper, film, lamination_side,
        width_mm, height_mm, circulation,
    )

    # --- 12. Размер стопки ---
    stack = _calc_stack(
        comp, paper, film, lamination_side,
        width_mm, height_mm, circulation,
    )

    return {
        'component_id': comp.id,
        'name': comp.name,
        'print_type': print_type,
        'printing_mode': printing_mode,
        'printing_cost': float(printing_cost),
        'paper_cost': float(paper_cost),
        'lamination_cost': float(lamination_cost),
        'works_cost': float(works_cost),
        'component_total': float(component_total),
        'sheets_count': float(sheets_count),
        'runs_count': runs_count,
        'price_per_sheet': float(price_per_sheet),
        'paper_price_per_unit': float(paper_price),
        'mass_g': float(mass_g),
        'volume_cm3': float(volume_cm3),
        'stack': stack,
        'lamination': lamination_data,
        'works': works_list,
        'always_on_works': always_on_list,
    }


# ============================================================================
# ПРОВЕРКИ КОМБИНАЦИИ ПЕЧАТИ
# ============================================================================

def _validate_print_combination(comp, comp_in):
    """
    Возвращает (print_type, printing_mode). Проверяет, что комбинация разрешена.
    """
    combo = comp_in.get('print_combo')  # ожидаем 'color_single' и т.п.
    if combo:
        if combo == 'color_single':
            print_type, printing_mode, allowed = 'color', 'single', comp.allow_color_single
        elif combo == 'color_duplex':
            print_type, printing_mode, allowed = 'color', 'duplex', comp.allow_color_duplex
        elif combo == 'bw_single':
            print_type, printing_mode, allowed = 'bw', 'single', comp.allow_bw_single
        elif combo == 'bw_duplex':
            print_type, printing_mode, allowed = 'bw', 'duplex', comp.allow_bw_duplex
        else:
            raise OrderCalculationError(
                f'Неизвестная комбинация печати: {combo}',
                'invalid_print_combo',
                {'print_combo': combo},
            )
    else:
        # Альтернативный формат: отдельные поля print_type и printing_mode.
        print_type = comp_in.get('print_type', 'color')
        printing_mode = comp_in.get('printing_mode', 'single')
        if print_type not in ('color', 'bw'):
            raise OrderCalculationError('print_type должен быть color или bw', 'invalid_print_type')
        if printing_mode not in ('single', 'duplex'):
            raise OrderCalculationError('printing_mode должен быть single или duplex', 'invalid_printing_mode')
        allowed = {
            ('color', 'single'): comp.allow_color_single,
            ('color', 'duplex'): comp.allow_color_duplex,
            ('bw', 'single'):    comp.allow_bw_single,
            ('bw', 'duplex'):    comp.allow_bw_duplex,
        }[(print_type, printing_mode)]

    if not allowed:
        raise OrderCalculationError(
            f'Комбинация печати "{print_type} / {printing_mode}" недоступна для этого компонента',
            'print_combo_not_allowed',
            {'print_type': print_type, 'printing_mode': printing_mode},
        )
    return print_type, printing_mode


# ============================================================================
# ПРОВЕРКА РАЗМЕРА
# ============================================================================

def _validate_size(comp, width_mm, height_mm):
    """Проверяет, что размеры в допустимом диапазоне компонента."""
    if width_mm < comp.min_width_mm or width_mm > comp.max_width_mm:
        raise OrderCalculationError(
            f'Ширина должна быть от {comp.min_width_mm} до {comp.max_width_mm} мм',
            'width_out_of_range',
            {'min': float(comp.min_width_mm), 'max': float(comp.max_width_mm), 'provided': float(width_mm)},
        )
    if height_mm < comp.min_height_mm or height_mm > comp.max_height_mm:
        raise OrderCalculationError(
            f'Высота должна быть от {comp.min_height_mm} до {comp.max_height_mm} мм',
            'height_out_of_range',
            {'min': float(comp.min_height_mm), 'max': float(comp.max_height_mm), 'provided': float(height_mm)},
        )


def _validate_lamination_side(comp, side):
    """Проверяет, что сторона ламинации разрешена."""
    if side == 'single' and not comp.allow_lamination_single:
        raise OrderCalculationError('Односторонняя ламинация недоступна', 'lamination_side_not_allowed')
    if side == 'duplex' and not comp.allow_lamination_duplex:
        raise OrderCalculationError('Двусторонняя ламинация недоступна', 'lamination_side_not_allowed')
    if side not in ('single', 'duplex'):
        raise OrderCalculationError('lamination_side должен быть single или duplex', 'invalid_lamination_side')


# ============================================================================
# ДОСТУП К РАЗРЕШЁННЫМ МАТЕРИАЛАМ И РАБОТАМ
# ============================================================================

def _get_allowed_paper(comp, paper_id):
    """Возвращает объект бумаги или бросает ошибку."""
    if not paper_id:
        raise OrderCalculationError('Не указана бумага', 'missing_paper')
    try:
        paper = Material.objects.get(id=paper_id)
    except Material.DoesNotExist:
        raise OrderCalculationError(f'Бумага с id={paper_id} не найдена', 'paper_not_found', {'paper_id': paper_id})
    if paper.type != 'paper':
        raise OrderCalculationError(f'Материал "{paper.name}" не является бумагой', 'bad_paper_type')
    # Проверяем, что материал привязан к компоненту (через новую модель papers).
    if not comp.papers.filter(material_id=paper.id).exists():
        raise OrderCalculationError(f'Бумага "{paper.name}" недоступна в этом калькуляторе', 'paper_not_allowed')
    return paper


def _validate_paper_lamination(comp, paper):
    """
    Проверяет, что бумагу можно использовать с ламинацией.

    Совместимость задаётся в админке галочкой «Может использоваться
    при ламинации» у связки компонент ↔ бумага (WebCalculatorComponentPaper).
    Вызывается только тогда, когда ламинация действительно включена.
    """
    allowed = comp.papers.filter(
        material_id=paper.id,
        allow_lamination=True,
    ).exists()
    if not allowed:
        raise OrderCalculationError(
            f'Бумага "{paper.name}" не может использоваться с ламинацией',
            'paper_lamination_not_allowed',
            {'paper_id': paper.id},
        )


def _get_allowed_film(comp, film_id):
    """Возвращает объект плёнки или бросает ошибку."""
    if not film_id:
        raise OrderCalculationError('Не указана плёнка для ламинации', 'missing_film')
    try:
        film = Material.objects.get(id=film_id)
    except Material.DoesNotExist:
        raise OrderCalculationError(f'Плёнка с id={film_id} не найдена', 'film_not_found', {'film_id': film_id})
    if film.type != 'film':
        raise OrderCalculationError(f'Материал "{film.name}" не является плёнкой', 'bad_film_type')
    # Проверяем, что материал привязан к компоненту (через новую модель films).
    if not comp.films.filter(material_id=film.id).exists():
        raise OrderCalculationError(f'Плёнка "{film.name}" недоступна в этом калькуляторе', 'film_not_allowed')
    return film


def _get_allowed_work(comp, work_id):
    """
    Возвращает объект работы или бросает ошибку.
    Проверяет, что работа привязана к компоненту (в модели
    WebCalculatorComponentWork) и что её trigger разрешает
    выбрать её вручную (то есть trigger == 'optional').
    Серверные работы (always, lamination) клиент выбирать не может.
    """
    try:
        work = Work.objects.get(id=work_id)
    except Work.DoesNotExist:
        raise OrderCalculationError(f'Работа с id={work_id} не найдена', 'work_not_found', {'work_id': work_id})
    if not comp.works.filter(work_id=work.id).exists():
        raise OrderCalculationError(f'Работа "{work.name}" недоступна в этом калькуляторе', 'work_not_allowed')
    return work


# ============================================================================
# РАСЧЁТ КОЛИЧЕСТВА ЛИСТОВ — ОДНОСТРАНИЧНЫЙ
# ============================================================================

def _calc_sheets_single(comp, width_mm, height_mm, circulation):
    """
    Возвращает (sheets_count, cuts_count) для одностраничного изделия.
    Использует существующий метод VichisliniyaListovModel в памяти.
    """
    printer = comp.printer
    if not printer:
        raise OrderCalculationError(
            f'У компонента "{comp.name}" не задан принтер',
            'no_printer',
        )
    if not printer.sheet_format:
        raise OrderCalculationError(
            f'У принтера "{printer.name}" не задан формат листа',
            'no_sheet_format',
        )

    vich = VichisliniyaListovModel()
    vich.vichisliniya_listov_item_width = width_mm
    vich.vichisliniya_listov_item_height = height_mm
    # Зазор берём из компонента веб-калькулятора.
    # Если поле не заполнено (например, для старых записей до миграции) — 4 мм.
    vich.vichisliniya_listov_vyleta = comp.vyleta_mm if comp.vyleta_mm is not None else 4
    vich.vichisliniya_listov_fit_selected_orientation = 'auto'
    # calculate_fitting обновит fit_horizontal/fit_vertical/fit_total/cuts_count.
    vich.calculate_fitting(
        printer.sheet_format.width_mm,
        printer.sheet_format.height_mm,
        printer.margin_mm,
    )
    # calculate_list_count вернёт количество листов и запишет его в поле.
    sheets = vich.vichisliniya_listov_calculate_list_count(circulation)
    return Decimal(sheets), vich.vichisliniya_listov_cuts_count


# ============================================================================
# РАСЧЁТ КОЛИЧЕСТВА ЛИСТОВ — МНОГОСТРАНИЧНЫЙ
# ============================================================================

def _calc_sheets_multipage(comp, width_mm, height_mm, total_pages,
                          booklet_orientation, circulation, printing_mode):
    """
    Возвращает (sheets_count, cuts_count) для многостраничного изделия
    (брошюры). Считает размещение страниц на листе прямо здесь, без записи в БД.
    """
    printer = comp.printer
    if not printer:
        raise OrderCalculationError(f'У компонента "{comp.name}" не задан принтер', 'no_printer')
    if not printer.sheet_format:
        raise OrderCalculationError(f'У принтера "{printer.name}" не задан формат листа', 'no_sheet_format')
    if not comp.binding:
        raise OrderCalculationError(
            f'У компонента "{comp.name}" не задан способ скрепления',
            'no_binding',
        )

    if total_pages is None:
        raise OrderCalculationError('Не указано количество страниц', 'missing_total_pages')
    try:
        total_pages_int = int(total_pages)
    except (ValueError, TypeError):
        raise OrderCalculationError('Количество страниц должно быть целым числом', 'invalid_total_pages')
    if total_pages_int < comp.min_pages or total_pages_int > comp.max_pages:
        raise OrderCalculationError(
            f'Количество страниц должно быть от {comp.min_pages} до {comp.max_pages}',
            'total_pages_out_of_range',
            {'min': comp.min_pages, 'max': comp.max_pages, 'provided': total_pages_int},
        )

    # Ориентация брошюры.
    if booklet_orientation not in ('portrait', 'landscape'):
        raise OrderCalculationError(
            'booklet_orientation должен быть portrait или landscape',
            'invalid_booklet_orientation',
        )
    if booklet_orientation == 'portrait' and not comp.allow_booklet_portrait:
        raise OrderCalculationError('Портретная ориентация недоступна', 'orientation_not_allowed')
    if booklet_orientation == 'landscape' and not comp.allow_booklet_landscape:
        raise OrderCalculationError('Альбомная ориентация недоступна', 'orientation_not_allowed')

    # Считаем fit_total (страниц на одной стороне листа).
    # Зазор берём из компонента веб-калькулятора.
    vyleta_mm = comp.vyleta_mm if comp.vyleta_mm is not None else 4
    fit_h, fit_v, fit_total = _calc_multipage_fitting(
        printer, comp.binding, width_mm, height_mm, booklet_orientation, vyleta_mm,
    )
    if fit_total <= 0:
        raise OrderCalculationError(
            'Страницы такого размера не помещаются на листе',
            'does_not_fit',
        )

    # Кратность страниц.
    adjusted_pages = total_pages_int
    if comp.binding.page_multiple > 0:
        m = comp.binding.page_multiple
        adjusted_pages = math.ceil(total_pages_int / m) * m

    # Эффективное количество страниц на физическом листе.
    effective_fit = fit_total * 2 if printing_mode == 'duplex' else fit_total

    # Количество физических листов.
    sheets = math.ceil(adjusted_pages * circulation / effective_fit)

    # cuts_count для многостраничного = 0 (резка страниц не считается).
    return Decimal(sheets), 0


def _calc_multipage_fitting(printer, binding, item_width, item_height, orientation, vyleta_mm):
    """
    Порт логики размещения страниц/разворотов на листе из JS
    (vichisliniya_listov_multipage.js).

    Аргументы:
        printer: экземпляр Printer.
        binding: экземпляр MultipageBinding (способ скрепления).
        item_width, item_height: размеры страницы, мм.
        orientation: 'portrait' или 'landscape'.
        vyleta_mm: зазор между страницами/разворотами, мм.

    Возвращает (fit_horizontal, fit_vertical, fit_total).
    fit_total — количество СТРАНИЦ на одной стороне листа.
    """
    printable_w = printer.sheet_format.width_mm - 2 * printer.margin_mm
    printable_h = printer.sheet_format.height_mm - 2 * printer.margin_mm
    # Зазор между изделиями — из параметра (задан в веб-калькуляторе).
    gap = vyleta_mm

    def count_items(available, item_size, gap):
        if item_size <= 0:
            return 0
        step = item_size + gap
        if step <= 0:
            return 0
        return int((available + gap) // step)

    # Является ли способ скрепления "скрепка" — тогда используются развороты.
    is_stapled = binding and binding.name and binding.name.lower() == 'скрепка'

    if is_stapled:
        # Размер разворота зависит от ориентации брошюры.
        if orientation == 'portrait':
            spread_w = item_width * 2
            spread_h = item_height
        else:
            spread_w = item_width
            spread_h = item_height * 2

        cx_land = count_items(printable_w, spread_w, gap)
        cy_land = count_items(printable_h, spread_h, gap)
        total_land = cx_land * cy_land

        cx_port = count_items(printable_w, spread_h, gap)
        cy_port = count_items(printable_h, spread_w, gap)
        total_port = cx_port * cy_port

        if total_land >= total_port:
            fit_h, fit_v, spreads = cx_land, cy_land, total_land
        else:
            fit_h, fit_v, spreads = cx_port, cy_port, total_port
        fit_total = spreads * 2  # страниц на одной стороне = разворотов × 2
    else:
        # Обычные страницы.
        cx_land = count_items(printable_w, item_width, gap)
        cy_land = count_items(printable_h, item_height, gap)
        total_land = cx_land * cy_land

        cx_port = count_items(printable_w, item_height, gap)
        cy_port = count_items(printable_h, item_width, gap)
        total_port = cx_port * cy_port

        if total_land >= total_port:
            fit_h, fit_v, fit_total = cx_land, cy_land, total_land
        else:
            fit_h, fit_v, fit_total = cx_port, cy_port, total_port

    return fit_h, fit_v, fit_total


# ============================================================================
# РАСЧЁТ ЛАМИНАЦИИ
# ============================================================================

def _calc_lamination(comp, side, film, sheets_count):
    """
    Возвращает стоимость ламинации для всего тиража.
    Создаёт Laminate в памяти и вызывает его recalculate_price.
    """
    lam = Laminate(
        is_enabled=True,
        side=side,
        laminator=comp.laminator,
        film=film,
    )
    lam.recalculate_price(Decimal(sheets_count))
    return lam.total_price


# ============================================================================
# РАСЧЁТ ДОПОЛНИТЕЛЬНОЙ РАБОТЫ
# ============================================================================

def _calc_work_cost(work, sheets_count, cuts_count, circulation, quantity=1):
    """
    Считает стоимость одной дополнительной работы БЕЗ создания объекта
    AdditionalWork. Это принципиально: модель AdditionalWork при расчёте
    формул типа 2/3 обращается к self.print_component, а у нас его нет
    (мы работаем без записи в БД). Поэтому расчёт делается напрямую,
    по тем же формулам, что и в AdditionalWork.recalculate_price.

    ВАЖНО: расчёт должен совпадать с моделью копейка в копейку для всех
    восьми формул. В частности:
      • формулы 3 и 4 берут ФАКТИЧЕСКОЕ количество резов (cuts_count),
        а не work.default_lines_count;
      • формула 7 — «листы × цена» (как формула 4 без резов);
      • формула 8 — стоимость всего объёма из опорных точек по количеству.
    При добавлении новой формулы её нужно добавить и здесь, и в
    calculator.models_list_proschet.AdditionalWork.recalculate_price.

    quantity — количество копий работы (по умолчанию 1).
    Возвращает Decimal — итоговую стоимость работы.
    """
    qty = quantity if quantity and quantity >= 1 else 1   # количество копий работы
    items = work.default_items_per_sheet or 1     # изделий на листе
    # Линии реза — ФАКТИЧЕСКИЕ (как в модели), а не значение из справочника.
    lines = cuts_count or 0
    formula = work.formula_type                   # тип формулы (1–8)

    # --- Интерполированная себестоимость единицы работы ---
    if formula in (2, 3):
        # Формулы 2 и 3 используют интерполяцию по ТИРАЖУ.
        cost = calculate_price_for_work_by_circulation(work, circulation)
    elif formula == 8:
        # Формула 8 — интерполяция СТОИМОСТИ ОБЪЁМА по количеству единиц работы.
        # Нет опорных точек — себестоимость 0 (правило формулы 8).
        cost = calculate_price_for_work_by_quantity(work, qty)
    else:
        # Остальные — по количеству ЛИСТОВ.
        cost = calculate_price_for_work(work, sheets_count)

    # --- Эффективная цена = себестоимость + наценка ---
    markup = work.markup_percent or Decimal('0')
    if markup > 0:
        effective_price = cost + (cost * markup / Decimal('100'))
    else:
        effective_price = cost

    # --- Итог по формулам (копия из AdditionalWork.recalculate_price) ---
    if formula == 1:
        # Фиксированная цена × количество.
        total = work.price * qty

    elif formula == 2:
        # Эффективная цена × тираж × количество.
        total = effective_price * circulation * qty

    elif formula == 3:
        # Логарифмическая надбавка за линии реза (по тиражу).
        k_lines = float(work.k_lines or 2.0)
        log_lines = math.log2(1 + lines) if lines > 0 else 0
        base_cost = (effective_price * circulation) / Decimal('6')
        surcharge = (Decimal(str(k_lines * log_lines)) * circulation) / Decimal('4')
        total = (base_cost + surcharge) * qty

    elif formula == 4:
        # Логарифмическая надбавка за линии реза (по листам).
        k_lines = float(work.k_lines or 2.0)
        log_lines = math.log2(1 + lines) if lines > 0 else 0
        base = effective_price * sheets_count
        surcharge = Decimal(str(k_lines * log_lines)) * sheets_count
        total = (base + surcharge) * qty

    elif formula == 5:
        # Эффективная цена × изделий на листе × листов × количество.
        total = effective_price * items * sheets_count * qty

    elif formula == 6:
        # Эффективная цена × изделий на листе × тираж × количество.
        total = effective_price * items * circulation * qty

    elif formula == 7:
        # Как формула 4, но без учёта количества резов:
        # эффективная цена × листы × количество.
        total = effective_price * sheets_count * qty

    elif formula == 8:
        # В точках — стоимость всего объёма: итог равен интерполированному
        # значению (с наценкой), умножать на количество не нужно. Нет точек — 0.
        total = effective_price

    else:
        # Резервный вариант — как формула 1.
        total = work.price * qty

    return total.quantize(Decimal('0.01'))


# ============================================================================
# РАСЧЁТ МАССЫ И ОБЪЁМА
# ============================================================================

def _calc_mass_volume(paper, film, lamination_side, width_mm, height_mm, circulation):
    """
    Возвращает (mass_g, volume_cm3) по формулам из секции "Масса и объём".
    """
    # Площадь изделия в м².
    area_m2 = (width_mm * height_mm) / Decimal('1000000')

    # --- Бумага ---
    density = Decimal(str(getattr(paper, 'density', 0) or 0))
    if 0 < density < 100:
        density = density * 1000  # кг/м² → г/м²
    paper_thickness_mm = Decimal(str(getattr(paper, 'paper_thickness', 0) or 0))

    paper_mass = area_m2 * density * circulation  # г
    paper_volume = (width_mm * height_mm * paper_thickness_mm * circulation) / Decimal('1000')  # см³

    # --- Плёнка ---
    film_mass = Decimal('0.00')
    film_volume = Decimal('0.00')
    if film and lamination_side:
        film_thickness_um = Decimal(str(getattr(film, 'thickness', 0) or 0))
        side_mult = Decimal('2') if lamination_side == 'duplex' else Decimal('1')
        film_mass = area_m2 * circulation * film_thickness_um * Decimal('0.1') * side_mult
        film_volume = (width_mm * height_mm * film_thickness_um * circulation) / Decimal('1000000')

    return (paper_mass + film_mass), (paper_volume + film_volume)


# ============================================================================
# РАСЧЁТ РАЗМЕРА СТОПКИ
# ============================================================================

def _calc_stack(comp, paper, film, lamination_side, width_mm, height_mm, circulation):
    """
    Возвращает словарь со словами о стопке:
    {"label": "Обложка", "width_mm": ..., "height_mm": ..., "stack_height_mm": ...}
    """
    paper_thickness_mm = Decimal(str(getattr(paper, 'paper_thickness', 0) or 0))
    thickness_per_item = paper_thickness_mm

    if film and lamination_side:
        film_thickness_mm = Decimal(str(getattr(film, 'thickness', 0) or 0)) / Decimal('1000')
        side_mult = Decimal('2') if lamination_side == 'duplex' else Decimal('1')
        thickness_per_item += film_thickness_mm * side_mult

    if thickness_per_item <= 0:
        return {
            'label': comp.name,
            'width_mm': float(width_mm),
            'height_mm': float(height_mm),
            'stack_height_mm': 0.0,
        }

    return {
        'label': comp.name,
        'width_mm': float(width_mm),
        'height_mm': float(height_mm),
        'stack_height_mm': float(thickness_per_item * circulation),
    }


# ============================================================================
# ВСПОМОГАТЕЛЬНОЕ ПРЕОБРАЗОВАНИЕ
# ============================================================================

def _to_decimal(value, field_name):
    """Приводит значение к Decimal. Бросает ошибку, если не получилось."""
    if value is None:
        raise OrderCalculationError(f'Не указано поле "{field_name}"', 'missing_field', {'field': field_name})
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        raise OrderCalculationError(f'Поле "{field_name}" должно быть числом', 'invalid_field', {'field': field_name})



# ============================================================================
# ПУБЛИЧНЫЙ ВХОД: СОЗДАНИЕ ПРОСЧЁТА ИЗ ВЕБ-КАЛЬКУЛЯТОРА (для сотрудников)
# ============================================================================

@transaction.atomic

# ============================================================================
# НАЗВАНИЕ ПРОСЧЁТА И ТОВАРА — ЕДИНЫЙ ГЕНЕРАТОР
# ============================================================================
# Раньше название собиралось в двух местах по-разному:
#   • просчёт создавался с title = calculator.name («Визитки»);
#   • товар для Moguta получал подробное название
#     («Визитки, 90×50 мм, 2550 шт., цветная двусторонняя, Меловка матовая 350 г/кв.м»).
#
# Из-за этого менеджер в списке просчётов видел «Визитки» и не понимал,
# какой именно тираж открывает. Теперь оба места используют эту функцию,
# поэтому названия совпадают символ в символ.

def build_webcalc_title(calculator, payload):
    """
    Короткое название изделия: «Визитки 90×50 мм».

    Если у калькулятора задан title_template, название собирается по нему:
    {size} заменяется на размер изделия. Иначе используется старое поведение:
    название калькулятора + размер в конец.

    Все остальные параметры (тираж, бумага, печать, ламинация и т.д.)
    передаются отдельными характеристиками товара.
    """
    components_in = payload.get('components') or []
    first_data = components_in[0] if components_in else {}

    size = ''
    w = first_data.get('width_mm')
    h = first_data.get('height_mm')
    if w and h:
        size = f'{int(round(float(w)))}×{int(round(float(h)))} мм'

    template = (getattr(calculator, 'title_template', '') or '').strip()
    if template:
        title = template.replace('{size}', size)
        return ' '.join(title.split())[:200]

    title_parts = [calculator.name]
    if size:
        title_parts.append(size)

    return ' '.join(title_parts)[:200]


def create_proschet_from_webcalc(calculator, data, user=None, mass_g=None):
    """
    Создаёт реальный просчёт (calculator.Proschet) со всеми вложенными
    объектами на основе данных от публичного калькулятора.

    В отличие от calculate_price — ПИШЕТ В БД. Используется только
    сотрудниками (is_staff) — по кнопке «Создать просчёт» в веб-калькуляторе.

    Аргументы:
        calculator — экземпляр WebCalculator.
        data       — словарь из JSON-запроса (формат как у calculate_price).
        user       — пользователь (пока не используется, оставлен для будущего).
        mass_g     — масса изделия из уже выполненного расчёта (если есть);
                     нужна для строки «Масса» в снимке параметров.

    Возвращает:
        созданный экземпляр Proschet.

    Логика (по образцу create_proschet_from_template):
    1. Проверить тираж, разобрать параметры многостраничности.
    2. Создать Proschet.
    3. Для каждого компонента:
       a) валидировать печать, бумагу, размеры;
       b) создать PrintComponent;
       c) создать VichisliniyaListovModel и пересчитать размещение;
       d) при product_type='multipage' — VichisliniyaMultipageModel;
       e) Laminate — если ламинация включена;
       f) AdditionalWork — только для работ, влияющих на цену;
       g) финальный пересчёт цены компонента.
    """
    # --- 1. Тираж и общие параметры заказа ---
    circulation = _validate_circulation(calculator, data.get('circulation'))

    total_pages = data.get('total_pages')
    booklet_orientation = data.get('booklet_orientation')

    components_in = data.get('components') or []
    if not isinstance(components_in, list) or not components_in:
        raise OrderCalculationError(
            'Поле "components" обязательно и должно содержать хотя бы один компонент',
            'bad_request',
        )

    comps_by_id = {c.id: c for c in calculator.components.all()}
    provided_ids = set()

    # --- 2. Параметры для карточки заказа ---
    # Снимок того же текста, что уходит на сайт в характеристиках товара:
    # клиентские названия бумаги/плёнки, порядок как в карточке заказа.
    # Массу берём из расчёта; если её не передали — считаем здесь.
    if mass_g is None:
        mass_g = calculate_price(calculator, data).get('total_mass_g')
    properties_text = render_webcalc_properties_text(
        build_webcalc_properties(calculator, data, mass_g=mass_g)
    )

    # --- 3. Корневой просчёт ---
    # title = ПОДРОБНОЕ название, то же самое, что увидит клиент
    # в корзине на сайте. Собирается тем же генератором, что и название
    # товара в Moguta (build_webcalc_title) — чтобы в списке просчётов
    # было видно, какой именно тираж открыт.
    # source_template оставляем пустым — просчёт создан не из шаблона.
    proschet = Proschet.objects.create(
        title=build_webcalc_title(calculator, data),
        circulation=circulation,
        properties=properties_text,
    )

    # --- 4. Перебираем компоненты из payload ---
    for comp_in in components_in:
        comp_id = comp_in.get('component_id')
        if comp_id not in comps_by_id:
            raise OrderCalculationError(
                f'Компонент id={comp_id} не относится к этому калькулятору',
                'unknown_component',
                {'component_id': comp_id},
            )
        if comp_id in provided_ids:
            raise OrderCalculationError(
                f'Компонент id={comp_id} передан дважды',
                'duplicate_component',
                {'component_id': comp_id},
            )
        provided_ids.add(comp_id)

        comp = comps_by_id[comp_id]

        # 3.1. Параметры печати (color/bw + single/duplex).
        print_type, printing_mode = _validate_print_combination(comp, comp_in)

        # 3.2. Бумага.
        paper = _get_allowed_paper(comp, comp_in.get('paper_id'))

        # 3.3. Размеры изделия.
        width_mm = _to_decimal(comp_in.get('width_mm'), 'width_mm')
        height_mm = _to_decimal(comp_in.get('height_mm'), 'height_mm')
        _validate_size(comp, width_mm, height_mm)

        # 3.4. Ламинация: валидируем ДО создания объектов, чтобы при ошибке
        # не оставлять мусор в БД (хотя @transaction.atomic всё равно откатит).
        lamination_on = bool(comp_in.get('lamination_enabled')) and comp.lamination_enabled
        lamination_side = None
        film = None
        if lamination_on:
            _validate_paper_lamination(comp, paper)
            lamination_side = comp_in.get('lamination_side', 'single')
            _validate_lamination_side(comp, lamination_side)
            film = _get_allowed_film(comp, comp_in.get('film_id'))
            if not comp.laminator:
                raise OrderCalculationError(
                    f'У компонента "{comp.name}" не задан ламинатор',
                    'no_laminator',
                )

        # 3.5. Печатный компонент.
        component = PrintComponent.objects.create(
            proschet=proschet,
            printer=comp.printer,
            paper=paper,
            print_type=print_type,
            printing_mode=printing_mode,
        )

        # 3.6. Одностраничный расчёт листов.
        vich_data = VichisliniyaListovModel(
            vichisliniya_listov_print_component=component,
            vichisliniya_listov_vyleta=comp.vyleta_mm if comp.vyleta_mm is not None else 4,
            vichisliniya_listov_color='4+0',
            vichisliniya_listov_item_width=width_mm,
            vichisliniya_listov_item_height=height_mm,
            vichisliniya_listov_fit_selected_orientation='auto',
        )
        if component.printer and component.printer.sheet_format and component.printer.margin_mm is not None:
            vich_data.calculate_fitting(
                component.printer.sheet_format.width_mm,
                component.printer.sheet_format.height_mm,
                component.printer.margin_mm,
            )
        vich_data.vichisliniya_listov_calculate_list_count(circulation)
        vich_data.save()

        # 3.7. Многостраничный режим (только для multipage-калькуляторов).
        if calculator.product_type == 'multipage' and comp.binding:
            if total_pages is None:
                raise OrderCalculationError('Не указано количество страниц', 'missing_total_pages')
            try:
                total_pages_int = int(total_pages)
            except (ValueError, TypeError):
                raise OrderCalculationError('Количество страниц должно быть целым числом', 'invalid_total_pages')
            if total_pages_int < comp.min_pages or total_pages_int > comp.max_pages:
                raise OrderCalculationError(
                    f'Количество страниц должно быть от {comp.min_pages} до {comp.max_pages}',
                    'total_pages_out_of_range',
                    {'min': comp.min_pages, 'max': comp.max_pages, 'provided': total_pages_int},
                )
            if booklet_orientation not in ('portrait', 'landscape'):
                raise OrderCalculationError(
                    'booklet_orientation должен быть portrait или landscape',
                    'invalid_booklet_orientation',
                )
            if booklet_orientation == 'portrait' and not comp.allow_booklet_portrait:
                raise OrderCalculationError('Портретная ориентация недоступна', 'orientation_not_allowed')
            if booklet_orientation == 'landscape' and not comp.allow_booklet_landscape:
                raise OrderCalculationError('Альбомная ориентация недоступна', 'orientation_not_allowed')

            mp = VichisliniyaMultipageModel(
                print_component=component,
                binding=comp.binding,
                total_pages=total_pages_int,
                copies=circulation,
                finished_width=width_mm,
                finished_height=height_mm,
                vyleta=comp.vyleta_mm if comp.vyleta_mm is not None else 4,
                color='4+0',
                booklet_orientation=booklet_orientation,
                is_active=True,
            )
            mp.calculate_sheet_count()
            mp.save()

        # 3.8. Ламинация.
        if lamination_on:
            lamination = Laminate.objects.create(
                print_component=component,
                is_enabled=True,
                side=lamination_side,
                laminator=comp.laminator,
                film=film,
            )
            lamination.recalculate_price(component.get_sheet_count())
            lamination.save()

        # 3.9. Дополнительные работы.
        # Берём только те, которые влияют на цену:
        #   always     — всегда;
        #   lamination — если у компонента включена ламинация;
        #   optional   — если ID работы пришёл в work_ids.
        provided_work_ids = set(comp_in.get('work_ids') or [])
        provided_quantities = comp_in.get('work_quantities') or {}

        for cw in comp.works.all().select_related('work').order_by('order', 'id'):
            work = cw.work

            if cw.trigger == 'always':
                is_selected = True
            elif cw.trigger == 'lamination':
                is_selected = lamination_on
            else:  # 'optional' и любое неизвестное значение
                is_selected = work.id in provided_work_ids

            if not is_selected:
                continue

            # Количество работы: если флаг show_quantity — берём из payload,
            # иначе по умолчанию 1.
            work_qty = 1
            if cw.show_quantity:
                raw = provided_quantities.get(str(work.id))
                if raw is not None:
                    try:
                        work_qty = max(1, int(raw))
                    except (ValueError, TypeError):
                        work_qty = 1

            # AdditionalWork.save() сам подставит title, cost, markup_percent,
            # price, formula_type, lines_count, items_per_sheet из work
            # и пересчитает total_price.
            AdditionalWork.objects.create(
                print_component=component,
                work=work,
                quantity=work_qty,
            )

        # 3.10. Финальный пересчёт цены компонента — когда уже созданы
        # все вложенные объекты (листы, ламинация, работы).
        component.recalculate_price()

    # --- 4. Проверка, что пришли все компоненты калькулятора ---
    missing = set(comps_by_id.keys()) - provided_ids
    if missing:
        names = ', '.join(comps_by_id[i].name for i in missing)
        raise OrderCalculationError(
            f'Не указаны обязательные компоненты: {names}',
            'missing_components',
            {'missing_ids': list(missing)},
        )

    return proschet

# ============================================================================
# ОБНОВЛЕНИЕ НАЗВАНИЯ ТОВАРА В MOGUTA
# ============================================================================
# Зачем: менеджер правит название просчёта на /proschety (inline-редактирование),
# и это название должно сразу появиться в товаре, который лежит в корзине
# клиента на bukva-a.ru. Иначе клиент видит старое название, а менеджер — новое.
#
# ПОЧЕМУ ТОЛЬКО title И ОПИСАНИЯ:
# проверено на живом API (PR-213): importProduct с частичным набором полей
# обновляет ТОЛЬКО их, а цену, склад и категорию оставляет как были.
# Поэтому не отправляем всю карточку — меньше риска что-то затереть.
#
# ЗАЧЕМ ПРАВИТЬ ОПИСАНИЯ:
# в description и short_description название продублировано текстом
# (например, «<h3>Визитки, 90×50 мм, 200 шт. …</h3>»). Если поменять только
# title, на странице товара в заголовке описания останется старое название.

def push_proschet_title_to_moguta(proschet, new_title, old_title=None):
    """
    Обновляет название товара в Moguta, связанного с просчётом.

    Аргументы:
        proschet  — просчёт; номер (PR-N) = артикул товара в Moguta;
        new_title — новое название;
        old_title — прежнее название просчёта. Нужно, чтобы заменить текст
                    в описаниях, даже если название товара в Moguta
                    по какой-то причине отличалось от названия просчёта.

    Возвращает:
        True  — товар найден и обновлён;
        False — товара нет (например, просчёт создан вручную и в Moguta
                его никогда не было).

    Исключения не глотает: вызывающий код сам решает, что делать
    с ошибкой Moguta (обычно — залогировать и не мешать сохранению).
    """
    from .moguta import get_client   # локальный импорт: избегаем лишних зависимостей на старте

    # Обновлять имеет смысл только просчёты, созданные из корзины сайта:
    # у остальных товара в Moguta нет по определению.
    if not getattr(proschet, 'is_from_cart', False):
        return False

    client = get_client()
    product = client.get_product_by_code(proschet.number)

    if not product:
        logger.warning(
            'Moguta: товар по коду %s не найден, название не обновлено',
            proschet.number,
        )
        return False

    product_title = product.get('title') or ''

    # Данные для отправки: только артикул (по нему Moguta находит товар)
    # и новое название.
    payload = {
        'code': proschet.number,
        'title': new_title,
    }

    # Заменяем название внутри описаний. Проверяем оба варианта старого
    # названия: из товара и из просчёта — они могут различаться,
    # если синхронизация раньше не срабатывала.
    candidates = [t for t in (product_title, old_title) if t and t != new_title]

    for field in ('description', 'short_description'):
        text = product.get(field) or ''
        original = text

        for candidate in candidates:
            if candidate and candidate in text:
                text = text.replace(candidate, new_title)

        if text != original:
            payload[field] = text

    client.import_product(payload)

    logger.info(
        'Moguta: название товара %s обновлено на «%s»',
        proschet.number, new_title,
    )
    return True

def push_proschet_price_to_moguta(proschet):
    """
    Обновляет ЦЕНУ товара в Moguta по актуальному расчёту просчёта.

    ЗАЧЕМ: цену на сайте обновляет плагин beauty-price-updater, но только
    при открытии страницы корзины. Пока клиент ходит по другим страницам
    (например, по калькулятору), в мини-корзине видна старая цена товара —
    та, что была записана в Moguta при добавлении.

    После этой функции цена в товаре сразу актуальная, и плагин лишь
    подтверждает её при открытии корзины.

    Аргументы:
        proschet — просчёт; его номер (PR-N) = артикул товара в Moguta.

    Возвращает:
        True  — цена обновлена;
        False — просчёт не из корзины, товар не найден или расчёт невозможен.

    Исключения не глотает — вызывающий код решает, что делать с ошибкой.
    """
    from .moguta import get_client
    from calculator.services_webcalc import calculate_proschet_current_price

    # Товар в Moguta есть только у просчётов, созданных из корзины сайта.
    if not getattr(proschet, 'is_from_cart', False):
        return False

    # Пересчитываем цену тем же правилом, что отдаём сайту:
    # цена за штуку округлена вверх, итог = цена × тираж.
    api_result = calculate_proschet_current_price(proschet)

    if not api_result.get('available'):
        logger.warning(
            'Moguta: цена просчёта %s не пересчитана (%s)',
            proschet.number, api_result.get('error'),
        )
        return False

    price = api_result['total_price']

    client = get_client()
    client.import_product({
        'code': proschet.number,
        'price': price,
    })

    logger.info(
        'Moguta: цена товара %s обновлена на %s',
        proschet.number, price,
    )
    return True




# ============================================================================
# СБОРКА ТОВАРА ДЛЯ MOGUTA (bukva-a.ru)
# ============================================================================

def build_webcalc_properties(calculator, payload, mass_g=None):
    """
    Собирает характеристики товара в порядке карточки заказа:
    Тираж, Печать, Бумага, Ламинация, Скругление углов,
    Количество макетов, Масса.

    Используется в двух местах:
      • build_product_for_webcalc — уходит на сайт в характеристиках товара;
      • create_proschet_from_webcalc — сохраняется в просчёте как снимок
        для блока «Кратко» в карточке заказа.
    """
    from sklad.models import Material
    from decimal import Decimal, ROUND_HALF_UP
    from .models import WebCalculatorComponentPaper, WebCalculatorComponentFilm

    circulation = int(payload.get('circulation', 0))
    components_in = payload.get('components') or []
    comps_by_id = {c.id: c for c in calculator.components.all()}

    def _paper_name(comp, paper_id):
        link = WebCalculatorComponentPaper.objects.filter(
            component=comp, material_id=paper_id,
        ).first()
        if link and link.customer_name:
            return link.customer_name
        try:
            return Material.objects.get(id=paper_id).name
        except Material.DoesNotExist:
            return ''

    def _film_name(comp, film_id):
        link = WebCalculatorComponentFilm.objects.filter(
            component=comp, material_id=film_id,
        ).first()
        if link and link.customer_name:
            return link.customer_name
        try:
            return Material.objects.get(id=film_id).name
        except Material.DoesNotExist:
            return ''

    def _mass_text(mass_grams):
        if not mass_grams:
            return ''
        kg = (Decimal(str(mass_grams)) / Decimal('1000')).quantize(
            Decimal('0.1'), rounding=ROUND_HALF_UP,
        )
        return str(kg).replace('.', ',') + ' кг'

    properties_list = []

    for comp_in in components_in:
        comp = comps_by_id.get(comp_in.get('component_id'))
        if not comp:
            continue
        prefix = f'{comp.name}: ' if len(components_in) > 1 else ''

        # Порядок — как в карточке заказа: Тираж, Печать, Бумага.
        properties_list.append({
            'name': f'{prefix}Тираж',
            'type': 'string',
            'value': f'{circulation} шт.',
        })

        combo = comp_in.get('print_combo')
        if combo and combo in COMBO_TEXTS:
            properties_list.append({
                'name': f'{prefix}Печать',
                'type': 'string',
                'value': COMBO_TEXTS[combo],
            })

        paper_name = ''
        if comp_in.get('paper_id'):
            paper_name = _paper_name(comp, comp_in['paper_id'])
        if paper_name:
            properties_list.append({
                'name': f'{prefix}Материал',
                'type': 'string',
                'value': paper_name,
            })

        lamination_on = bool(comp_in.get('lamination_enabled')) and comp.lamination_enabled
        if lamination_on:
            side = comp_in.get('lamination_side')
            if side not in ('single', 'duplex'):
                side = comp.default_lamination_side or 'single'
            side_text = 'двусторонняя' if side == 'duplex' else 'односторонняя'
            film_name = ''
            if comp_in.get('film_id'):
                film_name = _film_name(comp, comp_in['film_id'])
            value = f'{side_text} «{film_name}»' if film_name else side_text
            properties_list.append({
                'name': f'{prefix}Ламинация',
                'type': 'string',
                'value': value,
            })

        work_ids = comp_in.get('work_ids') or []
        work_quantities = comp_in.get('work_quantities') or {}

        rounded = False
        # Количество по каждому полю: подпись → наибольшее значение.
        # Подписи берутся из связки (quantity_label), по умолчанию —
        # «Количество макетов».
        quantity_by_label = {}

        for cw in comp.works.all().select_related('work'):
            is_on = (
                cw.trigger == 'always'
                or (cw.trigger == 'lamination' and lamination_on)
                or (cw.trigger == 'optional' and cw.work_id in work_ids)
            )
            if not is_on:
                continue
            if cw.work.name == 'Скругление углов':
                rounded = True
            if cw.show_quantity:
                qty = int(work_quantities.get(str(cw.work_id), 1) or 1)
                label = cw.quantity_label or DEFAULT_QUANTITY_LABEL
                quantity_by_label[label] = max(quantity_by_label.get(label, 1), qty)

        if rounded:
            properties_list.append({
                'name': f'{prefix}Скругление углов',
                'type': 'string',
                'value': 'да',
            })

        for label, qty in quantity_by_label.items():
            if qty <= 1:
                continue
            properties_list.append({
                'name': f'{prefix}{label}',
                'type': 'string',
                'value': str(qty),
            })

    mass_text = _mass_text(mass_g)
    if mass_text:
        properties_list.append({
            'name': 'Масса',
            'type': 'string',
            'value': mass_text,
        })

    return properties_list


def render_webcalc_properties_text(properties_list):
    """
    Превращает характеристики в текст для Product.properties.

    Формат тот же, что сайт пишет в заявку: «Название: значение<br>…».
    «Скругление углов» выводится без значения — как на сайте.
    """
    lines = []
    for prop in properties_list:
        if prop['name'] == 'Скругление углов':
            lines.append(prop['name'])
        else:
            lines.append(f"{prop['name']}: {prop['value']}")
    return '<br>'.join(lines)


def _first_selected_material_preview_url(calculator, payload):
    """URL превью первой картинки первого выбранного материала."""
    from .models import WebCalculatorComponentPaper

    components_by_id = {c.id: c for c in calculator.components.all()}

    for comp_in in payload.get('components') or []:
        comp = components_by_id.get(comp_in.get('component_id'))
        if not comp:
            continue

        paper_id = comp_in.get('paper_id')
        if not paper_id:
            continue

        link = WebCalculatorComponentPaper.objects.filter(
            component=comp,
            material_id=paper_id,
        ).first()

        if not link:
            continue

        if not link.preview_image_1:
            return ''

        return _webcalc_file_url(link.preview_image_1)

    return ''


def build_product_for_webcalc(calculator, payload, proschet, price=None, mass_g=None):
    """
    Собирает словарь товара для Moguta API.

    Название — короткое: «Визитки 90×50 мм».
    Параметры передаются отдельными характеристиками:
    бумага, печать, тираж, ламинация, скругление углов,
    количество макетов, масса.
    """
    from django.conf import settings

    title = build_webcalc_title(calculator, payload)

    if price is not None:
        actual_price = float(price)
    else:
        actual_price = float(proschet.total_price)

    if price is not None:
        # Сравниваем с той ценой, которая должна получиться ПОСЛЕ подгонки
        # «цена за штуку вверх до копеек» — именно так считается цена товара
        # при добавлении в корзину. Иначе лог срабатывал бы на каждом обычном
        # округлении; так в него попадут только настоящие расхождения.
        try:
            expected_price = apply_unit_price_rounding(
                Decimal(str(proschet.total_price)),
                proschet.circulation,
            )
            if abs(Decimal(str(price)) - expected_price) > Decimal('0.01'):
                logger.info(
                    "Цена товара %s не совпала с просчётом: передано=%s, ожидалось=%s (расчёт=%s)",
                    proschet.number, price, expected_price, proschet.total_price,
                )
        except (ValueError, TypeError, InvalidOperation):
            pass

    properties_list = build_webcalc_properties(calculator, payload, mass_g=mass_g)

    lines = [f'<h3>{title}</h3>', '<ul>']
    for prop in properties_list:
        lines.append(f"<li><b>{prop['name']}:</b> {prop['value']}</li>")
    lines.append('</ul>')
    lines.append(f'<p><b>Номер просчёта:</b> {proschet.number}</p>')
    lines.append(f'<p><b>Итоговая цена:</b> {actual_price:.2f} ₽</p>')
    description = '\n'.join(lines)

    short_description = f'{title}. Цена: {actual_price:.2f} ₽'
    code = proschet.number

    weight_kg = 0.0
    if mass_g:
        weight_kg = round(float(mass_g) / 1000.0, 3)

    return {
        'title':             title[:200],
        'image_url':         _first_selected_material_preview_url(calculator, payload),
        'code':              code,
        'price':             f'{actual_price:.2f}',
        'price_course':      f'{actual_price:.2f}',
        'count':             -1,
        'cat_id':            settings.MOGUTA_CATEGORY_ID,
        'description':       description,
        'short_description': short_description,
        'weight':            weight_kg,
        'activity':          1,
        'unit':              'шт.',
        'currency_iso':      'RUR',
        'property':          properties_list,
    }