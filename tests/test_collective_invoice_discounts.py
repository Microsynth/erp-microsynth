import ast
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock


SOURCE_PATH = Path(__file__).resolve().parents[1] / 'microsynth/microsynth/invoicing.py'


def load_function(name, namespace):
    tree = ast.parse(SOURCE_PATH.read_text())
    function = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == name)
    exec(compile(ast.Module(body=[function], type_ignores=[]), str(SOURCE_PATH), 'exec'), namespace)
    return namespace[name]


def flt(value, precision=None):
    value = float(value or 0)
    return round(value, precision) if precision is not None else value


class Invoice(SimpleNamespace):
    def precision(self, field):
        return 2

    def calculate_taxes_and_totals(self):
        if self.additional_discount_percentage:
            self.discount_amount = self.total * self.additional_discount_percentage / 100
        self.base_discount_amount = round(self.discount_amount * self.conversion_rate, 2)
        self.net_total = round(self.total - self.discount_amount, 2)


class TestCollectiveInvoiceDiscounts(unittest.TestCase):
    def setUp(self):
        self.sources = {}
        self.frappe = Mock()
        self.frappe.get_doc.side_effect = lambda doctype, name: self.sources[name]
        self.frappe.throw.side_effect = ValueError
        self.append = load_function('append_delivery_note_to_invoice', {
            'frappe': self.frappe, 'flt': flt, 'make_sales_invoice': self.map_invoice,
        })

    @staticmethod
    def invoice(total=0, discount=0, basis='Net Total', percentage=0):
        return Invoice(company='AG', currency='CHF', total=total, discount_amount=discount,
                       apply_discount_on=basis, additional_discount_percentage=percentage,
                       conversion_rate=1.2)

    def source(self, name, total, discount, basis='Net Total', percentage=0, mapped_total=None):
        self.sources[name] = SimpleNamespace(
            company='AG', currency='CHF', total=total, discount_amount=discount,
            apply_discount_on=basis, additional_discount_percentage=percentage,
            mapped_total=total if mapped_total is None else mapped_total)

    def map_invoice(self, source_name, target_doc=None):
        source = self.sources[source_name]
        target = target_doc if target_doc is not None else self.invoice()
        target.total += source.mapped_total
        target.discount_amount = source.discount_amount
        target.apply_discount_on = source.apply_discount_on
        target.additional_discount_percentage = source.additional_discount_percentage
        target.calculate_taxes_and_totals()
        return target

    def test_zero_discount_delivery_cannot_erase_example_discount(self):
        self.source('discounted', 198.9, 102.5)
        self.source('regular', 1258.55, 0)
        for names in [('discounted', 'regular'), ('regular', 'discounted')]:
            with self.subTest(names=names):
                invoice = None
                for name in names:
                    invoice = self.append(name, invoice)
                self.assertEqual(invoice.discount_amount, 102.5)
                self.assertEqual(invoice.net_total, 1354.95)
                self.assertEqual(invoice.base_discount_amount, 123)

    def test_different_percentage_discounts_become_fixed_sum(self):
        self.source('first', 100, 10, percentage=10)
        self.source('second', 200, 40, percentage=20)
        invoice = self.append('second', self.append('first'))
        self.assertEqual(invoice.additional_discount_percentage, 0)
        self.assertEqual(invoice.discount_amount, 50)
        self.assertEqual(invoice.net_total, 250)

    def test_preserves_existing_sales_order_discount(self):
        self.source('delivery', 100, 10)
        invoice = self.append('delivery', self.invoice(200, 40, percentage=20))
        self.assertEqual(invoice.discount_amount, 50)
        self.assertEqual(invoice.additional_discount_percentage, 0)

    def test_partial_net_total_discount_is_prorated(self):
        self.source('partial', 200, 100, mapped_total=50)
        invoice = self.append('partial')
        self.assertEqual(invoice.discount_amount, 25)
        self.assertEqual(invoice.net_total, 25)

    def test_mixed_discount_bases_fail(self):
        self.source('delivery', 100, 10, basis='Grand Total')
        with self.assertRaises(ValueError):
            self.append('delivery', self.invoice(200, 40))

    def test_zero_discount_does_not_change_existing_basis(self):
        self.source('delivery', 100, 0)
        invoice = self.append('delivery', self.invoice(200, 40, basis='Grand Total'))
        self.assertEqual(invoice.apply_discount_on, 'Grand Total')
        self.assertEqual(invoice.discount_amount, 40)

    def test_full_grand_total_discount_is_preserved(self):
        self.source('delivery', 100, 10, basis='Grand Total')
        invoice = self.append('delivery')
        self.assertEqual(invoice.apply_discount_on, 'Grand Total')
        self.assertEqual(invoice.discount_amount, 10)

    def test_partial_grand_total_discount_fails(self):
        self.source('delivery', 100, 10, basis='Grand Total', mapped_total=50)
        with self.assertRaises(ValueError):
            self.append('delivery')

    def test_currency_or_company_mismatch_fails(self):
        self.source('delivery', 100, 10)
        for field, value in [('currency', 'EUR'), ('company', 'Other')]:
            with self.subTest(field=field):
                invoice = self.invoice()
                setattr(invoice, field, value)
                with self.assertRaises(ValueError):
                    self.append('delivery', invoice)

    def test_invalid_discount_totals_fail(self):
        for total, mapped_total in [(0, 50), (100, 150), (100, -50)]:
            with self.subTest(total=total, mapped_total=mapped_total):
                self.source('delivery', total, 10, mapped_total=mapped_total)
                with self.assertRaises(ValueError):
                    self.append('delivery')

    def test_both_collective_paths_use_discount_preserving_mapper(self):
        tree = ast.parse(SOURCE_PATH.read_text())
        for name in ['make_collective_invoice', 'create_si_from_sos_and_dns']:
            function = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == name)
            calls = [node.func.id for node in ast.walk(function)
                     if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)]
            self.assertIn('append_delivery_note_to_invoice', calls)
            self.assertNotIn('make_sales_invoice', calls)

    def test_sales_order_merge_keeps_fixed_sum_instead_of_percentage(self):
        source = self.invoice(200, 40, percentage=20)
        target = self.invoice(100, 10, percentage=10)
        source.get = lambda field: []
        source.as_dict = lambda: {}
        target.as_dict = lambda: {}
        merge = load_function('merge_si_contents', {'frappe': self.frappe})
        invoice = merge(source, target)
        self.assertEqual(invoice.discount_amount, 50)
        self.assertEqual(invoice.additional_discount_percentage, 0)
        self.assertEqual(invoice.base_discount_amount, 60)

    def test_sales_order_merge_rejects_mixed_bases(self):
        merge = load_function('merge_si_contents', {'frappe': self.frappe})
        with self.assertRaises(ValueError):
            merge(self.invoice(100, 10, basis='Grand Total'), self.invoice(100, 10))

    def test_mapped_sales_order_discount_is_not_added_twice(self):
        invoice = self.invoice(200, 40, percentage=20)
        invoice.name = 'draft'
        invoice.tax_id = 'tax-id'
        invoice.items = [SimpleNamespace(item_code='service')]
        invoice.get = lambda field: getattr(invoice, field, [])
        delivery = SimpleNamespace(name='delivery', total=200, items=invoice.items,
                                   get=lambda field: invoice.items if field == 'items' else [])
        self.frappe.get_all.return_value = [{'name': 'delivery'}]
        self.frappe.get_doc.side_effect = lambda *args: delivery
        self.frappe.db.get_value.return_value = 40
        create = load_function('create_si_content_from_so', {
            'frappe': self.frappe, 'flt': flt,
            'make_sales_invoice_from_so': lambda name: invoice,
            'get_naming_series': lambda *args: 'SI-',
            'allocate_credits': lambda document: document,
        })
        result = create('order')
        self.assertEqual(result.discount_amount, 40)
        self.assertEqual(result.additional_discount_percentage, 0)
        self.assertEqual(result.net_total, 160)


if __name__ == '__main__':
    unittest.main()