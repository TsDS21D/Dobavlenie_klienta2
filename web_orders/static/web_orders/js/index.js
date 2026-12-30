/* ============================================================
   web_orders/static/web_orders/js/index.js
   Логика страницы «Заявки с сайта» (/web-orders/).

   ЧТО ДЕЛАЕТ СЕЙЧАС:
     - «Отклонить» — переводит заявку в статус «Отклонена» (AJAX);
     - «Вернуть»   — возвращает отклонённую заявку в «Новые» (AJAX);
     - после любого действия страница обновляется без перезагрузки.

   ЧЕГО ПОКА НЕТ:
     - «Конвертировать в заказ» — кнопка неактивна;
     - WebSocket-обновлений (появятся вместе с иконкой-глобусом).

   ПОЧЕМУ IIFE:
   файл подключается обычным <script>, без модулей, поэтому вся логика
   завёрнута в функцию, чтобы не засорять глобальную область видимости
   (в проекте так же сделаны list_orders.js и detail.js).
   ============================================================ */

(function () {
    'use strict';

    /* ------------------------------------------------------------
       ОПИСАНИЕ ДЕЙСТВИЙ.

       Оба действия устроены одинаково: POST на свой адрес, JSON в ответ,
       затем перерисовка. Поэтому держим их в одном словаре, а не пишем
       две почти одинаковые функции.

       url          — адрес API, к которому дописывается <id>/;
       cssClass     — класс кнопки, по которому ловим клик;
       confirmText  — текст подтверждения; null = спросить не надо;
       successText  — что показать в тосте после успеха.
       ------------------------------------------------------------ */
    var ACTIONS = {
        reject: {
            url: '/web-orders/api/reject/',
            cssClass: 'web-orders-btn--reject',
            // Отклонение меняет статус, и вернуть заявку можно только
            // кнопкой «Вернуть» (в админку ходить не нужно), но
            // подтверждение всё равно полезно: карточка уезжает из
            // рабочей группы, и это легко заметить не сразу.
            confirmText: 'Отклонить заявку?',
            successText: 'Заявка отклонена'
        },
        restore: {
            url: '/web-orders/api/restore/',
            cssClass: 'web-orders-btn--restore',
            // Возврат — безопасное действие, оно ничего не теряет,
            // поэтому лишний диалог только мешает.
            confirmText: null,
            successText: 'Заявка возвращена в работу'
        },
        convert: {
            url: '/web-orders/api/convert/',
            cssClass: 'web-orders-btn--convert',
            // Подтверждение отключено по решению заказчика: диалог
            // на каждую конвертацию мешает работе.
            // ВАЖНО: действие необратимо — заявка уходит в «Конвертирована»,
            // создаётся заказ, вернуть заявку в работу нельзя.
            confirmText: null,
            // Текст собираем из ответа сервера: номер заказа (ORD-N)
            // заранее неизвестен, его присваивает база.
            successText: function (data) {
                return 'Создан заказ ' + data.order_number;
            }
        },
        delete: {
            url: '/web-orders/api/delete/',
            cssClass: 'web-orders-btn--delete',
            // Подтверждение — своя модалка (разметка в шаблоне), а не
            // window.confirm: браузерный диалог выбивается из оформления ИС.
            confirmModalId: 'web-orders-delete-confirm',
            successText: 'Заявка удалена'
        }
    };

    /* ------------------------------------------------------------
       CSRF-токен.

       ЗАЧЕМ: запрос идёт со своей страницы, поэтому Django проверяет
       CSRF. Токен уже лежит в <meta name="csrf-token"> (это в
       orders/base.html), остаётся прочитать его и положить в заголовок
       X-CSRFToken.

       ПОЧЕМУ НЕ ИЗ ПЕЧЕНЬКИ: cookie csrftoken существует, но читать её
       из JS неудобно (нужен разбор document.cookie), а meta — надёжнее
       и работает даже если cookie названа иначе (CSRF_COOKIE_NAME).
       ------------------------------------------------------------ */
    function getCsrfToken() {
        var meta = document.querySelector('meta[name="csrf-token"]');
        return meta ? meta.getAttribute('content') : '';
    }

    /* ------------------------------------------------------------
       Всплывающее уведомление (тост).

       Рисуем в правом нижнем углу, чтобы не перекрывать карточки и
       правую панель навигации. Стили — в index.css, здесь только
       разметка и таймер.

       type: 'success' (зелёный) или 'error' (красный).
       ------------------------------------------------------------ */
    function showToast(message, type) {
        // Контейнер создаём один раз и переиспользуем: так тосты
        // выстраиваются друг под другом, а не накладываются.
        var container = document.querySelector('.web-orders-toasts');
        if (!container) {
            container = document.createElement('div');
            container.className = 'web-orders-toasts';
            document.body.appendChild(container);
        }

        var toast = document.createElement('div');
        toast.className = 'web-orders-toast web-orders-toast--' + (type || 'success');
        toast.textContent = message;
        container.appendChild(toast);

        // Убираем через 2.5 секунды. Сначала добавляем класс анимации
        // исчезновения, потом (через 200 мс) удаляем элемент из DOM.
        setTimeout(function () {
            toast.classList.add('web-orders-toast--hide');
            setTimeout(function () {
                toast.remove();
            }, 200);
        }, 2500);
    }

    /* ------------------------------------------------------------
       Обновление содержимого страницы без полной перезагрузки.

       КАК РАБОТАЕТ:
         1. запрашиваем ту же страницу обычным GET;
         2. парсим HTML в отдельный документ;
         3. берём из него свежий <section id="web-orders-page">
            и подменяем им текущий.

       ПОЧЕМУ ТАК, А НЕ РУЧНОЕ ПЕРЕМЕЩЕНИЕ КАРТОЧКИ:
       при ручном перемещении пришлось бы вручную же пересчитывать
       счётчики групп, чипы, скрывать опустевшие группы и создавать
       отсутствующие. Это десятки строк хрупкого кода, который
       разъедется с шаблоном при первой правке вёрстки. Здесь же
       источник истины один — Django-шаблон: что он отрисовал, то и
       показано. Плата — один лишний GET на редкое действие.
       ------------------------------------------------------------ */
    var refreshInFlight = 0;
    var pendingFocusOrderId = null;
    // Текст в поле поиска. Нужен, чтобы не потерять его при перерисовке
    // секции после WebSocket-события или действия с заявкой.
    var webOrdersSearchQuery = '';

    // Сколько выполненных и отклонённых заявок уже загружено. Первая
    // порция каждой группы — 5, «Далее» добавляет по 10. Сервер получает
    // эти значения через ?completed_limit=… / ?rejected_limit=… .
    var completedDisplayLimit = 5;
    var rejectedDisplayLimit = 5;

    function focusOrderCard(orderId, shouldScroll) {
        if (!orderId) {
            return false;
        }

        var card = document.querySelector(
            '.web-orders-card[data-order-id="' + orderId + '"]'
        );
        if (!card) {
            return false;
        }

        card.open = true;
        card.classList.add('web-orders-card--focused');
        window.setTimeout(function () {
            card.classList.remove('web-orders-card--focused');
        }, 2500);

        if (shouldScroll) {
            card.scrollIntoView({ behavior: 'smooth', block: 'center' });
        }

        return true;
    }

    function requestFocusOrder(orderId) {
        if (!orderId) {
            return;
        }

        pendingFocusOrderId = orderId;

        // Если страница прямо сейчас перерисовывается, дождёмся свежего
        // DOM: иначе раскроем старую карточку, которую тут же заменят.
        if (refreshInFlight === 0) {
            if (focusOrderCard(orderId, true)) {
                pendingFocusOrderId = null;
            } else {
                pendingFocusOrderId = null;
                showToast('Заявка не найдена в списке', 'error');
            }
        }
    }

    /* ------------------------------------------------------------
       ПОИСК ПО ЗАЯВКАМ.

       Фильтруем карточки на клиенте — так же, как общий поиск на
       /orders/. Ищем по всему тексту карточки: номер, клиент, состав,
       комментарии и т.д. Группы, в которых не осталось совпадений,
       скрываем; если не найдено ничего — показываем сообщение.
       ------------------------------------------------------------ */
    function applyWebOrdersSearch() {
        var input = document.getElementById('web-orders-search-input');
        var query = input ? (input.value || '') : webOrdersSearchQuery;
        query = query.trim().toLowerCase();

        var cards = document.querySelectorAll('.web-orders-card');
        var visibleCount = 0;

        cards.forEach(function (card) {
            var matches = !query
                || card.textContent.toLowerCase().indexOf(query) !== -1;
            card.style.display = matches ? '' : 'none';
            if (matches) {
                visibleCount++;
            }
        });

        document.querySelectorAll('.web-orders-group').forEach(function (group) {
            var groupCards = group.querySelectorAll('.web-orders-card');
            if (!groupCards.length) {
                return;
            }
            var hasVisible = false;
            groupCards.forEach(function (card) {
                if (card.style.display !== 'none') {
                    hasVisible = true;
                }
            });
            group.style.display = (query && !hasVisible) ? 'none' : '';
        });

        var noResults = document.getElementById('web-orders-no-results');
        if (noResults) {
            noResults.style.display = (query && visibleCount === 0) ? 'block' : 'none';
        }
    }

    function refreshSection(openCardIds) {
        refreshInFlight += 1;

        // Если менеджер уже догрузил выполненные или отклонённые, сохраняем
        // эти лимиты при перерисовке после WebSocket-событий и действий
        // с файлами.
        var refreshUrl = window.location.pathname;
        var limits = [];
        if (completedDisplayLimit > 5) {
            limits.push('completed_limit=' + encodeURIComponent(completedDisplayLimit));
        }
        if (rejectedDisplayLimit > 5) {
            limits.push('rejected_limit=' + encodeURIComponent(rejectedDisplayLimit));
        }
        if (limits.length) {
            refreshUrl += '?' + limits.join('&');
        }

        return fetch(refreshUrl, {
            method: 'GET',
            // Заголовок нужен, чтобы сервер (и прокси) точно не отдали
            // закэшированную копию страницы.
            headers: { 'X-Requested-With': 'XMLHttpRequest' },
            cache: 'no-store'
        })
            .then(function (response) { return response.text(); })
            .then(function (html) {
                var parser = new DOMParser();
                var freshDoc = parser.parseFromString(html, 'text/html');

                var freshSection = freshDoc.querySelector('#web-orders-page');
                var currentSection = document.querySelector('#web-orders-page');
                var searchWasFocused = document.activeElement
                    && document.activeElement.id === 'web-orders-search-input';

                // Если разметка почему-то не совпала (например, сервер
                // вернул страницу ошибки) — молча выходим: карточка
                // останется на месте, пользователь ничего не потеряет.
                if (!freshSection || !currentSection) {
                    refreshInFlight -= 1;
                    return;
                }

                currentSection.replaceWith(freshSection);

                // Возвращаем раскрытыми те карточки, которые были
                // раскрыты до обновления: иначе у менеджера «схлопнется»
                // всё, что он открыл, и это будет раздражать.
                (openCardIds || []).forEach(function (id) {
                    var card = freshSection.querySelector(
                        '.web-orders-card[data-order-id="' + id + '"]'
                    );
                    if (card) {
                        card.open = true;
                    }
                });

                // Поиск — часть секции, поэтому после подмены возвращаем
                // введённый текст и снова применяем фильтр.
                var freshSearchInput = freshSection.querySelector('#web-orders-search-input');
                if (freshSearchInput) {
                    freshSearchInput.value = webOrdersSearchQuery;
                }
                applyWebOrdersSearch();
                if (searchWasFocused && freshSearchInput) {
                    freshSearchInput.focus();
                }

                // После перерисовки количество «Новых» могло измениться —
                // пересчитываем и обновляем иконку вкладки.
                updateFavicon();

                refreshInFlight -= 1;

                // Если менеджер нажал «Посмотреть» во время перерисовки,
                // раскрываем карточку уже в свежем DOM.
                if (refreshInFlight === 0 && pendingFocusOrderId) {
                    var focusOrderId = pendingFocusOrderId;
                    pendingFocusOrderId = null;
                    if (!focusOrderCard(focusOrderId, true)) {
                        showToast('Заявка не найдена в списке', 'error');
                    }
                }
            })
            .catch(function (error) {
                refreshInFlight -= 1;
                throw error;
            });
    }

    // Другим скриптам того же шаблона (upload.js) нужно обновить список
    // после смены статуса файла, загрузки или отправки правки.
    window.webOrdersRefreshSection = refreshSection;

    /* ------------------------------------------------------------
       ПОДТВЕРЖДЕНИЕ ЧЕРЕЗ МОДАЛКУ.

       window.confirm нельзя стилизовать, он выбивается из оформления ИС.
       Поэтому показываем свою модалку и ждём ответа кнопки:
       data-confirm="yes" — подтвердили, "no" — отказались.

       Возвращает Promise<boolean>: обработчик действия ждёт ответа,
       прежде чем отправлять запрос.
       ------------------------------------------------------------ */
    function askConfirm(modalId) {
        return new Promise(function (resolve) {
            var overlay = document.getElementById(modalId);

            // Модалки нет (старый шаблон из кэша) — не ломаем удаление,
            // спрашиваем по-старому.
            if (!overlay) {
                resolve(window.confirm('Удалить заявку?'));
                return;
            }

            overlay.style.display = 'flex';

            function finish(answer) {
                overlay.style.display = 'none';
                overlay.removeEventListener('click', onClick);
                document.removeEventListener('keydown', onKey);
                resolve(answer);
            }

            function onClick(event) {
                // Клик по фону — отмена, как в модалке удаления файла.
                if (event.target === overlay) {
                    finish(false);
                    return;
                }

                var btn = event.target.closest('[data-confirm]');
                if (!btn) {
                    return;
                }

                finish(btn.getAttribute('data-confirm') === 'yes');
            }

            function onKey(event) {
                if (event.key === 'Escape') {
                    finish(false);
                }
            }

            overlay.addEventListener('click', onClick);
            document.addEventListener('keydown', onKey);
        });
    }


    /* ------------------------------------------------------------
       Выполнение действия над заявкой.

       button — нажатая кнопка;
       action — элемент словаря ACTIONS (reject или restore).

       Порядок:
         1. при необходимости спрашиваем подтверждение;
         2. блокируем кнопку на время запроса — защита от двойного клика;
         3. отправляем POST;
         4. при успехе — тост, перерисовка, разблокировка;
         5. при ошибке — красный тост с текстом от сервера.
       ------------------------------------------------------------ */
    async function runAction(button, action) {
        var card = button.closest('.web-orders-card');
        if (!card) {
            return;
        }

        var orderId = card.getAttribute('data-order-id');

        // Подтверждение: своя модалка, если она указана в действии.
        // Асинхронно — ждём ответа, и только потом идём в API.
        if (action.confirmModalId) {
            var confirmed = await askConfirm(action.confirmModalId);
            if (!confirmed) {
                return;
            }
        } else if (action.confirmText && !window.confirm(action.confirmText)) {
            return;
        }

        // Запоминаем, какие карточки раскрыты, чтобы вернуть их состояние
        // после перерисовки.
        var openCardIds = Array.prototype.map.call(
            document.querySelectorAll('.web-orders-card[open]'),
            function (el) { return el.getAttribute('data-order-id'); }
        );

        button.disabled = true;

        fetch(action.url + orderId + '/', {
            method: 'POST',
            headers: {
                'X-CSRFToken': getCsrfToken(),
                'Content-Type': 'application/json',
                // Своя вкладка: сервер положит этот id в событие, и клиент
                // не будет показывать тост о собственном действии.
                'X-Tab-Id': (window.getTabId ? window.getTabId() : '')
            },
            // Пустое тело: комментарий менеджера пока не спрашиваем.
            // Оба представления спокойно относятся к пустому телу.
            body: '{}'
        })
            .then(function (response) {
                // Сервер отвечает JSON и при ошибках — читаем его всегда,
                // чтобы показать текст именно от сервера, а не «HTTP 409».
                return response.json().then(function (data) {
                    return { ok: response.ok, data: data };
                });
            })
            .then(function (result) {
                if (!result.ok || !result.data.success) {
                    button.disabled = false;
                    showToast(result.data.error || 'Не удалось выполнить действие', 'error');
                    return;
                }

                // Текст тоста может быть строкой или функцией от ответа
                // сервера: для конвертации нужно показать номер заказа,
                // который заранее неизвестен.
                var toastText = (typeof action.successText === 'function')
                    ? action.successText(result.data)
                    : action.successText;

                showToast(toastText, 'success');

                // Перерисовку не ждём в цепочке: тост уже показан,
                // а кнопка исчезнет вместе со старым DOM.
                refreshSection(openCardIds).catch(function () {
                    // Если перерисовать не удалось — не страшно:
                    // достаточно перезагрузить страницу вручную.
                    showToast('Обновите страницу, чтобы увидеть изменения', 'error');
                });
            })
            .catch(function () {
                button.disabled = false;
                showToast('Ошибка сети. Проверьте соединение.', 'error');
            });
    }

    /* ------------------------------------------------------------
       Делегирование клика.

       ПОЧЕМУ НЕ addEventListener НА САМУ КНОПКУ: после refreshSection()
       все кнопки — новые элементы, и обработчики на них пришлось бы
       навешивать заново. Обработчик на document переживает любую
       перерисовку.

       Один обработчик обслуживает оба действия: определяем, какому
       элементу ACTIONS соответствует нажатая кнопка.
       ------------------------------------------------------------ */
    document.addEventListener('click', function (event) {
        var button = event.target.closest('.web-orders-btn');
        if (!button || button.disabled) {
            return;
        }

        // Ищем действие, у которого класс кнопки совпадает с нажатой.
        var actionKey = Object.keys(ACTIONS).filter(function (key) {
            return button.classList.contains(ACTIONS[key].cssClass);
        })[0];

        if (!actionKey) {
            return;
        }

        // preventDefault — на случай, если кнопка когда-нибудь окажется
        // внутри формы и попытается её отправить.
        event.preventDefault();
        runAction(button, ACTIONS[actionKey]).catch(function (err) {
            // runAction стал асинхронным (ждёт подтверждения в модалке).
            // Без этого catch любая ошибка внутри осталась бы незамеченной.
            console.error(err);
            showToast('Не удалось выполнить действие', 'error');
        });
    });

    /* ------------------------------------------------------------
       «ДАЛЕЕ» В ГРУППАХ «ВЫПОЛНЕННЫЕ» И «ОТКЛОНЕНА».
       Сервер отдаёт 5 последних в каждой группе, а по клику на «Далее»
       добавляет ещё 10. Страница перерисовывается тем же refreshSection,
       поэтому открытые карточки не схлопываются.
       ------------------------------------------------------------ */
    document.addEventListener('click', function (event) {
        var button = event.target.closest('.list-orders-load-more-btn');
        if (!button || button.disabled) {
            return;
        }

        var group = button.closest('.web-orders-group');
        if (!group) {
            return;
        }
        var groupId = group.id;
        var isCompleted = groupId === 'web-orders-group-completed';
        var isRejected = groupId === 'web-orders-group-rejected';
        if (!isCompleted && !isRejected) {
            return;
        }

        event.preventDefault();
        event.stopPropagation();

        var oldText = button.textContent;
        button.disabled = true;
        button.textContent = 'Загрузка...';

        if (isCompleted) {
            completedDisplayLimit += 10;
        } else {
            rejectedDisplayLimit += 10;
        }

        var openCardIds = Array.prototype.map.call(
            document.querySelectorAll('.web-orders-card[open]'),
            function (el) { return el.getAttribute('data-order-id'); }
        );

        refreshSection(openCardIds).catch(function (err) {
            console.error(err);
            if (isCompleted) {
                completedDisplayLimit -= 10;
            } else {
                rejectedDisplayLimit -= 10;
            }
            button.disabled = false;
            button.textContent = oldText;
            showToast('Ошибка загрузки заявок', 'error');
        });
    });

    /* Кнопка «Подтверждено» серая и неактивная; как только менеджер
       меняет цену в поле — снова становится активной «Подтвердить». */
    function updateDeliveryButtonState(row) {
        if (!row) {
            return;
        }

        var input = row.querySelector('.web-orders-delivery-cost');
        var button = row.querySelector('.web-orders-btn--confirm-delivery');
        var status = row.parentNode
            ? row.parentNode.querySelector('.web-orders-delivery-status')
            : null;

        if (!input || !button) {
            return;
        }

        var confirmedValue = button.getAttribute('data-confirmed-value') || '';
        var current = String(input.value || '').replace(',', '.');

        var same = false;

        if (confirmedValue !== '' && current !== '') {
            same = parseFloat(current) === parseFloat(confirmedValue);
        }

        button.disabled = same;
        button.textContent = same ? 'Подтверждено' : 'Подтвердить';

        if (status) {
            status.hidden = !same;
        }
    }

    document.addEventListener('input', function (event) {
        var input = event.target.closest('.web-orders-delivery-cost');
        if (!input) {
            return;
        }

        updateDeliveryButtonState(input.closest('.web-orders-delivery'));
    });

    /* ------------------------------------------------------------
       ПОДТВЕРЖДЕНИЕ СТОИМОСТИ ДОСТАВКИ

       Менеджер либо соглашается с ценой, пришедшей с сайта, либо правит
       её и жмёт «Подтвердить». После этого на сайт уходит цена и флаг
       «Доставка согласована» — в ЛК клиента пропадает пометка
       «(предварительно, если доставка в пределах МКАД)».
       ------------------------------------------------------------ */
    document.addEventListener('click', function (event) {
        var button = event.target.closest('.web-orders-btn--confirm-delivery');
        if (!button || button.disabled) {
            return;
        }

        event.preventDefault();
        event.stopPropagation();

        var card = button.closest('.web-orders-card');
        if (!card) {
            return;
        }

        var row = button.closest('.web-orders-delivery');
        var input = row ? row.querySelector('.web-orders-delivery-cost') : null;
        var endpoint = button.getAttribute('data-url');
        var cost = input ? input.value : '';

        if (!endpoint) {
            return;
        }

        button.disabled = true;
        var oldText = button.textContent;
        button.textContent = 'Сохраняем…';

        fetch(endpoint, {
            method: 'POST',
            headers: {
                'X-CSRFToken': getCsrfToken(),
                'Content-Type': 'application/json',
                'X-Tab-Id': (window.getTabId ? window.getTabId() : '')
            },
            body: JSON.stringify({ delivery_cost: cost })
        })
            .then(function (response) {
                return response.json()
                    .catch(function () { return {}; })
                    .then(function (data) {
                        return { ok: response.ok, status: response.status, data: data };
                    });
            })
            .then(function (result) {
                button.disabled = false;
                button.textContent = oldText;

                if (!result.ok || !result.data.success) {
                    showToast(
                        (result.data && result.data.error) || 'Не удалось подтвердить доставку',
                        'error'
                    );
                    return;
                }

                if (input) {
                    input.value = result.data.delivery_cost;
                }

                // Запоминаем подтверждённое значение: пока цена не изменится,
                // кнопка остаётся серой.
                button.setAttribute('data-confirmed-value', result.data.delivery_cost);
                updateDeliveryButtonState(row);

                showToast(
                    'Доставка подтверждена: ' + result.data.delivery_cost + ' ₽',
                    'success'
                );

                // Своя вкладка событие игнорирует (X-Tab-Id), поэтому список
                // перерисовываем сами — как после любого действия.
                var openCardIds = Array.prototype.map.call(
                    document.querySelectorAll('.web-orders-card[open]'),
                    function (el) { return el.getAttribute('data-order-id'); }
                );

                refreshSection(openCardIds).catch(function (err) {
                    console.error(err);
                });
            })
            .catch(function (err) {
                button.disabled = false;
                button.textContent = oldText;
                console.error(err);
                showToast('Ошибка сети при подтверждении доставки', 'error');
            });
    });

    /* ============================================================
       WEBSOCKET + ИКОНКА ВКЛАДКИ
       ============================================================

       ЗАЧЕМ: менеджер держит /web-orders/ открытой. Новая заявка с сайта
       должна появиться сама, без F5, а иконка вкладки — показать, есть ли
       работа.

       ЦВЕТА (приоритет сверху вниз):
         оранжевый — есть оранжевые (клиентские) уведомления на странице.
                     Глобус пульсирует, пока менеджер не закроет их все.
         синий   — есть непросмотренные заявки (статус «Новая»).
                   Показывается НЕЗАВИСИМО от связи: работа важнее техники.
         зелёный — непросмотренных нет, соединение есть;
         красный — непросмотренных нет, соединения нет;
         серый   — идёт подключение (и непросмотренных нет).

       ПРО ОГРАНИЧЕНИЕ: количество «Новых» известно на момент загрузки
       страницы и обновляется по WebSocket-событиям. Если связь уже
       оборвана, новые заявки прийти не могут — иконка покажет то, что
       было известно к моменту обрыва.
       ============================================================ */

    // Адрес сокета на сервере (см. web_orders/routing.py).
    var WS_PATH = '/ws/web-orders/';

    // Пауза перед переподключением после обрыва.
    var WS_RECONNECT_DELAY_MS = 3000;

    // Текущее состояние соединения: 'connecting' | 'connected' | 'disconnected'.
    // Храним отдельно от цвета, потому что цвет зависит ещё и от количества
    // непросмотренных заявок.
    var wsState = 'connecting';

    /* ------------------------------------------------------------
       Иконка вкладки — глобус.

       Цвет в data URI кодируется как %23RRGGBB: решётка # внутри
       data:-ссылки должна быть экранирована, иначе браузер обрежет
       остаток строки. Подставляем нужный цвет вместо COLOR.
       ------------------------------------------------------------ */
    var GLOBE_SVG =
        "data:image/svg+xml,<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' " +
        // stroke-width=2 — линии тоньше, чем 2.5 у иконок из base.html:
        // на размере 16×16 толстые линии выглядят жирно.
        "fill='none' stroke='COLOR' stroke-width='2' stroke-linecap='round' " +
        "stroke-linejoin='round'><circle cx='12' cy='12' r='10'></circle>" +
        "<line x1='2' y1='12' x2='22' y2='12'></line>" +
        "<path d='M12 2a15.3 15.3 0 0 1 4 10 15.3 15.3 0 0 1-4 10 " +
        "15.3 15.3 0 0 1-4-10 15.3 15.3 0 0 1 4-10z'></path></svg>";

    var FAVICON_COLORS = {
        client: '%23e08a2b',        // оранжевый — есть клиентские уведомления
        clientPulse: '%23f6c37a',   // светло-оранжевый — фаза пульсации
        new: '%232a6fc9',           // синий  — есть непросмотренные заявки
        connected: '%230B8661',     // зелёный
        connecting: '%23999999',    // серый
        disconnected: '%23c0392b'   // красный
    };

    var faviconPulseTimer = null;

    function hasClientToasts() {
        var container = document.getElementById('web-orders-bottom-toasts');
        return !!(container && container.querySelector('.web-orders-bottom-toast--client'));
    }

    function setFaviconColor(colorKey) {
        var link = document.getElementById('dynamic-favicon');
        if (!link) {
            return;
        }

        link.setAttribute(
            'href',
            GLOBE_SVG.replace(
                'COLOR',
                FAVICON_COLORS[colorKey] || FAVICON_COLORS.connecting
            )
        );
    }

    function startFaviconPulse() {
        if (faviconPulseTimer) {
            return;
        }

        var lightPhase = false;
        setFaviconColor('client');

        faviconPulseTimer = window.setInterval(function () {
            lightPhase = !lightPhase;
            setFaviconColor(lightPhase ? 'clientPulse' : 'client');
        }, 700);
    }

    function stopFaviconPulse() {
        if (!faviconPulseTimer) {
            return;
        }

        window.clearInterval(faviconPulseTimer);
        faviconPulseTimer = null;
    }

    /**
     * Считает количество заявок в статусе «Новая» по текущей разметке.
     *
     * ПОЧЕМУ ИЗ DOM, А НЕ ОТДЕЛЬНЫМ ЗАПРОСОМ: список уже отрисован сервером,
     * и цифра в заголовке группы — это и есть актуальное число. Отдельный
     * fetch дал бы лишний запрос на каждое обновление.
     *
     * Если группы «Новая» нет (например, все заявки обработаны) —
     * возвращаем 0.
     */
    function getNewOrdersCount() {
        var group = document.getElementById('web-orders-group-new');
        if (!group) {
            return 0;
        }

        var counter = group.querySelector('.web-orders-group-count');
        if (!counter) {
            return 0;
        }

        // В разметке может быть «5» или « 5 » — parseInt справится,
        // а нечисло даст NaN, который мы превращаем в 0.
        var value = parseInt(counter.textContent, 10);
        return isNaN(value) ? 0 : value;
    }

    /**
     * Ставит иконке нужный цвет по приоритету:
     * клиентские уведомления → работа → связь.
     * Вызывается при смене состояния сокета, после перерисовки списка
     * и при добавлении/закрытии нижних уведомлений.
     */
    function updateFavicon() {
        var link = document.getElementById('dynamic-favicon');
        if (!link) {
            // Страница открыта вне base.html — просто ничего не делаем.
            stopFaviconPulse();
            return;
        }

        if (hasClientToasts()) {
            // Оранжевые уведомления с сайта ещё не закрыты — глобус
            // оранжевый и пульсирует, показывая, что есть новое.
            startFaviconPulse();
            return;
        }

        stopFaviconPulse();

        var state;

        if (getNewOrdersCount() > 0) {
            // Есть непросмотренные заявки — синий, независимо от связи.
            state = 'new';
        } else {
            state = wsState;
        }

        setFaviconColor(state);
    }

    /* ------------------------------------------------------------
       НИЖНЕЕ «ВИСЯЩЕЕ» УВЕДОМЛЕНИЕ О ЧУЖОМ ДЕЙСТВИИ.

       В отличие от showToast (верхний угол, исчезает сам), оно:
         • живёт до закрытия крестиком, кнопкой «Посмотреть» или перезагрузки;
         • содержит имя инициатора и кнопки «Обновить данные» / «Посмотреть».

       Текст собираем здесь, а не на сервере: сервер отдаёт факты
       (событие, номер, имя, файл), а формулировки — дело интерфейса.
       ------------------------------------------------------------ */
    function showPersistentToast(payload) {
        var container = document.getElementById('web-orders-bottom-toasts');
        if (!container) {
            // Шаблон не обновлён — не ломаем страницу, показываем обычный тост.
            showToast('Есть изменения в заявках', 'success');
            return;
        }

        // Кто выполнил: имя менеджера из профиля Django, а если действие
        // пришло с сайта — «Клиент».
        var isClient = payload.client_action === true;

        // Запасной вариант для страницы, которая уже открыта в старой
        // вкладке: сервер мог ещё не успеть добавить поле client_action.
        if (!isClient) {
            isClient = payload.actor_username === 'Клиент'
                || payload.event === 'created'
                || (payload.event === 'file_added' && !payload.actor_username);
        }

        var actor = payload.actor_username || '';
        if (!actor) {
            actor = isClient ? 'Клиент' : 'Сайт';
        }

        var number = payload.number || '';
        var orderId = payload.web_order_id || '';
        var action = '';
        var kind = 'updated';

        if (payload.event === 'created') {
            action = 'создал(а) заявку';
            kind = 'created';
        } else if (payload.event === 'converted') {
            action = 'конвертировал(а) заявку';
        } else if (payload.event === 'deleted') {
            action = 'удалил(а) заявку';
            kind = 'deleted';
        } else if (payload.event === 'cancelled') {
            // Клиент отменил заказ в личном кабинете сайта.
            action = 'отменил(а) заявку';
            kind = 'deleted';
        } else if (payload.event === 'delivery_updated') {
            // Клиент поменял доставку в личном кабинете сайта.
            action = 'изменил(а) доставку заявки';
        } else if (payload.event === 'file_added') {
            action = 'приложил макет';
            kind = 'file';
        } else if (payload.event === 'file_commented') {
            action = 'прокомментировал(а) файл';
            kind = 'file';
        } else if (payload.event === 'file_comment_deleted') {
            action = 'удалил(а) комментарий к файлу';
            kind = 'file';
        } else if (payload.event === 'file_approved') {
            action = 'утвердил(а) файл';
            kind = 'file';
        } else if (payload.event === 'file_replaced') {
            action = 'прислал(а) правку';
            kind = 'file';
        } else if (payload.event === 'file_deleted') {
            action = 'удалил(а) файл';
            kind = 'file';
        } else if (payload.event === 'file_status_changed') {
            action = 'изменил(а) статус файла';
            kind = 'file';
        } else {
            action = 'изменил(а) заявку';
        }

        // Одинаковые уведомления не дублируем (бывает при переподключении сокета).
        // event_id отличает новое действие от повторной доставки того же события.
        var key = payload.event_id
            || [payload.event, orderId || number, payload.file_name || ''].join('|');
        var duplicate = Array.prototype.some.call(
            container.querySelectorAll('.web-orders-bottom-toast'),
            function (toastEl) {
                return toastEl.getAttribute('data-toast-key') === key;
            }
        );
        if (duplicate) {
            return;
        }

        // Клиент снова что-то изменил в этом же заказе: все прежние
        // уведомления по нему (и клиентские, и менеджерские) закрываем.
        // Новое вставим первым — оно окажется выше всех остальных.
        if (isClient && orderId) {
            Array.prototype.slice.call(
                container.querySelectorAll(
                    '.web-orders-bottom-toast[data-order-id="' + orderId + '"]'
                )
            ).forEach(function (oldToast) {
                if (oldToast.parentNode) {
                    oldToast.parentNode.removeChild(oldToast);
                }
            });
        }

        var toast = document.createElement('div');
        toast.className = 'web-orders-bottom-toast web-orders-bottom-toast--' + kind
            + (isClient ? ' web-orders-bottom-toast--client' : '');
        toast.setAttribute('data-toast-key', key);
        if (orderId) {
            toast.setAttribute('data-order-id', orderId);
        }

        var actorSpan = document.createElement('span');
        actorSpan.className = 'web-orders-bottom-toast-actor';
        actorSpan.textContent = actor;
        toast.appendChild(actorSpan);

        toast.appendChild(document.createTextNode(' ' + action));

        if (payload.event === 'file_added' && payload.file_name) {
            var fileSpan = document.createElement('span');
            fileSpan.className = 'web-orders-bottom-toast-file';
            fileSpan.textContent = ' «' + payload.file_name + '»';
            toast.appendChild(fileSpan);
        }

        if (number) {
            toast.appendChild(document.createTextNode(' '));
            var numberSpan = document.createElement('span');
            numberSpan.className = 'web-orders-bottom-toast-number';
            numberSpan.textContent = number;
            toast.appendChild(numberSpan);
        }

        // Крестик.
        var closeBtn = document.createElement('button');
        closeBtn.type = 'button';
        closeBtn.className = 'web-orders-bottom-toast-close';
        closeBtn.title = 'Закрыть';
        closeBtn.textContent = '×';
        closeBtn.addEventListener('click', function (event) {
            event.stopPropagation();
            removeBottomToast(toast);
        });
        toast.appendChild(closeBtn);

        // Кнопки действий: «Обновить данные» и «Посмотреть».
        var actions = document.createElement('div');
        actions.className = 'web-orders-bottom-toast-actions';

        var refreshBtn = document.createElement('button');
        refreshBtn.type = 'button';
        refreshBtn.className = 'web-orders-bottom-toast-refresh';
        refreshBtn.textContent = 'Обновить данные';
        refreshBtn.addEventListener('click', function (event) {
            event.stopPropagation();
            refreshBtn.disabled = true;

            var openCardIds = Array.prototype.map.call(
                document.querySelectorAll('.web-orders-card[open]'),
                function (el) { return el.getAttribute('data-order-id'); }
            );

            refreshSection(openCardIds)
                .then(function () {
                    // Закрываем ВСЕ плашки: список перерисован по свежим данным,
                    // остальные уведомления описывают то же самое.
                    container.innerHTML = '';
                    updateFavicon();
                })
                .catch(function (err) {
                    console.error(err);
                    refreshBtn.disabled = false;
                    showToast('Не удалось обновить список', 'error');
                });
        });
        actions.appendChild(refreshBtn);

        var viewBtn = document.createElement('button');
        viewBtn.type = 'button';
        viewBtn.className = 'web-orders-bottom-toast-view';
        viewBtn.textContent = 'Посмотреть';
        viewBtn.title = 'Открыть карточку заявки';
        viewBtn.addEventListener('click', function (event) {
            event.stopPropagation();
            requestFocusOrder(orderId);
            // Перешли к заказу — уведомление уже не нужно.
            removeBottomToast(toast);
        });
        actions.appendChild(viewBtn);

        toast.appendChild(actions);

        // Клик по плашке поднимает её над стопкой (как в /orders/).
        toast.addEventListener('click', function () {
            if (toast.classList.contains('web-orders-bottom-toast--raised')) {
                toast.classList.remove('web-orders-bottom-toast--raised');
                layoutBottomToasts();
            } else {
                container.querySelectorAll('.web-orders-bottom-toast--raised')
                    .forEach(function (t) {
                        t.classList.remove('web-orders-bottom-toast--raised');
                    });

                toast.classList.add('web-orders-bottom-toast--raised');
                layoutBottomToasts();
            }
        });

        // Новая плашка — в начало контейнера, чтобы оказаться на виду.
        container.insertBefore(toast, container.firstChild);
        layoutBottomToasts();
        updateFavicon();
    }

    function removeBottomToast(toast) {
        if (toast && toast.parentNode) {
            toast.parentNode.removeChild(toast);
        }
        layoutBottomToasts();
        updateFavicon();
    }

    /* ------------------------------------------------------------
       Раскладка стопки: плашки накладываются друг на друга,
       каждая следующая сдвинута вниз на половину высоты предыдущей.
       Кнопка «Обновить данные» видна только у самой свежей (первой в DOM),
       а «Посмотреть» — у каждой.
       ------------------------------------------------------------ */
    function layoutBottomToasts() {
        var container = document.getElementById('web-orders-bottom-toasts');
        if (!container) {
            return;
        }

        var toasts = Array.prototype.slice.call(
            container.querySelectorAll('.web-orders-bottom-toast')
        );

        toasts.forEach(function (toast, index) {
            var btn = toast.querySelector('.web-orders-bottom-toast-refresh');
            if (!btn) {
                return;
            }
            btn.hidden = (index !== 0);
        });

        var offset = 0;
        var z = 1000;

        for (var i = toasts.length - 1; i >= 0; i--) {
            var toast = toasts[i];
            var height = toast.offsetHeight || 50;

            var isRaised = toast.classList.contains('web-orders-bottom-toast--raised');

            var top = -(offset + height);
            var toastZ = z;

            if (isRaised) {
                top -= 12;
                toastZ = 9000;
            }

            toast.style.top = top + 'px';
            toast.style.zIndex = String(toastZ);

            offset += height / 2;
            z += 1;
        }
    }


    /**
     * Реакция на событие от другого пользователя/вкладки.
     */
    function handleRemoteEvent(payload) {
        // Своё собственное действие: back-end положил наш X-Tab-Id в событие.
        // Данные в этой вкладке уже обновлены локально — повторно
        // перерисовывать и показывать тост не нужно.
        var myTabId = (typeof window.getTabId === 'function') ? window.getTabId() : '';
        if (payload.actor_tab_id && payload.actor_tab_id === myTabId) {
            return;
        }

        // Чужое действие: показываем «висящее» уведомление внизу слева.
        // Оно не исчезнет само — менеджер закроет его сам или обновит страницу.
        showPersistentToast(payload);

        // Раскрытые карточки запоминаем, чтобы не схлопнуть их после
        // перерисовки — менеджер мог читать состав заявки.
        var openCardIds = Array.prototype.map.call(
            document.querySelectorAll('.web-orders-card[open]'),
            function (el) { return el.getAttribute('data-order-id'); }
        );

        // refreshSection сам вызовет updateFavicon() после перерисовки,
        // поэтому отдельно пересчитывать «Новые» здесь не нужно.
        refreshSection(openCardIds).catch(function () {
            showToast('Не удалось обновить список — нажмите F5', 'error');
        });
    }

    /**
     * Подключение и переподключение к сокету.
     */
    function connectWebSocket() {
        // wss:// на HTTPS, ws:// на локальной разработке.
        var scheme = (window.location.protocol === 'https:') ? 'wss://' : 'ws://';
        var socket;

        try {
            socket = new WebSocket(scheme + window.location.host + WS_PATH);
        } catch (e) {
            // Некорректный URL — не роняем страницу, попробуем позже.
            wsState = 'disconnected';
            updateFavicon();
            setTimeout(connectWebSocket, WS_RECONNECT_DELAY_MS);
            return;
        }

        wsState = 'connecting';
        updateFavicon();

        socket.onopen = function () {
            wsState = 'connected';
            updateFavicon();
        };

        socket.onmessage = function (event) {
            var payload;
            try {
                payload = JSON.parse(event.data);
            } catch (e) {
                return;   // не наш формат — игнорируем
            }

            if (payload.type !== 'web_order_event') {
                return;
            }

            handleRemoteEvent(payload);
        };

        socket.onclose = function () {
            // Сюда попадаем и при обрыве, и при закрытии страницы.
            // Переподключаемся: вкладка должна жить.
            wsState = 'disconnected';
            updateFavicon();
            setTimeout(connectWebSocket, WS_RECONNECT_DELAY_MS);
        };

        socket.onerror = function () {
            // onerror всегда сопровождается onclose, поэтому переподключение
            // запустится там. Здесь только гасим событие.
            socket.close();
        };
    }

    // Первичная отрисовка иконки: если на странице уже есть «Новые»,
    // синий должен появиться сразу, не дожидаясь сокета.
    updateFavicon();

    // Запускаем соединение: скрипт подключён в конце body, DOM уже готов.
    connectWebSocket();

    // Отдаём функцию уведомлений наружу: её использует upload.js.
    // Стили и поведение те же, что у уведомлений от WebSocket.
    window.webOrdersToast = showToast;

    // Поиск: событие делегировано на document, поэтому переживает
    // перерисовку секции вместе с карточками.
    document.addEventListener('input', function (event) {
        if (!event.target || event.target.id !== 'web-orders-search-input') {
            return;
        }
        webOrdersSearchQuery = event.target.value || '';
        applyWebOrdersSearch();
    });

    // ===== ССЫЛКА НА ОПЛАТУ: кнопка «Отправить» =====
    // Работает так же, как подтверждение доставки: после отправки кнопка
    // гаснет и снова становится активной, когда ссылку изменили.
    document.addEventListener('click', function (event) {
        var button = event.target.closest('.web-orders-btn--confirm-pay');
        if (!button) return;

        var block = button.closest('.web-orders-billing');
        if (!block) return;

        var input = block.querySelector('.web-orders-billing-paylink');
        var status = block.querySelector('.web-orders-paylink-status');
        if (!input) return;

        var link = input.value.trim();

        if (!link) {
            window.webOrdersToast('Сначала вставьте ссылку на оплату', 'error');
            return;
        }

        button.disabled = true;

        var formData = new FormData();
        formData.append('pay_link', link);

        fetch(button.getAttribute('data-url'), {
            method: 'POST',
            headers: {
                'X-CSRFToken': getCsrfToken(),
            },
            body: formData,
            credentials: 'same-origin',
        })
            .then(function (response) { return response.json(); })
            .then(function (data) {
                if (!data.success) {
                    button.disabled = false;
                    window.webOrdersToast(data.error || 'Не удалось отправить ссылку', 'error');
                    return;
                }

                input.setAttribute('data-saved-value', link);
                button.textContent = 'Отправлено';
                button.disabled = true;

                if (status) status.hidden = false;

                window.webOrdersToast('Ссылка отправлена клиенту', 'success');
            })
            .catch(function () {
                button.disabled = false;
                window.webOrdersToast('Ошибка сети при отправке ссылки', 'error');
            });
    });

    // Ссылку изменили — кнопка снова активна, отметка скрыта.
    document.addEventListener('input', function (event) {
        var input = event.target.closest('.web-orders-billing-paylink');
        if (!input) return;

        var block = input.closest('.web-orders-billing');
        var button = block ? block.querySelector('.web-orders-btn--confirm-pay') : null;
        var status = block ? block.querySelector('.web-orders-paylink-status') : null;

        if (!button) return;

        var saved = input.getAttribute('data-saved-value') || '';
        var changed = input.value.trim() !== saved;

        button.disabled = !changed;
        button.textContent = changed ? 'Отправить' : 'Отправлено';

        if (status) status.hidden = !(saved && !changed);
    });


    // ========================================================================
    // ОПЛАТА И СЧЁТ ДЛЯ КЛИЕНТА
    // ========================================================================
    // Менеджер заполняет то, что клиент видит в ЛК сайта:
    // ссылку на оплату (ЮKassa) и PDF счёта.
    // Отправляем одним запросом: пустое поле ссылки — это осознанная
    // очистка, поэтому pay_link передаём всегда, а файл — только если выбран.
    document.addEventListener('click', function (event) {
        var button = event.target.closest('.web-orders-billing-save');
        if (!button) return;

        var block = button.closest('.web-orders-billing');
        if (!block) return;

        var orderId = block.getAttribute('data-order-id');
        if (!orderId) return;

        var payLinkInput = block.querySelector('.web-orders-billing-paylink');
        var invoiceInput = block.querySelector('.web-orders-billing-invoice');
        var status = block.querySelector('.web-orders-billing-status');
        var currentCell = block.querySelector('.web-orders-billing-invoice-name');

        var formData = new FormData();

        // Ссылку отправляем только если поле вообще есть на странице:
        // у юрлица его нет, и пустое значение стёрло бы сохранённую ссылку.
        if (payLinkInput) {
            formData.append('pay_link', payLinkInput.value.trim());
        }

        if (invoiceInput && invoiceInput.files && invoiceInput.files[0]) {
            formData.append('invoice_file', invoiceInput.files[0]);
        }

        button.disabled = true;
        status.className = 'web-orders-billing-status';
        status.textContent = 'Сохранение…';

        fetch('/web-orders/api/order/' + orderId + '/site-status/', {
            method: 'POST',
            headers: {
                'X-CSRFToken': getCsrfToken(),
                'X-Requested-With': 'XMLHttpRequest'
            },
            body: formData
        })
            .then(function (response) { return response.json(); })
            .then(function (data) {
                button.disabled = false;

                if (!data || !data.success) {
                    status.className = 'web-orders-billing-status is-error';
                    status.textContent = (data && data.error) ? data.error : 'Не удалось сохранить';
                    window.webOrdersToast(status.textContent, 'error');
                    return;
                }

                status.className = 'web-orders-billing-status is-ok';
                status.textContent = 'Сохранено';
                window.setTimeout(function () { status.textContent = ''; }, 2000);

                // Показываем актуальный счёт без перезагрузки страницы.
                if (currentCell && data.invoice_url) {
                    currentCell.textContent = '';

                    var link = document.createElement('a');
                    link.className = 'web-orders-billing-invoice-link';
                    link.href = data.invoice_url;
                    link.target = '_blank';
                    link.rel = 'noopener';
                    link.textContent = data.invoice_name || 'счёт';
                    currentCell.appendChild(link);
                }

                // Показываем строку «Текущий счёт» только когда счёт есть.
                if (currentCell) {
                    var invoiceRow = currentCell.closest('.web-orders-billing-row');

                    if (invoiceRow) {
                        invoiceRow.hidden = !data.invoice_url;
                    }

                    if (!data.invoice_url) {
                        currentCell.textContent = '';
                    }
                }

                if (invoiceInput) invoiceInput.value = '';

                window.webOrdersToast('Оплата и счёт сохранены', 'success');
            })
            .catch(function () {
                button.disabled = false;
                status.className = 'web-orders-billing-status is-error';
                status.textContent = 'Ошибка сети';
                window.webOrdersToast('Ошибка сети при сохранении', 'error');
            });
    });
})();

/* ============================================================================
   СРОКИ ЗАЯВКИ: подтверждение кнопкой, пересчёт, ручное изменение
   ============================================================================ */

(function () {
    'use strict';

    function csrf() {
        var meta = document.querySelector('meta[name="csrf-token"]');
        if (meta) {
            return meta.getAttribute('content') || '';
        }
        var match = document.cookie.match(/(^| )csrftoken=([^;]+)/);
        return match ? decodeURIComponent(match[2]) : '';
    }

    function applyResult(block, data) {
        var readyInput = block.querySelector('[data-terms-field="ready"]');
        if (readyInput) {
            readyInput.value = data.ready_datetime
                ? data.ready_datetime.slice(0, 16)
                : '';
            readyInput.classList.toggle(
                'web-orders-terms-input--unconfirmed',
                !data.confirmed
            );
            readyInput.classList.toggle(
                'web-orders-terms-input--confirmed',
                !!data.confirmed
            );
        }

        var readyButton = block.querySelector('[data-terms-action="confirm"]');
        if (readyButton) {
            readyButton.disabled = !!data.confirmed;
            readyButton.textContent = data.confirmed
                ? 'Подтверждено'
                : 'Подтвердить';
        }

        var delivery = block.querySelector('[data-terms-field="delivery"]');
        if (delivery) {
            delivery.value = data.delivery_date || '';
            delivery.classList.toggle(
                'web-orders-terms-input--unconfirmed',
                !data.delivery_date_confirmed
            );
            delivery.classList.toggle(
                'web-orders-terms-input--confirmed',
                !!data.delivery_date_confirmed
            );
        }

        var deliveryButton = block.querySelector(
            '[data-terms-action="confirm-delivery"]'
        );
        if (deliveryButton) {
            deliveryButton.disabled = !!data.delivery_date_confirmed;
            deliveryButton.textContent = data.delivery_date_confirmed
                ? 'Подтверждено'
                : 'Подтвердить';
        }

        var from = block.querySelector('[data-terms-field="from"]');
        if (from) {
            from.value = data.delivery_from || '';
        }

        var to = block.querySelector('[data-terms-field="to"]');
        if (to) {
            to.value = data.delivery_to || '';
        }
    }

    function send(block, payload) {
        return fetch(block.getAttribute('data-url'), {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json',
                'X-CSRFToken': csrf()
            },
            body: JSON.stringify(payload)
        })
            .then(function (response) {
                return response.json().then(function (data) {
                    return { ok: response.ok, data: data };
                });
            })
            .then(function (result) {
                if (!result.ok || !result.data.success) {
                    throw new Error(result.data.error || 'Не удалось изменить срок');
                }
                applyResult(block, result.data);
                return result.data;
            });
    }

    function manualPayload(block) {
        var readyInput = block.querySelector('[data-terms-field="ready"]');
        var delivery = block.querySelector('[data-terms-field="delivery"]');
        var from = block.querySelector('[data-terms-field="from"]');
        var to = block.querySelector('[data-terms-field="to"]');

        return {
            action: 'manual',
            ready_datetime: readyInput ? readyInput.value : '',
            delivery_date: delivery ? delivery.value : '',
            delivery_from: from ? from.value : '',
            delivery_to: to ? to.value : ''
        };
    }

    document.addEventListener('click', function (event) {
        var button = event.target.closest('[data-terms-action="recompute"]');
        if (button) {
            var recomputeBlock = button.closest('.web-orders-terms-block');
            if (!recomputeBlock) {
                return;
            }
            button.disabled = true;
            send(recomputeBlock, { action: 'recompute' })
                .catch(function (error) {
                    window.alert(error.message);
                })
                .finally(function () {
                    button.disabled = false;
                });
            return;
        }

        var confirmButton = event.target.closest('[data-terms-action="confirm"]');
        if (confirmButton) {
            var confirmBlock = confirmButton.closest('.web-orders-terms-block');
            if (!confirmBlock) {
                return;
            }
            var readyInput = confirmBlock.querySelector('[data-terms-field="ready"]');
            var oldText = confirmButton.textContent;

            confirmButton.disabled = true;
            confirmButton.textContent = 'Подтверждение...';

            send(confirmBlock, {
                action: 'confirm',
                ready_datetime: readyInput ? readyInput.value : ''
            }).catch(function (error) {
                window.alert(error.message);
                confirmButton.disabled = false;
                confirmButton.textContent = oldText;
            });
            return;
        }

        var deliveryButton = event.target.closest(
            '[data-terms-action="confirm-delivery"]'
        );
        if (deliveryButton) {
            var deliveryBlock = deliveryButton.closest('.web-orders-terms-block');
            if (!deliveryBlock) {
                return;
            }
            var deliveryInput = deliveryBlock.querySelector(
                '[data-terms-field="delivery"]'
            );
            var oldDeliveryText = deliveryButton.textContent;

            deliveryButton.disabled = true;
            deliveryButton.textContent = 'Подтверждение...';

            send(deliveryBlock, {
                action: 'confirm_delivery',
                delivery_date: deliveryInput ? deliveryInput.value : ''
            }).catch(function (error) {
                window.alert(error.message);
                deliveryButton.disabled = false;
                deliveryButton.textContent = oldDeliveryText;
            });
            return;
        }
    });

    document.addEventListener('change', function (event) {
        var input = event.target.closest('[data-terms-field]');
        if (!input) {
            return;
        }

        var block = input.closest('.web-orders-terms-block');
        if (!block) {
            return;
        }

        send(block, manualPayload(block)).catch(function (error) {
            window.alert(error.message);
        });
    });
})();