import ast
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from frappe.model import naming
from microsynth.microsynth.naming_series import NAMING_SERIES_MAP


ROOT = Path(__file__).resolve().parents[1]


def get_naming_series(doctype, company):
    return NAMING_SERIES_MAP[doctype][company]


class Invoice:
    def __init__(self, company, name, is_return=0, amended_from=None):
        self.name = name
        self.docstatus = 0
        self.customer = "CUSTOMER"
        self.company = company
        self.is_return = is_return
        self.amended_from = amended_from
        self.contact_person = "CONTACT"
        self.items = [SimpleNamespace(sales_order="SO", so_detail="ITEM", delivery_note="DN", dn_detail="ITEM")]
        self.shipping_address_name = "ADDRESS"
        self.posting_date = "2026-01-01"
        self.naming_series = get_naming_series("Credit Note" if is_return else "Sales Invoice", company)
        self.persisted_naming_series = self.naming_series
        self.comments = []

    def get(self, key, default=None):
        return getattr(self, key, default)

    def append(self, field, value):
        getattr(self, field).append(value)

    def save(self):
        if self.naming_series != self.persisted_naming_series:
            raise ValueError("Series cannot be changed through save")

    def add_comment(self, *args):
        self.comments.append(args)


class TestInvoiceCompanyNumbering(unittest.TestCase):
    def setUp(self):
        self.frappe = Mock()
        self.frappe.whitelist.return_value = lambda function: function
        self.frappe.throw.side_effect = self.throw
        self.counters = {}
        self.invoice = Invoice("Microsynth Seqlab GmbH", "SI-GOE-26017518")
        self.frappe.get_doc.side_effect = self.get_doc
        self.frappe.db.set_value.side_effect = self.set_value
        self.frappe.rename_doc.side_effect = self.rename_doc
        source = (ROOT / "microsynth/microsynth/invoicing.py").read_text()
        tree = ast.parse(source)
        function = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "change_customer_company")
        namespace = {
            "frappe": self.frappe,
            "_": lambda text: text,
            "get_naming_series": get_naming_series,
            "make_autoname": naming.make_autoname,
            "find_dated_tax_template": lambda **kwargs: "TAX",
        }
        exec(compile(ast.Module(body=[function], type_ignores=[]), "invoicing.py", "exec"), namespace)
        self.change = namespace["change_customer_company"]

    @staticmethod
    def throw(message):
        raise ValueError(message)

    def get_doc(self, doctype, name):
        if doctype == "Sales Invoice":
            self.assertEqual(name, self.invoice.name)
            return self.invoice
        self.assertEqual((doctype, name), ("Sales Taxes and Charges Template", "TAX"))
        return SimpleNamespace(taxes=[])

    def set_value(self, doctype, name, fieldname, value):
        self.assertEqual((doctype, name, fieldname), ("Sales Invoice", self.invoice.name, "naming_series"))
        self.invoice.persisted_naming_series = value

    def rename_doc(self, doctype, old, new, **kwargs):
        self.assertEqual((doctype, old), ("Sales Invoice", self.invoice.name))
        self.assertEqual(kwargs, {"force": True})
        self.invoice.name = new
        return new

    def next_number(self, prefix, digits):
        self.counters[prefix] = self.counters.get(prefix, 0) + 1
        return str(self.counters[prefix]).zfill(digits)

    def change_with_series(self, company, customer="CUSTOMER"):
        with patch.object(naming, "now_datetime", return_value=datetime(2026, 12, 1)), \
             patch.object(naming, "getseries", side_effect=self.next_number), \
             patch.object(naming, "has_custom_parser", return_value=None):
            return self.change(self.invoice.name, customer, company)

    def test_company_changes_in_both_directions_allocate_new_numbers(self):
        result = self.change_with_series("Microsynth AG")
        self.assertEqual(result["name"], "SI-BAL-26000001")
        self.assertEqual(self.invoice.naming_series, "SI-BAL-.YY.######")
        self.assertEqual(self.invoice.company, "Microsynth AG")
        self.assertEqual(self.frappe.db.set_value.call_args_list[0].args, ("Sales Invoice", "SI-GOE-26017518", "naming_series", "SI-BAL-.YY.######"))
        self.assertEqual(self.invoice.items[0].sales_order, "")
        result = self.change_with_series("Microsynth Seqlab GmbH")
        self.assertEqual(result["name"], "SI-GOE-26000001")
        self.assertEqual(self.invoice.naming_series, "SI-GOE-.YY.######")
        result = self.change_with_series("Microsynth AG")
        self.assertEqual(result["name"], "SI-BAL-26000002")
        self.assertEqual(self.frappe.rename_doc.call_count, 3)
        self.assertEqual(len(self.invoice.comments), 3)

    def test_customer_only_does_not_rename(self):
        result = self.change_with_series(self.invoice.company, customer="OTHER")
        self.assertEqual(result["name"], "SI-GOE-26017518")
        self.assertEqual(result["customer"], "OTHER")
        self.frappe.rename_doc.assert_not_called()
        self.assertEqual(self.counters, {})

    def test_unchanged_customer_and_company_are_noop(self):
        result = self.change_with_series(self.invoice.company)
        self.assertEqual(result["name"], "SI-GOE-26017518")
        self.assertEqual(self.invoice.items[0].sales_order, "SO")
        self.frappe.rename_doc.assert_not_called()
        self.assertEqual(self.counters, {})

    def test_credit_note_uses_target_credit_series(self):
        self.invoice = Invoice("Microsynth Seqlab GmbH", "CN-GOE-26000123", is_return=1)
        result = self.change_with_series("Microsynth AG")
        self.assertEqual(result["name"], "CN-BAL-26000001")
        self.assertEqual(self.invoice.naming_series, "CN-BAL-.YY.######")
        result = self.change_with_series("Microsynth Seqlab GmbH")
        self.assertEqual(result["name"], "CN-GOE-26000001")
        self.assertEqual(self.invoice.naming_series, "CN-GOE-.YY.######")

    def test_company_change_on_amendment_is_rejected(self):
        self.invoice.amended_from = "SI-GOE-26017518"
        with self.assertRaisesRegex(ValueError, "amended"):
            self.change_with_series("Microsynth AG")
        self.assertEqual(self.invoice.company, "Microsynth Seqlab GmbH")
        self.frappe.rename_doc.assert_not_called()

    def test_non_draft_is_rejected(self):
        self.invoice.docstatus = 1
        with self.assertRaisesRegex(ValueError, "Draft"):
            self.change_with_series("Microsynth AG")
        self.frappe.rename_doc.assert_not_called()


if __name__ == "__main__":
    unittest.main()