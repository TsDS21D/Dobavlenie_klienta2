"""
Сервисный слой приложения web_orders (Входящие заявки с сайта).

ЗАЧЕМ ОТДЕЛЬНЫЙ ФАЙЛ:
логика «превратить заявку в заказ» — это не одна строка в представлении.
Она ищет или создаёт клиента, юрлицо и контактное лицо, раскладывает
позиции на изделия и товары, переносит доставку. Держать это во views.py
значит получить функцию на 300 строк, которую невозможно ни прочитать,
ни протестировать. В проекте уже принят такой подход: orders/services.py,
calculator/services_webcalc.py.

ВАЖНО ПРО ЯДРО:
этот модуль НИЧЕГО не меняет в calculator/ и не трогает математику цен.
Он только читает данные и вызывает существующие сервисные функции
приложения orders (add_product_to_order).
"""
import re

from decimal import Decimal

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from baza_klientov.models import Client, ContactPerson, LegalEntity
from orders.models import Order, OrderTovar
from orders.services import add_product_to_order
from calculator.models_list_proschet import Proschet

from .models import (
    SiteOrderLine,
    SiteOrderStatus,
    WebOrder,
    WebOrderItem,
    WebOrderItemFile,
)
from django.conf import settings

def _normalize_phone(phone):
    """
    Оставляет от телефона только цифры и приводит к формату 7XXXXXXXXXX.

    ЗАЧЕМ: телефон приходит с сайта в свободном виде — "+7 (213) 456 78-90",
    "8-213-456-78-90", "72134567890". Сравнивать такие строки напрямую
    бессмысленно, поэтому приводим к цифрам и убираем разницу между
    «8» и «7» в начале номера.

    Что делаем:
        1. выбрасываем всё, кроме цифр;
        2. если цифр 11 и номер начинается с 8 — заменяем первую на 7.

    Возвращает строку цифр (может быть пустой, если телефона нет).
    """
    digits = re.sub(r'\D', '', phone or '')

    # 8XXXXXXXXXX → 7XXXXXXXXXX (привычная запись в России)
    if len(digits) == 11 and digits.startswith('8'):
        digits = '7' + digits[1:]

    return digits


def resolve_client_for_web_order(web_order):
    """
    Находит клиента ИС по данным заявки или создаёт нового.

    ПОРЯДОК ПОИСКА (от самого надёжного признака к самому слабому):
        1. по e-mail среди контактных лиц (email уникален для человека);
        2. по последним 10 цифрам телефона (мобильный и обычный);
        3. если не нашли — создаём нового клиента.

    ПОЧЕМУ e-mail, а не имя: у Client нет поля e-mail вообще — почта
    хранится в ContactPerson. Именно поэтому поиск идёт по контактным
    лицам, а клиент берётся из найденной связи contact.client.

    ЧТО СОЗДАЁМ ДЛЯ НОВОГО КЛИЕНТА:
        Client          — name = название компании (юрлицо) или ФИО;
        ContactPerson   — ФИО, телефон, e-mail, признак «основное»;
        LegalEntity     — только для юрлица: name + реквизиты из заявки.

    Возвращает кортеж:
        (client, contact_person, legal_entity, client_was_created)

    legal_entity может быть None — для физлица.
    client_was_created — True, если клиента создали именно сейчас
    (пригодится, чтобы написать это в комментарий заказа/заявки).
    """
    # --- Готовим исходные данные ---
    email = (web_order.email or '').strip()
    phone_digits = _normalize_phone(web_order.phone)
    fio = (web_order.fio or '').strip()
    company = (web_order.company_name or '').strip()
    is_yur = (web_order.customer_type == WebOrder.CUSTOMER_YUR)

    contact = None

    # --- Шаг 1. Ищем контактное лицо по e-mail ---
    # is_deleted=False — в проекте мягкое удаление, удалённые не учитываем.
    # order_by('id') — чтобы результат был предсказуемым, если почту
    # когда-то продублировали у двух контактов.
    if email:
        contact = (
            ContactPerson.objects
            .filter(is_deleted=False, email__iexact=email)
            .select_related('client')
            .order_by('id')
            .first()
        )

    # --- Шаг 2. Если по почте не нашли — ищем по телефону ---
    # Сравниваем последние 10 цифр: этого достаточно, чтобы отличить
    # номера, и при этом не зависит от формата записи.
    # Q(...) | Q(...) — проверяем и обычный телефон, и мобильный.
    if contact is None and len(phone_digits) >= 10:
        phone_tail = phone_digits[-10:]
        contact = (
            ContactPerson.objects
            .filter(is_deleted=False)
            .filter(Q(phone__contains=phone_tail) | Q(mobile__contains=phone_tail))
            .select_related('client')
            .order_by('id')
            .first()
        )

    # --- Шаг 3. Если контакт найден и его клиент жив — используем его ---
    # Проверяем contact.client: контакт мог остаться, а клиент — быть
    # помечен удалённым. В таком случае считаем, что клиента нет.
    if contact is not None and contact.client_id and not contact.client.is_deleted:
        client = contact.client

        # Для юрлица подтягиваем существующее юрлицо клиента, чтобы не
        # создавать второе. Приоритет — «основное» (is_primary=True).
        legal_entity = None
        if is_yur:
            legal_entity = (
                LegalEntity.objects
                .filter(client=client, is_deleted=False)
                .order_by('-is_primary', 'id')
                .first()
            )

        return client, contact, legal_entity, False

    # --- Шаг 4. Клиента нет — создаём ---
    # Имя клиента: для юрлица — название компании (если клиент его ввёл),
    # иначе ФИО. Фолбэки (email, «Клиент с сайта») нужны на случай, когда
    # и ФИО пустое — поле name в Client обязательное, пустым его не создать.
    client_name = company if (is_yur and company) else (fio or email or 'Клиент с сайта')

    client = Client.objects.create(
        name=client_name,
        # Комментарий — след, откуда клиент взялся. Менеджер сразу увидит,
        # что карточку создала интеграция, а не человек.
        comment='Создан автоматически из заявки с сайта %s' % (
            web_order.moguta_order_number or ('#' + str(web_order.moguta_order_id))
        ),
    )

    # Контактное лицо — то, откуда мы вообще узнали про клиента.
    contact = ContactPerson.objects.create(
        client=client,
        full_name=fio or client_name,
        phone=web_order.phone or '',
        email=email,
        # Это первое контактное лицо клиента, значит основное.
        is_primary=True,
    )

    # Юрлицо — только если заявка от организации.
    legal_entity = None
    if is_yur:
        legal_entity = LegalEntity.objects.create(
            client=client,
            # Название компании; если клиент его не ввёл —
            # подставляем ФИО, чтобы поле не осталось пустым.
            name=company or fio or client_name,
            requisites=web_order.requisites or '',
            is_primary=True,
        )

    return client, contact, legal_entity, True

def order_delivery_cost(order):
    """
    Возвращает текущую стоимость доставки заказа ИС.

    Доставка хранится отдельной позицией «Доставка» (см. конвертацию),
    поэтому берём её цену. Нет позиции — значит доставки нет.
    """
    from decimal import Decimal

    tovar = order.tovary.filter(name='Доставка', is_deleted=False).first()

    if tovar is None:
        return Decimal('0.00')

    return tovar.price or Decimal('0.00')


def site_payment_name_to_order_method(payment_name, customer_type=None):
    """
    Способ оплаты сайта → код payment_method заказа ИС.

    На сайте для физлица это «Оплата картой по ссылке» (онлайн-платёж
    по ссылке, в ИС — yookassa), «Наличные (курьеру)» (cash). Для юрлица
    используется счёт, отдельного payment_method у заказа нет.
    """
    if customer_type in (WebOrder.CUSTOMER_YUR, 'yur'):
        return ''

    name = (payment_name or '').strip().lower()
    if 'наличн' in name:
        return 'cash'
    if ('карт' in name or 'ю.касса' in name or 'юkassa' in name
            or 'онлайн' in name):
        return 'yookassa'
    return ''


def order_payment_method_to_site_name(payment_method, payer_type=None):
    """Код payment_method заказа ИС → название способа оплаты сайта."""
    if payer_type == 'legal':
        return 'Оплата по счёту'
    if payment_method == 'cash':
        return 'Наличные (курьеру)'
    if payment_method in ('card', 'yookassa'):
        return 'Оплата картой по ссылке'
    if payer_type == 'individual':
        # Для физлица на сайте есть способ по умолчанию.
        return 'Оплата картой по ссылке'
    return ''


def sync_order_payment_to_web_order(order):
    """
    Переносит тип плательщика/способ оплаты из заказа ИС в связанную заявку.

    ЗАЧЕМ: заявка — источник настроек для ЛК сайта и для следующих
    клиентских действий. Если менеджер сменил плательщика/способ оплаты,
    сайт должен получить это и через полную синхронизацию, и через
    ответы API статусов.
    """
    web_order = getattr(order, 'web_order', None)
    if web_order is None:
        return False

    update_fields = []

    if order.payer_type in ('legal', 'individual'):
        customer_type = (
            WebOrder.CUSTOMER_YUR if order.payer_type == 'legal'
            else WebOrder.CUSTOMER_FIZ
        )
        if web_order.customer_type != customer_type:
            web_order.customer_type = customer_type
            update_fields.append('customer_type')

    payment_name = order_payment_method_to_site_name(
        order.payment_method,
        order.payer_type,
    )
    if payment_name and web_order.payment_name != payment_name:
        web_order.payment_name = payment_name[:255]
        update_fields.append('payment_name')

    if update_fields:
        update_fields.append('updated_at')
        web_order.save(update_fields=update_fields)
        return True

    return False


def _web_order_delivery_terms_shown(web_order):
    """
    Сайт показывает срок доставки только для платной доставки с датой.

    Именно под этот случай подбирается общий флаг confirmed: иначе сайт
    показывал бы подтверждение готовности напротив неподтверждённой даты
    доставки.
    """
    return bool(web_order.delivery_date and (web_order.delivery_cost or 0) > 0)


def build_site_terms_payload(web_order):
    """
    Сроки заявки в виде, который понимает сайт.
    Сайт сохраняет их в mg_beauty_terms и показывает в ЛК.
    """
    local_ready = (
        timezone.localtime(web_order.ready_datetime)
        if web_order.ready_datetime else None
    )
    delivery_shown = _web_order_delivery_terms_shown(web_order)
    return {
        'ready_at': local_ready.isoformat() if local_ready else None,
        'ready_date': local_ready.date().isoformat() if local_ready else None,
        'ready_days': web_order.ready_days,
        'delivery_date': (
            web_order.delivery_date.isoformat()
            if web_order.delivery_date else None
        ),
        'delivery_from': web_order.delivery_window_from,
        'delivery_to': web_order.delivery_window_to,
        # Сайт хранит один флаг confirmed и применяет его к тому сроку,
        # который показывает. Для платной доставки это дата доставки.
        'confirmed': bool(
            web_order.delivery_date_confirmed
            if delivery_shown else web_order.ready_confirmed
        ),
        'ready_confirmed': bool(web_order.ready_confirmed),
        'delivery_date_confirmed': bool(web_order.delivery_date_confirmed),
        'source': web_order.terms_source or '',
    }

def notify_site_delivery(web_order, delivery_cost, approved=False):
    """
    Передаёт на сайт актуальную доставку заказа: стоимость, отмену и признак
    подтверждения.

    approved=True  — менеджер подтвердил цену: в ЛК клиента цена показывается
                     обычным цветом, без пометки «(предварительно…)»;
    approved=False — цена не подтверждена, в ЛК остаётся пометка.

    ЗАЧЕМ: менеджер может изменить цену доставки или убрать её в /orders/.
    Без этого вызова в личном кабинете клиента останутся старые данные,
    хотя в ИС они уже другие.

    ВЫЗЫВАЕТСЯ из:
        • api_update_order_tovar — изменили цену позиции «Доставка»;
        • api_delete_order_tovar — удалили позицию «Доставка».

    ОШИБКА СЕТИ НЕ ЛОМАЕТ РАБОТУ: изменение уже сохранено в ИС, а сайт
    получит данные при следующем изменении. Поэтому возвращаем признак
    успеха, а не бросаем исключение.

    ВОЗВРАЩАЕТ: (ok: bool, info: str) — для логов.
    """
    import json as _json
    import urllib.error
    import urllib.request

    from django.conf import settings as _settings

    if web_order is None:
        # Заказ создан вручную — на сайте его нет, синхронизировать нечего.
        return False, 'no_web_order'

    site_url = getattr(
        _settings,
        'BUKVA_SITE_DELIVERY_URL',
        'https://bukva-a.ru/personal',
    )
    secret = getattr(_settings, 'BUKVA_API_SECRET', '')

    if not site_url or not secret:
        return False, 'not_configured'

    # Для заказов, которые уже участвуют в полной синхронизации, доставка,
    # сроки и остальные поля уйдут в одном полном снимке. Старый частичный
    # обработчик /personal (до конвертации и для старых заказов) остаётся.
    try:
        order = web_order.order
    except Exception:  # noqa: BLE001 — у заявки может не быть заказа
        order = None

    if order is not None:
        from .models import SiteOrderSyncJob

        if SiteOrderSyncJob.objects.filter(order_id=order.pk).exists():
            from .site_sync import enqueue_order_sync

            if enqueue_order_sync(order):
                return True, 'queued_full_sync'

    payload = _json.dumps({
        'moguta_order_id': web_order.moguta_order_id or 0,
        'delivery_cost': str(delivery_cost),
        # Флаг «Доставка согласована»: именно он убирает в ЛК пометку
        # «(предварительно, если доставка в пределах МКАД)».
        'delivery_approved': bool(approved),
        # Сроки изготовления и доставки — сайт сохранит их в mg_beauty_terms.
        'terms': build_site_terms_payload(web_order),
    }).encode('utf-8')

    request = urllib.request.Request(
        site_url,
        data=payload,
        headers={
            'Content-Type': 'application/json; charset=utf-8',
            'X-Beauty-Secret': secret,
        },
        method='POST',
    )

    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            body = response.read().decode('utf-8', 'replace')
            return True, body[:300]
    except Exception as error:  # noqa: BLE001 — сеть сайта, любая ошибка не критична
        return False, str(error)

def attach_file_to_order(file_obj):
    """
    Привязывает файл заявки к изделию или товару в связанном заказе.

    ЗАЧЕМ: при конвертации файлы «переезжают» к изделию/товару. Но если
    макет приложили УЖЕ ПОСЛЕ конвертации, а до этого файлов не было,
    связь наследовать не у чего — и в карточке /orders/ файл не появится.

    КАК ИЩЕМ:
        • код позиции PR-NN  → изделие Product с просчётом PR-NN;
        • любой другой код   → строка OrderTovar с этим артикулом.

    Ничего не делает, если заявка ещё не сконвертирована или код не найден.
    """
    item = file_obj.item
    web_order = getattr(item, 'web_order', None)

    if web_order is None:
        return

    order = getattr(web_order, 'order', None)

    if order is None:
        # Заказ ещё не создан — файл подхватится при конвертации.
        return

    # Основной путь — соответствие строки заказа сайта. Оно сохраняется
    # и после замены изделия, поэтому файл попадёт к актуальному Product,
    # а не к старому коду позиции заявки.
    line = SiteOrderLine.objects.filter(
        web_order_item_id=item.id,
    ).select_related('product', 'order_tovar').first()

    if line is not None:
        if line.product_id and not line.product.is_deleted:
            file_obj.order_product = line.product
            return
        if line.order_tovar_id and not line.order_tovar.is_deleted:
            file_obj.order_tovar = line.order_tovar
            return

    code = (item.code or '').strip()

    if not code:
        return

    if code.upper().startswith('PR-'):
        product = order.products.filter(source_proschet__number=code).first()

        if product is not None:
            file_obj.order_product = product
            return

    tovar = order.tovary.filter(article=code, is_deleted=False).first()

    if tovar is not None:
        file_obj.order_tovar = tovar



def _order_total_for_web_order(order):
    """Сумма заказа так, как её видит сайт: товары/изделия + доставка."""
    from decimal import Decimal

    goods = Decimal('0.00')
    for product in order.products.filter(is_deleted=False):
        goods += product.total_price

    delivery_tovar = None
    for tovar in order.tovary.filter(is_deleted=False):
        if tovar.name == 'Доставка':
            if delivery_tovar is None:
                delivery_tovar = tovar
            continue
        goods += tovar.total_price

    delivery = Decimal('0.00')
    if order.is_delivery and delivery_tovar is not None:
        delivery = delivery_tovar.total_price

    return (goods + delivery).quantize(Decimal('0.01')), delivery.quantize(Decimal('0.01'))


def sync_web_order_total(web_order):
    """
    Пересчитывает итог заявки для карточки /web-orders/.

    Для сконвертированной заявки берёт актуальные позиции заказа ИС, для
    новой — позиции заявки и стоимость доставки. Нужно, чтобы итог в
    карточке заявки не отставал от заказа и сайта после правок доставки.
    """
    from decimal import Decimal

    if web_order is None:
        return False

    order = getattr(web_order, 'order', None)
    update_fields = []

    if order is not None:
        total, delivery = _order_total_for_web_order(order)
        if web_order.delivery_cost != delivery:
            web_order.delivery_cost = delivery
            update_fields.append('delivery_cost')
    else:
        goods = sum(
            (item.total_price for item in web_order.items.all()),
            Decimal('0.00'),
        )
        delivery = web_order.delivery_cost or Decimal('0.00')
        total = (goods + delivery).quantize(Decimal('0.01'))

    if web_order.total_summ != total:
        web_order.total_summ = total
        update_fields.append('total_summ')

    if update_fields:
        update_fields.append('updated_at')
        web_order.save(update_fields=update_fields)
        return True

    return False


def sync_order_totals_to_web_order(order):
    web_order = getattr(order, 'web_order', None)
    if web_order is None:
        return False
    return sync_web_order_total(web_order)


def sync_order_totals_to_web_order_by_id(order_id):
    if not order_id:
        return False
    order = Order.objects.filter(pk=order_id).first()
    if order is None:
        return False
    return sync_order_totals_to_web_order(order)


def apply_site_delivery_update(web_order, delivery_name='', delivery_cost=0, address='', phone='', confirmed=False):
    """
    Применяет к заявке и связанному заказу новые данные доставки с сайта.

    ВЫЗЫВАЕТСЯ из api_site_update_delivery, когда клиент в личном кабинете
    bukva-a.ru добавляет, меняет или отменяет доставку. До этого ИС знала
    о доставке только то, что пришло при конвертации, и изменения клиента
    в /orders/ не были видны.

    ЧТО ОБНОВЛЯЕМ:
        • заявка — способ доставки, стоимость, адрес, телефон;
        • заказ   — флаг is_delivery, адрес и телефон доставки;
        • позиция «Доставка» в заказе — создаём, меняем цену или удаляем.

    ВОЗВРАЩАЕТ:
        (web_order, order или None) — заказа может ещё не быть, если заявку
        не успели конвертировать.
    """
    from decimal import Decimal

    from orders.models import OrderTovar

    cost = Decimal(str(delivery_cost or '0')).quantize(Decimal('0.01'))

    # --- Заявка ---
    web_order.delivery_name = (delivery_name or '')[:255]
    web_order.delivery_cost = cost

    # Кто менял доставку, тот и определяет статус подтверждения:
    # клиент с сайта — цена снова «предварительная»,
    # менеджер — цена подтверждена.
    web_order.delivery_confirmed = bool(confirmed)

    if address:
        web_order.address = address

    if phone:
        web_order.phone = phone

    web_order.save()

    # --- Связанный заказ (может отсутствовать) ---
    order = getattr(web_order, 'order', None)

    if order is None:
        sync_web_order_total(web_order)
        return web_order, None

    order.is_delivery = bool(cost > 0)

    if address:
        order.delivery_address = address

    if phone:
        order.delivery_phone = phone

    order.save()

    # --- Позиция «Доставка» в заказе ---
    # Итог заказа считается на лету (Order.total_price), поэтому достаточно
    # добавить/изменить/удалить позицию — пересчитывать ничего не нужно.
    delivery_tovar = order.tovary.filter(name='Доставка', is_deleted=False).first()

    if cost > 0:
        if delivery_tovar is not None:
            delivery_tovar.price = cost
            delivery_tovar.quantity = 1
            delivery_tovar.discount = Decimal('0.00')
            delivery_tovar.save()
        else:
            from django.db.models import Max

            max_position = order.tovary.aggregate(m=Max('position'))['m'] or 0

            OrderTovar.objects.create(
                order=order,
                name='Доставка',
                article='',
                quantity=1,
                price=cost,
                discount=Decimal('0.00'),
                discount_source=OrderTovar.DISCOUNT_SOURCE_MANUAL,
                position=max_position + 1,
            )
    elif delivery_tovar is not None:
        # Клиент отменил доставку — убираем позицию, иначе итог останется завышенным.
        delivery_tovar.delete()

    sync_web_order_total(web_order)
    return web_order, order


@transaction.atomic
def convert_web_order_to_order(web_order, created_by=None):
    """
    Превращает входящую заявку в заказ (orders.Order).

    Аргументы:
        web_order  — экземпляр WebOrder, которую конвертируем;
        created_by — пользователь ИС, выполнивший конвертацию
                     (попадёт в Order.created_by).

    Возвращает:
        Order — созданный заказ.

    Бросает ValueError, если конвертировать нельзя (уже конвертирована,
    удалена). Представление поймает это и вернёт 409 с текстом.

    КАК РАСКЛАДЫВАЮТСЯ ПОЗИЦИИ:
        • артикул PR-NN и просчёт найден → Product (изделие) через
          существующую функцию orders.services.add_product_to_order;
        • артикул PR-NN, но просчёт удалён → OrderTovar (снимок) + пометка
          в комментарии менеджера;
        • любой другой артикул (CN1_…) → OrderTovar (снимок названия и цены);
        • доставка (если стоимость > 0) → отдельный OrderTovar «Доставка».

    ПОЧЕМУ ДОСТАВКА — ТОВАР:
        в модели Order нет поля стоимости доставки, есть только флаг
        is_delivery и адрес. Чтобы итог заказа совпал с сайтом, стоимость
        кладём отдельной позицией. Ядро orders при этом не меняется.

    ВСЯ ФУНКЦИЯ АТОМАРНА:
        если на любом шаге упадёт ошибка, не останется ни заказа без
        позиций, ни «полуконвертированной» заявки.
    """
    # --- Защита от повторной конвертации ---
    if web_order.is_deleted:
        raise ValueError('Заявка удалена — конвертировать нельзя')

    if web_order.status == WebOrder.STATUS_CONVERTED and web_order.converted_order_id:
        raise ValueError('Заявка уже конвертирована в заказ')

    # --- Клиент, контактное лицо, юрлицо ---
    # Функция либо находит существующих, либо создаёт новых.
    # Синхронизация состава с сайтом: соответствия строк создаём здесь же,
    # а очередь полной синхронизации включаем после успешной конвертации.
    from .site_sync import enable_order_site_sync, ensure_initial_site_line

    client, contact, legal_entity, client_created = resolve_client_for_web_order(web_order)

    is_yur = (web_order.customer_type == WebOrder.CUSTOMER_YUR)
    delivery_cost = web_order.delivery_cost or Decimal('0.00')

    # --- Создаём заказ ---
    # ===== НОМЕР ЗАКАЗА =====
    # Номер уже выдан единым нумератором ИС и хранится в заявке
    # (moguta_order_number). Берём именно его: клиент, сайт, письма и ИС
    # должны показывать один и тот же номер.
    #
    # Если номер занят другим заказом (после ручных правок или повторной
    # конвертации), оставляем пустую строку — Order.save() выдаст новый
    # из последовательности. Дубль в базе был бы хуже дыры в нумерации.
    order_number = (web_order.moguta_order_number or '').strip()

    if order_number and Order.objects.filter(number=order_number).exists():
        order_number = ''

    # created_at оставляем «сейчас»: для системы заказ создан в момент
    # конвертации. Дата оформления на сайте уходит в комментарий.
    order = Order.objects.create(
        number=order_number,
        # Источник и связь с заявкой: по ним в списке заказов видно,
        # что заказ пришёл с сайта, и можно перейти к заявке.
        source=Order.SOURCE_SITE,
        web_order=web_order,
        client=client,
        contact_person=contact,
        legal_entity=legal_entity,
        # 'legal' / 'individual' — значения из Order.PAYER_TYPE_CHOICES
        payer_type='legal' if is_yur else 'individual',
        # Способ оплаты, выбранный клиентом на сайте. Без этого после
        # конвертации в заказе оставалось пусто, и полная синхронизация
        # не могла понять, что менять на сайте при смене способа оплаты.
        payment_method=site_payment_name_to_order_method(
            web_order.payment_name,
            web_order.customer_type,
        ),
        # Дату сайта переводим в московское время: в базе add_date хранится
        # в UTC (USE_TZ=True), и strftime() без перевода показал бы время
        # на 3 часа меньше реального. timezone.localtime() переводит
        # в текущую зону из settings.TIME_ZONE (Europe/Moscow).
        comment='Заявка с сайта %s от %s' % (
            web_order.moguta_order_number or ('#' + str(web_order.moguta_order_id)),
            timezone.localtime(web_order.add_date).strftime('%d.%m.%Y %H:%M')
            if web_order.add_date else '—',
        ),
        # Доставка определяется способом получения, а не стоимостью:
        # бесплатная доставка тоже должна остаться доставкой.
        is_delivery=bool((web_order.delivery_name or '').strip())
        and 'самовывоз' not in (web_order.delivery_name or '').lower(),
        delivery_address=web_order.address or '',
        delivery_phone=web_order.phone or '',
        created_by=created_by,
    )

    # --- Сроки из заявки ---
    # Заказ наследует срок, рассчитанный при приёме заявки,
    # вместе со статусом подтверждения.
    if web_order.ready_datetime:
        order.ready_datetime = web_order.ready_datetime
        order.ready_days = web_order.ready_days
        # Срок остаётся предварительным, пока макет не проверен и заказ
        # не оплачен. Подтверждённый менеджером срок переносим как есть.
        order.ready_confirmed = web_order.ready_confirmed
        order.ready_confirmed_at = web_order.ready_confirmed_at
        order.ready_confirmed_by = web_order.ready_confirmed_by
        order.terms_source = web_order.terms_source
        order.terms_updated_at = web_order.terms_updated_at

        if order.is_delivery:
            order.delivery_date = web_order.delivery_date
            order.delivery_window_from = web_order.delivery_window_from
            order.delivery_window_to = web_order.delivery_window_to

        order.save(update_fields=[
            'ready_datetime',
            'ready_days',
            'ready_confirmed',
            'ready_confirmed_at',
            'ready_confirmed_by',
            'delivery_date',
            'delivery_window_from',
            'delivery_window_to',
            'terms_source',
            'terms_updated_at',
        ])

    # --- Раскладываем позиции ---
    # order_position — сквозной счётчик для OrderTovar (порядок в списке).
    order_position = 0
    missing_proschets = []   # артикулы PR-*, которых нет в базе

    for item in web_order.items.all().order_by('id'):
        code = (item.code or '').strip()
        proschet = None

        # Ищем просчёт только для калькуляторных позиций.
        # is_deleted=False: удалённый просчёт использовать нельзя.
        if code.upper().startswith('PR-'):
            proschet = Proschet.objects.filter(number=code, is_deleted=False).first()

        if proschet is not None:
            # add_product_to_order пересчитает цену по актуальным
            # справочникам и скидке клиента — это её штатное поведение,
            # менять его нельзя (функция используется в других местах).
            product = add_product_to_order(proschet, order)

            # Перезаписываем цену изделия на ту, что клиент видел на сайте.
            # Клиент согласовал сумму при оформлении — подменять её
            # пересчётом нельзя.
            site_total = item.total_price or (item.price * item.count)
            if site_total and product.total_price != site_total:
                product.total_price = site_total
                product.save(update_fields=['total_price'])
            if item.properties:
                product.properties = item.properties
                product.save(update_fields=['properties'])

            # ============================================================
            # BEAUTY-PRINT: файлы макетов «переезжают» к изделию
            # ============================================================
            # Макет относится к изделию, а не к заявке — после конвертации
            # менеджер должен видеть его в карточке заказа, рядом с изделием.
            # Связь с позицией заявки при этом сохраняется: заявка остаётся
            # историей, заказ — рабочей сущностью.
            item.files.update(order_product=product)

            # Запоминаем строку заказа сайта: в ЛК по line_uid привязаны
            # макеты, а полная синхронизация должна обновлять ту же строку.
            ensure_initial_site_line(item, product=product)

            continue

        # Сюда попадаем в двух случаях:
        #   • обычный товар каталога (CN1_…);
        #   • калькуляторная позиция, но просчёта уже нет.
        if code.upper().startswith('PR-'):
            missing_proschets.append(code)

        order_position += 1
        # Сохраняем объект в переменную: он нужен, чтобы привязать файлы
        # макетов к созданному товару.
        tovar = OrderTovar.objects.create(
            order=order,
            # tovar не указываем: позиции нет в справочнике товаров.
            # Поле nullable, а снимок name/article/price хранит всё нужное.
            name=item.name or 'Позиция без названия',
            properties=item.properties or '',
            article=code,
            quantity=item.count or 1,
            price=item.price or Decimal('0.00'),
            # Скидку не применяем: цена из заявки уже итоговая для клиента.
            discount=Decimal('0.00'),
            discount_source=OrderTovar.DISCOUNT_SOURCE_MANUAL,
            position=order_position,
        )

        # BEAUTY-PRINT: файлы макетов «переезжают» к товару
        # (см. комментарий в ветке изделия выше).
        item.files.update(order_tovar=tovar)

        # Строка сайта для этой позиции (товар без просчёта).
        ensure_initial_site_line(item, order_tovar=tovar)

    # --- Доставка отдельной позицией ---
    if delivery_cost > 0:
        order_position += 1
        OrderTovar.objects.create(
            order=order,
            name='Доставка',
            article='',
            quantity=1,
            price=delivery_cost,
            discount=Decimal('0.00'),
            discount_source=OrderTovar.DISCOUNT_SOURCE_MANUAL,
            position=order_position,
        )

    # --- Служебные пометки для менеджера ---
    notes = []
    if client_created:
        notes.append('Клиент создан автоматически из заявки с сайта')
    if missing_proschets:
        notes.append(
            'Просчёты не найдены, добавлены как товары: ' + ', '.join(missing_proschets)
        )

    if notes:
        prefix = (web_order.manager_comment + '\n') if web_order.manager_comment else ''
        web_order.manager_comment = prefix + '\n'.join(notes)

    # --- Помечаем заявку конвертированной ---
    web_order.status = WebOrder.STATUS_CONVERTED
    web_order.converted_order_id = order.id
    web_order.save(update_fields=[
        'status', 'converted_order_id', 'manager_comment', 'updated_at',
    ])

    # Заказ конвертирован — включаем полную синхронизацию с сайтом.
    # Для старых заказов (до этой функции) задание не создаётся.
    enable_order_site_sync(order)

    return order



# ============================================================================
# СТАТУСЫ ДЛЯ САЙТА (bukva-a.ru)
# ============================================================================

# Подписи статусов — те же слова, что клиент видел в Moguta.
# Ключ — короткий код (удобно передавать в JSON и использовать в JS).
# Пять статусов, которые видит клиент в ЛК сайта (согласовано с заказчиком):
# Отменён / В обработке / В работе / В доставке / Выполнен.
# Отдельного «Готов к выдаче» нет: в терминологии Moguta это и есть «Выполнен».
SITE_STATUS_LABELS = {
    'processing': 'В обработке',
    'in_work': 'В работе',
    'delivering': 'В доставке',
    'done': 'Выполнен',
    'cancelled': 'Отменен',
}

# Подписи оплаты — для ЛК сайта.
SITE_PAY_LABELS = {
    'paid': 'Оплачен',
    'awaiting_payment': 'Ожидает оплату',
    'unpaid': 'Не оплачен',
}


def _get_linked_order(web_order):
    """
    Возвращает заказ orders.Order, созданный из этой заявки, или None.

    ЗАЧЕМ ОТДЕЛЬНАЯ ФУНКЦИЯ: заказ нужен и для статуса производства,
    и для статуса оплаты. Обращаться к базе дважды незачем.
    """
    if not web_order.converted_order_id:
        return None

    # is_deleted=False: удалённый заказ не должен влиять на то, что
    # видит клиент на сайте.
    return Order.objects.filter(
        pk=web_order.converted_order_id,
        is_deleted=False,
    ).first()


def get_site_status_code(web_order):
    """
    Считает статус производства для сайта. Возвращает КОД из SITE_STATUS_LABELS.

    ЭТО НЕ ОТДЕЛЬНОЕ ПОЛЕ, А ВЫЧИСЛЕНИЕ — намеренно:
    хранить копию статуса значит рано или поздно получить две разные
    правды. Здесь единственные источники — web_orders.WebOrder (отклонена
    или нет) и orders.Order (статус, наличие доставки, назначен ли курьер).

    ПРАВИЛА (согласованы с заказчиком):
        заявка отклонена                          → Отменен
        заказа ещё нет                            → В обработке
        заказ «Принят»                            → В обработке
        заказ «В работе»                          → В работе
        заказ «Готов», без доставки                → Выполнен
        заказ «Готов», доставка, курьер не назначен → В работе
        заказ «Готов», доставка, курьер назначен    → В доставке
        заказ «Выдан» (передан курьеру)            → Выполнен

    ПРО УПРОЩЕНИЕ: факт вручения клиенту мы не отслеживаем. Считается,
    что «Выдан» = передан курьеру, и для клиента это «Выполнен».
    Так договорились осознанно.
    """
    # --- 1. Заявка удалена ---
    # Менеджер убрал заявку (а с ней и заказ). Для клиента это отмена:
    # иначе он увидит заказ, которого больше нет в производстве.
    if web_order.is_deleted:
        return 'cancelled'

    # --- 2. Отклонённая заявка ---
    # Клиент должен узнать, что заказ не принят, иначе он будет ждать
    # производства, которого не будет.
    if web_order.status == WebOrder.STATUS_REJECTED:
        return 'cancelled'

    order = _get_linked_order(web_order)

    # --- 3. Заказ был, но удалён ---
    # Отличаем от «заказа ещё нет» по converted_order_id: если он заполнен,
    # значит заказ создавали и потом удалили. Для клиента это тоже отмена.
    if order is None and web_order.converted_order_id:
        return 'cancelled'

    # --- 4. Заказа ещё нет ---
    if order is None:
        return 'processing'

    # --- 3. Статусы заказа ---
    if order.status == Order.STATUS_COMPLETED:
        return 'done'

    if order.status == Order.STATUS_READY:
        if order.is_delivery:
            # Готово, но доставка ещё не организована — для клиента работа
            # продолжается. Как только курьер назначен, показываем «В доставке».
            return 'delivering' if order.is_courier_ordered else 'in_work'
        # Самовывоз: изделие готово и ждёт клиента.
        # Для клиента это «Выполнен» — в терминологии Moguta «выполнен»
        # и означает «готов к выдаче». Отдельного статуса не заводим:
        # в ЛК ровно пять значений, согласованных с заказчиком.
        return 'done'

    if order.status == Order.STATUS_IN_PROGRESS:
        return 'in_work'

    # Остался только STATUS_ACCEPTED.
    return 'processing'

CLIENT_LAYOUT_LABELS = {
    WebOrderItem.LAYOUT_NOT_LOADED: 'Не загружен',
    WebOrderItem.LAYOUT_CHECKING: 'На проверке',
    WebOrderItem.LAYOUT_AWAITING_APPROVAL: 'Ожидает вашего утверждения',
    WebOrderItem.LAYOUT_CHECKED: 'Проверен',
    WebOrderItem.LAYOUT_ERRORS: 'Содержит ошибки',
}

MANAGER_LAYOUT_LABELS = {
    WebOrderItem.LAYOUT_NOT_LOADED: 'Не загружен',
    WebOrderItem.LAYOUT_CHECKING: 'На проверке',
    WebOrderItem.LAYOUT_AWAITING_APPROVAL: 'Ожидает утверждения клиентом',
    WebOrderItem.LAYOUT_CHECKED: 'Проверен',
    WebOrderItem.LAYOUT_ERRORS: 'Содержит ошибки',
}


def get_item_layout_status(item):
    """
    Статус макета изделия по актуальным файлам.

    Файлы с пустым status — legacy: если у позиции нет ни одного нового
    статуса, продолжаем показывать прежний ручной status. Как только
    появляется хотя бы один новый статус, старые файлы без статуса
    считаются ожидающими проверки/утверждения.

    Приоритет: ошибки → ожидает утверждения → на проверке → проверен.
    """
    # Внутренние файлы (is_client_visible=False) не влияют на статус,
    # который видит клиент в ЛК.
    files = [f for f in item.files.all() if f.is_client_visible]
    has_new_status = any(f.status for f in files)

    if not has_new_status:
        return item.layout_status or WebOrderItem.LAYOUT_NOT_LOADED

    active = [
        f for f in files
        if f.status not in (WebOrderItemFile.STATUS_REPLACED, WebOrderItemFile.STATUS_DELETED)
    ]
    if not active:
        return WebOrderItem.LAYOUT_NOT_LOADED

    if any(f.status == WebOrderItemFile.STATUS_ERRORS for f in active):
        return WebOrderItem.LAYOUT_ERRORS

    # Пустой статус у legacy-файла считаем ожидающим: для файла менеджера
    # это ожидание утверждения клиентом, для файла клиента — проверка.
    pending = [f for f in active if f.status in ('', WebOrderItemFile.STATUS_PENDING)]
    if any(f.author_kind == WebOrderItemFile.AUTHOR_MANAGER for f in pending):
        return WebOrderItem.LAYOUT_AWAITING_APPROVAL

    if any(f.author_kind == WebOrderItemFile.AUTHOR_CLIENT for f in pending):
        return WebOrderItem.LAYOUT_CHECKING

    if all(
        f.status in (WebOrderItemFile.STATUS_CHECKED, WebOrderItemFile.STATUS_APPROVED)
        for f in active
    ):
        return WebOrderItem.LAYOUT_CHECKED

    return WebOrderItem.LAYOUT_CHECKING


def get_item_layout_label(status, audience='client'):
    labels = MANAGER_LAYOUT_LABELS if audience == 'manager' else CLIENT_LAYOUT_LABELS
    return labels.get(status, 'Не загружен')


def get_order_layout_status(web_order):
    """
    Сводный статус макета по всем позициям заявки.

    Ошибки важнее всего. Затем — ожидание утверждения (чтобы клиент
    заметил действие), затем проверка, и только если все изделия
    проверены — «Проверен». Заменённые версии файлов не учитываются.
    """
    items = list(web_order.items.all())
    if not items:
        return None

    statuses = [get_item_layout_status(item) for item in items]

    if WebOrderItem.LAYOUT_ERRORS in statuses:
        return WebOrderItem.LAYOUT_ERRORS

    if WebOrderItem.LAYOUT_AWAITING_APPROVAL in statuses:
        return WebOrderItem.LAYOUT_AWAITING_APPROVAL

    if WebOrderItem.LAYOUT_CHECKING in statuses:
        return WebOrderItem.LAYOUT_CHECKING

    if all(status == WebOrderItem.LAYOUT_CHECKED for status in statuses):
        return WebOrderItem.LAYOUT_CHECKED

    return WebOrderItem.LAYOUT_NOT_LOADED


_TERMS_MONTHS_GENITIVE = {
    1: 'января',
    2: 'февраля',
    3: 'марта',
    4: 'апреля',
    5: 'мая',
    6: 'июня',
    7: 'июля',
    8: 'августа',
    9: 'сентября',
    10: 'октября',
    11: 'ноября',
    12: 'декабря',
}


def _terms_cutoff_info(moment=None):
    """Дедлайн, до которого действует рассчитанный срок."""
    from datetime import timedelta

    from sroki.models import TermSettings
    from sroki.services import is_working_day, next_working_day

    settings_obj = TermSettings.load()
    local_moment = timezone.localtime(moment or timezone.now())
    cutoff_hour = settings_obj.cutoff_hour

    if is_working_day(local_moment.date()) and local_moment.hour < cutoff_hour:
        cutoff_date = local_moment.date()
    else:
        candidate = local_moment.date()
        if local_moment.hour >= cutoff_hour:
            candidate += timedelta(days=1)
        cutoff_date = candidate if is_working_day(candidate) else next_working_day(candidate)

    today = local_moment.date()
    if cutoff_date == today:
        cutoff_text = 'сегодня до %02d:00' % cutoff_hour
    else:
        cutoff_text = '%d %s до %02d:00' % (
            cutoff_date.day,
            _TERMS_MONTHS_GENITIVE[cutoff_date.month],
            cutoff_hour,
        )

    return {
        'cutoff_date': cutoff_date,
        'cutoff_is_today': cutoff_date == today,
        'cutoff_text': cutoff_text,
    }


def build_web_order_terms_quote(web_order, moment=None):
    """Рассчитывает срок заявки от текущего момента и возвращает дедлайн."""
    from sroki.services import compute_terms

    moment = moment or timezone.now()
    amount = sum(
        (item.total_price or Decimal('0.00') for item in web_order.items.all()),
        Decimal('0.00'),
    )
    delivery_name = (web_order.delivery_name or '').strip()
    is_delivery = bool(delivery_name) and 'самовывоз' not in delivery_name.lower()

    terms = compute_terms(amount, moment=moment, is_delivery=is_delivery)
    terms.update(_terms_cutoff_info(moment))
    return terms


def _web_order_linked_order(web_order):
    return getattr(web_order, 'order', None)


def _web_order_is_paid(web_order):
    order = _web_order_linked_order(web_order)
    return bool(order and not order.is_deleted and order.is_paid)


def _web_order_layout_checked(web_order):
    return get_order_layout_status(web_order) == WebOrderItem.LAYOUT_CHECKED


def _web_order_terms_active(web_order):
    if web_order.status == WebOrder.STATUS_REJECTED:
        return False
    order = _web_order_linked_order(web_order)
    if order is not None and (
        order.is_deleted or order.status in (Order.STATUS_READY, Order.STATUS_COMPLETED)
    ):
        return False
    return True


def _stored_web_order_terms_payload(web_order):
    local_ready = (
        timezone.localtime(web_order.ready_datetime)
        if web_order.ready_datetime else None
    )
    delivery_shown = _web_order_delivery_terms_shown(web_order)
    return {
        'ready_at': local_ready.isoformat() if local_ready else None,
        'ready_date': local_ready.date().isoformat() if local_ready else None,
        'ready_days': web_order.ready_days,
        'delivery_date': (
            web_order.delivery_date.isoformat()
            if web_order.delivery_date else None
        ),
        'window_from': web_order.delivery_window_from,
        'window_to': web_order.delivery_window_to,
        'confirmed': bool(
            web_order.delivery_date_confirmed
            if delivery_shown else web_order.ready_confirmed
        ),
        'ready_confirmed': bool(web_order.ready_confirmed),
        'delivery_date_confirmed': bool(web_order.delivery_date_confirmed),
        'source': web_order.terms_source or '',
        'cutoff_text': '',
    }


def _computed_web_order_terms_payload(terms, confirmed, cutoff_text, source):
    return {
        'ready_at': terms['ready_at'].isoformat() if terms.get('ready_at') else None,
        'ready_date': terms['ready_date'].isoformat() if terms.get('ready_date') else None,
        'ready_days': terms.get('days'),
        'delivery_date': (
            terms['delivery_date'].isoformat()
            if terms.get('delivery_date') else None
        ),
        'window_from': terms.get('delivery_from'),
        'window_to': terms.get('delivery_to'),
        'confirmed': bool(confirmed),
        'source': source or '',
        'cutoff_text': cutoff_text or '',
    }


def get_web_order_display_terms(web_order, moment=None):
    """
    Сроки для отображения в ЛК сайта.

    Пока макет не проверен или заказ не оплачен, дата рассчитывается от
    текущего момента и сопровождается дедлайном. Если менеджер подтвердил
    срок, показываем сохранённые значения без пересчёта.
    """
    # Если сайт показывает срок доставки, берём именно ручную дату
    # доставки и её подтверждение. Иначе подтверждение готовности
    # ошибочно выглядело бы как подтверждение доставки.
    if _web_order_delivery_terms_shown(web_order):
        payload = _stored_web_order_terms_payload(web_order)
        payload['confirmed'] = bool(web_order.delivery_date_confirmed)
        payload['cutoff_text'] = ''
        return payload

    if web_order.ready_confirmed:
        return _stored_web_order_terms_payload(web_order)

    if not _web_order_terms_active(web_order):
        return _stored_web_order_terms_payload(web_order)

    # Если оба условия уже выполнены, срок должен быть зафиксирован
    # событием оплаты/утверждения. Для старых заказов, где событие не
    # сохранилось, показываем последний сохранённый срок как финальный.
    if _web_order_layout_checked(web_order) and _web_order_is_paid(web_order):
        payload = _stored_web_order_terms_payload(web_order)
        payload['confirmed'] = True
        payload['cutoff_text'] = ''
        return payload

    terms = build_web_order_terms_quote(web_order, moment)
    return _computed_web_order_terms_payload(
        terms,
        confirmed=False,
        cutoff_text=terms.get('cutoff_text', ''),
        source=web_order.terms_source or 'site',
    )


def _apply_web_order_terms(
    web_order,
    terms,
    confirmed,
    source,
    now,
    update_delivery=True,
):
    order = _web_order_linked_order(web_order)
    ready_at = terms['ready_at']
    ready_days = terms['days']

    web_values = {
        'ready_datetime': ready_at,
        'ready_days': ready_days,
        'ready_confirmed': bool(confirmed),
        'ready_confirmed_at': now if confirmed else None,
        'ready_confirmed_by': None,
        'terms_source': source,
        'terms_updated_at': now,
    }

    # Дату и окно доставки обновляем только когда изменилась готовность
    # (тогда доставка идёт следующим рабочим днём). Если готовность
    # прежняя, ручной выбор доставки сохраняется.
    delivery_date_changed = False
    if update_delivery:
        delivery_date_changed = (
            web_order.delivery_date != terms['delivery_date']
        )
        web_values.update({
            'delivery_date': terms['delivery_date'],
            'delivery_window_from': terms['delivery_from'],
            'delivery_window_to': terms['delivery_to'],
        })

    compare_fields = [
        field for field in web_values
        if field != 'terms_updated_at'
    ]
    web_changed = any(
        getattr(web_order, field) != web_values[field]
        for field in compare_fields
    )
    order_changed = False

    if order is not None:
        order_changed = any(
            getattr(order, field) != web_values[field]
            for field in compare_fields
        )

    if not web_changed and not order_changed:
        return False

    for field, value in web_values.items():
        setattr(web_order, field, value)
    if delivery_date_changed:
        web_order.delivery_date_confirmed = False
    if web_changed:
        web_update_fields = list(web_values.keys())
        if delivery_date_changed:
            web_update_fields.append('delivery_date_confirmed')
        web_order.save(update_fields=web_update_fields)

    if order is not None:
        for field, value in web_values.items():
            setattr(order, field, value)
        if order_changed:
            order.save(update_fields=list(web_values.keys()))

    return True


def recalculate_web_order_terms(
    web_order,
    moment=None,
    source='site',
    freeze_if_ready=True,
):
    """
    Пересчитывает срок заявки от текущего момента, если он не подтверждён.

    Если макет проверен и заказ оплачен, срок фиксируется (confirmed=True)
    на моменте этого пересчёта. Подтверждённый менеджером срок не меняется.

    Если пересчёт изменил дату готовности, дата доставки сдвигается на
    следующий рабочий день. Если дата готовности осталась прежней, дата
    и окно доставки не трогаются — ручной выбор менеджера сохраняется.
    """
    if web_order.ready_confirmed:
        return False
    if not _web_order_terms_active(web_order):
        return False

    moment = moment or timezone.now()
    terms = build_web_order_terms_quote(web_order, moment)
    ready_changed = web_order.ready_datetime != terms['ready_at']
    should_freeze = bool(
        freeze_if_ready
        and _web_order_layout_checked(web_order)
        and _web_order_is_paid(web_order)
    )
    return _apply_web_order_terms(
        web_order,
        terms,
        confirmed=should_freeze,
        source=source,
        now=moment,
        update_delivery=ready_changed,
    )


def freeze_web_order_terms_if_ready(web_order, moment=None):
    """Фиксирует срок, когда выполнены оба условия, не пересчитывая его иначе."""
    if web_order.ready_confirmed or not _web_order_terms_active(web_order):
        return False
    if not (
        _web_order_layout_checked(web_order)
        and _web_order_is_paid(web_order)
    ):
        return False

    moment = moment or timezone.now()
    terms = build_web_order_terms_quote(web_order, moment)
    ready_changed = web_order.ready_datetime != terms['ready_at']
    return _apply_web_order_terms(
        web_order,
        terms,
        confirmed=True,
        source='site',
        now=moment,
        update_delivery=ready_changed,
    )


def freeze_web_order_terms_if_ready_by_id(web_order_id):
    if not web_order_id:
        return False
    web_order = WebOrder.objects.filter(pk=web_order_id, is_deleted=False).first()
    if web_order is None:
        return False
    return freeze_web_order_terms_if_ready(web_order)


def sync_web_order_terms_to_linked_order(web_order):
    """Переносит сроки заявки в заказ (для карточки /orders/)."""
    order = _web_order_linked_order(web_order)
    if order is None:
        return False

    fields = {
        'ready_datetime': web_order.ready_datetime,
        'ready_days': web_order.ready_days,
        'delivery_date': web_order.delivery_date,
        'delivery_window_from': web_order.delivery_window_from,
        'delivery_window_to': web_order.delivery_window_to,
        'ready_confirmed': web_order.ready_confirmed,
        'ready_confirmed_at': web_order.ready_confirmed_at,
        'ready_confirmed_by': web_order.ready_confirmed_by,
        'terms_source': web_order.terms_source,
        'terms_updated_at': web_order.terms_updated_at,
    }
    changed = [
        field for field, value in fields.items()
        if getattr(order, field) != value
    ]
    if not changed:
        return False
    for field in changed:
        setattr(order, field, fields[field])
    order.save(update_fields=changed)
    return True


def client_can_comment_file(file_obj):
    """Может ли клиент добавлять/удалять комментарии к файлу."""
    if not file_obj.is_client_visible or not file_obj.is_active:
        return False

    if file_obj.status in (WebOrderItemFile.STATUS_CHECKED, WebOrderItemFile.STATUS_APPROVED):
        return False

    if not file_obj.status:
        item_files = [
            f for f in file_obj.item.files.all()
            if f.is_client_visible
        ]
        # Legacy-позиция: прежний ручной статус «Проверен» уже финальный.
        if not any(f.status for f in item_files):
            if file_obj.item.layout_status == WebOrderItem.LAYOUT_CHECKED:
                return False

    return True


def client_can_approve_file(file_obj):
    """Может ли клиент утвердить файл типографии."""
    return (
        file_obj.is_client_visible
        and file_obj.is_active
        and file_obj.author_kind == WebOrderItemFile.AUTHOR_MANAGER
        and file_obj.status == WebOrderItemFile.STATUS_PENDING
    )


def client_can_delete_file(file_obj):
    """Может ли клиент мягко удалить свой файл до финального статуса."""
    if not file_obj.is_client_visible or not file_obj.is_active:
        return False
    if file_obj.author_kind != WebOrderItemFile.AUTHOR_CLIENT:
        return False
    if file_obj.status in (WebOrderItemFile.STATUS_CHECKED, WebOrderItemFile.STATUS_APPROVED):
        return False

    if not file_obj.status:
        item_files = [
            f for f in file_obj.item.files.all()
            if f.is_client_visible
        ]
        # Legacy-позиция: прежний ручной статус «Проверен» уже финальный.
        if not any(f.status for f in item_files):
            if file_obj.item.layout_status == WebOrderItem.LAYOUT_CHECKED:
                return False

    return True


def set_file_status(file_obj, status, actor_kind, user=None):
    """
    Меняет статус файла с проверкой допустимых значений.

    Клиенту разрешено только утвердить файл типографии. Менеджер может
    менять статусы и после финального, в том числе вернуть утверждение.
    """
    if file_obj.status in (
        WebOrderItemFile.STATUS_REPLACED,
        WebOrderItemFile.STATUS_DELETED,
    ):
        raise ValueError('Файл удалён или заменён — статус изменить нельзя')

    allowed = {
        WebOrderItemFile.AUTHOR_CLIENT: {
            WebOrderItemFile.STATUS_PENDING,
            WebOrderItemFile.STATUS_CHECKED,
            WebOrderItemFile.STATUS_ERRORS,
        },
        WebOrderItemFile.AUTHOR_MANAGER: {
            WebOrderItemFile.STATUS_PENDING,
            WebOrderItemFile.STATUS_APPROVED,
        },
    }[file_obj.author_kind]

    if status not in allowed:
        raise ValueError('Недопустимый статус для этого файла')

    now = timezone.now()
    fields = ['status', 'status_updated_at', 'status_updated_by_kind', 'status_updated_by']

    file_obj.status = status
    file_obj.status_updated_at = now
    file_obj.status_updated_by_kind = actor_kind
    file_obj.status_updated_by = user if actor_kind == WebOrderItemFile.AUTHOR_MANAGER else None

    if status == WebOrderItemFile.STATUS_APPROVED:
        file_obj.approved_at = now
        file_obj.approved_by_kind = actor_kind
        file_obj.approved_by = user if actor_kind == WebOrderItemFile.AUTHOR_MANAGER else None
        fields += ['approved_at', 'approved_by_kind', 'approved_by']

    file_obj.save(update_fields=fields)
    return file_obj

def get_site_status_payload(web_order):
    """
    Собирает всё, что нужно отдать сайту по одной заявке.

    Возвращает словарь:
        {
            'status': 'in_work',          # код статуса производства
            'status_label': 'В работе',   # готовая подпись для ЛК
            'pay': 'unpaid',              # paid / awaiting_payment / unpaid
            'pay_label': 'Не оплачен',
            'layout': 'checked',          # код статуса макета
            'layout_label': 'Проверен',
            'pay_link': 'https://...',    # может быть пустым
            'invoice_url': 'https://...', # может быть пустым
            'order_number': 'ORD-77',     # номер в ИС (для отладки)
            'moguta_number': 'M-01060',
            'customer_type': 'yur',       # тип плательщика из заявки
            'requisites': 'ИНН ...',      # реквизиты юрлица из заявки
            'company_name': 'ООО ...',    # название организации
        }

    Оплата: факт оплаты берётся из orders.Order.is_paid. Если заказ не
    оплачен, но в SiteOrderStatus уже есть ссылка на оплату или счёт,
    статус — «Ожидает оплату». Иначе — «Не оплачен».

    ЗАЧЕМ customer_type И requisites:
    На сайте личный кабинет показывает модалку смены способа оплаты и
    фильтрует список способов по типу плательщика. Раньше тип определялся
    по заполненности доп. поля «Реквизиты» (op_fields[2]) — и для заказов,
    где реквизиты ушли в yur_info, а не в доп. поле, получалось «физ. лицо».
    Из-за этого в списке не было «Оплаты по счёту», и текущий способ
    оплаты не подсвечивался.

    Здесь тип плательщика берётся из самой заявки — он приходит с сайта
    из $_POST['customer'] и сохраняется без домыслов. Значения совпадают
    с тем, что ждёт JS сайта: 'fiz' и 'yur'.
    """
    order = _get_linked_order(web_order)

    status_code = get_site_status_code(web_order)

    # Макет, ссылка и счёт живут в SiteOrderStatus.
    # Записи может не быть (например, заявка пришла до появления этой
    # модели) — тогда отдаём значения по умолчанию, а не падаем.
    site_status = SiteOrderStatus.objects.filter(web_order=web_order).first()

    if site_status is not None:
        pay_link = site_status.pay_link or ''
        # Вместо прямой ссылки на /media/ — подписанная, с ограниченным
        # сроком. Прежняя ссылка была относительной («/media/…»), поэтому
        # на домене сайта она вообще не работала, а файл при этом был
        # открыт по прямому адресу на ИС.
        from .upload_tokens import make_invoice_token

        invoice_url = '%s/web-orders/invoices/%d/download/?token=%s' % (
            getattr(settings, 'WEB_ORDER_PUBLIC_BASE_URL', 'https://beauty-print.ru'),
            site_status.id,
            make_invoice_token(site_status.id),
        ) if site_status.invoice_file else ''
    else:
        pay_link = ''
        invoice_url = ''

    # Оплата: факт оплаты — из заказа, а выданная ссылка или счёт
    # означают, что оплата ожидается. Факт оплаты всегда приоритетнее.
    if order and order.is_paid:
        pay_code = 'paid'
    elif site_status is not None and (
        (site_status.pay_link or '').strip() or site_status.invoice_file
    ):
        pay_code = 'awaiting_payment'
    else:
        pay_code = 'unpaid'

    # Статус макета считаем по ПОЗИЦИЯМ: у каждой позиции свой макет
    # и своя проверка. Общий статус заявки — производная от них.
    # Если позиций нет (старая заявка), падаем на значение из
    # SiteOrderStatus — так поведение не ухудшается.
    layout_code = get_order_layout_status(web_order)

    if layout_code is None:
        if site_status is not None:
            layout_code = site_status.layout_status
        else:
            layout_code = SiteOrderStatus.LAYOUT_NOT_LOADED

    LAYOUT_LABELS = dict(WebOrderItem.LAYOUT_STATUS_CHOICES)
    layout_label = LAYOUT_LABELS.get(layout_code, 'Не загружен')

    return {
        'status': status_code,
        'status_label': SITE_STATUS_LABELS.get(status_code, ''),
        'pay': pay_code,
        'pay_label': SITE_PAY_LABELS.get(pay_code, ''),
        'layout': layout_code,
        'layout_label': layout_label,
        'pay_link': pay_link,
        'invoice_url': invoice_url,
        'terms': get_web_order_display_terms(web_order),
        'order_number': order.number if order else '',
        'moguta_number': web_order.moguta_order_number or '',
        # Тип плательщика и реквизиты — для модалки смены оплаты в ЛК.
        # Показываем ровно то, что клиент выбрал при оформлении: если он
        # указал юрлицо, ЛК должен открыть модалку с юрлицом, а не гадать
        # по заполненности полей.
        'customer_type': web_order.customer_type or WebOrder.CUSTOMER_FIZ,
        'requisites': web_order.requisites or '',
        'company_name': web_order.company_name or '',
        # Подтверждена ли стоимость доставки менеджером в /web-orders/.
        # ЛК берёт это значение и убирает пометку «(предварительно, если
        # доставка в пределах МКАД)». ИС — источник истины, поэтому писать
        # что-либо в доп. поля Moguta больше не нужно.
        'delivery_confirmed': bool(web_order.delivery_confirmed),
    }


def _composition_text(value):
    """Нормализованное название для сопоставления позиций заявки и заказа."""
    return (value or '').strip().casefold()


def _composition_item_map(linked_order, web_order, products, tovary):
    """
    Сопоставляет изделия и товары заказа с позициями заявки (WebOrderItem).

    Нужно для сохранения блока работы с макетами под каждой позицией.
    Основные источники соответствия:
      1. SiteOrderLine — штатная связь после конвертации;
      2. WebOrderItemFile.order_product / order_tovar — если строка сайта
         не успела появиться у старого заказа;
      3. запасное сопоставление по артикулу/названию для старых заказов,
         конвертированных до появления SiteOrderLine.
    """
    items = list(web_order.items.all())
    items_by_id = {item.pk: item for item in items}
    mapping = {}

    for line in SiteOrderLine.objects.filter(order=linked_order).select_related('web_order_item'):
        item = line.web_order_item
        if item is None:
            continue
        if line.product_id:
            mapping[('product', line.product_id)] = item
        elif line.order_tovar_id:
            mapping[('tovar', line.order_tovar_id)] = item

    product_ids = [product.pk for product in products]
    tovar_ids = [tovar.pk for tovar in tovary]
    if product_ids or tovar_ids:
        file_filter = Q()
        if product_ids:
            file_filter |= Q(order_product_id__in=product_ids)
        if tovar_ids:
            file_filter |= Q(order_tovar_id__in=tovar_ids)

        file_links = (
            WebOrderItemFile.objects
            .filter(file_filter, item__web_order=web_order)
            .values_list('item_id', 'order_product_id', 'order_tovar_id')
        )
        for item_id, product_id, tovar_id in file_links:
            item = items_by_id.get(item_id)
            if item is None:
                continue
            if product_id and ('product', product_id) not in mapping:
                mapping[('product', product_id)] = item
            if tovar_id and ('tovar', tovar_id) not in mapping:
                mapping[('tovar', tovar_id)] = item

    # Старые заказы могли быть конвертированы до появления SiteOrderLine.
    # Для них добираем соответствие по коду/названию, не занимая одну
    # позицию заявки дважды.
    used_item_ids = {item.pk for item in mapping.values() if item is not None}

    def take_unused_item(predicate):
        for item in items:
            if item.pk in used_item_ids:
                continue
            if predicate(item):
                used_item_ids.add(item.pk)
                return item
        return None

    for product in products:
        key = ('product', product.pk)
        if key in mapping:
            continue

        code = ''
        if product.source_proschet_id:
            code = (product.source_proschet.number or '').strip()
        item = None
        if code:
            item = take_unused_item(
                lambda candidate, code=code: (candidate.code or '').strip() == code
            )
        if item is None:
            title = _composition_text(product.title)
            item = take_unused_item(
                lambda candidate, title=title: _composition_text(candidate.name) == title
            )
        if item is not None:
            mapping[key] = item

    for tovar in tovary:
        key = ('tovar', tovar.pk)
        if key in mapping:
            continue

        article = (tovar.article or '').strip()
        item = None
        if article:
            item = take_unused_item(
                lambda candidate, article=article: (candidate.code or '').strip() == article
            )
        if item is None:
            name = _composition_text(tovar.name)
            item = take_unused_item(
                lambda candidate, name=name: _composition_text(candidate.name) == name
            )
        if item is not None:
            mapping[key] = item

    return mapping


def build_web_order_composition(web_order):
    """
    Готовит состав заявки для страницы /web-orders/.

    Для сконвертированной заявки берём реальные изделия и товары связанного
    заказа. Для новой — группируем позиции заявки: PR-просчёты в «Изделия»,
    остальные в «Товары». Для изделий из просчёта берём тираж и название
    просчёта, чтобы карточка выглядела как на /orders/ ещё до конвертации.
    """
    product_entries = []
    tovar_entries = []
    linked_order = None
    if web_order.converted_order_id:
        linked_order = (
            Order.objects
            .filter(pk=web_order.converted_order_id, is_deleted=False)
            .select_related('client')
            .first()
        )

    if linked_order is not None:
        products = list(
            linked_order.products
            .filter(is_deleted=False)
            .select_related('source_proschet')
            .order_by('position', 'id')
        )
        tovary = list(
            linked_order.tovary
            .filter(is_deleted=False)
            .exclude(name='Доставка')
            .order_by('position', 'id')
        )
        item_map = _composition_item_map(linked_order, web_order, products, tovary)

        for index, product in enumerate(products, 1):
            item = item_map.get(('product', product.pk))
            code = (item.code if item is not None else '') or ''
            if not code and product.source_proschet_id:
                code = (product.source_proschet.number or '').strip()

            discount_class = ''
            if product.frozen_discount is not None:
                if linked_order.client_id and product.frozen_discount == linked_order.client.discount:
                    discount_class = 'client'
                else:
                    discount_class = 'manual'

            product_entries.append({
                'kind': 'product',
                'number': index,
                'title': product.title,
                'code': code,
                'properties': product.properties,
                'unit_price': product.unit_price,
                'quantity': product.circulation,
                'discount': product.frozen_discount,
                'discount_class': discount_class,
                'total_price': product.total_price,
                'item': item,
            })

        for index, tovar in enumerate(tovary, len(products) + 1):
            item = item_map.get(('tovar', tovar.pk))
            tovar_entries.append({
                'kind': 'tovar',
                'number': index,
                'name': tovar.name,
                'article': tovar.article,
                'properties': tovar.properties,
                'price': tovar.price,
                'quantity': tovar.quantity,
                'discount': tovar.discount,
                'discount_class': (
                    'client'
                    if tovar.discount_source == OrderTovar.DISCOUNT_SOURCE_CLIENT
                    else 'manual'
                ),
                'total_price': tovar.total_price,
                'item': item,
            })

        return product_entries, tovar_entries

    # Новая заявка: реальных Product/OrderTovar ещё нет.
    items = list(web_order.items.all())
    pr_codes = {
        (item.code or '').strip()
        for item in items
        if (item.code or '').upper().startswith('PR-')
    }
    proschetsy = {}
    if pr_codes:
        proschetsy = {
            proschet.number: proschet
            for proschet in Proschet.objects.filter(number__in=pr_codes, is_deleted=False)
        }

    new_products = []
    new_tovary = []
    for item in items:
        code = (item.code or '').strip()
        proschet = proschetsy.get(code) if code else None
        if proschet is not None:
            new_products.append((item, proschet))
        else:
            new_tovary.append(item)

    for index, (item, proschet) in enumerate(new_products, 1):
        quantity = proschet.circulation or item.count or 1
        total = item.total_price
        if total is None:
            total = (item.price or Decimal('0.00')) * (item.count or 0)
        unit_price = (total / quantity).quantize(Decimal('0.01')) if quantity else Decimal('0.00')
        properties = item.properties or proschet.properties

        product_entries.append({
            'kind': 'product',
            'number': index,
            'title': proschet.title or item.name,
            'code': code,
            'properties': properties,
            'unit_price': unit_price,
            'quantity': quantity,
            'discount': None,
            'discount_class': '',
            'total_price': total,
            'item': item,
        })

    for index, item in enumerate(new_tovary, len(product_entries) + 1):
        tovar_entries.append({
            'kind': 'tovar',
            'number': index,
            'name': item.name,
            'article': item.code,
            'properties': item.properties,
            'price': item.price,
            'quantity': item.count,
            'discount': None,
            'discount_class': '',
            'total_price': item.total_price,
            'item': item,
        })

    return product_entries, tovar_entries