# orders/views.py
"""
Представления (views) приложения "orders" (Заказы и изделия).

На этом шаге — только одна заглушка: главная страница заказов.
Все остальные операции (создание заказа из просчёта, добавление изделия
в имеющийся заказ, создание просчёта из изделия) будут добавлены
отдельными шагами.
"""

# Импорт render для возврата HTML-страницы.
from django.shortcuts import render

# Декоратор: страница только для авторизованных пользователей.
from django.contrib.auth.decorators import login_required

# Отключаем кеширование страницы (важно — данные динамические).
from django.views.decorators.cache import never_cache

# Импорт модели заказов.
from .models import Order


@login_required(login_url='/login/')                 # Только для авторизованных
@never_cache                                          # Запрет кеширования
def index(request):
    """
    Главная страница приложения "orders".

    Отдаёт:
        - список неудалённых заказов (свежие сверху);
        - список клиентов (для выпадающего списка в форме создания заказа);
        - active_app/page_title — как у остальных страниц проекта.
    """
    # Создаем правило: подтягивать к заказу только НЕудаленные изделия.
    active_products = Product.objects.filter(is_deleted=False).order_by('position', 'id')
    # То же для товаров в заказе.
    active_tovary = OrderTovar.objects.filter(is_deleted=False).order_by('position', 'id')
    
    # Берём все не удалённые заказы, свежие сверху.
    orders = (
        Order.objects
        .filter(is_deleted=False)
        .select_related('client', 'web_order')
        # Применяем наше правило: в order.products попадут только активные изделия
        .prefetch_related(Prefetch('products', queryset=active_products))
        .prefetch_related(Prefetch('tovary', queryset=active_tovary))
        .order_by('-created_at')
    )

    # Клиенты — для селекта в форме создания.
    # Импорт локальный, как в calculator/views.py::index — Client нужен
    # только здесь, в шапке файла его держать смысла нет.
    clients = []
    try:
        from baza_klientov.models import Client, LegalEntity
        from django.db.models import Subquery, OuterRef

        # Создаем подзапрос: берем название основного юрлица для текущего клиента
        primary_le_name = LegalEntity.objects.filter(
            client=OuterRef('pk'),
            is_primary=True,
            is_deleted=False
        ).values('name')[:1]

        # Прикрепляем это название к клиентам (берем только неудаленных клиентов)
        clients = Client.objects.filter(is_deleted=False).annotate(
            primary_le_name=Subquery(primary_le_name)
        ).order_by('name')
    except ImportError:
        pass

    # Группируем заказы по статусам для вывода в 4 колонки/блока.
    # Сортируем активные заказы по возрастанию оставшихся рабочих часов
    # (чем меньше часов, тем выше заказ в списке).
    orders_in_progress = sorted([o for o in orders if o.status == 'in_progress'], key=lambda o: o.get_working_hours_remaining())
    orders_accepted    = sorted([o for o in orders if o.status == 'accepted'], key=lambda o: o.get_working_hours_remaining())
    orders_ready       = sorted([o for o in orders if o.status == 'ready'], key=lambda o: o.get_working_hours_remaining())
    
    # ===== ПАГИНАЦИЯ ВЫДАННЫХ ЗАКАЗОВ =====
    # Выданных может быть сотни. Отдаём сразу только 10, остальные — по кнопке
    # «Далее» (см. api_rows). При перезагрузке страницы снова 10.
    # Выданные заказы сортируем по дате фактической выдачи (completed_at).
    # Если дата выдачи не указана (старые заказы) — используем дату обновления (updated_at).
    # Сначала самые свежие (reverse=True).
    all_completed = sorted(
        [o for o in orders if o.status == 'completed'], 
        key=lambda o: (o.completed_at or o.updated_at or o.created_at), 
        reverse=True
    )
    total_completed_count = len(all_completed)
    completed_limit = 10
    orders_completed = all_completed[:completed_limit]

    # Формируем контекст для шаблона.
    context = {
        'orders': orders,                              # Полный список (для поиска, если понадобится)
        'orders_in_progress': orders_in_progress,
        'orders_accepted': orders_accepted,
        'orders_ready': orders_ready,
        'orders_completed': orders_completed,
        # Общее количество выданных — нужно шаблону, чтобы показать кнопку
        # «Далее», только если есть что догружать.
        'total_completed_count': total_completed_count,
        'clients': clients,
        'active_app': 'orders',
        'page_title': 'Заказы',
        'session_key': request.session.session_key or '',
    }

    # Рендерим шаблон.
    return render(request, 'orders/index.html', context)




# ============================================================================
# ИМПОРТЫ ДЛЯ API-ЭНДПОИНТОВ
# ============================================================================
# Эти импорты находятся ниже по файлу, а не в начале, потому что
# функция index() выше использует только Order и render, а всё
# нижеперечисленное нужно только API-эндпоинтам. Такой порядок
# не обязателен, но делает верх файла читаемее.

import json                                              # Разбор JSON из тела запроса
from datetime import datetime                            # Парсинг строки в дату (для готовности)
from decimal import Decimal                              # Точные десятичные числа (для цен)

from django.http import JsonResponse                     # Ответ в формате JSON
from django.shortcuts import get_object_or_404           # 404, если объект не найден
from django.utils import timezone                        # Часовые пояса (МСК ↔ UTC)
from django.views.decorators.http import require_POST, require_GET  # Ограничение методов

# Импорты для WebSocket-уведомлений
from channels.layers import get_channel_layer
from asgiref.sync import async_to_sync

from calculator.models_list_proschet import Proschet     # Модель просчёта

from django.db import transaction                         # Атомарность для api_replace_product_in_order
from django.db.models import Prefetch
from .models import Order, Product, OrderTovar
from .services import (                                  # Сервисные функции
    create_order_from_proschet,
    add_product_to_order,
    create_proschet_from_product,
)


# ============================================================================
# ВСПОМОГАТЕЛЬНАЯ ФУНКЦИЯ: РАЗБОР JSON
# ============================================================================

def _parse_json(request):
    """
    Разбирает тело запроса как JSON.
    Возвращает dict или бросает ValueError с понятным сообщением.
    Используется во всех POST-эндпоинтах ниже — чтобы не дублировать
    try/except в каждом.
    """
    try:
        return json.loads(request.body.decode('utf-8'))
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise ValueError('Некорректный JSON в теле запроса')


# ============================================================================
# API 1: СОЗДАТЬ НОВЫЙ ЗАКАЗ ИЗ ПРОСЧЁТА
# ============================================================================

@login_required                                          # Только для авторизованных
@require_POST                                            # Только POST
def api_create_order_from_proschet(request):
    """
    Создаёт новый заказ из просчёта.

    Ожидаемый JSON в теле:
        {
            "proschet_id": 42,
            "comment": "Срочный заказ"      // необязательно
        }

    Возвращает JSON:
        {
            "success": true,
            "order_id": 7,
            "order_number": "ORD-3",
            "product_id": 11
        }

    Или при ошибке:
        { "success": false, "error": "<описание>" } + HTTP-статус 400/404/500
    """

    # --- Разбираем JSON ---
    try:
        data = _parse_json(request)
    except ValueError as e:
        return JsonResponse({'success': False, 'error': str(e)}, status=400)

    # --- Проверяем входные данные ---
    proschet_id = data.get('proschet_id')
    comment = (data.get('comment') or '').strip()

    if not proschet_id:
        return JsonResponse(
            {'success': False, 'error': 'Не указан ID просчёта'},
            status=400
        )

    # --- Находим просчёт (только не удалённый) ---
    proschet = get_object_or_404(Proschet, pk=proschet_id, is_deleted=False)

    # --- Вызываем сервисную функцию ---
    # Вся тяжёлая работа — в services.create_order_from_proschet
    # (создание Order + Product + копирование вложенной структуры).
    try:
        order, product = create_order_from_proschet(
            proschet=proschet,
            comment=comment,
            created_by=request.user,        # Запоминаем, кто создал заказ
        )
    except ValueError as e:
        # Наши бизнес-ошибки — например, «у просчёта нет клиента».
        return JsonResponse({'success': False, 'error': str(e)}, status=400)
    except Exception as e:
        # Любая другая ошибка (ошибка БД, баг в сервисе и т.п.).
        # Логируем трассировку в консоль и отдаём общее сообщение.
        import traceback
        traceback.print_exc()
        return JsonResponse(
            {'success': False, 'error': f'Внутренняя ошибка: {e}'},
            status=500
        )

    # --- Успех ---
    # Отправляем WebSocket-событие «заказ создан».
    _send_order_event('created', order, request)

    return JsonResponse({
        'success': True,
        'order_id': order.id,
        'order_number': order.number,
        'product_id': product.id,
    })


# ============================================================================
# API 2: ДОБАВИТЬ ИЗДЕЛИЕ В СУЩЕСТВУЮЩИЙ ЗАКАЗ
# ============================================================================

@login_required
@require_POST
def api_add_to_order(request):
    """
    Добавляет изделие (копию просчёта) в существующий заказ.

    Ожидаемый JSON в теле:
        {
            "proschet_id": 42,
            "order_id": 7
        }

    Возвращает JSON:
        {
            "success": true,
            "order_id": 7,
            "order_number": "ORD-3",
            "product_id": 15
        }
    """

    # --- Разбираем JSON ---
    try:
        data = _parse_json(request)
    except ValueError as e:
        return JsonResponse({'success': False, 'error': str(e)}, status=400)

    # --- Проверяем входные данные ---
    proschet_id = data.get('proschet_id')
    order_id = data.get('order_id')

    if not proschet_id:
        return JsonResponse(
            {'success': False, 'error': 'Не указан ID просчёта'},
            status=400
        )
    if not order_id:
        return JsonResponse(
            {'success': False, 'error': 'Не указан ID заказа'},
            status=400
        )

    # --- Находим просчёт и заказ ---
    proschet = get_object_or_404(Proschet, pk=proschet_id, is_deleted=False)
    order = get_object_or_404(Order, pk=order_id, is_deleted=False)


    # --- Вызываем сервисную функцию ---
    try:
        product = add_product_to_order(proschet=proschet, order=order)
    except ValueError as e:
        return JsonResponse({'success': False, 'error': str(e)}, status=400)
    except Exception as e:
        import traceback
        traceback.print_exc()
        return JsonResponse(
            {'success': False, 'error': f'Внутренняя ошибка: {e}'},
            status=500
        )

    # --- Успех ---
    # Отправляем WebSocket-событие «заказ обновлён».
    _send_order_event('updated', order, request)
    return JsonResponse({
        'success': True,
        'order_id': order.id,
        'order_number': order.number,
        'product_id': product.id,
    })


# ============================================================================
# API 3: СОЗДАТЬ НОВЫЙ ПРОСЧЁТ ИЗ ИЗДЕЛИЯ
# ============================================================================

@login_required
@require_POST
def api_proschet_from_product(request):
    """
    Создаёт новый просчёт из изделия.
    Цена пересчитается на актуальные справочники.

    Ожидаемый JSON в теле:
        {
            "product_id": 11
        }

    Возвращает JSON:
        {
            "success": true,
            "proschet_id": 88,
            "proschet_number": "PR-88"
        }
    """

    # --- Разбираем JSON ---
    try:
        data = _parse_json(request)
    except ValueError as e:
        return JsonResponse({'success': False, 'error': str(e)}, status=400)

    # --- Проверяем входные данные ---
    product_id = data.get('product_id')
    if not product_id:
        return JsonResponse(
            {'success': False, 'error': 'Не указан ID изделия'},
            status=400
        )

    # --- Находим изделие ---
    product = get_object_or_404(Product, pk=product_id, is_deleted=False)

    # --- Вызываем сервисную функцию ---
    try:
        proschet = create_proschet_from_product(product)
    except ValueError as e:
        return JsonResponse({'success': False, 'error': str(e)}, status=400)
    except Exception as e:
        import traceback
        traceback.print_exc()
        return JsonResponse(
            {'success': False, 'error': f'Внутренняя ошибка: {e}'},
            status=500
        )

    # --- Успех ---
    return JsonResponse({
        'success': True,
        'proschet_id': proschet.id,
        'proschet_number': proschet.number,
    })


# ============================================================================
# API 4: СПИСОК ВСЕХ АКТИВНЫХ ЗАКАЗОВ
# ============================================================================

@login_required
@require_GET
def api_all_orders(request):
    """
    Возвращает список всех не удалённых заказов (без фильтра по клиенту).
    Используется фронтом для выпадающего списка «Добавить в имеющийся».

    URL: /orders/api/all-orders/

    Возвращает JSON:
        {
            "success": true,
            "orders": [
                {
                    "id": 7,
                    "number": "ORD-3",
                    "client_name": "Иван Иванов",
                    "created_at": "10.10.2026 15:42",
                    "products_count": 2,
                    "formatted_total_price": "1250.00 ₽"
                },
                ...
            ]
        }
    """

    # --- Берём все не удалённые заказы ---
    # select_related('client') — подгружает клиента одним запросом,
    # чтобы не было N+1 при обращении к order.client.name в цикле ниже.
    # Такое же правило подгрузки только активных изделий
    active_products = Product.objects.filter(is_deleted=False)
    
    orders = (
        Order.objects
        .filter(is_deleted=False)
        .select_related('client')
        .prefetch_related(Prefetch('products', queryset=active_products))
        .order_by('-created_at')
    )

    # --- Формируем ответ ---
    orders_data = []
    for order in orders:
        orders_data.append({
            'id': order.id,
            'number': order.number,
            'client_name': order.client.name if order.client else '—',
            'created_at': order.created_at.strftime('%d.%m.%Y %H:%M'),
            'products_count': order.products.filter(is_deleted=False).count(),
            'formatted_total_price': order.formatted_total_price,
        })

    return JsonResponse({
        'success': True,
        'orders': orders_data,
    })



# ============================================================================
# VIEW: КАРТОЧКА ЗАКАЗА
# ============================================================================

@login_required
@never_cache
def order_detail(request, order_id):
    """
    Страница одного заказа.

    URL: /orders/<order_id>/

    Показывает:
        - номер заказа, клиента, даты;
        - комментарий (редактируется инлайн на этой странице);
        - общую стоимость;
        - список изделий этого заказа (карточки с составом и кнопкой
          «Создать просчёт из изделия»);
        - список товаров (штампы, оснастка и т.п.);
        - селекты для смены клиента, юрлица и сотрудника.
    """
    # --- Находим заказ или 404 ---
    order = get_object_or_404(Order.objects.select_related('client', 'web_order'), pk=order_id)

    # --- Загружаем изделия заказа (не удалённые) ---
    # select_related подтягивает связанные справочники одним запросом.
    # Порядок изделий — по position, затем по id.
    products = (
        order.products
        .filter(is_deleted=False)
        .order_by('position', 'id')
    )

    # --- НОВОЕ: Загружаем товары заказа (не удалённые) ---
    tovary = (
        order.tovary
        .filter(is_deleted=False)
        .order_by('position', 'id')
    )

    # --- НОВОЕ: Загружаем клиентов для выпадающего списка ---
    clients = []
    try:
        from baza_klientov.models import Client, LegalEntity
        from django.db.models import Subquery, OuterRef

        # Подзапрос: название основного юрлица для текущего клиента
        primary_le_name = LegalEntity.objects.filter(
            client=OuterRef('pk'),
            is_primary=True,
            is_deleted=False
        ).values('name')[:1]

        # Прикрепляем это название к клиентам (берем только неудаленных клиентов)
        clients = Client.objects.filter(is_deleted=False).annotate(
            primary_le_name=Subquery(primary_le_name)
        ).order_by('name')
    except ImportError:
        pass

    # --- Формируем контекст ---
    context = {
        'order': order,
        'products': products,
        'tovary': tovary,       # <--- Передаем товары
        'clients': clients,     # <--- Передаем клиентов
        'active_app': 'orders',
        'page_title': f'Заказ {order.number}',
        'session_key': request.session.session_key or '',
    }
    return render(request, 'orders/detail.html', context)


# ============================================================================
# API: ОБНОВИТЬ КОММЕНТАРИЙ ЗАКАЗА (инлайн-редактирование)
# ============================================================================

@login_required
@require_POST
def api_update_order_comment(request, order_id):
    """
    Обновляет комментарий заказа. Используется фронтом для инлайн-редактирования.

    URL: /orders/api/order/<order_id>/update-comment/

    Ожидаемый JSON:
        { "comment": "текст" }

    Возвращает JSON:
        { "success": true, "comment": "текст" }
    """

    # --- Находим заказ ---
    order = get_object_or_404(Order, pk=order_id)

    # --- Разбираем JSON ---
    try:
        data = _parse_json(request)
    except ValueError as e:
        return JsonResponse({'success': False, 'error': str(e)}, status=400)

    # --- Берём комментарий ---
    # Разрешаем пустую строку — комментарий необязателен.
    comment = (data.get('comment') or '').strip()

    # --- Сохраняем ---
    order.comment = comment
    order.save(update_fields=['comment', 'updated_at'])

    # --- Ответ ---
    return JsonResponse({
        'success': True,
        'comment': order.comment,
    })




# ============================================================================
# API 5: СОСТАВ ИЗДЕЛИЯ (для раскрытия карточки)
# ============================================================================

@login_required
@require_GET
def api_product_details(request, product_id):
    """
    Возвращает полный состав изделия (JSON) для раскрытия карточки:
        - шапка: title, circulation, total_price, даты, источники;
        - компоненты: принтер, бумага, тип/режим печати, sheet_count,
          runs_count, price_per_sheet, total_circulation_price;
        - для каждого компонента — вложенно: работы, ламинация,
          одностраничный расчёт, многостраничный расчёт.

    URL: /orders/api/product/<product_id>/details/
    """

    # --- Находим изделие ---
    product = get_object_or_404(Product, pk=product_id, is_deleted=False)

    # --- Загружаем компоненты с жадной подгрузкой связей ---
    # prefetch_related подтягивает работы/ламинацию/расчёты одним запросом
    # на каждый тип связи, чтобы не было N+1.
    components = (
        product.components
        .select_related('printer', 'paper')
        .prefetch_related('works', 'works__work')
    )

    # --- Собираем данные по каждому компоненту ---
    components_data = []

    for comp in components:
        # Работы (кроме удалённых).
        works_data = []
        for w in comp.works.filter(is_deleted=False):
            works_data.append({
                'id': w.id,
                'number': w.number or '',
                'title': w.title,
                'cost': float(w.cost),
                'markup_percent': float(w.markup_percent),
                'price': float(w.price),
                'quantity': w.quantity,
                'formula_type': w.formula_type,
                'lines_count': w.lines_count,
                'items_per_sheet': w.items_per_sheet,
                'total_price': float(w.total_price),
                'formatted_total_price': f"{w.total_price:.2f} ₽",
            })

        # Ламинация (OneToOne, может отсутствовать).
        lamination_data = None
        lamination = getattr(comp, 'lamination', None)
        if lamination is not None and lamination.is_enabled:
            lamination_data = {
                'is_enabled': True,
                'side': lamination.side,
                'side_display': lamination.get_side_display(),
                'laminator_name': lamination.laminator.name if lamination.laminator else None,
                'film_name': lamination.film.name if lamination.film else None,
                'laminator_price': float(lamination.laminator_price),
                'film_price': float(lamination.film_price),
                'total_price': float(lamination.total_price),
                'formatted_total_price': f"{lamination.total_price:.2f} ₽",
            }

        # Одностраничный расчёт (OneToOne, может отсутствовать).
        vich_data = None
        vich = getattr(comp, 'vichisliniya', None)
        if vich is not None:
            vich_data = {
                'item_width': float(vich.item_width),
                'item_height': float(vich.item_height),
                'vyleta': vich.vyleta,
                'color': vich.color,
                'fit_horizontal': vich.fit_horizontal,
                'fit_vertical': vich.fit_vertical,
                'fit_total': vich.fit_total,
                'fit_selected_orientation': vich.fit_selected_orientation,
                'list_count': float(vich.list_count),
                'cuts_count': vich.cuts_count,
            }

        # Многостраничный расчёт (OneToOne, может отсутствовать).
        mp_data = None
        mp = getattr(comp, 'multipage', None)
        if mp is not None:
            mp_data = {
                'binding_name': mp.binding.name if mp.binding else None,
                'total_pages': mp.total_pages,
                'copies': mp.copies,
                'finished_width': float(mp.finished_width),
                'finished_height': float(mp.finished_height),
                'vyleta': mp.vyleta,
                'color': mp.color,
                'booklet_orientation': mp.booklet_orientation,
                # ===== Поля размещения страниц — нужны для отрисовки раскладки =====
                'fit_horizontal': mp.fit_horizontal,
                'fit_vertical': mp.fit_vertical,
                'fit_total': mp.fit_total,
                'fit_landscape_total': mp.fit_landscape_total,
                'fit_portrait_total': mp.fit_portrait_total,
                'fit_selected_orientation': mp.fit_selected_orientation,
                # ===== Результат и признак активности =====
                'sheet_count': float(mp.sheet_count),
                'is_active': mp.is_active,
            }

        components_data.append({
            'id': comp.id,
            'number': comp.number or '',
            'position': comp.position,
            'printer_name': comp.printer.name if comp.printer else None,
            'paper_name': comp.paper.name if comp.paper else None,
            # ===== Размеры печатного листа принтера (для раскладки) =====
            'sheet_width': float(comp.printer.sheet_format.width_mm) if (comp.printer and comp.printer.sheet_format) else None,
            'sheet_height': float(comp.printer.sheet_format.height_mm) if (comp.printer and comp.printer.sheet_format) else None,
            'margin': float(comp.printer.margin_mm) if (comp.printer and comp.printer.margin_mm is not None) else None,            
            'print_type': comp.print_type,
            'print_type_display': comp.get_print_type_display(),
            'printing_mode': comp.printing_mode,
            'printing_mode_display': comp.get_printing_mode_display(),
            'color_mode': comp.color_mode,
            'price_per_sheet': float(comp.price_per_sheet) if comp.price_per_sheet is not None else 0.0,
            'formatted_price_per_sheet': f"{comp.price_per_sheet:.2f} ₽" if comp.price_per_sheet is not None else "—",
            'sheet_count': float(comp.sheet_count),
            'formatted_sheet_count': f"{comp.sheet_count:.2f}",
            'runs_count': comp.runs_count,
            'material_price': float(comp.material_price),
            'formatted_material_price': f"{comp.material_price:.2f} ₽",
            'total_circulation_price': float(comp.total_circulation_price),
            'formatted_total_circulation_price': f"{comp.total_circulation_price:.2f} ₽",
            'works': works_data,
            'lamination': lamination_data,
            'vichisliniya': vich_data,
            'multipage': mp_data,
        })

    # --- Ответ ---
    return JsonResponse({
        'success': True,
        'product': {
            'id': product.id,
            'title': product.title,
            'circulation': product.circulation,
            'total_price': float(product.total_price),
            'formatted_total_price': product.formatted_total_price,
            'created_at': product.created_at.strftime('%d.%m.%Y %H:%M'),
            'source_proschet_number': product.source_proschet.number if product.source_proschet else None,
            'source_template_name': product.source_template.name if product.source_template else None,
            # ===== СКИДКА =====
            'discount': float(product.frozen_discount) if product.frozen_discount is not None else None,
            # ===== ЗАМОРОЖЕННЫЕ МАССА / ОБЪЁМ / СТОПКИ =====
            'frozen_total_mass_g': float(product.frozen_total_mass_g),
            'frozen_total_volume_cm3': float(product.frozen_total_volume_cm3),
            'frozen_stacks': product.frozen_stacks or [],
            'components': components_data,
        }
    })


# ============================================================================
# API 6: HTML-ПАРТИАЛ СПИСКА ЗАКАЗОВ (для перерисовки tbody без перезагрузки)
# ============================================================================

@login_required
@require_GET
def api_rows(request):
    """
    Возвращает HTML-партиал orders/sections/_order_rows.html
    с актуальным списком не удалённых заказов.

    Используется JS секции «Список заказов» после создания, удаления
    или инлайн-редактирования заказа — чтобы перерисовать только tbody
    таблицы, без перезагрузки всей страницы. Это сохраняет открытые
    модалки, введённые фильтры поиска и прокрутку.

    Сортировка и фильтр — те же, что в index(): по дате создания (новые
    сверху), без удалённых.

    select_related('client', 'web_order') — подгружаем клиента и заявку
    с сайта одним JOIN-запросом, чтобы в шаблоне order.client.name и
    order.web_order.comment не породили N+1.
    """
    # ===== ПАГИНАЦИЯ ВЫДАННЫХ ЗАКАЗОВ =====
    # JS-фронт передаёт ?completed_limit=N. Лимит растёт при клике на «Далее».
    try:
        completed_limit = int(request.GET.get('completed_limit', 10))
    except (ValueError, TypeError):
        completed_limit = 10
    if completed_limit < 10:
        completed_limit = 10
    if completed_limit > 1000:
        completed_limit = 1000

    # Порядок изделий внутри заказа: position → id.
    # См. подробный комментарий в index().
    active_products = Product.objects.filter(is_deleted=False).order_by('position', 'id')
    active_tovary = OrderTovar.objects.filter(is_deleted=False).order_by('position', 'id')
    orders = (
        Order.objects
        .filter(is_deleted=False)
        .select_related('client', 'web_order')
        .prefetch_related(Prefetch('products', queryset=active_products))
        .prefetch_related(Prefetch('tovary', queryset=active_tovary))
        .order_by('-created_at')
    )

    # ===== ПАГИНАЦИЯ ВЫДАННЫХ ЗАКАЗОВ =====
    # Выданных может быть сотни. Отдаём сразу только 10, остальные — по кнопке
    # «Далее» (см. api_rows). При перезагрузке страницы снова 10.
    # Выданные заказы сортируем по дате фактической выдачи (completed_at).
    # Если дата выдачи не указана (старые заказы) — используем дату обновления (updated_at).
    # Сначала самые свежие (reverse=True).
    all_completed = sorted(
        [o for o in orders if o.status == 'completed'], 
        key=lambda o: (o.completed_at or o.updated_at or o.created_at), 
        reverse=True
    )
    total_completed_count = len(all_completed)
    orders_completed = all_completed[:completed_limit]

    return render(
        request,
        'orders/sections/_order_rows.html',
        {
            'orders': orders,
            # Применяем ту же сортировку по рабочим часам
            'orders_in_progress': sorted([o for o in orders if o.status == 'in_progress'], key=lambda o: o.get_working_hours_remaining()),
            'orders_accepted':    sorted([o for o in orders if o.status == 'accepted'], key=lambda o: o.get_working_hours_remaining()),
            'orders_ready':       sorted([o for o in orders if o.status == 'ready'], key=lambda o: o.get_working_hours_remaining()),
            'orders_completed':   orders_completed,
            'total_completed_count': total_completed_count,
        },
    )

# ============================================================================
# API 7: РУЧНОЕ СОЗДАНИЕ ЗАКАЗА
# ============================================================================

@login_required
@require_POST
def api_create_order(request):
    """
    Создаёт новый заказ вручную (без изделий) из формы «Создать».

    Принимает form-data (не JSON):
        client           — id клиента или пустая строка (необязателен);
        comment          — текст комментария (необязателен);
        ready_datetime   — 'YYYY-MM-DDTHH:MM' (значение от <input datetime-local>)
                           или пустая строка (тогда сервер применит дефолт модели:
                           15:00 следующего рабочего дня).

    Возвращает JSON:
        {success: true, order: {id, number, client_name, status,
                                 ready_datetime, comment, created_at}}
    Или:
        {success: false, error: '...'} + статус 400/500.

    ВАЖНО про часовой пояс:
        <input type="datetime-local"> даёт «локальную» строку без зоны.
        Пользователь вводит её в московском времени. Чтобы Django сохранил
        правильный UTC-момент (а в интерфейсе потом отобразилось ровно то,
        что ввёл пользователь), делаем три шага:
            1) strptime → naive datetime;
            2) make_aware(…, Europe/Moscow) → aware в МСК;
            3) Django сам переведёт его в UTC при сохранении
               (при условии USE_TZ=True в settings — что в проекте включено).
        Та же логика, что в counter/consumers.py::add_order_with_client.
    """
    # --- Берём поля формы. get(...) с дефолтом: отсутствие поля не ломает запрос. ---
    client_id_raw   = (request.POST.get('client')         or '').strip()
    comment_raw     = (request.POST.get('comment')        or '').strip()
    ready_raw       = (request.POST.get('ready_datetime') or '').strip()

    # --- Клиент (необязателен). Если id задан — ищем в БД. ---
    client = None
    client_address = ''
    if client_id_raw:
        try:
            from baza_klientov.models import Client
            client = Client.objects.get(id=client_id_raw)
            # Запоминаем адрес клиента для доставки
            client_address = client.address or ''
        except (ImportError, Client.DoesNotExist):
            return JsonResponse(
                {'success': False, 'error': 'Клиент не найден'},
                status=404,
            )

    # --- Дата готовности. ---
    # Пусто → не передаём поле в create(): модель подставит default_ready_datetime().
    # Непусто → парсим и делаем aware в московском поясе.
    ready_datetime_parsed = None
    if ready_raw:
        try:
            # 1) 'YYYY-MM-DDTHH:MM' → naive datetime
            naive = datetime.strptime(ready_raw, '%Y-%m-%dT%H:%M')
            # 2) Проставляем часовой пояс проекта (Europe/Moscow из settings).
            #    timezone.get_current_timezone() берёт значение из TIME_ZONE.
            ready_datetime_parsed = timezone.make_aware(
                naive, timezone.get_current_timezone()
            )
        except ValueError:
            return JsonResponse(
                {'success': False, 'error': 'Некорректный формат даты готовности'},
                status=400,
            )

    # --- Создаём заказ. ---
    # Собираем kwargs только с теми полями, которые реально передаём.
    # Если ready_datetime_parsed = None — поле не передаём,
    # сработает default модели.
    create_kwargs = {
        'client':     client,
        'comment':    comment_raw,
        'created_by': request.user,
        'delivery_address': client_address,
    }
    if ready_datetime_parsed is not None:
        create_kwargs['ready_datetime'] = ready_datetime_parsed

    try:
        order = Order.objects.create(**create_kwargs)
    except Exception as e:
        import traceback
        traceback.print_exc()
        return JsonResponse(
            {'success': False, 'error': f'Внутренняя ошибка: {e}'},
            status=500,
        )

    # Отправляем WebSocket-событие «заказ создан».
    _send_order_event('created', order, request)

    # --- Ответ. Формат — плоский, JS (шаг 5) им и воспользуется. ---
    return JsonResponse({
        'success': True,
        'order': {
            'id':              order.id,
            'number':          order.number,
            'client_name':     order.client.name if order.client else '',
            'client_id':       order.client.id if order.client else None,
            'status':          order.status,
            'status_display':  order.get_status_display(),
            'ready_datetime':  order.ready_datetime.strftime('%d.%m.%Y %H:%M'),
            'comment':         order.comment or '',
            'created_at':      order.created_at.strftime('%d.%m.%Y %H:%M'),
            'products_count':  order.products.filter(is_deleted=False).count(),
            'total_price':     order.formatted_total_price,
            'working_hours_remaining': order.get_working_hours_remaining(), # <--- ДОБАВЛЕНА ЭТА СТРОКА
        },
    })


# ============================================================================
# API 8: ИНЛАЙН-РЕДАКТИРОВАНИЕ ПОЛЯ ЗАКАЗА
# ============================================================================

@login_required
@require_POST
def api_update_order(request, order_id):
    """
    Обновляет одно поле заказа (инлайн-редактирование в списке).

    URL: /orders/api/order/<order_id>/update-field/

    Принимает form-data:
        field_name   — 'client' | 'status' | 'ready_datetime' | 'comment';
        field_value  — новое значение в виде строки.

    Возвращает JSON:
        {
          success: true,
          order: {
            id, number, client_id, client_name, status, status_display,
            ready_datetime (dd.mm.YYYY HH:MM), comment, created_at,
            products_count, total_price
          }
        }
    Или:
        {success: false, error: '...'} + статус 400/404.

    ВАЖНО:
        Поле ready_datetime модели обязательное (не null),
        поэтому пустое значение отклоняем с 400.
        Часовой пояс — тот же приём, что в api_create_order
        (make_aware в Europe/Moscow → Django сохранит в UTC).
    """
    # --- Находим заказ. Только неудалённый. ---
    order = get_object_or_404(Order, pk=order_id, is_deleted=False)

    field_name  = (request.POST.get('field_name')  or '').strip()
    field_value = (request.POST.get('field_value') or '').strip()

    # --- Ветвление по полю. ---
    if field_name == 'client':
        # Пусто → «без клиента». Иначе — ищем клиента по id.
        if field_value == '':
            order.client = None
        else:
            try:
                from baza_klientov.models import Client
                client = Client.objects.get(id=field_value)
                order.client = client
                # АВТОЗАПОЛНЕНИЕ АДРЕСА ДОСТАВКИ
                if client.address:
                    order.delivery_address = client.address
            except (ImportError, Client.DoesNotExist):
                return JsonResponse(
                    {'success': False, 'error': 'Клиент не найден'},
                    status=404,
                )

    elif field_name == 'status':
        # Проверяем, что значение есть в списке choices.
        allowed_statuses = {choice[0] for choice in Order.STATUS_CHOICES}
        if field_value not in allowed_statuses:
            return JsonResponse(
                {'success': False, 'error': 'Недопустимое значение статуса'},
                status=400,
            )
        order.status = field_value
        
        # ЛОГИКА ФИКСАЦИИ ДАТЫ ВЫДАЧИ:
        # Если перевели в 'completed' — ставим текущее время (если еще не стоит).
        # Если вернули в другой статус — очищаем дату выдачи.
        if field_value == 'completed':
            if not order.completed_at:
                order.completed_at = timezone.now()
        else:
            order.completed_at = None

    elif field_name == 'ready_datetime':
        # Пустое значение не принимаем — поле обязательное.
        if not field_value:
            return JsonResponse(
                {'success': False, 'error': 'Дата готовности не может быть пустой'},
                status=400,
            )
        try:
            naive = datetime.strptime(field_value, '%Y-%m-%dT%H:%M')
            order.ready_datetime = timezone.make_aware(
                naive, timezone.get_current_timezone()
            )
        except ValueError:
            return JsonResponse(
                {'success': False, 'error': 'Некорректный формат даты готовности'},
                status=400,
            )

        # Изменение сделал менеджер — срок подтверждён.
        order.ready_confirmed = True
        order.ready_confirmed_at = timezone.now()
        order.ready_confirmed_by = request.user
        order.terms_source = 'manager'
        order.terms_updated_at = timezone.now()

        # Дата доставки — следующий рабочий день после новой готовности.
        if order.is_delivery:
            from sroki.services import next_working_day
            order.delivery_date = next_working_day(order.ready_datetime.date())

    elif field_name == 'comment':
        # Ограничение длины — как в proschety.views.update_proschet_comment.
        if len(field_value) > 5000:
            return JsonResponse(
                {'success': False, 'error': 'Комментарий не должен превышать 5000 символов'},
                status=400,
            )
        order.comment = field_value
    elif field_name == 'is_paid':
        was_paid = order.is_paid
        order.is_paid = field_value == 'true' or field_value == '1'

        # Отметили оплату впервые — пересчитываем срок. Для заказов с сайта
        # это делает web_orders-helper с учётом утверждения макета; для
        # обычных заказов оставляем прежний расчёт по оплате.
        if order.is_paid and not was_paid and getattr(order, 'web_order', None) is None:
            from sroki.integration import apply_terms_to_order
            apply_terms_to_order(order, source='payment')

    elif field_name == 'payer_type':
        if field_value not in ['', 'legal', 'individual']:
            return JsonResponse({'success': False, 'error': 'Недопустимый тип плательщика'}, status=400)
        order.payer_type = field_value
        # При смене типа плательщика очищаем поле, которое к нему не относится
        if field_value == 'legal':
            order.payment_method = ''
        elif field_value == 'individual':
            order.invoice_number = ''

    elif field_name == 'invoice_number':
        if len(field_value) > 50:
            return JsonResponse({'success': False, 'error': 'Номер счёта слишком длинный'}, status=400)
        order.invoice_number = field_value

    elif field_name == 'payment_method':
        if field_value not in ['', 'card', 'yookassa', 'cash']:
            return JsonResponse({'success': False, 'error': 'Недопустимый способ оплаты'}, status=400)
        order.payment_method = field_value
    elif field_name == 'documents_status':
        if field_value not in ['none', 'issued', 'edo']:
            return JsonResponse({'success': False, 'error': 'Недопустимый статус документов'}, status=400)
        order.documents_status = field_value
    elif field_name == 'legal_entity':
        if not field_value:
            order.legal_entity = None
        else:
            from baza_klientov.models import LegalEntity
            try:
                order.legal_entity = LegalEntity.objects.get(id=field_value)
            except LegalEntity.DoesNotExist:
                return JsonResponse({'success': False, 'error': 'Юрлицо не найдено'}, status=404)

    elif field_name == 'contact_person':
        if not field_value:
            order.contact_person = None
        else:
            from baza_klientov.models import ContactPerson
            try:
                cp = ContactPerson.objects.get(id=field_value)
                order.contact_person = cp
                
                # АВТОЗАПОЛНЕНИЕ ТЕЛЕФОНА ДОСТАВКИ
                cp_phone = cp.mobile or cp.phone or ''
                if cp_phone:
                    order.delivery_phone = cp_phone
                    
            except ContactPerson.DoesNotExist:
                return JsonResponse({'success': False, 'error': 'Сотрудник не найден'}, status=404)
    elif field_name == 'is_delivery':
        order.is_delivery = field_value == 'true' or field_value == '1'

    elif field_name == 'delivery_date':
        if not field_value:
            order.delivery_date = None
        else:
            try:
                # В HTML5 input type="date" значение приходит в формате YYYY-MM-DD
                order.delivery_date = datetime.strptime(field_value, '%Y-%m-%d').date()
            except ValueError:
                return JsonResponse({'success': False, 'error': 'Некорректный формат даты доставки'}, status=400)

        # Изменение сделал менеджер — срок подтверждён.
        order.ready_confirmed = True
        order.ready_confirmed_at = timezone.now()
        order.ready_confirmed_by = request.user
        order.terms_source = 'manager'
        order.terms_updated_at = timezone.now()

    elif field_name == 'delivery_address':
        if len(field_value) > 255:
            return JsonResponse({'success': False, 'error': 'Адрес слишком длинный (макс. 255)'}, status=400)
        order.delivery_address = field_value
    elif field_name == 'delivery_phone':
        if len(field_value) > 50:
            return JsonResponse({'success': False, 'error': 'Телефон слишком длинный'}, status=400)
        order.delivery_phone = field_value

    elif field_name == 'delivery_status':
        if field_value not in ['pending', 'delivered']:
            return JsonResponse({'success': False, 'error': 'Недопустимый статус доставки'}, status=400)
        order.delivery_status = field_value
    elif field_name == 'is_courier_ordered':
        order.is_courier_ordered = field_value == 'true' or field_value == '1'
    
    elif field_name == 'is_strict_time':
        # Флаг "строго ко времени". Включается/выключается двойным кликом по бейджу часов.
        order.is_strict_time = field_value == 'true' or field_value == '1'

    else:
        return JsonResponse(
            {'success': False, 'error': f'Поле "{field_name}" не поддерживается'},
            status=400,
        )

    # --- Сохраняем ТОЛЬКО те поля, которые изменены в этом запросе. ---
    #
    # ВАЖНО (защита от race condition):
    #   Фронт при переключении доставки отправляет ДВА параллельных запроса:
    #   is_delivery=true и delivery_status=pending. Также при быстром заполнении
    #   трёх полей доставки (дата, адрес, телефон) — три параллельных запроса.
    #
    #   Если использовать обычный order.save() (без update_fields), Django
    #   запишет ВСЕ поля объекта. Тогда «последний» запрос затрёт «чужие»
    #   изменения, прочитанные из БД до сохранения. Например, is_delivery=true
    #   от запроса A может быть затёрто на is_delivery=false из B, если B
    #   прочитал объект раньше, чем A сохранил своё изменение.
    #
    #   С update_fields=['is_delivery'] запрос A пишет ТОЛЬКО is_delivery,
    #   B — ТОЛЬКО delivery_status. Race исчезает.
    #
    # Побочные поля: некоторые обработчики меняют не одно, а два поля.
    #   • client         → delivery_address (автозаполнение адреса);
    #   • contact_person → delivery_phone   (автозаполнение телефона);
    #   • payer_type     → payment_method + invoice_number (очистка чужого поля).
    # Их включаем в update_fields только для этих случаев.
    update_fields = [field_name, 'updated_at']
    if field_name == 'client':
        update_fields.append('delivery_address')
    elif field_name == 'contact_person':
        update_fields.append('delivery_phone')
    elif field_name == 'payer_type':
        update_fields.append('payment_method')
        update_fields.append('invoice_number')
    elif field_name == 'status':
        # Если меняли статус — нужно сохранить и completed_at
        update_fields.append('completed_at')


    elif field_name in ('ready_datetime', 'delivery_date'):
        # Вместе с датой сохраняем подтверждение и источник.
        update_fields.extend([
            'ready_confirmed',
            'ready_confirmed_at',
            'ready_confirmed_by',
            'terms_source',
            'terms_updated_at',
        ])

        # При изменении готовности пересчитанная дата доставки тоже сохраняется.
        if field_name == 'ready_datetime' and order.is_delivery:
            update_fields.append('delivery_date')

    try:
        order.save(update_fields=update_fields)
    except Exception as e:
        import traceback
        traceback.print_exc()
        return JsonResponse(
            {'success': False, 'error': f'Внутренняя ошибка: {e}'},
            status=500,
        )

    # Для заявки с сайта срок пересчитывается по правилам web_orders:
    # пока макет не проверен или заказ не оплачен — дата плавающая;
    # как только оба условия выполнены — фиксируется.
    if field_name == 'is_paid' and order.is_paid:
        linked_web_order = getattr(order, 'web_order', None)
        if linked_web_order is not None:
            from web_orders.services import recalculate_web_order_terms

            recalculate_web_order_terms(
                linked_web_order,
                moment=timezone.now(),
                source='payment',
                freeze_if_ready=True,
            )

    # Тип плательщика и способ оплаты — переносим в заявку сайта,
    # чтобы её видели ЛК и последующие клиентские действия.
    if field_name in ('payer_type', 'payment_method'):
        from web_orders.services import sync_order_payment_to_web_order

        sync_order_payment_to_web_order(order)

    # Изменение срока вручную — переносим в заявку, её видит сайт.
    if field_name in ('ready_datetime', 'delivery_date'):
        from sroki.integration import sync_terms_to_web_order
        sync_terms_to_web_order(order)

    # Отправляем WebSocket-событие «заказ обновлён».
    _send_order_event('updated', order, request)

    # --- Ответ в том же формате, что api_create_order (плюс два поля для строки). ---
    return JsonResponse({
        'success': True,
        'order': {
            'id':             order.id,
            'number':         order.number,
            'client_id':      order.client.id if order.client else None,
            'client_name':    order.client.name if order.client else '',
            'status':         order.status,
            'status_display': order.get_status_display(),
            'ready_datetime': order.ready_datetime.strftime('%d.%m.%Y %H:%M'),
            'comment':        order.comment or '',
            'created_at':     order.created_at.strftime('%d.%m.%Y %H:%M'),
            'products_count': order.products.filter(is_deleted=False).count(),
            'total_price':    order.formatted_total_price,
            'working_hours_remaining': order.get_working_hours_remaining(),
            # НОВЫЕ ПОЛЯ:
            'is_paid': order.is_paid,
            'payer_type': order.payer_type,
            'invoice_number': order.invoice_number,
            'payment_method': order.payment_method,
            'documents_status': order.documents_status,
            # НОВЫЕ ПОЛЯ ДОСТАВКИ:
            'is_delivery': order.is_delivery,
            'delivery_date': order.delivery_date.strftime('%Y-%m-%d') if order.delivery_date else '',
            'delivery_address': order.delivery_address,
            'delivery_phone': order.delivery_phone,
            'delivery_status': order.delivery_status,
            'delivery_status': order.delivery_status,
            'legal_entity_id': order.legal_entity.id if order.legal_entity else None,
            'legal_entity_edo_status': order.legal_entity.edo_status if order.legal_entity else None,
            'contact_person_id': order.contact_person.id if order.contact_person else None,
            'delivery_address': order.delivery_address,
            'is_strict_time': order.is_strict_time,
        },
    })


# ============================================================================
# API 9: МЯГКОЕ УДАЛЕНИЕ ЗАКАЗА
# ============================================================================

@login_required
@require_POST
def api_delete_order(request, order_id):
    """
    Мягкое удаление заказа (is_deleted=True).

    URL: /orders/api/order/<order_id>/delete/

    Ничего не принимает в теле (кроме CSRF).

    Возвращает JSON:
        {success: true, order_id, message}
    Или:
        {success: false, error: '...'} + статус 404.

    ВАЖНО:
        Заказ помечается is_deleted=True, но физически остаётся в БД.
        Это соответствует поведению удаления в других приложениях
        (proschety, calculator) и позволяет восстановить его через
        админку. Связанные изделия (Product) не трогаем — они
        фильтруются по собственному is_deleted в других местах
        и останутся в БД как снимки.
    """
    order = get_object_or_404(Order, pk=order_id, is_deleted=False)

    # ===== Оплаченный заказ не удаляем =====
    # Деньги уже получены, такой заказ — часть бухгалтерии. Снимать его
    # кнопкой нельзя: сначала разбираемся с оплатой вручную.
    if order.is_paid:
        return JsonResponse({
            'success': False,
            'error': 'Заказ уже оплачен — удалить нельзя',
        }, status=409)

    # ===== Удаляем заказ и связанную заявку =====
    # Заказ с сайта живёт в двух местах: заявка (web_orders) и заказ (orders).
    # Если убрать только заказ, заявка останется в /web-orders/ и будет
    # выглядеть как рабочая, хотя производства уже нет. Поэтому удаляем
    # обе записи в одной транзакции.
    with transaction.atomic():
        order.is_deleted = True
        order.save(update_fields=['is_deleted'])

        linked_web_order = None

        if order.web_order_id:
            from web_orders.models import WebOrder

            linked_web_order = WebOrder.objects.filter(
                pk=order.web_order_id,
                is_deleted=False,
            ).first()

            if linked_web_order is not None:
                linked_web_order.is_deleted = True
                linked_web_order.save(update_fields=['is_deleted', 'updated_at'])

    # Отправляем WebSocket-событие «заказ удалён».
    _send_order_event('deleted', order, request)

    # И второе событие — для открытых вкладок /web-orders/:
    # заявка исчезла из их списка.
    if linked_web_order is not None:
        from web_orders.views import _send_web_order_event

        _send_web_order_event('deleted', linked_web_order, request)

    return JsonResponse({
        'success': True,
        'order_id': order.id,
        'message': f'Заказ {order.number} удалён',
    })


# ============================================================================
# ВСПОМОГАТЕЛЬНАЯ ФУНКЦИЯ: ОТПРАВКА WEBSOCKET-СОБЫТИЯ
# ============================================================================

def _send_order_event(event_type, order, request, actor_name=None):
    """
    Отправляет событие в WebSocket-группу 'orders_list' (см. orders/consumers.py).
    Это заставит все открытые вкладки /orders/ перерисовать таблицу или показать тост.

    event_type: 'created' | 'updated' | 'deleted'

    ПРО actor_tab_id:
        Django session_key общий для всех вкладок одного браузера. Чтобы
        отличать «своё действие в этой вкладке» от «своё действие в другой
        вкладке того же пользователя», клиент шлёт заголовок X-Tab-Id
        (уникальный на вкладку, см. orders/static/orders/js/common/tab_id.js).
        Мы пробрасываем его в WS-событие как actor_tab_id — клиент сравнит
        со своим tab_id и решит, нужно ли перерисовывать страницу.
        Если заголовок не пришёл (например, запрос не из браузера, или
        старый кэшированный JS) — передаём пустую строку: клиент просто
        не сможет распознать «своё» действие и поведёт себя как раньше.
    """
    channel_layer = get_channel_layer()
    if channel_layer is None:
        return

    # Определяем имя пользователя для красивого уведомления
    actor_username = ''
    if request.user and request.user.is_authenticated:
        actor_username = request.user.get_full_name() or request.user.username

    # Действие пришло не от человека (например, от сайта): используем имя,
    # которое передал вызывающий код. Иначе в уведомлении было бы «Кто-то».
    if actor_name:
        actor_username = actor_name

    # Уникальный идентификатор вкладки, инициировавшей действие.
    # Отсутствует в заголовках — значит запрос пришёл не из нашего JS-клиента
    # (например, из админки или из старой закэшированной версии страницы).
    # В этом случае передаём пустую строку — клиент просто не сможет
    # распознать «своё» действие.
    actor_tab_id = request.headers.get('X-Tab-Id', '')

    # Отправляем в группу
    async_to_sync(channel_layer.group_send)(
        'orders_list',
        {
            'type': 'order_event',
            'event': event_type,
            'order_id': order.id,
            'order_number': order.number,
            'actor_username': actor_username,
            'actor_session_key': request.session.session_key or '',
            'actor_tab_id': actor_tab_id,
        }
    )

# ============================================================================
# API 10: СПИСОК КЛИЕНТОВ С ЮРЛИЦАМИ (для инлайн-редактирования)
# ============================================================================

@login_required
@require_GET
def api_clients(request):
    """
    Возвращает список клиентов для выпадающего списка при редактировании заказа.
    Включает название основного юрлица и флаг ЭДО.
    """
    clients_data = []
    try:
        from baza_klientov.models import Client, LegalEntity
        from django.db.models import Subquery, OuterRef

        # Подзапрос: название основного юрлица
        primary_le_name = LegalEntity.objects.filter(
            client=OuterRef('pk'),
            is_primary=True,
            is_deleted=False
        ).values('name')[:1]

        clients = Client.objects.filter(is_deleted=False).annotate(
            primary_le_name=Subquery(primary_le_name)
        ).order_by('name')
        
        for c in clients:
            clients_data.append({
                'id': c.id,
                'name': c.name,
                'primary_le_name': c.primary_le_name or '',
                'has_edo': c.has_edo,  # <--- ДОБАВИЛИ ЭТУ СТРОКУ
            })
    except ImportError:
        pass
        
    return JsonResponse({
        'success': True,
        'clients': clients_data
    })

# ============================================================================
# API 11: МЯГКОЕ УДАЛЕНИЕ ИЗДЕЛИЯ
# ============================================================================

@login_required
@require_POST
def api_delete_product(request, product_id):
    """
    Мягкое удаление изделия (is_deleted=True).
    Используется кнопкой-крестиком в раскрытом списке заказов.
    """
    product = get_object_or_404(Product, pk=product_id, is_deleted=False)
    
    product.is_deleted = True
    product.save(update_fields=['is_deleted'])
    
    # Отправляем WebSocket-событие, чтобы другие вкладки обновили таблицу
    # (используем существующую функцию, передав родительский заказ)
    _send_order_event('updated', product.order, request)
    
    return JsonResponse({
        'success': True,
        'product_id': product.id,
        'message': f'Изделие "{product.title}" удалено'
    })

# ============================================================================
# API 12: СПИСОК ПРОСЧЁТОВ (для добавления в заказ)
# ============================================================================

@login_required
@require_GET
def api_proschets_list(request):
    """
    Возвращает список активных просчётов (ID и название).
    Используется в выпадающем списке «Добавить из просчёта».
    """
    # Берем только неудаленные просчёты, сортируем по новизне
    proschets = Proschet.objects.filter(is_deleted=False).order_by('-created_at')
    
    data = []
    for p in proschets:
        data.append({
            'id': p.id,
            'number': p.number,
            'title': p.title,
        })
        
    return JsonResponse({
        'success': True,
        'proschets': data
    })

# ============================================================================
# API 13: ПОЛУЧЕНИЕ ИНФОРМАЦИИ О ЗАКАЗЕ (для плашки)
# ============================================================================

@login_required
@require_GET
def api_order_info(request, order_id):
    """
    Возвращает базовую информацию о заказе по его ID.
    Используется для отображения номера заказа и предзаполнения клиента.
    """
    order = get_object_or_404(Order, pk=order_id, is_deleted=False)
    return JsonResponse({
        'success': True,
        'order': {
            'id': order.id,
            'number': order.number,
            'client_id': order.client.id if order.client else None, # <--- ДОБАВИЛИ
        }
    })


# ============================================================================
# API 14: ЮРЛИЦА И СОТРУДНИКИ КЛИЕНТА (для выпадающих списков)
# ============================================================================

@login_required
@require_GET
def api_client_details(request, client_id):
    """
    Возвращает список активных юрлиц и сотрудников для указанного клиента.
    Используется для выпадающих списков в карточке заказа.
    """
    try:
        from baza_klientov.models import Client, LegalEntity, ContactPerson
        
        client = Client.objects.get(id=client_id)
        
        # Получаем неудаленные юрлица
        legal_entities = LegalEntity.objects.filter(client=client, is_deleted=False).order_by('name')
        le_data = [{
            'id': le.id, 
            'name': le.name, 
            'is_primary': le.is_primary,
            'edo_status': le.edo_status
        } for le in legal_entities]
        
        # Получаем неудаленных сотрудников
        contacts = ContactPerson.objects.filter(client=client, is_deleted=False).order_by('full_name')
        cp_data = [{
            'id': cp.id, 
            'name': cp.full_name, 
            'is_primary': cp.is_primary,
            # Приоритет отдаем мобильному, если его нет - стационарному
            'phone': cp.mobile or cp.phone or '' 
        } for cp in contacts]
        
        return JsonResponse({
            'success': True,
            'legal_entities': le_data,
            'contact_persons': cp_data
        })
        
    except Client.DoesNotExist:
        return JsonResponse({'success': False, 'error': 'Клиент не найден'}, status=404)
    except ImportError:
        return JsonResponse({'success': False, 'error': 'Приложение baza_klientov не найдено'}, status=500)


# ============================================================================
# ВСПОМОГАТЕЛЬНАЯ ФУНКЦИЯ: БЕЗОПАСНЫЙ RETURN_TO
# ============================================================================

def _safe_return_to(value, fallback):
    """
    Проверяет значение return_to из запроса и возвращает безопасный URL.

    Зачем: пользователь может передать в return_to произвольную строку
    (например, https://evil.com или javascript:alert(1)). Если бы мы
    подставляли это в window.location.href, получили бы open redirect
    или XSS.

    Правило: разрешаем ТОЛЬКО внутренние пути приложения orders
    (начинающиеся с '/orders/'). Всё остальное — отбрасываем
    и используем fallback. Fallback — всегда '/orders/'.

    Аргументы:
        value    — что пришло в JSON (может быть None, '', число, dict).
        fallback — что вернуть, если value небезопасен.

    Возвращает: безопасную строку URL.
    """
    # Не строка или пусто → fallback.
    if not value or not isinstance(value, str):
        return fallback
    # Не начинается с /orders/ → fallback.
    if not value.startswith('/orders/'):
        return fallback
    # Строка содержит перенос строки или null-байт → подозрительно, fallback.
    # Это на случай попыток «отравления» заголовков.
    if '\n' in value or '\r' in value or '\0' in value:
        return fallback
    return value


# ============================================================================
# API 15: РАЗМОРОЗИТЬ ИЗДЕЛИЕ В ПРОСЧЁТ (для кнопки «Редактировать»)
# ============================================================================

@login_required
@require_POST
def api_unfreeze_product(request):
    """
    Создаёт новый просчёт из изделия для редактирования.

    Используется кнопкой «Редактировать» на карточке изделия (как в
    списке /orders/, так и в карточке заказа /orders/<id>/).

    Ожидаемый JSON в теле:
        {
            "product_id": 11,
            "return_to": "/orders/45/"      // необязательно
        }

    Возвращает JSON:
        {
            "success": true,
            "proschet_id": 88,
            "proschet_number": "PR-88",
            "return_to": "/orders/45/"       // уже провалидированный
        }

    Что делает сервер:
        1. Находит изделие (только is_deleted=False).
        2. Размораживает его в новый динамический просчёт через
           create_proschet_from_product(product, source_order=product.order).
        3. Проставляет source_order — чтобы на /proschety/ баннер знал,
           к какому заказу возвращаться.
        4. Возвращает ID просчёта и нормализованный return_to — фронт
           сам сформирует URL /proschety/?proschet_id=X&edit_product_id=Y&return_to=Z.

    ВАЖНО: старое изделие НЕ удаляем и НЕ помечаем is_deleted.
    Оно продолжает существовать до тех пор, пока пользователь не нажмёт
    «Сохранить» (api_replace_product_in_order) или «Отмена» (api_cancel_edit).
    Если пользователь просто закроет вкладку — временный просчёт останется
    в БД с is_deleted=False, но в UI не помешает (он не привязан ни к одному
    активному изделию). Это осознанное решение — см. согласование.
    """

    # --- Разбираем JSON ---
    try:
        data = _parse_json(request)
    except ValueError as e:
        return JsonResponse({'success': False, 'error': str(e)}, status=400)

    # --- Проверяем входные данные ---
    product_id = data.get('product_id')
    return_to = data.get('return_to')

    if not product_id:
        return JsonResponse(
            {'success': False, 'error': 'Не указан ID изделия'},
            status=400
        )

    # --- Находим изделие ---
    product = get_object_or_404(Product, pk=product_id, is_deleted=False)

    # --- Нормализуем return_to ---
    # Fallback — на страницу списка заказов с автораскрытием карточки этого заказа.
    fallback_return_to = f"/orders/?expanded_order={product.order.id}"
    safe_return_to = _safe_return_to(return_to, fallback_return_to)

    # --- Размораживаем в просчёт ---
    # source_order=product.order — чтобы баннер на /proschety/ знал,
    # из какого заказа пришли.
    try:
        proschet = create_proschet_from_product(
            product,
            source_order=product.order,
        )
    except ValueError as e:
        return JsonResponse({'success': False, 'error': str(e)}, status=400)
    except Exception as e:
        import traceback
        traceback.print_exc()
        return JsonResponse(
            {'success': False, 'error': f'Внутренняя ошибка: {e}'},
            status=500
        )

    # --- Ответ ---
    return JsonResponse({
        'success': True,
        'proschet_id': proschet.id,
        'proschet_number': proschet.number,
        'return_to': safe_return_to,
    })


# ============================================================================
# API 16: КЛОНИРОВАТЬ ИЗДЕЛИЕ В ЗАКАЗ
# ============================================================================

@login_required
@require_POST
@transaction.atomic
def api_clone_product(request):
    """
    Создаёт точную копию изделия и добавляет её в указанный заказ.

    Используется контекстным меню на карточке изделия (правый клик /
    долгий тап).

    Ожидаемый JSON в теле:
        {
            "product_id": 11,
            "target_order_id": 7      // необязательно; если пусто — в тот же заказ
        }

    Возвращает JSON:
        {
            "success": true,
            "order_id": 7,
            "order_number": "ORD-3",
            "new_product_id": 25
        }

    Что делает сервер:
        1. Находит изделие-источник (is_deleted=False).
        2. Определяет целевой заказ:
           • если target_order_id указан — берёт его (только is_deleted=False);
           • иначе — тот же заказ, что у исходного изделия.
        3. Размораживает исходное изделие во временный просчёт
           (create_proschet_from_product), с source_order=целевой заказ.
        4. Замораживает просчёт обратно в новый Product целевого заказа
           (add_product_to_order). Внутри add_product_to_order
           автоматически проставится position = max+1 — то есть клон
           ВСЕГДА идёт в конец списка (это требование заказчика:
           «если копируем — в конец»).
        5. Soft-delete временного просчёта (is_deleted=True) — чтобы
           он не появлялся в списке /proschety/.
        6. Отправляет WebSocket-событие updated — другие вкладки
           обновят карточку заказа.

    ВАЖНО: view обёрнут в @transaction.atomic. Если любой шаг упадёт,
    откатятся ВСЕ изменения: не останется ни временного просчёта,
    ни «полуизделия».
    """

    # --- Разбираем JSON ---
    try:
        data = _parse_json(request)
    except ValueError as e:
        return JsonResponse({'success': False, 'error': str(e)}, status=400)

    # --- Проверяем входные данные ---
    product_id = data.get('product_id')
    target_order_id = data.get('target_order_id')

    if not product_id:
        return JsonResponse(
            {'success': False, 'error': 'Не указан ID изделия'},
            status=400
        )

    # --- Находим изделие-источник ---
    product = get_object_or_404(Product, pk=product_id, is_deleted=False)

    # --- Определяем целевой заказ ---
    if target_order_id:
        # Указан явно — ищем его.
        order = get_object_or_404(
            Order, pk=target_order_id, is_deleted=False
        )
    else:
        # Не указан — кладём в тот же заказ.
        order = product.order

    # --- Размораживаем во временный просчёт ---
    # source_order=order — чтобы временный просчёт «помнил»,
    # в какой заказ его клонируют (для трассировки через админку).
    try:
        proschet = create_proschet_from_product(
            product,
            source_order=order,
        )
    except Exception as e:
        import traceback
        traceback.print_exc()
        return JsonResponse(
            {'success': False, 'error': f'Ошибка разморозки: {e}'},
            status=500
        )

    # --- Замораживаем обратно в новый Product ---
    try:
        new_product = add_product_to_order(proschet=proschet, order=order)
    except Exception as e:
        import traceback
        traceback.print_exc()
        return JsonResponse(
            {'success': False, 'error': f'Ошибка заморозки: {e}'},
            status=500
        )

    # --- Soft-delete временного просчёта ---
    # Он выполнил свою роль «переходника» между двумя снимками.
    # В UI его не будет (фильтр is_deleted=False везде).
    proschet.is_deleted = True
    proschet.save(update_fields=['is_deleted'])

    # --- WebSocket-событие для реактивности ---
    _send_order_event('updated', order, request)

    # --- Сравниваем цены оригинала и клона ---
    # old_price = total_price изделия, С КОТОРОГО копируем (product).
    # new_price = total_price нового Product (уже с учётом скидки
    #             целевого клиента и пересчёта по актуальным справочникам).
    #
    # price_changed = true, если цены различаются. Фронт по этому флагу
    # покажет пользователю развёрнутое уведомление
    # «Скопировано в ORD-X. Цена изменилась: было Y, стало Z».
    # Это нужно, чтобы не было сюрпризов:
    #   • при копировании к клиенту с другой скидкой;
    #   • при подорожании справочников (бумага, принтер, работы).
    old_price = product.total_price
    new_price = new_product.total_price
    price_changed = (old_price != new_price)

    # --- Ответ ---
    return JsonResponse({
        'success': True,
        'order_id': order.id,
        'order_number': order.number,
        'new_product_id': new_product.id,
        'old_price': str(old_price),
        'new_price': str(new_price),
        'price_changed': price_changed,
    })


# ============================================================================
# API 17: ЗАМЕНИТЬ ИЗДЕЛИЕ В ЗАКАЗЕ (после редактирования)
# ============================================================================

@login_required
@require_POST
@transaction.atomic
def api_replace_product_in_order(request):
    """
    Заменяет старое изделие новым (замороженным из отредактированного просчёта).

    Используется кнопкой «Сохранить как изделие» в баннере на /proschety/
    в режиме редактирования.

    Ожидаемый JSON в теле:
        {
            "proschet_id": 88,        // отредактированный просчёт
            "old_product_id": 11      // старое изделие, которое заменяем
        }

    Возвращает JSON:
        {
            "success": true,
            "order_id": 7,
            "order_number": "ORD-3",
            "old_product_id": 11,
            "new_product_id": 25,
            "old_price": "1250.00",
            "new_price": "1330.50",
            "price_changed": true
        }

    Что делает сервер:
        1. Находит просчёт и старое изделие (оба — is_deleted=False).
        2. Проверяет, что просчёт и изделие принадлежат одному заказу
           (через proschet.source_order). Защита от подмены.
        3. Запоминает старую цену и старый position.
        4. Создаёт новое изделие из просчёта (add_product_to_order).
        5. Перезаписывает у нового изделия position на старое значение
           — чтобы отредактированное изделие осталось на своём месте,
           а не уехало в конец.
        6. Помечает старое изделие is_deleted=True.
        7. Помечает просчёт is_deleted=True — чтобы не засорять UI.
        8. Отправляет WebSocket-событие updated.
        9. Возвращает old_price / new_price / price_changed, чтобы
           фронт мог показать уведомление «Цена изменилась с X на Y».

    ВАЖНО: view обёрнут в @transaction.atomic. Если любой шаг упадёт —
    откатятся ВСЕ изменения: старое изделие останется is_deleted=False,
    просчёт останется, новое изделие не создастся. Пользователь
    сможет повторить попытку без потери данных.
    """

    # --- Разбираем JSON ---
    try:
        data = _parse_json(request)
    except ValueError as e:
        return JsonResponse({'success': False, 'error': str(e)}, status=400)

    # --- Проверяем входные данные ---
    proschet_id = data.get('proschet_id')
    old_product_id = data.get('old_product_id')

    if not proschet_id:
        return JsonResponse(
            {'success': False, 'error': 'Не указан ID просчёта'},
            status=400
        )
    if not old_product_id:
        return JsonResponse(
            {'success': False, 'error': 'Не указан ID старого изделия'},
            status=400
        )

    # --- Находим просчёт и изделие ---
    proschet = get_object_or_404(Proschet, pk=proschet_id, is_deleted=False)
    old_product = get_object_or_404(
        Product, pk=old_product_id, is_deleted=False
    )

    # --- Защита: просчёт должен быть создан ИЗ ЭТОГО ЖЕ заказа ---
    # Если proschet.source_order не совпадает с old_product.order.id —
    # это либо баг, либо попытка подмены чужого изделия. Отклоняем.
    if not proschet.source_order or proschet.source_order_id != old_product.order_id:
        return JsonResponse(
            {'success': False, 'error': 'Просчёт не соответствует заказу изделия'},
            status=400
        )

    # --- Запоминаем значения, которые надо сохранить/вернуть ---
    old_price = old_product.total_price
    old_position = old_product.position
    order = old_product.order

    # --- Создаём новое изделие из просчёта ---
    try:
        new_product = add_product_to_order(proschet=proschet, order=order)
    except Exception as e:
        import traceback
        traceback.print_exc()
        return JsonResponse(
            {'success': False, 'error': f'Ошибка создания изделия: {e}'},
            status=500
        )

    # --- Возвращаем новому изделию позицию старого ---
    # add_product_to_order поставил position = max+1 (конец списка).
    # Нам нужно, чтобы отредактированное изделие осталось на месте
    # старого. Перезаписываем явно.
    # save(update_fields=['position']) — обновит ТОЛЬКО это поле,
    # не трогая updated_at и остальные поля.
    new_product.position = old_position
    new_product.save(update_fields=['position'])

    # --- Переносим строку сайта на новое изделие ---
    # Иначе заказ на сайте потерял бы прежний line_uid и вместе с ним
    # привязку макетов, а состав визуально «прыгнул» бы в конец.
    from web_orders.site_sync import transfer_site_line

    transfer_site_line(old_product, new_product)

    # --- Мягко удаляем старое изделие ---
    old_product.is_deleted = True
    old_product.save(update_fields=['is_deleted'])

    # --- Мягко удаляем просчёт ---
    # Он выполнил свою роль. В UI не покажется (фильтр is_deleted=False).
    proschet.is_deleted = True
    proschet.save(update_fields=['is_deleted'])

    # --- WebSocket-событие для реактивности ---
    _send_order_event('updated', order, request)

    # --- Сравниваем цены ---
    # Decimal-сравнение: если цены равны — флаг false, фронт не будет
    # показывать уведомление «Цена изменилась».
    price_changed = (old_price != new_product.total_price)

    # --- Ответ ---
    return JsonResponse({
        'success': True,
        'order_id': order.id,
        'order_number': order.number,
        'old_product_id': old_product.id,
        'new_product_id': new_product.id,
        'old_price': str(old_price),
        'new_price': str(new_product.total_price),
        'price_changed': price_changed,
    })


# ============================================================================
# API 18: ОТМЕНИТЬ РЕДАКТИРОВАНИЕ (пользователь передумал)
# ============================================================================

@login_required
@require_POST
def api_cancel_edit(request):
    """
    Отменяет редактирование: мягко удаляет временный просчёт.

    Используется кнопкой «Отмена» в баннере на /proschety/.

    Ожидаемый JSON в теле:
        {
            "proschet_id": 88
        }

    Возвращает JSON:
        {
            "success": true,
            "return_to": "/orders/?expanded_order=7"   // куда вернуться
        }

    Что делает сервер:
        1. Находит просчёт (is_deleted=False).
        2. Мягко удаляет его (is_deleted=True).
        3. Возвращает fallback-URL для возврата на страницу списка
           заказов с автораскрытием нужной карточки.

    ВАЖНО: старое изделие (Product) НЕ трогаем — оно как было
    is_deleted=False, так и остаётся. Отмена редактирования не меняет
    ничего в заказе, только «убирает» временный просчёт.
    """

    # --- Разбираем JSON ---
    try:
        data = _parse_json(request)
    except ValueError as e:
        return JsonResponse({'success': False, 'error': str(e)}, status=400)

    # --- Проверяем входные данные ---
    proschet_id = data.get('proschet_id')
    if not proschet_id:
        return JsonResponse(
            {'success': False, 'error': 'Не указан ID просчёта'},
            status=400
        )

    # --- Находим просчёт ---
    proschet = get_object_or_404(Proschet, pk=proschet_id, is_deleted=False)

    # --- Запоминаем заказ-источник для fallback ---
    # Если source_order был проставлен (api_unfreeze_product ставит его),
    # возвращаемся на карточку этого заказа. Если нет — на общий список.
    if proschet.source_order_id:
        return_to = f"/orders/?expanded_order={proschet.source_order_id}"
    else:
        return_to = "/orders/"

    # --- Мягко удаляем просчёт ---
    proschet.is_deleted = True
    proschet.save(update_fields=['is_deleted'])

    # --- Ответ ---
    return JsonResponse({
        'success': True,
        'return_to': return_to,
    })


# ============================================================================
# API 19: ЗАКАЗЫ С ДОСТАВКОЙ НА СЕГОДНЯ (для плашки в левом верхнем углу)
# ============================================================================

@login_required
@require_GET
@login_required
@require_GET
def api_orders_delivery_today(request):
    """
    Возвращает список заказов на сегодня (включая просроченные) 
    и на ближайший рабочий день.
    """
    import datetime

    today = timezone.localtime(timezone.now()).date()
    today_str = today.strftime('%d.%m')  # Строка "30.10" для сравнения в JS

    # ===== РАСЧЁТ СЛЕДУЮЩЕГО РАБОЧЕГО ДНЯ =====
    next_day = today + datetime.timedelta(days=1)
    # 5 = суббота, 6 = воскресенье. Пропускаем их.
    while next_day.weekday() >= 5:
        next_day += datetime.timedelta(days=1)

    # Базовый запрос (в работе/готовы, с доставкой, не доставлены)
    base_qs = (
        Order.objects
        .filter(
            is_deleted=False,
            status__in=['in_progress', 'ready'],
            is_delivery=True,
        )
        .exclude(delivery_status='delivered')
        .select_related('client')
    )

    # Заказы на сегодня И ПРОСРОЧЕННЫЕ (включая ошибочно указанные дни)
    # Сортируем по дате: самые старые (просроченные) будут выше.
    today_orders = base_qs.filter(delivery_date__lte=today).order_by('delivery_date', 'ready_datetime')
    
    # Заказы на будущее
    upcoming_orders = base_qs.filter(delivery_date__gt=today).order_by('delivery_date', 'ready_datetime')

    # Функция для сериализации
    def serialize_order(o):
        return {
            'id': o.id,
            'number': o.number,
            'client_name': o.client.name if o.client else '',
            'delivery_date': o.delivery_date.strftime('%d.%m') if o.delivery_date else '',
            'is_courier_ordered': o.is_courier_ordered,
        }

    return JsonResponse({
        'success': True,
        'today_orders': [serialize_order(o) for o in today_orders],
        'upcoming_orders': [serialize_order(o) for o in upcoming_orders],
        'next_working_date': next_day.strftime('%d.%m'),
        'today_str': today_str, # <--- Передаем сегодняшнюю дату в JS
    })


from django.http import FileResponse
from .backup_utils import create_backup_zip
from .dictionaries_backup_utils import (
    create_dictionaries_backup_zip,
    restore_dictionaries_from_zip,
)

@login_required
@require_GET
def download_backup(request):
    """
    Генерирует ZIP-архив со всей базой и отдает на скачивание.
    """
    try:
        # Импортируем datetime для формирования имени файла
        from datetime import datetime
        
        zip_buffer = create_backup_zip()
        
        # Формируем красивое имя: beauty_print_backup_2026-11-02_15-30.zip
        date_str = datetime.now().strftime('%Y-%m-%d_%H-%M')
        filename = f'beauty_print_backup_{date_str}.zip'
        
        response = FileResponse(
            zip_buffer, 
            as_attachment=True, 
            filename=filename,
            content_type='application/zip'
        )
        return response
    except Exception as e:
        import traceback
        traceback.print_exc()
        return JsonResponse({'success': False, 'error': f'Ошибка создания бэкапа: {e}'}, status=500)

from .backup_utils import create_backup_zip, restore_from_zip
from .full_backup import backup_dir, create_full_backup_zip
from .full_restore import (
    is_maintenance,
    spawn_restore,
    status_for_ui,
    validate_archive,
    write_status,
)


@login_required
@require_GET
def download_full_backup(request):
    """
    Полная копия системы: дамп базы (pg_dump) + файлы media + манифест.

    Параметр ?files=0 — без файлов, только база и манифест.
    """
    include_media = request.GET.get('files', '1') != '0'
    try:
        zip_path, _manifest = create_full_backup_zip(include_media=include_media)
    except Exception as e:
        import traceback
        traceback.print_exc()
        return JsonResponse(
            {'success': False, 'error': f'Ошибка создания полной копии: {e}'},
            status=500,
        )

    # Отдаём файл потоком; временный ZIP удалится при следующей уборке
    # (cleanup_old_files) — сразу после отправки удалять нельзя.
    return FileResponse(
        open(zip_path, 'rb'),
        as_attachment=True,
        filename=zip_path.name,
        content_type='application/zip',
    )


@login_required
@require_POST
def api_start_full_restore(request):
    """
    Принимает архив полной копии, проверяет его и запускает восстановление
    отдельным процессом (systemd-run). Сам запрос базу не меняет.
    """
    import shutil
    import uuid
    from datetime import datetime

    if is_maintenance():
        return JsonResponse(
            {'success': False, 'error': 'Восстановление уже идёт'},
            status=409,
        )

    upload = request.FILES.get('backup_file')
    if not upload:
        return JsonResponse({'success': False, 'error': 'Файл не передан'}, status=400)

    include_media = request.POST.get('files', '1') != '0'

    stamp = datetime.now().strftime('%Y-%m-%d_%H-%M-%S')
    work_dir = backup_dir() / ('restore_' + stamp)
    work_dir.mkdir(parents=True, exist_ok=True)
    zip_path = work_dir / 'upload.zip'

    with open(zip_path, 'wb') as dst:
        for chunk in upload.chunks():
            dst.write(chunk)

    try:
        validate_archive(zip_path)
    except ValueError as exc:
        shutil.rmtree(work_dir, ignore_errors=True)
        return JsonResponse(
            {'success': False, 'error': 'Архив не принят: %s' % exc},
            status=400,
        )

    job = uuid.uuid4().hex
    write_status(
        state='starting',
        job=job,
        started_at=datetime.now().isoformat(timespec='seconds'),
        finished_at=None,
        step='Запуск',
        include_media=include_media,
        error=None,
        report=None,
    )

    try:
        spawn_restore(zip_path, include_media, job)
    except Exception as exc:
        import traceback
        traceback.print_exc()
        write_status(
            state='failed',
            finished_at=datetime.now().isoformat(timespec='seconds'),
            error='Не удалось запустить восстановление: %s' % exc,
        )
        return JsonResponse(
            {'success': False, 'error': 'Не удалось запустить восстановление: %s' % exc},
            status=500,
        )

    return JsonResponse({'success': True, 'job': job})


@require_GET
def api_full_restore_status(request):
    """
    Статус восстановления. Доступен без входа (во время восстановления база
    заменяется, сессии недоступны), но защищён одноразовым job-токеном.
    """
    job = request.GET.get('job', '')
    data = status_for_ui()
    if not data or not job or data.get('job') != job:
        return JsonResponse({'success': False, 'error': 'Задание не найдено'}, status=404)
    return JsonResponse({'success': True, 'status': data})

@login_required
@require_POST
def api_restore_backup(request):
    """
    Принимает ZIP-файл и режим восстановления (merge/replace).
    """
    if 'backup_file' not in request.FILES:
        return JsonResponse({'success': False, 'error': 'Файл не передан'}, status=400)
    
    mode = request.POST.get('mode', 'merge')
    zip_file = request.FILES['backup_file']

    try:
        restore_from_zip(zip_file, mode)
        return JsonResponse({'success': True})
    except Exception as e:
        import traceback
        traceback.print_exc()
        return JsonResponse({'success': False, 'error': str(e)}, status=500)


# ============================================================================
# API: БЭКАП И ВОССТАНОВЛЕНИЕ СПРАВОЧНИКОВ
# ============================================================================

@login_required
@require_GET
def download_dictionaries_backup(request):
    """
    Генерирует ZIP-архив со всеми справочниками и отдаёт на скачивание.
    """
    try:
        from datetime import datetime
        zip_buffer = create_dictionaries_backup_zip()
        date_str = datetime.now().strftime('%Y-%m-%d_%H-%M')
        filename = f'beauty_print_dictionaries_{date_str}.zip'
        return FileResponse(
            zip_buffer,
            as_attachment=True,
            filename=filename,
            content_type='application/zip',
        )
    except Exception as e:
        import traceback
        traceback.print_exc()
        return JsonResponse(
            {'success': False, 'error': f'Ошибка создания бэкапа справочников: {e}'},
            status=500,
        )


@login_required
@require_POST
def api_restore_dictionaries_backup(request):
    """
    Принимает ZIP-файл справочников. Режим — ТОЛЬКО merge.
    Полная замена справочников отдельно невозможна (FK-зависимости данных):
    для неё используйте api_restore_full_replace (пара «данные+справочники»).
    """
    if 'backup_file' not in request.FILES:
        return JsonResponse({'success': False, 'error': 'Файл не передан'}, status=400)

    mode = request.POST.get('mode', 'merge')
    if mode != 'merge':
        return JsonResponse(
            {'success': False, 'error': 'Режим «replace» для справочников отдельно запрещён. Используйте «Полную замену пары».'},
            status=400,
        )

    zip_file = request.FILES['backup_file']
    try:
        restore_dictionaries_from_zip(zip_file, mode='merge')
        return JsonResponse({'success': True})
    except ValueError as e:
        return JsonResponse({'success': False, 'error': str(e)}, status=400)
    except Exception as e:
        import traceback
        traceback.print_exc()
        return JsonResponse({'success': False, 'error': str(e)}, status=500)


@login_required
@require_POST
def api_restore_full_replace(request):
    """
    Полная замена пары «данные+справочники».

    Принимает два файла (form-data):
        data_file         — ZIP с данными (создан download_backup)
        dictionaries_file — ZIP со справочниками (создан download_dictionaries_backup)

    Порядок операций (в одной транзакции):
        1. Защита от самоблокировки: request.user.id должен присутствовать
           в списке пользователей из dictionaries_file. Иначе 400.
        2. TRUNCATE orders_order + calculator_proschet CASCADE (данные).
        3. TRUNCATE всех справочных таблиц CASCADE.
        4. restore_dictionaries_from_zip(dict_file, mode='merge') — восстанавливает
           справочники (включая пользователей) один-к-одному.
        5. restore_from_zip(data_file, mode='merge') — восстанавливает данные.
        6. MPTT-rebuild выполняется внутри restore_dictionaries_from_zip.

    Почему mode='merge' на шагах 4–5, а не 'replace':
        Таблицы УЖЕ очищены в шагах 2–3. update_or_create создаст все записи
        заново с историческими id из файла. Дополнительный TRUNCATE не нужен.

    Поддерживается только на PostgreSQL (SQLite — нет TRUNCATE ... CASCADE).
    """
    if 'data_file' not in request.FILES:
        return JsonResponse({'success': False, 'error': 'Не передан файл данных'}, status=400)
    if 'dictionaries_file' not in request.FILES:
        return JsonResponse({'success': False, 'error': 'Не передан файл справочников'}, status=400)

    data_file = request.FILES['data_file']
    dict_file = request.FILES['dictionaries_file']

    # --- 1. Защита от самоблокировки ---
    import zipfile as _zipfile
    try:
        with _zipfile.ZipFile(dict_file) as z:
            json_files = [n for n in z.namelist() if n.endswith('.json')]
            if not json_files:
                return JsonResponse(
                    {'success': False, 'error': 'В архиве справочников нет JSON'},
                    status=400,
                )
            dict_json = json.loads(z.read(json_files[0]).decode('utf-8'))
    except Exception as e:
        return JsonResponse(
            {'success': False, 'error': f'Ошибка чтения архива справочников: {e}'},
            status=400,
        )

    dict_users = dict_json.get('dictionaries', {}).get('users', [])
    backup_user_ids = {u.get('id') for u in dict_users if u.get('id') is not None}
    current_user_id = request.user.id

    if current_user_id not in backup_user_ids:
        return JsonResponse({
            'success': False,
            'error': (
                f'В бэкапе справочников нет пользователя, под которым вы вошли '
                f'(id={current_user_id}). Полная замена отменена — иначе вы '
                f'не сможете войти в систему после восстановления. '
                f'Загрузите другой бэкап или войдите под пользователем из бэкапа.'
            )
        }, status=400)

    # Возвращаем указатель файла в начало (мы прочитали его для проверки).
    dict_file.seek(0)

    # --- 2–5. Очистка и восстановление в одной транзакции ---
    from django.db import connection, transaction

    if connection.vendor != 'postgresql':
        return JsonResponse(
            {'success': False, 'error': 'Полная замена пары поддерживается только на PostgreSQL'},
            status=400,
        )

    try:
        with transaction.atomic():
            with connection.cursor() as cursor:
                # 2. Данные
                cursor.execute(
                    "TRUNCATE TABLE orders_order, calculator_proschet CASCADE;"
                )
                # 3. Справочники
                cursor.execute("""
                    TRUNCATE TABLE
                        auth_user, auth_group,
                        sheet_formats_sheetformat,
                        devices_printer, devices_laminator,
                        sklad_category, sklad_material,
                        tovary_category, tovary_tovar,
                        spravochnik_dopolnitelnyh_rabot_work,
                        spravochnik_dopolnitelnyh_rabot_workprice,
                        spravochnik_dopolnitelnyh_rabot_workcirculationprice,
                        print_price_printprice, print_price_laminatorprice,
                        vichisliniya_listov_multipage_bindings,
                        shablony_proschetov_templatecategory,
                        shablony_proschetov_proschettemplate,
                        shablony_proschetov_templateprintcomponent,
                        shablony_proschetov_templateadditionalwork,
                        shablony_proschetov_templatelaminate,
                        shablony_proschetov_templatevichisliniya,
                        shablony_proschetov_templatemultipage,
                        web_calculators_webcalculator
                    CASCADE;
                """)

            # 4. Справочники (mode='merge': таблицы уже пусты, update_or_create
            #    создаст всё с историческими id).
            restore_dictionaries_from_zip(dict_file, mode='merge')

            # 5. Данные (mode='merge': таблицы уже пусты).
            restore_from_zip(data_file, mode='merge')
    except Exception as e:
        import traceback
        traceback.print_exc()
        return JsonResponse({'success': False, 'error': str(e)}, status=500)

    return JsonResponse({'success': True})



# ============================================================================
# API 20: СПИСОК ТОВАРОВ ИЗ СПРАВОЧНИКА (для выпадающего списка)
# ============================================================================

@login_required
@require_GET
def api_tovary_list(request):
    """
    Возвращает список товаров из справочника (tovary.Tovar) для <select>
    в аккордеоне «Добавить товар» на странице /orders/.
    """
    from tovary.models import Tovar

    # Сортируем по дереву категорий (tree_id, lft), затем по имени товара.
    # Это сгруппирует товары одной категории вместе.
    tovary = Tovar.objects.filter(is_deleted=False).select_related('category').order_by(
        'category__tree_id', 'category__lft', 'name'
    )

    data = []
    for t in tovary:
        data.append({
            'id': t.id,
            'name': t.name,
            'category_id': t.category.id if t.category else None,
            'category_name': t.category.name if t.category else 'Без категории',
            'article': t.article,
            'price': str(t.price),
            'unit': t.unit,
        })

    return JsonResponse({'success': True, 'tovary': data})


# ============================================================================
# API 21: ДОБАВИТЬ ТОВАР В ЗАКАЗ
# ============================================================================

@login_required
@require_POST
def api_add_tovar_to_order(request):
    """
    Добавляет товар из справочника в заказ.

    Ожидаемый JSON:
        {
            "order_id": 7,
            "tovar_id": 3,
            "quantity": 2,
            "price": "500.00"    // необязательно — если не передано,
                                 // берётся из tovar.price
        }

    Возвращает:
        {success: true, tovar: {...}}
    """
    try:
        data = _parse_json(request)
    except ValueError as e:
        return JsonResponse({'success': False, 'error': str(e)}, status=400)

    order_id = data.get('order_id')
    tovar_id = data.get('tovar_id')
    quantity = data.get('quantity') or 1
    price_raw = data.get('price')

    if not order_id or not tovar_id:
        return JsonResponse({'success': False, 'error': 'Не указан заказ или товар'}, status=400)

    order = get_object_or_404(Order, pk=order_id, is_deleted=False)

    from tovary.models import Tovar
    tovar = get_object_or_404(Tovar, pk=tovar_id, is_deleted=False)

    # Базовая цена: из запроса (если есть) или из справочника.
    if price_raw is not None and str(price_raw).strip() != '':
        try:
            price = Decimal(str(price_raw))
        except (ValueError, ArithmeticError):
            return JsonResponse({'success': False, 'error': 'Некорректная цена'}, status=400)
    else:
        price = tovar.price

    # Скидка: если у клиента есть — фиксируем её как клиентскую.
    if order.client and order.client.discount:
        discount = order.client.discount
        discount_source = OrderTovar.DISCOUNT_SOURCE_CLIENT
    else:
        discount = Decimal('0.00')
        discount_source = OrderTovar.DISCOUNT_SOURCE_CLIENT

    # Позиция — в конец списка.
    from django.db.models import Max
    max_pos = (
        order.tovary.filter(is_deleted=False)
        .aggregate(Max('position'))['position__max']
    ) or 0

    # Создаём.
    try:
        qty = int(quantity)
        if qty < 1:
            qty = 1
    except (ValueError, TypeError):
        qty = 1

    order_tovar = OrderTovar.objects.create(
        order=order,
        tovar=tovar,
        name=tovar.name,
        article=tovar.article,
        quantity=qty,
        price=price,
        discount=discount,
        discount_source=discount_source,
        position=max_pos + 1,
    )

    # Добавили товар «Доставка» — включаем доставку у заказа:
    # статус «в ожидании», дата — следующий рабочий день после готовности,
    # окно — из настроек сроков.
    if (tovar.name or '').strip().lower() == 'доставка':
        from sroki.models import TermSettings
        from sroki.services import next_working_day

        settings_obj = TermSettings.load()

        order.is_delivery = True
        order.delivery_status = 'pending'
        order.delivery_window_from = settings_obj.delivery_from
        order.delivery_window_to = settings_obj.delivery_to

        if order.ready_datetime:
            order.delivery_date = next_working_day(order.ready_datetime.date())

        order.save(update_fields=[
            'is_delivery',
            'delivery_status',
            'delivery_date',
            'delivery_window_from',
            'delivery_window_to',
            'updated_at',
        ])

        web_order = getattr(order, 'web_order', None)

        if web_order is not None:
            web_order.delivery_name = 'Доставка'
            web_order.delivery_cost = order_tovar.price
            web_order.delivery_date = order.delivery_date
            web_order.delivery_window_from = order.delivery_window_from
            web_order.delivery_window_to = order.delivery_window_to
            web_order.delivery_confirmed = True

            web_order.save(update_fields=[
                'delivery_name',
                'delivery_cost',
                'delivery_date',
                'delivery_window_from',
                'delivery_window_to',
                'delivery_confirmed',
            ])


            # Сообщаем сайту: в ЛК должна появиться доставка и срок доставки.
            try:
                from web_orders.services import notify_site_delivery

                notify_site_delivery(
                    web_order,
                    web_order.delivery_cost,
                    approved=True,
                )
            except Exception:
                pass

    _send_order_event('updated', order, request)

    return JsonResponse({
        'success': True,
        'tovar': {
            'id': order_tovar.id,
            'name': order_tovar.name,
            'quantity': order_tovar.quantity,
            'price': str(order_tovar.price),
            'discount': str(order_tovar.discount),
            'discount_source': order_tovar.discount_source,
            'formatted_total_price': order_tovar.formatted_total_price,
        }
    })


# ============================================================================
# API 22: ОБНОВИТЬ ТОВАР В ЗАКАЗЕ (кол-во / цена / скидка)
# ============================================================================

@login_required
@require_POST
def api_update_order_tovar(request, tovar_id):
    """
    Обновляет одно поле товара в заказе.

    Ожидаемый JSON:
        {
            "field_name": "quantity" | "price" | "discount",
            "field_value": "..."
        }

    Для скидки:
        - если field_value = "" или null — вернуть клиентскую скидку.
        - иначе — discount_source = 'manual'.
    """
    order_tovar = get_object_or_404(OrderTovar, pk=tovar_id, is_deleted=False)
    order = order_tovar.order

    try:
        data = _parse_json(request)
    except ValueError as e:
        return JsonResponse({'success': False, 'error': str(e)}, status=400)

    field_name = (data.get('field_name') or '').strip()
    field_value = data.get('field_value')

    if field_name == 'quantity':
        try:
            qty = int(field_value)
            if qty < 1:
                qty = 1
        except (ValueError, TypeError):
            return JsonResponse({'success': False, 'error': 'Некорректное количество'}, status=400)
        order_tovar.quantity = qty

    elif field_name == 'price':
        try:
            price = Decimal(str(field_value))
        except (ValueError, ArithmeticError):
            return JsonResponse({'success': False, 'error': 'Некорректная цена'}, status=400)
        if price < 0:
            return JsonResponse({'success': False, 'error': 'Цена не может быть отрицательной'}, status=400)
        order_tovar.price = price

    elif field_name == 'discount':
        # Пустое значение → клиентская скидка.
        if field_value is None or str(field_value).strip() == '':
            if order.client and order.client.discount:
                order_tovar.discount = order.client.discount
            else:
                order_tovar.discount = Decimal('0.00')
            order_tovar.discount_source = OrderTovar.DISCOUNT_SOURCE_CLIENT
        else:
            try:
                # Округляем до целого числа
                disc = int(float(str(field_value)))
            except (ValueError, ArithmeticError):
                return JsonResponse({'success': False, 'error': 'Некорректная скидка'}, status=400)
            
            # Разрешаем от -100 (наценка 100%) до 100 (бесплатно)
            if disc < -100 or disc > 100:
                return JsonResponse({'success': False, 'error': 'Скидка должна быть от -100 до 100%'}, status=400)
            
            order_tovar.discount = Decimal(str(disc))
            order_tovar.discount_source = OrderTovar.DISCOUNT_SOURCE_MANUAL
    else:
        return JsonResponse({'success': False, 'error': f'Поле "{field_name}" не поддерживается'}, status=400)

    order_tovar.save()
    _send_order_event('updated', order, request)

    # Позиция «Доставка»: сообщаем сайту, иначе в ЛК клиента останется
    # старая цена доставки, хотя в ИС она уже другая.
    if order_tovar.name == 'Доставка':
        order.is_delivery = order_tovar.price > 0
        order.save(update_fields=['is_delivery'])

        # Менеджер поставил цену вручную — она же и подтверждена.
        if order.web_order is not None:
            order.web_order.delivery_confirmed = order_tovar.price > 0
            order.web_order.save(update_fields=['delivery_confirmed'])

        from web_orders.services import notify_site_delivery

        # Цену поставил менеджер — считаем её подтверждённой: в ЛК клиента
        # она сразу показывается без пометки «(предварительно…)».
        notify_site_delivery(
            order.web_order,
            order_tovar.price,
            approved=True,
        )

    return JsonResponse({
        'success': True,
        'tovar': {
            'id': order_tovar.id,
            'quantity': order_tovar.quantity,
            'price': str(order_tovar.price),
            'discount': str(order_tovar.discount),
            'discount_source': order_tovar.discount_source,
            'formatted_total_price': order_tovar.formatted_total_price,
        },
        'order_total': order.formatted_total_price,
    })


# ============================================================================
# API 23: МЯГКОЕ УДАЛЕНИЕ ТОВАРА ИЗ ЗАКАЗА
# ============================================================================

@login_required
@require_POST
def api_delete_order_tovar(request, tovar_id):
    """
    Помечает товар в заказе как удалённый (is_deleted=True).
    """
    order_tovar = get_object_or_404(OrderTovar, pk=tovar_id, is_deleted=False)
    order = order_tovar.order

    order_tovar.is_deleted = True
    order_tovar.save(update_fields=['is_deleted'])

    # Убрали «Доставку» — значит доставки в заказе больше нет.
    # Об этом надо сказать сайту, иначе в ЛК клиента она останется.
    if order_tovar.name == 'Доставка':
        order.is_delivery = False
        order.delivery_date = None
        order.delivery_window_from = None
        order.delivery_window_to = None

        order.save(update_fields=[
            'is_delivery',
            'delivery_date',
            'delivery_window_from',
            'delivery_window_to',
            'updated_at',
        ])

        # Заявка — источник данных для сайта: у неё тоже убираем доставку.
        web_order = getattr(order, 'web_order', None)

        if web_order is not None:
            web_order.delivery_name = 'Самовывоз'
            web_order.delivery_cost = Decimal('0.00')
            web_order.delivery_date = None
            web_order.delivery_window_from = None
            web_order.delivery_window_to = None
            web_order.delivery_confirmed = False

            web_order.save(update_fields=[
                'delivery_name',
                'delivery_cost',
                'delivery_date',
                'delivery_window_from',
                'delivery_window_to',
                'delivery_confirmed',
            ])

        from web_orders.services import notify_site_delivery

        # Доставки больше нет: цена 0 и флаг подтверждения снимаем.
        notify_site_delivery(
            web_order,
            Decimal('0.00'),
            approved=False,
        )

    _send_order_event('updated', order, request)

    return JsonResponse({
        'success': True,
        'tovar_id': order_tovar.id,
        'message': f'Товар «{order_tovar.name}» удалён из заказа',
    })


# ============================================================================
# СРОКИ ЗАКАЗА: ПОДТВЕРЖДЕНИЕ, ПЕРЕСЧЁТ, ОКНО ДОСТАВКИ
# ============================================================================

@login_required(login_url='/login/')
@require_POST
def api_order_terms(request, order_id):
    """
    Действия со сроком заказа.

    POST /orders/api/order/<id>/terms/
    Тело JSON:
        {"action": "confirm"}                  — подтвердить срок;
        {"action": "recompute"}                — пересчитать по правилам;
        {"action": "manual",
         "delivery_from": 12,
         "delivery_to": 15}                    — изменить окно доставки.

    Дата готовности и дата доставки в карточке заказа меняются через
    update_order_field; здесь — подтверждение, пересчёт и окно.
    Все изменения переносятся в связанную заявку с сайта.
    """
    from sroki.integration import apply_terms_to_order, sync_terms_to_web_order
    from sroki.models import TermChangeLog

    order = get_object_or_404(Order, id=order_id)

    try:
        data = json.loads(request.body.decode('utf-8') or '{}')
    except (ValueError, UnicodeDecodeError):
        return JsonResponse({'success': False, 'error': 'Некорректный JSON'}, status=400)

    action = (data.get('action') or '').strip()
    old_ready = order.ready_datetime

    if action == 'confirm':
        order.ready_confirmed = True
        order.ready_confirmed_at = timezone.now()
        order.ready_confirmed_by = request.user
        order.terms_source = 'manager'
        order.terms_updated_at = timezone.now()

        order.save(update_fields=[
            'ready_confirmed',
            'ready_confirmed_at',
            'ready_confirmed_by',
            'terms_source',
            'terms_updated_at',
        ])
        sync_terms_to_web_order(order)

    elif action == 'recompute':
        apply_terms_to_order(
            order,
            moment=timezone.now(),
            source='manager',
            force=True,
        )
        order.refresh_from_db()

    elif action == 'manual':
        changed = []

        for json_field, model_field in (
            ('delivery_from', 'delivery_window_from'),
            ('delivery_to', 'delivery_window_to'),
        ):
            raw_value = data.get(json_field)

            if raw_value in (None, ''):
                continue

            try:
                value = int(raw_value)
            except (TypeError, ValueError):
                return JsonResponse(
                    {'success': False, 'error': 'Некорректное окно доставки'},
                    status=400,
                )

            if not (0 <= value <= 23):
                return JsonResponse(
                    {'success': False, 'error': 'Часы окна доставки — от 0 до 23'},
                    status=400,
                )

            setattr(order, model_field, value)
            changed.append(model_field)

        if changed:
            order.terms_source = 'manager'
            order.terms_updated_at = timezone.now()
            changed.extend(['terms_source', 'terms_updated_at'])
            order.save(update_fields=changed)
            sync_terms_to_web_order(order)

    else:
        return JsonResponse({'success': False, 'error': 'Неизвестное действие'}, status=400)

    old_value = old_ready.strftime('%d.%m.%Y %H:%M') if old_ready else ''
    new_value = (
        order.ready_datetime.strftime('%d.%m.%Y %H:%M')
        if order.ready_datetime else ''
    )

    if old_value != new_value:
        TermChangeLog.objects.create(
            object_type=TermChangeLog.OBJECT_ORDER,
            object_id=order.id,
            field='ready_datetime',
            old_value=old_value,
            new_value=new_value,
            changed_by=request.user if request.user.is_authenticated else None,
            source=action,
        )

    return JsonResponse({
        'success': True,
        'confirmed': order.ready_confirmed,
        'ready_datetime': order.ready_datetime.isoformat() if order.ready_datetime else None,
        'delivery_date': order.delivery_date.isoformat() if order.delivery_date else None,
        'delivery_from': order.delivery_window_from,
        'delivery_to': order.delivery_window_to,
    })


# ============================================================================
# ДОСТАВКА: ВКЛЮЧЕНИЕ И ВЫКЛЮЧЕНИЕ
# ============================================================================

@login_required(login_url='/login/')
@require_POST
def api_toggle_delivery(request, order_id):
    """
    Включает или выключает доставку у заказа.

    POST /orders/api/order/<id>/toggle-delivery/
    Тело JSON: {"action": "on"} или {"action": "off"}

    Включение:
      • в справочнике товаров находится «Доставка» (активная);
      • её цена добавляется последней позицией заказа;
      • is_delivery=True, дата доставки — следующий рабочий день
        после готовности, окно — из настроек сроков.

    Выключение:
      • позиция «Доставка» помечается удалённой;
      • is_delivery=False, дата и окно доставки очищаются.

    Если заказ пришёл с сайта, изменения уходят в заявку и на сайт.
    Оплаченный заказ не блокируем — предупреждение показывает интерфейс.
    """
    from django.db.models import Max

    from sroki.models import TermSettings
    from sroki.services import next_working_day
    from tovary.models import Tovar

    order = get_object_or_404(Order, id=order_id)

    try:
        data = json.loads(request.body.decode('utf-8') or '{}')
    except (ValueError, UnicodeDecodeError):
        return JsonResponse({'success': False, 'error': 'Некорректный JSON'}, status=400)

    action = (data.get('action') or '').strip()

    if action not in ('on', 'off'):
        return JsonResponse({'success': False, 'error': 'Неизвестное действие'}, status=400)

    delivery_tovar = order.tovary.filter(name='Доставка', is_deleted=False).first()

    if action == 'on':
        catalog_item = Tovar.objects.filter(name='Доставка', is_deleted=False).first()

        if catalog_item is None:
            return JsonResponse(
                {'success': False, 'error': 'В справочнике товаров нет активного товара «Доставка»'},
                status=400,
            )

        # Не добавляем вторую позицию, если доставка уже есть.
        if delivery_tovar is None:
            max_position = order.tovary.filter(is_deleted=False).aggregate(
                value=Max('position')
            )['value'] or 0

            delivery_tovar = OrderTovar.objects.create(
                order=order,
                name='Доставка',
                price=catalog_item.price,
                quantity=1,
                position=max_position + 1,
            )

        settings_obj = TermSettings.load()

        order.is_delivery = True
        # Новая доставка всегда ожидает выполнения, а не «доставлено».
        order.delivery_status = 'pending'
        order.delivery_window_from = settings_obj.delivery_from
        order.delivery_window_to = settings_obj.delivery_to

        if order.ready_datetime:
            order.delivery_date = next_working_day(order.ready_datetime.date())

        order.save(update_fields=[
            'is_delivery',
            'delivery_status',
            'delivery_date',
            'delivery_window_from',
            'delivery_window_to',
            'updated_at',
        ])

        delivery_cost = delivery_tovar.price

    else:
        if delivery_tovar is not None:
            delivery_tovar.is_deleted = True
            delivery_tovar.save(update_fields=['is_deleted'])

        order.is_delivery = False
        order.delivery_date = None
        order.delivery_window_from = None
        order.delivery_window_to = None

        order.save(update_fields=[
            'is_delivery',
            'delivery_date',
            'delivery_window_from',
            'delivery_window_to',
            'updated_at',
        ])

        delivery_cost = Decimal('0.00')

    # --- Синхронизация с заявкой и сайтом ---
    web_order = getattr(order, 'web_order', None)

    if web_order is not None:
        web_order.delivery_name = 'Доставка' if action == 'on' else 'Самовывоз'
        web_order.delivery_cost = delivery_cost
        web_order.delivery_date = order.delivery_date
        web_order.delivery_window_from = order.delivery_window_from
        web_order.delivery_window_to = order.delivery_window_to
        web_order.delivery_confirmed = (action == 'on')

        web_order.save(update_fields=[
            'delivery_name',
            'delivery_cost',
            'delivery_date',
            'delivery_window_from',
            'delivery_window_to',
            'delivery_confirmed',
        ])

        try:
            from web_orders.services import notify_site_delivery
            notify_site_delivery(
                web_order,
                delivery_cost,
                approved=(action == 'on'),
            )
        except Exception as error:  # noqa: BLE001 — сайт не должен ломать ИС
            import logging
            logging.getLogger(__name__).warning(
                'Не удалось передать доставку на сайт: %s', error
            )

    _send_order_event('updated', order, request)

    return JsonResponse({
        'success': True,
        'is_delivery': order.is_delivery,
        'delivery_date': order.delivery_date.isoformat() if order.delivery_date else None,
        'delivery_from': order.delivery_window_from,
        'delivery_to': order.delivery_window_to,
        'total_price': order.formatted_total_price,
        'order_total': order.formatted_total_price,
        'delivery_tovar_id': delivery_tovar.id if delivery_tovar else None,
        'delivery_price': str(delivery_tovar.price) if delivery_tovar else '0.00',
        'products_count': order.products_and_tovary_count,
    })