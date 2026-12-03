# -*- coding: utf-8 -*-
"""
Локальная проверка удаления заказа/заявки.

ВСЁ выполняется внутри transaction.atomic() с откатом в конце:
локальная база не меняется, тестовые записи не остаются.
"""
import os
import sys

import django

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'clickcounter.settings')
django.setup()

from django.conf import settings  # noqa: E402
from django.contrib.auth import get_user_model  # noqa: E402
from django.db import transaction  # noqa: E402
from django.test import Client  # noqa: E402

from orders.models import Order  # noqa: E402
from web_orders.models import WebOrder  # noqa: E402
from web_orders.services import get_site_status_code  # noqa: E402

if 'testserver' not in settings.ALLOWED_HOSTS:
    settings.ALLOWED_HOSTS = list(settings.ALLOWED_HOSTS) + ['testserver']


def run():
    client = Client()
    User = get_user_model()

    with transaction.atomic():
        user, _ = User.objects.get_or_create(
            username='__delete_flow_test__',
            defaults={'is_staff': True, 'is_superuser': True},
        )
        client.force_login(user)

        web_order = WebOrder.objects.order_by('id').first()
        if web_order is None:
            print('Нет ни одной заявки — проверка невозможна')
            raise SystemExit(1)

        # Сценарий 1: заявка удалена → «Отменён».
        web_order.is_deleted = True
        web_order.status = WebOrder.STATUS_NEW
        print('1) удалённая заявка →', get_site_status_code(web_order))

        # Сценарий 2: заявка не удалена, заказ удалён → «Отменён».
        web_order.is_deleted = False
        order = Order.objects.create(number='__TST-DEL-1', is_paid=False)
        order.web_order = web_order
        order.save(update_fields=['web_order'])
        web_order.converted_order_id = order.id
        web_order.status = WebOrder.STATUS_CONVERTED
        web_order.save(update_fields=['converted_order_id', 'status'])

        order.is_deleted = True
        order.save(update_fields=['is_deleted'])
        print('2) заявка с удалённым заказом →', get_site_status_code(web_order))

        # Сценарий 3: удаление из /web-orders/ неоплаченного заказа.
        order.is_deleted = False
        order.save(update_fields=['is_deleted'])

        response = client.post('/web-orders/api/delete/%d/' % web_order.id, data='{}',
                               content_type='application/json')
        order.refresh_from_db()
        web_order.refresh_from_db()
        print('3) удаление из /web-orders/:', response.status_code, response.json(),
              '| заказ удалён:', order.is_deleted, '| заявка удалена:', web_order.is_deleted)

        # Сценарий 4: оплаченный заказ удалить нельзя.
        web_order.is_deleted = False
        web_order.save(update_fields=['is_deleted'])
        order.is_deleted = False
        order.is_paid = True
        order.save(update_fields=['is_deleted', 'is_paid'])

        response = client.post('/web-orders/api/delete/%d/' % web_order.id, data='{}',
                               content_type='application/json')
        order.refresh_from_db()
        print('4) удаление оплаченного из /web-orders/:', response.status_code, response.json(),
              '| заказ удалён:', order.is_deleted)

        # Сценарий 5: удаление из /orders/ неоплаченного заказа.
        order.is_paid = False
        order.is_deleted = False
        order.save(update_fields=['is_paid', 'is_deleted'])
        web_order.is_deleted = False
        web_order.save(update_fields=['is_deleted'])

        response = client.post('/orders/api/order/%d/delete/' % order.id)
        order.refresh_from_db()
        web_order.refresh_from_db()
        print('5) удаление из /orders/:', response.status_code, response.json(),
              '| заказ удалён:', order.is_deleted, '| заявка удалена:', web_order.is_deleted)

        # Сценарий 6: удаление оплаченного из /orders/.
        order.is_paid = True
        order.is_deleted = False
        order.save(update_fields=['is_paid', 'is_deleted'])

        response = client.post('/orders/api/order/%d/delete/' % order.id)
        order.refresh_from_db()
        print('6) оплаченный из /orders/:', response.status_code, response.json(),
              '| заказ удалён:', order.is_deleted)

        # Откатываем всё, что создали и изменили.
        transaction.set_rollback(True)

    print('Транзакция откатана, база не изменена.')


if __name__ == '__main__':
    run()
