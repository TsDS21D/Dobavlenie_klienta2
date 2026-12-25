"""
Хранилище кусков чанковой загрузки макетов.

Куски лежат ВНЕ MEDIA_ROOT: их нельзя скачать по прямой ссылке.
После успешной сборки файл попадает в обычное хранилище pending-файлов,
а папка сессии удаляется.
"""
import os
import shutil
from pathlib import Path

from django.conf import settings


DEFAULT_CHUNK_SIZE = 5 * 1024 * 1024


def get_chunk_size() -> int:
    """Размер куска из настроек с безопасным значением по умолчанию."""
    value = getattr(settings, 'WEB_ORDER_UPLOAD_CHUNK_SIZE', DEFAULT_CHUNK_SIZE)
    try:
        value = int(value)
    except (TypeError, ValueError):
        value = DEFAULT_CHUNK_SIZE
    return value if value > 0 else DEFAULT_CHUNK_SIZE


def get_chunk_root() -> Path:
    """Корень закрытого хранилища кусков."""
    root = getattr(
        settings,
        'WEB_ORDER_UPLOAD_CHUNK_ROOT',
        Path(settings.BASE_DIR) / 'web_order_uploads',
    )
    return Path(root)


def session_dir(upload_id) -> Path:
    """Папка конкретной сессии. upload_id — UUID из базы."""
    return get_chunk_root() / 'sessions' / str(upload_id)


def chunk_path(upload_id, index: int) -> Path:
    """Путь куска. Имя состоит только из номера, без пользовательских данных."""
    return session_dir(upload_id) / f'{int(index):06d}.part'


def count_chunks(file_size: int, chunk_size: int) -> int:
    """Сколько кусков нужно для файла."""
    if file_size <= 0:
        return 0
    return (int(file_size) + int(chunk_size) - 1) // int(chunk_size)


def expected_chunk_size(file_size: int, chunk_size: int, index: int, total_chunks: int) -> int:
    """Ожидаемый размер конкретного куска (последний может быть меньше)."""
    if index < 0 or index >= total_chunks:
        raise ValueError('Некорректный индекс куска')
    if index == total_chunks - 1:
        return int(file_size) - index * int(chunk_size)
    return int(chunk_size)


def received_chunks(upload_id, total_chunks=None) -> list:
    """Список уже принятых кусков. Используется для докачки и прогресса."""
    directory = session_dir(upload_id)
    if not directory.is_dir():
        return []

    result = []
    for entry in directory.iterdir():
        if not entry.is_file() or not entry.name.endswith('.part'):
            continue
        stem = entry.name[:-5]
        if not stem.isdigit():
            continue
        index = int(stem)
        if total_chunks is not None and index >= total_chunks:
            continue
        result.append(index)
    return sorted(result)


def store_chunk(upload_id, index: int, uploaded, expected_size: int) -> int:
    """
    Атомарно сохраняет кусок.

    Сначала пишется .tmp, затем os.replace: оборванный запрос не оставит
    файл с именем принятого куска. Повторная отправка того же куска
    перезаписывает его — это нужно для ретраев.
    """
    target = chunk_path(upload_id, index)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(target.name + '.tmp')

    written = 0
    try:
        with open(temporary, 'wb') as out:
            for piece in uploaded.chunks():
                if not piece:
                    continue
                out.write(piece)
                written += len(piece)
        if written != expected_size:
            raise ValueError(
                f'Размер куска {index}: получено {written}, ожидалось {expected_size}'
            )
        os.replace(temporary, target)
    finally:
        try:
            if temporary.exists():
                temporary.unlink()
        except OSError:
            pass

    return written


def assemble_chunks(upload_id, total_chunks: int, expected_size: int) -> Path:
    """
    Собирает куски в один временный файл. Возвращает путь к нему.

    Читает по 1 МБ, поэтому память не зависит от размера макета.
    """
    target = session_dir(upload_id) / 'assembled.part'
    target.parent.mkdir(parents=True, exist_ok=True)

    try:
        with open(target, 'wb') as out:
            for index in range(total_chunks):
                source = chunk_path(upload_id, index)
                if not source.is_file():
                    raise FileNotFoundError(f'Нет куска {index}')
                with open(source, 'rb') as src:
                    shutil.copyfileobj(src, out, length=1024 * 1024)

        actual_size = target.stat().st_size
        if actual_size != expected_size:
            raise ValueError(
                f'Собранный файл {actual_size} байт, ожидалось {expected_size}'
            )
        return target
    except Exception:
        try:
            if target.exists():
                target.unlink()
        except OSError:
            pass
        raise


def delete_session_chunks(upload_id):
    """Удаляет папку сессии с кусками. Ошибки очистки не должны ломать запрос."""
    try:
        shutil.rmtree(session_dir(upload_id), ignore_errors=True)
    except OSError:
        pass
