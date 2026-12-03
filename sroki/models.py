"""
models.py для приложения sroki

Модели для расчёта сроков изготовления заказов:
  • CalendarDay   — производственный календарь (праздники и рабочие субботы);
  • LeadTimeTier  — уровни сроков в зависимости от суммы изделий;
  • TermSettings  — настройки расчёта (час отсечки, час готовности, окно доставки);
  • TermChangeLog — журнал изменений сроков (кто, когда, что поменял).

ВАЖНО: приложение только хранит правила и историю. Сам расчёт сроков
появится отдельным сервисом на следующем шаге.
"""

from decimal import Decimal

from django.conf import settings
from django.db import models


# ============================================================================
# ПРОИЗВОДСТВЕННЫЙ КАЛЕНДАРЬ
# ============================================================================

class CalendarDay(models.Model):
    """
    Один день производственного календаря.

    По умолчанию считаются рабочими все будни (пн–пт). Исключения
    хранятся здесь:
      • holiday           — праздничный или перенесённый выходной;
      • working_saturday  — рабочая суббота (перенос с другого дня).

    Записи можно добавлять и менять в любой момент, в том числе заранее
    на следующий год.
    """

    KIND_WORKING = 'working'
    KIND_OFF = 'off'

    KIND_CHOICES = [
        (KIND_WORKING, 'Рабочий день'),
        (KIND_OFF, 'Выходной'),
    ]

    # Конкретная дата. Уникальная: на один день — одна запись.
    date = models.DateField(
        unique=True,
        verbose_name='Дата',
    )

    # Тип дня: праздник или рабочая суббота.
    kind = models.CharField(
        max_length=20,
        choices=KIND_CHOICES,
        default=KIND_OFF,
        verbose_name='Тип дня',
    )

    # Необязательная заметка: «перенос с 3 января», «День России» и т.п.
    note = models.CharField(
        max_length=255,
        blank=True,
        default='',
        verbose_name='Примечание',
    )

    # Кто и когда последний раз менял запись.
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='calendar_days_updated',
        verbose_name='Изменил',
    )
    updated_at = models.DateTimeField(
        auto_now=True,
        verbose_name='Изменено',
    )

    class Meta:
        verbose_name = 'День календаря'
        verbose_name_plural = 'Производственный календарь'
        ordering = ['date']

    def __str__(self):
        return f'{self.date:%d.%m.%Y} — {self.get_kind_display()}'


# ============================================================================
# УРОВНИ СРОКОВ
# ============================================================================

class LeadTimeTier(models.Model):
    """
    Уровень срока изготовления: «если сумма изделий до X — делать N дней».

    Последний уровень может иметь пустое max_amount — это «свыше»
    (без верхней границы). Сумма считается без доставки, после скидок.
    """

    # Верхняя граница суммы. NULL = «свыше» (последний уровень).
    max_amount = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        null=True,
        blank=True,
        verbose_name='Сумма изделий до',
        help_text='Пустое значение — «свыше» (последний уровень).',
    )

    # Сколько рабочих дней делать заказ этого уровня.
    days = models.PositiveSmallIntegerField(
        verbose_name='Рабочих дней',
    )

    # Порядок сортировки: от меньшей суммы к большей.
    sort = models.PositiveSmallIntegerField(
        default=0,
        verbose_name='Порядок',
    )

    updated_at = models.DateTimeField(
        auto_now=True,
        verbose_name='Изменено',
    )

    class Meta:
        verbose_name = 'Уровень срока'
        verbose_name_plural = 'Уровни сроков'
        ordering = ['sort', 'max_amount']

    def __str__(self):
        if self.max_amount is None:
            return f'свыше — {self.days} раб. дн.'
        return f'до {self.max_amount} ₽ — {self.days} раб. дн.'


# ============================================================================
# НАСТРОЙКИ РАСЧЁТА
# ============================================================================

class TermSettings(models.Model):
    """
    Единственная запись с настройками расчёта сроков.

    Хранится отдельно, чтобы менеджер мог менять правила без программиста.
    """

    # Час, после которого отсчёт начинается со следующего дня.
    cutoff_hour = models.PositiveSmallIntegerField(
        default=18,
        verbose_name='Час отсечки',
        help_text='Заказ, оформленный в этот час или позже, считается сданным на следующий день.',
    )

    # Час готовности заказа.
    ready_hour = models.PositiveSmallIntegerField(
        default=15,
        verbose_name='Час готовности',
    )

    # Окно доставки по умолчанию.
    delivery_from = models.PositiveSmallIntegerField(
        default=11,
        verbose_name='Доставка с',
    )
    delivery_to = models.PositiveSmallIntegerField(
        default=17,
        verbose_name='Доставка до',
    )

    updated_at = models.DateTimeField(
        auto_now=True,
        verbose_name='Изменено',
    )

    class Meta:
        verbose_name = 'Настройки сроков'
        verbose_name_plural = 'Настройки сроков'

    def __str__(self):
        return 'Настройки сроков'

    @classmethod
    def load(cls):
        """
        Возвращает настройки, создавая запись со значениями по умолчанию,
        если её ещё нет.
        """
        obj, _created = cls.objects.get_or_create(pk=1)
        return obj


# ============================================================================
# ЖУРНАЛ ИЗМЕНЕНИЙ СРОКОВ
# ============================================================================

class TermChangeLog(models.Model):
    """
    История изменений сроков: кто, когда, что и почему поменял.

    Нужна, чтобы разбирать споры «мне обещали другой срок».
    """

    OBJECT_WEB_ORDER = 'weborder'
    OBJECT_ORDER = 'order'

    OBJECT_CHOICES = [
        (OBJECT_WEB_ORDER, 'Заявка с сайта'),
        (OBJECT_ORDER, 'Заказ'),
    ]

    SOURCE_SITE = 'site'
    SOURCE_PAYMENT = 'payment'
    SOURCE_MANAGER = 'manager'
    SOURCE_MANUAL = 'manual'

    SOURCE_CHOICES = [
        (SOURCE_SITE, 'Расчёт при оформлении'),
        (SOURCE_PAYMENT, 'Пересчёт по оплате'),
        (SOURCE_MANAGER, 'Действие менеджера'),
        (SOURCE_MANUAL, 'Изменено вручную'),
    ]

    created_at = models.DateTimeField(
        auto_now_add=True,
        verbose_name='Когда',
    )

    object_type = models.CharField(
        max_length=20,
        choices=OBJECT_CHOICES,
        verbose_name='Тип объекта',
    )
    object_id = models.PositiveIntegerField(
        verbose_name='ID объекта',
    )

    field = models.CharField(
        max_length=64,
        verbose_name='Поле',
    )
    old_value = models.CharField(
        max_length=255,
        blank=True,
        default='',
        verbose_name='Было',
    )
    new_value = models.CharField(
        max_length=255,
        blank=True,
        default='',
        verbose_name='Стало',
    )

    changed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='term_changes',
        verbose_name='Кто изменил',
    )

    source = models.CharField(
        max_length=20,
        choices=SOURCE_CHOICES,
        default=SOURCE_MANAGER,
        verbose_name='Источник',
    )

    comment = models.CharField(
        max_length=255,
        blank=True,
        default='',
        verbose_name='Комментарий',
    )

    class Meta:
        verbose_name = 'Изменение срока'
        verbose_name_plural = 'Журнал изменений сроков'
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['object_type', 'object_id']),
        ]

    def __str__(self):
        return f'{self.created_at:%d.%m.%Y %H:%M} {self.field}: {self.old_value} → {self.new_value}'