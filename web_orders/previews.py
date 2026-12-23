"""
Генерация превью загруженных макетов.

Используется при загрузке файла клиентом или менеджером: из исходного
файла получается небольшая картинка (JPEG) для показа в /order и ЛК.
Если превью сделать нельзя, функция возвращает None — сайт показывает
логотип формата.

Форматы:
    * JPG/JPEG/PNG/TIF/TIFF/PSD — Pillow, первая страница/кадр;
    * PDF/AI/EPS — Ghostscript, первая страница (AI/EPS при неудаче —
      Inkscape);
    * CDR/SVG — Inkscape, первая страница.

Вся внешняя обработка идёт через subprocess с таймаутом; ошибки не
прерывают загрузку файла, а только оставляют его без превью.
"""

from __future__ import annotations

import io
import logging
import os
import shutil
import signal
import subprocess
import tempfile
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

PREVIEW_MAX_SIDE = 600
PREVIEW_TIMEOUT = 30
PREVIEW_JPEG_QUALITY = 85

PILLOW_EXTENSIONS = {
    '.jpg', '.jpeg', '.png', '.tif', '.tiff', '.psd',
}
GHOSTSCRIPT_EXTENSIONS = {'.pdf', '.ai', '.eps'}
INKSCAPE_EXTENSIONS = {'.cdr', '.svg'}


def generate_preview(file_path: str, original_name: str = '') -> Optional[bytes]:
    """
    Возвращает JPEG-превью файла или None.

    file_path — путь к уже сохранённому исходному файлу на диске;
    original_name — имя файла для определения расширения.
    """
    path = Path(file_path)
    if not path.is_file() or path.stat().st_size == 0:
        return None

    ext = Path(original_name or file_path).suffix.lower()

    try:
        if ext in PILLOW_EXTENSIONS:
            return _preview_with_pillow(path)

        if ext in GHOSTSCRIPT_EXTENSIONS:
            data = _preview_with_ghostscript(path, ext)
            if data is not None:
                return data
            # Некоторые AI/EPS/PDF не поддаются Ghostscript — пробуем Inkscape.
            data = _preview_with_inkscape(path)
            return data

        if ext in INKSCAPE_EXTENSIONS:
            return _preview_with_inkscape(path)
    except Exception:
        logger.exception('Не удалось построить превью для %s (%s)', path, ext)

    return None


def attach_preview_to_file(obj) -> bool:
    """
    Строит превью для файла модели и записывает его в поле preview.

    Подходит для WebOrderPendingFile и WebOrderItemFile: у обеих моделей
    есть file, original_name и preview. Ошибка превью не должна ломать
    загрузку файла — просто остаёмся без превью.
    """
    try:
        source = getattr(obj, 'file', None)
        if not source:
            return False

        try:
            path = source.path
        except (NotImplementedError, ValueError):
            logger.warning(
                'Хранилище файла не отдаёт локальный путь — превью не строим: %s',
                source,
            )
            return False

        original_name = getattr(obj, 'original_name', '') or path
        data = generate_preview(path, original_name)
        if not data:
            return False

        from django.core.files.base import ContentFile

        obj.preview.save('preview.jpg', ContentFile(data), save=False)
        obj.save(update_fields=['preview'])
        return True
    except Exception:
        logger.exception('Не удалось привязать превью к %s', obj)
        return False


def _preview_with_pillow(path: Path) -> Optional[bytes]:
    try:
        from PIL import Image, ImageOps
    except ImportError:
        logger.warning('Pillow не установлен — превью изображений недоступны')
        return None

    try:
        with Image.open(path) as image:
            image.seek(0)
            return _image_to_jpeg(image, Image, ImageOps)
    except Exception:
        logger.exception('Pillow не смог обработать %s', path)
        return None


def _preview_with_ghostscript(path: Path, ext: str) -> Optional[bytes]:
    gs = shutil.which('gs')
    if not gs:
        logger.warning('Ghostscript не найден — превью PDF/AI/EPS недоступны')
        return None

    with tempfile.TemporaryDirectory(prefix='beauty-preview-') as tmp:
        output = Path(tmp) / 'preview.png'

        # Для AI/EPS сначала пробуем обычный режим, затем EPSCrop:
        # у разных файлов разный bounding box.
        attempts = [[
            gs,
            '-q',
            '-dNOPAUSE',
            '-dBATCH',
            '-dSAFER',
            '-sDEVICE=png16m',
            '-r150',
            '-dFirstPage=1',
            '-dLastPage=1',
            f'-sOutputFile={output}',
            str(path),
        ]]
        if ext in ('.ai', '.eps'):
            attempts.append(attempts[0][:-1] + ['-dEPSCrop', str(path)])

        for command in attempts:
            if _run_renderer(command) and output.is_file() and output.stat().st_size:
                return _normalize_raster(output)
            if output.exists():
                output.unlink(missing_ok=True)

    return None


def _preview_with_inkscape(path: Path) -> Optional[bytes]:
    inkscape = shutil.which('inkscape')
    if not inkscape:
        logger.warning('Inkscape не найден — превью CDR/SVG/AI/EPS недоступны')
        return None

    with tempfile.TemporaryDirectory(prefix='beauty-preview-') as tmp:
        output = Path(tmp) / 'preview.png'

        commands = [
            [
                inkscape,
                '--export-type=png',
                f'--export-filename={output}',
                '--export-area-page',
                f'--export-width={PREVIEW_MAX_SIDE}',
                str(path),
            ],
            [
                inkscape,
                f'--export-filename={output}',
                '--export-area-page',
                f'--export-width={PREVIEW_MAX_SIDE}',
                str(path),
            ],
        ]

        for command in commands:
            if _run_renderer(command) and output.is_file() and output.stat().st_size:
                return _normalize_raster(output)
            if output.exists():
                output.unlink(missing_ok=True)

    return None


def _run_renderer(command: list[str]) -> bool:
    process = None
    try:
        popen_kwargs = {
            'stdout': subprocess.PIPE,
            'stderr': subprocess.PIPE,
        }
        if os.name != 'nt':
            # Свой процесс-лидер: при таймауте убиваем и Inkscape,
            # и всех его потомков, чтобы не копить зависшие процессы.
            popen_kwargs['start_new_session'] = True

        process = subprocess.Popen(command, **popen_kwargs)

        try:
            stdout, stderr = process.communicate(timeout=PREVIEW_TIMEOUT)
        except subprocess.TimeoutExpired:
            if os.name != 'nt':
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    process.kill()
            else:
                process.kill()

            try:
                process.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()

            logger.warning(
                'Рендерер %s не ответил за %s секунд и был остановлен',
                command[0], PREVIEW_TIMEOUT,
            )
            return False

        if process.returncode != 0:
            stderr_text = (stderr or b'').decode('utf-8', errors='replace')
            logger.warning(
                'Рендерер %s завершился с кодом %s: %s',
                command[0], process.returncode, stderr_text[:500],
            )
            return False

        return True
    except OSError:
        logger.exception('Ошибка запуска рендерера: %s', command[0])
        if process is not None and process.poll() is None:
            process.kill()
        return False


def _normalize_raster(path: Path) -> Optional[bytes]:
    try:
        from PIL import Image, ImageOps
    except ImportError:
        logger.warning('Pillow не установлен — не могу сохранить превью')
        return None

    try:
        with Image.open(path) as image:
            image.seek(0)
            return _image_to_jpeg(image, Image, ImageOps)
    except Exception:
        logger.exception('Не удалось сохранить превью %s', path)
        return None


def _image_to_jpeg(image, Image, ImageOps) -> Optional[bytes]:
    image = ImageOps.exif_transpose(image)

    # Прозрачность накладываем на белый фон, иначе JPEG получится чёрным.
    has_alpha = (
        image.mode in ('RGBA', 'LA')
        or (image.mode == 'P' and 'transparency' in image.info)
    )
    if has_alpha:
        rgba = image.convert('RGBA')
        background = Image.new('RGB', rgba.size, (255, 255, 255))
        background.paste(rgba, mask=rgba.getchannel('A'))
        image = background
    else:
        image = image.convert('RGB')

    image.thumbnail(
        (PREVIEW_MAX_SIDE, PREVIEW_MAX_SIDE),
        Image.Resampling.LANCZOS,
    )

    output = io.BytesIO()
    image.save(
        output,
        format='JPEG',
        quality=PREVIEW_JPEG_QUALITY,
        optimize=True,
    )
    return output.getvalue()
