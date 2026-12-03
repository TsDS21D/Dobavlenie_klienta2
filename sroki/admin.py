"""
admin.py для приложения sroki

Регистрация моделей сроков в стандартной админке Django.
Нужна как «запасной» интерфейс: основные страницы появятся отдельно,
но календарь и уровни можно будет посмотреть и поправить уже сейчас.
"""

from django.contrib import admin

from .models import CalendarDay, LeadTimeTier, TermChangeLog, TermSettings


@admin.register(CalendarDay)
class CalendarDayAdmin(admin.ModelAdmin):
    """Праздники и рабочие субботы."""

    list_display = ('date', 'kind', 'note', 'updated_at')
    list_filter = ('kind',)
    search_fields = ('note',)
    ordering = ('date',)
    date_hierarchy = 'date'


@admin.register(LeadTimeTier)
class LeadTimeTierAdmin(admin.ModelAdmin):
    """Уровни сроков: сумма изделий → рабочих дней."""

    list_display = ('max_amount', 'days', 'sort', 'updated_at')
    ordering = ('sort', 'max_amount')


@admin.register(TermSettings)
class TermSettingsAdmin(admin.ModelAdmin):
    """Настройки расчёта сроков."""

    list_display = ('cutoff_hour', 'ready_hour', 'delivery_from', 'delivery_to', 'updated_at')

    def has_add_permission(self, request):
        # Запись должна быть одна — вторую создавать не нужно.
        return not TermSettings.objects.exists()

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(TermChangeLog)
class TermChangeLogAdmin(admin.ModelAdmin):
    """Журнал изменений — только чтение."""

    list_display = ('created_at', 'object_type', 'object_id', 'field',
                    'old_value', 'new_value', 'changed_by', 'source')
    list_filter = ('object_type', 'source')
    search_fields = ('old_value', 'new_value', 'comment')
    ordering = ('-created_at',)
    readonly_fields = ('created_at', 'object_type', 'object_id', 'field',
                       'old_value', 'new_value', 'changed_by', 'source', 'comment')

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False