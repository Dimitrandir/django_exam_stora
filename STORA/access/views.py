from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required, permission_required
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _, gettext_noop
from django.views.decorators.http import require_GET, require_POST

from .mist import MistError
from .models import Trainer
from .services import CheckRefused, card_overview, check_instructor, desk_reader_poll, last_tapped_card


def reception_now():
    """Local time of the reception PC (naive), the same clock MISTd writes
    its dates in. The shop's zone is FISCAL_DEVICE_TIME_ZONE (TIME_ZONE is
    UTC), like everywhere else in STORA that needs "today" at the shop."""
    return timezone.now().astimezone(ZoneInfo(settings.FISCAL_DEVICE_TIME_ZONE)).replace(tzinfo=None)


MIST_DOWN = gettext_noop('The turnstile program (MISTd) is not answering, so the card cannot be checked. '
              'It has to be running as a service on the reception PC.')


@login_required
@permission_required('sales.add_saleattributes', raise_exception=True)
def card_check(request):
    """Card check: scan a wristband, see its rights, check an instructor.
    The history is there too, behind a button."""
    code = (request.GET.get('code') or '').strip()
    context = {'code': code, 'overview': None, 'error': None}
    desk = desk_reader_poll()
    context['desk_reader'] = desk['reader']
    context['desk_reader_message'] = desk['message']
    context['desk_last_id'] = desk['last_id']
    if code:
        try:
            overview = card_overview(code, reception_now())
        except ValueError:
            context['error'] = _('"%(code)s" is not a card code. Scan the card again.') % {'code': code}
        except MistError:
            context['error'] = _(MIST_DOWN)
        else:
            context['overview'] = overview
            context['rights_data'] = overview['rights']
            context['history_data'] = overview['history']
    return render(request, 'access/card_check.html', context)


@login_required
@permission_required('sales.add_saleattributes', raise_exception=True)
@require_POST
def instructor_check(request):
    code = (request.POST.get('code') or '').strip().upper()
    trainer = get_object_or_404(Trainer, pk=request.POST.get('trainer'), is_active=True)
    try:
        svc_tag_id = int(request.POST.get('svc_tag_id'))
        check = check_instructor(code, svc_tag_id, trainer, request.user, reception_now())
    except (TypeError, ValueError):
        messages.error(request, _('The request was not complete. Scan the card again.'))
    except CheckRefused as exc:
        messages.error(request, str(exc))
    except MistError:
        messages.error(request, _(MIST_DOWN))
    else:
        if check.unlocked:
            messages.success(request, _('%(trainer)s checked. The turnstile is open for this card until the end '
                                        'of the day.') % {'trainer': trainer.name})
        else:
            messages.success(request, _('%(trainer)s checked.') % {'trainer': trainer.name})
    return redirect(reverse('card_check') + '?' + urlencode({'code': code}))


@login_required
@permission_required('sales.add_saleattributes', raise_exception=True)
@require_GET
def tapped_card(request):
    """JSON for the "Tap the card on the turnstile" button (polled by the page)."""
    after = request.GET.get('after')
    try:
        return JsonResponse(last_tapped_card(int(after) if after else None))
    except ValueError:
        return JsonResponse({'error': 'bad after'}, status=400)
    except MistError:
        return JsonResponse({'error': _(MIST_DOWN)}, status=503)


@login_required
@permission_required('sales.add_saleattributes', raise_exception=True)
@require_GET
def desk_reader_card(request):
    """JSON for the Card check page: a card touched to the desk reader, and
    whether the reader works (polled about twice a second)."""
    after = request.GET.get('after')
    try:
        return JsonResponse(desk_reader_poll(int(after) if after else None))
    except ValueError:
        return JsonResponse({'error': 'bad after'}, status=400)


@login_required
@permission_required('sales.add_saleattributes', raise_exception=True)
@require_GET
def card_brief(request):
    """JSON for the card window of the cash register: who the card belongs
    to and which rights are still running on it (a warning before selling a
    second pass onto the same card)."""
    code = (request.GET.get('code') or '').strip()
    try:
        overview = card_overview(code, reception_now())
    except ValueError:
        return JsonResponse({'error': _('"%(code)s" is not a card code. Scan the card again.') % {'code': code}},
                            status=400)
    except MistError:
        return JsonResponse({'error': _(MIST_DOWN)}, status=503)
    card = overview['card'] or {}
    active = [{'service': r['service'], 'kind': str(r['kind_label']), 'valid_to': r['valid_to'], 'left': r['left'],
               'status': r['status']}
              for r in overview['rights'] if r['status'] in ('active', 'locked', 'not_yet')]
    return JsonResponse({'code': overview['code'], 'name': card.get('name') or '', 'active': active})
