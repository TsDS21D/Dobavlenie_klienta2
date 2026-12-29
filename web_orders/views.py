"""
Представления (views) приложения "web_orders" (Входящие заявки с сайта).
На этом шаге — один эндпоинт: приём POST-запроса от Moguta с данными заказа.
"""
import hmac
import json
import logging
import os
import uuid
from decimal import Decimal, InvalidOperation

from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.http import FileResponse, HttpResponse, JsonResponse
from django.conf import settings
from django.shortcuts import render, get_object_or_404
from django.views.decorators.http import require_POST
from django.views.decorators.csrf import csrf_exempt
# Авторизация: доступ к заявкам с сайта — только для сотрудников.
# login_url тот же, что в остальных разделах ИС (см. proschety, orders).
from django.contrib.auth.decorators import login_required
from django.utils import timezone
from .models import (
    WebOrder,
    WebOrderItem,
    SiteOrderStatus,
    WebOrderItemFile,
    WebOrderItemFileComment,
    OrderNumberAllocation,
)
from .services import (
    build_web_order_composition,
    client_can_approve_file,
    client_can_comment_file,
    client_can_delete_file,
    convert_web_order_to_order,
    get_item_layout_label,
    get_site_status_payload,
    recalculate_web_order_terms,
    set_file_status,
    site_payment_name_to_order_method,
)
from sroki.services import compute_terms

logger = logging.getLogger(__name__)


def _preview_base_url():
    return getattr(
        settings, 'WEB_ORDER_PUBLIC_BASE_URL', 'https://beauty-print.ru'
    ).rstrip('/')


def _mark_client_file_attention(web_order):
    """
    Отмечает клиентские файлы, которые ждут действия менеджера.

    Файл подсвечивается, если:
        - его загрузил клиент;
        - он активен и его статус пустой или «На проверке»;
        - после его загрузки в этой же позиции не было действия менеджера:
          смены статуса любого файла, комментария к любому файлу, загрузки
          нового файла (включая правку).

    Действие менеджера по любой позиции снимает рамку со всех клиентских
    файлов этой позиции, которые были загружены до него. Новый клиентский
    файл, загруженный позже, снова получает рамку.
    """
    for item in web_order.items.all():
        files = list(item.files.all())

        last_manager_action = None
        for file_obj in files:
            candidates = []

            if file_obj.author_kind == WebOrderItemFile.AUTHOR_MANAGER:
                candidates.append(file_obj.created_at)

            if (
                file_obj.status_updated_by_kind == WebOrderItemFile.AUTHOR_MANAGER
                and file_obj.status_updated_at
            ):
                candidates.append(file_obj.status_updated_at)

            for comment in file_obj.comments.all():
                if comment.author_kind == WebOrderItemFileComment.AUTHOR_MANAGER:
                    candidates.append(comment.created_at)

            for candidate in candidates:
                if candidate and (
                    last_manager_action is None or candidate > last_manager_action
                ):
                    last_manager_action = candidate

        for file_obj in files:
            file_obj.needs_manager_attention = (
                file_obj.author_kind == WebOrderItemFile.AUTHOR_CLIENT
                and file_obj.is_active
                and file_obj.status in ('', WebOrderItemFile.STATUS_PENDING)
                and (
                    last_manager_action is None
                    or file_obj.created_at > last_manager_action
                )
            )


def _item_preview_url(file_obj):
    """Подписанная ссылка на превью файла позиции (или пустая строка)."""
    if not file_obj.preview:
        return ''
    from .upload_tokens import make_download_token

    token = make_download_token(file_obj.id)
    return '%s/web-orders/files/%d/preview/?token=%s' % (
        _preview_base_url(), file_obj.id, token,
    )


def _pending_preview_url(pending):
    """Подписанная ссылка на превью файла до оформления заказа."""
    if not pending.preview:
        return ''
    from .upload_tokens import make_pending_preview_token

    token = make_pending_preview_token(pending.id)
    return '%s/web-orders/files/pending/%d/preview/?token=%s' % (
        _preview_base_url(), pending.id, token,
    )


def _pending_file_payload(pending):
    """Ответ по pending-файлу: одинаковый для старой и чанковой загрузки."""
    return {
        'success': True,
        'id': pending.id,
        'display_name': pending.display_name,
        'display_size': pending.display_size,
        'preview_url': _pending_preview_url(pending),
        'preview_pending': bool(pending.preview_pending),
        'kind': pending.kind,
        'kind_display': pending.get_kind_display(),
        'comment': pending.comment,
        'line_uid': pending.line_uid,
    }


def _to_decimal(value):
    """
    Безопасно превращает значение из JSON в Decimal.

    ЗАЧЕМ ЭТО НУЖНО:
    Moguta в разных местах присылает числа по-разному: то числом (500),
    то строкой ("500"), то пустой строкой (""), то null. Прямое
    Decimal(str(value)) на null и на "" бросает исключение и роняет
    создание всей заявки в 500. Здесь любое нераспознанное значение
    превращается в 0.00 — заявка сохранится, менеджер поправит руками.

    Дополнительно убираем пробелы (разделитель тысяч "1 030") и
    заменяем запятую на точку ("1030,50") — на случай, если значение
    когда-нибудь придёт из другого источника, а не из PHP.
    """
    if value is None or value == '':
        return Decimal('0.00')
    try:
        return Decimal(str(value).replace(' ', '').replace(',', '.'))
    except (InvalidOperation, ValueError, TypeError):
        return Decimal('0.00')


def _to_int(value, default=1):
    """
    Безопасно превращает значение в целое число.

    ЗАЧЕМ ЭТО НУЖНО:
    int('1.0') в Python падает с ValueError, а JSON может легко принести
    "1.0" вместо 1. Поэтому сначала приводим к float, потом к int.
    Если значение вообще не число — возвращаем default (по умолчанию 1,
    потому что позиция заказа с количеством 0 бессмысленна).
    """
    try:
        return int(float(str(value).replace(',', '.')))
    except (TypeError, ValueError):
        return default

def _attach_pending_files(item, cart_token, file_ids, line_uid=''):
    """
    Прикрепляет к позиции заявки файлы, загруженные клиентом ДО оформления.

    Аргументы:
        item       — только что созданная позиция WebOrderItem;
        cart_token — токен корзины из заявки (обязателен);
        file_ids   — список ID промежуточных файлов из позиции заявки.

    Возвращает количество прикреплённых файлов.

    ПОЧЕМУ ПРОВЕРЯЕМ cart_token:
        ID файлов приходят с сайта, но полагаться на них одним нельзя:
        подставив чужой ID, можно было бы «пришить» чужой макет к своей
        заявке. Поэтому берём только те промежуточные файлы, что относятся
        к этой же корзине.

    ПОЧЕМУ НЕ КОПИРУЕМ ФАЙЛ:
        запись WebOrderItemFile получает то же имя в хранилище
        (media/web_orders/pending/…). Физическое копирование 500 МБ
        съело бы диск и время; перенос записи в базе — мгновенный.
    """
    from .models import WebOrderPendingFile

    if not cart_token:
        return 0

    # Без ключа нужен хотя бы список id, иначе привязывать нечего.
    if not line_uid and (not file_ids or not isinstance(file_ids, list)):
        return 0

    # ===== Два способа выбрать файлы =====
    # 1) По line_uid — основной: ключ строки корзины однозначно указывает
    #    на позицию, даже если состав заказа потом менялся.
    # 2) По списку id — запасной, для случаев, когда ключа нет
    #    (старые заказы, клиент загрузил файл до появления ключа).
    line_uid = (line_uid or '').strip()[:64]

    if line_uid:
        pending_files = WebOrderPendingFile.objects.filter(
            cart_token=cart_token,
            line_uid=line_uid,
        )
    else:
        # Приводим ID к числам, мусор пропускаем.
        ids = []
        for raw_id in file_ids or []:
            try:
                ids.append(int(raw_id))
            except (TypeError, ValueError):
                continue

        if not ids:
            return 0

        pending_files = WebOrderPendingFile.objects.filter(
            id__in=ids,
            cart_token=cart_token,
        )

    attached = 0

    for pending in pending_files:
        file_obj = WebOrderItemFile(
            item=item,
            link_url=pending.link_url,
            comment=pending.comment,
            kind=pending.kind,
            # Файл загрузил клиент — так и помечаем.
            author_kind=WebOrderItemFile.AUTHOR_CLIENT,
            status=WebOrderItemFile.STATUS_PENDING,
            is_client_visible=True,
            original_name=pending.original_name,
            size=pending.size,
            content_type=pending.content_type,
        )

        if pending.file:
            # Переносим ссылку на файл в хранилище, не копируя байты.
            file_obj.file.name = pending.file.name

        if pending.preview:
            # Превью тоже переносим ссылкой, без повторной генерации.
            file_obj.preview.name = pending.preview.name
            file_obj.preview_pending = False
            file_obj.preview_attempts = pending.preview_attempts
        else:
            # Превью ещё строится или не получилось — позиция
            # продолжит очередь, уже как item-файл.
            file_obj.preview_pending = pending.preview_pending
            file_obj.preview_attempts = pending.preview_attempts

        file_obj.save()
        _move_file_comment_to_thread(
            file_obj,
            WebOrderItemFile.AUTHOR_CLIENT,
            is_client_visible=True,
        )
        pending.delete()
        attached += 1

        # Клиент загрузил макет — позиция ждёт проверки.
        item.mark_layout_checking()

    return attached

def _to_json(value):
    """
    Проверяет, что значение годится для JSONField.

    ЗАЧЕМ: JSONField принимает dict и list, но если с сайта вдруг придёт
    op_fields строкой, числом или булевым — Django попытается это
    сериализовать и может уронить создание заявки. Такое поле нам нужно
    как справочник значений, поэтому всё, что не словарь и не список,
    считаем отсутствующим (None).
    """
    if isinstance(value, (dict, list)):
        return value
    return None



def _send_web_order_event(event_type, web_order, request, extra=None, actor_name=None):
    """
    Рассылает событие об изменении заявки во все открытые вкладки /web-orders/.

    ЗАЧЕМ: без этого менеджер видит новую заявку только после F5.
    Событие получает WebOrdersConsumer (web_orders/consumers.py) и
    пересылает всем подписанным вкладкам.

    event_type: 'created' | 'updated' | 'converted' | 'file_added'

    ПРО actor_tab_id:
    Session_key в Django общий на все вкладки браузера, поэтому по нему
    нельзя отличить «своё действие в этой вкладке» от «своё действие
    в соседней». Клиент шлёт заголовок X-Tab-Id (его ставит tab_id.js —
    он подключается в orders/base.html, а наша страница её наследует).
    Мы пробрасываем его в событие, клиент сравнивает со своим tab_id
    и не показывает тост о собственном действии.

    ПОЧЕМУ ВСЁ ОБЁРНУТО В try/except:
    канальный слой живёт в Redis. Если он недоступен, приём заявки
    с сайта не должен падать из-за этого — заявка важнее уведомления.
    """
    channel_layer = get_channel_layer()

    # Канальный слой не настроен (например, тестовый запуск без Redis) —
    # молча выходим: заявка сохранится, просто вкладки не обновятся сами.
    if channel_layer is None:
        return

    try:
        # Имя того, кто выполнил действие, — для текста уведомления
        # («Дима удалил заявку 10008»). Берём из профиля Django:
        # сначала имя и фамилия, затем логин. Если действие пришло
        # не от пользователя (запрос с сайта или из API) — пусто,
        # и клиент подставит «Клиент» или «Сайт».
        actor_username = ''
        if getattr(request, 'user', None) and request.user.is_authenticated:
            actor_username = request.user.get_full_name() or request.user.username

        # Действие клиента с сайта: имя передаёт вызывающий код.
        if actor_name:
            actor_username = actor_name

        payload = {
            'type': 'web_order_event',   # метод-обработчик в консьюмере
            'event': event_type,
            # Уникальный идентификатор именно этого события. По нему
            # интерфейс отличает повторную доставку от нового действия
            # клиента в том же заказе (например, два одинаковых файла).
            'event_id': uuid.uuid4().hex,
            'web_order_id': web_order.id,
            'number': web_order.moguta_order_number or '',
            'actor_tab_id': request.headers.get('X-Tab-Id', ''),
            'actor_username': actor_username,
            # Действие пришло с сайта, а не от сотрудника ИС. Нужно, чтобы
            # интерфейс мог выделить такие уведомления оранжевым и
            # схлопывать их по номеру заявки.
            'client_action': actor_name == 'Клиент',
        }

        # Дополнительные поля события (например, имя файла при загрузке
        # клиентом). Без них клиентский код не знает, что именно пришло.
        if extra:
            payload.update(extra)

        async_to_sync(channel_layer.group_send)(
            'web_orders_list',
            payload,
        )
    except Exception:
        # Redis недоступен, соединение оборвалось и т.п. Не роняем
        # основной сценарий (создание/конвертацию заявки) из-за этого.
        pass


def _move_file_comment_to_thread(file_obj, author_kind, author=None, is_client_visible=True):
    """Переносит комментарий, оставленный при загрузке, в переписку файла.

    Новые загрузки должны попадать в пофайловый диалог, чтобы клиент мог
    удалить свой комментарий до финального статуса. Старые file.comment
    остаются как есть (legacy).
    """
    text = (file_obj.comment or '').strip()
    if not text:
        return
    WebOrderItemFileComment.objects.create(
        file=file_obj,
        text=text,
        author_kind=author_kind,
        author=author if author_kind == WebOrderItemFile.AUTHOR_MANAGER else None,
        is_client_visible=is_client_visible,
    )
    file_obj.comment = ''
    file_obj.save(update_fields=['comment'])


def _send_file_event(event_type, file_obj, request, extra=None, actor_name=None):
    """Событие по файлу в /web-orders/ и, если заявка сконвертирована, в /orders/."""
    web_order = file_obj.item.web_order
    payload = {
        'item_id': file_obj.item_id,
        'file_id': file_obj.id,
        'file_name': file_obj.display_name,
        'file_status': file_obj.status,
        'item_layout_status': file_obj.item.computed_layout_status,
        'item_layout_label': file_obj.item.computed_layout_manager_label,
    }
    if extra:
        payload.update(extra)
    _send_web_order_event(event_type, web_order, request, payload, actor_name=actor_name)

    linked_order = getattr(web_order, 'order', None)
    if linked_order is not None:
        try:
            from orders.views import _send_order_event
            _send_order_event(event_type, linked_order, request, actor_name=actor_name)
        except Exception:
            pass

@csrf_exempt  # Запросы с Moguta идут без CSRF-токена
@require_POST
def api_receive_order(request):
    """
    Принимает POST-запрос от Moguta с данными заказа.
    Ожидаемый JSON в теле:
    {
        "moguta_order_id": 48,
        "moguta_order_number": "M-01048",
        "site": "bukva-a.ru",
        "add_date": "2026-11-15T14:08:00",
        "fio": "Димка",
        "email": "dimonsergeich@yandex.ru",
        "phone": "+7 (213) 456 78-90",
        "customer_type": "fiz",
        "requisites": "",
        "address": "Улица-ца",
        "delivery_name": "Доставка",
        "delivery_cost": 500,
        "payment_name": "Оплата картой по ссылке",
        "comment": "",
        "total_summ": 7280,
        "items": [
            {
                "name": "Визитки...",
                "count": 1,
                "price": 6780,
                "property": "",
                "total_price": 6780
            }
        ],
        "op_fields": {
            "1": "",
            "2": "",
            "3": "В обработке",
            "4": "Не загружен",
            "5": "Не оплачен",
            "6": "",
            "7": "",
            "8": false
        },
        "raw_payload": { ... весь исходный POST ... }
    }
    
    Возвращает JSON:
    {
        "success": true,
        "web_order_id": 1,
        "message": "Заявка принята"
    }
    Или при ошибке:
    {
        "success": false,
        "error": "Описание ошибки"
    }
    """

    # ========================================================================
    # ПРОВЕРКА СЕКРЕТА ОТПРАВИТЕЛЯ
    # ========================================================================
    # Заявку присылает только сайт bukva-a.ru, и только он должен уметь
    # её создавать. Без проверки любой мог отправить POST с корректным
    # JSON и создать заявку от имени клиента.
    #
    # Сравнение через hmac.compare_digest — постоянное время, без утечки
    # информации о правильных префиксах ключа.
    #
    # Если BUKVA_SENDER_TOKEN не задан в .env — проверка пропускается
    # (мягкий режим), чтобы можно было включить защиту постепенно.
    # ========================================================================
    expected_sender_token = getattr(settings, 'BUKVA_SENDER_TOKEN', '')

    if expected_sender_token:
        provided_sender_token = request.headers.get('X-Sender-Token', '')

        if not hmac.compare_digest(str(provided_sender_token), str(expected_sender_token)):
            return JsonResponse({
                'success': False,
                'error': 'Неверный или отсутствующий X-Sender-Token',
            }, status=403)

    # --- Разбираем JSON ---
    try:
        data = json.loads(request.body.decode('utf-8'))
    except (json.JSONDecodeError, UnicodeDecodeError):
        return JsonResponse({
            'success': False,
            'error': 'Некорректный JSON в теле запроса'
        }, status=400)
    
    # --- Проверяем обязательные поля ---
    moguta_order_id = data.get('moguta_order_id')
    moguta_order_number = data.get('moguta_order_number', '')
    email = data.get('email', '')
    
    if not moguta_order_id:
        return JsonResponse({
            'success': False,
            'error': 'Не указан moguta_order_id'
        }, status=400)
    
    if not email:
        return JsonResponse({
            'success': False,
            'error': 'Не указан email'
        }, status=400)
    
    # --- Проверяем, нет ли уже такой заявки (защита от дублей) ---
    # Основной ключ — номер заказа: он выдаётся ИС и не повторяется.
    # moguta_order_id — внутренний id базы сайта; после восстановления
    # базы он может совпасть с id другого, уже удалённого заказа,
    # поэтому как единственный ключ он ненадёжен.
    if moguta_order_number:
        existing_order = WebOrder.objects.filter(
            moguta_order_number=moguta_order_number,
            is_deleted=False
        ).first()

        if existing_order:
            return JsonResponse({
                'success': False,
                'error': f'Заявка с номером {moguta_order_number} уже существует'
            }, status=409)  # 409 Conflict

        # Освобождаем id для новой заявки. Активная заявка с тем же
        # moguta_order_id, но другим номером — это заявка от прошлой
        # «жизни» базы сайта. Отвязываем у неё id (саму заявку и её
        # историю не трогаем), иначе уникальный индекс не даст создать новую.
        WebOrder.objects.filter(
            moguta_order_id=moguta_order_id,
            is_deleted=False
        ).exclude(
            moguta_order_number=moguta_order_number
        ).update(moguta_order_id=None)

    else:
        # Старый формат запроса без номера — ведём себя как раньше.
        existing_order = WebOrder.objects.filter(
            moguta_order_id=moguta_order_id,
            is_deleted=False
        ).first()

        if existing_order:
            return JsonResponse({
                'success': False,
                'error': f'Заявка с moguta_order_id={moguta_order_id} уже существует'
            }, status=409)  # 409 Conflict
    
    # --- Парсим дату создания ---
    add_date = None
    if data.get('add_date'):
        try:
            add_date = timezone.datetime.fromisoformat(data['add_date'])
        except (ValueError, TypeError):
            add_date = None


    # --- Предварительный срок изготовления и доставки ---
    # Сумма — по изделиям, без доставки. Момент события — дата оформления
    # с сайта (если пришла), иначе текущее время.
    items_raw = data.get('items') or []
    items_sum = Decimal('0.00')

    if isinstance(items_raw, list):
        for item_data in items_raw:
            items_sum += _to_decimal(item_data.get('price')) * _to_int(item_data.get('count'), default=1)

    # Доставка определяется способом получения, а не стоимостью:
    # бесплатная доставка тоже должна получить дату доставки.
    delivery_name_raw = (data.get('delivery_name') or '').strip()
    is_delivery = bool(delivery_name_raw) and 'самовывоз' not in delivery_name_raw.lower()

    terms_moment = add_date if add_date is not None else timezone.now()
    if timezone.is_naive(terms_moment):
        terms_moment = timezone.make_aware(terms_moment, timezone.get_current_timezone())

    terms = compute_terms(items_sum, terms_moment, is_delivery)
    
    # --- Создаём заявку и её позиции ОДНОЙ транзакцией ---
    #
    # ПОЧЕМУ ТРАНЗАКЦИЯ (и почему это важно):
    # Раньше заявка создавалась ДО цикла по позициям. Если позиции падали
    # с ошибкой — в базе оставалась заявка БЕЗ состава, а клиент получал 500.
    # Повторная отправка того же заказа натыкалась на 409 («уже существует»)
    # и позиции уже не появлялись никогда: заявка превращалась в «зомби».
    # Теперь либо сохраняется всё целиком (заявка + все позиции), либо
    # ничего не сохраняется. Повторная отправка после сбоя пройдёт нормально.
    try:
        with transaction.atomic():
            # Сама заявка. Снимок данных с сайта на момент оформления.
            web_order = WebOrder.objects.create(
                moguta_order_id=moguta_order_id,
                moguta_order_number=moguta_order_number,
                site=data.get('site', 'bukva-a.ru'),
                fio=data.get('fio') or '',
                email=email,
                phone=data.get('phone') or '',
                customer_type=data.get('customer_type') or 'fiz',
                requisites=data.get('requisites') or '',
                # Название организации (юрлицо). Приходит с сайта из поля
                # yur_info[nameyur]; для физлица — пустая строка.
                # Понадобится при конвертации: LegalEntity.name.
                company_name=data.get('company_name') or '',
                address=data.get('address') or '',
                delivery_name=data.get('delivery_name') or '',
                delivery_cost=_to_decimal(data.get('delivery_cost')),
                payment_name=data.get('payment_name') or '',
                comment=data.get('comment') or '',
                total_summ=_to_decimal(data.get('total_summ')),
                add_date=add_date,
                status=WebOrder.STATUS_NEW,
                raw_payload=data,  # Сырой JSON — для отладки и повторной конвертации
                # Снимок доп. полей Moguta (статусы, ссылка на оплату, счёт).
                # Приходит в JSON как словарь с ключами-ID: {"3": {...}, ...}.
                op_fields=_to_json(data.get('op_fields')),

                # Сроки, рассчитанные при приёме заявки.
                ready_datetime=terms['ready_at'],
                ready_days=terms['days'],
                delivery_date=terms['delivery_date'],
                delivery_window_from=terms['delivery_from'],
                delivery_window_to=terms['delivery_to'],
                terms_source='site',
                terms_updated_at=timezone.now(),
            )

            # Позиции заявки.
            # Если ключа items нет или пришёл не список — считаем список пустым
            # (заявка при этом сохранится, менеджер добавит позиции вручную).
            items = data.get('items') or []
            if not isinstance(items, list):
                items = []

            # Токен корзины: по нему находим файлы, загруженные клиентом
            # до оформления заказа (см. api_site_upload_file).
            cart_token = (data.get('cart_token') or '').strip()

            for item_data in items:
                # Одна позиция = один товар из корзины Moguta.
                item = WebOrderItem.objects.create(
                    web_order=web_order,
                    name=item_data.get('name') or '',
                    # Артикул товара из Moguta. Для товаров веб-калькулятора
                    # это номер просчёта (PR-NN) — по нему при конвертации
                    # найдём Proschet. Для обычных товаров каталога здесь
                    # будет их собственный артикул (CN1_107 и подобные),
                    # и такая позиция станет строкой OrderTovar.
                    code=item_data.get('code') or '',
                    properties=item_data.get('property') or '',
                    # Ключ строки корзины: устойчивая привязка файлов к позиции.
                    # Пустая строка — у старых заявок ключа нет, для них
                    # остаётся сопоставление по порядку.
                    line_uid=(item_data.get('line_uid') or '')[:64],
                    count=_to_int(item_data.get('count'), default=1),
                    price=_to_decimal(item_data.get('price')),
                    property=item_data.get('property') or '',
                    total_price=_to_decimal(item_data.get('total_price')),
                )

                # Файлы, загруженные клиентом заранее, привязываем к позиции.
                # line_uid передаём, чтобы привязка шла по устойчивому ключу,
                # а не по номеру позиции.
                _attach_pending_files(
                    item,
                    cart_token,
                    item_data.get('file_ids'),
                    item_data.get('line_uid'),
                )
            # --- Статусы для сайта ---
            # Создаём сразу при приёме, а не при конвертации: клиент видит
            # свой заказ в личном кабинете с первой секунды, и статусы
            # («В обработке», макет «Не загружен») должны существовать уже
            # тогда. Конвертация в заказ их только дополнит.
            #
            # Внутри той же транзакции: если что-то упадёт, не останется
            # заявки без записи статусов.
            SiteOrderStatus.objects.create(web_order=web_order)

    except IntegrityError:
        # Гонка дублей: два запроса одновременно прошли предварительную
        # проверку filter().first() и оба попытались создать заявку с одним
        # и тем же moguta_order_id. Уникальный индекс в БД второй запрос
        # не пропустил, Django бросил IntegrityError.
        #
        # Отвечаем тем же 409 и тем же текстом, что и обычная повторная
        # отправка: для сайта поведение должно быть одинаковым, он на любой
        # 409 просто пишет строку http=409 в свой лог и продолжает работу.
        #
        # ВАЖНО: этот блок обязан стоять ВЫШЕ except Exception, иначе
        # IntegrityError перехватится общим обработчиком и станет 500.
        return JsonResponse({
            'success': False,
            'error': f'Заявка с moguta_order_id={moguta_order_id} уже существует'
        }, status=409)


    except Exception as e:
        # Любая ошибка — транзакция уже откатилась, «полузаявки» в базе нет.
        return JsonResponse({
            'success': False,
            'error': f'Ошибка создания заявки: {str(e)}'
        }, status=500)
    
    # --- Сообщаем открытым вкладкам /web-orders/ ---
    # Новая заявка с сайта должна появиться у менеджера без F5.
    # Если канальный слой недоступен — функция молча выйдет,
    # заявка к этому моменту уже сохранена.
    _send_web_order_event('created', web_order, request, actor_name='Клиент')

    # --- Успех ---
    return JsonResponse({
        'success': True,
        'web_order_id': web_order.id,
        'message': 'Заявка принята',
        'terms': {
            'ready_at': terms['ready_at'].isoformat(),
            'ready_date': terms['ready_date'].isoformat(),
            'ready_days': terms['days'],
            'ready_hour': terms['ready_hour'],
            'delivery_date': terms['delivery_date'].isoformat() if terms['delivery_date'] else None,
            'delivery_from': terms['delivery_from'],
            'delivery_to': terms['delivery_to'],
            'confirmed': False,
        },
    }, status=201)


@login_required(login_url='/login/')
def list_web_orders(request):
    """
    Страница «Входящие заявки с сайта» — GET /web-orders/.

    ЗАЧЕМ ОНА НУЖНА:
    До этого заявки можно было смотреть только в стандартной админке Django
    (/admin/web_orders/weborder/). Менеджеру туда ходить неудобно: другой
    интерфейс, нет карточек в стиле CRM, нет кнопок действий. Эта страница —
    рабочий стол менеджера для входящих заявок.

    ЧТО ПОКАЗЫВАЕТ (первая версия):
        - заявки, сгруппированные по статусам (Новые → В работе →
          Конвертированы → Ошибка), а внизу — «Выполненные»
          (сконвертированные, у которых связанный заказ в статусе
          «Готов» или «Выдан») и «Отклонена»;
        - внутри группы — карточки: в свёрнутом виде шапка, по клику
          раскрывается состав заявки.

    ЧЕГО ПОКА НЕ УМЕЕТ (это следующие шаги):
        - редактировать поля заявки;
        - отклонять заявку;
        - конвертировать заявку в заказ (Order).
    """
    # --- Шаг 1. Выборка заявок ---
    # is_deleted=False — в проекте принято «мягкое удаление»: строки физически
    # не удаляются, а помечаются флагом (так же сделано в orders).
    #
    # Лёгкая выборка всех заявок: только поля, нужные для группировки.
    # Позиции, файлы и комментарии подтягиваем позже и только для тех
    # карточек, которые реально попадут на страницу (активные + первые N
    # выполненных). Иначе архив «Выполненных» снова тянул бы всё в память.
    #
    # Порядок сортировки задан в Meta модели (ordering = ['-created_at']),
    # поэтому .order_by() здесь не нужен.
    base_orders = list(
        WebOrder.objects.filter(is_deleted=False).only(
            'id',
            'status',
            'converted_order_id',
            'cancelled_at',
            'updated_at',
            'created_at',
        )
    )

    # --- Шаг 1.1. Связка с заказами и лимит выполненных ---
    # Выполненной считаем сконвертированную заявку, у которой связанный
    # заказ в статусе «Готов» или «Выдан»
    # (orders.Order.STATUS_READY / orders.Order.STATUS_COMPLETED).
    # Такие заявки уезжают из «Конвертирована» в отдельный блок внизу.
    # Связь обратная (Order.web_order → WebOrder), поэтому статусы заказов
    # подтягиваем одним запросом, а не по одной заявке.
    from orders.models import Order

    linked_orders = {
        linked.web_order_id: linked
        for linked in Order.objects.filter(
            web_order_id__in=[order.id for order in base_orders],
            is_deleted=False,
        ).only(
            'web_order_id',
            'status',
            'completed_at',
            'updated_at',
            'created_at',
        )
    }

    active_ids = []
    completed_pairs = []
    rejected_pairs = []
    for base_order in base_orders:
        linked_order = linked_orders.get(base_order.id)
        if (
            base_order.status == WebOrder.STATUS_CONVERTED
            and linked_order is not None
            and linked_order.status in (Order.STATUS_READY, Order.STATUS_COMPLETED)
        ):
            completed_pairs.append((
                base_order.id,
                linked_order.completed_at
                or linked_order.updated_at
                or linked_order.created_at,
            ))
        elif base_order.status == WebOrder.STATUS_REJECTED:
            # Для клиентской отмены дата есть в cancelled_at; для решения
            # менеджера — updated_at (отдельного rejected_at в модели нет).
            rejected_pairs.append((
                base_order.id,
                base_order.cancelled_at
                or base_order.updated_at
                or base_order.created_at,
            ))
        else:
            active_ids.append(base_order.id)

    # Сначала самые свежие выполненные и отклонённые. Первая порция — 5,
    # «Далее» добавляет по 10 (лимиты приходят от JS при подгрузке и при
    # перерисовке страницы после WebSocket-событий).
    completed_pairs.sort(key=lambda pair: pair[1], reverse=True)
    rejected_pairs.sort(key=lambda pair: pair[1], reverse=True)
    completed_total = len(completed_pairs)
    rejected_total = len(rejected_pairs)

    try:
        completed_limit = int(request.GET.get('completed_limit', 5))
    except (TypeError, ValueError):
        completed_limit = 5
    if completed_limit < 5:
        completed_limit = 5
    if completed_limit > 1000:
        completed_limit = 1000

    try:
        rejected_limit = int(request.GET.get('rejected_limit', 5))
    except (TypeError, ValueError):
        rejected_limit = 5
    if rejected_limit < 5:
        rejected_limit = 5
    if rejected_limit > 1000:
        rejected_limit = 1000

    completed_page_pairs = completed_pairs[:completed_limit]
    rejected_page_pairs = rejected_pairs[:rejected_limit]

    active_orders = list(
        WebOrder.objects.filter(id__in=active_ids).prefetch_related(
            'items__files__comments'
        )
    )
    completed_by_id = {
        order.id: order
        for order in WebOrder.objects.filter(
            id__in=[order_id for order_id, _ in completed_page_pairs]
        ).prefetch_related('items__files__comments')
    }
    completed_orders = [
        completed_by_id[order_id]
        for order_id, _ in completed_page_pairs
        if order_id in completed_by_id
    ]
    rejected_by_id = {
        order.id: order
        for order in WebOrder.objects.filter(
            id__in=[order_id for order_id, _ in rejected_page_pairs]
        ).prefetch_related('items__files__comments')
    }
    rejected_orders = [
        rejected_by_id[order_id]
        for order_id, _ in rejected_page_pairs
        if order_id in rejected_by_id
    ]

    # --- Шаг 2. Подготавливаем карточки и раскладываем по статусам ---
    # Шаблон Django не умеет фильтровать список по условию, а тег
    # {% regroup %} группирует только по уже отсортированному полю — нам же
    # нужен СВОЙ порядок статусов, не алфавитный. Поэтому группы собираем
    # здесь. Тяжёлые данные (позиции, файлы, комментарии, сайт-статусы)
    # считаем только для показанных карточек.
    by_status = {}
    for order in active_orders + completed_orders + rejected_orders:
        # Пока срок предварительный, пересчитываем его от текущего момента.
        # Подтверждённый менеджером срок helper не трогает; если макет уже
        # проверен и заказ оплачен — фиксирует актуальный срок.
        recalculate_web_order_terms(order, source='site')

        # --- Флаг «в заявке есть позиция из веб-калькулятора» ---
        # Нужен, чтобы в шапке карточки показать метку «Калькулятор»:
        # она сразу говорит менеджеру, что заявку можно связать с
        # реальным просчётом (Proschet), а не оформлять как свободный товар.
        #
        # Признак — артикул позиции начинается с 'PR-': именно так
        # нумеруются просчёты в ИС (Proschet.number: PR-1, PR-42, ...),
        # и именно этот код уходит на сайт при создании товара из
        # веб-калькулятора.
        #
        # ПОЧЕМУ any(...) ЗДЕСЬ, А НЕ В ШАБЛОНЕ:
        # шаблон Django не умеет проверять «есть ли в списке элемент,
        # удовлетворяющий условию» — только перебирать все подряд.
        # Заодно order.items.all() здесь берётся из prefetch-кэша,
        # то есть лишних запросов к БД не будет.
        #
        # (item.code or '') — защита от старых заявок, где code пустой
        # или NULL: без неё startswith упадёт на None.
        order.has_pr_item = any(
            (item.code or '').startswith('PR-') for item in order.items.all()
        )

        # --- Статус, который видит клиент на сайте ---
        # Он НЕ хранится, а вычисляется из заявки и связанного заказа
        # (см. get_site_status_code в services.py). Считаем здесь, чтобы
        # менеджер в карточке видел ту же картину, что клиент в ЛК.
        #
        # Функция делает один запрос к SiteOrderStatus и один к Order
        # на заявку. Заявок в списке немного (это буфер, а не архив),
        # поэтому отдельная оптимизация не нужна.
        order.site_status_info = get_site_status_payload(order)

        # Состав для карточки: изделия и товары в том же составе/стиле,
        # что на /orders/. До конвертации группируем позиции заявки,
        # после конвертации берём реальные изделия и товары заказа.
        order.display_products, order.display_tovary = build_web_order_composition(order)

        # Клиентские файлы, по которым менеджер ещё не сделал действие,
        # подсвечиваем оранжевой рамкой в карточке.
        _mark_client_file_attention(order)

    # Активные заявки раскладываем по статусам. «Выполненные» уже
    # отсортированы по дате выдачи и идут отдельной группой внизу.
    for order in active_orders:
        by_status.setdefault(order.status, []).append(order)

    # --- Шаг 3. Готовые группы для шаблона ---
    # Порядок рабочих групп берём из STATUS_CHOICES модели. «Отклонена»
    # исключена: она уходит в самый низ вместе с «Выполненными».
    # Пустые группы тоже попадают в список — шаблон сам решит, показывать
    # их или скрыть (мы скроем, чтобы не плодить пустые заголовки).
    groups = [
        {
            'status': value,   # 'new', 'processing', ... — для CSS-класса
            'label': label,    # 'Новая', 'В работе', ... — для заголовка
            'orders': by_status.get(value, []),
            'count': len(by_status.get(value, [])),
        }
        for value, label in WebOrder.STATUS_CHOICES
        if value != WebOrder.STATUS_REJECTED
    ]

    # «Выполненные» и «Отклонена» — внизу страницы, после рабочих групп.
    # В каждой группе хранится общее количество (для счётчика и кнопки
    # «Далее»), а cards — только загруженная страница.
    groups.append({
        'status': 'completed',
        'label': 'Выполненные',
        'orders': completed_orders,
        'count': completed_total,
    })
    groups.append({
        'status': WebOrder.STATUS_REJECTED,
        'label': 'Отклонена',
        'orders': rejected_orders,
        'count': rejected_total,
    })

    context = {
        'groups': groups,
        # Общее число неудалённых заявок — для заголовка страницы.
        'total_count': sum(group['count'] for group in groups),
        # active_app — какой раздел подсветить в правой панели навигации
        # (counter/app_panels.html). Значение должно совпадать с условием
        # в шаблоне панели, иначе кнопка будет выглядеть как «Открыть»
        # вместо «На экране».
        'active_app': 'web_orders',
    }

    return render(request, 'web_orders/index.html', context)


@login_required(login_url='/login/')
@require_POST
def api_reject_web_order(request, order_id):
    """
    Отклонение входящей заявки — POST /web-orders/api/reject/<id>/.

    ЗАЧЕМ: заявка с сайта может быть спамом, тестовой или ошибочной.
    Менеджер должен уметь убрать её из работы, не удаляя физически
    (в проекте принято мягкое удаление, а «отклонена» — это статус,
    заявка остаётся в базе и её видно в группе «Отклонена»).

    ОТВЕТ (JSON):
        успех:  {"success": true,  "status": "rejected", "status_display": "Отклонена"}
        ошибки: {"success": false, "error": "..."}  + код 404 / 409

    ПОЧЕМУ ЗДЕСЬ НЕТ @csrf_exempt:
    в отличие от приёма заявок с Moguta (чужой домен, токена CSRF нет),
    этот запрос идёт со СВОЕЙ страницы. Значит CSRF-защиту надо
    оставить включённой — она бесплатно защищает от подделки запроса
    с чужого сайта. Токен JS возьмёт из <meta name="csrf-token">,
    который уже есть в orders/base.html.
    """
    # --- Ищем заявку ---
    # is_deleted=False: уже удалённую заявку отклонять бессмысленно.
    try:
        web_order = WebOrder.objects.get(pk=order_id, is_deleted=False)
    except WebOrder.DoesNotExist:
        return JsonResponse({
            'success': False,
            'error': 'Заявка не найдена',
        }, status=404)

    # --- Проверяем, что отклонять ещё можно ---
    # Конвертированную заявку отклонять нельзя: за ней уже стоит реальный
    # заказ в производстве. Сначала нужно разобраться с заказом, а не
    # помечать заявку отклонённой (иначе в отчётах будет противоречие:
    # «отклонена», а заказ существует).
    if web_order.status == WebOrder.STATUS_CONVERTED:
        return JsonResponse({
            'success': False,
            'error': 'Заявка уже конвертирована в заказ — отклонять нельзя',
        }, status=409)

    # --- Необязательный комментарий менеджера ---
    # Тело запроса может быть пустым (кнопка без формы) — это нормально.
    # Если комментарий пришёл, ДОПИСЫВАЕМ его к уже существующему, а не
    # затираем: в поле могло уже быть что-то написано вручную в админке.
    comment = ''
    if request.body:
        try:
            payload = json.loads(request.body.decode('utf-8'))
            comment = (payload.get('comment') or '').strip()
        except (json.JSONDecodeError, UnicodeDecodeError):
            # Битый JSON не должен мешать отклонению — просто игнорируем его.
            comment = ''

    if comment:
        if web_order.manager_comment:
            web_order.manager_comment = web_order.manager_comment + '\n' + comment
        else:
            web_order.manager_comment = comment

    # --- Меняем статус ---
    # update_fields — сохраняем только эти колонки: меньше нагрузки на БД
    # и никакого риска затереть другие поля (например, если менеджер
    # параллельно правил заявку в админке).
    # updated_at включаем явно: при auto_now Django обновляет поле только
    # если оно перечислено в update_fields.
    web_order.status = WebOrder.STATUS_REJECTED
    web_order.save(update_fields=['status', 'manager_comment', 'updated_at'])

    # Оповещаем другие вкладки: карточка должна переехать в «Отклонена»
    # и у них тоже. Свою вкладку они отсекут по actor_tab_id.
    _send_web_order_event('updated', web_order, request)

    # status_display — готовое человеческое название («Отклонена») из
    # STATUS_CHOICES. JS покажет его в уведомлении, не дублируя текст в коде.
    return JsonResponse({
        'success': True,
        'status': web_order.status,
        'status_display': web_order.get_status_display(),
    })


@login_required
@require_POST
def api_restore_web_order(request, order_id):
    """
    Возврат отклонённой заявки в работу — POST /web-orders/api/restore/<id>/.

    ЗАЧЕМ: менеджер может отклонить заявку по ошибке (не тот заказ,
    передумал, клиент позвонил и подтвердил). Без этой кнопки вернуть
    заявку в работу можно только через админку Django, а это лишние
    шаги и риск ошибиться.

    КУДА ВОЗВРАЩАЕМ: в статус «Новая» (STATUS_NEW), а не в «В работе».
    «Новая» — это начало очереди, и заявка снова попадёт на глаза
    менеджеру вместе с остальными необработанными.

    ЧТО НЕ ТРОГАЕМ: комментарий менеджера (manager_comment) оставляем
    как есть. Это история работы с заявкой, а не её состояние.

    ОТВЕТ (JSON):
        успех:  {"success": true, "status": "new", "status_display": "Новая"}
        ошибки: {"success": false, "error": "..."} + код 404 / 409
    """
    # --- Ищем заявку ---
    try:
        web_order = WebOrder.objects.get(pk=order_id, is_deleted=False)
    except WebOrder.DoesNotExist:
        return JsonResponse({
            'success': False,
            'error': 'Заявка не найдена',
        }, status=404)

    # --- Проверяем, что возвращать есть смысл ---
    # Конвертированную заявку возвращать нельзя: за ней стоит реальный
    # заказ, и «вернуть в новые» означало бы создать его повторно.
    if web_order.status == WebOrder.STATUS_CONVERTED:
        return JsonResponse({
            'success': False,
            'error': 'Заявка уже конвертирована в заказ — вернуть нельзя',
        }, status=409)

    # Если заявка не отклонена, возвращать нечего. Отвечаем успехом без
    # изменений: для интерфейса это не ошибка (кнопку просто не должно
    # быть видно), но и молча менять статус «Новой» на «Новую» незачем.
    if web_order.status != WebOrder.STATUS_REJECTED:
        return JsonResponse({
            'success': False,
            'error': 'Вернуть можно только отклонённую заявку',
        }, status=409)

    # --- Возвращаем в «Новые» ---
    # update_fields — по той же причине, что и в api_reject_web_order:
    # правим ровно две колонки и не рискуем затереть чужие изменения.
    web_order.status = WebOrder.STATUS_NEW
    web_order.save(update_fields=['status', 'updated_at'])

    # Возврат — тоже изменение статуса, другие вкладки должны обновиться.
    _send_web_order_event('updated', web_order, request)

    return JsonResponse({
        'success': True,
        'status': web_order.status,
        'status_display': web_order.get_status_display(),
    })


# ============================================================================
# УДАЛЕНИЕ ЗАЯВКИ
# ============================================================================

@login_required
@require_POST
def api_delete_web_order(request, order_id):
    """
    Удаление заявки — POST /web-orders/api/delete/<id>/.

    ЗАЧЕМ: заявку с сайта нужно уметь убрать целиком (спам, тест, дубль,
    клиент отказался). Отклонение для этого не подходит: отклонённая заявка
    остаётся в списке, а менеджеру нужно, чтобы её не было вовсе.

    ЧТО ДЕЛАЕМ:
        1. Мягко удаляем заявку (is_deleted=True) — она исчезает из /web-orders/.
        2. Если заявка была сконвертирована, мягко удаляем и заказ
           (is_deleted=True) — он исчезает из /orders/.
        3. Клиент в личном кабинете видит «Отменён»: статусы для удалённых
           заявок ИС отдаёт как «cancelled» (см. get_site_status_code).

    ОГРАНИЧЕНИЕ: оплаченный заказ удалять нельзя. Деньги уже получены,
    такой заказ — часть бухгалтерии, его снимают вручную, а не кнопкой.

    ОТВЕТ:
        успех: {"success": true, "order_deleted": true}
        ошибки: 404 — не найдена, 409 — заказ оплачен
    """
    try:
        web_order = WebOrder.objects.get(pk=order_id, is_deleted=False)
    except WebOrder.DoesNotExist:
        return JsonResponse({
            'success': False,
            'error': 'Заявка не найдена',
        }, status=404)

    # --- Связанный заказ (если заявку конвертировали) ---
    linked_order = None

    if web_order.converted_order_id:
        from orders.models import Order

        linked_order = Order.objects.filter(pk=web_order.converted_order_id).first()

    # --- Оплаченный заказ не удаляем ---
    if linked_order is not None and linked_order.is_paid:
        return JsonResponse({
            'success': False,
            'error': 'Заказ уже оплачен — удалить нельзя',
        }, status=409)

    # --- Удаляем заявку и заказ одной транзакцией ---
    # Если что-то упадёт, не останется «полуудалённого» состояния:
    # заявка скрыта, а заказ ещё висит в производстве.
    with transaction.atomic():
        if linked_order is not None and not linked_order.is_deleted:
            linked_order.is_deleted = True
            linked_order.save(update_fields=['is_deleted'])

        web_order.is_deleted = True
        web_order.save(update_fields=['is_deleted', 'updated_at'])

    _send_web_order_event('deleted', web_order, request)

    # И событие для открытых вкладок /orders/: страница заказов слушает
    # другую группу ('orders_list'), поэтому ей нужно отдельное уведомление.
    # Без него менеджер видит удалённый заказ до перезагрузки страницы.
    if linked_order is not None:
        from orders.views import _send_order_event

        _send_order_event('deleted', linked_order, request)

    return JsonResponse({
        'success': True,
        'order_deleted': linked_order is not None,
    })


@login_required
@require_POST
def api_convert_web_order(request, order_id):
    """
    Конвертация заявки в заказ — POST /web-orders/api/convert/<id>/.

    ЗАЧЕМ: это финальная точка интеграции. Заявка с сайта живёт в буфере
    до тех пор, пока менеджер не решит, что она настоящая. По этой кнопке
    создаётся полноценный orders.Order: клиент, изделия, товары, доставка.

    Вся работа с данными лежит в web_orders/services.py — здесь только
    нашли заявку, вызвали сервис и перевели результат в HTTP-ответ.

    ОТВЕТ (JSON):
        успех:  {"success": true, "order_id": 12, "order_number": "ORD-12"}
        ошибки: {"success": false, "error": "..."} + 404 / 409 / 500
    """
    # --- Ищем заявку ---
    try:
        web_order = WebOrder.objects.get(pk=order_id, is_deleted=False)
    except WebOrder.DoesNotExist:
        return JsonResponse({
            'success': False,
            'error': 'Заявка не найдена',
        }, status=404)

    # --- Конвертируем ---
    try:
        order = convert_web_order_to_order(
            web_order,
            # Автор заказа: текущий пользователь, если он авторизован.
            # is_authenticated — проверка нужна, потому что представление
            # доступно и анонимно (страница заявок пока без @login_required).
            created_by=request.user if request.user.is_authenticated else None,
        )
    except ValueError as e:
        # Ожидаемые отказы сервиса: заявка уже конвертирована, удалена
        # и т.п. Это не сбой системы, поэтому 409 Conflict и понятный текст.
        return JsonResponse({
            'success': False,
            'error': str(e),
        }, status=409)
    except Exception as e:
        # Непредвиденная ошибка (например, сбой БД). Транзакция в сервисе
        # уже откатилась — «полузаказа» не осталось. Наружу отдаём 500.
        return JsonResponse({
            'success': False,
            'error': 'Ошибка конвертации: %s' % str(e),
        }, status=500)

    # Оповещаем другие вкладки: заявка стала «Конвертированной»,
    # у них она тоже должна уехать в эту группу.
    _send_web_order_event('converted', web_order, request)

    # И событие в группу ЗАКАЗОВ: страница /orders/ слушает другую группу
    # ('orders_list'), поэтому без этого уведомления она не узнает о новом
    # заказе и покажет его только после перезагрузки.
    from orders.views import _send_order_event

    _send_order_event('created', order, request)

    return JsonResponse({
        'success': True,
        'order_id': order.id,
        # Номер заказа — для тоста: «Создан заказ ORD-12».
        'order_number': order.number,
    })

@login_required
@require_POST
def api_confirm_delivery(request, order_id):
    """
    POST /web-orders/api/order/<id>/confirm-delivery/

    Менеджер подтверждает стоимость доставки в заявке.

    КАК РАБОТАЕТ:
        1. цена приходит из поля в карточке (можно изменить перед нажатием);
        2. обновляем заявку и связанный заказ (позиция «Доставка»);
        3. отправляем на сайт цену + флаг «Доставка согласована» — именно он
           убирает в ЛК клиента пометку «(предварительно, если доставка
           в пределах МКАД)» и делает цену обычной;
        4. оповещаем открытые вкладки /web-orders/ и /orders/.

    ПОСЛЕ КОНВЕРТАЦИИ доставку меняют в /orders/ — здесь вернём 409.
    """
    web_order = get_object_or_404(WebOrder, pk=order_id)

    if web_order.is_deleted:
        return JsonResponse({
            'success': False,
            'error': 'Заявка удалена — подтвердить доставку нельзя',
        }, status=409)

    if web_order.status == WebOrder.STATUS_CONVERTED:
        return JsonResponse({
            'success': False,
            'error': 'Заявка уже конвертирована — доставку меняйте в заказе',
        }, status=409)

    try:
        data = json.loads(request.body or b'{}')
    except ValueError:
        return JsonResponse({
            'success': False,
            'error': 'Некорректный JSON',
        }, status=400)

    raw_cost = data.get('delivery_cost')

    if raw_cost is None or str(raw_cost).strip() == '':
        cost = web_order.delivery_cost or Decimal('0.00')
    else:
        try:
            cost = Decimal(str(raw_cost)).quantize(Decimal('0.01'))
        except (InvalidOperation, TypeError, ValueError):
            return JsonResponse({
                'success': False,
                'error': 'Некорректная стоимость доставки',
            }, status=400)

    if cost < 0:
        return JsonResponse({
            'success': False,
            'error': 'Стоимость доставки не может быть отрицательной',
        }, status=400)

    from .services import apply_site_delivery_update, notify_site_delivery

    web_order, order = apply_site_delivery_update(
        web_order,
        delivery_name=(data.get('delivery_name') or web_order.delivery_name or ''),
        delivery_cost=cost,
        address=(data.get('address') or '').strip(),
        phone=(data.get('phone') or '').strip(),
        confirmed=True,
    )

    # Сайт: цена + «Доставка согласована».
    site_ok, site_info = notify_site_delivery(
        web_order,
        web_order.delivery_cost,
        approved=True,
    )

    _send_web_order_event('delivery_updated', web_order, request)

    if order is not None:
        from orders.views import _send_order_event

        _send_order_event('delivery_updated', order, request)

    return JsonResponse({
        'success': True,
        'delivery_cost': str(web_order.delivery_cost),
        'order_id': order.id if order is not None else None,
        'site_sync': site_ok,
        'site_info': site_info,
    })

@csrf_exempt  # запрос приходит с сайта bukva-a.ru, CSRF-токена у него нет
@require_POST
def api_site_cancel_order(request):
    """
    POST /web-orders/api/site/cancel-order/

    Сайт сообщает ИС, что клиент отменил заказ в личном кабинете.

    ЗАЧЕМ: без этого вызова в /web-orders/ ничего не менялось — заявка
    оставалась «Новой», менеджер продолжал её обрабатывать, хотя клиент
    уже отказался. Отмена клиентом — не то же самое, что отклонение
    менеджером, поэтому она помечается отдельно.

    ТЕЛО (JSON):
        {
            "moguta_order_id": 101,
            "reason": "передумал"        (необязательно)
        }

    ОТВЕТ:
        {"success": true, "status": "rejected", "status_display": "Отклонена",
         "converted": false}
    """
    expected_secret = getattr(settings, 'BUKVA_API_SECRET', '')

    if not expected_secret:
        return JsonResponse({
            'success': False,
            'error': 'server_not_configured',
            'message': 'Секретный ключ BUKVA_API_SECRET не задан в настройках',
        }, status=500)

    provided_secret = request.headers.get('X-Beauty-Secret', '')

    if not hmac.compare_digest(str(provided_secret), str(expected_secret)):
        return JsonResponse({
            'success': False,
            'error': 'unauthorized',
            'message': 'Неверный секретный ключ',
        }, status=401)

    allowed_ips = getattr(settings, 'BUKVA_ALLOWED_IPS', [])

    if allowed_ips:
        xff = request.META.get('HTTP_X_FORWARDED_FOR', '')
        client_ip = xff.split(',')[0].strip() if xff else request.META.get('REMOTE_ADDR', '')

        if client_ip not in allowed_ips:
            return JsonResponse({
                'success': False,
                'error': 'forbidden',
                'message': 'IP не разрешён',
            }, status=403)

    try:
        data = json.loads(request.body or b'{}')
    except ValueError:
        return JsonResponse({
            'success': False,
            'error': 'Некорректный JSON',
        }, status=400)

    moguta_order_id = data.get('moguta_order_id')
    order_number = str(data.get('order_number') or '').strip()

    if not moguta_order_id and not order_number:
        return JsonResponse({
            'success': False,
            'error': 'Не указан moguta_order_id или order_number',
        }, status=400)

    # Сначала по номеру: он выдаётся ИС, не повторяется и переживает
    # откаты базы сайта. По moguta_order_id — только как запасной вариант.
    web_order = None

    if order_number:
        web_order = WebOrder.objects.filter(
            moguta_order_number=order_number,
            is_deleted=False,
        ).order_by('-id').first()

    if web_order is None and moguta_order_id:
        web_order = WebOrder.objects.filter(
            moguta_order_id=moguta_order_id,
            is_deleted=False,
        ).order_by('-id').first()

    if web_order is None:
        return JsonResponse({
            'success': False,
            'error': 'Заявка не найдена',
        }, status=404)

    reason = (data.get('reason') or '').strip()[:1000]
    was_converted = web_order.status == WebOrder.STATUS_CONVERTED

    web_order.cancelled_by_client = True
    web_order.cancel_reason = reason
    web_order.cancelled_at = timezone.now()

    # Конвертированную заявку в «Отклонена» не переводим: за ней уже
    # стоит заказ в производстве, решение принимает менеджер. Но пометку
    # и причину сохраняем — он увидит, что клиент отказался.
    if not was_converted:
        web_order.status = WebOrder.STATUS_REJECTED

    web_order.save(update_fields=[
        'cancelled_by_client',
        'cancel_reason',
        'cancelled_at',
        'status',
        'updated_at',
    ])

    _send_web_order_event('cancelled', web_order, request, actor_name='Клиент')

    if was_converted and web_order.converted_order_id:
        from orders.models import Order
        from orders.views import _send_order_event

        order = Order.objects.filter(
            pk=web_order.converted_order_id,
            is_deleted=False,
        ).first()

        if order is not None:
            _send_order_event('cancelled', order, request)

    return JsonResponse({
        'success': True,
        'status': web_order.status,
        'status_display': web_order.get_status_display(),
        'converted': was_converted,
    })



@csrf_exempt
@require_POST
def api_site_update_delivery(request):
    """
    POST /web-orders/api/site/update-delivery/

    Сайт сообщает ИС, что клиент в личном кабинете изменил доставку
    (добавил, сменил способ или отменил). Без этого вызова ИС видела
    только доставку, скопированную при конвертации, и в /orders/ оставалось
    «Без доставки», хотя на сайте доставка уже стоит.

    АВТОРИЗАЦИЯ — как у остальных серверных вызовов сайта:
        1. заголовок X-Beauty-Secret сравнивается с BUKVA_API_SECRET;
        2. если задан BUKVA_ALLOWED_IPS — проверяем IP клиента.

    ТЕЛО (JSON):
        {
            "moguta_order_id": 2121,
            "order_number": "10011",
            "delivery_name": "Доставка курьером",
            "delivery_cost": 500,
            "address": "...",     (необязательно)
            "phone": "..."        (необязательно)
        }

    ОТВЕТ:
        {"success": true, "order_number": "10011", "delivery_cost": "500.00"}
    """
    # ===== Ключ =====
    expected_secret = getattr(settings, 'BUKVA_API_SECRET', '')

    if not expected_secret:
        return JsonResponse({
            'success': False,
            'error': 'server_not_configured',
            'message': 'Секретный ключ BUKVA_API_SECRET не задан в настройках',
        }, status=500)

    provided_secret = request.headers.get('X-Beauty-Secret', '')

    if not hmac.compare_digest(str(provided_secret), str(expected_secret)):
        return JsonResponse({
            'success': False,
            'error': 'unauthorized',
            'message': 'Неверный секретный ключ',
        }, status=401)

    # ===== IP =====
    allowed_ips = getattr(settings, 'BUKVA_ALLOWED_IPS', [])

    if allowed_ips:
        xff = request.META.get('HTTP_X_FORWARDED_FOR', '')
        client_ip = xff.split(',')[0].strip() if xff else request.META.get('REMOTE_ADDR', '')

        if client_ip not in allowed_ips:
            return JsonResponse({
                'success': False,
                'error': 'forbidden',
                'message': 'IP %s не разрешён' % client_ip,
            }, status=403)

    # ===== Тело =====
    try:
        payload = json.loads(request.body or b'{}')
    except ValueError:
        return JsonResponse({
            'success': False,
            'error': 'bad_request',
            'message': 'Тело запроса должно быть JSON',
        }, status=400)

    moguta_order_id = payload.get('moguta_order_id')
    order_number = str(payload.get('order_number') or '').strip()

    # Ищем заявку сначала по номеру заказа: он выдаётся ИС и не повторяется,
    # поэтому переживает откаты и переносы базы сайта. По moguta_order_id
    # ищем только если номера нет: этот id может совпасть с id заказа,
    # который существовал до восстановления базы сайта.
    web_order = None

    if order_number:
        web_order = WebOrder.objects.filter(
            moguta_order_number=order_number
        ).first()

    if web_order is None and moguta_order_id:
        try:
            web_order = WebOrder.objects.filter(
                moguta_order_id=int(moguta_order_id)
            ).first()
        except (TypeError, ValueError):
            web_order = None

    if web_order is None:
        return JsonResponse({
            'success': False,
            'error': 'not_found',
            'message': 'Заявка с таким заказом сайта не найдена',
        }, status=404)

    # После оплаты клиент не может менять доставку самостоятельно:
    # это меняет сумму оплаченного заказа. Менеджер в ИС по-прежнему
    # может внести изменение вручную.
    linked_order = getattr(web_order, 'order', None)
    if linked_order is not None and linked_order.is_paid:
        return JsonResponse({
            'success': False,
            'error': 'order_paid',
            'message': 'Заказ оплачен — изменение доставки клиентом запрещено',
        }, status=409)

    # ===== Применяем =====
    from .services import apply_site_delivery_update

    web_order, order = apply_site_delivery_update(
        web_order,
        delivery_name=payload.get('delivery_name') or '',
        delivery_cost=payload.get('delivery_cost') or 0,
        address=payload.get('address') or '',
        phone=payload.get('phone') or '',
    )


    # ===== Пересчитываем срок доставки от текущей готовности =====
    from sroki.models import TermSettings
    from sroki.services import next_working_day

    settings_obj = TermSettings.load()
    has_delivery = bool(
        web_order.delivery_cost and float(web_order.delivery_cost) > 0
    )

    if has_delivery:
        # Дату и окно, которые менеджер поставил вручную, не затираем.
        # Считаем заново только если их ещё нет.
        if not web_order.delivery_date and web_order.ready_datetime:
            web_order.delivery_date = next_working_day(
                web_order.ready_datetime.date()
            )

        if not web_order.delivery_window_from:
            web_order.delivery_window_from = settings_obj.delivery_from

        if not web_order.delivery_window_to:
            web_order.delivery_window_to = settings_obj.delivery_to
    else:
        web_order.delivery_date = None
        web_order.delivery_window_from = None
        web_order.delivery_window_to = None
        web_order.delivery_name = 'Самовывоз'

    web_order.terms_source = 'site'
    web_order.terms_updated_at = timezone.now()

    web_order.save(update_fields=[
        'delivery_name',
        'delivery_date',
        'delivery_window_from',
        'delivery_window_to',
        'terms_source',
        'terms_updated_at',
    ])


    # Тот же срок — в сам заказ, иначе в карточке /orders/ поля пустые.
    if order is not None:
        order.is_delivery = has_delivery
        order.delivery_date = web_order.delivery_date
        order.delivery_window_from = web_order.delivery_window_from
        order.delivery_window_to = web_order.delivery_window_to

        order.save(update_fields=[
            'is_delivery',
            'delivery_date',
            'delivery_window_from',
            'delivery_window_to',
            'updated_at',
        ])



    # ===== Оповещаем открытые вкладки =====
    # Тип события отдельный: в уведомлении будет «изменил доставку»,
    # а не общее «изменил заказ». Имя — «Клиент»: запрос идёт с сайта,
    # авторизации Django у него нет.
    _send_web_order_event(
        'delivery_updated',
        web_order,
        request,
        actor_name='Клиент',
    )

    if order is not None:
        from orders.views import _send_order_event

        _send_order_event(
            'delivery_updated',
            order,
            request,
            actor_name='Клиент',
        )

    from .services import build_site_terms_payload

    return JsonResponse({
        'success': True,
        'web_order_id': web_order.id,
        'order_number': web_order.moguta_order_number or '',
        'order_id': order.id if order is not None else None,
        'delivery_cost': str(web_order.delivery_cost),
        'terms': build_site_terms_payload(web_order),
    })



@csrf_exempt
def api_site_statuses(request):
    """
    Отдаёт сайту bukva-a.ru статусы заказов для личного кабинета.
    GET /web-orders/api/statuses/?ids=60,59,58

    ЗАЧЕМ: клиент в ЛК на сайте должен видеть актуальный статус
    производства, статус макета, оплату, ссылку на оплату и счёт.
    Источник истины — ИС, поэтому сайт спрашивает её, а не хранит копию.

    АВТОРИЗАЦИЯ — по образцу уже работающего API цен
    (calculator/views.py → api_get_webcalc_prices):
        1. заголовок X-Beauty-Secret сравнивается с BUKVA_API_SECRET
           через hmac.compare_digest (защита от timing-атак);
        2. если задан BUKVA_ALLOWED_IPS — проверяем IP клиента;
        3. CSRF отключён: запрос идёт с чужого домена (bukva-a.ru).

    ОТВЕТ:
        {"success": true, "statuses": {"60": {...}, "59": {...}}}
        Ключ — moguta_order_id, то есть ID заказа в базе Moguta.
    """
    # ===== Шаг 1. Проверка секретного ключа =====
    expected_secret = getattr(settings, 'BUKVA_API_SECRET', '')

    # Ключ не настроен — это ошибка конфигурации, а не клиента.
    if not expected_secret:
        return JsonResponse({
            'success': False,
            'error': 'server_not_configured',
            'message': 'Секретный ключ BUKVA_API_SECRET не задан в настройках',
        }, status=500)

    provided_secret = request.headers.get('X-Beauty-Secret', '')

    if not hmac.compare_digest(str(provided_secret), str(expected_secret)):
        return JsonResponse({
            'success': False,
            'error': 'unauthorized',
            'message': 'Неверный секретный ключ',
        }, status=401)

    # ===== Шаг 2. Проверка IP (если список задан) =====
    allowed_ips = getattr(settings, 'BUKVA_ALLOWED_IPS', [])
    if allowed_ips:
        xff = request.META.get('HTTP_X_FORWARDED_FOR', '')
        client_ip = xff.split(',')[0].strip() if xff else request.META.get('REMOTE_ADDR', '')

        if client_ip not in allowed_ips:
            return JsonResponse({
                'success': False,
                'error': 'forbidden',
                'message': 'IP %s не разрешён' % client_ip,
            }, status=403)

    # ===== Шаг 3. Разбор списков =====
    ids_raw = request.GET.get('ids', '')
    numbers_raw = request.GET.get('numbers', '')

    # Оставляем только числа: мусор в параметре не должен ронять запрос.
    ids = []
    for chunk in ids_raw.split(','):
        chunk = chunk.strip()
        if chunk.isdigit():
            ids.append(int(chunk))

    # Номера заказов — строки вида 10140, 10141.
    numbers = []
    for chunk in numbers_raw.split(','):
        chunk = chunk.strip()
        if chunk:
            numbers.append(chunk)

    if not ids and not numbers:
        return JsonResponse({
            'success': False,
            'error': 'bad_request',
            'message': 'Нужен параметр ids или numbers, например ?ids=60,59 или ?numbers=10140,10141',
        }, status=400)

    # Защита от гигантского запроса: в ЛК редко больше 20 заказов.
    if len(ids) > 100 or len(numbers) > 100:
        return JsonResponse({
            'success': False,
            'error': 'too_many_ids',
            'message': 'Максимум 100 заказов за один запрос',
        }, status=400)

    # ===== Шаг 4. Собираем ответ =====
    # prefetch_related('items') не нужен для статусов, но пригодится,
    # если позже понадобится состав. Сейчас ограничились быстрым выбором.
    # Удалённые заявки тоже берём: клиент должен увидеть «Отменён», а не
    # локальный статус Moguta. Иначе после удаления заказа в ИС в личном
    # кабинете остаётся прежний статус («В обработке»), будто ничего
    # не произошло.
    #
    # Файлы и макеты по удалённым заявкам при этом не отдаются —
    # это отдельный эндпоинт client/files, там фильтр is_deleted остаётся.
    query = Q()
    if ids:
        query |= Q(moguta_order_id__in=ids)
    if numbers:
        query |= Q(moguta_order_number__in=numbers)

    web_orders = WebOrder.objects.filter(query).distinct()

    statuses = {}
    for web_order in web_orders:
        payload = get_site_status_payload(web_order)

        # Ключ по внутреннему id — для старых версий сайта и как запасной.
        if web_order.moguta_order_id:
            statuses[str(web_order.moguta_order_id)] = payload

        # Ключ по номеру — основной: он не повторяется и переживает
        # откаты базы сайта. Сайт ищет сначала по нему.
        if web_order.moguta_order_number:
            statuses[str(web_order.moguta_order_number)] = payload

    return JsonResponse({
        'success': True,
        'statuses': statuses,
    })

# ============================================================================
# ЗАГРУЗКА ФАЙЛА МАКЕТА К ПОЗИЦИИ ЗАЯВКИ
# ============================================================================

@login_required(login_url='/login/')
@require_POST
def api_upload_item_file(request, item_id):
    """
    POST /web-orders/api/item/<id>/files/upload/

    Принимает multipart/form-data:
        file             — файл (необязательно, если есть link_url)
        link_url         — ссылка на макет (необязательно, если есть файл)
        comment          — комментарий автора
        kind             — тип: layout / proof / prepress / other
        is_client_visible — '1', если файл виден клиенту

    Возвращает JSON:
        {"success": true, "id": 12, "display_name": "...", "display_size": 12345,
         "url": "https://.../media/...", "kind": "layout",
         "kind_display": "Макет", "author_kind_display": "Менеджер",
         "comment": "...", "created_at": "18.11.2026 01:00"}

    ПОЧЕМУ ОТДЕЛЬНАЯ ПРОВЕРКА РАЗМЕРА:
    nginx режет запрос по client_max_body_size (по умолчанию 1 МБ),
    но настройка может быть увеличена неаккуратно. Своя проверка
    гарантирует, что в media не попадёт файл больше разрешённого,
    даже если nginx пропустит.
    """
    import os

    item = get_object_or_404(WebOrderItem, pk=item_id)

    # Позиция «Доставка» файлов иметь не может.
    # Проверяем по названию: отдельного флага «это доставка» в модели нет.
    if not item.code and item.name.strip().lower().startswith('доставка'):
        return JsonResponse({
            'success': False,
            'error': 'К позиции «Доставка» файл приложить нельзя',
        }, status=400)

    uploaded = request.FILES.get('file')
    link_url = (request.POST.get('link_url') or '').strip()
    comment = (request.POST.get('comment') or '').strip()
    # Новый файл из формы позиции — это «макет». «Правка» отправляется
    # только через отдельное действие у конкретного файла (replace).
    kind = WebOrderItemFile.KIND_LAYOUT
    is_client_visible = request.POST.get('is_client_visible') in ('1', 'on', 'true')

    # Хотя бы что-то одно должно быть: файл или ссылка.
    if not uploaded and not link_url:
        return JsonResponse({
            'success': False,
            'error': 'Приложите файл или укажите ссылку на макет',
        }, status=400)

    # Ограничение размера.
    max_size = getattr(settings, 'WEB_ORDER_MAX_FILE_SIZE', 512 * 1024 * 1024)
    if uploaded and uploaded.size > max_size:
        return JsonResponse({
            'success': False,
            'error': 'Файл больше %s МБ' % (max_size // (1024 * 1024)),
        }, status=413)

    # Ограничение по расширению.
    allowed_ext = getattr(settings, 'WEB_ORDER_ALLOWED_FILE_EXTENSIONS', [])
    if uploaded and allowed_ext:
        ext = os.path.splitext(uploaded.name)[1].lower()
        if ext not in allowed_ext:
            return JsonResponse({
                'success': False,
                'error': 'Недопустимый тип файла: %s' % ext,
            }, status=400)

    file_obj = WebOrderItemFile(
        item=item,
        link_url=link_url,
        comment=comment,
        kind=kind,
        author_kind=WebOrderItemFile.AUTHOR_MANAGER,
        status=WebOrderItemFile.STATUS_PENDING,
        author=request.user,
        is_client_visible=is_client_visible,
    )

    if uploaded:
        # Исходное имя и размер сохраняем ДО сохранения: после
        # сохранения Django уже переименует файл в uuid.
        file_obj.original_name = uploaded.name
        file_obj.size = uploaded.size
        file_obj.content_type = getattr(uploaded, 'content_type', '') or ''
        file_obj.file = uploaded
        # Превью построит отдельный фоновый обработчик.
        file_obj.preview_pending = True
        file_obj.preview_attempts = 0

    # ========================================================================
    # ФАЙЛ, ЗАГРУЖЕННЫЙ ПОСЛЕ КОНВЕРТАЦИИ, ТОЖЕ ДОЛЖЕН ПОПАСТЬ В ЗАКАЗ
    # ========================================================================
    # Связь с изделием/товаром проставляется в момент конвертации заявки.
    # Если менеджер загружает файл уже после неё (например, клиент прислал
    # правку), связи у новой записи нет — и в карточке заказа файл
    # не появится, хотя в заявке будет.
    #
    # Решение: наследуем связь у других файлов этой же позиции. Если у
    # позиции уже есть файл, привязанный к изделию или товару, значит
    # заявка сконвертирована — и новый файл относится туда же.
    #
    # Явно исключаем пустые значения: иначе возьмём «первый попавшийся»
    # файл, у которого связи тоже нет, и ничего не изменится.
    sibling_file = (
        item.files.exclude(order_product__isnull=True).first()
        or item.files.exclude(order_tovar__isnull=True).first()
    )

    if sibling_file is not None:
        file_obj.order_product = sibling_file.order_product
        file_obj.order_tovar = sibling_file.order_tovar

    # Наследовать нечего — значит файлов у позиции ещё не было (макет
    # приложен впервые уже после конвертации). Ищем изделие/товар по коду.
    if file_obj.order_product is None and file_obj.order_tovar is None:
        from .services import attach_file_to_order

        attach_file_to_order(file_obj)

    file_obj.save()
    _move_file_comment_to_thread(
        file_obj,
        WebOrderItemFile.AUTHOR_MANAGER,
        request.user,
        is_client_visible=file_obj.is_client_visible,
    )

    _send_file_event('file_added', file_obj, request)

    return JsonResponse({
        'success': True,
        'id': file_obj.id,
        'display_name': file_obj.display_name,
        'display_size': file_obj.display_size,
        'url': file_obj.file.url if file_obj.file else '',
        'preview_url': _item_preview_url(file_obj),
        'preview_pending': bool(file_obj.preview_pending),
        # link_url и is_client_visible нужны, чтобы фронтенд мог сразу
        # нарисовать строку файла без перезагрузки страницы.
        'link_url': file_obj.link_url or '',
        'is_client_visible': file_obj.is_client_visible,
        'kind': file_obj.kind,
        'kind_display': file_obj.get_kind_display(),
        'author_kind_display': file_obj.get_author_kind_display(),
        'status': file_obj.status,
        'status_label': file_obj.manager_status_label,
        'comment': file_obj.comment,
        'created_at': timezone.localtime(file_obj.created_at).strftime('%d.%m.%Y %H:%M'),
    }, status=201)

# ============================================================================
# КОММЕНТАРИЙ К ФАЙЛУ МАКЕТА (менеджер → клиент и обратно)
# ============================================================================

@login_required(login_url='/login/')
@require_POST
def api_add_file_comment(request, file_id):
    """
    POST /web-orders/api/file/<id>/comments/add/

    Принимает:
        text              — текст комментария (обязательный)
        is_client_visible — '1', если комментарий виден клиенту

    Возвращает JSON:
        {"success": true, "id": 5, "text": "...", "author_kind": "manager",
         "author_kind_display": "Менеджер", "is_client_visible": true,
         "created_at": "18.11.2026 01:20"}

    ЗАЧЕМ ОТДЕЛЬНЫЙ ЭНДПОИНТ:
    комментарии нужны и менеджеру (уточнить правку), и клиенту (ответить).
    Один endpoint на оба случая: разница только в author_kind, который
    определяется по факту авторизации, а не приходит из формы — иначе
    клиент мог бы выдать себя за менеджера.
    """
    file_obj = get_object_or_404(WebOrderItemFile, pk=file_id)

    text = (request.POST.get('text') or '').strip()
    is_client_visible = request.POST.get('is_client_visible') in ('1', 'on', 'true')

    if not text:
        return JsonResponse({
            'success': False,
            'error': 'Комментарий не может быть пустым',
        }, status=400)

    if len(text) > 5000:
        return JsonResponse({
            'success': False,
            'error': 'Комментарий не должен превышать 5000 символов',
        }, status=400)

    comment = WebOrderItemFileComment.objects.create(
        file=file_obj,
        text=text,
        # author_kind не берём из запроса: сюда приходит только менеджер
        # (endpoint закрыт @login_required). Клиентские комментарии будут
        # приходить через отдельный публичный endpoint с сайта.
        author_kind=WebOrderItemFileComment.AUTHOR_MANAGER,
        author=request.user,
        is_client_visible=is_client_visible,
    )

    return JsonResponse({
        'success': True,
        'id': comment.id,
        'text': comment.text,
        'author_kind': comment.author_kind,
        'author_kind_display': comment.get_author_kind_display(),
        'is_client_visible': comment.is_client_visible,
        'created_at': timezone.localtime(comment.created_at).strftime('%d.%m.%Y %H:%M'),
    }, status=201)


@login_required(login_url='/login/')
@require_POST
def api_set_file_status(request, file_id):
    """POST /web-orders/api/file/<id>/status/ — статус файла менеджером."""
    file_obj = get_object_or_404(WebOrderItemFile, pk=file_id)
    status = (request.POST.get('status') or '').strip()

    try:
        set_file_status(
            file_obj,
            status,
            WebOrderItemFile.AUTHOR_MANAGER,
            request.user,
        )
    except ValueError as exc:
        return JsonResponse({'success': False, 'error': str(exc)}, status=400)

    _send_file_event('file_status_changed', file_obj, request)

    return JsonResponse({
        'success': True,
        'id': file_obj.id,
        'status': file_obj.status,
        'status_label': file_obj.manager_status_label,
        'approved_by': file_obj.approved_by_label,
        'item_layout_status': file_obj.item.computed_layout_status,
        'item_layout_label': file_obj.item.computed_layout_manager_label,
    })


@login_required(login_url='/login/')
@require_POST
def api_replace_item_file(request, file_id):
    """
    POST /web-orders/api/file/<id>/replace/

    Отправляет правку вместо конкретного файла. Старый файл помечается
    «Заменён» и скрывается от клиента, новый создаётся с ожиданием
    утверждения. Сами байты старого файла не удаляются.
    """
    target = get_object_or_404(WebOrderItemFile, pk=file_id)
    if not target.is_active:
        return JsonResponse({
            'success': False,
            'error': 'Этот файл уже заменён',
        }, status=409)

    item = target.item
    if not item.code and item.name.strip().lower().startswith('доставка'):
        return JsonResponse({
            'success': False,
            'error': 'К позиции «Доставка» файл приложить нельзя',
        }, status=400)

    uploaded = request.FILES.get('file')
    link_url = (request.POST.get('link_url') or '').strip()
    comment = (request.POST.get('comment') or '').strip()
    is_client_visible = request.POST.get('is_client_visible') in ('1', 'on', 'true')

    if not uploaded and not link_url:
        return JsonResponse({
            'success': False,
            'error': 'Приложите файл или укажите ссылку на правку',
        }, status=400)

    max_size = getattr(settings, 'WEB_ORDER_MAX_FILE_SIZE', 512 * 1024 * 1024)
    if uploaded and uploaded.size > max_size:
        return JsonResponse({
            'success': False,
            'error': 'Файл больше %s МБ' % (max_size // (1024 * 1024)),
        }, status=413)

    allowed_ext = getattr(settings, 'WEB_ORDER_ALLOWED_FILE_EXTENSIONS', [])
    if uploaded and allowed_ext:
        ext = os.path.splitext(uploaded.name)[1].lower()
        if ext not in allowed_ext:
            return JsonResponse({
                'success': False,
                'error': 'Недопустимый тип файла: %s' % ext,
            }, status=400)

    new_file = WebOrderItemFile(
        item=item,
        kind=WebOrderItemFile.KIND_PROOF,
        author_kind=WebOrderItemFile.AUTHOR_MANAGER,
        status=WebOrderItemFile.STATUS_PENDING,
        author=request.user,
        is_client_visible=is_client_visible,
        comment=comment,
        link_url=link_url,
        replaces=target,
        order_product=target.order_product,
        order_tovar=target.order_tovar,
    )

    if uploaded:
        new_file.original_name = uploaded.name
        new_file.size = uploaded.size
        new_file.content_type = getattr(uploaded, 'content_type', '') or ''
        new_file.file = uploaded
        new_file.preview_pending = True
        new_file.preview_attempts = 0

    if new_file.order_product is None and new_file.order_tovar is None:
        sibling = (
            item.files.exclude(order_product__isnull=True).first()
            or item.files.exclude(order_tovar__isnull=True).first()
        )
        if sibling is not None:
            new_file.order_product = sibling.order_product
            new_file.order_tovar = sibling.order_tovar
        else:
            from .services import attach_file_to_order
            attach_file_to_order(new_file)

    with transaction.atomic():
        new_file.save()
        _move_file_comment_to_thread(
            new_file,
            WebOrderItemFile.AUTHOR_MANAGER,
            request.user,
            is_client_visible=new_file.is_client_visible,
        )

        now = timezone.now()
        target.status = WebOrderItemFile.STATUS_REPLACED
        target.status_updated_at = now
        target.status_updated_by_kind = WebOrderItemFile.AUTHOR_MANAGER
        target.status_updated_by = request.user
        target.save(update_fields=[
            'status',
            'status_updated_at',
            'status_updated_by_kind',
            'status_updated_by',
        ])

    _send_file_event(
        'file_replaced',
        new_file,
        request,
        {'replaced_file_id': target.id},
    )

    return JsonResponse({
        'success': True,
        'id': new_file.id,
        'replaced_file_id': target.id,
        'status': new_file.status,
        'status_label': new_file.manager_status_label,
    }, status=201)

# ============================================================================
# ПРЕВЬЮ ФАЙЛА МАКЕТА
# ============================================================================
# Наружу отдаём только маленькую JPEG-картинку, а не исходный макет.
# Доступ — по короткой подписанной ссылке, как у скачивания файла.


def api_preview_item_file(request, file_id):
    """GET /web-orders/files/<id>/preview/?token=... — превью файла позиции."""
    from .upload_tokens import parse_download_token

    token = request.GET.get('token', '')
    payload = parse_download_token(token)

    if payload is None or int(payload.get('fid', 0)) != int(file_id):
        return JsonResponse({
            'success': False,
            'error': 'Ссылка недействительна или устарела',
        }, status=403)

    file_obj = get_object_or_404(WebOrderItemFile, pk=file_id)
    if not file_obj.preview:
        return JsonResponse({
            'success': False,
            'error': 'Превью не найдено',
        }, status=404)

    try:
        handle = file_obj.preview.open('rb')
    except (FileNotFoundError, OSError):
        return JsonResponse({
            'success': False,
            'error': 'Превью не найдено',
        }, status=404)

    return FileResponse(handle, content_type='image/jpeg')


def api_preview_pending_file(request, pending_id):
    """GET /web-orders/files/pending/<id>/preview/?token=..."""
    from .models import WebOrderPendingFile
    from .upload_tokens import parse_pending_preview_token

    token = request.GET.get('token', '')
    payload = parse_pending_preview_token(token)

    if payload is None or int(payload.get('pid', 0)) != int(pending_id):
        return JsonResponse({
            'success': False,
            'error': 'Ссылка недействительна или устарела',
        }, status=403)

    pending = get_object_or_404(WebOrderPendingFile, pk=pending_id)
    if not pending.preview:
        return JsonResponse({
            'success': False,
            'error': 'Превью не найдено',
        }, status=404)

    try:
        handle = pending.preview.open('rb')
    except (FileNotFoundError, OSError):
        return JsonResponse({
            'success': False,
            'error': 'Превью не найдено',
        }, status=404)

    return FileResponse(handle, content_type='image/jpeg')


def api_preview_status_item_file(request, file_id):
    """
    GET /web-orders/files/<id>/preview-status/?token=...

    Используется ЛК после загрузки правки: пока фоновая генерация идёт,
    сайт опрашивает статус и затем подставляет готовое превью.
    """
    from .upload_tokens import parse_download_token

    payload = parse_download_token(request.GET.get('token', ''))
    if payload is None or int(payload.get('fid', 0)) != int(file_id):
        return _beauty_cors(request, JsonResponse({
            'success': False,
            'error': 'Ссылка недействительна или устарела',
        }, status=403))

    file_obj = get_object_or_404(WebOrderItemFile, pk=file_id)
    return _beauty_cors(request, JsonResponse({
        'success': True,
        'preview_url': _item_preview_url(file_obj),
        'preview_pending': bool(file_obj.preview_pending),
    }))


# ============================================================================
# СКАЧИВАНИЕ ФАЙЛА МАКЕТА
# ============================================================================

def api_download_item_file(request, file_id):

    # Доступ двумя способами:
    #   1) сотрудник ИС — по логину (как раньше);
    #   2) клиент с сайта — по подписанной ссылке ?token=… (живёт 1 час).
    # Токен даёт доступ только к этому конкретному файлу.
    from .upload_tokens import parse_download_token

    token = request.GET.get('token', '')

    if token:
        payload = parse_download_token(token)
        if payload is None or int(payload.get('fid', 0)) != int(file_id):
            return JsonResponse({
                'success': False,
                'error': 'Ссылка недействительна или устарела',
            }, status=403)
    else:
        if not request.user.is_authenticated:
            from django.contrib.auth.views import redirect_to_login
            return redirect_to_login(request.get_full_path(), '/login/')

    file_obj = get_object_or_404(WebOrderItemFile, pk=file_id)
    """
    GET /web-orders/files/<id>/download/

    Отдаёт файл макета с ИСХОДНЫМ именем в заголовке Content-Disposition.

    ЗАЧЕМ ОТДЕЛЬНЫЙ ENDPOINT, А НЕ ССЫЛКА НА /media/:
      1. На диске файлы лежат под uuid — иначе два «макет.pdf» затрут
         друг друга, а имя от пользователя нельзя пускать в путь.
      2. Прямая ссылка на /media/ доступна любому, кто её узнал.
         Здесь доступ только у авторизованного сотрудника.
      3. Браузер сохраняет файл под человеческим именем
         («Реквизиты счёта ИП … .pdf»), а не «d3dedfc6….pdf».

    FileResponse отдаёт файл потоком: макет на 500 МБ не будет
    целиком прочитан в память процесса.
    """
    file_obj = get_object_or_404(WebOrderItemFile, pk=file_id)

    if not file_obj.file:
        return JsonResponse({
            'success': False,
            'error': 'У этой записи нет файла — только ссылка',
        }, status=400)

    try:
        file_obj.file.open('rb')
    except (FileNotFoundError, OSError):
        return JsonResponse({
            'success': False,
            'error': 'Файл не найден на диске',
        }, status=404)

    # filename=... Django сам закодирует кириллицу через filename*
    # (RFC 5987), поэтому русские имена сохраняются корректно.
    return FileResponse(
        file_obj.file,
        as_attachment=True,
        filename=file_obj.display_name or 'lаyout',
    )

# ============================================================================
# УДАЛЕНИЕ ФАЙЛА МАКЕТА
# ============================================================================

@login_required(login_url='/login/')
@require_POST
def api_delete_item_file(request, file_id):
    """
    POST /web-orders/files/<id>/delete/

    Удаляет запись файла и сам файл с диска.

    ЗАЧЕМ: менеджер может загрузить не тот файл, дубликат или файл,
    который клиент просил не хранить. Без удаления такие записи
    остаются в карточке навсегда.

    Файл, который клиент уже удалил (status=deleted), менеджер может
    удалить окончательно. Заменённые файлы остаются в истории.

    ВАЖНО: удаляем и физический файл — иначе диск будет забиваться
    «осиротевшими» макетами, на которые уже никто не ссылается.
    Ошибку удаления с диска не считаем фатальной: запись из базы
    всё равно должна исчезнуть.
    """
    file_obj = get_object_or_404(WebOrderItemFile, pk=file_id)

    if not file_obj.is_active and file_obj.status != WebOrderItemFile.STATUS_DELETED:
        return JsonResponse({
            'success': False,
            'error': 'Файл заменён — удалять его из истории нельзя',
        }, status=409)

    # Сначала стираем файл из хранилища, потом саму запись.
    if file_obj.file:
        try:
            file_obj.file.delete(save=False)
        except (OSError, ValueError):
            # Файла на диске уже нет — не мешаем удалению записи.
            pass

    file_obj.delete()

    return JsonResponse({
        'success': True,
        'id': file_id,
    })

# ============================================================================
# ТОКЕН ДЛЯ ПРЯМОЙ ЗАГРУЗКИ ФАЙЛОВ КЛИЕНТОМ
# ============================================================================

@csrf_exempt
@require_POST
def api_site_upload_token(request):
    """
    POST /web-orders/api/site/upload-token/

    Вызывается САЙТОМ (серверная часть, не браузером) с заголовком
    X-Sender-Token. Возвращает подписанный токен, который сайт передаст
    браузеру для прямой загрузки файлов в ИС.

    Тело JSON:
        {"cart_token": "a3f9…"}

    Ответ:
        {"success": true, "token": "…", "expires_at": 1763500000, "ttl_hours": 24}
    """
    # Сайт аутентифицируется тем же ключом, что и при отправке заявок.
    expected_sender_token = getattr(settings, 'BUKVA_SENDER_TOKEN', '')

    if not expected_sender_token:
        return JsonResponse({
            'success': False,
            'error': 'BUKVA_SENDER_TOKEN не настроен на сервере ИС',
        }, status=500)

    provided = request.headers.get('X-Sender-Token', '')
    if not hmac.compare_digest(str(provided), str(expected_sender_token)):
        return JsonResponse({
            'success': False,
            'error': 'Неверный или отсутствующий X-Sender-Token',
        }, status=403)

    try:
        data = json.loads(request.body.decode('utf-8'))
    except (json.JSONDecodeError, UnicodeDecodeError):
        return JsonResponse({
            'success': False,
            'error': 'Некорректный JSON в теле запроса',
        }, status=400)

    cart_token = (data.get('cart_token') or '').strip()
    if not cart_token:
        return JsonResponse({
            'success': False,
            'error': 'Не указан cart_token',
        }, status=400)

    from .upload_tokens import make_upload_token

    try:
        token, expires_at = make_upload_token(cart_token)
    except ValueError as e:
        return JsonResponse({
            'success': False,
            'error': str(e),
        }, status=500)

    return JsonResponse({
        'success': True,
        'token': token,
        'expires_at': expires_at,
        'ttl_hours': getattr(settings, 'WEB_ORDER_UPLOAD_TOKEN_TTL_HOURS', 24),
    })

# ============================================================================
# ЗАГРУЗКА ФАЙЛА КЛИЕНТОМ (напрямую из браузера, до оформления заказа)
# ============================================================================

# ============================================================================
# CORS ДЛЯ ЗАГРУЗКИ С САЙТА
# ============================================================================
# Браузер грузит файл с bukva-a.ru на beauty-print.ru — это кросс-доменный
# запрос. Заголовок X-Upload-Token делает его «непростым», поэтому браузер
# сначала шлёт предварительный OPTIONS и требует явного разрешения.
# Без этих заголовков Chrome блокирует запрос с ошибкой CORS.

# Разрешённые источники для загрузки файлов из браузера.
#
# ПОЧЕМУ ДВА АДРЕСА: сайт открывается и как bukva-a.ru, и как
# www.bukva-a.ru. Для браузера это РАЗНЫЕ origin, поэтому при одном
# значении запросы со «www» блокировались CORS и падали с
# net::ERR_FAILED — то есть загрузка макета не работала.
BEAUTY_UPLOAD_ALLOWED_ORIGINS = (
    'https://bukva-a.ru',
    'https://www.bukva-a.ru',
)


def _beauty_cors(request, response):
    """
    Проставляет CORS-заголовки для эндпоинтов загрузки файлов.

    Origin отражаем ровно тем адресом, с которого пришёл запрос, но только
    если он в списке разрешённых. Не из браузера (curl, серверная проверка)
    — отдаём основной домен, поведение прежнее.
    """
    origin = request.headers.get('Origin', '')

    response['Access-Control-Allow-Origin'] = (
        origin if origin in BEAUTY_UPLOAD_ALLOWED_ORIGINS
        else BEAUTY_UPLOAD_ALLOWED_ORIGINS[0]
    )
    response['Access-Control-Allow-Headers'] = 'X-Upload-Token, Content-Type'
    response['Access-Control-Allow-Methods'] = 'GET, POST, OPTIONS'
    response['Access-Control-Max-Age'] = '86400'
    response['Vary'] = 'Origin'
    return response


def _beauty_post_handler(request, impl):
    """OPTIONS/POST-обёртка для новых CORS-эндпоинтов загрузки."""
    if request.method == 'OPTIONS':
        return _beauty_cors(request, HttpResponse(status=204))

    if request.method != 'POST':
        return _beauty_cors(request, JsonResponse({
            'success': False,
            'error': 'Метод не поддерживается',
        }, status=405))

    return _beauty_cors(request, impl(request))


@csrf_exempt
@require_POST
def _api_site_upload_file_impl(request):
    """
    POST /web-orders/api/site/upload/

    Публичный эндпоинт для браузера клиента. CSRF отключён, потому что
    запрос идёт с чужого домена (bukva-a.ru). Защита — подписанный токен
    в заголовке X-Upload-Token (его выдаёт api_site_upload_token).

    Принимает multipart/form-data:
        file      — файл (либо link_url)
        link_url  — ссылка на макет
        line_uid  — ключ строки корзины (Models_Cart::addToCart)
        comment   — комментарий клиента
        kind      — тип файла (по умолчанию layout)

    Возвращает JSON с данными созданной промежуточной записи.

    ВАЖНО: здесь НЕ создаётся ни заявка, ни позиция — файл ждёт в
    WebOrderPendingFile и привяжется к позиции, когда сайт пришлёт заявку.
    """
    import os

    from .models import WebOrderPendingFile
    from .upload_tokens import parse_upload_token

    # --- Проверка токена ---
    payload = parse_upload_token(request.headers.get('X-Upload-Token', ''))

    if payload is None:
        return JsonResponse({
            'success': False,
            'error': 'Недействительный или просроченный токен загрузки',
        }, status=403)

    cart_token = payload['cart_token']

    uploaded = request.FILES.get('file')
    link_url = (request.POST.get('link_url') or '').strip()
    line_uid = (request.POST.get('line_uid') or '').strip()[:64]
    comment = (request.POST.get('comment') or '').strip()
    kind = request.POST.get('kind') or WebOrderItemFile.KIND_LAYOUT

    if not uploaded and not link_url:
        return JsonResponse({
            'success': False,
            'error': 'Приложите файл или укажите ссылку на макет',
        }, status=400)

    valid_kinds = [k for k, _ in WebOrderItemFile.KIND_CHOICES]
    if kind not in valid_kinds:
        kind = WebOrderItemFile.KIND_LAYOUT

    # Ограничение размера — то же, что у менеджера.
    max_size = getattr(settings, 'WEB_ORDER_MAX_FILE_SIZE', 512 * 1024 * 1024)
    if uploaded and uploaded.size > max_size:
        return JsonResponse({
            'success': False,
            'error': 'Файл больше %s МБ' % (max_size // (1024 * 1024)),
        }, status=413)

    # Ограничение по расширению.
    allowed_ext = getattr(settings, 'WEB_ORDER_ALLOWED_FILE_EXTENSIONS', [])
    if uploaded and allowed_ext:
        ext = os.path.splitext(uploaded.name)[1].lower()
        if ext not in allowed_ext:
            return JsonResponse({
                'success': False,
                'error': 'Недопустимый тип файла: %s' % ext,
            }, status=400)

    pending = WebOrderPendingFile(
        cart_token=cart_token,
        line_uid=line_uid,
        link_url=link_url,
        comment=comment,
        kind=kind,
    )

    if uploaded:
        # Исходное имя и размер — ДО сохранения: дальше Django
        # переименует файл в uuid.
        pending.original_name = uploaded.name
        pending.size = uploaded.size
        pending.content_type = getattr(uploaded, 'content_type', '') or ''
        pending.file = uploaded
        # Превью построит отдельный фоновый обработчик.
        pending.preview_pending = True
        pending.preview_attempts = 0

    pending.save()

    return JsonResponse(_pending_file_payload(pending), status=201)

@csrf_exempt
def api_site_upload_file(request):
    """
    Публичная обёртка: обрабатывает предварительный OPTIONS-запрос
    (CORS preflight) и проставляет заголовки разрешения на все ответы.
    """
    if request.method == 'OPTIONS':
        return _beauty_cors(request, HttpResponse(status=204))

    if request.method != 'POST':
        return _beauty_cors(request, JsonResponse({
            'success': False,
            'error': 'Метод не поддерживается',
        }, status=405))

    return _beauty_cors(request, _api_site_upload_file_impl(request))


# ============================================================================
# ЧАНКОВАЯ ЗАГРУЗКА БОЛЬШИХ ФАЙЛОВ (с докачкой)
# ============================================================================

def _site_upload_token_payload(request):
    from .upload_tokens import parse_upload_token

    return parse_upload_token(request.headers.get('X-Upload-Token', ''))


def _api_site_upload_init_impl(request):
    """
    POST /web-orders/api/site/upload/init/

    Создаёт сессию чанковой загрузки. Файл в этом запросе не передаётся:
    только имя, размер и метаданные. Возвращает upload_id, размер куска
    и количество кусков. Сам pending-файл появится только после complete.
    """
    from .models import WebOrderItemFile, WebOrderUploadSession
    from .upload_chunks import count_chunks, get_chunk_size

    payload = _site_upload_token_payload(request)
    if payload is None:
        return JsonResponse({
            'success': False,
            'error': 'Ссылка на загрузку недействительна или устарела',
        }, status=403)

    raw_name = (request.POST.get('filename') or '').strip().replace('\\', '/')
    original_name = os.path.basename(raw_name)

    if not original_name:
        return JsonResponse({
            'success': False,
            'error': 'Не указано имя файла',
        }, status=400)

    ext = os.path.splitext(original_name)[1].lower()
    allowed_ext = getattr(settings, 'WEB_ORDER_ALLOWED_FILE_EXTENSIONS', [])
    if allowed_ext and ext not in allowed_ext:
        return JsonResponse({
            'success': False,
            'error': 'Недопустимый тип файла: %s' % ext,
        }, status=400)

    try:
        size = int(request.POST.get('size', ''))
    except (TypeError, ValueError):
        size = 0

    if size <= 0:
        return JsonResponse({
            'success': False,
            'error': 'Некорректный размер файла',
        }, status=400)

    max_size = getattr(settings, 'WEB_ORDER_MAX_FILE_SIZE', 512 * 1024 * 1024)
    if size > max_size:
        return JsonResponse({
            'success': False,
            'error': 'Файл больше %s МБ' % (max_size // (1024 * 1024)),
        }, status=413)

    if len(original_name) > 255:
        if ext and len(ext) < 255:
            original_name = original_name[:255 - len(ext)] + ext
        else:
            original_name = original_name[:255]

    kind = request.POST.get('kind') or WebOrderItemFile.KIND_LAYOUT
    valid_kinds = [k for k, _ in WebOrderItemFile.KIND_CHOICES]
    if kind not in valid_kinds:
        kind = WebOrderItemFile.KIND_LAYOUT

    chunk_size = get_chunk_size()
    total_chunks = count_chunks(size, chunk_size)

    if total_chunks <= 0:
        return JsonResponse({
            'success': False,
            'error': 'Некорректный размер файла',
        }, status=400)

    session = WebOrderUploadSession.objects.create(
        cart_token=payload['cart_token'],
        line_uid=(request.POST.get('line_uid') or '').strip()[:64],
        comment=(request.POST.get('comment') or '').strip(),
        kind=kind,
        original_name=original_name,
        size=size,
        content_type=(request.POST.get('content_type') or '').strip()[:100],
        chunk_size=chunk_size,
        total_chunks=total_chunks,
    )

    return JsonResponse({
        'success': True,
        'upload_id': str(session.id),
        'chunk_size': session.chunk_size,
        'total_chunks': session.total_chunks,
        'status': session.status,
        'received_chunks': [],
    }, status=201)


def _api_site_upload_chunk_impl(request):
    """
    POST /web-orders/api/site/upload/chunk/

    Принимает один кусок. Повторный кусок с тем же индексом перезаписывает
    предыдущий — это делает ретраи безопасными. Размер куска проверяется
    на сервере, чтобы нельзя было прислать произвольный файл.
    """
    from .models import WebOrderUploadSession
    from .upload_chunks import expected_chunk_size, received_chunks, store_chunk

    payload = _site_upload_token_payload(request)
    if payload is None:
        return JsonResponse({
            'success': False,
            'error': 'Ссылка на загрузку недействительна или устарела',
        }, status=403)

    upload_id = (request.POST.get('upload_id') or '').strip()
    try:
        upload_uuid = uuid.UUID(upload_id)
    except (TypeError, ValueError):
        return JsonResponse({
            'success': False,
            'error': 'Некорректный upload_id',
        }, status=400)

    try:
        index = int(request.POST.get('index', ''))
    except (TypeError, ValueError):
        return JsonResponse({
            'success': False,
            'error': 'Некорректный номер куска',
        }, status=400)

    uploaded = request.FILES.get('chunk')
    if uploaded is None:
        return JsonResponse({
            'success': False,
            'error': 'Не передан кусок файла',
        }, status=400)

    session = WebOrderUploadSession.objects.filter(
        pk=upload_uuid,
        cart_token=payload['cart_token'],
        purpose=WebOrderUploadSession.PURPOSE_PENDING,
    ).first()
    if session is None:
        return JsonResponse({
            'success': False,
            'error': 'Сессия загрузки не найдена',
        }, status=404)

    if session.status != WebOrderUploadSession.STATUS_UPLOADING:
        return JsonResponse({
            'success': False,
            'error': 'Загрузка уже завершена или прервана',
        }, status=409)

    if index < 0 or index >= session.total_chunks:
        return JsonResponse({
            'success': False,
            'error': 'Некорректный номер куска',
        }, status=400)

    expected = expected_chunk_size(
        session.size, session.chunk_size, index, session.total_chunks,
    )
    if uploaded.size != expected:
        return JsonResponse({
            'success': False,
            'error': 'Неверный размер куска: получено %s, ожидалось %s' % (
                uploaded.size, expected,
            ),
        }, status=400)

    try:
        store_chunk(session.id, index, uploaded, expected)
    except ValueError as exc:
        return JsonResponse({
            'success': False,
            'error': str(exc),
        }, status=400)
    except OSError:
        logger.exception('Ошибка сохранения куска upload_id=%s index=%s', session.id, index)
        return JsonResponse({
            'success': False,
            'error': 'Не удалось сохранить кусок на сервере',
        }, status=500)

    return JsonResponse({
        'success': True,
        'upload_id': str(session.id),
        'index': index,
        'chunk_size': session.chunk_size,
        'total_chunks': session.total_chunks,
        'received_chunks': received_chunks(session.id, session.total_chunks),
    })


def _api_site_upload_status_impl(request):
    """POST /web-orders/api/site/upload/status/ — что уже принято."""
    from .models import WebOrderUploadSession
    from .upload_chunks import received_chunks

    payload = _site_upload_token_payload(request)
    if payload is None:
        return JsonResponse({
            'success': False,
            'error': 'Ссылка на загрузку недействительна или устарела',
        }, status=403)

    upload_id = (request.POST.get('upload_id') or '').strip()
    try:
        upload_uuid = uuid.UUID(upload_id)
    except (TypeError, ValueError):
        return JsonResponse({
            'success': False,
            'error': 'Некорректный upload_id',
        }, status=400)

    session = WebOrderUploadSession.objects.filter(
        pk=upload_uuid,
        cart_token=payload['cart_token'],
        purpose=WebOrderUploadSession.PURPOSE_PENDING,
    ).first()
    if session is None:
        return JsonResponse({
            'success': False,
            'error': 'Сессия загрузки не найдена',
        }, status=404)

    received = []
    if session.status == WebOrderUploadSession.STATUS_UPLOADING:
        received = received_chunks(session.id, session.total_chunks)

    pending_payload = None
    if session.pending is not None:
        pending_payload = _pending_file_payload(session.pending)

    return JsonResponse({
        'success': True,
        'upload_id': str(session.id),
        'status': session.status,
        'chunk_size': session.chunk_size,
        'total_chunks': session.total_chunks,
        'received_chunks': received,
        'original_name': session.original_name,
        'size': session.size,
        'pending': pending_payload,
    })


def _api_site_upload_complete_impl(request):
    """
    POST /web-orders/api/site/upload/complete/

    Проверяет наличие всех кусков, собирает файл, создаёт обычный
    WebOrderPendingFile и ставит превью в очередь. Повторный complete
    возвращает уже созданный pending-файл, а не создаёт дубль.
    """
    from django.core.files import File

    from .models import WebOrderPendingFile, WebOrderUploadSession
    from .upload_chunks import (
        assemble_chunks,
        delete_session_chunks,
        received_chunks,
    )

    payload = _site_upload_token_payload(request)
    if payload is None:
        return JsonResponse({
            'success': False,
            'error': 'Ссылка на загрузку недействительна или устарела',
        }, status=403)

    upload_id = (request.POST.get('upload_id') or '').strip()
    try:
        upload_uuid = uuid.UUID(upload_id)
    except (TypeError, ValueError):
        return JsonResponse({
            'success': False,
            'error': 'Некорректный upload_id',
        }, status=400)

    with transaction.atomic():
        session = (
            WebOrderUploadSession.objects
            .select_for_update()
            .filter(
                pk=upload_uuid,
                cart_token=payload['cart_token'],
                purpose=WebOrderUploadSession.PURPOSE_PENDING,
            )
            .first()
        )
        if session is None:
            return JsonResponse({
                'success': False,
                'error': 'Сессия загрузки не найдена',
            }, status=404)

        if session.status == WebOrderUploadSession.STATUS_COMPLETED:
            if session.pending is not None:
                return JsonResponse(_pending_file_payload(session.pending), status=200)
            return JsonResponse({
                'success': False,
                'error': 'Загрузка завершена, но файл уже удалён',
            }, status=409)

        if session.status != WebOrderUploadSession.STATUS_UPLOADING:
            return JsonResponse({
                'success': False,
                'error': 'Загрузка прервана',
            }, status=409)

        received = set(received_chunks(session.id, session.total_chunks))
        missing = [
            index for index in range(session.total_chunks)
            if index not in received
        ]
        if missing:
            return JsonResponse({
                'success': False,
                'error': 'Не все куски загружены',
                'missing_chunks': missing,
            }, status=409)

        try:
            assembled = assemble_chunks(
                session.id, session.total_chunks, session.size,
            )
        except (FileNotFoundError, ValueError) as exc:
            return JsonResponse({
                'success': False,
                'error': str(exc),
            }, status=409)
        except OSError:
            return JsonResponse({
                'success': False,
                'error': 'Не удалось собрать файл на сервере',
            }, status=500)

        pending = WebOrderPendingFile(
            cart_token=session.cart_token,
            line_uid=session.line_uid,
            comment=session.comment,
            kind=session.kind,
            original_name=session.original_name,
            size=session.size,
            content_type=session.content_type,
            preview_pending=True,
            preview_attempts=0,
        )

        try:
            with open(assembled, 'rb') as source:
                pending.file.save(session.original_name, File(source), save=False)
            pending.save()
        except Exception:
            logger.exception(
                'Не удалось сохранить собранный файл upload_id=%s',
                session.id,
            )
            try:
                if pending.file:
                    pending.file.delete(save=False)
            except (OSError, ValueError):
                pass
            try:
                assembled.unlink()
            except OSError:
                pass
            return JsonResponse({
                'success': False,
                'error': 'Не удалось сохранить собранный файл',
            }, status=500)

        session.status = WebOrderUploadSession.STATUS_COMPLETED
        session.pending = pending
        session.completed_at = timezone.now()
        session.save(update_fields=[
            'status', 'pending', 'completed_at', 'updated_at',
        ])

        transaction.on_commit(
            lambda: delete_session_chunks(session.id)
        )

        result = _pending_file_payload(pending)

    return JsonResponse(result, status=201)


@csrf_exempt
def api_site_upload_init(request):
    return _beauty_post_handler(request, _api_site_upload_init_impl)


@csrf_exempt
def api_site_upload_chunk(request):
    return _beauty_post_handler(request, _api_site_upload_chunk_impl)


@csrf_exempt
def api_site_upload_status(request):
    return _beauty_post_handler(request, _api_site_upload_status_impl)


@csrf_exempt
def api_site_upload_complete(request):
    return _beauty_post_handler(request, _api_site_upload_complete_impl)


# ============================================================================
# СПИСОК УЖЕ ЗАГРУЖЕННЫХ ФАЙЛОВ КОРЗИНЫ (для восстановления /order)
# ============================================================================

def _api_site_pending_files_impl(request):
    """
    POST /web-orders/api/site/pending-files/

    Браузер на /order после перезагрузки страницы запрашивает уже
    загруженные файлы, чтобы вернуть список и превью. Доступ — по
    подписанному X-Upload-Token конкретной корзины.
    """
    from .models import WebOrderPendingFile
    from .upload_tokens import parse_upload_token

    payload = parse_upload_token(request.headers.get('X-Upload-Token', ''))
    if payload is None:
        return JsonResponse({
            'success': False,
            'error': 'Ссылка на загрузку недействительна или устарела',
        }, status=403)

    cart_token = payload['cart_token']
    files = []

    for pending in WebOrderPendingFile.objects.filter(
        cart_token=cart_token,
    ).order_by('id'):
        files.append({
            'id': pending.id,
            'line_uid': pending.line_uid or '',
            'display_name': pending.display_name,
            'display_size': pending.display_size,
            'kind': pending.kind,
            'kind_display': pending.get_kind_display(),
            'comment': pending.comment,
            'preview_url': _pending_preview_url(pending),
            'preview_pending': bool(pending.preview_pending),
            'created_at': timezone.localtime(pending.created_at).strftime('%d.%m.%Y %H:%M'),
        })

    return JsonResponse({
        'success': True,
        'files': files,
    })


@csrf_exempt
def api_site_pending_files(request):
    """Публичная CORS-обёртка списка pending-файлов."""
    if request.method == 'OPTIONS':
        return _beauty_cors(request, HttpResponse(status=204))

    if request.method != 'POST':
        return _beauty_cors(request, JsonResponse({
            'success': False,
            'error': 'Метод не поддерживается',
        }, status=405))

    return _beauty_cors(request, _api_site_pending_files_impl(request))


# ============================================================================
# УДАЛЕНИЕ ЗАГРУЖЕННОГО ФАЙЛА КОРЗИНЫ (до оформления заказа)
# ============================================================================

def _api_site_delete_pending_file_impl(request, pending_id):
    """
    POST /web-orders/api/site/pending-files/<id>/delete/

    Удаляет pending-файл, если он ещё не привязан к позиции заказа.
    Нужно для крестика на /order: иначе удалённый в браузере файл
    остаётся в ИС и позже привязывается к заказу по line_uid.
    """
    from .models import WebOrderItemFile, WebOrderPendingFile
    from .upload_tokens import parse_upload_token

    payload = parse_upload_token(request.headers.get('X-Upload-Token', ''))
    if payload is None:
        return JsonResponse({
            'success': False,
            'error': 'Ссылка на загрузку недействительна или устарела',
        }, status=403)

    pending = WebOrderPendingFile.objects.filter(
        pk=pending_id,
        cart_token=payload['cart_token'],
    ).first()

    if pending is None:
        return JsonResponse({
            'success': False,
            'error': 'Файл не найден',
        }, status=404)

    file_name = pending.file.name if pending.file else ''
    preview_name = pending.preview.name if pending.preview else ''
    file_storage = pending.file.storage if pending.file else None
    preview_storage = pending.preview.storage if pending.preview else None

    # После оформления заказа item-файл ссылается на тот же физический
    # файл. Если он уже используется в заказе — удаляем только pending-
    # запись, сам файл не трогаем.
    file_shared = bool(
        file_name and WebOrderItemFile.objects.filter(file=file_name).exists()
    )
    preview_shared = bool(
        preview_name and WebOrderItemFile.objects.filter(preview=preview_name).exists()
    )

    pending.delete()

    if file_storage and file_name and not file_shared:
        try:
            file_storage.delete(file_name)
        except OSError:
            pass

    if preview_storage and preview_name and not preview_shared:
        try:
            preview_storage.delete(preview_name)
        except OSError:
            pass

    return JsonResponse({'success': True})


@csrf_exempt
def api_site_delete_pending_file(request, pending_id):
    """Публичная CORS-обёртка удаления pending-файла."""
    if request.method == 'OPTIONS':
        return _beauty_cors(request, HttpResponse(status=204))

    if request.method != 'POST':
        return _beauty_cors(request, JsonResponse({
            'success': False,
            'error': 'Метод не поддерживается',
        }, status=405))

    return _beauty_cors(
        request,
        _api_site_delete_pending_file_impl(request, pending_id),
    )

# ============================================================================
# ФАЙЛЫ МАКЕТОВ ДЛЯ ЛИЧНОГО КАБИНЕТА КЛИЕНТА
# ============================================================================

@csrf_exempt
def api_client_files(request):
    """
    POST /web-orders/api/client/files/

    Отдаёт сайту bukva-a.ru макеты и переписку по ним для ЛК клиента.

    ЗАПРОС (JSON):
        {"order_numbers": ["M-01074", "M-01073"]}

    ОТВЕТ (JSON):
        {
          "success": true,
          "orders": {
            "M-01074": {
              "items": [
                {"item_id": 5, "name": "Визитки…", "files": [
                   {"id": 12, "name": "макет.pdf", "size": 191234,
                    "created_at": "18.11.2026 23:42",
                    "kind": "Макет",
                    "comments": [
                       {"author": "Менеджер", "author_kind": "manager",
                        "text": "Утвердили", "created_at": "19.11.2026 10:15"}
                    ]}
                ]}
              ]
            }
          }
        }

    АВТОРИЗАЦИЯ — как у api_site_statuses: заголовок X-Beauty-Secret
    сравнивается с BUKVA_API_SECRET (hmac.compare_digest), при заданном
    BUKVA_ALLOWED_IPS дополнительно проверяется IP.

    ВАЖНО ПРО ПРИВАТНОСТЬ:
        Отдаём ТОЛЬКО записи с is_client_visible=True — и файлы, и
        комментарии. Внутренние заметки менеджера клиент видеть не должен
        ни при каких условиях, поэтому фильтр стоит в самом запросе к БД,
        а не в шаблоне.
    """
    # ===== Проверка секретного ключа =====
    expected_secret = getattr(settings, 'BUKVA_API_SECRET', '')

    if not expected_secret:
        return JsonResponse({
            'success': False,
            'error': 'server_not_configured',
            'message': 'Секретный ключ BUKVA_API_SECRET не задан в настройках',
        }, status=500)

    provided_secret = request.headers.get('X-Beauty-Secret', '')

    if not hmac.compare_digest(str(provided_secret), str(expected_secret)):
        return JsonResponse({
            'success': False,
            'error': 'unauthorized',
            'message': 'Неверный секретный ключ',
        }, status=401)

    # ===== Проверка IP (если список задан) =====
    allowed_ips = getattr(settings, 'BUKVA_ALLOWED_IPS', [])
    if allowed_ips:
        xff = request.META.get('HTTP_X_FORWARDED_FOR', '')
        client_ip = xff.split(',')[0].strip() if xff else request.META.get('REMOTE_ADDR', '')
        if client_ip not in allowed_ips:
            return JsonResponse({
                'success': False,
                'error': 'ip_not_allowed',
                'message': 'IP не разрешён',
            }, status=403)

    # ===== Разбор запроса =====
    try:
        data = json.loads(request.body.decode('utf-8'))
    except (json.JSONDecodeError, UnicodeDecodeError):
        return JsonResponse({
            'success': False,
            'error': 'bad_request',
            'message': 'Некорректный JSON',
        }, status=400)

    order_numbers = data.get('order_numbers') or []
    if not isinstance(order_numbers, list):
        order_numbers = []

    # Ограничение размера пачки: ЛК запрашивает максимум 50 заказов.
    order_numbers = [str(n).strip() for n in order_numbers[:50] if str(n).strip()]

    if not order_numbers:
        return JsonResponse({'success': True, 'orders': {}})

    orders = WebOrder.objects.filter(
        moguta_order_number__in=order_numbers,
        is_deleted=False,
    )

    result = {}

    for order in orders:
        items_data = []

        for item in order.items.all().order_by('id'):
            # Только актуальные файлы, видимые клиенту.
            files = (
                item.files
                .filter(is_client_visible=True)
                .exclude(status__in=(
                    WebOrderItemFile.STATUS_REPLACED,
                    WebOrderItemFile.STATUS_DELETED,
                ))
                .order_by('created_at')
            )

            # Позиции БЕЗ файлов тоже нужны клиенту: именно к ним он
            # прикладывает первый макет из ЛК. Поэтому continue убран —
            # ниже позиция попадёт в ответ с пустым списком files.

            files_data = []

            for file_obj in files:
                # Только комментарии, видимые клиенту и не удалённые им.
                comments = file_obj.comments.filter(
                    is_client_visible=True,
                    is_deleted=False,
                ).order_by('created_at')

                # Подписанная ссылка на скачивание: клик ведёт прямо в ИС,
                # токен живёт 1 час и действует только на этот файл.
                from .upload_tokens import make_download_token

                # Абсолютный адрес собираем от публичной константы, а не
                # от request.build_absolute_uri(): за nginx Django считает
                # схему http, и клиент на https-странице получал ссылку
                # http://, которую браузер блокирует (mixed content).
                download_path = '%s/web-orders/files/%d/download/?token=%s' % (
                    getattr(settings, 'WEB_ORDER_PUBLIC_BASE_URL', 'https://beauty-print.ru'),
                    file_obj.id,
                    make_download_token(file_obj.id),
                )

                preview_status_path = '%s/web-orders/files/%d/preview-status/?token=%s' % (
                    getattr(settings, 'WEB_ORDER_PUBLIC_BASE_URL', 'https://beauty-print.ru'),
                    file_obj.id,
                    make_download_token(file_obj.id),
                )

                files_data.append({
                    'id': file_obj.id,
                    'name': file_obj.display_name,
                    'size': file_obj.display_size,
                    # Комментарий, оставленный при загрузке файла
                    # (клиент или менеджер). Переписка — отдельно в comments.
                    'comment': file_obj.comment,
                    'download_url': download_path,
                    'preview_url': _item_preview_url(file_obj),
                    'preview_pending': bool(file_obj.preview_pending),
                    'preview_status_url': preview_status_path,
                    'kind': file_obj.get_kind_display(),
                    'link_url': file_obj.link_url or '',
                    'author_kind': file_obj.author_kind,
                    'author_label': (
                        'Из типографии'
                        if file_obj.author_kind == WebOrderItemFile.AUTHOR_MANAGER
                        else 'Загрузили вы'
                    ),
                    'status': file_obj.status,
                    'status_label': file_obj.client_status_label,
                    'can_comment': client_can_comment_file(file_obj),
                    'can_approve': client_can_approve_file(file_obj),
                    'can_delete_file': client_can_delete_file(file_obj),
                    'created_at': timezone.localtime(file_obj.created_at).strftime('%d.%m.%Y %H:%M'),
                    'comments': [
                        _client_comment_data(c, file_obj)
                        for c in comments
                    ],
                })

            # Токен на загрузку правки именно к этой позиции.
            # Отдаём сразу вместе с файлами: иначе ЛК пришлось бы делать
            # отдельный HTTP-запрос на каждую позицию каждого заказа.
            # 24 часа — как у загрузки из корзины: успевает докачка
            # после перезагрузки страницы.
            from .upload_tokens import make_order_upload_token

            try:
                item_upload_token, item_upload_expires = make_order_upload_token(
                    order.moguta_order_number,
                    item.id,
                )
            except ValueError:
                item_upload_token = ''
                item_upload_expires = 0

            items_data.append({
                'item_id': item.id,
                'name': item.name or 'Позиция',
                # Ключ строки корзины: по нему ЛК сопоставляет позицию
                # заказа Moguta с позицией в ИС. Пустая строка у старых
                # позиций — для них ЛК использует порядок.
                'line_uid': item.line_uid or '',
                'upload_token': item_upload_token,
                'upload_expires_at': item_upload_expires,
                'layout_status': item.computed_layout_status,
                'layout_label': item.computed_layout_label,
                'files': files_data,
            })

        result[order.moguta_order_number] = {'items': items_data}

    return JsonResponse({
        'success': True,
        'orders': result,
    })    

# ============================================================================
# ВЫДАЧА НОМЕРА ЗАКАЗА ДЛЯ САЙТА
# ============================================================================

@csrf_exempt
def api_site_next_order_number(request):
    """
    POST /web-orders/api/site/next-order-number/

    Сайт просит номер перед созданием заказа в Moguta. Номер выдаёт ИС —
    единственный источник: и сайт, и ручные заказы в ИС берут номера
    из одной последовательности (orders_number_seq), поэтому пересечений
    быть не может.

    ТЕЛО (JSON):
        {"cart_token": "72ef8e9565cf615116b97a174b61e55c"}

    ОТВЕТ:
        {"success": true, "number": "10001"}

    ИДЕМПОТЕНТНОСТЬ:
        повторный запрос с тем же cart_token возвращает тот же номер.
        Это защищает от двух номеров, когда ответ потерялся по сети.

    ДЫРЫ ДОПУСТИМЫ:
        номер не возвращается в оборот, если заказ так и не создан.
        Так решено: номера заказов не обязаны идти без пропусков.
    """
    if request.method != 'POST':
        return JsonResponse({
            'success': False,
            'error': 'Метод не поддерживается',
        }, status=405)

    expected_secret = getattr(settings, 'BUKVA_API_SECRET', '')

    if not expected_secret:
        return JsonResponse({
            'success': False,
            'error': 'server_not_configured',
        }, status=500)

    provided_secret = request.headers.get('X-Beauty-Secret', '')

    if not hmac.compare_digest(str(provided_secret), str(expected_secret)):
        return JsonResponse({
            'success': False,
            'error': 'unauthorized',
        }, status=401)

    allowed_ips = getattr(settings, 'BUKVA_ALLOWED_IPS', [])
    if allowed_ips:
        xff = request.META.get('HTTP_X_FORWARDED_FOR', '')
        client_ip = xff.split(',')[0].strip() if xff else request.META.get('REMOTE_ADDR', '')
        if client_ip not in allowed_ips:
            return JsonResponse({
                'success': False,
                'error': 'ip_not_allowed',
            }, status=403)

    try:
        data = json.loads(request.body.decode('utf-8'))
    except (json.JSONDecodeError, UnicodeDecodeError):
        return JsonResponse({
            'success': False,
            'error': 'Некорректный JSON',
        }, status=400)

    cart_token = (data.get('cart_token') or '').strip()[:64]

    if not cart_token:
        return JsonResponse({
            'success': False,
            'error': 'Не указан cart_token',
        }, status=400)

    # ===== Идемпотентность =====
    # Уже выдавали номер этой корзине — возвращаем его же.
    existing = OrderNumberAllocation.objects.filter(cart_token=cart_token).first()
    if existing is not None:
        return JsonResponse({
            'success': True,
            'number': existing.number,
            'reused': True,
        })

    from orders.models import allocate_order_number

    number = allocate_order_number()

    try:
        OrderNumberAllocation.objects.create(
            cart_token=cart_token,
            number=number,
        )
    except IntegrityError:
        # Параллельный запрос успел первым — отдаём его номер.
        # Наш только что выданный номер остаётся «сгоревшим», это нормально.
        existing = OrderNumberAllocation.objects.filter(cart_token=cart_token).first()
        if existing is not None:
            return JsonResponse({
                'success': True,
                'number': existing.number,
                'reused': True,
            })
        return JsonResponse({
            'success': False,
            'error': 'Не удалось выдать номер',
        }, status=500)

    return JsonResponse({
        'success': True,
        'number': number,
        'reused': False,
    })

# ============================================================================
# ТОКЕН НА ЗАГРУЗКУ ПРАВКИ К ЗАКАЗУ (для ЛК клиента)
# ============================================================================

@csrf_exempt
def api_site_order_upload_token(request):
    """
    POST /web-orders/api/site/order-upload-token/

    Вызывается сайтом (серверная часть) с заголовком X-Beauty-Secret.

    Тело JSON:
        {"order_number": "M-01074", "item_id": 23}

    Ответ:
        {"success": true, "token": "…", "expires_at": 1234567890}

    ПРОВЕРКИ:
        1. секрет сайта;
        2. заказ с таким номером существует;
        3. позиция принадлежит именно этому заказу — иначе, зная чужой
           item_id, можно было бы приложить файл в чужой заказ.
    """
    if request.method != 'POST':
        return JsonResponse({
            'success': False,
            'error': 'Метод не поддерживается',
        }, status=405)

    # ===== Проверка секрета =====
    expected_secret = getattr(settings, 'BUKVA_API_SECRET', '')

    if not expected_secret:
        return JsonResponse({
            'success': False,
            'error': 'server_not_configured',
        }, status=500)

    provided_secret = request.headers.get('X-Beauty-Secret', '')

    if not hmac.compare_digest(str(provided_secret), str(expected_secret)):
        return JsonResponse({
            'success': False,
            'error': 'unauthorized',
        }, status=401)

    # ===== Разбор запроса =====
    try:
        data = json.loads(request.body.decode('utf-8'))
    except (json.JSONDecodeError, UnicodeDecodeError):
        return JsonResponse({
            'success': False,
            'error': 'Некорректный JSON',
        }, status=400)

    order_number = str(data.get('order_number') or '').strip()

    try:
        item_id = int(data.get('item_id') or 0)
    except (TypeError, ValueError):
        item_id = 0

    if not order_number or item_id <= 0:
        return JsonResponse({
            'success': False,
            'error': 'Нужны order_number и item_id',
        }, status=400)

    # ===== Проверка, что позиция принадлежит заказу =====
    order = WebOrder.objects.filter(
        moguta_order_number=order_number,
        is_deleted=False,
    ).first()

    if order is None:
        return JsonResponse({
            'success': False,
            'error': 'Заказ не найден',
        }, status=404)

    item = order.items.filter(pk=item_id).first()

    if item is None:
        return JsonResponse({
            'success': False,
            'error': 'Позиция не принадлежит этому заказу',
        }, status=403)

    from .upload_tokens import make_order_upload_token

    try:
        token, expires_at = make_order_upload_token(order_number, item.id)
    except ValueError as e:
        return JsonResponse({
            'success': False,
            'error': str(e),
        }, status=500)

    return JsonResponse({
        'success': True,
        'token': token,
        'expires_at': expires_at,
    })

# ============================================================================
# ЗАГРУЗКА ПРАВКИ МАКЕТА К ЗАКАЗУ (из ЛК клиента)
# ============================================================================

def _order_file_payload(file_obj):
    """Ответ по файлу, загруженному в ЛК: одинаковый для старой и чанковой загрузки."""
    from .upload_tokens import make_download_token

    download_token = make_download_token(file_obj.id)
    base_url = getattr(settings, 'WEB_ORDER_PUBLIC_BASE_URL', 'https://beauty-print.ru')

    download_path = '%s/web-orders/files/%d/download/?token=%s' % (
        base_url, file_obj.id, download_token,
    )
    preview_status_path = '%s/web-orders/files/%d/preview-status/?token=%s' % (
        base_url, file_obj.id, download_token,
    )

    return {
        'success': True,
        'id': file_obj.id,
        'name': file_obj.display_name,
        'size': file_obj.display_size,
        'comment': file_obj.comment,
        'author_kind': file_obj.author_kind,
        'status': file_obj.status,
        'status_label': file_obj.client_status_label,
        'download_url': download_path,
        'preview_url': _item_preview_url(file_obj),
        'preview_pending': bool(file_obj.preview_pending),
        'preview_status_url': preview_status_path,
    }


def _finish_client_order_file(order, item, file_obj, request):
    """
    Общая часть старой и чанковой загрузки правки в ЛК:
    привязка к изделию/товару, сохранение, статус «на проверке»,
    уведомление открытых вкладок /web-orders/ и ответ клиенту.
    """
    # Если заявка уже сконвертирована — привязываем к тому же
    # изделию/товару, что и остальные файлы позиции, иначе правка
    # не появится в карточке заказа.
    sibling_file = (
        item.files.exclude(order_product__isnull=True).first()
        or item.files.exclude(order_tovar__isnull=True).first()
    )

    if sibling_file is not None:
        file_obj.order_product = sibling_file.order_product
        file_obj.order_tovar = sibling_file.order_tovar

    # Наследовать нечего — значит файлов у позиции ещё не было (макет
    # приложен впервые уже после конвертации). Ищем изделие/товар по коду.
    if file_obj.order_product is None and file_obj.order_tovar is None:
        from .services import attach_file_to_order

        attach_file_to_order(file_obj)

    file_obj.save()
    _move_file_comment_to_thread(
        file_obj,
        WebOrderItemFile.AUTHOR_CLIENT,
        is_client_visible=True,
    )

    # Правка от клиента — снова «на проверке», даже если макет был
    # утверждён: файл изменился, проверять заново.
    item.mark_layout_checking()
    # Сообщаем всем открытым вкладкам /web-orders/ и /orders/, что клиент
    # приложил файл. Менеджер узнаёт об этом сразу.
    _send_file_event(
        'file_added',
        file_obj,
        request,
        {'file_name': file_obj.display_name},
        actor_name='Клиент',
    )

    return _order_file_payload(file_obj)


def _client_order_file_from_token(request, file_id):
    """Проверяет X-Upload-Token и возвращает файл своей позиции."""
    from .upload_tokens import parse_order_upload_token

    payload = parse_order_upload_token(request.headers.get('X-Upload-Token', ''))
    if payload is None:
        return None, JsonResponse({
            'success': False,
            'error': 'Недействительный или просроченный токен',
        }, status=403)

    order = WebOrder.objects.filter(
        moguta_order_number=payload['on'],
        is_deleted=False,
    ).first()
    if order is None:
        return None, JsonResponse({
            'success': False,
            'error': 'Заявка не найдена',
        }, status=404)

    item = WebOrderItem.objects.filter(
        pk=payload['iid'],
        web_order=order,
    ).first()
    if item is None:
        return None, JsonResponse({
            'success': False,
            'error': 'Позиция заявки не найдена',
        }, status=404)

    file_obj = item.files.filter(
        pk=file_id,
        is_client_visible=True,
    ).first()
    if file_obj is None:
        return None, JsonResponse({
            'success': False,
            'error': 'Файл не найден',
        }, status=404)

    return file_obj, None


def _client_comment_data(comment, file_obj):
    can_delete = (
        comment.author_kind == WebOrderItemFileComment.AUTHOR_CLIENT
        and client_can_comment_file(file_obj)
    )
    return {
        'id': comment.id,
        'author': (
            'Типография'
            if comment.author_kind == WebOrderItemFileComment.AUTHOR_MANAGER
            else 'Вы'
        ),
        'author_kind': comment.author_kind,
        'text': comment.text,
        'created_at': timezone.localtime(comment.created_at).strftime('%d.%m.%Y %H:%M'),
        'can_delete': can_delete,
    }


def _api_site_file_comment_impl(request, file_id):
    file_obj, error = _client_order_file_from_token(request, file_id)
    if error:
        return error

    if not client_can_comment_file(file_obj):
        return JsonResponse({
            'success': False,
            'error': 'Комментарии к этому файлу закрыты после проверки или утверждения',
        }, status=409)

    try:
        data = json.loads(request.body.decode('utf-8')) if request.body else {}
    except (ValueError, UnicodeDecodeError):
        data = {}
    text = (data.get('text') or request.POST.get('text') or '').strip()

    if not text:
        return JsonResponse({
            'success': False,
            'error': 'Комментарий не может быть пустым',
        }, status=400)

    if len(text) > 5000:
        return JsonResponse({
            'success': False,
            'error': 'Комментарий слишком длинный',
        }, status=400)

    comment = WebOrderItemFileComment.objects.create(
        file=file_obj,
        text=text,
        author_kind=WebOrderItemFileComment.AUTHOR_CLIENT,
        is_client_visible=True,
    )

    _send_file_event(
        'file_commented',
        file_obj,
        request,
        {'comment_id': comment.id},
        actor_name='Клиент',
    )

    return JsonResponse({
        'success': True,
        'comment': _client_comment_data(comment, file_obj),
    }, status=201)


def _api_site_file_comment_delete_impl(request, file_id, comment_id):
    file_obj, error = _client_order_file_from_token(request, file_id)
    if error:
        return error

    comment = file_obj.comments.filter(
        pk=comment_id,
        author_kind=WebOrderItemFileComment.AUTHOR_CLIENT,
        is_deleted=False,
    ).first()
    if comment is None:
        return JsonResponse({
            'success': False,
            'error': 'Комментарий не найден',
        }, status=404)

    if not client_can_comment_file(file_obj):
        return JsonResponse({
            'success': False,
            'error': 'После проверки или утверждения файла комментарии удалять нельзя',
        }, status=409)

    comment.is_deleted = True
    comment.deleted_at = timezone.now()
    comment.save(update_fields=['is_deleted', 'deleted_at'])

    _send_file_event(
        'file_comment_deleted',
        file_obj,
        request,
        {'comment_id': comment.id},
        actor_name='Клиент',
    )

    return JsonResponse({'success': True})


def _api_site_file_approve_impl(request, file_id):
    file_obj, error = _client_order_file_from_token(request, file_id)
    if error:
        return error

    if not client_can_approve_file(file_obj):
        return JsonResponse({
            'success': False,
            'error': 'Этот файл уже утверждён или не ожидает утверждения',
        }, status=409)

    set_file_status(
        file_obj,
        WebOrderItemFile.STATUS_APPROVED,
        WebOrderItemFile.AUTHOR_CLIENT,
    )

    _send_file_event(
        'file_approved',
        file_obj,
        request,
        actor_name='Клиент',
    )

    return JsonResponse({
        'success': True,
        'status': file_obj.status,
        'status_label': file_obj.client_status_label,
        'can_comment': client_can_comment_file(file_obj),
        'can_approve': client_can_approve_file(file_obj),
    })


def _api_site_file_delete_impl(request, file_id):
    file_obj, error = _client_order_file_from_token(request, file_id)
    if error:
        return error

    if not client_can_delete_file(file_obj):
        return JsonResponse({
            'success': False,
            'error': 'Удалить можно только свой файл до финального статуса',
        }, status=409)

    now = timezone.now()
    file_obj.status = WebOrderItemFile.STATUS_DELETED
    file_obj.status_updated_at = now
    file_obj.status_updated_by_kind = WebOrderItemFile.AUTHOR_CLIENT
    file_obj.status_updated_by = None
    file_obj.save(update_fields=[
        'status',
        'status_updated_at',
        'status_updated_by_kind',
        'status_updated_by',
    ])

    _send_file_event(
        'file_deleted',
        file_obj,
        request,
        actor_name='Клиент',
    )

    return JsonResponse({'success': True})


@csrf_exempt
def api_site_file_comment(request, file_id):
    return _beauty_post_handler(
        request,
        lambda req: _api_site_file_comment_impl(req, file_id),
    )


@csrf_exempt
def api_site_file_comment_delete(request, file_id, comment_id):
    return _beauty_post_handler(
        request,
        lambda req: _api_site_file_comment_delete_impl(req, file_id, comment_id),
    )


@csrf_exempt
def api_site_file_approve(request, file_id):
    return _beauty_post_handler(
        request,
        lambda req: _api_site_file_approve_impl(req, file_id),
    )


@csrf_exempt
def api_site_file_delete(request, file_id):
    return _beauty_post_handler(
        request,
        lambda req: _api_site_file_delete_impl(req, file_id),
    )


@csrf_exempt
def _api_site_order_upload_impl(request):
    """
    POST /web-orders/api/site/order-upload/

    Браузер клиента шлёт файл напрямую в ИС с заголовком X-Upload-Token
    (токен выдаёт api_site_order_upload_token для конкретной позиции).

    Поля формы:
        file    — файл (либо link_url)
        comment — комментарий клиента

    Создаёт обычный WebOrderItemFile с author_kind=client и
    is_client_visible=True: менеджер видит правку в заявке, клиент —
    в ЛК, при конвертации файл уедет в изделие вместе с остальными.
    """
    import os

    from .upload_tokens import parse_order_upload_token

    payload = parse_order_upload_token(request.headers.get('X-Upload-Token', ''))

    if payload is None:
        return JsonResponse({
            'success': False,
            'error': 'Ссылка на загрузку недействительна или устарела',
        }, status=403)

    # ===== Проверяем заказ и позицию из токена =====
    order = WebOrder.objects.filter(
        moguta_order_number=payload['on'],
        is_deleted=False,
    ).first()

    if order is None:
        return JsonResponse({
            'success': False,
            'error': 'Заказ не найден',
        }, status=404)

    item = order.items.filter(pk=int(payload['iid'])).first()

    if item is None:
        return JsonResponse({
            'success': False,
            'error': 'Позиция не найдена',
        }, status=404)

    if item.computed_layout_status == WebOrderItem.LAYOUT_CHECKED:
        return JsonResponse({
            'success': False,
            'error': 'Макет проверен — загрузка новых файлов закрыта',
        }, status=409)

    uploaded = request.FILES.get('file')
    link_url = (request.POST.get('link_url') or '').strip()
    comment = (request.POST.get('comment') or '').strip()

    if not uploaded and not link_url:
        return JsonResponse({
            'success': False,
            'error': 'Приложите файл или укажите ссылку',
        }, status=400)

    max_size = getattr(settings, 'WEB_ORDER_MAX_FILE_SIZE', 512 * 1024 * 1024)
    if uploaded and uploaded.size > max_size:
        return JsonResponse({
            'success': False,
            'error': 'Файл больше %s МБ' % (max_size // (1024 * 1024)),
        }, status=413)

    allowed_ext = getattr(settings, 'WEB_ORDER_ALLOWED_FILE_EXTENSIONS', [])
    if uploaded and allowed_ext:
        ext = os.path.splitext(uploaded.name)[1].lower()
        if ext not in allowed_ext:
            return JsonResponse({
                'success': False,
                'error': 'Недопустимый тип файла: %s' % ext,
            }, status=400)

    file_obj = WebOrderItemFile(
        item=item,
        kind=(
            WebOrderItemFile.KIND_PROOF
            if item.files.exclude(status=WebOrderItemFile.STATUS_REPLACED).exists()
            else WebOrderItemFile.KIND_LAYOUT
        ),
        author_kind=WebOrderItemFile.AUTHOR_CLIENT,
        status=WebOrderItemFile.STATUS_PENDING,
        is_client_visible=True,
        comment=comment,
        link_url=link_url,
    )

    if uploaded:
        file_obj.original_name = uploaded.name
        file_obj.size = uploaded.size
        file_obj.content_type = getattr(uploaded, 'content_type', '') or ''
        file_obj.file = uploaded
        # Превью построит отдельный фоновый обработчик.
        file_obj.preview_pending = True
        file_obj.preview_attempts = 0

    result = _finish_client_order_file(order, item, file_obj, request)
    return JsonResponse(result, status=201)


@csrf_exempt
def api_site_order_upload(request):
    """
    Публичная обёртка: CORS-preflight и заголовки разрешения.
    """
    if request.method == 'OPTIONS':
        return _beauty_cors(request, HttpResponse(status=204))

    if request.method != 'POST':
        return _beauty_cors(request, JsonResponse({
            'success': False,
            'error': 'Метод не поддерживается',
        }, status=405))

    return _beauty_cors(request, _api_site_order_upload_impl(request))


# ============================================================================
# ЧАНКОВАЯ ЗАГРУЗКА ПРАВКИ В ЛК (с докачкой)
# ============================================================================

def _order_upload_token_payload(request):
    from .upload_tokens import parse_order_upload_token

    return parse_order_upload_token(request.headers.get('X-Upload-Token', ''))


def _order_upload_metadata(request):
    """Проверяет имя, размер и расширение файла для загрузки в ЛК."""
    raw_name = (request.POST.get('filename') or '').strip().replace('\\', '/')
    original_name = os.path.basename(raw_name)

    if not original_name:
        return None, JsonResponse({
            'success': False,
            'error': 'Не указано имя файла',
        }, status=400)

    ext = os.path.splitext(original_name)[1].lower()
    allowed_ext = getattr(settings, 'WEB_ORDER_ALLOWED_FILE_EXTENSIONS', [])
    if allowed_ext and ext not in allowed_ext:
        return None, JsonResponse({
            'success': False,
            'error': 'Недопустимый тип файла: %s' % ext,
        }, status=400)

    try:
        size = int(request.POST.get('size', ''))
    except (TypeError, ValueError):
        size = 0

    if size <= 0:
        return None, JsonResponse({
            'success': False,
            'error': 'Некорректный размер файла',
        }, status=400)

    max_size = getattr(settings, 'WEB_ORDER_MAX_FILE_SIZE', 512 * 1024 * 1024)
    if size > max_size:
        return None, JsonResponse({
            'success': False,
            'error': 'Файл больше %s МБ' % (max_size // (1024 * 1024)),
        }, status=413)

    if len(original_name) > 255:
        if ext and len(ext) < 255:
            original_name = original_name[:255 - len(ext)] + ext
        else:
            original_name = original_name[:255]

    return {
        'original_name': original_name,
        'size': size,
        'comment': (request.POST.get('comment') or '').strip(),
        'content_type': (request.POST.get('content_type') or '').strip()[:100],
    }, None


def _order_upload_session(request, upload_id, lock=False):
    """Находит сессию ЛК по upload_id и проверяет привязку к позиции из токена."""
    from .models import WebOrderUploadSession

    payload = _order_upload_token_payload(request)
    if payload is None:
        return None, JsonResponse({
            'success': False,
            'error': 'Ссылка на загрузку недействительна или устарела',
        }, status=403)

    try:
        upload_uuid = uuid.UUID(str(upload_id or '').strip())
    except (TypeError, ValueError):
        return None, JsonResponse({
            'success': False,
            'error': 'Некорректный upload_id',
        }, status=400)

    queryset = WebOrderUploadSession.objects.filter(
        pk=upload_uuid,
        purpose=WebOrderUploadSession.PURPOSE_ORDER,
        order_number=payload['on'],
        order_item_id=int(payload['iid']),
    )
    if lock:
        queryset = queryset.select_for_update()

    session = queryset.first()
    if session is None:
        return None, JsonResponse({
            'success': False,
            'error': 'Сессия загрузки не найдена',
        }, status=404)

    return session, None


def _api_site_order_upload_init_impl(request):
    """POST /web-orders/api/site/order-upload/init/ — сессия загрузки в ЛК."""
    from .models import WebOrder, WebOrderItemFile, WebOrderUploadSession
    from .upload_chunks import count_chunks, get_chunk_size

    payload = _order_upload_token_payload(request)
    if payload is None:
        return JsonResponse({
            'success': False,
            'error': 'Ссылка на загрузку недействительна или устарела',
        }, status=403)

    order = WebOrder.objects.filter(
        moguta_order_number=payload['on'],
        is_deleted=False,
    ).first()
    if order is None:
        return JsonResponse({
            'success': False,
            'error': 'Заказ не найден',
        }, status=404)

    item = order.items.filter(pk=int(payload['iid'])).first()
    if item is None:
        return JsonResponse({
            'success': False,
            'error': 'Позиция не найдена',
        }, status=404)

    if item.computed_layout_status == WebOrderItem.LAYOUT_CHECKED:
        return JsonResponse({
            'success': False,
            'error': 'Макет проверен — загрузка новых файлов закрыта',
        }, status=409)

    metadata, error_response = _order_upload_metadata(request)
    if error_response is not None:
        return error_response

    chunk_size = get_chunk_size()
    total_chunks = count_chunks(metadata['size'], chunk_size)
    if total_chunks <= 0:
        return JsonResponse({
            'success': False,
            'error': 'Некорректный размер файла',
        }, status=400)

    session = WebOrderUploadSession.objects.create(
        purpose=WebOrderUploadSession.PURPOSE_ORDER,
        cart_token='',
        line_uid='',
        comment=metadata['comment'],
        kind=WebOrderItemFile.KIND_LAYOUT,
        original_name=metadata['original_name'],
        size=metadata['size'],
        content_type=metadata['content_type'],
        chunk_size=chunk_size,
        total_chunks=total_chunks,
        order_number=payload['on'],
        order_item=item,
    )

    return JsonResponse({
        'success': True,
        'upload_id': str(session.id),
        'chunk_size': session.chunk_size,
        'total_chunks': session.total_chunks,
        'status': session.status,
        'received_chunks': [],
    }, status=201)


def _api_site_order_upload_chunk_impl(request):
    """POST /web-orders/api/site/order-upload/chunk/ — один кусок правки."""
    from .upload_chunks import expected_chunk_size, received_chunks, store_chunk

    session, error_response = _order_upload_session(
        request, request.POST.get('upload_id'),
    )
    if error_response is not None:
        return error_response

    try:
        index = int(request.POST.get('index', ''))
    except (TypeError, ValueError):
        return JsonResponse({
            'success': False,
            'error': 'Некорректный номер куска',
        }, status=400)

    if session.status != session.STATUS_UPLOADING:
        return JsonResponse({
            'success': False,
            'error': 'Загрузка уже завершена или прервана',
        }, status=409)

    if index < 0 or index >= session.total_chunks:
        return JsonResponse({
            'success': False,
            'error': 'Некорректный номер куска',
        }, status=400)

    uploaded = request.FILES.get('chunk')
    if uploaded is None:
        return JsonResponse({
            'success': False,
            'error': 'Не передан кусок файла',
        }, status=400)

    expected = expected_chunk_size(
        session.size, session.chunk_size, index, session.total_chunks,
    )
    if uploaded.size != expected:
        return JsonResponse({
            'success': False,
            'error': 'Неверный размер куска: получено %s, ожидалось %s' % (
                uploaded.size, expected,
            ),
        }, status=400)

    try:
        store_chunk(session.id, index, uploaded, expected)
    except ValueError as exc:
        return JsonResponse({
            'success': False,
            'error': str(exc),
        }, status=400)
    except OSError:
        logger.exception(
            'Ошибка сохранения куска ЛК upload_id=%s index=%s',
            session.id, index,
        )
        return JsonResponse({
            'success': False,
            'error': 'Не удалось сохранить кусок на сервере',
        }, status=500)

    return JsonResponse({
        'success': True,
        'upload_id': str(session.id),
        'index': index,
        'chunk_size': session.chunk_size,
        'total_chunks': session.total_chunks,
        'received_chunks': received_chunks(session.id, session.total_chunks),
    })


def _api_site_order_upload_status_impl(request):
    """POST /web-orders/api/site/order-upload/status/ — что уже принято."""
    from .upload_chunks import received_chunks

    session, error_response = _order_upload_session(
        request, request.POST.get('upload_id'),
    )
    if error_response is not None:
        return error_response

    received = []
    if session.status == session.STATUS_UPLOADING:
        received = received_chunks(session.id, session.total_chunks)

    order_file_payload = None
    if session.order_file is not None:
        order_file_payload = _order_file_payload(session.order_file)

    return JsonResponse({
        'success': True,
        'upload_id': str(session.id),
        'status': session.status,
        'chunk_size': session.chunk_size,
        'total_chunks': session.total_chunks,
        'received_chunks': received,
        'original_name': session.original_name,
        'size': session.size,
        'order_file': order_file_payload,
    })


@transaction.atomic
def _api_site_order_upload_complete_impl(request):
    """POST /web-orders/api/site/order-upload/complete/ — сборка и файл ЛК."""
    from django.core.files import File

    from .models import WebOrder, WebOrderItemFile
    from .upload_chunks import (
        assemble_chunks,
        delete_session_chunks,
        received_chunks,
    )

    session, error_response = _order_upload_session(
        request, request.POST.get('upload_id'), lock=True,
    )
    if error_response is not None:
        return error_response

    if session.status == session.STATUS_COMPLETED:
        if session.order_file is not None:
            return JsonResponse(_order_file_payload(session.order_file), status=200)
        return JsonResponse({
            'success': False,
            'error': 'Загрузка завершена, но файл уже удалён',
        }, status=409)

    if session.status != session.STATUS_UPLOADING:
        return JsonResponse({
            'success': False,
            'error': 'Загрузка прервана',
        }, status=409)

    item = session.order_item
    if item is None:
        return JsonResponse({
            'success': False,
            'error': 'Позиция заказа уже удалена',
        }, status=404)

    if item.computed_layout_status == WebOrderItem.LAYOUT_CHECKED:
        return JsonResponse({
            'success': False,
            'error': 'Макет проверен — загрузка новых файлов закрыта',
        }, status=409)

    order = WebOrder.objects.filter(
        pk=item.web_order_id,
        is_deleted=False,
    ).first()
    if order is None:
        return JsonResponse({
            'success': False,
            'error': 'Заказ не найден',
        }, status=404)

    received = set(received_chunks(session.id, session.total_chunks))
    missing = [
        index for index in range(session.total_chunks)
        if index not in received
    ]
    if missing:
        return JsonResponse({
            'success': False,
            'error': 'Не все куски загружены',
            'missing_chunks': missing,
        }, status=409)

    try:
        assembled = assemble_chunks(
            session.id, session.total_chunks, session.size,
        )
    except (FileNotFoundError, ValueError) as exc:
        return JsonResponse({
            'success': False,
            'error': str(exc),
        }, status=409)
    except OSError:
        return JsonResponse({
            'success': False,
            'error': 'Не удалось собрать файл на сервере',
        }, status=500)

    file_obj = WebOrderItemFile(
        item=item,
        kind=(
            WebOrderItemFile.KIND_PROOF
            if item.files.exclude(status=WebOrderItemFile.STATUS_REPLACED).exists()
            else WebOrderItemFile.KIND_LAYOUT
        ),
        author_kind=WebOrderItemFile.AUTHOR_CLIENT,
        status=WebOrderItemFile.STATUS_PENDING,
        is_client_visible=True,
        comment=session.comment,
        link_url='',
        original_name=session.original_name,
        size=session.size,
        content_type=session.content_type,
        preview_pending=True,
        preview_attempts=0,
    )

    try:
        with open(assembled, 'rb') as source:
            file_obj.file.save(session.original_name, File(source), save=False)
        result = _finish_client_order_file(order, item, file_obj, request)
        session.status = session.STATUS_COMPLETED
        session.order_file = file_obj
        session.completed_at = timezone.now()
        session.save(update_fields=[
            'status', 'order_file', 'completed_at', 'updated_at',
        ])
        transaction.on_commit(
            lambda: delete_session_chunks(session.id)
        )
    except Exception:
        logger.exception(
            'Не удалось завершить чанковую загрузку правки upload_id=%s',
            session.id,
        )
        try:
            if file_obj and file_obj.file:
                file_obj.file.delete(save=False)
        except (OSError, ValueError):
            pass
        try:
            if file_obj.pk:
                file_obj.delete()
        except Exception:
            pass
        try:
            assembled.unlink()
        except OSError:
            pass
        return JsonResponse({
            'success': False,
            'error': 'Не удалось сохранить загруженный файл',
        }, status=500)

    return JsonResponse(result, status=201)


@csrf_exempt
def api_site_order_upload_init(request):
    return _beauty_post_handler(request, _api_site_order_upload_init_impl)


@csrf_exempt
def api_site_order_upload_chunk(request):
    return _beauty_post_handler(request, _api_site_order_upload_chunk_impl)


@csrf_exempt
def api_site_order_upload_status(request):
    return _beauty_post_handler(request, _api_site_order_upload_status_impl)


@csrf_exempt
def api_site_order_upload_complete(request):
    return _beauty_post_handler(request, _api_site_order_upload_complete_impl)


# ============================================================================
# СМЕНА СТАТУСА МАКЕТА У ПОЗИЦИИ (менеджер)
# ============================================================================

@login_required(login_url='/login/')
@require_POST
def api_set_item_layout_status(request, item_id):
    """
    POST /web-orders/api/item/<id>/layout-status/

    Принимает:
        status — код статуса (not_loaded / checking / checked / errors)

    Возвращает:
        {"success": true, "status": "checked", "status_label": "Проверен"}

    КОГДА МЕНЕДЖЕР ЗДЕСЬ НИЧЕГО НЕ МЕНЯЕТ:
        автопереключение в «на проверке» делает сама загрузка файла
        клиентом (см. WebOrderItem.mark_layout_checking). Здесь — ручное
        решение: утвердить макет или вернуть на правку.
    """
    item = get_object_or_404(WebOrderItem, pk=item_id)

    # Позиция доставки макетов не имеет.
    if not item.code and (item.name or '').lower().startswith('доставка'):
        return JsonResponse({
            'success': False,
            'error': 'У позиции доставки нет макета',
        }, status=400)

    status = (request.POST.get('status') or '').strip()

    valid_codes = [code for code, _ in WebOrderItem.LAYOUT_STATUS_CHOICES]

    if status not in valid_codes:
        return JsonResponse({
            'success': False,
            'error': 'Недопустимый статус макета',
        }, status=400)

    item.layout_status = status
    item.save(update_fields=['layout_status'])

    # Оповещаем открытые вкладки: в /web-orders/ статус макета тоже виден,
    # а в /orders/ карточка перерисуется без F5.
    _send_web_order_event('updated', item.web_order, request)

    linked_order = getattr(item.web_order, 'order', None)

    if linked_order is not None:
        from orders.views import _send_order_event

        _send_order_event('updated', linked_order, request)

    return JsonResponse({
        'success': True,
        'status': item.layout_status,
        'status_label': item.get_layout_status_display(),
    })


# ============================================================================
# СКАЧИВАНИЕ СЧЁТА
# ============================================================================

def api_download_invoice(request, status_id):
    """
    GET /web-orders/invoices/<id>/download/?token=…

    Отдаёт PDF счёта с исходным именем.

    Доступ:
        • сотрудник ИС — по логину;
        • клиент с сайта — по подписанной ссылке (живёт 1 час).

    ЗАЧЕМ НЕ ПРЯМАЯ ССЫЛКА НА /media/:
        в счёте реквизиты клиента и суммы. Прямая ссылка доступна любому,
        кто её узнал, а nginx отдаёт такие файлы без всякой проверки.
    """
    from .upload_tokens import parse_invoice_token

    token = request.GET.get('token', '')

    if token:
        payload = parse_invoice_token(token)
        if payload is None or int(payload.get('inv', 0)) != int(status_id):
            return JsonResponse({
                'success': False,
                'error': 'Ссылка недействительна или устарела',
            }, status=403)
    else:
        if not request.user.is_authenticated:
            from django.contrib.auth.views import redirect_to_login
            return redirect_to_login(request.get_full_path(), '/login/')

    site_status = get_object_or_404(SiteOrderStatus, pk=status_id)

    if not site_status.invoice_file:
        return JsonResponse({
            'success': False,
            'error': 'Счёт не загружен',
        }, status=404)

    try:
        site_status.invoice_file.open('rb')
    except (FileNotFoundError, OSError):
        return JsonResponse({
            'success': False,
            'error': 'Файл счёта не найден на диске',
        }, status=404)

    import os

    return FileResponse(
        site_status.invoice_file,
        as_attachment=True,
        filename=os.path.basename(site_status.invoice_file.name) or 'invoice.pdf',
    )

# ============================================================================
# ССЫЛКА НА ОПЛАТУ И СЧЁТ: СОХРАНЕНИЕ ИЗ КАРТОЧКИ ЗАЯВКИ
# ============================================================================

@login_required(login_url='/login/')
@require_POST
def api_update_site_status(request, order_id):
    """
    POST /web-orders/api/order/<id>/site-status/

    Менеджер в карточке заявки заполняет то, что клиент видит в ЛК:
        pay_link      — ссылка на оплату (ЮKassa) для физлица;
        invoice_file  — PDF счёта для юрлица.

    Поля необязательные: можно сохранить только ссылку, только файл
    или оба. Пустое значение pay_link очищает ссылку.

    Возвращает JSON:
        {"success": true,
         "pay_link": "https://…",
         "invoice_name": "Счёт 1044.pdf",
         "invoice_url": "https://beauty-print.ru/web-orders/invoices/…/download/?token=…"}
    """
    import os

    from .upload_tokens import make_invoice_token

    order = get_object_or_404(WebOrder, pk=order_id)

    site_status, _created = SiteOrderStatus.objects.get_or_create(
        web_order=order,
    )

    # ===== Ссылка на оплату =====
    # Ключ проверяем через 'in', а не через .get(): пустая строка —
    # это осознанная очистка, а отсутствие ключа — «не трогать».
    if 'pay_link' in request.POST:
        pay_link = (request.POST.get('pay_link') or '').strip()

        # Простейшая защита от мусора: ссылка либо пустая, либо http(s).
        if pay_link and not pay_link.lower().startswith(('http://', 'https://')):
            return JsonResponse({
                'success': False,
                'error': 'Ссылка на оплату должна начинаться с http:// или https://',
            }, status=400)

        if len(pay_link) > 500:
            return JsonResponse({
                'success': False,
                'error': 'Ссылка длиннее 500 символов',
            }, status=400)

        site_status.pay_link = pay_link

    # ===== Счёт (PDF) =====
    uploaded = request.FILES.get('invoice_file')

    if uploaded is not None:
        ext = os.path.splitext(uploaded.name)[1].lower()

        if ext != '.pdf':
            return JsonResponse({
                'success': False,
                'error': 'Счёт должен быть PDF',
            }, status=400)

        # Счёт — это несколько страниц текста, 20 МБ с запасом хватает.
        max_size = 20 * 1024 * 1024
        if uploaded.size > max_size:
            return JsonResponse({
                'success': False,
                'error': 'Файл счёта больше 20 МБ',
            }, status=400)

        # Старый файл удаляем, чтобы не копить копии счетов.
        if site_status.invoice_file:
            try:
                site_status.invoice_file.delete(save=False)
            except (OSError, ValueError):
                pass

        site_status.invoice_file = uploaded

    site_status.save()

    invoice_url = ''

    if site_status.invoice_file:
        invoice_url = '%s/web-orders/invoices/%d/download/?token=%s' % (
            getattr(settings, 'WEB_ORDER_PUBLIC_BASE_URL', 'https://beauty-print.ru'),
            site_status.id,
            make_invoice_token(site_status.id),
        )

    # Оповещаем открытые вкладки: ссылка/счёт изменились, карточки в
    # /web-orders/ и /orders/ должны обновиться без F5.
    # Здесь заявка называется order (см. начало функции), поэтому
    # события отправляем от неё, а связанный заказ берём по обратной связи.
    _send_web_order_event('updated', order, request)

    linked_order = getattr(order, 'order', None)

    if linked_order is not None:
        from orders.views import _send_order_event

        _send_order_event('updated', linked_order, request)

    return JsonResponse({
        'success': True,
        'pay_link': site_status.pay_link,
        'invoice_name': os.path.basename(site_status.invoice_file.name)
        if site_status.invoice_file else '',
        'invoice_url': invoice_url,
    })

# ============================================================================
# ОБНОВЛЕНИЕ ТИПА ПЛАТЕЛЬЩИКА С САЙТА
# ============================================================================

@csrf_exempt
@transaction.atomic
def api_site_update_customer_type(request):
    """
    POST /web-orders/api/site/customer-type/

    Сайт сообщает ИС, что клиент сменил тип плательщика в личном кабинете
    («физ. лицо» ↔ «юр. лицо»).

    ЗАЧЕМ:
        В ЛК на сайте тип плательщика хранится в самом заказе Moguta
        (yur_info + доп. поле «Реквизиты»). Когда клиент меняет тип,
        сайт правит только свои данные, а ИС продолжает хранить
        значение из заявки. Из-за этого ЛК показывал старое значение:
        приоритет в истории заказов отдан ИС.

        Теперь сайт после сохранения уведомляет ИС, и обе стороны
        согласованы: менеджер в ИС видит тот же тип, что и клиент.

    ТЕЛО (JSON):
        {"moguta_order_id": 74, "customer_type": "fiz"}
        customer_type: 'fiz' | 'yur'

    АВТОРИЗАЦИЯ — как у статусов: X-Beauty-Secret + allowlist IP.
    """
    if request.method != 'POST':
        return JsonResponse({
            'success': False,
            'error': 'Метод не поддерживается',
        }, status=405)

    expected_secret = getattr(settings, 'BUKVA_API_SECRET', '')

    if not expected_secret:
        return JsonResponse({
            'success': False,
            'error': 'server_not_configured',
        }, status=500)

    provided_secret = request.headers.get('X-Beauty-Secret', '')

    if not hmac.compare_digest(str(provided_secret), str(expected_secret)):
        return JsonResponse({
            'success': False,
            'error': 'unauthorized',
        }, status=401)

    allowed_ips = getattr(settings, 'BUKVA_ALLOWED_IPS', [])
    if allowed_ips:
        xff = request.META.get('HTTP_X_FORWARDED_FOR', '')
        client_ip = xff.split(',')[0].strip() if xff else request.META.get('REMOTE_ADDR', '')
        if client_ip not in allowed_ips:
            return JsonResponse({
                'success': False,
                'error': 'ip_not_allowed',
            }, status=403)

    try:
        data = json.loads(request.body.decode('utf-8'))
    except (json.JSONDecodeError, UnicodeDecodeError):
        return JsonResponse({
            'success': False,
            'error': 'Некорректный JSON',
        }, status=400)

    try:
        moguta_order_id = int(data.get('moguta_order_id') or 0)
    except (TypeError, ValueError):
        moguta_order_id = 0

    order_number = str(data.get('order_number') or '').strip()

    customer_type = (data.get('customer_type') or '').strip()

    if moguta_order_id <= 0 and not order_number:
        return JsonResponse({
            'success': False,
            'error': 'Не указан moguta_order_id или order_number',
        }, status=400)

    if customer_type not in ('fiz', 'yur'):
        return JsonResponse({
            'success': False,
            'error': 'customer_type должен быть fiz или yur',
        }, status=400)

    # Сначала по номеру: он выдаётся ИС, не повторяется и переживает
    # откаты базы сайта. По moguta_order_id — только как запасной вариант.
    order = None

    if order_number:
        order = WebOrder.objects.filter(
            moguta_order_number=order_number,
            is_deleted=False,
        ).first()

    if order is None and moguta_order_id > 0:
        order = WebOrder.objects.filter(
            moguta_order_id=moguta_order_id,
            is_deleted=False,
        ).first()

    if order is None:
        return JsonResponse({
            'success': False,
            'error': 'Заявка не найдена',
        }, status=404)

    # Способ оплаты приходит вместе с типом плательщика: клиент в ЛК
    # выбирает и то, и другое, и без этого в карточке заявки оставалось
    # старое «Оплата картой по ссылке», хотя он выбрал «Оплата по счёту».
    payment_name = (data.get('payment_name') or '').strip()

    # Реквизиты клиент может изменить в той же модалке оплаты. Старый
    # вариант сайта это поле не присылал — если ключа нет, не затираем.
    requisites_provided = 'requisites' in data
    site_requisites = (data.get('requisites') or '').strip()

    changed = False

    # Меняем только если действительно изменилось — лишняя запись
    # в базу и сдвиг updated_at ни к чему.
    if order.customer_type != customer_type:
        order.customer_type = customer_type
        changed = True

    if payment_name and order.payment_name != payment_name[:255]:
        order.payment_name = payment_name[:255]
        changed = True

    if requisites_provided:
        target_requisites = (
            site_requisites if customer_type == 'yur' else ''
        )
        if (order.requisites or '') != target_requisites:
            order.requisites = target_requisites
            changed = True

    # Связанный заказ ИС: клиентское действие должно изменить и его,
    # иначе полная синхронизация вернёт сайту прежние тип плательщика
    # и способ оплаты обратно.
    linked_order = getattr(order, 'order', None)
    linked_changed = False

    if linked_order is not None:
        new_payer_type = 'legal' if customer_type == 'yur' else 'individual'
        order_update_fields = []

        if linked_order.payer_type != new_payer_type:
            linked_order.payer_type = new_payer_type
            order_update_fields.append('payer_type')

        if new_payer_type == 'legal':
            if linked_order.payment_method:
                linked_order.payment_method = ''
                order_update_fields.append('payment_method')
        elif payment_name:
            new_payment_method = site_payment_name_to_order_method(
                payment_name,
                customer_type,
            )
            if linked_order.payment_method != new_payment_method:
                linked_order.payment_method = new_payment_method
                order_update_fields.append('payment_method')

        if new_payer_type == 'individual' and linked_order.invoice_number:
            linked_order.invoice_number = ''
            order_update_fields.append('invoice_number')

        if order_update_fields:
            order_update_fields.append('updated_at')
            linked_order.save(update_fields=order_update_fields)
            linked_changed = True

        # Реквизиты клиента хранятся и в карточке заказа (web_order),
        # и в его юрлице. Обновляем оба места, чтобы полная синхронизация
        # и карточка ИС показывали введённые клиентом данные.
        if (new_payer_type == 'legal' and requisites_provided
                and linked_order.legal_entity is not None):
            legal_entity = linked_order.legal_entity
            if (legal_entity.requisites or '') != site_requisites:
                legal_entity.requisites = site_requisites
                legal_entity.save(update_fields=['requisites'])
                linked_changed = True

    # Сначала сохраняем заказ ИС: полный снимок должен читать уже новые
    # плательщика/способ оплаты, даже если workers успеет сработать
    # между двумя сохранениями.
    if changed:
        order.save()

    if changed or linked_changed:
        # Оповещаем открытые вкладки: в /web-orders/ карточка обновится,
        # а в /orders/ появится плашка «Клиент изменил заказ N».
        _send_web_order_event('updated', order, request, actor_name='Клиент')

        if linked_order is not None:
            from orders.views import _send_order_event

            _send_order_event('updated', linked_order, request, actor_name='Клиент')

    return JsonResponse({
        'success': True,
        'moguta_order_id': moguta_order_id,
        'customer_type': order.customer_type,
        'payment_name': order.payment_name,
    })


# ============================================================================
# СРОКИ ЗАЯВКИ: ПОДТВЕРЖДЕНИЕ, ПЕРЕСЧЁТ, РУЧНОЕ ИЗМЕНЕНИЕ
# ============================================================================

def _shift_delivery_after_ready(web_order):
    """
    Дата доставки — следующий рабочий день после готовности.

    Применяется только при изменении даты готовности и только для заказов
    с доставкой (не самовывоз).
    """
    if (
        not web_order.ready_datetime
        or not (web_order.delivery_name or '').strip()
        or web_order.is_pickup
    ):
        return False

    from sroki.services import next_working_day
    ready_date = timezone.localtime(web_order.ready_datetime).date()
    new_delivery = next_working_day(ready_date)
    if web_order.delivery_date == new_delivery:
        return False
    web_order.delivery_date = new_delivery
    return True


@login_required(login_url='/login/')
@require_POST
def api_web_order_terms(request, order_id):
    """
    Действия со сроком заявки.

    POST /web-orders/api/order/<id>/terms/
    Тело JSON:
        {"action": "confirm", "ready_datetime": "2026-12-04T15:00"}
                                                — подтвердить срок (можно с новой датой);
        {"action": "confirm_delivery", "delivery_date": "2026-12-07"}
                                                — подтвердить дату доставки;
        {"action": "recompute"}                — пересчитать по правилам;
        {"action": "manual",
         "ready_datetime": "2026-12-04T15:00",
         "delivery_date": "2026-12-07",
         "delivery_from": 11,
         "delivery_to": 17}                    — поставить вручную.

    Изменение даты готовности сбрасывает подтверждение готовности;
    изменение даты доставки — подтверждение доставки. Изменение только
    окна доставки подтверждения не сбрасывает. Если пересчёт меняет дату
    готовности, дата доставки сдвигается на следующий рабочий день; если
    готовность осталась прежней, ручная дата доставки сохраняется.
    """
    from sroki.services import compute_terms
    from sroki.models import TermChangeLog

    web_order = get_object_or_404(WebOrder, id=order_id, is_deleted=False)

    try:
        data = json.loads(request.body.decode('utf-8') or '{}')
    except (ValueError, UnicodeDecodeError):
        return JsonResponse({'success': False, 'error': 'Некорректный JSON'}, status=400)

    action = (data.get('action') or '').strip()
    old_ready = web_order.ready_datetime
    old_delivery = web_order.delivery_date
    source = 'manager'

    if action == 'confirm':
        raw_ready = (data.get('ready_datetime') or '').strip()
        if raw_ready:
            try:
                naive = timezone.datetime.strptime(raw_ready, '%Y-%m-%dT%H:%M')
            except ValueError:
                return JsonResponse(
                    {'success': False, 'error': 'Некорректная дата готовности'},
                    status=400,
                )
            web_order.ready_datetime = timezone.make_aware(
                naive, timezone.get_current_timezone()
            )

        if web_order.ready_datetime != old_ready:
            _shift_delivery_after_ready(web_order)
        if web_order.delivery_date != old_delivery:
            web_order.delivery_date_confirmed = False

        web_order.ready_confirmed = True
        web_order.ready_confirmed_at = timezone.now()
        web_order.ready_confirmed_by = request.user

    elif action == 'confirm_delivery':
        raw_delivery = (data.get('delivery_date') or '').strip()
        if not raw_delivery:
            return JsonResponse(
                {'success': False, 'error': 'Укажите дату доставки'},
                status=400,
            )
        try:
            web_order.delivery_date = timezone.datetime.strptime(
                raw_delivery, '%Y-%m-%d'
            ).date()
        except ValueError:
            return JsonResponse(
                {'success': False, 'error': 'Некорректная дата доставки'},
                status=400,
            )
        web_order.delivery_date_confirmed = True

    elif action == 'recompute':
        # Пересчитываем срок от текущего момента по тем же правилам, что
        # корзина на сайте. Если макет проверен и заказ оплачен, helper
        # зафиксирует срок; если нет — оставит его предварительным.
        # Доставка сдвинется только вместе с изменившейся готовностью;
        # при прежней готовности ручная дата доставки сохраняется.
        from .services import recalculate_web_order_terms

        recalculate_web_order_terms(
            web_order,
            moment=timezone.now(),
            source='manager',
            freeze_if_ready=True,
        )
        if web_order.delivery_date != old_delivery:
            web_order.delivery_date_confirmed = False

    elif action == 'manual':
        raw_ready = (data.get('ready_datetime') or '').strip()

        if raw_ready:
            try:
                naive = timezone.datetime.strptime(raw_ready, '%Y-%m-%dT%H:%M')
            except ValueError:
                return JsonResponse(
                    {'success': False, 'error': 'Некорректная дата готовности'},
                    status=400,
                )
            web_order.ready_datetime = timezone.make_aware(
                naive, timezone.get_current_timezone()
            )

        raw_delivery = (data.get('delivery_date') or '').strip()

        if raw_delivery:
            try:
                web_order.delivery_date = timezone.datetime.strptime(
                    raw_delivery, '%Y-%m-%d'
                ).date()
            except ValueError:
                return JsonResponse(
                    {'success': False, 'error': 'Некорректная дата доставки'},
                    status=400,
                )
        else:
            web_order.delivery_date = None

        # Имена в JSON и имена полей модели различаются:
        # delivery_from → delivery_window_from, delivery_to → delivery_window_to.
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
            setattr(web_order, model_field, value)

        # Изменение именно даты готовности снова делает срок
        # неподтверждённым — менеджер подтвердит его кнопкой. Если
        # поменяли только доставку/окно, подтверждение готовности
        # сохраняем как было.
        ready_changed = web_order.ready_datetime != old_ready
        if ready_changed:
            # По правилу доставка идёт следующим рабочим днём после
            # готовности. Это срабатывает только при изменении готовности:
            # ручную дату доставки при простом изменении доставки не трогаем.
            _shift_delivery_after_ready(web_order)
            web_order.ready_confirmed = False
            web_order.ready_confirmed_at = None
            web_order.ready_confirmed_by = None

        # Аналогично для даты доставки. Окно доставки её подтверждение
        # не сбрасывает.
        if web_order.delivery_date != old_delivery:
            web_order.delivery_date_confirmed = False
        source = 'manual'

    else:
        return JsonResponse({'success': False, 'error': 'Неизвестное действие'}, status=400)

    web_order.terms_source = source
    web_order.terms_updated_at = timezone.now()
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
    ])

    # Держим карточку заказа /orders/ в том же сроке, что и заявку.
    from .services import sync_web_order_terms_to_linked_order
    sync_web_order_terms_to_linked_order(web_order)


    # Передаём срок на сайт, чтобы клиент увидел его в личном кабинете.
    try:
        from .services import notify_site_delivery

        notify_site_delivery(
            web_order,
            web_order.delivery_cost or 0,
            approved=bool(web_order.delivery_confirmed),
        )
    except Exception:
        pass

    old_value = old_ready.strftime('%d.%m.%Y %H:%M') if old_ready else ''
    new_value = (
        web_order.ready_datetime.strftime('%d.%m.%Y %H:%M')
        if web_order.ready_datetime else ''
    )

    if old_value != new_value:
        TermChangeLog.objects.create(
            object_type=TermChangeLog.OBJECT_WEB_ORDER,
            object_id=web_order.id,
            field='ready_datetime',
            old_value=old_value,
            new_value=new_value,
            changed_by=request.user if request.user.is_authenticated else None,
            source=source,
            comment='Ручное изменение срока' if action == 'manual' else '',
        )

    return JsonResponse({
        'success': True,
        'confirmed': web_order.ready_confirmed,
        'ready_datetime': (
            timezone.localtime(web_order.ready_datetime).isoformat()
            if web_order.ready_datetime else None
        ),
        'delivery_date': web_order.delivery_date.isoformat() if web_order.delivery_date else None,
        'delivery_date_confirmed': web_order.delivery_date_confirmed,
        'delivery_from': web_order.delivery_window_from,
        'delivery_to': web_order.delivery_window_to,
        'terms_source': web_order.terms_source,
    })


# ============================================================================
# РАСЧЁТ СРОКА ДЛЯ КОРЗИНЫ САЙТА
# ============================================================================

@csrf_exempt
@require_POST
def api_terms_quote(request):
    """
    Считает предварительный срок по сумме корзины.

    POST /web-orders/api/terms/quote/
    Заголовок X-Beauty-Secret — как у остальных вызовов сайта.
    Тело JSON:
        {"amount": "5315.00", "is_delivery": true}

    Возвращает:
        ready_at, ready_date, delivery_date, delivery_from, delivery_to, days.

    Ничего не сохраняет — это только расчёт для корзины.
    """
    import hmac as _hmac
    from datetime import timedelta

    from sroki.services import compute_terms, is_working_day, next_working_day

    expected_secret = getattr(settings, 'BUKVA_API_SECRET', '')
    provided_secret = request.headers.get('X-Beauty-Secret', '')

    if not expected_secret or not _hmac.compare_digest(
        str(provided_secret), str(expected_secret)
    ):
        return JsonResponse(
            {'success': False, 'error': 'unauthorized'},
            status=403,
        )

    try:
        data = json.loads(request.body.decode('utf-8') or '{}')
    except (ValueError, UnicodeDecodeError):
        return JsonResponse({'success': False, 'error': 'Некорректный JSON'}, status=400)

    try:
        amount = Decimal(str(data.get('amount') or '0'))
    except (InvalidOperation, TypeError, ValueError):
        return JsonResponse({'success': False, 'error': 'Некорректная сумма'}, status=400)

    moment = timezone.now()
    terms = compute_terms(
        amount,
        moment=moment,
        is_delivery=bool(data.get('is_delivery')),
    )

    # Дедлайн: до какого момента действует этот срок.
    # Если сегодня рабочий день и ещё не отсечка — сегодня,
    # иначе ближайший рабочий день.
    local_moment = timezone.localtime(moment)
    from sroki.models import TermSettings
    settings_obj = TermSettings.load()
    cutoff_hour = settings_obj.cutoff_hour

    if is_working_day(local_moment.date()) and local_moment.hour < cutoff_hour:
        cutoff_date = local_moment.date()
    else:
        candidate = local_moment.date()
        if local_moment.hour >= cutoff_hour:
            candidate = candidate + timedelta(days=1)
        cutoff_date = candidate if is_working_day(candidate) else next_working_day(candidate)

    return JsonResponse({
        'success': True,
        'ready_at': terms['ready_at'].isoformat(),
        'ready_date': terms['ready_date'].isoformat(),
        'ready_hour': terms['ready_hour'],
        'delivery_date': (
            terms['delivery_date'].isoformat() if terms['delivery_date'] else None
        ),
        'delivery_from': terms['delivery_from'],
        'delivery_to': terms['delivery_to'],
        'days': terms['days'],
        'cutoff_date': cutoff_date.isoformat(),
        'cutoff_is_today': cutoff_date == local_moment.date(),
    })