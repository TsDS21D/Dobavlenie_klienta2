"""
integration.py для приложения sroki

Связка сроков с заказами ИС:
  • сумма изделий заказа без доставки;
  • пересчёт срока по оплате;
  • запись в журнал изменений.

Не импортирует модели заказов на уровне модуля, чтобы не было
циклических импортов: работает с переданным объектом заказа.
"""

from decimal import Decimal

from django.utils import timezone

from .models import TermChangeLog
from .services import compute_terms


# Названия позиции доставки, которую нужно исключать из суммы изделий.
DELIVERY_NAMES = ('доставка', 'delivery', 'доставка курьером')


def order_items_amount(order) -> Decimal:
    """
    Сумма изделий заказа без доставки и без удалённых позиций.

    Скидки уже учтены в цене позиции (price), поэтому берём price * quantity.
    """
    total = Decimal('0.00')

    for tovar in order.tovary.filter(is_deleted=False):
        name = (tovar.name or '').strip().lower()

        if name in DELIVERY_NAMES:
            continue

        price = Decimal(str(tovar.price or '0'))
        quantity = Decimal(str(tovar.quantity or '0'))

        total += price * quantity

    return total

def sync_terms_to_web_order(order) -> None:
    """
    Переносит сроки заказа в связанную заявку с сайта.

    Нужно, чтобы клиент в личном кабинете видел тот же срок, что менеджер
    в карточке заказа: заявка — источник данных для сайта.
    """
    web_order = getattr(order, 'web_order', None)

    if web_order is None:
        return

    web_order.ready_datetime = order.ready_datetime
    web_order.ready_days = order.ready_days
    web_order.ready_confirmed = order.ready_confirmed
    web_order.ready_confirmed_at = order.ready_confirmed_at
    web_order.ready_confirmed_by = order.ready_confirmed_by
    old_delivery = web_order.delivery_date
    web_order.delivery_date = order.delivery_date
    # Изменение даты доставки в /orders/ требует заново подтвердить её
    # в карточке заявки на /web-orders/.
    if web_order.delivery_date != old_delivery:
        web_order.delivery_date_confirmed = False
    web_order.delivery_window_from = order.delivery_window_from
    web_order.delivery_window_to = order.delivery_window_to
    web_order.terms_source = order.terms_source
    web_order.terms_updated_at = order.terms_updated_at

    # Доставка определяется заказом, а не старым полем заявки:
    # если позиции «Доставка» нет — на сайте должен быть самовывоз.
    delivery_tovar = order.tovary.filter(
        name='Доставка', is_deleted=False
    ).first()

    if order.is_delivery and delivery_tovar is not None:
        web_order.delivery_name = 'Доставка'
        web_order.delivery_cost = delivery_tovar.price
    else:
        web_order.delivery_name = 'Самовывоз'
        web_order.delivery_cost = Decimal('0.00')

    web_order.save(update_fields=[
        'ready_datetime',
        'ready_days',
        'ready_confirmed',
        'ready_confirmed_at',
        'ready_confirmed_by',
        'delivery_date',
        'delivery_date_confirmed',
        'delivery_window_from',
        'delivery_window_to',
        'terms_source',
        'terms_updated_at',
        'delivery_name',
        'delivery_cost',
    ])


    # Сообщаем сайту: в ЛК клиента должен появиться новый срок.
    try:
        from web_orders.services import notify_site_delivery

        notify_site_delivery(
            web_order,
            getattr(web_order, 'delivery_cost', 0) or 0,
            approved=bool(web_order.delivery_confirmed),
        )
    except Exception:
        # Сайт может быть недоступен — срок в ИС уже сохранён.
        pass

def apply_terms_to_order(order, moment=None, source='payment', force=False):
    """
    Пересчитывает срок заказа по текущим правилам и сохраняет.

    :param order:  объект orders.Order;
    :param moment: момент события (по умолчанию — сейчас);
    :param source: источник изменения: 'payment' или 'manager';
    :param force:  пересчитать даже подтверждённый срок (по умолчанию нет);
    :return: словарь сроков или None, если пересчёт пропущен.
    """
    # Подтверждённый менеджером срок автоматически не меняем.
    if order.ready_confirmed and not force:
        return None

    amount = order_items_amount(order)

    terms = compute_terms(
        amount,
        moment=moment,
        is_delivery=bool(order.is_delivery),
    )

    old_ready = order.ready_datetime

    order.ready_datetime = terms['ready_at']
    order.ready_days = terms['days']

    if order.is_delivery:
        order.delivery_date = terms['delivery_date']
        order.delivery_window_from = terms['delivery_from']
        order.delivery_window_to = terms['delivery_to']
    else:
        order.delivery_date = None
        order.delivery_window_from = None
        order.delivery_window_to = None

    order.terms_source = source
    order.terms_updated_at = timezone.now()

    order.save(update_fields=[
        'ready_datetime',
        'ready_days',
        'delivery_date',
        'delivery_window_from',
        'delivery_window_to',
        'terms_source',
        'terms_updated_at',
    ])

    old_value = old_ready.strftime('%d.%m.%Y %H:%M') if old_ready else ''
    new_value = terms['ready_at'].strftime('%d.%m.%Y %H:%M')

    if old_value != new_value:
        TermChangeLog.objects.create(
            object_type=TermChangeLog.OBJECT_ORDER,
            object_id=order.id,
            field='ready_datetime',
            old_value=old_value,
            new_value=new_value,
            source=source,
            comment='Пересчёт по оплате' if source == TermChangeLog.SOURCE_PAYMENT else '',
        )

    # Заявка на сайте должна видеть тот же срок.
    sync_terms_to_web_order(order)

    return terms