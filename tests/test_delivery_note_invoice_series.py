from datetime import datetime
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import frappe
from frappe.model import mapper, naming

from microsynth import hooks
from microsynth.microsynth import delivery_note


class TestDeliveryNoteInvoiceSeries(unittest.TestCase):
    def test_mapped_invoice_uses_company_series_and_number(self):
        cases = (
            ("Microsynth Seqlab GmbH", 0, "SI-GOE"),
            ("Microsynth AG", 0, "SI-BAL"),
            ("Microsynth Seqlab GmbH", 1, "CN-GOE"),
            ("Microsynth AG", 1, "CN-BAL"),
        )
        for company, is_return, prefix in cases:
            with self.subTest(company=company, is_return=is_return):
                invoice = SimpleNamespace(company=company, is_return=is_return, naming_series="DN-GOE-.YY.######")
                with patch.object(frappe.local, "flags", frappe._dict(), create=True), \
                     patch.object(delivery_note, "map_sales_invoice", return_value=invoice) as mapper:
                    result = delivery_note.make_sales_invoice("DN-TEST", "target", {"merge_taxes": 1})
                mapper.assert_called_once_with("DN-TEST", "target", {"merge_taxes": 1})
                self.assertIs(result, invoice)
                self.assertEqual(invoice.naming_series, f"{prefix}-.YY.######")
                with patch.object(naming, "now_datetime", return_value=datetime(2026, 12, 1)), \
                     patch.object(naming, "getseries", return_value="000001"), \
                     patch.object(naming, "has_custom_parser", return_value=None):
                    self.assertEqual(naming.make_autoname(invoice.naming_series), f"{prefix}-26000001")

    def test_delivery_note_mapper_is_overridden(self):
        self.assertEqual(
            hooks.override_whitelisted_methods["erpnext.stock.doctype.delivery_note.delivery_note.make_sales_invoice"],
            "microsynth.microsynth.delivery_note.make_sales_invoice",
        )

    def test_frappe_dispatches_delivery_note_mapper_override(self):
        method = "erpnext.stock.doctype.delivery_note.delivery_note.make_sales_invoice"
        for company, series in (
            ("Microsynth Seqlab GmbH", "SI-GOE-.YY.######"),
            ("Microsynth AG", "SI-BAL-.YY.######"),
        ):
            with self.subTest(company=company):
                invoice = SimpleNamespace(company=company, is_return=0, naming_series="DN-GOE-.YY.######")
                with patch.object(frappe.local, "flags", frappe._dict(), create=True), \
                     patch.object(frappe, "get_installed_apps", return_value=["microsynth"]), \
                     patch.object(frappe, "override_whitelisted_method", side_effect=hooks.override_whitelisted_methods.get), \
                     patch.object(delivery_note, "map_sales_invoice", return_value=invoice):
                    result = mapper.make_mapped_doc(method, "DN-TEST")
                self.assertIs(result, invoice)
                self.assertEqual(result.naming_series, series)


if __name__ == "__main__":
    unittest.main()