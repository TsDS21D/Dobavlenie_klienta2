"""
Перенос отметок календаря на два значения: working / off.

Было:
    holiday           — праздник или выходной;
    working_saturday  — рабочая суббота.

Стало:
    off      — выходной (в том числе праздник);
    working  — рабочий день (в том числе рабочая суббота).
"""

from django.db import migrations, models


def forwards(apps, schema_editor):
    """Старые значения → новые."""
    CalendarDay = apps.get_model('sroki', 'CalendarDay')
    CalendarDay.objects.filter(kind='holiday').update(kind='off')
    CalendarDay.objects.filter(kind='working_saturday').update(kind='working')


def backwards(apps, schema_editor):
    """Откат: новые значения → старые."""
    CalendarDay = apps.get_model('sroki', 'CalendarDay')
    CalendarDay.objects.filter(kind='off').update(kind='holiday')
    CalendarDay.objects.filter(kind='working').update(kind='working_saturday')


class Migration(migrations.Migration):

    dependencies = [
        ('sroki', '0001_initial'),
    ]

    operations = [
        migrations.RunPython(forwards, backwards),
        migrations.AlterField(
            model_name='calendarday',
            name='kind',
            field=models.CharField(
                choices=[('working', 'Рабочий день'), ('off', 'Выходной')],
                default='off',
                max_length=20,
                verbose_name='Тип дня',
            ),
        ),
    ]