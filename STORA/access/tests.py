from datetime import datetime
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from django.utils import translation

from .mist import (TIMELOG_EMPTY, MistClient, MistError, datetime_to_timelog, parse_more,
                   rows_from_response, timelog_to_datetime)
from .services import card_overview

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

    def query(self, table, where, select='*'):
        self.queries.append((table, where))
        rows = self.tables.get(table, [])
        if where.startswith('TagCode='):
            code = where.split("'")[1]
            rows = sorted([r for r in rows if r.get('TagCode') == code], key=lambda r: -r['ID'])
        elif where.startswith('ID IN ('):
            ids = {int(x) for x in where[len('ID IN ('):-1].split(',')}
            rows = [r for r in rows if r['ID'] in ids]
        return [dict(r) for r in rows]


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


class CardOverviewTests(SimpleTestCase):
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

    def test_daily_counter_resets_on_a_new_day(self):
        o = card_overview('ABC123', datetime(2026, 12, 3, 23, 0), client=self.mist)
        self.assertEqual(o['rights'][1]['left_today'], 5)
        o = card_overview('ABC123', datetime(2026, 12, 4, 9, 0), client=self.mist)
        rfid = o['rights'][1]
        self.assertEqual(rfid['status'], 'expired')   # the pass was opened for 3.12 only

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
        with patch('STORA.access.services.MistClient', return_value=FakeMist(coached_card_tables())):
            response = self.client.get(self.url, {'code': 'ABC123'}, HTTP_ACCEPT_LANGUAGE='en')
        self.assertContains(response, 'Has an active pass')
        self.assertContains(response, 'ТЕСТ ТРЕНЬОР')
        self.assertContains(response, 'Instructor checked')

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

    def test_bad_code(self):
        self.client.force_login(self.cashier)
        response = self.client.get(self.url, {'code': 'hello world'}, HTTP_ACCEPT_LANGUAGE='en')
        self.assertContains(response, 'is not a card code')
