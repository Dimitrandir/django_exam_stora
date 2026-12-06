"""Builds the "Card check" picture of one wristband from MISTd's tables.

Read-only. Everything comes from the MISTd API (see mist.py); nothing is
stored in STORA yet. The table/field meanings were worked out from the live
database copies, see analysis/RACS_база_данни.md and RACS_рецепта_продажба.md:

- AccessTags: one row per right on the wristband. TagType 'rfid' = the pass
  itself (visits), 'svc' = an instructor service attached to it, 'ticket' =
  a one-off ticket. PriceListID points to a SaleDocumentRows row (the sale
  line), whose own PriceListID points to the PriceList item (the name).
  StartCount = visits bought, VisitCount = visits left, CirCnt = max per day
  (0 = no daily limit), CirRem = used on the day of CirMark.
- PassingEntities: the card/visit the rights belong to (name in More.id.name).
- AccessLog: every turnstile/desk event. EventWhat pass/deny/check/dec/...,
  PassingDir 0 = in, 1 = out, Destination = the SaleDocumentRows id used.
"""
import json
import re
import socket
from datetime import datetime, time

from django.conf import settings
from django.db.models import Q
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from .mist import MistClient, TAG_CODE_RE, datetime_to_timelog, parse_more, timelog_to_datetime
from .models import CardSale, DeskReaderState, DeskReaderTap, InstructorCheck, InstructorService

RIGHTS_LIMIT = 60
HISTORY_LIMIT = 300

TAG_KIND_LABELS = {
    'rfid': _('Pass'),
    'svc': _('Instructor'),
    'ticket': _('Ticket'),
}

STATUS_LABELS = {
    'active': _('Active'),
    'not_yet': _('Not started yet'),
    'expired': _('Expired'),
    'used_up': _('Used up'),
    'cancelled': _('Cancelled'),
    'refunded': _('Refunded (storno)'),
    'locked': _('Waiting for an instructor'),
}

# Deny reasons MISTd writes into AccessLog.More. Unknown ones are shown as-is.
DENY_REASON_LABELS = {
    'no-tag': _('No valid right on the card'),
    'no-visits': _('No visits left'),
    'no-today': _('Not valid today'),
    'not-active': _('Card not active'),
    'schedule': _('Outside the schedule'),
    'anti-rep': _('Passed a moment ago'),
    'no-svc': _('Instructor not checked'),
}


def _int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _id_list(values):
    """Only real numeric ids go into an `ID IN (...)` clause."""
    ids = sorted({v for v in (_int(x) for x in values) if v})
    return ','.join(str(i) for i in ids)


def _fmt(dt, with_time=True):
    if not dt:
        return ''
    return dt.strftime('%d.%m.%Y %H:%M' if with_time else '%d.%m.%Y')


def _rows_by_id(client, table, ids, select='*'):
    id_text = _id_list(ids)
    if not id_text:
        return {}
    return {_int(r.get('ID')): r for r in client.query(table, f'ID IN ({id_text})', select=select)}


def tag_status(tag, entity, now):
    if entity and _int(entity.get('EntInvalid')):
        return 'cancelled'
    valid_from = timelog_to_datetime(tag.get('ValidFrom'))
    valid_to = timelog_to_datetime(tag.get('ValidTo'))
    if valid_from and now < valid_from:
        return 'not_yet'
    if valid_to and now > valid_to:
        return 'expired'
    if (_int(tag.get('VisitCount')) or 0) <= 0:
        return 'used_up'
    return 'active'


def is_locked_pass(tag, svc_tags, now):
    """A pass STORA wrote "locked" for an instructor service: the pass itself
    ended before today, but an instructor right of the same card is still
    running. An instructor check opens it for the day (see check_instructor)."""
    if tag.get('TagType') != 'rfid':
        return False
    valid_to = timelog_to_datetime(tag.get('ValidTo'))
    if not valid_to or valid_to >= datetime.combine(now.date(), time.min):
        return False
    for svc in svc_tags:
        if svc.get('PassingEntity') == tag.get('PassingEntity'):
            svc_to = timelog_to_datetime(svc.get('ValidTo'))
            if svc_to and svc_to >= now:
                return True
    return False


def daily_left(tag, now):
    """(max per day, left today) or (0, None) when there is no daily limit."""
    per_day = _int(tag.get('CirCnt')) or 0
    if per_day <= 0:
        return 0, None
    mark = timelog_to_datetime(tag.get('CirMark'))
    used = (_int(tag.get('CirRem')) or 0) if mark and mark.date() == now.date() else 0
    return per_day, max(per_day - used, 0)


def place_label(node):
    """MISTd node names: T1C/T1R = the two readers of turnstile T1, T2R/T2C =
    the door, UI = the desk (instructor check, staff actions)."""
    node = node or ''
    if node == 'UI':
        return str(_('Desk'))
    if node.startswith('T2'):
        return str(_('Door'))
    if node[:2] == 'T1':
        return 'T1'
    return node


def describe_event(log):
    """(event label, detail) for one AccessLog row, or None for rows the
    history does not need (a 'grant' is always followed by 'pass' or 'miss')."""
    what = log.get('EventWhat') or ''
    direction = _int(log.get('PassingDir')) or 0
    more, reasons = parse_more(log.get('More'))
    if what == 'pass':
        return (_('Exit') if direction == 1 else _('Entry')), ''
    if what == 'deny':
        labels = [str(DENY_REASON_LABELS.get(r, r)) for r in dict.fromkeys(reasons)]
        return _('Denied'), ', '.join(labels)
    if what == 'check':
        servant = more.get('servant') or {}
        return _('Instructor checked'), servant.get('fullname') or servant.get('code') or ''
    if what == 'dec':
        return _('Visit taken off (staff)'), ''
    if what == 'miss':
        return _('Opened, did not pass'), ''
    if what == 'swap':
        return _('Moved to another card'), ''
    if what == 'edit':
        return _('Edited'), ''
    if what == 'fail':
        return _('Turnstile error'), ''
    if what == 'grant':
        return None
    return what, ''


def entity_name(entity):
    """The holder's name: the one the cashier typed (More.id.name), else
    MISTd's own first/last name fields."""
    more, _reasons = parse_more(entity.get('More'))
    person = more.get('id') if isinstance(more.get('id'), dict) else {}
    return person.get('name') or ' '.join(
        p for p in (entity.get('EntName'), entity.get('EntSurname')) if p)


def card_overview(code, now, client=None):
    """Everything the Card check screen shows for one wristband code.
    `now` is the reception PC's local time (naive), like MISTd's own dates.
    Raises ValueError for a malformed code and MistError if MISTd is down."""
    code = (code or '').strip().upper()
    if not TAG_CODE_RE.match(code):
        raise ValueError(code)
    client = client or MistClient()

    tags = client.query('AccessTags', f"TagCode='{code}' ORDER BY ID DESC LIMIT {RIGHTS_LIMIT}")
    logs = client.query('AccessLog', f"TagCode='{code}' ORDER BY ID DESC LIMIT {HISTORY_LIMIT}")

    sale_rows = _rows_by_id(client, 'SaleDocumentRows',
                            [t.get('PriceListID') for t in tags] + [l.get('Destination') for l in logs],
                            select='ID,PriceListID,ValidFrom,ValidTo')
    price_list = _rows_by_id(client, 'PriceList', [r.get('PriceListID') for r in sale_rows.values()],
                             select='ID,SvcType,SvcName')
    # Every holder the card has had: the rights' owners and whoever was on
    # the card at each event (a lost card can be resold to someone else).
    entities = _rows_by_id(client, 'PassingEntities',
                           [t.get('PassingEntity') for t in tags] + [l.get('PassingEntity') for l in logs],
                           select='ID,EntType,EntDate,EntInvalid,EntName,EntSurname,More')
    tag_entity = {_int(t.get('PriceListID')): _int(t.get('PassingEntity')) for t in tags}

    def holder_of(entity_id):
        entity = entities.get(_int(entity_id))
        return entity_name(entity) if entity else ''

    def service_of(sale_row_id):
        row = sale_rows.get(_int(sale_row_id))
        return price_list.get(_int(row.get('PriceListID'))) if row else None

    svc_tags = [t for t in tags if t.get('TagType') == 'svc']
    refunded_tags = refunded_tag_ids([t.get('ID') for t in tags])
    rights = []
    for tag in tags:
        entity = entities.get(_int(tag.get('PassingEntity')))
        service = service_of(tag.get('PriceListID')) or {}
        status = tag_status(tag, entity, now)
        if status in ('expired', 'not_yet') and is_locked_pass(tag, svc_tags, now) and not (
                entity and _int(entity.get('EntInvalid'))):
            status = 'locked'
        if _int(tag.get('ID')) in refunded_tags:
            status = 'refunded'
        per_day, left_today = daily_left(tag, now)
        rights.append({
            'id': _int(tag.get('ID')),
            'kind': tag.get('TagType') or '',
            'kind_label': str(TAG_KIND_LABELS.get(tag.get('TagType'), tag.get('TagType') or '')),
            'service': service.get('SvcName') or '',
            'service_type': service.get('SvcType') or '',
            'valid_from': _fmt(timelog_to_datetime(tag.get('ValidFrom')), with_time=False),
            'valid_to': _fmt(timelog_to_datetime(tag.get('ValidTo')), with_time=False),
            'bought': _int(tag.get('StartCount')) or 0,
            'left': _int(tag.get('VisitCount')) or 0,
            'per_day': per_day,
            'left_today': left_today,
            'status': status,
            'status_label': str(STATUS_LABELS[status]),
            'entity_id': _int(tag.get('PassingEntity')),
            'holder': holder_of(tag.get('PassingEntity')),
            'price_list_id': _int(service.get('ID')),
            # Where the right really ends: a coached pass is written "locked"
            # (its own end date is yesterday), the sale line keeps the real end.
            # Where it really starts: the sale line keeps it (a locked pass's
            # own start is yesterday too).
            'starts': timelog_to_datetime((sale_rows.get(_int(tag.get('PriceListID'))) or {}).get('ValidFrom'))
                      or timelog_to_datetime(tag.get('ValidFrom')),
            'ends': max([d for d in (timelog_to_datetime(tag.get('ValidTo')),
                                     timelog_to_datetime((sale_rows.get(_int(tag.get('PriceListID'))) or {})
                                                         .get('ValidTo'))) if d], default=None),
        })

    history = []
    seen = []   # (holder, when, service, entered) for the holders list
    for log in logs:
        described = describe_event(log)
        if described is None:
            continue
        label, detail = described
        service = service_of(log.get('Destination')) or {}
        when = timelog_to_datetime(log.get('EventTime'))
        holder = holder_of(log.get('PassingEntity') or tag_entity.get(_int(log.get('Destination'))))
        if when:
            seen.append((holder, when, service.get('SvcName') or '',
                         log.get('EventWhat') == 'pass' and not _int(log.get('PassingDir'))))
        history.append({
            'id': _int(log.get('ID')),
            'date': _fmt(when, with_time=False),
            'time': when.strftime('%H:%M:%S') if when else '',
            'event': log.get('EventWhat') or '',
            'event_label': str(label),
            'detail': detail,
            'service': service.get('SvcName') or '',
            # The event's own holder; older events without one: the owner of
            # the right the event used.
            'holder': holder,
            'place': place_label(log.get('NodeName')),
            'way': 'out' if _int(log.get('PassingDir')) == 1 else 'in',
            'day': when.date().isoformat() if when else '',
        })

    card = None
    # The card = the newest 'card' entity on the wristband (one-off 'visit'
    # entities are made for every single ticket/Multisport entry), and the
    # holder of a right that still runs before anyone older.
    live_first = [t for t, r in zip(tags, rights) if r['status'] in ('active', 'locked', 'not_yet')]
    live_first += [t for t in tags if t not in live_first]
    for kind in ('card', None):
        for tag in live_first:
            entity = entities.get(_int(tag.get('PassingEntity')))
            if entity and (kind is None or entity.get('EntType') == kind):
                card = {
                    'name': entity_name(entity),
                    'type': entity.get('EntType') or '',
                    'issued': _fmt(timelog_to_datetime(entity.get('EntDate'))),
                    'cancelled': bool(_int(entity.get('EntInvalid'))),
                }
                break
        if card:
            break

    # A pass waiting for an instructor is written with yesterday as its end
    # (the lock); people need to see where it really ends.
    for r in rights:
        if r['status'] == 'locked' and r['ends']:
            r['valid_to'] = _fmt(r['ends'], with_time=False)
            if r['starts']:
                r['valid_from'] = _fmt(r['starts'], with_time=False)

    for tag, r in zip(tags, rights):
        entity = entities.get(_int(tag.get('PassingEntity'))) or {}
        when = timelog_to_datetime(entity.get('EntDate')) or timelog_to_datetime(tag.get('ValidFrom'))
        if when:
            seen.append((r['holder'], when, r['service'], False))

    entry_rights = [r for r in rights if r['kind'] != 'svc']
    coached = coached_rights(rights, now)
    if any(r['status'] == 'active' for r in entry_rights):
        verdict = 'ok'
    elif any(r['status'] == 'locked' for r in entry_rights):
        verdict = 'waiting'
    else:
        verdict = 'no'
    return {
        'code': code,
        'card': card,
        'rights': rights,
        'history': history,
        'holders': card_holders(seen, (card or {}).get('name')),
        'coached': coached,
        'verdict': verdict,
        'has_active': verdict == 'ok',
    }


def refunded_tag_ids(tag_ids):
    """The MISTd rights (AccessTags ids) STORA switched off by a storno."""
    ids = [i for i in (_int(t) for t in tag_ids) if i]
    if not ids:
        return set()
    found = set()
    for rfid, svc in CardSale.objects.filter(refunded_at__isnull=False).filter(
            Q(mist_rfid_tag_id__in=ids) | Q(mist_svc_tag_id__in=ids)).values_list('mist_rfid_tag_id', 'mist_svc_tag_id'):
        found.update(x for x in (rfid, svc) if x)
    return found


def card_holders(seen, current_name):
    """Who has had the card: one line per name, newest first, with when it
    was theirs (first and last thing that happened), what they used and how
    many times they went in. `seen` = (holder, datetime, service, entered).
    Nameless one-off holders (a Multisport visit) share one "no name" line."""
    by_name = {}
    for holder, when, service, entered in seen:
        line = by_name.setdefault(holder, {'name': holder, 'first': when, 'last': when,
                                           'services': [], 'entries': 0})
        line['first'] = min(line['first'], when)
        line['last'] = max(line['last'], when)
        if service and service not in line['services']:
            line['services'].append(service)
        line['entries'] += int(entered)
    lines = sorted(by_name.values(), key=lambda l: l['last'], reverse=True)
    return [{
        'name': l['name'],
        'current': bool(current_name) and l['name'] == current_name,
        'since': _fmt(l['first'], with_time=False),
        'until': _fmt(l['last'], with_time=False),
        'services': ', '.join(l['services']),
        'entries': l['entries'],
    } for l in lines]


def coached_rights(rights, now):
    """The instructor rights that can be checked now, each with its trainers
    (from STORA -- see models.InstructorService) and, when a check is not
    possible, the reason shown on the screen."""
    services = {s.mist_price_list_id: s for s in InstructorService.objects.prefetch_related('trainers')}
    result = []
    for svc in rights:
        if svc['kind'] != 'svc' or svc['status'] != 'active':
            continue
        passes = [r for r in rights if r['kind'] == 'rfid' and r['entity_id'] == svc['entity_id']]
        pass_ = passes[0] if passes else None
        service = services.get(svc['price_list_id'])
        trainers = [{'id': t.pk, 'name': t.name} for t in service.trainers.all() if t.is_active] if service else []
        reason = ''
        if svc['per_day'] and svc['left_today'] == 0:
            reason = _('The instructor was already checked as many times as allowed today.')
        elif pass_ and pass_['left'] <= 0:
            reason = _('The pass has no visits left.')
        elif pass_ and pass_['status'] in ('expired', 'cancelled', 'not_yet'):
            reason = _('The pass is not valid.')
        elif not service:
            reason = _('STORA does not know which trainers lead this service yet.')
        elif not trainers:
            reason = _('No active trainers are set for this service.')
        result.append({
            'svc_tag_id': svc['id'],
            'service': svc['service'],
            'left': svc['left'],
            'bought': svc['bought'],
            'per_day': svc['per_day'],
            'left_today': svc['left_today'],
            'pass_status': pass_['status'] if pass_ else '',
            'trainers': trainers,
            'reason': str(reason),
        })
    return result


class CheckRefused(Exception):
    """An instructor check that must not happen (shown to the cashier as is)."""


def check_instructor(code, svc_tag_id, trainer, user, now, client=None):
    """Instructor check, the way test 3 proved it on the live turnstile
    (2026-12-03): a 'check' event in MISTd's AccessLog, one training taken off
    the instructor right, and -- when the card's pass is locked (STORA writes
    coached passes locked) -- the pass opened from now until the end of today,
    never past the instructor right's own end date. A pass that is not locked
    (cards from the old cashier) is left as it is.
    Everything is checked again against MISTd right before writing, so a
    double tap or a second desk cannot take off two trainings by mistake."""
    client = client or MistClient()
    code = (code or '').strip().upper()
    svc = client.get('AccessTags', svc_tag_id)
    if not svc or svc.get('TagType') != 'svc' or (svc.get('TagCode') or '').upper() != code:
        raise CheckRefused(_('This instructor right is not on card %(code)s.') % {'code': code})

    entity = client.get('PassingEntities', svc.get('PassingEntity'))
    if tag_status(svc, entity, now) != 'active':
        raise CheckRefused(_('The instructor right is not active (expired, used up or cancelled).'))
    per_day, left_today = daily_left(svc, now)
    if per_day and left_today == 0:
        raise CheckRefused(_('The instructor was already checked as many times as allowed today.'))

    sale_row = client.get('SaleDocumentRows', svc.get('PriceListID')) or {}
    service = InstructorService.objects.filter(mist_price_list_id=_int(sale_row.get('PriceListID'))).first()
    if not service or not service.trainers.filter(pk=trainer.pk, is_active=True).exists():
        raise CheckRefused(_('%(trainer)s does not lead this service.') % {'trainer': trainer.name})

    passes = client.query('AccessTags', f"TagCode='{code}' AND TagType='rfid' AND "
                                        f"PassingEntity={_int(svc.get('PassingEntity'))} ORDER BY ID DESC LIMIT 1")
    pass_ = passes[0] if passes else None
    if pass_ and (_int(pass_.get('VisitCount')) or 0) <= 0:
        raise CheckRefused(_('The pass has no visits left.'))

    now_tl = datetime_to_timelog(now)
    log_id = client.next_key()
    client.insert('AccessLog', {
        'ID': log_id, 'EventWhat': 'check', 'EventKind': 'svc', 'EventTime': now_tl, 'Location': '',
        'NodeName': 'UI', 'SiteID': settings.MIST_SITE_ID, 'Computer': socket.gethostname(),
        'TagCode': code, 'PassingEntity': str(_int(svc.get('PassingEntity'))), 'PassingDir': 0,
        'Destination': str(_int(svc.get('PriceListID'))),
        'More': json.dumps({'servant': {'code': trainer.code, 'fullname': trainer.name,
                                        'id': str(trainer.mist_person_id or '')}}, ensure_ascii=False),
    })
    mark = timelog_to_datetime(svc.get('CirMark'))
    used_today = (_int(svc.get('CirRem')) or 0) if mark and mark.date() == now.date() else 0
    client.update('AccessTags', svc['ID'], {
        'VisitCount': (_int(svc.get('VisitCount')) or 0) - 1, 'CirMark': now_tl, 'CirRem': used_today + 1})

    unlocked = False
    if pass_ and is_locked_pass(pass_, [svc], now):
        day_end = datetime.combine(now.date(), time.max).replace(microsecond=0)
        svc_to = timelog_to_datetime(svc.get('ValidTo')) or day_end
        client.update('AccessTags', pass_['ID'], {
            'ValidFrom': datetime_to_timelog(datetime.combine(now.date(), time.min)),
            'ValidTo': datetime_to_timelog(min(day_end, svc_to)),
        })
        unlocked = True

    return InstructorCheck.objects.create(
        checked_by=user, card_code=code, trainer=trainer, trainer_name=trainer.name,
        service=service, service_name=service.name, mist_log_id=log_id, svc_tag_id=_int(svc['ID']),
        rfid_tag_id=_int(pass_['ID']) if pass_ else None, unlocked=unlocked,
    )


def last_tapped_card(after_id=None, client=None):
    """For "Tap the card on the turnstile": without after_id, the newest
    AccessLog id (the starting point); with it, the first card code read at a
    turnstile after that id, or None yet."""
    client = client or MistClient()
    if after_id is None:
        rows = client.query('AccessLog', '1 ORDER BY ID DESC LIMIT 1', select='ID')
        return {'last_id': _int(rows[0].get('ID')) if rows else 0}
    rows = client.query('AccessLog', f"ID>{int(after_id)} AND TagCode<>'' AND NodeName<>'UI' ORDER BY ID LIMIT 1",
                        select='ID,TagCode')
    code = (rows[0].get('TagCode') or '').upper() if rows else ''
    return {'code': code if TAG_CODE_RE.match(code) else None}


# ---- the reception desk card reader (manage.py desk_reader) ----

DESK_READER_FRESH = 15   # seconds: an older "still alive" mark means the program has stopped
DESK_TAP_FRESH = 10      # seconds: an older touch is not opened any more

DESK_READER_PROBLEMS = {
    'port_busy': _('The desk reader port is taken by another program (MISTickets?).'),
    'no_answer': _('The desk reader is not answering. Check its cable.'),
    'error': _('The desk reader gives errors.'),
    'stopped': _('The desk reader program is not running.'),
}


def desk_reader_status(now=None):
    """('off' | 'ok' | 'down', message). 'off' = this shop has no desk reader
    (DESK_READER_PORT empty and the program never ran)."""
    now = now or timezone.now()
    state = DeskReaderState.objects.filter(pk=1).first()
    if state is None:
        if not settings.DESK_READER_PORT:
            return 'off', ''
        return 'down', str(DESK_READER_PROBLEMS['stopped'])
    if not state.seen_at or (now - state.seen_at).total_seconds() > DESK_READER_FRESH:
        return 'down', str(DESK_READER_PROBLEMS['stopped'])
    if state.problem:
        return 'down', str(DESK_READER_PROBLEMS.get(state.problem, DESK_READER_PROBLEMS['error']))
    return 'ok', ''


def desk_reader_poll(after_id=None, now=None):
    """For the Card check page. Without after_id: where the taps are now
    (last_id) and the reader's state. With it: also the code of the newest
    fresh touch after that id, if any."""
    now = now or timezone.now()
    reader, message = desk_reader_status(now)
    last = DeskReaderTap.objects.order_by('-id').first()
    result = {'last_id': last.pk if last else 0, 'reader': reader, 'message': message}
    if after_id is not None and last and last.pk > after_id \
            and (now - last.read_at).total_seconds() <= DESK_TAP_FRESH:
        result['code'] = last.code
    return result


NAME_SEARCH_LIMIT = 25
NAME_SEARCH_MIN = 2
_NAME_JUNK_RE = re.compile(r"[^\w\s.-]", re.UNICODE)


def name_search_words(text):
    """The words of a name query, cleaned for MISTd's SQL: only letters,
    digits, '.', '-' survive (no quotes, so nothing can break out of the
    LIKE string). Words shorter than 2 letters are dropped."""
    return [w for w in _NAME_JUNK_RE.sub(' ', text or '').split() if len(w) >= NAME_SEARCH_MIN]


def _like_any_case(field, word):
    # MISTd's SQLite compares Cyrillic case-sensitively (LIKE ignores case for
    # Latin letters only), so the usual spellings of the word are tried.
    variants = dict.fromkeys([word, word.lower(), word.upper(), word.capitalize()])
    return '(' + ' OR '.join(f"{field} LIKE '%{v}%'" for v in variants) + ')'


def find_cards_by_name(text, now, client=None):
    """Cards whose holder name contains every word of `text` (for a customer
    who forgot the card). Newest card first; at most NAME_SEARCH_LIMIT.
    Each: entity id, name, codes on it, valid until, active flag.
    Raises MistError if MISTd is down."""
    words = name_search_words(text)
    if not words:
        return []
    client = client or MistClient()
    where = ' AND '.join(_like_any_case('EntName', w) for w in words)
    entities = client.query('PassingEntities', f"EntType='card' AND {where} ORDER BY ID DESC LIMIT {NAME_SEARCH_LIMIT}",
                            select='ID,EntName,EntSurname,EntDate,EntInvalid,More')
    ids = _id_list(e.get('ID') for e in entities)
    tags = client.query('AccessTags', f'PassingEntity IN ({ids})',
                        select='ID,TagType,TagCode,PassingEntity,PriceListID,ValidFrom,ValidTo,StartCount,VisitCount'
                        ) if ids else []
    sale_rows = _rows_by_id(client, 'SaleDocumentRows', [t.get('PriceListID') for t in tags], select='ID,PriceListID')
    price_list = _rows_by_id(client, 'PriceList', [r.get('PriceListID') for r in sale_rows.values()],
                             select='ID,SvcName')

    def service_name(tag):
        row = sale_rows.get(_int(tag.get('PriceListID')))
        item = price_list.get(_int(row.get('PriceListID'))) if row else None
        return (item or {}).get('SvcName') or ''

    by_entity = {}
    for tag in tags:
        by_entity.setdefault(_int(tag.get('PassingEntity')), []).append(tag)

    found = []
    for entity in entities:
        own = by_entity.get(_int(entity.get('ID')), [])
        codes = list(dict.fromkeys((t.get('TagCode') or '').upper() for t in own if t.get('TagCode')))
        if not codes:
            continue
        ends = [d for d in (timelog_to_datetime(t.get('ValidTo')) for t in own) if d]
        valid_to = max(ends) if ends else None
        svc = [t for t in own if t.get('TagType') == 'svc']
        active = not _int(entity.get('EntInvalid')) and any(
            tag_status(t, entity, now) == 'active' or is_locked_pass(t, svc, now) for t in own)
        # What the card is on now: every running pass/instructor right; for a
        # card with nothing running, its newest pass (so you see what it had).
        running = [t for t in own if t.get('TagType') in ('rfid', 'svc') and not _int(entity.get('EntInvalid')) and (
            tag_status(t, entity, now) == 'active' or is_locked_pass(t, svc, now))]
        if not running:
            passes = sorted((t for t in own if t.get('TagType') == 'rfid'), key=lambda t: -(_int(t.get('ID')) or 0))
            running = passes[:1]
        running.sort(key=lambda t: (t.get('TagType') != 'rfid', -(_int(t.get('ID')) or 0)))
        services = [{'service': service_name(t) or str(TAG_KIND_LABELS.get(t.get('TagType'), '')),
                     'left': _int(t.get('VisitCount')) or 0, 'bought': _int(t.get('StartCount')) or 0,
                     'instructor': t.get('TagType') == 'svc'} for t in running]
        more = parse_more(entity.get('More'))[0] or {}
        name = (entity.get('EntName') or '').strip() or ((more.get('id') or {}).get('name') or '').strip()
        found.append({'entity': _int(entity.get('ID')), 'name': name, 'codes': codes, 'code': codes[0],
                      'valid_to': _fmt(valid_to, with_time=False), 'active': active, 'services': services,
                      'issued': _fmt(timelog_to_datetime(entity.get('EntDate')), with_time=False)})
    found.sort(key=lambda c: not c['active'])   # stable: active first, newest first inside each group
    return found


RECENT_EVENTS = 30


def device_label(log):
    """'T1 · Entry', 'Door · Exit', 'Desk': where an event happened, with the
    way through for turnstile passes."""
    place = place_label(log.get('NodeName'))
    if log.get('EventWhat') in ('pass', 'deny', 'miss') and log.get('NodeName') != 'UI':
        way = _('Exit') if _int(log.get('PassingDir')) == 1 else _('Entry')
        return f'{place} · {way}'
    return place


def recent_events(limit=RECENT_EVENTS, now=None, client=None):
    """The newest `limit` turnstile/desk events of all cards, newest first:
    when, where, what, which card, whose, which service and how many visits
    (and trainings) the right has left now."""
    client = client or MistClient()
    # 'grant' is always followed by 'pass' or 'miss' -- skipped like in the card history.
    logs = [log for log in client.query('AccessLog', f"EventWhat<>'grant' ORDER BY ID DESC LIMIT {limit}")
            if log.get('EventWhat') != 'grant'][:limit]
    codes = sorted({(log.get('TagCode') or '').upper() for log in logs} - {''})
    codes = [c for c in codes if TAG_CODE_RE.match(c)]
    tags = []
    if codes:
        tags = client.query('AccessTags', 'TagCode IN ({})'.format(','.join(f"'{c}'" for c in codes)),
                            select='ID,TagType,TagCode,PassingEntity,PriceListID,StartCount,VisitCount')
    sale_rows = _rows_by_id(client, 'SaleDocumentRows', [l.get('Destination') for l in logs] +
                            [t.get('PriceListID') for t in tags], select='ID,PriceListID')
    price_list = _rows_by_id(client, 'PriceList', [r.get('PriceListID') for r in sale_rows.values()],
                             select='ID,SvcName')
    tag_by_sale_row = {(t.get('TagCode') or '').upper() + ':' + str(_int(t.get('PriceListID'))): t for t in tags}
    entities = _rows_by_id(client, 'PassingEntities', [l.get('PassingEntity') for l in logs] +
                           [t.get('PassingEntity') for t in tags], select='ID,EntName,EntSurname,More')

    def service_name(sale_row_id):
        row = sale_rows.get(_int(sale_row_id)) or {}
        return (price_list.get(_int(row.get('PriceListID'))) or {}).get('SvcName') or ''

    def left_text(tag):
        return f"{_int(tag.get('VisitCount')) or 0} / {_int(tag.get('StartCount')) or 0}" if tag else ''

    from .models import undone_log_ids
    undone = undone_log_ids([l.get('ID') for l in logs])
    events = []
    for log in logs:
        label, detail = describe_event(log)
        if _int(log.get('ID')) in undone:
            detail = ' '.join(x for x in (detail, str(_('(undone)'))) if x)
        code = (log.get('TagCode') or '').upper()
        when = timelog_to_datetime(log.get('EventTime'))
        tag = tag_by_sale_row.get(f"{code}:{_int(log.get('Destination'))}")
        entity_id = _int(log.get('PassingEntity')) or _int((tag or {}).get('PassingEntity'))
        entity = entities.get(entity_id)
        visits = trainings = ''
        if tag and tag.get('TagType') == 'svc':
            trainings = left_text(tag)
        elif tag:
            visits = left_text(tag)
            # The instructor service on the same card, if the pass has one.
            svc = [t for t in tags if t.get('TagType') == 'svc' and (t.get('TagCode') or '').upper() == code
                   and _int(t.get('PassingEntity')) == entity_id]
            if svc:
                trainings = left_text(max(svc, key=lambda t: _int(t.get('ID')) or 0))
        events.append({
            'id': _int(log.get('ID')),
            'date': _fmt(when, with_time=False),
            'time': when.strftime('%H:%M:%S') if when else '',
            # Today's events by the clock only, older ones with their day.
            'when': (when.strftime('%H:%M:%S') if now and when.date() == now.date()
                     else when.strftime('%d.%m %H:%M')) if when else '',
            'device': device_label(log),
            'way': ('out' if _int(log.get('PassingDir')) == 1 else 'in') if log.get('NodeName') != 'UI' else '',
            'place': place_label(log.get('NodeName')),
            'event': log.get('EventWhat') or '',
            'event_label': str(label),
            'detail': detail,
            'code': code,
            'holder': entity_name(entity) if entity else '',
            'service': service_name(log.get('Destination')),
            'visits_left': visits,
            'trainings_left': trainings,
        })
    return events
