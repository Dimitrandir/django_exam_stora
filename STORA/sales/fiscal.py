"""Fiscal-printer integration (Daisy Perfect S01, via its ECRCommApp JSON
API). ECRCommApp is spawned fresh around each print and killed right after
-- confirmed live (kasov_aparat.md) that holding the COM port open
continuously would starve RACS (the store's separate access-control system),
which also needs the same port at times. Field names/formats below come
straight from kasov_aparat_ECRCommApp_Guide.pdf (repo root), verified
against the real device on 2026-09-25 -- not guessed.

Only call `attempt_print` (never `print_fiscal_receipt` directly) from a
view -- it never raises, so a fiscal failure can never block a sale that's
already been saved to the DB.
"""
import json
import logging
import subprocess
import time
import urllib.error
import urllib.request
from zoneinfo import ZoneInfo

from django.conf import settings
from django.utils import timezone

logger = logging.getLogger(__name__)


class FiscalPrintError(Exception):
    """Any failure talking to the fiscal device -- message is safe to store
    in SaleAttributes.fiscal_error and show to a cashier/manager."""


# Plain-English meaning of the device error numbers a receipt can realistically
# hit (Приложение I, Таблица 1 of kasov_aparat_ECRCommApp_Guide.pdf) -- appended
# to the bare number so a cashier/manager sees more than "error -- 21". Only the
# ones that matter here; any other number is still shown, just without a hint.
DEVICE_ERROR_HINTS = {
    '1': 'overflow -- run the reports with reset',
    '3': 'too many sales in this receipt',
    '4': 'too many payments in this receipt',
    '5': 'zero-value transaction',
    '6': 'sale after payment has started',
    '7': 'operation not allowed (check the operator rights on the device, e.g. storno rights)',
    '8': 'tax group not allowed for sales',
    '14': 'invalid character in a numeric field',
    '15': 'too many decimal places',
    '16': 'too many characters',
    '19': 'a receipt is already open on the device',
    '21': 'wrong value -- a field is outside the allowed limits',
    '22': 'operation not allowed (see the device system parameters)',
    '25': 'payment without any sales',
    '30': 'fiscal memory is full -- call service',
    # 76/78 are missing from the ECRCommApp guide's table; text from the
    # Perfect S 01 user manual (daisy.bg, 2025-06-28 edition).
    '76': 'the device needs information from the NRA (NAP) server -- call service',
    # 78: confirmed live 2026-11-10 -- leaving PC mode on the device and
    # going back in cleared it at once.
    '78': 'the device is waiting for a CHANGE from the NRA (NAP) server -- on the device, exit PC mode and go '
          'back into PC mode, then try again; if it persists, call service',
    '82': 'no daily report in the last 24 hours -- run a Z report',
    '108': 'wrong operator password',
    '118': 'operation not allowed',
    '120': 'a required field is not programmed on the device',
}


def _describe_device_error(code):
    hint = DEVICE_ERROR_HINTS.get(str(code))
    return f'{code} ({hint})' if hint else f'{code}'


def _sent_summary(cmd, cmd_data):
    """The " [sent: ...]" suffix for a device error on FDStartFiscRcp -- the
    fields that command opened the receipt with (operator password masked),
    so a failure like "error 21: a field is outside the allowed limits" on
    screen already says WHICH values were sent, without having to switch
    FISCAL_DEBUG on and dig through logs/stora.log first."""
    if cmd != 'FDStartFiscRcp' or not isinstance(cmd_data, dict):
        return ''
    shown = {k: ('***' if k == 'Password' else v) for k, v in cmd_data.items() if v not in ('', None)}
    return f' [sent: {shown}]'


def _post_command(cmd, cmd_data, timeout=15):
    """POSTs one ReqCommand to ECRCommApp and returns the ResCommand's
    CmdData dict on success. Raises FiscalPrintError on any transport,
    service, or device-reported error. Every error message names the COM
    port that was used -- asked for live so a failure on screen says
    exactly what was tried and where, not just that something failed (the
    port is the one thing that's actually changed between working and
    failing sessions so far, see the COM4->COM7 drift noted in
    DEPLOYMENT.md/CLAUDE.md)."""
    port = settings.FISCAL_COM_PORT
    if settings.FISCAL_DEBUG:
        logger.info('Fiscal: sending %s on %s -- %s', cmd, port, cmd_data)
    body = {
        'WebSrvCmd': {
            'CmdType': 'CmdCOMPort',
            'Cmd': {
                'ComPortName': port,
                'COMPortMsgList': [{'ReqCommand': {'Cmd': cmd, 'CmdData': cmd_data}}],
            },
        },
    }
    request = urllib.request.Request(
        settings.FISCAL_API_URL, data=json.dumps(body).encode('utf-8'), method='POST',
        headers={'Content-Type': 'application/json; charset=utf-8'},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            result = json.loads(response.read().decode('utf-8'))
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise FiscalPrintError(f'{cmd} on {port}: could not reach the fiscal device service -- {exc}') from exc

    web_srv_cmd = result.get('WebSrvCmd', {})
    if web_srv_cmd.get('HasErr'):
        raise FiscalPrintError(f'{cmd} on {port}: fiscal device service error -- {_describe_device_error(web_srv_cmd.get("Res"))}{_sent_summary(cmd, cmd_data)}')

    msg_list = web_srv_cmd.get('Cmd', {}).get('COMPortMsgList') or []
    if not msg_list:
        raise FiscalPrintError(f'{cmd} on {port}: fiscal device service returned an empty response.')
    msg = msg_list[0]
    if msg.get('HasErr'):
        raise FiscalPrintError(f'{cmd} on {port}: fiscal device COM error -- {_describe_device_error(msg.get("Res"))}{_sent_summary(cmd, cmd_data)}')

    res_command = msg.get('ResCommand', {})
    if not res_command.get('IsValid') or res_command.get('ErrorCode', 0) != 0:
        raise FiscalPrintError(f'{cmd} on {port}: device error code {_describe_device_error(res_command.get("ErrorCode"))}{_sent_summary(cmd, cmd_data)}')
    if settings.FISCAL_DEBUG:
        logger.info('Fiscal: %s on %s succeeded -- %s', cmd, port, res_command.get('CmdData', {}))
    return res_command.get('CmdData', {})


def _wait_for_server(process, timeout=10):
    """Polls with a real (harmless, read-only) FDStatus call -- confirms
    both the HTTP service AND the COM port are actually reachable, not just
    that the process started."""
    deadline = time.monotonic() + timeout
    last_error = None
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise FiscalPrintError('ECRCommApp exited before it became ready.')
        try:
            _post_command('FDStatus', {}, timeout=2)
            return
        except FiscalPrintError as exc:
            last_error = exc
            time.sleep(0.5)
    raise FiscalPrintError(
        f'ECRCommApp did not become ready in time on {settings.FISCAL_COM_PORT} '
        f'(last attempt: {last_error}).'
    )


def _start_ecrcommapp():
    if not settings.FISCAL_ECRCOMMAPP_PATH:
        raise FiscalPrintError('FISCAL_ECRCOMMAPP_PATH is not configured.')
    if settings.FISCAL_DEBUG:
        logger.info('Fiscal: starting ECRCommApp (%s) for %s', settings.FISCAL_ECRCOMMAPP_PATH, settings.FISCAL_COM_PORT)
    try:
        process = subprocess.Popen([settings.FISCAL_ECRCOMMAPP_PATH])
    except OSError as exc:
        raise FiscalPrintError(f'Could not start ECRCommApp ({settings.FISCAL_ECRCOMMAPP_PATH}): {exc}') from exc
    _wait_for_server(process)
    if settings.FISCAL_DEBUG:
        logger.info('Fiscal: ECRCommApp is ready on %s', settings.FISCAL_COM_PORT)
    return process


def _stop_ecrcommapp(process):
    if process is None:
        return
    try:
        process.terminate()
        process.wait(timeout=5)
    except Exception:
        logger.warning('ECRCommApp (pid %s) did not exit cleanly -- killing it', process.pid)
        try:
            process.kill()
        except Exception:
            logger.exception('Could not kill ECRCommApp process %s', process.pid)


def _next_unic_sale_num():
    from .models import FiscalCounter
    seq = FiscalCounter.next()
    operator = str(settings.FISCAL_OPERATOR_NUM).zfill(2)
    return f'{settings.FISCAL_DEVICE_SERIAL}-OP{operator}-{seq:07d}'


def _tax_letter_for(product):
    tax_group = product.tax_group
    if tax_group is None or not tax_group.fiscal_letter:
        raise FiscalPrintError(f'Product "{product.name}" has no fiscal tax-group letter set (Tax Groups screen).')
    return tax_group.fiscal_letter


def _validate_items(sale):
    """Checked BEFORE the receipt is opened on the device -- a bad tax-group
    mapping should never leave a half-open receipt to clean up."""
    # Free lines (a MULTISPORT visit sold onto a card for 0) have nothing to
    # put on the receipt; the device would refuse a 0 price line anyway.
    items = [i for i in sale.items.select_related('sale_item__tax_group') if i.price_at_sale]
    if not items:
        raise FiscalPrintError('Sale has no items to fiscalize.')
    for item in items:
        _tax_letter_for(item.sale_item)
    return items


def _run_receipt(start_cmd_data, items, sale_type, amount_in, barcode_data=None):
    """Shared open -> sell -> total -> close sequence for both a real sale
    and a storno -- only what differs between them (FDStartFiscRcp's extra
    fields, whether each line is a Sale or Refund, the paid/refunded amount)
    is passed in. `items` is a list of {'name', 'tax_letter', 'price', 'qty'}
    dicts. `barcode_data`, if given, prints a Code128 barcode on the receipt
    (FDPrintBarcode requires an open receipt, same as FDSaleItem -- can't be
    printed standalone after the fact) -- used so a printed sale receipt can
    later be scanned straight into the "Refund a Sale" search screen (its
    numeric-query handling already treats a bare number as an exact sale ID,
    see refund_find). Returns FDEndFiscRcp's response CmdData (has
    FiscReceipt/AllReceipt)."""
    process = _start_ecrcommapp()
    receipt_open = False
    try:
        _post_command('FDStartFiscRcp', start_cmd_data)
        receipt_open = True

        for item in items:
            _post_command('FDSaleItem', {
                'Text1': item['name'][:28],
                'Text2': '',
                'TaxGrp': item['tax_letter'],
                'Sale type': sale_type,
                'Price': str(item['price']),
                'Qty': str(item['qty']),
                'Percent': '0',
                'Netto': '0',
            })

        _post_command('FDTotalSum', {
            'Text1': '', 'Text2': '',
            'Payment type': 'В Брой',
            'AmountIn': str(amount_in),
        })

        if barcode_data:
            # Moved here (after FDTotalSum, before FDEndFiscRcp) to match a
            # real reference receipt the user photographed from another
            # store -- on paper the barcode sits between "В брой евро" and
            # "Ресто", meaning change is printed when the receipt actually
            # closes (FDEndFiscRcp), not as part of FDTotalSum itself. Used
            # to run right after the item loop, before FDTotalSum, which
            # printed it above the total/payment lines instead. NOT YET
            # CONFIRMED LIVE on our own device (no physical printer attached
            # in this environment) -- verify the barcode actually lands
            # between those two lines next real test print, same as every
            # other field here that started as "inferred" before being
            # confirmed.
            _post_command('FDPrintBarcode', {
                # Type is the device's own NUMERIC barcode-type code, not
                # the readable name -- confirmed live (2026-09-28): sending
                # the string "Code128" here made FDPrintBarcode fail
                # outright with a service-level error, on a receipt that
                # had already opened and sold an item fine. The guide's own
                # worked example uses Type "1" with 7-digit data, matching
                # EAN8's documented "7 bytes" spec exactly, so "3" for
                # Code128 here is inferred from that table's row order
                # (1=EAN8, 2=EAN13, 3=Code128, ...), not from an explicit
                # numbered table in the doc (none exists) -- confirm via
                # ECRWebApp's own FDPrintBarcode dropdown before trusting
                # it blindly, same way Refund="R" and Reason 0/1/2 were
                # confirmed rather than guessed.
                # Scale -- "width of the barcode's thinnest line, in
                # pixels; 0 uses the device's own default width" per the
                # guide's own field description (not a documented default
                # value, just "0 = default"). A small explicit value prints
                # thinner than that default, asked for live after the same
                # photo comparison. Also not yet confirmed live -- if 2px
                # turns out too thin to scan reliably on the real printer,
                # go up from there rather than back to 0.
                'Type': '3', 'Data': barcode_data, 'Pos': 'C', 'Scale': 2, 'High': 0,
                # PrnText is a JSON bool here, not the string '0'/'1' the
                # doc's own field description implies -- the worked example
                # sends `"PrnText": true` literally; also confirmed live
                # that the string form was part of what failed.
                'PrnText': True,
            })

        end_result = _post_command('FDEndFiscRcp', {})
        receipt_open = False
    except FiscalPrintError:
        if receipt_open:
            # Best-effort only -- may itself fail, which is logged rather
            # than raised, since we're already inside a failure path and
            # must not mask the original error. Confirmed live (2026-09-28,
            # a FDPrintBarcode failure mid-receipt): this genuinely prints
            # a real fiscal "АНУЛИРАН БОН" (voided receipt) with its own
            # valid signature/QR code -- the device won't just silently
            # drop a half-open fiscal receipt, it formally voids it on
            # paper. That receipt is the correct, expected outcome of a
            # failure here, not a sign that something is stuck/corrupted.
            try:
                _post_command('FDCancelRcp', {})
            except FiscalPrintError:
                logger.warning('Could not cancel a half-open fiscal receipt.')
        raise
    finally:
        _stop_ecrcommapp(process)

    return end_result


def print_fiscal_receipt(sale):
    """Prints a real fiscal receipt for `sale` on the Daisy Perfect S01.
    Raises FiscalPrintError on any failure. Only meaningful for CASH sales
    right now (see sales_add) -- CARD/MIXED have no fiscal Payment type
    mapped yet. Returns {'unic_sale_num', 'receipt_number'} -- the latter is
    needed later to storno this exact receipt (see print_fiscal_refund).
    Callers that must not let a failure here block anything (i.e. every real
    caller) should use `attempt_print` instead."""
    if not settings.FISCAL_ENABLED:
        raise FiscalPrintError('Fiscal printing is disabled (FISCAL_ENABLED).')

    sale_items = _validate_items(sale)
    unic_sale_num = _next_unic_sale_num()
    items = [
        {'name': i.sale_item.name, 'tax_letter': _tax_letter_for(i.sale_item),
         'price': i.price_at_sale, 'qty': i.sale_quantity}
        for i in sale_items
    ]
    start_data = {
        'Operator': int(settings.FISCAL_OPERATOR_NUM),
        'Password': int(settings.FISCAL_OPERATOR_PASSWORD),
        'UnicSaleNum': unic_sale_num,
        'Invoice': '', 'Refund': '', 'Credit': '',
        'Reason': 0, 'DocLink': 0, 'DocLinkDT': '', 'FiskMem': '', 'InvLink': '',
    }
    end_result = _run_receipt(start_data, items, 'Sale', sale.amount_paid, barcode_data=str(sale.pk))
    return {'unic_sale_num': unic_sale_num, 'receipt_number': end_result.get('FiscReceipt')}


def attempt_print(sale):
    """Never raises -- safe to call right after a sale is saved. Records the
    outcome on the sale itself (fiscal_status/fiscal_error/...) instead."""
    from .models import SaleAttributes

    if settings.FISCAL_DEBUG:
        logger.info('Fiscal: attempting print for Sale #%s on %s', sale.pk, settings.FISCAL_COM_PORT)
    try:
        result = print_fiscal_receipt(sale)
    except Exception as exc:
        # See attempt_print_refund -- same "never raises" guarantee.
        if not isinstance(exc, FiscalPrintError):
            logger.exception('Unexpected error printing fiscal receipt for Sale #%s', sale.pk)
        sale.fiscal_status = SaleAttributes.FISCAL_FAILED
        sale.fiscal_error = str(exc) if isinstance(exc, FiscalPrintError) else f'Unexpected error: {exc!r}'
        sale.save(update_fields=['fiscal_status', 'fiscal_error'])
        logger.warning('Fiscal print failed for Sale #%s: %s', sale.pk, sale.fiscal_error)
    else:
        sale.fiscal_status = SaleAttributes.FISCAL_PRINTED
        sale.fiscal_error = ''
        sale.fiscal_unic_sale_num = result['unic_sale_num']
        sale.fiscal_receipt_number = result['receipt_number']
        sale.fiscal_printed_at = timezone.now()
        sale.save(update_fields=[
            'fiscal_status', 'fiscal_error', 'fiscal_unic_sale_num', 'fiscal_receipt_number', 'fiscal_printed_at',
        ])
        if settings.FISCAL_DEBUG:
            logger.info('Fiscal: Sale #%s printed -- receipt #%s', sale.pk, result['receipt_number'])


# Storno Reason values, confirmed live against the real ECRWebApp dropdown
# (0/1/2, in this exact order) -- matches RefundAttributes.REASON_CHOICES'
# own order 1:1 by design (see that model's docstring), spelled out
# explicitly here anyway rather than relying on list position, so a future
# reordering of REASON_CHOICES can't silently send the wrong Reason to the
# device. Values are STRINGS ("0"/"1"/"2"), not ints -- confirmed live
# (2026-09-28) against the guide's own worked FDStartFiscRcp storno example,
# which sends "Reason": "0" -- an int here made the whole request fail at
# the outer service level before ever reaching the device's own error table.
def _storno_reason_map():
    from .models import RefundAttributes
    return {
        RefundAttributes.RETURN_COMPLAINT: '0',
        RefundAttributes.OPERATOR_ERROR: '1',
        RefundAttributes.TAX_BASE_REDUCTION: '2',
    }


def _validate_refund_items(refund):
    items = list(refund.items.select_related('original_item__sale_item__tax_group'))
    if not items:
        raise FiscalPrintError('Refund has no items to fiscalize.')
    for item in items:
        _tax_letter_for(item.original_item.sale_item)
    return items


def print_fiscal_refund(refund):
    """Prints a real storno fiscal receipt for `refund`, referencing the
    original sale's own fiscal receipt on the device (FDStartFiscRcp's
    DocLink/DocLinkDT/FiskMem) -- only possible if that original sale was
    itself fiscally printed. Only meaningful for a CASH original sale, same
    boundary as print_fiscal_receipt. Use `attempt_print_refund` from a
    view, never this directly."""
    from .models import SaleAttributes

    if not settings.FISCAL_ENABLED:
        raise FiscalPrintError('Fiscal printing is disabled (FISCAL_ENABLED).')

    original_sale = refund.original_sale
    if original_sale.fiscal_status != SaleAttributes.FISCAL_PRINTED or not original_sale.fiscal_receipt_number:
        raise FiscalPrintError('The original sale was never fiscally printed -- cannot storno it on the device.')

    reason_map = _storno_reason_map()
    if refund.reason not in reason_map:
        raise FiscalPrintError(f'Unknown refund reason "{refund.reason}".')

    # FiskMem must be the fiscal MEMORY number (8 digits, Daisy Manager ->
    # Настройки -> "Номер на ФП"). Left unset on a machine that never got the
    # setting, it went to the device as '' and came back as the unhelpful
    # "service error -- 21" (value out of limits) -- caught here instead,
    # before a receipt is opened, with the actual fix in the message.
    fm_number = str(settings.FISCAL_DEVICE_FM_NUMBER or '').strip()
    if not (fm_number.isdigit() and len(fm_number) == 8):
        raise FiscalPrintError(
            'FISCAL_DEVICE_FM_NUMBER is missing or not 8 digits (currently "%s"). Set the fiscal memory '
            'number ("Номер на ФП" in Daisy Manager) in .env and restart STORA.' % fm_number
        )

    refund_items = _validate_refund_items(refund)
    unic_sale_num = _next_unic_sale_num()
    items = [
        {'name': i.original_item.sale_item.name, 'tax_letter': _tax_letter_for(i.original_item.sale_item),
         'price': i.price_at_refund, 'qty': i.refund_quantity}
        for i in refund_items
    ]
    start_data = {
        'Operator': int(settings.FISCAL_OPERATOR_NUM),
        'Password': int(settings.FISCAL_OPERATOR_PASSWORD),
        'UnicSaleNum': unic_sale_num,
        'Invoice': '', 'Refund': 'R',
        'Reason': reason_map[refund.reason],
        'DocLink': original_sale.fiscal_receipt_number,
        # Guide's format spec (and its worked example, "26-06-19 13:41:00")
        # both include seconds -- confirmed live (2026-09-28) that leaving
        # them off ("28-09-26 09:13") made FDStartFiscRcp fail outright.
        # The device keeps its own clock in local shop time, but STORA stores
        # times in UTC (TIME_ZONE='UTC'), so convert first -- otherwise the
        # link points 2-3 hours before the real original receipt.
        'DocLinkDT': original_sale.fiscal_printed_at.astimezone(
            ZoneInfo(settings.FISCAL_DEVICE_TIME_ZONE)
        ).strftime('%d-%m-%y %H:%M:%S'),
        'FiskMem': fm_number,
        # Credit/InvLink deliberately NOT sent at all -- they're for a
        # credit-note document, a different operation from a plain storno
        # (see the guide's separate Credit-only field table). The guide's
        # one full worked Refund="R" example doesn't include either key,
        # even blank. A normal sale tolerates them present-but-empty fine
        # (see print_fiscal_receipt's start_data), so the two together
        # alongside Refund="R" -- still service error 7 even after fixing
        # Reason/DocLinkDT above -- is the remaining suspect, not yet
        # confirmed live either way.
    }
    _run_receipt(start_data, items, 'Refund', refund.total_amount)
    return unic_sale_num


def attempt_print_refund(refund):
    """Never raises -- same pattern as attempt_print, for RefundAttributes."""
    from .models import SaleAttributes

    if settings.FISCAL_DEBUG:
        logger.info('Fiscal: attempting storno print for Refund #%s on %s', refund.pk, settings.FISCAL_COM_PORT)
    try:
        unic_sale_num = print_fiscal_refund(refund)
    except Exception as exc:
        # Not just FiscalPrintError -- "never raises" has to hold for a bug
        # or a missing setting too, otherwise the refund (already saved)
        # ends in a 500 page with status NONE and no recorded reason, the
        # exact "no receipt and no idea why" situation reported live.
        if not isinstance(exc, FiscalPrintError):
            logger.exception('Unexpected error printing fiscal storno for Refund #%s', refund.pk)
        refund.fiscal_status = SaleAttributes.FISCAL_FAILED
        refund.fiscal_error = str(exc) if isinstance(exc, FiscalPrintError) else f'Unexpected error: {exc!r}'
        refund.save(update_fields=['fiscal_status', 'fiscal_error'])
        logger.warning('Fiscal storno failed for Refund #%s: %s', refund.pk, refund.fiscal_error)
    else:
        refund.fiscal_status = SaleAttributes.FISCAL_PRINTED
        refund.fiscal_error = ''
        refund.fiscal_unic_sale_num = unic_sale_num
        refund.fiscal_printed_at = timezone.now()
        refund.save(update_fields=['fiscal_status', 'fiscal_error', 'fiscal_unic_sale_num', 'fiscal_printed_at'])
        if settings.FISCAL_DEBUG:
            logger.info('Fiscal: Refund #%s storno printed -- УНП %s', refund.pk, unic_sale_num)


# Daily report Item values. Z=0 is the guide's own worked example. X=2 is
# what the device's own ECRWebApp sends for "Дневен отчет без нулиране
# (X Отчет)" (read off its Request panel, 2026-10-31) -- NOT 1, which is what
# was first guessed from the order the guide lists the options in (the
# guide's table loses the numeric codes in text extraction) and which, on the
# real device, closed the day like Z did.
_DAILY_RPT_ITEM_Z = 0
_DAILY_RPT_ITEM_X = 2


def _print_daily_report(item):
    """Shared by print_x_report/print_z_report -- these are on-demand admin
    actions (a button on a screen), not tied to any STORA record, so unlike
    attempt_print() this DOES raise FiscalPrintError -- the caller (the view)
    shows it directly, there's nothing to persist a retry-able status on."""
    if not settings.FISCAL_ENABLED:
        raise FiscalPrintError('Fiscal printing is disabled (FISCAL_ENABLED).')
    process = _start_ecrcommapp()
    try:
        # Option='' -- "No operator clear" (confirmed the actual, working
        # request in the guide's own worked example uses this, not the
        # separately-illustrated "Operator clear" string); a single-till
        # pilot store has no separate per-operator totals worth resetting.
        _post_command('FDDailyRpt', {'Item': item, 'Option': ''})
    finally:
        _stop_ecrcommapp(process)


def print_x_report():
    """X report -- a snapshot reading of today's totals so far, does NOT
    reset anything. Safe to run any number of times a day."""
    _print_daily_report(_DAILY_RPT_ITEM_X)


def print_z_report():
    """Z report -- daily financial close. Resets today's accumulated totals
    on the device once printed; this is a real, once-a-day bookkeeping
    action, not just a reading (the device itself also enforces this: two Z
    reports the same day without a sale in between just reprint an empty
    one, per the guide)."""
    _print_daily_report(_DAILY_RPT_ITEM_Z)


def service_cash_move(amount, comment=''):
    """Служебно въвеждане (amount > 0) / служебно извеждане (amount < 0) --
    FDServiceSum [70 (46h)]. Unlike print_x_report/print_z_report this DOES
    return structured data (CashSum/ServInput/ServOutput), straight from the
    guide's own worked example -- Amount is sent as a number there, not a
    string like FDSaleItem's Price/Qty, so kept as a number here too rather
    than assuming every numeric field in this API needs str(). The device
    itself refuses to run this with an open receipt, and refuses a cash-out
    bigger than what's actually in the till -- both surface as a normal
    FiscalPrintError via _post_command's generic HasErr/ErrorCode handling,
    nothing extra to check for those two cases specifically. 'Code' in the
    response ('P'=success, 'F'=failed) is this command's OWN result flag,
    separate from the generic ErrorCode/IsValid checked in _post_command --
    worth checking explicitly since the guide doesn't say ErrorCode is
    guaranteed non-zero when Code is 'F'."""
    if not settings.FISCAL_ENABLED:
        raise FiscalPrintError('Fiscal printing is disabled (FISCAL_ENABLED).')
    process = _start_ecrcommapp()
    try:
        result = _post_command('FDServiceSum', {
            'Amount': float(amount),
            'Text1': comment[:28],
            'Text2': '',
        })
    finally:
        _stop_ecrcommapp(process)
    if result.get('Code') == 'F':
        raise FiscalPrintError('Fiscal device refused the service cash movement (Code F).')
    return result


def record_service_cash_move(amount, comment, performed_by):
    """Unlike attempt_print/attempt_print_refund, this DOES re-raise
    FiscalPrintError after logging -- there's no pre-existing STORA record
    to flag as failed and retry later (this action IS the record, and a
    failed attempt moved no real money, so there's nothing to retry either),
    so the caller (the view) needs the exception to tell the operator it
    didn't go through. Still logs a row either way, successful or not, for
    an honest audit trail of what was attempted."""
    from .models import SaleAttributes, ServiceCashMovement

    movement = ServiceCashMovement(amount=amount, comment=comment, performed_by=performed_by)
    try:
        result = service_cash_move(amount, comment)
    except FiscalPrintError as exc:
        movement.fiscal_status = SaleAttributes.FISCAL_FAILED
        movement.fiscal_error = str(exc)
        movement.save()
        logger.warning('Fiscal service cash movement failed: %s', exc)
        raise
    else:
        movement.fiscal_status = SaleAttributes.FISCAL_PRINTED
        movement.cash_sum_after = result.get('CashSum')
        movement.save()
        return movement


def print_period_report(start_date, end_date):
    """Detailed fiscal-memory report for a date range (start_date/end_date
    are date objects) -- covers "monthly"/"yearly" reports, there's no
    separate command for those, just a wider date range here. Prints
    directly on the device's own paper; PAY=True also adds a by-payment-
    method breakdown. Nothing comes back as structured data to show in
    STORA itself."""
    if not settings.FISCAL_ENABLED:
        raise FiscalPrintError('Fiscal printing is disabled (FISCAL_ENABLED).')
    process = _start_ecrcommapp()
    try:
        _post_command('FDRptFromFMByDate', {
            'StartDate': start_date.strftime('%d%m%y'),
            'EndDate': end_date.strftime('%d%m%y'),
            'PAY': 'PAY',
        })
    finally:
        _stop_ecrcommapp(process)
