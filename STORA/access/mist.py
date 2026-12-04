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
import json
import logging
import re
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime

from django.conf import settings

# MISTd keeps every date/time as a "TTimeLog": one 64-bit integer with the
# parts packed as bits (local time of the reception PC, no time zone).
# This is the value MISTd itself uses for "no date".
TIMELOG_EMPTY = 132875550720

logger = logging.getLogger(__name__)

# MISTd always runs on this same PC: never send its requests through a proxy.
# On Windows urllib picks up the system (Internet Options) proxy by itself,
# and a proxy cannot reach 127.0.0.1 of this PC -- every call then only
# timed out, while the same URL in PowerShell answered at once.
_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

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


def _http_detail(exc):
    """What MISTd said with an HTTP error (mORMot puts the reason in the body)."""
    if isinstance(exc, urllib.error.HTTPError):
        try:
            return f'HTTP {exc.code} {exc.read().decode("utf-8", "replace")[:300]}'
        except OSError:
            return f'HTTP {exc.code}'
    return str(exc)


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

    def _get(self, path, params=None):
        url = f'{self.base_url}/{path}'
        if params:
            url += '?' + urllib.parse.urlencode(params, quote_via=urllib.parse.quote)
        try:
            with _opener.open(url, timeout=self.timeout) as response:
                body = response.read().decode('utf-8')
        except (urllib.error.URLError, OSError) as exc:
            raise MistError(f'MISTd is not reachable at {url} -- {_http_detail(exc)}') from exc
        if not body.strip():
            return None
        try:
            return json.loads(body)
        except ValueError as exc:
            raise MistError(f'MISTd sent an answer that is not JSON for {path}.') from exc

    def query(self, table, where, select='*'):
        """GET /<table>?select=..&where=.. -> list of dicts. `where` is SQL
        text for MISTd's own database: only ever build it from values we have
        checked (numbers, TAG_CODE_RE codes), never from raw user input."""
        return rows_from_response(self._get(table, {'select': select, 'where': where}))

    def _send(self, method, path, obj):
        data = json.dumps(obj, ensure_ascii=False).encode('utf-8')
        request = urllib.request.Request(f'{self.base_url}/{path}', data=data, method=method,
                                         headers={'Content-Type': 'application/json; charset=utf-8'})
        try:
            with _opener.open(request, timeout=self.timeout) as response:
                status = response.status
        except (urllib.error.URLError, OSError) as exc:
            raise MistError(f'MISTd refused {method} {path} -- {_http_detail(exc)}') from exc
        if status >= 300:
            raise MistError(f'MISTd answered {status} to {method} {path}.')

    def get(self, table, row_id):
        """One row by ID, or None."""
        rows = rows_from_response(self._get(f'{table}/{int(row_id)}'))
        return rows[0] if rows else None

    def next_key(self):
        """A new row ID from MISTd's own key generator. GetNextKey answers
        {"result": [n]}; a full ID ends in the site number (e.g. ...6726)."""
        data = self._get('GetNextKey')
        try:
            value = int((data or {}).get('result', [None])[0])
        except (TypeError, ValueError, IndexError, AttributeError) as exc:
            raise MistError('MISTd gave no new key.') from exc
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
