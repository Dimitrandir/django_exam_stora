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
from django.utils.translation import gettext_lazy as _

from .mist import MistClient, TAG_CODE_RE, parse_more, timelog_to_datetime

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
                            select='ID,PriceListID')
    price_list = _rows_by_id(client, 'PriceList', [r.get('PriceListID') for r in sale_rows.values()],
                             select='ID,SvcType,SvcName')
    entities = _rows_by_id(client, 'PassingEntities', [t.get('PassingEntity') for t in tags],
                           select='ID,EntType,EntDate,EntInvalid,EntName,EntSurname,More')

    def service_of(sale_row_id):
        row = sale_rows.get(_int(sale_row_id))
        return price_list.get(_int(row.get('PriceListID'))) if row else None

    rights = []
    for tag in tags:
        entity = entities.get(_int(tag.get('PassingEntity')))
        service = service_of(tag.get('PriceListID')) or {}
        status = tag_status(tag, entity, now)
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
        })

    history = []
    for log in logs:
        described = describe_event(log)
        if described is None:
            continue
        label, detail = described
        service = service_of(log.get('Destination')) or {}
        when = timelog_to_datetime(log.get('EventTime'))
        history.append({
            'id': _int(log.get('ID')),
            'date': _fmt(when, with_time=False),
            'time': when.strftime('%H:%M:%S') if when else '',
            'event': log.get('EventWhat') or '',
            'event_label': str(label),
            'detail': detail,
            'service': service.get('SvcName') or '',
            'place': place_label(log.get('NodeName')),
        })

    card = None
    # The card = the newest 'card' entity on the wristband (one-off 'visit'
    # entities are made for every single ticket/Multisport entry).
    for kind in ('card', None):
        for tag in tags:
            entity = entities.get(_int(tag.get('PassingEntity')))
            if entity and (kind is None or entity.get('EntType') == kind):
                more, _reasons = parse_more(entity.get('More'))
                person = more.get('id') or {}
                name = person.get('name') or ' '.join(
                    p for p in (entity.get('EntName'), entity.get('EntSurname')) if p)
                card = {
                    'name': name,
                    'type': entity.get('EntType') or '',
                    'issued': _fmt(timelog_to_datetime(entity.get('EntDate'))),
                    'cancelled': bool(_int(entity.get('EntInvalid'))),
                }
                break
        if card:
            break

    return {
        'code': code,
        'card': card,
        'rights': rights,
        'history': history,
        'has_active': any(r['status'] == 'active' for r in rights),
    }
