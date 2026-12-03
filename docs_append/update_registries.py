# -*- coding: utf-8 -*-
"""
Дополняет реестры документации:
  - 8.11 Список эндпоинтов web_orders: новые ручки (счёт, site-status, customer-type)
  - 8.12 Файлы на сайте: изменения по line_uid
"""
import os

from docx import Document

DOC_PATH = r"C:\My_Project\ГЛОБАЛЬНАЯ ДОКУМЕНТАЦИЯ ПРОЕКТА 16.11.2026.docx"


def find_table_by_header(doc, first_header):
    for table in doc.tables:
        if not table.rows:
            continue
        header = table.rows[0].cells[0].text.strip()
        if header == first_header:
            return table
    return None


def add_row(table, values):
    cells = table.add_row().cells
    for i, value in enumerate(values):
        cells[i].text = value


def build():
    doc = Document(DOC_PATH)

    # ---------- 8.11. Эндпоинты ----------
    endpoints = find_table_by_header(doc, 'Метод и путь')
    if endpoints is not None:
        existing = {row.cells[0].text.strip() for row in endpoints.rows}
        new_rows = [
            ('POST /web-orders/api/order/<id>/site-status/',
             'login',
             'сохранение ссылки на оплату и PDF счёта (валидация URL и PDF до 20 МБ)'),
            ('GET /web-orders/invoices/<id>/download/?token=',
             'подписанный токен (scope inv, 1 час)',
             'скачивание счёта с исходным именем; прямой /media/ закрыт в nginx'),
            ('POST /web-orders/api/site/customer-type/',
             'X-Beauty-Secret + IP',
             'смена типа плательщика с сайта (физ/юр), чтобы ИС не расходилась с ЛК'),
        ]
        added = 0
        for row in new_rows:
            if row[0] not in existing:
                add_row(endpoints, row)
                added += 1
        print('8.11: добавлено строк:', added)
    else:
        print('8.11: таблица не найдена')

    # ---------- 8.12. Файлы сайта ----------
    files_table = find_table_by_header(doc, 'Файл')
    if files_table is not None:
        existing = {row.cells[0].text.strip() for row in files_table.rows}
        new_files = [
            ('mg-core/models/order.php',
             'addOrder() пишет line_uid в каждую позицию order_content — ключ строки корзины для устойчивой '
             'привязки макетов (глава 13)'),
            ('mg-core/script/web_orders_sender.php (дополнение)',
             'в позиции заявки передаётся line_uid из order_content'),
            ('components/personal/history/history.php (дополнение)',
             'макеты выводятся внутри карточки изделия; сопоставление по line_uid, запасной вариант — по порядку; '
             'блок «Макеты без привязки к позиции»'),
            ('components/cart/cart.upload.js (дополнение)',
             'скрытые поля и загрузка переведены с номера позиции на line_uid; временная диагностика удалена'),
        ]
        added = 0
        for row in new_files:
            if row[0] not in existing:
                add_row(files_table, row)
                added += 1
        print('8.12: добавлено строк:', added)
    else:
        print('8.12: таблица не найдена')

    new_path = DOC_PATH + '.new.docx'
    doc.save(new_path)
    os.replace(new_path, DOC_PATH)

    print('paragraphs:', len(doc.paragraphs), 'tables:', len(doc.tables))


if __name__ == '__main__':
    build()
