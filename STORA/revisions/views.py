from decimal import Decimal, InvalidOperation

from django.contrib.auth.decorators import login_required, permission_required
from django.contrib.auth.mixins import LoginRequiredMixin
from django.db import IntegrityError, transaction
from django.db.models import Count
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _
from django.views.decorators.http import require_POST
from django.views.generic import ListView

from STORA.core.mixins import StaffPermissionRequiredMixin
from STORA.products.models import Barcode, Product
from STORA.revisions.models import RevisionAttributes, RevisionItems


def _get_open_revision():
    return RevisionAttributes.objects.filter(status=RevisionAttributes.STATUS_OPEN).first()


def _serialize_item(item):
    price = item.price_at_revision if item.price_at_revision is not None else Decimal('0')
    found_sum = item.found_quantity * price
    system_sum = item.system_quantity_at_start * price
    return {
        'id': item.pk,
        'product_id': item.product_id,
        'internal_code': item.product.internal_code,
        'name': item.product.name,
        # Drives the Found Qty editor's min/step (0.001 for weight, 1 for
        # piece) -- same reasoning as the delivery/sale grids' own Qty
        # column, see CLAUDE.md's HTML5 number-input min/step trap.
        'unit_type': item.product.unit_type,
        'found_quantity': float(item.found_quantity),
        'system_quantity_at_start': float(item.system_quantity_at_start),
        'quantity_diff': float(item.found_quantity - item.system_quantity_at_start),
        'price_at_revision': float(price),
        'found_sum': float(found_sum),
        'system_sum': float(system_sum),
        'sum_diff': float(found_sum - system_sum),
    }


@login_required
@permission_required('revisions.add_revisionattributes', raise_exception=True)
def revision_home(request):
    # "Load into Revision" from the Products grid (?preload=<id>,<id>,...)
    # -- joins the open revision if there is one, otherwise starts a new
    # one on the spot (no extra "Start Revision" click), then adds each
    # product at found_quantity=0 (editable immediately, see
    # RevisionItemsManager) and sends the clerk straight into it. Doesn't
    # touch a product that's already being counted here -- get_or_create
    # only sets the 0-default on a genuinely new row.
    preload = request.GET.get('preload', '')
    if preload:
        open_revision = _get_open_revision()
        if open_revision is None:
            # Same race revision_start already guards against: two
            # computers both hitting "Load into Revision" (Products grid
            # bulk action) at the same moment, with no revision open yet,
            # would otherwise both pass the check above and both try to
            # create one -- the DB's only_one_open_revision constraint
            # rejects the second with an IntegrityError that used to be
            # unhandled here.
            try:
                with transaction.atomic():
                    open_revision = RevisionAttributes.objects.create(started_by=request.user)
            except IntegrityError:
                open_revision = _get_open_revision()
        ids = [pid for pid in preload.split(',') if pid]
        for product in Product.objects.filter(pk__in=ids):
            RevisionItems.objects.get_or_create(
                revision=open_revision, product=product,
                defaults={
                    'system_quantity_at_start': product.quantity,
                    'price_at_revision': product.delivery_price,
                },
            )
        return redirect('revision_view', pk=open_revision.pk)

    open_revision = _get_open_revision()
    return render(request, 'revisions/revision_home.html', {'open_revision': open_revision})


@require_POST
@login_required
@permission_required('revisions.add_revisionattributes', raise_exception=True)
def revision_start(request):
    # An open revision already existing (someone else started one, or this
    # same person double-clicked) is not an error -- just send them into it,
    # same as the "join" link on the landing page would. The DB constraint
    # (only_one_open_revision) is the real guard against two rows -- this
    # try/except only handles the exact-same-instant race between the check
    # above and the create() below.
    open_revision = _get_open_revision()
    if open_revision:
        return redirect('revision_view', pk=open_revision.pk)
    name = request.POST.get('name', '').strip()
    try:
        with transaction.atomic():
            revision = RevisionAttributes.objects.create(started_by=request.user, name=name)
    except IntegrityError:
        revision = _get_open_revision()
    return redirect('revision_view', pk=revision.pk)


@login_required
@permission_required('revisions.view_revisionattributes', raise_exception=True)
def revision_view(request, pk):
    revision = get_object_or_404(RevisionAttributes, pk=pk)

    items = revision.items.select_related('product').order_by('product__internal_code')
    items_data = [_serialize_item(item) for item in items]

    if revision.status == RevisionAttributes.STATUS_OPEN:
        # Services have no stock to count (Product.is_service).
        products_data = list(Product.objects.filter(is_service=False).values(
            'id', 'internal_code', 'name', 'delivery_price', 'sell_price', 'unit_type', 'tax_group__rate'
        ))
        barcodes_data = list(Barcode.objects.values('code', 'product_id', 'is_scale_code'))
        return render(request, 'revisions/revision_detail.html', {
            'revision': revision,
            'items_data': items_data,
            'products_data': products_data,
            'barcodes_data': barcodes_data,
            'can_complete': request.user.has_perm('revisions.change_revisionattributes'),
        })

    return render(request, 'revisions/revision_details.html', {
        'revision': revision,
        'items_data': items_data,
    })


@login_required
@permission_required('revisions.view_revisionattributes', raise_exception=True)
def revision_items_data(request, pk):
    """Polled every few seconds by revision_detail.html so a count entered
    on one computer shows up on another's screen without a manual reload."""
    revision = get_object_or_404(RevisionAttributes, pk=pk)
    items = revision.items.select_related('product').order_by('product__internal_code')
    return JsonResponse({
        'status': revision.status,
        'items': [_serialize_item(item) for item in items],
    })


@require_POST
@login_required
@permission_required('revisions.add_revisionattributes', raise_exception=True)
def revision_add_item(request, pk):
    """Adds `quantity` to this product's running count -- positive from a
    barcode scan, or positive/negative from the Found Qty cell's own
    editor (always typed from blank, see numberEditor in
    revision_detail.html and add_count's docstring for why: each counter
    types only what THEY just found, the server does the summing, so
    nobody needs to see or know what anyone else already entered)."""
    try:
        revision = RevisionAttributes.objects.get(pk=pk, status=RevisionAttributes.STATUS_OPEN)
    except RevisionAttributes.DoesNotExist:
        return JsonResponse({'error': _('This revision is no longer open.')}, status=409)

    product_id = request.POST.get('product_id')
    product = get_object_or_404(Product, pk=product_id)

    try:
        quantity = Decimal(request.POST.get('quantity', ''))
    except InvalidOperation:
        return JsonResponse({'error': _('Invalid quantity.')}, status=400)

    try:
        item = RevisionItems.objects.add_count(revision, product, quantity)
    except RevisionAttributes.DoesNotExist:
        return JsonResponse({'error': _('This revision is no longer open.')}, status=409)
    except ValueError as exc:
        return JsonResponse({'error': str(exc)}, status=400)

    item.product = product  # already have it -- skip the extra select_related query
    return JsonResponse(_serialize_item(item))


@require_POST
@login_required
@permission_required('revisions.add_revisionattributes', raise_exception=True)
def revision_set_item(request, pk):
    """Sets a product's found_quantity to an exact value -- an overwrite,
    not an add. The grid's Found Qty cell no longer calls this for
    ordinary typed corrections (see revision_add_item's docstring for
    why); the only remaining caller is revision_detail.html's
    addForEditing(), which uses it once, with quantity=0, to seed a
    freshly search-added product at zero. See
    RevisionItemsManager.set_count."""
    try:
        revision = RevisionAttributes.objects.get(pk=pk, status=RevisionAttributes.STATUS_OPEN)
    except RevisionAttributes.DoesNotExist:
        return JsonResponse({'error': _('This revision is no longer open.')}, status=409)

    product_id = request.POST.get('product_id')
    product = get_object_or_404(Product, pk=product_id)

    try:
        quantity = Decimal(request.POST.get('quantity', ''))
    except InvalidOperation:
        return JsonResponse({'error': _('Invalid quantity.')}, status=400)
    if quantity < 0:
        return JsonResponse({'error': _('Quantity cannot be negative.')}, status=400)

    try:
        item = RevisionItems.objects.set_count(revision, product, quantity)
    except RevisionAttributes.DoesNotExist:
        return JsonResponse({'error': _('This revision is no longer open.')}, status=409)
    item.product = product  # already have it -- skip the extra select_related query
    return JsonResponse(_serialize_item(item))


@require_POST
@login_required
@permission_required('revisions.add_revisionattributes', raise_exception=True)
def revision_remove_item(request, pk, item_id):
    # Locked and re-checked inside the same transaction as the delete --
    # same reasoning as RevisionItemsManager._lock_open_revision: Complete
    # could close the revision between an earlier, separate "is it open?"
    # check and the actual delete, otherwise silently removing a row from a
    # revision that's already been applied to stock.
    with transaction.atomic():
        try:
            revision = RevisionAttributes.objects.select_for_update().get(
                pk=pk, status=RevisionAttributes.STATUS_OPEN,
            )
        except RevisionAttributes.DoesNotExist:
            return JsonResponse({'error': _('This revision is no longer open.')}, status=409)

        deleted, _per_model = RevisionItems.objects.filter(pk=item_id, revision=revision).delete()

    if not deleted:
        return JsonResponse({'error': _('That row is already gone.')}, status=404)
    return JsonResponse({'ok': True})


@require_POST
@login_required
@permission_required('revisions.change_revisionattributes', raise_exception=True)
def revision_rename(request, pk):
    """Renames a revision -- allowed regardless of status (open, completed,
    or cancelled), unlike every other action here, since naming/relabeling
    something is a bookkeeping tweak, not a stock-affecting action."""
    revision = get_object_or_404(RevisionAttributes, pk=pk)
    revision.name = request.POST.get('name', '').strip()
    revision.save(update_fields=['name'])
    return redirect('revision_view', pk=revision.pk)


@require_POST
@login_required
@permission_required('revisions.change_revisionattributes', raise_exception=True)
def revision_cancel(request, pk):
    """Abandons an open revision -- no stock changes at all, since Complete
    is the only thing that ever touches Product.quantity. The counted rows
    are kept (not deleted) for reference on the read-only summary page,
    same "don't erase what happened, just mark it discarded" reasoning as
    everywhere else in the app that keeps a trail instead of hard-deleting."""
    with transaction.atomic():
        revision = get_object_or_404(
            RevisionAttributes.objects.select_for_update(), pk=pk, status=RevisionAttributes.STATUS_OPEN
        )
        revision.status = RevisionAttributes.STATUS_CANCELLED
        revision.completed_by = request.user
        revision.completed_at = timezone.now()
        revision.save(update_fields=['status', 'completed_by', 'completed_at'])

    return redirect('revision_view', pk=revision.pk)


@require_POST
@login_required
@permission_required('revisions.change_revisionattributes', raise_exception=True)
def revision_complete(request, pk):
    with transaction.atomic():
        revision = get_object_or_404(
            RevisionAttributes.objects.select_for_update(), pk=pk, status=RevisionAttributes.STATUS_OPEN
        )
        for item in revision.items.select_related('product'):
            product = Product.objects.select_for_update().get(pk=item.product_id)
            item.quantity_before_complete = product.quantity
            item.save(update_fields=['quantity_before_complete'])
            if product.quantity != item.found_quantity:
                product.quantity = item.found_quantity
                product.save(update_fields=['quantity'])

        revision.status = RevisionAttributes.STATUS_COMPLETED
        revision.completed_by = request.user
        revision.completed_at = timezone.now()
        revision.save(update_fields=['status', 'completed_by', 'completed_at'])

    return redirect('revision_view', pk=revision.pk)


class RevisionListView(LoginRequiredMixin, StaffPermissionRequiredMixin, ListView):
    permission_required = 'revisions.view_revisionattributes'
    model = RevisionAttributes
    template_name = 'revisions/revision_list.html'
    context_object_name = 'revisions'

    def get_queryset(self):
        return RevisionAttributes.objects.select_related('started_by', 'completed_by').annotate(
            item_count=Count('items')
        ).order_by('-started_at')

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['revisions_data'] = [
            {
                'id': revision.pk,
                'name': revision.name,
                'status': revision.get_status_display(),
                'started_by': str(revision.started_by),
                'started_at': revision.started_at.strftime('%Y-%m-%d %H:%M'),
                'completed_by': str(revision.completed_by) if revision.completed_by else '',
                'completed_at': revision.completed_at.strftime('%Y-%m-%d %H:%M') if revision.completed_at else '',
                'item_count': revision.item_count,
                'view_url': reverse('revision_view', kwargs={'pk': revision.pk}),
            }
            for revision in context['revisions']
        ]
        return context
