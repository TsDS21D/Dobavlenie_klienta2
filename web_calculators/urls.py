# web_calculators/urls.py
"""
URL-маршруты приложения "Веб-калькуляторы".
Все маршруты встраиваются под префиксом /web-calc/ (см. clickcounter/urls.py).
"""
from django.urls import path
from . import views

app_name = 'web_calculators'

urlpatterns = [
    # Внутренняя страница ИС со списком калькуляторов (только для сотрудников).
    path('manager/calculators/', views.manager_catalog, name='manager_catalog'),

    # Скачивание PDF технических требований конкретного калькулятора.
    path('technical-requirements/<slug:slug>/',
         views.web_calculator_technical_requirements,
         name='technical_requirements'),

    # Публичная HTML-страница калькулятора.
    path('<slug:slug>/', views.web_calculator_view, name='calculator'),

    # API: опции и расчёт.
    path('api/<slug:slug>/options/', views.web_calculator_options_api, name='options_api'),
    path('api/<slug:slug>/price/', views.web_calculator_price_api, name='price_api'),

    # API: создание просчёта из веб-калькулятора (только для сотрудников).
    path('api/<slug:slug>/create-proschet/',
         views.web_calculator_create_proschet_api,
         name='create_proschet_api'),

    # API: добавление товара в корзину Moguta (публичный, через iframe на bukva-a.ru).
    path('api/<slug:slug>/add-to-cart/',
         views.web_calculator_add_to_cart_api,
         name='add_to_cart_api'),
]