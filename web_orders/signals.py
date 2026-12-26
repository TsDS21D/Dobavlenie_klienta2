"""
Сигналы, которые ставят заказ в очередь полной синхронизации ИС → сайт.

Реагируем на изменения всего, что попадает в снимок заказа: сам заказ,
изделия, товары, заявка, позиции/статусы заявки, клиент и его контакты.
Для старых заказов задания синхронизации нет, поэтому enqueue ничего
не делает — массовой перезаписи истории нет.
"""
from django.db.models.signals import post_delete, post_save
from django.dispatch import receiver

from baza_klientov.models import Client, ContactPerson, LegalEntity
from orders.models import Order, OrderTovar, Product

from .models import SiteOrderStatus, WebOrder, WebOrderItem, WebOrderItemFile
from .services import (
    sync_order_totals_to_web_order,
    sync_order_totals_to_web_order_by_id,
)
from .site_sync import enqueue_order_sync, enqueue_order_sync_by_id


@receiver(post_save, sender=Order, dispatch_uid='site_sync_order_save')
def order_changed(sender, instance, raw=False, **kwargs):
    if raw:
        return
    sync_order_totals_to_web_order(instance)
    enqueue_order_sync(instance)


@receiver(post_save, sender=Product, dispatch_uid='site_sync_product_save')
def product_changed(sender, instance, raw=False, **kwargs):
    if raw:
        return
    sync_order_totals_to_web_order_by_id(instance.order_id)
    enqueue_order_sync_by_id(instance.order_id)


@receiver(post_delete, sender=Product, dispatch_uid='site_sync_product_delete')
def product_deleted(sender, instance, **kwargs):
    sync_order_totals_to_web_order_by_id(instance.order_id)
    enqueue_order_sync_by_id(instance.order_id)


@receiver(post_save, sender=OrderTovar, dispatch_uid='site_sync_tovar_save')
def tovar_changed(sender, instance, raw=False, **kwargs):
    if raw:
        return
    sync_order_totals_to_web_order_by_id(instance.order_id)
    enqueue_order_sync_by_id(instance.order_id)


@receiver(post_delete, sender=OrderTovar, dispatch_uid='site_sync_tovar_delete')
def tovar_deleted(sender, instance, **kwargs):
    sync_order_totals_to_web_order_by_id(instance.order_id)
    enqueue_order_sync_by_id(instance.order_id)


@receiver(post_save, sender=WebOrder, dispatch_uid='site_sync_weborder_save')
def web_order_changed(sender, instance, raw=False, **kwargs):
    if raw:
        return
    order = Order.objects.filter(web_order_id=instance.pk).first()
    if order is not None:
        enqueue_order_sync(order)


@receiver(post_save, sender=WebOrderItem, dispatch_uid='site_sync_weborder_item_save')
def web_order_item_changed(sender, instance, raw=False, **kwargs):
    if raw:
        return
    order = Order.objects.filter(web_order_id=instance.web_order_id).first()
    if order is not None:
        enqueue_order_sync(order)


@receiver(post_delete, sender=WebOrderItem, dispatch_uid='site_sync_weborder_item_delete')
def web_order_item_deleted(sender, instance, **kwargs):
    order = Order.objects.filter(web_order_id=instance.web_order_id).first()
    if order is not None:
        enqueue_order_sync(order)


def _freeze_terms_for_web_order_id(web_order_id):
    if not web_order_id:
        return
    try:
        from .services import freeze_web_order_terms_if_ready_by_id
        freeze_web_order_terms_if_ready_by_id(web_order_id)
    except Exception:
        # Пересчёт срока не должен ломать сохранение файла/позиции.
        pass


@receiver(post_save, sender=WebOrderItemFile, dispatch_uid='terms_weborder_item_file_save')
def web_order_item_file_changed(sender, instance, raw=False, **kwargs):
    if raw:
        return
    web_order_id = (
        WebOrderItem.objects.filter(pk=instance.item_id)
        .values_list('web_order_id', flat=True)
        .first()
    )
    _freeze_terms_for_web_order_id(web_order_id)


@receiver(post_delete, sender=WebOrderItemFile, dispatch_uid='terms_weborder_item_file_delete')
def web_order_item_file_deleted(sender, instance, **kwargs):
    web_order_id = (
        WebOrderItem.objects.filter(pk=instance.item_id)
        .values_list('web_order_id', flat=True)
        .first()
    )
    _freeze_terms_for_web_order_id(web_order_id)


@receiver(post_save, sender=WebOrderItem, dispatch_uid='terms_weborder_item_save')
def web_order_item_terms_changed(sender, instance, raw=False, **kwargs):
    if raw:
        return
    _freeze_terms_for_web_order_id(instance.web_order_id)


@receiver(post_save, sender=SiteOrderStatus, dispatch_uid='site_sync_status_save')
def web_order_status_changed(sender, instance, raw=False, **kwargs):
    if raw:
        return
    order = Order.objects.filter(web_order_id=instance.web_order_id).first()
    if order is not None:
        enqueue_order_sync(order)


@receiver(post_delete, sender=SiteOrderStatus, dispatch_uid='site_sync_status_delete')
def web_order_status_deleted(sender, instance, **kwargs):
    order = Order.objects.filter(web_order_id=instance.web_order_id).first()
    if order is not None:
        enqueue_order_sync(order)


@receiver(post_save, sender=Client, dispatch_uid='site_sync_client_save')
def client_changed(sender, instance, raw=False, **kwargs):
    if raw:
        return
    order_ids = Order.objects.filter(
        client=instance,
        site_sync_job__isnull=False,
    ).values_list('pk', flat=True)
    for order_id in order_ids:
        enqueue_order_sync_by_id(order_id)


@receiver(post_save, sender=ContactPerson, dispatch_uid='site_sync_contact_save')
def contact_changed(sender, instance, raw=False, **kwargs):
    if raw:
        return
    order_ids = Order.objects.filter(
        contact_person=instance,
        site_sync_job__isnull=False,
    ).values_list('pk', flat=True)
    for order_id in order_ids:
        enqueue_order_sync_by_id(order_id)


@receiver(post_save, sender=LegalEntity, dispatch_uid='site_sync_legal_save')
def legal_entity_changed(sender, instance, raw=False, **kwargs):
    if raw:
        return
    order_ids = Order.objects.filter(
        legal_entity=instance,
        site_sync_job__isnull=False,
    ).values_list('pk', flat=True)
    for order_id in order_ids:
        enqueue_order_sync_by_id(order_id)
