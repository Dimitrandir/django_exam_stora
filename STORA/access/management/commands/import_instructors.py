"""One-time fill of trainers and instructor services from the old cashier.

The JSON comes from the MISTickets database (PriceList.Servant + Persons) --
see racs-test/instructors.json in the project files. Running it again only
adds/updates; it never deletes anything.
"""
import json

from django.core.management.base import BaseCommand
from django.db import transaction

from STORA.access.models import InstructorService, Trainer


class Command(BaseCommand):
    help = 'Import trainers and instructor services (which trainers lead which service) from a JSON file.'

    def add_arguments(self, parser):
        parser.add_argument('path')

    @transaction.atomic
    def handle(self, *args, path, **options):
        with open(path, encoding='utf-8') as fh:
            data = json.load(fh)
        trainers = {}
        for t in data.get('trainers', []):
            trainer, _created = Trainer.objects.update_or_create(
                code=t['code'], defaults={'name': t['name'].strip(), 'mist_person_id': t.get('mist_person_id')})
            trainers[trainer.code] = trainer
        for s in data.get('services', []):
            service, _created = InstructorService.objects.update_or_create(
                mist_price_list_id=s['mist_price_list_id'], defaults={'name': s['name'].strip()})
            codes = s.get('trainers', [])
            missing = [c for c in codes if c not in trainers and not Trainer.objects.filter(code=c).exists()]
            if missing:
                self.stderr.write(f'{service.name}: unknown trainer codes {", ".join(missing)} -- skipped')
            service.trainers.add(*Trainer.objects.filter(code__in=codes))
        self.stdout.write(self.style.SUCCESS(
            f'{Trainer.objects.count()} trainers, {InstructorService.objects.count()} instructor services.'))
