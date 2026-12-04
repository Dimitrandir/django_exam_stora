from datetime import timedelta
from decimal import Decimal, InvalidOperation

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required, permission_required
from django.contrib.auth.mixins import LoginRequiredMixin
from django.db import transaction
from django.db.models import Max, ProtectedError, Sum
from django.http import HttpResponseRedirect, JsonResponse
from django.shortcuts import render, redirect, get_object_or_404
from django.urls import reverse, reverse_lazy
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.utils.translation import gettext as _, ngettext
from django.views.generic import DetailView, DeleteView, TemplateView
from django.views.decorators.http import require_POST
from STORA.sales.tasks import log_sale_completed

import json
import logging

from STORA.accounts.models import Employee
from STORA.access.cards import (CardSaleError, cancel_card_sales, card_lines_from_formset, card_sales_of_items,
                                sell_cards, trainer_line_name)
from STORA.access.models import AccessPackage, CardSale
from STORA.access.views import reception_now
from STORA.core.mixins import StaffPermissionRequiredMixin
from STORA.core.session_service import extract_formset_state
from STORA.core.utils import build_restore_formset_data, dispatch_task, multi_token_icontains_q
from STORA.products.models import Product, Barcode, Category
from STORA.pricelists.services import resolve_prices
from STORA.sales import fiscal
from STORA.sales.forms import SaleForms, SaleItemFormSet
from STORA.sales.models import SaleAttributes, SaleItems, PosPin, SaleItemVoidLog, RefundAttributes, RefundItems
from STORA.sales.tab_state import (
    TAB_IDS,
    clear_last_change,
    clear_tab_draft,
    get_active_tab,
    get_last_change,
    get_tab_draft,
    set_active_tab,
    set_last_change,
    set_tab_draft,
    tabs_summary,
)

logger = logging.getLogger(__name__)

# How many days back counts as "recently sold" for the top-3 most-popular
# products shown first when a category is opened on the POS screen (Фаза 2
# pinned-shortcuts feature). Arbitrary but reasonable -- easy to tune later.
POS_RECENT_SALES_DAYS = 7


class _CardLinesRefused(Exception):
    """A card line was refused before anything was saved (message already shown)."""


def _can_edit_price(user):
    return user.role == Employee.MANAGER or user.is_superuser


def _has_trainer(card_json):
    try:
        return bool(json.loads(card_json or '{}').get('trainer'))
    except (ValueError, AttributeError):
        return False


def _enforce_effective_prices(formset):
    """Overwrites each line's posted price_at_sale with the product's
    current effective price (price list/promo rule if one applies, else the
    catalog sell_price) -- for anyone who isn't allowed to change prices
    (see _can_edit_price). The POS screen already hides price editing from
    them, but the price still arrives as an ordinary form field, so without
    this a modified page could post any price it liked."""
    forms = [
        f for f in formset.forms
        if getattr(f, 'cleaned_data', None) and not f.cleaned_data.get('DELETE') and f.cleaned_data.get('sale_item')
    ]
    products = [f.cleaned_data['sale_item'] for f in forms]
    matches = resolve_prices(products)
    for f in forms:
        product = f.cleaned_data['sale_item']
        match = matches.get(product.pk)
        f.instance.price_at_sale = match['price'] if match else product.sell_price


@login_required
@permission_required('sales.add_saleattributes', raise_exception=True)
def sales_add(request):
    # category_id feeds the category/subcategory quick-pick panel (Фаза 2) --
    # it groups these same products by category client-side, no extra
    # requests per click. show_on_pos is included so the panel's own JS can
    # filter to curated items -- the barcode/code search (findProductByCode)
    # deliberately still searches ALL products regardless of this flag, so
    # the full Product queryset (not a show_on_pos-filtered one) stays here.
    recent_cutoff = timezone.now() - timedelta(days=POS_RECENT_SALES_DAYS)
    recent_qty_by_product = dict(
        SaleItems.objects.filter(sale__time_of_sale__gte=recent_cutoff)
        .values('sale_item_id')
        .annotate(total_qty=Sum('sale_quantity'))
        .values_list('sale_item_id', 'total_qty')
    )
    # sell_price below is the EFFECTIVE price (a promo/price-list rule wins
    # over the regular catalog price when one currently applies) -- this is
    # the only place that matters, since the cart/search JS just reads
    # sell_price straight off this dump for whatever product gets scanned.
    # See STORA.pricelists.services.resolve_prices.
    # is_archived excluded -- an archived product is "retired" from the
    # catalog (Products list hides it by default), so it shouldn't be
    # findable at the register either (search, barcode scan, category
    # panel all read off this one dump). Deliberately NOT filtered out of
    # barcodes_data/Products' OWN search screens -- see CLAUDE.md on
    # is_archived for why those stay reachable (history, refunds, etc.).
    all_products = list(Product.objects.filter(is_archived=False))
    price_list_matches = resolve_prices(all_products)
    # Card packages (passes, instructor services) sell onto a card: the cart
    # asks for the card before adding the line (see STORA.access.cards).
    card_packages = {p.product_id: {'package': p.pk, 'kind': p.kind, 'needs_name': p.needs_name,
                                    'days': p.days, 'with_instructor': p.with_instructor,
                                    # "Add a trainer" in the card window (AccessPackage.trainer_addon)
                                    'trainer_price': float(p.trainer_price) if p.offers_trainer else None,
                                    'trainer_name': trainer_line_name(p) if p.offers_trainer else ''}
                     for p in AccessPackage.objects.filter(is_active=True, product__isnull=False)
                     .select_related('product')}
    products_data = []
    for product in all_products:
        match = price_list_matches.get(product.pk)
        effective_price = match['price'] if match else product.sell_price
        products_data.append({
            'id': product.pk,
            'internal_code': product.internal_code,
            'name': product.name,
            'sell_price': float(effective_price),
            'unit_type': product.unit_type,
            'category_id': product.category_id,
            'show_on_pos': product.show_on_pos,
            'recent_qty': float(recent_qty_by_product.get(product.pk, 0)),
            'card': card_packages.get(product.pk),
        })
    barcodes_data = list(Barcode.objects.values('code', 'product_id', 'is_scale_code'))
    categories_data = list(Category.objects.values('id', 'name', 'parent_id', 'show_on_pos'))
    pos_pins_data = [
        {
            'id': pin.id,
            'type': 'category' if pin.category_id else 'product',
            'target_id': pin.category_id or pin.product_id,
            'name': pin.category.name if pin.category_id else pin.product.name,
        }
        for pin in PosPin.objects.select_related('category', 'product').order_by('position')
    ]

    formset_prefix = 'items'
    # Each of the 3 basket tabs (see the header's tab buttons) keeps its own
    # independent draft -- a cashier parks an unfinished sale on one tab,
    # switches to another to ring up a different customer, then switches
    # back. Separate from the single-slot mechanism deliveries/write-off/
    # scrap share (see STORA.sales.tab_state for why).
    active_tab = get_active_tab(request)
    tab_draft = get_tab_draft(request, active_tab)
    sale_draft = None
    formset_initial = []
    sale_instance = SaleAttributes(cashier=request.user)

    if request.method == "POST":
        form = SaleForms(request.POST, current_user=request.user)
        formset = SaleItemFormSet(request.POST, instance=sale_instance, prefix=formset_prefix)

        if form.is_valid() and formset.is_valid():
            if not _can_edit_price(request.user):
                _enforce_effective_prices(formset)

            sale = None
            card_lines = []
            try:
                card_lines = card_lines_from_formset(formset, request.POST, formset_prefix, reception_now().date(),
                                                     add_trainer_price=not _can_edit_price(request.user))
            except CardSaleError as exc:
                messages.error(request, str(exc))
                card_error = True
            else:
                card_error = False
            try:
                if card_error:
                    raise _CardLinesRefused()
                # Wrapped in atomic() so a crash partway through formset.save()
                # (one SaleItems row at a time) can never leave a half-written
                # sale in the database -- it didn't have this before.
                with transaction.atomic():
                    sale = form.save(commit=False)
                    sale.cashier = request.user
                    sale.save()

                    formset.instance = sale
                    formset.save()
                    # Cards are written into MISTd last, still inside the
                    # transaction: if MISTd refuses, the sale is undone too
                    # and the cashier keeps the cart (no money taken).
                    sell_cards(card_lines, request.user, reception_now(), sale=sale)
            except _CardLinesRefused:
                sale = None
            except CardSaleError as exc:
                messages.error(request, str(exc))
                sale = None
            except Exception:
                # Falls through to the exact same "invalid form" redisplay/
                # draft-save code below (no `return` happened) instead of a
                # raw 500 that would throw away the cashier's whole cart.
                logger.exception('Unexpected error saving sale (tab=%s)', active_tab)
                messages.error(request, _(
                    'Saving failed due to an unexpected error. Nothing was lost -- '
                    'your cart is still below. Please try again, or contact the '
                    'administrator if it keeps happening.'
                ))
                sale = None

            if sale is not None:
                dispatch_task(log_sale_completed, sale.id)

                # Synchronous, not dispatch_task/Celery -- the cashier is
                # physically waiting for the paper receipt to hand to the
                # customer, so this can't be a fire-and-forget background job
                # the way log_sale_completed is. Never blocks/fails the sale
                # itself though: the sale is already committed above, and
                # attempt_print() catches everything, just recording the
                # outcome on the sale (see STORA.sales.fiscal). CARD/MIXED are
                # skipped entirely for now -- no fiscal Payment type mapped for
                # them yet (see the memory notes from the hardware session).
                # A sale of only free packages (MULTISPORT, corrections)
                # totals 0 -- there is nothing to put on a fiscal receipt.
                if settings.FISCAL_ENABLED and sale.payment_method == SaleAttributes.CASH and sale.total_amount > 0:
                    fiscal.attempt_print(sale)
                if card_lines:
                    messages.success(request, ngettext('Card written: %(codes)s.', 'Cards written: %(codes)s.',
                                                       len(card_lines)) % {
                        'codes': ', '.join(line.code for line in card_lines)})

                if sale.change_due is not None:
                    set_last_change(request, active_tab, sale.change_due)
                clear_tab_draft(request, active_tab)
                # Back to a fresh New Sale screen, not the list -- a cashier
                # completing one sale is almost always about to ring up the
                # next customer, not review history. Stays on the SAME tab,
                # now empty -- matches "done with this customer" rather than
                # forcing a tab switch too.
                return redirect('sale_add')

        extracted_state = extract_formset_state(request.POST, formset_prefix)
        sale_draft = {'formset_data': extracted_state, 'active': True}
        set_tab_draft(request, active_tab, sale_draft)

        form = SaleForms(request.POST, current_user=request.user)
        formset_initial = extracted_state.get('forms', [])
        formset = SaleItemFormSet(
            request.POST,
            instance=sale_instance,
            prefix=formset_prefix,
            initial=formset_initial,
        )
    else:
        draft_forms = tab_draft.get('formset_data', {}).get('forms', []) if tab_draft and tab_draft.get('active') else []
        # A row with no sale_item is a ghost -- e.g. a stray draft-save
        # firing before a product actually landed in the cart -- and must
        # never be restored as if it were real. Binding the formset from
        # ghost-only data would otherwise trip BaseSaleItemFormSet.clean()'s
        # "must add at least one sale item" the moment this page loads,
        # before the cashier has touched anything -- that error belongs
        # only to a genuinely failed Complete Sale submit, never to a
        # plain GET.
        formset_initial = [row for row in draft_forms if row.get('sale_item')]

        if formset_initial:
            form = SaleForms(current_user=request.user)
            restore_post_data = build_restore_formset_data(formset_prefix, formset_initial)

            formset = SaleItemFormSet(
                data=restore_post_data,
                instance=sale_instance,
                prefix=formset_prefix,
            )
            sale_draft = tab_draft
        else:
            if tab_draft and tab_draft.get('active'):
                clear_tab_draft(request, active_tab)
            form = SaleForms(current_user=request.user)
            formset = SaleItemFormSet(instance=sale_instance, prefix=formset_prefix)

    # Seeds the Tabulator cart on page load -- resolves each draft row back
    # to its real Product (name/current sell_price), same idea as
    # `delivery_items_initial` for the Deliveries items grid. Only the
    # draft-restore path ever has rows here; a fresh sale starts with an
    # empty cart, ready for scanning.
    sale_items_initial = []
    if formset_initial:
        product_ids = [row['sale_item'] for row in formset_initial if row.get('sale_item')]
        products_by_id = {p.pk: p for p in Product.objects.filter(pk__in=product_ids)}
        for row in formset_initial:
            if row.get('DELETE'):
                continue
            product = products_by_id.get(int(row['sale_item'])) if row.get('sale_item') else None
            quantity = float(row.get('sale_quantity') or 1)
            price = float(row.get('price_at_sale') or (product.sell_price if product else 0) or 0)
            sale_items_initial.append({
                'sale_item': product.pk if product else '',
                # A card line with the trainer add-on keeps its own name
                # ("MULTISPORT + trainer"), the rest show the product's.
                'product_name': (row.get('product_name') if product and _has_trainer(row.get('card'))
                                 else product.name if product else row.get('product_name', '')),
                'unit_type': product.unit_type if product else '',
                'sale_quantity': quantity,
                'price_at_sale': price,
                'total_price_row': float(row.get('total_price_row') or quantity * price),
                'card': row.get('card') or '',
            })

    context = {
        'form': form,
        'formset': formset,
        'formset_prefix': formset_prefix,
        'products_data': products_data,
        'barcodes_data': barcodes_data,
        'categories_data': categories_data,
        'pos_pins_data': pos_pins_data,
        'sale_items_initial': sale_items_initial,
        'sale_draft': sale_draft,
        'sale_formset_initial_count': len(formset_initial) if formset_initial else 0,
        'active_tab': active_tab,
        'sale_tabs_summary': tabs_summary(request),
        'last_change': get_last_change(request, active_tab),
        # The Price cell in the cart grid has always been directly editable
        # by anyone on this screen -- no permission gate on it existed
        # before this. This one's specifically for the new "Edit Line"
        # keypad (see sale_add.html): everyone sees the Price field there,
        # but only a Manager (or superuser/admin) can actually change it --
        # a Cashier sees it read-only, Qty stays editable for everyone.
        'can_edit_price': _can_edit_price(request.user),
        # "Today" at the shop, for the card window's period (TIME_ZONE is UTC).
        'reception_today': reception_now().date().isoformat(),
    }
    return render(request, 'sales/sale_add.html', context)


class SalesDetailView(LoginRequiredMixin, StaffPermissionRequiredMixin, DetailView):
    permission_required = 'sales.view_saleattributes'
    model = SaleAttributes
    template_name = 'sales/sale_details.html'
    context_object_name = 'sale'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['sold_items_data'] = [
            {
                'product_id': item.sale_item_id,
                'product_name': item.display_name,
                'quantity': float(item.sale_quantity),
                'price_at_sale': float(item.price_at_sale or 0),
                'total_price_row': float(item.total_price_row or 0),
                'view_url': reverse('product_details', kwargs={'pk': item.sale_item_id}),
            }
            for item in self.object.items.select_related('sale_item').all()
        ]
        return context


@login_required
@permission_required('sales.change_saleattributes', raise_exception=True)
@require_POST
def sale_fiscal_retry(request, pk):
    """Re-attempts fiscal printing for a sale whose first attempt failed
    (fiscal_status='FAILED') -- see STORA.sales.fiscal. Synchronous, same as
    the original attempt at checkout: whoever clicks this is standing next
    to the printer waiting to see if it works this time."""
    sale = get_object_or_404(SaleAttributes, pk=pk)
    if sale.fiscal_status == SaleAttributes.FISCAL_PRINTED:
        messages.warning(request, _('A fiscal receipt was already printed for this sale.'))
    elif settings.FISCAL_ENABLED:
        fiscal.attempt_print(sale)
    return redirect('sale_details', pk=sale.pk)


@login_required
@permission_required('sales.add_saleattributes', raise_exception=True)
def fiscal_reports(request):
    """End-of-day fiscal reports screen -- reachable from the POS "Sales"
    menu, same permission as ringing up a sale (both Cashier and Manager can
    close out a till), not gated behind a Manager-only permission like the
    sale-record retry above."""
    return render(request, 'sales/fiscal_reports.html', {'fiscal_enabled': settings.FISCAL_ENABLED})


@login_required
@permission_required('sales.add_saleattributes', raise_exception=True)
@require_POST
def fiscal_report_x(request):
    """On-demand action, not tied to any STORA record -- errors go straight
    back as JSON for the page's own JS to alert(), nothing to retry later."""
    try:
        fiscal.print_x_report()
    except fiscal.FiscalPrintError as exc:
        return JsonResponse({'error': str(exc)}, status=502)
    return JsonResponse({'ok': True})


@login_required
@permission_required('sales.add_saleattributes', raise_exception=True)
@require_POST
def fiscal_report_z(request):
    try:
        fiscal.print_z_report()
    except fiscal.FiscalPrintError as exc:
        return JsonResponse({'error': str(exc)}, status=502)
    return JsonResponse({'ok': True})


@login_required
@permission_required('sales.add_saleattributes', raise_exception=True)
@require_POST
def fiscal_report_period(request):
    start_date = parse_date(request.POST.get('start_date', ''))
    end_date = parse_date(request.POST.get('end_date', ''))
    if not start_date or not end_date:
        return JsonResponse({'error': _('Pick both a start and an end date.')}, status=400)
    if end_date < start_date:
        return JsonResponse({'error': _('End date must be on or after the start date.')}, status=400)
    try:
        fiscal.print_period_report(start_date, end_date)
    except fiscal.FiscalPrintError as exc:
        return JsonResponse({'error': str(exc)}, status=502)
    return JsonResponse({'ok': True})


@login_required
@permission_required('sales.add_saleattributes', raise_exception=True)
@require_POST
def fiscal_service_cash(request):
    """Служебно въвеждане/извеждане (FDServiceSum) -- same permission as
    ringing up a sale or running X/Z, since putting change into the till or
    pulling cash out of it is a normal till operation, not Manager-only.
    `direction` picks the sign; the amount typed in is always positive."""
    try:
        amount = Decimal(request.POST.get('amount', ''))
    except InvalidOperation:
        return JsonResponse({'error': _('Enter a valid amount.')}, status=400)
    if amount <= 0:
        return JsonResponse({'error': _('Enter an amount greater than zero.')}, status=400)
    direction = request.POST.get('direction')
    if direction == 'out':
        amount = -amount
    elif direction != 'in':
        return JsonResponse({'error': _('Unknown direction.')}, status=400)
    comment = request.POST.get('comment', '').strip()

    try:
        movement = fiscal.record_service_cash_move(amount, comment, request.user)
    except fiscal.FiscalPrintError as exc:
        return JsonResponse({'error': str(exc)}, status=502)
    return JsonResponse({'ok': True, 'cash_sum_after': str(movement.cash_sum_after)})


class SalesDeleteView(LoginRequiredMixin, StaffPermissionRequiredMixin, DeleteView):
    permission_required = 'sales.delete_saleattributes'
    model = SaleAttributes
    template_name = 'sales/sale_confirm_delete.html'
    context_object_name = 'sale'
    success_url = reverse_lazy('sales_report')

    def form_valid(self, form):
        # RefundAttributes/RefundItems point back at the sale with PROTECT
        # (a refund is a record of money actually handed back) -- deleting
        # a refunded sale used to surface as a bare 500 page. Same "explain
        # on the confirm page instead" pattern as ProductDeleteView.
        try:
            self.object.delete()
        except ProtectedError:
            context = self.get_context_data(
                protected_error=_(
                    "Cannot delete this sale -- it has a refund linked to it. "
                    "The refund is a record of money handed back and must stay together with its sale."
                )
            )
            return self.render_to_response(context)
        return HttpResponseRedirect(self.get_success_url())


@login_required
@require_POST
def sales_draft_save(request):
    payload = json.loads(request.body.decode('utf-8'))
    formset_data = payload.get('formset_data', {})
    active_tab = get_active_tab(request)
    set_tab_draft(request, active_tab, {'formset_data': formset_data, 'active': True})
    # A draft save only ever fires once the cart has items in it again --
    # the cashier has started ringing up the next customer, so the
    # previous sale's Change no longer belongs on screen.
    clear_last_change(request, active_tab)
    return JsonResponse({'status': 'ok'})


@login_required
@permission_required('sales.add_saleattributes', raise_exception=True)
@require_POST
def switch_sale_tab(request):
    """Switches which of the 3 basket tabs is active -- the JS reloads
    sale_add right after, which then loads whichever draft (or empty cart)
    lives on that tab."""
    payload = json.loads(request.body.decode('utf-8'))
    tab = payload.get('tab')
    if tab not in TAB_IDS:
        return JsonResponse({'error': _('Invalid tab.')}, status=400)
    set_active_tab(request, tab)
    return JsonResponse({'status': 'ok'})


@login_required
@permission_required('sales.add_saleattributes', raise_exception=True)
def cancel_sale(request):
    """The sales screen's own "Cancel" -- clears just the active tab's
    draft and stays on a fresh sale_add, instead of the generic
    clear_cashier_operation (shared by deliveries/write-off/scrap) which
    would jump away to the sales list."""
    clear_tab_draft(request, get_active_tab(request))
    return redirect('sale_add')


@login_required
@permission_required('sales.add_saleattributes', raise_exception=True)
@require_POST
def pos_pin_add(request):
    """Pins a category or product to the fixed shortcut bar on the POS
    screen (edit mode, sale_add.html). Only items flagged `show_on_pos`
    can be pinned -- the picker that calls this only ever offers those,
    but it's re-checked here too since this is a plain POST endpoint."""
    payload = json.loads(request.body.decode('utf-8'))
    pin_type = payload.get('type')
    target_id = payload.get('target_id')
    next_position = (PosPin.objects.aggregate(Max('position'))['position__max'] or 0) + 1

    if pin_type == 'category':
        category = get_object_or_404(Category, pk=target_id, show_on_pos=True)
        PosPin.objects.create(category=category, position=next_position)
    elif pin_type == 'product':
        product = get_object_or_404(Product, pk=target_id, show_on_pos=True)
        PosPin.objects.create(product=product, position=next_position)
    else:
        return JsonResponse({'error': _('Invalid type')}, status=400)

    return JsonResponse({'status': 'ok'})


@login_required
@permission_required('sales.add_saleattributes', raise_exception=True)
@require_POST
def pos_pin_remove(request, pk):
    PosPin.objects.filter(pk=pk).delete()
    return JsonResponse({'status': 'ok'})


@login_required
@permission_required('sales.add_saleattributes', raise_exception=True)
@require_POST
def log_removed_sale_item(request):
    """Records cart lines removed before a sale is completed -- either one
    line ("Delete line") or the whole in-progress cart ("Void sale"), both
    reachable from sale_add.html. The cart is only session draft state at
    this point (no SaleAttributes row exists yet), so this is the only
    record of the removal short of combing through session history."""
    payload = json.loads(request.body.decode('utf-8'))
    action = payload.get('action')
    if action not in dict(SaleItemVoidLog.ACTION_CHOICES):
        return JsonResponse({'error': _('Invalid action.')}, status=400)

    items = payload.get('items', [])
    product_ids = [item['product_id'] for item in items if item.get('product_id')]
    products_by_id = {p.pk: p for p in Product.objects.filter(pk__in=product_ids)}

    logs = [
        SaleItemVoidLog(
            employee=request.user,
            product=products_by_id.get(int(item['product_id'])) if item.get('product_id') else None,
            quantity=item.get('quantity') or 0,
            unit_price=item.get('unit_price') or None,
            total_price=item.get('total_price') or None,
            action=action,
        )
        for item in items
    ]
    SaleItemVoidLog.objects.bulk_create(logs)
    return JsonResponse({'status': 'ok', 'count': len(logs)})


# How many receipts to show by default (no filters entered) -- a cashier
# picking a refund almost always means "one of the last few sales", so the
# screen shouldn't require typing anything for the common case.
RECENT_RECEIPTS_COUNT = 15


@login_required
@permission_required('sales.add_saleattributes', raise_exception=True)
def refund_find(request):
    """Search screen for picking which past sale to refund from. With no
    filters at all, shows the most recent receipts (the common case). `q`
    also takes a scanned receipt barcode once the fiscal printer prints one
    -- a purely-numeric query is tried as an exact sale ID for that reason,
    alongside the normal cashier-name search; `date`/`amount` narrow further."""
    query = request.GET.get('q', '').strip()
    date_str = request.GET.get('date', '').strip()
    amount_str = request.GET.get('amount', '').strip()
    date = parse_date(date_str) if date_str else None
    amount = None
    if amount_str:
        try:
            amount = Decimal(amount_str)
        except InvalidOperation:
            amount = None

    qs = SaleAttributes.objects.select_related('cashier')
    any_filter = False

    if query:
        any_filter = True
        if query.isdigit():
            qs = qs.filter(pk=query)
        else:
            qs = qs.filter(multi_token_icontains_q(
                query, ['cashier__username', 'cashier__first_name', 'cashier__last_name'],
            ))
    if date:
        any_filter = True
        qs = qs.filter(time_of_sale__date=date)
    if amount is not None:
        any_filter = True
        qs = qs.filter(total_amount=amount)

    results = qs.order_by('-time_of_sale')[:RECENT_RECEIPTS_COUNT if not any_filter else 50]
    results = list(results)

    # Two bulk lookups (not one query per sale) to classify each row as
    # None/Partial/Full refunded -- {sale_id: total} dicts built once,
    # looked up per row below. sold_qty comes from SaleItems directly
    # (not sale.total_amount) so a mixed-unit sale still compares
    # quantity to quantity, not money to money.
    sale_ids = [sale.id for sale in results]
    sold_qty_by_sale = dict(
        SaleItems.objects.filter(sale_id__in=sale_ids)
        .values('sale_id').annotate(total=Sum('sale_quantity')).values_list('sale_id', 'total')
    )
    refunded_qty_by_sale = dict(
        RefundItems.objects.filter(original_item__sale_id__in=sale_ids)
        .values('original_item__sale_id').annotate(total=Sum('refund_quantity'))
        .values_list('original_item__sale_id', 'total')
    )

    REFUND_STATUS_LABELS = {'None': _('None'), 'Partial': _('Partial'), 'Full': _('Full')}

    def _refund_status(sale_id):
        sold = sold_qty_by_sale.get(sale_id) or Decimal('0')
        refunded = refunded_qty_by_sale.get(sale_id) or Decimal('0')
        if refunded <= 0:
            return 'None'
        return 'Full' if refunded >= sold else 'Partial'

    # Plain-dict serialization for the Tabulator grid (see CLAUDE.md table
    # convention) -- date/time split into separate strftime'd strings, same
    # pattern as reports/views.py's sales_data, so the grid can show them as
    # two columns without a client-side date parser.
    results_data = [
        {
            'id': sale.id,
            'date': timezone.localtime(sale.time_of_sale).strftime('%d.%m.%Y'),
            'time': timezone.localtime(sale.time_of_sale).strftime('%H:%M'),
            'cashier': str(sale.cashier),
            'amount': float(sale.total_amount),
            # Status code (None/Partial/Full) drives the cell's colour;
            # the translated label is what the grid shows and filters on.
            'refunded_status': _refund_status(sale.id),
            'refunded': REFUND_STATUS_LABELS[_refund_status(sale.id)],
            'refund_url': reverse('refund_new', args=[sale.id]),
        }
        for sale in results
    ]
    return render(request, 'sales/refund_find.html', {
        'query': query, 'date': date_str, 'amount': amount_str, 'any_filter': any_filter,
        'results': results, 'results_data': results_data,
    })


@login_required
@permission_required('sales.add_saleattributes', raise_exception=True)
def refund_new(request, pk):
    """Pick which lines/quantities of one sale to refund, and why. Caps
    each line at what hasn't already been refunded from it (refunded_qty),
    so the same item can't be refunded twice over across separate refund
    transactions against the same sale."""
    sale = get_object_or_404(SaleAttributes.objects.select_related('cashier'), pk=pk)
    items = sale.items.select_related('sale_item').annotate(
        refunded_qty=Sum('refund_items__refund_quantity')
    )
    lines = []
    for item in items:
        already = item.refunded_qty or Decimal('0')
        lines.append({'item': item, 'already_refunded': already, 'remaining': item.sale_quantity - already})

    # Plain-dict serialization for the Tabulator grid (see CLAUDE.md table
    # convention) -- `lines` above stays as-is since the POST-handling
    # below still needs the real model instances/Decimals. `seq` (add-order
    # position, assigned once here) backs the "#" column instead of
    # formatter:'rownum' -- rownum reflects the row's current SORTED
    # position, so clicking any other column header to sort would make the
    # "#" values shuffle too, same trap already fixed for the Deliveries
    # grid and the POS cart (see their own 'seq' comments).
    # Pool cards sold on these lines: a storno also switches the card off.
    cards_by_item = {}
    for card in CardSale.objects.filter(sale_item__sale=sale).order_by('pk'):
        cards_by_item.setdefault(card.sale_item_id, card)
    lines_data = [
        {
            'item_id': row['item'].pk,
            'seq': i,
            'name': row['item'].display_name,
            'card': cards_by_item[row['item'].pk].card_code if row['item'].pk in cards_by_item else '',
            'sold_qty': float(row['item'].sale_quantity),
            'already_refunded': float(row['already_refunded']),
            'remaining': float(row['remaining']),
            'refund_qty': 0,
        }
        for i, row in enumerate(lines, start=1)
    ]

    error = None
    if request.method == 'POST':
        reason = request.POST.get('reason')
        to_refund = []

        if reason not in dict(RefundAttributes.REASON_CHOICES):
            error = _('Please choose a valid reason.')
        else:
            for row in lines:
                raw = request.POST.get(f'refund_qty_{row["item"].pk}', '').strip()
                if not raw:
                    continue
                try:
                    qty = Decimal(raw)
                except InvalidOperation:
                    error = _('Invalid quantity entered.')
                    break
                if qty <= 0:
                    continue
                if qty > row['remaining']:
                    error = _('Cannot refund more than %(qty)s of %(name)s.') % {
                        'qty': row['remaining'], 'name': row['item'].display_name}
                    break
                to_refund.append((row['item'], qty))
            else:
                if not to_refund:
                    error = _('Select at least one item to refund.')

        if not error:
            try:
                with transaction.atomic():
                    refund = RefundAttributes.objects.create(
                        original_sale=sale, cashier=request.user, reason=reason,
                    )
                    for item, qty in to_refund:
                        RefundItems.objects.create(
                            refund=refund, original_item=item, refund_quantity=qty,
                            price_at_refund=item.price_at_sale,
                        )
                    # A pool card on a refunded line is switched off in
                    # MISTd too, still inside the transaction: if MISTd does
                    # not answer, nothing is refunded (no money back while
                    # the card would still open the turnstile).
                    cancelled = cancel_card_sales(card_sales_of_items(item for item, _qty in to_refund),
                                                  refund, reception_now())
            except CardSaleError as exc:
                error = str(exc)
            except Exception:
                logger.exception('Unexpected error saving refund for sale #%s', pk)
                messages.error(request, _(
                    'Saving failed due to an unexpected error. Nothing was lost -- '
                    'your entered quantities are still below. Please try again, or '
                    'contact the administrator if it keeps happening.'
                ))
            else:
                # Same reasoning/placement as the CASH-sale fiscal print in
                # sales_add above -- synchronous, after the refund is
                # committed, never blocks it. Only possible at all if the
                # ORIGINAL sale was itself fiscally printed (see
                # fiscal.print_fiscal_refund) -- skipped silently otherwise,
                # same as a CARD original sale.
                if settings.FISCAL_ENABLED and sale.payment_method == SaleAttributes.CASH:
                    fiscal.attempt_print_refund(refund)
                if cancelled:
                    messages.success(request, ngettext(
                        'Card switched off in the turnstile program: %(codes)s.',
                        'Cards switched off in the turnstile program: %(codes)s.', len(cancelled),
                    ) % {'codes': ', '.join(card.card_code for card in cancelled)})

                return redirect('refund_details', pk=refund.pk)

    if request.method == 'POST':
        # Whatever quantities were just typed, not a blanket 0 -- without
        # this, ANY failure (a typo'd quantity, an over-the-remaining
        # amount, or an unexpected crash) wiped every row in the grid back
        # to empty, even the ones that had nothing wrong with them.
        for row in lines_data:
            raw = request.POST.get(f"refund_qty_{row['item_id']}", '').strip()
            if raw:
                try:
                    row['refund_qty'] = float(raw)
                except ValueError:
                    pass

    return render(request, 'sales/refund_new.html', {
        'sale': sale, 'lines': lines, 'lines_data': lines_data, 'has_cards': bool(cards_by_item),
        'reason_choices': RefundAttributes.REASON_CHOICES, 'error': error,
        'selected_reason': request.POST.get('reason') if request.method == 'POST' else None,
    })


def _refund_fiscal_note(refund):
    """Why a refund with fiscal_status NONE has no fiscal receipt -- shown on
    its details page, so "no receipt and no idea why" always has an answer.
    '' once a print was attempted (PRINTED/FAILED show their own message)."""
    if refund.fiscal_status != SaleAttributes.FISCAL_NONE:
        return ''
    if not settings.FISCAL_ENABLED:
        return _('Fiscal printing is switched off on this computer, so nothing was sent to the fiscal device.')
    original = refund.original_sale
    if original.payment_method != SaleAttributes.CASH:
        return _(
            'The original sale was paid by "%(method)s". For now only cash sales are printed on the '
            'fiscal device, so no fiscal storno receipt was attempted for this refund.'
        ) % {'method': original.get_payment_method_display() or '-'}
    return _('A fiscal storno receipt was not attempted for this refund (no result was recorded).')


class RefundDetailView(LoginRequiredMixin, StaffPermissionRequiredMixin, DetailView):
    permission_required = 'sales.view_saleattributes'
    model = RefundAttributes
    template_name = 'sales/refund_details.html'
    context_object_name = 'refund'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        refund = self.object
        context['refund_items_data'] = [
            {
                'product_name': item.original_item.display_name,
                'refund_quantity': float(item.refund_quantity),
                'price_at_refund': float(item.price_at_refund),
                'total_price_row': float(item.total_price_row or 0),
            }
            for item in refund.items.select_related('original_item__sale_item').all()
        ]
        context['fiscal_note'] = _refund_fiscal_note(refund)
        # Offered whenever a fiscal storno could actually work: fiscal
        # printing is on, nothing printed yet, and the original sale was a
        # cash one (the only kind that has a fiscal receipt to storno).
        # A FAILED refund always gets the button, whatever the cause.
        context['can_fiscal_print'] = (
            settings.FISCAL_ENABLED
            and refund.fiscal_status != SaleAttributes.FISCAL_PRINTED
            and (refund.fiscal_status == SaleAttributes.FISCAL_FAILED
                 or refund.original_sale.payment_method == SaleAttributes.CASH)
        )
        return context


class RefundListView(LoginRequiredMixin, StaffPermissionRequiredMixin, TemplateView):
    """All refunds, newest first, with their fiscal status -- the place to
    find a storno whose receipt didn't come out and print it again (the
    details page is otherwise only reachable right after creating it)."""
    permission_required = 'sales.view_saleattributes'
    template_name = 'sales/refund_list.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        refunds = RefundAttributes.objects.select_related('cashier').order_by('-time_of_refund')
        context['refunds_data'] = [
            {
                'id': refund.pk,
                'date': timezone.localtime(refund.time_of_refund).strftime('%d.%m.%Y'),
                'time': timezone.localtime(refund.time_of_refund).strftime('%H:%M'),
                'sale_id': refund.original_sale_id,
                'cashier': str(refund.cashier),
                'reason': refund.get_reason_display(),
                'total': float(refund.total_amount),
                'fiscal_status': refund.fiscal_status,
                'fiscal': refund.get_fiscal_status_display(),
                'view_url': reverse('refund_details', args=[refund.pk]),
            }
            for refund in refunds
        ]
        return context


@login_required
@permission_required('sales.change_saleattributes', raise_exception=True)
@require_POST
def refund_fiscal_retry(request, pk):
    """Re-attempts fiscal storno printing for a refund whose first attempt
    failed -- same pattern as sale_fiscal_retry."""
    refund = get_object_or_404(RefundAttributes, pk=pk)
    if refund.fiscal_status == SaleAttributes.FISCAL_PRINTED:
        # Never a second receipt for the same storno -- a double click, or a
        # stale page opened before the first attempt actually succeeded.
        messages.warning(request, _('A fiscal storno receipt was already printed for this refund.'))
    elif settings.FISCAL_ENABLED:
        fiscal.attempt_print_refund(refund)
    return redirect('refund_details', pk=refund.pk)