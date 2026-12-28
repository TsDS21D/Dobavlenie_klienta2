/*
orders/static/orders/js/sections/list_orders.js
JavaScript секции «Список заказов» страницы /orders/.

ПОДХОД:
  - Создание/удаление заказа → перерисовываем только tbody через
    GET /orders/api/rows/. Страница не мигает, открытые модалки не
    закрываются, фильтры поиска сохраняются.
  - Инлайн-редактирование ячеек — по двойному клику на .editable-cell.
    Поле редактируется через свой контрол (input / select / datetime-local),
    сохранение — POST /orders/api/order/<id>/update-field/.
    После успеха обновляем ячейку локально, не перерисовывая таблицу.
  - Все обработчики — на document, чтобы переживать перерисовку tbody.
*/

"use strict";

(function () {

    // ========================================================================
    // 1. СОСТОЯНИЕ И DOM.
    // ========================================================================

    // DOM-элементы (находим один раз при инициализации).
    let inputAll        = null;   // общий поиск
    let inputClient     = null;   // поиск по клиенту
    let selectStatus    = null;   // фильтр по статусу
    let selectSource    = null;   // фильтр по источнику (с сайта / вручную)
    let tableBody       = null;   // tbody таблицы заказов
    let noResultsBlock  = null;   // сообщение «Ничего не найдено»

    // Форма создания.
    let createBtn       = null;
    let createForm      = null;
    let createFormEl    = null;
    let createCancel    = null;
    let createSubmit    = null;
    let createClient    = null;
    let createComment   = null;
    let createReady     = null;

    // Модалка удаления.
    let pendingDeleteOrderId = null;
    let pendingDeleteButton  = null;
    let pendingDeleteProductId = null; // для запоминания ID изделия
    let pendingDeleteTovarId   = null; // для запоминания ID товара

    // Кэш клиентов (загружается один раз, при первом редактировании клиента).
    let clientsCache = null;

    // ===== ФЛАГИ «УЖЕ АВТОСОХРАНЯЛИ» =====
    // Ключи вида "orderId:fieldName" (например, "42:legal_entity").
    //
    // Зачем это нужно:
    //   populateSelect() при пустом data-current-id автоматически выбирает
    //   «основного» юрлица/сотрудника клиента и «тихо» сохраняет его через
    //   API /orders/api/order/<id>/update-field/. Сервер на любое изменение
    //   поля отправляет WebSocket-событие order_event('updated').
    //   Клиент на это событие вызывает refreshTable() → перерисовывает tbody →
    //   повторно вызывает initClientSelects() → повторно populateSelect().
    //   Если к моменту повторного рендера предыдущее автосохранение ещё не
    //   завершилось (запрос асинхронный), data-current-id снова пустой —
    //   populateSelect() опять шлёт автосохранение. Получается цикл:
    //   refreshTable → populateSelect → автосохранение → WS →
    //   refreshTable → populateSelect → ...
    //
    //   Этот Set разрывает цикл: для каждой пары (заказ, поле) автосохранение
    //   выполняется ровно один раз за сессию страницы. При смене клиента
    //   заказа флаги для этого заказа сбрасываются (см. loadClientSelectsForCard) —
    //   у нового клиента свои «основные» юрлицо и сотрудник, автосохранение
    //   должно отработать заново.
    let autoSavedClientFields = new Set();

    // ===== ФЛАГ «ОТЛОЖЕННОЕ ОБНОВЛЕНИЕ» =====
    // Используется, когда приходит WebSocket-событие о чужом действии,
    // а пользователь в этот момент что-то вводит в постоянное поле карточки
    // заказа (Счёт №, сумма, адрес доставки, тип плательщика и т.п.).
    //
    // Почему нельзя обновить сразу:
    //   refreshTable() перезаписывает innerHTML всего tbody. Постоянные
    //   <input>/<select> не имеют класса .editing-cell (он появляется
    //   только при dblclick-редактировании клиента/даты/комментария),
    //   поэтому стандартная защита `if (document.querySelector('.editing-cell'))`
    //   их не ловит. Если перерисовать tbody прямо во время ввода —
    //   введённый текст потеряется (пользователь вводит в старый DOM-элемент,
    //   который через мгновение уже detached).
    //
    // Как работает:
    //   1. onmessage видит, что фокус в поле карточки → ставит флаг в true,
    //      НЕ перерисовывает.
    //   2. Навешен глобальный обработчик focusout (см. DOMContentLoaded).
    //      Когда фокус уходит с поля (пользователь закончил ввод или перешёл
    //      на другое поле), обработчик проверяет: новый activeElement —
    //      уже не поле карточки? Если да — выполняет refreshTable() и
    //      refreshDeliveryToday(), сбрасывает флаг.
    //   3. Несколько событий за время ввода — нормально, флаг один, обновление
    //      выполнится один раз.
    let pendingRefreshOnBlur = false;

    // ===== ПАГИНАЦИЯ ВЫДАННЫХ ЗАКАЗОВ =====
    // Сколько выданных показывать сейчас. По умолчанию 10.
    // При клике на «Далее» — +10. Хранится в JS, при перезагрузке — сброс.
    let completedDisplayLimit = 10;

    // WebSocket для реактивности (уведомления о чужих действиях).
    let toastsWebSocket = null;

    // ===== ПЛАШКИ «ДОСТАВКА НА СЕГОДНЯ» =====
    // Контейнер в левом верхнем углу (см. orders/index.html).
    let deliveryTodayContainer = null;
    // Флаг «идёт запрос» — чтобы не запускать несколько параллельных
    // при быстрой серии WebSocket-событий.
    let deliveryTodayFetching = false;

    let restoreDone = false;

    // ========================================================================
    // 2. ИНИЦИАЛИЗАЦИЯ.
    // ========================================================================

    document.addEventListener('DOMContentLoaded', function () {
        console.log('✅ Модуль «Список заказов» загружен');

        // --- Поиск и tbody ---
        inputAll       = document.getElementById('list-orders-search-input');
        inputClient    = document.getElementById('list-orders-search-client');
        selectStatus   = document.getElementById('list-orders-search-status');
        selectSource   = document.getElementById('list-orders-search-source');
        tableBody      = document.getElementById('list-orders-table-body');
        noResultsBlock = document.getElementById('list-orders-no-results');

        if (inputAll)     inputAll.addEventListener('input',  handleSearch);
        if (inputClient)  inputClient.addEventListener('input', handleSearch);
        if (selectStatus) selectStatus.addEventListener('change', handleSearch);
        if (selectSource) selectSource.addEventListener('change', handleSearch);

        // Делегирование: dblclick — редактирование, click — удаление/переход.
        document.addEventListener('dblclick', handleEditableCellDblClick);
        document.addEventListener('click',    handleDeleteClick);
        document.addEventListener('click',    handleProductDeleteClick);
        document.addEventListener('click',    handleToggleAddProductSection);
        document.addEventListener('click',    handleAddFromProschetClick);
        document.addEventListener('click',    handleLoadMoreCompleted);
        document.addEventListener('click',    handleRowClick);
        document.addEventListener('click',    handleCommentToggle);
        document.addEventListener('click',    handleDeliverySectionToggle);
        document.addEventListener('click',    handleCommentsToggle);
        document.addEventListener('change', handleStatusChange);
        document.addEventListener('dblclick', handlePaymentToggleDblClick);
        document.addEventListener('change', handlePaymentFieldChange);
        document.addEventListener('dblclick', handleDeliveryToggleDblClick);
        document.addEventListener('dblclick', handleStrictTimeToggle); // <--- ДОБАВЛЕНО
        document.addEventListener('change', handleDeliveryFieldChange);
        // Автоформатирование телефона при вводе и вставке
        document.addEventListener('input', function(e) {
            if (e.target.classList.contains('list-orders-delivery-phone') || e.target.id === 'new-cp-phone') {
                e.target.value = formatPhoneNumber(e.target.value);
            }
        });
        document.addEventListener('paste', function(e) {
            if (e.target.classList.contains('list-orders-delivery-phone') || e.target.id === 'new-cp-phone') {
                e.preventDefault();
                const pastedText = (e.clipboardData || window.clipboardData).getData('text');
                e.target.value = formatPhoneNumber(pastedText);
            }
        });
        document.addEventListener('click', handleToggleAddProductSection);
        document.addEventListener('click', handleAddFromProschetClick);

        // Комментарий: «Подробно» показываем только если текст не помещается
        // в предпросмотр из двух строк.
        initCommentPreviews();

        // Комментарии в свёрнутых карточках измерить нельзя: как только
        // карточка раскрывается/сворачивается, пересчитываем видимость.
        if (tableBody) {
            new MutationObserver(function (mutations) {
                for (var i = 0; i < mutations.length; i++) {
                    if (mutations[i].target.classList &&
                        mutations[i].target.classList.contains('list-orders-card')) {
                        requestAnimationFrame(initCommentPreviews);
                        return;
                    }
                }
            }).observe(tableBody, { attributes: true, attributeFilter: ['class'], subtree: true });
        }

        // --- Форма создания ---
        createBtn     = document.getElementById('list-orders-create-btn');
        createForm    = document.getElementById('list-orders-create-form');
        createFormEl  = document.getElementById('list-orders-create-form-el');
        createCancel  = document.getElementById('list-orders-create-cancel');
        createSubmit  = document.getElementById('list-orders-create-submit');
        createClient  = document.getElementById('list-orders-create-client');
        createComment = document.getElementById('list-orders-create-comment');
        createReady   = document.getElementById('list-orders-create-ready');

        if (createBtn)    createBtn.addEventListener('click', toggleCreateForm);
        if (createCancel) createCancel.addEventListener('click', closeCreateForm);
        if (createFormEl) createFormEl.addEventListener('submit', handleCreateSubmit);

        // --- Модалка удаления ---
        const confirmOverlay = document.getElementById('list-orders-confirm-overlay');
        const confirmNo      = document.getElementById('list-orders-confirm-no');
        const confirmYes     = document.getElementById('list-orders-confirm-yes');
        if (confirmNo)  confirmNo.addEventListener('click', closeConfirmModal);
        if (confirmYes) confirmYes.addEventListener('click', confirmDeleteYes);
        if (confirmOverlay) {
            confirmOverlay.addEventListener('click', function (e) {
                if (e.target === confirmOverlay) closeConfirmModal();
            });
        }
        // Esc закрывает модалку удаления, если она открыта.
        document.addEventListener('keydown', function (e) {
            if (e.key !== 'Escape') return;
            if (!confirmOverlay) return;
            if (confirmOverlay.style.display !== 'flex') return;
            closeConfirmModal();
        });

        // --- Модалка создания клиента ---
        const ccOverlay = document.getElementById('create-client-modal-overlay');
        const ccCancel = document.getElementById('create-client-cancel');
        const ccForm = document.getElementById('create-client-form');
        
        if (ccOverlay) {
            let isMouseDownOnOverlay = false;

            // Фиксируем момент нажатия кнопки мыши
            ccOverlay.addEventListener('mousedown', function(e) {
                // true, только если нажали именно на серый фон
                isMouseDownOnOverlay = (e.target === ccOverlay);
            });

            // Фиксируем момент отпускания кнопки мыши
            ccOverlay.addEventListener('mouseup', function(e) {
                // Закрываем, только если И нажали, И отпустили на фоне
                if (isMouseDownOnOverlay && e.target === ccOverlay) {
                    closeCreateClientModal();
                }
                // Сбрасываем флаг
                isMouseDownOnOverlay = false;
            });
        }
        if (ccCancel) {
            ccCancel.addEventListener('click', closeCreateClientModal);
        }
        if (ccForm) {
            ccForm.addEventListener('submit', handleCreateClientSubmit);
        }

        // Пересчёт тостов при изменении размера окна.
        window.addEventListener('resize', layoutToasts);
        // --- Инициализация селектов юрлиц и сотрудников ---
        initClientSelects();
        document.addEventListener('change', handleClientSelectChange);
        // --- WebSocket для реактивности ---
        initToastsWebSocket();
        restoreToasts();

        // --- Плашки «Доставка на сегодня» ---
        // Контейнер в левом верхнем углу. Список грузим сразу при загрузке
        // страницы и обновляем при каждом WebSocket-событии (см. onmessage
        // в initToastsWebSocket).
        deliveryTodayContainer = document.getElementById('orders-delivery-today');
        refreshDeliveryToday();

        // ===== ОТЛОЖЕННОЕ ОБНОВЛЕНИЕ ПОСЛЕ ВВОДА =====
        // Если onmessage отложил refreshTable() из-за того, что пользователь
        // был в фокусе на поле карточки (см. pendingRefreshOnBlur и
        // isUserTypingInOrderCard), — выполняем отложенное обновление здесь,
        // когда фокус ушёл с полей.
        //
        // setTimeout(..., 0) нужен, чтобы дождаться, пока браузер установит
        // новый document.activeElement. При переходе из поля в поле
        // focusout срабатывает ДО того, как новый элемент получит фокус,
        // и без задержки isUserTypingInOrderCard() вернул бы false по старому
        // activeElement (body) — и мы бы перерисовали страницу, хотя
        // пользователь просто перешёл на другое поле той же карточки.
        document.addEventListener('focusout', function () {
            if (!pendingRefreshOnBlur) return;

            setTimeout(function () {
                if (!pendingRefreshOnBlur) return;

                // Если пользователь перешёл на другое поле карточки —
                // оставляем флаг и ждём следующего focusout.
                if (isUserTypingInOrderCard()) return;

                // Фокус ушёл с полей карточки — выполняем отложенное
                // обновление и сбрасываем флаг.
                pendingRefreshOnBlur = false;
                refreshTable();
                refreshDeliveryToday();
            }, 0);
        });

        // --- Умное редактирование и клонирование изделий ---
        // Инициализируем:
        //   • контекстное меню (правый клик / долгий тап);
        //   • модалку выбора заказа для копирования;
        //   • обработчик кнопки «Редактировать» на карточке изделия.
        // Всё это — делегированные обработчики на document, поэтому
        // они переживают перерисовку tbody через refreshTable().
        initProductActions();

        // --- АВТОРАСКРЫТИЕ ЗАКАЗА ИЗ URL ---
        // Если мы пришли со страницы просчётов после добавления изделия,
        // в URL будет параметр ?expanded_order=123.
        const urlParams = new URLSearchParams(window.location.search);
        const expandedOrderId = urlParams.get('expanded_order');
        
        if (expandedOrderId && tableBody) {
            // Ищем карточку с этим ID
            const cardToExpand = tableBody.querySelector('.list-orders-card[data-order-id="' + expandedOrderId + '"]');
            if (cardToExpand) {
                // Раскрываем её
                cardToExpand.classList.add('is-expanded');
                
                // Плавно прокручиваем экран к карточке.
                // requestAnimationFrame — гарантирует, что браузер сначала отрисует
                // раскрытую карточку (с классом is-expanded), и только потом начнёт скролл.
                // Без setTimeout 100мс — не будет «прыжка» страницы вверх перед скроллом.
                requestAnimationFrame(function() {
                    cardToExpand.scrollIntoView({ behavior: 'smooth', block: 'center' });
                });
            }
        }

        console.log('✅ Инициализация секции «Список заказов» завершена');
    });

    // ========================================================================
    // 3. CSRF-ТОКЕН И УВЕДОМЛЕНИЯ.
    // ========================================================================

    /**
     * Достаёт CSRF-токен из cookie csrftoken.
     * Sessionid HttpOnly — его тут не читаем (и не нужно).
     */
    function getCsrfToken() {
        const cookies = document.cookie.split(';');
        for (let i = 0; i < cookies.length; i++) {
            const c = cookies[i].trim();
            if (c.indexOf('csrftoken=') === 0) {
                return decodeURIComponent(c.substring('csrftoken='.length));
            }
        }
        console.warn('CSRF-токен не найден');
        return '';
    }

    /**
     * Кратковременное уведомление в верхнем левом углу.
     * Тот же контейнер и те же классы, что у «Списка просчётов».
     * Если контейнера нет — молча выходим.
     */
    function showNotification(message, type) {
        const container = document.getElementById('proschety-top-notifications');
        if (!container) return;

        const box = document.createElement('div');
        box.className = 'proschety-top-notification';
        if (type === 'error')   box.classList.add('proschety-top-notification-error');
        if (type === 'warning') box.classList.add('proschety-top-notification-warning');
        box.textContent = message;
        container.appendChild(box);

        function hide() {
            box.classList.add('proschety-top-notification-out');
            setTimeout(function () {
                if (box.parentNode) box.parentNode.removeChild(box);
            }, 300);
        }
        box.addEventListener('click', hide);
        setTimeout(hide, 2500);
    }

    // ========================================================================
    // 4. ПОИСК И ФИЛЬТРАЦИЯ СТРОК.
    // ========================================================================

    function handleSearch() {
        const qAll    = inputAll    ? (inputAll.value    || '').trim().toLowerCase() : '';
        const qClient = inputClient ? (inputClient.value || '').trim().toLowerCase() : '';
        const qStatus = selectStatus ? (selectStatus.value || '') : '';
        const qSource = selectSource ? (selectSource.value || '') : '';

        // Теперь ищем карточки, а не строки таблицы
        const cards = tableBody.querySelectorAll('.list-orders-card');
        let visibleCount = 0;

        cards.forEach(function (card) {
            const fullText   = card.textContent.toLowerCase();
            const clientCell = card.querySelector('.list-orders-card-client');
            const clientText = clientCell ? clientCell.textContent.toLowerCase() : '';
            const rowStatus  = card.dataset.status || '';
            const rowSource  = card.dataset.source || '';

            const passAll    = !qAll    || fullText.indexOf(qAll)       !== -1;
            const passClient = !qClient || clientText.indexOf(qClient) !== -1;
            const passStatus = !qStatus || rowStatus === qStatus;
            const passSource = !qSource || rowSource === qSource;

            if (passAll && passClient && passStatus && passSource) {
                card.style.display = '';
                visibleCount++;
            } else {
                card.style.display = 'none';
            }
        });

        // Скрываем заголовки групп, если в них не осталось видимых карточек
        document.querySelectorAll('.list-orders-group').forEach(function (group) {
            const groupCards = group.querySelectorAll('.list-orders-card');
            if (groupCards.length === 0) return; // Пустые группы не трогаем

            let hasVisible = false;
            groupCards.forEach(function (c) {
                if (c.style.display !== 'none') hasVisible = true;
            });
            
            const title = group.querySelector('.list-orders-group-title');
            const emptyMsg = group.querySelector('.list-orders-group-empty');

            if (hasVisible) {
                if (title) title.style.display = '';
                if (emptyMsg) emptyMsg.style.display = 'none';
            } else {
                if (title) title.style.display = 'none';
                // Если поиск отфильтровал все карточки, но группа не была пуста изначально
                if (emptyMsg) emptyMsg.style.display = 'none'; 
            }
        });

        const anyQuery = !!(qAll || qClient || qStatus);
        if (noResultsBlock) {
            noResultsBlock.style.display = (anyQuery && visibleCount === 0) ? 'block' : 'none';
        }
    }

    // ========================================================================
    // 5. ФОРМА СОЗДАНИЯ.
    // ========================================================================

    function toggleCreateForm() {
        if (!createForm) return;
        
        // Проверяем, открыта ли форма сейчас
        const isHidden = createForm.style.display === 'none' || createForm.style.display === '';
        
        if (isHidden) {
            // Открываем
            createForm.style.display = 'block';
            if (createBtn) createBtn.classList.add('is-open');
            
            // Если дата пустая — ставим дефолтную
            if (createReady && !createReady.value) {
                createReady.value = getDefaultReadyDatetime();
            }
            if (createComment) createComment.focus();
        } else {
            // Закрываем
            closeCreateForm();
        }
    }
    function closeCreateForm() {
        if (!createForm) return;
        createForm.style.display = 'none';
        if (createBtn) createBtn.classList.remove('is-open'); // Снимаем класс, стрелка поворачивается обратно
        if (createFormEl) createFormEl.reset();
    }

    /**
     * Возвращает строку 'YYYY-MM-DDTHH:MM' — «завтра 15:00» в локальном
     * часовом поясе браузера. Логика совпадает с default_ready_datetime
     * на сервере (см. orders/models.py).
     */
    function getDefaultReadyDatetime() {
        const tomorrow = new Date();
        tomorrow.setDate(tomorrow.getDate() + 1);
        // Пропускаем выходные.
        while (tomorrow.getDay() === 0 || tomorrow.getDay() === 6) {
            tomorrow.setDate(tomorrow.getDate() + 1);
        }
        const yyyy = tomorrow.getFullYear();
        const mm   = String(tomorrow.getMonth() + 1).padStart(2, '0');
        const dd   = String(tomorrow.getDate()).padStart(2, '0');
        return `${yyyy}-${mm}-${dd}T15:00`;
    }

    function handleCreateSubmit(event) {
        event.preventDefault();
        if (!createFormEl) return;

        const clientId  = createClient  ? createClient.value.trim()   : '';
        const comment   = createComment ? createComment.value.trim()  : '';
        const readyVal  = createReady   ? createReady.value.trim()    : '';

        // Минимальная проверка на клиенте.
        if (!clientId && !comment && !readyVal) {
            showNotification('Заполните хотя бы одно поле', 'warning');
            return;
        }

        const originalText = createSubmit.textContent;
        createSubmit.disabled = true;
        createSubmit.textContent = 'Создание...';

        const fd = new FormData();
        fd.append('client',         clientId);
        fd.append('comment',        comment);
        fd.append('ready_datetime', readyVal);

        fetch('/orders/api/order/create/', {
            method: 'POST',
            body: fd,
            headers: {
                'X-Requested-With': 'XMLHttpRequest',
                'X-CSRFToken': getCsrfToken()
            }
        })
        .then(function (r) { return r.json(); })
        .then(function (data) {
            if (data.success) {
                showNotification('Заказ ' + data.order.number + ' создан', 'success');
                closeCreateForm();
                return refreshTable();
            } else {
                showNotification('Ошибка: ' + (data.error || 'неизвестная ошибка'), 'error');
            }
        })
        .catch(function (err) {
            console.error(err);
            showNotification('Ошибка сети при создании заказа', 'error');
        })
        .finally(function () {
            createSubmit.disabled = false;
            createSubmit.textContent = originalText;
        });
    }

    // ========================================================================
    // 6. ПЕРЕРИСОВКА ТАБЛИЦЫ.
    // ========================================================================

    /**
     * Запрашивает актуальный HTML-партиал с <tr>-строками
     * и подменяет содержимое tbody. После — переприменяет фильтры поиска.
     */
    function refreshTable() {
        // 1. Запоминаем ID раскрытых карточек ДО перерисовки
        let expandedIds = [];
        if (tableBody) {
            tableBody.querySelectorAll('.list-orders-card.is-expanded').forEach(function(card) {
                if (card.dataset.orderId) {
                    expandedIds.push(card.dataset.orderId);
                }
            });
        }

        // Передаём текущий лимит выданных заказов. JS увеличивает его
        // при клике на «Далее» — сервер вернёт больше карточек.
        return fetch('/orders/api/rows/?completed_limit=' + completedDisplayLimit, {
            method: 'GET',
            headers: { 'X-Requested-With': 'XMLHttpRequest' }
        })
        .then(function (r) { return r.text(); })
        .then(function (html) {
            if (tableBody) {
                // 2. Вставляем свежий HTML
                tableBody.innerHTML = html;
                
                // 3. Восстанавливаем раскрытое состояние (если заказ ещё существует)
                if (expandedIds.length > 0) {
                    expandedIds.forEach(function(id) {
                        const cardToExpand = tableBody.querySelector('.list-orders-card[data-order-id="' + id + '"]');
                        if (cardToExpand) {
                            cardToExpand.classList.add('is-expanded');
                        }
                    });
                }
            }
            handleSearch();
            initClientSelects();

            // После перерисовки заново решаем, нужен ли «Подробно» у комментариев.
            initCommentPreviews();

            // Обновляем плашки «Доставка на сегодня». Любая перерисовка таблицы
            // (создание, удаление, смена статуса, WS-событие от другой сессии)
            // могла изменить набор заказов с доставкой на сегодня.
            refreshDeliveryToday();
        });
    }

    // ========================================================================
    // 7. ИНЛАЙН-РЕДАКТИРОВАНИЕ ЯЧЕЕК.
    // ========================================================================

    /**
     * Двойной клик по редактируемой ячейке .editable-cell.
     * Смотрим на data-field и запускаем нужный редактор.
     */
    function handleEditableCellDblClick(event) {
        const cell = event.target.closest('.editable-cell');
        if (!cell) return;
        if (cell.classList.contains('editing-cell')) return;

        const card = cell.closest('.list-orders-card');
        if (!card) return;
        const orderId = card.dataset.orderId;
        if (!orderId) return;

        // Дополнительная страховка: не даем редактировать дату у выданных заказов
        if (card.dataset.status === 'completed') return;

        const field = cell.dataset.field;

        if (field === 'client')         activateClientEdit(cell, orderId, card.dataset.clientId || '');
        else if (field === 'ready_datetime') activateReadyEdit(cell, orderId);
        else if (field === 'comment')   activateCommentEdit(cell, orderId);
    }

    /**
     * Редактирование клиента — селект со списком клиентов.
     * Список тянем один раз и кэшируем.
     */
    function activateClientEdit(cell, orderId, currentId) {
        const originalText  = cell.dataset.originalValue || '—';

        // Показываем «Загрузка...», пока приходит список.
        if (clientsCache === null) {
            cell.classList.add('editing-cell');
            cell.innerHTML = '<span class="list-orders-inline-saving">Загрузка...</span>';

            fetch('/orders/api/clients/', {
                method: 'GET',
                headers: { 'X-Requested-With': 'XMLHttpRequest' }
            })
            .then(function (r) { return r.json(); })
            .then(function (data) {
                if (data.success && Array.isArray(data.clients)) {
                    clientsCache = data.clients;
                    buildClientSelect(cell, orderId, currentId, originalText);
                } else {
                    cancelEdit(cell, originalText);
                    showNotification('Не удалось загрузить клиентов', 'error');
                }
            })
            .catch(function (err) {
                console.error(err);
                cancelEdit(cell, originalText);
                showNotification('Ошибка сети при загрузке клиентов', 'error');
            });
        } else {
            buildClientSelect(cell, orderId, currentId, originalText);
        }
    }

    function buildClientSelect(cell, orderId, currentId, originalText) {
        cell.classList.add('editing-cell');
        cell.innerHTML = '';

        const select = document.createElement('select');
        select.className = 'list-orders-inline-select';

        const optEmpty = document.createElement('option');
        optEmpty.value = '';
        optEmpty.textContent = '— Не выбран —';
        select.appendChild(optEmpty);

        // Пункт для создания нового клиента
        const optCreate = document.createElement('option');
        optCreate.value = '__create__';
        optCreate.textContent = '+ Создать нового клиента';
        optCreate.style.fontWeight = 'bold';
        optCreate.style.color = '#0B8661';
        select.appendChild(optCreate);


        clientsCache.forEach(function (c) {
            const opt = document.createElement('option');
            opt.value = String(c.id);
            opt.textContent = c.name + (c.primary_le_name ? ' (' + c.primary_le_name + ')' : '');
            if (String(c.id) === String(currentId)) opt.selected = true;
            select.appendChild(opt);
        });

        cell.appendChild(select);
        select.focus();

        let finished = false;
        select.addEventListener('change', function () {
            if (finished) return;
            
            if (select.value === '__create__') {
                finished = true; // <--- БЛОКИРУЕМ BLUR
                cancelEdit(cell, originalText);
                openCreateClientModal(orderId);
                return;
            }
            
            finished = true;
            saveField(cell, orderId, 'client', select.value, originalText);
        });
        select.addEventListener('blur', function () {
            setTimeout(function () {
                if (finished) return;
                finished = true;
                saveField(cell, orderId, 'client', select.value, originalText);
            }, 120);
        });
        select.addEventListener('keydown', function (e) {
            if (e.key === 'Escape') {
                e.preventDefault();
                if (finished) return;
                finished = true;
                cancelEdit(cell, originalText);
            }
        });
    }

    /**
     * Редактирование статуса — селект с четырьмя вариантами.
     */
    function activateStatusEdit(cell, orderId) {
        const currentValue = cell.dataset.originalValue || 'accepted';
        const originalHtml = cell.innerHTML;

        cell.classList.add('editing-cell');
        cell.innerHTML = '';

        const statuses = [
            { value: 'accepted',    label: 'Принят'    },
            { value: 'in_progress', label: 'В работе'  },
            { value: 'ready',       label: 'Готов'     },
            { value: 'completed',   label: 'Выдан'     },
        ];

        const select = document.createElement('select');
        select.className = 'list-orders-inline-select';
        statuses.forEach(function (s) {
            const opt = document.createElement('option');
            opt.value = s.value;
            opt.textContent = s.label;
            if (s.value === currentValue) opt.selected = true;
            select.appendChild(opt);
        });

        cell.appendChild(select);
        select.focus();

        let finished = false;
        select.addEventListener('change', function () {
            if (finished) return;
            finished = true;
            saveField(cell, orderId, 'status', select.value, originalHtml);
        });
        select.addEventListener('blur', function () {
            setTimeout(function () {
                if (finished) return;
                finished = true;
                saveField(cell, orderId, 'status', select.value, originalHtml);
            }, 120);
        });
        select.addEventListener('keydown', function (e) {
            if (e.key === 'Escape') {
                e.preventDefault();
                if (finished) return;
                finished = true;
                cell.classList.remove('editing-cell');
                cell.innerHTML = originalHtml;
            }
        });
    }

    /**
     * Редактирование даты готовности — <input type="datetime-local">.
     */
    function activateReadyEdit(cell, orderId) {
        const currentVal  = cell.dataset.originalValue || '';
        const originalText = cell.textContent.trim();

        cell.classList.add('editing-cell');
        cell.innerHTML = '';

        const input = document.createElement('input');
        input.type = 'datetime-local';
        input.className = 'list-orders-inline-input';
        input.value = currentVal;
        cell.appendChild(input);
        input.focus();

        let finished = false;
        input.addEventListener('keydown', function (e) {
            if (e.key === 'Enter') {
                e.preventDefault();
                if (finished) return;
                finished = true;
                saveField(cell, orderId, 'ready_datetime', input.value, originalText);
            } else if (e.key === 'Escape') {
                e.preventDefault();
                if (finished) return;
                finished = true;
                cancelEdit(cell, originalText);
            }
        });
        input.addEventListener('blur', function () {
            setTimeout(function () {
                if (finished) return;
                finished = true;
                saveField(cell, orderId, 'ready_datetime', input.value, originalText);
            }, 100);
        });
    }

    /**
     * Редактирование комментария — текстовый input.
     */
    function activateCommentEdit(cell, orderId) {
        const currentVal   = cell.dataset.originalValue || '';
        const originalText = currentVal || '—';

        cell.classList.add('editing-cell');
        cell.innerHTML = '';

        const textarea = document.createElement('textarea');
        textarea.className = 'list-orders-inline-textarea';
        textarea.value = currentVal;
        textarea.maxLength = 5000;
        
        cell.appendChild(textarea);
        
        // АВТО-ВЫСОТА: делаем это после того, как textarea получила ширину
        requestAnimationFrame(() => {
            textarea.style.height = 'auto';
            textarea.style.height = textarea.scrollHeight + 'px';
        });
        
        textarea.focus();
        textarea.setSelectionRange(textarea.value.length, textarea.value.length);

        // АВТО-ВЫСОТА: растягиваем при вводе текста
        textarea.addEventListener('input', function() {
            this.style.height = 'auto';
            this.style.height = this.scrollHeight + 'px';
        });

        let finished = false;
        
        textarea.addEventListener('keydown', function (e) {
            // Escape — отмена
            if (e.key === 'Escape') {
                e.preventDefault();
                if (finished) return;
                finished = true;
                cancelEdit(cell, originalText);
            }
            // Ctrl+Enter (или Cmd+Enter) — сохранить
            else if (e.key === 'Enter' && (e.ctrlKey || e.metaKey)) {
                e.preventDefault();
                if (finished) return;
                finished = true;
                saveField(cell, orderId, 'comment', textarea.value, originalText);
            }
            // Обычный Enter теперь работает как перенос строки!
        });

        // Сохранение по клику вне поля
        textarea.addEventListener('blur', function () {
            setTimeout(function () {
                if (finished) return;
                finished = true;
                saveField(cell, orderId, 'comment', textarea.value, originalText);
            }, 100);
        });
    }

    /**
     * Сохраняет новое значение поля заказа на сервере.
     * После успеха обновляет ячейку и data-атрибуты, не перерисовывая таблицу.
     *
     * @param {HTMLElement} cell       — редактируемая ячейка.
     * @param {string}      orderId    — ID заказа.
     * @param {string}      fieldName  — client / status / ready_datetime / comment.
     * @param {string}      fieldValue — новое значение.
     * @param {string}      originalValue — исходное отображаемое значение (для отката).
     */
    function saveField(cell, orderId, fieldName, fieldValue, originalValue) {
        // Оптимизация: если значение не изменилось — просто возвращаемся.
        const oldValue = cell.dataset.originalValue || '';
        if (fieldName !== 'client' && String(fieldValue) === String(oldValue)) {
            cancelEdit(cell, originalValue);
            return;
        }

        cell.innerHTML = '<span class="list-orders-inline-saving">Сохранение...</span>';

        const fd = new FormData();
        fd.append('field_name',  fieldName);
        fd.append('field_value', fieldValue);

        fetch('/orders/api/order/' + orderId + '/update-field/', {
            method: 'POST',
            body: fd,
            headers: {
                'X-Requested-With': 'XMLHttpRequest',
                'X-CSRFToken': getCsrfToken()
            }
        })
        .then(function (r) { return r.json(); })
        .then(function (data) {
            if (!data.success) {
                cancelEdit(cell, originalValue);
                showNotification('Ошибка: ' + (data.error || 'неизвестная'), 'error');
                return;
            }

            // Обновляем ячейку и data-атрибуты в зависимости от поля.
            const o = data.order;
            const card = cell.closest('.list-orders-card');

            if (fieldName === 'client') {
                // Ищем клиента в кэше, чтобы узнать его статус ЭДО
                const selectedClient = clientsCache ? clientsCache.find(c => String(c.id) === String(o.client_id)) : null;
                let clientHtml = o.client_name || '—';
                
                if (selectedClient && selectedClient.has_edo) {
                    clientHtml = `<span class="client-name-text">${o.client_name}</span> <span class="list-orders-edo-badge">ЭДО</span>`;
                } else if (o.client_name) {
                    clientHtml = `<span class="client-name-text">${o.client_name}</span>`;
                }
                
                cell.innerHTML = clientHtml; // Вставляем HTML, чтобы бейдж не стирался
                cell.dataset.originalValue = o.client_name || '—';
                if (card) {
                    card.dataset.clientId = o.client_id || '';
                    
                    // ОБНОВЛЯЕМ АДРЕС ДОСТАВКИ В DOM
                    if (o.delivery_address !== undefined) {
                        const addressInput = card.querySelector('.list-orders-delivery-address');
                        if (addressInput) {
                            addressInput.value = o.delivery_address;
                        }
                    }
                    // ОБНОВЛЯЕМ СПИСКИ ЮРЛИЦ И СОТРУДНИКОВ
                    loadClientSelectsForCard(card, o.client_id);
                }
                cell.classList.remove('editing-cell');
                showNotification('Сохранено', 'success');
                
                // ВАЖНО: имя клиента изменилось — нужно обновить плашки 
                // «Доставка на сегодня» в левом верхнем углу.
                refreshDeliveryToday();
            }
            else if (fieldName === 'status') {
                // При смене статуса карточка должна переехать в другую группу.
                // Проще всего перерисовать всё дерево.
                showNotification('Статус изменён', 'success');
                return refreshTable(); 
            }
            else if (fieldName === 'ready_datetime') {
                cell.textContent = o.ready_datetime;
                cell.dataset.originalValue = fieldValue;
                if (card) card.dataset.readyDatetime = fieldValue;
                cell.classList.remove('editing-cell');

                showNotification('Сохранено', 'success');

                // ВАЖНО: полностью перерисовываем tbody через refreshTable().
                //
                // Зачем: серверная сортировка заказов внутри каждого статуса
                // идёт по возрастанию оставшихся рабочих часов
                // (см. views.py::index и api_rows — sorted(... key=o.get_working_hours_remaining)).
                // При изменении срока готовности это значение меняется, и
                // карточка должна «переехать» на новое место в списке.
                //
                // Локального обновления бейджа (без refreshTable) недостаточно:
                // бейдж покажет правильные часы, но позиция карточки останется
                // прежней — до следующей полной перезагрузки страницы.
                //
                // refreshTable сохраняет открытые карточки (expandedIds —
                // см. её реализацию), так что раскрытые заказы не «схлопнутся».
                return refreshTable();
            }
            else if (fieldName === 'comment') {
                if (card) {
                    card.dataset.comment = o.comment || '';
                    
                    // Находим ВСЕ ячейки комментария в этой карточке (в шапке и в раскрытом блоке)
                    const commentCells = card.querySelectorAll('.editable-cell[data-field="comment"]');
                    
                    commentCells.forEach(function(c) {
                        c.textContent = o.comment || '—';
                        c.dataset.originalValue = o.comment || '';
                        c.classList.remove('editing-cell');
                    });
                }
                showNotification('Сохранено', 'success');

                // Текст мог стать короче/длиннее — пересчитываем видимость «Подробно».
                initCommentPreviews();
            }
        })
        .catch(function (err) {
            console.error(err);
            cancelEdit(cell, originalValue);
            showNotification('Ошибка сети при сохранении', 'error');
        });
    }

    /**
     * Откат редактирования — возвращает исходное отображаемое значение.
     * Для status использует originalHtml, переданный в saveField как originalValue,
     * но safe-вариант: если originalValue — это HTML, вставляем как HTML.
     * Для остальных полей — как текст.
     */
    function cancelEdit(cell, originalValue) {
        cell.classList.remove('editing-cell');
        // Для status originalValue — это HTML бейджа.
        // Для остальных — plain text.
        // Различим по наличию '<span' в начале.
        if (typeof originalValue === 'string' && originalValue.indexOf('<span') === 0) {
            cell.innerHTML = originalValue;
        } else {
            cell.textContent = originalValue;
        }
    }

    // ========================================================================
    // 7.5. СТАТУС МАКЕТА ПОЗИЦИИ (менеджер).
    // ========================================================================
    //
    // Раньше статус менялся только в /web-orders/. Теперь то же поле
    // доступно в карточке заказа — рядом с файлами макета.

    document.addEventListener('change', function (event) {
        const select = event.target.closest('.list-orders-file-layout-status');
        if (!select) return;

        const itemId = select.dataset.itemId;
        if (!itemId) return;

        select.disabled = true;

        const body = new FormData();
        body.append('status', select.value);

        fetch('/web-orders/api/item/' + itemId + '/layout-status/', {
            method: 'POST',
            headers: {
                'X-CSRFToken': getCsrfToken(),
                'X-Tab-Id': (window.getTabId ? window.getTabId() : '')
            },
            body: body
        })
            .then(function (response) {
                return response.json()
                    .catch(function () { return {}; })
                    .then(function (data) {
                        return { ok: response.ok, data: data };
                    });
            })
            .then(function (result) {
                select.disabled = false;

                if (!result.ok || !result.data.success) {
                    showNotification(
                        (result.data && result.data.error) || 'Не удалось изменить статус макета',
                        'error'
                    );
                    return;
                }

                // Перекрашиваем плашку «МАКЕТ» сразу, не дожидаясь перерисовки.
                const badge = select.parentNode
                    ? select.parentNode.querySelector('.list-orders-file-kind')
                    : null;

                if (badge) {
                    badge.setAttribute('data-layout-status', result.data.status);
                }

                showNotification('Статус макета: ' + result.data.status_label, 'success');
            })
            .catch(function (err) {
                select.disabled = false;
                console.error(err);
                showNotification('Ошибка сети при смене статуса макета', 'error');
            });
    });

    // ========================================================================
    // 7.6. ОПЛАТА И СЧЁТ В КАРТОЧКЕ ЗАКАЗА (только заказы с сайта).
    // ========================================================================

    document.addEventListener('click', function (event) {
        const button = event.target.closest('.list-orders-billing-save');
        if (!button) return;

        const block = button.closest('.list-orders-billing');
        if (!block) return;

        const webOrderId = block.dataset.webOrderId;
        if (!webOrderId) return;

        const payLinkInput = block.querySelector('.list-orders-billing-paylink');
        const invoiceInput = block.querySelector('.list-orders-billing-invoice');
        const status = block.querySelector('.list-orders-billing-status');
        const currentCell = block.querySelector('.list-orders-billing-invoice-name');

        const formData = new FormData();

        // Ссылку отправляем только если поле есть: у юрлица его нет,
        // и пустое значение стёрло бы сохранённую ссылку.
        if (payLinkInput) {
            formData.append('pay_link', payLinkInput.value.trim());
        }

        if (invoiceInput && invoiceInput.files && invoiceInput.files[0]) {
            formData.append('invoice_file', invoiceInput.files[0]);
        }

        button.disabled = true;
        if (status) status.textContent = 'Сохранение…';

        fetch('/web-orders/api/order/' + webOrderId + '/site-status/', {
            method: 'POST',
            headers: {
                'X-CSRFToken': getCsrfToken(),
                'X-Requested-With': 'XMLHttpRequest'
            },
            body: formData
        })
            .then(function (response) {
                return response.json()
                    .catch(function () { return {}; })
                    .then(function (data) {
                        return { ok: response.ok, data: data };
                    });
            })
            .then(function (result) {
                button.disabled = false;

                if (!result.ok || !result.data.success) {
                    if (status) {
                        status.textContent = (result.data && result.data.error)
                            || 'Не удалось сохранить';
                    }
                    return;
                }

                if (status) status.textContent = 'Сохранено';

                // Обновляем строку «Текущий счёт» без перезагрузки страницы.
                if (currentCell) {
                    if (result.data.invoice_url) {
                        const link = document.createElement('a');
                        link.className = 'list-orders-billing-invoice-link';
                        link.href = result.data.invoice_url;
                        link.target = '_blank';
                        link.rel = 'noopener';
                        link.textContent = result.data.invoice_name || 'счёт';

                        currentCell.innerHTML = '';
                        currentCell.appendChild(link);
                    } else {
                        currentCell.textContent = '';
                    }

                    // Строка «Текущий счёт» видна только при наличии счёта.
                    const invoiceRow = currentCell.closest('.list-orders-billing-row');

                    if (invoiceRow) {
                        invoiceRow.hidden = !result.data.invoice_url;
                    }
                }

                if (invoiceInput) {
                    invoiceInput.value = '';
                }

                showNotification('Оплата и счёт сохранены', 'success');
            })
            .catch(function (err) {
                button.disabled = false;
                console.error(err);
                if (status) status.textContent = 'Ошибка сети';
            });
    });


    // ========================================================================
    // 8. УДАЛЕНИЕ ЗАКАЗА.
    // ========================================================================

    function handleDeleteClick(event) {
        const btn = event.target.closest('.list-orders-btn-delete');
        if (!btn) return;
        event.stopPropagation();

        const orderId = btn.dataset.orderId;
        if (!orderId) return;

        pendingDeleteOrderId = orderId;
        pendingDeleteButton  = btn;
        pendingDeleteProductId = null; // Сбрасываем контекст

        const overlay = document.getElementById('list-orders-confirm-overlay');
        if (overlay) {
            const titleEl = overlay.querySelector('.list-orders-confirm-title');
            const textEl  = overlay.querySelector('.list-orders-confirm-text');
            
            if (titleEl) titleEl.textContent = 'Удалить заказ?';
            if (textEl) textEl.innerHTML = 'Заказ пропадёт из списка.<br>Его можно будет восстановить через админку.';
            
            overlay.style.display = 'flex';
        }
    }

    function closeConfirmModal() {
        const overlay = document.getElementById('list-orders-confirm-overlay');
        if (overlay) overlay.style.display = 'none';
        pendingDeleteOrderId = null;
        pendingDeleteButton  = null;
        pendingDeleteProductId = null;
        pendingDeleteTovarId   = null;
    }

    function confirmDeleteYes() {
        // ===== ВАРИАНТ 0: Удаление ТОВАРА =====
        if (pendingDeleteTovarId) {
            const tovarId = pendingDeleteTovarId;
            const btn = pendingDeleteButton;

            closeConfirmModal();
            if (btn) btn.disabled = true;

            fetch('/orders/api/order-tovar/' + tovarId + '/delete/', {
                method: 'POST',
                headers: {
                    'X-Requested-With': 'XMLHttpRequest',
                    'X-CSRFToken': getCsrfToken()
                }
            })
            .then(function (r) {
                // Если 404 (товар уже удалён) — просто обновляем таблицу
                if (r.status === 404) return { success: true };
                return r.json();
            })
            .then(function (data) {
                if (data.success) {
                    showNotification('Товар удалён', 'success');
                    return refreshTable();
                } else {
                    if (btn) btn.disabled = false;
                    showNotification(data.error || 'Ошибка удаления', 'error');
                }
            })
            .catch(function (err) {
                console.error(err);
                if (btn) btn.disabled = false;
                showNotification('Ошибка сети при удалении товара', 'error');
            });

            return;
        }

        // ===== ВАРИАНТ 1: Удаление ИЗДЕЛИЯ =====
        if (pendingDeleteProductId) {
            const productId = pendingDeleteProductId;
            const btn = pendingDeleteButton;
            
            closeConfirmModal();
            if (btn) btn.disabled = true;

            fetch('/orders/api/product/' + productId + '/delete/', {
                method: 'POST',
                headers: {
                    'X-Requested-With': 'XMLHttpRequest',
                    'X-CSRFToken': getCsrfToken()
                }
            })
            .then(function (r) { 
                // Если вернулась ошибка 404 (изделие уже удалено) — просто обновляем таблицу
                if (r.status === 404) return { success: true }; 
                return r.json(); 
            })
            .then(function (data) {
                if (data.success) {
                    showNotification('Изделие удалено', 'success');
                    return refreshTable();
                } else {
                    if (btn) btn.disabled = false;
                    showNotification(data.error || 'Ошибка удаления', 'error');
                }
            })
            .catch(function (err) {
                console.error(err);
                if (btn) btn.disabled = false;
                showNotification('Ошибка сети при удалении изделия', 'error');
            });
            
            return; // Выходим, чтобы не выполнять код удаления заказа
        }

        // ===== ВАРИАНТ 2: Удаление ЗАКАЗА =====
        if (!pendingDeleteOrderId || !pendingDeleteButton) {
            closeConfirmModal();
            return;
        }
        const orderId = pendingDeleteOrderId;
        const btn     = pendingDeleteButton;

        closeConfirmModal();

        btn.disabled = true;

        fetch('/orders/api/order/' + orderId + '/delete/', {
            method: 'POST',
            headers: {
                'X-Requested-With': 'XMLHttpRequest',
                'X-CSRFToken': getCsrfToken()
            }
        })
        // Статус ответа тоже нужен: 409 — это «оплачен и удалить нельзя»,
        // такое надо показать предупреждением, а не сухой ошибкой.
        .then(function (r) {
            return r.json().then(function (data) {
                return { ok: r.ok, status: r.status, data: data };
            });
        })
        .then(function (result) {
            if (result.ok && result.data.success) {
                showNotification('Заказ удалён', 'error');
                return refreshTable();
            } else {
                btn.disabled = false;

                var message = result.data.error || 'Неизвестная ошибка';
                var tone = (result.status === 409) ? 'warning' : 'error';

                showNotification(message, tone);
            }
        })
        .catch(function (err) {
            console.error(err);
            btn.disabled = false;
            showNotification('Ошибка сети при удалении', 'error');
        });
    }

    // ========================================================================
    // 9. КЛИК ПО СТРОКЕ — ПЕРЕХОД НА КАРТОЧКУ ЗАКАЗА.
    // ========================================================================

    /**
     * Клик по строке (вне редактируемых ячеек и кнопки удаления) —
     * переход на /orders/<id>/.
     * На редактируемых ячейках клик ничего не делает — там работает dblclick.
     */
    function handleRowClick(event) {
        // Игнорируем клики по интерактивным элементам
        if (event.target.closest('.list-orders-btn-delete')) return;
        // Клик по кнопке «Далее» в блоке «Выданы» — не сворачиваем карточку.
        if (event.target.closest('.list-orders-load-more-btn')) return;
        if (event.target.closest('.editable-cell')) return;
        if (event.target.closest('.editing-cell')) return;
        if (event.target.closest('.list-orders-inline-input')) return;
        if (event.target.closest('.list-orders-inline-select')) return;
        if (event.target.closest('.list-orders-status-select')) return;
        
        // Игнорируем клики внутри раскрытого блока (например, по кнопке "Открыть карточку")
        if (event.target.closest('.list-orders-card-details')) return;
        // Игнорируем клики по кнопке оплаты (чтобы не раскрывался заказ)
        if (event.target.closest('.list-orders-payment-btn')) return;
        if (event.target.closest('.list-orders-delivery-btn')) return;
        if (event.target.closest('.list-orders-delivery-status-btn')) return;
        if (event.target.closest('.list-orders-delivery-input')) return;
        // Игнорируем клики по бейджу часов — на нём работает dblclick
        // (переключение «Строго ко времени»), а не разворачивание карточки.
        if (event.target.closest('.list-orders-hours-badge')) return;

        // Ищем карточку
        const card = event.target.closest('.list-orders-card');
        if (!card) return;

        // Сворачиваем все остальные открытые карточки (по желанию)
        document.querySelectorAll('.list-orders-card.is-expanded').forEach(function(c) {
            if (c !== card) c.classList.remove('is-expanded');
        });

        // Переключаем состояние текущей карточки
        card.classList.toggle('is-expanded');
    }

    /**
     * Клик по кнопке «Далее» в блоке «Выданы».
     * Увеличивает лимит на 10 и перерисовывает tbody через refreshTable.
     * Сервер (api_rows) вернёт больше выданных заказов.
     */
    function handleLoadMoreCompleted(event) {
        // Ищем кнопку. Если клика не было по ней — выходим.
        const btn = event.target.closest('.list-orders-load-more-btn');
        if (!btn) return;

        // Не даём клику всплыть до handleRowClick (там он попытается
        // найти .list-orders-card и свернуть/развернуть её — нам не нужно).
        event.stopPropagation();

        // Блокируем кнопку и меняем текст на время загрузки.
        const originalText = btn.textContent;
        btn.disabled = true;
        btn.textContent = 'Загрузка...';

        // Увеличиваем лимит и перерисовываем.
        completedDisplayLimit += 10;

        refreshTable().catch(function (err) {
            console.error(err);
            // Откатываем лимит и восстанавливаем кнопку — данные не загрузились.
            completedDisplayLimit -= 10;
            btn.disabled = false;
            btn.textContent = originalText;
            showNotification('Ошибка загрузки выданных заказов', 'error');
        });
    }

    // ========================================================================
    // 10. WEBSOCKET-УВЕДОМЛЕНИЯ (реактивность).
    // ========================================================================

    /**
     * Подключается к WebSocket-каналу /ws/orders/.
     * При получении события от другой сессии — перерисовывает таблицу
     * и показывает тост в левом нижнем углу.
     */
    // Функция для смены цвета иконки вкладки
    function setFaviconStatus(status) {
        const favicon = document.getElementById('dynamic-favicon');
        if (!favicon) return;
        let color = '%23999';
        if (status === 'online') color = '%230B8661';
        if (status === 'offline') color = '%23f44336';
        const svg = `<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='none' stroke='${color}' stroke-width='2.5' stroke-linecap='round' stroke-linejoin='round'><line x1='8' y1='6' x2='21' y2='6'></line><line x1='8' y1='12' x2='21' y2='12'></line><line x1='8' y1='18' x2='21' y2='18'></line><line x1='3' y1='6' x2='3.01' y2='6'></line><line x1='3' y1='12' x2='3.01' y2='12'></line><line x1='3' y1='18' x2='3.01' y2='18'></line></svg>`;
        favicon.href = `data:image/svg+xml,${svg}`;
    }

    /**
     * Проверяет, находится ли фокус на постоянном поле ввода
     * внутри карточки заказа (.list-orders-card).
     *
     * Зачем: постоянные <input>/<select> (Счёт №, оплата, доставка и т.п.)
     * не имеют класса .editing-cell — стандартная защита `if (document.querySelector('.editing-cell'))`
     * их не видит. Если перерисовать tbody, пока пользователь вводит текст
     * в такое поле, введённое пропадёт.
     *
     * Используется:
     *   • onmessage — для откладывания refreshTable() на focusout;
     *   • обработчик focusout — для проверки, что фокус действительно
     *     ушёл с полей карточки (а не перешёл на другое поле той же карточки).
     *
     * Возвращает true, если фокус на INPUT/SELECT/TEXTAREA внутри карточки.
     */
    function isUserTypingInOrderCard() {
        const active = document.activeElement;
        if (!active) return false;

        // Проверяем тег: только поля ввода нас интересуют.
        // Кнопки (BUTTON), ссылки (A) и прочие — не считаем «вводом».
        const tagName = (active.tagName || '').toUpperCase();
        if (tagName !== 'INPUT' && tagName !== 'SELECT' && tagName !== 'TEXTAREA') {
            return false;
        }

        // Поле должно быть внутри карточки заказа. Поля вне карточки
        // (например, поисковая строка над списком) не должны блокировать
        // перерисовку — они не потеряют данные, потому что не относятся
        // к перерисовываемому tbody.
        return !!active.closest('.list-orders-card');
    }

    function initToastsWebSocket() {
        const protocol = window.location.protocol === 'https:' ? 'wss://' : 'ws://';
        const url = protocol + window.location.host + '/ws/orders/';

        try {
            toastsWebSocket = new WebSocket(url);
        } catch (e) {
            console.warn('WebSocket не удалось открыть:', e);
            setFaviconStatus('offline'); // Если не удалось создать сокет
            return;
        }

        toastsWebSocket.onopen = function () {
            console.log('✅ WebSocket /ws/orders/ подключён');
            setFaviconStatus('online'); // Сокет открыт - иконка зеленая
        };

        toastsWebSocket.onmessage = function (event) {
            let data;
            try {
                data = JSON.parse(event.data);
            } catch (e) {
                return;
            }
            if (data.type !== 'order_event') return;

            // ===== ПРОВЕРКА «СВОЁ ДЕЙСТВИЕ В ЭТОЙ ЖЕ ВКЛАДКЕ» =====
            // actor_tab_id приходит из сервера (см. views._send_order_event).
            // Если он совпадает с нашим — значит действие инициировано
            // в этой же вкладке (не в другой вкладке того же браузера,
            // а именно здесь). Данные уже обновлены локально:
            //   • savePaymentField() — обновил кнопку/поле;
            //   • handleStatusChange()/handleCreateSubmit() и т.п. —
            //     уже вызвали refreshTable() напрямую.
            // Поэтому здесь дополнительная перерисовка не нужна.
            // Без этой проверки страница «подёргивается» после каждого
            // своего же сохранения (например, «Счёт №» или оплаты).
            const myTabId = window.getTabId ? window.getTabId() : '';
            const isMyTab = (data.actor_tab_id && myTabId && myTabId === data.actor_tab_id);

            if (isMyTab) {
                // Своё действие в этой вкладке — ничего не делаем.
                // Тост показывать не нужно (мы сами только что всё сделали),
                // перерисовывать не нужно (локально уже обновлено).
                return;
            }

            const container = document.getElementById('proschety-toasts');
            const mySessionKey = container ? (container.dataset.sessionKey || '') : '';
            
            // Определяем, наше ли это действие (та же сессия, но другая вкладка)
            const isMySession = (data.actor_session_key && mySessionKey && mySessionKey === data.actor_session_key);

            // Если пользователь сейчас что-то редактирует (инлайн), не мешаем ему обновлением.
            // Этот случай — для dblclick-редактирования (клиент / дата / комментарий):
            // там появляется .editing-cell и свой <input>/<textarea>.
            if (document.querySelector('.editing-cell')) {
                return;
            }

            // ===== ЗАЩИТА ОТ ПОТЕРИ ВВОДА В ПОСТОЯННЫХ ПОЛЯХ =====
            // Постоянные <input>/<select> карточки (Счёт №, тип плательщика,
            // способ оплаты, документы, адрес/дата/телефон доставки) не имеют
            // класса .editing-cell — предыдущая проверка их не ловит.
            //
            // Если пользователь сейчас в фокусе на таком поле — перерисовку
            // ОТКЛАДЫВАЕМ до focusout (см. обработчик в DOMContentLoaded).
            // Иначе innerHTML tbody заменится и введённый текст пропадёт.
            if (isUserTypingInOrderCard()) {
                pendingRefreshOnBlur = true;

                // Тост показываем сразу — он не зависит от DOM-полей карточки.
                // Иначе пользователь не увидит уведомление о чужом действии
                // до тех пор, пока не закончит ввод.
                if (!isMySession) {
                    showToast(data);
                }
                return;
            }

            // Обновляем данные — действие пришло из другой вкладки
            // того же пользователя или от другого пользователя.
            refreshTable();
            refreshDeliveryToday();

            // Тост показываем для любых чужих вкладок — в том числе своей же
            // сессии: действие могли сделать на другой странице ИС (/web-orders/),
            // и здесь о нём стоит узнать. Молчим только про собственную вкладку
            // (её проверили выше).
            showToast(data);
        };

        toastsWebSocket.onclose = function () {
            console.warn('WebSocket /ws/orders/ закрыт, переподключение через 3 сек.');
            setFaviconStatus('offline'); // Сокет закрыт - иконка красная
            setTimeout(initToastsWebSocket, 3000);
        };

        toastsWebSocket.onerror = function (err) {
            console.warn('WebSocket ошибка:', err);
        };
    }

    /**
     * Показывает тост о событии и переразкладывает стек.
     */
    function showToast(data) {
        const container = document.getElementById('proschety-toasts');
        if (!container) return;

        let action = '';
        let modifierClass = '';
        if (data.event === 'created') {
            action = 'создал заказ';
            modifierClass = 'proschety-toast-created';
        }
        if (data.event === 'deleted') {
            action = 'удалил заказ';
            modifierClass = 'proschety-toast-deleted';
        }
        if (data.event === 'updated') {
            action = 'изменил заказ';
            modifierClass = 'proschety-toast-updated';
        }
        if (data.event === 'delivery_updated') {
            // Клиент поменял доставку в личном кабинете сайта.
            action = 'изменил доставку заказа';
            modifierClass = 'proschety-toast-updated';
        }
        if (data.event === 'file_added') {
            action = 'приложил файл';
            modifierClass = 'proschety-toast-updated';
        }
        if (data.event === 'file_commented') {
            action = 'прокомментировал файл';
            modifierClass = 'proschety-toast-updated';
        }
        if (data.event === 'file_comment_deleted') {
            action = 'удалил комментарий к файлу';
            modifierClass = 'proschety-toast-updated';
        }
        if (data.event === 'file_approved') {
            action = 'утвердил файл';
            modifierClass = 'proschety-toast-updated';
        }
        if (data.event === 'file_replaced') {
            action = 'прислал правку к файлу';
            modifierClass = 'proschety-toast-updated';
        }
        if (data.event === 'file_deleted') {
            action = 'удалил файл';
            modifierClass = 'proschety-toast-updated';
        }
        if (data.event === 'file_status_changed') {
            action = 'изменил статус файла';
            modifierClass = 'proschety-toast-updated';
        }

        const who = data.actor_username || 'Кто-то';
        const number = data.order_number || '';

        const toast = document.createElement('div');
        toast.className = 'proschety-toast ' + modifierClass;

        const actor = document.createElement('span');
        actor.className = 'proschety-toast-actor';
        actor.textContent = who;

        const rest = document.createElement('span');
        rest.textContent = ' ' + action + ' ';

        const numberSpan = document.createElement('span');
        numberSpan.className = 'proschety-toast-number';
        numberSpan.textContent = number;

        toast.appendChild(actor);
        toast.appendChild(rest);
        toast.appendChild(numberSpan);

        const closeBtn = document.createElement('button');
        closeBtn.type = 'button';
        closeBtn.className = 'proschety-toast-close';
        closeBtn.title = 'Закрыть';
        closeBtn.textContent = '×';
        closeBtn.addEventListener('click', function (e) {
            e.stopPropagation();
            if (toast.parentNode) {
                toast.parentNode.removeChild(toast);
                layoutToasts();
            }
        });
        toast.appendChild(closeBtn);

        const refreshBtn = document.createElement('button');
        refreshBtn.type = 'button';
        refreshBtn.className = 'proschety-toast-refresh';
        refreshBtn.textContent = 'Обновить данные';
        refreshBtn.addEventListener('click', function (e) {
            e.stopPropagation();
            refreshBtn.disabled = true;
            refreshTable().then(function () {
                container.innerHTML = '';
            }).catch(function (err) {
                console.error(err);
                refreshBtn.disabled = false;
                showNotification('Не удалось обновить список', 'error');
            });
        });
        toast.appendChild(refreshBtn);

        toast.addEventListener('click', function () {
            if (toast.classList.contains('proschety-toast-raised')) {
                toast.classList.remove('proschety-toast-raised');
                layoutToasts();
            } else {
                container.querySelectorAll('.proschety-toast-raised').forEach(function (t) {
                    t.classList.remove('proschety-toast-raised');
                });
                toast.classList.add('proschety-toast-raised');
                layoutToasts();
            }
        });

        container.insertBefore(toast, container.firstChild);
        layoutToasts();
    }

    /**
     * Пересчитывает позиции тостов в стеке.
     */
    function layoutToasts() {
        const container = document.getElementById('proschety-toasts');
        if (!container) return;

        const toasts = Array.from(container.querySelectorAll('.proschety-toast'));

        toasts.forEach(function (toast, index) {
            const btn = toast.querySelector('.proschety-toast-refresh');
            if (!btn) return;
            btn.hidden = (index !== 0);
        });

        let offset = 0;
        let z = 1000;

        for (let i = toasts.length - 1; i >= 0; i--) {
            const toast = toasts[i];
            const height = toast.offsetHeight || 50;

            const isRaised = toast.classList.contains('proschety-toast-raised');

            let top = -(offset + height);
            let toastZ = z;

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
 * Обработка изменения выпадающего списка статусов.
 */
function handleStatusChange(event) {
    const select = event.target.closest('.list-orders-status-select');
    if (!select) return;

    const orderId = select.dataset.orderId;
    const newStatus = select.value;
    if (!orderId) return;

    select.disabled = true;

    const fd = new FormData();
    fd.append('field_name', 'status');
    fd.append('field_value', newStatus);

    fetch('/orders/api/order/' + orderId + '/update-field/', {
        method: 'POST',
        body: fd,
        headers: {
            'X-Requested-With': 'XMLHttpRequest',
            'X-CSRFToken': getCsrfToken()
        }
    })
    .then(function (r) { return r.json(); })
    .then(function (data) {
        if (data.success) {
            showNotification('Статус изменён', 'success');
            return refreshTable(); 
        } else {
            select.disabled = false;
            showNotification(data.error || 'Ошибка сохранения', 'error');
        }
    })
    .catch(function (err) {
        console.error(err);
        select.disabled = false;
        showNotification('Ошибка сети при сохранении статуса', 'error');
    });
}

    /**
     * Обработка клика по кнопке удаления изделия внутри раскрытого заказа.
     */
    function handleProductDeleteClick(event) {
        const btn = event.target.closest('.list-orders-product-delete-btn');
        if (!btn) return;
        
        // Останавливаем всплытие, чтобы клик не вызвал сворачивание карточки
        event.stopPropagation();
        
        const productId = btn.dataset.productId;
        if (!productId) return;
        
        // Запоминаем контекст: мы удаляем ИЗДЕЛИЕ
        pendingDeleteProductId = productId;
        pendingDeleteOrderId = null;
        pendingDeleteButton = btn;
        
        // Настраиваем модалку под удаление изделия
        const overlay = document.getElementById('list-orders-confirm-overlay');
        if (overlay) {
            const titleEl = overlay.querySelector('.list-orders-confirm-title');
            const textEl  = overlay.querySelector('.list-orders-confirm-text');
            
            if (titleEl) titleEl.textContent = 'Удалить изделие?';
            if (textEl) {
                textEl.innerHTML = 'Изделие пропадёт из этого заказа.<br>Его можно будет восстановить через админку.';
            }
            
            overlay.style.display = 'flex';
        }
    }
    /**
     * Открытие/закрытие формы добавления изделия.
     */
    function handleToggleAddProductSection(event) {
        const btn = event.target.closest('.list-orders-toggle-add-product');
        if (!btn) return;
        
        event.stopPropagation(); // Чтобы не сворачивалась карточка
        
        const section = btn.closest('.list-orders-add-product-section');
        if (!section) return;
        
        const willOpen = !section.classList.contains('is-open');
        section.classList.toggle('is-open');
        
        // Если открываем впервые — загружаем список просчётов
        if (willOpen) {
            const select = section.querySelector('.list-orders-select-proschet');
            if (select && select.options.length <= 1) {
                loadProschetsForSelect(select);
            }
        }
    }
    /**
     * Загружает список просчётов для выпадающего списка.
     */
    function loadProschetsForSelect(selectEl) {
        fetch('/orders/api/proschets-list/', {
            method: 'GET',
            headers: { 'X-Requested-With': 'XMLHttpRequest' }
        })
        .then(function (r) { return r.json(); })
        .then(function (data) {
            if (!data.success || !data.proschets) {
                selectEl.innerHTML = '<option value="">— Ошибка загрузки —</option>';
                return;
            }
            
            let html = '<option value="">— Выберите просчёт —</option>';
            data.proschets.forEach(function (p) {
                html += `<option value="${p.id}">${p.number}: ${p.title}</option>`;
            });
            selectEl.innerHTML = html;
        })
        .catch(function (err) {
            console.error(err);
            selectEl.innerHTML = '<option value="">— Ошибка сети —</option>';
        });
    }

    /**
     * Добавляет изделие (из выбранного просчёта) в текущий заказ.
     */
    function handleAddFromProschetClick(event) {
        const btn = event.target.closest('.list-orders-btn-add-from-proschet');
        if (!btn) return;
        
        event.stopPropagation();
        
        const orderId = btn.dataset.orderId;
        const section = btn.closest('.list-orders-add-product-section');
        const select = section.querySelector('.list-orders-select-proschet');
        
        const proschetId = select.value;
        if (!proschetId) {
            showNotification('Выберите просчёт', 'warning');
            return;
        }
        
        const originalText = btn.textContent;
        btn.disabled = true;
        btn.textContent = 'Добавление...';
        
        fetch('/orders/api/add-to-order/', {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json',
                'X-Requested-With': 'XMLHttpRequest',
                'X-CSRFToken': getCsrfToken()
            },
            body: JSON.stringify({
                proschet_id: proschetId,
                order_id: orderId
            })
        })
        .then(function (r) { return r.json(); })
        .then(function (data) {
            if (data.success) {
                showNotification('Изделие добавлено в заказ', 'success');
                // Очищаем форму и закрываем её
                select.value = '';
                section.classList.remove('is-open');
                // Обновляем таблицу (карточка останется открытой благодаря нашей недавней правке refreshTable)
                return refreshTable();
            } else {
                showNotification('Ошибка: ' + (data.error || 'неизвестная'), 'error');
                btn.disabled = false;
                btn.textContent = originalText;
            }
        })
        .catch(function (err) {
            console.error(err);
            showNotification('Ошибка сети при добавлении', 'error');
            btn.disabled = false;
            btn.textContent = originalText;
        });
    }

    // ========================================================================
    // 11. ДОБАВЛЕНИЕ ИЗДЕЛИЯ ИЗ ПРОСЧЁТА (АККОРДЕОН)
    // ========================================================================

    /**
     * Открытие/закрытие формы добавления изделия по клику на стрелочку.
     */
    function handleToggleAddProductSection(event) {
        const btn = event.target.closest('.list-orders-toggle-add-product');
        if (!btn) return;
        
        event.stopPropagation(); // Чтобы не сворачивалась сама карточка заказа
        
        const section = btn.closest('.list-orders-add-product-section');
        if (!section) return;
        
        const willOpen = !section.classList.contains('is-open');
        section.classList.toggle('is-open');
        
        // Если открываем впервые — загружаем список просчётов
        if (willOpen) {
            const select = section.querySelector('.list-orders-select-proschet');
            // Проверяем, что там всё ещё висит "Загрузка списка..."
            if (select && select.options.length <= 1) {
                loadProschetsForSelect(select);
            }
        }
    }

    /**
     * Загружает список активных просчётов с сервера и наполняет <select>.
     */
    function loadProschetsForSelect(selectEl) {
        fetch('/orders/api/proschets-list/', {
            method: 'GET',
            headers: { 'X-Requested-With': 'XMLHttpRequest' }
        })
        .then(function (r) { return r.json(); })
        .then(function (data) {
            if (!data.success || !data.proschets) {
                selectEl.innerHTML = '<option value="">— Ошибка загрузки —</option>';
                return;
            }
            
            let html = '<option value="">— Выберите просчёт —</option>';
            data.proschets.forEach(function (p) {
                html += `<option value="${p.id}">${p.number}: ${p.title}</option>`;
            });
            selectEl.innerHTML = html;
        })
        .catch(function (err) {
            console.error('Ошибка загрузки просчётов:', err);
            selectEl.innerHTML = '<option value="">— Ошибка сети —</option>';
        });
    }

    /**
     * Отправляет запрос на создание изделия из выбранного просчёта
     * и добавление его в текущий заказ.
     */
    function handleAddFromProschetClick(event) {
        const btn = event.target.closest('.list-orders-btn-add-from-proschet');
        if (!btn) return;
        
        event.stopPropagation();
        
        const orderId = btn.dataset.orderId;
        const section = btn.closest('.list-orders-add-product-section');
        const select = section.querySelector('.list-orders-select-proschet');
        const proschetId = select.value;
        
        if (!proschetId) {
            showNotification('Выберите просчёт из списка', 'warning');
            return;
        }
        
        const originalText = btn.textContent;
        btn.disabled = true;
        btn.textContent = 'Добавление...';
        
        // Отправляем JSON, как того требует api_add_to_order во views.py
        fetch('/orders/api/add-to-order/', {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json',
                'X-Requested-With': 'XMLHttpRequest',
                'X-CSRFToken': getCsrfToken()
            },
            body: JSON.stringify({
                proschet_id: proschetId,
                order_id: orderId
            })
        })
        .then(function (r) { return r.json(); })
        .then(function (data) {
            if (data.success) {
                showNotification('Изделие успешно добавлено в заказ', 'success');
                select.value = ''; // Сбрасываем выбор
                section.classList.remove('is-open'); // Закрываем форму
                
                // Перерисовываем таблицу. Благодаря нашей прошлой правке, 
                // открытая карточка заказа останется открытой, но в ней 
                // появится новое изделие, а счетчик и цена обновятся!
                return refreshTable();
            } else {
                showNotification('Ошибка: ' + (data.error || 'неизвестная'), 'error');
                btn.disabled = false;
                btn.textContent = originalText;
            }
        })
        .catch(function (err) {
            console.error('Ошибка добавления изделия:', err);
            showNotification('Ошибка сети при добавлении изделия', 'error');
            btn.disabled = false;
            btn.textContent = originalText;
        });
    }

    // ========================================================================
    // 12. БЛОК ОПЛАТЫ
    // ========================================================================

    /**
     * Обработка ДВОЙНОГО клика по кнопке "Оплачен / Не оплачен".
     */
    function handlePaymentToggleDblClick(event) {
        const btn = event.target.closest('.list-orders-payment-btn');
        if (!btn) return;
        
        event.stopPropagation(); // Чтобы не сворачивалась карточка заказа
        
        const orderId = btn.dataset.orderId;
        if (!orderId) return;
        
        // Определяем текущее состояние и переключаем
        const isCurrentlyPaid = btn.classList.contains('list-orders-payment-btn--on');
        const newIsPaid = !isCurrentlyPaid;
        
        // Находим карточку и ВСЕ кнопки оплаты внутри неё (в шапке и в раскрытом блоке)
        const card = btn.closest('.list-orders-card');
        const allPaymentBtns = card.querySelectorAll('.list-orders-payment-btn');
        
        // Меняем UI для всех кнопок сразу
        allPaymentBtns.forEach(function(b) {
            if (newIsPaid) {
                b.classList.add('list-orders-payment-btn--on');
                b.textContent = 'Оплачен';
            } else {
                b.classList.remove('list-orders-payment-btn--on');
                b.textContent = 'Не оплачен';
            }
        });
        
        // Сохраняем на сервере
        savePaymentField(orderId, 'is_paid', newIsPaid);
    }

    /**
     * Обработка изменений в выпадающих списках и инпутах оплаты (тип, счет, способ).
     */
    function handlePaymentFieldChange(event) {
        const target = event.target;
        const orderId = target.dataset.orderId;
        if (!orderId) return;

        const fieldName = target.dataset.field;
        if (fieldName) {
            const fieldValue = target.value;

            // Логика переключения видимости полей при смене типа плательщика
            if (fieldName === 'payer_type') {
                const card = target.closest('.list-orders-card');
                const legalDiv = card.querySelector(`#payment-detail-legal-${orderId}`);
                const individualDiv = card.querySelector(`#payment-detail-individual-${orderId}`);
                const docsDiv = card.querySelector(`#payment-detail-docs-${orderId}`); // <-- НОВОЕ
                
                if (legalDiv) legalDiv.classList.toggle('hidden', fieldValue !== 'legal');
                if (individualDiv) individualDiv.classList.toggle('hidden', fieldValue !== 'individual');
                if (docsDiv) docsDiv.classList.toggle('hidden', fieldValue === ''); // Показываем, если выбран хоть какой-то тип
            }

            savePaymentField(orderId, fieldName, fieldValue);
        }
    }

    /**
     * Сохраняет поле оплаты на сервере.
     */
    function savePaymentField(orderId, fieldName, fieldValue) {
        const fd = new FormData();
        fd.append('field_name', fieldName);
        fd.append('field_value', fieldValue);

        fetch('/orders/api/order/' + orderId + '/update-field/', {
            method: 'POST',
            body: fd,
            headers: {
                'X-Requested-With': 'XMLHttpRequest',
                'X-CSRFToken': getCsrfToken()
            }
        })
        .then(r => r.json())
        .then(data => {
            if (!data.success) {
                showNotification(data.error || 'Ошибка сохранения', 'error');
            }
        })
        .catch(err => {
            console.error(err);
            showNotification('Ошибка сети при сохранении', 'error');
        });
    }

    /**
     * Сохраняет поле заказа на сервере (через существующий API обновления поля).
     * Возвращает Promise, который резолвится с объектом ответа сервера
     * (data) — это нужно для последовательных цепочек запросов
     * (см. handleDeliveryToggleDblClick: сначала is_delivery, потом
     * delivery_status — выполнение строго по порядку).
     */
    function savePaymentField(orderId, fieldName, fieldValue) {
        const fd = new FormData();
        fd.append('field_name', fieldName);
        fd.append('field_value', fieldValue);

        return fetch('/orders/api/order/' + orderId + '/update-field/', {
            method: 'POST',
            body: fd,
            headers: {
                'X-Requested-With': 'XMLHttpRequest',
                'X-CSRFToken': getCsrfToken()
            }
        })
        .then(r => r.json())
        .then(data => {
            if (!data.success) {
                showNotification(data.error || 'Ошибка сохранения', 'error');
                return data;
            }

            // Поле сохранено. Обновляем плашки «Доставка на сегодня» —
            // изменение is_delivery / delivery_status / delivery_date
            // могло повлиять на их состав.
            refreshDeliveryToday();

            return data;
        })
        .catch(err => {
            console.error(err);
            showNotification('Ошибка сети при сохранении', 'error');
            throw err;
        });
    }

    // Обновляет только карточку заказа, без перезагрузки страницы.
    function refreshOrderCard(orderId) {
        fetch(window.location.href, {
            headers: { 'X-Requested-With': 'XMLHttpRequest' }
        })
            .then(function (response) { return response.text(); })
            .then(function (html) {
                const doc = new DOMParser().parseFromString(html, 'text/html');
                const selector = '.list-orders-card[data-order-id="' + orderId + '"]';
                const fresh = doc.querySelector(selector);
                const current = document.querySelector(selector);

                if (!fresh || !current) {
                    return;
                }

                fresh.classList.toggle(
                    'is-expanded',
                    current.classList.contains('is-expanded')
                );
                current.replaceWith(fresh);
                if (typeof refreshDeliveryToday === 'function') {
                    refreshDeliveryToday();
                }
            });
    }    

    // Меняет карточку на месте: без перерисовки и мигания.
    function applyDeliveryToggle(card, data) {
        const orderId = card.dataset.orderId;
        const isDelivery = data.is_delivery;

        card.querySelectorAll('.list-orders-delivery-btn').forEach(function (b) {
            b.classList.remove('list-orders-delivery-btn--pending', 'list-orders-delivery-btn--delivered');
            const compact = b.classList.contains('list-orders-delivery-btn--compact');

            if (!isDelivery) {
                b.textContent = 'Без доставки';
                if (compact) b.style.display = 'none';
            } else {
                b.textContent = 'Доставка';
                b.classList.add('list-orders-delivery-btn--pending');
                if (compact) b.style.display = '';
            }
        });

        const details = card.querySelector('#delivery-details-' + orderId);
        if (details) details.classList.toggle('hidden', !isDelivery);


        // Дата доставки, которую поставила ИС.
        const dateInput = card.querySelector(
            '#delivery-details-' + orderId + ' [data-field="delivery_date"]'
        );
        if (dateInput) {
            dateInput.value = data.delivery_date || '';
        }


        // Строка «окно доставки» показывается только при доставке.
        const termsRow = card.querySelector('.list-orders-terms-row');
        if (termsRow) {
            termsRow.classList.toggle('hidden', !isDelivery);
        }

        const from = card.querySelector('[data-terms-field="from"]');
        const to = card.querySelector('[data-terms-field="to"]');
        if (from) from.value = data.delivery_from || '';
        if (to) to.value = data.delivery_to || '';

        let wrap = card.querySelector('.list-orders-tovary-wrap');

        if (isDelivery && data.delivery_tovar_id) {
            const exists = card.querySelector('[data-tovar-id="' + data.delivery_tovar_id + '"]');

            if (!exists) {
                if (!wrap) {
                    wrap = document.createElement('div');
                    wrap.className = 'list-orders-tovary-wrap';
                    wrap.innerHTML = '<div class="list-orders-tovary-title">Товары</div>';

                    const actions = card.querySelector('.list-orders-details-actions');
                    const detailsBox = card.querySelector('.list-orders-card-details');

                    if (actions) {
                        actions.parentNode.insertBefore(wrap, actions);
                    } else if (detailsBox) {
                        detailsBox.appendChild(wrap);
                    }
                }

                const price = Number(data.delivery_price || 0).toFixed(2);
                const count = wrap.querySelectorAll('.list-orders-tovar-item').length + 1;

                const row = document.createElement('div');
                row.className = 'list-orders-tovar-item';
                row.dataset.tovarId = data.delivery_tovar_id;
                row.innerHTML =
                    '<span class="list-orders-tovar-number">' + count + '.</span>' +
                    '<span class="list-orders-tovar-name">Доставка</span>' +
                    '<span class="list-orders-tovar-qty editable-tovar-cell" data-field="quantity" data-original-value="1">1 шт.</span>' +
                    '<span class="list-orders-tovar-price editable-tovar-cell" data-field="price" data-original-value="' + price + '">' + price + ' ₽</span>' +
                    '<span class="list-orders-tovar-discount editable-tovar-cell" data-field="discount" data-original-value="0">скидка 0%</span>' +
                    '<span class="list-orders-tovar-total">' + price + ' ₽</span>' +
                    '<button type="button" class="list-orders-tovar-delete-btn" data-tovar-id="' + data.delivery_tovar_id + '" title="Удалить товар">×</button>';

                wrap.appendChild(row);
            }
        } else if (!isDelivery && data.delivery_tovar_id) {
            const row = card.querySelector('[data-tovar-id="' + data.delivery_tovar_id + '"]');
            if (row) row.remove();
        }

        const total = card.querySelector('.list-orders-card-total');
        if (total && data.order_total) {
            total.textContent = data.order_total;
        }

        if (typeof refreshDeliveryToday === 'function') {
            refreshDeliveryToday();
        }
    }
    // ========================================================================
    // 13. БЛОК ДОСТАВКИ
    // ========================================================================

    function handleDeliveryToggleDblClick(event) {
        const btn = event.target.closest('.list-orders-delivery-btn');
        if (!btn) return;

        event.stopPropagation(); // Чтобы не сворачивалась карточка

        const orderId = btn.dataset.orderId;
        if (!orderId) return;

        const card = btn.closest('.list-orders-card');
        const allDeliveryBtns = card.querySelectorAll('.list-orders-delivery-btn');

        let state = 'none';
        if (allDeliveryBtns[0].classList.contains('list-orders-delivery-btn--delivered')) {
            state = 'delivered';
        } else if (allDeliveryBtns[0].classList.contains('list-orders-delivery-btn--pending')) {
            state = 'pending';
        }

        // Доставка включена и ещё не доставлена — отмечаем «Доставлено».
        if (state === 'pending') {
            savePaymentField(orderId, 'delivery_status', 'delivered').then(function (data) {
                if (data && data.success) {
                    card.querySelectorAll('.list-orders-delivery-btn').forEach(function (b) {
                        b.classList.remove('list-orders-delivery-btn--pending');
                        b.classList.add('list-orders-delivery-btn--delivered');
                        b.textContent = 'Доставлено';
                    });
                }
            });
            return;
        }

        const isPaid = card.dataset.orderPaid === '1';
        const warning = isPaid
            ? ' Заказ оплачен: сумма изменится, потребуется пересчёт или возврат.'
            : '';

        const action = state === 'delivered' ? 'off' : 'on';
        const title = action === 'off' ? 'Убрать доставку?' : 'Добавить доставку?';
        const text = action === 'off'
            ? 'Товар «Доставка» исчезнет из заказа.' + warning
            : 'В заказ добавится товар «Доставка» (цена из справочника товаров).' + warning;

        orderConfirm(title, text, function () {
            fetch('/orders/api/order/' + orderId + '/toggle-delivery/', {
                method: 'POST',
                headers: {
                    'Content-Type': 'application/json',
                    'X-CSRFToken': getCsrfToken(),
                    'X-Requested-With': 'XMLHttpRequest'
                },
                body: JSON.stringify({ action: action })
            })
                .then(function (response) {
                    return response.json().then(function (data) {
                        return { ok: response.ok, data: data };
                    });
                })
                .then(function (result) {
                    if (!result.ok || !result.data.success) {
                        throw new Error(result.data.error || 'Не удалось изменить доставку');
                    }

                    applyDeliveryToggle(card, result.data);
                })
                .catch(function (error) {
                    showNotification(error.message, 'error');
                });
        });
    }



    function handleDeliveryFieldChange(event) {
        const target = event.target;
        if (!target.classList.contains('list-orders-delivery-input')) return;

        const orderId = target.dataset.orderId;
        const fieldName = target.dataset.field;
        const fieldValue = target.value;

        if (orderId && fieldName) {
            savePaymentField(orderId, fieldName, fieldValue);
        }
    }
    /**
     * Автоматическое форматирование номера телефона.
     * (Копия логики из baza_klientov/contacts.js для единообразия)
     */
    function formatPhoneNumber(value) {
        if (value === '+7' || value === '+7 (' || value === '+7 ( ') {
            return '';
        }

        let digits = value.replace(/\D/g, '');
        if (!digits) return '';

        if (digits.startsWith('8')) {
            digits = '7' + digits.slice(1);
        } else if (!digits.startsWith('7') && digits.length <= 10) {
            digits = '7' + digits;
        }

        if (digits.length > 11) {
            digits = digits.slice(0, 11);
        }

        let formatted = '+7';
        if (digits.length > 1) {
            formatted += ' (' + digits.slice(1, 4);
        } else {
            formatted += ' (';
        }

        if (digits.length >= 5) {
            formatted += ') ' + digits.slice(4, 7);
        }
        if (digits.length >= 8) {
            formatted += '-' + digits.slice(7, 9);
        }
        if (digits.length >= 10) {
            formatted += '-' + digits.slice(9, 11);
        }
        
        return formatted;
    }


    // ========================================================================
    // 14. ЮРЛИЦА И СОТРУДНИКИ (СЕЛЕКТЫ)
    // ========================================================================

    function initClientSelects() {
        // Находим все селекты на странице
        const leSelects = document.querySelectorAll('.list-orders-le-select');
        const cpSelects = document.querySelectorAll('.list-orders-cp-select');

        // Собираем уникальные ID клиентов, чтобы не делать лишние запросы
        const clientIds = new Set();
        leSelects.forEach(sel => { if (sel.dataset.clientId) clientIds.add(sel.dataset.clientId); });

        // Для каждого клиента делаем один запрос и заполняем его селекты
        clientIds.forEach(clientId => {
            fetch('/orders/api/client-details/' + clientId + '/')
                .then(r => r.json())
                .then(data => {
                    if (!data.success) return;
                    
                    // Заполняем все селекты юрлиц для этого клиента
                    document.querySelectorAll(`.list-orders-le-select[data-client-id="${clientId}"]`).forEach(sel => {
                        populateSelect(sel, data.legal_entities, '— Юрлицо —');
                    });

                    // Заполняем все селекты сотрудников для этого клиента
                    document.querySelectorAll(`.list-orders-cp-select[data-client-id="${clientId}"]`).forEach(sel => {
                        populateSelect(sel, data.contact_persons, '— Сотрудник —');
                    });
                })
                .catch(err => console.error('Ошибка загрузки данных клиента:', err));
        });
    }

    function populateSelect(selectEl, items, defaultText) {
        const currentId = selectEl.dataset.currentId;
        const orderId = selectEl.dataset.orderId;
        const fieldName = selectEl.dataset.field;

        let html = `<option value="">${defaultText}</option>`;
        
        let primaryId = null;
        items.forEach(item => {
            // Сохраняем телефон в data-атрибут опции (если он есть)
            const phoneAttr = item.phone ? ` data-phone="${item.phone}"` : '';
            html += `<option value="${item.id}" ${String(item.id) === String(currentId) ? 'selected' : ''}${phoneAttr}>${item.name}</option>`;
            if (item.is_primary) primaryId = item.id;
        });
        
        selectEl.innerHTML = html;

        // Если в заказе ничего не выбрано, но есть основной — выбираем его
        if (!currentId && primaryId) {
            selectEl.value = primaryId;
            selectEl.dataset.currentId = primaryId;
            
            const autoSaveKey = orderId + ':' + fieldName;

            if (!autoSavedClientFields.has(autoSaveKey)) {
                autoSavedClientFields.add(autoSaveKey);

                const fd = new FormData();
                fd.append('field_name', fieldName);
                fd.append('field_value', primaryId);
                fetch('/orders/api/order/' + orderId + '/update-field/', {
                    method: 'POST',
                    body: fd,
                    headers: { 'X-Requested-With': 'XMLHttpRequest', 'X-CSRFToken': getCsrfToken() }
                });

                // Если это сотрудник, подтягиваем его телефон в поле доставки.
                if (fieldName === 'contact_person') {
                    const selectedOption = selectEl.options[selectEl.selectedIndex];
                    const phone = selectedOption.dataset.phone || '';
                    const card = selectEl.closest('.list-orders-card');
                    
                    if (card && phone) {
                        const phoneInput = card.querySelector('.list-orders-delivery-phone');
                        if (phoneInput) {
                            phoneInput.value = phone;
                            savePaymentField(orderId, 'delivery_phone', phone);
                        }
                    }
                }
            }
        }

        // ===== ВСЕГДА ОБНОВЛЯЕМ ПЛАШКУ ЭДО ПОСЛЕ ЗАПОЛНЕНИЯ СПИСКА =====
        if (fieldName === 'legal_entity') {
            const card = selectEl.closest('.list-orders-card');
            if (card) {
                const selectedVal = selectEl.value;
                let isConnected = false;
                if (selectedVal) {
                    const selectedItem = items.find(i => String(i.id) === String(selectedVal));
                    if (selectedItem) {
                        isConnected = (selectedItem.edo_status === 'connected');
                    }
                }
                updateEdoBadge(card, isConnected);
            }
        }
    }

    function handleClientSelectChange(event) {
        const target = event.target;
        if (target.classList.contains('list-orders-le-select') || target.classList.contains('list-orders-cp-select')) {
            const orderId = target.dataset.orderId;
            const fieldName = target.dataset.field;
            const fieldValue = target.value;
            
            target.dataset.currentId = fieldValue; // Обновляем локально

            // Если сменили сотрудника — обновляем телефон доставки
            if (fieldName === 'contact_person') {
                const card = target.closest('.list-orders-card');
                const selectedOption = target.options[target.selectedIndex];
                const phone = selectedOption.dataset.phone || '';
                
                const phoneInput = card.querySelector('.list-orders-delivery-phone');
                if (phoneInput) {
                    phoneInput.value = phone;
                    // Сохраняем новый телефон в базу
                    savePaymentField(orderId, 'delivery_phone', phone);
                }
            }
            
            savePaymentField(orderId, fieldName, fieldValue).then(data => {
                if (data && data.success && fieldName === 'legal_entity') {
                    const card = target.closest('.list-orders-card');
                    if (card) {
                        const isConnected = data.order && data.order.legal_entity_edo_status === 'connected';
                        updateEdoBadge(card, isConnected);
                    }
                }
            }); // Сохраняем самого сотрудника
        }
    }

    /**
     * Обновляет плашку «ЭДО» в карточке заказа.
     * Показывает или скрывает её в зависимости от статуса юрлица.
     */
    function updateEdoBadge(card, show) {
        const clientCell = card.querySelector('.list-orders-card-client');
        if (!clientCell) return;

        let badge = clientCell.querySelector('.list-orders-edo-badge');

        if (show) {
            if (!badge) {
                badge = document.createElement('span');
                badge.className = 'list-orders-edo-badge';
                badge.textContent = 'ЭДО';
                clientCell.appendChild(badge);
            }
        } else {
            if (badge) {
                badge.remove();
            }
        }
    }

    /**
     * Загружает и заполняет списки юрлиц и сотрудников для конкретной карточки заказа.
     * Используется при смене клиента.
     */
    function loadClientSelectsForCard(card, clientId) {
        const leSelect = card.querySelector('.list-orders-le-select');
        const cpSelect = card.querySelector('.list-orders-cp-select');
        
        // Если клиент убран (пустая строка), очищаем селекты
        if (!clientId) {
            if (leSelect) leSelect.innerHTML = '<option value="">— Юрлицо —</option>';
            if (cpSelect) cpSelect.innerHTML = '<option value="">— Сотрудник —</option>';
            return;
        }

        // ===== СБРОС ФЛАГОВ «УЖЕ АВТОСОХРАНЯЛИ» =====
        // При смене клиента у него свои «основные» юрлицо и сотрудник,
        // поэтому автосохранение должно отработать заново для нового клиента.
        // Без сброса populateSelect() увидел бы старые флаги для этого заказа
        // и не сохранил бы новых «основных» — селекты остались бы визуально
        // выбраны, но в БД ссылки не обновились бы.
        //
        // Сбрасываем только флаги ЭТОГО заказа — флаги остальных заказов
        // не трогаем, чтобы не спровоцировать повторные автосохранения там.
        const cardOrderId = card.dataset.orderId;
        if (cardOrderId) {
            autoSavedClientFields.delete(cardOrderId + ':legal_entity');
            autoSavedClientFields.delete(cardOrderId + ':contact_person');
        }

        // Обновляем data-атрибуты в селектах
        if (leSelect) leSelect.dataset.clientId = clientId;
        if (cpSelect) cpSelect.dataset.clientId = clientId;

        // Делаем запрос на сервер за новыми данными
        fetch('/orders/api/client-details/' + clientId + '/')
            .then(r => r.json())
            .then(data => {
                if (!data.success) return;
                
                if (leSelect) {
                    // Сбрасываем текущий выбор, чтобы сработал автовыбор
                    // «основного» юрлица НОВОГО клиента.
                    // populateSelect() увидит пустой currentId, найдёт нового
                    // «основного» (is_primary=true), выставит его и запустит
                    // одноразовое автосохранение (флаг сброшен выше).
                    leSelect.dataset.currentId = '';
                    populateSelect(leSelect, data.legal_entities, '— Юрлицо —');
                }
                if (cpSelect) {
                    // То же для сотрудника.
                    cpSelect.dataset.currentId = '';
                    populateSelect(cpSelect, data.contact_persons, '— Сотрудник —');
                }
            })
            .catch(err => console.error('Ошибка загрузки данных клиента:', err));
    }

    // ========================================================================
    // 15. УМНОЕ РЕДАКТИРОВАНИЕ И КЛОНИРОВАНИЕ ИЗДЕЛИЙ
    // ========================================================================
    // Что здесь:
    //   • Кнопка «Редактировать» на карточке изделия — размораживает
    //     изделие в просчёт и редиректит на /proschety/.
    //   • Контекстное меню (правый клик + долгий тап на мобильных)
    //     с пунктом «Копировать изделие».
    //   • Модалка выбора заказа для копирования.
    //   • POST-запрос на клонирование.
    //
    // Всё — на делегированных обработчиках document, чтобы переживать
    // перерисовку tbody через refreshTable().

    // --- Глобальное состояние контекстного меню ---
    let contextMenuEl = null;         // DOM-элемент меню (создаётся один раз)
    let contextMenuProductId = null;  // ID изделия, к которому привязано меню

    // --- Глобальное состояние модалки клонирования ---
    let cloneModalEl = null;          // Затемняющий оверлей модалки (один раз)
    let pendingCloneProductId = null; // ID изделия, которое копируем
    let cloneOrdersCache = null;      // Кэш списка заказов (загружается один раз)

    // --- Глобальное состояние долгого тапа ---
    let longTapTimer = null;          // Таймер долгого тапа
    let longTapStartX = 0;            // X точки нажатия (для проверки сдвига)
    let longTapStartY = 0;            // Y точки нажатия
    let longTapProductItem = null;    // Карточка изделия, на которой держим палец
    let longTapTriggered = false;     // Сработал ли долгий тап (для подавления клика)

    /**
     * Инициализация всей «умной» функциональности изделий.
     * Вызывается один раз при DOMContentLoaded.
     *
     * Что делает:
     *   1. Создаёт DOM-элементы меню и модалки (программно — так проще,
     *      чем править шаблоны).
     *   2. Навешивает делегированные обработчики.
     *   3. Настраивает долгий тап для тач-устройств.
     */
    function initProductActions() {
        // Создаём меню и модалку (добавляются в body, скрыты по умолчанию).
        createContextMenu();
        createCloneModal();

        // Делегированные обработчики кликов.
        // «Редактировать» — по кнопке-карандашу на карточке изделия.
        document.addEventListener('click', handleProductEditClick);
        // Контекстное меню — правый клик на карточке изделия.
        document.addEventListener('contextmenu', handleProductContextMenu);
        // Клик по пункту контекстного меню.
        document.addEventListener('click', handleContextMenuAction);
        // Клик вне меню — скрыть меню.
        document.addEventListener('click', closeContextMenuOnOutsideClick);
        // Esc — скрыть меню.
        document.addEventListener('keydown', handleContextMenuEscape);

        // Обработчики модалки клонирования.
        const cancelBtn = document.getElementById('list-orders-clone-cancel');
        if (cancelBtn) cancelBtn.addEventListener('click', closeCloneModal);

        const confirmBtn = document.getElementById('list-orders-clone-confirm');
        if (confirmBtn) confirmBtn.addEventListener('click', handleCloneConfirm);

        if (cloneModalEl) {
            // Клик по оверлею (не по карточке) — закрыть.
            cloneModalEl.addEventListener('click', function (e) {
                if (e.target === cloneModalEl) closeCloneModal();
            });
        }

        // Долгий тап на тач-устройствах.
        initLongTap();
    }

    /**
     * Создаёт DOM-элемент контекстного меню и добавляет его в body.
     * Меню скрыто по умолчанию (display: none).
     *
     * Содержит два пункта:
     *   • «Копировать изделие» — data-action="copy"
     *   • «Редактировать»      — data-action="edit"
     *
     * Один экземпляр на всю страницу, переиспользуется для всех карточек.
     */
    function createContextMenu() {
        // Не создавать повторно.
        if (contextMenuEl) return;

        // Создаём контейнер меню.
        contextMenuEl = document.createElement('div');
        contextMenuEl.className = 'list-orders-context-menu';
        contextMenuEl.id = 'list-orders-context-menu';
        contextMenuEl.style.display = 'none';

        // Пункт «Копировать изделие».
        // textContent, а не innerHTML — защита от XSS (хотя здесь текст
        // статический, привычка полезна для будущего расширения).
        const copyBtn = document.createElement('button');
        copyBtn.type = 'button';
        copyBtn.className = 'list-orders-context-menu-item';
        copyBtn.dataset.action = 'copy';
        copyBtn.textContent = 'Копировать изделие';
        contextMenuEl.appendChild(copyBtn);

        // Пункт «Редактировать».
        const editBtn = document.createElement('button');
        editBtn.type = 'button';
        editBtn.className = 'list-orders-context-menu-item';
        editBtn.dataset.action = 'edit';
        editBtn.textContent = 'Редактировать';
        contextMenuEl.appendChild(editBtn);

        // Добавляем в body.
        document.body.appendChild(contextMenuEl);
    }

    /**
     * Создаёт DOM-элемент модалки выбора заказа для копирования.
     * По структуре — как модалка подтверждения удаления (переиспользуем
     * стили .list-orders-confirm-overlay / .list-orders-confirm), но
     * добавлен <select> для выбора заказа.
     */
    function createCloneModal() {
        // Не создавать повторно.
        if (cloneModalEl) return;

        // Оверлей (затемнение).
        cloneModalEl = document.createElement('div');
        cloneModalEl.className = 'list-orders-confirm-overlay';
        cloneModalEl.id = 'list-orders-clone-overlay';
        cloneModalEl.style.display = 'none';

        // Карточка модалки.
        const modal = document.createElement('div');
        // Немного шире обычной (340px → 380px) — под select.
        modal.className = 'list-orders-confirm';
        modal.style.maxWidth = '380px';
        cloneModalEl.appendChild(modal);

        // Заголовок.
        const title = document.createElement('div');
        title.className = 'list-orders-confirm-title';
        title.textContent = 'Скопировать изделие';
        modal.appendChild(title);

        // Пояснительный текст.
        const text = document.createElement('div');
        text.className = 'list-orders-confirm-text';
        text.textContent = 'Выберите заказ, в который скопировать изделие:';
        modal.appendChild(text);

        // Селект заказов.
        const select = document.createElement('select');
        select.className = 'list-orders-clone-select';
        select.id = 'list-orders-clone-select';
        // Опция-заглушка, пока список не загружен.
        const placeholder = document.createElement('option');
        placeholder.value = '';
        placeholder.textContent = '— Загрузка —';
        select.appendChild(placeholder);
        modal.appendChild(select);

        // Кнопки.
        const actions = document.createElement('div');
        actions.className = 'list-orders-confirm-actions';
        actions.style.marginTop = '0.85rem';

        const cancelBtn = document.createElement('button');
        cancelBtn.type = 'button';
        cancelBtn.className = 'list-orders-confirm-btn list-orders-confirm-btn-no';
        cancelBtn.id = 'list-orders-clone-cancel';
        cancelBtn.textContent = 'Отмена';
        actions.appendChild(cancelBtn);

        const confirmBtn = document.createElement('button');
        confirmBtn.type = 'button';
        // Переиспользуем зелёную стилизацию кнопки «Удалить» — но здесь
        // это позитивное действие, поэтому добавим класс-модификатор
        // list-orders-confirm-btn--ok (см. CSS).
        confirmBtn.className = 'list-orders-confirm-btn list-orders-confirm-btn-yes list-orders-confirm-btn--ok';
        confirmBtn.id = 'list-orders-clone-confirm';
        confirmBtn.textContent = 'Скопировать';
        actions.appendChild(confirmBtn);

        modal.appendChild(actions);

        // Добавляем в body.
        document.body.appendChild(cloneModalEl);
    }

    // ------------------------------------------------------------------
    // 15.1. Кнопка «Редактировать» на карточке изделия.
    // ------------------------------------------------------------------

    /**
     * Обработчик клика по кнопке «Редактировать» (.list-orders-product-edit-btn).
     *
     * Логика:
     *   1. Найти кнопку, взять product_id из data-product-id.
     *   2. POST /orders/api/unfreeze-product/ с {product_id, return_to}.
     *   3. Получить {proschet_id, return_to}.
     *   4. Редирект на /proschety/?proschet_id=X&edit_product_id=Y&return_to=Z.
     *
     * return_to — текущий путь + query (window.location.pathname + search).
     * Это позволяет вернуть пользователя именно туда, откуда он пришёл
     * (в /orders/ с открытой карточкой или в /orders/45/).
     */
    function handleProductEditClick(event) {
        // Ищем кнопку «Редактировать».
        const btn = event.target.closest('.list-orders-product-edit-btn');
        if (!btn) return;

        // Останавливаем всплытие — клик не должен сворачивать карточку
        // или открывать контекстное меню.
        event.stopPropagation();

        const productId = btn.dataset.productId;
        if (!productId) return;

        // Сохраняем исходный текст — на случай ошибки.
        const originalText = btn.textContent;

        // Блокируем кнопку от повторного клика.
        btn.disabled = true;
        btn.textContent = '…';

        // Определяем, куда вернуться после сохранения.
        // На странице /orders/ ID заказа берём из DOM (карточки заказа,
        // в которой лежит изделие). Это нужно, чтобы:
        //   • после сохранения пользователь вернулся в /orders/
        //     с автораскрытием нужной карточки (?expanded_order=NN);
        //   • плашка на /proschety/ смогла показать номер заказа
        //     («Вы редактируете изделие из заказа ORD-45»).
        // Для страницы /orders/<id>/ (карточка заказа) этот код не
        // исполняется — там работает detail.js, где ID уже в пути.
        const currentOrderId = getCurrentOrderIdFromDOM(productId);
        const returnTo = currentOrderId
            ? '/orders/?expanded_order=' + currentOrderId
            : (window.location.pathname + window.location.search);

        // Отправляем запрос на разморозку.
        fetch('/orders/api/unfreeze-product/', {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json',
                'X-Requested-With': 'XMLHttpRequest',
                'X-CSRFToken': getCsrfToken()
            },
            body: JSON.stringify({
                product_id: productId,
                return_to: returnTo
            })
        })
        .then(function (r) { return r.json(); })
        .then(function (data) {
            if (data.success) {
                // Собираем URL страницы /proschety/.
                // encodeURIComponent — чтобы ? и = в return_to не сломали URL.
                const url = '/proschety/?proschet_id=' + encodeURIComponent(data.proschet_id) +
                            '&edit_product_id=' + encodeURIComponent(productId) +
                            '&return_to=' + encodeURIComponent(data.return_to);
                window.location.href = url;
            } else {
                // Ошибка от сервера — разблокируем кнопку и показываем тост.
                btn.disabled = false;
                btn.textContent = originalText;
                showNotification(data.error || 'Ошибка редактирования', 'error');
            }
        })
        .catch(function (err) {
            console.error(err);
            btn.disabled = false;
            btn.textContent = originalText;
            showNotification('Ошибка сети при редактировании', 'error');
        });
    }

    // ------------------------------------------------------------------
    // 15.2. Контекстное меню (правый клик + долгий тап).
    // ------------------------------------------------------------------

    /**
     * Обработчик правого клика на карточке изделия.
     *
     * Находим ближайший .list-orders-product-item, берём product_id
     * из data-product-id. Показываем меню в точке курсора.
     */
    function handleProductContextMenu(event) {
        const productItem = event.target.closest('.list-orders-product-item');
        if (!productItem) return;

        // Предотвращаем стандартное меню браузера.
        event.preventDefault();
        event.stopPropagation();

        const productId = productItem.dataset.productId;
        if (!productId) return;

        // Запоминаем, к какому изделию привязано меню.
        contextMenuProductId = productId;

        // Показываем меню в точке курсора.
        showContextMenuAt(event.clientX, event.clientY);
    }

    /**
     * Показывает контекстное меню в указанных координатах.
     * Координаты корректируются, чтобы меню не выходило за пределы экрана.
     */
    function showContextMenuAt(x, y) {
        if (!contextMenuEl) return;

        // Сначала показываем, чтобы браузер посчитал размеры.
        contextMenuEl.style.display = 'block';
        contextMenuEl.style.left = x + 'px';
        contextMenuEl.style.top  = y + 'px';

        // Замеряем размеры меню.
        const rect = contextMenuEl.getBoundingClientRect();
        const vw = window.innerWidth;
        const vh = window.innerHeight;

        // Если меню выходит за правый край — сдвигаем влево.
        if (rect.right > vw - 8) {
            contextMenuEl.style.left = (x - rect.width) + 'px';
        }
        // Если выходит за нижний край — сдвигаем вверх.
        if (rect.bottom > vh - 8) {
            contextMenuEl.style.top = (y - rect.height) + 'px';
        }
    }

    /**
     * Скрывает контекстное меню и сбрасывает привязку к изделию.
     */
    function hideContextMenu() {
        if (!contextMenuEl) return;
        contextMenuEl.style.display = 'none';
        contextMenuProductId = null;
    }

    /**
     * Клик по пункту контекстного меню.
     * В зависимости от data-action выполняем действие.
     */
    function handleContextMenuAction(event) {
        const item = event.target.closest('.list-orders-context-menu-item');
        if (!item) return;
        // Клик по пункту — не считаем как «клик вне меню».
        event.stopPropagation();

        const action = item.dataset.action;
        const productId = contextMenuProductId;

        // Меню больше не нужно — сразу скрываем.
        hideContextMenu();

        if (!productId) return;

        if (action === 'copy') {
            openCloneModal(productId);
        } else if (action === 'edit') {
            // Эмулируем клик по кнопке «Редактировать» —
            // но проще вызвать функцию напрямую, передав фейковый
            // target. Сделаем через прямой запрос (как в
            // handleProductEditClick), чтобы не плодить кнопок.
            unfreezeProductAndRedirect(productId);
        }
    }

    /**
     * Скрывает меню при клике вне него.
     * Вызывается на каждый клик по документу — очень дёшево.
     */
    function closeContextMenuOnOutsideClick(event) {
        if (!contextMenuEl) return;
        if (contextMenuEl.style.display === 'none') return;
        // Клик по самому меню (или его пунктам) — не закрываем.
        // Пункты обрабатываются в handleContextMenuAction (там hide).
        if (event.target.closest('#list-orders-context-menu')) return;
        hideContextMenu();
    }

    /**
     * Скрывает меню по Escape.
     */
    function handleContextMenuEscape(event) {
        if (event.key !== 'Escape') return;
        hideContextMenu();
    }

    /**
     * Программная разморозка изделия и редирект (для пункта «Редактировать»
     * в контекстном меню). Дублирует логику handleProductEditClick,
     * но без привязки к DOM-кнопке.
     */
    function unfreezeProductAndRedirect(productId) {
        // См. комментарий в handleProductEditClick — та же логика:
        // ID заказа берём из DOM, чтобы после сохранения вернуться
        // в /orders/?expanded_order=NN и показать номер в плашке.
        const currentOrderId = getCurrentOrderIdFromDOM(productId);
        const returnTo = currentOrderId
            ? '/orders/?expanded_order=' + currentOrderId
            : (window.location.pathname + window.location.search);

        fetch('/orders/api/unfreeze-product/', {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json',
                'X-Requested-With': 'XMLHttpRequest',
                'X-CSRFToken': getCsrfToken()
            },
            body: JSON.stringify({
                product_id: productId,
                return_to: returnTo
            })
        })
        .then(function (r) { return r.json(); })
        .then(function (data) {
            if (data.success) {
                const url = '/proschety/?proschet_id=' + encodeURIComponent(data.proschet_id) +
                            '&edit_product_id=' + encodeURIComponent(productId) +
                            '&return_to=' + encodeURIComponent(data.return_to);
                window.location.href = url;
            } else {
                showNotification(data.error || 'Ошибка редактирования', 'error');
            }
        })
        .catch(function (err) {
            console.error(err);
            showNotification('Ошибка сети при редактировании', 'error');
        });
    }

    // ------------------------------------------------------------------
    // 15.3. Долгий тап (мобильные).
    // ------------------------------------------------------------------

    /**
     * Настраивает долгий тап на карточках изделий.
     *
     * Логика:
     *   • touchstart на .list-orders-product-item → запускаем таймер на 600 мс;
     *   • touchmove (сдвиг >10px) → отменяем таймер (это скролл, не тап);
     *   • по истечении 600 мс → показываем контекстное меню в точке нажатия,
     *     запоминаем, что «долгий тап сработал» (чтобы touchend не вызвал клик);
     *   • touchend → если таймер ещё жив, отменяем; если сработал долгий
     *     тап — preventDefault.
     */
    function initLongTap() {
        // Начало тапа.
        document.addEventListener('touchstart', function (e) {
            const productItem = e.target.closest('.list-orders-product-item');
            if (!productItem) return;
            if (e.touches.length !== 1) return; // мультитач игнорируем

            const productId = productItem.dataset.productId;
            if (!productId) return;

            // Запоминаем точку и контекст.
            longTapStartX = e.touches[0].clientX;
            longTapStartY = e.touches[0].clientY;
            longTapProductItem = productItem;
            longTapTriggered = false;

            // Запускаем таймер.
            longTapTimer = setTimeout(function () {
                longTapTimer = null;
                longTapTriggered = true;

                // Показываем меню.
                contextMenuProductId = productId;
                showContextMenuAt(longTapStartX, longTapStartY);
            }, 600);
        }, { passive: true });

        // Движение пальца — если сдвиг большой, отменяем тап.
        document.addEventListener('touchmove', function (e) {
            if (!longTapTimer) return;
            if (e.touches.length !== 1) return;

            const dx = Math.abs(e.touches[0].clientX - longTapStartX);
            const dy = Math.abs(e.touches[0].clientY - longTapStartY);
            if (dx > 10 || dy > 10) {
                clearTimeout(longTapTimer);
                longTapTimer = null;
            }
        }, { passive: true });

        // Отпускание пальца.
        document.addEventListener('touchend', function (e) {
            // Если таймер ещё жив — отменяем (тап был короткий).
            if (longTapTimer) {
                clearTimeout(longTapTimer);
                longTapTimer = null;
            }
            // Если сработал долгий тап — подавляем обычный клик.
            if (longTapTriggered) {
                e.preventDefault();
                longTapTriggered = false;
            }
            longTapProductItem = null;
        });
    }

    // ------------------------------------------------------------------
    // 15.4. Модалка клонирования.
    // ------------------------------------------------------------------

    /**
     * Открывает модалку копирования для указанного изделия.
     * Загружает список заказов (из кэша или с сервера), заполняет select.
     */
    function openCloneModal(productId) {
        if (!cloneModalEl) return;

        pendingCloneProductId = productId;
        cloneModalEl.style.display = 'flex';

        // Загружаем список заказов (с кэшем).
        loadOrdersForClone().then(function (orders) {
            const select = document.getElementById('list-orders-clone-select');
            if (!select) return;

            // Очищаем.
            select.innerHTML = '';

            // Опция-заглушка на случай, если заказов нет.
            // Но заказ хотя бы один есть — тот, в котором мы находимся.
            if (!orders || orders.length === 0) {
                const opt = document.createElement('option');
                opt.value = '';
                opt.textContent = '— Нет активных заказов —';
                select.appendChild(opt);
                return;
            }

            // Запоминаем ID текущего заказа (тот, в котором карточка)
            // — чтобы поставить его первым и подписать «(этот заказ)».
            const currentOrderId = getCurrentOrderIdFromDOM(pendingCloneProductId);

            // Сортируем: текущий заказ — первым.
            const sorted = orders.slice().sort(function (a, b) {
                if (String(a.id) === String(currentOrderId)) return -1;
                if (String(b.id) === String(currentOrderId)) return 1;
                return 0;
            });

            // Заполняем select.
            sorted.forEach(function (o) {
                const opt = document.createElement('option');
                opt.value = String(o.id);
                const isCurrent = String(o.id) === String(currentOrderId);
                opt.textContent = o.number + ' — ' + (o.client_name || 'без клиента') +
                                  (isCurrent ? ' (этот заказ)' : '');
                // Текущий заказ — выбран по умолчанию.
                if (isCurrent) opt.selected = true;
                select.appendChild(opt);
            });
        }).catch(function (err) {
            console.error(err);
            showNotification('Не удалось загрузить заказы', 'error');
        });
    }

    /**
     * Возвращает ID заказа, в котором находится изделие (по DOM).
     * Нужно, чтобы в модалке клонирования подсветить текущий заказ.
     *
     * Ищем карточку заказа, в которой лежит .list-orders-product-item
     * с указанным product_id, и читаем data-order-id.
     */
    function getCurrentOrderIdFromDOM(productId) {
        // Ищем все карточки изделий с нужным product_id.
        const items = document.querySelectorAll(
            '.list-orders-product-item[data-product-id="' + productId + '"]'
        );
        for (let i = 0; i < items.length; i++) {
            const card = items[i].closest('.list-orders-card');
            if (card && card.dataset.orderId) {
                return card.dataset.orderId;
            }
        }
        return null;
    }

    /**
     * Загружает список активных заказов. Кэширует результат.
     * Возвращает Promise<Array>.
     */
    function loadOrdersForClone() {
        // Если в кэше есть — возвращаем его.
        if (cloneOrdersCache) {
            return Promise.resolve(cloneOrdersCache);
        }

        return fetch('/orders/api/all-orders/', {
            method: 'GET',
            headers: { 'X-Requested-With': 'XMLHttpRequest' }
        })
        .then(function (r) { return r.json(); })
        .then(function (data) {
            if (data.success && Array.isArray(data.orders)) {
                cloneOrdersCache = data.orders;
                return data.orders;
            }
            return [];
        });
    }

    /**
     * Сбрасывает кэш списка заказов.
     * Вызывается после создания/удаления заказа (через refreshTable),
     * чтобы при следующем копировании был свежий список.
     */
    function resetCloneOrdersCache() {
        cloneOrdersCache = null;
    }

    /**
     * Закрывает модалку копирования.
     */
    function closeCloneModal() {
        if (!cloneModalEl) return;
        cloneModalEl.style.display = 'none';
        pendingCloneProductId = null;

        // Сбрасываем состояние кнопки — на случай, если она была disabled.
        const confirmBtn = document.getElementById('list-orders-clone-confirm');
        if (confirmBtn) {
            confirmBtn.disabled = false;
            confirmBtn.textContent = 'Скопировать';
        }
    }

    /**
     * Обработчик кнопки «Скопировать» в модалке.
     * Отправляет POST /orders/api/clone-product/ с {product_id, target_order_id}.
     */
    function handleCloneConfirm() {
        if (!pendingCloneProductId) return;

        const select = document.getElementById('list-orders-clone-select');
        if (!select) return;
        const targetOrderId = select.value;
        if (!targetOrderId) {
            showNotification('Выберите заказ', 'warning');
            return;
        }

        const confirmBtn = document.getElementById('list-orders-clone-confirm');
        if (confirmBtn) {
            confirmBtn.disabled = true;
            confirmBtn.textContent = 'Копирование…';
        }

        fetch('/orders/api/clone-product/', {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json',
                'X-Requested-With': 'XMLHttpRequest',
                'X-CSRFToken': getCsrfToken()
            },
            body: JSON.stringify({
                product_id: pendingCloneProductId,
                target_order_id: targetOrderId
            })
        })
        .then(function (r) { return r.json(); })
        .then(function (data) {
            if (data.success) {
                // Если цена клона отличается от цены оригинала —
                // показываем разницу. Это бывает в двух случаях:
                //   • копирование в заказ другого клиента (разные скидки);
                //   • пересчёт цен по актуальным справочникам
                //     (изменились прайсы принтеров, бумаги и т.п.).
                // Если цены равны — просто «Изделие скопировано».
                if (data.price_changed) {
                    const oldP = parseFloat(data.old_price).toFixed(2);
                    const newP = parseFloat(data.new_price).toFixed(2);
                    showNotification(
                        'Скопировано в ' + data.order_number +
                        '. Цена изменилась: было ' + oldP +
                        ' ₽, стало ' + newP + ' ₽',
                        'success'
                    );
                } else {
                    showNotification('Изделие скопировано в ' + data.order_number, 'success');
                }
                closeCloneModal();
                // Сбрасываем кэш — список заказов мог измениться
                // (например, добавилось изделие в другой заказ, поменялись
                // products_count, total_price).
                resetCloneOrdersCache();
                return refreshTable();
            } else {
                showNotification(data.error || 'Ошибка копирования', 'error');
                if (confirmBtn) {
                    confirmBtn.disabled = false;
                    confirmBtn.textContent = 'Скопировать';
                }
            }
        })
        .catch(function (err) {
            console.error(err);
            showNotification('Ошибка сети при копировании', 'error');
            if (confirmBtn) {
                confirmBtn.disabled = false;
                confirmBtn.textContent = 'Скопировать';
            }
        });
    }

    // ========================================================================
    // 16. ПЛАШКИ «ДОСТАВКА НА СЕГОДНЯ»
    // ========================================================================

    /**
     * Запрашивает у сервера список заказов с доставкой на сегодня
     * и перерисовывает плашки в левом верхнем углу.
     *
     * Вызывается:
     *   • при загрузке страницы (DOMContentLoaded);
     *   • при каждом WebSocket-событии order_event (чужая сессия
     *     что-то изменила — плашки могли устареть).
     *
     * Параллельные запросы не запускаются: если предыдущий ещё идёт —
     * просто выходим (флаг deliveryTodayFetching). Это защита от серии
     * быстрых WS-событий.
     */
    function refreshDeliveryToday() {
        if (!deliveryTodayContainer) return;
        if (deliveryTodayFetching) return;

        deliveryTodayFetching = true;

        fetch('/orders/api/orders-delivery-today/', {
            method: 'GET',
            headers: { 'X-Requested-With': 'XMLHttpRequest' }
        })
        .then(function (r) { return r.json(); })
        .then(function (data) {
            if (!data || !data.success) return;
            renderDeliveryToday(data.today_orders || [], data.upcoming_orders || [], data.next_working_date, data.today_str);
        })
        .catch(function (err) {
            // Тихо — плашки не критичны, при следующем WS-событии попробуем снова.
            console.warn('Не удалось обновить список доставок на сегодня:', err);
        })
        .finally(function () {
            deliveryTodayFetching = false;
        });
    }

    /**
     * Раскрывает карточку заказа с указанным ID и плавно прокручивает к ней.
     * Не перезагружает страницу — работает на текущей странице.
     *
     * Если карточки с таким ID нет в DOM (например, она скрыта фильтром
     * поиска или заказ не отрисован из-за пагинации) — молча выходим.
     * В этом случае можно было бы сделать fallback через перезагрузку,
     * но пока считаем, что карточка на странице есть.
     */
    function focusOrderOnPage(orderId) {
        if (!tableBody || !orderId) return;

        const card = tableBody.querySelector('.list-orders-card[data-order-id="' + orderId + '"]');
        if (!card) {
            // Карточка не найдена (возможно, скрыта фильтром или не загружена).
            // Fallback — перезагрузка (как было раньше).
            window.location.href = '/orders/?expanded_order=' + encodeURIComponent(orderId);
            return;
        }

        // Сворачиваем все остальные открытые карточки.
        tableBody.querySelectorAll('.list-orders-card.is-expanded').forEach(function (c) {
            if (c !== card) c.classList.remove('is-expanded');
        });

        // Раскрываем нужную.
        card.classList.add('is-expanded');

        // Плавно прокручиваем к ней.
        card.scrollIntoView({ behavior: 'smooth', block: 'center' });
    }

    /**
     * Рисует плашки по списку заказов.
     *
     * Для каждого заказа — отдельный <div> с номером и клиентом.
     * Клик по плашке → переход на /orders/?expanded_order=<id>
     * (карточка заказа автоматически раскрывается — это уже реализовано
     * в DOMContentLoaded по параметру expanded_order).
     *
     * @param {Array} orders — [{id, number, client_name}, ...]
     */
    function renderDeliveryToday(todayOrders, upcomingOrders, nextWorkingDate, todayStr) {
        if (!deliveryTodayContainer) return;

        if ((!todayOrders || todayOrders.length === 0) && (!upcomingOrders || upcomingOrders.length === 0)) {
            deliveryTodayContainer.innerHTML = '';
            return;
        }

        let wrapper = deliveryTodayContainer.querySelector('.orders-delivery-today-wrapper');
        let list;

        if (!wrapper) {
            wrapper = document.createElement('div');
            wrapper.className = 'orders-delivery-today-wrapper';
            const title = document.createElement('div');
            title.className = 'orders-delivery-today-title';
            wrapper.appendChild(title);
            list = document.createElement('div');
            list.className = 'orders-delivery-today-list';
            wrapper.appendChild(list);
            deliveryTodayContainer.appendChild(wrapper);
        } else {
            list = wrapper.querySelector('.orders-delivery-today-list');
            list.innerHTML = '';
        }

        const titleEl = wrapper.querySelector('.orders-delivery-today-title');
        if (titleEl) {
            const today = new Date();
            const day = String(today.getDate()).padStart(2, '0');
            const month = String(today.getMonth() + 1).padStart(2, '0');
            titleEl.textContent = 'Доставить сегодня ' + day + '.' + month;
        }

        // Вспомогательная функция для создания квадратика курьера
        function createCourierIndicator(orderData, isNext) {
            const indicator = document.createElement('span');
            indicator.className = 'orders-delivery-courier-indicator';
            if (isNext) indicator.classList.add('orders-delivery-courier-indicator--next');
            if (orderData.is_courier_ordered) indicator.classList.add('is-active');
            
            indicator.title = 'Двойной клик: отметить, что курьер заказан';

            // Блокируем одиночный клик, чтобы не срабатывал переход на заказ
            indicator.addEventListener('click', function(e) {
                e.stopPropagation();
            });

            // Двойной клик для смены статуса
            indicator.addEventListener('dblclick', function(e) {
                e.stopPropagation();
                const isNowOrdered = !indicator.classList.contains('is-active');
                
                // Оптимистично меняем UI сразу
                if (isNowOrdered) {
                    indicator.classList.add('is-active');
                } else {
                    indicator.classList.remove('is-active');
                }

                // Отправляем на сервер
                const fd = new FormData();
                fd.append('field_name', 'is_courier_ordered');
                fd.append('field_value', isNowOrdered ? 'true' : 'false');

                fetch('/orders/api/order/' + orderData.id + '/update-field/', {
                    method: 'POST',
                    body: fd,
                    headers: {
                        'X-Requested-With': 'XMLHttpRequest',
                        'X-CSRFToken': getCsrfToken()
                    }
                })
                .then(r => r.json())
                .then(data => {
                    if (!data.success) {
                        // Если ошибка — откатываем UI обратно
                        if (isNowOrdered) indicator.classList.remove('is-active');
                        else indicator.classList.add('is-active');
                        showNotification('Ошибка сохранения статуса курьера', 'error');
                    }
                })
                .catch(err => {
                    console.error(err);
                    // Откат при ошибке сети
                    if (isNowOrdered) indicator.classList.remove('is-active');
                    else indicator.classList.add('is-active');
                    showNotification('Ошибка сети', 'error');
                });
            });

            return indicator;
        }

        // --- 1. Сегодня ---
        if (todayOrders && todayOrders.length > 0) {
            todayOrders.forEach(function (o) {
                const item = document.createElement('div');
                item.className = 'orders-delivery-today-item';
                item.title = 'Перейти к заказу ' + o.number;

                const textContainer = document.createElement('div');
                textContainer.className = 'orders-delivery-today-text';

                const numberEl = document.createElement('span');
                numberEl.className = 'orders-delivery-number';
                let numText = o.number || '';
                if (o.delivery_date && o.delivery_date !== todayStr) {
                    numText += ' (' + o.delivery_date + ')';
                }
                numberEl.textContent = numText;
                textContainer.appendChild(numberEl);

                if (o.client_name) {
                    const sep = document.createElement('span');
                    sep.className = 'orders-delivery-sep';
                    sep.textContent = ' — ';
                    textContainer.appendChild(sep);
                    const clientEl = document.createElement('span');
                    clientEl.className = 'orders-delivery-client';
                    clientEl.textContent = o.client_name;
                    textContainer.appendChild(clientEl);
                }
                item.appendChild(textContainer);

                // Добавляем квадратик курьера
                item.appendChild(createCourierIndicator(o, false));

                item.addEventListener('click', function () {
                    focusOrderOnPage(o.id);
                });
                list.appendChild(item);
            });
        }

        // --- 2. Будущее ---
        if (upcomingOrders && upcomingOrders.length > 0) {
            const nextLabel = document.createElement('div');
            nextLabel.className = 'orders-delivery-today-next-label';
            nextLabel.textContent = 'далее: ' + nextWorkingDate;
            list.appendChild(nextLabel);

            upcomingOrders.forEach(function (o) {
                const item = document.createElement('div');
                item.className = 'orders-delivery-today-item orders-delivery-today-item--next';
                item.title = 'Перейти к заказу ' + o.number;

                const textContainer = document.createElement('div');
                textContainer.className = 'orders-delivery-today-text';

                const numberEl = document.createElement('span');
                numberEl.className = 'orders-delivery-number';
                let numText = o.number || '';
                if (o.delivery_date && o.delivery_date !== nextWorkingDate) {
                    numText += ' (' + o.delivery_date + ')';
                }
                numberEl.textContent = numText;
                textContainer.appendChild(numberEl);

                if (o.client_name) {
                    const sep = document.createElement('span');
                    sep.className = 'orders-delivery-sep';
                    sep.textContent = ' — ';
                    textContainer.appendChild(sep);
                    const clientEl = document.createElement('span');
                    clientEl.className = 'orders-delivery-client';
                    clientEl.textContent = o.client_name;
                    textContainer.appendChild(clientEl);
                }
                item.appendChild(textContainer);

                // Добавляем квадратик курьера (серый)
                item.appendChild(createCourierIndicator(o, true));

                item.addEventListener('click', function () {
                    focusOrderOnPage(o.id);
                });
                list.appendChild(item);
            });
        }
    }

    // ========================================================================
    // 17. РАСКРЫТИЕ КАРТОЧЕК ИЗДЕЛИЙ
    // ========================================================================

    // Обработчик клика по тумблерам «Кратко» / «Подробно» (делегирование).
    // Шапка изделия больше не раскрывает карточку — только эти два блока.
    document.addEventListener('click', function(e) {
        const toggle = e.target.closest('.list-orders-product-accordion-toggle');
        if (!toggle) return;

        const section = toggle.closest('.list-orders-product-accordion');
        const productItem = toggle.closest('.list-orders-product-item');
        if (!section || !productItem) return;

        const willOpen = !section.classList.contains('is-open');

        // Аккордеон: одновременно открыт только один блок в карточке изделия.
        productItem.querySelectorAll('.list-orders-product-accordion.is-open').forEach(function(other) {
            if (other !== section) other.classList.remove('is-open');
        });

        section.classList.toggle('is-open', willOpen);

        if (willOpen) {
            // «Кратко» — статичный текст, грузить нечего.
            if (!section.classList.contains('list-orders-product-accordion--details')) return;

            const expandedBlock = productItem.querySelector('.list-orders-product-expanded');
            if (!expandedBlock) return;

            // Если данные еще не загружены — загружаем
            if (!expandedBlock.dataset.loaded) {
                const productId = productItem.dataset.productId;
                expandedBlock.innerHTML = '<div style="font-size:0.8rem; color:#888; font-style:italic;">Загрузка...</div>';
                
                fetch('/orders/api/product/' + productId + '/details/', {
                    method: 'GET',
                    headers: { 'X-Requested-With': 'XMLHttpRequest' }
                })
                .then(r => r.json())
                .then(data => {
                    if (data.success && data.product && data.product.components) {
                        let html = '';
                        data.product.components.forEach((comp, idx) => {
                            // Извлекаем размеры и вылеты (приоритет — многостраничному режиму)
                            let width = '—', height = '—', vyleta = '—';
                            let fitColumns = '—', fitRows = '—', fitTotal = '—';
                            let mpDetailsHtml = '';
                            
                            if (comp.multipage) {
                                width = comp.multipage.finished_width;
                                height = comp.multipage.finished_height;
                                vyleta = comp.multipage.vyleta;
                                const multipageFit = calculateOrderMultipageFit(comp);
                                if (multipageFit) {
                                    fitColumns = multipageFit.fitH;
                                    fitRows = multipageFit.fitV;
                                    fitTotal = multipageFit.fitTotal;
                                } else {
                                    fitColumns = comp.multipage.fit_horizontal;
                                    fitRows = comp.multipage.fit_vertical;
                                    fitTotal = comp.multipage.fit_total;
                                }
                                const bookOrient = comp.multipage.booklet_orientation === 'portrait' ? 'Портретная' : 'Альбомная';
                                mpDetailsHtml = `
                                    <div class="proschet-inline-field">
                                        <span class="proschet-inline-field-label">Страниц:</span>
                                        <span class="order-field-value">${comp.multipage.total_pages}</span>
                                    </div>
                                    <div class="proschet-inline-field">
                                        <span class="proschet-inline-field-label">Скрепление:</span>
                                        <span class="order-field-locked">${comp.multipage.binding_name || '—'}</span>
                                    </div>
                                    <div class="proschet-inline-field">
                                        <span class="proschet-inline-field-label">Ориентация:</span>
                                        <span class="order-field-locked">${bookOrient}</span>
                                    </div>
                                `;
                            } else if (comp.vichisliniya) {
                                width = comp.vichisliniya.item_width;
                                height = comp.vichisliniya.item_height;
                                vyleta = comp.vichisliniya.vyleta;
                                fitColumns = comp.vichisliniya.fit_horizontal;
                                fitRows = comp.vichisliniya.fit_vertical;
                                fitTotal = comp.vichisliniya.fit_total;
                            }

                            // Определяем классы для типа печати
                            const isColor = comp.print_type === 'color';
                            const bgColorClass = isColor ? 'proschet-mode-btn--side-color' : 'proschet-mode-btn--side-bw';
                            const isDuplex = comp.printing_mode === 'duplex';

                            // Карточка компонента (класс --single или --multi в зависимости от типа)
                            const cardClass = comp.multipage ? 'order-product-component-card--multi' : '';

                            html += `
                                <div class="order-product-component-card ${cardClass}">
                                    
                                    <!-- ЛЕВАЯ КОЛОНКА (2/3) -->
                                    <div class="order-component-data-col">
                                        <!-- ПЕРВАЯ СТРОКА -->
                                        <div style="display: flex; flex-wrap: wrap; gap: 0.8rem;">
                                            <div class="proschet-inline-field">
                                                <span class="proschet-inline-field-label">Принтер:</span>
                                                <span class="order-field-locked">${comp.printer_name || '—'}</span>
                                            </div>
                                            <div class="proschet-inline-field">
                                                <span class="proschet-inline-field-label">Бумага:</span>
                                                <span class="order-field-locked">${comp.paper_name || '—'}</span>
                                            </div>
                                            <div class="proschet-inline-field">
                                                <span class="proschet-inline-field-label">Тип:</span>
                                                <div class="proschet-mode-switch">
                                                    <button class="proschet-mode-btn active ${bgColorClass}">${comp.print_type_display}</button>
                                                </div>
                                            </div>
                                        </div>

                                        <!-- ВТОРАЯ СТРОКА -->
                                        <div style="display: flex; flex-wrap: wrap; gap: 0.8rem;">
                                            <div class="proschet-inline-field">
                                                <span class="proschet-inline-field-label">Режим:</span>
                                                <span class="order-field-locked">${comp.printing_mode_display}</span>
                                            </div>
                                            <div class="proschet-inline-field">
                                                <span class="proschet-inline-field-label">Листов:</span>
                                                <span class="order-field-value">${comp.formatted_sheet_count}</span>
                                            </div>
                                            <div class="proschet-inline-field">
                                                <span class="proschet-inline-field-label">Вылеты:</span>
                                                <span class="order-field-value">${vyleta} мм</span>
                                            </div>
                                            <div class="proschet-inline-field">
                                                <span class="proschet-inline-field-label">Размер:</span>
                                                <span class="order-field-value">${width} × ${height} мм</span>
                                            </div>
                                            ${mpDetailsHtml}
                                        </div>
                                        <!-- ТРЕТЬЯ СТРОКА (Колонки / Ряды / Изделия) -->
                                        ${(comp.vichisliniya || comp.multipage) ? `
                                        <div style="display: flex; flex-wrap: wrap; gap: 0.8rem;">
                                            <div class="proschet-inline-field">
                                                <span class="proschet-inline-field-label">Колонок:</span>
                                                <span class="order-field-value">${fitColumns}</span>
                                            </div>
                                            <div class="proschet-inline-field">
                                                <span class="proschet-inline-field-label">Рядов:</span>
                                                <span class="order-field-value">${fitRows}</span>
                                            </div>
                                            <div class="proschet-inline-field">
                                                <span class="proschet-inline-field-label">Изделий на листе:</span>
                                                <span class="order-field-value">${fitTotal}</span>
                                            </div>
                                        </div>
                                        ` : ''}

                                        <!-- БЛОК ЛАМИНАЦИИ -->
                                        ${comp.lamination ? `
                                        <div class="order-product-component-lamination">
                                            <div class="proschet-inline-field">
                                                <span class="proschet-inline-field-label">Ламинатор:</span>
                                                <span class="order-field-locked">${comp.lamination.laminator_name || '—'}</span>
                                            </div>
                                            <div class="proschet-inline-field">
                                                <span class="proschet-inline-field-label">Плёнка:</span>
                                                <span class="order-field-locked">${comp.lamination.film_name || '—'}</span>
                                            </div>
                                            <div class="proschet-inline-field">
                                                <span class="proschet-inline-field-label">Сторона:</span>
                                                <span class="order-field-locked">${comp.lamination.side_display}</span>
                                            </div>
                                        </div>
                                        ` : ''}

                                        <!-- БЛОК ДОПОЛНИТЕЛЬНЫХ РАБОТ -->
                                        ${(comp.works && comp.works.length > 0) ? `
                                        <div class="order-product-component-works">
                                            <span class="order-works-label">Доп. работы:</span>
                                            <!-- Оборачиваем работы в отдельный контейнер для выстраивания в колонку -->
                                            <div class="order-works-list">
                                                ${comp.works.map(w => `
                                                    <span class="order-work-item">
                                                        ${w.title}: <b>${w.quantity} шт.</b> — <span class="order-work-price">${w.formatted_total_price}</span>
                                                    </span>
                                                `).join('')}
                                            </div>
                                        </div>
                                        ` : ''}
                                    </div> <!-- КОНЕЦ ЛЕВОЙ КОЛОНКИ -->

                                    <!-- ПРАВАЯ КОЛОНКА (1/3) -->
                                    <div class="order-component-viz-col">
                                        <div class="order-component-viz">
                                            <div class="order-viz-side">
                                                <div class="order-viz-label">Лицевая</div>
                                                <canvas class="order-viz-canvas" data-comp-id="${comp.id}" data-side="front"></canvas>
                                            </div>
                                            <div class="order-viz-side">
                                                <div class="order-viz-label">Обратная</div>
                                                <canvas class="order-viz-canvas" data-comp-id="${comp.id}" data-side="back"></canvas>
                                            </div>
                                        </div>
                                    </div>

                                </div>
                            `;
                        });
                        
                        // --- БЛОК: МАССА, ОБЪЁМ, ВЫСОТА СТОПКИ ---
                        // Рассчитываем физические параметры изделия (замороженные при создании).
                        // Это те же данные, что мы выводим в карточке заказа (/orders/<id>/).
                        var massG = parseFloat(data.product.frozen_total_mass_g) || 0;
                        var volumeCm3 = parseFloat(data.product.frozen_total_volume_cm3) || 0;
                        var massKg = (massG / 1000).toFixed(3);
                        var volumeL = (volumeCm3 / 1000).toFixed(3);
                        
                        // Считаем общую высоту стопки (суммируем только валидные записи)
                        var totalStackMm = 0;
                        var stacks = data.product.frozen_stacks || [];
                        stacks.forEach(function(s) {
                            if (s.valid && s.stack_height_mm != null) {
                                totalStackMm += Number(s.stack_height_mm);
                            }
                        });
                        
                        // Форматируем высоту (убираем лишние нули, если число целое)
                        var stackText = '—';
                        if (totalStackMm > 0) {
                            var r = Math.round(totalStackMm * 10) / 10;
                            stackText = (r % 1 === 0 ? String(r) : r.toFixed(1)) + ' мм';
                        }

                        // Добавляем строку с итогами в самый конец HTML-блока.
                        // Используем стили, аналогичные "Создан: ..." (мелкий серый текст).
                        if (html !== '') {
                            html += '<div style="font-size: 0.75rem; color: #999; margin-top: 0.8rem; padding-top: 0.5rem; border-top: 1px dashed #ececec; display: flex; gap: 1.5rem;">' +
                                        '<span>Масса: <b>' + massKg + ' кг</b></span>' +
                                        '<span>Объём: <b>' + volumeL + ' л</b></span>' +
                                        '<span>Высота стопки: <b>' + stackText + '</b></span>' +
                                    '</div>';
                        }

                        if (html === '') html = '<div style="font-size:0.8rem; color:#888; font-style:italic;">Нет компонентов</div>';
                        expandedBlock.innerHTML = html;
                        expandedBlock.dataset.loaded = '1';

                        // Отрисовываем схемы для всех компонентов (функция находится внизу файла)
                        data.product.components.forEach(c => drawOrderComponentViz(c));
                    } else {
                        expandedBlock.innerHTML = '<div style="color:red; font-size:0.8rem;">Ошибка загрузки</div>';
                    }
                })
                .catch(err => {
                    console.error(err);
                    expandedBlock.innerHTML = '<div style="color:red; font-size:0.8rem;">Ошибка сети</div>';
                });
            }
        }
    });

    // ========================================================================
    // 17.1. КОММЕНТАРИЙ: РАСКРЫТИЕ «ПОДРОБНО»
    // ========================================================================

    /**
     * Клик по стрелке у заголовка «Доставка» — сворачивает/разворачивает
     * карточку доставки. Класс is-delivery-collapsed прячет её (CSS).
     */
    function handleDeliverySectionToggle(event) {
        const btn = event.target.closest('.list-orders-delivery-toggle');
        if (!btn) return;

        const wrapper = btn.closest('.list-orders-expanded-comment-delivery');
        if (!wrapper) return;

        wrapper.classList.toggle('is-delivery-collapsed');
    }

    /**
     * Клик по стрелке у заголовка «Комментарии» — сворачивает/разворачивает
     * блок комментариев. Класс is-comments-collapsed прячет тело (CSS).
     */
    function handleCommentsToggle(event) {
        const btn = event.target.closest('.list-orders-comments-toggle');
        if (!btn) return;

        const block = btn.closest('.list-orders-comment-block');
        if (!block) return;

        block.classList.toggle('is-comments-collapsed');
    }

    /**
     * Клик по кнопке «Подробно» у комментария — раскрывает/сворачивает
     * карточку комментария. Класс is-open снимает ограничение в две строки.
     */
    function handleCommentToggle(event) {
        const btn = event.target.closest('.list-orders-comment-toggle');
        if (!btn) return;

        const block = btn.closest('.list-orders-comment-block');
        if (!block) return;

        block.classList.toggle('is-open');
    }

    /**
     * Скрывает «Подробно» у коротких комментариев: если текст целиком
     * помещается в предпросмотр (две строки), раскрывать нечего.
     * Вызывается при загрузке страницы и после каждой перерисовки таблицы.
     */
    function initCommentPreviews() {
        document.querySelectorAll('.list-orders-comment-block').forEach(function(block) {
            // Раскрытый блок не измеряем: у него ограничение уже снято.
            if (block.classList.contains('is-open')) return;

            // Карточка заказа свёрнута — блок не отрисован, измерить нельзя.
            // Замер повторится, когда карточку раскроют (MutationObserver ниже).
            if (!block.offsetParent) return;

            const text = block.querySelector('.list-orders-comment-text');
            if (!text) return;

            const fitsPreview = text.scrollHeight <= text.clientHeight + 1;
            block.classList.toggle('list-orders-comment-block--short', fitsPreview);
        });
    }

    /**
     * Пересчитывает раскладку многостраничного компонента по тем же правилам,
     * что и предпросмотр в /proschety/ (calculateMultipageFitting).
     * В снимке заказа сохранённые fit_* могут быть от старого расчёта:
     * для скрепки количество по горизонтали и вертикали считается в разворотах.
     */
    function calculateOrderMultipageFit(comp) {
        const mp = comp.multipage;
        if (!mp) return null;

        const sheetW = parseFloat(comp.sheet_width) || 0;
        const sheetH = parseFloat(comp.sheet_height) || 0;
        const margin = parseFloat(comp.margin) || 0;
        const itemW = parseFloat(mp.finished_width) || 0;
        const itemH = parseFloat(mp.finished_height) || 0;
        const gap = parseFloat(mp.vyleta) || 0;

        if (!sheetW || !sheetH || !itemW || !itemH) return null;

        const printableW = sheetW - 2 * margin;
        const printableH = sheetH - 2 * margin;
        if (printableW <= 0 || printableH <= 0) return null;

        const countItems = (available, size, gapValue) => {
            if (size <= 0) return 0;
            const step = size + gapValue;
            if (step <= 0) return 0;
            return Math.floor((available + gapValue) / step);
        };

        const isStapled = (mp.binding_name || '').toLowerCase().includes('скрепка');
        const bookletOrient = mp.booklet_orientation || 'portrait';

        let landX, landY, totalLand, portX, portY, totalPort;

        if (isStapled) {
            const spreadW = bookletOrient === 'portrait' ? itemW * 2 : itemW;
            const spreadH = bookletOrient === 'portrait' ? itemH : itemH * 2;
            landX = countItems(printableW, spreadW, gap);
            landY = countItems(printableH, spreadH, gap);
            totalLand = landX * landY;
            portX = countItems(printableW, spreadH, gap);
            portY = countItems(printableH, spreadW, gap);
            totalPort = portX * portY;
        } else {
            landX = countItems(printableW, itemW, gap);
            landY = countItems(printableH, itemH, gap);
            totalLand = landX * landY;
            portX = countItems(printableW, itemH, gap);
            portY = countItems(printableH, itemW, gap);
            totalPort = portX * portY;
        }

        let orientation = mp.fit_selected_orientation || 'auto';
        if (orientation === 'auto') {
            orientation = totalLand >= totalPort ? 'landscape' : 'portrait';
        }

        let fitH, fitV, fitTotal;
        if (orientation === 'landscape') {
            fitH = landX;
            fitV = landY;
            fitTotal = totalLand;
        } else {
            fitH = portX;
            fitV = portY;
            fitTotal = totalPort;
        }

        if (isStapled) fitTotal *= 2;

        return { fitH, fitV, fitTotal, orientation };
    }

    // Функция для отрисовки схемы одного компонента на листе
    function drawOrderComponentViz(comp) {
        const canvases = document.querySelectorAll(`.order-viz-canvas[data-comp-id="${comp.id}"]`);
        if (canvases.length === 0) return;

        const sheetW = parseFloat(comp.sheet_width) || 0;
        const sheetH = parseFloat(comp.sheet_height) || 0;
        const margin = parseFloat(comp.margin) || 0;

        let itemW = 0, itemH = 0, vyleta = 0, fitH = 0, fitV = 0;
        let isMultipage = !!comp.multipage;
        let isStapled = false;
        let bookletOrient = 'portrait';
        let effectiveOrient = 'landscape';

        if (isMultipage) {
            itemW = parseFloat(comp.multipage.finished_width) || 0;
            itemH = parseFloat(comp.multipage.finished_height) || 0;
            vyleta = parseFloat(comp.multipage.vyleta) || 0;
            fitH = parseInt(comp.multipage.fit_horizontal) || 0;
            fitV = parseInt(comp.multipage.fit_vertical) || 0;
            isStapled = (comp.multipage.binding_name || '').toLowerCase().includes('скрепка');
            bookletOrient = comp.multipage.booklet_orientation || 'portrait';
            effectiveOrient = comp.multipage.fit_selected_orientation || 'landscape';
        } else if (comp.vichisliniya) {
            itemW = parseFloat(comp.vichisliniya.item_width) || 0;
            itemH = parseFloat(comp.vichisliniya.item_height) || 0;
            vyleta = parseFloat(comp.vichisliniya.vyleta) || 0;
            fitH = parseInt(comp.vichisliniya.fit_horizontal) || 0;
            fitV = parseInt(comp.vichisliniya.fit_vertical) || 0;
            effectiveOrient = comp.vichisliniya.fit_selected_orientation || 'landscape';
        }

        if (isMultipage) {
            const multipageFit = calculateOrderMultipageFit(comp);
            if (multipageFit) {
                fitH = multipageFit.fitH;
                fitV = multipageFit.fitV;
                effectiveOrient = multipageFit.orientation;
            }
        }

        const isDuplex = comp.printing_mode === 'duplex';
        const isColor = comp.print_type === 'color';

        canvases.forEach(canvas => {
            const isBack = canvas.dataset.side === 'back';
            const fill = isBack ? isDuplex : true;

            const isLaminated = !!comp.lamination;
            const isLamDuplex = isLaminated && comp.lamination.side === 'duplex';
            const shouldLaminate = isBack ? isLamDuplex : isLaminated;
            
            const ctx = canvas.getContext('2d');
            const MAX = 240; 
            const PADDING = 4;

            if (!sheetW || !sheetH) {
                canvas.width = MAX; canvas.height = MAX;
                return;
            }

            const maxSheetDim = Math.max(sheetW, sheetH);
            const scale = (MAX - 2 * PADDING) / maxSheetDim;

            canvas.width = Math.round(sheetW * scale + 2 * PADDING);
            canvas.height = Math.round(sheetH * scale + 2 * PADDING);

            ctx.clearRect(0, 0, canvas.width, canvas.height);
            ctx.save();
            ctx.translate(PADDING, PADDING);

            // Контур листа
            ctx.strokeStyle = '#333';
            ctx.lineWidth = 0.8;
            ctx.strokeRect(0, 0, sheetW * scale, sheetH * scale);

            // Пунктир печатной области
            ctx.strokeStyle = '#999';
            ctx.setLineDash([2, 1]);
            ctx.strokeRect(margin * scale, margin * scale, (sheetW - 2 * margin) * scale, (sheetH - 2 * margin) * scale);
            ctx.setLineDash([]);

            // Цвета
            let fillColor, strokeColor;
            if (isMultipage) {
                fillColor   = fill ? (isColor ? 'rgba(42, 111, 201, 0.2)' : 'rgba(200, 200, 200, 0.4)') : 'transparent';
                strokeColor = fill ? (isColor ? '#2a6fc9' : '#999999') : '#b3cce6';
            } else {
                fillColor   = fill ? (isColor ? 'rgba(11, 134, 97, 0.18)' : 'rgba(200, 200, 200, 0.4)') : 'transparent';
                strokeColor = fill ? (isColor ? '#0B8661' : '#999999') : '#cccccc';
            }
            ctx.fillStyle = fillColor;
            ctx.strokeStyle = strokeColor;
            ctx.lineWidth = 0.5;

            const isPortraitPlacement = (effectiveOrient === 'portrait');

            if (isMultipage && isStapled) {
                // ===== РИСУЕМ РАЗВОРОТЫ (СКРЕПКА) =====
                let spreadWidthBase = (bookletOrient === 'portrait') ? itemW * 2 : itemW;
                let spreadHeightBase = (bookletOrient === 'portrait') ? itemH : itemH * 2;

                let spreadWidth = spreadWidthBase;
                let spreadHeight = spreadHeightBase;

                // Определяем, как ориентирован лист по факту.
                // Если пользователь выбрал 'auto', мы должны сами понять, 
                // как лучше разместить разворот на листе.
                let isPortraitPlacement = (effectiveOrient === 'portrait');
                if (effectiveOrient === 'auto') {
                    isPortraitPlacement = (spreadWidthBase > spreadHeightBase);
                }
                
                // Если нужно "положить" разворот на лист портретно, 
                // мы физически меняем его местами (ширина становится высотой)
                if (isPortraitPlacement) {
                    let temp = spreadWidth;
                    spreadWidth = spreadHeight;
                    spreadHeight = temp;
                }

                // Как ориентированы страницы внутри разворота.
                const originalPagePlacement = (bookletOrient === 'portrait') ? 'horizontal' : 'vertical';
                const effectivePagePlacement = isPortraitPlacement 
                    ? (originalPagePlacement === 'horizontal' ? 'vertical' : 'horizontal') 
                    : originalPagePlacement;
                
                const effectivePageW = isPortraitPlacement ? itemH : itemW;
                const effectivePageH = isPortraitPlacement ? itemW : itemH;

                for (let r = 0; r < fitV; r++) {
                    for (let c = 0; c < fitH; c++) {
                        const x = margin + c * (spreadWidth + vyleta);
                        const y = margin + r * (spreadHeight + vyleta);

                        if (effectivePagePlacement === 'horizontal') {
                            // Две страницы рядом (вертикальная брошюра).
                            const leftX = x;
                            const rightX = x + effectivePageW;
                            const pageY = y;
                            
                            if (fill) ctx.fillRect(leftX * scale, pageY * scale, effectivePageW * scale, effectivePageH * scale);
                            ctx.strokeRect(leftX * scale, pageY * scale, effectivePageW * scale, effectivePageH * scale);
                            
                            if (fill) ctx.fillRect(rightX * scale, pageY * scale, effectivePageW * scale, effectivePageH * scale);
                            ctx.strokeRect(rightX * scale, pageY * scale, effectivePageW * scale, effectivePageH * scale);

                            // Пунктир сгиба + скрепки
                            ctx.save();
                            ctx.strokeStyle = '#e67e22'; ctx.fillStyle = '#e67e22'; ctx.setLineDash([3, 2]);
                            ctx.beginPath(); ctx.moveTo((x + effectivePageW) * scale, y * scale); ctx.lineTo((x + effectivePageW) * scale, (y + effectivePageH) * scale); ctx.stroke();
                            ctx.beginPath(); ctx.arc((x + effectivePageW) * scale, (y + effectivePageH * 0.25) * scale, 1.5, 0, Math.PI * 2); ctx.fill();
                            ctx.beginPath(); ctx.arc((x + effectivePageW) * scale, (y + effectivePageH * 0.75) * scale, 1.5, 0, Math.PI * 2); ctx.fill();
                            ctx.restore();
                        } else {
                            // Две страницы друг над другом (альбомная брошюра).
                            const topY = y;
                            const bottomY = y + effectivePageH;
                            const pageX = x;
                            
                            if (fill) ctx.fillRect(pageX * scale, topY * scale, effectivePageW * scale, effectivePageH * scale);
                            ctx.strokeRect(pageX * scale, topY * scale, effectivePageW * scale, effectivePageH * scale);
                            
                            if (fill) ctx.fillRect(pageX * scale, bottomY * scale, effectivePageW * scale, effectivePageH * scale);
                            ctx.strokeRect(pageX * scale, bottomY * scale, effectivePageW * scale, effectivePageH * scale);

                            // Пунктир сгиба + скрепки
                            ctx.save();
                            ctx.strokeStyle = '#e67e22'; ctx.fillStyle = '#e67e22'; ctx.setLineDash([3, 2]);
                            ctx.beginPath(); ctx.moveTo(x * scale, (y + effectivePageH) * scale); ctx.lineTo((x + effectivePageW) * scale, (y + effectivePageH) * scale); ctx.stroke();
                            ctx.beginPath(); ctx.arc((x + effectivePageW * 0.25) * scale, (y + effectivePageH) * scale, 1.5, 0, Math.PI * 2); ctx.fill();
                            ctx.beginPath(); ctx.arc((x + effectivePageW * 0.75) * scale, (y + effectivePageH) * scale, 1.5, 0, Math.PI * 2); ctx.fill();
                            ctx.restore();
                        }
                    }
                }
            } else {
                // ===== ОБЫЧНАЯ СЕТКА (одностраничный или без скрепки) =====
                const drawW = isPortraitPlacement ? itemH : itemW;
                const drawH = isPortraitPlacement ? itemW : itemH;

                for (let r = 0; r < fitV; r++) {
                    for (let c = 0; c < fitH; c++) {
                        const x = margin + c * (drawW + vyleta);
                        const y = margin + r * (drawH + vyleta);
                        
                        if (fill) ctx.fillRect(x * scale, y * scale, drawW * scale, drawH * scale);
                        ctx.strokeRect(x * scale, y * scale, drawW * scale, drawH * scale);
                    }
                }
            }

            // Оранжевое наложение для ламинации
            if (shouldLaminate) {
                ctx.fillStyle = 'rgba(255, 165, 0, 0.09)';
                ctx.fillRect(0, 0, sheetW * scale, sheetH * scale);
            }

            ctx.restore();
        });
    }



    // ========================================================================
    // 18. ТОВАРЫ В ЗАКАЗЕ (штампы, оснастка, услуги)
    // ========================================================================
    // Что здесь:
    //   • Аккордеон «Добавить товар» — открытие/закрытие формы, загрузка
    //     списка товаров из справочника tovary.Tovar.
    //   • Обработчик кнопки «Добавить в заказ» — POST /orders/api/add-tovar-to-order/.
    //   • Инлайн-редактирование количества / цены / скидки по двойному клику.
    //   • Обработчик кнопки × (удаление товара из заказа).

    /**
     * Делегированный обработчик: открытие/закрытие аккордеона «Добавить товар».
     * При первом открытии — грузим список товаров из справочника.
     */
    document.addEventListener('click', function (event) {
        const btn = event.target.closest('.list-orders-toggle-add-tovar');
        if (!btn) return;

        event.stopPropagation();

        const section = btn.closest('.list-orders-add-tovar-section');
        if (!section) return;

        const willOpen = !section.classList.contains('is-open');
        section.classList.toggle('is-open');

        // Если открываем впервые — грузим список.
        if (willOpen) {
            const select = section.querySelector('.list-orders-select-tovar');
            if (select && select.options.length <= 1) {
                loadTovaryForSelect(select);
            }
        }
    });

    /**
     * Загружает список товаров из справочника в <select>.
     * Вызывается при открытии аккордеона.
     */
    function loadTovaryForSelect(selectEl) {
        fetch('/orders/api/tovary-list/', {
            method: 'GET',
            headers: { 'X-Requested-With': 'XMLHttpRequest' }
        })
        .then(r => r.json())
        .then(data => {
            if (!data.success || !data.tovary) {
                selectEl.innerHTML = '<option value="">— Ошибка загрузки —</option>';
                return;
            }

            let html = '<option value="">— Выберите товар —</option>';
            let currentCategory = null;

            data.tovary.forEach(t => {
                const catName = t.category_name || 'Без категории';

                // Если категория сменилась — закрываем предыдущую и открываем новую
                if (catName !== currentCategory) {
                    if (currentCategory !== null) {
                        html += '</optgroup>';
                    }
                    html += `<optgroup label="${catName}">`;
                    currentCategory = catName;
                }

                const art = t.article ? ' (арт. ' + t.article + ')' : '';
                html += `<option value="${t.id}" data-price="${t.price}">${t.name}${art} — ${t.price} ₽</option>`;
            });

            // Закрываем последнюю группу, если она была
            if (currentCategory !== null) {
                html += '</optgroup>';
            }

            selectEl.innerHTML = html;
        })
        .catch(err => {
            console.error(err);
            selectEl.innerHTML = '<option value="">— Ошибка сети —</option>';
        });
    }

    /**
     * При выборе товара в <select> — автоматически заполняем поле «Цена»
     * его ценой из справочника (пользователь может потом переопределить).
     */
    document.addEventListener('change', function (event) {
        const select = event.target.closest('.list-orders-select-tovar');
        if (!select) return;

        const priceInput = select.closest('.list-orders-add-tovar-form')
            ?.querySelector('.list-orders-tovar-price-input');
        if (!priceInput) return;

        const selectedOption = select.options[select.selectedIndex];
        const price = selectedOption.dataset.price || '';
        priceInput.value = price;
    });

    /**
     * Обработчик кнопки «Добавить в заказ» в аккордеоне «Добавить товар».
     */
    document.addEventListener('click', function (event) {
        const btn = event.target.closest('.list-orders-btn-add-tovar');
        if (!btn) return;

        event.stopPropagation();

        const orderId = btn.dataset.orderId;
        const section = btn.closest('.list-orders-add-tovar-section');
        const select = section.querySelector('.list-orders-select-tovar');
        const qtyInput = section.querySelector('.list-orders-tovar-qty-input');
        const priceInput = section.querySelector('.list-orders-tovar-price-input');

        const tovarId = select.value;
        if (!tovarId) {
            showNotification('Выберите товар', 'warning');
            return;
        }

        const quantity = parseInt(qtyInput.value) || 1;
        const price = priceInput.value.trim();

        const originalText = btn.textContent;
        btn.disabled = true;
        btn.textContent = 'Добавление...';

        fetch('/orders/api/add-tovar-to-order/', {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json',
                'X-Requested-With': 'XMLHttpRequest',
                'X-CSRFToken': getCsrfToken()
            },
            body: JSON.stringify({
                order_id: orderId,
                tovar_id: tovarId,
                quantity: quantity,
                price: price || null,
            })
        })
        .then(r => r.json())
        .then(data => {
            if (data.success) {
                showNotification('Товар добавлен в заказ', 'success');
                // Сбрасываем форму.
                select.value = '';
                qtyInput.value = '1';
                priceInput.value = '';
                section.classList.remove('is-open');
                return refreshTable();
            } else {
                showNotification('Ошибка: ' + (data.error || 'неизвестная'), 'error');
                btn.disabled = false;
                btn.textContent = originalText;
            }
        })
        .catch(err => {
            console.error(err);
            showNotification('Ошибка сети при добавлении товара', 'error');
            btn.disabled = false;
            btn.textContent = originalText;
        });
    });

    /**
     * Двойной клик по редактируемой ячейке товара (кол-во / цена / скидка).
     */
    document.addEventListener('dblclick', function (event) {
        const cell = event.target.closest('.editable-tovar-cell');
        if (!cell) return;
        if (cell.classList.contains('editing-cell')) return;

        const item = cell.closest('.list-orders-tovar-item');
        if (!item) return;
        const tovarId = item.dataset.tovarId;
        if (!tovarId) return;

        const field = cell.dataset.field;
        const originalValue = cell.dataset.originalValue || '';
        const originalText = cell.textContent.trim();

        // Создаём input.
        const input = document.createElement('input');
        input.className = 'list-orders-tovar-inline-input';

        // Цена — как есть (дробная), количество и скидка — целые:
        // в шаблоне скидка приходит как "0.00", а целочисленное поле
        // такое значение не показывает.
        if (field === 'price') {
            input.value = String(originalValue).replace(',', '.');
        } else {
            const numeric = parseFloat(String(originalValue).replace(',', '.'));
            input.value = Number.isFinite(numeric) ? String(Math.trunc(numeric)) : '';
        }

        if (field === 'price') {
            // Цена — дробное число, без ограничений по диапазону.
            input.type = 'text';
            input.inputMode = 'decimal';
        } else {
            // Количество и скидка — целые.
            input.type = 'number';
            input.min = '-100';
            input.max = '100';
            input.step = '1';
        }


        // Размер поля = размер ячейки: строка не сдвигается.
        const cellRect = cell.getBoundingClientRect();
        input.style.width = Math.max(cellRect.width, 48) + 'px';
        input.style.height = cellRect.height + 'px';

        cell.classList.add('editing-cell');
        cell.innerHTML = '';
        cell.appendChild(input);
        input.focus();
        input.select();

        let finished = false;

        // Сохранение.
        const save = () => {
            if (finished) return;

            const newValue = input.value.trim();

            // Цена — дробная, остальные поля — целые.
            const isValid = field === 'price'
                ? /^\d+(?:[.,]\d{1,2})?$/.test(newValue)
                : /^-?\d+$/.test(newValue);

            if (newValue !== '' && !isValid) {
                showNotification(
                    field === 'price'
                        ? 'Цена должна быть числом, например 500 или 500.50'
                        : 'Значение должно быть целым числом',
                    'error'
                );
                input.focus();
                return;
            }

            finished = true;

            if (newValue === String(originalValue)) {
                cell.classList.remove('editing-cell');
                cell.textContent = originalText;
                return;
            }

            cell.innerHTML = '<span class="list-orders-tovar-inline-saving">Сохранение...</span>';

            fetch('/orders/api/order-tovar/' + tovarId + '/update/', {
                method: 'POST',
                headers: {
                    'Content-Type': 'application/json',
                    'X-Requested-With': 'XMLHttpRequest',
                    'X-CSRFToken': getCsrfToken()
                },
                body: JSON.stringify({
                    field_name: field,
                    field_value: newValue,
                })
            })
            .then(r => r.json())
            .then(data => {
                if (data.success) {
                    showNotification('Сохранено', 'success');

                    cell.classList.remove('editing-cell');

                    const t = data.tovar || {};

                    if (field === 'quantity') {
                        cell.dataset.originalValue = t.quantity;
                        cell.textContent = t.quantity + ' шт.';
                    } else if (field === 'price') {
                        const formattedPrice = Number(t.price).toFixed(2);
                        cell.dataset.originalValue = formattedPrice;
                        cell.textContent = formattedPrice + ' ₽';
                    } else if (field === 'discount') {
                        cell.dataset.originalValue = t.discount;
                        cell.textContent = 'скидка ' + parseFloat(t.discount) + '%';
                    } else {
                        cell.textContent = originalText;
                    }

                    const item = cell.closest('.list-orders-tovar-item');
                    const totalCell = item ? item.querySelector('.list-orders-tovar-total') : null;
                    if (totalCell) {
                        totalCell.textContent = t.formatted_total_price || '';
                    }

                    const card = cell.closest('.list-orders-card');
                    const cardTotal = card ? card.querySelector('.list-orders-card-total') : null;
                    if (cardTotal && data.order_total) {
                        cardTotal.textContent = data.order_total;
                    }
                } else {
                    showNotification('Ошибка: ' + (data.error || 'неизвестная'), 'error');
                    cell.classList.remove('editing-cell');
                    cell.textContent = originalText;
                }
            })
            .catch(err => {
                console.error(err);
                showNotification('Ошибка сети при сохранении', 'error');
                cell.classList.remove('editing-cell');
                cell.textContent = originalText;
            });
        };

        const cancel = () => {
            if (finished) return;
            finished = true;
            cell.classList.remove('editing-cell');
            cell.textContent = originalText;
        };

        input.addEventListener('keydown', e => {
            if (e.key === 'Enter') { e.preventDefault(); save(); }
            else if (e.key === 'Escape') { e.preventDefault(); cancel(); }
        });
        input.addEventListener('blur', () => setTimeout(save, 100));
    });

    /**
     * Кнопка × у товара — удаление из заказа.
     * Открывает ту же розовую модалку, что и удаление заказа / изделия.
     */
    document.addEventListener('click', function (event) {
        const btn = event.target.closest('.list-orders-tovar-delete-btn');
        if (!btn) return;

        event.stopPropagation();

        const tovarId = btn.dataset.tovarId;
        if (!tovarId) return;

        // Запоминаем контекст: мы удаляем ТОВАР.
        pendingDeleteTovarId    = tovarId;
        pendingDeleteOrderId    = null;
        pendingDeleteProductId  = null;
        pendingDeleteButton     = btn;

        // Открываем общую модалку удаления с текстом про товар.
        const overlay = document.getElementById('list-orders-confirm-overlay');
        if (overlay) {
            const titleEl = overlay.querySelector('.list-orders-confirm-title');
            const textEl  = overlay.querySelector('.list-orders-confirm-text');

            if (titleEl) titleEl.textContent = 'Удалить товар?';
            if (textEl) {
                textEl.innerHTML = 'Товар пропадёт из этого заказа.<br>Его можно будет восстановить через админку.';
            }

            overlay.style.display = 'flex';
        }
    });

    /**
     * Восстанавливает уведомления, сохраненные в sessionStorage 
     * (например, при создании заказа из просчёта).
     */
    function restoreToasts() {
        const pending = JSON.parse(sessionStorage.getItem('pending_order_toasts') || '[]');
        if (pending.length > 0) {
            pending.forEach(function(data) {
                // showToast уже определен в этом файле
                showToast(data); 
            });
            sessionStorage.removeItem('pending_order_toasts');
        }
    }


    // ========================================================================
    // 19. МОДАЛКА СОЗДАНИЯ НОВОГО КЛИЕНТА
    // ========================================================================

    let modalTargetOrderId = null;
    let createClientModalOverlay = null;

    function openCreateClientModal(orderId) {
        modalTargetOrderId = orderId;
        createClientModalOverlay = document.getElementById('create-client-modal-overlay');
        if (!createClientModalOverlay) return;
        
        // Очищаем форму от предыдущих вводов
        const form = document.getElementById('create-client-form');
        if (form) form.reset();
        
        const discountInput = document.getElementById('new-client-discount');
        if (discountInput) discountInput.value = '0';

        createClientModalOverlay.style.display = 'flex';
        const nameInput = document.getElementById('new-client-name');
        if (nameInput) nameInput.focus();
    }

    function closeCreateClientModal() {
        if (createClientModalOverlay) {
            createClientModalOverlay.style.display = 'none';
        }
        modalTargetOrderId = null;
    }

    async function handleCreateClientSubmit(e) {
        e.preventDefault();
        if (!modalTargetOrderId) return;

        const btn = document.getElementById('create-client-submit');
        const originalText = btn.textContent;
        btn.disabled = true;
        btn.textContent = 'Создание...';

        try {
            const clientName = document.getElementById('new-client-name').value.trim();
            if (!clientName) throw new Error('Введите название клиента');

            const headers = {
                'X-Requested-With': 'XMLHttpRequest',
                'X-CSRFToken': getCsrfToken()
            };

            // 1. Создаем клиента
            const clientData = new FormData();
            clientData.append('name', clientName);
            clientData.append('discount', document.getElementById('new-client-discount').value || '0');
            clientData.append('address', document.getElementById('new-client-address').value.trim());
            clientData.append('comment', document.getElementById('new-client-comment').value.trim());

            const cRes = await fetch('/baza_klientov/api/create_client/', {
                method: 'POST',
                body: clientData,
                headers: headers
            });
            const cJson = await cRes.json();
            if (!cJson.success) throw new Error('Ошибка создания клиента');
            
            const clientId = cJson.client.id;

            // 2. Создаем юрлицо (если заполнено)
            const leName = document.getElementById('new-le-name').value.trim();
            if (leName) {
                const leData = new FormData();
                leData.append('client_id', clientId);
                leData.append('name', leName);
                leData.append('edo_status', document.getElementById('new-le-edo-status').value);
                leData.append('requisites', document.getElementById('new-le-requisites').value.trim());
                
                const leRes = await fetch('/baza_klientov/api/create_legal_entity/', {
                    method: 'POST',
                    body: leData,
                    headers: headers
                });
                const leJson = await leRes.json();
                if (!leJson.success) console.warn('Ошибка создания юрлица', leJson.errors);
            }

            // 3. Создаем сотрудника (если заполнено)
            const cpName = document.getElementById('new-cp-full-name').value.trim();
            if (cpName) {
                const cpData = new FormData();
                cpData.append('client_id', clientId);
                cpData.append('full_name', cpName);
                cpData.append('position', document.getElementById('new-cp-position').value.trim());
                cpData.append('phone', document.getElementById('new-cp-phone').value.trim());
                cpData.append('email', document.getElementById('new-cp-email').value.trim());
                
                const cpRes = await fetch('/baza_klientov/api/create_contact/', {
                    method: 'POST',
                    body: cpData,
                    headers: headers
                });
                const cpJson = await cpRes.json();
                if (!cpJson.success) console.warn('Ошибка создания сотрудника', cpJson.errors);
            }

            // 4. Привязываем клиента к заказу
            const orderData = new FormData();
            orderData.append('field_name', 'client');
            orderData.append('field_value', clientId);
            
            const oRes = await fetch('/orders/api/order/' + modalTargetOrderId + '/update-field/', {
                method: 'POST',
                body: orderData,
                headers: headers
            });
            const oJson = await oRes.json();
            if (!oJson.success) throw new Error('Ошибка привязки клиента к заказу');

            // Успех
            showNotification('Клиент создан и добавлен в заказ', 'success');
            closeCreateClientModal();
            
            // Сбрасываем кэш клиентов, чтобы новый клиент появился в выпадающих списках
            clientsCache = null; 
            
            // Обновляем список заказов (карточка, плашки и т.д.)
            refreshTable();

        } catch (err) {
            console.error(err);
            showNotification(err.message || 'Ошибка сети при создании клиента', 'error');
        } finally {
            btn.disabled = false;
            btn.textContent = originalText;
        }
    }    

    // ========================================================================
    // 20. СТРОГО КО ВРЕМЕНИ (ПЕРЕКЛЮЧЕНИЕ ПО ДВОЙНОМУ КЛИКУ)
    // ========================================================================

    /**
     * Обработчик двойного клика по бейджу часов.
     * Переключает флаг "строго ко времени" для заказа в статусе "В работе".
     */
    function handleStrictTimeToggle(event) {
        const badge = event.target.closest('.list-orders-hours-badge');
        if (!badge) return;

        // Предотвращаем раскрытие/сворачивание карточки
        event.stopPropagation();

        const card = badge.closest('.list-orders-card');
        if (!card) return;

        const orderId = card.dataset.orderId;
        if (!orderId) return;

        // Проверяем статус: флаг доступен только для "В работе"
        if (card.dataset.status !== 'in_progress') {
            showNotification('Параметр «Строго ко времени» доступен только для заказов в работе', 'warning');
            return;
        }

        // Определяем текущее состояние
        const isStrictNow = card.classList.contains('list-orders-card--strict-time');
        const newIsStrict = !isStrictNow;

        // Оптимистично меняем UI
        if (newIsStrict) {
            card.classList.add('list-orders-card--strict-time');
            card.dataset.strictTime = 'true';
        } else {
            card.classList.remove('list-orders-card--strict-time');
            card.dataset.strictTime = 'false';
        }

        // Отправляем на сервер
        const fd = new FormData();
        fd.append('field_name', 'is_strict_time');
        fd.append('field_value', newIsStrict ? 'true' : 'false');

        fetch('/orders/api/order/' + orderId + '/update-field/', {
            method: 'POST',
            body: fd,
            headers: {
                'X-Requested-With': 'XMLHttpRequest',
                'X-CSRFToken': getCsrfToken()
            }
        })
        .then(r => r.json())
        .then(data => {
            if (data.success) {
                showNotification(newIsStrict ? 'Включено «Строго ко времени»' : 'Отключено «Строго ко времени»', 'success');
            } else {
                // Откат при ошибке
                if (newIsStrict) {
                    card.classList.remove('list-orders-card--strict-time');
                    card.dataset.strictTime = 'false';
                } else {
                    card.classList.add('list-orders-card--strict-time');
                    card.dataset.strictTime = 'true';
                }
                showNotification(data.error || 'Ошибка сохранения', 'error');
            }
        })
        .catch(err => {
            console.error(err);
            // Откат при ошибке сети
            if (newIsStrict) {
                card.classList.remove('list-orders-card--strict-time');
                card.dataset.strictTime = 'false';
            } else {
                card.classList.add('list-orders-card--strict-time');
                card.dataset.strictTime = 'true';
            }
            showNotification('Ошибка сети при сохранении', 'error');
        });
    }    
})();

/* ============================================================================
   ВОССТАНОВЛЕНИЕ РАСКРЫТОЙ КАРТОЧКИ ПОСЛЕ ПЕРЕЗАГРУЗКИ
   ============================================================================ */

(function () {
    'use strict';

    function restoreExpandedCard() {
        var orderId = sessionStorage.getItem('orders-expand-after-reload');
        if (!orderId) {
            return;
        }

        sessionStorage.removeItem('orders-expand-after-reload');

        var card = document.querySelector(
            '.list-orders-card[data-order-id="' + orderId + '"]'
        );

        if (card) {
            card.classList.add('is-expanded');
            card.scrollIntoView({ block: 'nearest' });
        }
    }

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', restoreExpandedCard);
    } else {
        restoreExpandedCard();
    }
})();


/* ============================================================================
   СРОКИ В СПИСКЕ ЗАКАЗОВ: окно доставки и пересчёт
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
        var from = block.querySelector('[data-terms-field="from"]');
        var to = block.querySelector('[data-terms-field="to"]');

        if (from) from.value = data.delivery_from || '';
        if (to) to.value = data.delivery_to || '';
    }

    function send(block, payload) {
        return fetch(block.getAttribute('data-url'), {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json',
                'X-CSRFToken': csrf(),
                'X-Requested-With': 'XMLHttpRequest'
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

    document.addEventListener('click', function (event) {
        var button = event.target.closest('[data-terms-action]');
        if (!button) {
            return;
        }

        var block = button.closest('.list-orders-terms-row');
        if (!block) {
            return;
        }

        button.disabled = true;

        send(block, { action: button.getAttribute('data-terms-action') })
            .catch(function (error) {
                window.alert(error.message);
            })
            .finally(function () {
                button.disabled = false;
            });
    });

    document.addEventListener('change', function (event) {
        var input = event.target.closest('[data-terms-field]');
        if (!input) {
            return;
        }

        var block = input.closest('.list-orders-terms-row');
        if (!block) {
            return;
        }

        var from = block.querySelector('[data-terms-field="from"]');
        var to = block.querySelector('[data-terms-field="to"]');

        send(block, {
            action: 'manual',
            delivery_from: from ? from.value : '',
            delivery_to: to ? to.value : ''
        }).catch(function (error) {
            window.alert(error.message);
        });
    });
})();