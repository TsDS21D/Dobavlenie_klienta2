# -*- coding: utf-8 -*-
"""
Восстановление системы из полной копии: pg_restore + файлы media + проверка.

Схема:
    1. Пользователь загружает full_backup_*.zip через интерфейс.
    2. Архив проверяется (ZIP, db.dump, manifest.json).
    3. Взводится режим обслуживания (файл статуса), все страницы отдают 503.
    4. Отдельный процесс (systemd-run, вне cgroup daphne) выполняет:
       отключение сессий БД → pg_restore --clean --if-exists →
       замена media (старая папка — в media_prev_<дата>) → сверка с манифестом.
    5. Перезапуск daphne-beauty и снятие режима обслуживания.

Файл статуса — backups_tmp/restore_status.json. Он же — флаг обслуживания:
middleware смотрит только на файл, в базу не ходит.
"""

import json
import os
import shutil
import subprocess
import sys
import uuid
import zipfile
from datetime import datetime, timedelta
from pathlib import Path

from django.conf import settings
from django.db import ProgrammingError, connection

from .full_backup import _decode_output, backup_dir, media_files, table_stats

# Имя файла статуса в backups_tmp.
STATUS_FILE = 'restore_status.json'

# Адрес, который остаётся доступным во время восстановления.
STATUS_URL = '/orders/api/full-restore-status/'

# Сколько хранить папку media_prev_*.
MEDIA_PREV_LIFETIME = timedelta(hours=24)

# Защита от «зависшего» статуса. Если процесс восстановления упал сразу
# (например, при импорте настроек), состояние остаётся 'starting'.
# Чтобы приложение не висело в обслуживании вечно, такой статус считаем
# устаревшим через 2 минуты. Рабочий 'running' — через час.
STALE_STARTING = timedelta(minutes=2)
STALE_RUNNING = timedelta(minutes=60)

# Windows: локальная машина. Здесь нет systemd, а соединения с базой
# не убиваем — службу перезапускать нечем, и они остаются рабочими.
IS_WINDOWS = sys.platform.startswith('win')


# ---------------------------------------------------------------------------
# СТАТУС
# ---------------------------------------------------------------------------

def status_path():
    return backup_dir() / STATUS_FILE


def read_status():
    path = status_path()
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}


def write_status(**fields):
    data = read_status()
    data.update(fields)
    path = status_path()
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8')
    tmp.replace(path)
    return data


def is_maintenance():
    """Идёт ли восстановление прямо сейчас (режим обслуживания)."""
    data = read_status()
    state = data.get('state')
    if state not in ('starting', 'running'):
        return False

    age = _status_age()
    if age is None:
        return False
    limit = STALE_STARTING if state == 'starting' else STALE_RUNNING
    return age <= limit


def _status_age():
    """Сколько секунд назад статус обновлялся (None — файла нет)."""
    try:
        return datetime.now() - datetime.fromtimestamp(status_path().stat().st_mtime)
    except OSError:
        return None


def status_for_ui():
    """
    Статус для интерфейса. Зависший 'starting' показываем как ошибку,
    чтобы оверлей не крутился бесконечно.
    """
    data = read_status()
    if data.get('state') == 'starting':
        age = _status_age()
        if age is not None and age > STALE_STARTING:
            data = dict(data)
            data['state'] = 'failed'
            data['step'] = 'Ошибка'
            data['error'] = (
                'Процесс восстановления не запустился. '
                'Проверьте файл backups_tmp/restore_*.log на сервере.'
            )
    return data


# ---------------------------------------------------------------------------
# ПРОВЕРКА АРХИВА
# ---------------------------------------------------------------------------

def validate_archive(zip_path):
    """
    Проверяет, что это корректная полная копия. Возвращает манифест.
    Ничего не меняет. При ошибке — ValueError с понятным текстом.
    """
    zip_path = Path(zip_path)
    if not zip_path.exists():
        raise ValueError('файл не найден на сервере')

    try:
        with zipfile.ZipFile(zip_path) as zf:
            bad = zf.testzip()
            if bad is not None:
                raise ValueError('архив повреждён: %s' % bad)

            names = set(zf.namelist())
            if 'db.dump' not in names:
                raise ValueError('в архиве нет db.dump')
            if 'manifest.json' not in names:
                raise ValueError('в архиве нет manifest.json')

            try:
                manifest = json.loads(zf.read('manifest.json').decode('utf-8'))
            except ValueError:
                raise ValueError('manifest.json не читается')

            if not isinstance(manifest.get('tables'), list) or not manifest['tables']:
                raise ValueError('в манифесте нет списка таблиц')

            if manifest.get('media_included'):
                media_names = [n for n in names if n.startswith('media/') and not n.endswith('/')]
                if len(media_names) != len(manifest.get('media') or []):
                    raise ValueError(
                        'файлов в архиве (%d) не столько, сколько в манифесте (%d)'
                        % (len(media_names), len(manifest.get('media') or []))
                    )
            return manifest
    except zipfile.BadZipFile:
        raise ValueError('файл не является корректным ZIP-архивом')


# ---------------------------------------------------------------------------
# ЗАПУСК ОТДЕЛЬНОГО ПРОЦЕССА
# ---------------------------------------------------------------------------

def spawn_restore(zip_path, include_media, job):
    """
    Запускает восстановление отдельным процессом.

    На сервере (Linux + systemd) — через systemd-run: юнит живёт вне cgroup
    daphne, поэтому может перезапустить службу и не быть убитым вместе с ней.

    На локальной машине (Windows, без systemd) — обычный отдельный процесс
    с записью вывода в backups_tmp/restore_<job>.log.
    """
    manage_py = Path(settings.BASE_DIR) / 'manage.py'
    args = [
        sys.executable,
        str(manage_py),
        'restore_full_backup',
        str(zip_path),
        '--job', job,
        '--files', '1' if include_media else '0',
    ]

    systemd_run = shutil.which('systemd-run')
    if systemd_run and not IS_WINDOWS:
        cmd = [
            systemd_run,
            '--unit=beauty-restore-%s' % job,
            '--collect',
            '--working-directory=%s' % settings.BASE_DIR,
        ] + args
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        if result.returncode != 0:
            raise RuntimeError((result.stderr or result.stdout or '').strip()[:1000])
        return

    # Без systemd: отдельный процесс, который переживёт текущий запрос.
    log_path = backup_dir() / ('restore_%s.log' % job)
    log_file = open(log_path, 'ab')

    # Ребёнок пишет вывод в файл: без этих переменных Python возьмёт
    # кодировку консоли (на русской Windows — cp1251) и упадёт на эмодзи
    # в settings.py ещё до старта команды.
    env = os.environ.copy()
    env['PYTHONUTF8'] = '1'
    env['PYTHONIOENCODING'] = 'utf-8'

    kwargs = {
        'cwd': str(settings.BASE_DIR),
        'stdout': log_file,
        'stderr': subprocess.STDOUT,
        'env': env,
    }
    if IS_WINDOWS:
        kwargs['creationflags'] = (
            subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS
        )
    else:
        kwargs['start_new_session'] = True
    subprocess.Popen(args, **kwargs)


# ---------------------------------------------------------------------------
# ВОССТАНОВЛЕНИЕ
# ---------------------------------------------------------------------------

def _db_env():
    db = connection.settings_dict
    env = os.environ.copy()
    if db.get('PASSWORD'):
        env['PGPASSWORD'] = db['PASSWORD']
    return db, env


def _terminate_sessions():
    """Отключает все остальные подключения к текущей базе."""
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
            "WHERE datname = current_database() AND pid <> pg_backend_pid()"
        )


def _reset_schema():
    """
    Полностью очищает схему public.

    Нужно вместо pg_restore --clean: в базе могут остаться таблицы,
    которых нет в копии (например, старые zakazy_zakaz), и они держат
    внешние ключи на восстанавливаемые таблицы — --clean на них падает.

    Возвращает True, если схему удалось пересоздать. Если прав на схему
    нет — False, тогда восстановление пойдёт через pg_restore --clean.
    """
    try:
        with connection.cursor() as cursor:
            cursor.execute('DROP SCHEMA IF EXISTS public CASCADE')
            cursor.execute('CREATE SCHEMA public')
        return True
    except ProgrammingError:
        return False


def _pg_restore(dump_path, clean=False):
    """Восстанавливает базу: в пустую схему или через --clean."""
    db, env = _db_env()
    cmd = ['pg_restore']
    if clean:
        cmd += ['--clean', '--if-exists']
    cmd += [
        '--no-owner', '--no-privileges',
        '-h', db.get('HOST') or 'localhost',
        '-p', str(db.get('PORT') or 5432),
        '-U', db.get('USER') or '',
        '-d', db.get('NAME') or '',
        str(dump_path),
    ]
    result = subprocess.run(cmd, env=env, capture_output=True, timeout=3600)
    if result.returncode != 0:
        tail = _decode_output(result.stderr or result.stdout).strip()[-2000:]
        raise RuntimeError('pg_restore завершился с ошибкой: %s' % tail)


def cleanup_old_media_prev():
    """Удаляет папки media_prev_* старше суток."""
    base = Path(settings.MEDIA_ROOT).parent
    limit = datetime.now() - MEDIA_PREV_LIFETIME
    for entry in base.glob('media_prev_*'):
        try:
            if datetime.fromtimestamp(entry.stat().st_mtime) < limit:
                shutil.rmtree(entry, ignore_errors=True)
        except OSError:
            continue


def _restore_media(zf, manifest):
    """
    Заменяет media содержимым архива. Старую папку переносит в media_prev_*.
    При ошибке возвращает старую папку на место.
    """
    media_root = Path(settings.MEDIA_ROOT)
    stamp = datetime.now().strftime('%Y-%m-%d_%H-%M-%S')
    prev = media_root.parent / ('media_prev_' + stamp)

    if media_root.exists():
        media_root.rename(prev)
    media_root.mkdir(parents=True, exist_ok=True)

    try:
        for name in zf.namelist():
            if not name.startswith('media/') or name.endswith('/'):
                continue
            target = media_root / name[len('media/'):]
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(name) as src, open(target, 'wb') as dst:
                shutil.copyfileobj(src, dst)
    except Exception:
        shutil.rmtree(media_root, ignore_errors=True)
        if prev.exists():
            prev.rename(media_root)
        raise

    return prev


def _check_sequences(manifest):
    """Проверяет, что последовательности не отстают от max(id)."""
    problems = []
    with connection.cursor() as cursor:
        for expected in manifest['tables']:
            if expected.get('max_id') is None:
                continue
            cursor.execute(
                "SELECT pg_get_serial_sequence(%s, 'id')",
                ['"%s"' % expected['table'].replace('"', '""')],
            )
            row = cursor.fetchone()
            sequence = row[0] if row else None
            if not sequence:
                continue
            cursor.execute('SELECT last_value FROM %s' % sequence)
            last_value = cursor.fetchone()[0]
            if last_value < expected['max_id']:
                problems.append(
                    '%s: последовательность %s = %s, а max(id) = %s'
                    % (expected['table'], sequence, last_value, expected['max_id'])
                )
    return problems


def verify_restore(manifest, check_media):
    """Сверка восстановленной базы и файлов с манифестом."""
    mismatches = []

    actual = {item['table']: item for item in table_stats()}
    for expected in manifest['tables']:
        table = expected['table']
        got = actual.get(table)
        if got is None:
            mismatches.append('таблица отсутствует: %s' % table)
            continue
        if got['rows'] != expected['rows']:
            mismatches.append('%s: строк %s, ожидалось %s' % (table, got['rows'], expected['rows']))
        if expected.get('max_id') is not None and got['max_id'] != expected['max_id']:
            mismatches.append(
                '%s: max(id) %s, ожидалось %s' % (table, got['max_id'], expected['max_id']))

    mismatches.extend(_check_sequences(manifest))

    if check_media:
        expected_files = {item['path']: item for item in (manifest.get('media') or [])}
        actual_files = {item['path']: item for item in media_files()}

        for path, expected in expected_files.items():
            got = actual_files.get(path)
            if got is None:
                mismatches.append('файл отсутствует: %s' % path)
            elif got['sha256'] != expected['sha256']:
                mismatches.append('файл отличается: %s' % path)
            elif got['size'] != expected['size']:
                mismatches.append('размер файла отличается: %s' % path)

        for path in sorted(set(actual_files) - set(expected_files))[:50]:
            mismatches.append('лишний файл: %s' % path)

    return mismatches


def perform_restore(zip_path, include_media=True, job=''):
    """
    Полное восстановление. Вызывается из management-команды
    restore_full_backup (отдельный процесс).
    """
    zip_path = Path(zip_path)
    started_at = datetime.now().isoformat(timespec='seconds')
    write_status(
        state='running', job=job, started_at=started_at, finished_at=None,
        step='Проверка архива', include_media=include_media, error=None, report=None,
    )

    try:
        manifest = validate_archive(zip_path)
        cleanup_old_media_prev()

        work_dir = zip_path.parent
        dump_path = work_dir / 'db.dump'
        write_status(step='Распаковка дампа')
        with zipfile.ZipFile(zip_path) as zf:
            with zf.open('db.dump') as src, open(dump_path, 'wb') as dst:
                shutil.copyfileobj(src, dst)

        if not IS_WINDOWS:
            # На сервере чужие соединения мешают DROP SCHEMA.
            # Локально их не трогаем: после восстановления они остаются
            # рабочими, перезапуск службы не нужен.
            write_status(step='Отключение сессий базы')
            _terminate_sessions()

        write_status(step='Очистка схемы public')
        schema_reset = _reset_schema()
        connection.close()

        write_status(step='Восстановление базы')
        _pg_restore(dump_path, clean=not schema_reset)

        if include_media and manifest.get('media_included'):
            write_status(step='Восстановление файлов')
            with zipfile.ZipFile(zip_path) as zf:
                prev = _restore_media(zf, manifest)
            write_status(media_prev=str(prev))

        write_status(step='Проверка')
        mismatches = verify_restore(
            manifest,
            check_media=bool(include_media and manifest.get('media_included')),
        )
        dump_path.unlink(missing_ok=True)

        ok = not mismatches
        write_status(
            state='done' if ok else 'failed',
            step='Готово' if ok else 'Есть расхождения',
            finished_at=datetime.now().isoformat(timespec='seconds'),
            error=None if ok else 'После восстановления найдены расхождения',
            report={
                'ok': ok,
                'tables': len(manifest['tables']),
                'media_files': len(manifest.get('media') or []),
                'mismatches': mismatches[:200],
            },
        )
        return ok, mismatches
    except Exception as exc:
        write_status(
            state='failed',
            step='Ошибка',
            finished_at=datetime.now().isoformat(timespec='seconds'),
            error=str(exc),
        )
        return False, [str(exc)]
    finally:
        if not IS_WINDOWS:
            # На сервере соединения с базой убиты — перезапускаем службу.
            # На локальной машине systemd нет, перезапуск не нужен.
            try:
                subprocess.run(
                    ['systemctl', 'restart', 'daphne-beauty'],
                    capture_output=True, timeout=120,
                )
            except Exception:
                pass
