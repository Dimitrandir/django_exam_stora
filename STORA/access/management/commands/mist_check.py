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

        # The same request written by hand, HTTP/1.0 and nothing else.
        host, port = urllib.parse.urlsplit(base).hostname, urllib.parse.urlsplit(base).port or 80
        path = urllib.parse.urlsplit(base).path + '/AccessTags?' + query_ps
        started = time.monotonic()
        try:
            with socket.create_connection((host, port), timeout=timeout) as sock:
                sock.sendall(f'GET {path} HTTP/1.0\r\nHost: {host}:{port}\r\n\r\n'.encode())
                first = sock.recv(200).split(b'\r\n')[0].decode('latin-1')
            result = f'answer "{first}"'
        except Exception as exc:     # noqa: BLE001
            result = f'FAILED {type(exc).__name__}: {exc}'
        self.stdout.write(f'7 card query, raw socket HTTP/1.0: {result} ({time.monotonic() - started:.2f} s)')
