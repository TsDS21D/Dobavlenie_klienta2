# -*- coding: utf-8 -*-
"""
Полная резервная копия системы: дамп базы + файлы media + манифест проверки.

Копия — это ZIP:
    db.dump        — pg_dump в custom-формате (вся база: id, последовательности,
                     индексы, M2M, права);
    manifest.json  — манифест: по каждой таблице число строк и max(id)
                     для целочисленных ключей, по каждому файлу media —
                     размер и sha256;
    media/...      — файлы (если включены).

Временные файлы живут в backups_tmp/ и удаляются автоматически:
старше суток — при следующем создании копии, а после скачивания их можно
не трогать — они не попадают ни в media, ни в git.
"""

import hashlib
import json
import os
import shutil
import subprocess
import zipfile
from datetime import datetime, timedelta
from pathlib import Path

from django.conf import settings
from django.db import connection

# Сколько хранить временные файлы в backups_tmp.
TMP_LIFETIME = timedelta(hours=24)

# Сколько ждать pg_dump (секунд).
PG_DUMP_TIMEOUT = 1800


def backup_dir():
    """Папка для временных файлов копий (создаётся при необходимости)."""
    path = Path(settings.BASE_DIR) / 'backups_tmp'
    path.mkdir(parents=True, exist_ok=True)
    return path


def cleanup_old_files():
    """Удаляет временные файлы копий старше TMP_LIFETIME."""
    root = backup_dir()
    limit = datetime.now() - TMP_LIFETIME
    for entry in root.iterdir():
        try:
            if datetime.fromtimestamp(entry.stat().st_mtime) < limit:
                if entry.is_dir():
                    shutil.rmtree(entry, ignore_errors=True)
                else:
                    entry.unlink(missing_ok=True)
        except OSError:
            # Файл занят (например, ещё скачивается) — не мешаем.
            continue


def _db_params():
    """Параметры подключения из настроек Django + окружение для pg_dump."""
    db = connection.settings_dict
    env = os.environ.copy()
    if db.get('PASSWORD'):
        env['PGPASSWORD'] = db['PASSWORD']
    return db, env


def _decode_output(raw):
    """
    Декодирует вывод pg_dump/pg_restore.

    На Windows утилиты PostgreSQL пишут сообщения в кодировке консоли
    (русская — cp1251), на Linux — в UTF-8. Пробуем по очереди,
    чтобы текст ошибки не терялся.
    """
    if not raw:
        return ''
    for encoding in ('utf-8', 'cp1251'):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode('utf-8', errors='replace')


def dump_database(dump_path):
    """Снимает дамп базы в custom-формате (pg_dump -Fc)."""
    db, env = _db_params()
    host = db.get('HOST') or 'localhost'
    port = str(db.get('PORT') or 5432)
    user = db.get('USER') or ''
    name = db.get('NAME') or ''

    cmd = [
        'pg_dump',
        '-Fc',                          # custom-формат: восстанавливается pg_restore
        '--no-owner',                   # владелец на сервере тот же — не нужен
        '--no-privileges',
        '-h', host,
        '-p', port,
        '-U', user,
        '-d', name,
        '-f', str(dump_path),
    ]
    result = subprocess.run(
        cmd, env=env, capture_output=True, timeout=PG_DUMP_TIMEOUT)
    if result.returncode != 0:
        raise RuntimeError(
            'pg_dump завершился с ошибкой (%s): %s'
            % (result.returncode, _decode_output(result.stderr).strip()[:1000])
        )


def table_stats():
    """
    По каждой таблице: число строк и максимальный id.

    max(id) имеет смысл только для целочисленного первичного ключа.
    У таблиц с UUID-ключом (например, сессии чанковой загрузки)
    PostgreSQL не умеет max(uuid): для них max_id = None, а число
    строк всё равно попадает в манифест и проверяется при восстановлении.
    """
    # PostgreSQL OID целочисленных типов: int8, int2, int4.
    integer_type_codes = {20, 21, 23}
    stats = []
    with connection.cursor() as cursor:
        for table in connection.introspection.table_names(cursor):
            quoted = '"%s"' % table.replace('"', '""')
            cursor.execute('SELECT count(*) FROM %s' % quoted)
            rows = cursor.fetchone()[0]

            description = connection.introspection.get_table_description(cursor, table)
            columns = {c.name for c in description}
            id_column = next((c for c in description if c.name == 'id'), None)
            max_id = None
            if (
                id_column is not None
                and id_column.type_code in integer_type_codes
            ):
                cursor.execute('SELECT max(id) FROM %s' % quoted)
                max_id = cursor.fetchone()[0]

            stats.append({'table': table, 'rows': rows, 'max_id': max_id})
    return stats


def _sha256(path):
    digest = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def media_files():
    """Список файлов media: путь относительно media, размер, sha256."""
    media_root = Path(settings.MEDIA_ROOT)
    if not media_root.exists():
        return []

    files = []
    for root, _dirs, names in os.walk(media_root):
        for name in names:
            full = Path(root) / name
            try:
                size = full.stat().st_size
            except OSError:
                continue
            files.append({
                'path': full.relative_to(media_root).as_posix(),
                'size': size,
                'sha256': _sha256(full),
            })
    files.sort(key=lambda item: item['path'])
    return files


def create_full_backup_zip(include_media=True):
    """
    Создаёт ZIP с полной копией. Возвращает (путь_к_zip, манифест).
    """
    cleanup_old_files()

    stamp = datetime.now().strftime('%Y-%m-%d_%H-%M-%S')
    work_dir = backup_dir() / ('work_' + stamp)
    work_dir.mkdir(parents=True, exist_ok=True)

    dump_path = work_dir / 'db.dump'
    try:
        dump_database(dump_path)

        files = media_files() if include_media else []
        manifest = {
            'version': '1.0',
            'created_at': datetime.now().isoformat(timespec='seconds'),
            'database': connection.settings_dict.get('NAME'),
            'media_included': bool(include_media),
            'tables': table_stats(),
            'media': files,
        }

        zip_path = backup_dir() / ('full_backup_%s.zip' % stamp)
        with zipfile.ZipFile(zip_path, 'w', zipfile.ZIP_DEFLATED) as zf:
            # Дамп уже сжат — кладём без повторного сжатия.
            zf.write(dump_path, 'db.dump', compress_type=zipfile.ZIP_STORED)
            zf.writestr(
                'manifest.json',
                json.dumps(manifest, ensure_ascii=False, indent=2),
                compress_type=zipfile.ZIP_DEFLATED,
            )
            if include_media:
                media_root = Path(settings.MEDIA_ROOT)
                for item in files:
                    zf.write(media_root / item['path'], 'media/' + item['path'])
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)

    return zip_path, manifest
