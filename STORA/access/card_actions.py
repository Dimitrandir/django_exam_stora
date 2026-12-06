"""What the cashier can do with a card on the Card check screen, besides
checking an instructor (that one is services.check_instructor):

- Change period ("Extend"): a new end date for the card's current pass (and
  its instructor right); on a card nobody has used yet, a new start too (a
  card loaded from the wrong day). No money, no receipt.
- Staff entry: take one visit off the pass without the person passing the
  turnstile -- MISTd's own 'dec' event, the same as the old cashier's.
- Renew: sell the same package again for the next period. That is a normal
  sale at the register (STORA.access.cards), so here only the offer is built:
  which package, which card, from when.
- Undo: take back today's instructor check or turnstile entry (the child did
  not swim after all) -- the training / visit goes back onto the card.
- Stop the service: switch the current pass off without a refund, so a new
  one can be sold onto the card (a storno does the same with money back).
- Add a trainer: the same hand-over to the register, with an instructor
  service package onto a card whose pass runs now (written next to the
  pass, see cards.write_service).

Every write is checked again against MISTd right before it happens, the way
check_instructor does it, and leaves a CardChange row (who and when).
"""
import json
import socket
from datetime import date, datetime, time, timedelta

from django.conf import settings
from django.utils.translation import gettext as _

from .mist import MistClient, datetime_to_timelog, timelog_to_datetime
from .models import AccessPackage, CardChange, CardSale, EventUndo, InstructorCheck
from .services import CheckRefused, _int, daily_left, is_locked_pass, refunded_tag_ids, tag_status

LIVE = ('active', 'locked', 'not_yet')


def _day_end(day):
    return datetime.combine(day, time(23, 59, 59))


def current_rights(rights):
    """The rights of the card's current pass: the newest pass that still runs
    (or waits for an instructor / has not started), else the newest pass at
    all, together with the instructor rights sold with it (same MISTd card)."""
    passes = [r for r in rights if r['kind'] == 'rfid']
    if not passes:
        return None, []
    live = [r for r in passes if r['status'] in LIVE]
    pass_ = max(live or passes, key=lambda r: r['id'])
    return pass_, [r for r in rights if r['entity_id'] == pass_['entity_id'] and r['kind'] in ('rfid', 'svc')]


def card_actions(overview, today):
    """What the action buttons on the Card check screen offer for this card,
    or None when the card has no pass at all."""
    pass_, own = current_rights(overview['rights'])
    # Nothing to do with a pass that was refunded or cancelled: a new card
    # is a new sale.
    if not pass_ or pass_['status'] in ('refunded', 'cancelled'):
        return None
    ends = max([r['ends'] for r in own if r['ends']], default=None)
    end_day = ends.date() if ends else None
    starts = min([r['starts'] for r in own if r.get('starts')], default=None)
    start_day = starts.date() if starts else None
    unused = all(r['left'] == r['bought'] for r in own)

    if pass_['status'] != 'active':
        entry_reason = _('The pass is not valid now.') if pass_['status'] != 'locked' else _(
            'Check the instructor first.')
    elif pass_['left'] <= 0:
        entry_reason = _('The pass has no visits left.')
    elif pass_['per_day'] and pass_['left_today'] == 0:
        entry_reason = _('No more entries are allowed today.')
    else:
        entry_reason = ''

    renew = None
    package = (AccessPackage.objects.filter(mist_price_list_id=pass_['price_list_id'], is_active=True,
                                            kind=AccessPackage.PASS, product__isnull=False)
               .select_related('product').first())
    if package:
        start = max(today, end_day + timedelta(days=1)) if end_day else today
        renew = {
            'product': package.product_id, 'package': package.name, 'code': overview['code'],
            'name': (overview['card'] or {}).get('name') or '', 'from': start.isoformat(),
            'to': (start + timedelta(days=max(package.days, 1) - 1)).isoformat(),
        }
    # A trainer onto a pass that runs now (a coached pass already has one).
    trainers = []
    if pass_['status'] == 'active' and not any(r['kind'] == 'svc' for r in own):
        for svc in (AccessPackage.objects.filter(kind=AccessPackage.SERVICE, is_active=True, product__isnull=False)
                    .select_related('product')):
            trainers.append({
                'name': svc.name, 'price': svc.product.sell_price,
                'json': json.dumps({
                    'product': svc.product_id, 'package': svc.name, 'code': overview['code'],
                    'name': (overview['card'] or {}).get('name') or '', 'from': today.isoformat(),
                    'to': (today + timedelta(days=max(svc.days, 1) - 1)).isoformat(),
                }, ensure_ascii=False),
            })
    return {
        'entity_id': pass_['entity_id'],
        'trainers': trainers,
        'pass_id': pass_['id'],
        'service': pass_['service'],
        'ends': end_day,
        'ends_iso': end_day.isoformat() if end_day else '',
        'starts': start_day,
        'starts_iso': start_day.isoformat() if start_day else '',
        # The start moves only while nobody has used the card: no entry, no
        # instructor check, no staff entry.
        'can_move_start': unused and bool(start_day),
        # A running (or not yet started / waiting) pass can be stopped, so a
        # new one can be sold onto the card.
        'can_stop': pass_['status'] in LIVE,
        'min_date': today.isoformat(),
        'entry_reason': str(entry_reason),
        'renew': renew,
        'renew_json': json.dumps(renew, ensure_ascii=False) if renew else '',
    }


def extend_card(code, entity_id, new_to, user, now, client=None, new_from=None):
    """Changes the period of one MISTd card (pass + its instructor rights):
    the end moves to the end of `new_to`, and with `new_from` (only on a card
    nobody has used yet) the start moves to the start of that day. A coached
    pass written "locked" stays locked: its sale line gets the new dates, and
    the instructor check keeps opening it day by day. Returns the CardChange."""
    client = client or MistClient()
    code = (code or '').strip().upper()
    entity_id = _int(entity_id)
    if not isinstance(new_to, date) or new_to < now.date():
        raise CheckRefused(_('The new end date cannot be in the past.'))
    tags = [t for t in client.query('AccessTags', f"TagCode='{code}' AND PassingEntity={entity_id}")
            if (t.get('TagCode') or '').upper() == code and _int(t.get('PassingEntity')) == entity_id
            and t.get('TagType') in ('rfid', 'svc')] if entity_id else []
    # A right refunded (storno) stays off: extending must not bring it back.
    refunded = refunded_tag_ids([t.get('ID') for t in tags])
    tags = [t for t in tags if _int(t.get('ID')) not in refunded]
    if not tags:
        raise CheckRefused(_('This pass is not on card %(code)s.') % {'code': code})
    entity = client.get('PassingEntities', entity_id)
    if entity and _int(entity.get('EntInvalid')):
        raise CheckRefused(_('The card is cancelled.'))

    svc_tags = [t for t in tags if t.get('TagType') == 'svc']
    today_end = _day_end(now.date())
    rows = {_int(t['ID']): client.get('SaleDocumentRows', t.get('PriceListID')) or {} for t in tags}

    def locked(tag):
        # Locked (or opened just for today) by the instructor rule.
        tag_to = timelog_to_datetime(tag.get('ValidTo'))
        return tag.get('TagType') == 'rfid' and svc_tags and tag_to and tag_to <= today_end

    old_ends, old_starts = [], []
    for tag in tags:
        row = rows[_int(tag['ID'])]
        for value in (tag.get('ValidTo'), row.get('ValidTo')):
            if timelog_to_datetime(value):
                old_ends.append(timelog_to_datetime(value))
        start = timelog_to_datetime(row.get('ValidFrom')) or (
            None if locked(tag) else timelog_to_datetime(tag.get('ValidFrom')))
        if start:
            old_starts.append(start)
    old_to = max(old_ends).date() if old_ends else None
    old_from = min(old_starts).date() if old_starts else None

    move_start = isinstance(new_from, date) and new_from != old_from
    if move_start:
        if any((_int(t.get('VisitCount')) or 0) != (_int(t.get('StartCount')) or 0) for t in tags):
            raise CheckRefused(_('The start can be moved only before the card is used for the first time.'))
        if new_from < now.date():
            raise CheckRefused(_('The new start date cannot be in the past.'))
        if new_to < new_from:
            raise CheckRefused(_('The end date cannot be before the start date.'))

    end_tl = datetime_to_timelog(_day_end(new_to))
    start_tl = datetime_to_timelog(datetime.combine(new_from, time.min)) if move_start else None
    for tag in tags:
        row = rows[_int(tag['ID'])]
        if not locked(tag):
            client.update('AccessTags', tag['ID'], {'ValidTo': end_tl, **({'ValidFrom': start_tl} if start_tl else {})})
        if row.get('ID'):
            client.update('SaleDocumentRows', row['ID'], {'ValidTo': end_tl,
                                                          **({'ValidFrom': start_tl} if start_tl else {})})

    sales = CardSale.objects.filter(mist_entity_id=entity_id)
    sales.update(valid_to=new_to)
    if move_start:
        sales.update(valid_from=new_from)
    return CardChange.objects.create(made_by=user, kind=CardChange.EXTEND, card_code=code, mist_entity_id=entity_id,
                                     old_valid_to=old_to, new_valid_to=new_to,
                                     old_valid_from=old_from if move_start else None,
                                     new_valid_from=new_from if move_start else None)


def staff_entry(code, pass_id, user, now, client=None):
    """One visit off the pass without passing the turnstile ("служебен вход"):
    a 'dec' event in MISTd's AccessLog and the visit (and today's entry)
    counted on the pass. Returns the CardChange."""
    client = client or MistClient()
    code = (code or '').strip().upper()
    tag = client.get('AccessTags', pass_id)
    if not tag or tag.get('TagType') != 'rfid' or (tag.get('TagCode') or '').upper() != code:
        raise CheckRefused(_('This pass is not on card %(code)s.') % {'code': code})
    entity = client.get('PassingEntities', tag.get('PassingEntity'))
    status = tag_status(tag, entity, now)
    if status != 'active':
        svc = [t for t in client.query('AccessTags', f"TagCode='{code}' AND TagType='svc' AND "
                                                     f"PassingEntity={_int(tag.get('PassingEntity'))}")
               if t.get('TagType') == 'svc']
        if is_locked_pass(tag, svc, now):
            raise CheckRefused(_('Check the instructor first.'))
        raise CheckRefused(_('The pass is not valid now.'))
    left = _int(tag.get('VisitCount')) or 0
    if left <= 0:
        raise CheckRefused(_('The pass has no visits left.'))
    per_day, left_today = daily_left(tag, now)
    if per_day and left_today == 0:
        raise CheckRefused(_('No more entries are allowed today.'))

    now_tl = datetime_to_timelog(now)
    log_id = client.next_key()
    client.insert('AccessLog', {
        'ID': log_id, 'EventWhat': 'dec', 'EventKind': 'rfid', 'EventTime': now_tl, 'Location': '',
        'NodeName': 'UI', 'SiteID': settings.MIST_SITE_ID, 'Computer': socket.gethostname(),
        'TagCode': code, 'PassingEntity': str(_int(tag.get('PassingEntity'))), 'PassingDir': 0,
        'Destination': str(_int(tag.get('PriceListID'))),
        'More': json.dumps({'user': getattr(user, 'username', '')}, ensure_ascii=False),
    })
    mark = timelog_to_datetime(tag.get('CirMark'))
    used_today = (_int(tag.get('CirRem')) or 0) if mark and mark.date() == now.date() else 0
    client.update('AccessTags', tag['ID'], {'VisitCount': left - 1, 'CirMark': now_tl, 'CirRem': used_today + 1})
    return CardChange.objects.create(made_by=user, kind=CardChange.STAFF_ENTRY, card_code=code,
                                     mist_entity_id=_int(tag.get('PassingEntity')), visits_left=left - 1,
                                     mist_log_id=log_id)


def _day_start(day):
    return datetime.combine(day, time.min)


def undo_event(code, log_id, user, now, client=None):
    """Takes back one of today's instructor checks or turnstile entries:
    the training (or the visit, and today's entry) goes back onto the right
    the event used, and the event is marked undone so the reports leave it
    out. A check that opened a coached pass for the day locks the pass again
    when no other check of today keeps it open. Returns the EventUndo."""
    client = client or MistClient()
    code = (code or '').strip().upper()
    log = client.get('AccessLog', log_id)
    if not log or (log.get('TagCode') or '').upper() != code:
        raise CheckRefused(_('This event is not on card %(code)s.') % {'code': code})
    what = log.get('EventWhat')
    is_entry = what == 'pass' and not _int(log.get('PassingDir')) and log.get('NodeName') != 'UI'
    if what != 'check' and not is_entry:
        raise CheckRefused(_('Only an instructor check or an entry can be undone.'))
    when = timelog_to_datetime(log.get('EventTime'))
    if not when or when.date() != now.date():
        raise CheckRefused(_('Only today\'s events can be undone.'))
    if EventUndo.objects.filter(mist_log_id=_int(log_id)).exists():
        raise CheckRefused(_('This event was already undone.'))

    tags = client.query('AccessTags', f"TagCode='{code}' ORDER BY ID DESC LIMIT 60")
    used = [t for t in tags if (t.get('TagCode') or '').upper() == code
            and _int(t.get('PriceListID')) == _int(log.get('Destination'))]
    if not used:
        raise CheckRefused(_('The right this event used is not on the card any more.'))
    tag = used[0]
    left, bought = _int(tag.get('VisitCount')) or 0, _int(tag.get('StartCount')) or 0
    changes = {'VisitCount': min(left + 1, bought) if bought else left + 1}
    mark = timelog_to_datetime(tag.get('CirMark'))
    if mark and mark.date() == now.date() and (_int(tag.get('CirRem')) or 0) > 0:
        changes['CirRem'] = _int(tag.get('CirRem')) - 1
    client.update('AccessTags', tag['ID'], changes)

    relocked = False
    if what == 'check':
        relocked = _relock_if_last_check(client, tags, tag, _int(log_id), now)
    return EventUndo.objects.create(made_by=user, card_code=code, event=EventUndo.CHECK if what == 'check'
                                    else EventUndo.ENTRY, mist_log_id=_int(log_id), mist_tag_id=_int(tag['ID']),
                                    relocked=relocked)


def _relock_if_last_check(client, tags, svc, log_id, now):
    """After a check is undone: the pass STORA opened for today goes back to
    locked, unless another (not undone) check of today still holds it open."""
    entity = _int(svc.get('PassingEntity'))
    passes = sorted([t for t in tags if t.get('TagType') == 'rfid' and _int(t.get('PassingEntity')) == entity],
                    key=lambda t: _int(t.get('ID')) or 0, reverse=True)
    if not passes:
        return False
    pass_ = passes[0]
    pass_to = timelog_to_datetime(pass_.get('ValidTo'))
    if not pass_to or pass_to.date() != now.date():
        return False   # not a pass opened just for today
    today_checks = InstructorCheck.objects.filter(rfid_tag_id=_int(pass_['ID']),
                                                  created_at__gte=now_aware_day_start(now))
    if not today_checks.filter(unlocked=True).exists():
        return False   # STORA did not open it today (an old cashier's card)
    undone = set(EventUndo.objects.values_list('mist_log_id', flat=True)
                 .filter(mist_log_id__in=today_checks.values_list('mist_log_id', flat=True)))
    if today_checks.exclude(mist_log_id=log_id).exclude(mist_log_id__in=undone).exists():
        return False
    yesterday = now.date() - timedelta(days=1)
    client.update('AccessTags', pass_['ID'], {'ValidFrom': datetime_to_timelog(_day_start(yesterday)),
                                              'ValidTo': datetime_to_timelog(_day_end(yesterday))})
    return True


def now_aware_day_start(now):
    """The start of `now`'s day (reception local time) as an aware datetime,
    for filtering STORA's own records (stored in UTC)."""
    from zoneinfo import ZoneInfo
    return datetime.combine(now.date(), time.min).replace(tzinfo=ZoneInfo(settings.FISCAL_DEVICE_TIME_ZONE))


def live_rights_on_card(code, now, client):
    """The rights on a card that still run (or wait for a trainer, or have
    not started): (service name, end date) each. A refunded one does not."""
    tags = [t for t in client.query('AccessTags', f"TagCode='{code}' AND ValidTo>={datetime_to_timelog(now)} "
                                                  f"AND VisitCount>0 ORDER BY ID DESC LIMIT 60")
            if (t.get('TagCode') or '').upper() == code and t.get('TagType') in ('rfid', 'svc')
            and (_int(t.get('VisitCount')) or 0) > 0 and (timelog_to_datetime(t.get('ValidTo')) or now) >= now]
    refunded = refunded_tag_ids([t.get('ID') for t in tags])
    found = []
    for tag in tags:
        if _int(tag.get('ID')) in refunded:
            continue
        row = client.get('SaleDocumentRows', tag.get('PriceListID')) or {}
        item = client.get('PriceList', row.get('PriceListID')) if row.get('PriceListID') else None
        found.append(((item or {}).get('SvcName') or '', timelog_to_datetime(tag.get('ValidTo')).date()))
    return found


def stop_pass(code, entity_id, user, now, client=None):
    """"Stop the service": the card's current pass (and its instructor
    rights) end yesterday, the way a storno switches a card off, but without
    any money -- so a new pass can be sold onto the card. Visits are kept,
    the history shows how much was used. Returns the CardChange."""
    client = client or MistClient()
    code = (code or '').strip().upper()
    entity_id = _int(entity_id)
    tags = [t for t in client.query('AccessTags', f"TagCode='{code}' AND PassingEntity={entity_id}")
            if (t.get('TagCode') or '').upper() == code and _int(t.get('PassingEntity')) == entity_id
            and t.get('TagType') in ('rfid', 'svc')] if entity_id else []
    refunded = refunded_tag_ids([t.get('ID') for t in tags])
    tags = [t for t in tags if _int(t.get('ID')) not in refunded]
    if not tags:
        raise CheckRefused(_('This pass is not on card %(code)s.') % {'code': code})
    end = _day_end(now.date() - timedelta(days=1))
    end_tl = datetime_to_timelog(end)
    old_ends = []
    for tag in tags:
        row = client.get('SaleDocumentRows', tag.get('PriceListID')) or {}
        for target, table, value in ((tag, 'AccessTags', tag.get('ValidTo')), (row, 'SaleDocumentRows', row.get('ValidTo'))):
            ends = timelog_to_datetime(value)
            if ends:
                old_ends.append(ends)
            if target.get('ID') and (ends is None or ends > end):
                client.update(table, target['ID'], {'ValidTo': end_tl})
    client.update('PassingEntities', entity_id, {'EntInvalid': 1})
    old_to = max(old_ends).date() if old_ends else None
    return CardChange.objects.create(made_by=user, kind=CardChange.STOP, card_code=code, mist_entity_id=entity_id,
                                     old_valid_to=old_to, new_valid_to=end.date())
