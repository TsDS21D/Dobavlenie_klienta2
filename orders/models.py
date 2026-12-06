# orders/models.py
"""
Модели приложения "orders" (Заказы и изделия).

ИДЕЯ ПРИЛОЖЕНИЯ:
    Просчёт (calculator.Proschet) — динамическая сущность: цена всё время
    пересчитывается. Пока клиент думает — просчёт может устареть, подорожать.

    Когда клиент решил делать заказ, из просчёта одним действием создаётся
    Изделие (Product). Изделие — это ЗАМОРОЖЕННЫЙ снимок всех параметров
    просчёта (компоненты, работы, ламинация, вычисления листов) вместе
    с зафиксированной на момент создания ценой.

    Изделие всегда принадлежит какому-то Заказу (Order). У заказа есть
    клиент (обязательный) и может быть несколько изделий.

    Из изделия обратно можно создать новый просчёт — тогда цена
    пересчитается на актуальные справочники.

СОСТАВ МОДЕЛЕЙ:
1. Order                    — заказ (клиент, номер, комментарий, даты).
2. Product                  — изделие (снимок просчёта + фиксированная цена).
3. ProductPrintComponent    — снимок печатного компонента.
4. ProductAdditionalWork    — снимок дополнительной работы.
5. ProductLaminate          — снимок ламинации.
6. ProductVichisliniya      — снимок одностраничного расчёта листов.
7. ProductMultipage         — снимок многостраничного расчёта листов.

Все снимки — отдельные таблицы (не JSON), по аналогии с приложением
"shablony_proschetov". Так их удобно редактировать в админке и надёжно хранить.

ВАЖНО ПРО ЦЕНЫ:
    В calculator.PrintComponent поля sheet_count / runs_count /
    total_circulation_price — это СВОЙСТВА (пересчитываются «на лету»).
    Здесь это СОХРАНЯЕМЫЕ поля. Они фиксируются при создании изделия
    и больше не меняются, даже если справочники подорожают.
"""

# ===== СТАНДАРТНЫЕ ИМПОРТЫ =====
from decimal import Decimal                              # Точные десятичные числа
from datetime import timedelta                           # Сдвиг даты на N дней

# ===== ИМПОРТЫ DJANGO =====
from django.conf import settings                         # Доступ к AUTH_USER_MODEL
from django.db import models                             # Базовый модуль моделей Django
from django.utils import timezone                        # Работа с часовыми поясами

# ===== ИМПОРТ CHOICES ИЗ СУЩЕСТВУЮЩИХ МОДЕЛЕЙ =====
# Переиспользуем choices из рабочих моделей, чтобы был единый источник правды.
# Ссылки на сами модели в FK даются строками ('app.Model'), поэтому
# циклических импортов не возникнет.
from calculator.models_list_proschet import PrintComponent          # PRINT_TYPE_CHOICES, PRINT_MODE_CHOICES
from calculator.models_lamination import Laminate                   # SIDE_CHOICES
from vichisliniya_listov.models import VichisliniyaListovModel      # VICHISLINIYA_LISTOV_COLOR_CHOICES, _ORIENTATION_CHOICES
from vichisliniya_listov.multipage_models import VichisliniyaMultipageModel  # ORIENTATION_CHOICES
from spravochnik_dopolnitelnyh_rabot.models import Work             # FORMULA_CHOICES

# ============================================================================
# ВСПОМОГАТЕЛЬНАЯ ФУНКЦИЯ: ДЕФОЛТНАЯ ДАТА ГОТОВНОСТИ
# ============================================================================

def default_ready_datetime():
    """
    Возвращает дату и время готовности заказа по умолчанию:
    15:00 следующего рабочего дня (пн–пт) в текущем часовом поясе проекта
    (по TIME_ZONE = 'Europe/Moscow' — как на странице /counter/).

    Логика повторяет JS-функцию getNextBusinessDay() из counter/index.js:
      - берём «завтра» в московском времени;
      - если это суббота или воскресенье — сдвигаем вперёд до понедельника;
      - выставляем время 15:00:00.

    Функция объявлена на уровне модуля, чтобы Django мог использовать её
    как `default` для поля модели. Такая функция должна быть вызываемой
    без аргументов — это требование Django.
    """
    # Текущий момент в московском времени (aware datetime).
    now_local = timezone.localtime(timezone.now())

    # «Завтра» в том же часовом поясе.
    next_day = now_local + timedelta(days=1)

    # weekday(): 0 — пн, …, 5 — сб, 6 — вс.
    # Пропускаем выходные — сдвигаем на следующий день.
    while next_day.weekday() >= 5:
        next_day = next_day + timedelta(days=1)

    # Ставим 15:00:00 (микросекунды тоже обнуляем — чтобы значение было «ровным»).
    return next_day.replace(hour=15, minute=0, second=0, microsecond=0)

# ============================================================================
# НУМЕРАЦИЯ ЗАКАЗОВ: ЕДИНЫЙ ИСТОЧНИК
# ============================================================================
# Номера выдаёт последовательность PostgreSQL orders_number_seq (создаётся
# миграцией, начинается с 10001). Начинается не с единицы намеренно: старые
# заказы уже имеют номера ORD-N и M-0NNNN, и новые не должны с ними
# пересекаться ни по значению, ни визуально.
#
# ПОЧЕМУ НЕ «МАКСИМУМ + 1», КАК БЫЛО РАНЬШЕ:
#   старый способ перебирал все номера ORD-N, находил максимум и прибавлял
#   единицу. При двух одновременных созданиях (менеджер в ИС и сайт) оба
#   запроса видят один и тот же максимум и берут один номер. unique=True
#   спасает от дубля в базе, но один из заказов падает с IntegrityError.
#   nextval() — атомарная операция СУБД: одному и тому же числу она не может
#   достаться двум запросам.
#
# ДЫРЫ ДОПУСТИМЫ: номер, выданный сайту, «сгорает», если клиент не завершил
# оформление. Для заказов это нормально; номера счетов ведутся отдельно.

def allocate_order_number():
    """
    Выдаёт следующий номер заказа из последовательности.

    Возвращает строку без префикса: '10001', '10002', ...

    Для не-PostgreSQL (локальные тесты на SQLite) работает запасной способ,
    чтобы тесты не требовали существования последовательности.
    """
    from django.db import connection

    if connection.vendor == 'postgresql':
        try:
            with connection.cursor() as cursor:
                cursor.execute("SELECT nextval('orders_number_seq')")
                return str(cursor.fetchone()[0])
        except Exception:
            # Последовательности нет (например, база восстановлена из дампа
            # без объектов) — не роняем создание заказа, идём запасным путём.
            pass

    return _allocate_legacy_order_number()


def _allocate_legacy_order_number():
    """
    Запасной способ: ORD-N по максимуму существующих номеров.

    Используется только если последовательность недоступна. От гонок
    не защищает, поэтому основной путь — allocate_order_number().
    """
    try:
        existing = Order.objects.filter(
            number__startswith='ORD-'
        ).exclude(
            number__exact=''
        ).exclude(
            number__isnull=True
        ).values_list('number', flat=True)

        max_num = 0
        for num_str in existing:
            try:
                num_part = num_str.split('-')[1]
                current_num = int(num_part)
                if current_num > max_num:
                    max_num = current_num
            except (ValueError, IndexError, AttributeError):
                continue

        return f"ORD-{max_num + 1}"
    except Exception:
        return f"ORD-{Order.objects.count() + 1}"


# ============================================================================
# МОДЕЛЬ 1: ЗАКАЗ (ORDER)
# ============================================================================

class Order(models.Model):
    """
    Заказ — объединяющая сущность. Содержит одно или несколько изделий
    одного клиента. Клиент обязателен.
    """
    # ===== ИСТОЧНИК ЗАКАЗА =====
    # Нужен, чтобы в списке заказов отличать заказы с сайта от созданных
    # вручную и фильтровать по этому признаку.
    SOURCE_SITE = 'site'        # создан из заявки сайта
    SOURCE_MANUAL = 'manual'    # создан менеджером в ИС
    SOURCE_IMPORT = 'import'    # загружен импортом (резерв)

    SOURCE_CHOICES = [
        (SOURCE_SITE, 'Сайт'),
        (SOURCE_MANUAL, 'Вручную'),
        (SOURCE_IMPORT, 'Импорт'),
    ]

    # Номер заказа (автоматически генерируется в формате ORD-1, ORD-2...).
    number = models.CharField(
        verbose_name='Номер заказа',                     # Человекочитаемое имя поля
        max_length=20,                                   # Хватит с запасом (ORD-999999)
        unique=True,                                     # Номер должен быть уникальным
        blank=True,                                      # В форме можно оставить пустым — заполнится в save()
        help_text='Автоматически генерируется в формате ORD-1, ORD-2 и т.д.'
    )


    # Источник заказа: с сайта или создан вручную. Индексируется —
    # по нему фильтруется список заказов.
    source = models.CharField(
        verbose_name='Источник заказа',
        max_length=10,
        choices=SOURCE_CHOICES,
        default=SOURCE_MANUAL,
        db_index=True,
        help_text='site — оформлен на сайте, manual — создан в ИС вручную',
    )

    # Связь с заявкой сайта. Заполняется при конвертации заявки.
    # OneToOne: один заказ создаётся из одной заявки.
    # SET_NULL: удалили заявку — заказ остаётся, просто теряет ссылку.
    web_order = models.OneToOneField(
        'web_orders.WebOrder',
        verbose_name='Заявка с сайта',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='order',
        help_text='Заполняется, если заказ создан из заявки сайта',
    )

    # Клиент — НЕобязательный FK на модель baza_klientov.Client.
    # on_delete=PROTECT: нельзя удалить клиента, пока на него ссылается заказ.
    # null=True и blank=True — заказ можно создать без указания клиента.
    client = models.ForeignKey(
        'baza_klientov.Client',                          # Ссылка строкой — избегаем циклического импорта
        verbose_name='Клиент',
        on_delete=models.PROTECT,
        related_name='orders',                           # client.orders.all() — все заказы клиента
        null=True,                                       # В БД поле может быть NULL
        blank=True,                                      # В формах можно оставить пустым
        help_text='Клиент, для которого создан заказ (необязательно)'
    )
    # Юридическое лицо (для счетов и договоров)
    legal_entity = models.ForeignKey(
        'baza_klientov.LegalEntity',
        verbose_name='Юрлицо',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='orders',
        help_text='Юридическое лицо, на которое выставляется счет'
    )

    # Контактное лицо (сотрудник)
    contact_person = models.ForeignKey(
        'baza_klientov.ContactPerson',
        verbose_name='Сотрудник',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='orders',
        help_text='Контактное лицо со стороны клиента'
    )

    # ===== СТАТУСЫ ЗАКАЗА =====
    # Те же четыре статуса, что на странице /counter/ —
    # единый набор для всей системы.
    STATUS_ACCEPTED     = 'accepted'       # Принят — статус по умолчанию
    STATUS_IN_PROGRESS  = 'in_progress'    # В работе
    STATUS_READY        = 'ready'          # Готов
    STATUS_COMPLETED    = 'completed'      # Выдан

    STATUS_CHOICES = [
        (STATUS_ACCEPTED,    'Принят'),
        (STATUS_IN_PROGRESS, 'В работе'),
        (STATUS_READY,       'Готов'),
        (STATUS_COMPLETED,   'Выдан'),
    ]

    # Статус заказа. По умолчанию — «Принят».
    status = models.CharField(
        verbose_name='Статус заказа',
        max_length=20,
        choices=STATUS_CHOICES,
        default=STATUS_ACCEPTED,
        help_text='Текущее состояние заказа'
    )

    # ===== БЛОК ОПЛАТЫ =====
    
    # Флаг: оплачен заказ или нет
    is_paid = models.BooleanField(
        verbose_name='Оплачен',
        default=False,
        help_text='Отметьте, если заказ оплачен'
    )

    # Тип плательщика: Юр.лицо или Физ.лицо
    PAYER_TYPE_CHOICES = [
        ('', '— Не выбран —'),
        ('legal', 'Юр.лицо'),
        ('individual', 'Физ.лицо'),
    ]
    payer_type = models.CharField(
        verbose_name='Тип плательщика',
        max_length=20,
        choices=PAYER_TYPE_CHOICES,
        blank=True,
        default='',
        help_text='Юридическое или физическое лицо'
    )

    # Номер счёта (заполняется, если выбран Юр.лицо)
    invoice_number = models.CharField(
        verbose_name='Счёт №',
        max_length=50,
        blank=True,
        default='',
        help_text='Номер счёта для юридического лица'
    )

    # Способ оплаты (заполняется, если выбрано Физ.лицо)
    PAYMENT_METHOD_CHOICES = [
        ('', '— Не выбран —'),
        ('card', 'Карта'),
        ('yookassa', 'ЮKassa'),
        ('cash', 'Наличные'),
    ]
    payment_method = models.CharField(
        verbose_name='Способ оплаты',
        max_length=20,
        choices=PAYMENT_METHOD_CHOICES,
        blank=True,
        default='',
        help_text='Способ оплаты для физического лица'
    )
    # Статус документов
    DOCUMENTS_STATUS_CHOICES = [
        ('none', 'Не выданы'),
        ('issued', 'Выданы'),
        ('edo', 'В ЭДО'),
    ]
    documents_status = models.CharField(
        verbose_name='Статус документов',
        max_length=20,
        choices=DOCUMENTS_STATUS_CHOICES,
        default='none',
        help_text='Статус закрывающих документов'
    )

    # ===== БЛОК ДОСТАВКИ =====
    
    # Флаг: есть доставка или нет
    is_delivery = models.BooleanField(
        verbose_name='С доставкой',
        default=False,
        help_text='Отметьте, если заказу требуется доставка'
    )

    # Дата доставки (может быть пустой)
    delivery_date = models.DateField(
        verbose_name='Дата доставки',
        null=True,
        blank=True,
        help_text='Планируемая дата доставки'
    )

    # Адрес доставки
    delivery_address = models.CharField(
        verbose_name='Адрес доставки',
        max_length=255,
        blank=True,
        default='',
        help_text='Куда доставлять заказ'
    )
    # Телефон получателя для доставки
    delivery_phone = models.CharField(
        verbose_name='Телефон для доставки',
        max_length=50,
        blank=True,
        default='',
        help_text='Контактный телефон получателя'
    )

    # Статус доставки
    DELIVERY_STATUS_CHOICES = [
        ('pending', 'Доставляется'),
        ('delivered', 'Доставлен'),
    ]
    delivery_status = models.CharField(
        verbose_name='Статус доставки',
        max_length=20,
        choices=DELIVERY_STATUS_CHOICES,
        default='pending',
        help_text='Текущий статус доставки'
    )

    # Статус заказа курьера (True - заказан, False - нет)
    is_courier_ordered = models.BooleanField(
        verbose_name='Курьер заказан',
        default=False,
        help_text='Отмечается, если курьер на эту доставку уже заказан'
    )

    # Флаг: заказ строго ко времени (критически важный по дедлайну).
    # Включается/выключается вручную менеджером в интерфейсе (двойной клик по бейджу часов).
    # Визуально выделяется зеленой рамкой на карточке заказа (только для статуса "В работе").
    is_strict_time = models.BooleanField(
        verbose_name='Строго ко времени',
        default=False,
        help_text='Помечает заказ как критически важный по времени'
    )
    # Дата и время фактической выдачи заказа (когда перевели в статус 'completed')
    completed_at = models.DateTimeField(
        verbose_name='Дата выдачи',
        null=True,
        blank=True,
        help_text='Автоматически заполняется при переводе заказа в статус "Выдан"'
    )

    # Дата и время готовности.
    # Дефолт — 15:00 следующего рабочего дня (см. default_ready_datetime).
    # Поле обязательное: заказ всегда имеет срок, даже если создан из просчёта.
    ready_datetime = models.DateTimeField(
        verbose_name='Дата и время готовности',
        default=default_ready_datetime,
        help_text='По умолчанию — 15:00 следующего рабочего дня'
    )

    # ===== СРОКИ: ПРАВИЛА И ПОДТВЕРЖДЕНИЕ =====
    # Поля заполняет приложение sroki при приёме заявки с сайта.
    # Для заказов, созданных вручную, работают прежние правила
    # (следующий рабочий день, 15:00), новые поля остаются пустыми.
    ready_days = models.PositiveSmallIntegerField(
        verbose_name='Рабочих дней',
        null=True,
        blank=True,
    )
    ready_confirmed = models.BooleanField(
        verbose_name='Срок подтверждён менеджером',
        default=True,
    )
    ready_confirmed_at = models.DateTimeField(
        verbose_name='Когда подтверждён',
        null=True,
        blank=True,
    )
    ready_confirmed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        verbose_name='Кто подтвердил',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='orders_confirmed_terms',
    )

    delivery_window_from = models.PositiveSmallIntegerField(
        verbose_name='Доставка с (час)',
        null=True,
        blank=True,
    )
    delivery_window_to = models.PositiveSmallIntegerField(
        verbose_name='Доставка до (час)',
        null=True,
        blank=True,
    )

    terms_source = models.CharField(
        verbose_name='Источник срока',
        max_length=20,
        blank=True,
        default='',
        choices=[
            ('site', 'Расчёт при оформлении'),
            ('payment', 'Пересчёт по оплате'),
            ('manager', 'Действие менеджера'),
            ('manual', 'Изменено вручную'),
        ],
    )
    terms_updated_at = models.DateTimeField(
        verbose_name='Когда срок обновлён',
        null=True,
        blank=True,
    )


    # Свободный комментарий к заказу (необязательный).
    comment = models.TextField(
        verbose_name='Комментарий',
        blank=True,                                      # Разрешаем пустое значение в форме
        default='',                                      # По умолчанию пустая строка
        help_text='Необязательное текстовое пояснение к заказу'
    )

    # Пользователь, создавший заказ (для истории).
    # SET_NULL — при удалении пользователя заказ остаётся, поле обнуляется.
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,                        # Ссылка на модель пользователя проекта
        verbose_name='Создал',
        on_delete=models.SET_NULL,
        null=True,                                       # Может быть пустым
        blank=True,
        related_name='created_orders',                   # user.created_orders.all()
        help_text='Пользователь, создавший заказ'
    )

    # Метка создания — проставляется один раз при первом сохранении.
    created_at = models.DateTimeField(
        verbose_name='Дата создания',
        auto_now_add=True
    )

    # Метка обновления — обновляется при каждом сохранении.
    updated_at = models.DateTimeField(
        verbose_name='Дата обновления',
        auto_now=True
    )

    # Мягкое удаление (как в других приложениях проекта).
    # Заказы не удаляются физически — скрываются фильтром is_deleted=False.
    is_deleted = models.BooleanField(
        verbose_name='Удалён',
        default=False,
        help_text='Помечает заказ как удалённый'
    )

    class Meta:
        # Имя модели в админке (единственное и множественное число).
        verbose_name = 'Заказ'
        verbose_name_plural = 'Заказы'
        # Сортировка по умолчанию — новые сверху.
        ordering = ['-created_at']

    def __str__(self):
        """
        Строковое представление заказа: «ORD-5: ООО Ромашка».
        Используется в админке, выпадающих списках и логах.
        """
        # Если клиент задан — приписываем его имя.
        if self.client:
            return f"{self.number}: {self.client.name}"
        # Иначе — только номер (на случай, если клиент недоступен).
        return f"{self.number}"


    def get_working_hours_remaining(self):
        """
        Рассчитывает количество рабочих часов до готовности заказа.
        Рабочий график: Пн-Пт с 10:00 до 18:00.
        Выходные и нерабочие часы не учитываются.
        """
        # timezone.now() возвращает время в UTC. 
        # Переводим его в московское (Europe/Moscow), чтобы часы совпадали с реальными.
        now = timezone.localtime(timezone.now())
        
        # Время готовности тоже переводим в московское для корректного сравнения
        ready_dt = timezone.localtime(self.ready_datetime)
        
        # Если время готовности уже прошло — возвращаем 0
        if now >= ready_dt:
            return 0
        
        total_hours = 0
        current = now
        
        # Идём по часам от текущего момента до времени готовности
        while current < ready_dt:
            day_of_week = current.weekday()  # 0 - Пн, 6 - Вс
            hour = current.hour
            
            # Если это будний день (Пн-Пт) и время с 10 до 18 — плюсуем час
            if day_of_week < 5 and 10 <= hour < 18:
                total_hours += 1
            
            current += timedelta(hours=1)
            
        return total_hours

    def save(self, *args, **kwargs):
        """
        Переопределённый метод сохранения.
        Генерирует номер ORD-N, если поле number пустое.
        Фиксирует время выдачи при смене статуса.
        """
        # Если номер не задан (пустая строка или None) — выдать новый.
        # Источник номера — последовательность, а не «максимум + 1»:
        # см. пояснение в allocate_order_number().
        if not self.number or self.number.strip() == '':
            self.number = allocate_order_number()

        # --- ЛОГИКА ДАТЫ ВЫДАЧИ ---
        if self.status == self.STATUS_COMPLETED:
            # Если заказ выдан и дата выдачи пуста — ставим текущее время
            if not self.completed_at:
                self.completed_at = timezone.now()
        else:
            # Если заказ вернули в работу — очищаем дату выдачи
            self.completed_at = None

        # Вызываем оригинальный save() — сохраняем в БД.
        super().save(*args, **kwargs)

    @property
    def total_price(self):
        """
        Общая стоимость заказа (вычисляемое поле, не хранится в БД).
        Сумма total_price всех НЕ удалённых изделий и товаров заказа.
        """
        total = Decimal('0.00')
        # Изделия из просчётов.
        for product in self.products.filter(is_deleted=False):
            total += product.total_price
        # Товары (штампы, оснастка, услуги и т.п.).
        for tovar in self.tovary.filter(is_deleted=False):
            total += tovar.total_price
        return total

    @property
    def formatted_total_price(self):
        """Общая стоимость с символом ₽ и двумя знаками после запятой."""
        return f"{self.total_price:.2f} ₽"

    @property
    def products_and_tovary_count(self):
        """
        Суммарное количество активных изделий и товаров в заказе.
        Используется в шаблоне _order_rows.html для вывода «Изделий: N».
        При prefetch_related('products') / prefetch_related('tovary')
        считается из кеша без дополнительных запросов к БД.
        """
        return (
            len(self.products.all())
            + len(self.tovary.all())
        )


# ============================================================================
# МОДЕЛЬ 2: ИЗДЕЛИЕ (PRODUCT)
# ============================================================================

class Product(models.Model):
    """
    Изделие — замороженный снимок просчёта.
    Все характеристики (компоненты, работы, ламинация, вычисления листов)
    скопированы в отдельные таблицы-снимки; итоговая цена зафиксирована
    в поле total_price и больше не пересчитывается автоматически.
    """

    # Ссылка на заказ. Обязательная. При удалении заказа изделия удаляются каскадом.
    order = models.ForeignKey(
        Order,
        verbose_name='Заказ',
        on_delete=models.CASCADE,
        related_name='products',                        # order.products.all()
        help_text='Заказ, к которому относится изделие'
    )

    # Исходный просчёт — из которого изделие было создано.
    # SET_NULL: при удалении просчёта изделие остаётся, ссылка обнуляется.
    source_proschet = models.ForeignKey(
        'calculator.Proschet',
        verbose_name='Исходный просчёт',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='created_products',                 # proschet.created_products.all()
        help_text='Просчёт, из которого было создано изделие'
    )

    # Исходный шаблон — если просчёт, из которого создано изделие,
    # в свою очередь создавался из шаблона. Храним для трассировки цепочки.
    source_template = models.ForeignKey(
        'shablony_proschetov.ProschetTemplate',
        verbose_name='Исходный шаблон',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='created_products',                 # template.created_products.all()
        help_text='Шаблон, из которого (через просчёт) создано изделие'
    )

    # Название изделия — копируется из proschet.title на момент создания.
    title = models.CharField(
        verbose_name='Название изделия',
        max_length=200,
        help_text='Название, скопированное из просчёта'
    )

    # Тираж — фиксируется на момент создания изделия.
    circulation = models.PositiveIntegerField(
        verbose_name='Тираж',
        default=1,
        help_text='Количество экземпляров, зафиксированное в момент создания'
    )

    # ===== ПОРЯДКОВЫЙ НОМЕР ИЗДЕЛИЯ ВНУТРИ ЗАКАЗА =====
    # Нужен для стабильной сортировки списка изделий. Без него
    # сортировка идёт по created_at — а при редактировании изделия
    # создаётся новый Product (с новым created_at), и изделие
    # «уезжает» в конец списка. С полем position мы можем сохранить
    # исходное место: при замене новому Product присваивается
    # position = position старого Product.
    #
    # По умолчанию 0 — для совместимости со старыми записями.
    # Значения для существующих изделий проставит data-миграция
    # (отдельный шаг после makemigrations).
    position = models.PositiveIntegerField(
        verbose_name='Порядок',
        default=0,
        help_text='Порядковый номер изделия внутри заказа (для стабильной сортировки)'
    )

    # ИТОГОВАЯ ЗАМОРОЖЕННАЯ ЦЕНА изделия.
    # Копируется из proschet.total_price на момент создания и НЕ меняется
    # автоматически при изменении справочников.
    total_price = models.DecimalField(
        verbose_name='Итоговая стоимость',
        max_digits=12,                                   # До 10 знаков до запятой — с большим запасом
        decimal_places=2,                                # Копейки
        default=Decimal('0.00'),
        help_text='Замороженная стоимость изделия на момент создания'
    )

    # ===== ЗАМОРОЖЕННАЯ СКИДКА =====
    # Скидка, с которой было создано изделие.
    # Нужна для того, чтобы при редактировании изделия (разморозке в просчёт)
    # цена пересчитывалась по той же скидке, а не по скидке клиента.
    frozen_discount = models.DecimalField(
        verbose_name='Скидка при создании, %',
        max_digits=5,
        decimal_places=2,
        null=True,
        blank=True,
        help_text='Скидка, примененная к изделию при создании'
    )


    # ===== ЗАМОРОЖЕННЫЕ МАССА И ОБЪЁМ =====
    # Считаются один раз при создании изделия через общую функцию
    # calculator.utils_mass_volume.calculate_mass_and_volume — чтобы
    # формулы жили в одном месте, а результат не менялся с течением времени.

    # Общая масса изделия (г) на момент создания — с учётом +2% на краску/упаковку.
    frozen_total_mass_g = models.DecimalField(
        verbose_name='Общая масса, г',
        max_digits=14,
        decimal_places=2,
        default=Decimal('0.00'),
        help_text='Замороженная масса изделия (г) на момент создания'
    )

    # Общий объём изделия (см³) на момент создания.
    frozen_total_volume_cm3 = models.DecimalField(
        verbose_name='Общий объём, см³',
        max_digits=14,
        decimal_places=2,
        default=Decimal('0.00'),
        help_text='Замороженный объём изделия (см³) на момент создания'
    )

    # Список стопок по компонентам — снимок на момент создания.
    # Хранится как JSON: [{label, width_mm, height_mm, stack_height_mm, valid}, ...].
    frozen_stacks = models.JSONField(
        verbose_name='Размеры стопок',
        default=list,
        blank=True,
        help_text='Замороженный список стопок по компонентам на момент создания'
    )
    properties = models.TextField(
        verbose_name='Параметры',
        blank=True,
        default='',
        help_text='Характеристики изделия из заявки сайта',
    )

    # Метка создания изделия.
    created_at = models.DateTimeField(
        verbose_name='Дата создания',
        auto_now_add=True
    )

    # Метка обновления.
    updated_at = models.DateTimeField(
        verbose_name='Дата обновления',
        auto_now=True
    )

    # Мягкое удаление.
    is_deleted = models.BooleanField(
        verbose_name='Удалён',
        default=False
    )

    class Meta:
        verbose_name = 'Изделие'
        verbose_name_plural = 'Изделия'
        # Сортировка — по полю position (порядок внутри заказа),
        # затем по id (страховка, если у двух изделий одинаковый position —
        # например, у всех старых записей до data-миграции он будет 0).
        # Это даёт стабильный порядок: при редактировании изделия
        # оно останется на своём месте, а новое добавится в конец
        # (ему присвоится max(position)+1 — см. services.py).
        ordering = ['position', 'id']

    def __str__(self):
        """Строковое представление: «Изделие #12: Визитки 1000 шт»."""
        return f"Изделие #{self.id}: {self.title} ({self.circulation} шт.)"

    @property
    def formatted_total_price(self):
        """Форматированная цена с ₽."""
        return f"{self.total_price:.2f} ₽"

    @property
    def unit_price(self):
        """
        Цена за 1 штуку.
        Вычисляется как итоговая стоимость изделия, делённая на тираж.
        Округляется до 2 знаков после запятой.
        """
        if self.circulation and self.circulation > 0:
            return (self.total_price / self.circulation).quantize(Decimal('0.01'))
        return Decimal('0.00')


# ============================================================================
# МОДЕЛЬ 3: СНИМОК ПЕЧАТНОГО КОМПОНЕНТА
# ============================================================================

class ProductPrintComponent(models.Model):
    """
    Снимок одного печатного компонента внутри изделия.
    Структурно повторяет calculator.PrintComponent, но:
    - ссылается на Product, а не на Proschet;
    - числовые результаты (sheet_count, runs_count, total_circulation_price,
      material_price) сохранены как поля-снимки.
    """

    # Ссылка на изделие. Каскадное удаление вместе с изделием.
    product = models.ForeignKey(
        Product,
        verbose_name='Изделие',
        on_delete=models.CASCADE,
        related_name='components',                       # product.components.all()
        help_text='Изделие, к которому относится компонент'
    )

    # Порядковый номер компонента внутри изделия (для стабильной сортировки).
    position = models.PositiveIntegerField(
        verbose_name='Порядок',
        default=0,
        help_text='Чем меньше число, тем выше компонент в списке'
    )

    # Копия номера компонента из просчёта (например, KP-42).
    number = models.CharField(
        verbose_name='Номер компонента',
        max_length=20,
        blank=True,
        default='',
        help_text='Номер из исходного просчёта (KP-N)'
    )

    # Принтер. SET_NULL — при удалении принтера компонент остаётся.
    printer = models.ForeignKey(
        'devices.Printer',
        verbose_name='Принтер',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='product_components',               # printer.product_components.all()
        help_text='Принтер, выбранный для этого компонента'
    )

    # Бумага (sklad.Material, type='paper').
    paper = models.ForeignKey(
        'sklad.Material',
        verbose_name='Бумага',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='product_components',
        limit_choices_to={'type': 'paper'},              # В выпадающем списке — только бумага
        help_text='Бумага, выбранная для этого компонента'
    )

    # Тип печати (цветная / ч/б) — choices берём из PrintComponent.
    print_type = models.CharField(
        verbose_name='Тип печати',
        max_length=10,
        choices=PrintComponent.PRINT_TYPE_CHOICES,
        default='color'
    )

    # Режим печати (односторонняя / двусторонняя) — choices из PrintComponent.
    printing_mode = models.CharField(
        verbose_name='Режим печати',
        max_length=10,
        choices=PrintComponent.PRINT_MODE_CHOICES,
        default='single'
    )

    # Цветность (4+0, 4+4 и т.п.) — свободная строка.
    color_mode = models.CharField(
        verbose_name='Цветность',
        max_length=10,
        default='4+0'
    )

    # Цена за лист, зафиксированная на момент создания изделия.
    price_per_sheet = models.DecimalField(
        verbose_name='Цена за лист, ₽',
        max_digits=10,
        decimal_places=2,
        null=True,
        blank=True,
        help_text='Замороженная цена печати одного листа'
    )

    # Флаг «цена рассчитана автоматически» (переносим как есть).
    is_price_calculated = models.BooleanField(
        verbose_name='Цена рассчитана автоматически',
        default=False
    )

    # Общая стоимость компонента за весь тираж (замороженная).
    total_circulation_price = models.DecimalField(
        verbose_name='Общая стоимость компонента, ₽',
        max_digits=12,
        decimal_places=2,
        default=Decimal('0.00')
    )

    # ===== СНИМКИ ВЫЧИСЛЯЕМЫХ ЗНАЧЕНИЙ =====
    # В calculator.PrintComponent это свойства (пересчитываются каждый раз).
    # Здесь сохраняем их как поля, чтобы цена была по-настоящему заморожена.

    # Количество листов (из одностраничного или многостраничного расчёта).
    sheet_count = models.DecimalField(
        verbose_name='Количество листов (снимок)',
        max_digits=12,
        decimal_places=2,
        default=Decimal('0.00'),
        help_text='Количество листов на момент создания изделия'
    )

    # Количество прогонов принтера (учитывает двусторонность).
    runs_count = models.PositiveIntegerField(
        verbose_name='Количество прогонов (снимок)',
        default=0,
        help_text='Количество прогонов принтера на момент создания изделия'
    )

    # Цена материала (бумаги) за лист — снимок.
    material_price = models.DecimalField(
        verbose_name='Цена бумаги за лист, ₽',
        max_digits=10,
        decimal_places=2,
        default=Decimal('0.00'),
        help_text='Цена бумаги за лист на момент создания изделия'
    )

    # Плотность бумаги (г/м²) — снимок, для расчёта массы.
    paper_density = models.DecimalField(
        verbose_name='Плотность бумаги, г/м²',
        max_digits=10,
        decimal_places=2,
        default=Decimal('0.00'),
        help_text='Плотность бумаги (г/м²) на момент создания изделия'
    )

    # Толщина бумаги (мм) — снимок, для расчёта объёма и размера стопки.
    paper_thickness = models.DecimalField(
        verbose_name='Толщина бумаги, мм',
        max_digits=10,
        decimal_places=4,
        default=Decimal('0.0000'),
        help_text='Толщина бумаги (мм) на момент создания изделия'
    )


    # Метка создания снимка.
    created_at = models.DateTimeField(
        verbose_name='Дата создания',
        auto_now_add=True
    )

    class Meta:
        verbose_name = 'Компонент печати (изделие)'
        verbose_name_plural = 'Компоненты печати (изделие)'
        ordering = ['position', 'id']

    def __str__(self):
        """Строковое представление: «KP-42: Xerox / Меловка 350 г»."""
        printer = self.printer.name if self.printer else '—'
        paper = self.paper.name if self.paper else '—'
        return f"{self.number or '#' + str(self.position)}: {printer} / {paper}"

    @property
    def formatted_total_circulation_price(self):
        """Форматированная цена с ₽."""
        return f"{self.total_circulation_price:.2f} ₽"


# ============================================================================
# МОДЕЛЬ 4: СНИМОК ДОПОЛНИТЕЛЬНОЙ РАБОТЫ
# ============================================================================

class ProductAdditionalWork(models.Model):
    """
    Снимок одной дополнительной работы внутри компонента изделия.
    Структурно повторяет calculator.AdditionalWork, но с замороженной
    итоговой ценой (total_price).
    """

    # Ссылка на компонент изделия.
    product_component = models.ForeignKey(
        ProductPrintComponent,
        verbose_name='Компонент изделия',
        on_delete=models.CASCADE,
        related_name='works',                            # component.works.all()
        help_text='Компонент, к которому относится эта работа'
    )

    # Ссылка на работу из справочника (может отсутствовать).
    work = models.ForeignKey(
        'spravochnik_dopolnitelnyh_rabot.Work',
        verbose_name='Работа из справочника',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='product_works',
        help_text='Справочная работа, по которой создавался снимок'
    )

    # Копия номера работы из просчёта (например, DR-7).
    number = models.CharField(
        verbose_name='Номер работы',
        max_length=20,
        blank=True,
        default='',
        help_text='Номер из исходного просчёта (DR-N)'
    )

    # Название работы.
    title = models.CharField(
        verbose_name='Название работы',
        max_length=200
    )

    # Себестоимость единицы (без наценки) — снимок.
    cost = models.DecimalField(
        verbose_name='Себестоимость, ₽',
        max_digits=10,
        decimal_places=2,
        default=Decimal('0.00')
    )

    # Наценка в процентах — снимок.
    markup_percent = models.DecimalField(
        verbose_name='Наценка, %',
        max_digits=5,
        decimal_places=2,
        default=Decimal('0.00')
    )

    # Базовая цена — снимок.
    price = models.DecimalField(
        verbose_name='Цена, ₽',
        max_digits=10,
        decimal_places=2,
        default=Decimal('0.00')
    )

    # Количество единиц работы.
    quantity = models.PositiveIntegerField(
        verbose_name='Количество',
        default=1
    )

    # Тип формулы (1–6) — choices из справочника.
    formula_type = models.PositiveSmallIntegerField(
        verbose_name='Формула расчёта',
        choices=Work.FORMULA_CHOICES,
        default=1
    )

    # Количество линий реза (для формул 3 и 4).
    lines_count = models.PositiveIntegerField(
        verbose_name='Линий реза',
        default=1
    )

    # Количество изделий на листе (для формул 5 и 6).
    items_per_sheet = models.PositiveIntegerField(
        verbose_name='Изделий на листе',
        default=1
    )

    # ЗАМОРОЖЕННАЯ итоговая стоимость работы.
    total_price = models.DecimalField(
        verbose_name='Общая стоимость, ₽',
        max_digits=12,
        decimal_places=2,
        default=Decimal('0.00'),
        help_text='Зафиксированная стоимость работы на момент создания изделия'
    )

    # Метка создания.
    created_at = models.DateTimeField(
        verbose_name='Дата создания',
        auto_now_add=True
    )

    # Мягкое удаление (для консистентности с оригиналом).
    is_deleted = models.BooleanField(
        verbose_name='Удалён',
        default=False
    )

    class Meta:
        verbose_name = 'Дополнительная работа (изделие)'
        verbose_name_plural = 'Дополнительные работы (изделие)'
        ordering = ['id']

    def __str__(self):
        """Строковое представление: «DR-7: Биговка»."""
        return f"{self.number or '—'}: {self.title}"


# ============================================================================
# МОДЕЛЬ 5: СНИМОК ЛАМИНАЦИИ
# ============================================================================

class ProductLaminate(models.Model):
    """
    Снимок ламинации для компонента изделия.
    Один-к-одному с ProductPrintComponent, как и в calculator.Laminate.
    Все рассчитанные стоимости сохранены как поля.
    """

    # Ссылка на компонент (1:1).
    product_component = models.OneToOneField(
        ProductPrintComponent,
        verbose_name='Компонент изделия',
        on_delete=models.CASCADE,
        related_name='lamination',                       # component.lamination
        help_text='Компонент, к которому привязана ламинация'
    )

    # Включена ли ламинация.
    is_enabled = models.BooleanField(
        verbose_name='Ламинация включена',
        default=False
    )

    # Сторона ламинации — choices из calculator.Laminate.
    side = models.CharField(
        verbose_name='Сторона ламинации',
        max_length=10,
        choices=Laminate.SIDE_CHOICES,
        default='single'
    )

    # Ламинатор (devices.Laminator).
    laminator = models.ForeignKey(
        'devices.Laminator',
        verbose_name='Ламинатор',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='product_laminations',
        help_text='Ламинатор, выбранный для этого компонента'
    )

    # Плёнка (sklad.Material, type='film').
    film = models.ForeignKey(
        'sklad.Material',
        verbose_name='Плёнка',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='product_laminations',
        limit_choices_to={'type': 'film'},
        help_text='Плёнка, выбранная для ламинации'
    )

    # ===== СНИМКИ РАСЧЁТНЫХ ЗНАЧЕНИЙ =====

    # Себестоимость работы ламинатора за лист (снимок).
    laminator_cost = models.DecimalField(
        verbose_name='Себестоимость ламинатора, ₽/лист',
        max_digits=10,
        decimal_places=2,
        default=Decimal('0.00')
    )

    # Наценка ламинатора (%) — снимок.
    laminator_markup = models.DecimalField(
        verbose_name='Наценка ламинатора, %',
        max_digits=5,
        decimal_places=2,
        default=Decimal('0.00')
    )

    # Итоговая цена ламинатора за лист — снимок.
    laminator_price = models.DecimalField(
        verbose_name='Цена ламинатора, ₽/лист',
        max_digits=10,
        decimal_places=2,
        default=Decimal('0.00')
    )

    # Цена плёнки за лист — снимок.
    film_price = models.DecimalField(
        verbose_name='Цена плёнки, ₽/лист',
        max_digits=10,
        decimal_places=2,
        default=Decimal('0.00')
    )
    # Толщина плёнки (мкм) — снимок, для расчёта массы/объёма и размера стопки.
    film_thickness = models.DecimalField(
        verbose_name='Толщина плёнки, мкм',
        max_digits=10,
        decimal_places=2,
        null=True,
        blank=True,
        help_text='Толщина плёнки (мкм) на момент создания изделия'
    )



    # Общая стоимость ламинации для всего тиража — снимок.
    total_price = models.DecimalField(
        verbose_name='Общая стоимость ламинации, ₽',
        max_digits=12,
        decimal_places=2,
        default=Decimal('0.00')
    )

    # Метки времени.
    created_at = models.DateTimeField(
        verbose_name='Дата создания',
        auto_now_add=True
    )
    updated_at = models.DateTimeField(
        verbose_name='Дата обновления',
        auto_now=True
    )

    class Meta:
        verbose_name = 'Ламинация (изделие)'
        verbose_name_plural = 'Ламинации (изделие)'

    def __str__(self):
        """Строковое представление ламинации."""
        if self.is_enabled and self.laminator and self.film:
            return f"Ламинация: {self.laminator.name} + {self.film.name}"
        return "Ламинация (выключена)"


# ============================================================================
# МОДЕЛЬ 6: СНИМОК ОДНОСТРАНИЧНОГО РАСЧЁТА ЛИСТОВ
# ============================================================================

class ProductVichisliniya(models.Model):
    """
    Снимок одностраничного расчёта листов для компонента изделия.
    Повторяет vichisliniya_listov.VichisliniyaListovModel один-в-один
    по структуре полей, включая polosa_count, cuts_count и все fit_*.
    Хранит и входные параметры (размеры, зазор, ориентация), и вычисленные
    результаты (list_count, cuts_count), зафиксированные на момент создания.
    """

    # Ссылка на компонент (1:1).
    product_component = models.OneToOneField(
        ProductPrintComponent,
        verbose_name='Компонент изделия',
        on_delete=models.CASCADE,
        related_name='vichisliniya',                     # component.vichisliniya
        help_text='Компонент, к которому привязан одностраничный расчёт'
    )

    # Зазор (вылеты) между изделиями (мм).
    vyleta = models.PositiveIntegerField(
        verbose_name='Зазор, мм',
        default=1
    )

    # Количество полос (в оригинале — input-параметр, сохраняем как есть).
    polosa_count = models.PositiveIntegerField(
        verbose_name='Количество полос',
        default=1
    )

    # Цветность — choices из оригинальной модели.
    color = models.CharField(
        verbose_name='Цветность',
        max_length=10,
        choices=VichisliniyaListovModel.VICHISLINIYA_LISTOV_COLOR_CHOICES,
        default='4+0'
    )

    # Размеры одного изделия (мм).
    item_width = models.DecimalField(
        verbose_name='Ширина изделия, мм',
        max_digits=6,
        decimal_places=2,
        default=Decimal('90.00')
    )
    item_height = models.DecimalField(
        verbose_name='Высота изделия, мм',
        max_digits=6,
        decimal_places=2,
        default=Decimal('50.00')
    )

    # Поля размещения изделий на листе (снимок рассчитанных значений).
    fit_horizontal = models.PositiveIntegerField(verbose_name='По горизонтали', default=0)
    fit_vertical = models.PositiveIntegerField(verbose_name='По вертикали', default=0)
    fit_total = models.PositiveIntegerField(verbose_name='Всего на листе', default=0)
    fit_landscape_total = models.PositiveIntegerField(verbose_name='Альбомная ориентация', default=0)
    fit_portrait_total = models.PositiveIntegerField(verbose_name='Портретная ориентация', default=0)

    # Выбранная ориентация — choices из оригинала.
    fit_selected_orientation = models.CharField(
        verbose_name='Выбранная ориентация',
        max_length=10,
        choices=VichisliniyaListovModel.VICHISLINIYA_LISTOV_ORIENTATION_CHOICES,
        default='auto'
    )

    # Количество листов — СНИМОК. Это ключевой замороженный результат.
    list_count = models.DecimalField(
        verbose_name='Количество листов (снимок)',
        max_digits=12,
        decimal_places=2,
        default=Decimal('0.00')
    )

    # Количество резов — СНИМОК.
    cuts_count = models.PositiveIntegerField(
        verbose_name='Количество резов (снимок)',
        default=0
    )

    # Метка создания.
    created_at = models.DateTimeField(
        verbose_name='Дата создания',
        auto_now_add=True
    )

    class Meta:
        verbose_name = 'Вычисление листов (изделие, одностраничное)'
        verbose_name_plural = 'Вычисления листов (изделие, одностраничное)'

    def __str__(self):
        """Строковое представление."""
        return f"Одностраничное: {self.item_width}×{self.item_height} мм"


# ============================================================================
# МОДЕЛЬ 7: СНИМОК МНОГОСТРАНИЧНОГО РАСЧЁТА ЛИСТОВ
# ============================================================================

class ProductMultipage(models.Model):
    """
    Снимок многостраничного расчёта (брошюры) для компонента изделия.
    Повторяет vichisliniya_listov.VichisliniyaMultipageModel один-в-один
    по структуре полей, включая binding, booklet_orientation, sheet_count,
    is_active.
    """

    # Ссылка на компонент (1:1).
    product_component = models.OneToOneField(
        ProductPrintComponent,
        verbose_name='Компонент изделия',
        on_delete=models.CASCADE,
        related_name='multipage',                        # component.multipage
        help_text='Компонент, к которому привязан многостраничный расчёт'
    )

    # Способ скрепления (MultipageBinding).
    binding = models.ForeignKey(
        'vichisliniya_listov.MultipageBinding',
        verbose_name='Способ скрепления',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='product_multipages',
        help_text='Способ скрепления брошюры'
    )

    # Количество страниц в готовой брошюре.
    total_pages = models.PositiveIntegerField(
        verbose_name='Количество страниц',
        default=4
    )

    # Количество экземпляров.
    copies = models.PositiveIntegerField(
        verbose_name='Количество экземпляров',
        default=1
    )

    # Размеры страницы (мм).
    finished_width = models.DecimalField(
        verbose_name='Ширина страницы, мм',
        max_digits=6,
        decimal_places=2,
        default=Decimal('210.00')
    )
    finished_height = models.DecimalField(
        verbose_name='Высота страницы, мм',
        max_digits=6,
        decimal_places=2,
        default=Decimal('297.00')
    )

    # Зазор (мм).
    vyleta = models.PositiveIntegerField(
        verbose_name='Зазор, мм',
        default=1
    )

    # Цветность — choices из оригинала.
    color = models.CharField(
        verbose_name='Цветность',
        max_length=10,
        choices=VichisliniyaListovModel.VICHISLINIYA_LISTOV_COLOR_CHOICES,
        default='4+0'
    )

    # Ориентация брошюры — choices из Multipage.
    booklet_orientation = models.CharField(
        verbose_name='Ориентация брошюры',
        max_length=10,
        choices=VichisliniyaMultipageModel.ORIENTATION_CHOICES,
        default='portrait'
    )

    # Размещение страниц на листе (снимок).
    fit_horizontal = models.PositiveIntegerField(verbose_name='По горизонтали', default=0)
    fit_vertical = models.PositiveIntegerField(verbose_name='По вертикали', default=0)
    fit_total = models.PositiveIntegerField(verbose_name='Всего на одной стороне', default=0)
    fit_landscape_total = models.PositiveIntegerField(verbose_name='Альбомная ориентация', default=0)
    fit_portrait_total = models.PositiveIntegerField(verbose_name='Портретная ориентация', default=0)

    # Выбранная ориентация размещения.
    fit_selected_orientation = models.CharField(
        verbose_name='Выбранная ориентация',
        max_length=10,
        choices=VichisliniyaListovModel.VICHISLINIYA_LISTOV_ORIENTATION_CHOICES,
        default='auto'
    )

    # Количество листов — СНИМОК.
    sheet_count = models.DecimalField(
        verbose_name='Количество листов (снимок)',
        max_digits=12,
        decimal_places=2,
        default=Decimal('0.00')
    )

    # Был ли активен многостраничный режим в момент снимка.
    is_active = models.BooleanField(
        verbose_name='Многостраничный режим активен',
        default=False
    )

    # Метка создания.
    created_at = models.DateTimeField(
        verbose_name='Дата создания',
        auto_now_add=True
    )

    class Meta:
        verbose_name = 'Вычисление листов (изделие, многостраничное)'
        verbose_name_plural = 'Вычисления листов (изделие, многостраничное)'

    def __str__(self):
        """Строковое представление."""
        return f"Многостраничное: {self.total_pages} стр."



# ============================================================================
# МОДЕЛЬ 8: ТОВАР В ЗАКАЗЕ (ORDER TOVAR)
# ============================================================================
#
# Это НЕ изделие из просчёта. Это самостоятельная позиция заказа:
# штамп, оснастка, услуга «Доставка» и т.п. Товар берётся из справочника
# tovary.Tovar, но при добавлении в заказ его данные копируются сюда
# как снимок (название, артикул, базовая цена).
#
# Скидка:
#   - discount_source = 'client' — применяется скидка клиента заказа,
#     зафиксированная на момент добавления (число в discount).
#   - discount_source = 'manual' — пользователь задал скидку вручную
#     (в том числе 0% — это «полная цена», клиентская скидка игнорируется).
#
# Итоговая цена за единицу:
#   final_price_per_unit = price * (1 - discount/100), округление до копеек.
#
# Итог по позиции:
#   total_price = final_price_per_unit * quantity.

class OrderTovar(models.Model):
    """
    Товар в заказе — самостоятельная позиция (не изделие из просчёта).

    Создаётся при добавлении товара из справочника в заказ.
    Хранит снимок названия/артикула/базовой цены на момент добавления,
    количество, процент скидки и источник скидки (client / manual).
    """

    # ===== ИСТОЧНИК СКИДКИ =====
    DISCOUNT_SOURCE_CLIENT = 'client'
    DISCOUNT_SOURCE_MANUAL = 'manual'
    DISCOUNT_SOURCE_CHOICES = [
        (DISCOUNT_SOURCE_CLIENT, 'Клиентская'),
        (DISCOUNT_SOURCE_MANUAL, 'Ручная'),
    ]

    # Ссылка на заказ. При удалении заказа — удаляется и позиция.
    order = models.ForeignKey(
        Order,
        verbose_name='Заказ',
        on_delete=models.CASCADE,
        related_name='tovary',          # order.tovary.all()
        help_text='Заказ, к которому относится эта позиция'
    )

    # Ссылка на товар из справочника.
    # SET_NULL: если товар удалят из справочника, позиция в заказе останется
    # (у неё есть снимок name / article / price).
    tovar = models.ForeignKey(
        'tovary.Tovar',
        verbose_name='Товар',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='order_tovary',    # tovar.order_tovary.all()
        help_text='Товар из справочника, из которого создан снимок'
    )

    # Снимок названия на момент добавления.
    name = models.CharField(
        verbose_name='Название',
        max_length=200
    )
    properties = models.TextField(
        verbose_name='Параметры',
        blank=True,
        default='',
        help_text='Характеристики изделия из заявки сайта',
    )

    # Снимок артикула на момент добавления (может быть пустым).
    article = models.CharField(
        verbose_name='Артикул',
        max_length=50,
        blank=True,
        default=''
    )

    # Количество.
    quantity = models.PositiveIntegerField(
        verbose_name='Количество',
        default=1
    )

    # Базовая цена за единицу (из справочника или заданная вручную
    # при добавлении). Это цена БЕЗ скидки.
    price = models.DecimalField(
        verbose_name='Цена, ₽',
        max_digits=12,
        decimal_places=2,
        default=Decimal('0.00'),
        help_text='Базовая цена за единицу (без скидки)'
    )

    # Процент скидки.
    discount = models.DecimalField(
        verbose_name='Скидка, %',
        max_digits=5,
        decimal_places=2,
        default=Decimal('0.00')
    )

    # Источник скидки: клиентская или ручная.
    discount_source = models.CharField(
        verbose_name='Источник скидки',
        max_length=10,
        choices=DISCOUNT_SOURCE_CHOICES,
        default=DISCOUNT_SOURCE_CLIENT
    )

    # Порядковый номер внутри заказа (для стабильной сортировки).
    position = models.PositiveIntegerField(
        verbose_name='Порядок',
        default=0
    )

    # Метки времени.
    created_at = models.DateTimeField(
        verbose_name='Дата создания',
        auto_now_add=True
    )
    updated_at = models.DateTimeField(
        verbose_name='Дата обновления',
        auto_now=True
    )

    # Мягкое удаление.
    is_deleted = models.BooleanField(
        verbose_name='Удалён',
        default=False
    )

    class Meta:
        verbose_name = 'Товар в заказе'
        verbose_name_plural = 'Товары в заказах'
        ordering = ['position', 'id']

    def __str__(self):
        """Строковое представление: «Штамп × 2»."""
        return f"{self.name} × {self.quantity}"

    # ===== ВЫЧИСЛЯЕМЫЕ СВОЙСТВА =====

    @property
    def final_price_per_unit(self):
        """
        Цена за единицу с учётом скидки, округлённая до копеек (обычное
        банковское округление через quantize).
        """
        multiplier = Decimal('1') - (self.discount / Decimal('100'))
        return (self.price * multiplier).quantize(Decimal('0.01'))

    @property
    def total_price(self):
        """Общая стоимость позиции: цена со скидкой × количество."""
        return (self.final_price_per_unit * self.quantity).quantize(Decimal('0.01'))

    @property
    def formatted_total_price(self):
        """Итог с символом ₽."""
        return f"{self.total_price:.2f} ₽"