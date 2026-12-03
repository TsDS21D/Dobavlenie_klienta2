/*
sroki/static/sroki/js/index.js

1. Клик по дню переключает: рабочий ↔ выходной.
   У пустого дня первый клик ставит противоположное обычному смыслу:
   по будню — «выходной», по субботе/воскресенью — «рабочий».
2. Клик по месяцу выделяет его; кнопка «Обновить» загружает
   производственный календарь и раскрашивает все дни месяца.
3. Клик по свободному месту или Esc снимает выделение.
*/

(function () {
    'use strict';

    var CLASSES = ['is-working', 'is-off', 'is-weekend'];

    function csrfToken() {
        var input = document.querySelector('input[name="csrfmiddlewaretoken"]');
        return input ? input.value : '';
    }

    function isWeekend(dateString) {
        var weekday = new Date(dateString + 'T00:00:00').getDay();
        return weekday === 0 || weekday === 6;
    }

    function clearSelection() {
        document.querySelectorAll('.sroki-month').forEach(function (month) {
            month.classList.remove('is-selected');
            var button = month.querySelector('.sroki-month-refresh');
            if (button) {
                button.hidden = true;
            }
        });
    }

    function selectMonth(month) {
        clearSelection();
        month.classList.add('is-selected');
        var button = month.querySelector('.sroki-month-refresh');
        if (button) {
            button.hidden = false;
        }
    }

    function paintCell(cell, kind) {
        CLASSES.forEach(function (name) {
            cell.classList.remove(name);
        });

        var month = cell.closest('.sroki-month');
        var filled = month && month.dataset.filled === '1';

        if (kind === 'working') {
            cell.classList.add('is-working');
        } else if (kind === 'off') {
            cell.classList.add('is-off');
        } else if (!filled && isWeekend(cell.dataset.date)) {
            // Незаполненный месяц: обычный выходной показываем серым.
            cell.classList.add('is-weekend');
        }

        cell.dataset.kind = kind || '';
    }

    function nextKind(cell) {
        var kind = cell.dataset.kind || '';

        if (kind === 'working') {
            return 'off';
        }
        if (kind === 'off') {
            return 'working';
        }

        // Пустой день: ставим противоположное обычному смыслу.
        return isWeekend(cell.dataset.date) ? 'working' : 'off';
    }

    function saveDay(cell) {
        var kind = nextKind(cell);

        fetch('/sroki/api/day/', {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json',
                'X-CSRFToken': csrfToken()
            },
            body: JSON.stringify({
                date: cell.dataset.date,
                kind: kind
            })
        })
            .then(function (response) {
                if (!response.ok) {
                    throw new Error('HTTP ' + response.status);
                }
                return response.json();
            })
            .then(function (data) {
                if (!data.ok) {
                    throw new Error(data.error || 'Ошибка сохранения');
                }
                paintCell(cell, data.kind);
            })
            .catch(function (error) {
                console.error('Не удалось сохранить день:', error);
                alert('Не удалось сохранить отметку. Попробуйте ещё раз.');
            });
    }

    function loadMonth(month, button) {
        button.disabled = true;
        button.textContent = 'Загрузка…';

        fetch('/sroki/api/load-month/', {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json',
                'X-CSRFToken': csrfToken()
            },
            body: JSON.stringify({
                year: Number(month.dataset.year),
                month: Number(month.dataset.month)
            })
        })
            .then(function (response) {
                return response.json().then(function (data) {
                    return { ok: response.ok, data: data };
                });
            })
            .then(function (result) {
                if (!result.ok || !result.data.ok) {
                    throw new Error(result.data.error || 'Ошибка загрузки');
                }

                var days = result.data.days || {};

                // Месяц стал заполненным: все дни получают свой цвет.
                month.dataset.filled = '1';

                month.querySelectorAll('td[data-date]').forEach(function (cell) {
                    var kind = days[cell.dataset.date];
                    if (kind === undefined) {
                        return;
                    }
                    paintCell(cell, kind);
                });
            })
            .catch(function (error) {
                console.error('Не удалось загрузить календарь:', error);
                alert('Не удалось загрузить календарь месяца: ' + error.message);
            })
            .finally(function () {
                button.disabled = false;
                button.textContent = 'Обновить';
            });
    }

    document.addEventListener('DOMContentLoaded', function () {
        // Выбор месяца и кнопка «Обновить».
        document.querySelectorAll('.sroki-month').forEach(function (month) {
            month.addEventListener('click', function (event) {
                if (event.target.closest('.sroki-month-refresh')) {
                    return;
                }
                selectMonth(month);
            });

            var button = month.querySelector('.sroki-month-refresh');
            if (button) {
                button.addEventListener('click', function (event) {
                    event.stopPropagation();
                    loadMonth(month, button);
                });
            }
        });

        // Клик по дню.
        document.querySelectorAll('.sroki-calendar td[data-date]').forEach(function (cell) {
            cell.addEventListener('click', function () {
                var month = cell.closest('.sroki-month');
                if (month) {
                    selectMonth(month);
                }
                saveDay(cell);
            });
        });

        // Клик по свободному месту снимает выделение.
        document.addEventListener('click', function (event) {
            if (!event.target.closest('.sroki-month')) {
                clearSelection();
            }
        });

        // Esc снимает выделение.
        document.addEventListener('keydown', function (event) {
            if (event.key === 'Escape') {
                clearSelection();
            }
        });
    });
})();