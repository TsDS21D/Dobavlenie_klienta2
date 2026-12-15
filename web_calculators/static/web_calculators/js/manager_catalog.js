/**
 * Файл: web_calculators/static/web_calculators/js/manager_catalog.js
 * НАЗНАЧЕНИЕ: страница ИС «Калькуляторы».
 *
 * Что делает:
 *  1. Раскрывает/сворачивает карточку калькулятора (независимо от других).
 *  2. При первом раскрытии подгружает калькулятор в iframe (src из data-src).
 *     Карточка «Наклейки» iframe сразу не грузит: калькулятор выбирается кнопкой.
 *  3. Принимает от калькулятора высоту и подгоняет iframe.
 *  4. Если калькулятор уводит на другую страницу ИС (просчёт, шаблон,
 *     заказ), открывает её в основном окне, а не внутри карточки.
 *  5. Сохраняет позицию прокрутки при изменении высоты страницы.
 */

"use strict";

(function () {

    // Исходное значение inline-стиля min-height у body (обычно пустое —
    // тогда действует CSS-правило min-height: 100vh).
    var baseBodyMinHeight = document.body.style.minHeight;
    var temporaryMinHeightActive = false;

    function getPageScrollY() {
        return window.pageYOffset || document.documentElement.scrollTop || 0;
    }

    function restoreBodyMinHeight() {
        if (temporaryMinHeightActive) {
            document.body.style.minHeight = baseBodyMinHeight;
            temporaryMinHeightActive = false;
        }
    }

    /**
     * Сохраняет позицию прокрутки после изменения высоты страницы.
     * Если документ стал ниже текущей прокрутки, временно увеличивает
     * минимальную высоту body, чтобы браузер не подтянул страницу вверх.
     */
    function preserveScrollPosition(scrollY) {
        document.body.style.minHeight = baseBodyMinHeight;
        temporaryMinHeightActive = false;

        var naturalHeight = document.documentElement.scrollHeight;
        var neededHeight = Math.ceil(scrollY + window.innerHeight);

        if (naturalHeight < neededHeight) {
            document.body.style.minHeight = neededHeight + 'px';
            temporaryMinHeightActive = true;
        }

        if (getPageScrollY() !== scrollY) {
            window.scrollTo(0, scrollY);
        }
    }

    /**
     * Когда пользователь прокрутил страницу до самого верха, временная
     * минимальная высота больше не нужна.
     */
    function clearTemporaryMinHeightAtTop() {
        if (temporaryMinHeightActive && getPageScrollY() <= 0) {
            restoreBodyMinHeight();
        }
    }

    /**
     * Находит iframe, которому принадлежит источник сообщения,
     * и выставляет ему высоту.
     */
    function setFrameHeight(source, height) {
        var frames = document.querySelectorAll('.wc-catalog-frame');
        for (var i = 0; i < frames.length; i++) {
            if (frames[i].contentWindow === source) {
                var scrollY = getPageScrollY();
                frames[i].style.height = height + 'px';
                preserveScrollPosition(scrollY);
                return;
            }
        }
    }

    /**
     * Раскрывает или сворачивает карточку.
     * Здесь только переключение состояния; загрузка iframe — в обработчике клика.
     */
    function toggleItem(item, toggle, body) {
        var scrollY = getPageScrollY();
        var willOpen = body.hidden;

        body.hidden = !willOpen;
        toggle.setAttribute('aria-expanded', willOpen ? 'true' : 'false');
        item.classList.toggle('is-open', willOpen);

        if (willOpen) {
            var frame = body.querySelector('.wc-catalog-frame');
            var src = frame ? frame.getAttribute('data-src') : '';
            if (frame && src && !frame.getAttribute('src')) {
                frame.src = src;
            }
        }

        preserveScrollPosition(scrollY);
    }

    /**
     * Загружает выбранный калькулятор в общий iframe карточки «Наклейки»
     * и подсвечивает нажатую кнопку.
     * До первого нажатия кнопки iframe не загружается.
     */
    function openSticker(button) {
        var src = button.getAttribute('data-src');
        if (!src) return;

        var body = button.closest('.wc-catalog-item__body');
        if (!body) return;

        var frame = body.querySelector('.wc-sticker-frame');
        if (!frame) return;

        body.querySelectorAll('.wc-sticker-button').forEach(function (item) {
            item.classList.toggle('is-active', item === button);
        });

        frame.hidden = false;
        if (frame.getAttribute('src') !== src) {
            frame.src = src;
        }
    }

    /**
     * Калькулятор внутри iframe иногда переходит на другую страницу ИС
     * (например, /proschety/ или /orders/). Такие переходы показываем
     * в основном окне, а не внутри карточки.
     */
    function handleFrameLoad(frame) {
        var loc;
        try {
            loc = frame.contentWindow.location;
        } catch (e) {
            return;
        }

        if (!loc || loc.origin !== window.location.origin) return;
        if (loc.href === 'about:blank') return;

        if (loc.pathname.indexOf('/web-calc/') !== 0) {
            window.location.href = loc.href;
        }
    }

    /**
     * Меняет цвет иконки вкладки по состоянию WebSocket.
     * Форма иконки та же, что в orders/base.html (список).
     */
    function setFaviconStatus(status) {
        var favicon = document.getElementById('dynamic-favicon');
        if (!favicon) return;

        var color = '%23999';
        if (status === 'online') color = '%230B8661';
        if (status === 'offline') color = '%23f44336';

        var svg = "<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='none' stroke='" + color + "' stroke-width='2.5' stroke-linecap='round' stroke-linejoin='round'><line x1='8' y1='6' x2='21' y2='6'></line><line x1='8' y1='12' x2='21' y2='12'></line><line x1='8' y1='18' x2='21' y2='18'></line><line x1='3' y1='6' x2='3.01' y2='6'></line><line x1='3' y1='12' x2='3.01' y2='12'></line><line x1='3' y1='18' x2='3.01' y2='18'></line></svg>";
        favicon.href = 'data:image/svg+xml,' + svg;
    }

    /**
     * WebSocket-канал для индикации связи.
     * События не обрабатываем — нужен только статус подключения.
     * Используется тот же канал /ws/orders/, что и в «Товарах»/«Складе».
     */
    function initStatusWebSocket() {
        var protocol = window.location.protocol === 'https:' ? 'wss://' : 'ws://';
        var url = protocol + window.location.host + '/ws/orders/';
        var socket;

        try {
            socket = new WebSocket(url);
        } catch (e) {
            setFaviconStatus('offline');
            return;
        }

        socket.onopen = function () {
            setFaviconStatus('online');
        };

        socket.onclose = function () {
            setFaviconStatus('offline');
            setTimeout(initStatusWebSocket, 3000);
        };

        socket.onerror = function () {
            setFaviconStatus('offline');
        };
    }

    function init() {
        // Индикатор связи в иконке вкладки.
        initStatusWebSocket();

        // Сброс временной минимальной высоты, когда страница вернулась наверх.
        window.addEventListener('scroll', clearTemporaryMinHeightAtTop, { passive: true });

        // Клик по кнопке выбора калькулятора «Наклейки» или по заголовку карточки.
        document.addEventListener('click', function (event) {
            var stickerButton = event.target.closest('.wc-sticker-button');
            if (stickerButton) {
                openSticker(stickerButton);
                return;
            }

            var toggle = event.target.closest('.wc-catalog-item__toggle');
            if (!toggle) return;

            var item = toggle.closest('.wc-catalog-item');
            var body = document.getElementById(toggle.getAttribute('aria-controls'));
            if (!item || !body) return;

            toggleItem(item, toggle, body);
        });

        // Высота от калькулятора.
        window.addEventListener('message', function (event) {
            if (event.origin !== window.location.origin) return;

            var data = event.data;
            if (!data || data.type !== 'mg-resize') return;

            var height = parseInt(data.height, 10);
            if (!isFinite(height) || height <= 0) return;

            setFrameHeight(event.source, height);
        });

        // Переходы внутри iframe на другие страницы ИС.
        document.querySelectorAll('.wc-catalog-frame').forEach(function (frame) {
            frame.addEventListener('load', function () {
                handleFrameLoad(frame);
            });
        });
    }

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', init);
    } else {
        init();
    }

})();
