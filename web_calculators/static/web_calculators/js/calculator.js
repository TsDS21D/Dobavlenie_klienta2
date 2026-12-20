/**
 * Файл: web_calculators/static/web_calculators/js/calculator.js
 * НАЗНАЧЕНИЕ: логика публичной страницы-калькулятора.
 *
 * РАБОТА:
 * 1. При загрузке страницы — запрашивает опции (GET /web-calc/api/<slug>/options/),
 *    строит форму и СРАЗУ делает первый расчёт по параметрам по умолчанию.
 * 2. Автопересчёт через 1 секунду после любого изменения формы
 *    (debounce — срабатывает только последнее изменение).
 * 3. Отдельно — быстрый пересчёт по blur/Enter (когда клиент ушёл из поля).
 * 4. Валидация размеров: не подставляет границы, а подсвечивает поле
 *    красной рамкой и показывает подсказку. Пока есть ошибка — цена
 *    не считается, в блоке результата «Ожидание расчёта».
 * 5. Показывает результат: крупно — цена за тираж, мельче — за штуку,
 *    кнопка «Добавить в корзину», затем детали.
 * 6. Рисует SVG-превью размера изделия с размерными линиями.
 *
 * ВСЁ СОСТОЯНИЕ — в объекте state. DOM-элементы создаются через JS,
 * потому что структура формы зависит от ответа API.
 *
 * Подробные комментарии к каждой строке — для понимания новичками.
 */

"use strict";

// ============================================================================
// 1. ОБЪЕКТ СОСТОЯНИЯ
// ============================================================================

var WC = {

    // URL из шаблона (window.WC_CONFIG, задан инлайн-скриптом в calculator.html).
    config: window.WC_CONFIG || {},

    // true, если страница открыта внутри iframe на чужом сайте (bukva-a.ru).
    // В этом режиме кнопка «Создать просчёт» заменяется на «Добавить в корзину»,
    // а по клику JS шлёт postMessage родителю — там товар добавляется в корзину Moguta.
    // Определяется в init().
    isEmbedded: false,

    // true, если страница открыта внутри iframe на внутренней странице ИС
    // (список калькуляторов). Это не клиентский режим: кнопки сотрудника
    // остаются, но шапка скрыта и высота передаётся родителю.
    isInternalEmbed: false,

    // Данные от API options (полная структура).
    options: null,

    // Карта компонентов по id: {5: {...}, 7: {...}} — удобно искать по id.
    componentsById: {},

    // Состояние формы.
    // Для каждого компонента: { "5": { print_combo, paper_id, width_mm, height_mm, ... } }.
    // Общее: circulation, needsRecalc, recalcInProgress.
    state: {},

    // Последний успешный результат (на будущее, для «корзины»).
    lastResult: null,

    // Таймер debounce для автопересчёта (общий для всех полей).
    _debounceTimer: null,

    // Черновик параметров наклеек в sessionStorage текущей вкладки.
    stickerDraftKey: 'wc_sticker_draft_v1',

    // Тираж, восстановленный из черновика (для блока тиража).
    _restoredCirculation: null,


    // ========================================================================
    // 2. ИНИЦИАЛИЗАЦИЯ
    // ========================================================================

    /**
     * Точка входа. Загружает опции, строит форму, делает первый расчёт.
     */
    init: function () {
        // Определяем режим встраивания:
        //  • в iframe на сайте bukva-a.ru — клиентский режим (кнопка
        //    «Добавить в корзину», скрытие шапки, передача высоты);
        //  • во внутреннем iframe ИС — режим сотрудника: кнопки остаются,
        //    но шапка тоже скрыта и высота передаётся родителю.
        var inIframe = false;
        try {
            inIframe = (window.self !== window.top);
        } catch (e) {
            inIframe = false;
        }
        this.isInternalEmbed = inIframe && !!this.config.isInternalEmbed;
        this.isEmbedded = inIframe && !this.isInternalEmbed;

        if (!this.isEmbedded) {
            console.log('🚀 Инициализация страницы-калькулятора', this.config);
            console.log('🖼️ Режим встраивания (iframe):', this.isEmbedded,
                        'внутренний:', this.isInternalEmbed);
        }

        // Мостик для price_orders.js: модуль кнопок «Создать новый заказ»
        // и «Добавить в имеющийся» берёт id просчёта отсюда.
        var self = this;
        if (!window.priceSection) window.priceSection = {};
        window.priceSection.getCurrentProschetId = function () {
            return self.state.lastProschetId || null;
        };

        // Применяем встроенный режим (и на сайте, и во внутреннем iframe):
        // класс на <body>, скрытие шапки, отслеживание высоты и отправка её родителю.
        if (this.isEmbedded || this.isInternalEmbed) {
            this._setupEmbeddedMode();
        }

        // При уходе со страницы сохраняем параметры формы наклеек.
        // Следующий калькулятор наклеек в этой же вкладке их подхватит.
        if (this.isStickerCalculator()) {
            window.addEventListener('pagehide', function () {
                self.saveStickerDraft();
            });
        }

        // Схему выдачи «стопка» рисуем сразу по форме из шаблона,
        // не дожидаясь ответа API: иначе мелькает прямоугольная стопка.
        this.drawStackPreview();

        // Загружаем опции с сервера.
        this.loadOptions()
            .then(() => {
                // Навешиваем общие обработчики (debounce, focusout, Enter).
                this.setupGeneralHandlers();

                // Сразу считаем цену по параметрам по умолчанию,
                // чтобы клиент не видел «Ожидание расчёта» при загрузке.
                this.onCalculate();
            })
            .catch(err => {
                console.error('Ошибка загрузки опций:', err);
                this.showError('Не удалось загрузить параметры калькулятора. Обновите страницу.');
            });
    },

    /**
     * true для калькуляторов наклеек — у них общий черновик параметров.
     * Тип превью приходит из шаблона в WC_CONFIG.previewStyle.
     */
    isStickerCalculator: function () {
        var style = this.config.previewStyle;
        return style === 'stack' || style === 'stack_field' ||
            style === 'sticker_pack' || style === 'sheet';
    },

    /**
     * Приводит значение из черновика к числу; иначе null.
     */
    parseDraftNumber: function (value) {
        if (value === null || value === undefined || value === '') return null;
        var number = parseFloat(value);
        return isFinite(number) ? number : null;
    },

    /**
     * Читает черновик параметров наклеек из sessionStorage текущей вкладки.
     */
    loadStickerDraft: function () {
        if (!this.isStickerCalculator()) return null;
        try {
            var raw = window.sessionStorage.getItem(this.stickerDraftKey);
            if (!raw) return null;
            var draft = JSON.parse(raw);
            if (!draft || draft.version !== 1 || !Array.isArray(draft.components)) return null;
            return draft;
        } catch (e) {
            return null;
        }
    },

    /**
     * Сохраняет текущие параметры формы наклеек в sessionStorage.
     * Позволяет переносить их при переходе на другой калькулятор наклеек
     * в той же вкладке (кнопки линейки и группы в каталоге).
     */
    saveStickerDraft: function () {
        if (!this.isStickerCalculator() || !this.options || !this.state) return;
        try {
            var self = this;
            var previousDraft = this.loadStickerDraft();
            var previousComponents = previousDraft && Array.isArray(previousDraft.components)
                ? previousDraft.components
                : [];
            var currentShape = this.options.calculator.item_shape;
            var isCurrentCircle = currentShape === 'circle';

            var components = this.options.components.map(function (comp, index) {
                var st = self.state[comp.id];
                if (!st) return null;

                var workQuantities = {};
                if (st.work_quantities) {
                    Object.keys(st.work_quantities).forEach(function (key) {
                        workQuantities[key] = st.work_quantities[key];
                    });
                }

                // Память размеров по формам: rect_* — для прямоугольных
                // и произвольной формы, circle_diameter_mm — для круглых.
                var previous = previousComponents[index] || null;
                var rectWidth = null;
                var rectHeight = null;
                var circleDiameter = null;

                if (isCurrentCircle) {
                    // На круглом калькуляторе обновляем только диаметр;
                    // прямоугольный размер остаётся из прошлого черновика.
                    circleDiameter = self.parseDraftNumber(st.width_mm);
                    if (previous) {
                        rectWidth = self.parseDraftNumber(previous.rect_width_mm);
                        rectHeight = self.parseDraftNumber(previous.rect_height_mm);
                    }
                } else {
                    // Прямоугольные и произвольная форма используют width/height.
                    rectWidth = self.parseDraftNumber(st.width_mm);
                    rectHeight = self.parseDraftNumber(st.height_mm);
                    if (previous) {
                        circleDiameter = self.parseDraftNumber(previous.circle_diameter_mm);
                    }
                }

                return {
                    print_combo: st.print_combo,
                    paper_id: st.paper_id,
                    width_mm: st.width_mm,
                    height_mm: st.height_mm,
                    lamination_enabled: !!st.lamination_enabled,
                    lamination_side: st.lamination_side,
                    film_id: st.film_id,
                    work_ids: Array.isArray(st.work_ids) ? st.work_ids.slice() : [],
                    work_quantities: workQuantities,
                    rect_width_mm: rectWidth,
                    rect_height_mm: rectHeight,
                    circle_diameter_mm: circleDiameter
                };
            });
            if (components.indexOf(null) !== -1) return;

            window.sessionStorage.setItem(this.stickerDraftKey, JSON.stringify({
                version: 1,
                item_shape: currentShape,
                circulation: this.state.circulation,
                components: components
            }));
        } catch (e) {
            // sessionStorage может быть недоступен (приватный режим и т.п.).
        }
    },

    /**
     * Загружает опции калькулятора (GET).
     * Возвращает Promise, чтобы после загрузки можно было строить форму.
     */
    loadOptions: function () {
        return fetch(this.config.optionsUrl, {
            method: 'GET',
            headers: { 'X-Requested-With': 'XMLHttpRequest' }
        })
        .then(r => {
            if (!r.ok) throw new Error('HTTP ' + r.status);
            return r.json();
        })
        .then(data => {
            if (!data.success) throw new Error(data.error || 'API вернул success: false');
            this.options = data;

            // Заполняем карту компонентов для быстрого доступа по id.
            this.componentsById = {};
            data.components.forEach(c => { this.componentsById[c.id] = c; });

            // Рендерим форму.
            this.renderForm();
        });
    },


    /**
     * Применяет сохранённые параметры наклеек к состоянию компонента
     * нового калькулятора. Переносятся только значения, доступные в цели.
     *
     * saved — состояние компонента из черновика;
     * savedShape — форма изделия исходного калькулятора.
     */
    applyStickerDraftToComponent: function (comp, st, saved, savedShape) {
        if (!saved) return;

        // Печать.
        if (saved.print_combo) {
            (comp.print_options || []).forEach(function (opt) {
                if (opt.value === saved.print_combo) st.print_combo = saved.print_combo;
            });
        }

        // Бумага.
        if (saved.paper_id !== null && saved.paper_id !== undefined) {
            (comp.papers || []).forEach(function (paper) {
                if (String(paper.id) === String(saved.paper_id)) {
                    st.paper_id = paper.id;
                }
            });
        }

        // Размер. Для каждой формы своя память: прямоугольные и
        // произвольная форма используют width/height, круглые — диаметр.
        var targetShape = this.options.calculator.item_shape;
        if (targetShape === 'circle') {
            var savedDiameter = this.parseDraftNumber(saved.circle_diameter_mm);
            // Если своего диаметра у круглого ещё нет, берём ширину только
            // из старого черновика самого круглого. Черновик от
            // прямоугольного/произвольной формы размер не подменяет:
            // остаётся значение, заданное в админке как размер по умолчанию.
            if (savedDiameter === null && savedShape === 'circle') {
                savedDiameter = this.parseDraftNumber(saved.width_mm);
            }
            if (savedDiameter !== null) {
                savedDiameter = Math.trunc(savedDiameter);
                var minDiameter = Math.max(comp.size.min_width_mm, comp.size.min_height_mm);
                var maxDiameter = Math.min(comp.size.max_width_mm, comp.size.max_height_mm);
                if (savedDiameter >= minDiameter && savedDiameter <= maxDiameter) {
                    st.width_mm = savedDiameter;
                    st.height_mm = savedDiameter;
                }
            }
        } else {
            var savedRectWidth = this.parseDraftNumber(saved.rect_width_mm);
            var savedRectHeight = this.parseDraftNumber(saved.rect_height_mm);
            var w;
            var h;
            if (savedRectWidth !== null && savedRectHeight !== null) {
                w = savedRectWidth;
                h = savedRectHeight;
            } else {
                // Совместимость со старым черновиком: берём текущие размеры
                // и, как раньше, превращаем диаметр в квадрат.
                w = this.parseDraftNumber(saved.width_mm);
                h = this.parseDraftNumber(saved.height_mm);
                if (savedShape === 'circle') {
                    h = w;
                }
            }
            if (w !== null) w = Math.trunc(w);
            if (h !== null) h = Math.trunc(h);
            if (
                w !== null && h !== null &&
                w >= comp.size.min_width_mm && w <= comp.size.max_width_mm &&
                h >= comp.size.min_height_mm && h <= comp.size.max_height_mm
            ) {
                st.width_mm = w;
                st.height_mm = h;
            }
        }

        // Ламинация. Включаем только если в целевом калькуляторе она есть
        // и выбранная бумага её допускает.
        var targetPaper = null;
        (comp.papers || []).forEach(function (paper) {
            if (String(paper.id) === String(st.paper_id)) targetPaper = paper;
        });
        var canLaminate = !!(comp.lamination && comp.lamination.enabled && targetPaper && targetPaper.allow_lamination);
        st.lamination_enabled = !!(canLaminate && saved.lamination_enabled);

        if (comp.lamination && comp.lamination.enabled) {
            if (saved.lamination_side) {
                (comp.lamination.sides || []).forEach(function (side) {
                    if (side.value === saved.lamination_side) st.lamination_side = saved.lamination_side;
                });
            }
            if (saved.film_id !== null && saved.film_id !== undefined) {
                (comp.lamination.films || []).forEach(function (film) {
                    if (String(film.id) === String(saved.film_id)) st.film_id = film.id;
                });
            }
        }

        // Отмеченные дополнительные работы.
        var savedWorkIds = Array.isArray(saved.work_ids) ? saved.work_ids : [];
        var selectedWorkIds = [];
        (comp.works || []).forEach(function (work) {
            var selected = savedWorkIds.some(function (id) {
                return String(id) === String(work.id);
            });
            if (selected) selectedWorkIds.push(work.id);
        });
        st.work_ids = selectedWorkIds;

        // Количества для работ с полем «Количество».
        if (saved.work_quantities && typeof saved.work_quantities === 'object') {
            (comp.quantity_works || []).forEach(function (qw) {
                var rawValue = saved.work_quantities[String(qw.id)];
                if (rawValue === undefined || rawValue === null) return;
                var quantity = parseInt(rawValue, 10);
                if (isFinite(quantity) && quantity >= 1) {
                    st.work_quantities[String(qw.id)] = quantity;
                }
            });
        }
    },

    // ========================================================================
    // 3. РЕНДЕР ФОРМЫ
    // ========================================================================

    /**
     * Строит форму по каждому компоненту.
     */
    renderForm: function () {
        var container = document.getElementById('wc-components-container');
        container.innerHTML = '';

        // Черновик параметров наклеек из предыдущего калькулятора (если есть).
        var stickerDraft = this.isStickerCalculator() ? this.loadStickerDraft() : null;

        // Тираж из черновика применяем, только если он допустим в новом калькуляторе.
        this._restoredCirculation = null;
        if (stickerDraft) {
            var calc = this.options.calculator;
            var circ = Number(stickerDraft.circulation);
            if (isFinite(circ) && circ >= calc.min_circulation && circ <= calc.max_circulation) {
                this._restoredCirculation = circ;
            }
        }

        // Для каждого компонента — свой блок.
        this.options.components.forEach((comp, index) => {
            // Инициализируем состояние компонента.
            // Определяем размер по умолчанию (из пресета или первый доступный)
            var defW = comp.size.min_width_mm;
            var defH = comp.size.min_height_mm;
            if (comp.default_size_preset_id && comp.size.presets.length) {
                var defPreset = comp.size.presets.find(p => p.id === comp.default_size_preset_id);
                if (defPreset) { defW = defPreset.w; defH = defPreset.h; }
            } else if (comp.size.presets.length) {
                defW = comp.size.presets[0].w; defH = comp.size.presets[0].h;
            }

            // У круглого изделия ширина и высота — это диаметр.
            if (this.options.calculator.item_shape === 'circle') {
                defH = defW;
            }

            // Проверяем, что печать по умолчанию разрешена в списке опций
            var defPrint = comp.print_options.length ? comp.print_options[0].value : null;
            if (comp.default_print_combo && comp.print_options.some(o => o.value === comp.default_print_combo)) {
                defPrint = comp.default_print_combo;
            }

            this.state[comp.id] = {
                print_combo: defPrint,
                paper_id: comp.default_paper_id || (comp.papers.length ? comp.papers[0].id : null),
                width_mm: defW,
                height_mm: defH,
                lamination_enabled: false,
                                lamination_side: (comp.lamination && comp.lamination.default_side) ? comp.lamination.default_side : 'single',
                film_id: (comp.lamination && comp.lamination.films.length) ? comp.lamination.films[0].id : null,
                work_ids: [],
                work_quantities: {}    // ID работы (строкой) → количество (число)
            };
            if (stickerDraft && stickerDraft.components && stickerDraft.components[index]) {
                this.applyStickerDraftToComponent(
                    comp,
                    this.state[comp.id],
                    stickerDraft.components[index],
                    stickerDraft.item_shape
                );
            }
            // Рендерим блок компонента и добавляем в контейнер.
            container.appendChild(this.buildComponentBlock(comp));
        });

        // Инициализируем глобальный тираж (общий для всего заказа).
        this.state.circulation = this.options.calculator.min_circulation;

        // Строим блок тиража (селект пресетов + поле ввода + подсказка).
        this.buildCirculationBlock();

        // Технические требования под карточкой тиража — только на сайте.
        this.setupTechnicalRequirements();

        // Если калькулятор многостраничный — показываем блок многостраничных полей.
        if (this.options.calculator.product_type === 'multipage') {
            this.setupMultipageFields();
        }

        // Первичная отрисовка SVG-превью.
        this.updateSizePreview();

        // Показываем «Ожидание расчёта» (знак вопроса + серая неактивная кнопка).
        // Реальную цену подставит первый вызов onCalculate() из init().
        this.resetResult();

        // Флаги для авто-пересчёта.
        // needsRecalc — были ли изменения формы с момента последнего расчёта.
        // recalcInProgress — защита от параллельных запросов.
        this.state.needsRecalc = false;
        this.state.recalcInProgress = false;

        // lastProschetId — id последнего созданного просчёта: его забирают
        // кнопки «Создать новый заказ» и «Добавить в имеющийся».
        // createInProgress — защита от повторного создания просчёта.
        this.state.lastProschetId = null;
        this.state.createInProgress = false;
    },

    /**
     * Строит DOM-блок одного печатного компонента.
     */
    buildComponentBlock: function (comp) {
        var block = document.createElement('div');
        block.className = 'wc-component';
        block.dataset.componentId = comp.id;

        // 1. Блок размера (селект пресетов + поля ширины/высоты).
        block.appendChild(this.buildSizeBlock(comp));

        // 2. Блок печати (выбор комбинации color/bw + single/duplex).
        // Если разрешена только одна комбинация, поле не показываем:
        // значение всё равно берётся из print_options в state.
        if (comp.print_options.length > 1) {
            block.appendChild(this.buildPrintBlock(comp));
        }

        // 3. Блок бумаги (выпадающий список доступных бумаг).
        if (comp.papers.length) {
            block.appendChild(this.buildPaperBlock(comp));
        }

        // 4. Блок ламинации (галочка + сторона + плёнка).
        if (comp.lamination && comp.lamination.enabled) {
            block.appendChild(this.buildLaminationBlock(comp));
        }

        // 5. Блок опциональных работ (галочки).
        // Always-on работы в форме не показываем, но они участвуют в расчёте.
        if (comp.works.length) {
            block.appendChild(this.buildWorksBlock(comp));
        }

        // 6. Блок «Количество макетов» — для работ с флагом show_quantity.
        // Идёт после галочек, одним подблоком.
        if (comp.quantity_works && comp.quantity_works.length) {
            block.appendChild(this.buildQuantityWorksBlock(comp));
        }

        return block;
    },

    /**
     * Блок размера.
     * Логика:
     * - Выпадающий список: пресеты + «Свой размер».
     * - Поля ширины/высоты всегда видны; при выборе пресета в них
     *   подставляются его размеры.
     * - При ручном вводе подбирается подходящий пресет, иначе «Свой размер».
     * - Поля принимают только целые значения.
     * - Валидация: при вводе меньше min / больше max — красная рамка
     *   и постоянная подсказка. Значение НЕ подставляется.
     */
    buildSizeBlock: function (comp) {
        var field = document.createElement('div');
        field.className = 'wc-field';

        // Круглое изделие: вместо ширины и высоты — один диаметр.
        var isCircle = this.options.calculator.item_shape === 'circle';

        var label = document.createElement('label');
        label.textContent = isCircle ? 'Диаметр (мм)' : 'Размер (мм)';
        field.appendChild(label);

        var hasPresets = comp.size.presets.length > 0;
        var sizeWidget = null;
        var selfSize = this;

        function findPresetValue() {
            if (!hasPresets) return 'custom';
            var current = selfSize.state[comp.id];
            for (var i = 0; i < comp.size.presets.length; i++) {
                var preset = comp.size.presets[i];
                if (
                    Math.abs(preset.w - current.width_mm) < 0.0001 &&
                    Math.abs(preset.h - current.height_mm) < 0.0001
                ) {
                    return 'preset_' + i;
                }
            }
            return 'custom';
        }

        function limitToInteger(input) {
            input.setAttribute('inputmode', 'numeric');
            input.addEventListener('keydown', function (e) {
                if (e.key === '.' || e.key === ',' || e.key === 'e' || e.key === 'E') {
                    e.preventDefault();
                }
            });
            input.addEventListener('input', function () {
                var value = parseFloat(input.value);
                if (isFinite(value) && value !== Math.trunc(value)) {
                    input.value = String(Math.trunc(value));
                }
            });
        }

        // Сам выпадающий список создаётся ниже, после полей ширины/высоты:
        // ему нужны ссылки на row и inputs.

        // --- Ряд полей ширины/высоты (всегда виден) ---
        // У круга списка размеров нет: всегда видно одно поле «Диаметр».
        var row = document.createElement('div');
        row.className = 'wc-size-row';

        // ===== ЯЧЕЙКА ШИРИНЫ =====
        var wCell = document.createElement('div');
        wCell.className = 'wc-size-cell';

        var wInput = document.createElement('input');
        wInput.type = 'number';
        wInput.min = comp.size.min_width_mm;
        wInput.max = comp.size.max_width_mm;
        wInput.step = '1';
        wInput.value = this.state[comp.id].width_mm;
        wInput.dataset.field = 'width';
        wInput.dataset.componentId = comp.id;
        limitToInteger(wInput);

        // При каждом изменении:
        //  - обновляем state,
        //  - перерисовываем превью,
        //  - помечаем форму изменённой (сбрасывает цену на «Ожидание расчёта»),
        //  - валидируем (красная рамка + подсказка при ошибке),
        //  - ставим таймер на автопересчёт (debounce 1 секунда).
        wInput.addEventListener('input', () => {
            var v = parseFloat(wInput.value) || 0;
            this.state[comp.id].width_mm = v;
            // У круга диаметр задаёт и ширину, и высоту.
            if (isCircle) {
                this.state[comp.id].height_mm = v;
            }
            if (sizeWidget) {
                sizeWidget.setValue(findPresetValue());
            }
            this.updateSizePreview();
            this.markDirty();
            this.validateSizeField(comp, 'width', wInput, wCell);
            this.scheduleAutoRecalc();
        });
        // Enter = завершить ввод (для удобства и для запуска быстрого пересчёта).
        wInput.addEventListener('keydown', (e) => {
            if (e.key === 'Enter') { e.preventDefault(); wInput.blur(); }
        });
        wCell.appendChild(wInput);
        row.appendChild(wCell);

        // Разделитель «×» и поле высоты — только для не-круглых изделий.
        var hCell = null;
        var hInput = null;
        if (!isCircle) {
            var sep = document.createElement('span');
            sep.className = 'wc-size-sep';
            sep.textContent = '×';
            row.appendChild(sep);

            // ===== ЯЧЕЙКА ВЫСОТЫ =====
            hCell = document.createElement('div');
            hCell.className = 'wc-size-cell';

            hInput = document.createElement('input');
            hInput.type = 'number';
            hInput.min = comp.size.min_height_mm;
            hInput.max = comp.size.max_height_mm;
            hInput.step = '1';
            hInput.value = this.state[comp.id].height_mm;
            hInput.dataset.field = 'height';
            hInput.dataset.componentId = comp.id;
            limitToInteger(hInput);

            hInput.addEventListener('input', () => {
                this.state[comp.id].height_mm = parseFloat(hInput.value) || 0;
                if (sizeWidget) {
                    sizeWidget.setValue(findPresetValue());
                }
                this.updateSizePreview();
                this.markDirty();
                this.validateSizeField(comp, 'height', hInput, hCell);
                this.scheduleAutoRecalc();
            });
            hInput.addEventListener('keydown', (e) => {
                if (e.key === 'Enter') { e.preventDefault(); hInput.blur(); }
            });
            hCell.appendChild(hInput);
            row.appendChild(hCell);
        }

        field.appendChild(row);

        // --- Кастомный выпадающий список размера ---
        // Только для не-круглых изделий: у круга вместо списка одно поле.
        if (!isCircle) {
            var sizeOptions = [];
            if (hasPresets) {
                comp.size.presets.forEach(function (p, index) {
                    sizeOptions.push({
                        value: 'preset_' + index,
                        label: p.label,
                        w: p.w,
                        h: p.h,
                    });
                });
            }
            sizeOptions.push({ value: 'custom', label: 'Свой размер' });

            // Выбранный пресет определяем по текущим размерам из state:
            // так после переноса параметров покажется либо подходящий пресет,
            // либо «Свой размер» с полями ширины/высоты.
            var selectedSize = findPresetValue();
            sizeWidget = this._buildDropdown(
                sizeOptions,
                selectedSize,
                function (value, opt) {
                    if (value === 'custom') {
                        // Поля всегда видны; подставляем текущие значения,
                        // чтобы клиент мог их сразу править.
                        wInput.value = selfSize.state[comp.id].width_mm;
                        if (hInput) {
                            hInput.value = selfSize.state[comp.id].height_mm;
                        }
                    } else {
                        // Пресет — берём ширину/высоту из опции и обновляем
                        // видимые поля, не скрывая их.
                        selfSize.state[comp.id].width_mm = opt.w;
                        selfSize.state[comp.id].height_mm = opt.h;
                        wInput.value = opt.w;
                        if (hInput) {
                            hInput.value = opt.h;
                        }
                        selfSize.validateSizeField(comp, 'width', wInput, wCell);
                        if (hInput) {
                            selfSize.validateSizeField(comp, 'height', hInput, hCell);
                        }
                        selfSize.updateSizePreview();
                    }
                    selfSize.markDirty();
                    selfSize.scheduleAutoRecalc();
                }
            );
            field.insertBefore(sizeWidget.container, row);
        }

        // Подсказка о допустимом диапазоне размеров.
        var hint = document.createElement('div');
        hint.className = 'wc-hint';
        if (isCircle) {
            // Диаметр должен попадать в оба диапазона — берём пересечение.
            hint.textContent = 'от ' +
                this.formatMm(Math.max(comp.size.min_width_mm, comp.size.min_height_mm)) +
                ' до ' +
                this.formatMm(Math.min(comp.size.max_width_mm, comp.size.max_height_mm)) +
                ' мм';
        } else {
            hint.textContent = 'от ' + this.formatMm(comp.size.min_width_mm) + '×' + this.formatMm(comp.size.min_height_mm) +
                              ' до ' + this.formatMm(comp.size.max_width_mm) + '×' + this.formatMm(comp.size.max_height_mm) + ' мм';
        }
        field.appendChild(hint);

        return field;
    },

    /**
     * Универсальный кастомный выпадающий список (без категорий).
     *
     * Использует те же классы и поведение, что и список бумаги:
     * кнопка-триггер, меню, подсветка выбранного, клик мимо/Escape.
     *
     * options       — [{ value, label, ... }]
     * selectedValue — выбранное значение
     * onChange      — вызывается только при выборе пользователем
     * opts          — { className } — дополнительный класс контейнера
     */
    _buildDropdown: function (options, selectedValue, onChange, opts) {
        var self = this;
        opts = opts || {};

        var container = document.createElement('div');
        container.className = 'wc-paper-select' + (opts.className ? ' ' + opts.className : '');

        var trigger = document.createElement('button');
        trigger.type = 'button';
        trigger.className = 'wc-paper-trigger';
        trigger.setAttribute('aria-haspopup', 'listbox');
        trigger.setAttribute('aria-expanded', 'false');

        var triggerText = document.createElement('span');
        triggerText.className = 'wc-paper-trigger-text';

        var arrow = document.createElement('span');
        arrow.className = 'wc-paper-arrow';
        arrow.textContent = '▼';

        trigger.appendChild(triggerText);
        trigger.appendChild(arrow);
        container.appendChild(trigger);

        var menu = document.createElement('div');
        menu.className = 'wc-paper-menu';
        menu.setAttribute('role', 'listbox');
        container.appendChild(menu);

        var items = {};

        options.forEach(function (opt) {
            var item = document.createElement('div');
            item.className = 'wc-paper-item wc-paper-item--flat';
            item.setAttribute('role', 'option');
            item.dataset.value = opt.value;
            item.title = opt.label;
            item.textContent = opt.label;

            item.addEventListener('click', function (e) {
                e.stopPropagation();
                widget.setValue(opt.value);
                self._closePaperMenu(widget);
                if (typeof onChange === 'function') {
                    onChange(opt.value, opt);
                }
            });

            menu.appendChild(item);
            items[String(opt.value)] = item;
        });

        var widget = {
            container: container,
            trigger: trigger,
            triggerText: triggerText,
            menu: menu,
            items: items,
            value: null,

            setValue: function (value) {
                var key = String(value);
                var found = null;
                options.forEach(function (o) {
                    if (String(o.value) === key) found = o;
                });
                if (!found) return;

                this.value = found.value;
                triggerText.textContent = found.label;
                triggerText.title = found.label;

                Object.keys(items).forEach(function (k) {
                    items[k].classList.toggle('is-selected', k === key);
                    items[k].setAttribute('aria-selected', k === key ? 'true' : 'false');
                });
            }
        };

        trigger.addEventListener('click', function (e) {
            e.stopPropagation();
            self._togglePaperMenu(widget);
        });

        container.addEventListener('keydown', function (e) {
            if (e.key === 'Escape') {
                self._closePaperMenu(widget);
                trigger.focus();
            }
        });

        document.addEventListener('click', function (e) {
            if (!container.contains(e.target)) {
                self._closePaperMenu(widget);
            }
        });

        widget.setValue(selectedValue);
        return widget;
    },

    /**
     * Блок выбора комбинации печати (color_single, bw_duplex и т.п.).
     */
    buildPrintBlock: function (comp) {
        var field = document.createElement('div');
        field.className = 'wc-field';

        var label = document.createElement('label');
        label.textContent = 'Печать';
        field.appendChild(label);

        var self = this;
        var options = comp.print_options.map(function (opt) {
            return { value: opt.value, label: opt.label };
        });

        var widget = this._buildDropdown(
            options,
            this.state[comp.id].print_combo,
            function (value) {
                self.state[comp.id].print_combo = value;
                self.markDirty();
                self.scheduleAutoRecalc();
            }
        );
        field.appendChild(widget.container);

        return field;
    },

    /**
     * Блок бумаги: кастомный выпадающий список с категориями.
     * Сделан по мотивам списка бумаги на /proschety/, но:
     *   • категории свои, из WebCalculatorPaperCategory;
     *   • без цен за лист (клиентский калькулятор);
     *   • меню в два раза шире, чем в просчётах.
     */
    buildPaperBlock: function (comp) {
        var field = document.createElement('div');
        field.className = 'wc-field';

        var label = document.createElement('label');
        label.textContent = 'Материал';
        field.appendChild(label);

        var widget = this._buildPaperWidget(comp);
        field.appendChild(widget.container);

        // Ссылки для syncPaperForLamination и подсказки.
        comp._paperField = field;
        comp._paperWidget = widget;

        return field;
    },

    /**
     * Строит кастомный дропдаун бумаги.
     * Возвращает объект с элементами и методом setValue(id).
     */
    _buildPaperWidget: function (comp) {
        var self = this;
        var container = document.createElement('div');
        container.className = 'wc-paper-select';

        var trigger = document.createElement('button');
        trigger.type = 'button';
        trigger.className = 'wc-paper-trigger';
        trigger.setAttribute('aria-haspopup', 'listbox');
        trigger.setAttribute('aria-expanded', 'false');

        var triggerText = document.createElement('span');
        triggerText.className = 'wc-paper-trigger-text';

        var arrow = document.createElement('span');
        arrow.className = 'wc-paper-arrow';
        arrow.textContent = '▼';

        trigger.appendChild(triggerText);
        trigger.appendChild(arrow);
        container.appendChild(trigger);

        var menu = document.createElement('div');
        menu.className = 'wc-paper-menu';
        menu.setAttribute('role', 'listbox');
        container.appendChild(menu);

        var items = {};        // paperId -> DOM-элемент
        var groups = [];       // { id, titleEl, itemsEl, iconEl }
        var currentGroupId = null;
        var groupNode = null;

        // Плоские группы: API уже отдаёт бумаги в нужном порядке,
        // поэтому просто идём по списку и начинаем новую группу
        // при смене category_id.
        comp.papers.forEach(function (p) {
            var gid = (p.category_id === null || p.category_id === undefined)
                ? '__none__'
                : String(p.category_id);

            if (gid !== currentGroupId) {
                var group = document.createElement('div');
                group.className = 'wc-paper-group';

                var title = document.createElement('div');
                title.className = 'wc-paper-group-title';

                var icon = document.createElement('span');
                icon.className = 'toggle-icon';
                icon.textContent = '▶';

                var titleText = document.createElement('span');
                titleText.textContent = p.category_name || 'Без категории';

                title.appendChild(icon);
                title.appendChild(titleText);

                var itemsBox = document.createElement('div');
                itemsBox.className = 'wc-paper-group-items';
                itemsBox.style.display = 'none';

                group.appendChild(title);
                group.appendChild(itemsBox);
                menu.appendChild(group);

                groupNode = { id: gid, titleEl: title, itemsEl: itemsBox, iconEl: icon };
                groups.push(groupNode);
                currentGroupId = gid;

                title.addEventListener('click', function () {
                    var expanded = this.classList.contains('expanded');
                    var box = this.nextElementSibling;
                    var ic = this.querySelector('.toggle-icon');
                    if (expanded) {
                        this.classList.remove('expanded');
                        box.style.display = 'none';
                        ic.textContent = '▶';
                    } else {
                        this.classList.add('expanded');
                        box.style.display = 'block';
                        ic.textContent = '▼';
                    }
                });
            }

            var item = document.createElement('div');
            item.className = 'wc-paper-item';
            item.setAttribute('role', 'option');
            item.dataset.paperId = p.id;
            item.title = p.name;
            item.textContent = p.name;

            item.addEventListener('click', function (e) {
                e.stopPropagation();
                if (item.classList.contains('is-disabled')) return;

                var st = self.state[comp.id];
                st.paper_id = p.id;
                widget.setValue(p.id);
                self._closePaperMenu(widget);
                self.updateMaterialPreviews(comp);
                self.markDirty();
                self.scheduleAutoRecalc();
            });

            groupNode.itemsEl.appendChild(item);
            items[String(p.id)] = item;
        });

        // Начальное значение — из state (default_paper или первая бумага).
        var widget = {
            container: container,
            trigger: trigger,
            triggerText: triggerText,
            menu: menu,
            items: items,
            groups: groups,
            value: null,

            setValue: function (paperId) {
                var pid = String(paperId);
                var paper = null;
                comp.papers.forEach(function (p) {
                    if (String(p.id) === pid) paper = p;
                });
                if (!paper) return;

                this.value = paper.id;
                triggerText.textContent = paper.name;
                triggerText.title = paper.name;

                Object.keys(items).forEach(function (key) {
                    items[key].classList.toggle('is-selected', key === pid);
                    items[key].setAttribute('aria-selected', key === pid ? 'true' : 'false');
                });

                // Раскрываем группу с выбранной бумагой.
                var gid = (paper.category_id === null || paper.category_id === undefined)
                    ? '__none__'
                    : String(paper.category_id);
                groups.forEach(function (g) {
                    var expand = g.id === gid;
                    g.titleEl.classList.toggle('expanded', expand);
                    g.itemsEl.style.display = expand ? 'block' : 'none';
                    g.iconEl.textContent = expand ? '▼' : '▶';
                });
            }
        };

        // Открытие/закрытие меню.
        trigger.addEventListener('click', function (e) {
            e.stopPropagation();
            self._togglePaperMenu(widget);
        });

        // Escape закрывает меню.
        container.addEventListener('keydown', function (e) {
            if (e.key === 'Escape') {
                self._closePaperMenu(widget);
                trigger.focus();
            }
        });

        // Клик мимо — закрыть.
        document.addEventListener('click', function (e) {
            if (!container.contains(e.target)) {
                self._closePaperMenu(widget);
            }
        });

        widget.setValue(this.state[comp.id].paper_id);
        return widget;
    },

    _togglePaperMenu: function (widget) {
        if (!widget) return;
        if (widget.menu.classList.contains('is-open')) {
            this._closePaperMenu(widget);
            return;
        }

        // Закрываем другие открытые списки (их может быть несколько:
        // бумага, размер, печать, тираж и т.д.).
        document.querySelectorAll('.wc-paper-select.is-open').forEach(function (el) {
            if (el !== widget.container) {
                el.classList.remove('is-open');
                var t = el.querySelector('.wc-paper-trigger');
                if (t) t.setAttribute('aria-expanded', 'false');
            }
        });

        widget.menu.classList.add('is-open');
        widget.container.classList.add('is-open');
        widget.trigger.setAttribute('aria-expanded', 'true');
    },

    _closePaperMenu: function (widget) {
        if (!widget) return;
        widget.menu.classList.remove('is-open');
        widget.container.classList.remove('is-open');
        widget.trigger.setAttribute('aria-expanded', 'false');
    },

    /**
     * Закрывает все раскрытые кастомные списки калькулятора.
     * Используется при уходе фокуса из iframe — например, когда
     * пользователь кликнул по родительской странице вне калькулятора.
     */
    _closeAllPaperMenus: function () {
        document.querySelectorAll('.wc-paper-select.is-open').forEach(function (el) {
            el.classList.remove('is-open');
            var menu = el.querySelector('.wc-paper-menu');
            if (menu) menu.classList.remove('is-open');
            var trigger = el.querySelector('.wc-paper-trigger');
            if (trigger) trigger.setAttribute('aria-expanded', 'false');
        });
    },

    /**
     * Блок ламинации: галочка «С ламинацией» + выбор стороны и плёнки.
     */
    buildLaminationBlock: function (comp) {
        var field = document.createElement('div');
        field.className = 'wc-field wc-lamination-field';

        var layout = document.createElement('div');
        layout.className = 'wc-lamination-layout';

        var main = document.createElement('div');
        main.className = 'wc-lamination-main';
        layout.appendChild(main);

        // Галочка «С ламинацией».
        var chk = document.createElement('label');
        chk.className = 'wc-checkbox';

        var chkInput = document.createElement('input');
        chkInput.type = 'checkbox';
        chkInput.checked = this.state[comp.id].lamination_enabled;
        chk.appendChild(chkInput);

        var chkText = document.createElement('span');
        chkText.textContent = 'С ламинацией';
        chk.appendChild(chkText);

        main.appendChild(chk);

        // Дополнительные поля (сторона, плёнка) — видимы, только если галочка.
        var extra = document.createElement('div');
        extra.style.display = this.state[comp.id].lamination_enabled ? 'block' : 'none';
        extra.style.marginTop = '0.75rem';

        // --- Сторона (если разрешено больше одной) ---
        if (comp.lamination.sides.length > 1) {
            var sideField = document.createElement('div');
            sideField.className = 'wc-field';

            var sideLabel = document.createElement('label');
            sideLabel.textContent = 'Сторона';
            sideField.appendChild(sideLabel);

            var selfSide = this;
            var sideOptions = comp.lamination.sides.map(function (s) {
                return { value: s.value, label: s.label };
            });
            var sideWidget = this._buildDropdown(
                sideOptions,
                this.state[comp.id].lamination_side,
                function (value) {
                    selfSide.state[comp.id].lamination_side = value;
                    selfSide.markDirty();
                    selfSide.scheduleAutoRecalc();
                }
            );
            sideField.appendChild(sideWidget.container);
            extra.appendChild(sideField);
        }

        // --- Плёнка ---
        if (comp.lamination.films.length) {
            var filmField = document.createElement('div');
            filmField.className = 'wc-field wc-lamination-film';

            var filmLabel = document.createElement('label');
            filmLabel.textContent = 'Плёнка';
            filmField.appendChild(filmLabel);

            var selfFilm = this;
            var filmOptions = comp.lamination.films.map(function (f) {
                return { value: String(f.id), label: f.name };
            });
            var filmWidget = this._buildDropdown(
                filmOptions,
                String(this.state[comp.id].film_id),
                function (value) {
                    selfFilm.state[comp.id].film_id = parseInt(value, 10);
                    selfFilm.markDirty();
                    selfFilm.scheduleAutoRecalc();
                },
                { className: 'wc-film-select' }
            );
            filmField.appendChild(filmWidget.container);
            extra.appendChild(filmField);
        }

        main.appendChild(extra);

        // Превью материалов — только в клиентском iframe на сайте.
        if (this.isEmbedded) {
            var previews = document.createElement('div');
            previews.className = 'wc-material-previews';
            previews.style.display = 'none';
            layout.appendChild(previews);
            comp._materialPreviewsWrap = previews;
        }

        // --- Обработчик галочки ---
        chkInput.addEventListener('change', () => {
            var enabled = chkInput.checked;
            this.state[comp.id].lamination_enabled = enabled;
            extra.style.display = enabled ? 'block' : 'none';
            this.markDirty();
            // Переключаем/приглушаем бумаги под новое состояние ламинации.
            this.syncPaperForLamination(comp);
        });

        // Клик по всей строке «С ламинацией», а не только по квадратику.
        chk.addEventListener('click', function (e) {
            if (e.target === chkInput) return;
            e.preventDefault();
            chkInput.checked = !chkInput.checked;
            chkInput.dispatchEvent(new Event('change', { bubbles: true }));
        });

        field.appendChild(layout);

        // Приводим список бумаг в соответствие с текущим состоянием
        // галочки (на случай, если ламинация включена по умолчанию).
        this.syncPaperForLamination(comp);
        this.updateMaterialPreviews(comp);

        return field;
    },

    /**
     * Приводит список бумаг в соответствие с галочкой «С ламинацией»:
     *   • пока ламинация включена — неподходящие бумаги недоступны
     *     (disabled), чтобы клиент не выбрал заведомо неверную;
     *   • если выбранная бумага не подходит — переключаем на первый
     *     подходящий материал в списке (с самого верха списка).
     *
     * Вызывается при переключении галочки и один раз при построении формы.
     */
    syncPaperForLamination: function (comp) {
        var st = this.state[comp.id];
        var widget = comp._paperWidget;
        if (!widget) return;

        var enabled = !!st.lamination_enabled;

        // 1. Неподходящие бумаги недоступны, пока включена ламинация.
        comp.papers.forEach(function (paper) {
            var item = widget.items[String(paper.id)];
            if (!item) return;
            var disabled = enabled && !paper.allow_lamination;
            item.classList.toggle('is-disabled', disabled);
            item.setAttribute('aria-disabled', disabled ? 'true' : 'false');
        });

        if (!enabled) return;

        // 2. Текущая бумага подходит — ничего не меняем.
        var current = null;
        for (var j = 0; j < comp.papers.length; j++) {
            if (comp.papers[j].id === st.paper_id) { current = comp.papers[j]; break; }
        }
        if (current && current.allow_lamination) return;

        // 3. Ищем первый подходящий материал в списке — с самого верха,
        //    независимо от того, какой материал был выбран раньше.
        var target = null;
        for (var n = 0; n < comp.papers.length; n++) {
            if (comp.papers[n].allow_lamination) { target = comp.papers[n]; break; }
        }
        // Сюда не попадём: если подходящих бумаг нет, блок ламинации
        // сервер вообще не отдаёт, и эта функция не вызывается.
        if (!target) return;

        // 4. Переключаем бумагу, показываем подсказку и пересчитываем цену.
        st.paper_id = target.id;
        widget.setValue(target.id);
        this.updateMaterialPreviews(comp);
        this.flashFieldHint(
            comp._paperField,
            'Материал автоматически заменён на подходящий для ламинации'
        );
        this.scheduleAutoRecalc();
    },

    /**
     * Показывает превью выбранного материала в клиентском калькуляторе.
     * В ИС и во внутреннем iframe блок не создаётся.
     */
    updateMaterialPreviews: function (comp) {
        var wrap = comp._materialPreviewsWrap;
        if (!wrap) return;

        if (!this.isEmbedded) {
            wrap.style.display = 'none';
            wrap.innerHTML = '';
            return;
        }

        var st = this.state[comp.id];
        var paper = null;
        for (var i = 0; i < comp.papers.length; i++) {
            if (String(comp.papers[i].id) === String(st.paper_id)) {
                paper = comp.papers[i];
                break;
            }
        }

        var images = paper && Array.isArray(paper.images) ? paper.images.slice(0, 2) : [];
        wrap.innerHTML = '';
        if (!images.length) {
            wrap.style.display = 'none';
            return;
        }

        wrap.style.display = '';
        var self = this;
        images.forEach(function (imgData) {
            if (!imgData) return;
            var previewUrl = imgData.preview || imgData.full || '';
            if (!previewUrl) return;
            var fullUrl = imgData.full || previewUrl;

            var button = document.createElement('button');
            button.type = 'button';
            button.className = 'wc-material-preview';
            button.setAttribute('aria-label', 'Открыть изображение материала');

            var image = document.createElement('img');
            image.src = previewUrl;
            image.alt = (paper && paper.name) ? paper.name : 'Материал';
            image.loading = 'lazy';
            image.draggable = false;
            image.addEventListener('error', function () {
                button.remove();
                if (!wrap.querySelector('.wc-material-preview')) {
                    wrap.style.display = 'none';
                }
            });

            button.appendChild(image);
            button.addEventListener('click', function (e) {
                e.preventDefault();
                e.stopPropagation();
                self.openMaterialPreview(fullUrl, image.alt);
            });
            wrap.appendChild(button);
        });

        if (!wrap.querySelector('.wc-material-preview')) {
            wrap.style.display = 'none';
        }
    },

    /**
     * Модалка с полной картинкой материала внутри iframe калькулятора.
     */
    openMaterialPreview: function (src, altText) {
        if (!src) return;

        var modal = document.getElementById('wc-material-modal');
        if (!modal) {
            modal = document.createElement('div');
            modal.id = 'wc-material-modal';
            modal.className = 'wc-material-modal';
            modal.setAttribute('role', 'dialog');
            modal.setAttribute('aria-modal', 'true');
            modal.setAttribute('aria-hidden', 'true');

            var dialog = document.createElement('div');
            dialog.className = 'wc-material-modal__dialog';

            var closeBtn = document.createElement('button');
            closeBtn.type = 'button';
            closeBtn.className = 'wc-material-modal__close';
            closeBtn.setAttribute('aria-label', 'Закрыть');
            closeBtn.textContent = '×';

            var image = document.createElement('img');
            image.className = 'wc-material-modal__image';
            image.alt = 'Материал';

            dialog.appendChild(closeBtn);
            dialog.appendChild(image);
            modal.appendChild(dialog);
            document.body.appendChild(modal);

            function hideModal() {
                modal.classList.remove('is-open');
                modal.setAttribute('aria-hidden', 'true');
            }

            closeBtn.addEventListener('click', hideModal);
            modal.addEventListener('click', function (e) {
                if (e.target === modal) hideModal();
            });
            document.addEventListener('keydown', function (e) {
                if (e.key === 'Escape' && modal.classList.contains('is-open')) {
                    hideModal();
                }
            });
        }

        var modalImage = modal.querySelector('.wc-material-modal__image');
        if (!modalImage) return;

        // Сразу скрываем окно: пока новая картинка не загружена, в нём
        // не должна мелькать предыдущая.
        modal.classList.remove('is-open');
        modal.setAttribute('aria-hidden', 'true');

        var self = this;
        var requestId = (this._materialPreviewRequestId || 0) + 1;
        this._materialPreviewRequestId = requestId;

        var preloader = new Image();
        preloader.onload = function () {
            if (self._materialPreviewRequestId !== requestId) return;
            modalImage.src = src;
            modalImage.alt = altText || 'Материал';
            // Принудительно фиксируем начальное состояние, чтобы переход
            // сработал и при самом первом открытии модалки.
            void modal.offsetWidth;
            modal.classList.add('is-open');
            modal.setAttribute('aria-hidden', 'false');
        };
        preloader.onerror = function () {
            // Если полная картинка не загрузилась, окно остаётся закрытым.
        };
        preloader.src = src;
    },

    /**
     * Блок опциональных работ (галочки).
     */
    buildWorksBlock: function (comp) {
        var field = document.createElement('div');
        field.className = 'wc-field';

        var self = this;

        comp.works.forEach(function (w) {
            // Строка работы: чекбокс + название + (опционально) иконка «?».
            // Оборачиваем в div, потому что рядом с label будет ещё иконка,
            // а label не может содержать интерактивные элементы внутри себя
            // (клик по ним срабатывал бы как переключение чекбокса).
            var row = document.createElement('div');
            row.className = 'wc-work-row';

            var wrap = document.createElement('label');
            wrap.className = 'wc-checkbox';

            var input = document.createElement('input');
            input.type = 'checkbox';
            input.value = w.id;
            input.checked = (self.state[comp.id].work_ids || []).indexOf(w.id) !== -1;
            input.addEventListener('change', function () {
                var st = self.state[comp.id];
                var wid = w.id;
                if (input.checked) {
                    if (st.work_ids.indexOf(wid) === -1) st.work_ids.push(wid);
                } else {
                    st.work_ids = st.work_ids.filter(function (id) { return id !== wid; });
                }
                // Работа может влиять на превью (например, скругление углов).
                self.updateSizePreview();
                self.markDirty();
            });
            wrap.appendChild(input);

            var span = document.createElement('span');
            span.textContent = w.name;
            wrap.appendChild(span);

            row.appendChild(wrap);

            // ===== Иконка «?» — только для работы «Скругление углов» =====
            if (w.name === 'Скругление углов') {
                var hintIcon = document.createElement('span');
                hintIcon.className = 'wc-work-hint-icon';
                hintIcon.textContent = '?';
                hintIcon.title = 'Что это?';
                hintIcon.addEventListener('click', function (e) {
                    e.stopPropagation();
                    var wasOpen = !!row.querySelector('.wc-field-hint');
                    // Закрываем все открытые подсказки (и работ, и количества).
                    document.querySelectorAll('.wc-work-row .wc-field-hint').forEach(function (h) {
                        if (h.parentNode) h.parentNode.removeChild(h);
                    });
                    if (wasOpen) return;    // повторный клик — просто закрыли

                    var hint = document.createElement('div');
                    hint.className = 'wc-field-hint';
                    hint.textContent = 'Скругление четырёх углов, радиус скругления 4 мм.';
                    row.appendChild(hint);
                });
                row.appendChild(hintIcon);
            }

            field.appendChild(row);
        });

        return field;
    },



    /**
     * Блок «Количество макетов» — по строке на каждую работу с флагом
     * show_quantity. Внутри строки: подпись, выпадающий список пресетов
     * (или «Свой вариант») и, если выбран «Свой вариант», — числовое поле.
     *
     * По умолчанию количество = 1.
     */
    buildQuantityWorksBlock: function (comp) {
        var field = document.createElement('div');
        field.className = 'wc-field';
        field.style.marginTop = '0.6rem';

        var self = this;
        var calc = this.options.calculator;
        var presets = calc.quantity_presets || [];

        comp.quantity_works.forEach(function (qw) {
            var workIdStr = String(qw.id);

            // Инициализация количества в state (дефолт 1).
            if (typeof self.state[comp.id].work_quantities[workIdStr] === 'undefined') {
                self.state[comp.id].work_quantities[workIdStr] = qw.default_quantity || 1;
            }

            // Обёртка одной строки.
            var row = document.createElement('div');
            row.className = 'wc-quantity-row';
            row.style.marginBottom = '0.6rem';

            // Подпись + иконка «?». Название и подсказку задаёт админка
            // (у связки компонент ↔ работа); по умолчанию — «Количество макетов».
            var labelLine = document.createElement('div');
            labelLine.className = 'wc-quantity-label-line';

            var label = document.createElement('label');
            label.textContent = qw.label || 'Количество макетов';
            labelLine.appendChild(label);

            // Иконка «?» — только если для поля задана подсказка.
            var hintIcon = null;
            if (qw.hint) {
                hintIcon = document.createElement('span');
                hintIcon.className = 'wc-quantity-hint-icon';
                hintIcon.textContent = '?';
                hintIcon.title = 'Что это?';
                labelLine.appendChild(hintIcon);
            }

            row.appendChild(labelLine);

            // Варианты: пресеты + «Свой вариант».
            var qtyOptions = (presets || []).map(function (v) {
                return { value: String(v), label: v + ' шт.' };
            });
            qtyOptions.push({ value: 'custom', label: 'Свой вариант' });

            // Текущее значение: пресет или «свой вариант».
            var initialVal = self.state[comp.id].work_quantities[workIdStr];
            var selectedQty = 'custom';
            (presets || []).forEach(function (v) {
                if (parseInt(v, 10) === initialVal) {
                    selectedQty = String(v);
                }
            });

            // Поле ручного ввода (скрыто, если выбран пресет).
            var inputWrap = document.createElement('div');
            inputWrap.className = 'wc-quantity-input-wrap';
            inputWrap.style.display = selectedQty === 'custom' ? 'block' : 'none';
            inputWrap.style.marginTop = '0.4rem';

            var input = document.createElement('input');
            input.type = 'number';
            input.min = 1;
            input.step = 1;
            input.value = initialVal;
            inputWrap.appendChild(input);

            // Кастомный выпадающий список.
            var qtyWidget = self._buildDropdown(
                qtyOptions,
                selectedQty,
                function (value) {
                    if (value === 'custom') {
                        // Показываем поле ручного ввода и подставляем текущее значение.
                        inputWrap.style.display = 'block';
                        input.value = self.state[comp.id].work_quantities[workIdStr];
                    } else {
                        // Выбран пресет — скрываем поле, пишем в state.
                        inputWrap.style.display = 'none';
                        self.state[comp.id].work_quantities[workIdStr] = parseInt(value, 10);
                    }
                    self.markDirty();
                    self.scheduleAutoRecalc();
                },
                { className: 'wc-quantity-select-wrap' }
            );
            row.appendChild(qtyWidget.container);
            row.appendChild(inputWrap);

            // Ввод в поле.
            input.addEventListener('input', function () {
                var v = parseInt(input.value, 10);
                if (!isNaN(v) && v >= 1) {
                    self.state[comp.id].work_quantities[workIdStr] = v;
                }
                self.markDirty();
            });

            // Blur/Enter — нормализуем значение.
            input.addEventListener('blur', function () {
                var v = parseInt(input.value, 10);
                if (isNaN(v) || v < 1) {
                    v = 1;
                    input.value = 1;
                }
                self.state[comp.id].work_quantities[workIdStr] = v;
            });
            input.addEventListener('keydown', function (e) {
                if (e.key === 'Enter') {
                    e.preventDefault();
                    input.blur();
                }
            });

            // Клик по «?» — toggle подсказки. Перед открытием
            // закрываем все остальные открытые подсказки во всех строках,
            // чтобы не было нескольких тултипов одновременно.
            if (hintIcon) {
                hintIcon.addEventListener('click', function (e) {
                    e.stopPropagation();
                    var wasOpen = !!row.querySelector('.wc-field-hint');
                    document.querySelectorAll('.wc-quantity-row .wc-field-hint').forEach(function (h) {
                        if (h.parentNode) h.parentNode.removeChild(h);
                    });
                    if (wasOpen) return;    // повторный клик — просто закрыли

                    var hint = document.createElement('div');
                    hint.className = 'wc-field-hint';
                    hint.textContent = qw.hint;
                    row.appendChild(hint);
                });
            }




            field.appendChild(row);
        });

        return field;
    },

    /**
     * Показывает строку «Технические требования» под карточкой тиража.
     * Только в клиентском iframe и только если файл загружен.
     */
    setupTechnicalRequirements: function () {
        var row = document.getElementById('wc-technical-requirements');
        if (!row) return;

        if (!this.isEmbedded) {
            row.style.display = 'none';
            return;
        }

        var tech = this.options && this.options.technical_requirements;
        if (!tech || !(tech.download_url || tech.url)) {
            row.style.display = 'none';
            return;
        }

        var link = document.getElementById('wc-technical-requirements-link');
        var name = document.getElementById('wc-technical-requirements-name');
        if (link) {
            link.href = tech.download_url || tech.url;
            link.title = tech.name || '';
            if (tech.name) link.setAttribute('download', tech.name);
        }
        if (name) {
            name.textContent = tech.label || tech.name || 'Скачать файл';
        }
        row.style.display = 'flex';
    },

    // ========================================================================
    // 4. ТИРАЖ: СЕЛЕКТ ПРЕСЕТОВ + ПОЛЕ ВВОДА
    // ========================================================================

    /**
     * Строит блок тиража:
     * - выпадающий список: [пресет1, пресет2, ..., «Свой тираж»];
     * - поле ввода (показывается только при выборе «Свой тираж»);
     * - подсказка о диапазоне.
     *
     * Тираж округляется до кратного circulation_step только при blur/Enter.
     */
    buildCirculationBlock: function () {
        var calc = this.options.calculator;
        var presets = calc.circulation_presets || [];
        var step = calc.circulation_step || 1;
        var minCirc = calc.min_circulation;
        var maxCirc = calc.max_circulation;

        // Контейнер полей тиража (объявлен в HTML).
        var wrap = document.getElementById('wc-circulation-container');
        wrap.innerHTML = '';

        // === 1. Значение по умолчанию и список пресетов ===
        var defaultCirc = calc.default_circulation || minCirc;
        var restoredCirc = this._restoredCirculation;
        var hasRestoredCirc = restoredCirc !== null && restoredCirc !== undefined;
        var initialCirc = hasRestoredCirc ? restoredCirc : defaultCirc;
        var hadPresets = presets.length > 0;
        // Если дефолт не входит в список пресетов — добавляем и сортируем.
        if (presets.indexOf(defaultCirc) === -1) {
            presets = presets.slice();
            presets.push(defaultCirc);
            presets.sort(function (a, b) { return a - b; });
        }

        // === 2. Поле ввода (скрыто, если выбран пресет) ===
        var inputWrap = document.createElement('div');
        inputWrap.id = 'wc-circulation-input-wrap';
        inputWrap.style.display = hadPresets ? 'none' : 'block';
        inputWrap.style.marginTop = '0.6rem';

        var input = document.createElement('input');
        input.type = 'number';
        input.id = 'wc-circulation-input';
        input.min = minCirc;
        input.max = maxCirc;
        input.step = step;
        input.value = initialCirc;
        inputWrap.appendChild(input);

        wrap.appendChild(inputWrap);

        // === 3. Подсказка о диапазоне ===
        var hint = document.createElement('div');
        hint.className = 'wc-hint';
        hint.id = 'wc-circulation-hint';
        hint.textContent = 'от ' + minCirc + ' до ' + maxCirc + ' шт., кратно ' + step;
        wrap.appendChild(hint);

        // === 4. Кастомный выпадающий список ===
        var self = this;
        var circOptions = presets.map(function (v) {
            return { value: String(v), label: v + ' шт.' };
        });
        circOptions.push({ value: 'custom', label: 'Свой тираж' });

        var selectedCirc = String(initialCirc);
        if (hasRestoredCirc) {
            var restoredIsPreset = presets.some(function (v) {
                return String(v) === selectedCirc;
            });
            if (restoredIsPreset) {
                inputWrap.style.display = 'none';
            } else {
                selectedCirc = 'custom';
                inputWrap.style.display = 'block';
            }
        }

        var circWidget = this._buildDropdown(
            circOptions,
            selectedCirc,
            function (value) {
                if (value === 'custom') {
                    // Показываем поле ручного ввода.
                    inputWrap.style.display = 'block';
                    // Подставляем ТЕКУЩЕЕ значение тиража (то, что было выбрано
                    // в пресете), а не первый пресет из списка. Так при
                    // переключении с пресета 1000 на «Свой тираж» в поле
                    // окажется 1000 — цена не будет сбивать с толку.
                    input.value = self.state.circulation;
                } else {
                    // Пресет выбран — поле скрываем, значение округляем.
                    inputWrap.style.display = 'none';
                    self.applyCirculationRounding(parseInt(value, 10));
                }
                self.markDirty();
                self.scheduleAutoRecalc();
            },
            // Тираж стоит у нижнего края карточки — список открываем вверх.
            { className: 'wc-dropdown-up' }
        );
        wrap.insertBefore(circWidget.container, inputWrap);

        // Ввод в поле тиража.
        // ВАЖНО: state.circulation обновляем сразу — чтобы debounce-пересчёт
        // (через 1 секунду) и фокус-пересчёт взяли актуальное значение.
        // Округление до кратного и подстановку границ делаем только на blur —
        // это позволяет спокойно печатать многозначное число.
        input.addEventListener('input', function () {
            var v = parseInt(input.value, 10);
            if (!isNaN(v) && v > 0) {
                self.state.circulation = v;
            }
            self.markDirty();
        });

        // Blur/Enter: округляем до кратного и записываем в state.
        input.addEventListener('blur', function () {
            var v = parseInt(input.value, 10);

            // Пустое или мусор — подставляем минимум.
            if (isNaN(v)) {
                input.value = self.options.calculator.min_circulation;
                self.state.circulation = self.options.calculator.min_circulation;
                return;
            }

            // Округляем с временной подсказкой, если значение изменилось.
            self.applyCirculationRounding(v);

            // Подставляем округлённое значение в поле.
            input.value = self.state.circulation;
        });

        // Enter = завершить ввод (превращается в blur).
        input.addEventListener('keydown', function (e) {
            if (e.key === 'Enter') {
                e.preventDefault();
                input.blur();
            }
        });

        // Применяем округление (записывает корректное значение в state).
        this.applyCirculationRounding(initialCirc);
    },

    /**
     * Округляет тираж до ближайшего кратного шагу.
     * Если значение изменилось — показывает ВРЕМЕННУЮ подсказку.
     */
    applyCirculationRounding: function (value) {
        var step = this.options.calculator.circulation_step || 1;
        var minCirc = this.options.calculator.min_circulation;
        var maxCirc = this.options.calculator.max_circulation;

        var original = value;
        var rounded = value;

        if (step > 1) {
            // Округление к ближайшему кратному: 74 → 50, 75 → 100.
            rounded = Math.round(value / step) * step;
        }
        if (rounded < minCirc) rounded = minCirc;
        if (rounded > maxCirc) rounded = Math.floor(maxCirc / step) * step;

        this.state.circulation = rounded;

        // Если значение изменилось — всплывающая подсказка на 3 секунды.
        if (original !== rounded) {
            var circField = document.querySelector('.wc-field-circulation');
            this.flashFieldHint(circField, 'Тираж изменён: количество должно быть кратно ' + step + ' шт.');
        }
    },


    // ========================================================================
    // 5. ВАЛИДАЦИЯ И ПОДСКАЗКИ
    // ========================================================================

    /**
     * Проверяет размер (ширину или высоту).
     * НЕ подставляет граничное значение, а только подсвечивает поле
     * красной рамкой и показывает постоянную подсказку.
     *
     * @returns {boolean} — true, если значение валидно.
     */
    validateSizeField: function (comp, dimension, input, fieldWrap) {
        var minVal, maxVal, label, labelAccusative;
        var isCircle = this.options.calculator.item_shape === 'circle' && dimension === 'width';
        if (isCircle) {
            // Диаметр: берём пересечение диапазонов ширины и высоты.
            minVal = Math.max(comp.size.min_width_mm, comp.size.min_height_mm);
            maxVal = Math.min(comp.size.max_width_mm, comp.size.max_height_mm);
            label = 'Диаметр';
            labelAccusative = 'диаметр';
        } else if (dimension === 'width') {
            minVal = comp.size.min_width_mm;
            maxVal = comp.size.max_width_mm;
            label = 'Ширина';                 // для подсказок «Ширина не может…»
            labelAccusative = 'ширину';       // для «Введите ширину»
        } else {
            minVal = comp.size.min_height_mm;
            maxVal = comp.size.max_height_mm;
            label = 'Высота';
            labelAccusative = 'высоту';
        }

        var v = parseFloat(input.value);
        var hintText = '';

        if (isNaN(v)) {
            hintText = 'Введите ' + labelAccusative;
        } else if (v < minVal) {
            hintText = label + ' не может быть меньше ' + this.formatMm(minVal) + ' мм';
        } else if (v > maxVal) {
            hintText = label + ' не может быть больше ' + this.formatMm(maxVal) + ' мм';
        }

        if (hintText) {
            // Ошибка: подсветка + постоянная подсказка.
            fieldWrap.classList.add('wc-has-error');
            this.showFieldHint(fieldWrap, hintText);
            return false;
        }

        // Ошибки нет: снимаем подсветку и убираем подсказку.
        fieldWrap.classList.remove('wc-has-error');
        this.hideFieldHint(fieldWrap);
        return true;
    },

    /**
     * Показывает ПОСТОЯННУЮ подсказку под элементом.
     * Если подсказка уже есть — обновляем текст, не пересоздавая DOM
     * (иначе мигало бы при каждом нажатии клавиши).
     */
    showFieldHint: function (anchorField, message) {
        if (!anchorField) return;
        var hint = anchorField.querySelector('.wc-field-hint');
        if (!hint) {
            hint = document.createElement('div');
            hint.className = 'wc-field-hint';
            anchorField.appendChild(hint);
        }
        hint.textContent = message;
    },

    /**
     * Убирает постоянную подсказку под элементом.
     */
    hideFieldHint: function (anchorField) {
        if (!anchorField) return;
        var hint = anchorField.querySelector('.wc-field-hint');
        if (hint) hint.parentNode.removeChild(hint);
    },

    /**
     * Показывает ВРЕМЕННУЮ подсказку (автоскрытие через 3 секунды).
     * Используется для подсказки об округлении тиража.
     */
    flashFieldHint: function (anchorField, message) {
        if (!anchorField) return;
        var hint = anchorField.querySelector('.wc-field-hint');
        if (!hint) {
            hint = document.createElement('div');
            hint.className = 'wc-field-hint';
            anchorField.appendChild(hint);
        }
        hint.textContent = message;
        // Сбрасываем предыдущий таймер — если подсказка мигнула ещё раз,
        // отсчёт начинается заново.
        clearTimeout(hint._hideTimer);
        hint._hideTimer = setTimeout(function () {
            if (hint.parentNode) hint.parentNode.removeChild(hint);
        }, 3000);
    },

    /**
     * Запускает отложенный автопересчёт (debounce).
     * При каждом новом вызове таймер перезапускается — срабатывает
     * только последнее изменение. Классический debounce на 1 секунду.
     *
     * ДОПОЛНЕНИЕ: перед расчётом округляем ручной тираж до кратного,
     * если открыт «Свой тираж». Так уже в момент ПЕРВОГО (автоматического)
     * пересчёта клиент видит округлённое значение и в поле, и в цене,
     * и в подписи «Тираж: …» — без необходимости жать Enter или уходить
     * из поля.
     */
    scheduleAutoRecalc: function (delay) {
        var self = this;
        delay = delay || 1000;
        clearTimeout(this._debounceTimer);
        this._debounceTimer = setTimeout(function () {
            if (!self.state.needsRecalc || self.state.recalcInProgress) {
                return;
            }

            // Если открыт ручной ввод тиража — округляем значение
            // до кратного circulation_step перед расчётом.
            var inputWrap = document.getElementById('wc-circulation-input-wrap');
            var circInput = document.getElementById('wc-circulation-input');
            if (inputWrap && inputWrap.style.display === 'block' && circInput) {
                var v = parseInt(circInput.value, 10);
                if (!isNaN(v) && v > 0) {
                    // applyCirculationRounding:
                    //   - округляет до ближайшего кратного,
                    //   - записывает значение в state,
                    //   - показывает временную подсказку, если изменилось.
                    self.applyCirculationRounding(v);
                    // Подставляем округлённое значение в поле.
                    circInput.value = self.state.circulation;
                }
            }

            self.onCalculate();
        }, delay);
    },


    // ========================================================================
    // 6. МНОГОСТРАНИЧНЫЕ ПОЛЯ (для брошюр)
    // ========================================================================

    /**
     * Настраивает блок многостраничных параметров.
     * Вызывается только если product_type === 'multipage'.
     */
    setupMultipageFields: function () {
        var wrap = document.getElementById('wc-multipage-fields');
        wrap.style.display = 'block';

        // Ищем компонент, у которого задан binding (обычно первый/обложка).
        var bindingComp = null;
        for (var i = 0; i < this.options.components.length; i++) {
            var c = this.options.components[i];
            if (c.binding) { bindingComp = c; break; }
        }
        if (!bindingComp) return;

        // --- Ориентация брошюры ---
        var orientSelect = document.getElementById('wc-booklet-orientation');
        orientSelect.innerHTML = '';
        if (bindingComp.multipage.allow_portrait) {
            var o1 = document.createElement('option');
            o1.value = 'portrait';
            o1.textContent = 'Вертикальная (портретная)';
            orientSelect.appendChild(o1);
        }
        if (bindingComp.multipage.allow_landscape) {
            var o2 = document.createElement('option');
            o2.value = 'landscape';
            o2.textContent = 'Горизонтальная (альбомная)';
            orientSelect.appendChild(o2);
        }
        orientSelect.addEventListener('change', () => this.markDirty());

        // --- Способ скрепления ---
        var bindSelect = document.getElementById('wc-binding');
        bindSelect.innerHTML = '';
        var opt = document.createElement('option');
        opt.value = bindingComp.binding.id;
        opt.textContent = bindingComp.binding.name;
        bindSelect.appendChild(opt);
        bindSelect.addEventListener('change', () => this.markDirty());

        // --- Количество страниц ---
        var pagesInput = document.getElementById('wc-total-pages');
        pagesInput.min = bindingComp.multipage.min_pages;
        pagesInput.max = bindingComp.multipage.max_pages;
        pagesInput.value = bindingComp.multipage.min_pages;
        document.getElementById('wc-total-pages-hint').textContent =
            'от ' + bindingComp.multipage.min_pages + ' до ' + bindingComp.multipage.max_pages;
        pagesInput.addEventListener('input', () => this.markDirty());
    },


    // ========================================================================
    // 7. ОБЩИЕ ОБРАБОТЧИКИ
    // ========================================================================

    setupGeneralHandlers: function () {
        var self = this;

        // Кнопка «Создать просчёт» — внутри блока #wc-result.
        // Навешиваем через делегирование, потому что содержимое #wc-result
        // перерисовывается после каждого расчёта.
        var resultBox = document.getElementById('wc-result');
        if (resultBox) {
            resultBox.addEventListener('click', function (e) {
                if (e.target.closest('.wc-result-create-proschet')) {
                    self.onCreateProschet(e.target.closest('.wc-result-create-proschet'));
                }
                if (e.target.closest('.wc-result-create-template')) {
                    self.onCreateTemplate(e.target.closest('.wc-result-create-template'));
                }
                if (e.target.closest('.wc-result-create-order')) {
                    self.onCreateNewOrder(e.target.closest('.wc-result-create-order'));
                }
                if (e.target.closest('.wc-result-add-to-existing')) {
                    self.onAddToExistingOrder(e.target.closest('.wc-result-add-to-existing'));
                }
                if (e.target.closest('.wc-result-add-to-cart')) {
                    self.onAddToCart();
                }
            });
        }

        var form = document.getElementById('wc-form');

        if (form) {
            // (1) Быстрый пересчёт при уходе фокуса из поля.
            // focusout всплывает, поэтому один обработчик на всю форму.
            form.addEventListener('focusout', function () {
                // Небольшая задержка, чтобы клик по кнопке не превратился в лишний запрос.
                setTimeout(function () {
                    if (self.state.needsRecalc && !self.state.recalcInProgress) {
                        self.onCalculate();
                    }
                }, 150);
            });

            // (2) Enter в любом поле = завершение ввода (как blur).
            form.addEventListener('keydown', function (e) {
                if (e.key === 'Enter' && e.target && e.target.tagName === 'INPUT') {
                    // Для checkbox и кнопок Enter — это обычное действие, не мешаем.
                    if (e.target.type === 'checkbox' || e.target.type === 'button') return;
                    e.preventDefault();
                    e.target.blur();
                }
            });

            // (3) Debounce-автопересчёт: любое input или change
            // перезапускает таймер на 1 секунду. Срабатывает только
            // последнее изменение. Работает для всех полей формы.
            form.addEventListener('input', function () {
                self.scheduleAutoRecalc();
            });
            form.addEventListener('change', function () {
                self.scheduleAutoRecalc();
            });
        }
        // Клик мимо иконки «?» — закрыть все открытые подсказки
        // (и у «Количество макетов», и у работ). На клик по самой
        // иконке не реагируем — у неё собственный обработчик со stopPropagation().
        document.addEventListener('click', function () {
            document.querySelectorAll('.wc-quantity-row .wc-field-hint, .wc-work-row .wc-field-hint')
                .forEach(function (h) {
                    if (h.parentNode) h.parentNode.removeChild(h);
                });
        });
    },


    // ========================================================================
    // 8. РАСЧЁТ
    // ========================================================================

    /**
     * Проверяет валидность формы перед отправкой запроса.
     * Возвращает true, если можно отправлять.
     */
    checkFormValidity: function () {
        // 1. Тираж в диапазоне?
        var circulation = this.state.circulation;
        var min = this.options.calculator.min_circulation;
        var max = this.options.calculator.max_circulation;
        if (!circulation || circulation < min || circulation > max) {
            return false;
        }

        // 2. Размеры всех компонентов в диапазоне?
        for (var i = 0; i < this.options.components.length; i++) {
            var comp = this.options.components[i];
            var st = this.state[comp.id];
            if (st.width_mm < comp.size.min_width_mm || st.width_mm > comp.size.max_width_mm ||
                st.height_mm < comp.size.min_height_mm || st.height_mm > comp.size.max_height_mm) {
                return false;
            }
        }

        return true;
    },

    /**
     * Собирает payload из состояния и отправляет на сервер.
     */
    onCalculate: function () {
        // Защита от параллельных запросов.
        if (this.state.recalcInProgress) {
            return;
        }

        // Проверяем валидность: если что-то не так — не отправляем запрос,
        // оставляем «Ожидание расчёта». Когда клиент исправит,
        // debounce или focusout вызовут onCalculate() снова.
        if (!this.checkFormValidity()) {
            this.resetResult();
            return;
        }

        // Снимаем флаг «есть изменения» — актуальность соблюдается.
        this.state.needsRecalc = false;
        this.state.recalcInProgress = true;

        // Тираж берём из state — он уже округлён до кратного шагу.
        var circulation = this.state.circulation;

        // Собираем payload (та же функция, что и для create-proschet).
        var payload = this._buildPayload();

        // Отправляем.
        fetch(this.config.priceUrl, {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json',
                'X-Requested-With': 'XMLHttpRequest'
            },
            body: JSON.stringify(payload)
        })
        .then(r => r.json())
        .then(data => {
            if (!data.success) {
                this.showError(data.error || 'Ошибка расчёта');
                return;
            }
            this.lastResult = data;
            this.showResult(data, circulation);
        })
        .catch(err => {
            console.error(err);
            this.showError('Ошибка сети при расчёте');
        })
        .finally(() => {
            this.state.recalcInProgress = false;
        });
    },


    // ========================================================================
    // 9. ОТОБРАЖЕНИЕ РЕЗУЛЬТАТА
    // ========================================================================

    /**
     * Плавно «проявляет» блок результата после подмены содержимого.
     * Использует Web Animations API — работает в Chrome, Firefox, Safari, Edge.
     * Анимация короткая (220 мс) и не мешает восприятию цифр.
     */
    animateResult: function () {
        var box = document.getElementById('wc-result');
        if (!box || !box.animate) return;   // на всякий случай проверяем поддержку
        box.animate(
            [
                { opacity: 0.4, transform: 'translateY(4px)' },
                { opacity: 1,   transform: 'translateY(0)'   }
            ],
            { duration: 220, easing: 'ease-out' }
        );
    },



    /**
     * Рисует блок результата.
     * Структура:
     *   - крупно: цена за тираж,
     *   - мельче: цена за штуку,
     *   - зелёная кнопка «Добавить в корзину»,
     *   - детали (тираж, масса, объём, стек).
     */
    showResult: function (data, circulation) {
        var box = document.getElementById('wc-result');
        var html = '';

        // Цена за тираж (крупно) и за штуку (мельче).
        html += '<div class="wc-result-price">' + this.formatPrice(data.total_price) + '</div>';
        html += '<div class="wc-result-per-unit">' + this.formatPrice(data.price_per_unit) + ' за штуку</div>';

        // Кнопки зависят от режима:
        //  - внутри iframe (клиент на bukva-a.ru): только «Добавить в корзину»;
        //  - вне iframe и сотрудник ИС: «Создать просчёт» + действия
        //    «Создать шаблон», «Создать новый заказ», «Добавить в имеющийся»;
        //  - вне iframe и не сотрудник: действий нет.
        if (this.isEmbedded) {
            html += '<button type="button" class="wc-btn wc-btn-primary wc-result-add-to-cart">'
                 +  'Добавить в корзину'
                 +  '</button>';
        } else if (this.config.isStaff) {
            html += '<button type="button" class="wc-btn wc-btn-primary wc-result-create-proschet">'
                 +  'Создать просчёт'
                 +  '</button>';
            html += '<div class="wc-result-actions">'
                 +  '<button type="button" class="wc-btn wc-btn-outline wc-result-create-template">'
                 +  'Создать шаблон'
                 +  '</button>'
                 +  '<button type="button" class="wc-btn wc-btn-primary wc-result-create-order">'
                 +  'Создать новый заказ'
                 +  '</button>'
                 +  '<button type="button" class="wc-btn wc-btn-outline wc-result-add-to-existing">'
                 +  'Добавить в имеющийся'
                 +  '</button>'
                 +  '</div>';
        }

        // Детали (без «Общей суммы» — она крупно выше).
        html += '<div class="wc-result-details">';
        html += '<div class="row"><span>Тираж:</span><span>' + circulation + ' шт.</span></div>';
        html += '<div class="row"><span>Масса:</span><span>' + this.formatMass(data.total_mass_g) + '</span></div>';
        if (!this.isEmbedded) {
            html += '<div class="row"><span>Объём:</span><span>' + this.formatVolume(data.total_volume_cm3) + '</span></div>';
        }
        html += '</div>';

        // Технические строки: только для сотрудников ИС.
        // В клиентском iframe на сайте не показываем.
        if (!this.isEmbedded) {
        // Отладочные строки: серверные работы (always и lamination).
        if (data.components && data.components.length) {
            var alwaysOn = [];
            var laminationOn = [];
            data.components.forEach(function (c) {
                if (c.always_on_works && c.always_on_works.length) {
                    c.always_on_works.forEach(function (w) {
                        // Количество повторов показываем рядом с названием: «Приладка плоттера × 2».
                        var title = w.times > 1 ? w.name + ' × ' + w.times : w.name;
                        if (w.trigger === 'always') alwaysOn.push(title);
                        else if (w.trigger === 'lamination') laminationOn.push(title);
                    });
                }
            });
            if (alwaysOn.length) {
                html += '<div class="wc-result-details" style="margin-top: 0.5rem;">';
                html += '<div class="row"><span>Всегда включено:</span></div>';
                html += '<div class="row" style="justify-content: flex-start; font-size: 0.8rem; color: #666;">'
                     + alwaysOn.join(', ') + '</div>';
                html += '</div>';
            }
            if (laminationOn.length) {
                html += '<div class="wc-result-details" style="margin-top: 0.5rem;">';
                html += '<div class="row"><span>Включено с ламинацией:</span></div>';
                html += '<div class="row" style="justify-content: flex-start; font-size: 0.8rem; color: #666;">'
                     + laminationOn.join(', ') + '</div>';
                html += '</div>';
            }
        }

        // Работы с количеством (например, «Обработка макета»).
        // Выводим строкой: «Обработка макета × 3 = 300 ₽».
        //
        // ВАЖНО: работа с trigger='always' приходит и в c.works, и в
        // c.always_on_works — одна и та же. Дедуплицируем по паре
        // (component_id, work_id), чтобы не задваивать строку.
        if (data.components && data.components.length) {
            var quantityWorks = [];
            var seen = {};
            data.components.forEach(function (c) {
                var allWorks = (c.works || []).concat(c.always_on_works || []);
                allWorks.forEach(function (w) {
                    if (!w.show_quantity) return;
                    var key = c.component_id + ':' + w.id;
                    if (seen[key]) return;
                    seen[key] = true;
                    quantityWorks.push({
                        name: w.name,
                        quantity: w.quantity || 1,
                        times: w.times || 1,
                        cost: w.cost || 0,
                        component: c.name
                    });
                });
            });
            if (quantityWorks.length) {
                html += '<div class="wc-result-details" style="margin-top: 0.5rem;">';
                quantityWorks.forEach(function (qw) {
                    var costText = (Math.round(qw.cost * 100) / 100).toFixed(2).replace('.', ',') + ' ₽';
                    var line = qw.name
                        + (qw.times > 1 ? ' × ' + qw.times : '')
                        + ' × ' + qw.quantity + ' = ' + costText;
                    html += '<div class="row"><span>' + line + '</span></div>';
                });
                html += '</div>';
            }
        }


        // Стопка (если сервер её посчитал).
        if (data.stacks && data.stacks.length) {
            html += '<div class="wc-result-details" style="margin-top: 0.5rem;">';
            data.stacks.forEach(function (s) {
                var label = 'Стопка (' + s.label + ')';
                var val = Math.round(s.width_mm) + '×' + Math.round(s.height_mm) + '×' + Math.round(s.stack_height_mm) + ' мм';
                html += '<div class="row"><span>' + label + ':</span><span>' + val + '</span></div>';
            });
            html += '</div>';
        }

        }

        box.innerHTML = html;
        // Плавное проявление после смены содержимого.
        this.animateResult();
    },

    /**
     * Помечает форму как «изменённую» и сбрасывает цену в «Ожидание расчёта».
     * Вызывается из обработчиков всех полей при изменении.
     */
    markDirty: function () {
        this.state.needsRecalc = true;
        this.resetResult();
    },

    /**
     * Показывает «Ожидание расчёта»: знак вопроса + серая неактивная кнопка.
     *
     * ВАЖНО: перед заменой содержимого мы замеряем текущую высоту блока
     * и фиксируем её как min-height. Это нужно, чтобы при проскролленной
     * странице блок не «сжимался» до размера placeholder и не дёргал
     * весь документ вверх-вниз. Если блок был высотой, скажем, 380 px
     * (с ценой и деталями) — он таким и останется во время «Ожидания».
     * Когда придёт новый результат, он либо займёт ту же высоту, либо
     * чуть больше (min-height только увеличивает, но никогда не уменьшает).
     */
    resetResult: function () {
        var box = document.getElementById('wc-result');

        // Замеряем текущую высоту. При первой загрузке она = 0,
        // поэтому min-height не будет установлен — это нормально.
        var currentHeight = box.offsetHeight;
        if (currentHeight > 0) {
            box.style.minHeight = currentHeight + 'px';
        }

        // Формируем placeholder.
        var html = '';
        html += '<div class="wc-result-price wc-result-price-pending">?</div>';
        html += '<div class="wc-result-per-unit wc-result-per-unit-pending">Ожидание расчёта</div>';
        if (this.isEmbedded) {
            html += '<button type="button" class="wc-btn wc-btn-primary wc-result-add-to-cart" disabled>'
                 +  'Добавить в корзину'
                 +  '</button>';
        } else if (this.config.isStaff) {
            html += '<button type="button" class="wc-btn wc-btn-primary wc-result-create-proschet" disabled>'
                 +  'Создать просчёт'
                 +  '</button>';
            html += '<div class="wc-result-actions">'
                 +  '<button type="button" class="wc-btn wc-btn-outline wc-result-create-template" disabled>'
                 +  'Создать шаблон'
                 +  '</button>'
                 +  '<button type="button" class="wc-btn wc-btn-primary wc-result-create-order" disabled>'
                 +  'Создать новый заказ'
                 +  '</button>'
                 +  '<button type="button" class="wc-btn wc-btn-outline wc-result-add-to-existing" disabled>'
                 +  'Добавить в имеющийся'
                 +  '</button>'
                 +  '</div>';
        }
        box.innerHTML = html;
        this.lastResult = null;

        // Плавное проявление знака вопроса.
        this.animateResult();
    },

    /**
     * Показывает текстовую ошибку в блоке результата
     * (например, при сетевой ошибке).
     */
    showError: function (message) {
        var box = document.getElementById('wc-result');
        box.innerHTML = '<div class="wc-result-error">' + message + '</div>';
        this.animateResult();
    },


    // ========================================================================
    // 10. ВИЗУАЛИЗАЦИЯ РАЗМЕРА (SVG)
    // ========================================================================

     /**
     * Рисует прямоугольник изделия в масштабе, с размерными линиями.
     *
     * ИЗМЕНЕНИЕ: SVG-структура создаётся один раз, а при последующих
     * вызовах мы только обновляем атрибуты (x, y, width, height, x1, y1, ...).
     * CSS-transition на этих атрибутах (см. calculator.css) сглаживает
     * изменения — прямоугольник «плывёт» от старого размера к новому,
     * без мигания и полной перерисовки.
     */
    updateSizePreview: function () {
        var svg = document.getElementById('wc-size-preview');
        if (!svg) return;

        // Первый компонент — обычно единственный для одностраничных изделий.
        var firstId = this.options.components.length ? this.options.components[0].id : null;
        if (!firstId) return;
        var comp = this.componentsById[firstId];
        if (!comp) return;

        var st = this.state[firstId];
        var w = st.width_mm || 0;
        var h = st.height_mm || 0;

        // ===== Проверка валидности размеров =====
        // Если размер вне допустимого диапазона — НЕ показываем сообщение
        // сразу. Ждём 2 секунды: пока клиент печатает, промежуточные
        // значения могут быть невалидными (например, он стёр «0» в «90»
        // и собирается ввести «5»). Если за 2 секунды он не завершил ввод —
        // показываем сообщение и стираем превью. Как только значение
        // станет валидным — таймер отменяется, рисуется превью.
        var isValid = (
            w >= comp.size.min_width_mm && w <= comp.size.max_width_mm &&
            h >= comp.size.min_height_mm && h <= comp.size.max_height_mm
        );

        if (!isValid) {
            var self = this;
            clearTimeout(this._previewErrorTimer);
            this._previewErrorTimer = setTimeout(function () {
                // Показываем заглушку только если размер всё ещё невалидный.
                var stNow = self.state[firstId];
                var wNow = stNow.width_mm || 0;
                var hNow = stNow.height_mm || 0;
                var stillInvalid = !(
                    wNow >= comp.size.min_width_mm && wNow <= comp.size.max_width_mm &&
                    hNow >= comp.size.min_height_mm && hNow <= comp.size.max_height_mm
                );
                if (stillInvalid) {
                    svg.innerHTML = '<text x="100" y="100" text-anchor="middle" ' +
                                    'font-size="12" fill="#999" font-style="italic">' +
                                    'Введите допустимые значения</text>';
                }
            }, 2000);
            return;
        }

        // Значение валидное: отменяем таймер ошибки (если он был запущен),
        // чтобы через 2 секунды не мигнула заглушка поверх нормального превью.
        clearTimeout(this._previewErrorTimer);
        this._previewErrorTimer = null;

        // Круг и произвольная форма рисуются отдельной функцией:
        // прямоугольник ниже перерисовывается по атрибутам с анимацией,
        // а нестандартные формы собираются заново.
        var shape = this.options.calculator.item_shape || 'rectangle';
        if (shape !== 'rectangle') {
            this._drawShapePreview(w, h, shape);
            // Раскладку на листе тоже перерисовываем: у круга и произвольной
            // формы изделия рисуются этими же формами.
            this.drawSheetPreview();
            return;
        }

        // Отступы от краёв viewBox 200×200.
        // Сверху и справа больше — там размещаются размерные линии.
        var padLeft = 20;
        var padRight = 40;
        var padTop = 35;
        var padBottom = 20;

        var availW = 200 - padLeft - padRight;
        var availH = 200 - padTop - padBottom;

        // Масштаб с сохранением пропорций.
        var scaleW = availW / w;
        var scaleH = availH / h;
        var scale = Math.min(scaleW, scaleH);

        var rw = w * scale;
        var rh = h * scale;

        var x = padLeft + (availW - rw) / 2;
        var y = padTop + (availH - rh) / 2;

        // Проверяем, выбрана ли работа с эффектом rounded_corners.
        var hasRoundedCorners = false;
        if (comp.works && st.work_ids && st.work_ids.length) {
            comp.works.forEach(function (work) {
                if (st.work_ids.indexOf(work.id) !== -1 &&
                    work.preview_effect === 'rounded_corners') {
                    hasRoundedCorners = true;
                }
            });
        }
        var radiusPx = hasRoundedCorners ? (4 * scale) : 0;

        // Серый цвет для размерных линий (совпадает с подписями полей формы).
        var dimColor = '#555';

        var dimY = y - 15;
        var tick = 4;
        var dimX = x + rw + 15;

        // ===== 1. Создаём скелет SVG один раз =====
        // Порядок элементов:
        //   rect        — прямоугольник изделия
        //   line[0..2]  — размерная линия ширины + две засечки
        //   line[3..5]  — размерная линия высоты + две засечки
        //   text[0]     — подпись ширины
        //   text[1]     — подпись высоты
        if (!svg.querySelector('rect')) {
            var html = '';
            html += '<rect fill="#eaf6ef" stroke="#0B8661" stroke-width="1.5" />';
            html += '<line stroke="' + dimColor + '" stroke-width="1" />';
            html += '<line stroke="' + dimColor + '" stroke-width="1" />';
            html += '<line stroke="' + dimColor + '" stroke-width="1" />';
            html += '<line stroke="' + dimColor + '" stroke-width="1" />';
            html += '<line stroke="' + dimColor + '" stroke-width="1" />';
            html += '<line stroke="' + dimColor + '" stroke-width="1" />';
            html += '<text text-anchor="middle" font-size="13" fill="' + dimColor + '"></text>';
            html += '<text text-anchor="middle" font-size="13" fill="' + dimColor + '"></text>';
            svg.innerHTML = html;
        }

        var rect = svg.querySelector('rect');
        var lines = svg.querySelectorAll('line');
        var texts = svg.querySelectorAll('text');

        // ===== 2. Обновляем атрибуты — CSS transition сам сгладит переход =====

        // Прямоугольник изделия.
        rect.setAttribute('x', x);
        rect.setAttribute('y', y);
        rect.setAttribute('width', rw);
        rect.setAttribute('height', rh);
        rect.setAttribute('rx', radiusPx);
        rect.setAttribute('ry', radiusPx);

        // Размерная линия ширины (сверху).
        lines[0].setAttribute('x1', x);
        lines[0].setAttribute('y1', dimY);
        lines[0].setAttribute('x2', x + rw);
        lines[0].setAttribute('y2', dimY);

        // Левая засечка.
        lines[1].setAttribute('x1', x);
        lines[1].setAttribute('y1', dimY - tick);
        lines[1].setAttribute('x2', x);
        lines[1].setAttribute('y2', dimY + tick);

        // Правая засечка.
        lines[2].setAttribute('x1', x + rw);
        lines[2].setAttribute('y1', dimY - tick);
        lines[2].setAttribute('x2', x + rw);
        lines[2].setAttribute('y2', dimY + tick);

        // Размерная линия высоты (справа).
        lines[3].setAttribute('x1', dimX);
        lines[3].setAttribute('y1', y);
        lines[3].setAttribute('x2', dimX);
        lines[3].setAttribute('y2', y + rh);

        // Верхняя засечка.
        lines[4].setAttribute('x1', dimX - tick);
        lines[4].setAttribute('y1', y);
        lines[4].setAttribute('x2', dimX + tick);
        lines[4].setAttribute('y2', y);

        // Нижняя засечка.
        lines[5].setAttribute('x1', dimX - tick);
        lines[5].setAttribute('y1', y + rh);
        lines[5].setAttribute('x2', dimX + tick);
        lines[5].setAttribute('y2', y + rh);

        // Подпись ширины (сверху).
        texts[0].setAttribute('x', x + rw / 2);
        texts[0].setAttribute('y', dimY - 6);
        texts[0].textContent = Math.round(w) + ' мм';

        // Подпись высоты (справа, повёрнута).
        texts[1].setAttribute('x', dimX + 10);
        texts[1].setAttribute('y', y + rh / 2);
        texts[1].setAttribute('transform', 'rotate(90, ' + (dimX + 10) + ', ' + (y + rh / 2) + ')');
        texts[1].textContent = Math.round(h) + ' мм';

        // Раскладка на листе (если у калькулятора тип «На листе с насечкой»).
        this.drawSheetPreview();
    },


    /**
     * Превью нестандартной формы: круг или произвольная форма.
     * Собирает SVG заново — для этих форм плавная анимация не нужна.
     */
    _drawShapePreview: function (w, h, shape) {
        var svg = document.getElementById('wc-size-preview');
        if (!svg) return;

        // Те же отступы, что и у прямоугольника (viewBox 200×200).
        var padLeft = 20, padRight = 40, padTop = 35, padBottom = 20;
        var availW = 200 - padLeft - padRight;
        var availH = 200 - padTop - padBottom;
        var scale = Math.min(availW / w, availH / h);
        var rw = w * scale;
        var rh = h * scale;
        var x = padLeft + (availW - rw) / 2;
        var y = padTop + (availH - rh) / 2;

        var dimColor = '#555';
        var parts = [];

        if (shape === 'circle') {
            var r = Math.min(rw, rh) / 2;
            var cx = x + rw / 2;
            var cy = y + rh / 2;
            parts.push('<circle cx="' + cx.toFixed(2) + '" cy="' + cy.toFixed(2) +
                       '" r="' + r.toFixed(2) + '" fill="#eaf6ef" stroke="#0B8661" stroke-width="1.5"/>');
            // Диаметр.
            parts.push('<line x1="' + (cx - r).toFixed(2) + '" y1="' + cy.toFixed(2) +
                       '" x2="' + (cx + r).toFixed(2) + '" y2="' + cy.toFixed(2) +
                       '" stroke="' + dimColor + '" stroke-width="1"/>');
            parts.push('<text x="' + cx.toFixed(2) + '" y="' + (cy - 6).toFixed(2) +
                       '" text-anchor="middle" font-size="13" fill="' + dimColor + '">Ø ' +
                       Math.round(w) + ' мм</text>');
        } else {
            // Произвольная форма: скруглённые углы и мягкая волна.
            var path = this._softShapePath(x, y, rw, rh);
            parts.push('<path d="' + path + '" fill="#eaf6ef" stroke="#0B8661" stroke-width="1.5"/>');

            // Размерные линии — как у прямоугольника.
            var dimY = y - 15;
            var tick = 4;
            var dimX = x + rw + 15;

            parts.push('<line x1="' + x.toFixed(2) + '" y1="' + dimY.toFixed(2) +
                       '" x2="' + (x + rw).toFixed(2) + '" y2="' + dimY.toFixed(2) +
                       '" stroke="' + dimColor + '" stroke-width="1"/>');
            parts.push('<line x1="' + x.toFixed(2) + '" y1="' + (dimY - tick).toFixed(2) +
                       '" x2="' + x.toFixed(2) + '" y2="' + (dimY + tick).toFixed(2) +
                       '" stroke="' + dimColor + '" stroke-width="1"/>');
            parts.push('<line x1="' + (x + rw).toFixed(2) + '" y1="' + (dimY - tick).toFixed(2) +
                       '" x2="' + (x + rw).toFixed(2) + '" y2="' + (dimY + tick).toFixed(2) +
                       '" stroke="' + dimColor + '" stroke-width="1"/>');
            parts.push('<text x="' + (x + rw / 2).toFixed(2) + '" y="' + (dimY - 6).toFixed(2) +
                       '" text-anchor="middle" font-size="13" fill="' + dimColor + '">' +
                       Math.round(w) + ' мм</text>');

            parts.push('<line x1="' + dimX.toFixed(2) + '" y1="' + y.toFixed(2) +
                       '" x2="' + dimX.toFixed(2) + '" y2="' + (y + rh).toFixed(2) +
                       '" stroke="' + dimColor + '" stroke-width="1"/>');
            parts.push('<line x1="' + (dimX - tick).toFixed(2) + '" y1="' + y.toFixed(2) +
                       '" x2="' + (dimX + tick).toFixed(2) + '" y2="' + y.toFixed(2) +
                       '" stroke="' + dimColor + '" stroke-width="1"/>');
            parts.push('<line x1="' + (dimX - tick).toFixed(2) + '" y1="' + (y + rh).toFixed(2) +
                       '" x2="' + (dimX + tick).toFixed(2) + '" y2="' + (y + rh).toFixed(2) +
                       '" stroke="' + dimColor + '" stroke-width="1"/>');
            parts.push('<text x="' + (dimX + 10).toFixed(2) + '" y="' + (y + rh / 2).toFixed(2) +
                       '" text-anchor="middle" font-size="13" fill="' + dimColor + '" ' +
                       'transform="rotate(90, ' + (dimX + 10).toFixed(2) + ', ' + (y + rh / 2).toFixed(2) + ')">' +
                       Math.round(h) + ' мм</text>');
        }

        svg.innerHTML = parts.join('');
    },

    /**
     * Контур «произвольной формы»: прямоугольник с одинаковыми
     * скруглёнными углами и мягкой волной по сторонам.
     *
     * Волна спокойная: по два плавных изгиба на сторону, амплитуда —
     * около 2 % меньшей стороны. Кривая строится внутрь габарита,
     * поэтому зазор между изделиями не съедается.
     * На расчёт не влияет.
     */
    _softShapePath: function (x, y, w, h) {
        var amp = Math.max(0.6, Math.min(w, h) * 0.03);
        var bx = x + amp;
        var by = y + amp;
        var bw = w - 2 * amp;
        var bh = h - 2 * amp;

        // Одинаковые скругления на всех углах.
        var r = Math.min(bw, bh) * 0.18;

        // Мягкая волна вдоль прямой: два плавных изгиба.
        function wave(x1, y1, x2, y2) {
            var dx = x2 - x1;
            var dy = y2 - y1;
            var len = Math.sqrt(dx * dx + dy * dy);
            if (len < 2) {
                return ' L ' + x2.toFixed(2) + ' ' + y2.toFixed(2);
            }
            var nx = -dy / len;
            var ny = dx / len;
            var d = '';
            var n = 2;
            for (var i = 1; i <= n; i++) {
                var t0 = (i - 1) / n;
                var t1 = i / n;
                var sign = (i % 2) ? 1 : -1;
                var mx = x1 + dx * (t0 + t1) / 2 + nx * amp * sign;
                var my = y1 + dy * (t0 + t1) / 2 + ny * amp * sign;
                var px = x1 + dx * t1;
                var py = y1 + dy * t1;
                d += ' Q ' + mx.toFixed(2) + ' ' + my.toFixed(2) + ' ' +
                     px.toFixed(2) + ' ' + py.toFixed(2);
            }
            return d;
        }

        var d = 'M ' + (bx + r).toFixed(2) + ' ' + by.toFixed(2);
        d += wave(bx + r, by, bx + bw - r, by);
        d += ' Q ' + (bx + bw).toFixed(2) + ' ' + by.toFixed(2) + ' ' +
             (bx + bw).toFixed(2) + ' ' + (by + r).toFixed(2);
        d += wave(bx + bw, by + r, bx + bw, by + bh - r);
        d += ' Q ' + (bx + bw).toFixed(2) + ' ' + (by + bh).toFixed(2) + ' ' +
             (bx + bw - r).toFixed(2) + ' ' + (by + bh).toFixed(2);
        d += wave(bx + bw - r, by + bh, bx + r, by + bh);
        d += ' Q ' + bx.toFixed(2) + ' ' + (by + bh).toFixed(2) + ' ' +
             bx.toFixed(2) + ' ' + (by + bh - r).toFixed(2);
        d += wave(bx, by + bh - r, bx, by + r);
        d += ' Q ' + bx.toFixed(2) + ' ' + by.toFixed(2) + ' ' +
             (bx + r).toFixed(2) + ' ' + by.toFixed(2) + ' Z';
        return d;
    },

    /**
     * Схема выдачи «стопка» для круга и произвольной формы.
     *
     * Слои стопки перерисовываются тем же контуром, что и изделие,
     * в той же изометрии, что и статичная схема из шаблона.
     * Для прямоугольника ничего не делает — там схема уже верная.
     */
    drawStackPreview: function () {
        var svg = document.getElementById('wc-stack-preview');
        var layers = document.getElementById('wc-stack-layers');
        if (!svg || !layers) return;

        // «Стопка с полем»: наклейка с отступом от края и загнутым уголком.
        var style = svg.getAttribute('data-style') || '';
        if (style === 'stack_field') {
            this.drawStackField();
            svg.classList.remove('wc-stack--pending');
            return;
        }

        // Форму берём из шаблона (data-shape), не дожидаясь ответа API:
        // иначе на мгновение мелькает прямоугольная стопка.
        var shape = svg.getAttribute('data-shape')
            || (this.options && this.options.calculator
                ? this.options.calculator.item_shape
                : '');
        if (!shape || shape === 'rectangle') {
            svg.classList.remove('wc-stack--pending');
            return;
        }

        // Контур изделия в координатах листа (210 × 150), как в шаблоне.
        var localPath;
        if (shape === 'circle') {
            localPath = 'M 35 75 A 70 70 0 1 0 175 75 A 70 70 0 1 0 35 75 Z';
        } else {
            localPath = this._softShapePath(8, 8, 194, 134);
        }

        // Та же матрица изометрии, что в шаблоне.
        var matrix = 'matrix(0.586667 -0.124762 0.211333 0.453333 42.60 43.30)';
        var parts = [];

        // Сначала дальние листы, верхний — последним.
        for (var i = 7; i >= 0; i--) {
            var dx = (0.3 * i).toFixed(1);
            var dy = (5.2 * i).toFixed(1);
            var isTop = (i === 0);
            parts.push(
                '<g transform="translate(' + dx + ' ' + dy + ')">' +
                '<g transform="' + matrix + '">' +
                '<path d="' + localPath + '" ' +
                'fill="' + (isTop ? '#edf4f0' : '#ffffff') + '" ' +
                'stroke="#c9d3ce" stroke-width="' + (isTop ? 1.4 : 1.2) + '" ' +
                'stroke-linejoin="round"/>' +
                '</g></g>'
            );
        }
        layers.innerHTML = parts.join('');

        // Иконки уменьшаем и центрируем, чтобы не выходили за контур.
        // Для круга масштаб меньше: прямоугольник иконок должен целиком
        // уместиться внутри окружности.
        var icons = document.getElementById('wc-stack-icons');
        if (icons) {
            var iconsMatrix = (shape === 'circle')
                ? 'matrix(0.32267 -0.06862 0.11623 0.24933 77.36 52.50)'
                : 'matrix(0.4576 -0.09731 0.1648 0.3536 59.59 47.80)';
            icons.setAttribute('transform', iconsMatrix);
        }

        // Схема перерисована — показываем её.
        svg.classList.remove('wc-stack--pending');
    },

    /**
     * Схема «Стопка с полем».
     *
     * Отрезанные листы в стопке; на верхнем листе — наклейка с отступом
     * (полем) от края. Рисуется в координатах листа 210 × 150
     * и переводится в изометрию той же матрицей, что в шаблоне.
     */
    drawStackField: function () {
        var layers = document.getElementById('wc-stack-layers');
        if (!layers) return;

        var svg = document.getElementById('wc-stack-preview');
        var shape = svg ? (svg.getAttribute('data-shape') || 'rectangle') : 'rectangle';

        var matrix = 'matrix(0.586667 -0.124762 0.211333 0.453333 42.60 43.30)';

        // Геометрия в координатах листа.
        var out = { x: 8, y: 8, w: 194, h: 134, r: 10 };
        var inner = { x: 22, y: 22, w: 166, h: 106, r: 8 };

        var outerPath, stickerPath;
        var sheetFill = '#ffffff';
        var iconsMatrix = 'matrix(0.3300 -0.0700 0.1186 0.2543 74.00 52.00)';

        // Прямоугольная форма — как в утверждённом варианте: с загнутым уголком.
        var fold = 21;
        var ax, ay, bx, by, flapPath = null, creasePath = null;

        if (shape === 'freeform') {
            // Волнистые контуры: и лист, и наклейка с полем, без уголка.
            outerPath = this._softShapePath(out.x, out.y, out.w, out.h);
            stickerPath = this._softShapePath(inner.x, inner.y, inner.w, inner.h);
        } else if (shape === 'circle') {
            // Круглые листы с полем и маленьким отогнутым краешком.
            var ccx = 105;
            var ccy = 75;
            var rOut = 75;
            var rIn = 61;

            outerPath = this._circlePath(ccx, ccy, rOut);
            stickerPath = this._circlePath(ccx, ccy, rIn);

            // Краешек: дуга по краю наклейки и хорда внутрь.
            var a0 = -78 * Math.PI / 180;
            var a1 = -30 * Math.PI / 180;
            var p0x = ccx + rIn * Math.cos(a0);
            var p0y = ccy + rIn * Math.sin(a0);
            var p1x = ccx + rIn * Math.cos(a1);
            var p1y = ccy + rIn * Math.sin(a1);
            var am = (a0 + a1) / 2;
            var mx = ccx + rIn * Math.cos(am);
            var my = ccy + rIn * Math.sin(am);
            var ctrlX = mx + (ccx - mx) * 0.22;
            var ctrlY = my + (ccy - my) * 0.22;

            flapPath = 'M ' + p0x.toFixed(2) + ' ' + p0y.toFixed(2) +
                ' A ' + rIn + ' ' + rIn + ' 0 0 1 ' + p1x.toFixed(2) + ' ' + p1y.toFixed(2) +
                ' Q ' + ctrlX.toFixed(2) + ' ' + ctrlY.toFixed(2) + ' ' +
                p0x.toFixed(2) + ' ' + p0y.toFixed(2) + ' Z';

            // Рисунок для круга меньше: он должен лежать внутри насечки.
            iconsMatrix = 'matrix(0.15253 -0.03244 0.05495 0.11787 101.22 58.49)';
        } else {
            ax = inner.x + inner.w - fold;
            ay = inner.y;
            bx = inner.x + inner.w;
            by = inner.y + fold;

            outerPath = this._roundRectPath(out.x, out.y, out.w, out.h, out.r);
            stickerPath = this._stickerFieldPath(inner, fold);
            flapPath = this._foldFlapPath(ax, ay, bx, by, fold);
            creasePath = 'M ' + ax + ' ' + ay + ' L ' + bx + ' ' + by;
            sheetFill = '#fafcfb';
        }

        function sheet(inner_markup, index) {
            return '<g transform="translate(' + (0.3 * index).toFixed(1) + ' ' +
                (5.2 * index).toFixed(1) + ')">' +
                '<g transform="' + matrix + '">' + inner_markup + '</g></g>';
        }

        var parts = [];

        if (flapPath) {
            parts.push(
                '<defs>' +
                '<linearGradient id="wc-stack-flap-grad" x1="0" y1="0" x2="0" y2="1">' +
                '<stop offset="0" stop-color="#e9f0ec"/>' +
                '<stop offset="1" stop-color="#ffffff"/>' +
                '</linearGradient>' +
                '<filter id="wc-stack-flap-shadow" x="-40%" y="-40%" width="180%" height="180%">' +
                '<feGaussianBlur stdDeviation="0.9"/>' +
                '</filter>' +
                '</defs>'
            );
        }

        // Нижние листы стопки.
        for (var i = 7; i >= 1; i--) {
            parts.push(sheet(
                '<path d="' + outerPath + '" fill="#ffffff" stroke="#c9d3ce" ' +
                'stroke-width="1.2" stroke-linejoin="round"/>', i
            ));
        }

        // Верхний лист.
        var top = [];
        if (flapPath) {
            top.push('<path d="' + outerPath + '" fill="' + sheetFill + '" stroke="#c9d3ce" ' +
                'stroke-width="1.4" stroke-linejoin="round"/>');
            top.push('<path d="' + stickerPath + '" fill="#edf4f0" stroke="#8fc4ac" ' +
                'stroke-width="1.2" stroke-linejoin="round"/>');
            // Тень под уголком.
            top.push('<path d="' + flapPath + '" fill="rgba(120, 136, 128, 0.35)" ' +
                'filter="url(#wc-stack-flap-shadow)" transform="translate(-1.2 1.8)"/>');
            // Сам уголок.
            top.push('<path d="' + flapPath + '" fill="url(#wc-stack-flap-grad)" ' +
                'stroke="#cdd6d1" stroke-width="0.8" stroke-linejoin="round"/>');
            // Линия сгиба — только у прямоугольной формы.
            if (creasePath) {
                top.push('<path d="' + creasePath + '" ' +
                    'fill="none" stroke="#d3dbd6" stroke-width="0.8"/>');
            }
        } else {
            top.push('<path d="' + outerPath + '" fill="' + sheetFill + '" stroke="#c9d3ce" ' +
                'stroke-width="1.4" stroke-linejoin="round"/>');
            top.push('<path d="' + stickerPath + '" fill="#edf4f0" stroke="#8fc4ac" ' +
                'stroke-width="1.2" stroke-linejoin="round"/>');
        }

        parts.push(sheet(top.join(''), 0));

        layers.innerHTML = parts.join('');

        // Иконки уменьшаем, чтобы они не выходили за насечку и за уголок.
        var icons = document.getElementById('wc-stack-icons');
        if (icons) {
            icons.setAttribute('transform', iconsMatrix);
        }
    },

    /** Путь круга в координатах листа (две дуги). */
    _circlePath: function (cx, cy, r) {
        return 'M ' + (cx - r) + ' ' + cy +
            ' a ' + r + ' ' + r + ' 0 1 0 ' + (2 * r) + ' 0' +
            ' a ' + r + ' ' + r + ' 0 1 0 ' + (-2 * r) + ' 0 Z';
    },

    /** Путь скруглённого прямоугольника в координатах листа. */
    _roundRectPath: function (x, y, w, h, r) {
        return 'M ' + (x + r) + ' ' + y +
            ' H ' + (x + w - r) +
            ' A ' + r + ' ' + r + ' 0 0 1 ' + (x + w) + ' ' + (y + r) +
            ' V ' + (y + h - r) +
            ' A ' + r + ' ' + r + ' 0 0 1 ' + (x + w - r) + ' ' + (y + h) +
            ' H ' + (x + r) +
            ' A ' + r + ' ' + r + ' 0 0 1 ' + x + ' ' + (y + h - r) +
            ' V ' + (y + r) +
            ' A ' + r + ' ' + r + ' 0 0 1 ' + (x + r) + ' ' + y +
            ' Z';
    },


    /**
     * Путь наклейки: правый верхний угол срезан по линии сгиба,
     * остальные углы скруглены.
     */
    _stickerFieldPath: function (box, fold) {
        var x = box.x, y = box.y, w = box.w, h = box.h, r = box.r;
        var ax = x + w - fold;
        var bx = x + w;
        var by = y + fold;
        return 'M ' + (x + r) + ' ' + y +
            ' H ' + ax +
            ' L ' + bx + ' ' + by +
            ' V ' + (y + h - r) +
            ' A ' + r + ' ' + r + ' 0 0 1 ' + (x + w - r) + ' ' + (y + h) +
            ' H ' + (x + r) +
            ' A ' + r + ' ' + r + ' 0 0 1 ' + x + ' ' + (y + h - r) +
            ' V ' + (y + r) +
            ' A ' + r + ' ' + r + ' 0 0 1 ' + (x + r) + ' ' + y +
            ' Z';
    },

    /** Путь загнутого уголка: две плавные дуги от верхней кромки к правой. */
    _foldFlapPath: function (ax, ay, bx, by, fold) {
        var cx = bx - fold * 0.98;
        var cy = ay + fold * 0.98;
        return 'M ' + ax + ' ' + ay +
            ' Q ' + (ax + 4) + ' ' + (ay + fold * 0.30) + ' ' + cx + ' ' + cy +
            ' Q ' + (cx + fold * 0.30) + ' ' + (cy + 4) + ' ' + bx + ' ' + by +
            ' Z';
    },


    // ========================================================================
    // 10.1. РАСКЛАДКА НА ЛИСТЕ («НА ЛИСТЕ С НАСЕЧКОЙ»)
    // ========================================================================

    /**
     * Считает раскладку изделий на листе — та же логика, что в расчёте
     * (vichisliniya_listov.calculate_fitting):
     *   печатная область = лист − 2·поле;
     *   по оси = floor((доступно + вылет) / (изделие + вылет));
     *   перебираются альбомная и портретная ориентации, берётся лучшая
     *   (при равенстве — альбомная).
     *
     * Возвращает { orientation, cols, rows, total } или null.
     */
    calcSheetLayout: function (sheetW, sheetH, margin, itemW, itemH, gap) {
        var printableW = sheetW - 2 * margin;
        var printableH = sheetH - 2 * margin;
        if (printableW <= 0 || printableH <= 0 || itemW <= 0 || itemH <= 0) {
            return null;
        }

        function countItems(available, itemSize) {
            var step = itemSize + gap;
            if (step <= 0) return 0;
            // Допуск на погрешность float, чтобы граница не «съедала» изделие.
            return Math.floor((available + gap + 1e-9) / step);
        }

        var landCols = countItems(printableW, itemW);
        var landRows = countItems(printableH, itemH);
        var portCols = countItems(printableW, itemH);
        var portRows = countItems(printableH, itemW);

        var landTotal = landCols * landRows;
        var portTotal = portCols * portRows;

        if (landTotal <= 0 && portTotal <= 0) {
            return null;
        }
        if (landTotal >= portTotal) {
            return { orientation: 'landscape', cols: landCols, rows: landRows, total: landTotal };
        }
        return { orientation: 'portrait', cols: portCols, rows: portRows, total: portTotal };
    },

    /**
     * Рисует схему раскладки: контур листа, печатная область пунктиром,
     * изделия с контуром насечки. Стиль — как в просчётах.
     */
    drawSheetPreview: function () {
        var svg = document.getElementById('wc-sheet-preview');
        if (!svg) return;

        var firstId = this.options.components.length ? this.options.components[0].id : null;
        var comp = firstId ? this.componentsById[firstId] : null;
        var st = firstId ? this.state[firstId] : null;
        if (!comp || !st) return;

        // Нет формата листа у принтера — рисовать нечего.
        if (!comp.sheet) {
            svg.innerHTML = '';
            return;
        }

        var sheetW = comp.sheet.width_mm;
        var sheetH = comp.sheet.height_mm;
        var margin = comp.sheet.margin_mm || 0;
        var gap = comp.vyleta_mm || 0;

        var layout = this.calcSheetLayout(
            sheetW, sheetH, margin, st.width_mm, st.height_mm, gap
        );

        // Холст по пропорциям листа: большая сторона — 240, отступ 8.
        var MAX = 240;
        var PAD = 8;
        var scale = (MAX - 2 * PAD) / Math.max(sheetW, sheetH);
        var vbW = sheetW * scale + 2 * PAD;
        var vbH = sheetH * scale + 2 * PAD;
        svg.setAttribute('viewBox', '0 0 ' + vbW.toFixed(1) + ' ' + vbH.toFixed(1));

        if (!layout) {
            svg.innerHTML =
                '<text x="' + (vbW / 2).toFixed(1) + '" y="' + (vbH / 2).toFixed(1) + '" ' +
                'text-anchor="middle" font-size="11" fill="#999">Не помещается на листе</text>';
            return;
        }

        var drawW = layout.orientation === 'portrait' ? st.height_mm : st.width_mm;
        var drawH = layout.orientation === 'portrait' ? st.width_mm : st.height_mm;

        var parts = [];

        // Контур листа.
        parts.push('<rect x="' + PAD + '" y="' + PAD + '" ' +
            'width="' + (sheetW * scale).toFixed(2) + '" ' +
            'height="' + (sheetH * scale).toFixed(2) + '" ' +
            'fill="#ffffff" stroke="#333333" stroke-width="0.8"/>');

        // Печатная область — пунктиром.
        parts.push('<rect x="' + (PAD + margin * scale).toFixed(2) + '" ' +
            'y="' + (PAD + margin * scale).toFixed(2) + '" ' +
            'width="' + ((sheetW - 2 * margin) * scale).toFixed(2) + '" ' +
            'height="' + ((sheetH - 2 * margin) * scale).toFixed(2) + '" ' +
            'fill="none" stroke="#999999" stroke-width="0.6" stroke-dasharray="2 1"/>');

        // Изделия с контуром насечки. Блок центрируем по печатной области:
        // она симметрична (поля одинаковые), поэтому блок оказывается
        // по центру листа, а не прижат к верхнему левому углу.
        var blockW = layout.cols * drawW + (layout.cols - 1) * gap;
        var blockH = layout.rows * drawH + (layout.rows - 1) * gap;
        var startX = margin + (sheetW - 2 * margin - blockW) / 2;
        var startY = margin + (sheetH - 2 * margin - blockH) / 2;

        // Форма изделия: прямоугольник, произвольная или круг.
        var shape = this.options.calculator.item_shape || 'rectangle';
        var fill = 'rgba(11, 134, 97, 0.18)';

        for (var row = 0; row < layout.rows; row++) {
            for (var col = 0; col < layout.cols; col++) {
                var x = PAD + (startX + col * (drawW + gap)) * scale;
                var y = PAD + (startY + row * (drawH + gap)) * scale;
                var iw = drawW * scale;
                var ih = drawH * scale;

                if (shape === 'circle') {
                    parts.push('<circle cx="' + (x + iw / 2).toFixed(2) + '" ' +
                        'cy="' + (y + ih / 2).toFixed(2) + '" ' +
                        'r="' + (Math.min(iw, ih) / 2).toFixed(2) + '" ' +
                        'fill="' + fill + '" stroke="#0B8661" stroke-width="0.5"/>');
                } else if (shape === 'freeform') {
                    // Скруглённые углы и мягкая волна; кривая строится
                    // внутрь габарита, поэтому зазор сохраняется.
                    var path = this._softShapePath(x, y, iw, ih);
                    parts.push('<path d="' + path + '" fill="' + fill +
                        '" stroke="#0B8661" stroke-width="0.5"/>');
                } else {
                    parts.push('<rect x="' + x.toFixed(2) + '" y="' + y.toFixed(2) + '" ' +
                        'width="' + iw.toFixed(2) + '" height="' + ih.toFixed(2) + '" ' +
                        'fill="' + fill + '" stroke="#0B8661" stroke-width="0.5"/>');
                }
            }
        }

        svg.innerHTML = parts.join('');
    },


    // ========================================================================
    // 11. ФОРМАТИРОВАНИЕ
    // ========================================================================

    /**
     * Форматирует миллиметры: убирает лишние нули.
     *   90       → "90"
     *   90.00    → "90"
     *   90.5     → "90.5"
     *   85.25    → "85.25"
     */
    formatMm: function (v) {
        var s = (Math.round(v * 100) / 100).toString();
        return s;
    },

    /**
     * Форматирует цену: "1234,56 ₽".
     */
    formatPrice: function (v) {
        return (Math.round(v * 100) / 100).toFixed(2).replace('.', ',') + ' ₽';
    },

    /**
     * Форматирует массу: граммы → килограммы с 3 знаками.
     */
    formatMass: function (grams) {
        return (grams / 1000).toFixed(3).replace('.', ',') + ' кг';
    },

    /**
     * Форматирует объём: см³ → литры с 3 знаками.
     */
    formatVolume: function (cm3) {
        return (cm3 / 1000).toFixed(3).replace('.', ',') + ' л';
    },


    // ========================================================================
    // 12. СОЗДАНИЕ ПРОСЧЁТА (для сотрудников)
    // ========================================================================

    /**
     * Возвращает CSRF-токен из meta-тега.
     */
    getCsrfToken: function () {
        var meta = document.querySelector('meta[name="csrf-token"]');
        return meta ? meta.getAttribute('content') : '';
    },

    /**
     * Собирает payload для запросов (price или create-proschet).
     * Используется и в onCalculate, и в onCreateProschet.
     */
    _buildPayload: function () {
        var circulation = this.state.circulation;

        var components = [];
        this.options.components.forEach(function (comp) {
            var st = this.state[comp.id];
            var item = {
                component_id: comp.id,
                print_combo: st.print_combo,
                paper_id: st.paper_id,
                width_mm: st.width_mm,
                height_mm: st.height_mm,
                lamination_enabled: st.lamination_enabled,
                work_ids: st.work_ids,
                work_quantities: st.work_quantities
            };
            if (st.lamination_enabled) {
                item.lamination_side = st.lamination_side;
                item.film_id = st.film_id;
            }
            components.push(item);
        }, this);

        var payload = {
            circulation: circulation,
            components: components
        };

        if (this.options.calculator.product_type === 'multipage') {
            payload.total_pages = parseInt(document.getElementById('wc-total-pages').value, 10);
            payload.booklet_orientation = document.getElementById('wc-booklet-orientation').value;
            payload.binding_id = parseInt(document.getElementById('wc-binding').value, 10);
        }

        return payload;
    },

    /**
     * Общая часть создания просчёта: отправляет форму на create-proschet.
     * Возвращает Promise с JSON-ответом.
     */
    _postCreateProschet: function () {
        var payload = this._buildPayload();
        return fetch(this.config.createProschetUrl, {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json',
                'X-Requested-With': 'XMLHttpRequest',
                'X-CSRFToken': this.getCsrfToken()
            },
            body: JSON.stringify(payload)
        }).then(function (r) { return r.json(); });
    },

    /**
     * Создаёт просчёт и выполняет действие:
     *   'proschet'  — открыть его на /proschety/;
     *   'template'  — перейти в /shablony/?proschet_id=…;
     *   'new_order' — создать заказ (дальше работает price_orders.js);
     *   'existing'  — добавить в существующий заказ (price_orders.js).
     */
    _createProschetAndAct: function (action, btn) {
        if (this.state.recalcInProgress || this.state.createInProgress) return;

        if (!this.checkFormValidity()) {
            this.showError('Заполните форму корректно перед созданием просчёта');
            return;
        }

        this.state.createInProgress = true;

        var originalText = btn ? btn.textContent : '';
        if (btn) {
            btn.disabled = true;
            btn.textContent = 'Создание…';
        }

        var self = this;

        this._postCreateProschet()
        .then(function (data) {
            if (!data.success) {
                self.state.createInProgress = false;
                if (btn) { btn.disabled = false; btn.textContent = originalText; }
                self.showError(data.error || 'Не удалось создать просчёт');
                return;
            }

            // id просчёта забирают кнопки заказа через
            // window.priceSection.getCurrentProschetId().
            self.state.lastProschetId = data.proschet_id;

            if (action === 'proschet') {
                var proschetUrl = '/proschety/?proschet_id=' + data.proschet_id;
                if (self.isInternalEmbed) {
                    try {
                        window.top.location.href = proschetUrl;
                        return;
                    } catch (e) {
                        // Если родитель недоступен — переходим внутри iframe.
                    }
                }
                window.location.href = proschetUrl;
                return;
            }

            if (action === 'template') {
                var templateUrl = '/shablony/?proschet_id=' + data.proschet_id;
                if (self.isInternalEmbed) {
                    try {
                        window.top.location.href = templateUrl;
                        return;
                    } catch (e) {
                        // Если родитель недоступен — переходим внутри iframe.
                    }
                }
                window.location.href = templateUrl;
                return;
            }

            // Дальше работу делает price_orders.js: он находит скрытую
            // кнопку по id и сам вызывает нужный эндпоинт заказов.
            var hiddenId = action === 'new_order'
                ? 'create-new-order-btn'
                : 'add-to-existing-order-btn';
            var hiddenBtn = document.getElementById(hiddenId);

            if (!hiddenBtn) {
                self.state.createInProgress = false;
                if (btn) { btn.disabled = false; btn.textContent = originalText; }
                self.showError('Не найдена кнопка действия');
                return;
            }

            hiddenBtn.click();

            // Если заказ создать не удалось, страница останется —
            // вернём кнопку через 5 секунд.
            setTimeout(function () {
                self.state.createInProgress = false;
                if (btn && document.body.contains(btn)) {
                    btn.disabled = false;
                    btn.textContent = originalText;
                }
            }, 5000);
        })
        .catch(function (err) {
            console.error(err);
            self.state.createInProgress = false;
            if (btn) { btn.disabled = false; btn.textContent = originalText; }
            self.showError('Ошибка сети при создании просчёта');
        });
    },

    // «Создать просчёт» — открыть просчёт на /proschety/.
    onCreateProschet: function (btn) {
        this._createProschetAndAct('proschet', btn);
    },

    // «Создать шаблон» — создать просчёт и перейти в справочник шаблонов.
    onCreateTemplate: function (btn) {
        this._createProschetAndAct('template', btn);
    },

    // «Создать новый заказ» — создать просчёт и новый заказ из него.
    onCreateNewOrder: function (btn) {
        this._createProschetAndAct('new_order', btn);
    },

    // «Добавить в имеющийся» — создать просчёт и выбрать заказ.
    onAddToExistingOrder: function (btn) {
        this._createProschetAndAct('existing', btn);
    },

    /**
     * Режим iframe (клиент на bukva-a.ru): по клику «Добавить в корзину»
     * на Шаге 2 просто показываем заглушку. На Шаге 5 здесь будет:
     *   1) fetch POST /web-calc/api/<slug>/add-to-cart/;
     *   2) получение product_id созданного товара;
     *   3) window.parent.postMessage(...).
     */
    /**
     * Настраивает страницу для работы внутри iframe на bukva-a.ru:
     *   1. Вешает класс wc-embedded на <body> — CSS убирает фон и тень обёртки.
     *   2. Прячет .wc-header (логотип и заголовок «Визитки») — у клиента уже есть
     *      шапка сайта, дублирование не нужно.
     *   3. Сообщает родителю (bukva-a.ru) текущую высоту страницы, чтобы
     *      родитель мог выставить iframe.style.height ровно под контент.
     *   4. Ставит ResizeObserver: как только контент меняет высоту
     *      (раскрылся блок ламинации, показалась ошибка и т.п.) — снова шлём.
     */
    _setupEmbeddedMode: function () {
        var self = this;

        // 1. Класс на body И на html: CSS применит нужные стили
        //    к обоим, чтобы ни одно из них не растягивалось
        //    до min-height: 100vh (иначе iframe растёт бесконечно).
        document.body.classList.add('wc-embedded');
        document.documentElement.classList.add('wc-embedded');

        // При клике за пределами iframe (по фону, другим карточкам или
        // боковой панели родительской страницы) фокус уходит из калькулятора.
        // Закрываем все раскрытые выпадающие списки.
        window.addEventListener('blur', function () {
            self._closeAllPaperMenus();
        });

        // 2. Скрыть нашу шапку — логотип и заголовок.
        var header = document.querySelector('.wc-header');
        if (header) header.style.display = 'none';

        // 3. Первая отправка высоты — после того, как DOM отрисуется.
        //    requestAnimationFrame гарантирует, что размеры уже посчитаны.
        requestAnimationFrame(function () {
            self._sendHeightToParent();
        });

        // 4. Следим за изменениями высоты. ResizeObserver поддерживается
        //    во всех современных браузерах (Chrome, Firefox, Safari, Edge).
        if (typeof ResizeObserver !== 'undefined') {
            var observer = new ResizeObserver(function () {
                self._sendHeightToParent();
            });
            observer.observe(document.body);
        } else {
            // Запасной вариант для очень старых браузеров: раз в секунду проверяем.
            setInterval(function () {
                self._sendHeightToParent();
            }, 1000);
        }
    },

    /**
     * Отправляет родительскому окну (bukva-a.ru) текущую высоту body.
     * Формат сообщения: { type: 'mg-resize', height: <число> }.
     * Родитель слушает 'message' и подгоняет iframe.style.height.
     *
     * ВАЖНО: targetOrigin жёстко зашит на https://bukva-a.ru —
     * это защита от того, что сообщение уйдёт неизвестно куда.
     * Если открыто не в iframe — просто ничего не делаем.
     */
    _sendHeightToParent: function () {
        // Отправляем только из iframe (сайт или внутренняя страница ИС).
        if (!this.isEmbedded && !this.isInternalEmbed) return;

        // Высоту считаем через getBoundingClientRect().height —
        // это фактическая высота содержимого <body>, не зависящая
        // от высоты вьюпорта iframe. body.scrollHeight так не умеет:
        // когда контент короче вьюпорта, он возвращает высоту вьюпорта,
        // и получается цикл (родитель увеличивает iframe → iframe снова
        // возвращает бо́льшую высоту → родитель снова увеличивает).
        var height = Math.ceil(document.body.getBoundingClientRect().height);

        // Не отправляем одно и то же значение повторно. Иначе каждое
        // срабатывание ResizeObserver (а он ловит любые изменения, включая
        // изменение высоты iframe со стороны родителя) будет отправлять
        // postMessage заново.
        if (this._lastSentHeight === height) {
            return;
        }
        this._lastSentHeight = height;

        // Определяем origin родителя ДИНАМИЧЕСКИ (см. _getParentOrigin ниже).
        var targetOrigin = this._getParentOrigin();

        try {
            // Отправляем родителю сообщение с типом 'mg-resize'
            // и вычисленной высотой. Родитель (см. vizitkicalc.php)
            // слушает 'message' и подгоняет iframe.style.height.
            window.parent.postMessage(
                { type: 'mg-resize', height: height },
                targetOrigin
            );
        } catch (e) {
            // Если postMessage упал (например, экзотический браузер
            // или запрет на cross-origin) — пишем в консоль, но не падаем.
            console.warn('postMessage to parent failed:', e);
        }
    },

    /**
     * Возвращает origin родительской страницы (например, 'https://www.bukva-a.ru').
     *
     * Зачем нужен этот метод:
     *   При вызове window.parent.postMessage(msg, targetOrigin) браузер
     *   сверяет targetOrigin с реальным origin родителя. Если они
     *   не совпадают ХОТЯ БЫ ОДНИМ СИМВОЛОМ (например, у нас 'https://bukva-a.ru',
     *   а родитель на 'https://www.bukva-a.ru') — сообщение молча
     *   отбрасывается: ни ошибки, ни предупреждения, вообще ничего.
     *   Поэтому вместо жёсткой строки берём origin из document.referrer —
     *   это URL страницы, с которой загружен наш iframe.
     *
     * Логика:
     *   1. Если document.referrer непустой — парсим его через new URL()
     *      и берём .origin (получится, например, 'https://www.bukva-a.ru').
     *   2. Если referrer пустой (некоторые браузеры/настройки приватности
     *      его не отдают) или битый (не парсится) — возвращаем fallback
     *      'https://www.bukva-a.ru' — именно на этом домене сейчас сайт.
     *      В будущем, если сайт переедет на другой домен, поменять здесь.
     */
    _getParentOrigin: function () {
        // Внутренний iframe ИС: родитель — тот же домен, referrer не нужен.
        if (this.isInternalEmbed) {
            return window.location.origin;
        }
        try {
            // document.referrer — строка URL родителя. У нас получится
            // что-то вроде 'https://www.bukva-a.ru/vizitkicalc'.
            if (document.referrer) {
                // new URL() парсит строку и даёт доступ к отдельным частям.
                // .origin — это схема + домен + порт, т.е. именно то,
                // что нужно вторым аргументом postMessage.
                return new URL(document.referrer).origin;
            }
        } catch (e) {
            // Если URL битый и new URL() бросил исключение —
            // просто проваливаемся к fallback ниже.
        }
        // Резервный вариант: основной домен сайта с www.
        return 'https://www.bukva-a.ru';
    },

    /**
     * Режим iframe: клик по «Добавить в корзину» на bukva-a.ru.
     *
     * Последовательность:
     *   1. Проверяем, что форма валидна.
     *   2. Собираем payload (те же параметры, что для расчёта цены).
     *   3. Отправляем POST на /web-calc/api/<slug>/add-to-cart/.
     *      Django создаёт товар в каталоге bukva-a.ru через Moguta API
     *      и возвращает его product_id.
     *   4. Через postMessage передаём родительской странице (bukva-a.ru)
     *      id товара. Родитель сам добавит его в корзину Moguta.
     */
    onAddToCart: function () {

        // Если прямо сейчас выполняется другой пересчёт/запрос —
        // выходим, чтобы не было двух параллельных POST-запросов.
        // Флаг recalcInProgress ставится в onCalculate / onCreateProschet
        // и сбрасывается в .finally().
        if (this.state.recalcInProgress) return;

        // Проверяем, что все поля формы заполнены корректно
        // (тираж в границах, размеры всех компонентов в допустимых
        // пределах). Если хоть что-то не так — показываем ошибку
        // и прекращаем: отправлять на сервер нечего.
        if (!this.checkFormValidity()) {
            this.showError('Заполните форму корректно перед добавлением в корзину');
            return;
        }

        // Собираем payload из состояния формы — ту же самую структуру,
        // что использует расчёт цены: тираж, компоненты, работы и т.п.
        var payload = this._buildPayload();

        // Находим кнопку «Добавить в корзину» в блоке результата,
        // чтобы менять её состояние во время запроса (disable + текст).
        var btn = document.querySelector('.wc-result-add-to-cart');

        // Запоминаем исходный текст кнопки. Если запрос упадёт —
        // вернём кнопке именно этот текст («Добавить в корзину»),
        // чтобы пользователь мог попробовать снова.
        var originalText = btn ? btn.textContent : 'Добавить в корзину';

        // Если кнопка на странице есть — блокируем её и меняем текст,
        // чтобы пользователь не нажимал повторно, пока идёт запрос.
        if (btn) {
            btn.disabled = true;
            btn.textContent = 'Добавляем…';
        }

        // Сохраняем ссылку на объект WC в переменную self.
        // ВАЖНО: внутри .then(function(data){...}) ниже — это обычная
        // функция, а не стрелочная, поэтому this внутри неё уже НЕ WC,
        // а undefined (файл в strict mode). Обращаться к методам
        // и полям объекта нужно через self.
        var self = this;

        // Собираем URL эндпоинта add-to-cart.
        // Слаг берём из window.WC_CONFIG (задан в HTML-шаблоне).
        // Эндпоинт @csrf_exempt — токен не нужен.
        var url = '/web-calc/api/' + this.config.slug + '/add-to-cart/';

        // Отправляем POST-запрос на Django.
        fetch(url, {
            // HTTP-метод — POST, потому что создаём товар в каталоге.
            method: 'POST',

            // Заголовки: говорим, что тело — JSON, и помечаем AJAX.
            headers: {
                'Content-Type': 'application/json',
                'X-Requested-With': 'XMLHttpRequest'
                // CSRF не нужен — на Django у этого эндпоинта @csrf_exempt
            },

            // Тело запроса — payload в виде JSON-строки.
            body: JSON.stringify(payload)
        })

        // Шаг 1: получаем Response, но тело ещё не читали.
        // Возвращаем промис с .json() — распарсит JSON в объект.
        .then(function (r) { return r.json(); })

        // Шаг 2: получаем уже распарсенные данные от Django.
        .then(function (data) {
            // Если Django вернул success:false — значит, товар
            // не создан (ошибка валидации, ошибка Moguta и т.п.).
            if (!data.success) {
                // Показываем текст ошибки от сервера в блоке результата.
                self.showError(data.error || 'Не удалось создать товар');
                // Возвращаем кнопку в исходное состояние — пользователь
                // должен иметь возможность попробовать снова.
                if (btn) { btn.disabled = false; btn.textContent = originalText; }
                // Прекращаем выполнение — не пытаемся отправить
                // postMessage с несуществующим product_id.
                return;
            }
            // ===== Товар создаёт сайт =====
            // ИС отдала подписанный пакет (data.import). Отправляем его
            // на эндпоинт сайта — он создаст товар и вернёт product_id.
            // Запрос синхронный, чтобы не перестраивать всю цепочку
            // обработки; позже заменим на асинхронный.
            if (data.import && data.import.payload && data.import.sig) {
                var importResult = null;
                try {
                    var xhr = new XMLHttpRequest();
                    xhr.open('POST', '/beauty-import.php', false);
                    xhr.setRequestHeader('Content-Type', 'application/json');
                    xhr.send(JSON.stringify({
                        payload: data.import.payload,
                        sig: data.import.sig,
                        ts: data.import.ts
                    }));
                    importResult = JSON.parse(xhr.responseText);
                } catch (importError) {
                    console.error('beauty-import failed:', importError);
                }

                if (!importResult || importResult.status !== 'ok' || !importResult.product_id) {
                    self.showError('Не удалось подготовить товар. Попробуйте через минуту.');
                    if (btn) { btn.disabled = false; btn.textContent = originalText; }
                    return;
                }

                data.product_id = importResult.product_id;
            }


            // Успех: отдаём product_id родителю через postMessage.
            try {
                // window.parent — это окно bukva-a.ru, внутри которого
                // крутится наш iframe. postMessage — единственный способ
                // передать туда данные (напрямую к родителю обратиться
                // нельзя — это cross-origin).
                window.parent.postMessage(
                    {
                        // Тип сообщения — родитель по нему понимает,
                        // что пора запускать addProductToMogutaCart.
                        type: 'mg-add-to-cart',

                        // ID товара, который только что создан в каталоге
                        // Moguta на стороне Django. Именно по нему родитель
                        // сделает POST /cart и товар попадёт в корзину.
                        productId: data.product_id,

                        // Название товара — родитель может показать его
                        // в уведомлении или всплывающем сообщении.
                        productTitle: data.product_title,

                        // Цена за весь тираж — передаётся как информационное
                        // поле (родитель её не использует при добавлении
                        // в корзину, но может показать для проверки).
                        price: data.price,

                        // Характеристики товара (размер, тираж, печать,
                        // бумага и т.п.). Родитель отправит их в Moguta
                        // вместе с добавлением в корзину — они появятся
                        // под названием товара. Если Django не прислал —
                        // подставляем пустой массив, чтобы родитель
                        // не упал на properties.forEach(undefined).
                        properties: data.properties || []
                    },

                    // targetOrigin — обязательный второй аргумент.
                    // Браузер сверяет его с реальным origin родителя,
                    // и если есть хоть одно расхождение — сообщение
                    // МОЛЧА отбрасывается (никакой ошибки в консоли).
                    //
                    // ВАЖНО: здесь нельзя писать this._getParentOrigin().
                    // Мы находимся внутри .then(function(data){...}) —
                    // это обычная функция, и this здесь указывает
                    // не на WC, а на undefined. Именно поэтому чуть выше
                    // сохранена ссылка `var self = this;`. Правильно —
                    // обращаться через self:
                    //
                    //   self._getParentOrigin() — метод объекта WC,
                    //   который возвращает origin из document.referrer
                    //   (например, 'https://www.bukva-a.ru').
                    //
                    // Именно на этом шаге ранее и падало с ошибкой:
                    // «Cannot read properties of undefined (reading '_getParentOrigin')»,
                    // потому что было `this._getParentOrigin()`.
                    self._getParentOrigin()
                );
            } catch (e) {
                // Ошибка отправки postMessage (крайне редко: например,
                // если родитель закрылся прямо во время запроса).
                // Просто логируем — не роняем весь обработчик.
                console.error('postMessage to parent failed:', e);
            }

            // Возвращаем кнопку в исходное состояние: пользователь
            // может добавлять товар повторно (например, с другими
            // параметрами — размером, тиражом и т.п.).
            if (btn) { btn.disabled = false; btn.textContent = originalText; }
        })

        // Обработка сетевой ошибки fetch (сервер недоступен,
        // DNS не разрешается, оборвалось соединение и т.п.).
        .catch(function (err) {
            // Пишем детали в консоль — для отладки.
            console.error(err);
            // Показываем пользователю понятное сообщение в блоке результата.
            self.showError('Ошибка сети при добавлении в корзину');
            // Возвращаем кнопку в исходное состояние.
            if (btn) { btn.disabled = false; btn.textContent = originalText; }
        });
    }

};

// ============================================================================
// ЗАПУСК
// ============================================================================

document.addEventListener('DOMContentLoaded', function () {
    WC.init();
});