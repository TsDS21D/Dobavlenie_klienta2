# clickcounter/middleware.py
#
# Шлюз доступа к информационной системе.
#
# ЗАЧЕМ:
#   Вся ИС beauty-print.ru должна быть доступна только сотрудникам,
#   которые вошли в систему. Единственное исключение — веб-калькулятор,
#   который сайт bukva-a.ru показывает клиентам в iframe через
#   web-calc-proxy.php (запросы приходят с IP сайта).
#
# КАК РАБОТАЕТ:
#   • вошедшего пользователя пропускаем всегда;
#   • без входа пропускаем только PUBLIC_PREFIXES (вход/выход, админка,
#     статика, API сайта, подписанные скачивания);
#   • страницу и API веб-калькулятора пропускаем без входа только
#     для запросов с IP сайта (BUKVA_ALLOWED_IPS / WEB_CALC_EMBED_IPS);
#   • всё остальное — редирект на страницу входа с next=.
#
# АВАРИЙНЫЙ ВЫКЛЮЧАТЕЛЬ:
#   LOGIN_REQUIRED=0 в .env отключает шлюз целиком (middleware пропускает
#   все запросы). Нужен на случай, если после деплоя что-то пошло не так:
#   выставляем 0, перезапускаем daphne, разбираемся.

from django.conf import settings
from django.contrib.auth.views import redirect_to_login


class LoginRequiredMiddleware:
    """
    Требует входа для всех страниц и API, кроме явно публичных адресов.
    """

    # Адреса, доступные без входа.
    #
    # ВАЖНО: здесь только то, что действительно должно работать без
    # Django-сессии. Всё остальное закрыто по умолчанию, поэтому новый
    # раздел ИС автоматически окажется за логином.
    PUBLIC_PREFIXES = (
        # Вход и выход (LOGIN_URL = /counter/login/).
        '/login/',
        '/logout/',
        '/counter/login/',
        '/counter/logout/',

        # Админка Django: у неё своя авторизация.
        '/admin/',

        # Статика и медиа. Медиа в проде отдаёт nginx; чувствительные
        # каталоги (макеты, счета, промежуточные файлы) закрыты там же.
        '/static/',
        '/media/',

        # API сайта bukva-a.ru (серверные вызовы с секретом/токеном).
        '/web-orders/api/receive/',
        '/web-orders/api/statuses/',
        '/web-orders/api/site/',
        '/web-orders/api/client/files/',
        '/web-orders/api/terms/quote/',
        '/calculator/api/get-webcalc-prices/',

        # Подписанные скачивания макетов и счетов для клиента.
        # Защита — токен в ссылке, а не Django-сессия.
        '/web-orders/files/',
        '/web-orders/invoices/',

        # Статус восстановления из полной копии. Доступен без входа:
        # во время восстановления база заменяется, сессии недоступны.
        # Защита — одноразовый job-токен в параметре запроса.
        '/orders/api/full-restore-status/',
    )

    # Префикс веб-калькулятора: страница /web-calc/<slug>/ и её API.
    # Без входа доступен только запросам с IP сайта.
    CALCULATOR_PREFIX = '/web-calc/'

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        # Аварийный выключатель.
        if not getattr(settings, 'LOGIN_REQUIRED', True):
            return self.get_response(request)

        # Вошедший сотрудник проходит всегда.
        user = getattr(request, 'user', None)
        if user is not None and user.is_authenticated:
            return self.get_response(request)

        path = request.path_info

        # Публичные адреса.
        if path.startswith(self.PUBLIC_PREFIXES):
            return self.get_response(request)

        # Веб-калькулятор для клиентов сайта: только с IP сайта.
        if path.startswith(self.CALCULATOR_PREFIX) and self._is_site_request(request):
            return self.get_response(request)

        # Всё остальное — на вход.
        return redirect_to_login(request.get_full_path(), settings.LOGIN_URL)

    @staticmethod
    def _client_ip(request):
        """
        IP клиента так же, как в API сайта: сначала X-Forwarded-For
        (первый адрес), иначе REMOTE_ADDR.
        """
        xff = request.META.get('HTTP_X_FORWARDED_FOR', '')
        if xff:
            return xff.split(',')[0].strip()
        return request.META.get('REMOTE_ADDR', '')

    def _is_site_request(self, request):
        """True, если запрос пришёл с сервера сайта bukva-a.ru."""
        allowed = getattr(settings, 'WEB_CALC_EMBED_IPS', None)
        if allowed is None:
            allowed = getattr(settings, 'BUKVA_ALLOWED_IPS', [])
        return bool(allowed) and self._client_ip(request) in allowed


# ============================================================================
# РЕЖИМ ОБСЛУЖИВАНИЯ ВО ВРЕМЯ ВОССТАНОВЛЕНИЯ ИЗ ПОЛНОЙ КОПИИ
# ============================================================================

MAINTENANCE_HTML = """<!DOCTYPE html>
<html lang="ru">
<head>
    <meta charset="UTF-8">
    <meta http-equiv="refresh" content="5">
    <title>Идёт восстановление — Типография «Буква А»</title>
    <style>
        body { font-family: system-ui, -apple-system, "Segoe UI", Arial, sans-serif;
               background: #f4faf6; color: #24352f; display: flex;
               align-items: center; justify-content: center; min-height: 100vh; margin: 0; }
        .card { background: #fff; border: 1px solid #dce6e1; border-radius: 16px;
                padding: 2rem 2.4rem; max-width: 520px; text-align: center;
                box-shadow: 0 12px 32px rgba(16, 40, 32, 0.07); }
        h1 { font-size: 1.25rem; margin: 0 0 0.7rem; color: #0B8661; }
        p { margin: 0.4rem 0; color: #5b6b64; font-size: 0.95rem; line-height: 1.5; }
    </style>
</head>
<body>
    <div class="card">
        <h1>Идёт восстановление из резервной копии</h1>
        <p>База и файлы заменяются. Это может занять несколько минут.</p>
        <p>Страница обновится автоматически — закрывать её не нужно.</p>
    </div>
</body>
</html>
"""


class RestoreMaintenanceMiddleware:
    """
    Пока идёт восстановление из полной копии, все страницы отдают 503.

    Проверяет только файл статуса (backups_tmp/restore_status.json)
    и в базу не ходит — её в этот момент как раз заменяют.

    Доступной остаётся страница статуса восстановления: её опрашивает
    интерфейс, а база для неё не нужна.
    """

    # Адреса, которые не блокируются.
    ALLOWED_PREFIXES = ('/orders/api/full-restore-status/',)

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        # Импорт внутри метода: при старте Django приложение orders
        # может быть ещё не загружено.
        from orders.full_restore import is_maintenance

        if is_maintenance() and not request.path_info.startswith(self.ALLOWED_PREFIXES):
            from django.http import HttpResponse
            return HttpResponse(
                MAINTENANCE_HTML,
                status=503,
                content_type='text/html; charset=utf-8',
            )
        return self.get_response(request)

