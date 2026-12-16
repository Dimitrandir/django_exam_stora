from decimal import Decimal

from django.db import models, transaction
from django.db.models.signals import post_delete, post_save, pre_delete
from django.dispatch import receiver
from django.core.validators import MinValueValidator
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.utils.translation import gettext_lazy as _

from STORA.accounts.models import Employee
from STORA.products.models import Product, Suppliers, ProductSupplier


class DocumentType(models.Model):
    """What kind of paperwork a delivery arrived with (invoice, delivery
    note, ...) -- a manageable list like Category/TaxGroup, not a hardcoded
    set, so a Manager can add a new type from the UI without a code change."""

    name = models.CharField(max_length=60, unique=True)

    class Meta:
        verbose_name = _('Document Type')
        verbose_name_plural = _('Document Types')
        ordering = ['name']

    def __str__(self):
        return self.name


class ScrapReason(models.Model):
    """Why a batch got scrapped (expired, damaged, ...) -- a manageable list
    like DocumentType, not hardcoded choices, since the set of reasons is a
    business/labeling concern, not something that changes DeliveryItems.save()
    behavior the way movement_type does."""

    name = models.CharField(max_length=60, unique=True)

    class Meta:
        verbose_name = _('Scrap Reason')
        verbose_name_plural = _('Scrap Reasons')
        ordering = ['name']

    def __str__(self):
        return self.name


class DeliveryAttributes(models.Model):
    # Fixed business categories, not a manageable list like DocumentType --
    # the value directly drives which direction DeliveryItems.save() moves
    # Product.quantity, so a new one needs code changes anyway.
    MOVEMENT_DELIVERY = 'DELIVERY'
    MOVEMENT_WRITE_OFF = 'WRITE_OFF'
    MOVEMENT_SCRAP = 'SCRAP'
    MOVEMENT_TYPE_CHOICES = [
        (MOVEMENT_DELIVERY, _('Delivery')),
        (MOVEMENT_WRITE_OFF, _('Write-off')),
        (MOVEMENT_SCRAP, _('Scrap')),
    ]
    # Both move stock OUT -- shared by DeliveryItems.save()'s sign check and
    # by templates deciding when to show the red/minus "outgoing" styling.
    OUTGOING_MOVEMENT_TYPES = (MOVEMENT_WRITE_OFF, MOVEMENT_SCRAP)

    movement_type = models.CharField(max_length=10, choices=MOVEMENT_TYPE_CHOICES,
                                     default=MOVEMENT_DELIVERY, verbose_name=_('Movement Type'))
    receiver = models.ForeignKey(Employee, on_delete=models.PROTECT, related_name='deliveries',
                                verbose_name=_('Receiver'))
    # Nullable -- scrap has no supplier (it's stock leaving because it went
    # bad/broke, not stock going back to whoever delivered it).
    supplier = models.ForeignKey(Suppliers, on_delete=models.PROTECT, related_name='deliveries',
                                verbose_name=_('Supplier'), null=True, blank=True)
    time_of_delivery = models.DateTimeField(default=timezone.now, verbose_name=_('Delivery Time'))
    # Nullable -- a write-off has no incoming invoice/delivery note, so
    # there's no meaningful DocumentType to pick for it.
    document_type = models.ForeignKey(DocumentType, on_delete=models.PROTECT, related_name='deliveries',
                                      verbose_name=_('Document Type'), null=True, blank=True)

    # Widened from 10 -- write-offs auto-generate an internal number like
    # "WO-20260910-001" when left blank (see _generate_internal_document_number)
    # to tell apart same-day write-offs to the same supplier.
    document_number = models.CharField(max_length=20, blank=True, null=True, verbose_name=_('Document Number'))
    document_date = models.DateField(verbose_name=_('Document Date'))
    # Free-text note -- shared by all three movement types (Delivery/
    # Write-off/Scrap), same as every other field on this model. TextField,
    # not CharField, since a receiver/warehouse clerk may want more than a
    # short label (e.g. "3 crates damaged in transit, supplier notified").
    comment = models.TextField(blank=True, null=True, verbose_name=_('Comment'))
    total_amount = models.DecimalField(default=0.00, decimal_places=2, max_digits=12)

    class Meta:
        verbose_name = _('Delivery')
        verbose_name_plural = _('Deliveries')

    def __str__(self):
        return f"{self.receiver} {self.time_of_delivery}"

    def save(self, *args, **kwargs):
        if self.movement_type != self.MOVEMENT_DELIVERY and not self.document_number:
            self.document_number = self._generate_internal_document_number()
        super().save(*args, **kwargs)

    def _generate_internal_document_number(self):
        prefix = 'WO' if self.movement_type == self.MOVEMENT_WRITE_OFF else 'SCRAP'
        doc_date = self.document_date or timezone.localdate()
        # A real form submission always hands this a proper `date` (DateField
        # runs it through to_python() first) -- this only guards direct
        # `.objects.create(document_date='2026-04-20')` calls (tests/scripts),
        # same caveat as the Decimal*float gotcha documented in CLAUDE.md.
        if isinstance(doc_date, str):
            doc_date = parse_date(doc_date) or timezone.localdate()
        same_day_count = DeliveryAttributes.objects.filter(
            movement_type=self.movement_type,
            document_date=doc_date,
        ).count()
        return f'{prefix}-{doc_date.strftime("%Y%m%d")}-{same_day_count + 1:03d}'

    def recalculate_total(self):
        """Recomputes total_amount straight from the DB (not from possibly
        stale in-memory items) and writes only that one field -- same
        pattern as SaleAttributes.recalculate_total()."""
        total = self.items.aggregate(total=models.Sum('total_price_row'))['total'] or Decimal('0.00')
        DeliveryAttributes.objects.filter(pk=self.pk).update(total_amount=total)
        self.total_amount = total


class DeliveryItems(models.Model):
    delivery = models.ForeignKey(DeliveryAttributes, on_delete=models.CASCADE, related_name='items',
                             verbose_name=_('Delivery Reference'))
    delivery_item = models.ForeignKey(Product, on_delete=models.PROTECT, related_name='delivered_items',
                                  verbose_name=_('Product'))
    # Decimal, not an integer count -- matches Product.quantity /
    # SaleItems.sale_quantity, so `unit_type=weight` products can be
    # received in fractional amounts (e.g. 12.500 kg).
    delivery_quantity = models.DecimalField(default=1, max_digits=10, decimal_places=3,
                                            validators=[MinValueValidator(Decimal('0.001'))],
                                            verbose_name=_('Quantity Delivered'))
    price_at_delivery = models.DecimalField(blank=True, null= True, max_digits=9, decimal_places=2,
                                        verbose_name=_('Unit Price at Delivery'),
                                        help_text=_('Price of the product at the moment of delivery'))
    total_price_row = models.DecimalField(blank=True, null= True, max_digits=9, decimal_places=2,
                                        verbose_name=_('Total price'),
                                        help_text=_('Total price of the current article'))
    # Per delivery line, not per product -- the same product can arrive in
    # different batches with different expiry dates.
    expiry_date = models.DateField(blank=True, null=True, verbose_name=_('Expiry Date'))
    # Scrap variant 1 (picking a specific delivered batch to scrap) points
    # this back at the original DELIVERY row for traceability -- variant 2
    # (free entry: product + quantity + reason, no batch reference, used to
    # scrap something before its tracked expiry) leaves it blank. SET_NULL
    # so deleting the original delivery item doesn't cascade-delete scrap
    # history that referenced it.
    source_item = models.ForeignKey('self', on_delete=models.SET_NULL, null=True, blank=True,
                                    related_name='scrapped_as', verbose_name=_('Source Batch'))
    # Only meaningful when the parent delivery's movement_type is SCRAP.
    scrap_reason = models.ForeignKey(ScrapReason, on_delete=models.PROTECT, null=True, blank=True,
                                     related_name='scrap_items', verbose_name=_('Scrap Reason'))

    class Meta:
        verbose_name = _('Delivery Item')
        verbose_name_plural = _('Delivery Items')

    def __str__(self):
        return f"{self.delivery_item_id} {self.delivery_item.name} {self.delivery_quantity}"

    def save(self, *args, **kwargs):
        with transaction.atomic():
            # select_for_update locks this product row until the transaction
            # commits, so two simultaneous deliveries of the same product
            # can't both read the same "before" quantity and silently
            # overwrite each other (lost update) -- same reasoning as
            # SaleItems.save().
            product = Product.objects.select_for_update().get(pk=self.delivery_item_id)

            if self.price_at_delivery is None:
                self.price_at_delivery = product.delivery_price
            if self.price_at_delivery is None:
                # Product has no delivery_price in the catalog yet either
                # (e.g. brand-new product) -- fall back to 0 instead of
                # crashing on Decimal * None. Matches what the delivery
                # items grid already shows the clerk in that case (see
                # _delivery_items_table.html, addProductRow).
                self.price_at_delivery = Decimal('0.00')
            self.total_price_row = self.delivery_quantity * self.price_at_delivery

            # The clerk always types a positive quantity, whether receiving
            # stock or writing it off -- the sign of the effect on
            # Product.quantity is decided here, from the parent's
            # movement_type, not by asking for a negative number in the UI.
            sign = -1 if self.delivery.movement_type in DeliveryAttributes.OUTGOING_MOVEMENT_TYPES else 1

            if self.pk:
                # Editing an existing delivery item: apply only the CHANGE
                # in quantity, not the new quantity added a second time on
                # top of what the first save already added.
                old = DeliveryItems.objects.values('delivery_item_id', 'delivery_quantity').get(pk=self.pk)
                if old['delivery_item_id'] != self.delivery_item_id:
                    # The row now points at a DIFFERENT product: the old
                    # product's whole quantity has to come back out, and the
                    # new one gets the full quantity -- a plain difference
                    # would land on the wrong product entirely.
                    old_product = Product.objects.select_for_update().get(pk=old['delivery_item_id'])
                    old_product.quantity -= sign * old['delivery_quantity']
                    old_product.save(update_fields=['quantity'])
                    delta = self.delivery_quantity
                else:
                    delta = self.delivery_quantity - old['delivery_quantity']
            else:
                # Brand new item: add the full quantity once.
                delta = self.delivery_quantity

            product.quantity += sign * delta
            update_fields = ['quantity']

            # A real delivery also refreshes the catalog's delivery_price to
            # what was actually paid this time -- but only from the product's
            # LATEST delivery (editing an older delivery must not roll the
            # price back), and never from a 0.00 fallback (no price known).
            if (self.delivery.movement_type == DeliveryAttributes.MOVEMENT_DELIVERY
                    and self.price_at_delivery and self.price_at_delivery != product.delivery_price):
                newer_delivery_exists = DeliveryItems.objects.filter(
                    delivery_item_id=product.pk,
                    delivery__movement_type=DeliveryAttributes.MOVEMENT_DELIVERY,
                    delivery__time_of_delivery__gt=self.delivery.time_of_delivery,
                ).exclude(pk=self.pk).exists()
                if not newer_delivery_exists:
                    product.delivery_price = self.price_at_delivery
                    update_fields.append('delivery_price')
                    # Shows up in the product's History as changed by whoever
                    # received the delivery (see ProductChangeLog signals).
                    product._changed_by = self.delivery.receiver

            product.save(update_fields=update_fields)

            # A real delivery (not write-off/scrap -- those aren't "this
            # supplier brought this product", see OUTGOING_MOVEMENT_TYPES)
            # auto-links its supplier to the product if that link doesn't
            # exist yet: becomes the primary (position=1) if the product has
            # none, otherwise gets appended as the next alternate. Runs on
            # every save (not just creation) so it also catches a product
            # swapped into an existing row during an edit. The Product row
            # is already select_for_update()-locked above, which serializes
            # this the same way it already serializes the quantity update --
            # two concurrent deliveries of the same product can't both slip
            # past the "already linked?" check for the same supplier.
            if self.delivery.movement_type == DeliveryAttributes.MOVEMENT_DELIVERY and self.delivery.supplier_id:
                already_linked = ProductSupplier.objects.filter(
                    product=product, supplier_id=self.delivery.supplier_id,
                ).exists()
                if not already_linked:
                    has_primary = ProductSupplier.objects.filter(product=product, position=1).exists()
                    if has_primary:
                        max_position = ProductSupplier.objects.filter(product=product).aggregate(
                            models.Max('position')
                        )['position__max'] or 1
                        next_position = max_position + 1
                    else:
                        next_position = 1
                    ProductSupplier.objects.create(
                        product=product, supplier_id=self.delivery.supplier_id, position=next_position,
                        linked_from_delivery=True,
                    )

            super().save(*args, **kwargs)


class DeliveryItemRemoval(models.Model):
    """Snapshot of a DeliveryItems row at the moment it's deleted (e.g. a
    product swapped out of an existing delivery during an edit) -- once the
    row itself is gone, nothing else records that it ever existed, so
    ProductHistoryView had no way to show "this product WAS delivered here,
    then the line got removed". Written by _restore_stock_on_delete below,
    only for a real delivery (not write-off/scrap) and only when the row
    was removed on its own -- not when the WHOLE parent delivery gets
    deleted too (CASCADE), which is a bigger, deliberate "undo this entire
    delivery" action, not a correction to one line."""

    product = models.ForeignKey(Product, on_delete=models.PROTECT, related_name='delivery_removals')
    # Nullable/SET_NULL, not PROTECT like DeliveryAttributes.supplier --
    # this is just a label on a historical record, shouldn't be the thing
    # blocking a supplier from ever being deleted.
    supplier = models.ForeignKey(Suppliers, on_delete=models.SET_NULL, null=True, blank=True)
    delivery_quantity = models.DecimalField(max_digits=10, decimal_places=3)
    price_at_delivery = models.DecimalField(max_digits=9, decimal_places=2, null=True, blank=True)
    # When the delivery this row belonged to actually happened -- ProductHistoryView
    # filters/sorts by this (matching how it treats every other event type),
    # not by removed_at, so this shows up in the period it actually affected
    # stock, not the period someone happened to notice and fix it.
    original_delivery_time = models.DateTimeField()
    removed_at = models.DateTimeField(auto_now_add=True)
    removed_by = models.ForeignKey(Employee, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name='delivery_item_removals')

    class Meta:
        verbose_name = _('Delivery Item Removal')
        verbose_name_plural = _('Delivery Item Removals')
        ordering = ['-removed_at']

    def __str__(self):
        return f'{self.product} -- {self.delivery_quantity} removed at {self.removed_at}'


@receiver(post_save, sender=DeliveryItems)
def _update_delivery_total(sender, instance, **kwargs):
    instance.delivery.recalculate_total()


# pks of DeliveryAttributes rows currently being deleted AS A WHOLE (not a
# single line correction) -- see _restore_stock_on_delete below for why this
# exists: Django's cascade collector deletes the CHILDREN (DeliveryItems)
# before the PARENT row (DeliveryAttributes), to avoid violating the FK
# while the children still point at it. That means `instance.delivery`
# resolves just fine for every item deleted as part of a whole-delivery
# CASCADE -- the `except DeliveryAttributes.DoesNotExist` this code used to
# rely on to detect that case never actually fires, confirmed live (deleting
# a whole delivery left every one of its products permanently PROTECTED via
# a DeliveryItemRemoval row, exactly the outcome the code below says it's
# supposed to skip for this case). This module-level set is the only
# reliable way to tell the two cases apart -- marked in pre_delete (before
# any cascading starts), read here, cleared in post_delete once the parent
# row is actually gone.
_deliveries_being_deleted = set()


@receiver(pre_delete, sender=DeliveryAttributes)
def _mark_delivery_being_deleted(sender, instance, **kwargs):
    _deliveries_being_deleted.add(instance.pk)


@receiver(post_delete, sender=DeliveryAttributes)
def _unmark_delivery_being_deleted(sender, instance, **kwargs):
    _deliveries_being_deleted.discard(instance.pk)


@receiver(post_delete, sender=DeliveryItems)
def _restore_stock_on_delete(sender, instance, **kwargs):
    # If a delivery item is removed (mistake on the receiver's part, or the
    # whole delivery gets deleted -- CASCADE triggers this per item), undo
    # whatever effect it had on stock and refresh the parent delivery's
    # total.
    whole_delivery_being_deleted = instance.delivery_id in _deliveries_being_deleted
    try:
        delivery = instance.delivery
        movement_type = delivery.movement_type
    except DeliveryAttributes.DoesNotExist:
        # Kept as a defensive fallback (e.g. raw/bulk deletes that skip
        # pre_delete) -- normal CASCADE from the admin/views is now caught
        # by the flag above instead, not by this.
        delivery = None
        movement_type = DeliveryAttributes.MOVEMENT_DELIVERY
    sign = -1 if movement_type in DeliveryAttributes.OUTGOING_MOVEMENT_TYPES else 1

    with transaction.atomic():
        product = Product.objects.select_for_update().get(pk=instance.delivery_item_id)
        product.quantity -= sign * instance.delivery_quantity
        product.save(update_fields=['quantity'])

        # Retract the auto-link DeliveryItems.save() may have created for
        # this product+supplier -- but only if it really WAS auto-created
        # (linked_from_delivery=True; a person adding a supplier by hand on
        # the product form is never touched here), no OTHER delivery of
        # this product from the same supplier still exists (this deleted
        # item might not have been the only one), AND this is a real single-
        # line correction, not the whole delivery being deleted (that's a
        # bigger, deliberate "undo this entire delivery" action -- the
        # product/supplier relationship this delivery established shouldn't
        # be retroactively erased just because the paperwork got deleted).
        if (not whole_delivery_being_deleted and delivery is not None
                and movement_type == DeliveryAttributes.MOVEMENT_DELIVERY and delivery.supplier_id):
            other_deliveries_remain = DeliveryItems.objects.filter(
                delivery_item_id=instance.delivery_item_id,
                delivery__movement_type=DeliveryAttributes.MOVEMENT_DELIVERY,
                delivery__supplier_id=delivery.supplier_id,
            ).exclude(pk=instance.pk).exists()
            if not other_deliveries_remain:
                ProductSupplier.objects.filter(
                    product_id=instance.delivery_item_id,
                    supplier_id=delivery.supplier_id,
                    linked_from_delivery=True,
                ).delete()

        # Leaves a trace that this product WAS delivered here and the line
        # was later removed -- DeliveryItems itself is gone from the DB at
        # this point, so without this ProductHistoryView would show nothing
        # at all for it. `removed_by` comes from `_removed_by`, set by the
        # view right before formset.save() calls .delete() on this instance
        # (see delivery_edit) -- the signal itself has no access to
        # request.user. Skipped for write-off/scrap (see the class
        # docstring) and for a whole-delivery CASCADE delete -- that's a
        # bigger, deliberate action, not a line correction, and (this is
        # the part that was actually broken) DeliveryItemRemoval.product is
        # PROTECT, so writing one of these for every item in a deleted
        # delivery permanently blocks those products from ever being hard-
        # deleted again, for no behavioral benefit (nothing survives to
        # show that history against).
        if not whole_delivery_being_deleted and delivery is not None and movement_type == DeliveryAttributes.MOVEMENT_DELIVERY:
            DeliveryItemRemoval.objects.create(
                product_id=instance.delivery_item_id,
                supplier_id=delivery.supplier_id,
                delivery_quantity=instance.delivery_quantity,
                price_at_delivery=instance.price_at_delivery,
                original_delivery_time=delivery.time_of_delivery,
                removed_by=getattr(instance, '_removed_by', None),
            )

    if not whole_delivery_being_deleted:
        try:
            instance.delivery.recalculate_total()
        except DeliveryAttributes.DoesNotExist:
            pass


class DeliveryChangeLog(models.Model):
    """One row per change made through the Edit screen of a delivery /
    write-off / scrap -- a header field (document number, date, supplier,
    ...) or one item line (added, removed, or a field on it changed).
    Written by STORA/deliveries/change_log.py from delivery_edit, which
    compares the delivery before and after the save. Deliveries created
    before this table existed simply have no rows here -- their earlier
    edits were never recorded anywhere.

    `field_name` stores the model field's code, not a label -- the History
    page translates it at display time (DELIVERY_FIELD_LABELS), so the log
    reads correctly in both BG and EN."""

    ACTION_HEADER = 'HEADER'
    ACTION_ITEM_ADDED = 'ITEM_ADDED'
    ACTION_ITEM_REMOVED = 'ITEM_REMOVED'
    ACTION_ITEM_CHANGED = 'ITEM_CHANGED'
    ACTION_CHOICES = [
        (ACTION_HEADER, _('Document changed')),
        (ACTION_ITEM_ADDED, _('Line added')),
        (ACTION_ITEM_REMOVED, _('Line removed')),
        (ACTION_ITEM_CHANGED, _('Line changed')),
    ]

    delivery = models.ForeignKey(DeliveryAttributes, on_delete=models.CASCADE, related_name='change_log')
    changed_at = models.DateTimeField(auto_now_add=True)
    changed_by = models.ForeignKey(Employee, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name='delivery_changes')
    action = models.CharField(max_length=20, choices=ACTION_CHOICES)
    # Product name for a line change, empty for a header change.
    item_label = models.CharField(max_length=255, blank=True)
    field_name = models.CharField(max_length=50, blank=True)
    old_value = models.CharField(max_length=255, blank=True)
    new_value = models.CharField(max_length=255, blank=True)

    class Meta:
        ordering = ['-changed_at', '-pk']

    def __str__(self):
        return f'Delivery #{self.delivery_id} -- {self.action} {self.item_label} {self.field_name}'
