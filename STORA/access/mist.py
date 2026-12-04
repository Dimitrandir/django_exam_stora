"""Small read-only client for the MISTd service (the turnstile program, RACS/MIST
by Request Ltd.) that runs on the reception PC.

STORA never opens MISTd's own database file -- it only talks to the service's
REST API (mORMot, http://127.0.0.1:8989/client by default, no login). See
/mnt/project-files/analysis/RACS_*.md in the project files for how the API and
the tables were worked out (the test scripts in racs-test/ use the same calls).

Writes (POST/PUT) use the same calls the racs-test scripts proved on the
live turnstiles on 2026-12-02/03: a new row is POSTed with its own ID taken
from GetNextKey, a change is a PUT of only the changed fields.
"""
import http.client
import json
import logging
import re
import urllib.parse
from datetime import datetime

from django.conf import settings

# MISTd keeps every date/time as a "TTimeLog": one 64-bit integer with the
# parts packed as bits (local time of the reception PC, no time zone).
# This is the value MISTd itself uses for "no date".
TIMELOG_EMPTY = 132875550720

logger = logging.getLogger(__name__)


# A wristband/card code is a short hex string (e.g. 32005BBD23). Anything else
# is refused before it gets anywhere near the `where=` SQL text of the API.
TAG_CODE_RE = re.compile(r'^[0-9A-Fa-f]{4,24}$')


class MistError(Exception):
    """MISTd could not be reached or gave an answer we could not read.
    The screens only say "MISTd is not answering"; the real reason goes to
    the server's log (the runserver / service console)."""

    def __init__(self, message):
        super().__init__(message)
        logger.warning('MISTd: %s', message)




def timelog_to_datetime(value):
    """TTimeLog integer -> naive datetime (reception-PC local time), or None."""
    if value in (None, '', 0):
        return None
    value = int(value)
    if value == TIMELOG_EMPTY:
        return None
    try:
        return datetime(
            value >> 26,
            ((value >> 22) & 15) + 1,
            ((value >> 17) & 31) + 1,
            (value >> 12) & 31,
            (value >> 6) & 63,
            value & 63,
        )
    except ValueError:
        return None


def datetime_to_timelog(dt):
    """Naive datetime -> TTimeLog integer (the reverse of timelog_to_datetime)."""
    return ((dt.year << 26) | ((dt.month - 1) << 22) | ((dt.day - 1) << 17)
            | (dt.hour << 12) | (dt.minute << 6) | dt.second)


def rows_from_response(data):
    """mORMot answers either with a list of objects, or (for bigger results)
    in a compact form {"fieldCount": n, "values": [names..., row1..., row2...]}.
    Both become a list of dicts."""
    if data is None:
        return []
    if isinstance(data, dict) and 'fieldCount' in data:
        n = data['fieldCount']
        values = data.get('values') or []
        names = values[:n]
        return [dict(zip(names, values[i:i + n])) for i in range(n, len(values), n)]
    if isinstance(data, dict):
        return [data]
    return list(data)


def parse_more(text):
    """The `More` columns hold JSON, but MISTd sometimes repeats a key
    ({"reason": "anti-rep", "reason": "no-tag"}). Returns (dict, list of
    every value of "reason" in order) -- json.loads alone would keep only the
    last reason."""
    if not text:
        return {}, []
    reasons = []

    def hook(pairs):
        for key, val in pairs:
            if key == 'reason':
                reasons.append(val)
        return dict(pairs)

    try:
        data = json.loads(text, object_pairs_hook=hook)
    except ValueError:
        return {}, []
    return (data if isinstance(data, dict) else {}), reasons


class MistClient:
    def __init__(self, base_url=None, timeout=None):
        self.base_url = (base_url or settings.MIST_API_URL).rstrip('/')
        self.timeout = timeout or settings.MIST_API_TIMEOUT

    def _request(self, method, path, body=None):
        """One HTTP call to MISTd -> (status, text). Asks for a kept-alive
        connection: MISTd (mORMot) answers a "Connection: close" request
        only after a 5 s pause -- measured on the reception PC with
        `manage.py mist_check` -- and urllib always sends "close", so every
        call ran into the timeout. http.client sends what we tell it. No
        proxy either: MISTd is always on this same PC."""
        split = urllib.parse.urlsplit(self.base_url)
        headers = {'Connection': 'Keep-Alive', 'Accept': 'application/json'}
        if body is not None:
            headers['Content-Type'] = 'application/json; charset=utf-8'
        connection = http.client.HTTPConnection(split.hostname, split.port or 80, timeout=self.timeout)
        try:
            connection.request(method, f'{split.path}/{path}', body=body, headers=headers)
            response = connection.getresponse()
            return response.status, response.read().decode('utf-8', 'replace')
        except (OSError, http.client.HTTPException) as exc:
            raise MistError(f'MISTd is not reachable at {self.base_url} ({method} {path}) -- {exc}') from exc
        finally:
            connection.close()

    def _get(self, path, params=None):
        if params:
            path += '?' + urllib.parse.urlencode(params, quote_via=urllib.parse.quote)
        status, text = self._request('GET', path)
        if status >= 300:
            raise MistError(f'MISTd answered {status} to GET {path} -- {text[:300]}')
        if not text.strip():
            return None
        try:
            return json.loads(text)
        except ValueError as exc:
            raise MistError(f'MISTd sent an answer that is not JSON for {path}.') from exc

    def query(self, table, where, select='*'):
        """GET /<table>?select=..&where=.. -> list of dicts. `where` is SQL
        text for MISTd's own database: only ever build it from values we have
        checked (numbers, TAG_CODE_RE codes), never from raw user input."""
        return rows_from_response(self._get(table, {'select': select, 'where': where}))

    def _send(self, method, path, obj):
        status, text = self._request(method, path, json.dumps(obj, ensure_ascii=False).encode('utf-8'))
        if status >= 300:
            raise MistError(f'MISTd answered {status} to {method} {path} -- {text[:300]}')

    def get(self, table, row_id):
        """One row by ID, or None."""
        rows = rows_from_response(self._get(f'{table}/{int(row_id)}'))
        return rows[0] if rows else None

    def next_key(self):
        """A new row ID from MISTd's own key generator. A full ID ends in the
        site number (e.g. ...6726). The answer has been seen as
        {"result": [n]}, but mORMot may also send {"result": n}, [n] or a bare
        n (PowerShell's @(...)[0] hides the difference), so all are accepted."""
        data = self._get('GetNextKey')
        value = data.get('result') if isinstance(data, dict) else data
        while isinstance(value, (list, tuple)) and value:
            value = value[0]
        try:
            value = int(value)
        except (TypeError, ValueError) as exc:
            raise MistError(f'MISTd gave no new key (answer: {json.dumps(data)[:200]}).') from exc
        site = int(settings.MIST_SITE_ID)
        return value if value % 10000 == site else value * 10000 + site

    def insert(self, table, obj):
        self._send('POST', table, obj)

    def update(self, table, row_id, changes):
        self._send('PUT', f'{table}/{int(row_id)}', changes)

    def is_running(self):
        try:
            self._get('DriverIsActive')
        except MistError:
            return False
        return True
