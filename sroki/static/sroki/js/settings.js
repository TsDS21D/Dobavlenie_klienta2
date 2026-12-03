/*
sroki/static/sroki/js/settings.js

Настройки расчёта сроков:
  • двойной клик по значению — редактирование;
  • Enter или уход из поля — сохранение сразу;
  • Esc — отмена;
  • при ошибке значение возвращается назад и показывается красное уведомление;
  • уведомления — карточки сверху слева, как в «Уровнях сроков».
*/

(function () {
    'use strict';

    var FIELDS = ['cutoff_hour', 'ready_hour', 'delivery_from', 'delivery_to'];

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
        return span ? span.textContent.trim() : '';
    }

    function setCellValue(cell, value) {
        var span = cell.querySelector('.sroki-cell-value');
        if (span) {
            span.textContent = value;
        }
    }

    function collectSettings() {
        var data = {};

        FIELDS.forEach(function (field) {
            var cell = document.querySelector('[data-field="' + field + '"]');
            data[field] = cell ? cellValue(cell) : '';
        });

        return data;
    }

    function persist(successMessage) {
        return fetch('/sroki/api/settings/', {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json',
                'X-CSRFToken': csrfToken()
            },
            body: JSON.stringify(collectSettings())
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

        var input = document.createElement('input');
        input.type = 'number';
        input.className = 'sroki-inline-input';
        input.min = '0';
        input.max = '23';
        input.step = '1';
        input.value = cellValue(cell);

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
                var newValue = input.value.trim();

                setCellValue(cell, newValue);
                input.remove();
                span.style.display = '';

                if (newValue !== oldValue) {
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

    document.addEventListener('DOMContentLoaded', function () {
        document.querySelectorAll('#settings-body .sroki-editable').forEach(function (cell) {
            cell.addEventListener('dblclick', function () {
                startEdit(cell);
            });
        });
    });
})();