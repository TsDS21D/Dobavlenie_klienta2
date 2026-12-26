"""
Полная синхронизация заказа ИС → сайт bukva-a.ru.

ИС является источником истины по составу, ценам, доставке, оплате,
контактам и статусам заказа. Для каждого заказа, конвертированного
после включения синхронизации, создаётся SiteOrderSyncJob. Изменения
моделей поднимают pending; фоновый процесс отправляет полный снимок
заказа на сайт и повторяет отправку при ошибке.

Старые заказы (до включения синхронизации) не получают задание и
массово не перезаписываются.
"""
import json
import logging
import urllib.error
import urllib.request
from datetime import timedelta
from decimal import Decimal, InvalidOperation

from django.conf import settings
from django.db.models import F
from django.utils import timezone

from orders.models import Order
from orders.services import (
    build_product_properties_text,
    build_product_size_text,
)

from .models import (
    SiteOrderLine,
    SiteOrderSyncJob,
    WebOrder,
    WebOrderItem,
)
from .services import (
    SITE_STATUS_LABELS,
    build_site_terms_payload,
    get_site_status_code,
    get_site_status_payload,
)

logger = logging.getLogger(__name__)


# ============================================================================
# ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ
# ============================================================================

def _money(value):
    """Decimal/строка → строка с двумя знаками после точки."""
    if value is None or value == '':
        return '0.00'
    try:
        number = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        number = Decimal('0')
    return str(number.quantize(Decimal('0.01')))


def _text(value):
    return '' if value is None else str(value)


def _ensure_product_size_line(property_text, size_line):
    """
    Добавляет строку «Размер» в уже сохранённое описание изделия.

    Строку ставим после «Печать» (или после «Тираж», если печати нет),
    чтобы не менять остальные характеристики. Если размер уже есть —
    ничего не делаем.
    """
    if not property_text or not size_line or 'Размер:' in property_text:
        return property_text

    parts = property_text.split('<br>')
    for marker in ('Печать:', 'Тираж:'):
        for index, part in enumerate(parts):
            if marker in part:
                parts.insert(index + 1, size_line)
                return '<br>'.join(parts)

    for index, part in enumerate(parts):
        if 'Масса:' in part:
            parts.insert(index, size_line)
            return '<br>'.join(parts)

    if parts and parts[-1] == '':
        parts.insert(len(parts) - 1, size_line)
    else:
        parts.append(size_line)
    return '<br>'.join(parts)


def _product_code(product):
    """Код изделия для сайта: номер исходного просчёта (PR-NN)."""
    if not product.source_proschet_id:
        return ''
    proschet = product.source_proschet
    return _text(getattr(proschet, 'number', ''))


def _line_uid_is_free(order, line_uid):
    return not SiteOrderLine.objects.filter(
        order=order,
        line_uid=line_uid,
    ).exists()


def _new_line_uid(order, base, suffix=''):
    base = _text(base).strip()[:64]
    if base and _line_uid_is_free(order, base):
        return base

    if suffix:
        candidate = ('%s-%s' % (base[:48], suffix))[:64]
        if _line_uid_is_free(order, candidate):
            return candidate

    # Страховка от ручных/старых данных: гарантированно уникальный ключ.
    candidate_base = ('is-%s' % base[:48]).strip('-') if base else 'is-line'
    counter = 1
    candidate = candidate_base[:56]
    while not _line_uid_is_free(order, candidate):
        counter += 1
        candidate = ('%s-%s' % (candidate_base[:48], counter))[:64]
    return candidate


def ensure_initial_site_line(web_order_item, product=None, order_tovar=None):
    """
    Создаёт соответствие позиции заявки и строки order_content сайта.

    Вызывается при конвертации заявки. Ключ берётся из line_uid заявки,
    чтобы сохранить привязку файлов/макетов в личном кабинете.
    """
    if product is None and order_tovar is None:
        return None

    order = product.order if product is not None else order_tovar.order

    if product is not None:
        existing = SiteOrderLine.objects.filter(product=product).first()
    else:
        existing = SiteOrderLine.objects.filter(order_tovar=order_tovar).first()

    if existing is not None:
        return existing

    base = _text(getattr(web_order_item, 'line_uid', '')).strip()
    if not base:
        base = 'is-weborder-%s' % web_order_item.pk

    line_uid = _new_line_uid(order, base, suffix='w%s' % web_order_item.pk)

    return SiteOrderLine.objects.create(
        order=order,
        line_uid=line_uid,
        web_order_item=web_order_item,
        product=product,
        order_tovar=order_tovar,
    )


def ensure_current_site_line(order, product=None, order_tovar=None):
    """
    Возвращает строку сайта для текущего изделия/товара.

    Для добавленных менеджером позиций ключ синтетический, но стабильный:
    он зависит от типа и id позиции. Для исходных позиций используется
    уже созданное соответствие с line_uid сайта.
    """
    if product is not None:
        existing = SiteOrderLine.objects.filter(product=product).first()
        if existing is not None:
            return existing
        base = 'is-product-%s' % product.pk
    elif order_tovar is not None:
        existing = SiteOrderLine.objects.filter(order_tovar=order_tovar).first()
        if existing is not None:
            return existing
        base = 'is-tovar-%s' % order_tovar.pk
    else:
        return None

    line_uid = _new_line_uid(order, base)
    return SiteOrderLine.objects.create(
        order=order,
        line_uid=line_uid,
        product=product,
        order_tovar=order_tovar,
    )


def _ensure_file_upload_item(line, property_text=''):
    """
    Создаёт внутреннюю позицию заявки для строки, добавленной в ИС.

    ЛК сайта показывает форму загрузки макета только для позиций
    WebOrderItem. У новых строк ИС такой позиции нет — создаём её
    с тем же line_uid, чтобы клиент мог приложить макет. Это не товар
    каталога Moguta, а служебная запись для файлов и статуса макета.
    """
    if line.web_order_item_id:
        return line.web_order_item

    order = line.order
    web_order = getattr(order, 'web_order', None)
    if web_order is None:
        return None

    product = line.product if line.product_id else None
    tovar = line.order_tovar if line.order_tovar_id else None
    if product is None and tovar is None:
        return None

    if product is not None:
        name = _text(product.title).strip() or 'Позиция'
        code = _product_code(product)
        properties = property_text or _text(product.properties)
        count = 1
        price = product.total_price or Decimal('0.00')
        total_price = product.total_price or Decimal('0.00')
    else:
        name = _text(tovar.name).strip() or 'Позиция'
        code = _text(tovar.article)
        properties = property_text or _text(tovar.properties)
        count = int(tovar.quantity or 0)
        price = tovar.final_price_per_unit
        total_price = tovar.total_price

    item = WebOrderItem.objects.filter(
        web_order=web_order,
        line_uid=line.line_uid,
    ).first()

    if item is None:
        item = WebOrderItem.objects.create(
            web_order=web_order,
            name=name[:255],
            properties=properties,
            line_uid=line.line_uid,
            code=code[:100],
            count=count,
            price=price,
            property=properties[:500],
            total_price=total_price,
        )

    line.web_order_item = item
    line.save(update_fields=['web_order_item'])
    return item


def transfer_site_line(old_product, new_product):
    """
    Переносит соответствие строки сайта со старого изделия на новое.

    Нужен для замены изделия: новый Product не должен получить новую
    строку order_content, иначе в ЛК потеряются макеты и изменится ключ.
    """
    mapping = SiteOrderLine.objects.filter(product=old_product).first()
    if mapping is None:
        return False
    if mapping.order_id != new_product.order_id:
        return False

    mapping.product = new_product
    mapping.save(update_fields=['product'])
    return True


# ============================================================================
# ОЧЕРЕДЬ
# ============================================================================

def enable_order_site_sync(order):
    """
    Включает полную синхронизацию для заказа и ставит первый снимок в очередь.

    Вызывается один раз при конвертации заявки. Наличие SiteOrderSyncJob
    — признак того, что заказ участвует в синхронизации (старые заказы
    задание не получают).
    """
    now = timezone.now()
    job, created = SiteOrderSyncJob.objects.get_or_create(
        order=order,
        defaults={
            'pending': True,
            'revision': 1,
            'next_attempt_at': now,
        },
    )

    if not created:
        SiteOrderSyncJob.objects.filter(pk=job.pk).update(
            pending=True,
            revision=F('revision') + 1,
            attempts=0,
            next_attempt_at=now,
            last_error='',
        )
        job.refresh_from_db()

    return job


def enqueue_order_sync_by_id(order_id):
    """То же, что enqueue_order_sync, но по id (удобно для post_delete)."""
    if not order_id:
        return False

    now = timezone.now()
    updated = SiteOrderSyncJob.objects.filter(order_id=order_id).update(
        pending=True,
        revision=F('revision') + 1,
        attempts=0,
        next_attempt_at=now,
        last_error='',
    )
    return bool(updated)


def enqueue_order_sync(order):
    """
    Помечает заказ к отправке. Делает это только для заказов, у которых
    уже есть задание синхронизации (то есть конвертированных после
    включения функции).
    """
    if order is None or not getattr(order, 'pk', None):
        return False
    return enqueue_order_sync_by_id(order.pk)


# ============================================================================
# СНИМОК ЗАКАЗА
# ============================================================================

def _contact_data(order, web_order):
    contact = order.contact_person
    client = order.client
    legal = order.legal_entity

    fio = ''
    email = ''
    phone = ''

    if contact is not None:
        fio = _text(contact.full_name).strip()
        email = _text(contact.email).strip()
        phone = _text(contact.mobile or contact.phone).strip()

    if not fio and client is not None:
        fio = _text(client.name).strip()
    if not fio:
        fio = _text(web_order.fio).strip()

    if not email:
        email = _text(web_order.email).strip()
    if not phone:
        phone = _text(web_order.phone).strip()

    address = _text(order.delivery_address).strip()
    if not address:
        address = _text(web_order.address).strip()

    return {
        'fio': fio,
        'email': email,
        'phone': phone,
        'address': address,
        'legal_entity_name': _text(
            legal.name if legal is not None else ''
        ).strip(),
        'requisites': _text(
            legal.requisites if legal is not None else ''
        ).strip(),
    }


def _delivery_data(order, web_order, delivery_tovar):
    is_delivery = bool(order.is_delivery)

    cost = Decimal('0.00')
    if is_delivery and delivery_tovar is not None:
        try:
            cost = delivery_tovar.total_price
        except Exception:
            cost = delivery_tovar.price or Decimal('0.00')

    delivery_date = order.delivery_date or web_order.delivery_date
    window_from = order.delivery_window_from
    window_to = order.delivery_window_to
    if window_from is None:
        window_from = web_order.delivery_window_from
    if window_to is None:
        window_to = web_order.delivery_window_to

    return {
        'is_delivery': is_delivery,
        'name': _text(web_order.delivery_name).strip() or (
            'Доставка' if is_delivery else 'Самовывоз'
        ),
        'cost': _money(cost),
        'address': _text(order.delivery_address or web_order.address).strip(),
        'phone': _text(order.delivery_phone or web_order.phone).strip(),
        'date': delivery_date.isoformat() if delivery_date else None,
        'window_from': window_from,
        'window_to': window_to,
        'confirmed': bool(web_order.delivery_confirmed and is_delivery),
        'terms': build_site_terms_payload(web_order),
    }


def build_site_order_snapshot(order):
    """
    Собирает полный снимок заказа для сайта.

    Состав:
      • items — изделия и товары (кроме позиции «Доставка»);
      • delivery — способ, стоимость, адрес, телефон, сроки;
      • payment — статус оплаты, плательщик, реквизиты, способ оплаты;
      • contact — ФИО, e-mail, телефон, адрес;
      • status — производственный статус, макет, оплата.
    """
    order = (
        Order.objects
        .select_related(
            'web_order', 'client', 'contact_person', 'legal_entity',
        )
        .get(pk=order.pk)
    )

    web_order = getattr(order, 'web_order', None)
    if web_order is None:
        raise ValueError('У заказа нет связанной заявки сайта')

    products = list(
        order.products
        .filter(is_deleted=False)
        .select_related('source_proschet')
        .order_by('position', 'id')
    )
    tovars = list(
        order.tovary
        .filter(is_deleted=False)
        .exclude(name='Доставка')
        .order_by('position', 'id')
    )
    delivery_tovar = (
        order.tovary
        .filter(is_deleted=False, name='Доставка')
        .order_by('position', 'id')
        .first()
    )

    items = []
    goods_total = Decimal('0.00')

    for product in products:
        line = ensure_current_site_line(order, product=product)
        total = product.total_price or Decimal('0.00')
        qty = 1

        discount = Decimal('0.00')
        if product.frozen_discount is not None:
            try:
                discount = Decimal(str(product.frozen_discount))
            except (InvalidOperation, TypeError, ValueError):
                discount = Decimal('0.00')

        ful_price = total
        if Decimal('0') < discount < Decimal('100'):
            ful_price = total / (Decimal('1') - discount / Decimal('100'))

        # У ручных/изменённых изделий properties часто пусто. Для сайта
        # собираем краткое описание по текущим параметрам изделия, чтобы
        # оно не исчезало и отражало актуальные тираж/печать/материал/массу.
        property_text = _text(product.properties)
        if not property_text:
            property_text = build_product_properties_text(product)
        else:
            property_text = _ensure_product_size_line(
                property_text,
                build_product_size_text(product),
            )

        # Для строк без исходной позиции заявки создаём внутреннюю
        # позицию, чтобы в ЛК появилась загрузка макета.
        _ensure_file_upload_item(line, property_text)

        items.append({
            'line_uid': line.line_uid,
            'kind': 'product',
            'code': _product_code(product),
            'name': _text(product.title),
            'quantity': qty,
            'price': _money(total),
            'ful_price': _money(ful_price),
            'discount': _money(discount),
            'total_price': _money(total),
            'property': property_text,
        })
        goods_total += total

    for tovar in tovars:
        line = ensure_current_site_line(order, order_tovar=tovar)
        try:
            final_unit = tovar.final_price_per_unit
        except Exception:
            final_unit = tovar.price or Decimal('0.00')
        total = tovar.total_price
        property_text = _text(tovar.properties)
        _ensure_file_upload_item(line, property_text)

        items.append({
            'line_uid': line.line_uid,
            'kind': 'tovar',
            'code': _text(tovar.article),
            'name': _text(tovar.name),
            'quantity': int(tovar.quantity or 0),
            'price': _money(final_unit),
            'ful_price': _money(tovar.price or 0),
            'discount': _money(tovar.discount or 0),
            'total_price': _money(total),
            'property': property_text,
        })
        goods_total += total

    contact = _contact_data(order, web_order)
    delivery = _delivery_data(order, web_order, delivery_tovar)

    status_payload = get_site_status_payload(web_order)
    production_code = get_site_status_code(web_order)

    payment = {
        'is_paid': bool(order.is_paid),
        'payer_type': order.payer_type or (
            'legal' if web_order.customer_type == WebOrder.CUSTOMER_YUR
            else 'individual'
        ),
        'payment_method': _text(order.payment_method),
        'payment_name': _text(web_order.payment_name),
        'company_name': contact['legal_entity_name'] or _text(
            web_order.company_name
        ),
        'requisites': contact['requisites'] or _text(web_order.requisites),
        'pay_link': status_payload.get('pay_link', ''),
    }

    return {
        'action': 'order_sync',
        'version': 1,
        'moguta_order_id': web_order.moguta_order_id,
        'order_number': _text(web_order.moguta_order_number),
        'items': items,
        'goods_total': _money(goods_total),
        'delivery': delivery,
        'payment': payment,
        'contact': {
            'fio': contact['fio'],
            'email': contact['email'],
            'phone': contact['phone'],
            'address': contact['address'],
        },
        'status': {
            'production_code': production_code,
            'production_label': SITE_STATUS_LABELS.get(
                production_code, status_payload.get('status_label', '')
            ),
            'layout_code': status_payload.get('layout', ''),
            'layout_label': status_payload.get('layout_label', ''),
            'pay_code': status_payload.get('pay', ''),
            'pay_label': status_payload.get('pay_label', ''),
            'delivery_confirmed': bool(
                web_order.delivery_confirmed and order.is_delivery
            ),
        },
    }


# ============================================================================
# ОТПРАВКА
# ============================================================================

def send_order_snapshot(snapshot):
    """Отправляет снимок на сайт. Бросает исключение при неуспехе."""
    url = getattr(
        settings,
        'BUKVA_SITE_ORDER_SYNC_URL',
        'https://bukva-a.ru/personal',
    )
    secret = getattr(settings, 'BUKVA_API_SECRET', '')

    if not url or not secret:
        raise RuntimeError('BUKVA_SITE_ORDER_SYNC_URL или BUKVA_API_SECRET не настроены')

    body = json.dumps(snapshot, ensure_ascii=False).encode('utf-8')
    request = urllib.request.Request(
        url,
        data=body,
        headers={
            'Content-Type': 'application/json; charset=utf-8',
            'X-Beauty-Secret': secret,
        },
        method='POST',
    )

    timeout = getattr(settings, 'BUKVA_SITE_ORDER_SYNC_TIMEOUT', 20)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            response_body = response.read().decode('utf-8', 'replace')
            status_code = response.status
    except urllib.error.HTTPError as error:
        error_body = error.read().decode('utf-8', 'replace')
        raise RuntimeError(
            'Сайт ответил HTTP %s: %s' % (error.code, error_body[:1000])
        ) from error
    except Exception as error:
        raise RuntimeError('Ошибка отправки на сайт: %s' % error) from error

    try:
        data = json.loads(response_body or '{}')
    except ValueError:
        data = {}

    if status_code not in (200, 201):
        raise RuntimeError(
            'Сайт ответил HTTP %s: %s' % (status_code, response_body[:1000])
        )

    if not (data.get('status') or data.get('success')):
        raise RuntimeError(
            'Сайт не подтвердил синхронизацию: %s' % response_body[:1000]
        )

    return True


def process_one_sync_job():
    """
    Отправляет один актуальный снимок. Возвращает False, если очередь пуста.
    """
    now = timezone.now()
    job = (
        SiteOrderSyncJob.objects
        .filter(pending=True, next_attempt_at__lte=now)
        .select_related('order')
        .order_by('next_attempt_at', 'order_id')
        .first()
    )
    if job is None:
        return False

    order = job.order
    revision = job.revision
    job_id = job.pk

    try:
        snapshot = build_site_order_snapshot(order)
        send_order_snapshot(snapshot)
    except Exception as error:  # noqa: BLE001 — сеть/сайт, ошибка не должна ронять worker
        current = SiteOrderSyncJob.objects.filter(pk=job_id).first()
        if current is None:
            return True

        if current.revision != revision:
            # Пока шла отправка, в ИС успело что-то измениться.
            # Не задерживаем новый снимок старой ошибкой.
            current.pending = True
            current.attempts = 0
            current.next_attempt_at = timezone.now()
            current.last_error = str(error)[:2000]
            current.save(update_fields=[
                'pending', 'attempts', 'next_attempt_at', 'last_error',
                'updated_at',
            ])
        else:
            attempts = (current.attempts or 0) + 1
            delay = min(300, 5 * (2 ** min(attempts - 1, 6)))
            current.pending = True
            current.attempts = attempts
            current.next_attempt_at = timezone.now() + timedelta(seconds=delay)
            current.last_error = str(error)[:2000]
            current.save(update_fields=[
                'pending', 'attempts', 'next_attempt_at', 'last_error',
                'updated_at',
            ])

        logger.warning(
            'Синхронизация заказа #%s не удалась (попытка %s): %s',
            order.pk, current.attempts, error,
        )
        return True

    updated = SiteOrderSyncJob.objects.filter(
        pk=job_id,
        revision=revision,
    ).update(
        pending=False,
        attempts=0,
        last_error='',
        last_synced_at=timezone.now(),
    )

    if not updated:
        # Изменение пришло во время отправки — ставим актуальный снимок в очередь.
        SiteOrderSyncJob.objects.filter(pk=job_id).update(
            pending=True,
            next_attempt_at=timezone.now(),
        )

    return True
