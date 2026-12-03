from zoneinfo import ZoneInfo

from django.conf import settings
from django.contrib.auth.decorators import login_required, permission_required
from django.shortcuts import render
from django.utils import timezone
from django.utils.translation import gettext as _

from .mist import MistError
from .services import card_overview


def reception_now():
    """Local time of the reception PC (naive), the same clock MISTd writes
    its dates in. The shop's zone is FISCAL_DEVICE_TIME_ZONE (TIME_ZONE is
    UTC), like everywhere else in STORA that needs "today" at the shop."""
    return timezone.now().astimezone(ZoneInfo(settings.FISCAL_DEVICE_TIME_ZONE)).replace(tzinfo=None)


@login_required
@permission_required('sales.add_saleattributes', raise_exception=True)
def card_check(request):
    """Card check: scan a wristband, see its rights and its history in MISTd.
    Read-only for now (instructor check and the other desk actions come in
    later steps)."""
    code = (request.GET.get('code') or '').strip()
    context = {'code': code, 'overview': None, 'error': None}
    if code:
        try:
            overview = card_overview(code, reception_now())
        except ValueError:
            context['error'] = _('"%(code)s" is not a card code. Scan the card again.') % {'code': code}
        except MistError:
            context['error'] = _('The turnstile program (MISTd) is not answering, so the card cannot be checked. '
                                 'It has to be running as a service on the reception PC.')
        else:
            context['overview'] = overview
            context['rights_data'] = overview['rights']
            context['history_data'] = overview['history']
    return render(request, 'access/card_check.html', context)
