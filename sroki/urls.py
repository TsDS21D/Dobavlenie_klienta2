"""
urls.py для приложения sroki

Маршруты страницы «Сроки»:
  • /sroki/           — календарь (вкладка по умолчанию);
  • /sroki/tiers/     — уровни сроков;
  • /sroki/settings/  — настройки расчёта.

Все страницы используют пространство имён 'sroki':
{% url 'sroki:index' %}, {% url 'sroki:tiers' %} и т.д.
"""

from django.urls import path

from . import views

app_name = 'sroki'

urlpatterns = [
    # Календарь: сетка по месяцам.
    path('', views.index, name='index'),

    # Уровни сроков: сумма изделий → рабочих дней.
    path('tiers/', views.tiers, name='tiers'),

    # Настройки расчёта: отсечка, час готовности, окно доставки.
    path('settings/', views.settings_view, name='settings'),

    # AJAX: переключить тип дня в календаре (рабочий → праздник → рабочая суббота).
    path('api/day/', views.api_set_day, name='api_set_day'),

    # AJAX: загрузить календарь месяца из интернета (isdayoff.ru).
    path('api/load-month/', views.api_load_month, name='api_load_month'),

    # AJAX: сохранить таблицу уровней сроков целиком.
    path('api/tiers/', views.api_save_tiers, name='api_save_tiers'),

    # AJAX: сохранить настройки расчёта сроков.
    path('api/settings/', views.api_save_settings, name='api_save_settings'),
]