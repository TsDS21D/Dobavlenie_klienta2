from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        ('web_orders', '0017_weborderuploadsession'),
    ]

    operations = [
        migrations.AddField(
            model_name='weborderuploadsession',
            name='purpose',
            field=models.CharField(
                choices=[
                    ('pending', 'Корзина /order'),
                    ('order', 'Личный кабинет /personal'),
                ],
                db_index=True,
                default='pending',
                max_length=16,
                verbose_name='Назначение загрузки',
            ),
        ),
        migrations.AddField(
            model_name='weborderuploadsession',
            name='order_number',
            field=models.CharField(
                blank=True,
                default='',
                max_length=50,
                verbose_name='Номер заказа сайта',
            ),
        ),
        migrations.AddField(
            model_name='weborderuploadsession',
            name='order_item',
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name='upload_sessions',
                to='web_orders.weborderitem',
                verbose_name='Позиция заказа',
            ),
        ),
        migrations.AddField(
            model_name='weborderuploadsession',
            name='order_file',
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name='upload_sessions',
                to='web_orders.weborderitemfile',
                verbose_name='Созданный файл позиции',
            ),
        ),
    ]
