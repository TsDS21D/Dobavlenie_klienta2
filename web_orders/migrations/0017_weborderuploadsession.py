import uuid

from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        ('web_orders', '0016_weborderitemfile_preview_attempts_and_more'),
    ]

    operations = [
        migrations.CreateModel(
            name='WebOrderUploadSession',
            fields=[
                (
                    'id',
                    models.UUIDField(
                        default=uuid.uuid4,
                        editable=False,
                        primary_key=True,
                        serialize=False,
                        verbose_name='ID сессии загрузки',
                    ),
                ),
                (
                    'cart_token',
                    models.CharField(
                        db_index=True,
                        max_length=64,
                        verbose_name='Токен корзины',
                    ),
                ),
                (
                    'line_uid',
                    models.CharField(
                        blank=True,
                        db_index=True,
                        default='',
                        max_length=64,
                        verbose_name='Ключ строки корзины',
                    ),
                ),
                (
                    'comment',
                    models.TextField(
                        blank=True,
                        default='',
                        verbose_name='Комментарий клиента',
                    ),
                ),
                (
                    'kind',
                    models.CharField(
                        choices=[
                            ('layout', 'Макет'),
                            ('proof', 'Правка'),
                            ('prepress', 'От менеджера'),
                            ('other', 'Другое'),
                        ],
                        default='layout',
                        max_length=20,
                        verbose_name='Тип файла',
                    ),
                ),
                (
                    'original_name',
                    models.CharField(
                        max_length=255,
                        verbose_name='Исходное имя файла',
                    ),
                ),
                (
                    'size',
                    models.PositiveBigIntegerField(
                        verbose_name='Размер, байт',
                    ),
                ),
                (
                    'content_type',
                    models.CharField(
                        blank=True,
                        default='',
                        max_length=100,
                        verbose_name='MIME-тип',
                    ),
                ),
                (
                    'chunk_size',
                    models.PositiveIntegerField(
                        verbose_name='Размер куска, байт',
                    ),
                ),
                (
                    'total_chunks',
                    models.PositiveIntegerField(
                        verbose_name='Количество кусков',
                    ),
                ),
                (
                    'status',
                    models.CharField(
                        choices=[
                            ('uploading', 'Загружается'),
                            ('completed', 'Завершена'),
                            ('aborted', 'Прервана'),
                        ],
                        db_index=True,
                        default='uploading',
                        max_length=16,
                        verbose_name='Статус',
                    ),
                ),
                (
                    'created_at',
                    models.DateTimeField(
                        auto_now_add=True,
                        db_index=True,
                        verbose_name='Начата',
                    ),
                ),
                (
                    'updated_at',
                    models.DateTimeField(
                        auto_now=True,
                        verbose_name='Обновлена',
                    ),
                ),
                (
                    'completed_at',
                    models.DateTimeField(
                        blank=True,
                        null=True,
                        verbose_name='Завершена',
                    ),
                ),
                (
                    'pending',
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name='upload_sessions',
                        to='web_orders.weborderpendingfile',
                        verbose_name='Собранный pending-файл',
                    ),
                ),
            ],
            options={
                'verbose_name': 'Сессия чанковой загрузки',
                'verbose_name_plural': 'Сессии чанковой загрузки',
                'ordering': ['created_at'],
            },
        ),
    ]
