import json
import os
import tempfile
from datetime import datetime
from io import StringIO
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from django.utils import translation

from .mist import (TIMELOG_EMPTY, MistClient, MistError, datetime_to_timelog, parse_more,
                   rows_from_response, timelog_to_datetime)
from .models import InstructorCheck, InstructorService, Trainer
from .services import CheckRefused, card_overview, check_instructor, last_tapped_card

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
        elif where.startswith('ID IN ('):
            ids = {int(x) for x in where[len('ID IN ('):-1].split(',')}
            rows = [r for r in rows if r['ID'] in ids]
        elif where.startswith('ID>'):
            after = int(where[3:].split()[0])
            rows = sorted([r for r in rows if r['ID'] > after and r.get('TagCode') and r.get('NodeName') != 'UI'],
                          key=lambda r: r['ID'])[:1]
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
