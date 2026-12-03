# -*- coding: utf-8 -*-
"""
Связывает главу 0 (базовые правила) с новой главой 14 (расширенный регламент)
и делает резервную копию документа.
"""
import os
import shutil

from docx import Document

DOC_PATH = r"C:\My_Project\ГЛОБАЛЬНАЯ ДОКУМЕНТАЦИЯ ПРОЕКТА 16.11.2026.docx"
BACKUP_PATH = r"C:\My_Project\ГЛОБАЛЬНАЯ ДОКУМЕНТАЦИЯ ПРОЕКТА 16.11.2026.backup-22.11.docx"


def new_bullet_after(anchor_par, text):
    """Вставляет новый пункт списка сразу после указанного абзаца."""
    from copy import deepcopy

    from docx.oxml.ns import qn
    from docx.text.paragraph import Paragraph

    # Копируем сам абзац (вместе с его стилем в pPr) и очищаем содержимое.
    new_el = deepcopy(anchor_par._element)
    for child in list(new_el):
        if child.tag != qn('w:pPr'):
            new_el.remove(child)

    anchor_par._element.addnext(new_el)
    par = Paragraph(new_el, anchor_par._parent)
    par.add_run(text)
    return par


def build():
    # Резервная копия ДО изменений — чтобы был откат.
    shutil.copyfile(DOC_PATH, BACKUP_PATH)

    doc = Document(DOC_PATH)

    # 1. Переименовываем главу 14, чтобы она не спорила с «Частью 0».
    for par in doc.paragraphs:
        if par.text.strip() == 'Глава 14. Правила работы над проектом':
            par.runs[0].text = 'Глава 14. Расширенный регламент работы над проектом (22.11.2026)'
            for extra in par.runs[1:]:
                extra.text = ''
            break

    # 2. В главе 0.1 добавляем ссылку на расширенный регламент и четыре правила.
    anchor = None
    for par in doc.paragraphs:
        if par.text.strip().startswith('Запрет на лишнее'):
            anchor = par
            break

    if anchor is not None:
        ref = new_bullet_after(anchor,
                               'Расширенный регламент — в главе 14. Там же четыре обязательных правила правки шаблонов '
                               '(актуальная версия файла, перечень блоков до и после замены, уникальные якоря, '
                               'проверка парности тегов).')
        new_bullet_after(ref,
                         'Отдельно: секреты и служебная диагностика не выводятся в HTML — только в лог; '
                         'временные диагностические поля удаляются сразу после настройки.')

    new_path = DOC_PATH + '.new.docx'
    doc.save(new_path)
    os.replace(new_path, DOC_PATH)

    print('done; paragraphs =', len(doc.paragraphs), 'tables =', len(doc.tables))
    print('backup:', BACKUP_PATH)


if __name__ == '__main__':
    build()
