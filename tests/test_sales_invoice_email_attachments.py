from types import SimpleNamespace
import unittest
from unittest.mock import patch

import frappe

from microsynth.microsynth import invoicing


class TestSalesInvoiceEmailAttachments(unittest.TestCase):
    def setUp(self):
        self.invoice = SimpleNamespace(name="SI-LYO-26002586")

    def test_invoice_pdf_is_first_and_other_attachments_are_preserved(self):
        files = [
            {"name": "FILE-PO", "file_name": "BC 22776.pdf"},
            {"name": "FILE-OLD-INVOICE", "file_name": "SI-LYO-26002586.pdf"},
        ]
        with patch.object(invoicing, "get_microsynth_zugferd_pdf", return_value=b"%PDF-1.7 invoice") as render_pdf, \
             patch.object(invoicing, "get_attachments", return_value=files):
            attachments = invoicing.get_sales_invoice_email_attachments(self.invoice)

        render_pdf.assert_called_once_with(
            self.invoice.name,
            format="Sales Invoice",
            no_letterhead=False,
        )
        self.assertEqual(
            attachments,
            [
                {"fname": "SI-LYO-26002586.pdf", "fcontent": b"%PDF-1.7 invoice"},
                {"fid": "FILE-PO"},
            ],
        )

    def test_invalid_invoice_pdf_blocks_attachment_building(self):
        with patch.object(invoicing, "get_microsynth_zugferd_pdf", return_value=None), \
             patch.object(invoicing, "get_attachments") as get_attachments, \
               patch.object(frappe, "log_error"), \
               patch.object(invoicing, "_", side_effect=lambda message: message):
            with self.assertRaises(invoicing.SalesInvoicePdfError) as error:
                invoicing.get_sales_invoice_email_attachments(self.invoice)

        self.assertIn(self.invoice.name, str(error.exception))
        self.assertIn("Transmission was cancelled", str(error.exception))
        get_attachments.assert_not_called()


if __name__ == "__main__":
    unittest.main()