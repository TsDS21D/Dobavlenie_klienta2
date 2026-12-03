# -*- coding: utf-8 -*-
"""
Убирает строки-дубли «(дополнение)» из 8.12: дописывает изменения
в существующие строки файлов.
"""
import os

from docx import Document

DOC_PATH = r"C:\My_Project\ГЛОБАЛЬНАЯ ДОКУМЕНТАЦИЯ ПРОЕКТА 16.11.2026.docx"


def find_table_by_header(doc, first_header):
    for table in doc.tables:
        if table.rows and table.rows[0].cells[0].text.strip() == first_header:
            return table
    return None


def append_to_cell(cell, text):
    par = cell.paragraphs[-1]
    if par.runs:
        run = par.add_run(text)
    else:
        run = par.add_run(text)
    return run


def build():
    doc = Document(DOC_PATH)
    table = find_table_by_header(doc, 'Файл')
    if table is None:
        print('8.12: таблица не найдена')
        return

    # Собираем строки-дубли.
    duplicates = []
    for row in list(table.rows):
        name = row.cells[0].text.strip()
        if name.endswith('(дополнение)'):
            duplicates.append(row)

    merged = 0
    for dup in duplicates:
        base = dup.cells[0].text.strip().replace('(дополнение)', '').strip()
        added_text = dup.cells[1].text.strip()

        target = None
        for row in table.rows:
            if row is dup:
                continue
            if row.cells[0].text.strip() == base:
                target = row
                break

        if target is not None and added_text:
            append_to_cell(target.cells[1], ' Дополнение 22.11.2026: ' + added_text)
            merged += 1

        table._tbl.remove(dup._tr)

    new_path = DOC_PATH + '.new.docx'
    doc.save(new_path)
    os.replace(new_path, DOC_PATH)
    print('merged rows:', merged, 'rows now:', len(table.rows))


if __name__ == '__main__':
    build()
