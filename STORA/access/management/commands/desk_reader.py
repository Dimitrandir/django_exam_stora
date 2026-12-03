"""Reads the card reader on the reception desk and hands every touched card
to STORA (DeskReaderTap), so the Card check page opens it by itself.

Runs all the time as its own service on the reception PC (DEPLOYMENT.md,
"STORA-reader"), because it has to keep the COM port open. Only reads the
reader (see access/microb.py); never switches its lights or buzzer.

    python manage.py desk_reader                # port from DESK_READER_PORT
    python manage.py desk_reader --port COM9
"""
import time
from datetime import timedelta

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import close_old_connections
from django.utils import timezone

from STORA.access.microb import DeskReader, MicrobError
from STORA.access.models import DeskReaderState, DeskReaderTap

POLL_PAUSE = 0.1          # seconds between two questions to the reader
HEARTBEAT = 3             # seconds between two "still alive" marks
RETRY_PAUSE = 5           # seconds before opening the port again
SAME_CARD_GAP = 2         # the same card again within this many seconds = one touch
NO_ANSWER_LIMIT = 10      # this many silent rounds in a row = the reader is not answering
KEEP_TAPS_DAYS = 7
ANSWER_TIMEOUT = 1.0     # seconds to wait for the board's answer


def open_serial(port, baud):
    import serial   # pyserial; imported here so the rest of STORA does not need it
    return serial.Serial(port, baud, bytesize=8, parity='N', stopbits=1, timeout=0.03)


class Command(BaseCommand):
    help = 'Read the reception desk card reader and pass touched cards to STORA.'

    def add_arguments(self, parser):
        parser.add_argument('--port', default=settings.DESK_READER_PORT)
        parser.add_argument('--baud', type=int, default=settings.DESK_READER_BAUD)
        parser.add_argument('--addr', default=settings.DESK_READER_ADDR)
        parser.add_argument('--once', action='store_true', help='Open the port, poll for a while and stop (tests).')
        parser.add_argument('--rounds', type=int, default=0, help=argparse_hidden())

    def handle(self, *args, port, baud, addr, once, rounds, **options):
        if not port:
            raise CommandError('No reader port. Set DESK_READER_PORT in .env (e.g. COM9) or pass --port.')
        self.port_name, self.last_beat, self.state = port, 0.0, None
        self.stdout.write(f'Desk reader on {port} ({baud}, address {addr!r}). Ctrl+C to stop.')
        DeskReaderTap.objects.filter(read_at__lt=timezone.now() - timedelta(days=KEEP_TAPS_DAYS)).delete()
        try:
            while True:
                try:
                    serial_port = open_serial(port, baud)
                except Exception as exc:   # busy port, missing port, no permission
                    self.mark(DeskReaderState.PORT_BUSY, str(exc))
                    if once:
                        return
                    time.sleep(RETRY_PAUSE)
                    continue
                try:
                    self.run(DeskReader(serial_port, addr, ANSWER_TIMEOUT), rounds)
                finally:
                    serial_port.close()
                if once:
                    return
                time.sleep(RETRY_PAUSE)
        except KeyboardInterrupt:
            self.stdout.write('Stopped.')

    def run(self, reader, rounds=0):
        """Poll until the port breaks (returns) or `rounds` are done."""
        silent, last_code, last_at, done = 0, None, 0.0, 0
        while not rounds or done < rounds:
            done += 1
            try:
                code = reader.poll()
            except MicrobError as exc:
                self.mark(DeskReaderState.ERROR, str(exc))
                code = None
            except Exception as exc:   # the port went away (USB unplugged...)
                self.mark(DeskReaderState.ERROR, str(exc), force=True)
                return
            if code is None:
                silent += 1
                if silent >= NO_ANSWER_LIMIT:
                    self.mark(DeskReaderState.NO_ANSWER, '')
            else:
                silent = 0
                self.mark('', '')
                now = time.monotonic()
                if code and not (code == last_code and now - last_at < SAME_CARD_GAP):
                    close_old_connections()
                    DeskReaderTap.objects.create(code=code.upper())
                    self.stdout.write(f'{timezone.localtime():%H:%M:%S} card {code}')
                if code:
                    last_code, last_at = code, now
            time.sleep(POLL_PAUSE)

    def mark(self, problem, detail, force=False):
        """Write the reader's state: at once when it changes, otherwise only
        every HEARTBEAT seconds (the page needs a fresh seen_at)."""
        now = time.monotonic()
        if not force and problem == self.state and now - self.last_beat < HEARTBEAT:
            return
        if problem != self.state and problem:
            self.stderr.write(f'{timezone.localtime():%H:%M:%S} {problem}: {detail}')
        self.state, self.last_beat = problem, now
        close_old_connections()
        DeskReaderState.objects.update_or_create(
            pk=1, defaults={'seen_at': timezone.now(), 'problem': problem, 'detail': detail[:200],
                            'port': self.port_name})


def argparse_hidden():
    import argparse
    return argparse.SUPPRESS
