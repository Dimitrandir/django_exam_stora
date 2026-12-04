"""Finds out why STORA cannot talk to MISTd when PowerShell can: tries the
same request in a few ways and prints how long each took.

    python manage.py mist_check
    python manage.py mist_check --code 32005B52FD
"""
import socket
import time
import urllib.parse
import urllib.request

from django.conf import settings
from django.core.management.base import BaseCommand


class Command(BaseCommand):
    help = 'Tries a few MISTd requests and shows which ones answer.'

    def add_arguments(self, parser):
        parser.add_argument('--code', default='111111111111')
        parser.add_argument('--timeout', type=float, default=10)

    def handle(self, *args, **options):
        base = settings.MIST_API_URL.rstrip('/')
        timeout = options['timeout']
        where = f"TagCode='{options['code']}' ORDER BY ID DESC LIMIT 200"
        self.stdout.write(f'MIST_API_URL = {base}')
        proxies = {k: v for k, v in urllib.request.getproxies().items() if k in ('http', 'https', 'no')}
        self.stdout.write(f'Proxies seen by Python = {proxies}')

        direct = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        system = urllib.request.build_opener()
        query = urllib.parse.urlencode({'select': '*', 'where': where}, quote_via=urllib.parse.quote)
        query_plus = urllib.parse.urlencode({'select': '*', 'where': where})
        query_ps = 'select=*&where=' + where.replace(' ', '%20')
        tries = [
            ('1 DriverIsActive, direct', direct, f'{base}/DriverIsActive'),
            ('2 DriverIsActive, system proxy', system, f'{base}/DriverIsActive'),
            ('3 card query, as STORA sends it', direct, f'{base}/AccessTags?{query}'),
            ('4 card query, spaces as +', direct, f'{base}/AccessTags?{query_plus}'),
            ('5 card query, as PowerShell sends it', direct, f'{base}/AccessTags?{query_ps}'),
            ('6 card query, "localhost"', direct, f'{base.replace("127.0.0.1", "localhost")}/AccessTags?{query_ps}'),
        ]
        for name, opener, url in tries:
            started = time.monotonic()
            try:
                with opener.open(url, timeout=timeout) as response:
                    body = response.read()
                result = f'OK {response.status}, {len(body)} bytes'
            except Exception as exc:     # noqa: BLE001 -- a diagnostic: show whatever happened
                result = f'FAILED {type(exc).__name__}: {exc}'
            self.stdout.write(f'{name}: {result} ({time.monotonic() - started:.2f} s)')

        # The same request written by hand, timing each step: connect, first
        # byte of the answer, whole answer.
        split = urllib.parse.urlsplit(base)
        host, port = split.hostname, split.port or 80
        path = split.path + '/AccessTags?' + query_ps
        ps_agent = 'Mozilla/5.0 (Windows NT; Windows NT 10.0; en-US) WindowsPowerShell/5.1'
        raw = [
            ('7 raw HTTP/1.0', 'HTTP/1.0', {}),
            ('8 raw HTTP/1.1, Connection: close', 'HTTP/1.1', {'Connection': 'close'}),
            ('9 raw HTTP/1.1, Connection: Keep-Alive', 'HTTP/1.1', {'Connection': 'Keep-Alive'}),
            ('10 raw HTTP/1.1 like PowerShell', 'HTTP/1.1', {'Connection': 'Keep-Alive', 'User-Agent': ps_agent}),
        ]
        for name, version, extra in raw:
            self.stdout.write(f'{name}: {self._raw(host, port, path, version, extra, timeout)}')
        # Two requests on one open connection: is only the first one slow?
        self.stdout.write(f'11 two requests on one connection: {self._twice(host, port, path, timeout)}')
        # What the screens actually use.
        from STORA.access.mist import MistClient
        started = time.monotonic()
        try:
            rows = MistClient(timeout=timeout).query('AccessTags', where)
            result = f'OK, {len(rows)} rows'
        except Exception as exc:     # noqa: BLE001
            result = f'FAILED {exc}'
        self.stdout.write(f"12 STORA's own MISTd client: {result} ({time.monotonic() - started:.2f} s)")

    @staticmethod
    def _request(path, host, port, version, extra):
        headers = {'Host': f'{host}:{port}', **extra}
        return (f'GET {path} {version}\r\n' + ''.join(f'{k}: {v}\r\n' for k, v in headers.items())
                + '\r\n').encode()

    @staticmethod
    def _read_answer(sock):
        """Reads one answer; returns (status line, seconds to first byte)."""
        started = time.monotonic()
        data = sock.recv(65536)
        first = time.monotonic() - started
        head, _, body = data.partition(b'\r\n\r\n')
        length = None
        for line in head.split(b'\r\n')[1:]:
            name, _, value = line.partition(b':')
            if name.strip().lower() == b'content-length':
                length = int(value.strip())
        while length is not None and len(body) < length:
            chunk = sock.recv(65536)
            if not chunk:
                break
            body += chunk
        return head.split(b'\r\n')[0].decode('latin-1'), first

    def _raw(self, host, port, path, version, extra, timeout):
        started = time.monotonic()
        try:
            with socket.create_connection((host, port), timeout=timeout) as sock:
                connected = time.monotonic() - started
                sock.sendall(self._request(path, host, port, version, extra))
                status, first = self._read_answer(sock)
        except Exception as exc:     # noqa: BLE001
            return f'FAILED {type(exc).__name__}: {exc} ({time.monotonic() - started:.2f} s)'
        return (f'"{status}" connect {connected:.2f} s, first byte after {first:.2f} s, '
                f'total {time.monotonic() - started:.2f} s')

    def _twice(self, host, port, path, timeout):
        try:
            with socket.create_connection((host, port), timeout=timeout) as sock:
                times = []
                for _ in range(2):
                    started = time.monotonic()
                    sock.sendall(self._request(path, host, port, 'HTTP/1.1', {'Connection': 'Keep-Alive'}))
                    self._read_answer(sock)
                    times.append(f'{time.monotonic() - started:.2f} s')
        except Exception as exc:     # noqa: BLE001
            return f'FAILED {type(exc).__name__}: {exc}'
        return ' then '.join(times)
