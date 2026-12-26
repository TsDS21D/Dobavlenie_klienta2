/* ============================================================================
   orders/static/orders/js/file_review.js
   Статусы файлов и отправка правки из карточек /orders/.
   Общий скрипт: подключается в orders/base.html для списка и карточки заказа.
   ========================================================================== */
(function () {
    'use strict';

    function getCsrfToken() {
        var meta = document.querySelector('meta[name="csrf-token"]');
        return meta ? meta.getAttribute('content') : '';
    }

    function getTabId() {
        return (window.getTabId ? window.getTabId() : '');
    }

    function reloadPage() {
        window.location.reload();
    }

    function showError(message) {
        window.alert(message || 'Не удалось выполнить действие');
    }

    document.addEventListener('change', function (event) {
        var select = event.target.closest('.list-orders-file-status-select');
        if (!select) return;

        var fileId = select.getAttribute('data-file-id');
        if (!fileId) return;

        var original = select.getAttribute('data-saved') || '';
        select.disabled = true;

        var body = new FormData();
        body.append('status', select.value);

        fetch('/web-orders/api/file/' + fileId + '/status/', {
            method: 'POST',
            headers: {
                'X-CSRFToken': getCsrfToken(),
                'X-Requested-With': 'XMLHttpRequest',
                'X-Tab-Id': getTabId()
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
                    select.value = original;
                    showError((result.data && result.data.error) || 'Не удалось сохранить статус');
                    return;
                }
                reloadPage();
            })
            .catch(function () {
                select.disabled = false;
                select.value = original;
                showError('Ошибка сети при сохранении статуса');
            });
    });

    document.addEventListener('click', function (event) {
        var openButton = event.target.closest('.list-orders-file-replace-open');
        if (openButton) {
            var card = openButton.closest('.list-orders-file');
            var form = card ? card.querySelector('.list-orders-file-replace') : null;
            if (form) form.hidden = false;
            return;
        }

        var cancelButton = event.target.closest('.list-orders-file-replace-cancel');
        if (cancelButton) {
            var cardToClose = cancelButton.closest('.list-orders-file');
            var formToClose = cardToClose
                ? cardToClose.querySelector('.list-orders-file-replace')
                : null;
            if (formToClose) formToClose.hidden = true;
            return;
        }

        var submitButton = event.target.closest('.list-orders-file-replace-submit');
        if (!submitButton) return;

        var fileCard = submitButton.closest('.list-orders-file');
        var replaceForm = fileCard
            ? fileCard.querySelector('.list-orders-file-replace')
            : null;
        if (!fileCard || !replaceForm) return;

        var fileId = submitButton.getAttribute('data-file-id');
        var fileInput = replaceForm.querySelector('.list-orders-file-replace-file');
        var linkInput = replaceForm.querySelector('.list-orders-file-replace-link');
        var commentInput = replaceForm.querySelector('.list-orders-file-replace-comment');
        var visibleCheckbox = replaceForm.querySelector('.list-orders-file-replace-visible');
        var status = replaceForm.querySelector('.list-orders-file-replace-status');

        var file = fileInput && fileInput.files ? fileInput.files[0] : null;
        var link = linkInput ? linkInput.value.trim() : '';

        status.className = 'list-orders-file-replace-status';
        status.textContent = '';

        if (!file && !link) {
            status.textContent = 'Выберите файл или укажите ссылку';
            return;
        }

        var body = new FormData();
        if (file) body.append('file', file);
        if (link) body.append('link_url', link);
        if (commentInput) body.append('comment', commentInput.value.trim());
        if (visibleCheckbox && visibleCheckbox.checked) {
            body.append('is_client_visible', '1');
        }

        submitButton.disabled = true;
        status.textContent = 'Отправка…';

        fetch('/web-orders/api/file/' + fileId + '/replace/', {
            method: 'POST',
            headers: {
                'X-CSRFToken': getCsrfToken(),
                'X-Requested-With': 'XMLHttpRequest',
                'X-Tab-Id': getTabId()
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
                submitButton.disabled = false;
                if (!result.ok || !result.data.success) {
                    status.textContent = (result.data && result.data.error)
                        || 'Не удалось отправить правку';
                    return;
                }
                reloadPage();
            })
            .catch(function () {
                submitButton.disabled = false;
                status.textContent = 'Ошибка сети';
            });
    });
})();
