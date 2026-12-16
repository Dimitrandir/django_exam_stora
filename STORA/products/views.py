from datetime import timedelta
from decimal import Decimal, InvalidOperation

import logging
from zoneinfo import ZoneInfo

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required, permission_required
from django.contrib.auth.mixins import LoginRequiredMixin
from django.contrib.postgres.fields import ArrayField
from django.contrib.postgres.search import TrigramSimilarity
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import F, Func, JSONField, ProtectedError, Sum, TextField, Value
from django.db.models.functions import Cast, Coalesce
from django.forms.models import model_to_dict
from django.http import HttpResponseRedirect, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse, reverse_lazy
from django.utils import timezone
from django.utils.http import urlencode
from django.utils.translation import gettext as _
from django.views import View
from django.views.decorators.http import require_POST
from django.views.generic import CreateView, ListView, DetailView, UpdateView, DeleteView

from STORA.core.mixins import StaffPermissionRequiredMixin
from STORA.core.session_service import get_cashier_operation_state
from STORA.core.utils import dispatch_task, multi_token_icontains_q
from STORA.core.whats_new import whats_new_for_display
from STORA.deliveries.models import DeliveryAttributes, DeliveryItems, DeliveryItemRemoval
from STORA.revisions.models import RevisionAttributes, RevisionItems
from STORA.products.forms import (
    ProductForms, ProductInlineEditForm, CategoryForm, SuppliersForm, BarcodeFormSet, ProductSupplierFormSet,
    RecipeIngredientFormSet, ProductHistoryPeriodForm, TaxGroupForm, ProductAttributeForm,
)
from STORA.products.models import Product, Barcode, Category, Suppliers, TaxGroup, ProductAttribute
from STORA.pricelists.models import PriceList
from STORA.pricelists.services import resolve_prices
from STORA.sales.models import SaleAttributes, SaleItems
from STORA.sales.tasks import backfill_recipe_ingredient_stock

logger = logging.getLogger(__name__)


def flatten_product_attributes(product, attributes):
    """A product's own ProductAttribute values, flattened to
    `attribute_<id>` keys -- the one convention every Tabulator grid that
    shows a per-product attribute column uses (Products List here, and the
    Reports/Orders screens that import this). `attributes` is the full
    ProductAttribute list -- fetch it ONCE per page (ProductAttribute.
    objects.all(), outside whatever per-row loop builds the grid data) and
    pass the same list to every call, not a fresh query per row."""
    return {f'attribute_{a.pk}': product.attributes.get(str(a.pk), '') for a in attributes}


def get_used_internal_codes():
    """Every purely-numeric internal_code currently in use, as ints --
    internal_code is a free-text CharField, so non-numeric codes are just
    ignored for the "next free code" suggestion. Shared by
    get_free_internal_codes() below and product_create/edit.html's own
    live suggestion (see their JS) -- the client recomputes "next free
    after whatever's typed" on every keystroke from this same set,
    instead of asking the server again on every key."""
    return {
        int(code) for code in Product.objects.values_list('internal_code', flat=True)
        if code and code.isdigit()
    }


def get_free_internal_codes():
    """(first free, next free) internal_code numbers.
    first free = smallest unused number counting up from 1 (fills gaps).
    next free = one past the highest number in use (appends at the end)."""
    used = get_used_internal_codes()
    first_free = 1
    while first_free in used:
        first_free += 1
    next_free = max(used) + 1 if used else 1
    return first_free, next_free


class ProductListView(LoginRequiredMixin, StaffPermissionRequiredMixin, ListView):
    permission_required = 'products.view_product'
    model = Product
    template_name = 'products/products_list.html'
    context_object_name = 'products'

    #: how many barcode/supplier columns the grid shows -- a product can
    #: have more, but the grid needs a fixed number of columns; anything
    #: past this is still visible on the product's own detail page.
    GRID_SLOT_COUNT = 3

    def get_queryset(self):
        # Every product goes to the page regardless of Product.is_archived
        # -- hiding archived ones is a client-side Tabulator filter, tied
        # to whether the "Archived" column is shown (see products_list.html),
        # not a server-side/query-string toggle.
        return Product.objects.select_related('category', 'tax_group').prefetch_related(
            'barcode', 'product_suppliers__supplier'
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        products_data = []
        products_list = list(context['products'])
        price_list_matches = resolve_prices(products_list)
        # Fetched once, not per product -- one column per shop-defined
        # attribute (see ProductAttribute's own docstring), read-only here
        # for now (not wired into the "Enable Edit" inline-update flow).
        product_attributes = list(ProductAttribute.objects.all())
        for product in products_list:
            barcodes = list(product.barcode.all())
            suppliers = list(product.product_suppliers.all())
            price_list_match = price_list_matches.get(product.pk)
            # Computed server-side (like everything else in this row) rather
            # than as a Tabulator mutator -- a mutator would also re-run on
            # every edit COMMIT for this column, silently overwriting
            # whatever markup % the user just typed with the recomputed-
            # from-current-prices value before the edit could ever be saved.
            markup_percent = None
            if product.delivery_price:
                markup_percent = round(
                    (float(product.sell_price or 0) - float(product.delivery_price)) / float(product.delivery_price) * 100,
                    1,
                )
            row = {
                'id': product.pk,
                'internal_code': product.internal_code,
                'name': product.name,
                'category': product.category.name if product.category else '',
                'tax_group': product.tax_group.name if product.tax_group else '',
                'unit_type': product.unit_type,
                'is_recipe': product.is_recipe,
                'show_on_pos': product.show_on_pos,
                'is_archived': product.is_archived,
                'quantity': float(product.quantity),
                'sell_price': float(product.sell_price) if product.sell_price is not None else None,
                'delivery_price': float(product.delivery_price) if product.delivery_price is not None else None,
                'markup_percent': markup_percent,
                'view_url': reverse('product_details', kwargs={'pk': product.pk}),
                'price_list_name': price_list_match['rule'].price_list.name if price_list_match else '',
                'price_list_price': float(price_list_match['price']) if price_list_match else None,
                'price_list_url': (
                    reverse('price_list_detail', kwargs={'pk': price_list_match['rule'].price_list_id})
                    + f'?highlight={product.pk}'
                ) if price_list_match else '',
            }
            for i in range(self.GRID_SLOT_COUNT):
                row[f'barcode_{i + 1}'] = barcodes[i].code if i < len(barcodes) else ''
                row[f'supplier_{i + 1}'] = suppliers[i].supplier.name if i < len(suppliers) else ''
            row.update(flatten_product_attributes(product, product_attributes))
            products_data.append(row)

        context['products_data'] = products_data
        context['product_attributes'] = product_attributes
        # What the grid's "Enable Edit" mode needs per attribute column
        # (see products_list.html): a dropdown for a choices-restricted
        # one, a plain text editor otherwise.
        context['attribute_defs'] = [
            {'id': a.pk, 'name': a.name, 'choices': a.choices} for a in product_attributes
        ]
        # "Load into... > Price list" (bulk bar) -- only lists that are
        # still running or yet to start; adding products to an expired one
        # would change nothing at the till.
        if self.request.user.has_perm('pricelists.change_pricelist'):
            context['open_price_lists'] = PriceList.objects.filter(
                is_deleted=False, end_date__gte=timezone.localdate(),
            ).order_by('name')
        return context


class ProductInlineUpdateView(LoginRequiredMixin, StaffPermissionRequiredMixin, View):
    """Saves one cell edited in the Products grid's "Enable Edit" mode.
    Reuses ProductInlineEditForm so the same validation as the regular Edit
    page applies (unique name, positive price, etc.)."""

    permission_required = 'products.change_product'

    def post(self, request, pk):
        product = get_object_or_404(Product, pk=pk)
        field = request.POST.get('field')
        value = request.POST.get('value', '')

        # attribute_<id> columns (one per shop-defined ProductAttribute, see
        # ProductListView) aren't real Product fields -- the value lives
        # inside the Product.attributes JSON blob, so it can't go through
        # ProductInlineEditForm at all.
        if field and field.startswith('attribute_'):
            return self._update_attribute(request, product, field, value)

        if field not in ProductInlineEditForm.base_fields:
            return JsonResponse({'error': _('That field cannot be edited here.')}, status=400)

        data = model_to_dict(product, fields=list(ProductInlineEditForm.base_fields))

        if field == 'category':
            category = Category.objects.filter(name=value).first() if value else None
            if value and not category:
                return JsonResponse({'error': _('Unknown category.')}, status=400)
            data['category'] = category.pk if category else ''
        else:
            data[field] = value

        form = ProductInlineEditForm(data=data, instance=product)
        if not form.is_valid():
            first_error = next(iter(form.errors.values()))[0]
            return JsonResponse({'error': first_error}, status=400)

        # See ProductUpdateView -- lets the ProductChangeLog signal
        # attribute this change to whoever made it.
        form.instance._changed_by = request.user
        form.save()
        return JsonResponse({
            'name': product.name,
            'category': product.category.name if product.category else '',
            'sell_price': float(product.sell_price) if product.sell_price is not None else None,
            'delivery_price': float(product.delivery_price) if product.delivery_price is not None else None,
        })


    def _update_attribute(self, request, product, field, value):
        """Sets/clears one attribute in Product.attributes -- same rules as
        the product form's own attribute fields (ProductForms): a blank
        value removes the key entirely (not stored as ''), and an attribute
        with a predefined choices list only accepts one of them."""
        try:
            attribute = ProductAttribute.objects.get(pk=int(field[len('attribute_'):]))
        except (ValueError, ProductAttribute.DoesNotExist):
            return JsonResponse({'error': _('That field cannot be edited here.')}, status=400)

        value = value.strip()
        if value and attribute.choices and value not in attribute.choices:
            return JsonResponse({'error': _('Pick one of the allowed values for this attribute.')}, status=400)

        attributes = dict(product.attributes)
        if value:
            attributes[str(attribute.pk)] = value
        else:
            attributes.pop(str(attribute.pk), None)
        product.attributes = attributes
        product.save(update_fields=['attributes'])
        return JsonResponse({'value': value})


class ProductBarcodeInlineUpdateView(LoginRequiredMixin, StaffPermissionRequiredMixin, View):
    """Adds, edits, or clears one of a product's first GRID_SLOT_COUNT
    barcodes directly from the "Enable Edit" grid -- `slot` is the 1-based
    grid column position (Barcode 1/2/3), matched against the list of
    Barcode rows ordered the same way ProductListView already builds
    barcode_1/2/3 (by position, id), not against Barcode.position's raw
    value. A brand-new barcode can only be added in the next free slot
    (can't skip "Barcode 1" and type straight into "Barcode 2") -- otherwise
    it would land at a lower position than the empty slot before it, and
    the NEXT page load would show it under the wrong column entirely (the
    grid's columns are just list-index based, same as ProductListView).
    Clearing a slot's value deletes that Barcode outright, same as removing
    a row in the full product-edit page's own formset. Returns the
    product's full current barcode_1/2/3 set (not just the one slot
    touched) so the grid can re-sync every slot in one go -- deleting the
    middle one of three shifts the rest up by one, same as a reload would
    show, and trying to track that shift purely client-side would just be
    re-deriving what the server already knows."""

    permission_required = 'products.change_product'

    def post(self, request, pk):
        product = get_object_or_404(Product, pk=pk)
        try:
            slot = int(request.POST.get('slot', ''))
        except (TypeError, ValueError):
            return JsonResponse({'error': _('Invalid barcode slot.')}, status=400)
        if slot < 1 or slot > ProductListView.GRID_SLOT_COUNT:
            return JsonResponse({'error': _('Invalid barcode slot.')}, status=400)

        value = request.POST.get('value', '').strip()
        barcodes = list(product.barcode.all())

        if slot <= len(barcodes):
            barcode = barcodes[slot - 1]
            if not value:
                barcode.delete()
            else:
                barcode.code = value
                try:
                    barcode.full_clean()
                except ValidationError as exc:
                    return JsonResponse({'error': ' '.join(exc.messages)}, status=400)
                barcode.save()
        elif value:
            if slot != len(barcodes) + 1:
                return JsonResponse({'error': _('Fill in the earlier barcode slot first.')}, status=400)
            barcode = Barcode(product=product, position=slot, code=value)
            try:
                barcode.full_clean()
            except ValidationError as exc:
                return JsonResponse({'error': ' '.join(exc.messages)}, status=400)
            barcode.save()
        # else: slot was already empty and the submitted value is blank too -- nothing to do.

        barcodes = list(product.barcode.all())
        result = {}
        for i in range(ProductListView.GRID_SLOT_COUNT):
            result[f'barcode_{i + 1}'] = barcodes[i].code if i < len(barcodes) else ''
        return JsonResponse(result)


class ProductBulkActionView(LoginRequiredMixin, View):
    """Applies one action to a batch of products selected via the checkbox
    column in the Products grid. Each action checks its own permission
    (change vs. delete) since a single static `permission_required` can't
    express "change_product for these two, delete_product for that one")."""

    def post(self, request):
        action = request.POST.get('action')
        ids = request.POST.getlist('ids')

        if not ids:
            return JsonResponse({'error': _('No products selected.')}, status=400)

        products = Product.objects.filter(pk__in=ids)

        if action == 'set_category':
            if not request.user.has_perm('products.change_product'):
                return JsonResponse({'error': _('You do not have permission to do this.')}, status=403)
            value = request.POST.get('value', '')
            category = None
            if value:
                category = Category.objects.filter(name=value).first()
                if not category:
                    return JsonResponse({'error': _('Unknown category.')}, status=400)
            updated = products.update(category=category)
            return JsonResponse({'updated': updated})

        if action == 'set_sell_price':
            if not request.user.has_perm('products.change_product'):
                return JsonResponse({'error': _('You do not have permission to do this.')}, status=403)
            value = request.POST.get('value', '')
            try:
                price = Decimal(value)
            except (InvalidOperation, ValueError):
                return JsonResponse({'error': _('Enter a valid price.')}, status=400)
            if price < Decimal('0.01'):
                return JsonResponse({'error': _('Price must be at least 0.01.')}, status=400)
            updated = products.update(sell_price=price)
            return JsonResponse({'updated': updated})

        if action == 'set_attribute':
            if not request.user.has_perm('products.change_product'):
                return JsonResponse({'error': _('You do not have permission to do this.')}, status=403)
            try:
                attribute = ProductAttribute.objects.get(pk=int(request.POST.get('attribute', '')))
            except (ValueError, ProductAttribute.DoesNotExist):
                return JsonResponse({'error': _('Unknown attribute.')}, status=400)
            value = request.POST.get('value', '').strip()
            if value and attribute.choices and value not in attribute.choices:
                return JsonResponse({'error': _('Pick one of the allowed values for this attribute.')}, status=400)
            key = str(attribute.pk)
            # One UPDATE for the whole batch, touching ONLY this attribute's
            # key inside the Product.attributes JSON blob (every other
            # attribute on each product is left exactly as it was) --
            # jsonb_set to write it, the jsonb "-" operator to remove it
            # (a blank value clears it, same as the product form/inline
            # edit: the key is dropped, not stored as ''). Like the other
            # bulk actions this bypasses model signals; attributes aren't in
            # ProductChangeLog's tracked fields anyway.
            if value:
                new_attributes = Func(
                    F('attributes'), Value([key], output_field=ArrayField(TextField())),
                    Value(value, output_field=JSONField()), function='jsonb_set',
                    output_field=JSONField(),
                )
            else:
                new_attributes = Func(
                    F('attributes'), Cast(Value(key), TextField()),
                    arg_joiner=' - ', template='(%(expressions)s)', output_field=JSONField(),
                )
            updated = products.update(attributes=new_attributes)
            return JsonResponse({'updated': updated})

        if action == 'delete':
            if not request.user.has_perm('products.delete_product'):
                return JsonResponse({'error': _('You do not have permission to do this.')}, status=403)
            # Delete one at a time -- a single protected product in a bulk
            # QuerySet.delete() would abort the whole batch and leave
            # nothing deleted, even the unprotected ones. A product blocked
            # by history (ProtectedError) gets archived instead of just
            # refused -- same "Archive instead" fallback as the single-
            # product ProductDeleteView, just automatic here since there's
            # no confirmation page to offer the choice on for a whole batch.
            deleted, archived = 0, []
            for product in products:
                try:
                    product.delete()
                    deleted += 1
                except ProtectedError:
                    product.is_archived = True
                    product.save(update_fields=['is_archived'])
                    archived.append(product.name)
            response = {'deleted': deleted, 'archived': len(archived)}
            if archived:
                response['message'] = (
                    _('Archived instead (has sale/delivery history): ') + ', '.join(archived)
                )
            return JsonResponse(response)

        return JsonResponse({'error': _('Unknown action.')}, status=400)


class ProductDetailView(LoginRequiredMixin, StaffPermissionRequiredMixin, DetailView):
    permission_required = 'products.view_product'
    model = Product
    template_name = 'products/products_details.html'
    context_object_name = 'product'

    RECENT_EVENTS_LIMIT = 5

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        product = self.object

        if product.tax_group:
            divisor = Decimal('1') + product.tax_group.rate / Decimal('100')
            if product.delivery_price is not None:
                context['delivery_price_without_vat'] = (product.delivery_price / divisor).quantize(Decimal('0.01'))
            if product.sell_price is not None:
                context['sell_price_without_vat'] = (product.sell_price / divisor).quantize(Decimal('0.01'))

        # Falsy check on purpose -- also skips a zero delivery_price (never
        # entered yet), which would otherwise divide by zero.
        if product.delivery_price and product.sell_price is not None:
            context['markup_percent'] = (
                (product.sell_price - product.delivery_price) / product.delivery_price * Decimal('100')
            ).quantize(Decimal('0.1'))

        recent_sales = [
            {'date': item.sale.time_of_sale, 'event_type': 'Sale', 'quantity_change': -item.sale_quantity}
            for item in SaleItems.objects.filter(sale_item=product)
                .select_related('sale').order_by('-sale__time_of_sale')[:self.RECENT_EVENTS_LIMIT]
        ]
        recent_deliveries = [
            {'date': item.delivery.time_of_delivery, 'event_type': 'Delivery', 'quantity_change': item.delivery_quantity}
            for item in DeliveryItems.objects.filter(delivery_item=product)
                .select_related('delivery').order_by('-delivery__time_of_delivery')[:self.RECENT_EVENTS_LIMIT]
        ]
        context['recent_events'] = sorted(
            recent_sales + recent_deliveries, key=lambda event: event['date'], reverse=True
        )[:self.RECENT_EVENTS_LIMIT]
        return context


class ProductHistoryView(LoginRequiredMixin, StaffPermissionRequiredMixin, DetailView):
    """Timeline of everything that moved this product's stock (sales and
    deliveries) within a chosen date range, newest first."""

    permission_required = 'products.view_product'
    model = Product
    template_name = 'products/product_history.html'
    context_object_name = 'product'

    def get_default_period(self):
        end_date = timezone.localdate()
        start_date = end_date - timedelta(days=30)
        return start_date, end_date

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        product = self.object

        default_start, default_end = self.get_default_period()
        form = ProductHistoryPeriodForm(
            self.request.GET or None,
            initial={'start_date': default_start, 'end_date': default_end},
        )

        if form.is_valid():
            start_date = form.cleaned_data['start_date']
            end_date = form.cleaned_data['end_date']
        else:
            start_date, end_date = default_start, default_end

        sales = SaleItems.objects.filter(
            sale_item=product,
            sale__time_of_sale__date__range=(start_date, end_date),
        ).select_related('sale', 'sale__cashier')

        deliveries = DeliveryItems.objects.filter(
            delivery_item=product,
            delivery__time_of_delivery__date__range=(start_date, end_date),
        ).select_related('delivery', 'delivery__supplier')

        # Only completed revisions, and only where the count actually
        # changed something -- a product that matched its system quantity
        # exactly didn't move stock, so it has nothing to show here (this
        # view's whole point is "everything that moved this product's
        # stock"). Revisions don't show up in the Stock Movements report
        # (see CLAUDE.md -- a single revision can both increase and
        # decrease different products, which that report's one-sign-per-
        # document model can't represent), so this is the only place a
        # revision's effect on THIS product is visible.
        revisions = RevisionItems.objects.filter(
            product=product,
            revision__status=RevisionAttributes.STATUS_COMPLETED,
            revision__completed_at__date__range=(start_date, end_date),
        ).annotate(
            # What Complete really changed (see RevisionItems.quantity_before_complete);
            # older revisions fall back to the start-of-count snapshot.
            applied_change=F('found_quantity') - Coalesce('quantity_before_complete', 'system_quantity_at_start'),
        ).exclude(applied_change=0).select_related(
            'revision', 'revision__completed_by'
        )

        # A product removed from a delivery (product swapped, or the line
        # deleted outright) leaves no DeliveryItems row behind at all --
        # this is the only record it ever happened. Filtered/dated by when
        # the delivery itself occurred (original_delivery_time), matching
        # every other event type here, not by when someone noticed and
        # removed it.
        removals = DeliveryItemRemoval.objects.filter(
            product=product,
            original_delivery_time__date__range=(start_date, end_date),
        ).select_related('supplier', 'removed_by')

        # Each row links to the operation behind it (sale / delivery /
        # revision) -- only when the user may open that page, otherwise the
        # click would just land on a 403.
        user = self.request.user
        can_view_sale = user.has_perm('sales.view_saleattributes')
        can_view_delivery = user.has_perm('deliveries.view_deliveryattributes')
        can_view_revision = user.has_perm('revisions.view_revisionattributes')

        events = [
            {
                'date': item.sale.time_of_sale,
                'url': reverse('sale_details', args=[item.sale_id]) if can_view_sale else '',
                'event_type': 'Sale',
                'quantity_change': -item.sale_quantity,
                'unit_price': item.price_at_sale,
                'supplier': None,
                'cashier': item.sale.cashier,
            }
            for item in sales
        ] + [
            {
                'date': item.delivery.time_of_delivery,
                'url': reverse('delivery_details', args=[item.delivery_id]) if can_view_delivery else '',
                # `delivery_quantity` is always stored positive (the clerk
                # never types a negative number, see DeliveryItems.save())
                # -- write-off/scrap rows need both their label and their
                # sign flipped here, or they'd show up as a positive
                # "Delivery" that increased stock when they actually
                # decreased it.
                'event_type': (
                    'Delivery' if item.delivery.movement_type == DeliveryAttributes.MOVEMENT_DELIVERY
                    else item.delivery.get_movement_type_display()
                ),
                'quantity_change': (
                    -item.delivery_quantity
                    if item.delivery.movement_type in DeliveryAttributes.OUTGOING_MOVEMENT_TYPES
                    else item.delivery_quantity
                ),
                'unit_price': item.price_at_delivery,
                'supplier': item.delivery.supplier,
                'cashier': None,
            }
            for item in deliveries
        ] + [
            {
                'date': item.revision.completed_at,
                'url': reverse('revision_view', args=[item.revision_id]) if can_view_revision else '',
                'event_type': 'Revised',
                'quantity_change': item.applied_change,
                'unit_price': item.price_at_revision,
                'supplier': None,
                'cashier': item.revision.completed_by,
            }
            for item in revisions
        ] + [
            {
                'date': item.original_delivery_time,
                'event_type': 'Delivery (removed)',
                # The removal record doesn't keep which delivery it came
                # from, so there is nothing to link to.
                'url': '',
                # Shows the amount that WAS delivered, not its current
                # (zero) net effect -- the point of this row is "this
                # happened, then got undone", not "nothing happened".
                'quantity_change': item.delivery_quantity,
                'unit_price': item.price_at_delivery,
                'supplier': item.supplier,
                'cashier': item.removed_by,
            }
            for item in removals
        ]
        events.sort(key=lambda event: event['date'], reverse=True)

        context['form'] = form
        context['start_date'] = start_date
        context['end_date'] = end_date
        context['events'] = events
        context['events_data'] = [
            {
                'date': event['date'].strftime('%Y-%m-%d %H:%M'),
                'event_type': event['event_type'],
                'quantity_change': float(event['quantity_change']),
                'unit_price': float(event['unit_price']) if event['unit_price'] is not None else None,
                'supplier': str(event['supplier']) if event['supplier'] else '',
                'cashier': str(event['cashier']) if event['cashier'] else '',
                'view_url': event['url'],
            }
            for event in events
        ]

        changes = product.change_log.filter(
            changed_at__date__range=(start_date, end_date)
        ).select_related('changed_by')
        context['changes_data'] = [
            {
                'date': change.changed_at.strftime('%Y-%m-%d %H:%M'),
                'field_name': change.field_name,
                'old_value': change.old_value,
                'new_value': change.new_value,
                'changed_by': str(change.changed_by) if change.changed_by else '',
            }
            for change in changes
        ]
        return context


class IngredientSearchView(LoginRequiredMixin, StaffPermissionRequiredMixin, View):
    """Backs the recipe-ingredient picker on the product create/edit pages
    (see `_recipe_formset.html`). A plain `<select>` with the full product
    catalog as `<option>`s doesn't scale once there are thousands of
    products, so instead of rendering that queryset into the page, the JS
    calls this endpoint on every keystroke (debounced) and only ever gets
    back a handful of matches -- same trigram-search approach as the navbar
    search (`GlobalSearchView`), scoped down to candidate ingredients."""

    permission_required = 'products.view_product'
    RESULTS_LIMIT = 30

    def get(self, request):
        query = request.GET.get('q', '').strip()
        category_id = request.GET.get('category', '').strip()

        # A recipe can't contain another recipe -- same rule as
        # RecipeIngredientForm's queryset.
        products = Product.objects.filter(is_recipe=False)
        if category_id:
            products = products.filter(category_id=category_id)

        if query:
            products = (
                products
                .filter(multi_token_icontains_q(query, ['name', 'internal_code']))
                .annotate(similarity=TrigramSimilarity('name', query))
                .order_by('-similarity', 'name')
            )
        else:
            products = products.order_by('name')

        products = products.select_related('category')[:self.RESULTS_LIMIT]

        return JsonResponse({'results': [
            {
                'id': product.pk,
                'name': product.name,
                'internal_code': product.internal_code,
                'category': product.category.name if product.category else '',
                'unit_type': product.unit_type,
                'delivery_price': float(product.delivery_price) if product.delivery_price is not None else 0,
                # Not used by the recipe-ingredient picker this endpoint was
                # built for, but the Orders "+ Add product" picker (orders/
                # _order_items_table.html) needs it for its In Stock column.
                'quantity': float(product.quantity),
            }
            for product in products
        ]})


class SupplierSearchView(LoginRequiredMixin, StaffPermissionRequiredMixin, View):
    """Backs the searchable supplier picker on the delivery create/edit
    pages -- same reasoning as IngredientSearchView: a plain `<select>` with
    every supplier as an `<option>` doesn't scale, so the JS queries this
    endpoint instead of rendering the full queryset into the page."""

    permission_required = 'products.view_suppliers'
    RESULTS_LIMIT = 30

    def get(self, request):
        query = request.GET.get('q', '').strip()
        suppliers = Suppliers.objects.all()

        if query:
            suppliers = (
                suppliers
                .filter(multi_token_icontains_q(query, ['name', 'bulstat']))
                .annotate(similarity=TrigramSimilarity('name', query))
                .order_by('-similarity', 'name')
            )
        else:
            suppliers = suppliers.order_by('name')

        suppliers = suppliers[:self.RESULTS_LIMIT]

        return JsonResponse({'results': [
            {'id': supplier.pk, 'name': supplier.name, 'bulstat': supplier.bulstat}
            for supplier in suppliers
        ]})


class CategorySearchView(LoginRequiredMixin, StaffPermissionRequiredMixin, View):
    """Backs the searchable category picker on the product create/edit
    pages -- same reasoning as SupplierSearchView/IngredientSearchView, and
    reuses the GinIndex already on Category.name (see core.utils
    multi_token_icontains_q). Category.name is unique, so the result name
    alone is enough to tell categories apart -- no need to also show the
    parent for disambiguation."""

    permission_required = 'products.view_category'
    RESULTS_LIMIT = 30

    def get(self, request):
        query = request.GET.get('q', '').strip()
        categories = Category.objects.all()

        # Used by the "Parent Category" picker on the category form itself
        # -- a category can't be its own parent or a descendant's, the same
        # cycle-prevention CategoryForm's <select> queryset already
        # enforces server-side (see CategoryUpdateView.excluded_category_ids).
        exclude_ids = [v for v in request.GET.get('exclude', '').split(',') if v]
        if exclude_ids:
            categories = categories.exclude(pk__in=exclude_ids)

        if query:
            categories = (
                categories
                .filter(multi_token_icontains_q(query, ['name']))
                .annotate(similarity=TrigramSimilarity('name', query))
                .order_by('-similarity', 'name')
            )
        else:
            categories = categories.order_by('name')

        categories = categories[:self.RESULTS_LIMIT]

        return JsonResponse({'results': [
            {'id': category.pk, 'name': category.name}
            for category in categories
        ]})


class CategoryTreeView(LoginRequiredMixin, StaffPermissionRequiredMixin, View):
    """Backs the "Choose a category" tree modal (see static/js/category-
    tree-picker.js) -- an alternative to typing in the search box above,
    for when it's easier to browse the hierarchy than to know the name
    up front. Unlike CategorySearchView, this always returns EVERY
    category (no query, no RESULTS_LIMIT) -- the client needs the whole
    set to build the tree, and the category count in this app is small
    enough (single digits to low dozens) that this is one cheap request,
    not a scalability concern the way a full product/supplier dump would
    be."""

    permission_required = 'products.view_category'

    def get(self, request):
        categories = Category.objects.order_by('name')
        return JsonResponse({'results': [
            {'id': category.pk, 'name': category.name, 'parent_id': category.parent_id}
            for category in categories
        ]})


class ProductCreateView(LoginRequiredMixin, StaffPermissionRequiredMixin, CreateView):
    permission_required = 'products.add_product'
    model = Product
    form_class = ProductForms
    template_name = 'products/product_create.html'
    success_url = reverse_lazy('product_list')

    def get_initial(self):
        # "Save and New" (see form_valid) redirects back here with these in
        # the query string, so the next product in the same batch doesn't
        # need them re-picked by hand. name included for the same reason --
        # a batch of similar products (different sizes/flavors of the same
        # base item) usually share most of the name, so starting from the
        # last one typed beats retyping it from scratch -- the "x" button
        # on the field (see get_form) clears it in one tap when the next
        # product's name has nothing in common with it.
        initial = super().get_initial()
        if 'category' in self.request.GET:
            initial['category'] = self.request.GET['category']
        if 'tax_group' in self.request.GET:
            initial['tax_group'] = self.request.GET['tax_group']
        if 'name' in self.request.GET:
            initial['name'] = self.request.GET['name']
        return initial

    def get_form(self, form_class=None):
        form = super().get_form(form_class)
        # Only this view overrides get_form -- ProductUpdateView (edit)
        # shares ProductForms but not this method, so the Name field there
        # is unaffected. Paired with the name carrying over through "Save
        # and New" above; see static/js/search-clear.js for what this
        # class wires up.
        form.fields['name'].widget.attrs['class'] = 'clearable-input'
        return form

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        if self.request.POST:
            context['barcode_formset'] = BarcodeFormSet(self.request.POST)
            context['supplier_formset'] = ProductSupplierFormSet(self.request.POST, prefix='supplier')
            context['recipe_formset'] = RecipeIngredientFormSet(self.request.POST, prefix='recipe')
        else:
            context['barcode_formset'] = BarcodeFormSet()
            context['supplier_formset'] = ProductSupplierFormSet(prefix='supplier')
            context['recipe_formset'] = RecipeIngredientFormSet(prefix='recipe')
        context['used_internal_codes'] = sorted(get_used_internal_codes())
        context['tax_group_rates'] = {str(tg.pk): str(tg.rate) for tg in TaxGroup.objects.all()}
        return context

    def form_valid(self, form):
        context = self.get_context_data()
        barcode_formset = context['barcode_formset']
        supplier_formset = context['supplier_formset']
        recipe_formset = context['recipe_formset']

        if not barcode_formset.is_valid() or not supplier_formset.is_valid() or not recipe_formset.is_valid():
            return self.render_to_response(context)

        # Read by ProductChangeLog's post_save signal (models.py) so the
        # creation log entries it writes know who created the product --
        # same pattern as ProductUpdateView above.
        form.instance._changed_by = self.request.user
        try:
            # 4 separate saves in sequence -- without atomic(), a crash
            # partway through (say, the recipe formset) would leave a
            # half-saved product (with barcodes/suppliers but no recipe)
            # sitting in the database instead of nothing at all.
            with transaction.atomic():
                self.object = form.save()
                barcode_formset.instance = self.object
                barcode_formset.save()
                supplier_formset.instance = self.object
                supplier_formset.save()
                recipe_formset.instance = self.object
                recipe_formset.save()
                self.object.recalculate_ingredient_cost()
        except Exception:
            logger.exception('Unexpected error saving new product')
            messages.error(self.request, _(
                'Saving failed due to an unexpected error. Nothing was lost -- '
                'your entered data is still below. Please try again, or contact '
                'the administrator if it keeps happening.'
            ))
            return self.render_to_response(context)
        # A brand new product can't have prior sales, so there's nothing to
        # backfill -- but harmless/idempotent to call regardless (matches
        # ProductUpdateView, keeps the "just defined a recipe" path in one
        # place conceptually).
        if self.object.is_recipe and self.object.ingredients_backfilled_at is None:
            dispatch_task(backfill_recipe_ingredient_stock, self.object.pk)

        if 'save_and_new' in self.request.POST:
            # Category/Tax Group/Name carry over via the query string (read
            # back in get_initial) -- handy when adding a batch of products
            # from the same delivery/category one after another, or a run
            # of near-identical products (sizes/flavors of the same item)
            # where retyping almost the same name each time is pure friction.
            params = {'name': self.object.name}
            if self.object.category_id:
                params['category'] = self.object.category_id
            if self.object.tax_group_id:
                params['tax_group'] = self.object.tax_group_id
            url = reverse('product_create')
            if params:
                url += '?' + urlencode(params)
            return HttpResponseRedirect(url)

        return super().form_valid(form)


class ProductUpdateView(LoginRequiredMixin, StaffPermissionRequiredMixin, UpdateView):
    permission_required = 'products.change_product'
    model = Product
    form_class = ProductForms
    template_name = 'products/product_edit.html'
    context_object_name = 'product'
    success_url = reverse_lazy('product_list')

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        if self.request.POST:
            context['barcode_formset'] = BarcodeFormSet(self.request.POST, instance=self.object)
            context['supplier_formset'] = ProductSupplierFormSet(
                self.request.POST, instance=self.object, prefix='supplier'
            )
            context['recipe_formset'] = RecipeIngredientFormSet(
                self.request.POST, instance=self.object, prefix='recipe'
            )
        else:
            context['barcode_formset'] = BarcodeFormSet(instance=self.object)
            context['supplier_formset'] = ProductSupplierFormSet(instance=self.object, prefix='supplier')
            context['recipe_formset'] = RecipeIngredientFormSet(instance=self.object, prefix='recipe')
        context['used_internal_codes'] = sorted(get_used_internal_codes())
        context['tax_group_rates'] = {str(tg.pk): str(tg.rate) for tg in TaxGroup.objects.all()}
        return context

    def form_valid(self, form):
        context = self.get_context_data()
        barcode_formset = context['barcode_formset']
        supplier_formset = context['supplier_formset']
        recipe_formset = context['recipe_formset']

        if not barcode_formset.is_valid() or not supplier_formset.is_valid() or not recipe_formset.is_valid():
            return self.render_to_response(context)

        # Read by the post_save signal in models.py (ProductChangeLog) so
        # each logged field change is attributed to whoever made it -- the
        # signal itself has no access to the request/user.
        form.instance._changed_by = self.request.user

        try:
            # Same reasoning as ProductCreateView.form_valid -- 4 separate
            # saves, wrapped together so a crash partway through can't
            # leave this product half-updated.
            with transaction.atomic():
                self.object = form.save()
                barcode_formset.instance = self.object
                barcode_formset.save()
                supplier_formset.instance = self.object
                supplier_formset.save()
                recipe_formset.instance = self.object
                recipe_formset.save()
                self.object.recalculate_ingredient_cost()
        except Exception:
            logger.exception('Unexpected error saving edited product #%s', self.object.pk)
            messages.error(self.request, _(
                'Saving failed due to an unexpected error. Nothing was lost -- '
                'your entered data is still below. Please try again, or contact '
                'the administrator if it keeps happening.'
            ))
            return self.render_to_response(context)

        # First time this product becomes a recipe (or was already one but
        # never backfilled): catch up ingredient stock for all its past
        # sales, in the background so saving the form doesn't wait on it.
        if self.object.is_recipe and self.object.ingredients_backfilled_at is None:
            dispatch_task(backfill_recipe_ingredient_stock, self.object.pk)

        return super().form_valid(form)


class ProductDeleteView(LoginRequiredMixin, StaffPermissionRequiredMixin, DeleteView):
    permission_required = 'products.delete_product'
    model = Product
    template_name = 'products/product_confirm_delete.html'
    success_url = reverse_lazy('product_list')

    def form_valid(self, form):
        try:
            self.object.delete()
        except ProtectedError:
            context = self.get_context_data(
                protected_error=_(
                    "Cannot delete this product -- it has delivery or sale "
                    "history linked to it. Archive it instead to hide it "
                    "from the Products list without losing that history."
                )
            )
            return self.render_to_response(context)
        return HttpResponseRedirect(self.get_success_url())


@login_required
@permission_required('products.change_product', raise_exception=True)
@require_POST
def product_archive(request, pk):
    """Hides a product from the everyday Products list (Product.is_archived)
    without touching anything it's linked to -- offered as the alternative
    on ProductDeleteView's own page when a hard delete is blocked by
    ProtectedError (delivery/sale/recipe history). Reversible via the same
    grid toggle used for show_on_pos, with ?show_archived=1 to find it
    again -- not a one-way action like PriceList's is_deleted."""
    product = get_object_or_404(Product, pk=pk)
    product.is_archived = True
    product.save(update_fields=['is_archived'])
    return redirect('product_list')


class CategoryListView(LoginRequiredMixin, StaffPermissionRequiredMixin, ListView):
    permission_required = 'products.view_category'
    model = Category
    template_name = 'products/category_list.html'
    context_object_name = 'categories'

    def get_queryset(self):
        return super().get_queryset().select_related('parent')

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        # Serialized the same way ProductListView feeds its own Tabulator
        # grid (plain dicts, urls precomputed) -- Edit is gated by a single
        # permission check for the whole list (not per-row, there's no
        # per-object rule here), so it's simplest to compute it once and
        # let an empty edit_url just hide/disable the link client-side,
        # mirroring how the old template's {% if perms... %} worked around
        # each link. Delete has no per-row url anymore -- the bulk bar
        # deletes by id (see CategoryBulkDeleteView), same as the Products
        # grid's own bulk delete.
        can_edit = self.request.user.has_perm('products.change_category')
        can_delete = self.request.user.has_perm('products.delete_category')

        # Nested (not flat) -- each node carries its own subcategories under
        # `_children`, Tabulator's own dataTree child-field convention (see
        # category_list.html) -- an expand/collapse tree instead of a flat
        # table with a "Parent" text column, same hierarchy the POS category
        # panel/the "Browse" picker already show, just rendered as rows here
        # instead of folders/an indented list. Parent stays as its own
        # column too (direct parent name) -- still useful at a glance once a
        # tree goes several levels deep, where the nesting alone only shows
        # position, not the name without expanding upward.
        by_parent_id = {}
        for category in context['categories']:
            by_parent_id.setdefault(category.parent_id, []).append(category)
        for siblings in by_parent_id.values():
            siblings.sort(key=lambda c: c.name or '')

        def serialize(category):
            node = {
                'id': category.pk,
                'name': category.name,
                'parent': category.parent.name if category.parent else '',
                'description': category.description,
                'show_on_pos': category.show_on_pos,
                'edit_url': reverse('category_edit', kwargs={'pk': category.pk}) if can_edit else '',
            }
            children = by_parent_id.get(category.pk)
            if children:
                node['_children'] = [serialize(child) for child in children]
            return node

        context['categories_data'] = [serialize(category) for category in by_parent_id.get(None, [])]
        context['can_edit_category'] = can_edit
        context['can_delete_category'] = can_delete
        return context


class CategoryBulkDeleteView(LoginRequiredMixin, StaffPermissionRequiredMixin, View):
    """Deletes every category selected via the Categories List's checkbox
    column + bulk bar. Mirrors ProductBulkActionView's own `delete` action:
    one-by-one in a loop, not queryset.delete() -- a ProtectedError on one
    category can't cancel deletion of the rest of the same batch. The old
    single-object CategoryDeleteView/confirm page stays as-is (still a
    valid direct URL), this is just what the list's own bulk bar posts to
    now instead of navigating there one category at a time."""

    permission_required = 'products.delete_category'

    def post(self, request):
        ids = request.POST.getlist('ids')
        if not ids:
            return JsonResponse({'error': _('No categories selected.')}, status=400)

        deleted = 0
        for category in Category.objects.filter(pk__in=ids):
            category.delete()
            deleted += 1
        return JsonResponse({'deleted': deleted})


class CategoryTogglePosView(LoginRequiredMixin, StaffPermissionRequiredMixin, View):
    """Backs the "Show on POS" toggle column on the Categories Tabulator
    grid -- a quick, low-stakes one-field flip (same idea as the Products
    grid's own show_on_pos toggle), not the full inline-edit machinery."""

    permission_required = 'products.change_category'

    def post(self, request, pk):
        category = get_object_or_404(Category, pk=pk)
        category.show_on_pos = request.POST.get('value') == 'true'
        category.save(update_fields=['show_on_pos'])
        return JsonResponse({'show_on_pos': category.show_on_pos})


class CategoryCreateView(LoginRequiredMixin, StaffPermissionRequiredMixin, CreateView):
    permission_required = 'products.add_category'
    model = Category
    form_class = CategoryForm
    template_name = 'products/category_form.html'
    success_url = reverse_lazy('category_list')

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        # Nothing to exclude yet for a brand-new category -- there's no
        # instance/descendants to form a cycle with. See CategoryUpdateView
        # for the real exclusion list.
        context['excluded_category_ids'] = []
        return context

    def form_valid(self, form):
        response = super().form_valid(form)
        # "+ New category" on the product form opens this in a popup window
        # (?popup=1) so the in-progress product form isn't lost -- closing
        # the popup instead of redirecting it to the categories list is what
        # lets the opener pick up the new category without a full reload.
        if self.request.GET.get('popup'):
            return render(self.request, 'products/_popup_close.html', {
                'created_id': self.object.pk,
                'created_name': self.object.name,
                'message_type': 'category-created',
            })
        return response


class CategoryUpdateView(LoginRequiredMixin, StaffPermissionRequiredMixin, UpdateView):
    permission_required = 'products.change_category'
    model = Category
    form_class = CategoryForm
    template_name = 'products/category_form.html'
    context_object_name = 'category'
    success_url = reverse_lazy('category_list')

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        # Same cycle-prevention set CategoryForm already restricts the
        # `parent` <select>'s queryset to (self + every descendant) --
        # exposed here too so the search box/tree picker's JS can leave
        # the same categories out client-side, instead of only catching an
        # invalid pick server-side after a round trip.
        context['excluded_category_ids'] = [self.object.pk] + self.object.get_descendant_ids()
        return context


class CategoryDeleteView(LoginRequiredMixin, StaffPermissionRequiredMixin, DeleteView):
    permission_required = 'products.delete_category'
    model = Category
    template_name = 'products/category_confirm_delete.html'
    success_url = reverse_lazy('category_list')


class TaxGroupListView(LoginRequiredMixin, StaffPermissionRequiredMixin, ListView):
    permission_required = 'products.view_taxgroup'
    model = TaxGroup
    template_name = 'products/tax_group_list.html'
    context_object_name = 'tax_groups'


class TaxGroupCreateView(LoginRequiredMixin, StaffPermissionRequiredMixin, CreateView):
    permission_required = 'products.add_taxgroup'
    model = TaxGroup
    form_class = TaxGroupForm
    template_name = 'products/tax_group_form.html'
    success_url = reverse_lazy('tax_group_list')

    def form_valid(self, form):
        response = super().form_valid(form)
        # Same popup pattern as CategoryCreateView/SupplierCreateView.
        if self.request.GET.get('popup'):
            return render(self.request, 'products/_popup_close.html', {
                'created_id': self.object.pk,
                'created_name': str(self.object),
                'created_rate': self.object.rate,
                'message_type': 'tax-group-created',
            })
        return response


class TaxGroupUpdateView(LoginRequiredMixin, StaffPermissionRequiredMixin, UpdateView):
    permission_required = 'products.change_taxgroup'
    model = TaxGroup
    form_class = TaxGroupForm
    template_name = 'products/tax_group_form.html'
    context_object_name = 'tax_group'
    success_url = reverse_lazy('tax_group_list')


class TaxGroupDeleteView(LoginRequiredMixin, StaffPermissionRequiredMixin, DeleteView):
    permission_required = 'products.delete_taxgroup'
    model = TaxGroup
    template_name = 'products/tax_group_confirm_delete.html'
    success_url = reverse_lazy('tax_group_list')


class ProductAttributeListView(LoginRequiredMixin, StaffPermissionRequiredMixin, ListView):
    permission_required = 'products.view_productattribute'
    model = ProductAttribute
    template_name = 'products/product_attribute_list.html'
    context_object_name = 'product_attributes'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        can_edit = self.request.user.has_perm('products.change_productattribute')
        context['product_attributes_data'] = [
            {
                'id': attribute.pk,
                'name': attribute.name,
                # "Free text" is already translated via Django's own
                # NON_FIELD choices-empty convention elsewhere -- simplest
                # here to just use the same literal the old plain-table
                # version showed, now serialized server-side instead of in
                # the template, since this row feeds Tabulator as JSON.
                'choices_display': ', '.join(attribute.choices) if attribute.choices else _('Free text'),
                'edit_url': reverse('product_attribute_edit', kwargs={'pk': attribute.pk}) if can_edit else '',
            }
            for attribute in context['product_attributes']
        ]
        return context


class ProductAttributeCreateView(LoginRequiredMixin, StaffPermissionRequiredMixin, CreateView):
    permission_required = 'products.add_productattribute'
    model = ProductAttribute
    form_class = ProductAttributeForm
    template_name = 'products/product_attribute_form.html'
    success_url = reverse_lazy('product_attribute_list')


class ProductAttributeUpdateView(LoginRequiredMixin, StaffPermissionRequiredMixin, UpdateView):
    permission_required = 'products.change_productattribute'
    model = ProductAttribute
    form_class = ProductAttributeForm
    template_name = 'products/product_attribute_form.html'
    context_object_name = 'product_attribute'
    success_url = reverse_lazy('product_attribute_list')


class ProductAttributeDeleteView(LoginRequiredMixin, StaffPermissionRequiredMixin, DeleteView):
    permission_required = 'products.delete_productattribute'
    model = ProductAttribute
    template_name = 'products/product_attribute_confirm_delete.html'
    success_url = reverse_lazy('product_attribute_list')


class ProductAttributeBulkDeleteView(LoginRequiredMixin, StaffPermissionRequiredMixin, View):
    """Mirrors CategoryBulkDeleteView -- what the list's own checkbox + bulk
    bar posts to, one object at a time (not queryset.delete()). No
    ProtectedError risk here at all (nothing FKs to ProductAttribute --
    values live in Product.attributes, a plain JSON blob, not a real
    relation), but looping anyway keeps this consistent with the other
    bulk-delete endpoints in case that ever changes."""

    permission_required = 'products.delete_productattribute'

    def post(self, request):
        ids = request.POST.getlist('ids')
        if not ids:
            return JsonResponse({'error': _('No attributes selected.')}, status=400)

        deleted = 0
        for attribute in ProductAttribute.objects.filter(pk__in=ids):
            attribute.delete()
            deleted += 1
        return JsonResponse({'deleted': deleted})


class SuppliersListView(LoginRequiredMixin, StaffPermissionRequiredMixin, ListView):
    permission_required = 'products.view_suppliers'
    model = Suppliers
    template_name = 'products/suppliers_list.html'
    context_object_name = 'suppliers'


class SupplierCreateView(LoginRequiredMixin, StaffPermissionRequiredMixin, CreateView):
    permission_required = 'products.add_suppliers'
    model = Suppliers
    form_class = SuppliersForm
    template_name = 'products/suppliers_form.html'
    success_url = reverse_lazy('suppliers_list')

    def form_valid(self, form):
        response = super().form_valid(form)
        # Same idea as CategoryCreateView -- "+ New supplier" on the product
        # form opens this in a popup tab (?popup=1) so the in-progress
        # product form isn't lost; closing the tab and handing the new
        # supplier back via postMessage lets it show up there immediately.
        if self.request.GET.get('popup'):
            return render(self.request, 'products/_popup_close.html', {
                'created_id': self.object.pk,
                'created_name': self.object.name,
                'message_type': 'supplier-created',
            })
        return response


class SupplierUpdateView(LoginRequiredMixin, StaffPermissionRequiredMixin, UpdateView):
    permission_required = 'products.change_suppliers'
    model = Suppliers
    form_class = SuppliersForm
    template_name = 'products/suppliers_form.html'
    context_object_name = 'supplier'
    success_url = reverse_lazy('suppliers_list')


class SupplierDeleteView(LoginRequiredMixin, StaffPermissionRequiredMixin, DeleteView):
    permission_required = 'products.delete_suppliers'
    model = Suppliers
    template_name = 'products/suppliers_confirm_delete.html'
    success_url = reverse_lazy('suppliers_list')

def get_cashier_operation_from_session(request):
    return request.session.get('cashier_last_operation')


@login_required
def index(request):
    total_products = Product.objects.count()
    total_sales_count = SaleAttributes.objects.count()
    total_revenue = SaleAttributes.objects.aggregate(Sum('total_amount'))['total_amount__sum'] or 0

    recent_sales = SaleAttributes.objects.order_by('-time_of_sale')[:5]
    last_operation = get_cashier_operation_state(request)
    shop_today = timezone.now().astimezone(ZoneInfo(settings.FISCAL_DEVICE_TIME_ZONE)).date()

    context = {
        'total_products': total_products,
        'total_sales_count': total_sales_count,
        'total_revenue': total_revenue,
        'recent_sales': recent_sales,
        'last_operation': last_operation if last_operation and last_operation.get('active') else None,
        # The shop's own calendar day -- TIME_ZONE is UTC, which after
        # midnight in Sofia would still say "yesterday" for 2-3 hours.
        'today': shop_today,
        'whats_new': whats_new_for_display(shop_today),
    }
    return render(request, 'index.html', context)


def custom_404(request, exception):
    return render(request, '404.html', status=404)