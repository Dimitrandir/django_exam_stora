"""The desk card reader at reception (a Microb board, the same protocol as
the turnstiles). STORA only READS it: it asks for the status word (TS) and,
when a card is waiting, for the card code (TC). No outputs (lights, buzzer,
relays) are ever switched from here.

Protocol (analysis/Microb_протокол.md, confirmed on the reader 3.12.2026):
    PC -> board:  SOH addr DC2 <command> DC4 HH
    board -> PC:  ACK "FA", then STX <addr><data> ETX HH
    HH = two upper-case hex digits of (-sum of the bytes before them) & 0xFF.
    TS answer "y8000": bit 15 of the status word = a card is waiting.
    TC answer "y8000" + card code, e.g. "y800032005B52FD" -> 32005B52FD,
    which is exactly AccessTags.TagCode in MISTd.
"""
import time

SOH, STX, ETX, ACK, DC2, DC4, NAK = 0x01, 0x02, 0x03, 0x06, 0x12, 0x14, 0x15
CARD_WAITING = 0x8000


class MicrobError(Exception):
    pass


def checksum(data: bytes) -> bytes:
    return b'%02X' % ((-sum(data)) & 0xFF)


def request(addr: str, command: str) -> bytes:
    body = bytes([SOH]) + addr.encode('ascii') + bytes([DC2]) + command.encode('ascii') + bytes([DC4])
    return body + checksum(body)


def parse_answer(raw: bytes):
    """The data of an STX...ETX HH answer (address included), or None when
    the board did not answer. MicrobError for a damaged answer."""
    if bytes([NAK]) in raw[:1]:
        raise MicrobError('NAK')
    start = raw.find(bytes([STX]))
    if start < 0:
        return None
    end = raw.find(bytes([ETX]), start + 1)
    if end < 0 or len(raw) < end + 3:
        raise MicrobError('incomplete answer %r' % raw)
    body = raw[start:end + 1]
    if raw[end + 1:end + 3] != checksum(body):
        raise MicrobError('bad checksum %r' % raw)
    return body[1:-1].decode('ascii', 'replace')


class DeskReader:
    """Talks to one board on an open serial port (pyserial-like object with
    write/read/reset_input_buffer; its timeout should be short, ~0.03 s)."""

    def __init__(self, port, addr='y', answer_timeout=1.0):
        self.port = port
        self.addr = addr
        self.answer_timeout = answer_timeout

    def ask(self, command):
        self.port.reset_input_buffer()
        self.port.write(request(self.addr, command))
        raw = b''
        deadline = time.monotonic() + self.answer_timeout
        while time.monotonic() < deadline:
            raw += self.port.read(64)
            end = raw.find(bytes([ETX]))
            if end >= 0 and len(raw) >= end + 3:
                break
            if raw[:1] == bytes([NAK]) and len(raw) >= 3:
                break
        data = parse_answer(raw)
        if data is not None and data[:1] != self.addr:
            raise MicrobError('answer from %r, expected %r' % (data[:1], self.addr))
        return data

    def poll(self):
        """One round: returns the card code when a card was just touched,
        '' when there is none, None when the board did not answer."""
        status = self.ask('TS')
        if status is None:
            return None
        try:
            word = int(status[1:5], 16)
        except ValueError:
            raise MicrobError('bad status %r' % status)
        if not word & CARD_WAITING:
            return ''
        card = self.ask('TC')    # right away: the board forgets the card soon
        return card[5:] if card and len(card) > 5 else ''
