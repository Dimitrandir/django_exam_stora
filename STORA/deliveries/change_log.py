"""Edit history of a delivery / write-off / scrap (DeliveryChangeLog).

delivery_edit takes a snapshot() of the delivery BEFORE it saves the form,
then calls record_changes() AFTER -- comparing the two gives exactly what
the user changed: header fields one row each, and per item line "added",
"removed", or one row per changed field. Snapshots are read fresh from the
database (not from the form's instance, which form.is_valid() already
overwrote with the posted values).
"""

import datetime

from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from STORA.deliveries.models import DeliveryAttributes, DeliveryChangeLog

HEADER_FIELDS = ['receiver', 'supplier', 'time_of_delivery', 'document_type', 'document_number',
                 'document_date', 'comment']
ITEM_FIELDS = ['delivery_item', 'delivery_quantity', 'price_at_delivery', 'expiry_date', 'scrap_reason']

# Labels for the History page -- the log stores field codes, these are
# translated when the page is shown.
DELIVERY_FIELD_LABELS = {
    'receiver': _('Receiver'),
    'supplier': _('Supplier'),
    'time_of_delivery': _('Delivery Date'),
    'document_type': _('Document Type'),
    'document_number': _('Document Number'),
    'document_date': _('Document Date'),
    'comment': _('Comment'),
    'delivery_item': _('Product'),
    'delivery_quantity': _('Qty'),
    'price_at_delivery': _('Delivery Price'),
    'expiry_date': _('Expiry Date'),
    'scrap_reason': _('Scrap Reason'),
}


def _display(value):
    """Plain text for the log -- dates as dd.mm.YYYY, decimals without
    trailing zeros (5 not 5.000), related objects by their str()."""
    if value is None:
        return ''
    if isinstance(value, datetime.datetime):
        return timezone.localtime(value).strftime('%d.%m.%Y %H:%M')
    if isinstance(value, datetime.date):
        return value.strftime('%d.%m.%Y')
    if hasattr(value, 'normalize'):  # Decimal
        return format(value.normalize(), 'f')
    return str(value)


def snapshot(delivery_pk):
    delivery = DeliveryAttributes.objects.select_related(
        'receiver', 'supplier', 'document_type'
    ).get(pk=delivery_pk)
    header = {field: _display(getattr(delivery, field)) for field in HEADER_FIELDS}
    items = {}
    for item in delivery.items.select_related('delivery_item', 'scrap_reason'):
        items[item.pk] = {field: _display(getattr(item, field)) for field in ITEM_FIELDS}
    return {'header': header, 'items': items}


def record_changes(delivery_pk, before, user):
    """Writes one DeliveryChangeLog row per difference between `before`
    (a snapshot() taken before the save) and the delivery as saved now.
    Returns the number of rows written (0 when nothing really changed)."""
    after = snapshot(delivery_pk)
    user = user if getattr(user, 'is_authenticated', False) else None
    rows = []

    def add(action, item_label='', field_name='', old='', new=''):
        rows.append(DeliveryChangeLog(
            delivery_id=delivery_pk, changed_by=user, action=action, item_label=item_label[:255],
            field_name=field_name, old_value=old[:255], new_value=new[:255],
        ))

    for field in HEADER_FIELDS:
        old, new = before['header'][field], after['header'][field]
        if old != new:
            add(DeliveryChangeLog.ACTION_HEADER, field_name=field, old=old, new=new)

    for pk, old_item in before['items'].items():
        new_item = after['items'].get(pk)
        if new_item is None:
            add(DeliveryChangeLog.ACTION_ITEM_REMOVED, item_label=old_item['delivery_item'],
                field_name='delivery_quantity', old=old_item['delivery_quantity'])
            continue
        for field in ITEM_FIELDS:
            if old_item[field] != new_item[field]:
                add(DeliveryChangeLog.ACTION_ITEM_CHANGED, item_label=new_item['delivery_item'],
                    field_name=field, old=old_item[field], new=new_item[field])

    for pk, new_item in after['items'].items():
        if pk not in before['items']:
            add(DeliveryChangeLog.ACTION_ITEM_ADDED, item_label=new_item['delivery_item'],
                field_name='delivery_quantity', new=new_item['delivery_quantity'])

    DeliveryChangeLog.objects.bulk_create(rows)
    return len(rows)
