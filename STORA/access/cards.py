"""Selling a package onto a card: what STORA writes into MISTd.

The same records the 2022 cashier writes, through the same MISTd API, as
proved by tests 1 and 3 (analysis/RACS_рецепта_продажба.md):

    PassingEntities   the card ('card', name) or a one-day visit ('visit')
    SaleDocuments     one per card line
    SaleDocumentRows  the pass, and the instructor service when there is one
    AccessTags        'rfid' = the pass, 'svc' = the instructor right

A pass with an instructor is written LOCKED (valid only yesterday) and its
instructor right in zone 'SVC' (no such turnstile), so the old MISTd lets
the card in only after a trainer is checked on the Card check screen, which
opens the pass for that day (services.check_instructor).

The money side is a normal STORA sale (sales_add); this module is called
from inside its transaction, so a MISTd failure cancels the whole sale and
the cashier keeps the cart. The AccessTags are written last: a half-written
card never opens the turnstile.
"""
import json
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal

from django.conf import settings
from django.utils import timezone
from django.utils.translation import gettext as _

from .mist import TAG_CODE_RE, MistClient, MistError, datetime_to_timelog, timelog_to_datetime
from .models import AccessPackage, CardSale

SVC_ZONE = 'SVC'
EMPTY_MARK = 132875550720   # TTimeLog "no date" (CirMark before the first entry)


class CardSaleError(Exception):
    """A card line that cannot be sold; the message is for the cashier."""


@dataclass
class CardLine:
    package: AccessPackage
    code: str
    name: str
    valid_from: date
    valid_to: date
    price: Decimal
    # The trainer add-on was ticked (AccessPackage.trainer_addon); `price`
    # then includes `trainer_price`.
    trainer: bool = False
    trainer_price: Decimal = Decimal('0')
    # The cart line (SaleItems) this card is sold on; saved by the time
    # sell_cards runs, so the CardSale can point at it (storno is per line).
    item: object = None

    @property
    def pass_price(self):
        return self.price - self.trainer_price


def refuse_if_card_is_taken(client, line, now):
    """A new pass must not be written over a pass that still runs on the
    same card for the same days: the old one is stopped (or refunded) from
    Card check first. A renewal that starts after the old pass ends is fine."""
    from .card_actions import live_rights_on_card
    clash = [(name, end) for name, end in live_rights_on_card(line.code, now, client) if end >= line.valid_from]
    if clash:
        name, end = max(clash, key=lambda c: c[1])
        raise CardSaleError(_('Card %(code)s still has a running service (%(service)s, until %(date)s). Stop it '
                              'on Card check first (or refund it), then sell the new one.')
                            % {'code': line.code, 'service': name or '?', 'date': end.strftime('%d.%m.%Y')})


def default_period(package, today):
    """(from, to) for a package sold today: the day itself for a one-day
    package, otherwise `days` calendar days counting today (35 -> +34)."""
    return today, today + timedelta(days=max(package.days, 1) - 1)


def parse_card_line(raw, package, price, today):
    """The card data the POS sends for one cart line (JSON), checked."""
    try:
        data = json.loads(raw) if isinstance(raw, str) else (raw or {})
    except ValueError:
        data = {}
    code = str(data.get('code') or '').strip().upper()
    if not TAG_CODE_RE.match(code):
        raise CardSaleError(_('%(package)s: scan the card first.') % {'package': package.name})
    name = ' '.join(str(data.get('name') or '').split())[:100]
    if package.kind == AccessPackage.PASS and package.needs_name and not name:
        raise CardSaleError(_('%(package)s: write the name of the card holder.') % {'package': package.name})
    try:
        valid_from = date.fromisoformat(str(data.get('from')))
        valid_to = date.fromisoformat(str(data.get('to')))
    except ValueError:
        valid_from, valid_to = default_period(package, today)
    if valid_to < valid_from:
        raise CardSaleError(_('%(package)s: the period ends before it starts.') % {'package': package.name})
    if valid_to < today:
        raise CardSaleError(_('%(package)s: the period is already over.') % {'package': package.name})
    trainer = bool(data.get('trainer')) and package.offers_trainer
    return CardLine(package, code, name, valid_from, valid_to, price, trainer,
                    package.trainer_price if trainer else Decimal('0'))


def trainer_line_name(package):
    """How the receipt names a pass sold with the trainer add-on."""
    return f"{package.product.name if package.product_id else package.name} + {_('trainer')}"


def _tl(d, end=False):
    return datetime_to_timelog(datetime.combine(d, time.max.replace(microsecond=0) if end else time.min))


def _stamp(d, end=False):
    return int(datetime.combine(d, time(23, 59, 59) if end else time.min).strftime('%Y%m%d%H%M%S'))


def _cents(amount):
    return int((Decimal(amount) * 100).quantize(Decimal('1')))


def _active_entity(client, code, now):
    """The card (PassingEntities id) a service is attached to: the newest
    entity that still has a valid right with visits on this code."""
    rows = client.query('AccessTags', f"TagCode='{code}' AND ValidTo>={datetime_to_timelog(now)} "
                                      f"AND VisitCount>0 ORDER BY ID DESC LIMIT 1")
    return int(rows[0]['PassingEntity']) if rows else None


def _write_document(client, total_cents, now_tl):
    doc_id = client.next_key()
    client.insert('SaleDocuments', {'ID': doc_id, 'UserID': settings.MIST_USER_ID, 'DocumentTime': now_tl,
                                    'TotalPrice': total_cents})
    return doc_id


def _write_row(client, doc_id, price_list_id, line, visits, per_day, window, price_cents):
    row_id = client.next_key()
    client.insert('SaleDocumentRows', {
        'ID': row_id, 'SaleDocumentID': doc_id, 'PriceListID': price_list_id, 'IsTicket': 0, 'IsRfid': 1,
        'BarCode': '', 'RfidCode': line.code, 'VisitorCount': visits, 'CircadianCount': per_day,
        'CircadianAdd': window, 'ValidFrom': _tl(line.valid_from), 'ValidTo': _tl(line.valid_to, end=True),
        'FinalPrice': price_cents, 'StateFlags': 0,
    })
    return row_id


def _write_tag(client, line, entity_id, row_id, tag_type, zone, visits, per_day, window, valid_from, valid_to):
    tag_id = client.next_key()
    client.insert('AccessTags', {
        'ID': tag_id, 'TagType': tag_type, 'TagCode': line.code, 'TagSchedule': 0, 'TagGroup': 0,
        'TagZone': zone, 'TagLoc': '', 'PassingEntity': entity_id, 'PriceListID': row_id,
        'StartCount': visits, 'VisitCount': visits, 'CapturedIn': '', 'ValidFrom': valid_from,
        'ValidTo': valid_to, 'CirMark': EMPTY_MARK, 'CirRem': 0, 'CirCnt': per_day, 'CirAdd': window,
    })
    return tag_id


def write_pass(client, line, now):
    """A pass (with its instructor right, if the package has one). Returns
    the ids for CardSale."""
    pkg = line.package
    now_tl = datetime_to_timelog(now)
    personal = pkg.needs_name or bool(line.name)
    pno = client.next_key() if personal else None
    entity_id = client.next_key()
    params = {'count': pkg.visits, 'from': _stamp(line.valid_from), 'to': _stamp(line.valid_to, end=True),
              'circ': pkg.per_day, 'circa': pkg.window_minutes, 'price': _cents(line.price), 'rfid': line.code,
              'items': [{'from': _stamp(line.valid_from), 'to': _stamp(line.valid_to, end=True),
                         'count': pkg.visits}]}
    more = {'id': {'name': line.name, 'pno': f'#{pno}'} if personal else {}, 'params': params}
    client.insert('PassingEntities', {
        'ID': entity_id, 'EntCode': ('C' if personal else 'N') + str(entity_id),
        'EntType': 'card' if personal else 'visit', 'EntDate': now_tl, 'EntInvalid': 0, 'EntPerson': 0,
        'EntName': line.name, 'EntSurname': '', 'EntPict': '', 'Location': '',
        'More': json.dumps(more, ensure_ascii=False),
    })
    doc_id = _write_document(client, _cents(line.price), now_tl)
    row_id = _write_row(client, doc_id, pkg.mist_price_list_id, line, pkg.visits, pkg.per_day,
                        pkg.window_minutes, _cents(line.pass_price))
    svc = pkg.instructor_service
    svc_row_id = None
    if svc:
        svc_row_id = _write_row(client, doc_id, svc.mist_price_list_id, line, pkg.instructor_visits,
                                pkg.instructor_per_day, 0, 0)
    addon_visits = pkg.trainer_visits or pkg.visits
    addon_row_id = None
    if line.trainer:
        addon_row_id = _write_row(client, doc_id, pkg.trainer_addon.mist_price_list_id, line, addon_visits,
                                  0, 0, _cents(line.trainer_price))

    period = (_tl(line.valid_from), _tl(line.valid_to, end=True))
    if svc:
        yesterday = now.date() - timedelta(days=1)
        pass_period = (_tl(yesterday), _tl(yesterday, end=True))   # locked until a trainer is checked
    else:
        pass_period = period
    rfid_id = _write_tag(client, line, entity_id, row_id, 'rfid', pkg.zone, pkg.visits, pkg.per_day,
                         pkg.window_minutes, *pass_period)
    svc_tag_id = None
    if svc:
        svc_tag_id = _write_tag(client, line, entity_id, svc_row_id, 'svc', SVC_ZONE, pkg.instructor_visits,
                                pkg.instructor_per_day, 0, *period)
    elif line.trainer:
        # The add-on: an instructor right like a separately sold service,
        # the pass stays open (MULTISPORT lets the card in on its own).
        svc_tag_id = _write_tag(client, line, entity_id, addon_row_id, 'svc', SVC_ZONE, addon_visits, 0, 0,
                                *period)
    return {'mist_entity_id': entity_id, 'mist_document_id': doc_id, 'mist_rfid_tag_id': rfid_id,
            'mist_svc_tag_id': svc_tag_id, 'locked': bool(svc)}


def write_service(client, line, now, entity_id):
    """An instructor-only service onto a card that already has a pass
    (e.g. a MULTISPORT visit + "Инструктор"). The pass is not touched."""
    pkg = line.package
    now_tl = datetime_to_timelog(now)
    doc_id = _write_document(client, _cents(line.price), now_tl)
    row_id = _write_row(client, doc_id, pkg.mist_price_list_id, line, pkg.visits, pkg.per_day,
                        pkg.window_minutes, _cents(line.price))
    svc_tag_id = _write_tag(client, line, entity_id, row_id, 'svc', SVC_ZONE, pkg.visits, pkg.per_day, 0,
                            _tl(line.valid_from), _tl(line.valid_to, end=True))
    return {'mist_entity_id': entity_id, 'mist_document_id': doc_id, 'mist_rfid_tag_id': None,
            'mist_svc_tag_id': svc_tag_id, 'locked': False}


def sell_cards(lines, user, now, sale=None, client=None):
    """Writes every card line into MISTd and records a CardSale for each.
    Passes first, so a service in the same sale attaches to the card just
    sold. Raises CardSaleError (cashier's message) and lets the caller's
    transaction roll back the STORA side."""
    if not lines:
        return []
    client = client or MistClient()
    passes = [line for line in lines if line.package.kind == AccessPackage.PASS]
    services = [line for line in lines if line.package.kind == AccessPackage.SERVICE]
    try:
        if not client.is_running():
            raise MistError('down')
        for line in services:
            if line.package.instructor_service_id is None:
                raise CardSaleError(_('%(package)s has no instructor service set up in STORA.')
                                    % {'package': line.package.name})
        for line in passes:
            refuse_if_card_is_taken(client, line, now)
        written, new_entities = [], {}
        for line in passes:
            ids = write_pass(client, line, now)
            new_entities[line.code] = ids['mist_entity_id']
            written.append((line, ids))
        for line in services:
            entity_id = new_entities.get(line.code) or _active_entity(client, line.code, now)
            if not entity_id:
                raise CardSaleError(_('Card %(code)s has no valid pass to add %(package)s to.')
                                    % {'code': line.code, 'package': line.package.name})
            written.append((line, write_service(client, line, now, entity_id)))
    except MistError:
        raise CardSaleError(_('The turnstile program (MISTd) is not answering, so the card was not written. '
                              'Nothing was sold; the cart is still here.'))
    return [CardSale.objects.create(
        sold_by=user, card_code=line.code, holder_name=line.name, package=line.package,
        package_name=line.package.name, sale=sale, sale_item=line.item if getattr(line.item, 'pk', None) else None,
        price=line.price, trainer_price=line.trainer_price,
        valid_from=line.valid_from,
        valid_to=line.valid_to, visits=line.package.visits, **ids) for line, ids in written]


def card_lines_from_formset(formset, post, prefix, today, add_trainer_price=True):
    """The card lines of a POS sale: every cart line whose product is a
    card package, with the card data the cart sent for it (items-N-card).
    One card per line -- the cart adds each package as its own line.

    A line with the trainer add-on gets its receipt name here, and -- when
    `add_trainer_price` (the price was just reset to the catalog price for
    someone who may not change prices) -- the add-on price on top."""
    package_by_product = {p.product_id: p for p in AccessPackage.objects.filter(
        is_active=True, product__isnull=False).select_related('instructor_service', 'trainer_addon', 'product')}
    if not package_by_product:
        return []
    lines = []
    for index, form in enumerate(formset.forms):
        data = getattr(form, 'cleaned_data', None) or {}
        product = data.get('sale_item')
        if not product or data.get('DELETE') or product.pk not in package_by_product:
            continue
        package = package_by_product[product.pk]
        if Decimal(data.get('sale_quantity') or 0) != 1:
            raise CardSaleError(_('%(package)s: one card per line -- add the package again for each card.')
                                % {'package': package.name})
        price = form.instance.price_at_sale
        price = product.sell_price if price is None else price
        line = parse_card_line(post.get(f'{prefix}-{index}-card'), package, price, today)
        if line.trainer:
            if add_trainer_price:
                line.price = price + line.trainer_price
                form.instance.price_at_sale = line.price
            elif line.price < line.trainer_price:
                raise CardSaleError(_('%(package)s: the price is lower than the trainer add-on.')
                                    % {'package': package.name})
            form.instance.line_name = trainer_line_name(package)
        line.item = form.instance
        lines.append(line)
    return lines


def card_sales_of_items(items):
    """The CardSales sold on these cart lines (SaleItems)."""
    items = list(items)
    if not items:
        return []
    return list(CardSale.objects.filter(sale_item__in=items, refunded_at__isnull=True)
                .select_related('package'))


def cancel_card_sales(card_sales, refund, now, client=None):
    """Storno of cards: switches their rights off in MISTd so the turnstile
    no longer lets them in, and marks the CardSales. Called inside the
    refund's transaction -- if MISTd does not answer, CardSaleError undoes
    the whole storno (no money back without the card switched off).

    A right is switched off the same way STORA locks a coached pass, which
    the live turnstile proved to obey: its end date (and its sale line's)
    becomes yesterday 23:59:59. Visits are kept as they were, so the
    history still says how much was used. A pass also gets its card
    (PassingEntities) marked invalid -- that entity belongs to this sale
    alone; an instructor service sold onto someone's pass leaves the pass
    and its card alone."""
    if not card_sales:
        return []
    client = client or MistClient()
    end = datetime.combine(now.date() - timedelta(days=1), time(23, 59, 59))
    end_tl = datetime_to_timelog(end)
    try:
        if not client.is_running():
            raise MistError('down')
        for card in card_sales:
            for tag_id in (card.mist_rfid_tag_id, card.mist_svc_tag_id):
                if not tag_id:
                    continue
                tag = client.get('AccessTags', tag_id)
                if not tag:
                    continue
                if timelog_to_datetime(tag.get('ValidTo')) is None or timelog_to_datetime(tag.get('ValidTo')) > end:
                    client.update('AccessTags', tag_id, {'ValidTo': end_tl})
                row = client.get('SaleDocumentRows', tag.get('PriceListID')) if tag.get('PriceListID') else None
                if row and (timelog_to_datetime(row.get('ValidTo')) or end) >= end:
                    client.update('SaleDocumentRows', row['ID'], {'ValidTo': end_tl})
            if card.package.kind == AccessPackage.PASS and card.mist_entity_id:
                client.update('PassingEntities', card.mist_entity_id, {'EntInvalid': 1})
    except MistError:
        raise CardSaleError(_('The turnstile program (MISTd) is not answering, so the card could not be '
                              'switched off. Nothing was refunded; try again when it runs.'))
    stamp = timezone.now()
    for card in card_sales:
        card.refund = refund
        card.refunded_at = stamp
        card.save(update_fields=['refund', 'refunded_at'])
    return card_sales
