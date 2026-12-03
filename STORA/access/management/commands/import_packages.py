"""Fill the card packages (what reception sells onto a card) from a JSON
file -- racs-test/packages.json in the project files, made from MISTd's
price list and six months of real sales.

Every package gets a product in STORA (category "Visits", shown on the
cash register), so it sells from the normal POS screen and appears on the
fiscal receipt. Running it again updates the packages and their prices; it
never deletes anything.

    python manage.py import_packages packages.json
"""
import json
from decimal import Decimal

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from STORA.access.models import AccessPackage, InstructorService
from STORA.products.models import Category, Product, TaxGroup
from STORA.sales.models import PosPin

CATEGORY_NAME = 'Посещения'


def _free_code(mist_id):
    base = 'K' + str(mist_id)[:-4][-6:]
    code, n = base, 1
    while Product.objects.filter(internal_code=code).exists():
        code = f'{base[:7]}{n}'
        n += 1
    return code


class Command(BaseCommand):
    help = 'Import the card packages (passes and instructor services) from a JSON file.'

    def add_arguments(self, parser):
        parser.add_argument('path')

    @transaction.atomic
    def handle(self, *args, path, **options):
        with open(path, encoding='utf-8') as fh:
            items = json.load(fh).get('packages', [])
        category, _created = Category.objects.get_or_create(name=CATEGORY_NAME, defaults={'show_on_pos': True})
        if not PosPin.objects.filter(category=category).exists():
            last = PosPin.objects.order_by('-position').first()
            PosPin.objects.create(category=category, position=(last.position + 1) if last else 0)
        tax_group = TaxGroup.default()
        for position, item in enumerate(items):
            instructor = None
            if item.get('instructor'):
                instructor = InstructorService.objects.filter(mist_price_list_id=item['instructor']).first()
                if not instructor:
                    raise CommandError(f"{item['name']}: instructor service {item['instructor']} is not in STORA. "
                                       f"Run import_instructors first.")
            kind = item.get('kind', AccessPackage.PASS)
            if kind == AccessPackage.SERVICE:
                instructor = InstructorService.objects.filter(mist_price_list_id=item['mist_price_list_id']).first()
                if not instructor:
                    raise CommandError(f"{item['name']}: not an instructor service in STORA. Run import_instructors first.")
            # Optional "Add a trainer" at the register (AccessPackage.trainer_addon).
            trainer_addon = None
            if item.get('trainer_addon'):
                trainer_addon = InstructorService.objects.filter(mist_price_list_id=item['trainer_addon']).first()
                if not trainer_addon:
                    raise CommandError(f"{item['name']}: trainer add-on {item['trainer_addon']} is not an "
                                       f"instructor service in STORA. Run import_instructors first.")
            package = AccessPackage.objects.filter(mist_price_list_id=item['mist_price_list_id']).first()
            price = Decimal(str(item.get('price', '0')))
            product = package.product if package and package.product_id else None
            if product is None:
                product = Product.objects.filter(name=item['name'], access_package__isnull=True).first()
            if product is None:
                product = Product(name=item['name'], internal_code=_free_code(item['mist_price_list_id']))
            product.sell_price = price
            product.category = product.category or category
            product.tax_group = product.tax_group or tax_group
            product.show_on_pos = True
            # A card is a service: no stock, no delivery (Product.is_service).
            product.is_service = True
            product.save()
            AccessPackage.objects.update_or_create(
                mist_price_list_id=item['mist_price_list_id'],
                defaults={
                    'name': item['name'], 'kind': kind, 'product': product,
                    'visits': item.get('visits', 1), 'per_day': item.get('per_day', 0),
                    'window_minutes': item.get('window', 0), 'days': item.get('days', 1),
                    'zone': item.get('zone', 'IN,OUT'), 'needs_name': item.get('needs_name', False),
                    'instructor_service': instructor,
                    'instructor_visits': item.get('instructor_visits', item.get('visits', 1) if kind == 'service' else 0),
                    'instructor_per_day': item.get('instructor_per_day', 0),
                    'trainer_addon': trainer_addon, 'trainer_price': Decimal(str(item.get('trainer_price', '0'))),
                    'trainer_visits': item.get('trainer_visits', 0),
                    'position': position, 'is_active': True,
                })
        self.stdout.write(self.style.SUCCESS(f'{AccessPackage.objects.count()} card packages.'))
