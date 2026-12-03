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
