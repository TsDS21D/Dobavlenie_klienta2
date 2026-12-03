# -*- coding: utf-8 -*-
"""Локальная проверка эндпоинта выдачи номера заказа."""
import json
import os
import sys

import django

# Скрипт лежит в подпапке — добавляем корень проекта в путь импорта.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'clickcounter.settings')
django.setup()

from django.conf import settings  # noqa: E402
from django.test import Client  # noqa: E402

from web_orders.models import OrderNumberAllocation  # noqa: E402

client = Client()

# Тестовый клиент Django ходит с Host: testserver — разрешаем его локально.
if 'testserver' not in settings.ALLOWED_HOSTS:
    settings.ALLOWED_HOSTS = list(settings.ALLOWED_HOSTS) + ['testserver']

secret = getattr(settings, 'BUKVA_API_SECRET', '')
allowed_ips = getattr(settings, 'BUKVA_ALLOWED_IPS', [])
forwarded_for = allowed_ips[0] if allowed_ips else '127.0.0.1'


def call(token, provided_secret=None):
    return client.post(
        '/web-orders/api/site/next-order-number/',
        data=json.dumps({'cart_token': token}),
        content_type='application/json',
        HTTP_X_BEAUTY_SECRET=provided_secret if provided_secret is not None else secret,
        HTTP_X_FORWARDED_FOR=forwarded_for,
    )


token_a = 'self-test-token-a'
token_b = 'self-test-token-b'

r1 = call(token_a)
print('1) первый запрос:', r1.status_code, r1.json())

r2 = call(token_a)
print('2) повтор того же токена:', r2.status_code, r2.json())

r3 = call(token_b)
print('3) другой токен:', r3.status_code, r3.json())

r4 = call('self-test-token-c', provided_secret='wrong-secret')
print('4) неверный секрет:', r4.status_code, r4.json())

r5 = client.post(
    '/web-orders/api/site/next-order-number/',
    data=json.dumps({'cart_token': ''}),
    content_type='application/json',
    HTTP_X_BEAUTY_SECRET=secret,
    HTTP_X_FORWARDED_FOR=forwarded_for,
)
print('5) пустой cart_token:', r5.status_code, r5.json())

# Уборка: удаляем только тестовые выдачи.
removed = OrderNumberAllocation.objects.filter(
    cart_token__startswith='self-test-token',
).delete()
print('удалено тестовых записей:', removed)
