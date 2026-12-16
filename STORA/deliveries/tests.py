import io
import json
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

import openpyxl
from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.utils import timezone, translation
from django.urls import reverse

from STORA.deliveries.excel_import import parse_delivery_import
from STORA.deliveries.models import (
    DeliveryAttributes, DeliveryChangeLog, DeliveryItems, DeliveryItemRemoval, DocumentType, ScrapReason,
    Suppliers,
)
from STORA.products.models import Barcode, Category, Product, ProductAttribute, ProductSupplier, TaxGroup


User = get_user_model()


class DeliveryViewTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username='receiver',
            password='pass12345',
            role=User.WAREHOUSE,
        )
        self.client.login(username='receiver', password='pass12345')

    def test_delivery_add_page_loads(self):
        response = self.client.get(reverse('delivery_add'))
        self.assertEqual(response.status_code, 200)

    def test_delivery_add_page_uses_template(self):
        response = self.client.get(reverse('delivery_add'))
        self.assertTemplateUsed(response, 'deliveries/delivery_add.html')


class DeliveryApiTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username='testuser',
            password='pass12345',
        )
        self.client.login(username='testuser', password='pass12345')

        self.product = Product.objects.create(
            internal_code='P0000002',
            name='Delivery Product',
            delivery_price=1.25,
            sell_price=2.25,
            quantity=5,
        )

        self.supplier = Suppliers.objects.create(
            name='Supplier Ltd',
        )
        self.invoice_type, _ = DocumentType.objects.get_or_create(name='Invoice')

        self.delivery = DeliveryAttributes.objects.create(
            receiver=self.user,
            supplier=self.supplier,
            document_type=self.invoice_type,
            document_number='INV-001',
            document_date='2026-04-20',
        )

        DeliveryItems.objects.create(
            delivery=self.delivery,
            delivery_item=self.product,
            delivery_quantity=4,
            price_at_delivery=1.25,
            total_price_row=5.00,
        )

    def test_deliveries_api_returns_200_for_authenticated_user(self):
        response = self.client.get(reverse('api_deliveries'))
        self.assertEqual(response.status_code, 200)

    def test_deliveries_api_returns_delivery_data(self):
        response = self.client.get(reverse('api_deliveries'))
        data = response.json()
        self.assertEqual(len(data), 1)
        self.assertEqual(data[0]['id'], self.delivery.id)

    def test_deliveries_api_requires_authentication(self):
        self.client.logout()
        response = self.client.get(reverse('api_deliveries'))
        self.assertIn(response.status_code, (302, 401, 403))


class DeliveryItemDecimalQuantityTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='receiver2', password='pass12345')
        self.supplier = Suppliers.objects.create(name='Weight Supplier Ltd', bulstat='555555555')
        self.product = Product.objects.create(
            internal_code='P0000006', name='Loose Tomatoes', sell_price=2.0, quantity=Decimal('0.000'),
            unit_type=Product.WEIGHT,
        )
        self.invoice_type, _ = DocumentType.objects.get_or_create(name='Invoice')
        self.delivery = DeliveryAttributes.objects.create(
            receiver=self.user, supplier=self.supplier, document_type=self.invoice_type,
            document_number='INV-002', document_date='2026-04-20',
        )

    def test_delivery_item_accepts_fractional_quantity_for_weight_products(self):
        # price_at_delivery must be a Decimal (or string), not a bare float
        # -- Decimal * float raises TypeError. A real form submission always
        # goes through DecimalField.to_python() first so this only bites
        # code that builds the model directly, as here.
        DeliveryItems.objects.create(
            delivery=self.delivery, delivery_item=self.product,
            delivery_quantity=Decimal('18.750'), price_at_delivery=Decimal('1.50'),
        )
        self.product.refresh_from_db()
        self.assertEqual(self.product.quantity, Decimal('18.750'))

    def test_explicit_zero_price_is_not_overwritten_by_catalog_price(self):
        # `if not self.price_at_delivery:` used to treat an explicit 0 the
        # same as "not given" (Decimal('0') is falsy) and silently replaced
        # it with product.delivery_price. Here that's None (never delivered
        # before), so the multiplication crashed with
        # `TypeError: unsupported operand type(s) for *: 'decimal.Decimal' and 'NoneType'`.
        self.assertIsNone(self.product.delivery_price)
        item = DeliveryItems.objects.create(
            delivery=self.delivery, delivery_item=self.product,
            delivery_quantity=Decimal('5.000'), price_at_delivery=Decimal('0.00'),
        )
        self.assertEqual(item.price_at_delivery, Decimal('0.00'))
        self.assertEqual(item.total_price_row, Decimal('0.00'))

    def test_missing_price_with_no_catalog_price_falls_back_to_zero(self):
        # price_at_delivery not given at all, and the product has no
        # delivery_price yet either -- must not crash, should default to 0.
        self.assertIsNone(self.product.delivery_price)
        item = DeliveryItems.objects.create(
            delivery=self.delivery, delivery_item=self.product,
            delivery_quantity=Decimal('5.000'),
        )
        self.assertEqual(item.price_at_delivery, Decimal('0.00'))
        self.assertEqual(item.total_price_row, Decimal('0.00'))


class DeliveryStockAdjustmentTests(TestCase):
    """DeliveryItems.save() used to unconditionally do
    `product.quantity += delivery_quantity` on every save -- including when
    editing an already-saved item, which double-counted stock, and nothing
    ever gave stock back when an item/delivery was deleted. These pin down
    the delta-based fix (mirrors SaleItems)."""

    def setUp(self):
        self.user = User.objects.create_user(username='receiver3', password='pass12345')
        self.supplier = Suppliers.objects.create(name='Stock Supplier Ltd', bulstat='111111111')
        self.product = Product.objects.create(
            internal_code='P0000007', name='Canned Beans', delivery_price=Decimal('1.00'),
            sell_price=Decimal('2.00'), quantity=Decimal('10.000'),
        )
        self.invoice_type, _ = DocumentType.objects.get_or_create(name='Invoice')
        self.delivery = DeliveryAttributes.objects.create(
            receiver=self.user, supplier=self.supplier, document_type=self.invoice_type,
            document_number='INV-003', document_date='2026-04-20',
        )

    def test_editing_quantity_applies_only_the_delta(self):
        item = DeliveryItems.objects.create(
            delivery=self.delivery, delivery_item=self.product,
            delivery_quantity=Decimal('5.000'), price_at_delivery=Decimal('1.00'),
        )
        self.product.refresh_from_db()
        self.assertEqual(self.product.quantity, Decimal('15.000'))  # 10 + 5

        item.delivery_quantity = Decimal('8.000')
        item.save()
        self.product.refresh_from_db()
        # Only the +3 delta should apply, not another full +8.
        self.assertEqual(self.product.quantity, Decimal('18.000'))

    def test_resaving_without_changing_quantity_does_not_double_count(self):
        item = DeliveryItems.objects.create(
            delivery=self.delivery, delivery_item=self.product,
            delivery_quantity=Decimal('5.000'), price_at_delivery=Decimal('1.00'),
        )
        item.price_at_delivery = Decimal('1.20')
        item.save()
        self.product.refresh_from_db()
        self.assertEqual(self.product.quantity, Decimal('15.000'))  # still just 10 + 5

    def test_deleting_delivery_item_restores_stock(self):
        item = DeliveryItems.objects.create(
            delivery=self.delivery, delivery_item=self.product,
            delivery_quantity=Decimal('5.000'), price_at_delivery=Decimal('1.00'),
        )
        item.delete()
        self.product.refresh_from_db()
        self.assertEqual(self.product.quantity, Decimal('10.000'))

    def test_deleting_whole_delivery_restores_stock_for_all_items(self):
        other_product = Product.objects.create(
            internal_code='P0000008', name='Rice Bag', delivery_price=Decimal('2.00'),
            sell_price=Decimal('3.00'), quantity=Decimal('4.000'),
        )
        DeliveryItems.objects.create(
            delivery=self.delivery, delivery_item=self.product,
            delivery_quantity=Decimal('5.000'), price_at_delivery=Decimal('1.00'),
        )
        DeliveryItems.objects.create(
            delivery=self.delivery, delivery_item=other_product,
            delivery_quantity=Decimal('2.000'), price_at_delivery=Decimal('2.00'),
        )
        self.delivery.delete()
        self.product.refresh_from_db()
        other_product.refresh_from_db()
        self.assertEqual(self.product.quantity, Decimal('10.000'))
        self.assertEqual(other_product.quantity, Decimal('4.000'))

    def test_deleting_whole_delivery_does_not_create_removal_records(self):
        # Regression test: Django's CASCADE deletes the child DeliveryItems
        # rows BEFORE the parent DeliveryAttributes row, so a naive
        # `except DeliveryAttributes.DoesNotExist` inside the post_delete
        # signal never actually fires for this case -- confirmed live, this
        # used to write a DeliveryItemRemoval for every item in a deleted
        # delivery, which permanently PROTECTs those products from ever
        # being hard-deleted again (DeliveryItemRemoval.product is
        # on_delete=PROTECT). A whole-delivery delete should leave no trace
        # at all, same as if the delivery had never been entered.
        DeliveryItems.objects.create(
            delivery=self.delivery, delivery_item=self.product,
            delivery_quantity=Decimal('5.000'), price_at_delivery=Decimal('1.00'),
        )
        self.delivery.delete()
        self.assertEqual(DeliveryItemRemoval.objects.filter(product=self.product).count(), 0)
        # And the product must still be hard-deletable -- nothing left
        # behind that would PROTECT it.
        self.product.delete()
        self.assertFalse(Product.objects.filter(pk=self.product.pk).exists())

    def test_delivery_total_amount_recalculates_automatically(self):
        DeliveryItems.objects.create(
            delivery=self.delivery, delivery_item=self.product,
            delivery_quantity=Decimal('5.000'), price_at_delivery=Decimal('1.00'),
        )
        self.delivery.refresh_from_db()
        self.assertEqual(self.delivery.total_amount, Decimal('5.00'))

        item2 = DeliveryItems.objects.create(
            delivery=self.delivery, delivery_item=self.product,
            delivery_quantity=Decimal('1.000'), price_at_delivery=Decimal('3.00'),
        )
        self.delivery.refresh_from_db()
        self.assertEqual(self.delivery.total_amount, Decimal('8.00'))  # 5 + 3

        item2.delete()
        self.delivery.refresh_from_db()
        self.assertEqual(self.delivery.total_amount, Decimal('5.00'))


class DeliverySupplierLinkTests(TestCase):
    """A real delivery used to never touch Product.supplier at all -- a
    product could be delivered from a supplier over and over and never show
    up linked to them anywhere (Product edit form, bulk pickers, ...).
    DeliveryItems.save() now auto-links the delivery's supplier: primary if
    the product had none, otherwise appended as the next alternate."""

    def setUp(self):
        self.user = User.objects.create_user(username='receiver4', password='pass12345')
        self.supplier = Suppliers.objects.create(name='First Supplier Ltd', bulstat='121212121')
        self.other_supplier = Suppliers.objects.create(name='Second Supplier Ltd', bulstat='343434343')
        self.product = Product.objects.create(
            internal_code='P0000009', name='Olive Oil', delivery_price=Decimal('3.00'),
            sell_price=Decimal('5.00'), quantity=Decimal('0.000'),
        )
        self.delivery = DeliveryAttributes.objects.create(
            receiver=self.user, supplier=self.supplier,
            document_number='INV-004', document_date='2026-04-20',
        )

    def test_first_delivery_links_supplier_as_primary(self):
        DeliveryItems.objects.create(
            delivery=self.delivery, delivery_item=self.product,
            delivery_quantity=Decimal('5.000'), price_at_delivery=Decimal('3.00'),
        )
        links = list(ProductSupplier.objects.filter(product=self.product).values_list('supplier_id', 'position'))
        self.assertEqual(links, [(self.supplier.pk, 1)])

    def test_second_delivery_from_a_different_supplier_becomes_an_alternate(self):
        DeliveryItems.objects.create(
            delivery=self.delivery, delivery_item=self.product,
            delivery_quantity=Decimal('5.000'), price_at_delivery=Decimal('3.00'),
        )
        other_delivery = DeliveryAttributes.objects.create(
            receiver=self.user, supplier=self.other_supplier,
            document_number='INV-005', document_date='2026-04-21',
        )
        DeliveryItems.objects.create(
            delivery=other_delivery, delivery_item=self.product,
            delivery_quantity=Decimal('2.000'), price_at_delivery=Decimal('3.00'),
        )
        links = list(ProductSupplier.objects.filter(product=self.product).order_by('position')
                     .values_list('supplier_id', 'position'))
        self.assertEqual(links, [(self.supplier.pk, 1), (self.other_supplier.pk, 2)])

    def test_repeat_delivery_from_the_same_supplier_does_not_duplicate(self):
        DeliveryItems.objects.create(
            delivery=self.delivery, delivery_item=self.product,
            delivery_quantity=Decimal('5.000'), price_at_delivery=Decimal('3.00'),
        )
        DeliveryItems.objects.create(
            delivery=self.delivery, delivery_item=self.product,
            delivery_quantity=Decimal('1.000'), price_at_delivery=Decimal('3.00'),
        )
        self.assertEqual(ProductSupplier.objects.filter(product=self.product).count(), 1)

    def test_product_that_already_has_a_primary_supplier_keeps_it(self):
        existing_supplier = Suppliers.objects.create(name='Existing Primary Ltd', bulstat='565656565')
        ProductSupplier.objects.create(product=self.product, supplier=existing_supplier, position=1)

        DeliveryItems.objects.create(
            delivery=self.delivery, delivery_item=self.product,
            delivery_quantity=Decimal('5.000'), price_at_delivery=Decimal('3.00'),
        )
        links = list(ProductSupplier.objects.filter(product=self.product).order_by('position')
                     .values_list('supplier_id', 'position'))
        self.assertEqual(links, [(existing_supplier.pk, 1), (self.supplier.pk, 2)])

    def test_write_off_does_not_link_a_supplier(self):
        write_off = DeliveryAttributes.objects.create(
            receiver=self.user, supplier=self.supplier, movement_type=DeliveryAttributes.MOVEMENT_WRITE_OFF,
            document_number='WO-TEST', document_date='2026-04-20',
        )
        self.product.quantity = Decimal('5.000')
        self.product.save(update_fields=['quantity'])
        DeliveryItems.objects.create(
            delivery=write_off, delivery_item=self.product,
            delivery_quantity=Decimal('1.000'), price_at_delivery=Decimal('3.00'),
        )
        self.assertFalse(ProductSupplier.objects.filter(product=self.product).exists())

    def test_deleting_the_only_delivery_item_retracts_the_auto_link(self):
        item = DeliveryItems.objects.create(
            delivery=self.delivery, delivery_item=self.product,
            delivery_quantity=Decimal('5.000'), price_at_delivery=Decimal('3.00'),
        )
        self.assertTrue(ProductSupplier.objects.filter(product=self.product, supplier=self.supplier).exists())

        item.delete()
        self.assertFalse(ProductSupplier.objects.filter(product=self.product, supplier=self.supplier).exists())

    def test_deleting_the_whole_delivery_does_not_retract_the_auto_link(self):
        # Deleting the WHOLE delivery (not just correcting one line) is a
        # bigger, deliberate "undo this entire delivery" action -- the
        # product/supplier relationship it established shouldn't be
        # retroactively erased just because the paperwork got deleted.
        DeliveryItems.objects.create(
            delivery=self.delivery, delivery_item=self.product,
            delivery_quantity=Decimal('5.000'), price_at_delivery=Decimal('3.00'),
        )
        self.assertTrue(ProductSupplier.objects.filter(product=self.product, supplier=self.supplier).exists())

        self.delivery.delete()
        self.assertTrue(ProductSupplier.objects.filter(product=self.product, supplier=self.supplier).exists())

    def test_deleting_one_of_two_deliveries_from_the_same_supplier_keeps_the_link(self):
        item1 = DeliveryItems.objects.create(
            delivery=self.delivery, delivery_item=self.product,
            delivery_quantity=Decimal('5.000'), price_at_delivery=Decimal('3.00'),
        )
        second_delivery = DeliveryAttributes.objects.create(
            receiver=self.user, supplier=self.supplier,
            document_number='INV-006', document_date='2026-04-22',
        )
        DeliveryItems.objects.create(
            delivery=second_delivery, delivery_item=self.product,
            delivery_quantity=Decimal('2.000'), price_at_delivery=Decimal('3.00'),
        )

        item1.delete()
        # The other delivery from the same supplier is still there -- the
        # link is still justified, shouldn't be retracted.
        self.assertTrue(ProductSupplier.objects.filter(product=self.product, supplier=self.supplier).exists())

    def test_manually_added_supplier_link_is_never_retracted(self):
        ProductSupplier.objects.create(
            product=self.product, supplier=self.other_supplier, position=1, linked_from_delivery=False,
        )
        # A delivery from the SAME (manually-linked) supplier -- since it
        # already existed, DeliveryItems.save() doesn't touch/flag it.
        delivery_from_other = DeliveryAttributes.objects.create(
            receiver=self.user, supplier=self.other_supplier,
            document_number='INV-007', document_date='2026-04-23',
        )
        item = DeliveryItems.objects.create(
            delivery=delivery_from_other, delivery_item=self.product,
            delivery_quantity=Decimal('1.000'), price_at_delivery=Decimal('3.00'),
        )
        item.delete()
        # Manually-added link (linked_from_delivery=False) survives even
        # though this was the only delivery from that supplier.
        self.assertTrue(ProductSupplier.objects.filter(product=self.product, supplier=self.other_supplier).exists())


class DeliveryPermissionTests(TestCase):
    """Deliveries views used to only check @login_required -- any logged-in
    employee (even a Cashier) could add/edit/delete a delivery. These pin
    down the same Cashier=view-only / Warehouse=add+change / Manager=all
    model already enforced for products."""

    def setUp(self):
        self.cashier = User.objects.create_user(username='cashier1', password='pass12345', role=User.CASHIER)
        self.warehouse = User.objects.create_user(username='warehouse1', password='pass12345', role=User.WAREHOUSE)
        self.manager = User.objects.create_user(username='manager1', password='pass12345', role=User.MANAGER)
        self.supplier = Suppliers.objects.create(name='Perm Supplier', bulstat='999999999')
        self.invoice_type, _ = DocumentType.objects.get_or_create(name='Invoice')
        self.delivery = DeliveryAttributes.objects.create(
            receiver=self.manager, supplier=self.supplier, document_type=self.invoice_type,
            document_number='INV-010', document_date='2026-04-20',
        )

    def test_cashier_can_view_but_not_add_delivery(self):
        self.client.force_login(self.cashier)
        self.assertEqual(self.client.get(reverse('deliveries_list')).status_code, 200)
        self.assertEqual(self.client.get(reverse('delivery_details', args=[self.delivery.pk])).status_code, 200)
        self.assertEqual(self.client.get(reverse('delivery_add')).status_code, 403)
        self.assertEqual(self.client.get(reverse('delivery_edit', args=[self.delivery.pk])).status_code, 403)
        self.assertEqual(self.client.get(reverse('delivery_delete', args=[self.delivery.pk])).status_code, 403)

    def test_warehouse_can_add_and_edit_but_not_delete_delivery(self):
        self.client.force_login(self.warehouse)
        self.assertEqual(self.client.get(reverse('delivery_add')).status_code, 200)
        self.assertEqual(self.client.get(reverse('delivery_edit', args=[self.delivery.pk])).status_code, 200)
        self.assertEqual(self.client.get(reverse('delivery_delete', args=[self.delivery.pk])).status_code, 403)

    def test_manager_can_do_everything(self):
        self.client.force_login(self.manager)
        self.assertEqual(self.client.get(reverse('delivery_add')).status_code, 200)
        self.assertEqual(self.client.get(reverse('delivery_edit', args=[self.delivery.pk])).status_code, 200)
        self.assertEqual(self.client.get(reverse('delivery_delete', args=[self.delivery.pk])).status_code, 200)

    def test_logged_out_user_is_redirected_to_login_not_403(self):
        response = self.client.get(reverse('delivery_add'))
        self.assertEqual(response.status_code, 302)
        self.assertIn('/accounts/login/', response.url)


class DocumentTypeCRUDTests(TestCase):
    """Document types are a short, rarely-changed reference list -- Manager
    only can add/rename entries (no shortcut link from the delivery form
    either); Warehouse/Cashier can only pick from what already exists."""

    def setUp(self):
        self.manager = User.objects.create_user(username='manager2', password='pass12345', role=User.MANAGER)
        self.warehouse = User.objects.create_user(username='warehouse2', password='pass12345', role=User.WAREHOUSE)
        self.cashier = User.objects.create_user(username='cashier2', password='pass12345', role=User.CASHIER)
        self.invoice_type, _ = DocumentType.objects.get_or_create(name='Invoice')

    def test_manager_can_list_and_create(self):
        self.client.force_login(self.manager)
        self.assertEqual(self.client.get(reverse('document_type_list')).status_code, 200)
        response = self.client.post(reverse('document_type_create'), {'name': 'Credit Note'})
        self.assertRedirects(response, reverse('document_type_list'))
        self.assertTrue(DocumentType.objects.filter(name='Credit Note').exists())

    def test_warehouse_can_view_but_not_create(self):
        self.client.force_login(self.warehouse)
        self.assertEqual(self.client.get(reverse('document_type_list')).status_code, 200)
        response = self.client.get(reverse('document_type_create'))
        self.assertEqual(response.status_code, 403)

    def test_cashier_cannot_create(self):
        self.client.force_login(self.cashier)
        response = self.client.get(reverse('document_type_create'))
        self.assertEqual(response.status_code, 403)

    def test_delivery_form_has_no_new_document_type_shortcut(self):
        # Document types are managed from their own page only -- no popup
        # shortcut cluttering the delivery form.
        self.client.force_login(self.warehouse)
        response = self.client.get(reverse('delivery_add'))
        self.assertContains(response, 'Invoice')
        self.assertNotContains(response, 'New document type')

    def test_delivery_form_uses_document_type_choices(self):
        self.client.force_login(self.warehouse)
        response = self.client.get(reverse('delivery_add'))
        self.assertContains(response, 'Invoice')


class DeliveryFormSubmissionTests(TestCase):
    """End-to-end POST tests for the Tabulator-driven items grid in
    _delivery_items_table.html -- the visible table is pure JS/Tabulator
    state, rebuilt into plain `items-<n>-<field>` hidden inputs right
    before submit (see rebuildHiddenInputs() in that template). These tests
    post that exact shape directly, standing in for what the JS produces,
    to prove the view/form/formset wiring on the other end is correct."""

    def setUp(self):
        self.warehouse = User.objects.create_user(username='warehouse3', password='pass12345', role=User.WAREHOUSE)
        self.supplier = Suppliers.objects.create(name='Submission Supplier', bulstat='333333333')
        self.product = Product.objects.create(
            internal_code='P0000009', name='Flour 1kg', delivery_price=Decimal('1.50'),
            sell_price=Decimal('2.50'), quantity=Decimal('0.000'),
        )
        self.invoice_type, _ = DocumentType.objects.get_or_create(name='Invoice')
        self.client.force_login(self.warehouse)

    def _general_info(self, **overrides):
        data = {
            'supplier': self.supplier.pk,
            'time_of_delivery': '2026-04-20 10:00:00',
            'document_type': self.invoice_type.pk,
            'document_number': 'INV-100',
            'document_date': '2026-04-20',
        }
        data.update(overrides)
        return data

    def test_creating_delivery_with_one_item_via_rebuilt_hidden_inputs(self):
        data = self._general_info()
        data.update({
            'items-TOTAL_FORMS': '1',
            'items-INITIAL_FORMS': '0',
            'items-MIN_NUM_FORMS': '0',
            'items-MAX_NUM_FORMS': '1000',
            'items-0-id': '',
            'items-0-delivery_item': self.product.pk,
            'items-0-delivery_quantity': '10.000',
            'items-0-price_at_delivery': '1.50',
            'items-0-total_price_row': '15.00',
            'items-0-DELETE': '',
        })
        response = self.client.post(reverse('delivery_add'), data)
        self.assertRedirects(response, reverse('delivery_add'))

        delivery = DeliveryAttributes.objects.get(document_number='INV-100')
        self.assertEqual(delivery.items.count(), 1)
        self.product.refresh_from_db()
        self.assertEqual(self.product.quantity, Decimal('10.000'))

    def test_creating_delivery_with_expiry_date_on_item(self):
        data = self._general_info(document_number='INV-103')
        data.update({
            'items-TOTAL_FORMS': '1',
            'items-INITIAL_FORMS': '0',
            'items-MIN_NUM_FORMS': '0',
            'items-MAX_NUM_FORMS': '1000',
            'items-0-id': '',
            'items-0-delivery_item': self.product.pk,
            'items-0-delivery_quantity': '3.000',
            'items-0-price_at_delivery': '1.50',
            'items-0-total_price_row': '4.50',
            'items-0-expiry_date': '2026-12-31',
            'items-0-DELETE': '',
        })
        response = self.client.post(reverse('delivery_add'), data)
        self.assertRedirects(response, reverse('delivery_add'))

        item = DeliveryItems.objects.get(delivery__document_number='INV-103')
        self.assertEqual(item.expiry_date.isoformat(), '2026-12-31')

    def test_editing_existing_item_quantity_applies_delta_not_full_amount(self):
        delivery = DeliveryAttributes.objects.create(
            receiver=self.warehouse, supplier=self.supplier, document_type=self.invoice_type,
            document_number='INV-101', document_date='2026-04-20',
        )
        item = DeliveryItems.objects.create(
            delivery=delivery, delivery_item=self.product,
            delivery_quantity=Decimal('5.000'), price_at_delivery=Decimal('1.50'),
        )
        self.product.refresh_from_db()
        self.assertEqual(self.product.quantity, Decimal('5.000'))

        data = self._general_info(document_number='INV-101')
        data.update({
            'receiver': self.warehouse.pk,
            'items-TOTAL_FORMS': '1',
            'items-INITIAL_FORMS': '1',
            'items-MIN_NUM_FORMS': '0',
            'items-MAX_NUM_FORMS': '1000',
            'items-0-id': item.pk,
            'items-0-delivery_item': self.product.pk,
            'items-0-delivery_quantity': '9.000',
            'items-0-price_at_delivery': '1.50',
            'items-0-total_price_row': '13.50',
            'items-0-DELETE': '',
        })
        response = self.client.post(reverse('delivery_edit', args=[delivery.pk]), data)
        self.assertRedirects(response, reverse('delivery_details', args=[delivery.pk]))

        self.product.refresh_from_db()
        # Only the +4 delta should apply (5 -> 9), not another +9 on top.
        self.assertEqual(self.product.quantity, Decimal('9.000'))

    def _edit_history_delivery(self):
        from datetime import datetime
        delivery = DeliveryAttributes.objects.create(
            receiver=self.warehouse, supplier=self.supplier, document_type=self.invoice_type,
            document_number='INV-300', document_date='2026-04-20',
            time_of_delivery=timezone.make_aware(datetime(2026, 4, 20, 10, 0)),
        )
        item = DeliveryItems.objects.create(
            delivery=delivery, delivery_item=self.product,
            delivery_quantity=Decimal('5.000'), price_at_delivery=Decimal('1.50'),
        )
        return delivery, item

    def _edit_post(self, delivery, item, qty='5.000', **header):
        data = self._general_info(**{'document_number': 'INV-300', **header})
        data.update({
            'receiver': self.warehouse.pk,
            'items-TOTAL_FORMS': '1', 'items-INITIAL_FORMS': '1',
            'items-MIN_NUM_FORMS': '0', 'items-MAX_NUM_FORMS': '1000',
            'items-0-id': item.pk, 'items-0-delivery_item': self.product.pk,
            'items-0-delivery_quantity': qty, 'items-0-price_at_delivery': '1.50',
            'items-0-total_price_row': '7.50', 'items-0-DELETE': '',
        })
        return self.client.post(reverse('delivery_edit', args=[delivery.pk]), data)

    def test_edit_records_header_and_line_changes_in_history(self):
        delivery, item = self._edit_history_delivery()
        self._edit_post(delivery, item, qty='8.000', document_number='INV-301')

        log = {(e.action, e.field_name): e for e in delivery.change_log.all()}
        header = log[(DeliveryChangeLog.ACTION_HEADER, 'document_number')]
        self.assertEqual((header.old_value, header.new_value), ('INV-300', 'INV-301'))
        self.assertEqual(header.changed_by, self.warehouse)
        line = log[(DeliveryChangeLog.ACTION_ITEM_CHANGED, 'delivery_quantity')]
        self.assertEqual((line.item_label, line.old_value, line.new_value), (str(self.product), '5', '8'))
        self.assertEqual(len(log), 2)

        details = self.client.get(reverse('delivery_details', args=[delivery.pk]))
        self.assertContains(details, reverse('delivery_history', args=[delivery.pk]))
        history = self.client.get(reverse('delivery_history', args=[delivery.pk]))
        self.assertEqual(len(history.context['changes_data']), 2)

    def test_saving_without_changes_records_nothing_and_shows_no_history_button(self):
        delivery, item = self._edit_history_delivery()
        self._edit_post(delivery, item)
        self.assertFalse(delivery.change_log.exists())
        details = self.client.get(reverse('delivery_details', args=[delivery.pk]))
        self.assertNotContains(details, reverse('delivery_history', args=[delivery.pk]))

    def test_marking_existing_item_deleted_restores_stock_and_removes_it(self):
        delivery = DeliveryAttributes.objects.create(
            receiver=self.warehouse, supplier=self.supplier, document_type=self.invoice_type,
            document_number='INV-102', document_date='2026-04-20',
        )
        other_product = Product.objects.create(
            internal_code='P0000010', name='Sugar 1kg', delivery_price=Decimal('2.00'),
            sell_price=Decimal('3.00'), quantity=Decimal('0.000'),
        )
        item = DeliveryItems.objects.create(
            delivery=delivery, delivery_item=self.product,
            delivery_quantity=Decimal('5.000'), price_at_delivery=Decimal('1.50'),
        )
        kept_item = DeliveryItems.objects.create(
            delivery=delivery, delivery_item=other_product,
            delivery_quantity=Decimal('2.000'), price_at_delivery=Decimal('2.00'),
        )

        data = self._general_info(document_number='INV-102')
        data.update({
            'receiver': self.warehouse.pk,
            'items-TOTAL_FORMS': '2',
            'items-INITIAL_FORMS': '2',
            'items-MIN_NUM_FORMS': '0',
            'items-MAX_NUM_FORMS': '1000',
            # Deleted row -- resent unchanged, just flagged DELETE=on (this
            # is what rebuildHiddenInputs() does for a removed existing row).
            'items-0-id': item.pk,
            'items-0-delivery_item': self.product.pk,
            'items-0-delivery_quantity': '5.000',
            'items-0-price_at_delivery': '1.50',
            'items-0-total_price_row': '7.50',
            'items-0-DELETE': 'on',
            # Untouched kept row.
            'items-1-id': kept_item.pk,
            'items-1-delivery_item': other_product.pk,
            'items-1-delivery_quantity': '2.000',
            'items-1-price_at_delivery': '2.00',
            'items-1-total_price_row': '4.00',
            'items-1-DELETE': '',
        })
        response = self.client.post(reverse('delivery_edit', args=[delivery.pk]), data)
        self.assertRedirects(response, reverse('delivery_details', args=[delivery.pk]))

        self.assertFalse(DeliveryItems.objects.filter(pk=item.pk).exists())
        self.product.refresh_from_db()
        self.assertEqual(self.product.quantity, Decimal('0.000'))  # 5 added, then restored
        other_product.refresh_from_db()
        self.assertEqual(other_product.quantity, Decimal('2.000'))  # untouched

        # The removed row leaves an audit trail (see DeliveryItemRemoval) --
        # attributed to whoever submitted the edit, since self.warehouse is
        # logged in for this whole test class.
        removal = DeliveryItemRemoval.objects.get(product=self.product)
        self.assertEqual(removal.delivery_quantity, Decimal('5.000'))
        self.assertEqual(removal.supplier, self.supplier)
        self.assertEqual(removal.removed_by, self.warehouse)
        # The untouched row wasn't removed -- no audit record for it.
        self.assertFalse(DeliveryItemRemoval.objects.filter(product=other_product).exists())

    def test_replacing_an_item_shows_up_in_product_history_after_removal(self):
        # The exact scenario reported live: edit an existing delivery,
        # swap one product for a different one on the same row. Once
        # DeliveryItems.delete() runs, that row is gone from the DB
        # entirely -- ProductHistoryView has nothing left to read UNLESS
        # DeliveryItemRemoval captured it first.
        delivery = DeliveryAttributes.objects.create(
            receiver=self.warehouse, supplier=self.supplier, document_type=self.invoice_type,
            document_number='INV-104', document_date='2026-04-20', time_of_delivery='2026-04-20 09:00:00',
        )
        replaced_product = self.product
        new_product = Product.objects.create(
            internal_code='P0000011', name='Replacement Product', delivery_price=Decimal('1.00'),
            sell_price=Decimal('2.00'), quantity=Decimal('0.000'),
        )
        item = DeliveryItems.objects.create(
            delivery=delivery, delivery_item=replaced_product,
            delivery_quantity=Decimal('3.000'), price_at_delivery=Decimal('1.50'),
        )

        data = self._general_info(document_number='INV-104')
        data.update({
            'receiver': self.warehouse.pk,
            'items-TOTAL_FORMS': '2',
            'items-INITIAL_FORMS': '1',
            'items-MIN_NUM_FORMS': '0',
            'items-MAX_NUM_FORMS': '1000',
            'items-0-id': item.pk,
            'items-0-delivery_item': replaced_product.pk,
            'items-0-delivery_quantity': '3.000',
            'items-0-price_at_delivery': '1.50',
            'items-0-total_price_row': '4.50',
            'items-0-DELETE': 'on',
            'items-1-id': '',
            'items-1-delivery_item': new_product.pk,
            'items-1-delivery_quantity': '1.000',
            'items-1-price_at_delivery': '1.00',
            'items-1-total_price_row': '1.00',
            'items-1-DELETE': '',
        })
        response = self.client.post(reverse('delivery_edit', args=[delivery.pk]), data)
        self.assertRedirects(response, reverse('delivery_details', args=[delivery.pk]))

        history_response = self.client.get(
            reverse('product_history', kwargs={'pk': replaced_product.pk}),
            {'start_date': '2026-04-01', 'end_date': '2026-04-30'},
        )
        removal_events = [e for e in history_response.context['events'] if e['event_type'] == 'Delivery (removed)']
        self.assertEqual(len(removal_events), 1)
        self.assertEqual(removal_events[0]['quantity_change'], Decimal('3.000'))
        self.assertEqual(removal_events[0]['cashier'], self.warehouse)

    def test_invalid_submission_with_blank_supplier_does_not_500(self):
        # Suppliers.objects.filter(pk='') raises ValueError (not a clean
        # "no match"), since '' isn't a valid int -- the re-render path that
        # resolves the posted/drafted supplier id back to a display name
        # must guard against that instead of crashing the whole request.
        data = self._general_info(supplier='', document_date='')  # blank date -> form invalid
        data.update({
            'items-TOTAL_FORMS': '0', 'items-INITIAL_FORMS': '0',
            'items-MIN_NUM_FORMS': '0', 'items-MAX_NUM_FORMS': '1000',
        })
        response = self.client.post(reverse('delivery_add'), data)
        self.assertEqual(response.status_code, 200)


class DeliveryDetailViewItemsDataTests(TestCase):
    """Delivery Details used to show a plain 5-column table. Now it's the
    same rich read-only Tabulator shape as the items grid on Add/Edit
    (VAT-exclusive price, current Sell Price/Markup %, expiry date)."""

    def setUp(self):
        self.manager = User.objects.create_user(username='manager4', password='pass12345', role=User.MANAGER)
        self.supplier = Suppliers.objects.create(name='Detail Supplier', bulstat='777777777')
        self.tax_group = TaxGroup.objects.create(name='Detail 20', rate=Decimal('20'))
        self.product = Product.objects.create(
            internal_code='DET001', name='Detail Product', delivery_price=Decimal('12.00'),
            sell_price=Decimal('20.00'), quantity=Decimal('5.000'), tax_group=self.tax_group,
        )
        self.invoice_type, _ = DocumentType.objects.get_or_create(name='Invoice')
        self.delivery = DeliveryAttributes.objects.create(
            receiver=self.manager, supplier=self.supplier, document_type=self.invoice_type,
            document_number='DET-1', document_date='2026-04-20',
        )
        DeliveryItems.objects.create(
            delivery=self.delivery, delivery_item=self.product,
            delivery_quantity=Decimal('5.000'), price_at_delivery=Decimal('12.00'),
            expiry_date='2026-12-31',
        )
        self.client.force_login(self.manager)

    def test_items_data_includes_vat_and_sell_price_breakdown(self):
        response = self.client.get(reverse('delivery_details', args=[self.delivery.pk]))
        row = response.context['delivery_items_data'][0]
        self.assertEqual(row['internal_code'], 'DET001')
        self.assertEqual(row['price_at_delivery'], 12.0)
        self.assertEqual(row['price_without_vat'], 10.0)
        self.assertEqual(row['total_price_row'], 60.0)
        self.assertEqual(row['total_without_vat'], 50.0)
        self.assertEqual(row['sell_price'], 20.0)
        self.assertEqual(row['markup_percent'], 66.7)
        self.assertEqual(row['expiry_date'], '31.12.2026')

    def test_page_shows_the_document_it_came_with(self):
        response = self.client.get(reverse('delivery_details', args=[self.delivery.pk]))
        self.assertContains(response, 'DET-1')
        self.assertContains(response, 'Invoice')
        self.assertContains(response, '20.04.2026')

    def test_items_data_without_tax_group_mirrors_with_vat_price(self):
        untaxed = Product.objects.create(
            internal_code='DET002', name='Untaxed Detail Product', delivery_price=Decimal('5.00'),
            sell_price=Decimal('8.00'), quantity=Decimal('1.000'),
        )
        DeliveryItems.objects.create(
            delivery=self.delivery, delivery_item=untaxed,
            delivery_quantity=Decimal('1.000'), price_at_delivery=Decimal('5.00'),
        )
        response = self.client.get(reverse('delivery_details', args=[self.delivery.pk]))
        row = next(r for r in response.context['delivery_items_data'] if r['internal_code'] == 'DET002')
        self.assertEqual(row['price_without_vat'], 5.0)
        self.assertEqual(row['expiry_date'], '')


class WriteOffStockAdjustmentTests(TestCase):
    """movement_type=WRITE_OFF runs the exact same DeliveryItems.save()/
    post_delete machinery as a delivery, just with the sign flipped --
    these mirror DeliveryStockAdjustmentTests but assert stock going DOWN
    (and back up on delete), not up."""

    def setUp(self):
        self.user = User.objects.create_user(username='writeoff-receiver', password='pass12345')
        self.supplier = Suppliers.objects.create(name='Write-off Supplier', bulstat='222222222')
        self.product = Product.objects.create(
            internal_code='WO0001', name='Spoiled Yogurt', delivery_price=Decimal('1.00'),
            sell_price=Decimal('2.00'), quantity=Decimal('20.000'),
        )
        self.write_off = DeliveryAttributes.objects.create(
            movement_type=DeliveryAttributes.MOVEMENT_WRITE_OFF,
            receiver=self.user, supplier=self.supplier, document_date='2026-04-20',
        )

    def test_creating_item_decreases_stock(self):
        DeliveryItems.objects.create(
            delivery=self.write_off, delivery_item=self.product,
            delivery_quantity=Decimal('5.000'), price_at_delivery=Decimal('1.00'),
        )
        self.product.refresh_from_db()
        self.assertEqual(self.product.quantity, Decimal('15.000'))

    def test_editing_quantity_applies_only_the_delta(self):
        item = DeliveryItems.objects.create(
            delivery=self.write_off, delivery_item=self.product,
            delivery_quantity=Decimal('5.000'), price_at_delivery=Decimal('1.00'),
        )
        item.delivery_quantity = Decimal('8.000')
        item.save()
        self.product.refresh_from_db()
        # 20 - 5 - (8-5) = 12, not 20 - 5 - 8.
        self.assertEqual(self.product.quantity, Decimal('12.000'))

    def test_deleting_item_restores_stock(self):
        item = DeliveryItems.objects.create(
            delivery=self.write_off, delivery_item=self.product,
            delivery_quantity=Decimal('5.000'), price_at_delivery=Decimal('1.00'),
        )
        self.product.refresh_from_db()
        self.assertEqual(self.product.quantity, Decimal('15.000'))
        item.delete()
        self.product.refresh_from_db()
        self.assertEqual(self.product.quantity, Decimal('20.000'))

    def test_negative_stock_is_allowed(self):
        # Business rule (CLAUDE.md): negative stock is intentional, a
        # signal to the manager, not something write-off validation blocks.
        DeliveryItems.objects.create(
            delivery=self.write_off, delivery_item=self.product,
            delivery_quantity=Decimal('50.000'), price_at_delivery=Decimal('1.00'),
        )
        self.product.refresh_from_db()
        self.assertEqual(self.product.quantity, Decimal('-30.000'))


class WriteOffDocumentNumberTests(TestCase):
    """document_number is optional on a write-off -- if left blank,
    DeliveryAttributes.save() auto-generates an internal one so several
    same-day write-offs to the same supplier can still be told apart."""

    def setUp(self):
        self.user = User.objects.create_user(username='writeoff-receiver2', password='pass12345')
        self.supplier = Suppliers.objects.create(name='Auto Number Supplier', bulstat='444444444')

    def test_blank_document_number_is_auto_generated(self):
        write_off = DeliveryAttributes.objects.create(
            movement_type=DeliveryAttributes.MOVEMENT_WRITE_OFF,
            receiver=self.user, supplier=self.supplier, document_date='2026-04-20',
        )
        self.assertEqual(write_off.document_number, 'WO-20260420-001')

    def test_second_same_day_write_off_gets_next_sequence_number(self):
        DeliveryAttributes.objects.create(
            movement_type=DeliveryAttributes.MOVEMENT_WRITE_OFF,
            receiver=self.user, supplier=self.supplier, document_date='2026-04-20',
        )
        second = DeliveryAttributes.objects.create(
            movement_type=DeliveryAttributes.MOVEMENT_WRITE_OFF,
            receiver=self.user, supplier=self.supplier, document_date='2026-04-20',
        )
        self.assertEqual(second.document_number, 'WO-20260420-002')

    def test_explicit_document_number_is_not_overwritten(self):
        write_off = DeliveryAttributes.objects.create(
            movement_type=DeliveryAttributes.MOVEMENT_WRITE_OFF,
            receiver=self.user, supplier=self.supplier, document_date='2026-04-20',
            document_number='CUSTOM-1',
        )
        self.assertEqual(write_off.document_number, 'CUSTOM-1')

    def test_ordinary_delivery_document_number_stays_blank_if_not_given(self):
        # Auto-numbering is a write-off/scrap convenience only -- a real
        # delivery always has an actual supplier invoice/delivery-note
        # number, so nothing should be invented for it.
        invoice_type, _ = DocumentType.objects.get_or_create(name='Invoice')
        delivery = DeliveryAttributes.objects.create(
            receiver=self.user, supplier=self.supplier, document_type=invoice_type,
            document_date='2026-04-20',
        )
        self.assertIsNone(delivery.document_number)


class WriteOffViewTests(TestCase):
    """End-to-end coverage for the write-off add screen -- same permission
    model as deliveries (Warehouse: add/change, Cashier: view-only), reuses
    DeliveryItemFormSet untouched, and redirects straight to the new
    record's details page (there's no write-off-specific list screen)."""

    def setUp(self):
        self.warehouse = User.objects.create_user(username='wo-warehouse', password='pass12345', role=User.WAREHOUSE)
        self.cashier = User.objects.create_user(username='wo-cashier', password='pass12345', role=User.CASHIER)
        self.supplier = Suppliers.objects.create(name='WO View Supplier', bulstat='888888888')
        self.product = Product.objects.create(
            internal_code='WOV001', name='Expired Milk', delivery_price=Decimal('1.20'),
            sell_price=Decimal('2.00'), quantity=Decimal('10.000'),
        )

    def test_write_off_add_page_loads_for_warehouse(self):
        self.client.force_login(self.warehouse)
        response = self.client.get(reverse('writeoff_add'))
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, 'deliveries/delivery_add.html')

    def test_cashier_cannot_add_write_off(self):
        self.client.force_login(self.cashier)
        response = self.client.get(reverse('writeoff_add'))
        self.assertEqual(response.status_code, 403)

    def test_creating_write_off_via_rebuilt_hidden_inputs(self):
        self.client.force_login(self.warehouse)
        data = {
            'supplier': self.supplier.pk,
            'time_of_delivery': '2026-04-20 10:00:00',
            'document_number': '',
            'document_date': '2026-04-20',
            'items-TOTAL_FORMS': '1',
            'items-INITIAL_FORMS': '0',
            'items-MIN_NUM_FORMS': '0',
            'items-MAX_NUM_FORMS': '1000',
            'items-0-id': '',
            'items-0-delivery_item': self.product.pk,
            'items-0-delivery_quantity': '3.000',
            'items-0-price_at_delivery': '1.20',
            'items-0-total_price_row': '3.60',
            'items-0-DELETE': '',
        }
        response = self.client.post(reverse('writeoff_add'), data)
        write_off = DeliveryAttributes.objects.get(movement_type=DeliveryAttributes.MOVEMENT_WRITE_OFF)
        self.assertRedirects(response, reverse('delivery_details', args=[write_off.pk]))

        self.assertEqual(write_off.document_number, 'WO-20260420-001')
        self.assertIsNone(write_off.document_type)
        self.product.refresh_from_db()
        self.assertEqual(self.product.quantity, Decimal('7.000'))


class ScrapStockAdjustmentTests(TestCase):
    """movement_type=SCRAP decreases stock same as WRITE_OFF -- covered by
    DeliveryAttributes.OUTGOING_MOVEMENT_TYPES rather than a one-off check,
    these pin that down directly for SCRAP specifically."""

    def setUp(self):
        self.user = User.objects.create_user(username='scrap-receiver', password='pass12345')
        self.product = Product.objects.create(
            internal_code='SCR0001', name='Expired Cheese', delivery_price=Decimal('4.00'),
            sell_price=Decimal('6.00'), quantity=Decimal('10.000'),
        )
        self.scrap = DeliveryAttributes.objects.create(
            movement_type=DeliveryAttributes.MOVEMENT_SCRAP,
            receiver=self.user, document_date='2026-04-20',
        )

    def test_scrap_has_no_supplier(self):
        self.assertIsNone(self.scrap.supplier)

    def test_creating_item_decreases_stock(self):
        DeliveryItems.objects.create(
            delivery=self.scrap, delivery_item=self.product,
            delivery_quantity=Decimal('3.000'), price_at_delivery=Decimal('4.00'),
        )
        self.product.refresh_from_db()
        self.assertEqual(self.product.quantity, Decimal('7.000'))

    def test_deleting_item_restores_stock(self):
        item = DeliveryItems.objects.create(
            delivery=self.scrap, delivery_item=self.product,
            delivery_quantity=Decimal('3.000'), price_at_delivery=Decimal('4.00'),
        )
        item.delete()
        self.product.refresh_from_db()
        self.assertEqual(self.product.quantity, Decimal('10.000'))

    def test_document_number_auto_generated_with_scrap_prefix(self):
        self.assertEqual(self.scrap.document_number, 'SCRAP-20260420-001')


class ScrapBatchTraceabilityTests(TestCase):
    """Scrap variant 1 (pick an existing delivered batch) stamps
    `source_item` back at the original DELIVERY row; variant 2 (free entry)
    leaves it blank -- both must coexist on the same scrap."""

    def setUp(self):
        self.user = User.objects.create_user(username='scrap-receiver2', password='pass12345')
        self.supplier = Suppliers.objects.create(name='Batch Supplier', bulstat='999999991')
        self.invoice_type, _ = DocumentType.objects.get_or_create(name='Invoice')
        self.product = Product.objects.create(
            internal_code='SCR0002', name='Yoghurt Batch', delivery_price=Decimal('2.00'),
            sell_price=Decimal('3.00'), quantity=Decimal('0.000'),
        )
        self.delivery = DeliveryAttributes.objects.create(
            receiver=self.user, supplier=self.supplier, document_type=self.invoice_type,
            document_number='INV-BATCH-1', document_date='2026-04-01',
        )
        self.batch_item = DeliveryItems.objects.create(
            delivery=self.delivery, delivery_item=self.product,
            delivery_quantity=Decimal('10.000'), price_at_delivery=Decimal('2.00'),
            expiry_date='2026-05-01',
        )
        self.reason, _ = ScrapReason.objects.get_or_create(name='Expired')
        self.scrap = DeliveryAttributes.objects.create(
            movement_type=DeliveryAttributes.MOVEMENT_SCRAP,
            receiver=self.user, document_date='2026-05-02',
        )

    def test_variant_1_links_back_to_source_batch(self):
        scrap_item = DeliveryItems.objects.create(
            delivery=self.scrap, delivery_item=self.product,
            delivery_quantity=Decimal('4.000'), price_at_delivery=Decimal('2.00'),
            expiry_date=self.batch_item.expiry_date, source_item=self.batch_item,
            scrap_reason=self.reason,
        )
        self.assertEqual(scrap_item.source_item_id, self.batch_item.pk)
        self.assertIn(scrap_item, self.batch_item.scrapped_as.all())

    def test_variant_2_free_entry_has_no_source_item(self):
        scrap_item = DeliveryItems.objects.create(
            delivery=self.scrap, delivery_item=self.product,
            delivery_quantity=Decimal('1.000'), price_at_delivery=Decimal('2.00'),
            scrap_reason=self.reason,
        )
        self.assertIsNone(scrap_item.source_item)

    def test_deleting_source_delivery_item_does_not_delete_scrap_history(self):
        scrap_item = DeliveryItems.objects.create(
            delivery=self.scrap, delivery_item=self.product,
            delivery_quantity=Decimal('4.000'), price_at_delivery=Decimal('2.00'),
            source_item=self.batch_item,
        )
        self.batch_item.delete()
        scrap_item.refresh_from_db()
        self.assertIsNone(scrap_item.source_item)


class ScrapReasonCRUDTests(TestCase):
    def setUp(self):
        self.manager = User.objects.create_user(username='scrap-manager', password='pass12345', role=User.MANAGER)
        self.warehouse = User.objects.create_user(username='scrap-warehouse', password='pass12345', role=User.WAREHOUSE)

    def test_manager_can_list_and_create(self):
        self.client.force_login(self.manager)
        self.assertEqual(self.client.get(reverse('scrap_reason_list')).status_code, 200)
        response = self.client.post(reverse('scrap_reason_create'), {'name': 'Damaged'})
        self.assertTrue(ScrapReason.objects.filter(name='Damaged').exists())
        self.assertRedirects(response, reverse('scrap_reason_list'))

    def test_warehouse_can_view_but_not_create(self):
        self.client.force_login(self.warehouse)
        self.assertEqual(self.client.get(reverse('scrap_reason_list')).status_code, 200)
        response = self.client.post(reverse('scrap_reason_create'), {'name': 'Damaged'})
        self.assertEqual(response.status_code, 403)


class BatchSearchViewTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='batch-search-user', password='pass12345')
        self.client.force_login(self.user)
        self.supplier = Suppliers.objects.create(name='Batch Search Supplier', bulstat='999999992')
        self.invoice_type, _ = DocumentType.objects.get_or_create(name='Invoice')
        self.product = Product.objects.create(
            internal_code='BS0001', name='Yogurt', delivery_price=Decimal('1.00'),
            sell_price=Decimal('2.00'), quantity=Decimal('5.000'),
        )
        self.delivery = DeliveryAttributes.objects.create(
            receiver=self.user, supplier=self.supplier, document_type=self.invoice_type,
            document_number='INV-BS-1', document_date='2026-04-01',
        )
        self.with_expiry = DeliveryItems.objects.create(
            delivery=self.delivery, delivery_item=self.product,
            delivery_quantity=Decimal('5.000'), price_at_delivery=Decimal('1.00'),
            expiry_date='2026-05-01',
        )
        self.without_expiry = DeliveryItems.objects.create(
            delivery=self.delivery, delivery_item=self.product,
            delivery_quantity=Decimal('2.000'), price_at_delivery=Decimal('1.00'),
        )

    def test_only_items_with_expiry_date_are_returned(self):
        response = self.client.get(reverse('batch_search'))
        ids = [r['id'] for r in response.json()['results']]
        self.assertIn(self.with_expiry.pk, ids)
        self.assertNotIn(self.without_expiry.pk, ids)

    def test_write_off_and_scrap_batches_are_excluded(self):
        write_off = DeliveryAttributes.objects.create(
            movement_type=DeliveryAttributes.MOVEMENT_WRITE_OFF,
            receiver=self.user, supplier=self.supplier, document_date='2026-04-20',
        )
        excluded = DeliveryItems.objects.create(
            delivery=write_off, delivery_item=self.product,
            delivery_quantity=Decimal('1.000'), price_at_delivery=Decimal('1.00'),
            expiry_date='2026-06-01',
        )
        response = self.client.get(reverse('batch_search'))
        ids = [r['id'] for r in response.json()['results']]
        self.assertNotIn(excluded.pk, ids)


class ScrapViewTests(TestCase):
    """End-to-end coverage for the scrap add screen, both entry variants."""

    def setUp(self):
        self.warehouse = User.objects.create_user(username='scrap-view-warehouse', password='pass12345', role=User.WAREHOUSE)
        self.cashier = User.objects.create_user(username='scrap-view-cashier', password='pass12345', role=User.CASHIER)
        self.supplier = Suppliers.objects.create(name='Scrap View Supplier', bulstat='999999993')
        self.invoice_type, _ = DocumentType.objects.get_or_create(name='Invoice')
        self.product = Product.objects.create(
            internal_code='SCV001', name='Old Yogurt', delivery_price=Decimal('1.50'),
            sell_price=Decimal('2.50'), quantity=Decimal('10.000'),
        )
        self.reason, _ = ScrapReason.objects.get_or_create(name='Expired')

    def test_scrap_add_page_loads_for_warehouse(self):
        self.client.force_login(self.warehouse)
        response = self.client.get(reverse('scrap_add'))
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, 'deliveries/delivery_add.html')

    def test_cashier_cannot_add_scrap(self):
        self.client.force_login(self.cashier)
        response = self.client.get(reverse('scrap_add'))
        self.assertEqual(response.status_code, 403)

    def test_creating_scrap_with_batch_reference_and_reason(self):
        self.client.force_login(self.warehouse)
        delivery = DeliveryAttributes.objects.create(
            receiver=self.warehouse, supplier=self.supplier, document_type=self.invoice_type,
            document_number='INV-SCV-1', document_date='2026-04-01',
        )
        batch_item = DeliveryItems.objects.create(
            delivery=delivery, delivery_item=self.product,
            delivery_quantity=Decimal('10.000'), price_at_delivery=Decimal('1.50'),
            expiry_date='2026-05-01',
        )
        data = {
            'receiver': self.warehouse.pk,
            'time_of_delivery': '2026-05-02 10:00:00',
            'document_number': '',
            'document_date': '2026-05-02',
            'items-TOTAL_FORMS': '1',
            'items-INITIAL_FORMS': '0',
            'items-MIN_NUM_FORMS': '0',
            'items-MAX_NUM_FORMS': '1000',
            'items-0-id': '',
            'items-0-delivery_item': self.product.pk,
            'items-0-delivery_quantity': '4.000',
            'items-0-price_at_delivery': '1.50',
            'items-0-total_price_row': '6.00',
            'items-0-source_item': batch_item.pk,
            'items-0-scrap_reason': self.reason.pk,
            'items-0-DELETE': '',
        }
        response = self.client.post(reverse('scrap_add'), data)
        scrap = DeliveryAttributes.objects.get(movement_type=DeliveryAttributes.MOVEMENT_SCRAP)
        self.assertRedirects(response, reverse('delivery_details', args=[scrap.pk]))

        scrap_item = scrap.items.get()
        self.assertEqual(scrap_item.source_item_id, batch_item.pk)
        self.assertEqual(scrap_item.scrap_reason_id, self.reason.pk)
        self.assertIsNone(scrap.supplier)
        self.assertEqual(scrap.document_number, 'SCRAP-20260502-001')
        self.product.refresh_from_db()
        # setUp starts the product at 10.000; the batch delivery created in
        # this test adds another +10.000, then scrapping 4.000 subtracts it.
        self.assertEqual(self.product.quantity, Decimal('16.000'))

    def test_creating_scrap_free_entry_without_batch_reference(self):
        self.client.force_login(self.warehouse)
        data = {
            'receiver': self.warehouse.pk,
            'time_of_delivery': '2026-05-02 10:00:00',
            'document_number': '',
            'document_date': '2026-05-02',
            'items-TOTAL_FORMS': '1',
            'items-INITIAL_FORMS': '0',
            'items-MIN_NUM_FORMS': '0',
            'items-MAX_NUM_FORMS': '1000',
            'items-0-id': '',
            'items-0-delivery_item': self.product.pk,
            'items-0-delivery_quantity': '2.000',
            'items-0-price_at_delivery': '1.50',
            'items-0-total_price_row': '3.00',
            'items-0-source_item': '',
            'items-0-scrap_reason': self.reason.pk,
            'items-0-DELETE': '',
        }
        response = self.client.post(reverse('scrap_add'), data)
        scrap = DeliveryAttributes.objects.get(movement_type=DeliveryAttributes.MOVEMENT_SCRAP)
        self.assertRedirects(response, reverse('delivery_details', args=[scrap.pk]))

        scrap_item = scrap.items.get()
        self.assertIsNone(scrap_item.source_item)
        self.product.refresh_from_db()
        self.assertEqual(self.product.quantity, Decimal('8.000'))


def _build_import_xlsx(rows, extra_headers=()):
    """rows: list of tuples matching excel_import.COLUMN_HEADERS order
    (followed by one cell per `extra_headers` entry, e.g. attribute columns)."""
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(['Code', 'Name', 'Unit Type', 'Quantity', 'Category', 'Subcategory', 'Delivery Price',
               'Sell Price', 'Main Supplier', 'Barcode 1', 'Barcode 2', 'Barcode 3'] + list(extra_headers))
    for row in rows:
        ws.append(row)
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf


class ExcelImportParsingTests(TestCase):
    """Unit tests for excel_import.parse_delivery_import -- pure parsing/
    matching, no view/formset/database-write involved."""

    def setUp(self):
        self.product = Product.objects.create(
            internal_code='EXIST01', name='Existing Import Product',
            delivery_price=Decimal('1.00'), sell_price=Decimal('2.00'), quantity=Decimal('5.000'),
        )
        Barcode.objects.create(product=self.product, code='9990001112223', position=1)
        self.category = Category.objects.create(name='Import Top Category')
        self.subcategory = Category.objects.create(name='Import Sub Category', parent=self.category)
        self.supplier = Suppliers.objects.create(name='Import Test Supplier', bulstat='444555666')

    def test_code_match_with_positive_quantity_delivers(self):
        buf = _build_import_xlsx([('EXIST01', self.product.name, '', 3, '', '', '', '', '', '', '', '')])
        result = parse_delivery_import(buf)
        self.assertEqual(result['errors'], [])
        self.assertEqual(len(result['rows']), 1)
        row = result['rows'][0]
        self.assertFalse(row['is_new'])
        self.assertEqual(row['product_id'], self.product.pk)
        self.assertEqual(row['quantity'], 3.0)
        # Empty price cells -> None, the grid keeps the catalog prices.
        self.assertIsNone(row['delivery_price'])
        self.assertIsNone(row['sell_price'])

    def test_code_match_carries_the_file_prices(self):
        # Regression (2026-11-22): new prices in the file for an existing
        # product were dropped and the old catalog prices used instead.
        buf = _build_import_xlsx([('EXIST01', self.product.name, '', 3, '', '', '1.35', '2.60', '', '', '', '')])
        result = parse_delivery_import(buf)
        row = result['rows'][0]
        self.assertFalse(row['is_new'])
        self.assertEqual(row['delivery_price'], 1.35)
        self.assertEqual(row['sell_price'], 2.6)
        # Parsing alone never edits the catalog.
        self.product.refresh_from_db()
        self.assertEqual(self.product.sell_price, Decimal('2.00'))

    def test_barcode_match_with_zero_quantity_is_skipped(self):
        buf = _build_import_xlsx([('', 'Whatever Name', '', 0, '', '', '', '', '', '9990001112223', '', '')])
        result = parse_delivery_import(buf)
        self.assertEqual(result['rows'], [])
        self.assertEqual(len(result['skipped']), 1)
        self.assertIn(self.product.name, result['skipped'][0])

    def test_new_product_resolves_category_subcategory_and_supplier(self):
        buf = _build_import_xlsx([(
            '', 'Brand New Import Item', '', 4, self.category.name, self.subcategory.name,
            '1.20', '2.40', self.supplier.name, '', '', '',
        )])
        result = parse_delivery_import(buf)
        self.assertEqual(result['errors'], [])
        row = result['rows'][0]
        self.assertTrue(row['is_new'])
        self.assertEqual(row['category_id'], self.subcategory.pk)
        self.assertEqual(row['supplier_id'], self.supplier.pk)
        self.assertEqual(row['delivery_price'], 1.2)
        self.assertEqual(row['sell_price'], 2.4)
        self.assertTrue(row['internal_code'])

    def test_new_product_flags_fuzzy_name_duplicate(self):
        # Reordered words -- same trigram-similarity idea already used
        # elsewhere in the app (category/supplier search).
        buf = _build_import_xlsx([('', 'Import Product Existing', '', 1, '', '', '', '', '', '', '', '')])
        result = parse_delivery_import(buf)
        row = result['rows'][0]
        self.assertTrue(row['is_new'])
        self.assertIsNotNone(row['duplicate_candidate'])
        self.assertEqual(row['duplicate_candidate']['id'], self.product.pk)

    def test_unmatched_category_and_supplier_are_left_blank(self):
        buf = _build_import_xlsx([(
            '', 'Totally Unrelated New Product Zzz', '', 1, 'Nonexistent Category Xyz', '',
            '', '', 'Nonexistent Supplier Xyz', '', '', '',
        )])
        result = parse_delivery_import(buf)
        row = result['rows'][0]
        self.assertIsNone(row['category_id'])
        self.assertIsNone(row['supplier_id'])

    def test_missing_name_is_an_error_not_a_row(self):
        buf = _build_import_xlsx([('', '', '', 1, '', '', '', '', '', '', '', '')])
        result = parse_delivery_import(buf)
        self.assertEqual(result['rows'], [])
        self.assertEqual(len(result['errors']), 1)

    def test_blank_rows_are_silently_ignored(self):
        buf = _build_import_xlsx([tuple([None] * 12)])
        result = parse_delivery_import(buf)
        self.assertEqual(result['rows'], [])
        self.assertEqual(result['errors'], [])

    def test_new_product_unit_type_kg_is_recognised(self):
        # Bulgarian spelling accepted too, case-insensitive.
        buf = _build_import_xlsx([('', 'Weight Sold Import Item', 'КГ', 2, '', '', '', '', '', '', '', '')])
        result = parse_delivery_import(buf)
        row = result['rows'][0]
        self.assertEqual(row['unit_type'], Product.WEIGHT)

    def test_new_product_unit_type_defaults_to_piece_when_blank(self):
        buf = _build_import_xlsx([('', 'Piece Sold Import Item', '', 2, '', '', '', '', '', '', '', '')])
        result = parse_delivery_import(buf)
        row = result['rows'][0]
        self.assertEqual(row['unit_type'], Product.PIECE)

    # Layer 2 (AI-assisted matching for the ambiguous middle band) tests.
    # 'Imported Existing Goods' vs self.product's name ('Existing Import
    # Product') sits at ~0.455 trigram similarity -- confirmed via a direct
    # `SELECT similarity(...)` against this same Postgres instance, squarely
    # between SIMILARITY_LOW (0.30) and SIMILARITY_HIGH (0.55): too similar
    # to ignore outright, not similar enough for Layer 1 alone to accept.

    @override_settings(ANTHROPIC_API_KEY='')
    def test_ambiguous_match_without_ai_key_defaults_to_no_match(self):
        buf = _build_import_xlsx([('', 'Imported Existing Goods', '', 1, '', '', '', '', '', '', '', '')])
        result = parse_delivery_import(buf)
        row = result['rows'][0]
        # Layer 1 on its own is conservative -- an ambiguous pair with no
        # Layer 2 available to weigh in resolves to "not a match", same as
        # if similarity had been below SIMILARITY_LOW entirely.
        self.assertIsNone(row['duplicate_candidate'])

    @override_settings(ANTHROPIC_API_KEY='fake-key-for-test')
    @patch('STORA.deliveries.excel_import._ai_judge_ambiguous_matches')
    def test_ambiguous_match_with_ai_key_accepts_when_ai_confirms(self, mock_judge):
        mock_judge.return_value = {(2, '_duplicate'): True}
        buf = _build_import_xlsx([('', 'Imported Existing Goods', '', 1, '', '', '', '', '', '', '', '')])
        result = parse_delivery_import(buf)
        row = result['rows'][0]
        self.assertIsNotNone(row['duplicate_candidate'])
        self.assertEqual(row['duplicate_candidate']['id'], self.product.pk)

    @override_settings(ANTHROPIC_API_KEY='fake-key-for-test')
    @patch('STORA.deliveries.excel_import._ai_judge_ambiguous_matches')
    def test_ambiguous_match_with_ai_key_rejects_when_ai_denies(self, mock_judge):
        mock_judge.return_value = {(2, '_duplicate'): False}
        buf = _build_import_xlsx([('', 'Imported Existing Goods', '', 1, '', '', '', '', '', '', '', '')])
        result = parse_delivery_import(buf)
        row = result['rows'][0]
        self.assertIsNone(row['duplicate_candidate'])

    @override_settings(ANTHROPIC_API_KEY='fake-key-for-test')
    def test_ai_judge_batches_every_ambiguous_pair_into_one_call(self):
        # Two separate rows, each with one ambiguous field (category on the
        # first, supplier on the second) -- both must be judged, but in a
        # single API round trip, not one call per row/field.
        from STORA.deliveries.excel_import import _ai_judge_ambiguous_matches

        text_block = SimpleNamespace(type='text', text='[true, false]')
        mock_response = SimpleNamespace(content=[text_block])
        with patch('STORA.deliveries.excel_import.anthropic.Anthropic') as mock_anthropic_cls:
            mock_client = mock_anthropic_cls.return_value
            mock_client.messages.create.return_value = mock_response

            buf = _build_import_xlsx([
                ('', 'New Item One', '', 1, 'Category of Imported Goods', '', '', '', '', '', '', ''),
                ('', 'New Item Two', '', 1, '', '', '', '', 'Imports Testing Supply', '', '', ''),
            ])
            result = parse_delivery_import(buf)

        mock_client.messages.create.assert_called_once()
        prompt = mock_client.messages.create.call_args.kwargs['messages'][0]['content']
        self.assertIn('Category of Imported Goods', prompt)
        self.assertIn('Imports Testing Supply', prompt)

        row1, row2 = result['rows']
        # First pending item (category, index 0 in the batch) -> True.
        self.assertEqual(row1['category_id'], self.category.pk)
        # Second pending item (supplier, index 1) -> False.
        self.assertIsNone(row2['supplier_id'])

    @override_settings(ANTHROPIC_API_KEY='fake-key-for-test')
    def test_ai_judge_failure_degrades_to_no_match_without_crashing(self):
        with patch('STORA.deliveries.excel_import.anthropic.Anthropic') as mock_anthropic_cls:
            mock_anthropic_cls.return_value.messages.create.side_effect = RuntimeError('network boom')
            buf = _build_import_xlsx([('', 'Imported Existing Goods', '', 1, '', '', '', '', '', '', '', '')])
            result = parse_delivery_import(buf)
        row = result['rows'][0]
        self.assertIsNone(row['duplicate_candidate'])


class ExcelImportAttributeTests(TestCase):
    """Attribute columns (one per shop-defined ProductAttribute, after the
    fixed 12) -- matched by header text, only ever applied to NEW products."""

    def setUp(self):
        self.brand = ProductAttribute.objects.create(name='Brand')
        self.color = ProductAttribute.objects.create(name='Color', choices=['Red', 'Blue'])
        self.size = ProductAttribute.objects.create(name='Size')
        self.existing = Product.objects.create(
            internal_code='ATTREX1', name='Attribute Existing Product',
            delivery_price=Decimal('1.00'), sell_price=Decimal('2.00'), quantity=Decimal('1.000'),
        )

    def _row(self, name, *extra, code=''):
        return (code, name, '', 1, '', '', '', '', '', '', '', '') + extra

    def test_new_product_reads_attribute_columns_by_header(self):
        buf = _build_import_xlsx([self._row('Attr Item One', 'Nike', 'blue', 42.0)],
                                 extra_headers=['brand', 'COLOR', 'Size'])
        result = parse_delivery_import(buf)
        self.assertEqual(result['errors'], [])
        # case-insensitive header match, choice stored in its canonical
        # spelling, whole-number float written without the ".0"
        self.assertEqual(result['rows'][0]['attributes'], {
            str(self.brand.pk): 'Nike', str(self.color.pk): 'Blue', str(self.size.pk): '42',
        })

    def test_blank_attribute_cells_are_omitted(self):
        buf = _build_import_xlsx([self._row('Attr Item Two', 'Nike', None, '')],
                                 extra_headers=['Brand', 'Color', 'Size'])
        result = parse_delivery_import(buf)
        self.assertEqual(result['rows'][0]['attributes'], {str(self.brand.pk): 'Nike'})

    def test_value_outside_choices_is_dropped_with_a_warning(self):
        buf = _build_import_xlsx([self._row('Attr Item Three', 'Green')], extra_headers=['Color'])
        result = parse_delivery_import(buf)
        self.assertEqual(result['rows'][0]['attributes'], {})
        self.assertEqual(len(result['errors']), 1)
        self.assertIn('Green', result['errors'][0])
        self.assertIn('Color', result['errors'][0])

    def test_unknown_extra_header_is_ignored(self):
        buf = _build_import_xlsx([self._row('Attr Item Four', 'whatever', 'Nike')],
                                 extra_headers=['Not An Attribute', 'Brand'])
        result = parse_delivery_import(buf)
        self.assertEqual(result['errors'], [])
        self.assertEqual(result['rows'][0]['attributes'], {str(self.brand.pk): 'Nike'})

    def test_existing_product_match_never_gets_attributes(self):
        buf = _build_import_xlsx([self._row(self.existing.name, 'Nike', code='ATTREX1')], extra_headers=['Brand'])
        result = parse_delivery_import(buf)
        row = result['rows'][0]
        self.assertFalse(row['is_new'])
        self.assertNotIn('attributes', row)


class ExcelImportDuplicateWithinFileTests(TestCase):
    """Name and barcode are UNIQUE on the catalog -- two NEW rows in one
    file sharing either are caught at parse time (per row), not left to
    blow up the whole delivery at Save."""

    def _row(self, name, barcode='', qty=1):
        return ('', name, '', qty, '', '', '', '', '', barcode, '', '')

    def test_second_row_with_same_name_is_skipped_with_a_warning(self):
        buf = _build_import_xlsx([
            self._row('Twin Product', '1110000000001'),
            self._row('Other Product', '1110000000002'),
            self._row('twin product ', '1110000000003'),  # case/space-insensitive
        ])
        with translation.override('en'):
            result = parse_delivery_import(buf)
        self.assertEqual([r['name'] for r in result['rows']], ['Twin Product', 'Other Product'])
        self.assertEqual(len(result['errors']), 1)
        self.assertIn('Row 4', result['errors'][0])
        self.assertIn('row 2', result['errors'][0])

    def test_second_row_with_same_barcode_is_skipped_with_a_warning(self):
        buf = _build_import_xlsx([
            self._row('First Barcode Product', '2220000000001'),
            self._row('Second Barcode Product', '2220000000001'),
        ])
        result = parse_delivery_import(buf)
        self.assertEqual([r['name'] for r in result['rows']], ['First Barcode Product'])
        self.assertEqual(len(result['errors']), 1)
        self.assertIn('2220000000001', result['errors'][0])

    def test_same_existing_product_twice_is_not_treated_as_a_clash(self):
        # Two rows that both MATCH an existing product just add up -- the
        # uniqueness guard is only about NEW products.
        existing = Product.objects.create(
            internal_code='DUPEX001', name='Existing For Dup', delivery_price=Decimal('1.00'),
            sell_price=Decimal('2.00'), quantity=Decimal('1.000'),
        )
        buf = _build_import_xlsx([
            ('DUPEX001', existing.name, '', 1, '', '', '', '', '', '', '', ''),
            ('DUPEX001', existing.name, '', 2, '', '', '', '', '', '', '', ''),
        ])
        result = parse_delivery_import(buf)
        self.assertEqual(result['errors'], [])
        self.assertEqual(len(result['rows']), 2)


class ExcelImportVatGroupTests(TestCase):
    """VAT Group column (found by header text, after the fixed 12) -- blank
    or unknown falls back to the shop default "Б", only for NEW products."""

    def setUp(self):
        self.default_group, _created = TaxGroup.objects.get_or_create(name='Б', defaults={'rate': Decimal('20.00')})
        self.reduced_group = TaxGroup.objects.create(name='Г', rate=Decimal('9.00'))
        self.existing = Product.objects.create(
            internal_code='VATEX001', name='Vat Existing Product', delivery_price=Decimal('1.00'),
            sell_price=Decimal('2.00'), quantity=Decimal('1.000'),
        )

    def _row(self, name, vat='', code=''):
        return (code, name, '', 1, '', '', '', '', '', '', '', '', vat)

    def _parse(self, rows, headers=('VAT Group',)):
        return parse_delivery_import(_build_import_xlsx(rows, extra_headers=headers))

    def test_group_matched_by_name_case_insensitively(self):
        result = self._parse([self._row('Vat Item One', 'г')])
        self.assertEqual(result['errors'], [])
        self.assertEqual(result['rows'][0]['tax_group_id'], self.reduced_group.pk)
        self.assertEqual(result['rows'][0]['tax_rate'], 9.0)

    def test_group_matched_by_rate(self):
        for text in ('9', '9%', '9,0'):
            result = self._parse([self._row('Vat Item Rate', text)])
            self.assertEqual(result['rows'][0]['tax_group_id'], self.reduced_group.pk, text)

    def test_blank_cell_gets_the_default_group(self):
        result = self._parse([self._row('Vat Item Blank', '')])
        self.assertEqual(result['errors'], [])
        self.assertEqual(result['rows'][0]['tax_group_id'], self.default_group.pk)
        self.assertEqual(result['rows'][0]['tax_rate'], 20.0)

    def test_unknown_value_falls_back_to_default_with_a_warning(self):
        result = self._parse([self._row('Vat Item Unknown', 'Zzz')])
        self.assertEqual(result['rows'][0]['tax_group_id'], self.default_group.pk)
        self.assertEqual(len(result['errors']), 1)
        self.assertIn('Zzz', result['errors'][0])

    def test_file_without_the_column_still_gets_the_default(self):
        buf = _build_import_xlsx([('', 'Vat Item No Column', '', 1, '', '', '', '', '', '', '', '')])
        result = parse_delivery_import(buf)
        self.assertEqual(result['errors'], [])
        self.assertEqual(result['rows'][0]['tax_group_id'], self.default_group.pk)

    def test_column_found_by_header_even_after_attribute_columns(self):
        # An older file: attribute columns right after the fixed 12, VAT
        # Group somewhere later -- found by its header, not its position.
        ProductAttribute.objects.create(name='Brand')
        buf = _build_import_xlsx(
            [('', 'Vat Item Moved', '', 1, '', '', '', '', '', '', '', '', 'Nike', 'Г')],
            extra_headers=['Brand', 'ДДС група'],
        )
        result = parse_delivery_import(buf)
        self.assertEqual(result['rows'][0]['tax_group_id'], self.reduced_group.pk)

    def test_existing_product_row_is_untouched(self):
        result = self._parse([self._row(self.existing.name, 'Г', code='VATEX001')])
        row = result['rows'][0]
        self.assertFalse(row['is_new'])
        self.assertNotIn('tax_group_id', row)


class ExcelImportViewTests(TestCase):
    def setUp(self):
        self.warehouse = User.objects.create_user(username='wh_import', password='pass12345', role=User.WAREHOUSE)
        self.cashier = User.objects.create_user(username='cash_import', password='pass12345', role=User.CASHIER)
        self.product = Product.objects.create(
            internal_code='VIEWIMP1', name='View Import Product',
            delivery_price=Decimal('1.00'), sell_price=Decimal('2.00'), quantity=Decimal('0.000'),
        )

    def test_template_download_requires_permission(self):
        self.client.force_login(self.cashier)
        response = self.client.get(reverse('delivery_import_template'))
        self.assertEqual(response.status_code, 403)

    def test_template_download_returns_correct_headers(self):
        self.client.force_login(self.warehouse)
        response = self.client.get(reverse('delivery_import_template'))
        self.assertEqual(response.status_code, 200)
        wb = openpyxl.load_workbook(io.BytesIO(response.content))
        headers = [c.value for c in wb.active[1]]
        self.assertEqual(headers, ['Code', 'Name', 'Unit Type', 'Quantity', 'Category', 'Subcategory',
                                    'Delivery Price', 'Sell Price', 'Main Supplier',
                                    'Barcode 1', 'Barcode 2', 'Barcode 3', 'VAT Group'])

    def test_template_download_has_one_column_per_attribute(self):
        ProductAttribute.objects.create(name='Brand')
        ProductAttribute.objects.create(name='Color')
        self.client.force_login(self.warehouse)
        response = self.client.get(reverse('delivery_import_template'))
        wb = openpyxl.load_workbook(io.BytesIO(response.content))
        headers = [c.value for c in wb.active[1]]
        self.assertEqual(headers[13:], ['Brand', 'Color'])  # after the 12 fixed ones + VAT Group

    def test_import_endpoint_requires_permission(self):
        self.client.force_login(self.cashier)
        buf = _build_import_xlsx([('VIEWIMP1', self.product.name, '', 2, '', '', '', '', '', '', '', '')])
        response = self.client.post(
            reverse('delivery_import_excel'),
            {'file': SimpleUploadedFile('import.xlsx', buf.read())},
        )
        self.assertEqual(response.status_code, 403)

    def test_import_endpoint_returns_parsed_rows(self):
        self.client.force_login(self.warehouse)
        buf = _build_import_xlsx([('VIEWIMP1', self.product.name, '', 2, '', '', '', '', '', '', '', '')])
        response = self.client.post(
            reverse('delivery_import_excel'),
            {'file': SimpleUploadedFile('import.xlsx', buf.read())},
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(len(data['rows']), 1)
        self.assertEqual(data['rows'][0]['product_id'], self.product.pk)

    def test_import_endpoint_without_file_returns_400(self):
        self.client.force_login(self.warehouse)
        response = self.client.post(reverse('delivery_import_excel'), {})
        self.assertEqual(response.status_code, 400)


class DeliveryAddWithNewProductRowsTests(TestCase):
    """End-to-end POST tests for deliveries_add's handling of Excel-import
    "pending new product" rows -- posts the exact hidden-input shape
    rebuildHiddenInputs() produces for a buildNewProductRow (see
    _delivery_items_table.html), standing in for the JS the same way
    DeliveryFormSubmissionTests does for normal rows."""

    def setUp(self):
        self.warehouse = User.objects.create_user(username='wh_newprod', password='pass12345', role=User.WAREHOUSE)
        self.supplier = Suppliers.objects.create(name='New Product Row Supplier', bulstat='777888999')
        self.category = Category.objects.create(name='New Product Row Category')
        self.invoice_type, _ = DocumentType.objects.get_or_create(name='Invoice')
        self.client.force_login(self.warehouse)

    def _general_info(self, **overrides):
        data = {
            'supplier': self.supplier.pk,
            'time_of_delivery': '2026-04-20 10:00:00',
            'document_type': self.invoice_type.pk,
            'document_number': 'IMP-100',
            'document_date': '2026-04-20',
        }
        data.update(overrides)
        return data

    def test_positive_quantity_creates_product_and_delivers_it(self):
        data = self._general_info(document_number='IMP-101')
        data.update({
            'items-TOTAL_FORMS': '1',
            'items-INITIAL_FORMS': '0',
            'items-MIN_NUM_FORMS': '0',
            'items-MAX_NUM_FORMS': '1000',
            'items-0-id': '',
            'items-0-delivery_item': '',
            'items-0-delivery_quantity': '6.000',
            'items-0-price_at_delivery': '3.00',
            'items-0-total_price_row': '18.00',
            'items-0-DELETE': '',
            'items-0-new_product': '1',
            'items-0-new_product_name': 'Imported New Product One',
            'items-0-new_product_code': '',
            'items-0-new_product_unit_type': 'weight',
            'items-0-new_product_delivery_price': '3.00',
            'items-0-new_product_sell_price': '5.00',
            'items-0-new_product_category': str(self.category.pk),
            'items-0-new_product_supplier': str(self.supplier.pk),
            'items-0-new_product_barcode_1': '1231231231234',
            'items-0-new_product_barcode_2': '',
            'items-0-new_product_barcode_3': '',
        })
        response = self.client.post(reverse('delivery_add'), data)
        self.assertRedirects(response, reverse('delivery_add'))

        product = Product.objects.get(name='Imported New Product One')
        self.assertEqual(product.quantity, Decimal('6.000'))
        self.assertEqual(product.category_id, self.category.pk)
        self.assertEqual(product.sell_price, Decimal('5.00'))
        self.assertEqual(product.unit_type, Product.WEIGHT)
        self.assertTrue(Barcode.objects.filter(product=product, code='1231231231234').exists())
        self.assertTrue(ProductSupplier.objects.filter(product=product, supplier=self.supplier).exists())

        delivery = DeliveryAttributes.objects.get(document_number='IMP-101')
        self.assertEqual(delivery.items.get().delivery_item, product)

    def _single_new_product_post(self, document_number, attributes_json):
        data = self._general_info(document_number=document_number)
        data.update({
            'items-TOTAL_FORMS': '1', 'items-INITIAL_FORMS': '0',
            'items-MIN_NUM_FORMS': '0', 'items-MAX_NUM_FORMS': '1000',
            'items-0-id': '', 'items-0-delivery_item': '',
            'items-0-delivery_quantity': '2.000', 'items-0-price_at_delivery': '3.00',
            'items-0-total_price_row': '6.00', 'items-0-DELETE': '',
            'items-0-new_product': '1', 'items-0-new_product_name': 'Imported With Attributes',
            'items-0-new_product_code': '', 'items-0-new_product_delivery_price': '3.00',
            'items-0-new_product_sell_price': '5.00', 'items-0-new_product_category': '',
            'items-0-new_product_supplier': '', 'items-0-new_product_barcode_1': '',
            'items-0-new_product_barcode_2': '', 'items-0-new_product_barcode_3': '',
            'items-0-new_product_attributes': attributes_json,
        })
        return self.client.post(reverse('delivery_add'), data)

    def test_attributes_are_saved_on_the_created_product(self):
        brand = ProductAttribute.objects.create(name='Brand')
        color = ProductAttribute.objects.create(name='Color', choices=['Red', 'Blue'])
        response = self._single_new_product_post(
            'IMP-103', json.dumps({str(brand.pk): 'Nike', str(color.pk): 'Red'}))
        self.assertRedirects(response, reverse('delivery_add'))
        product = Product.objects.get(name='Imported With Attributes')
        self.assertEqual(product.attributes, {str(brand.pk): 'Nike', str(color.pk): 'Red'})

    def _post_with_tax_group(self, document_number, tax_group_value, name='Imported With Vat'):
        data = self._general_info(document_number=document_number)
        data.update(self._pending_row_fields(0, name))
        data.update({
            'items-TOTAL_FORMS': '1', 'items-INITIAL_FORMS': '0',
            'items-MIN_NUM_FORMS': '0', 'items-MAX_NUM_FORMS': '1000',
        })
        if tax_group_value is not None:
            data['items-0-new_product_tax_group'] = tax_group_value
        return self.client.post(reverse('delivery_add'), data)

    def test_posted_tax_group_is_saved_on_the_new_product(self):
        TaxGroup.objects.get_or_create(name='Б', defaults={'rate': Decimal('20.00')})
        reduced = TaxGroup.objects.create(name='Г', rate=Decimal('9.00'))
        self.assertRedirects(self._post_with_tax_group('IMP-300', str(reduced.pk)), reverse('delivery_add'))
        self.assertEqual(Product.objects.get(name='Imported With Vat').tax_group, reduced)

    def test_blank_or_bogus_tax_group_falls_back_to_the_default(self):
        default, _created = TaxGroup.objects.get_or_create(name='Б', defaults={'rate': Decimal('20.00')})
        for number, value in (('IMP-301', ''), ('IMP-302', '99999'), ('IMP-303', 'abc'), ('IMP-304', None)):
            name = f'Imported With Vat {number}'
            self.assertRedirects(self._post_with_tax_group(number, value, name=name), reverse('delivery_add'))
            self.assertEqual(Product.objects.get(name=name).tax_group, default, value)

    def test_unusable_attribute_values_are_dropped_not_fatal(self):
        # Posted data is re-checked server-side: an id that isn't a real
        # attribute, a value outside a choices list, a non-string, and a
        # blank are all discarded -- the delivery itself still saves.
        brand = ProductAttribute.objects.create(name='Brand')
        color = ProductAttribute.objects.create(name='Color', choices=['Red', 'Blue'])
        response = self._single_new_product_post('IMP-104', json.dumps({
            str(brand.pk): 'Nike', str(color.pk): 'Green', '99999': 'ghost', str(brand.pk + 1000): 5,
        }))
        self.assertRedirects(response, reverse('delivery_add'))
        product = Product.objects.get(name='Imported With Attributes')
        self.assertEqual(product.attributes, {str(brand.pk): 'Nike'})

    def test_malformed_attributes_blob_is_ignored(self):
        response = self._single_new_product_post('IMP-105', '{not json')
        self.assertRedirects(response, reverse('delivery_add'))
        self.assertEqual(Product.objects.get(name='Imported With Attributes').attributes, {})

    def _pending_row_fields(self, index, name, quantity='1.000', barcode=''):
        prefix = f'items-{index}-'
        return {
            prefix + 'id': '', prefix + 'delivery_item': '', prefix + 'delivery_quantity': quantity,
            prefix + 'price_at_delivery': '2.00', prefix + 'total_price_row': '2.00', prefix + 'DELETE': '',
            prefix + 'new_product': '1', prefix + 'new_product_name': name, prefix + 'new_product_code': '',
            prefix + 'new_product_delivery_price': '2.00', prefix + 'new_product_sell_price': '3.00',
            prefix + 'new_product_category': '', prefix + 'new_product_supplier': '',
            prefix + 'new_product_barcode_1': barcode, prefix + 'new_product_barcode_2': '',
            prefix + 'new_product_barcode_3': '',
        }

    def _post_pending(self, rows, document_number='IMP-200', **general):
        data = self._general_info(document_number=document_number, **general)
        data.update({
            'items-TOTAL_FORMS': str(len(rows)), 'items-INITIAL_FORMS': '0',
            'items-MIN_NUM_FORMS': '0', 'items-MAX_NUM_FORMS': '1000',
        })
        for index, (name, barcode) in enumerate(rows):
            data.update(self._pending_row_fields(index, name, barcode=barcode))
        return self.client.post(reverse('delivery_add'), data, HTTP_ACCEPT_LANGUAGE='en')

    def test_two_pending_rows_with_the_same_name_fail_with_a_clear_message(self):
        response = self._post_pending([('Twin Name', '3330000000001'), ('Twin Name', '3330000000002')])
        self.assertEqual(response.status_code, 200)  # redisplayed, not saved
        self.assertFalse(Product.objects.filter(name='Twin Name').exists())  # rolled back
        self.assertFalse(DeliveryAttributes.objects.filter(document_number='IMP-200').exists())
        message = ' '.join(str(m) for m in response.context['messages'])
        self.assertIn('Could not create the new product "Twin Name"', message)

    def test_pending_row_with_an_existing_catalog_name_fails_with_a_clear_message(self):
        Product.objects.create(
            internal_code='TAKEN001', name='Already In Catalog', delivery_price=Decimal('1.00'),
            sell_price=Decimal('2.00'), quantity=Decimal('0.000'),
        )
        response = self._post_pending([('Already In Catalog', '')], document_number='IMP-201')
        message = ' '.join(str(m) for m in response.context['messages'])
        self.assertIn('Could not create the new product "Already In Catalog"', message)
        self.assertEqual(Product.objects.filter(name='Already In Catalog').count(), 1)

    def test_failed_save_does_not_print_delivery_item_required_for_pending_rows(self):
        # A header problem (no document date) rolls everything back; the
        # pending rows have no delivery_item id by then and used to each
        # show a meaningless "delivery_item: This field is required".
        response = self._post_pending(
            [('Fine Name One', '4440000000001'), ('Fine Name Two', '4440000000002')],
            document_number='IMP-202', document_date='',
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context['form'].errors)
        self.assertEqual(response.context['formset'].errors, [])
        self.assertEqual(response.context['formset'].non_form_errors(), [])
        # the per-row error box the template prints for each errored form
        self.assertNotIn('Product row 1:', response.content.decode())
        self.assertFalse(Product.objects.filter(name='Fine Name One').exists())

    def test_failed_save_keeps_pending_rows_in_the_grid(self):
        # Used to drop them (no delivery_item) -- the clerk had to re-import.
        response = self._post_pending(
            [('Keep Me One', '5550000000001'), ('Keep Me Two', '5550000000002')],
            document_number='IMP-203', document_date='',
        )
        initial = response.context['delivery_items_initial']
        self.assertEqual([r['new_product_name'] for r in initial], ['Keep Me One', 'Keep Me Two'])
        self.assertEqual(initial[0]['new_product'], '1')
        self.assertEqual(initial[0]['new_product_barcode_1'], '5550000000001')
        self.assertEqual(initial[0]['delivery_quantity'], '1.000')

    def test_pending_rows_survive_a_reload_from_the_session_draft(self):
        row = {
            'delivery_item': '', 'delivery_quantity': '4', 'price_at_delivery': '2.5',
            'total_price_row': '10', 'new_product': '1', 'new_product_name': 'Drafted Pending',
            'new_product_code': '', 'new_product_unit_type': 'piece', 'new_product_delivery_price': '2.5',
            'new_product_sell_price': '4', 'new_product_attributes': '{}', 'new_product_tax_rate': 20,
        }
        self.client.post(reverse('delivery_draft_save'), data=json.dumps({
            'path': '/deliveries/add/', 'form_data': {},
            'formset_data': {'TOTAL_FORMS': 1, 'forms': [row]},
        }), content_type='application/json')
        response = self.client.get(reverse('delivery_add'))
        initial = response.context['delivery_items_initial']
        self.assertEqual([r['new_product_name'] for r in initial], ['Drafted Pending'])
        self.assertEqual(initial[0]['new_product_tax_rate'], 20)
        self.assertEqual(response.context['formset'].errors, [])  # no fake "delivery_item required"
        self.assertEqual(response.context['formset'].non_form_errors(), [])  # nor "at least one item"
        # ...and a tab holding only pending rows counts as in use.
        by_tab = {t['tab']: t for t in response.context['delivery_tabs_summary']}
        self.assertTrue(by_tab['1']['has_items'])

    def test_zero_quantity_creates_product_only_no_delivery_item(self):
        # Paired with a normal qty>0 row -- a delivery consisting of ONLY a
        # qty=0 "just catalog it" row has nothing left at all for the
        # items formset once that row is stripped (see
        # _materialize_pending_products), and the pre-existing "must add
        # at least one delivery item" formset rule (unrelated to this
        # feature, not something to special-case around) correctly refuses
        # to save a delivery with zero real items -- exactly what a real
        # Excel batch that's ENTIRELY zero-quantity rows would also hit.
        # This test covers the realistic mixed case instead.
        other_product = Product.objects.create(
            internal_code='IMPCOMP1', name='Companion Delivered Product',
            delivery_price=Decimal('1.00'), sell_price=Decimal('2.00'), quantity=Decimal('0.000'),
        )
        data = self._general_info(document_number='IMP-102')
        data.update({
            'items-TOTAL_FORMS': '2',
            'items-INITIAL_FORMS': '0',
            'items-MIN_NUM_FORMS': '0',
            'items-MAX_NUM_FORMS': '1000',
            'items-0-id': '',
            'items-0-delivery_item': other_product.pk,
            'items-0-delivery_quantity': '1.000',
            'items-0-price_at_delivery': '1.00',
            'items-0-total_price_row': '1.00',
            'items-0-DELETE': '',
            'items-1-id': '',
            'items-1-delivery_item': '',
            'items-1-delivery_quantity': '0',
            'items-1-price_at_delivery': '',
            'items-1-total_price_row': '',
            'items-1-DELETE': '',
            'items-1-new_product': '1',
            'items-1-new_product_name': 'Imported New Product Zero Qty',
            'items-1-new_product_code': '',
            'items-1-new_product_delivery_price': '',
            'items-1-new_product_sell_price': '',
            'items-1-new_product_category': '',
            'items-1-new_product_supplier': '',
            'items-1-new_product_barcode_1': '',
            'items-1-new_product_barcode_2': '',
            'items-1-new_product_barcode_3': '',
        })
        response = self.client.post(reverse('delivery_add'), data)
        self.assertRedirects(response, reverse('delivery_add'))

        product = Product.objects.get(name='Imported New Product Zero Qty')
        self.assertEqual(product.quantity, Decimal('0.000'))
        # No new_product_unit_type field posted at all -- falls back to the
        # default (Product.PIECE), same as Product's own model default.
        self.assertEqual(product.unit_type, Product.PIECE)
        # sell_price required by the model (min 0.01) -- falls back to a
        # placeholder since neither delivery nor sell price was given.
        self.assertEqual(product.sell_price, Decimal('0.01'))
        self.assertFalse(DeliveryItems.objects.filter(delivery_item=product).exists())

        other_product.refresh_from_db()
        self.assertEqual(other_product.quantity, Decimal('1.000'))

    def test_validation_failure_rolls_back_pending_product_creation(self):
        # Missing document_date -- form.is_valid() fails, the whole atomic
        # block (including the product this row would have created) must
        # roll back, not leave an orphan product behind.
        data = self._general_info(document_number='IMP-103', document_date='')
        data.update({
            'items-TOTAL_FORMS': '1',
            'items-INITIAL_FORMS': '0',
            'items-MIN_NUM_FORMS': '0',
            'items-MAX_NUM_FORMS': '1000',
            'items-0-id': '',
            'items-0-delivery_item': '',
            'items-0-delivery_quantity': '2.000',
            'items-0-price_at_delivery': '1.00',
            'items-0-total_price_row': '2.00',
            'items-0-DELETE': '',
            'items-0-new_product': '1',
            'items-0-new_product_name': 'Should Not Be Created',
            'items-0-new_product_code': '',
            'items-0-new_product_delivery_price': '1.00',
            'items-0-new_product_sell_price': '',
            'items-0-new_product_category': '',
            'items-0-new_product_supplier': '',
            'items-0-new_product_barcode_1': '',
            'items-0-new_product_barcode_2': '',
            'items-0-new_product_barcode_3': '',
        })
        response = self.client.post(reverse('delivery_add'), data)
        self.assertEqual(response.status_code, 200)
        self.assertFalse(Product.objects.filter(name='Should Not Be Created').exists())


class DeliverySaveCrashSafetyTests(TestCase):
    """Regression coverage for the 2026-10-13 production incident: a large
    delivery crashed with an unhandled exception (Django's
    DATA_UPLOAD_MAX_NUMBER_FIELDS cap) and the typed-in data vanished with
    no way to recover it. These tests simulate the SAME class of failure --
    an unexpected exception during save, not a validation error -- via a
    patched formset.save(), and prove the fix: the DB write rolls back
    cleanly (transaction.atomic()) and the clerk's entered data is echoed
    back on the redisplayed page (not reset to empty)."""

    def setUp(self):
        self.warehouse = User.objects.create_user(username='crashwh', password='pass12345', role=User.WAREHOUSE)
        self.supplier = Suppliers.objects.create(name='Crash Supplier', bulstat='444444444')
        self.product = Product.objects.create(
            internal_code='P0000099', name='Crash Product', delivery_price=Decimal('1.00'),
            sell_price=Decimal('2.00'), quantity=Decimal('0.000'),
        )
        self.invoice_type, _ = DocumentType.objects.get_or_create(name='Invoice')
        self.client.force_login(self.warehouse)

    def _general_info(self, **overrides):
        data = {
            'supplier': self.supplier.pk,
            'time_of_delivery': '2026-10-13 10:00:00',
            'document_type': self.invoice_type.pk,
            'document_number': 'CRASH-1',
            'document_date': '2026-10-13',
        }
        data.update(overrides)
        return data

    @patch('STORA.deliveries.forms.DeliveryItemFormSet.save', side_effect=RuntimeError('boom'))
    def test_add_crash_during_save_does_not_lose_data_or_write_to_db(self, _mock_save):
        data = self._general_info()
        data.update({
            'items-TOTAL_FORMS': '1',
            'items-INITIAL_FORMS': '0',
            'items-MIN_NUM_FORMS': '0',
            'items-MAX_NUM_FORMS': '1000',
            'items-0-id': '',
            'items-0-delivery_item': self.product.pk,
            'items-0-delivery_quantity': '10.000',
            'items-0-price_at_delivery': '1.00',
            'items-0-total_price_row': '10.00',
            'items-0-DELETE': '',
        })
        response = self.client.post(reverse('delivery_add'), data)

        self.assertEqual(response.status_code, 200)
        self.assertFalse(DeliveryAttributes.objects.filter(document_number='CRASH-1').exists())
        self.product.refresh_from_db()
        self.assertEqual(self.product.quantity, Decimal('0.000'))

        messages = [str(m) for m in response.context['messages']]
        self.assertTrue(messages, 'expected an error message to be flashed')

        # The typed quantity must survive the crash, not reset to empty --
        # this is the actual regression the incident exposed.
        self.assertEqual(response.context['delivery_items_initial'][0]['delivery_quantity'], '10.000')

    @patch('STORA.deliveries.forms.DeliveryItemFormSet.save', side_effect=RuntimeError('boom'))
    def test_edit_crash_during_formset_save_rolls_back_the_attribute_save_too(self, _mock_save):
        delivery = DeliveryAttributes.objects.create(
            receiver=self.warehouse, supplier=self.supplier, document_type=self.invoice_type,
            document_number='CRASH-EDIT-1', document_date='2026-10-13',
        )
        item = DeliveryItems.objects.create(
            delivery=delivery, delivery_item=self.product,
            delivery_quantity=Decimal('5.000'), price_at_delivery=Decimal('1.00'),
        )
        self.product.refresh_from_db()
        self.assertEqual(self.product.quantity, Decimal('5.000'))

        data = self._general_info(document_number='CHANGED-NUMBER')
        data.update({
            'receiver': self.warehouse.pk,
            'items-TOTAL_FORMS': '1',
            'items-INITIAL_FORMS': '1',
            'items-MIN_NUM_FORMS': '0',
            'items-MAX_NUM_FORMS': '1000',
            'items-0-id': item.pk,
            'items-0-delivery_item': self.product.pk,
            'items-0-delivery_quantity': '9.000',
            'items-0-price_at_delivery': '1.00',
            'items-0-total_price_row': '9.00',
            'items-0-DELETE': '',
        })
        response = self.client.post(reverse('delivery_edit', args=[delivery.pk]), data)

        self.assertEqual(response.status_code, 200)
        delivery.refresh_from_db()
        # Before delivery_edit had transaction.atomic(), form.save() (the
        # document_number change) would have already committed by the time
        # formset.save() blew up -- nothing would undo it. Now both must
        # roll back together.
        self.assertEqual(delivery.document_number, 'CRASH-EDIT-1')
        self.product.refresh_from_db()
        self.assertEqual(self.product.quantity, Decimal('5.000'))

        messages = [str(m) for m in response.context['messages']]
        self.assertTrue(messages, 'expected an error message to be flashed')

class DeliveryTabsTests(TestCase):
    """The 3 parallel open operations (deliveries/tab_state.py): each tab
    keeps its own independent draft, and a tab remembers whether it holds a
    delivery, write-off or scrap."""

    def setUp(self):
        self.user = User.objects.create_user(username='tabs-clerk', password='pass12345', role=User.WAREHOUSE)
        self.client.login(username='tabs-clerk', password='pass12345')
        self.product = Product.objects.create(
            internal_code='TAB0001', name='Tabs Product', delivery_price=Decimal('1.00'), sell_price=Decimal('2.00'),
        )

    def _save_draft(self, path='/deliveries/add/', tab=None, with_item=True, comment=''):
        payload = {
            'path': path,
            'form_data': {'comment': comment},
            'formset_data': {
                'TOTAL_FORMS': 1 if with_item else 0,
                'forms': [{'delivery_item': str(self.product.pk), 'delivery_quantity': '1'}] if with_item else [],
            },
        }
        if tab:
            payload['tab'] = tab
        return self.client.post(reverse('delivery_draft_save'), data=json.dumps(payload), content_type='application/json')

    def _switch(self, tab, path='/deliveries/add/'):
        return self.client.post(
            reverse('switch_delivery_tab'), data=json.dumps({'tab': tab, 'path': path}), content_type='application/json',
        )

    def test_drafts_on_different_tabs_stay_independent(self):
        self._save_draft(tab='1', comment='first')
        self._save_draft(tab='2', comment='second')
        self._switch('1')
        response = self.client.get(reverse('delivery_add'))
        self.assertEqual(response.context['form'].initial['comment'], 'first')
        self._switch('2')
        response = self.client.get(reverse('delivery_add'))
        self.assertEqual(response.context['form'].initial['comment'], 'second')

    def test_switch_returns_the_page_of_the_target_tabs_draft(self):
        self._save_draft(path='/deliveries/write-off/add/', tab='2')
        result = self._switch('2', path='/deliveries/add/').json()
        self.assertEqual(result['path'], '/deliveries/write-off/add/')

    def test_switch_to_empty_tab_stays_on_current_page(self):
        result = self._switch('3', path='/deliveries/scrap/add/').json()
        self.assertEqual(result['path'], '/deliveries/scrap/add/')

    def test_invalid_tab_rejected(self):
        self.assertEqual(self._switch('9').status_code, 400)

    def test_opening_other_operation_does_not_overwrite_a_filled_tab(self):
        self._save_draft(path='/deliveries/add/', tab='1', comment='keep me')
        response = self.client.get(reverse('writeoff_add'))
        # tab 1 holds a delivery, so the write-off page moves to a free tab.
        self.assertEqual(response.context['delivery_tab'], '2')
        self._save_draft(path='/deliveries/write-off/add/', tab='2')
        self._switch('1')
        response = self.client.get(reverse('delivery_add'))
        self.assertEqual(response.context['form'].initial['comment'], 'keep me')

    def test_header_only_draft_shows_no_validation_errors_on_load(self):
        # Autosave now fires on any field change, so a draft with the
        # supplier/number filled in and an EMPTY grid is common -- it used to
        # reload with "at least one item" + "Row 1: delivery_item required".
        self._save_draft(tab='1', with_item=False, comment='header only')
        response = self.client.get(reverse('delivery_add'))
        self.assertEqual(response.context['form'].initial['comment'], 'header only')
        self.assertEqual(response.context['formset'].errors, [])
        self.assertEqual(response.context['formset'].non_form_errors(), [])
        self.assertNotIn('form-errors', response.content.decode())

    def test_tabs_summary_marks_filled_tabs(self):
        self._save_draft(tab='2')
        self._save_draft(tab='3', with_item=False)  # header-only draft doesn't count
        response = self.client.get(reverse('delivery_add'))
        by_tab = {t['tab']: t for t in response.context['delivery_tabs_summary']}
        self.assertFalse(by_tab['1']['has_items'])
        self.assertTrue(by_tab['2']['has_items'])
        self.assertFalse(by_tab['3']['has_items'])

    def test_cancel_clears_only_that_tab(self):
        self._save_draft(tab='1', comment='one')
        self._save_draft(tab='2', comment='two')
        response = self.client.get(reverse('cancel_delivery_tab') + '?tab=1&type=DELIVERY')
        self.assertRedirects(response, reverse('delivery_add'), fetch_redirect_response=False)
        self._switch('2')
        response = self.client.get(reverse('delivery_add'))
        self.assertEqual(response.context['form'].initial['comment'], 'two')
        self._switch('1')
        response = self.client.get(reverse('delivery_add'))
        self.assertFalse(response.context['form'].initial.get('comment'))

    def test_completing_a_delivery_clears_only_its_tab(self):
        self._save_draft(tab='2', comment='other')
        supplier = Suppliers.objects.create(name='Tabs Supplier')
        doc_type = DocumentType.objects.get_or_create(name='Invoice')[0]
        self._switch('1')
        response = self.client.post(reverse('delivery_add'), {
            'draft_tab': '1',
            'receiver': self.user.pk,
            'supplier': supplier.pk,
            'time_of_delivery': '2026-10-01T10:00',
            'document_type': doc_type.pk,
            'document_number': 'TAB-1',
            'document_date': '2026-10-01',
            'items-TOTAL_FORMS': '1',
            'items-INITIAL_FORMS': '0',
            'items-MIN_NUM_FORMS': '0',
            'items-MAX_NUM_FORMS': '1000',
            'items-0-delivery_item': str(self.product.pk),
            'items-0-delivery_quantity': '3',
            'items-0-price_at_delivery': '1.00',
            'items-0-total_price_row': '3.00',
        })
        self.assertEqual(response.status_code, 302)
        self.assertTrue(DeliveryAttributes.objects.filter(document_number='TAB-1').exists())
        self._switch('2')
        response = self.client.get(reverse('delivery_add'))
        self.assertEqual(response.context['form'].initial['comment'], 'other')
