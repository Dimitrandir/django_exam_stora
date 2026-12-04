"""Pool reports from MISTd's turnstile log (AccessLog) for a period:

- Trainers: how many trainings each trainer led (the instructor checks --
  STORA's and the old cashier's alike, both are 'check' events in MISTd).
- Clients: how many times each card holder came in.
- Services: how many times each service was used.

An entry is a 'pass' through the turnstile going in (PassingDir 0) or a
staff entry ('dec', a visit taken off at the desk). Everything is read from
MISTd -- the only place that has the entries -- in pages, so a long period
does not ask for one huge answer.
"""
from collections import defaultdict
from datetime import datetime, time

from django.utils.translation import gettext as _

from .mist import MistClient, datetime_to_timelog, parse_more, timelog_to_datetime
from .services import _fmt, _int, _rows_by_id, entity_name

PAGE = 2000
CHUNK = 300
EVENTS = ('pass', 'check', 'dec')


def _period_logs(client, start, end):
    """Every pass/check/dec event between start and end (dates), oldest first."""
    a = datetime_to_timelog(datetime.combine(start, time.min))
    b = datetime_to_timelog(datetime.combine(end, time(23, 59, 59)))
    what = ','.join(f"'{w}'" for w in EVENTS)
    logs, last = [], 0
    while True:
        page = client.query('AccessLog', f"EventTime>={a} AND EventTime<={b} AND EventWhat IN ({what}) "
                                         f"AND ID>{last} ORDER BY ID LIMIT {PAGE}",
                            select='ID,EventWhat,EventTime,NodeName,TagCode,PassingEntity,PassingDir,'
                                   'Destination,More')
        logs.extend(page)
        if len(page) < PAGE:
            return logs
        last = max(_int(r.get('ID')) or 0 for r in page)


def _by_id(client, table, ids, select):
    """_rows_by_id in chunks (an `ID IN (...)` list stays short)."""
    ids = sorted({i for i in (_int(x) for x in ids) if i})
    found = {}
    for n in range(0, len(ids), CHUNK):
        found.update(_rows_by_id(client, table, ids[n:n + CHUNK], select=select))
    return found


def visits_report(start, end, client=None):
    client = client or MistClient()
    logs = _period_logs(client, start, end)
    sale_rows = _by_id(client, 'SaleDocumentRows', [l.get('Destination') for l in logs], 'ID,PriceListID')
    services = _by_id(client, 'PriceList', [r.get('PriceListID') for r in sale_rows.values()], 'ID,SvcName')
    entities = _by_id(client, 'PassingEntities', [l.get('PassingEntity') for l in logs],
                      'ID,EntType,EntName,EntSurname,More')

    def service_of(log):
        row = sale_rows.get(_int(log.get('Destination'))) or {}
        return (services.get(_int(row.get('PriceListID'))) or {}).get('SvcName') or _('Unknown')

    trainers = defaultdict(lambda: {'trainings': 0, 'cards': set()})
    clients = defaultdict(lambda: {'entries': 0, 'cards': set(), 'services': [], 'first': None, 'last': None})
    by_service = defaultdict(lambda: {'entries': 0, 'checks': 0, 'cards': set()})
    for log in logs:
        what = log.get('EventWhat')
        service = service_of(log)
        code = log.get('TagCode') or ''
        when = timelog_to_datetime(log.get('EventTime'))
        if what == 'check':
            servant = parse_more(log.get('More'))[0].get('servant') or {}
            name = servant.get('fullname') or servant.get('code') or _('Unknown')
            t = trainers[(name, service)]
            t['trainings'] += 1
            t['cards'].add(code)
            s = by_service[service]
            s['checks'] += 1
            s['cards'].add(code)
            continue
        if what == 'pass' and _int(log.get('PassingDir')):
            continue   # an exit
        entity = entities.get(_int(log.get('PassingEntity')))
        holder = (entity_name(entity) if entity else '') or _('No name')
        c = clients[holder]
        c['entries'] += 1
        c['cards'].add(code)
        if service not in c['services']:
            c['services'].append(service)
        if when:
            c['first'] = min(c['first'] or when, when)
            c['last'] = max(c['last'] or when, when)
        s = by_service[service]
        s['entries'] += 1
        s['cards'].add(code)

    return {
        'trainers': sorted(({'trainer': name, 'service': service, 'trainings': t['trainings'],
                             'cards': len(t['cards'])} for (name, service), t in trainers.items()),
                           key=lambda r: (-r['trainings'], r['trainer'])),
        'clients': sorted(({'holder': holder, 'cards': ', '.join(sorted(c['cards'])), 'entries': c['entries'],
                            'services': ', '.join(c['services']), 'first': _fmt(c['first']),
                            'last': _fmt(c['last'])} for holder, c in clients.items()),
                          key=lambda r: (-r['entries'], r['holder'])),
        'services': sorted(({'service': service, 'entries': s['entries'], 'checks': s['checks'],
                             'cards': len(s['cards'])} for service, s in by_service.items()),
                           key=lambda r: (-r['entries'], r['service'])),
        'events': len(logs),
    }
