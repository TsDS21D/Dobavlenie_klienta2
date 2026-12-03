/*
sroki/static/sroki/js/tiers.js

Уровни сроков:
  • двойной клик по значению — редактирование;
  • Enter или уход из поля — значение сохраняется сразу;
  • Esc — отменить правку;
  • «Добавить строку» и крестик удаления тоже сохраняют таблицу сразу;
  • уведомления — карточки сверху слева, как в «Просчётах».
*/

(function () {
    'use strict';

    function csrfToken() {
        var input = document.querySelector('input[name="csrfmiddlewaretoken"]');
        return input ? input.value : '';
    }

    function showToast(text, isError) {
        var container = document.getElementById('sroki-toasts');
        if (!container) {
            return;
        }

        var toast = document.createElement('div');
        toast.className = 'sroki-toast ' + (isError ? 'is-error' : 'is-success');

        var span = document.createElement('span');
        span.textContent = text;

        var close = document.createElement('button');
        close.type = 'button';
        close.className = 'sroki-toast-close';
        close.textContent = '×';
        close.addEventListener('click', function () {
            toast.remove();
        });

        toast.appendChild(span);
        toast.appendChild(close);
        container.appendChild(toast);

        setTimeout(function () {
            if (toast.parentNode) {
                toast.remove();
            }
        }, 5000);
    }

    function cellValue(cell) {
        var span = cell.querySelector('.sroki-cell-value');
        if (!span) {
            return '';
        }
        var text = span.textContent.trim();
        return text === 'свыше' ? '' : text;
    }

    function setCellValue(cell, value) {
        var span = cell.querySelector('.sroki-cell-value');
        if (!span) {
            return;
        }

        if (cell.dataset.field === 'max_amount') {
            if (value === '') {
                span.textContent = 'свыше';
                span.classList.add('is-empty');
            } else {
                span.textContent = value;
                span.classList.remove('is-empty');
            }
        } else {
            span.textContent = value;
        }
    }

    function collectRows() {
        var rows = [];

        document.querySelectorAll('#tiers-body tr').forEach(function (row) {
            var amountCell = row.querySelector('[data-field="max_amount"]');
            var daysCell = row.querySelector('[data-field="days"]');

            rows.push({
                max_amount: amountCell ? cellValue(amountCell) : '',
                days: daysCell ? cellValue(daysCell) : ''
            });
        });

        return rows;
    }

    function persist(successMessage) {
        return fetch('/sroki/api/tiers/', {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json',
                'X-CSRFToken': csrfToken()
            },
            body: JSON.stringify({ rows: collectRows() })
        })
            .then(function (response) {
                return response.json().then(function (data) {
                    return { ok: response.ok, data: data };
                });
            })
            .then(function (result) {
                if (!result.ok || !result.data.ok) {
                    throw new Error(result.data.error || 'Ошибка сохранения');
                }
                if (successMessage) {
                    showToast(successMessage, false);
                }
                return true;
            })
            .catch(function (error) {
                showToast(error.message, true);
                return false;
            });
    }

    function startEdit(cell) {
        if (cell.querySelector('input')) {
            return;
        }

        var field = cell.dataset.field;
        var input = document.createElement('input');
        input.type = 'number';
        input.className = 'sroki-inline-input';
        input.value = cellValue(cell);

        if (field === 'max_amount') {
            input.step = '0.01';
            input.min = '0';
            input.placeholder = 'свыше';
        } else {
            input.step = '1';
            input.min = '1';
            input.max = '90';
        }

        var span = cell.querySelector('.sroki-cell-value');
        span.style.display = 'none';
        cell.appendChild(input);
        input.focus();
        input.select();

        function finish(commit) {
            if (!input.parentNode) {
                return;
            }

            if (commit) {
                var oldValue = cellValue(cell);
                var newValue = input.value.trim().replace(',', '.');

                setCellValue(cell, newValue);

                input.remove();
                span.style.display = '';

                if (newValue !== oldValue) {
                    // Сохраняем сразу. Если сервер не принял значение —
                    // возвращаем прежнее, чтобы на экране не осталось
                    // несохранённого числа.
                    persist('Изменения сохранены.').then(function (ok) {
                        if (!ok) {
                            setCellValue(cell, oldValue);
                        }
                    });
                }
                return;
            }

            input.remove();
            span.style.display = '';
        }

        input.addEventListener('keydown', function (event) {
            if (event.key === 'Enter') {
                event.preventDefault();
                finish(true);
            } else if (event.key === 'Escape') {
                event.preventDefault();
                finish(false);
            }
        });

        input.addEventListener('blur', function () {
            finish(true);
        });
    }

    function createRow() {
        var row = document.createElement('tr');

        var amountCell = document.createElement('td');
        amountCell.className = 'sroki-editable';
        amountCell.dataset.field = 'max_amount';
        amountCell.innerHTML = '<span class="sroki-cell-value is-empty">свыше</span>';

        var daysCell = document.createElement('td');
        daysCell.className = 'sroki-editable';
        daysCell.dataset.field = 'days';
        daysCell.innerHTML = '<span class="sroki-cell-value">2</span>';

        var actions = document.createElement('td');
        actions.className = 'col-actions';
        actions.innerHTML = '<button type="button" class="sroki-btn-delete js-remove-row" ' +
            'title="Удалить" aria-label="Удалить">×</button>';

        row.appendChild(amountCell);
        row.appendChild(daysCell);
        row.appendChild(actions);

        return row;
    }

    document.addEventListener('DOMContentLoaded', function () {
        var body = document.getElementById('tiers-body');

        body.addEventListener('dblclick', function (event) {
            var cell = event.target.closest('.sroki-editable');
            if (cell) {
                startEdit(cell);
            }
        });

        document.getElementById('tiers-add-row').addEventListener('click', function () {
            body.appendChild(createRow());
            persist('Строка добавлена.');
        });

        body.addEventListener('click', function (event) {
            if (!event.target.closest('.js-remove-row')) {
                return;
            }

            if (body.querySelectorAll('tr').length <= 1) {
                showToast('Нужен хотя бы один уровень.', true);
                return;
            }

            event.target.closest('tr').remove();
            persist('Строка удалена.');
        });
    });
})();