/*
orders/static/orders/js/confirm.js

Общее модальное подтверждение в стиле системы.
Использование:
    orderConfirm('Заголовок', 'Текст', function () { ... });
*/

(function () {
    'use strict';

    function close() {
        var overlay = document.getElementById('order-confirm-overlay');
        if (overlay) {
            overlay.style.display = 'none';
        }
    }

    window.orderConfirm = function (title, text, onYes) {
        var overlay = document.getElementById('order-confirm-overlay');
        if (!overlay) {
            // Страховка: если разметки нет, спрашиваем стандартно.
            if (window.confirm(title + '\n\n' + text)) {
                onYes();
            }
            return;
        }

        var titleEl = document.getElementById('order-confirm-title');
        var textEl = document.getElementById('order-confirm-text');
        var yesBtn = document.getElementById('order-confirm-yes');
        var noBtn = document.getElementById('order-confirm-no');

        if (titleEl) titleEl.textContent = title;
        if (textEl) textEl.textContent = text;

        overlay.style.display = 'flex';

        function onYesClick() {
            close();
            onYes();
        }

        // Обработчики пересоздаём, чтобы не накапливались.
        var newYes = yesBtn.cloneNode(true);
        var newNo = noBtn.cloneNode(true);
        yesBtn.parentNode.replaceChild(newYes, yesBtn);
        noBtn.parentNode.replaceChild(newNo, noBtn);

        newYes.addEventListener('click', onYesClick);
        newNo.addEventListener('click', close);

        overlay.addEventListener('click', function (event) {
            if (event.target === overlay) {
                close();
            }
        });

        document.addEventListener('keydown', function handler(event) {
            if (event.key === 'Escape') {
                close();
                document.removeEventListener('keydown', handler);
            }
        });
    };
})();