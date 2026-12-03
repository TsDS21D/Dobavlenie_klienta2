# -*- coding: utf-8 -*-
"""Проверка CORS-заголовков на preflight-запросах загрузки."""
import os
import sys

import django

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'clickcounter.settings')
django.setup()

from django.conf import settings  # noqa: E402
from django.test import Client  # noqa: E402

if 'testserver' not in settings.ALLOWED_HOSTS:
    settings.ALLOWED_HOSTS = list(settings.ALLOWED_HOSTS) + ['testserver']


def main():
    client = Client()

    endpoints = [
        '/web-orders/api/site/upload/',
        '/web-orders/api/site/order-upload/',
    ]

    origins = [
        'https://bukva-a.ru',
        'https://www.bukva-a.ru',
        'https://evil.example',
    ]

    for endpoint in endpoints:
        print('===', endpoint)
        for origin in origins:
            response = client.options(
                endpoint,
                HTTP_ORIGIN=origin,
                HTTP_ACCESS_CONTROL_REQUEST_METHOD='POST',
                HTTP_ACCESS_CONTROL_REQUEST_HEADERS='x-upload-token, content-type',
            )
            print(
                ' ',
                origin,
                '->',
                response.status_code,
                '| Allow-Origin:',
                response.get('Access-Control-Allow-Origin'),
                '| Vary:',
                response.get('Vary'),
            )


if __name__ == '__main__':
    main()
