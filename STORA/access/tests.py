import json
import re
import os
import tempfile
from datetime import datetime
from io import StringIO
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import translation

from .mist import (TIMELOG_EMPTY, MistClient, MistError, datetime_to_timelog, parse_more,
                   rows_from_response, timelog_to_datetime)
from .models import InstructorCheck, InstructorService, Trainer
from .services import (CheckRefused, card_overview, check_instructor, find_cards_by_name, last_tapped_card,
                       name_search_words)

User = get_user_model()

NOW = datetime(2026, 12, 3, 11, 30)
TL = datetime_to_timelog


class FakeMist:
    """Answers card_overview's queries from in-memory tables, the way MISTd's
    API would (table name + a `where` that is either a TagCode filter or an
    `ID IN (...)` list). Shaped after the real test card from 2026-12-03."""

    def __init__(self, tables):
        self.tables = tables
        self.queries = []
        self.writes = []
        self.key = 9000

    def query(self, table, where, select='*'):
        self.queries.append((table, where))
        rows = self.tables.get(table, [])
        if where.startswith('TagCode='):
            code = where.split("'")[1]
            rows = [r for r in rows if r.get('TagCode') == code]
            if "TagType='rfid'" in where:
                entity = int(where.split('PassingEntity=')[1].split()[0])
                rows = [r for r in rows if r.get('TagType') == 'rfid' and r.get('PassingEntity') == entity]
            rows = sorted(rows, key=lambda r: -r['ID'])
        elif where.startswith('EventTime>='):
            # The visits report: a period, some event kinds, paged by ID.
            a, b = (int(x) for x in re.findall(r'EventTime[<>]=(\d+)', where))
            kinds = re.findall(r"'([a-z-]+)'", where)
            after = int(re.search(r'ID>(\d+)', where).group(1))
            limit = int(re.search(r'LIMIT (\d+)', where).group(1))
            rows = sorted([r for r in rows if a <= r['EventTime'] <= b and r['EventWhat'] in kinds and r['ID'] > after],
                          key=lambda r: r['ID'])[:limit]
        elif where.startswith('ID IN ('):
            ids = {int(x) for x in where[len('ID IN ('):-1].split(',')}
            rows = [r for r in rows if r['ID'] in ids]
        elif where.startswith('ID>'):
            after = int(where[3:].split()[0])
            rows = sorted([r for r in rows if r['ID'] > after and r.get('TagCode') and r.get('NodeName') != 'UI'],
                          key=lambda r: r['ID'])[:1]
        elif where.startswith("EntType='card' AND ("):
            # Name search: every (... OR ...) group needs one LIKE that hits EntName.
            groups = re.findall(r"\(([^()]*)\)", where)
            def hit(row):
                return all(any(p in (row.get('EntName') or '') for p in re.findall(r"LIKE '%([^']*)%'", g))
                           for g in groups)
            rows = sorted([r for r in rows if r.get('EntType') == 'card' and hit(r)], key=lambda r: -r['ID'])
        elif where.startswith('PassingEntity IN ('):
            ids = {int(x) for x in where[len('PassingEntity IN ('):-1].split(',')}
            rows = [r for r in rows if r.get('PassingEntity') in ids]
        elif where.startswith("EventWhat<>'grant'"):
            # Last events of every card.
            limit = int(re.search(r'LIMIT (\d+)', where).group(1))
            rows = sorted([r for r in rows if r['EventWhat'] != 'grant'], key=lambda r: -r['ID'])[:limit]
        elif where.startswith('TagCode IN ('):
            codes = set(re.findall(r"'([0-9A-Fa-f]+)'", where))
            rows = [r for r in rows if r.get('TagCode') in codes]
        elif 'ORDER BY ID DESC LIMIT 1' in where:
            rows = sorted(rows, key=lambda r: -r['ID'])[:1]
        return [dict(r) for r in rows]

    def get(self, table, row_id):
        for r in self.tables.get(table, []):
            if r['ID'] == int(row_id):
                return dict(r)
        return None

    def next_key(self):
        self.key += 1
        return self.key * 10000 + 6726

    def insert(self, table, obj):
        self.writes.append(('POST', table, obj))
        self.tables.setdefault(table, []).append(dict(obj))

    def update(self, table, row_id, changes):
        self.writes.append(('PUT', table, row_id, changes))
        self.get_row(table, row_id).update(changes)

    def get_row(self, table, row_id):
        return next(r for r in self.tables[table] if r['ID'] == int(row_id))


def coached_card_tables():
    day = datetime(2026, 12, 3)
    return {
        'PassingEntities': [
            {'ID': 100, 'EntType': 'card', 'EntDate': TL(datetime(2026, 12, 3, 11, 14)), 'EntInvalid': 0,
             'EntName': '', 'EntSurname': '', 'More': '{"id":{"name":"ТЕСТ ТРЕНЬОР"}}'},
        ],
        'SaleDocumentRows': [
            {'ID': 201, 'PriceListID': 301},
            {'ID': 202, 'PriceListID': 302},
        ],
        'PriceList': [
            {'ID': 301, 'SvcType': 'Многократни посещения', 'SvcName': 'КОРЕКЦИЯ 08'},
            {'ID': 302, 'SvcType': 'Инструктор', 'SvcName': 'Инструктор 07'},
        ],
        'AccessTags': [
            {'ID': 401, 'TagType': 'rfid', 'TagCode': 'ABC123', 'PassingEntity': 100, 'PriceListID': 201,
             'StartCount': 7, 'VisitCount': 5, 'ValidFrom': TL(day), 'ValidTo': TL(datetime(2026, 12, 3, 23, 59, 59)),
             'CirCnt': 7, 'CirRem': 2, 'CirMark': TL(datetime(2026, 12, 3, 11, 16))},
            {'ID': 402, 'TagType': 'svc', 'TagCode': 'ABC123', 'PassingEntity': 100, 'PriceListID': 202,
             'StartCount': 7, 'VisitCount': 6, 'ValidFrom': TL(day), 'ValidTo': TL(datetime(2027, 1, 1, 23, 59, 59)),
             'CirCnt': 0, 'CirRem': 0, 'CirMark': TL(datetime(2026, 12, 3, 11, 16))},
        ],
        'AccessLog': [
            {'ID': 501, 'TagCode': 'ABC123', 'EventWhat': 'deny', 'EventTime': TL(datetime(2026, 12, 3, 11, 14, 50)),
             'NodeName': 'T1C', 'PassingDir': 0, 'Destination': '202', 'More': ''},
            {'ID': 502, 'TagCode': 'ABC123', 'EventWhat': 'check', 'EventTime': TL(datetime(2026, 12, 3, 11, 16, 15)),
             'NodeName': 'UI', 'PassingDir': 0, 'Destination': '202',
             'More': '{"servant":{"code":"0005","fullname":"Симо Иванов","id":"180056726"}}'},
            {'ID': 503, 'TagCode': 'ABC123', 'EventWhat': 'grant', 'EventTime': TL(datetime(2026, 12, 3, 11, 16, 40)),
             'NodeName': 'T1C', 'PassingDir': 0, 'Destination': '201', 'More': ''},
            {'ID': 504, 'TagCode': 'ABC123', 'EventWhat': 'pass', 'EventTime': TL(datetime(2026, 12, 3, 11, 16, 41)),
             'NodeName': 'T1C', 'PassingDir': 0, 'Destination': '201', 'More': ''},
            {'ID': 505, 'TagCode': 'ABC123', 'EventWhat': 'pass', 'EventTime': TL(datetime(2026, 12, 3, 11, 16, 54)),
             'NodeName': 'T1C', 'PassingDir': 1, 'Destination': '201', 'More': ''},
            {'ID': 506, 'TagCode': 'FFEE11', 'EventWhat': 'deny', 'EventTime': TL(datetime(2026, 12, 3, 11, 20)),
             'NodeName': 'T1C', 'PassingDir': 0, 'Destination': '',
             'More': '{ "reason" : "anti-rep", "reason" : "no-tag" }'},
        ],
    }


class TimeLogTests(SimpleTestCase):
    def test_round_trip(self):
        dt = datetime(2026, 12, 3, 11, 16, 41)
        self.assertEqual(timelog_to_datetime(datetime_to_timelog(dt)), dt)

    def test_known_value_from_live_database(self):
        # EventTime written by the instructor-check script on 2026-12-03.
        self.assertEqual(timelog_to_datetime(136009001836), datetime(2026, 12, 3, 10, 45, 44))

    def test_empty_values(self):
        for value in (None, '', 0, TIMELOG_EMPTY):
            self.assertIsNone(timelog_to_datetime(value))


class ResponseParsingTests(SimpleTestCase):
    def test_compact_form_becomes_dicts(self):
        data = {'fieldCount': 2, 'values': ['ID', 'TagCode', 1, 'A1', 2, 'B2']}
        self.assertEqual(rows_from_response(data), [{'ID': 1, 'TagCode': 'A1'}, {'ID': 2, 'TagCode': 'B2'}])

    def test_list_and_empty(self):
        self.assertEqual(rows_from_response([{'ID': 1}]), [{'ID': 1}])
        self.assertEqual(rows_from_response(None), [])

    def test_repeated_reason_keys_are_all_kept(self):
        _data, reasons = parse_more('{ "reason" : "anti-rep", "reason" : "no-tag" }')
        self.assertEqual(reasons, ['anti-rep', 'no-tag'])

    def test_broken_json_is_ignored(self):
        self.assertEqual(parse_more('{not json'), ({}, []))


class ClientTests(SimpleTestCase):
    def test_unreachable_service_raises_mist_error(self):
        client = MistClient(base_url='http://127.0.0.1:9/client', timeout=0.5)
        with self.assertRaises(MistError):
            client.query('AccessTags', "TagCode='ABC123'")
        self.assertFalse(client.is_running())

    @override_settings(MIST_SITE_ID=6726)
    def test_next_key_accepts_every_answer_shape(self):
        client = MistClient(base_url='http://127.0.0.1:9/client')
        for answer in ({'result': [1342001]}, {'result': 1342001}, [1342001], 1342001,
                       {'result': ['1342001']}, {'result': [13420016726]}):
            with patch.object(MistClient, '_get', return_value=answer):
                self.assertEqual(client.next_key(), 13420016726, answer)
        for answer in (None, {}, {'result': []}, {'result': 'x'}):
            with patch.object(MistClient, '_get', return_value=answer), self.assertRaises(MistError):
                client.next_key()


class CardOverviewTests(TestCase):
    def setUp(self):
        self.enterContext(translation.override('en'))
        self.mist = FakeMist(coached_card_tables())

    def test_card_rights_and_history(self):
        o = card_overview('abc123', NOW, client=self.mist)
        self.assertEqual(o['code'], 'ABC123')
        self.assertEqual(o['card']['name'], 'ТЕСТ ТРЕНЬОР')
        self.assertTrue(o['has_active'])

        svc, rfid = o['rights']
        self.assertEqual((svc['kind'], svc['service'], svc['left'], svc['per_day']), ('svc', 'Инструктор 07', 6, 0))
        self.assertIsNone(svc['left_today'])
        self.assertEqual((rfid['service'], rfid['left'], rfid['bought']), ('КОРЕКЦИЯ 08', 5, 7))
        self.assertEqual((rfid['per_day'], rfid['left_today']), (7, 5))
        self.assertEqual(rfid['valid_to'], '03.12.2026')

        events = [(h['event'], h['place']) for h in o['history']]
        # Newest first; the 'grant' before each pass is left out.
        self.assertEqual(events, [('pass', 'T1'), ('pass', 'T1'), ('check', 'Desk'), ('deny', 'T1')])
        exit_, entry, check, deny = o['history']
        self.assertEqual((str(exit_['event_label']), str(entry['event_label'])), ('Exit', 'Entry'))
        self.assertEqual(check['detail'], 'Симо Иванов')
        self.assertEqual(check['service'], 'Инструктор 07')
        self.assertEqual(entry['service'], 'КОРЕКЦИЯ 08')

    def test_every_holder_is_shown(self):
        """A card can change hands (lost, found, resold): each right and
        each event shows who held the card then."""
        tables = coached_card_tables()
        tables['PassingEntities'].append({'ID': 99, 'EntType': 'visit', 'EntDate': TL(datetime(2026, 11, 1)),
                                          'EntInvalid': 0, 'EntName': 'Мария', 'EntSurname': 'Петрова', 'More': ''})
        tables['SaleDocumentRows'].append({'ID': 200, 'PriceListID': 301})
        tables['AccessTags'].append({'ID': 399, 'TagType': 'rfid', 'TagCode': 'ABC123', 'PassingEntity': 99,
                                     'PriceListID': 200, 'StartCount': 1, 'VisitCount': 0,
                                     'ValidFrom': TL(datetime(2026, 11, 1)), 'ValidTo': TL(datetime(2026, 11, 1, 23, 59))})
        tables['AccessLog'].insert(0, {'ID': 400, 'TagCode': 'ABC123', 'EventWhat': 'pass',
                                       'EventTime': TL(datetime(2026, 11, 1, 10)), 'NodeName': 'T1C', 'PassingDir': 0,
                                       'Destination': '200', 'PassingEntity': 99, 'More': ''})
        o = card_overview('ABC123', NOW, client=FakeMist(tables))
        self.assertEqual([r['holder'] for r in o['rights']], ['ТЕСТ ТРЕНЬОР', 'ТЕСТ ТРЕНЬОР', 'Мария Петрова'])
        # The event without its own PassingEntity takes the owner of the right it used.
        self.assertEqual([h['holder'] for h in o['history']],
                         ['ТЕСТ ТРЕНЬОР'] * 4 + ['Мария Петрова'])
        self.assertEqual(o['card']['name'], 'ТЕСТ ТРЕНЬОР')
        # The Holders tab: newest holder first, marked as the current one.
        now_, before = o['holders']
        self.assertEqual((now_['name'], now_['current'], now_['entries']), ('ТЕСТ ТРЕНЬОР', True, 1))
        self.assertEqual((before['name'], before['current'], before['entries']), ('Мария Петрова', False, 1))
        self.assertEqual((before['since'], before['until'], before['services']), ('01.11.2026', '01.11.2026', 'КОРЕКЦИЯ 08'))

    def test_daily_counter_resets_on_a_new_day(self):
        o = card_overview('ABC123', datetime(2026, 12, 3, 23, 0), client=self.mist)
        self.assertEqual(o['rights'][1]['left_today'], 5)
        o = card_overview('ABC123', datetime(2026, 12, 4, 9, 0), client=self.mist)
        rfid = o['rights'][1]
        # The pass was opened for 3.12 only; the instructor right still runs,
        # so on 4.12 it waits for the next instructor check again.
        self.assertEqual(rfid['status'], 'locked')
        self.assertEqual(o['verdict'], 'waiting')

    def test_used_up_and_cancelled(self):
        tables = coached_card_tables()
        tables['AccessTags'][1]['VisitCount'] = 0
        tables['PassingEntities'][0]['EntInvalid'] = 1
        o = card_overview('ABC123', NOW, client=FakeMist(tables))
        self.assertEqual([r['status'] for r in o['rights']], ['cancelled', 'cancelled'])
        self.assertTrue(o['card']['cancelled'])
        self.assertFalse(o['has_active'])
        tables['PassingEntities'][0]['EntInvalid'] = 0
        o = card_overview('ABC123', NOW, client=FakeMist(tables))
        self.assertEqual([r['status'] for r in o['rights']], ['used_up', 'active'])

    def test_all_deny_reasons_are_listed(self):
        o = card_overview('FFEE11', NOW, client=self.mist)
        self.assertIsNone(o['card'])
        self.assertEqual(o['rights'], [])
        self.assertEqual(o['history'][0]['detail'], 'Passed a moment ago, No valid right on the card')

    def test_bad_code_never_reaches_mist(self):
        for bad in ("ABC'; DROP TABLE x;--", '', 'zz', 'ЖЖЖЖ'):
            with self.assertRaises(ValueError):
                card_overview(bad, NOW, client=self.mist)
        self.assertEqual(self.mist.queries, [])

    def test_id_lists_contain_only_numbers(self):
        tables = coached_card_tables()
        tables['AccessLog'][0]['Destination'] = '1) OR (1=1'
        mist = FakeMist(tables)
        card_overview('ABC123', NOW, client=mist)
        for table, where in mist.queries:
            if where.startswith('ID IN'):
                self.assertRegex(where, r'^ID IN \([0-9,]+\)$')


class CardCheckViewTests(TestCase):
    def setUp(self):
        self.cashier = User.objects.create_user(username='card-cashier', password='pass12345', role=User.CASHIER)
        self.warehouse = User.objects.create_user(username='card-warehouse', password='pass12345', role=User.WAREHOUSE)
        self.url = reverse('card_check')

    def test_login_and_permission(self):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 302)
        self.client.force_login(self.warehouse)
        self.assertEqual(self.client.get(self.url).status_code, 403)
        self.client.force_login(self.cashier)
        self.assertEqual(self.client.get(self.url).status_code, 200)

    def test_shows_the_card(self):
        self.client.force_login(self.cashier)
        with patch('STORA.access.services.MistClient', return_value=FakeMist(coached_card_tables())), \
                patch('STORA.access.views.reception_now', return_value=NOW):
            response = self.client.get(self.url, {'code': 'ABC123'}, HTTP_ACCEPT_LANGUAGE='en')
        self.assertContains(response, 'Has an active pass')
        self.assertContains(response, 'ТЕСТ ТРЕНЬОР')
        self.assertContains(response, 'Instructor checked')
        # The box at the top: the pass, its visits and its trainings left.
        main = response.context['main']
        self.assertEqual((main['service'], main['left'], main['bought']), ('КОРЕКЦИЯ 08', 5, 7))
        self.assertEqual((main['per_day'], main['left_today']), (7, 5))
        self.assertEqual((main['coach_left'], main['coach_bought']), (6, 7))
        self.assertEqual((response.context['live_rights'], response.context['old_rights']), (2, 0))
        self.assertContains(response, 'card-holders-data')

    def test_unknown_card(self):
        self.client.force_login(self.cashier)
        with patch('STORA.access.services.MistClient', return_value=FakeMist(coached_card_tables())):
            response = self.client.get(self.url, {'code': 'FFFF00'}, HTTP_ACCEPT_LANGUAGE='en')
        self.assertContains(response, 'is not in the turnstile program')

    def test_mist_down_is_a_message_not_an_error_page(self):
        self.client.force_login(self.cashier)
        with patch('STORA.access.services.MistClient') as client_cls:
            client_cls.return_value.query.side_effect = MistError('down')
            response = self.client.get(self.url, {'code': 'ABC123'}, HTTP_ACCEPT_LANGUAGE='en')
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'is not answering')

    def test_text_that_is_not_a_code_is_a_name_search(self):
        self.client.force_login(self.cashier)
        with patch('STORA.access.services.MistClient', return_value=FakeMist(coached_card_tables())):
            response = self.client.get(self.url, {'code': 'hello world'}, HTTP_ACCEPT_LANGUAGE='en')
        self.assertContains(response, 'No card with the name')


def locked_card_tables():
    """The test-3 card: pass written locked (valid only yesterday), the
    instructor right running for a month."""
    tables = coached_card_tables()
    rfid = tables['AccessTags'][0]
    rfid.update({'VisitCount': 7, 'CirRem': 0, 'CirMark': TIMELOG_EMPTY,
                 'ValidFrom': TL(datetime(2026, 12, 2)), 'ValidTo': TL(datetime(2026, 12, 2, 23, 59, 59))})
    svc = tables['AccessTags'][1]
    svc.update({'VisitCount': 7, 'CirCnt': 2, 'CirRem': 0, 'CirMark': TIMELOG_EMPTY})
    tables['PriceList'][1]['ID'] = 59036726
    tables['SaleDocumentRows'][1]['PriceListID'] = 59036726
    return tables


class InstructorCheckTests(TestCase):
    def setUp(self):
        self.enterContext(translation.override('en'))
        self.simo = Trainer.objects.create(code='0005', name='Симо Иванов', mist_person_id=180056726)
        self.other = Trainer.objects.create(code='0011', name='Теодор Теодор')
        self.service = InstructorService.objects.create(mist_price_list_id=59036726, name='Инструктор 07')
        self.service.trainers.add(self.simo)
        self.user = User.objects.create_user(username='desk', password='pass12345', role=User.CASHIER)
        self.mist = FakeMist(locked_card_tables())

    def test_overview_shows_waiting_card_with_its_trainers(self):
        o = card_overview('ABC123', NOW, client=self.mist)
        self.assertEqual(o['verdict'], 'waiting')
        self.assertEqual(o['rights'][1]['status'], 'locked')
        (item,) = o['coached']
        self.assertEqual(item['trainers'], [{'id': self.simo.pk, 'name': 'Симо Иванов'}])
        self.assertEqual(item['reason'], '')

    def test_check_writes_event_takes_a_training_and_opens_the_pass_for_today(self):
        check = check_instructor('ABC123', 402, self.simo, self.user, NOW, client=self.mist)
        post = self.mist.writes[0]
        self.assertEqual(post[:2], ('POST', 'AccessLog'))
        event = post[2]
        self.assertEqual((event['EventWhat'], event['EventKind'], event['NodeName']), ('check', 'svc', 'UI'))
        self.assertEqual((event['TagCode'], event['Destination'], event['PassingEntity']), ('ABC123', '202', '100'))
        self.assertEqual(json.loads(event['More'])['servant'],
                         {'code': '0005', 'fullname': 'Симо Иванов', 'id': '180056726'})
        svc = self.mist.get_row('AccessTags', 402)
        self.assertEqual((svc['VisitCount'], svc['CirRem']), (6, 1))
        rfid = self.mist.get_row('AccessTags', 401)
        self.assertEqual(timelog_to_datetime(rfid['ValidFrom']), datetime(2026, 12, 3))
        self.assertEqual(timelog_to_datetime(rfid['ValidTo']), datetime(2026, 12, 3, 23, 59, 59))
        self.assertTrue(check.unlocked)
        self.assertEqual((check.trainer_name, check.service_name, check.checked_by), ('Симо Иванов', 'Инструктор 07', self.user))
        self.assertEqual(check.mist_log_id, event['ID'])
        o = card_overview('ABC123', NOW, client=self.mist)
        self.assertEqual(o['verdict'], 'ok')

    def test_pass_never_opens_past_the_instructor_right(self):
        self.mist.get_row('AccessTags', 402)['ValidTo'] = TL(datetime(2026, 12, 3, 18, 0))
        check_instructor('ABC123', 402, self.simo, self.user, NOW, client=self.mist)
        rfid = self.mist.get_row('AccessTags', 401)
        self.assertEqual(timelog_to_datetime(rfid['ValidTo']), datetime(2026, 12, 3, 18, 0))

    def test_a_pass_that_is_not_locked_is_left_alone(self):
        tables = coached_card_tables()          # an old-cashier card: pass valid for the whole period
        tables['PriceList'][1]['ID'] = 59036726
        tables['SaleDocumentRows'][1]['PriceListID'] = 59036726
        rfid_before = dict(tables['AccessTags'][0])
        mist = FakeMist(tables)
        check = check_instructor('ABC123', 402, self.simo, self.user, NOW, client=mist)
        self.assertFalse(check.unlocked)
        after = mist.get_row('AccessTags', 401)
        self.assertEqual((after['ValidFrom'], after['ValidTo']), (rfid_before['ValidFrom'], rfid_before['ValidTo']))

    def test_daily_limit(self):
        check_instructor('ABC123', 402, self.simo, self.user, NOW, client=self.mist)
        check_instructor('ABC123', 402, self.simo, self.user, NOW, client=self.mist)
        with self.assertRaisesMessage(CheckRefused, 'as many times as allowed today'):
            check_instructor('ABC123', 402, self.simo, self.user, NOW, client=self.mist)
        self.assertEqual(InstructorCheck.objects.count(), 2)

    def test_refusals_write_nothing(self):
        with self.assertRaisesMessage(CheckRefused, 'does not lead this service'):
            check_instructor('ABC123', 402, self.other, self.user, NOW, client=self.mist)
        with self.assertRaisesMessage(CheckRefused, 'not on card'):
            check_instructor('FFEE11', 402, self.simo, self.user, NOW, client=self.mist)
        with self.assertRaisesMessage(CheckRefused, 'not on card'):
            check_instructor('ABC123', 401, self.simo, self.user, NOW, client=self.mist)
        self.mist.get_row('AccessTags', 402)['VisitCount'] = 0
        with self.assertRaisesMessage(CheckRefused, 'not active'):
            check_instructor('ABC123', 402, self.simo, self.user, NOW, client=self.mist)
        self.mist.get_row('AccessTags', 402)['VisitCount'] = 3
        self.mist.get_row('AccessTags', 401)['VisitCount'] = 0
        with self.assertRaisesMessage(CheckRefused, 'no visits left'):
            check_instructor('ABC123', 402, self.simo, self.user, NOW, client=self.mist)
        self.assertEqual(self.mist.writes, [])
        self.assertFalse(InstructorCheck.objects.exists())

    def test_service_without_trainers_in_stora_says_so(self):
        self.service.delete()
        (item,) = card_overview('ABC123', NOW, client=self.mist)['coached']
        self.assertIn('does not know which trainers', item['reason'])

    def test_view_checks_and_comes_back_to_the_card(self):
        self.client.force_login(self.user)
        with patch('STORA.access.services.MistClient', return_value=self.mist), \
                patch('STORA.access.views.reception_now', return_value=NOW):
            response = self.client.post(reverse('instructor_check'),
                                        {'code': 'abc123', 'svc_tag_id': '402', 'trainer': self.simo.pk},
                                        HTTP_ACCEPT_LANGUAGE='en', follow=True)
        self.assertRedirects(response, reverse('card_check') + '?code=ABC123')
        self.assertContains(response, 'The turnstile is open for this card until the end of the day')
        self.assertContains(response, 'Has an active pass')
        self.assertEqual(InstructorCheck.objects.get().checked_by, self.user)

    def test_view_shows_refusal(self):
        self.client.force_login(self.user)
        with patch('STORA.access.services.MistClient', return_value=self.mist), \
                patch('STORA.access.views.reception_now', return_value=NOW):
            response = self.client.post(reverse('instructor_check'),
                                        {'code': 'ABC123', 'svc_tag_id': '402', 'trainer': self.other.pk},
                                        HTTP_ACCEPT_LANGUAGE='en', follow=True)
        self.assertContains(response, 'does not lead this service')

    def test_view_needs_post_and_permission(self):
        warehouse = User.objects.create_user(username='wh', password='pass12345', role=User.WAREHOUSE)
        self.client.force_login(warehouse)
        self.assertEqual(self.client.post(reverse('instructor_check'), {}).status_code, 403)
        self.client.force_login(self.user)
        self.assertEqual(self.client.get(reverse('instructor_check')).status_code, 405)


class TappedCardTests(TestCase):
    def test_start_then_first_card_at_a_turnstile(self):
        mist = FakeMist(coached_card_tables())
        self.assertEqual(last_tapped_card(client=mist), {'last_id': 506})
        self.assertEqual(last_tapped_card(503, client=mist), {'code': 'ABC123'})
        self.assertEqual(last_tapped_card(506, client=mist), {'code': None})

    def test_endpoint(self):
        user = User.objects.create_user(username='tap', password='pass12345', role=User.CASHIER)
        self.client.force_login(user)
        with patch('STORA.access.services.MistClient', return_value=FakeMist(coached_card_tables())):
            self.assertEqual(self.client.get(reverse('tapped_card')).json(), {'last_id': 506})
            self.assertEqual(self.client.get(reverse('tapped_card'), {'after': 505}).json(), {'code': 'FFEE11'})
        with patch('STORA.access.services.MistClient') as client_cls:
            client_cls.return_value.query.side_effect = MistError('down')
            self.assertEqual(self.client.get(reverse('tapped_card')).status_code, 503)


class ImportInstructorsTests(TestCase):
    def test_import_twice_is_safe(self):
        data = {'trainers': [{'code': '0005', 'name': 'Симо Иванов ', 'mist_person_id': 180056726},
                             {'code': '0007', 'name': 'Георги Керезов', 'mist_person_id': 1486026726}],
                'services': [{'mist_price_list_id': 59036726, 'name': 'Инструктор 07', 'trainers': ['0005', '0007', '9999']}]}
        with tempfile.NamedTemporaryFile('w', suffix='.json', delete=False, encoding='utf-8') as fh:
            json.dump(data, fh, ensure_ascii=False)
        self.addCleanup(os.unlink, fh.name)
        err = StringIO()
        call_command('import_instructors', fh.name, stdout=StringIO(), stderr=err)
        call_command('import_instructors', fh.name, stdout=StringIO(), stderr=StringIO())
        self.assertIn('9999', err.getvalue())
        service = InstructorService.objects.get()
        self.assertEqual(sorted(service.trainers.values_list('code', flat=True)), ['0005', '0007'])
        self.assertEqual(Trainer.objects.get(code='0005').name, 'Симо Иванов')


# ---- desk reader ----

from datetime import timedelta  # noqa: E402

from django.test import override_settings  # noqa: E402
from django.utils import timezone  # noqa: E402

from .management.commands import desk_reader as desk_reader_cmd  # noqa: E402
from .microb import DeskReader, MicrobError, checksum, parse_answer, request  # noqa: E402
from .models import DeskReaderState, DeskReaderTap  # noqa: E402
from .services import desk_reader_poll, desk_reader_status  # noqa: E402


def board_answer(data):
    """What the board sends back: ACK "FA", then STX data ETX HH."""
    body = b'\x02' + data.encode() + b'\x03'
    return b'\x06FA' + body + checksum(body)


class FakeSerial:
    """A serial port with a reader behind it. `script` is a list of answers
    (strings like 'y0000', or None for silence) handed out one per request."""

    def __init__(self, script):
        self.script = list(script)
        self.sent = []
        self.pending = b''
        self.closed = False

    def reset_input_buffer(self):
        self.pending = b''

    def write(self, frame):
        self.sent.append(frame)
        answer = self.script.pop(0) if self.script else None
        if isinstance(answer, Exception):
            raise answer
        self.pending = board_answer(answer) if answer is not None else b''

    def read(self, n):
        out, self.pending = self.pending[:n], self.pending[n:]
        return out

    def close(self):
        self.closed = True


class MicrobFrameTests(SimpleTestCase):
    def test_request_frame_matches_the_probe_log(self):
        # From desk-20261203-201002.log: the board answered exactly these.
        self.assertEqual(request('y', 'TS'), b'\x01y\x12TS\x14' + checksum(b'\x01y\x12TS\x14'))
        raw = bytes.fromhex('06 46 41 02 79 38 30 30 30 33 32 30 30 35 42 35 32 46 44 03 38 44')
        self.assertEqual(parse_answer(raw), 'y800032005B52FD')

    def test_bad_checksum_and_silence(self):
        raw = bytes.fromhex('06 46 41 02 79 30 30 30 30 03 43 33')
        with self.assertRaises(MicrobError):
            parse_answer(raw)
        self.assertIsNone(parse_answer(b''))


class DeskReaderPollTests(SimpleTestCase):
    def test_no_card(self):
        port = FakeSerial(['y0000'])
        self.assertEqual(DeskReader(port, answer_timeout=0.05).poll(), '')
        self.assertEqual(len(port.sent), 1)

    def test_card_is_asked_for_right_away(self):
        port = FakeSerial(['y8000', 'y80003300700279'])
        self.assertEqual(DeskReader(port, answer_timeout=0.05).poll(), '3300700279')
        self.assertIn(b'TC', port.sent[1])

    def test_only_reads(self):
        port = FakeSerial(['y0000', 'y8000', 'y800032005B52FD'])
        reader = DeskReader(port, answer_timeout=0.05)
        reader.poll()
        reader.poll()
        commands = {frame[3:5] for frame in port.sent}
        self.assertEqual(commands, {b'TS', b'TC'})

    def test_silent_board(self):
        self.assertIsNone(DeskReader(FakeSerial([None]), answer_timeout=0.05).poll())

    def test_answer_from_another_board(self):
        with self.assertRaises(MicrobError):
            DeskReader(FakeSerial(['a0000']), answer_timeout=0.05).poll()


@patch.object(desk_reader_cmd, 'POLL_PAUSE', 0)
@patch.object(desk_reader_cmd, 'ANSWER_TIMEOUT', 0.02)
@patch.object(desk_reader_cmd, 'close_old_connections', lambda: None)   # would close the test's transaction
class DeskReaderCommandTests(TestCase):
    def run_reader(self, script, rounds):
        port = FakeSerial(script)
        with patch.object(desk_reader_cmd, 'open_serial', return_value=port):
            call_command('desk_reader', port='COM9', once=True, rounds=rounds, stdout=StringIO(), stderr=StringIO())
        return port

    def test_touched_cards_are_saved_once(self):
        # The same card twice in a row (held on the reader) is one touch.
        port = self.run_reader(['y0000', 'y8000', 'y800032005B52FD', 'y8000', 'y800032005B52FD',
                                'y8000', 'y80003300700279'], rounds=4)
        self.assertEqual(list(DeskReaderTap.objects.order_by('id').values_list('code', flat=True)),
                         ['32005B52FD', '3300700279'])
        self.assertTrue(port.closed)
        state = DeskReaderState.objects.get(pk=1)
        self.assertEqual((state.problem, state.port), ('', 'COM9'))

    def test_busy_port(self):
        with patch.object(desk_reader_cmd, 'open_serial', side_effect=PermissionError('Access denied')):
            call_command('desk_reader', port='COM9', once=True, stdout=StringIO(), stderr=StringIO())
        self.assertEqual(DeskReaderState.objects.get(pk=1).problem, DeskReaderState.PORT_BUSY)

    def test_silent_reader(self):
        self.run_reader([None] * 12, rounds=12)
        self.assertEqual(DeskReaderState.objects.get(pk=1).problem, DeskReaderState.NO_ANSWER)

    def test_unplugged_port_stops_the_round(self):
        port = self.run_reader(['y0000', OSError('device removed')], rounds=5)
        self.assertEqual(DeskReaderState.objects.get(pk=1).problem, DeskReaderState.ERROR)
        self.assertEqual(len(port.sent), 2)

    def test_needs_a_port(self):
        from django.core.management.base import CommandError
        with self.assertRaises(CommandError):
            call_command('desk_reader', port='', once=True, stdout=StringIO())


class DeskReaderStatusTests(TestCase):
    def setUp(self):
        self.enterContext(translation.override('en'))

    @override_settings(DESK_READER_PORT='')
    def test_no_reader_in_this_shop(self):
        self.assertEqual(desk_reader_status()[0], 'off')

    @override_settings(DESK_READER_PORT='COM9')
    def test_reader_never_started(self):
        self.assertEqual(desk_reader_status(), ('down', 'The desk reader program is not running.'))

    def test_fresh_ok_stale_and_problem(self):
        now = timezone.now()
        state = DeskReaderState.objects.create(pk=1, seen_at=now, port='COM9')
        self.assertEqual(desk_reader_status(now)[0], 'ok')
        self.assertEqual(desk_reader_status(now + timedelta(seconds=30))[0], 'down')
        state.problem = DeskReaderState.PORT_BUSY
        state.save()
        status, message = desk_reader_status(now)
        self.assertEqual(status, 'down')
        self.assertIn('MISTickets', message)

    def test_poll_returns_only_fresh_new_taps(self):
        DeskReaderState.objects.create(pk=1, seen_at=timezone.now(), port='COM9')
        old = DeskReaderTap.objects.create(code='AAAA11')
        start = desk_reader_poll()
        self.assertEqual(start['last_id'], old.pk)
        self.assertNotIn('code', start)
        self.assertNotIn('code', desk_reader_poll(old.pk))
        tap = DeskReaderTap.objects.create(code='32005B52FD')
        self.assertEqual(desk_reader_poll(old.pk)['code'], '32005B52FD')
        DeskReaderTap.objects.filter(pk=tap.pk).update(read_at=timezone.now() - timedelta(minutes=1))
        self.assertNotIn('code', desk_reader_poll(old.pk))   # touched long ago: not opened any more


class DeskReaderViewTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='desk-r', password='pass12345', role=User.CASHIER)
        self.client.force_login(self.user)

    def test_endpoint(self):
        DeskReaderState.objects.create(pk=1, seen_at=timezone.now(), port='COM9')
        tap = DeskReaderTap.objects.create(code='32005B52FD')
        data = self.client.get(reverse('desk_reader_card'), {'after': tap.pk - 1}).json()
        self.assertEqual((data['reader'], data['code'], data['last_id']), ('ok', '32005B52FD', tap.pk))
        self.assertEqual(self.client.get(reverse('desk_reader_card'), {'after': 'x'}).status_code, 400)

    def test_card_check_page_hides_the_turnstile_button_when_the_reader_works(self):
        DeskReaderState.objects.create(pk=1, seen_at=timezone.now(), port='COM9')
        response = self.client.get(reverse('card_check'), HTTP_ACCEPT_LANGUAGE='en')
        self.assertContains(response, 'Desk reader ready')
        self.assertContains(response, 'id="card-tap-btn" hidden')

    @override_settings(DESK_READER_PORT='')
    def test_card_check_page_without_a_reader(self):
        response = self.client.get(reverse('card_check'), HTTP_ACCEPT_LANGUAGE='en')
        self.assertNotContains(response, 'id="card-tap-btn" hidden')
        self.assertContains(response, 'desk-reader-chip--off')


# ---- selling a package onto a card ----

from datetime import date  # noqa: E402
from decimal import Decimal  # noqa: E402

from STORA.products.models import Product  # noqa: E402
from STORA.sales.models import RefundAttributes, SaleAttributes  # noqa: E402

from .cards import CardLine, CardSaleError, parse_card_line, sell_cards  # noqa: E402
from .models import AccessPackage, CardSale  # noqa: E402


class WritableMist(FakeMist):
    def __init__(self, tables=None, running=True):
        super().__init__(tables or {})
        self.running = running

    def is_running(self):
        return self.running

    def written(self, table):
        return [w[2] for w in self.writes if w[0] == 'POST' and w[1] == table]


def make_packages():
    coach = InstructorService.objects.create(mist_price_list_id=59036726, name='Инструктор 07')
    group = AccessPackage.objects.create(
        name='07 групови занимания', mist_price_list_id=66336726, visits=7, per_day=2, window_minutes=120, days=35,
        needs_name=True, instructor_service=coach, instructor_visits=7, instructor_per_day=0,
        product=Product.objects.create(internal_code='K6633', name='07 групови занимания', sell_price=Decimal('90.00')))
    single = AccessPackage.objects.create(
        name='MULTISPORT', mist_price_list_id=99236726, visits=1, per_day=1, window_minutes=120, days=1,
        product=Product.objects.create(internal_code='K9923', name='MULTISPORT', sell_price=Decimal('0')))
    service_coach = InstructorService.objects.create(mist_price_list_id=28116726, name='Инструктор')
    service = AccessPackage.objects.create(
        name='Инструктор', kind=AccessPackage.SERVICE, mist_price_list_id=28116726, visits=1, per_day=2,
        window_minutes=120, instructor_service=service_coach,
        product=Product.objects.create(internal_code='K2811', name='Инструктор', sell_price=Decimal('12.00')))
    return group, single, service


class ParseCardLineTests(TestCase):
    def setUp(self):
        self.enterContext(translation.override('en'))
        self.group, self.single, _service = make_packages()
        self.today = date(2026, 12, 3)

    def test_default_and_custom_period(self):
        line = parse_card_line('{"code": "32005b52fd", "name": "  Ива   Петрова "}', self.group, Decimal('90'), self.today)
        self.assertEqual((line.code, line.name), ('32005B52FD', 'Ива Петрова'))
        self.assertEqual((line.valid_from, line.valid_to), (date(2026, 12, 3), date(2027, 1, 6)))   # 35 days
        line = parse_card_line({'code': '32005B52FD', 'name': 'Ива', 'from': '2026-12-05', 'to': '2026-12-31'},
                               self.group, Decimal('90'), self.today)
        self.assertEqual((line.valid_from, line.valid_to), (date(2026, 12, 5), date(2026, 12, 31)))

    def test_refusals(self):
        for raw, text in [('{}', 'scan the card'), ('{"code": "32005B52FD"}', 'name'),
                          ('{"code": "32005B52FD", "name": "A", "from": "2026-12-10", "to": "2026-12-05"}', 'ends before'),
                          ('{"code": "32005B52FD", "name": "A", "from": "2026-11-01", "to": "2026-11-30"}', 'already over')]:
            with self.assertRaisesMessage(CardSaleError, text):
                parse_card_line(raw, self.group, Decimal('90'), self.today)
        # A one-day visit needs no name.
        self.assertEqual(parse_card_line('{"code": "3300700279"}', self.single, 0, self.today).name, '')


class SellCardsTests(TestCase):
    def setUp(self):
        self.enterContext(translation.override('en'))
        self.group, self.single, self.service = make_packages()
        self.user = User.objects.create_user(username='seller', password='pass12345', role=User.CASHIER)
        self.now = datetime(2026, 12, 3, 15, 0)

    def line(self, package, code='32005B52FD', name='Ива', price=None, days=None):
        to = date(2026, 12, 3) + timedelta(days=(days or package.days) - 1)
        return CardLine(package, code, name, date(2026, 12, 3), to, package.price if price is None else price)

    def test_coached_pass_is_written_locked_with_the_instructor_in_zone_svc(self):
        mist = WritableMist()
        sold = sell_cards([self.line(self.group)], self.user, self.now, client=mist)
        entity, = mist.written('PassingEntities')
        self.assertEqual((entity['EntType'], entity['EntName'], entity['EntCode']), ('card', 'Ива', f"C{entity['ID']}"))
        more = json.loads(entity['More'])
        self.assertEqual((more['params']['count'], more['params']['price'], more['params']['to']), (7, 9000, 20270106235959))
        doc, = mist.written('SaleDocuments')
        self.assertEqual(doc['TotalPrice'], 9000)
        rows = mist.written('SaleDocumentRows')
        self.assertEqual([r['PriceListID'] for r in rows], [66336726, 59036726])
        rfid, svc = mist.written('AccessTags')
        self.assertEqual((rfid['TagType'], rfid['TagZone'], rfid['VisitCount'], rfid['CirCnt']), ('rfid', 'IN,OUT', 7, 2))
        self.assertEqual(timelog_to_datetime(rfid['ValidTo']), datetime(2026, 12, 2, 23, 59, 59))   # locked
        self.assertEqual((svc['TagType'], svc['TagZone'], svc['VisitCount']), ('svc', 'SVC', 7))
        self.assertEqual(timelog_to_datetime(svc['ValidTo']), datetime(2027, 1, 6, 23, 59, 59))
        self.assertEqual((rfid['PriceListID'], svc['PriceListID']), (rows[0]['ID'], rows[1]['ID']))
        # The tags are the last thing written: a half-written card never opens the turnstile.
        self.assertEqual([w[1] for w in mist.writes][-2:], ['AccessTags', 'AccessTags'])
        card, = sold
        self.assertTrue(card.locked)
        self.assertEqual((card.mist_rfid_tag_id, card.mist_svc_tag_id), (rfid['ID'], svc['ID']))

    def test_written_card_is_unlocked_by_an_instructor_check(self):
        mist = WritableMist()
        sell_cards([self.line(self.group)], self.user, self.now, client=mist)
        trainer = Trainer.objects.create(code='0005', name='Симо Иванов')
        self.group.instructor_service.trainers.add(trainer)
        overview = card_overview('32005B52FD', self.now, client=mist)
        self.assertEqual(overview['verdict'], 'waiting')
        check = check_instructor('32005B52FD', overview['coached'][0]['svc_tag_id'], trainer, self.user, self.now,
                                 client=mist)
        self.assertTrue(check.unlocked)
        self.assertEqual(card_overview('32005B52FD', self.now, client=mist)['verdict'], 'ok')

    def test_one_day_visit_without_name(self):
        mist = WritableMist()
        sell_cards([self.line(self.single, code='3300700279', name='')], self.user, self.now, client=mist)
        entity, = mist.written('PassingEntities')
        self.assertEqual((entity['EntType'], json.loads(entity['More'])['id']), ('visit', {}))
        rfid, = mist.written('AccessTags')
        self.assertEqual(timelog_to_datetime(rfid['ValidFrom']), datetime(2026, 12, 3))
        self.assertEqual(timelog_to_datetime(rfid['ValidTo']), datetime(2026, 12, 3, 23, 59, 59))

    def test_service_goes_onto_the_card_sold_in_the_same_sale(self):
        mist = WritableMist()
        sold = sell_cards([self.line(self.service, code='3300700279'), self.line(self.single, code='3300700279')],
                          self.user, self.now, client=mist)
        entity, = mist.written('PassingEntities')
        svc = [t for t in mist.written('AccessTags') if t['TagType'] == 'svc'][0]
        self.assertEqual((svc['PassingEntity'], svc['TagZone']), (entity['ID'], 'SVC'))
        self.assertEqual([c.package_name for c in sold], ['MULTISPORT', 'Инструктор'])

    def test_service_onto_an_existing_card_and_onto_nothing(self):
        mist = WritableMist(coached_card_tables())
        sell_cards([self.line(self.service, code='ABC123')], self.user, self.now, client=mist)
        svc = mist.written('AccessTags')[0]
        self.assertEqual(svc['PassingEntity'], coached_card_tables()['AccessTags'][0]['PassingEntity'])
        with self.assertRaisesMessage(CardSaleError, 'no valid pass'):
            sell_cards([self.line(self.service, code='FFEE11')], self.user, self.now, client=WritableMist())

    def test_mist_down_writes_nothing(self):
        mist = WritableMist(running=False)
        with self.assertRaisesMessage(CardSaleError, 'not answering'):
            sell_cards([self.line(self.group)], self.user, self.now, client=mist)
        self.assertEqual(mist.writes, [])
        self.assertFalse(CardSale.objects.exists())


class PosCardSaleTests(TestCase):
    """The cash register: a package line carries its card, the sale writes it."""

    def setUp(self):
        self.group, self.single, self.service = make_packages()
        self.cashier = User.objects.create_user(username='pos-card', password='pass12345', role=User.CASHIER)
        self.client.force_login(self.cashier)
        self.water = Product.objects.create(internal_code='P0000099', name='Вода', sell_price=Decimal('0.75'))

    def post(self, lines):
        data = {'cashier': self.cashier.pk, 'items-TOTAL_FORMS': str(len(lines)), 'items-INITIAL_FORMS': '0',
                'items-MIN_NUM_FORMS': '0', 'items-MAX_NUM_FORMS': '1000',
                'payment_method': 'CASH', 'amount_paid': '100.00', 'change_due': '9.25'}
        for i, (product, qty, card) in enumerate(lines):
            data.update({f'items-{i}-sale_item': product.pk, f'items-{i}-sale_quantity': str(qty),
                         f'items-{i}-price_at_sale': str(product.sell_price),
                         f'items-{i}-total_price_row': str(product.sell_price * qty), f'items-{i}-DELETE': ''})
            if card is not None:
                data[f'items-{i}-card'] = json.dumps(card)
        return self.client.post(reverse('sale_add'), data, HTTP_ACCEPT_LANGUAGE='en')

    def test_card_and_water_in_one_sale(self):
        mist = WritableMist()
        with patch('STORA.access.cards.MistClient', return_value=mist):
            response = self.post([(self.group.product, 1, {'code': '32005B52FD', 'name': 'Ива'}),
                                  (self.water, 1, None)])
        self.assertRedirects(response, reverse('sale_add'))
        sale = SaleAttributes.objects.get()
        self.assertEqual(sale.total_amount, Decimal('90.75'))
        card = CardSale.objects.get()
        self.assertEqual((card.sale, card.card_code, card.holder_name, card.price), (sale, '32005B52FD', 'Ива', Decimal('90.00')))
        self.assertEqual(len(mist.written('AccessTags')), 2)

    def test_missing_card_keeps_the_cart_and_sells_nothing(self):
        with patch('STORA.access.cards.MistClient', return_value=WritableMist()):
            response = self.post([(self.group.product, 1, None), (self.water, 1, None)])
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'scan the card first')
        self.assertFalse(SaleAttributes.objects.exists())

    def test_mist_down_undoes_the_sale(self):
        with patch('STORA.access.cards.MistClient', return_value=WritableMist(running=False)):
            response = self.post([(self.group.product, 1, {'code': '32005B52FD', 'name': 'Ива'})])
        self.assertContains(response, 'Nothing was sold')
        self.assertFalse(SaleAttributes.objects.exists())
        self.assertFalse(CardSale.objects.exists())
        self.water.refresh_from_db()

    def test_two_cards_on_one_line_is_refused(self):
        with patch('STORA.access.cards.MistClient', return_value=WritableMist()):
            response = self.post([(self.single.product, 2, {'code': '3300700279'})])
        self.assertContains(response, 'one card per line')
        self.assertFalse(SaleAttributes.objects.exists())

    def with_trainer_addon(self):
        self.single.trainer_addon = self.service.instructor_service
        self.single.trainer_price = Decimal('10.00')
        self.single.save()

    def test_trainer_addon_is_one_line_with_the_price_and_the_right(self):
        self.with_trainer_addon()
        mist = WritableMist()
        with patch('STORA.access.cards.MistClient', return_value=mist):
            # The cashier's page posts the catalog price; the server adds the trainer.
            response = self.post([(self.single.product, 1, {'code': '3300700279', 'trainer': True})])
        self.assertRedirects(response, reverse('sale_add'))
        sale = SaleAttributes.objects.get()
        item, = sale.items.all()
        self.assertEqual((sale.total_amount, item.price_at_sale), (Decimal('10.00'), Decimal('10.00')))
        with translation.override('en'):
            self.assertEqual(item.display_name, 'MULTISPORT + trainer')
        card = CardSale.objects.get()
        self.assertEqual((card.price, card.trainer_price, card.locked), (Decimal('10.00'), Decimal('10.00'), False))
        rows = mist.written('SaleDocumentRows')
        self.assertEqual([(r['PriceListID'], r['FinalPrice']) for r in rows], [(99236726, 0), (28116726, 1000)])
        rfid, svc = mist.written('AccessTags')
        self.assertEqual((svc['TagType'], svc['TagZone'], svc['VisitCount']), ('svc', 'SVC', 1))
        # Not locked: the pass ends on the day it starts, not "yesterday".
        self.assertEqual(timelog_to_datetime(rfid['ValidTo']).date(), timelog_to_datetime(rfid['ValidFrom']).date())

    def test_trainer_tick_is_ignored_where_not_offered(self):
        mist = WritableMist()
        with patch('STORA.access.cards.MistClient', return_value=mist):
            self.post([(self.single.product, 1, {'code': '3300700279', 'trainer': True})])
        item = SaleAttributes.objects.get().items.get()
        self.assertEqual((item.price_at_sale, item.line_name), (Decimal('0.00'), ''))
        self.assertEqual(len(mist.written('AccessTags')), 1)

    def test_products_data_offers_the_trainer(self):
        self.with_trainer_addon()
        response = self.client.get(reverse('sale_add'), HTTP_ACCEPT_LANGUAGE='en')
        data = {p['name']: p['card'] for p in response.context['products_data']}
        self.assertEqual((data['MULTISPORT']['trainer_price'], data['MULTISPORT']['trainer_name']),
                         (10.0, 'MULTISPORT + trainer'))
        self.assertIsNone(data['07 групови занимания']['trainer_price'])

    def test_products_data_marks_packages(self):
        response = self.client.get(reverse('sale_add'))
        data = {p['name']: p['card'] for p in response.context['products_data']}
        self.assertEqual(data['07 групови занимания']['needs_name'], True)
        self.assertEqual(data['07 групови занимания']['days'], 35)
        self.assertIsNone(data['Вода'])


class CardStornoTests(TestCase):
    """Storno of a card line: money back through the normal refund, and the
    card switched off in MISTd in the same go (or nothing at all)."""
    NOW = datetime(2026, 12, 4, 10, 0)

    def setUp(self):
        self.group, self.single, self.service = make_packages()
        self.cashier = User.objects.create_user(username='storno', password='pass12345', role=User.CASHIER)
        self.client.force_login(self.cashier)
        self.water = Product.objects.create(internal_code='P0000098', name='Вода', sell_price=Decimal('0.75'))
        self.mist = WritableMist()
        self.enterContext(patch('STORA.access.cards.MistClient', return_value=self.mist))
        self.enterContext(patch('STORA.sales.views.reception_now', return_value=self.NOW))
        # Two cards and a water on one receipt.
        PosCardSaleTests.post(self, [(self.group.product, 1, {'code': '32005B52FD', 'name': 'Ива'}),
                                     (self.single.product, 1, {'code': '3300700279', 'name': 'Петър'}),
                                     (self.water, 1, None)])
        self.sale = SaleAttributes.objects.get()

    def refund(self, *items):
        data = {'reason': 'OPERATOR_ERROR'}
        data.update({f'refund_qty_{item.pk}': '1' for item in items})
        return self.client.post(reverse('refund_new', args=[self.sale.pk]), data, HTTP_ACCEPT_LANGUAGE='en')

    def tag(self, tag_id):
        return next(t for t in self.mist.tables['AccessTags'] if t['ID'] == tag_id)

    def test_two_cards_on_one_receipt_each_with_its_line(self):
        ive, peter = CardSale.objects.order_by('card_code')
        self.assertEqual((ive.sale, peter.sale), (self.sale, self.sale))
        self.assertNotEqual(ive.sale_item_id, peter.sale_item_id)
        self.assertEqual(ive.sale_item.sale_item, self.group.product)

    def test_storno_switches_the_card_off(self):
        ive = CardSale.objects.get(card_code='32005B52FD')
        peter = CardSale.objects.get(card_code='3300700279')
        response = self.refund(ive.sale_item)
        refund = RefundAttributes.objects.get()
        self.assertRedirects(response, reverse('refund_details', args=[refund.pk]), fetch_redirect_response=False)
        ive.refresh_from_db()
        self.assertEqual(ive.refund, refund)
        self.assertIsNotNone(ive.refunded_at)
        yesterday_end = datetime(2026, 12, 3, 23, 59, 59)
        for tag_id in (ive.mist_rfid_tag_id, ive.mist_svc_tag_id):
            self.assertEqual(timelog_to_datetime(self.tag(tag_id)['ValidTo']), yesterday_end)
        entity = next(e for e in self.mist.tables['PassingEntities'] if e['ID'] == ive.mist_entity_id)
        self.assertEqual(entity['EntInvalid'], 1)
        # The other card on the same receipt is not touched.
        self.assertGreater(timelog_to_datetime(self.tag(peter.mist_rfid_tag_id)['ValidTo']), self.NOW)
        self.assertIsNone(CardSale.objects.get(pk=peter.pk).refunded_at)
        # Card check shows it as refunded, with nothing to check in.
        with translation.override('en'):
            o = card_overview('32005B52FD', self.NOW, client=self.mist)
        self.assertEqual({r['status'] for r in o['rights']}, {'refunded'})
        self.assertEqual((o['verdict'], o['coached']), ('no', []))
        self.assertIsNone(card_actions(o, self.NOW.date()))

    def test_refund_of_the_water_only_leaves_the_cards(self):
        water_line = self.sale.items.get(sale_item=self.water)
        self.refund(water_line)
        self.assertFalse(CardSale.objects.filter(refunded_at__isnull=False).exists())
        self.assertEqual([w for w in self.mist.writes if w[0] == 'PUT'], [])

    def test_mist_down_refunds_nothing(self):
        self.mist.running = False
        line = CardSale.objects.get(card_code='32005B52FD').sale_item
        response = self.refund(line)
        self.assertContains(response, 'Nothing was refunded')
        self.assertFalse(RefundAttributes.objects.exists())
        self.assertFalse(CardSale.objects.filter(refunded_at__isnull=False).exists())

    def test_refund_screen_names_the_cards(self):
        response = self.client.get(reverse('refund_new', args=[self.sale.pk]), HTTP_ACCEPT_LANGUAGE='en')
        self.assertContains(response, 'switches the card off')
        codes = {row['card'] for row in response.context['lines_data']}
        self.assertEqual(codes, {'32005B52FD', '3300700279', ''})


class VisitsReportTests(TestCase):
    """Pool report: trainings per trainer, entries per client and service."""

    def tables(self):
        t = coached_card_tables()
        # A nameless Multisport visit on another card, and a staff entry.
        t['PassingEntities'].append({'ID': 101, 'EntType': 'visit', 'EntDate': TL(datetime(2026, 12, 3, 9)),
                                     'EntInvalid': 0, 'EntName': '', 'EntSurname': '', 'More': ''})
        t['SaleDocumentRows'].append({'ID': 203, 'PriceListID': 303})
        t['PriceList'].append({'ID': 303, 'SvcType': 'Еднократно', 'SvcName': 'MULTISPORT'})
        for log in t['AccessLog']:
            log.setdefault('PassingEntity', 100 if log['TagCode'] == 'ABC123' else 0)
        t['AccessLog'] += [
            {'ID': 507, 'TagCode': 'CDE456', 'EventWhat': 'pass', 'EventTime': TL(datetime(2026, 12, 3, 9, 5)),
             'NodeName': 'T1C', 'PassingDir': 0, 'Destination': '203', 'PassingEntity': 101, 'More': ''},
            {'ID': 508, 'TagCode': 'ABC123', 'EventWhat': 'dec', 'EventTime': TL(datetime(2026, 12, 3, 18)),
             'NodeName': 'UI', 'PassingDir': 0, 'Destination': '201', 'PassingEntity': 100, 'More': ''},
            # Out of the period.
            {'ID': 509, 'TagCode': 'ABC123', 'EventWhat': 'pass', 'EventTime': TL(datetime(2026, 12, 5, 9)),
             'NodeName': 'T1C', 'PassingDir': 0, 'Destination': '201', 'PassingEntity': 100, 'More': ''},
        ]
        return t

    def test_report(self):
        from .reports import visits_report
        with translation.override('en'):
            r = visits_report(date(2026, 12, 3), date(2026, 12, 4), client=FakeMist(self.tables()))
        self.assertEqual(r['trainers'], [{'trainer': 'Симо Иванов', 'service': 'Инструктор 07', 'trainings': 1,
                                          'cards': 1}])
        clients = {c['holder']: c for c in r['clients']}
        # One entry through the turnstile + one staff entry; the exit is not counted.
        self.assertEqual((clients['ТЕСТ ТРЕНЬОР']['entries'], clients['ТЕСТ ТРЕНЬОР']['services']), (2, 'КОРЕКЦИЯ 08'))
        self.assertEqual((clients['No name']['entries'], clients['No name']['cards']), (1, 'CDE456'))
        services = {s['service']: (s['entries'], s['checks'], s['cards']) for s in r['services']}
        self.assertEqual(services, {'КОРЕКЦИЯ 08': (2, 0, 1), 'MULTISPORT': (1, 0, 1), 'Инструктор 07': (0, 1, 1)})

    def test_pages_through_a_long_period(self):
        from . import reports
        with patch.object(reports, 'PAGE', 2):
            r = reports.visits_report(date(2026, 12, 3), date(2026, 12, 4), client=FakeMist(self.tables()))
        self.assertEqual(r['events'], 5)   # check, pass in, pass out, the visit, the staff entry -- the deny is not one

    def test_view(self):
        user = User.objects.create_user(username='rep-mgr', password='pass12345', role=User.MANAGER)
        self.client.force_login(user)
        with patch('STORA.access.reports.MistClient', return_value=FakeMist(self.tables())):
            response = self.client.get(reverse('visits_report'), {'start_date': '2026-12-03', 'end_date': '2026-12-04'},
                                       HTTP_ACCEPT_LANGUAGE='en')
        self.assertEqual(response.context['report']['trainers'][0]['trainer'], 'Симо Иванов')
        self.assertContains(response, 'visits-clients-data')
        with patch('STORA.access.reports.MistClient') as mist:
            mist.return_value.query.side_effect = MistError('down')
            response = self.client.get(reverse('visits_report'), HTTP_ACCEPT_LANGUAGE='en')
        self.assertContains(response, 'is not answering')


class CardBriefTests(TestCase):
    def setUp(self):
        self.client.force_login(User.objects.create_user(username='brief', password='pass12345', role=User.CASHIER))

    def test_brief(self):
        with patch('STORA.access.services.MistClient', return_value=FakeMist(coached_card_tables())), \
                patch('STORA.access.views.reception_now', return_value=NOW):
            data = self.client.get(reverse('card_brief'), {'code': 'ABC123'}).json()
        self.assertEqual(data['name'], 'ТЕСТ ТРЕНЬОР')
        self.assertEqual(len(data['active']), 2)
        self.assertEqual(self.client.get(reverse('card_brief'), {'code': 'xx'}).status_code, 400)


class ImportPackagesTests(TestCase):
    def test_import(self):
        InstructorService.objects.create(mist_price_list_id=59036726, name='Инструктор 07')
        InstructorService.objects.create(mist_price_list_id=28116726, name='Инструктор')
        data = {'packages': [
            {'name': '07 групови занимания', 'mist_price_list_id': 66336726, 'price': '90.00', 'visits': 7,
             'per_day': 2, 'window': 120, 'days': 35, 'needs_name': True, 'instructor': 59036726,
             'instructor_visits': 7},
            {'name': 'Инструктор', 'mist_price_list_id': 28116726, 'kind': 'service', 'price': '12.00'},
        ]}
        with tempfile.NamedTemporaryFile('w', suffix='.json', delete=False, encoding='utf-8') as fh:
            json.dump(data, fh, ensure_ascii=False)
        self.addCleanup(os.unlink, fh.name)
        call_command('import_packages', fh.name, stdout=StringIO())
        call_command('import_packages', fh.name, stdout=StringIO())   # again: updates, no duplicates
        group = AccessPackage.objects.get(mist_price_list_id=66336726)
        self.assertEqual((group.product.sell_price, group.product.category.name, group.instructor_service.name),
                         (Decimal('90.00'), 'Посещения', 'Инструктор 07'))
        self.assertTrue(group.product.show_on_pos)
        self.assertTrue(group.product.is_service and group.product.is_recipe)
        service = AccessPackage.objects.get(kind=AccessPackage.SERVICE)
        self.assertEqual(service.instructor_service.mist_price_list_id, 28116726)
        self.assertEqual(Product.objects.count(), 2)
        from STORA.sales.models import PosPin
        self.assertEqual(PosPin.objects.filter(category__name='Посещения').count(), 1)


def named_cards_tables():
    """Two cards of "Иван" (one active, one old) and one of "Мария"."""
    tables = coached_card_tables()
    old = TL(datetime(2026, 10, 1))
    tables['PassingEntities'] = [
        {'ID': 100, 'EntType': 'card', 'EntDate': TL(datetime(2026, 12, 3, 11, 14)), 'EntInvalid': 0,
         'EntName': 'Иван Петров', 'EntSurname': '', 'More': ''},
        {'ID': 110, 'EntType': 'card', 'EntDate': old, 'EntInvalid': 0,
         'EntName': 'Иван Петров', 'EntSurname': '', 'More': ''},
        {'ID': 120, 'EntType': 'card', 'EntDate': old, 'EntInvalid': 0,
         'EntName': 'Мария Иванова', 'EntSurname': '', 'More': ''},
        {'ID': 130, 'EntType': 'visit', 'EntDate': old, 'EntInvalid': 0, 'EntName': 'Иван', 'EntSurname': '', 'More': ''},
    ]
    tables['AccessTags'] += [
        {'ID': 411, 'TagType': 'rfid', 'TagCode': 'DEF456', 'PassingEntity': 110, 'PriceListID': 201,
         'StartCount': 7, 'VisitCount': 0, 'ValidFrom': old, 'ValidTo': TL(datetime(2026, 11, 4, 23, 59, 59)),
         'CirCnt': 0, 'CirRem': 0, 'CirMark': TIMELOG_EMPTY},
        {'ID': 421, 'TagType': 'rfid', 'TagCode': 'BEEF77', 'PassingEntity': 120, 'PriceListID': 201,
         'StartCount': 7, 'VisitCount': 3, 'ValidFrom': old, 'ValidTo': TL(datetime(2026, 11, 4, 23, 59, 59)),
         'CirCnt': 0, 'CirRem': 0, 'CirMark': TIMELOG_EMPTY},
    ]
    return tables


class NameSearchTests(TestCase):
    def setUp(self):
        self.enterContext(translation.override('en'))
        self.now = datetime(2026, 12, 3, 12, 0)
        self.cashier = User.objects.create_user(username='name-cashier', password='pass12345', role=User.CASHIER)
        self.url = reverse('card_check')

    def test_words_are_cleaned_for_sql(self):
        self.assertEqual(name_search_words("ив'ан\" OR 1=1 --  п"), ['ив', 'ан', 'OR', '--'])
        from .services import _like_any_case
        self.assertNotIn("'ив'", _like_any_case('EntName', 'ив'))
        self.assertIn("EntName LIKE '%Ив%'", _like_any_case('EntName', 'ив'))

    def test_finds_by_any_case_and_word_order(self):
        mist = FakeMist(named_cards_tables())
        found = find_cards_by_name('петров иван', self.now, client=mist)
        self.assertEqual([c['code'] for c in found], ['ABC123', 'DEF456'])   # active first
        self.assertEqual(found[0]['name'], 'Иван Петров')
        self.assertTrue(found[0]['active'])
        self.assertFalse(found[1]['active'])
        self.assertEqual(found[1]['valid_to'], '04.11.2026')
        self.assertEqual([(x['service'], x['left'], x['bought'], x['instructor']) for x in found[0]['services']],
                         [('КОРЕКЦИЯ 08', 5, 7, False), ('Инструктор 07', 6, 7, True)])
        self.assertEqual([(x['service'], x['left']) for x in found[1]['services']], [('КОРЕКЦИЯ 08', 0)])
        self.assertEqual(find_cards_by_name('x', self.now, client=mist), [])

    def test_view_lists_several_matches(self):
        self.client.force_login(self.cashier)
        with patch('STORA.access.services.MistClient', return_value=FakeMist(named_cards_tables())), \
                patch('STORA.access.views.reception_now', return_value=self.now):
            response = self.client.get(self.url, {'code': 'иван', 'embed': '1'}, HTTP_ACCEPT_LANGUAGE='en')
        self.assertContains(response, '3 cards for')
        self.assertContains(response, '?code=ABC123&embed=1')
        self.assertContains(response, 'BEEF77')
        self.assertNotContains(response, 'site-navbar')

    def test_one_match_opens_the_card(self):
        self.client.force_login(self.cashier)
        with patch('STORA.access.services.MistClient', return_value=FakeMist(named_cards_tables())), \
                patch('STORA.access.views.reception_now', return_value=self.now):
            response = self.client.get(self.url, {'code': 'Мария'}, HTTP_ACCEPT_LANGUAGE='en')
        self.assertContains(response, 'BEEF77')
        self.assertContains(response, 'No active pass')

    def test_no_match_and_too_short(self):
        self.client.force_login(self.cashier)
        with patch('STORA.access.services.MistClient', return_value=FakeMist(named_cards_tables())):
            self.assertContains(self.client.get(self.url, {'code': 'Гошо'}, HTTP_ACCEPT_LANGUAGE='en'),
                                'No card with the name')
            self.assertContains(self.client.get(self.url, {'code': 'я'}, HTTP_ACCEPT_LANGUAGE='en'),
                                'Write at least 2 letters')

    def test_card_check_can_be_framed_by_the_register(self):
        self.client.force_login(self.cashier)
        response = self.client.get(self.url, {'embed': '1'})
        self.assertEqual(response.headers.get('X-Frame-Options'), 'SAMEORIGIN')


from datetime import date  # noqa: E402

from .card_actions import card_actions, extend_card, staff_entry  # noqa: E402
from .models import CardChange  # noqa: E402


class CardActionsTests(TestCase):
    def setUp(self):
        self.enterContext(translation.override('en'))
        self.user = User.objects.create_user(username='act-desk', password='pass12345', role=User.CASHIER)
        self.package = AccessPackage.objects.create(
            name='КОРЕКЦИЯ 08', mist_price_list_id=301, visits=7, per_day=7, window_minutes=120, days=35,
            product=Product.objects.create(internal_code='K301', name='КОРЕКЦИЯ 08', sell_price=Decimal('50')))

    def test_actions_for_a_running_card(self):
        mist = FakeMist(coached_card_tables())
        actions = card_actions(card_overview('ABC123', NOW, client=mist), NOW.date())
        self.assertEqual((actions['pass_id'], actions['entity_id']), (401, 100))
        self.assertEqual(actions['ends'], date(2027, 1, 1))     # the instructor right runs longer
        self.assertEqual(actions['entry_reason'], '')
        self.assertEqual(actions['renew'], {
            'product': self.package.product_id, 'package': 'КОРЕКЦИЯ 08', 'code': 'ABC123', 'name': 'ТЕСТ ТРЕНЬОР',
            'from': '2027-01-02', 'to': '2027-02-05'})

    def test_trainer_offers_on_a_running_pass_only(self):
        coach = InstructorService.objects.create(mist_price_list_id=28116726, name='Инструктор')
        svc = AccessPackage.objects.create(
            name='Инструктор', kind=AccessPackage.SERVICE, mist_price_list_id=28116726, instructor_service=coach,
            product=Product.objects.create(internal_code='K2811', name='Инструктор', sell_price=Decimal('12.00')))
        coached = card_actions(card_overview('ABC123', NOW, client=FakeMist(coached_card_tables())), NOW.date())
        self.assertEqual(coached['trainers'], [])      # it already has its instructor
        tables = coached_card_tables()
        tables['AccessTags'] = [t for t in tables['AccessTags'] if t['TagType'] != 'svc']
        actions = card_actions(card_overview('ABC123', NOW, client=FakeMist(tables)), NOW.date())
        offer, = actions['trainers']
        self.assertEqual((offer['name'], offer['price']), ('Инструктор', Decimal('12.00')))
        self.assertEqual(json.loads(offer['json']), {
            'product': svc.product_id, 'package': 'Инструктор', 'code': 'ABC123', 'name': 'ТЕСТ ТРЕНЬОР',
            'from': NOW.date().isoformat(), 'to': NOW.date().isoformat()})
        locked = card_actions(card_overview('ABC123', NOW, client=FakeMist(locked_card_tables())), NOW.date())
        self.assertEqual(locked['trainers'], [])

    def test_staff_entry_takes_one_visit_and_counts_today(self):
        mist = FakeMist(coached_card_tables())
        change = staff_entry('abc123', 401, self.user, NOW, client=mist)
        tag = mist.get('AccessTags', 401)
        self.assertEqual((tag['VisitCount'], tag['CirRem']), (4, 3))
        (log,) = [w[2] for w in mist.writes if w[0] == 'POST' and w[1] == 'AccessLog']
        self.assertEqual((log['EventWhat'], log['TagCode'], log['Destination']), ('dec', 'ABC123', '201'))
        self.assertEqual((change.kind, change.visits_left, change.made_by), (CardChange.STAFF_ENTRY, 4, self.user))

    def test_staff_entry_refused_on_a_locked_pass_and_a_wrong_card(self):
        mist = FakeMist(locked_card_tables())
        with self.assertRaisesMessage(CheckRefused, 'Check the instructor first'):
            staff_entry('ABC123', 401, self.user, NOW, client=mist)
        with self.assertRaisesMessage(CheckRefused, 'not on card'):
            staff_entry('FFFF00', 401, self.user, NOW, client=mist)
        self.assertEqual(mist.writes, [])

    def test_extend_keeps_a_locked_pass_locked(self):
        tables = locked_card_tables()
        mist = FakeMist(tables)
        change = extend_card('ABC123', 100, date(2027, 2, 1), self.user, NOW, client=mist)
        new_end = TL(datetime(2027, 2, 1, 23, 59, 59))
        self.assertEqual(mist.get('AccessTags', 402)['ValidTo'], new_end)                     # instructor right
        self.assertEqual(mist.get('AccessTags', 401)['ValidTo'], TL(datetime(2026, 12, 2, 23, 59, 59)))  # still locked
        self.assertEqual([mist.get('SaleDocumentRows', i)['ValidTo'] for i in (201, 202)], [new_end, new_end])
        self.assertEqual((change.old_valid_to, change.new_valid_to), (date(2027, 1, 1), date(2027, 2, 1)))

    def test_extend_moves_a_normal_pass_and_refuses_the_past(self):
        tables = coached_card_tables()
        tables['AccessTags'] = [t for t in tables['AccessTags'] if t['TagType'] == 'rfid']
        mist = FakeMist(tables)
        extend_card('ABC123', 100, date(2026, 12, 20), self.user, NOW, client=mist)
        self.assertEqual(mist.get('AccessTags', 401)['ValidTo'], TL(datetime(2026, 12, 20, 23, 59, 59)))
        with self.assertRaisesMessage(CheckRefused, 'past'):
            extend_card('ABC123', 100, date(2026, 12, 1), self.user, NOW, client=mist)
        with self.assertRaisesMessage(CheckRefused, 'not on card'):
            extend_card('ABC123', 999, date(2026, 12, 20), self.user, NOW, client=mist)

    def unused_card_tables(self):
        """A plain pass loaded from tomorrow by mistake, never used."""
        tables = coached_card_tables()
        tables['AccessTags'] = [t for t in tables['AccessTags'] if t['TagType'] == 'rfid']
        tables['AccessTags'][0].update({'VisitCount': 7, 'ValidFrom': TL(datetime(2026, 12, 4)),
                                        'ValidTo': TL(datetime(2027, 1, 2, 23, 59, 59))})
        tables['SaleDocumentRows'][0].update({'ValidFrom': TL(datetime(2026, 12, 4)),
                                              'ValidTo': TL(datetime(2027, 1, 2, 23, 59, 59))})
        tables['AccessLog'] = []
        return tables

    def test_change_period_moves_the_start_of_an_unused_card(self):
        mist = FakeMist(self.unused_card_tables())
        actions = card_actions(card_overview('ABC123', NOW, client=mist), NOW.date())
        self.assertEqual((actions['starts_iso'], actions['ends_iso'], actions['can_move_start']),
                         ('2026-12-04', '2027-01-02', True))
        change = extend_card('ABC123', 100, date(2027, 1, 1), self.user, NOW, client=mist, new_from=date(2026, 12, 3))
        tag, row = mist.get('AccessTags', 401), mist.get('SaleDocumentRows', 201)
        for r in (tag, row):
            self.assertEqual((r['ValidFrom'], r['ValidTo']), (TL(datetime(2026, 12, 3)), TL(datetime(2027, 1, 1, 23, 59, 59))))
        self.assertEqual((change.old_valid_from, change.old_valid_to, change.new_valid_from, change.new_valid_to),
                         (date(2026, 12, 4), date(2027, 1, 2), date(2026, 12, 3), date(2027, 1, 1)))
        self.assertEqual(card_overview('ABC123', NOW, client=mist)['verdict'], 'ok')   # in today

    def test_change_period_refuses_a_new_start_on_a_used_card(self):
        mist = FakeMist(coached_card_tables())   # 2 of 7 visits used
        self.assertFalse(card_actions(card_overview('ABC123', NOW, client=mist), NOW.date())['can_move_start'])
        with self.assertRaisesMessage(CheckRefused, 'before the card is used'):
            extend_card('ABC123', 100, date(2027, 1, 1), self.user, NOW, client=mist, new_from=date(2026, 12, 5))
        mist = FakeMist(self.unused_card_tables())
        with self.assertRaisesMessage(CheckRefused, 'start date cannot be in the past'):
            extend_card('ABC123', 100, date(2027, 1, 1), self.user, NOW, client=mist, new_from=date(2026, 12, 1))
        with self.assertRaisesMessage(CheckRefused, 'before the start'):
            extend_card('ABC123', 100, date(2026, 12, 4), self.user, NOW, client=mist, new_from=date(2026, 12, 6))
        self.assertEqual([w for w in mist.writes if w[0] == 'PUT'], [])

    def test_period_change_shows_in_the_card_history(self):
        self.client.force_login(self.user)
        mist = FakeMist(self.unused_card_tables())
        with patch('STORA.access.card_actions.MistClient', return_value=mist), \
                patch('STORA.access.services.MistClient', return_value=mist), \
                patch('STORA.access.views.reception_now', return_value=NOW):
            self.client.post(reverse('card_extend'), {'code': 'ABC123', 'entity_id': '100',
                                                      'new_from': '2026-12-03', 'new_to': '2027-01-01'})
            response = self.client.get(reverse('card_check'), {'code': 'ABC123'}, HTTP_ACCEPT_LANGUAGE='en')
        row, = response.context['history_data']
        self.assertEqual((row['event'], row['event_label'], row['place']), ('period', 'Period changed', 'STORA'))
        self.assertIn('04.12.2026 – 02.01.2027 → 03.12.2026 – 01.01.2027', row['detail'])
        self.assertIn(self.user.username, row['detail'])

    def test_views_go_back_to_the_card_in_the_same_window(self):
        self.client.force_login(self.user)
        mist = FakeMist(coached_card_tables())
        with patch('STORA.access.card_actions.MistClient', return_value=mist), \
                patch('STORA.access.views.reception_now', return_value=NOW):
            response = self.client.post(reverse('card_staff_entry'), {'code': 'ABC123', 'pass_id': '401', 'embed': '1'})
            self.assertRedirects(response, reverse('card_check') + '?code=ABC123&embed=1', fetch_redirect_response=False)
            response = self.client.post(reverse('card_extend'), {'code': 'ABC123', 'entity_id': '100',
                                                                 'new_to': '2027-03-01'})
            self.assertRedirects(response, reverse('card_check') + '?code=ABC123', fetch_redirect_response=False)
        self.assertEqual(CardChange.objects.count(), 2)
        self.assertEqual(mist.get('AccessTags', 401)['VisitCount'], 4)


class LockedPassDisplayTests(TestCase):
    def test_locked_pass_shows_its_real_end(self):
        tables = locked_card_tables()
        tables['SaleDocumentRows'][0]['ValidTo'] = TL(datetime(2027, 1, 6, 23, 59, 59))
        o = card_overview('ABC123', NOW, client=FakeMist(tables))
        pass_ = next(r for r in o['rights'] if r['kind'] == 'rfid')
        self.assertEqual((pass_['status'], pass_['valid_to']), ('locked', '06.01.2027'))


class RecentEventsTests(TestCase):
    """Last turnstile events: every card, newest first, with holder and visits left."""

    def test_recent_events(self):
        from .services import recent_events
        with translation.override('en'):
            events = recent_events(now=datetime(2026, 12, 3, 12), client=FakeMist(coached_card_tables()))
        self.assertEqual([e['id'] for e in events], [506, 505, 504, 502, 501])   # no 'grant'
        self.assertEqual(events[2]['when'], '11:16:41')
        self.assertEqual(recent_events(now=datetime(2026, 12, 4, 9), client=FakeMist(coached_card_tables()))[2]['when'],
                         '03.12 11:16')
        exit_, entry = events[1], events[2]
        self.assertEqual((entry['device'], entry['event_label'], entry['holder'], entry['service']),
                         ('T1 · Entry', 'Entry', 'ТЕСТ ТРЕНЬОР', 'КОРЕКЦИЯ 08'))
        self.assertEqual((entry['visits_left'], entry['trainings_left']), ('5 / 7', '6 / 7'))
        self.assertEqual(exit_['device'], 'T1 · Exit')
        check = events[3]
        self.assertEqual((check['device'], check['detail'], check['trainings_left']), ('Desk', 'Симо Иванов', '6 / 7'))
        self.assertEqual(events[0]['holder'], '')   # an unknown card

    def test_limit(self):
        from .services import recent_events
        self.assertEqual(len(recent_events(limit=2, client=FakeMist(coached_card_tables()))), 2)

    def test_view(self):
        user = User.objects.create_user(username='ev-cashier', password='pass12345', role=User.MANAGER)
        self.client.force_login(user)
        with patch('STORA.access.services.MistClient', return_value=FakeMist(coached_card_tables())):
            page = self.client.get(reverse('recent_events'), HTTP_ACCEPT_LANGUAGE='en')
            data = self.client.get(reverse('recent_events'), {'format': 'json'}, HTTP_ACCEPT_LANGUAGE='en').json()
        self.assertContains(page, 'recent-events-data')
        self.assertEqual(len(data['events']), 5)
        self.assertIsNone(data['error'])
        with patch('STORA.access.services.MistClient') as mist:
            mist.return_value.query.side_effect = MistError('down')
            data = self.client.get(reverse('recent_events'), {'format': 'json'}, HTTP_ACCEPT_LANGUAGE='en').json()
        self.assertIn('is not answering', data['error'])


from .card_actions import stop_pass, undo_event  # noqa: E402
from .models import CardChange, EventUndo  # noqa: E402


class UndoEventTests(TestCase):
    """Undo of today's instructor check / entry (the child did not swim)."""

    def setUp(self):
        self.enterContext(translation.override('en'))
        self.user = User.objects.create_user(username='undo-desk', password='pass12345', role=User.CASHIER)

    def test_undo_a_check_gives_the_training_back_and_locks_the_pass_again(self):
        simo = Trainer.objects.create(code='0005', name='Симо Иванов')
        service = InstructorService.objects.create(mist_price_list_id=59036726, name='Инструктор 07')
        service.trainers.add(simo)
        mist = FakeMist(locked_card_tables())
        check = check_instructor('ABC123', 402, simo, self.user, NOW, client=mist)
        self.assertEqual(mist.get('AccessTags', 401)['ValidTo'], TL(datetime(2026, 12, 3, 23, 59, 59)))   # open today
        undo = undo_event('ABC123', check.mist_log_id, self.user, NOW, client=mist)
        svc, rfid = mist.get('AccessTags', 402), mist.get('AccessTags', 401)
        self.assertEqual((svc['VisitCount'], svc['CirRem']), (7, 0))
        self.assertEqual(rfid['ValidTo'], TL(datetime(2026, 12, 2, 23, 59, 59)))   # locked again
        self.assertTrue(undo.relocked)
        self.assertEqual((undo.event, undo.mist_tag_id, undo.made_by), (EventUndo.CHECK, 402, self.user))
        with self.assertRaisesMessage(CheckRefused, 'already undone'):
            undo_event('ABC123', check.mist_log_id, self.user, NOW, client=mist)

    def test_a_second_check_keeps_the_pass_open(self):
        simo = Trainer.objects.create(code='0005', name='Симо Иванов')
        service = InstructorService.objects.create(mist_price_list_id=59036726, name='Инструктор 07')
        service.trainers.add(simo)
        mist = FakeMist(locked_card_tables())
        first = check_instructor('ABC123', 402, simo, self.user, NOW, client=mist)
        check_instructor('ABC123', 402, simo, self.user, NOW, client=mist)   # two children
        undo = undo_event('ABC123', first.mist_log_id, self.user, NOW, client=mist)
        self.assertFalse(undo.relocked)
        self.assertEqual(mist.get('AccessTags', 401)['ValidTo'], TL(datetime(2026, 12, 3, 23, 59, 59)))
        self.assertEqual(mist.get('AccessTags', 402)['VisitCount'], 6)

    def test_undo_an_entry_gives_the_visit_back(self):
        mist = FakeMist(coached_card_tables())
        undo = undo_event('ABC123', 504, self.user, NOW, client=mist)
        rfid = mist.get('AccessTags', 401)
        self.assertEqual((rfid['VisitCount'], rfid['CirRem']), (6, 1))
        self.assertEqual(undo.event, EventUndo.ENTRY)

    def test_refused_for_exits_other_days_and_other_cards(self):
        mist = FakeMist(coached_card_tables())
        with self.assertRaisesMessage(CheckRefused, 'Only an instructor check or an entry'):
            undo_event('ABC123', 505, self.user, NOW, client=mist)   # an exit
        with self.assertRaisesMessage(CheckRefused, "Only today's events"):
            undo_event('ABC123', 504, self.user, NOW + timedelta(days=1), client=mist)
        with self.assertRaisesMessage(CheckRefused, 'not on card'):
            undo_event('FFEE11', 504, self.user, NOW, client=mist)
        self.assertEqual([w for w in mist.writes if w[0] == 'PUT'], [])

    def test_history_offers_undo_and_shows_who_undid(self):
        self.client.force_login(self.user)
        mist = FakeMist(coached_card_tables())
        with patch('STORA.access.card_actions.MistClient', return_value=mist), \
                patch('STORA.access.services.MistClient', return_value=mist), \
                patch('STORA.access.views.reception_now', return_value=NOW):
            response = self.client.get(reverse('card_check'), {'code': 'ABC123'}, HTTP_ACCEPT_LANGUAGE='en')
            rows = {r['id']: r for r in response.context['history_data']}
            self.assertEqual([i for i, r in rows.items() if r['can_undo']], [504, 502])   # entry and check, no exit
            self.client.post(reverse('card_undo'), {'code': 'ABC123', 'log_id': '504'})
            response = self.client.get(reverse('card_check'), {'code': 'ABC123'}, HTTP_ACCEPT_LANGUAGE='en')
        row = next(r for r in response.context['history_data'] if r['id'] == 504)
        self.assertFalse(row['can_undo'])
        self.assertIn('Undone by undo-desk', row['undone'])

    def test_reports_leave_undone_events_out(self):
        from .reports import day_trainings, visits_report
        tables = VisitsReportTests().tables()
        r = day_trainings(date(2026, 12, 3), client=FakeMist(tables))
        self.assertEqual([(c['trainer'], c['code']) for c in r['checks']], [('Симо Иванов', 'ABC123')])
        self.assertEqual(r['trainers'], [{'trainer': 'Симо Иванов', 'count': 1}])
        # In twice (turnstile + staff entry), checked once: a check may be missing.
        self.assertEqual([(h['kind'], h['code'], h['entries'], h['checks']) for h in r['hints']],
                         [('missed', 'ABC123', 2, 1)])
        EventUndo.objects.create(card_code='ABC123', event=EventUndo.ENTRY, mist_log_id=504)
        self.assertEqual(day_trainings(date(2026, 12, 3), client=FakeMist(tables))['hints'], [])
        EventUndo.objects.create(card_code='ABC123', event=EventUndo.CHECK, mist_log_id=502)
        report = visits_report(date(2026, 12, 3), date(2026, 12, 4), client=FakeMist(tables))
        self.assertEqual(report['trainers'], [])

    def test_day_trainings_view(self):
        self.client.force_login(self.user)
        with patch('STORA.access.reports.MistClient', return_value=FakeMist(VisitsReportTests().tables())):
            response = self.client.get(reverse('day_trainings'), {'date': '2026-12-03'}, HTTP_ACCEPT_LANGUAGE='en')
        self.assertContains(response, 'Maybe a check is missing')
        self.assertEqual(len(response.context['report']['checks']), 1)


class StopPassTests(TestCase):
    def setUp(self):
        self.enterContext(translation.override('en'))
        self.group, self.single, self.service = make_packages()
        self.user = User.objects.create_user(username='stop-desk', password='pass12345', role=User.CASHIER)

    def test_a_running_pass_blocks_a_new_sale_until_stopped(self):
        mist = WritableMist(coached_card_tables())   # pass 401 runs today, instructor right to 01.01.2027
        line = CardLine(self.group, 'ABC123', 'Ива', date(2026, 12, 3), date(2027, 1, 6), Decimal('90'))
        with self.assertRaisesMessage(CardSaleError, 'still has a running service (Инструктор 07, until 01.01.2027)'):
            sell_cards([line], self.user, NOW, client=mist)
        # A renewal starting after it ends is fine.
        later = CardLine(self.group, 'ABC123', 'Ива', date(2027, 1, 2), date(2027, 2, 5), Decimal('90'))
        sell_cards([later], self.user, NOW, client=WritableMist(coached_card_tables()))

        change = stop_pass('ABC123', 100, self.user, NOW, client=mist)
        yesterday_end = TL(datetime(2026, 12, 2, 23, 59, 59))
        self.assertEqual([mist.get('AccessTags', i)['ValidTo'] for i in (401, 402)], [yesterday_end, yesterday_end])
        self.assertEqual(mist.get('PassingEntities', 100)['EntInvalid'], 1)
        self.assertEqual((change.kind, change.old_valid_to), (CardChange.STOP, date(2027, 1, 1)))
        sell_cards([line], self.user, NOW, client=mist)   # now it goes through
        o = card_overview('ABC123', NOW, client=mist)
        self.assertTrue(any(r['status'] == 'cancelled' for r in o['rights']))

    def test_stop_view_and_history(self):
        self.client.force_login(self.user)
        mist = WritableMist(coached_card_tables())
        with patch('STORA.access.card_actions.MistClient', return_value=mist), \
                patch('STORA.access.services.MistClient', return_value=mist), \
                patch('STORA.access.views.reception_now', return_value=NOW):
            page = self.client.get(reverse('card_check'), {'code': 'ABC123'}, HTTP_ACCEPT_LANGUAGE='en')
            self.assertTrue(page.context['actions']['can_stop'])
            self.client.post(reverse('card_stop'), {'code': 'ABC123', 'entity_id': '100'})
            page = self.client.get(reverse('card_check'), {'code': 'ABC123'}, HTTP_ACCEPT_LANGUAGE='en')
        stopped = [r for r in page.context['history_data'] if r['event'] == 'stop']
        self.assertEqual(len(stopped), 1)
        self.assertIn('was until 01.01.2027', stopped[0]['detail'])
