from datetime import date, datetime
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
from django.views.decorators.clickjacking import xframe_options_sameorigin
from django.views.decorators.http import require_GET, require_POST

from .card_actions import card_actions, current_rights, extend_card, staff_entry
from .mist import TAG_CODE_RE, MistError
from .models import CardChange, Trainer
from .services import (CheckRefused, card_overview, check_instructor, desk_reader_poll, find_cards_by_name,
                       last_tapped_card, name_search_words, recent_events)


def reception_now():
    """Local time of the reception PC (naive), the same clock MISTd writes
    its dates in. The shop's zone is FISCAL_DEVICE_TIME_ZONE (TIME_ZONE is
    UTC), like everywhere else in STORA that needs "today" at the shop."""
    return timezone.now().astimezone(ZoneInfo(settings.FISCAL_DEVICE_TIME_ZONE)).replace(tzinfo=None)


MIST_DOWN = gettext_noop('The turnstile program (MISTd) is not answering, so the card cannot be checked. '
              'It has to be running as a service on the reception PC.')


# Same-origin framing: the cash register opens this page in its own window.
@xframe_options_sameorigin
@login_required
@permission_required('sales.add_saleattributes', raise_exception=True)
def card_check(request):
    """Card check: scan a wristband, see its rights, check an instructor.
    The history is there too, behind a button."""
    code = (request.GET.get('code') or '').strip()
    # embed=1: opened inside the cash register's window (sale_add), so no
    # menu bar and no way off the page -- the cart stays where it was.
    context = {'code': code, 'overview': None, 'error': None, 'embedded': request.GET.get('embed') == '1'}
    desk = desk_reader_poll()
    context['desk_reader'] = desk['reader']
    context['desk_reader_message'] = desk['message']
    context['desk_last_id'] = desk['last_id']
    if code:
        try:
            _fill_card_check(context, code, reception_now())
        except MistError:
            context['error'] = _(MIST_DOWN)
    return render(request, 'access/card_check.html', context)


def _fill_card_check(context, text, now):
    """The box takes a card code or a holder's name (a customer who forgot
    the card). A code opens the card; a name lists the matching cards, and a
    single match opens straight away. A word that only looks like a code
    ("Dade" is hex too) and finds no card is tried as a name."""
    is_code = bool(TAG_CODE_RE.match(text))
    if is_code:
        overview = card_overview(text, now)
        has_digit = any(ch.isdigit() for ch in text)
        if overview['rights'] or overview['history'] or has_digit:
            _show_overview(context, overview, now)
            return
    if not name_search_words(text):
        context['error'] = _('Write at least 2 letters of the name, or scan the card.')
        return
    found = find_cards_by_name(text, now)
    if len(found) == 1:
        _show_overview(context, card_overview(found[0]['code'], now), now)
        return
    context['name_searched'] = True
    context['name_search'] = text
    context['name_results'] = found


def _show_overview(context, overview, now):
    context['overview'] = overview
    context['actions'] = card_actions(overview, now.date())
    context['main'] = main_pass(overview)
    context['rights_data'] = overview['rights']
    context['history_data'] = with_period_changes(overview['history'], overview['code'],
                                                  (overview['card'] or {}).get('name') or '')
    context['holders_data'] = overview['holders']
    context['live_rights'] = sum(r['status'] in LIVE_STATUSES for r in overview['rights'])
    context['old_rights'] = len(overview['rights']) - context['live_rights']


LIVE_STATUSES = ('active', 'locked', 'not_yet')


def with_period_changes(history, code, holder):
    """The card's history with STORA's period changes ("Change period")
    put in at their time: MISTd itself keeps no event for them.
    (Staff entries are MISTd 'dec' events, already in the history.)"""
    zone = ZoneInfo(settings.FISCAL_DEVICE_TIME_ZONE)
    rows = list(history)
    for change in CardChange.objects.filter(card_code=code, kind=CardChange.EXTEND).select_related('made_by'):
        when = change.created_at.astimezone(zone)

        def period(start, end):
            return ' – '.join(d.strftime('%d.%m.%Y') for d in (start, end) if d)

        if change.new_valid_from:
            detail = '%s → %s' % (period(change.old_valid_from, change.old_valid_to),
                                  period(change.new_valid_from, change.new_valid_to))
        else:
            detail = '%s → %s' % (period(None, change.old_valid_to), period(None, change.new_valid_to))
        if change.made_by:
            detail += ' (%s)' % change.made_by.get_username()
        rows.append({
            'id': None, 'date': when.strftime('%d.%m.%Y'), 'time': when.strftime('%H:%M:%S'),
            'event': 'period', 'event_label': _('Period changed'), 'detail': detail, 'service': '',
            'holder': holder, 'place': 'STORA',
        })

    def key(row):
        try:
            return datetime.strptime(f"{row['date']} {row['time']}", '%d.%m.%Y %H:%M:%S')
        except ValueError:
            return datetime.min
    return sorted(rows, key=key, reverse=True)


def main_pass(overview):
    """The card's current pass for the big box at the top: its service,
    period, visits left (and today's), and the trainings left when it comes
    with an instructor. None when the card has no pass."""
    pass_, own = current_rights(overview['rights'])
    if not pass_:
        return None
    coach = next((r for r in own if r['kind'] == 'svc'), None)
    return {
        'service': pass_['service'],
        'from': pass_['valid_from'],
        'to': pass_['valid_to'],
        'left': pass_['left'],
        'bought': pass_['bought'],
        'per_day': pass_['per_day'],
        'left_today': pass_['left_today'],
        'coach_left': coach['left'] if coach else None,
        'coach_bought': coach['bought'] if coach else None,
    }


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
    params = {'code': code}
    if request.POST.get('embed') == '1':
        params['embed'] = '1'
    return redirect(reverse('card_check') + '?' + urlencode(params))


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


def _back_to_card(request, code):
    params = {'code': code}
    if request.POST.get('embed') == '1':
        params['embed'] = '1'
    return redirect(reverse('card_check') + '?' + urlencode(params))


@login_required
@permission_required('sales.add_saleattributes', raise_exception=True)
@require_POST
def card_extend(request):
    """"Extend": a new end date for the card's current pass."""
    code = (request.POST.get('code') or '').strip().upper()
    try:
        new_to = date.fromisoformat(request.POST.get('new_to') or '')
    except ValueError:
        messages.error(request, _('Pick the new end date.'))
        return _back_to_card(request, code)
    try:
        new_from = date.fromisoformat(request.POST['new_from']) if request.POST.get('new_from') else None
    except ValueError:
        new_from = None
    try:
        change = extend_card(code, request.POST.get('entity_id'), new_to, request.user, reception_now(),
                             new_from=new_from)
    except CheckRefused as exc:
        messages.error(request, str(exc))
    except MistError:
        messages.error(request, _(MIST_DOWN))
    else:
        if change.new_valid_from:
            messages.success(request, _('Card %(code)s now runs from %(start)s to %(date)s.') % {
                'code': code, 'start': change.new_valid_from.strftime('%d.%m.%Y'),
                'date': change.new_valid_to.strftime('%d.%m.%Y')})
        else:
            messages.success(request, _('Card %(code)s now runs until %(date)s.') % {
                'code': code, 'date': change.new_valid_to.strftime('%d.%m.%Y')})
    return _back_to_card(request, code)


@login_required
@permission_required('sales.add_saleattributes', raise_exception=True)
@require_POST
def card_staff_entry(request):
    """"Staff entry": one visit off without passing the turnstile."""
    code = (request.POST.get('code') or '').strip().upper()
    try:
        change = staff_entry(code, int(request.POST.get('pass_id') or 0), request.user, reception_now())
    except (TypeError, ValueError):
        messages.error(request, _('The request was not complete. Scan the card again.'))
    except CheckRefused as exc:
        messages.error(request, str(exc))
    except MistError:
        messages.error(request, _(MIST_DOWN))
    else:
        messages.success(request, _('One visit taken off. %(left)s left.') % {'left': change.visits_left})
    return _back_to_card(request, code)


@login_required
@permission_required('sales.view_saleattributes', raise_exception=True)
def visits_report(request):
    """Pool report for a period: trainers, clients, services (see reports.py)."""
    from STORA.reports.forms import ReportPeriodForm
    from .reports import visits_report as build

    today = reception_now().date()
    default_start = today.replace(day=1)
    form = ReportPeriodForm(request.GET or None, initial={'start_date': default_start, 'end_date': today})
    start, end = default_start, today
    if form.is_valid():
        start, end = form.cleaned_data['start_date'], form.cleaned_data['end_date']
        if end < start:
            start, end = end, start
    context = {'form': form, 'start_date': start, 'end_date': end, 'report': None, 'error': None}
    try:
        context['report'] = build(start, end)
    except MistError:
        context['error'] = _(MIST_DOWN)
    return render(request, 'access/visits_report.html', context)


@login_required
@permission_required('sales.add_saleattributes', raise_exception=True)
def recent_events_view(request):
    """The last events on every turnstile and at the desk, newest first.
    The page asks again every few seconds (?format=json) to stay current."""
    events, error = [], None
    try:
        events = recent_events(now=reception_now())
    except MistError:
        error = _(MIST_DOWN)
    if request.GET.get('format') == 'json':
        return JsonResponse({'events': events, 'error': error})
    return render(request, 'access/recent_events.html', {'events': events, 'error': error})
