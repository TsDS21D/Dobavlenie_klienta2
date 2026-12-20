# web_calculators/views.py
"""
Представления (views) приложения "Веб-калькуляторы".

Содержит три функции:
1. web_calculator_view        — публичная HTML-страница калькулятора (для тестов).
2. web_calculator_options_api — GET-эндпоинт с опциями калькулятора (для сайта).
3. web_calculator_price_api   — POST-эндпоинт с расчётом цены (для сайта).

API-эндпоинты отдают JSON. Страница — обычный HTML.
Авторизация не требуется: и страница, и API публичны.
"""

# ===== СТАНДАРТНЫЕ ИМПОРТЫ =====
import json                                       # Разбор JSON тела запроса
import os                                         # Имя файла для скачивания
import time                                       # ВРЕМЕННАЯ ДИАГНОСТИКА: замер шагов
import logging                                    # ВРЕМЕННАЯ ДИАГНОСТИКА: лог шагов
import hmac                                       # Подпись пакета для сайта
import hashlib                                    # HMAC-SHA256
from django.conf import settings                  # BUKVA_SENDER_TOKEN
logger = logging.getLogger(__name__)              # ВРЕМЕННАЯ ДИАГНОСТИКА
from django.http import FileResponse, Http404, JsonResponse  # JSON-ответ и скачивание файла
from django.shortcuts import render, get_object_or_404
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_POST
from django.views.decorators.cache import never_cache
from django.views.decorators.clickjacking import xframe_options_exempt
from django.contrib.auth.decorators import login_required, user_passes_test

from decimal import Decimal

from calculator.services_webcalc import apply_unit_price_rounding

# ===== ИМПОРТЫ НАШИХ МОДУЛЕЙ =====
from .models import WebCalculator
from .services import (
    get_options,
    calculate_price,
    create_proschet_from_webcalc,
    build_product_for_webcalc,
    OrderCalculationError,
)


# Калькуляторы, показываемые на внутренней странице ИС «Калькуляторы».
MANAGER_CALCULATOR_SLUGS = ('vizitki', 'listovki')

# Карточка «Наклейки» на внутренней странице:
# простая кнопка, три группы плоттерной резки и стикерпак.
MANAGER_STICKER_SIMPLE_SLUG = 'pryamougolnye-naklejki'
MANAGER_STICKER_PACK_SLUG = 'stikerpaki'
MANAGER_STICKER_PLOTTER_GROUPS = (
    ('На листе с насечкой', 'plotter-na-liste'),
    ('Каждая наклейка отдельно', 'plotter-kazhdaya-otdelno'),
    ('Каждая отдельно с полем', 'plotter-kazhdaya-otdelno-s-polem'),
)


# ============================================================================
# ПУБЛИЧНАЯ HTML-СТРАНИЦА (для тестов)
# ============================================================================

@never_cache
@xframe_options_exempt
def web_calculator_view(request, slug):
    """
    Публичная страница калькулятора на нашем домене.
    Пока служит для тестирования API: рисует форму, дёргает API через JS,
    отображает результат. На боевом сайте этот HTML будет встроен в bukva-a.ru.

    @xframe_options_exempt убирает заголовок X-Frame-Options для этой вью,
    чтобы страницу можно было встроить в iframe на bukva-a.ru.
    Дополнительно мы сами ставим Content-Security-Policy: frame-ancestors —
    более точный современный способ указать, кто может встраивать страницу.
    """
    calculator = get_object_or_404(WebCalculator, slug=slug, is_active=True)

    # Внутреннее встраивание в iframe на странице ИС: в отличие от iframe
    # на сайте bukva-a.ru, остаются доступны действия сотрудника.
    internal_embed = request.GET.get('embed') == 'internal'

    # Кнопки-варианты одной линейки (например: прямоугольные / произвольные / круглые).
    lineup_calculators = []
    if calculator.lineup:
        lineup_calculators = list(
            WebCalculator.objects
            .filter(lineup=calculator.lineup, is_active=True)
            .order_by('order', 'id')
        )

    response = render(request, 'web_calculators/calculator.html', {
        'calculator': calculator,
        # Калькуляторы той же линейки: шаблон рисует из них кнопки над формой.
        'lineup_calculators': lineup_calculators,
        # Кнопки действий (создать просчёт, шаблон, заказ) показываем
        # только сотрудникам: сама страница нужна и клиентам в iframe
        # на bukva-a.ru, но действия доступны только в ИС.
        'is_staff': request.user.is_staff,
        # Внутренний iframe: JS не включает клиентский режим, но скрывает
        # шапку и передаёт родителю высоту.
        'internal_embed': internal_embed,
    })
    # Разрешаем встраивать только с bukva-a.ru (и со своего домена — на случай тестов).
    response['Content-Security-Policy'] = (
        "frame-ancestors 'self' https://bukva-a.ru https://www.bukva-a.ru"
    )
    return response


# ============================================================================
# СКАЧИВАНИЕ ТЕХНИЧЕСКИХ ТРЕБОВАНИЙ КАЛЬКУЛЯТОРА
# ============================================================================

@require_GET
def web_calculator_technical_requirements(request, slug):
    """
    Отдаёт PDF технических требований конкретного калькулятора как вложение.
    Адрес находится под /web-calc/, поэтому доступен сайту через прокси.
    """
    calculator = get_object_or_404(WebCalculator, slug=slug, is_active=True)
    file_field = calculator.technical_requirements_file
    if not file_field:
        raise Http404('Файл технических требований не загружен')

    try:
        file_handle = file_field.open('rb')
    except (FileNotFoundError, OSError):
        raise Http404('Файл технических требований не найден на диске')

    filename = os.path.basename(file_field.name)
    return FileResponse(
        file_handle,
        as_attachment=True,
        filename=filename,
        content_type='application/pdf',
    )


# ============================================================================
# ВНУТРЕННЯЯ СТРАНИЦА ИС: СПИСОК КАЛЬКУЛЯТОРОВ
# ============================================================================

@login_required(login_url='/login/')
def manager_catalog(request):
    """
    Страница сотрудника со списком калькуляторов.

    Пока показывает только калькуляторы из MANAGER_CALCULATOR_SLUGS.
    Каждый калькулятор раскрывается прямо на странице в iframe.
    """
    calculators = (
        WebCalculator.objects
        .filter(slug__in=MANAGER_CALCULATOR_SLUGS, is_active=True)
        .order_by('order', 'name')
    )

    # Карточка «Наклейки»: простая кнопка, три группы плоттерной резки
    # и отдельный стикерпак.
    # Кнопка группы открывает первый по порядку калькулятор её линейки;
    # остальные формы переключаются кнопками линейки внутри iframe.
    sticker_simple = (
        WebCalculator.objects
        .filter(slug=MANAGER_STICKER_SIMPLE_SLUG, is_active=True)
        .first()
    )

    sticker_pack = (
        WebCalculator.objects
        .filter(slug=MANAGER_STICKER_PACK_SLUG, is_active=True)
        .first()
    )

    lineup_names = [lineup for _, lineup in MANAGER_STICKER_PLOTTER_GROUPS]
    lineup_calculators = (
        WebCalculator.objects
        .filter(lineup__in=lineup_names, is_active=True)
        .order_by('order', 'id')
    )
    first_by_lineup = {}
    for calculator in lineup_calculators:
        if calculator.lineup not in first_by_lineup:
            first_by_lineup[calculator.lineup] = calculator

    sticker_plotter_groups = []
    for title, lineup in MANAGER_STICKER_PLOTTER_GROUPS:
        calculator = first_by_lineup.get(lineup)
        if calculator:
            sticker_plotter_groups.append({
                'title': title,
                'calculator': calculator,
            })

    return render(request, 'web_calculators/manager_catalog.html', {
        'calculators': calculators,
        'sticker_simple': sticker_simple,
        'sticker_pack': sticker_pack,
        'sticker_plotter_groups': sticker_plotter_groups,
        # Подсветка пункта «Калькуляторы» в общей правой панели.
        'active_app': 'web_calculators',
    })


# ============================================================================
# API: ОПЦИИ
# ============================================================================

@require_GET
def web_calculator_options_api(request, slug):
    """
    GET /web-calc/api/<slug>/options/
    Возвращает структуру опций калькулятора: принтеры, бумаги, плёнки,
    работы, диапазоны размеров, пресеты.
    """
    calculator = get_object_or_404(WebCalculator, slug=slug, is_active=True)
    data = get_options(calculator)
    return JsonResponse(data)


# ============================================================================
# API: РАСЧЁТ ЦЕНЫ
# ============================================================================

@csrf_exempt
@require_POST
def web_calculator_price_api(request, slug):
    """
    POST /web-calc/api/<slug>/price/
    Принимает JSON с параметрами заказа. Возвращает JSON с ценой.
    При ошибке валидации возвращает 400 и описание.
    """
    calculator = get_object_or_404(WebCalculator, slug=slug, is_active=True)

    # Разбор JSON.
    try:
        payload = json.loads(request.body.decode('utf-8'))
    except (json.JSONDecodeError, UnicodeDecodeError):
        return JsonResponse({
            'success': False,
            'error': 'Некорректный JSON в теле запроса',
            'error_code': 'bad_json',
        }, status=400)

    # Расчёт.
    _t = time.time()
    try:
        result = calculate_price(calculator, payload)
    except OrderCalculationError as e:
        return JsonResponse(e.to_dict(), status=400)
    except Exception as e:
        import traceback
        traceback.print_exc()
        return JsonResponse({
            'success': False,
            'error': f'Внутренняя ошибка: {e}',
            'error_code': 'internal_error',
        }, status=500)

    return JsonResponse(result)

# ============================================================================
# API: СОЗДАНИЕ ПРОСЧЁТА ИЗ ВЕБ-КАЛЬКУЛЯТОРА (только для сотрудников)
# ============================================================================

def _is_staff(user):
    """Проверка: пользователь — сотрудник (is_staff)."""
    return user.is_authenticated and user.is_staff


@login_required(login_url='/login/')
@user_passes_test(_is_staff)
@require_POST
def web_calculator_create_proschet_api(request, slug):
    """
    POST /web-calc/api/<slug>/create-proschet/

    Создаёт реальный просчёт (calculator.Proschet) со всеми вложенными
    объектами на основе параметров, выбранных в веб-калькуляторе.

    Доступно только сотрудникам (is_staff).
    Требует CSRF-токен (без @csrf_exempt) — JS шлёт его в заголовке
    X-CSRFToken.

    Формат тела запроса — тот же, что у price_api.
    Ответ: { success, proschet_id, proschet_number, proschet_title }.
    """
    calculator = get_object_or_404(WebCalculator, slug=slug, is_active=True)

    # Разбор JSON.
    try:
        payload = json.loads(request.body.decode('utf-8'))
    except (json.JSONDecodeError, UnicodeDecodeError):
        return JsonResponse({
            'success': False,
            'error': 'Некорректный JSON в теле запроса',
            'error_code': 'bad_json',
        }, status=400)

    # Создание просчёта.
    try:
        proschet = create_proschet_from_webcalc(
            calculator, payload, user=request.user,
        )
    except OrderCalculationError as e:
        return JsonResponse(e.to_dict(), status=400)
    except Exception as e:
        import traceback
        traceback.print_exc()
        return JsonResponse({
            'success': False,
            'error': f'Внутренняя ошибка: {e}',
            'error_code': 'internal_error',
        }, status=500)

    return JsonResponse({
        'success': True,
        'proschet_id': proschet.id,
        'proschet_number': proschet.number,
        'proschet_title': proschet.title,
    })


# ============================================================================
# API: ДОБАВЛЕНИЕ ТОВАРА В КОРЗИНУ MOGUTA (bukva-a.ru)
# ============================================================================

@csrf_exempt
@require_POST
def web_calculator_add_to_cart_api(request, slug):
    """
    POST /web-calc/api/<slug>/add-to-cart/

    Создаёт РЕАЛЬНЫЙ просчёт (Proschet) в БД beauty-print.ru, затем —
    товар в каталоге bukva-a.ru через Moguta API с артикулом PR-N
    (номер просчёта). Возвращает product_id и характеристики товара.

    Дальше JS внутри iframe передаст product_id родителю на bukva-a.ru,
    а тот добавит товар в корзину через POST /cart.

    Публичный эндпоинт — CSRF отключён (@csrf_exempt), потому что
    запросы идут с чужого домена (bukva-a.ru).

    ЧТО ИЗМЕНИЛОСЬ:
        Раньше эндпоинт НЕ создавал просчёт в БД — просто считал цену
        в памяти и слал товар в Moguta с code=CALC-<slug>-<timestamp>.
        Теперь:
          1. Создаётся Proschet в БД (это «якорь» для пересчёта цен).
          2. code товара = proschet.number (например, "PR-42").
          3. Цена товара = proschet.total_price (актуальная цена просчёта).
        Благодаря этому при открытии корзины на bukva-a.ru плагин
        найдёт товар по префиксу "PR-" и запросит актуальную цену.
    """
    calculator = get_object_or_404(WebCalculator, slug=slug, is_active=True)

    # Разбор JSON.
    try:
        payload = json.loads(request.body.decode('utf-8'))
    except (json.JSONDecodeError, UnicodeDecodeError):
        return JsonResponse({
            'success': False,
            'error': 'Некорректный JSON в теле запроса',
            'error_code': 'bad_json',
        }, status=400)

    # ===== 1. Считаем цену — для логирования и как быстрый чек валидации =====
    # Если payload некорректен, calculate_price бросит OrderCalculationError,
    # и мы вернём клиенту понятную ошибку (не создавая просчёт в БД).
    _t = time.time()
    try:
        result = calculate_price(calculator, payload)
    except OrderCalculationError as e:
        return JsonResponse(e.to_dict(), status=400)
    except Exception as e:
        import traceback
        traceback.print_exc()
        return JsonResponse({
            'success': False,
            'error': f'Внутренняя ошибка расчёта: {e}',
            'error_code': 'internal_error',
        }, status=500)
    
    logger.warning('add-to-cart: calc %.2f s', time.time() - _t)
    # ===== 2. Создаём РЕАЛЬНЫЙ просчёт в БД =====
    # Это «якорь», по которому потом будем пересчитывать актуальную цену
    # (когда клиент откроет корзину на bukva-a.ru).
    _t = time.time()
    try:
        proschet = create_proschet_from_webcalc(
            calculator, payload, user=None,
            # Масса уже посчитана выше — передаём, чтобы не считать дважды
            # и записать в параметры просчёта ровно то же значение.
            mass_g=result['total_mass_g'],
        )
    except OrderCalculationError as e:
        # Ошибки валидации — возвращаем клиенту как есть.
        return JsonResponse(e.to_dict(), status=400)
    except Exception as e:
        # Внутренняя ошибка — логируем, отдаём 500.
        import traceback
        traceback.print_exc()
        return JsonResponse({
            'success': False,
            'error': f'Ошибка создания просчёта: {e}',
            'error_code': 'proschet_creation_error',
        }, status=500)
    logger.warning('add-to-cart: proschet %.2f s', time.time() - _t)
    # ===== 2.1. Помечаем просчёт как «из корзины сайта» =====
    # Такой просчёт — технический якорь для корзины на bukva-a.ru:
    #   • по его номеру (PR-N) сайт запрашивает актуальную цену;
    #   • при конвертации заявки из него создаётся изделие.
    # В общем списке /proschety такие записи по умолчанию не показываем,
    # чтобы они не мешали менеджеру (переключатель на странице).
    #
    # Сохраняем через update_fields: пересчитывать ничего не нужно,
    # и мы точно не тронем остальные поля просчёта.
    # Если по какой-то причине сохранение не удалось — не роняем
    # добавление в корзину: клиент важнее пометки. Просто пишем в лог.
    try:
        proschet.is_from_cart = True
        proschet.save(update_fields=['is_from_cart'])
    except Exception:
        import traceback
        traceback.print_exc()

    # ===== 3. Собираем данные товара для Moguta =====
    # Передаём proschet — из него берётся номер (code) и итоговая цена.
    _t = time.time()
    try:
        # BEAUTY-PRINT: цену товара подгоняем так же, как страница просчёта,
        # иначе клиент сразу после добавления в корзину видит СЫРУЮ сумму
        # (14 563), а правильная (14 580) появляется только после обновления
        # цен плагином на сайте.
        rounded_price = apply_unit_price_rounding(
            Decimal(str(result['total_price'])),
            proschet.circulation,
        )

        product_data = build_product_for_webcalc(
            calculator,
            payload,
            proschet=proschet,
            price=rounded_price,
            mass_g=result['total_mass_g'],
        )
    except Exception as e:
        import traceback
        traceback.print_exc()
        return JsonResponse({
            'success': False,
            'error': f'Ошибка формирования товара: {e}',
            'error_code': 'build_error',
        }, status=500)

    # ===== 4. Подписываем данные товара для сайта =====
    logger.warning('add-to-cart: build %.2f s', time.time() - _t)

    secret = getattr(settings, 'BUKVA_SENDER_TOKEN', '')
    if not secret:
        return JsonResponse({
            'success': False,
            'error': 'Не настроен секрет передачи товара на сайт',
            'error_code': 'import_secret_missing',
        }, status=500)

    payload_json = json.dumps(
        product_data,
        ensure_ascii=False,
        separators=(',', ':'),
    )
    ts = int(time.time())
    signature = hmac.new(
        secret.encode('utf-8'),
        f'{payload_json}|{ts}'.encode('utf-8'),
        hashlib.sha256,
    ).hexdigest()

    # ===== 5. Успех — отдаём пакет, товар создаст сайт =====
    return JsonResponse({
        'success': True,
        'import': {
            'payload': payload_json,
            'sig': signature,
            'ts': ts,
        },
        'product_code': product_data['code'],
        'product_title': product_data['title'],
        'price': float(rounded_price),
        'proschet_id': proschet.id,
        'proschet_number': proschet.number,
        'properties': product_data.get('property', []),
    })