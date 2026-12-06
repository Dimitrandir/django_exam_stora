"""STORA's own data for the turnstile side (MISTd keeps the cards themselves).

MISTd 2017 (the version on the reception PC) does not expose which trainers
lead which instructor service -- that list lives in a field only the 2022
cashier knows (PriceList.Servant). So STORA keeps it here, and also keeps its
own record of every instructor check (who at the desk did it), for the
trainers report. Filled once from the old cashier with
`manage.py import_instructors <file.json>`, then kept in the admin.
"""
from django.conf import settings
from django.db import models
from django.utils.translation import gettext_lazy as _


class Trainer(models.Model):
    code = models.CharField(_('code'), max_length=10, unique=True)
    name = models.CharField(_('name'), max_length=100)
    # Persons.ID of the same trainer in MISTd -- written into the check
    # event, exactly like the 2022 cashier does ({"servant": {"id": ...}}).
    mist_person_id = models.BigIntegerField(_('MISTd person id'), null=True, blank=True)
    is_active = models.BooleanField(_('active'), default=True)

    class Meta:
        ordering = ['name']
        verbose_name = _('trainer')
        verbose_name_plural = _('trainers')

    def __str__(self):
        return self.name


class InstructorService(models.Model):
    """An "Инструктор ..." item of MISTd's price list, with the trainers
    who may be checked for it."""
    mist_price_list_id = models.BigIntegerField(_('MISTd price list id'), unique=True)
    name = models.CharField(_('name'), max_length=100)
    trainers = models.ManyToManyField(Trainer, blank=True, related_name='services', verbose_name=_('trainers'))

    class Meta:
        ordering = ['name']
        verbose_name = _('instructor service')
        verbose_name_plural = _('instructor services')

    def __str__(self):
        return self.name


class InstructorCheck(models.Model):
    """One instructor check made from STORA's Card check screen. MISTd gets
    its own copy (AccessLog 'check' event, mist_log_id); this one adds who at
    the desk did it. Names are copied so the record survives edits."""
    created_at = models.DateTimeField(_('time'), auto_now_add=True)
    checked_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True,
                                   related_name='instructor_checks', verbose_name=_('checked by'))
    card_code = models.CharField(_('card'), max_length=24, db_index=True)
    trainer = models.ForeignKey(Trainer, on_delete=models.SET_NULL, null=True, related_name='checks',
                                verbose_name=_('trainer'))
    trainer_name = models.CharField(_('trainer name'), max_length=100)
    service = models.ForeignKey(InstructorService, on_delete=models.SET_NULL, null=True, blank=True,
                                related_name='checks', verbose_name=_('service'))
    service_name = models.CharField(_('service name'), max_length=100)
    mist_log_id = models.BigIntegerField(_('MISTd event id'))
    svc_tag_id = models.BigIntegerField(_('MISTd instructor right id'))
    rfid_tag_id = models.BigIntegerField(_('MISTd pass id'), null=True, blank=True)
    unlocked = models.BooleanField(_('pass opened for the day'), default=False)

    class Meta:
        ordering = ['-created_at']
        verbose_name = _('instructor check')
        verbose_name_plural = _('instructor checks')

    def __str__(self):
        return f'{self.card_code} {self.trainer_name} {self.created_at:%d.%m.%Y %H:%M}'


class DeskReaderTap(models.Model):
    """A card touched to the desk reader. Written by `manage.py desk_reader`
    (the program that holds the reader's COM port), read by the Card check
    page, which opens the card by itself."""
    code = models.CharField(_('card'), max_length=24)
    read_at = models.DateTimeField(_('time'), auto_now_add=True, db_index=True)

    class Meta:
        ordering = ['-id']
        verbose_name = _('desk reader tap')
        verbose_name_plural = _('desk reader taps')

    def __str__(self):
        return f'{self.code} {self.read_at:%d.%m.%Y %H:%M:%S}'


class DeskReaderState(models.Model):
    """One row (pk=1): is the desk reader program running and does the reader
    answer. `seen_at` is refreshed every few seconds while all is well, so a
    stopped program shows up as an old `seen_at`."""
    PORT_BUSY = 'port_busy'
    NO_ANSWER = 'no_answer'
    ERROR = 'error'
    PROBLEM_CHOICES = [(PORT_BUSY, 'port busy'), (NO_ANSWER, 'no answer'), (ERROR, 'error')]

    seen_at = models.DateTimeField(null=True, blank=True)
    problem = models.CharField(max_length=20, choices=PROBLEM_CHOICES, blank=True)
    detail = models.CharField(max_length=200, blank=True)
    port = models.CharField(max_length=20, blank=True)

    def __str__(self):
        return f'{self.port} {self.problem or "ok"} {self.seen_at}'


class AccessPackage(models.Model):
    """Something the reception sells onto a card: a pass (single visit or
    "N visits within 35 days") or an instructor-only service. Mirrors one
    item of MISTd's price list; the numbers STORA writes into MISTd for it
    live here, the price lives on `product` (what the fiscal receipt shows).
    A free package (MULTISPORT, corrections) has no product: no receipt.
    Filled with `manage.py import_packages <file.json>`, kept in the admin."""
    PASS = 'pass'
    SERVICE = 'service'
    KIND_CHOICES = [(PASS, _('pass')), (SERVICE, _('instructor service'))]

    name = models.CharField(_('name'), max_length=90)
    kind = models.CharField(_('kind'), max_length=10, choices=KIND_CHOICES, default=PASS)
    mist_price_list_id = models.BigIntegerField(_('MISTd price list id'), unique=True)
    product = models.OneToOneField('products.Product', on_delete=models.PROTECT, null=True, blank=True,
                                   related_name='access_package', verbose_name=_('product'))
    visits = models.PositiveIntegerField(_('visits'), default=1)
    per_day = models.PositiveIntegerField(_('entries per day'), default=0, help_text=_('0 = no daily limit'))
    window_minutes = models.PositiveIntegerField(_('minutes window'), default=0)
    days = models.PositiveIntegerField(_('valid days'), default=1, help_text=_('1 = only on the day of sale'))
    zone = models.CharField(_('zone'), max_length=40, default='IN,OUT')
    needs_name = models.BooleanField(_('needs a name'), default=False)
    # A pass that always comes with an instructor (group classes): the
    # instructor right is written with the pass, and the pass stays locked
    # until a trainer is checked (see services.check_instructor).
    instructor_service = models.ForeignKey(InstructorService, on_delete=models.PROTECT, null=True, blank=True,
                                           related_name='packages', verbose_name=_('instructor service'))
    instructor_visits = models.PositiveIntegerField(_('instructor trainings'), default=0)
    instructor_per_day = models.PositiveIntegerField(_('instructor trainings per day'), default=0)
    # A pass WITHOUT its own instructor (MULTISPORT) can offer one as an
    # add-on: a "Add a trainer" tick in the cart's card window. Ticked, the
    # line costs `trainer_price` more and the card gets this instructor
    # right too (the pass itself is not locked, as for a separate
    # instructor service). One receipt line: "<package> + trainer".
    trainer_addon = models.ForeignKey(
        InstructorService, on_delete=models.PROTECT, null=True, blank=True, related_name='addon_packages',
        verbose_name=_('trainer add-on'),
        help_text=_('Offer "Add a trainer" for this pass at the register (only for a pass without its own '
                    'instructor).'))
    trainer_price = models.DecimalField(_('trainer add-on price'), max_digits=9, decimal_places=2, default=0)
    trainer_visits = models.PositiveIntegerField(_('trainer add-on trainings'), default=0,
                                                 help_text=_('0 = as many as the visits of the pass'))
    position = models.PositiveIntegerField(_('position'), default=0)
    is_active = models.BooleanField(_('active'), default=True)

    class Meta:
        ordering = ['kind', 'position', 'name']
        verbose_name = _('card package')
        verbose_name_plural = _('card packages')

    def __str__(self):
        return self.name

    @property
    def price(self):
        from decimal import Decimal
        return self.product.sell_price if self.product_id else Decimal('0.00')

    @property
    def with_instructor(self):
        return self.instructor_service_id is not None

    @property
    def offers_trainer(self):
        return self.kind == self.PASS and not self.with_instructor and self.trainer_addon_id is not None


class CardSale(models.Model):
    """One package sold onto a card from the "New card" screen. MISTd gets
    the card itself (the ids below); the money is in `sale` (a normal STORA
    sale, so reports, storno and the fiscal receipt work as for anything
    else). No `sale` for a free package."""
    created_at = models.DateTimeField(_('time'), auto_now_add=True)
    sold_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True,
                                related_name='card_sales', verbose_name=_('sold by'))
    card_code = models.CharField(_('card'), max_length=24, db_index=True)
    holder_name = models.CharField(_('name'), max_length=100, blank=True)
    package = models.ForeignKey(AccessPackage, on_delete=models.PROTECT, related_name='sales',
                                verbose_name=_('package'))
    package_name = models.CharField(_('package name'), max_length=90)
    # One sale can carry several cards (one cart line each), so a ForeignKey;
    # `sale_item` is the very cart line, which is what a storno refunds.
    sale = models.ForeignKey('sales.SaleAttributes', on_delete=models.PROTECT, null=True, blank=True,
                             related_name='card_sales', verbose_name=_('sale'))
    sale_item = models.ForeignKey('sales.SaleItems', on_delete=models.SET_NULL, null=True, blank=True,
                                  related_name='card_sales', verbose_name=_('sale line'))
    price = models.DecimalField(_('price'), max_digits=9, decimal_places=2, default=0)
    # The part of `price` paid for the trainer add-on (AccessPackage.trainer_addon).
    trainer_price = models.DecimalField(_('trainer add-on price'), max_digits=9, decimal_places=2, default=0)
    valid_from = models.DateField(_('valid from'))
    valid_to = models.DateField(_('valid to'))
    visits = models.PositiveIntegerField(_('visits'))
    locked = models.BooleanField(_('waits for an instructor'), default=False)
    mist_entity_id = models.BigIntegerField(_('MISTd card id'), null=True, blank=True)
    mist_document_id = models.BigIntegerField(_('MISTd sale id'))
    mist_rfid_tag_id = models.BigIntegerField(_('MISTd pass id'), null=True, blank=True)
    mist_svc_tag_id = models.BigIntegerField(_('MISTd instructor right id'), null=True, blank=True)
    # Storno: the card's rights were switched off in MISTd (cards.cancel_card_sales).
    refund = models.ForeignKey('sales.RefundAttributes', on_delete=models.SET_NULL, null=True, blank=True,
                               related_name='card_sales', verbose_name=_('storno'))
    refunded_at = models.DateTimeField(_('storno time'), null=True, blank=True)

    class Meta:
        ordering = ['-created_at']
        verbose_name = _('card sale')
        verbose_name_plural = _('card sales')

    def __str__(self):
        return f'{self.card_code} {self.package_name} {self.created_at:%d.%m.%Y %H:%M}'


class CardChange(models.Model):
    """A change made to a card from the Card check screen: the period changed
    ("Change period": a new end, and on an unused card a new start too) or one
    visit taken off without passing the turnstile ("Staff
    entry"). MISTd holds the change itself; this is who did it and when."""
    EXTEND = 'extend'
    STAFF_ENTRY = 'staff_entry'
    STOP = 'stop'
    KIND_CHOICES = [(EXTEND, _('Extend')), (STAFF_ENTRY, _('Staff entry')), (STOP, _('Service stopped'))]

    created_at = models.DateTimeField(_('time'), auto_now_add=True)
    made_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True,
                                related_name='card_changes', verbose_name=_('made by'))
    kind = models.CharField(_('kind'), max_length=20, choices=KIND_CHOICES)
    card_code = models.CharField(_('card'), max_length=24, db_index=True)
    mist_entity_id = models.BigIntegerField(_('MISTd card id'), null=True, blank=True)
    old_valid_to = models.DateField(_('old end date'), null=True, blank=True)
    new_valid_to = models.DateField(_('new end date'), null=True, blank=True)
    # Set only when the start was moved too (a card loaded from the wrong day).
    old_valid_from = models.DateField(_('old start date'), null=True, blank=True)
    new_valid_from = models.DateField(_('new start date'), null=True, blank=True)
    visits_left = models.IntegerField(_('visits left after'), null=True, blank=True)
    mist_log_id = models.BigIntegerField(_('MISTd event id'), null=True, blank=True)

    class Meta:
        ordering = ['-created_at']
        verbose_name = _('card change')
        verbose_name_plural = _('card changes')

    def __str__(self):
        return f'{self.card_code} {self.get_kind_display()} {self.created_at:%d.%m.%Y %H:%M}'


class EventUndo(models.Model):
    """An instructor check or a turnstile entry taken back the same day (the
    child did not swim after all): the training or the visit went back onto
    the card in MISTd, and STORA's reports leave the event out. MISTd keeps
    the event itself; this row is what marks it undone, and who did it."""
    CHECK = 'check'
    ENTRY = 'pass'
    EVENT_CHOICES = [(CHECK, _('Instructor check')), (ENTRY, _('Entry'))]

    created_at = models.DateTimeField(_('time'), auto_now_add=True)
    made_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True,
                                related_name='event_undos', verbose_name=_('made by'))
    card_code = models.CharField(_('card'), max_length=24, db_index=True)
    event = models.CharField(_('event'), max_length=10, choices=EVENT_CHOICES)
    mist_log_id = models.BigIntegerField(_('MISTd event id'), unique=True)
    mist_tag_id = models.BigIntegerField(_('MISTd right id'), null=True, blank=True)
    # The pass a check had opened for the day was locked again.
    relocked = models.BooleanField(_('pass locked again'), default=False)

    class Meta:
        ordering = ['-created_at']
        verbose_name = _('undone event')
        verbose_name_plural = _('undone events')

    def __str__(self):
        return f'{self.card_code} {self.get_event_display()} {self.mist_log_id}'


def undone_log_ids(log_ids):
    """The MISTd AccessLog ids among `log_ids` that were undone in STORA."""
    ids = [int(i) for i in log_ids if i]
    if not ids:
        return set()
    return set(EventUndo.objects.filter(mist_log_id__in=ids).values_list('mist_log_id', flat=True))
