# -*- coding: utf-8 -*-
"""
Исправляет последствия ошибочной правки:
  1. В таблице 6.4 (T13) приводит в порядок тексты «Дополнение» и заполняет «Зачем».
  2. В таблицу 8.12 (T31, заголовок «Файл | Что сделано») добавляет изменения по line_uid.
"""
import os

from docx import Document

DOC_PATH = r"C:\My_Project\ГЛОБАЛЬНАЯ ДОКУМЕНТАЦИЯ ПРОЕКТА 16.11.2026.docx"


def tables_with_header(doc, cells):
    result = []
    for ti, table in enumerate(doc.tables):
        if not table.rows:
            continue
        header = [c.text.strip() for c in table.rows[0].cells]
        if len(header) >= len(cells) and header[:len(cells)] == cells:
            result.append((ti, table))
    return result


def set_cell(cell, text):
    par = cell.paragraphs[0]
    if par.runs:
        par.runs[0].text = text
        for extra in par.runs[1:]:
            extra.text = ''
    else:
        par.add_run(text)


def append_to_cell(cell, text):
    par = cell.paragraphs[-1]
    par.add_run(text)


def build():
    doc = Document(DOC_PATH)

    # ---------- 1. Чистим таблицу 6.4 ----------
    for ti, table in tables_with_header(doc, ['Файл', 'Что изменено', 'Зачем']):
        for row in table.rows:
            name = row.cells[0].text.strip()
            what = row.cells[1].text.strip()
            why = row.cells[2].text.strip()

            fixed = what.replace('comment-блоки Дополнение', 'comment-блоки. Дополнение')
            fixed = fixed.replace('$invoiceLink Дополнение', '$invoiceLink. Дополнение')
            if fixed != what:
                set_cell(row.cells[1], fixed)

            if name == 'mg-core/models/order.php' and not why:
                set_cell(row.cells[2],
                         'Без ключа файлы привязывались к позиции по порядку и могли «переехать» '
                         'к чужому изделию')
        print(f'6.4 (table {ti}): вычищено')

    # ---------- 2. Дополняем 8.12 ----------
    additions = {
        'components/cart/cart.upload.js':
            ' Дополнение 22.11.2026: загрузка и скрытые поля переведены с номера позиции на line_uid; '
            'временная диагностика удалена.',
        'mg-core/script/web_orders_sender.php':
            ' Дополнение 22.11.2026: в позиции заявки передаётся line_uid из order_content.',
        'components/personal/history/history.php':
            ' Дополнение 22.11.2026: макеты выводятся внутри карточки изделия, сопоставление по line_uid, '
            'отдельный блок «Макеты без привязки к позиции».',
    }

    for ti, table in tables_with_header(doc, ['Файл', 'Что сделано']):
        names = [r.cells[0].text.strip() for r in table.rows]
        for row in table.rows:
            name = row.cells[0].text.strip()
            if name in additions:
                append_to_cell(row.cells[1], additions[name])

        if 'mg-core/models/order.php' not in names:
            cells = table.add_row().cells
            set_cell(cells[0], 'mg-core/models/order.php')
            set_cell(cells[1],
                     'addOrder() пишет line_uid в каждую позицию order_content — ключ строки корзины '
                     'для устойчивой привязки макетов (глава 13)')
            print(f'8.12 (table {ti}): добавлена строка order.php')
        print(f'8.12 (table {ti}): дополнено')

    new_path = DOC_PATH + '.new.docx'
    doc.save(new_path)
    os.replace(new_path, DOC_PATH)
    print('paragraphs:', len(doc.paragraphs), 'tables:', len(doc.tables))


if __name__ == '__main__':
    build()
