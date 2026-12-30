from django.db import migrations


# Шаблоны названий для существующих калькуляторов.
# Это только новые просчёты и товары: уже созданные названия не меняются.
TITLE_TEMPLATES = {
    'vizitki': 'Визитки {size}',
    'listovki': 'Листовки {size}',
    'pryamougolnye-naklejki': 'Наклейки {size} прямоугольные',
    'plotternaya-rezka-na-liste':
        'Наклейки {size} прямоугольные, плоттерная резка (на листе)',
    'plotternaya-rezka-kazhdaya-otdelno':
        'Наклейки {size} произвольная форма, плоттерная резка (на листе)',
    'plotternaya-rezka-na-liste-kruglaya':
        'Наклейки {size} круглые, плоттерная резка (на листе)',
    'plotternaya-rezka-kazhdaya-otdelno-pryamougolnye':
        'Наклейки {size} прямоугольные, плоттерная резка (каждая отдельно)',
    'plotternaya-rezka-kazhdaya-otdelno-proizvolnaya':
        'Наклейки {size} произвольная форма, плоттерная резка (каждая отдельно)',
    'plotternaya-rezka-kazhdaya-otdelno-kruglye':
        'Наклейки {size} круглые, плоттерная резка (каждая отдельно)',
    'plotternaya-rezka-kazhdaya-otdelno-s-polem':
        'Наклейки {size} прямоугольные, плоттерная резка (каждая отдельно, с полем)',
    'plotternaya-rezka-kazhdaya-otdelno-proizvolnaya-s-polem':
        'Наклейки {size} произвольная форма, плоттерная резка (каждая отдельно, с полем)',
    'plotternaya-rezka-kazhdaya-otdelno-kruglaya-s-polem':
        'Наклейки {size} круглые, плоттерная резка (каждая отдельно, с полем)',
    'stikerpaki': 'Стикерпаки {size}',
}


def fill_title_templates(apps, schema_editor):
    WebCalculator = apps.get_model('web_calculators', 'WebCalculator')
    for slug, template in TITLE_TEMPLATES.items():
        WebCalculator.objects.filter(
            slug=slug,
            title_template='',
        ).update(title_template=template)


def clear_title_templates(apps, schema_editor):
    # Откат не должен затирать шаблоны, которые успели изменить вручную.
    WebCalculator = apps.get_model('web_calculators', 'WebCalculator')
    for slug, template in TITLE_TEMPLATES.items():
        WebCalculator.objects.filter(
            slug=slug,
            title_template=template,
        ).update(title_template='')


class Migration(migrations.Migration):

    dependencies = [
        ('web_calculators', '0026_webcalculator_title_template'),
    ]

    operations = [
        migrations.RunPython(fill_title_templates, clear_title_templates),
    ]
